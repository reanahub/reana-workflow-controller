# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2020, 2021, 2022, 2023, 2024, 2025, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""REANA Workflow Controller workflows REST API."""

import difflib
import errno
import gc
import json
import logging
import mimetypes
import os
import pprint
import stat
import subprocess
import time
import unicodedata
import zipfile
import shutil
from contextlib import closing
from datetime import datetime
from fnmatch import fnmatchcase
from functools import partial, wraps
from itertools import islice
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Union
from urllib.parse import quote
from uuid import UUID

from flask import Response, jsonify, request, send_file
from git import Repo
from kubernetes.client.rest import ApiException
from reana_commons import workspace
from reana_commons.config import WORKFLOW_TIME_FORMAT
from reana_commons.errors import REANAWorkspaceError
from reana_commons.k8s.secrets import UserSecretsStore
from reana_commons.utils import (
    get_workflow_status_change_verb,
    remove_upper_level_references,
    is_directory,
)
from reana_db.database import Session
from reana_db.models import (
    InteractiveSession,
    Job,
    JobCache,
    ResourceUnit,
    RunStatus,
    Workflow,
    WorkflowStatusTransitionError,
)
from reana_db.utils import (
    change_workflow_status,
    lock_workflow,
    lock_workflows,
    store_workflow_disk_quota,
    update_users_disk_quota,
)
from sqlalchemy.exc import SQLAlchemyError
from webargs import fields, validate
from webargs.flaskparser import parser
from werkzeug.exceptions import BadRequest, NotFound

from reana_workflow_controller.config import (
    PROGRESS_STATUSES,
    WORKFLOW_DELETION_POD_TIMEOUT,
    REANA_GITLAB_HOST,
    PREVIEWABLE_MIME_TYPE_PREFIXES,
    FORCE_GARBAGE_COLLECTION,
    WORKSPACE_DIFF_MAX_DEPTH,
    WORKSPACE_DIFF_MAX_ENTRIES,
    WORKSPACE_DIFF_MAX_FILE_SIZE,
    WORKSPACE_DIFF_MAX_OUTPUT_SIZE,
    WORKSPACE_DIFF_MAX_WARNINGS,
    WORKSPACE_DIFF_MAX_WARNINGS_SIZE,
    WORKSPACE_DISPLAY_FILE_LIMIT,
    WORKSPACE_DOWNLOAD_CHUNK_SIZE,
    WORKSPACE_DOWNLOAD_MAX_FILES,
)
from reana_workflow_controller.consumer import (
    _act_on_workflow_status_change,
    _delete_workflow_job,
    _update_workflow_status,
)
from reana_workflow_controller.dask import delete_dask_cluster, requires_dask
from reana_workflow_controller.errors import (
    REANAExternalCallError,
    REANAWorkflowBusyError,
    REANAWorkflowControllerError,
    REANAWorkflowDeletionError,
    REANAWorkflowStatusError,
    REANAWorkflowStopError,
)
from reana_workflow_controller.k8s import (
    delete_job_objects,
    delete_session_objects,
    get_workflows_with_running_pods,
)
from reana_workflow_controller.workflow_locks import workflow_operation_locks
from reana_workflow_controller.workflow_run_manager import KubernetesWorkflowRunManager

WORKSPACE_FILE_LISTING_FILTER_HINT = (
    "Please use more specific filters to narrow the results. "
    "Available filters: file name, size, or last-modified."
)
"""Neutral filter hint shown when workspace listings exceed the display limit."""

HTCONDOR_FILE_TRANSFER_DIRECTORY_PATTERN = "reana_job.*.filetransfer"
"""Name pattern used for per-job HTCondor file-transfer directories."""

WORKSPACE_DIFF_READ_SIZE = 1024 * 1024
"""Bytes read from each file at a time when comparing workspaces."""


def is_htcondor_file_transfer_path(path: Union[str, os.PathLike]) -> bool:
    """Return whether a path addresses an internal HTCondor transfer directory."""
    normalised_path = remove_upper_level_references(os.fspath(path))
    path_parts = Path(normalised_path).parts
    return bool(path_parts) and fnmatchcase(
        path_parts[0], HTCONDOR_FILE_TRANSFER_DIRECTORY_PATTERN
    )


START_STATUSES = [RunStatus.created, RunStatus.queued]
"""Statuses from which a workflow can be started."""

RESTART_STATUSES = [
    RunStatus.failed,
    RunStatus.finished,
    RunStatus.queued,
    RunStatus.pending,
]
"""Statuses from which a workflow can be restarted."""


def start_workflow(workflow, parameters):
    """Start a workflow.

    Hold the operation lock of the workflow, so that no deletion or other start
    interleaves, and read the workflow again. Create its Kubernetes resources,
    then lock the workflow and mark it as pending, together with its
    parameters, if its status is still the one it was started from. Keep the
    resources of a restarted workflow whose engine already reports running, and
    of a workflow that another start already runs. Otherwise remove them and
    refuse the start.

    :raises REANAWorkflowBusyError: Another operation is modifying the workflow.
    :raises REANAWorkflowLockUnavailableError: The operation lock cannot be
        taken.
    :raises REANAWorkflowStatusError: The workflow was deleted.
    :raises REANAWorkflowControllerError: The workflow cannot be started from
        its status.
    :raises REANAExternalCallError: The database or Kubernetes failed.
    """
    with workflow_operation_locks([workflow.id_]):
        Session.object_session(workflow).refresh(workflow)
        _start_locked_workflow(workflow, parameters)


def _start_locked_workflow(workflow, parameters):
    """Start a workflow whose operation lock is held."""
    restart = bool(parameters.get("restart"))
    allowed_from = RESTART_STATUSES if restart else START_STATUSES
    if workflow.status not in allowed_from:
        raise _start_error(workflow)

    # Keep what the compensation needs, as the workflow expires on rollback.
    workflow_id = workflow.id_
    owner_id = workflow.owner_id
    started_from = workflow.status
    uses_dask = requires_dask(workflow)
    kwrm = KubernetesWorkflowRunManager(workflow)
    try:
        kwrm.start_batch_workflow_run(
            overwrite_input_params=parameters.get("input_parameters"),
            overwrite_operational_options=parameters.get("operational_options"),
        )
    except SQLAlchemyError as e:
        message = "Database connection failed, please retry."
        logging.error(
            f"Error while creating {workflow_id}: {message}\n{e}", exc_info=True
        )
        raise REANAExternalCallError(message)
    except ApiException as e:
        # Leave alone the resources that may exist already, such as the job of
        # a pending workflow.
        message = "Kubernetes connection failed, please retry."
        logging.error(
            f"Error while creating {workflow_id}: {message}\n{e}", exc_info=True
        )
        raise REANAExternalCallError(message)

    current_db_sessions = Session.object_session(workflow)
    running = False
    try:
        workflow = lock_workflow(workflow)
        # The engine of a restarted workflow may report running before the
        # workflow is locked here.
        running = restart and workflow.status == RunStatus.running
        if not running:
            change_workflow_status(
                workflow, RunStatus.pending, allowed_from=[started_from]
            )
        workflow.input_parameters = parameters.get("input_parameters", {})
        workflow.operational_options = parameters.get("operational_options", {})
        current_db_sessions.commit()
    except WorkflowStatusTransitionError:
        error = _start_error(workflow)
        running = workflow.status == RunStatus.running
        current_db_sessions.rollback()
        if not running:
            _remove_started_workflow_run(workflow_id, owner_id, uses_dask)
        raise error
    except SQLAlchemyError as e:
        current_db_sessions.rollback()
        message = "Database connection failed, please retry."
        logging.error(
            f"Error while creating {workflow_id}: {message}\n{e}", exc_info=True
        )
        if not running:
            _remove_started_workflow_run(workflow_id, owner_id, uses_dask)
        raise REANAExternalCallError(message)


def _start_error(workflow):
    """Return the error for a workflow that cannot be started from its status."""
    message = (
        "Workflow {id_} could not be started because it {verb} " "already {status}."
    ).format(
        id_=workflow.id_,
        verb=get_workflow_status_change_verb(workflow.status.name),
        status=str(workflow.status.name),
    )
    if workflow.status == RunStatus.deleted:
        return REANAWorkflowStatusError(message)
    return REANAWorkflowControllerError(message)


def _remove_started_workflow_run(workflow_id, owner_id, uses_dask):
    """Remove the Kubernetes resources created by a start that failed.

    Remove the job and the Dask resources independently, logging their errors,
    so that the error of the start is the one reported.
    """
    logging.error(
        f"Stopping Kubernetes jobs associated with workflow {workflow_id} ..."
    )
    try:
        _delete_workflow_job(workflow_id)
    except Exception:
        logging.exception(f"Could not delete the job of workflow {workflow_id}.")
    if uses_dask:
        try:
            delete_dask_cluster(workflow_id, owner_id)
        except Exception:
            logging.exception(
                f"Could not delete the Dask resources of workflow {workflow_id}."
            )


def stop_workflow(workflow):
    """Stop a given workflow.

    Delete the workflow job before storing the stopped status, so that the
    workflow remains marked as running, and the user can retry, if the
    deletion fails.

    :raises REANAWorkflowControllerError: The workflow is not running.
    :raises REANAWorkflowStopError: The workflow job could not be deleted, or
        the stopped status could not be stored.
    """
    workflow_id = workflow.id_
    message = ("Workflow {id_} is not running.").format(id_=workflow_id)
    if not workflow.can_transition_to(RunStatus.stopped):
        raise REANAWorkflowControllerError(message)
    try:
        status_changed = _update_workflow_status(
            workflow, RunStatus.stopped, logs="", delete_job=True
        )
        Session.commit()
    except REANAWorkflowControllerError:
        # The workflow ended while its engine logs were fetched or its job
        # was deleted.
        Session.rollback()
        raise REANAWorkflowControllerError(message)
    except Exception:
        Session.rollback()
        logging.exception(f"Could not stop workflow {workflow_id}.")
        raise REANAWorkflowStopError(
            f"Workflow {workflow_id} could not be stopped. Please try again."
        )
    if status_changed:
        _act_on_workflow_status_change(workflow, RunStatus.stopped, delete_job=False)


def get_workflow_name(workflow):
    """Return a name of a Workflow.

    :param workflow: Workflow object which name should be returned.
    :type workflow: reana-commons.models.Workflow
    """
    return workflow.name + "." + str(workflow.run_number)


def is_uuid_v4(uuid_or_name: str) -> bool:
    """Check if given string is a valid UUIDv4."""
    # Based on https://gist.github.com/ShawnMilo/7777304
    try:
        uuid = UUID(uuid_or_name, version=4)
    except Exception:
        return False

    return uuid.hex == uuid_or_name.replace("-", "")


def build_workflow_logs(workflow, steps=None, paginate=None):
    """Return the logs of the jobs of a workflow, and their pagination.

    :param workflow: Workflow whose jobs to return.
    :param steps: Optional list of step names to keep.
    :param paginate: Optional pagination function from ``use_paginate_args``.
    :return: Tuple of the list of jobs, ordered by creation time and UUID, and
        a dictionary with ``page``, ``size``, ``total``, ``has_next`` and
        ``has_prev``.
    """
    from reana_workflow_controller.opensearch import build_opensearch_log_fetcher

    query = Session.query(Job).filter_by(workflow_uuid=workflow.id_)
    if steps:
        query = query.filter(Job.job_name.in_(steps))
    query = query.order_by(Job.created, Job.id_)
    if paginate:
        page = paginate(query)
        jobs = page["items"]
        size = page.get("size")
        pagination = {
            "page": page["page"] if size else 1,
            "size": size,
            "total": page["total"],
            "has_next": page["has_next"],
            "has_prev": page["has_prev"],
        }
    else:
        jobs = query.all()
        pagination = {
            "page": 1,
            "size": None,
            "total": len(jobs),
            "has_next": False,
            "has_prev": False,
        }

    open_search_log_fetcher = build_opensearch_log_fetcher()
    job_logs = []
    for job in jobs:
        logs = (
            open_search_log_fetcher.fetch_job_logs(job.backend_job_id)
            if open_search_log_fetcher
            else None
        )
        job_logs.append(
            {
                "id": str(job.id_),
                "job_name": job.job_name or None,
                "status": job.status.name,
                "compute_backend": job.compute_backend or None,
                "backend_job_id": job.backend_job_id or None,
                "docker_img": job.docker_img or None,
                "cmd": job.prettified_cmd or None,
                # Keep a recorded empty log when OpenSearch has nothing.
                "logs": logs if logs else job.logs,
                "started_at": (
                    job.started_at.strftime(WORKFLOW_TIME_FORMAT)
                    if job.started_at
                    else None
                ),
                "finished_at": (
                    job.finished_at.strftime(WORKFLOW_TIME_FORMAT)
                    if job.finished_at
                    else None
                ),
            }
        )

    return job_logs, pagination


def build_service_logs(workflow):
    """Return the logs of the services of a workflow, keyed by service name.

    Scheduler logs come first, then the others in the order they were stored.
    Logs stored by older versions lack ``pod`` and ``pod_uid``, which are then
    ``None``.
    """
    service_logs = {}
    for service in workflow.services:
        entries = sorted(
            service.logs,
            key=lambda entry: (
                (entry.log or {}).get("component") != "scheduler",
                entry.event_time,
                str(entry.id),
            ),
        )
        service_logs[service.name or str(service.id_)] = [
            {
                "component": (entry.log or {}).get("component"),
                "pod": (entry.log or {}).get("pod"),
                "pod_uid": (entry.log or {}).get("pod_uid"),
                "content": (entry.log or {}).get("content") or "",
            }
            for entry in entries
        ]
    return service_logs


def remove_workflow_jobs_from_cache(workflow_id, workspace_path):
    """Remove any cached jobs of a workflow.

    :param workflow_id: UUID of the workflow that spawned the jobs.
    :param workspace_path: Workspace of the workflow.
    :return: None.
    """
    jobs = Session.query(Job).filter_by(workflow_uuid=workflow_id).all()
    for job in jobs:
        job_path = os.path.join(workspace_path, "..", "archive", str(job.id_))
        Session.query(JobCache).filter_by(job_id=job.id_).delete()
        remove_workflow_workspace(job_path)
    Session.commit()


def delete_workflow(workflow, all_runs=False, workspace=False):
    """Delete a workflow, or all runs of its name except the running ones.

    Hold the operation locks of the workflows to delete and of the workflows
    sharing their workspaces, so that no start or interactive session opening
    interleaves. Mark the workflows deleted first, then clean up after them,
    removing a workspace only once every workflow sharing it is deleted.
    Deleting a deleted workflow cleans up after it again, so that a failed
    cleanup can be retried.

    :param workflow: Workflow to delete.
    :param all_runs: Whether to delete all runs of the name of the workflow.
    :param workspace: Whether to remove the workspaces no longer used.
    :return: The response and its status code, 500 if the cleanup failed.
    :raises REANAWorkflowBusyError: Another operation is modifying one of the
        workflows.
    :raises REANAWorkflowLockUnavailableError: The operation locks cannot be
        taken.
    :raises REANAWorkflowDeletionError: The workflow is running.
    """
    if "delete" in FORCE_GARBAGE_COLLECTION:
        gc.collect()

    workflow_name = get_workflow_name(workflow)
    lock_ids = _deletion_lock_ids(workflow, all_runs)
    try:
        with workflow_operation_locks(lock_ids):
            return _delete_locked_workflow(workflow, lock_ids, all_runs, workspace)
    except REANAWorkflowBusyError:
        raise REANAWorkflowBusyError(
            f"Workflow {workflow_name} is being modified. Please try again."
        )


def _deletion_lock_ids(workflow, all_runs):
    """Return the UUIDs of the workflows to delete and of their workspace sharers."""
    selected = Session.query(Workflow.workspace_path)
    if all_runs:
        selected = selected.filter(
            Workflow.name == workflow.name, Workflow.owner_id == workflow.owner_id
        )
    else:
        selected = selected.filter(Workflow.id_ == workflow.id_)
    workspace_paths = {path for (path,) in selected}
    sharers = Session.query(Workflow.id_).filter(
        Workflow.workspace_path.in_(workspace_paths)
    )
    return {workflow.id_} | {workflow_id for (workflow_id,) in sharers}


def _delete_locked_workflow(workflow, lock_ids, all_runs, workspace):
    """Delete a workflow whose operation locks are held.

    :param lock_ids: UUIDs of the workflows to delete and of their workspace
        sharers.
    """
    workflow_id = workflow.id_
    try:
        workflows = lock_workflows(lock_ids)
        workflow = next(w for w in workflows if w.id_ == workflow_id)
        workflow_name = get_workflow_name(workflow)
        if workflow.status == RunStatus.running:
            raise REANAWorkflowDeletionError(
                f"Workflow {workflow_name} cannot be deleted as it is currently "
                "running."
            )
        selected = [
            w
            for w in workflows
            if w.id_ == workflow_id
            or (
                all_runs
                and w.name == workflow.name
                and w.owner_id == workflow.owner_id
                and w.status != RunStatus.running
            )
        ]
        # A restart may have joined one of the workspaces before the rows were
        # locked, and would lose its workspace.
        joined = Session.query(Workflow.id_).filter(
            Workflow.workspace_path.in_({w.workspace_path for w in selected}),
            Workflow.id_.notin_(lock_ids),
        )
        if joined.first():
            raise REANAWorkflowBusyError(
                f"Workflow {workflow_name} is being modified. Please try again."
            )
        for w in selected:
            if w.status != RunStatus.deleted:
                change_workflow_status(w, RunStatus.deleted)
        used_paths = {
            w.workspace_path for w in workflows if w.status != RunStatus.deleted
        }
        unused_paths = {w.workspace_path for w in selected} - used_paths
        if workspace:
            for w in selected:
                if w.workspace_path in unused_paths:
                    w.inactivate_workspace_retention_rules(commit=False)
        # Clean up after every workflow of an unused workspace, including the
        # ones deleted earlier, and after the selected workflows of the other
        # ones. Keep what the cleanup and the response need, as the workflows
        # expire on commit and on rollback.
        cleaned_up = [
            _DeletedWorkflow(w.id_, w.owner_id, w.workspace_path, requires_dask(w))
            for w in workflows
            if w in selected or w.workspace_path in unused_paths
        ]
        if all_runs:
            message = f"All workflows named {workflow.name} successfully deleted."
        else:
            message = "Workflow successfully deleted."
        response = {
            "message": message,
            "workflow_id": workflow.id_,
            "workflow_name": workflow_name,
            "status": RunStatus.deleted.name,
            "user": str(workflow.owner_id),
        }
        Session.commit()
    except (REANAWorkflowBusyError, REANAWorkflowDeletionError):
        Session.rollback()
        raise
    except Exception:
        Session.rollback()
        logging.exception(f"Could not delete workflow {workflow_id}.")
        return (
            jsonify(
                {
                    "message": f"Workflow {workflow_id} could not be deleted. "
                    "Please try again."
                }
            ),
            500,
        )

    completed = _stop_workloads(cleaned_up)
    if completed and workspace:
        completed = _remove_unused_workspaces(cleaned_up, unused_paths)
    if not completed:
        return (
            jsonify(
                {
                    "message": f"Workflow {workflow_name} could not be deleted "
                    "completely. Please try again."
                }
            ),
            500,
        )

    return jsonify(response), 200


class _DeletedWorkflow(NamedTuple):
    """What cleaning up after a deleted workflow needs."""

    id_: UUID
    owner_id: UUID
    workspace_path: str
    uses_dask: bool


def _attempt(description, operation, *args):
    """Run a cleanup operation, logging its failure.

    :return: Whether the operation succeeded.
    """
    try:
        operation(*args)
    except Exception:
        Session.rollback()
        logging.exception(f"Could not {description}.")
        return False
    return True


def _delete_session_rows(workflow_id):
    """Delete the interactive session records of a workflow."""
    for int_session in (
        Session.query(InteractiveSession)
        .filter(InteractiveSession.workflow.any(Workflow.id_ == workflow_id))
        .all()
    ):
        Session.delete(int_session)
    Session.commit()


def _stop_workloads(workflows):
    """Delete what could still run in the workspaces of deleted workflows.

    Delete the interactive sessions, batch jobs and Dask resources, each one
    even if deleting another one failed. Wait for the batch pods to end, as
    their job controllers could still create jobs, and then delete the jobs
    and the cached jobs of the workflows whose batch pods ended.

    :param workflows: Deleted workflows, as ``_DeletedWorkflow``.
    :return: Whether everything was deleted.
    """
    completed = True
    batch_deleted = []
    for w in workflows:
        if _attempt(
            f"delete the session of workflow {w.id_}", delete_session_objects, w.id_
        ):
            completed = (
                _attempt(
                    f"delete the session records of workflow {w.id_}",
                    _delete_session_rows,
                    w.id_,
                )
                and completed
            )
        else:
            completed = False
        if _attempt(
            f"delete the batch job of workflow {w.id_}", _delete_workflow_job, w.id_
        ):
            batch_deleted.append(w)
        else:
            completed = False
        if w.uses_dask:
            completed = (
                _attempt(
                    f"delete the Dask cluster of workflow {w.id_}",
                    delete_dask_cluster,
                    w.id_,
                    w.owner_id,
                )
                and completed
            )
    try:
        running = _wait_for_pods_to_end([w.id_ for w in batch_deleted], runtime="batch")
    except Exception:
        logging.exception("Could not check the batch pods of deleted workflows.")
        return False
    if running:
        logging.error(f"Batch pods of workflows {sorted(running)} still run.")
        completed = False
    for w in batch_deleted:
        if str(w.id_) in running:
            continue
        if _attempt(f"delete the jobs of workflow {w.id_}", delete_job_objects, w.id_):
            completed = (
                _attempt(
                    f"remove the cached jobs of workflow {w.id_}",
                    remove_workflow_jobs_from_cache,
                    w.id_,
                    w.workspace_path,
                )
                and completed
            )
        else:
            completed = False
    return completed


def _wait_for_pods_to_end(workflow_ids, runtime=None):
    """Wait for a limited time for the pods of workflows to end.

    :return: UUIDs, as strings, of the workflows whose pods still run.
    """
    deadline = time.monotonic() + WORKFLOW_DELETION_POD_TIMEOUT
    while True:
        running = get_workflows_with_running_pods(workflow_ids, runtime)
        if not running or time.monotonic() >= deadline:
            return running
        time.sleep(1)


def _remove_unused_workspaces(workflows, unused_paths):
    """Remove workspaces that no workflow uses any more, with their disk usage.

    Keep a workspace while a pod of one of its workflows has not ended. Set the
    disk usage of the workflows of a removed workspace to zero, and
    recalculate the disk usage of their owner. Keep the disk usage of a
    workspace that could not be removed.

    :param workflows: Deleted workflows, as ``_DeletedWorkflow``, including
        every workflow of the unused workspaces.
    :param unused_paths: Workspaces of deleted workflows only.
    :return: Whether every workspace was removed.
    """
    completed = True
    removed = []
    workflows = [w for w in workflows if w.workspace_path in unused_paths]
    try:
        running = _wait_for_pods_to_end([w.id_ for w in workflows])
    except Exception:
        logging.exception(f"Could not check the pods using workspaces {unused_paths}.")
        return False
    for path in sorted(unused_paths):
        if any(str(w.id_) in running for w in workflows if w.workspace_path == path):
            logging.error(f"Pods using workspace {path} still run.")
            completed = False
            continue
        try:
            remove_workflow_workspace(path)
            removed.append(path)
        except Exception:
            logging.exception(f"Could not remove workspace {path}.")
            completed = False
    if not removed:
        return completed
    try:
        # Update the disk usage at once, whatever the update policy, so that
        # users can reuse the freed space without waiting.
        owners = {}
        for workflow in Session.query(Workflow).filter(
            Workflow.id_.in_([w.id_ for w in workflows if w.workspace_path in removed])
        ):
            store_workflow_disk_quota(
                workflow, disk_bytes=0, override_policy_checks=True, commit=False
            )
            owners[workflow.owner_id] = workflow.owner
        for owner in owners.values():
            update_users_disk_quota(owner, override_policy_checks=True, commit=False)
        Session.commit()
    except Exception:
        Session.rollback()
        logging.exception(f"Could not update the disk usage of workspaces {removed}.")
        completed = False
    return completed


def get_specification_diff(workflow_a, workflow_b, output_format="unified"):
    """Return differences between two workflow specifications.

    :param workflow_a: The first workflow to be compared.
    :type: reana_db.models.Workflow instance.
    :param workflow_a: The first workflow to be compared.
    :type: `~reana_db.models.Workflow` instance.
    :param output_format: Sets output format. Optional.
    :type: String. One of ['unified', 'context', 'html'].
           Unified format returned if not set.

    :rtype: List with lines of differences.
    """

    def _aggregated_inputs(workflow):
        inputs = workflow.reana_specification.get("inputs", {})
        input_parameters = inputs.get("parameters", {})
        if workflow.input_parameters:
            input_parameters = dict(input_parameters, **workflow.input_parameters)
            inputs["parameters"] = input_parameters
        return inputs

    if output_format not in ["unified", "context", "html"]:
        raise ValueError(
            "Unknown output format." "Please select one of unified, context or html."
        )

    if output_format == "unified":
        # Each line has no line break, as the hunk headers then need none.
        diff_method = partial(difflib.unified_diff, lineterm="")
    elif output_format == "context":
        diff_method = getattr(difflib, "context_diff")
    elif output_format == "html":
        diff_method = getattr(difflib, "HtmlDiff")

    def _section_lines(workflow, section):
        # A missing section has no lines, so that adding or removing it shows
        # as a plain addition or removal. Inputs include the parameters given
        # when starting the workflow.
        if section == "inputs":
            section_value = _aggregated_inputs(workflow)
            if not section_value and section not in workflow.reana_specification:
                return []
        elif section in workflow.reana_specification:
            section_value = workflow.reana_specification[section]
        else:
            return []
        return pprint.pformat(section_value).splitlines()

    sections = set(workflow_a.reana_specification) | set(workflow_b.reana_specification)
    specification_diff = {}
    for section in sorted(sections):
        section_a = _section_lines(workflow_a, section)
        section_b = _section_lines(workflow_b, section)
        # skip first 2 lines of diff relevant if input comes from files
        specification_diff[section] = list(diff_method(section_a, section_b))[2:]
    return specification_diff


# Workspace utils


def create_workflow_workspace(
    path, user_id=None, git_url=None, git_branch=None, git_ref=None
):
    """Create workflow workspace.

    :param path: Relative path to workspace directory.
    :return: Absolute workspace path.
    """
    os.makedirs(path, exist_ok=True)
    if git_url and git_ref:
        user_secrets = UserSecretsStore.fetch(user_id)
        gitlab_access_token_secret = user_secrets.get_secret("gitlab_access_token")
        if not gitlab_access_token_secret:
            raise Exception("GitLab access token not found.")
        gitlab_access_token = gitlab_access_token_secret.value_str
        url = "https://oauth2:{0}@{1}/{2}.git".format(
            gitlab_access_token, REANA_GITLAB_HOST, git_url
        )
        repo = Repo.clone_from(
            url=url,
            to_path=os.path.abspath(path),
            branch=git_branch,
            depth=1,
        )
        repo.head.reset(commit=git_ref)


def remove_workflow_workspace(path):
    """Remove a workflow workspace, succeeding only once it is confirmed absent.

    :param path: Path to the workspace directory.
    :raises OSError: The workspace could not be removed, or checked to be
        absent, for example because of an input/output or permission error.
    """
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass
    try:
        os.lstat(path)
    except FileNotFoundError:
        return
    raise OSError(errno.EEXIST, "Workspace still exists after its removal", path)


def mv_files(source, target, workflow):
    """Move files within workspace."""
    absolute_source_path = os.path.join(workflow.workspace_path, source)
    absolute_target_path = os.path.join(workflow.workspace_path, target)

    if not absolute_source_path.startswith(workflow.workspace_path):
        message = "Source path is outside workspace"
        raise REANAWorkflowControllerError(message)
    if not absolute_target_path.startswith(workflow.workspace_path):
        message = "Target path is outside workspace"
        raise REANAWorkflowControllerError(message)

    try:
        workspace.move(workflow.workspace_path, source, target)
    except Exception as e:
        message = "Something went wrong:\n {}".format(e)
        raise REANAWorkflowControllerError(message)


def list_directory_files(
    workspace_path: str, search: Dict[str, List[str]] = None
) -> List[dict]:
    """Return a list of files inside a given workspace."""
    if "ls" in FORCE_GARBAGE_COLLECTION:
        gc.collect()
    file_list = []
    for file_name in workspace.walk(workspace_path, include_dirs=False):
        if is_htcondor_file_transfer_path(file_name):
            continue
        if len(file_list) >= WORKSPACE_DISPLAY_FILE_LIMIT:
            raise BadRequest(
                "Too many files to display "
                f"(limit={WORKSPACE_DISPLAY_FILE_LIMIT}). "
                f"{WORKSPACE_FILE_LISTING_FILTER_HINT}"
            )
        st = workspace.lstat(workspace_path, file_name)
        file_info = {
            "name": file_name,
            "last-modified": datetime.fromtimestamp(st.st_mtime).strftime(
                WORKFLOW_TIME_FORMAT
            ),
            "size": dict(
                raw=st.st_size,
                human_readable=ResourceUnit.human_readable_unit(
                    ResourceUnit.bytes_,
                    st.st_size,
                ),
            ),
        }
        if search:
            filter_file = list_files_filter(file_info, search)
            if filter_file:
                file_list.append(file_info)
        else:
            file_list.append(file_info)
    return file_list


def remove_files_recursive_wildcard(workspace_path, path_or_pattern):
    """Remove file(s) fitting the wildcard from the workspace.

    :param workspace_path: Directory to delete files from.
    :param path_or_pattern: Wildcard pattern to use for the removal.
    :return: Dictionary with the results:
       - dictionary with names of successfully deleted files and their sizes
       - dictionary with names of failed deletions and corresponding
       error messages.
    """
    if "rm" in FORCE_GARBAGE_COLLECTION:
        gc.collect()
    deleted = {"deleted": {}, "failed": {}}
    for file_name in workspace.glob_or_walk_directory(
        workspace_path, path_or_pattern, topdown=False
    ):
        try:
            object_size = workspace.delete(workspace_path, file_name)
            deleted["deleted"][file_name] = {"size": object_size}
        except Exception as e:
            deleted["failed"][file_name] = {"error": str(e)}

    return deleted


def list_files_recursive_wildcard(workspace_path, path_or_pattern, search=None):
    """List file(s) fitting the wildcard from the workspace.

    :param workspace_path: Directory to list files from.
    :param path_or_pattern: Wildcard pattern to use for the listing.
    :return: Dictionary with the results:
       - dictionary with names of successfully listed files and their sizes
       - dictionary with names of failed listing and corresponding
       error messages.
    """
    if "ls" in FORCE_GARBAGE_COLLECTION:
        gc.collect()
    list_files_recursive = []
    for path in workspace.glob_or_walk_directory(workspace_path, path_or_pattern):
        if is_htcondor_file_transfer_path(path):
            continue
        if len(list_files_recursive) >= WORKSPACE_DISPLAY_FILE_LIMIT:
            raise BadRequest(
                "Too many files to display "
                f"(limit={WORKSPACE_DISPLAY_FILE_LIMIT}). "
                f"{WORKSPACE_FILE_LISTING_FILTER_HINT}"
            )
        st = workspace.lstat(workspace_path, path)
        raw_size = st.st_size
        mtime = st.st_mtime
        file_info = {
            "name": path,
            "size": dict(
                raw=raw_size,
                human_readable=ResourceUnit.human_readable_unit(
                    ResourceUnit.bytes_, raw_size
                ),
            ),
            "last-modified": datetime.fromtimestamp(mtime).strftime(
                WORKFLOW_TIME_FORMAT
            ),
        }
        if search:
            filter_file = list_files_filter(file_info, search)
            if filter_file:
                list_files_recursive.append(file_info)
        else:
            list_files_recursive.append(file_info)
    return list_files_recursive


def list_files_filter(
    file_info: Dict[str, Union[str, Dict]], search_filters: Dict[str, List[str]]
) -> bool:
    """Filter the file(s) matching the searching parameters.

    :param file_info: names of files and their sizes
    :param search_filters: search parameters based on `name`
                           `size` and `last-modified`.

    :return: Boolean after matching with searching filters.
    """
    _file = {
        "name": file_info["name"],
        "size": str(file_info["size"]["raw"]),
        "last-modified": file_info["last-modified"],
    }
    # Filter file only if all filters match exclusively.
    return all(
        _filter.casefold() in _file[k].casefold()
        for k, v in search_filters.items()
        for _filter in v
    )


class _ZipStreamBuffer:
    """Collect the bytes that ``zipfile`` writes, until they are streamed."""

    def __init__(self):
        self._chunks = []
        self._position = 0

    def write(self, data):
        self._chunks.append(bytes(data))
        self._position += len(data)
        return len(data)

    def tell(self):
        return self._position

    def flush(self):
        pass

    def take(self):
        data = b"".join(self._chunks)
        self._chunks = []
        return data


def _stream_zip_archive(workspace_path, relative_paths):
    """Yield a zip archive of workspace files piece by piece.

    The archive is never held in memory or on disk as a whole, so that large
    downloads do not exhaust the resources of the workflow controller.
    """
    buffer = _ZipStreamBuffer()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for relative_path in relative_paths:
            with workspace.open_file(workspace_path, relative_path, mode="rb") as f:
                entry = zipfile.ZipInfo(
                    str(relative_path), date_time=time.localtime()[:6]
                )
                entry.compress_type = zipfile.ZIP_DEFLATED
                entry.external_attr = 0o600 << 16
                # A known size lets zipfile use ZIP64 for large files.
                entry.file_size = os.fstat(f.fileno()).st_size
                with archive.open(entry, "w") as destination:
                    for chunk in iter(
                        lambda: f.read(WORKSPACE_DOWNLOAD_CHUNK_SIZE), b""
                    ):
                        destination.write(chunk)
                        yield buffer.take()
            yield buffer.take()
    yield buffer.take()


def _scandir_or_close(directory_fd):
    """List a directory descriptor, closing the descriptor if that fails."""
    try:
        return os.scandir(directory_fd)
    except BaseException:
        os.close(directory_fd)
        raise


def _iter_directory_files(workspace_path, dir_path):
    """Yield the workspace-relative paths of the files below a directory.

    Directories are opened through descriptors anchored at the workspace,
    never following symbolic links, so that a running workflow cannot redirect
    the listing outside of the workspace. They are listed incrementally and
    depth first, so that memory grows with the depth of the tree, not with
    the number of entries. As with ``os.walk()``, symbolic links to directories
    are skipped, and other entries count as files. HTCondor staging
    directories and files are skipped.
    """
    directory_flags = workspace.READ_SAFE_FLAGS | os.O_DIRECTORY
    relative_dir = Path(dir_path).relative_to(workspace_path)
    try:
        root_fd = workspace.open_fd(workspace_path, relative_dir, directory_flags)
    except OSError as error:
        raise REANAWorkspaceError(
            f"'{relative_dir}' cannot be downloaded: {error.strerror}"
        ) from error
    stack = [(root_fd, _scandir_or_close(root_fd), relative_dir)]
    try:
        while stack:
            directory_fd, entries, relative_dir = stack[-1]
            entry = next(entries, None)
            if entry is None:
                entries.close()
                os.close(directory_fd)
                stack.pop()
                continue
            relative_path = relative_dir / entry.name
            if is_htcondor_file_transfer_path(relative_path):
                continue
            if entry.is_dir(follow_symlinks=False):
                try:
                    child_fd = os.open(entry.name, directory_flags, dir_fd=directory_fd)
                except OSError as error:
                    raise REANAWorkspaceError(
                        f"'{relative_path}' cannot be downloaded: {error.strerror}"
                    ) from error
                stack.append((child_fd, _scandir_or_close(child_fd), relative_path))
            elif not entry.is_dir():
                yield relative_path
    finally:
        for directory_fd, entries, _ in stack:
            entries.close()
            os.close(directory_fd)


def _attachment_filename(filename):
    """Return the ``Content-Disposition`` filename options, as ``send_file`` does."""
    try:
        filename.encode("ascii")
        return {"filename": filename}
    except UnicodeEncodeError:
        simple = (
            unicodedata.normalize("NFKD", filename)
            .encode("ascii", "ignore")
            .decode("ascii")
        )
        return {
            "filename": simple,
            "filename*": "UTF-8''{}".format(quote(filename, safe="!#$&+^`|")),
        }


def download_files_recursive_wildcard(workflow_name, workspace_path, path_or_pattern):
    """Download file(s) matching the given path pattern from the workspace.

    This function finds out if the provided pattern corresponds to:
    - a single file; then serves it directly
    - a directory; then packages it into a zip file
    - multiple files; then packages them into a zip file

    :param workflow_name: Full workflow name including run number.
    :param workspace_path: Base workspace directory where files are located.
    :param path_or_pattern: (Wildcard) pattern to use for the download.
    :return: Flask function call to send file to the client.
    """

    def _send_zipped_dir_or_files(workflow_name, dir_path=None, file_paths=None):
        """Stream a zip file of a directory or of several files to the client."""
        timestr = time.strftime("%Y-%m-%d-%H%M%S")
        filename = "download_{}_{}_{}.zip".format(
            workflow_name,
            os.path.basename(remove_upper_level_references(path_or_pattern)),
            timestr,
        )
        if dir_path:
            with closing(_iter_directory_files(workspace_path, dir_path)) as files:
                relative_paths = list(islice(files, WORKSPACE_DOWNLOAD_MAX_FILES + 1))
        elif file_paths:
            relative_paths = [
                path for path in file_paths if not is_htcondor_file_transfer_path(path)
            ]
        else:
            raise NotFound("The provided pattern does not match any file.")
        if not relative_paths:
            raise NotFound("The provided directory is empty.")
        if len(relative_paths) > WORKSPACE_DOWNLOAD_MAX_FILES:
            raise REANAWorkspaceError(
                "The download would contain more than {} files. Please download "
                "a smaller directory or use a more specific pattern.".format(
                    WORKSPACE_DOWNLOAD_MAX_FILES
                )
            )
        # Check that every file can be opened before the response starts, so
        # that errors are still reported with their status code. The files are
        # opened safely again while streaming, as they can change meanwhile.
        for relative_path in relative_paths:
            with workspace.open_file(workspace_path, relative_path, mode="rb"):
                pass

        response = Response(
            _stream_zip_archive(workspace_path, relative_paths),
            mimetype="application/zip",
        )
        response.headers.set(
            "Content-Disposition", "attachment", **_attachment_filename(filename)
        )
        return response

    def _send_single_file(workspace_path: str, relative_file_path: str):
        """Send single file from directory to the client."""
        default_response_mime_type = "application/octet-stream"
        preview = json.loads(request.args.get("preview", "false").lower())
        response_mime_type = default_response_mime_type
        file_mime_type = get_previewable_mime_type(path_or_pattern)
        if preview and file_mime_type:
            response_mime_type = file_mime_type
        return (
            send_file(
                workspace.open_file(workspace_path, relative_file_path, mode="rb"),
                mimetype=response_mime_type,
                as_attachment=response_mime_type == default_response_mime_type,
                download_name=relative_file_path,
            ),
            200,
        )

    if is_htcondor_file_transfer_path(path_or_pattern):
        raise NotFound("The provided path is internal to REANA.")

    full_path_dir = is_directory(workspace_path, path_or_pattern)
    if full_path_dir:
        return _send_zipped_dir_or_files(workflow_name, dir_path=full_path_dir)

    else:
        paths = list(
            islice(
                (
                    path
                    for path in workspace.glob(
                        workspace_path, path_or_pattern, include_dirs=False
                    )
                    if not is_htcondor_file_transfer_path(path)
                ),
                WORKSPACE_DOWNLOAD_MAX_FILES + 1,
            )
        )
        # if it's a single file, serve it directly
        if len(paths) == 1:
            relative_file_path = paths[0]
            return _send_single_file(workspace_path, relative_file_path)
        # if multiple files, package them into a zip file and serve it
        else:
            return _send_zipped_dir_or_files(workflow_name, file_paths=paths)


def get_previewable_mime_type(path: str) -> Optional[str]:
    """Get the response mime-type of the given file path.

    Takes into account previewable configuration.
    :return: The file mime type if previewable, else ``None``.
    """
    mime_type = mimetypes.guess_type(path)[0]
    if mime_type and any(
        mime_type.startswith(mt) for mt in PREVIEWABLE_MIME_TYPE_PREFIXES
    ):
        return mime_type
    return None


WORKSPACE_DIFF_CONTEXT_LINES_ERROR = (
    "The number of context lines must be a non-negative integer."
)
"""Message for a workspace comparison with an invalid number of context lines."""

WORKSPACE_DIFF_CHANGED_ENTRY_ERRORS = {
    errno.EINVAL,
    errno.ELOOP,
    errno.ENOENT,
    errno.ENOTDIR,
}
"""Errors of entries that changed or disappeared during a workspace comparison."""

WORKSPACE_DIFF_NAME_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}
"""Escapes of common control characters in names shown by workspace comparisons."""


def get_workspace_diff_context_lines(context_lines) -> Optional[int]:
    """Return the number of context lines, or None if it is not valid."""
    try:
        context_lines = int(context_lines)
    except (TypeError, ValueError):
        return None
    return context_lines if context_lines >= 0 else None


def _get_workspace_diff_display_name(name: str) -> str:
    """Return a name with backslashes, line breaks and control characters escaped.

    Backslashes are escaped too, so that distinct names stay distinct.
    """
    characters = []
    for character in name:
        if character == "\\":
            characters.append("\\\\")
        elif unicodedata.category(character) not in ("Cc", "Zl", "Zp"):
            characters.append(character)
        elif character in WORKSPACE_DIFF_NAME_ESCAPES:
            characters.append(WORKSPACE_DIFF_NAME_ESCAPES[character])
        elif ord(character) < 0x100:
            characters.append(f"\\x{ord(character):02x}")
        else:
            characters.append(f"\\u{ord(character):04x}")
    return "".join(characters)


def _list_workspace_directory(directory_fd: int, limit: int, top_level: bool):
    """Return the names in an open directory, or None if there are more than ``limit``.

    The listing stops as soon as it exceeds the limit, so that a large directory
    is never read entirely.
    """
    names = set()
    with os.scandir(directory_fd) as entries:
        for entry in entries:
            if top_level and is_htcondor_file_transfer_path(entry.name):
                continue
            names.add(entry.name)
            if len(names) > limit:
                return None
    return names


class WorkspaceDiff(NamedTuple):
    """Differences between two workspaces, and why they may be incomplete."""

    listing: Optional[str]
    """Differences in the format of ``diff -r``, or None if not compared."""

    warnings: List[str]
    """Reasons why the comparison is incomplete, empty if it is complete."""


class _WorkspaceAccessError(Exception):
    """A workspace that cannot be opened or listed as a whole."""


def get_workspace_diff(
    workflow_a, workflow_b, brief=False, context_lines=5
) -> WorkspaceDiff:
    """Return differences between two workspaces.

    The comparison is a best effort for workspaces that change while they are
    compared. Every entry that cannot be compared adds a warning, so that an
    empty list of warnings means a complete comparison.

    :param workflow_a: The first workflow to be compared.
    :type: reana_db.models.Workflow instance.
    :param workflow_b: The second workflow to be compared.
    :type: reana_db.models.Workflow instance.
    :param brief: Optional flag to show brief workspace diff.
    :type: Boolean.
    :param context_lines: The number of context lines to show above and after
                          the discovered differences.
    :type: Integer or string.

    :return: The differences, in the format of ``diff -r``, with ``diff -q -r``
             for the brief comparison and ``diff --unified -r`` otherwise, or
             None if the workspaces cannot be compared at all, and the reasons
             why the comparison is incomplete.
    """
    if not brief:
        context_lines = get_workspace_diff_context_lines(context_lines)
        if context_lines is None:
            raise ValueError(WORKSPACE_DIFF_CONTEXT_LINES_ERROR)
    comparison = _WorkspaceComparison(
        (get_workflow_name(workflow_a), get_workflow_name(workflow_b)),
        brief,
        context_lines,
    )
    directory_fds = []
    warnings = []
    try:
        for index, workflow in enumerate((workflow_a, workflow_b)):
            try:
                directory_fds.append(
                    os.open(
                        workflow.workspace_path,
                        workspace.READ_SAFE_FLAGS | os.O_DIRECTORY,
                    )
                )
            except OSError as error:
                warning = comparison.get_workspace_access_warning(index, error)
                if warning not in warnings:
                    warnings.append(warning)
        if warnings:
            return WorkspaceDiff(None, warnings)
        if workflow_a.workspace_path == workflow_b.workspace_path and (
            _are_same_open_files(directory_fds)
        ):
            # A workflow compared with itself, or restarted runs sharing their
            # workspace, cannot differ.
            return WorkspaceDiff("", [])
        try:
            comparison.compare_directories(directory_fds)
        except _WorkspaceAccessError as error:
            return WorkspaceDiff(None, [str(error)])
        if comparison.stop_message and not comparison.entry_count:
            # The workspaces have too many entries to compare any of them.
            return WorkspaceDiff(None, comparison.get_warnings())
    finally:
        for directory_fd in directory_fds:
            os.close(directory_fd)
    return WorkspaceDiff(comparison.get_output(), comparison.get_warnings())


def _is_same_file(stat_a: os.stat_result, stat_b: os.stat_result) -> bool:
    """Return whether two stat results are of the same file.

    Some file systems give no inode numbers, reporting zero for all files.
    """
    return stat_a.st_ino != 0 and os.path.samestat(stat_a, stat_b)


def _are_same_open_files(file_fds: List[int]) -> bool:
    """Return whether two open files are the same file.

    Files whose metadata cannot be read are taken for different files, so that
    the comparison reports why they cannot be compared.
    """
    try:
        return _is_same_file(*(os.fstat(file_fd) for file_fd in file_fds))
    except OSError:
        return False


def _get_workspace_entry_type(entry_stat: os.stat_result) -> str:
    """Return the type of a workspace entry, named as ``diff`` names it."""
    mode = entry_stat.st_mode
    if stat.S_ISREG(mode):
        return "regular file" if entry_stat.st_size else "regular empty file"
    for is_type, type_name in (
        (stat.S_ISDIR, "directory"),
        (stat.S_ISLNK, "symbolic link"),
        (stat.S_ISFIFO, "fifo"),
        (stat.S_ISSOCK, "socket"),
        (stat.S_ISCHR, "character special file"),
        (stat.S_ISBLK, "block special file"),
    ):
        if is_type(mode):
            return type_name
    return "weird file"


def _read_up_to(file_fd: int, size: int) -> bytes:
    """Read ``size`` bytes from an open file, or fewer only at its end."""
    chunks = []
    while size > 0:
        chunk = os.read(file_fd, size)
        if not chunk:
            break
        chunks.append(chunk)
        size -= len(chunk)
    return b"".join(chunks)


def _get_output_size(text: str) -> int:
    """Return the size of comparison output in bytes."""
    return len(text.encode("utf-8", errors="surrogatepass"))


def _have_same_content(file_fds: List[int]) -> bool:
    """Return whether two open regular files have the same content."""
    for file_fd in file_fds:
        os.lseek(file_fd, 0, os.SEEK_SET)
    while True:
        chunks = [
            _read_up_to(file_fd, WORKSPACE_DIFF_READ_SIZE) for file_fd in file_fds
        ]
        if chunks[0] != chunks[1]:
            return False
        if not chunks[0]:
            return True


class _WorkspaceComparison:
    """Compare two workspaces entry by entry, as ``diff -r`` does.

    Every entry is opened relative to its parent directory, and symbolic links
    are compared as links. Only regular files are read. ``diff`` shows the line
    differences of two files that it receives already opened. Entries that
    cannot be compared, and limits that end the comparison, add warnings.
    """

    def __init__(self, labels, brief, context_lines):
        """Prepare a comparison of two workspaces shown under ``labels``."""
        self.labels = labels
        self.brief = brief
        self.context_lines = context_lines
        self.output = []
        self.output_size = 0
        self.entry_count = 0
        self.stop_message = None
        self.warnings = []
        self.warnings_size = 0
        self.omitted_warning_count = 0

    def get_output(self) -> str:
        """Return the differences found by the comparison."""
        return "".join(self.output)

    def get_warnings(self) -> List[str]:
        """Return why the comparison is incomplete, keeping the reason it stopped."""
        warnings = list(self.warnings)
        if self.omitted_warning_count == 1:
            warnings.append("A further warning was omitted.")
        elif self.omitted_warning_count:
            warnings.append(
                f"A further {self.omitted_warning_count} warnings were omitted."
            )
        if self.stop_message:
            warnings.append(self.stop_message)
        return warnings

    def get_workspace_access_warning(self, index: int, error: OSError) -> str:
        """Return why the first or the second workspace cannot be opened."""
        label = self._get_label(index, "")
        if error.errno == errno.ENOENT:
            return f"Workspace of {label} does not exist."
        return f"Cannot open the workspace of {label}: {error.strerror or error}."

    def _warn(self, warning: str) -> None:
        """Add a warning about an entry, counting those above the warning limits."""
        warning_size = len(json.dumps(warning))
        if (
            len(self.warnings) < WORKSPACE_DIFF_MAX_WARNINGS
            and self.warnings_size + warning_size <= WORKSPACE_DIFF_MAX_WARNINGS_SIZE
        ):
            self.warnings.append(warning)
            self.warnings_size += warning_size
        else:
            self.omitted_warning_count += 1

    def _warn_changed(self, labels: List[str]) -> None:
        """Warn about entries that changed during the comparison."""
        self._warn(
            f"Cannot compare {labels[0]} and {labels[1]}, as they changed during "
            "the comparison."
        )

    def _stop_output(self) -> None:
        """End the output, saying that it reached the output size limit."""
        if not self.stop_message:
            self.stop_message = (
                "The workspace comparison output ends here, as it exceeds "
                f"{WORKSPACE_DIFF_MAX_OUTPUT_SIZE} bytes."
            )

    def _write(self, text: str) -> None:
        """Add text to the output, ending it at the output size limit."""
        if self.stop_message:
            return
        remaining_size = WORKSPACE_DIFF_MAX_OUTPUT_SIZE - self.output_size
        text_size = _get_output_size(text)
        if text_size > remaining_size:
            # Keep only the complete lines that fit.
            kept_lines = []
            text_size = 0
            for line in text.split("\n")[:-1]:
                line_size = _get_output_size(line) + 1
                if text_size + line_size > remaining_size:
                    break
                kept_lines.append(line + "\n")
                text_size += line_size
            text = "".join(kept_lines)
            self._stop_output()
        self.output.append(text)
        self.output_size += text_size

    def _get_label(self, index: int, relative_path: str) -> str:
        """Return how an entry of the first or the second workspace is shown."""
        if not relative_path:
            return _get_workspace_diff_display_name(self.labels[index])
        return _get_workspace_diff_display_name(
            os.path.join(self.labels[index], relative_path)
        )

    def _stop_listing(self) -> None:
        """End the comparison, saying that it reached the entry limit."""
        if not self.stop_message:
            self.stop_message = (
                "The workspace comparison stops here, as the workspaces have more "
                f"than {WORKSPACE_DIFF_MAX_ENTRIES} entries."
            )

    def compare_directories(
        self, directory_fds: List[int], relative_path: str = ""
    ) -> None:
        """Compare two open directories at the same path in both workspaces.

        The entries of a directory count towards the entry limit as soon as the
        directory is listed, including those still to be compared, so that the
        listings kept by the directories being compared stay within the limit. A
        directory that would exceed the limit is not compared at all, as the
        entries of a partial listing could appear to exist on one side only.
        """
        if self.stop_message:
            return
        remaining_entries = WORKSPACE_DIFF_MAX_ENTRIES - self.entry_count
        names = []
        for index, directory_fd in enumerate(directory_fds):
            try:
                directory_names = _list_workspace_directory(
                    directory_fd, remaining_entries, top_level=not relative_path
                )
            except OSError as error:
                if relative_path:
                    raise
                raise _WorkspaceAccessError(
                    f"Cannot list the workspace of {self._get_label(index, '')}: "
                    f"{error.strerror or error}."
                ) from error
            if directory_names is None:
                self._stop_listing()
                return
            names.append(directory_names)
        all_names = names[0] | names[1]
        if len(all_names) > remaining_entries:
            self._stop_listing()
            return
        self.entry_count += len(all_names)
        for name in sorted(all_names):
            if self.stop_message:
                return
            for index in (0, 1):
                if name not in names[1 - index]:
                    self._write(
                        f"Only in {self._get_label(index, relative_path)}: "
                        f"{_get_workspace_diff_display_name(name)}\n"
                    )
            if name in names[0] and name in names[1]:
                entry_path = os.path.join(relative_path, name)
                labels = [self._get_label(index, entry_path) for index in (0, 1)]
                try:
                    self._compare_entries(directory_fds, name, entry_path, labels)
                except OSError as error:
                    if error.errno in WORKSPACE_DIFF_CHANGED_ENTRY_ERRORS:
                        self._warn_changed(labels)
                        continue
                    self._warn(
                        f"Cannot compare {labels[0]} and {labels[1]}: "
                        f"{error.strerror or error}."
                    )

    def _compare_entries(
        self,
        directory_fds: List[int],
        name: str,
        relative_path: str,
        labels: List[str],
    ) -> None:
        """Compare the entries called ``name`` of two open directories."""
        entry_stats = [
            os.lstat(name, dir_fd=directory_fd) for directory_fd in directory_fds
        ]
        if not stat.S_ISDIR(entry_stats[0].st_mode) and _is_same_file(*entry_stats):
            # Both entries are the same file, such as hard links, so they cannot
            # differ. A directory visible in two places can still show different
            # mounts below it, so directories are always compared.
            return
        modes = [entry_stat.st_mode for entry_stat in entry_stats]
        if all(stat.S_ISDIR(mode) for mode in modes):
            if relative_path.count(os.sep) >= WORKSPACE_DIFF_MAX_DEPTH:
                levels = "level" if WORKSPACE_DIFF_MAX_DEPTH == 1 else "levels"
                self._warn(
                    f"Directories {labels[0]} and {labels[1]} are not compared, as "
                    f"they are nested more than {WORKSPACE_DIFF_MAX_DEPTH} {levels} "
                    "deep."
                )
                return
            subdirectory_fds = []
            try:
                for directory_fd in directory_fds:
                    subdirectory_fds.append(
                        os.open(
                            name,
                            workspace.READ_SAFE_FLAGS | os.O_DIRECTORY,
                            dir_fd=directory_fd,
                        )
                    )
                self.compare_directories(subdirectory_fds, relative_path)
            finally:
                for subdirectory_fd in subdirectory_fds:
                    os.close(subdirectory_fd)
        elif all(stat.S_ISREG(mode) for mode in modes):
            self._compare_files(directory_fds, name, labels, entry_stats)
        elif all(stat.S_ISLNK(mode) for mode in modes):
            targets = [
                os.readlink(name, dir_fd=directory_fd) for directory_fd in directory_fds
            ]
            if targets[0] != targets[1]:
                self._write(f"Symbolic links {labels[0]} and {labels[1]} differ\n")
        elif stat.S_IFMT(modes[0]) != stat.S_IFMT(modes[1]):
            entry_types = [
                _get_workspace_entry_type(entry_stat) for entry_stat in entry_stats
            ]
            self._write(
                f"File {labels[0]} is a {entry_types[0]} "
                f"while file {labels[1]} is a {entry_types[1]}\n"
            )
        else:
            entry_type = _get_workspace_entry_type(entry_stats[0])
            self._warn(
                f"Files {labels[0]} and {labels[1]} are not compared, as they are "
                f"{entry_type}s."
            )

    def _compare_files(
        self,
        directory_fds: List[int],
        name: str,
        labels: List[str],
        entry_stats: List[os.stat_result],
    ) -> None:
        """Compare the regular files called ``name`` of two open directories.

        Files replaced after ``entry_stats`` were taken are not compared.
        """
        file_fds = []
        try:
            for directory_fd in directory_fds:
                file_fds.append(
                    os.open(name, workspace.READ_SAFE_FLAGS, dir_fd=directory_fd)
                )
            file_stats = [os.fstat(file_fd) for file_fd in file_fds]
            if not all(
                stat.S_ISREG(file_stat.st_mode)
                and (file_stat.st_dev, file_stat.st_ino)
                == (entry_stat.st_dev, entry_stat.st_ino)
                for file_stat, entry_stat in zip(file_stats, entry_stats)
            ):
                self._warn_changed(labels)
                return
            if file_stats[0].st_size == file_stats[1].st_size and _have_same_content(
                file_fds
            ):
                return
            if self.brief or any(
                file_stat.st_size > WORKSPACE_DIFF_MAX_FILE_SIZE
                for file_stat in file_stats
            ):
                self._write(f"Files {labels[0]} and {labels[1]} differ\n")
                return
            self._write_line_differences(file_fds, labels)
        finally:
            for file_fd in file_fds:
                os.close(file_fd)

    def _write_line_differences(self, file_fds: List[int], labels: List[str]) -> None:
        """Write the line differences of two open regular files."""
        for file_fd in file_fds:
            os.lseek(file_fd, 0, os.SEEK_SET)
        command = [
            "diff",
            f"--unified={self.context_lines}",
            "--label",
            labels[0],
            "--label",
            labels[1],
            *(f"/dev/fd/{file_fd}" for file_fd in file_fds),
        ]
        output_size_limit = WORKSPACE_DIFF_MAX_OUTPUT_SIZE - self.output_size + 1
        try:
            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                pass_fds=file_fds,
                # Keep the messages of diff in English.
                env={**os.environ, "LC_ALL": "C"},
            )
        except OSError as error:
            raise RuntimeError(f"Cannot compare files with diff: {error}") from error
        with process:
            output = process.stdout.read(output_size_limit)
            output_is_cut = len(output) == output_size_limit
            if output_is_cut:
                process.kill()
        if output_is_cut:
            differences = output.decode("utf-8", errors="replace")
            differences = differences[: differences.rfind("\n") + 1]
        elif process.returncode not in (0, 1):
            # The files differ, as their contents were compared already.
            self._write(f"Files {labels[0]} and {labels[1]} differ\n")
            if process.returncode < 0:
                reason = f"diff stopped with signal {-process.returncode}"
            else:
                reason = f"diff exited with status {process.returncode}"
            self._warn(
                f"Cannot show the line differences of {labels[0]} and {labels[1]}, "
                f"as {reason}."
            )
            return
        else:
            differences = output.decode("utf-8", errors="replace")
        if differences.startswith("Binary files "):
            self._write(f"Binary files {labels[0]} and {labels[1]} differ\n")
        elif differences:
            self._write(
                f"diff '--unified={self.context_lines}' -r {labels[0]} {labels[1]}\n"
                + differences
            )
        elif not output_is_cut and process.returncode != 0:
            self._write(f"Files {labels[0]} and {labels[1]} differ\n")
        elif not output_is_cut:
            # The files differed before diff read them, so they changed since.
            self._warn_changed(labels)
        if output_is_cut:
            self._stop_output()


def get_most_recent_job_info(workflow_id: UUID) -> Dict[str, str]:
    """Return most recent Job cmd and name from a certain workflow."""
    current_job_commands = {}
    # Select only the two needed columns, so that status requests do not read
    # the logs of the job.
    most_recent_job = (
        Session.query(Job.prettified_cmd, Job.job_name)
        .filter_by(workflow_uuid=workflow_id)
        .order_by(Job.created.desc())
        .first()
    )
    if most_recent_job:
        current_job_commands = {
            "prettified_cmd": most_recent_job.prettified_cmd,
            "current_job_name": most_recent_job.job_name,
        }
    return current_job_commands


def get_workflow_progress(workflow: Workflow, include_progress: bool = False) -> Dict:
    """Return workflow progress information.

    :param workflow: The workflow to get progress information from.
    :type: reana_db.models.Workflow instance.
    :param include_progress: Whether or not to include the job progress information.
    :type: bool.

    :return: Dictionary with workflow progress information.
    """
    run_started_at = (
        workflow.run_started_at.strftime(WORKFLOW_TIME_FORMAT)
        if workflow.run_started_at
        else None
    )
    run_finished_at = (
        workflow.run_finished_at.strftime(WORKFLOW_TIME_FORMAT)
        if workflow.run_finished_at
        else None
    )
    run_stopped_at = (
        workflow.run_stopped_at.strftime(WORKFLOW_TIME_FORMAT)
        if workflow.run_stopped_at
        else None
    )
    progress = {
        "run_started_at": run_started_at,
        "run_finished_at": run_finished_at,
        "run_stopped_at": run_stopped_at,
    }

    if include_progress:
        initial_progress_status = {"total": 0, "job_ids": []}
        for status, _ in PROGRESS_STATUSES:
            progress[status] = (
                workflow.job_progress.get(status) or initial_progress_status
            )
            # remove invalid job IDs like `None` from the list
            progress[status]["job_ids"] = [
                job_id for job_id in progress[status]["job_ids"] if job_id
            ]

        most_recent_job_info = get_most_recent_job_info(workflow.id_)
        progress["current_command"] = most_recent_job_info.get("prettified_cmd")
        progress["current_step_name"] = most_recent_job_info.get("current_job_name")

    return progress


def use_paginate_args():
    """Get and validate pagination arguments.

    :return: `paginate` function to use in decorated rest endpoint.
    """

    def decorator(f):
        @wraps(f)
        def inner(*args, **kwargs):
            try:
                req = parser.parse(
                    {
                        "page": fields.Int(validate=validate.Range(min=1)),
                        "size": fields.Int(validate=validate.Range(min=1)),
                    },
                    location="querystring",
                    error_status_code=400,
                )
            # For validation errors, webargs raises an enhanced BadRequest
            except BadRequest as err:
                return jsonify({"message": err.data.get("messages")}), err.code

            # Default if page is not specified
            if not req.get("page"):
                req["page"] = 1

            if req.get("size"):
                req.update(
                    dict(
                        from_idx=(req["page"] - 1) * req["size"],
                        to_idx=req["page"] * req["size"],
                        links=dict(
                            prev={"page": req["page"] - 1},
                            self={"page": req["page"]},
                            next={"page": req["page"] + 1},
                        ),
                    )
                )

            def paginate(query_or_list):
                """Paginate based on received page and size args.

                :param query_or_list: Query or list to paginate.
                :type: sqlalchemy.orm.query.Query | list.

                :return: Dictionary with paginated items and some useful information.
                """
                items = query_or_list
                has_prev, has_next = False, False
                total = (
                    len(query_or_list)
                    if isinstance(query_or_list, list)
                    else query_or_list.count()
                )

                if req.get("size"):
                    if isinstance(query_or_list, list):
                        items = query_or_list[req["from_idx"] : req["to_idx"]]
                    else:
                        items = query_or_list.slice(req["from_idx"], req["to_idx"])
                    has_prev = req["from_idx"] > 0
                    has_next = req["to_idx"] < total

                req.update(
                    items=items, has_prev=has_prev, has_next=has_next, total=total
                )
                return req

            return f(paginate=paginate, *args, **kwargs)

        return inner

    return decorator
