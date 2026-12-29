# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2018, 2019, 2020, 2021, 2022, 2023, 2024, 2025, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""REANA Workflow Controller MQ Consumer."""

from __future__ import absolute_import

import copy
import json
import logging
from datetime import datetime

import requests
from kubernetes.client.rest import ApiException
from reana_commons.config import REANA_RUNTIME_KUBERNETES_NAMESPACE
from reana_commons.consumer import BaseConsumer
from reana_commons.k8s.api_client import (
    current_k8s_batchv1_api_client,
    current_k8s_corev1_api_client,
)
from reana_commons.k8s.secrets import UserSecretsStore
from reana_commons.utils import build_unique_component_name
from reana_db.database import Session
from reana_db.models import Workflow, RunStatus, WorkflowStatusTransitionError
from reana_db.utils import (
    change_workflow_status,
    lock_workflow,
    measure_termination_disk_usage,
)
from sqlalchemy import inspect
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm.attributes import flag_modified

from reana_workflow_controller.config import (
    ALIVE_STATUSES,
    GITLAB_REQUEST_TIMEOUT,
    KUBERNETES_REQUEST_CONNECT_TIMEOUT,
    KUBERNETES_REQUEST_READ_TIMEOUT,
    PROGRESS_STATUSES,
    REANA_GITLAB_URL,
    REANA_URL,
    REANA_JOB_STATUS_CONSUMER_PREFETCH_COUNT,
)
from reana_workflow_controller.errors import REANAWorkflowControllerError
from reana_workflow_controller.labels import (
    format_label_selector,
    workflow_runtime_selector,
)

from reana_workflow_controller.dask import requires_dask, delete_dask_cluster

try:
    from urllib import parse as urlparse
except ImportError:
    from urlparse import urlparse


class JobStatusConsumer(BaseConsumer):
    """Consumer of jobs-status queue."""

    def __init__(self, connection=None, queue=None):
        """Initialise JobStatusConsumer class."""
        super(JobStatusConsumer, self).__init__(
            connection=connection, queue="jobs-status"
        )

    def get_consumers(self, Consumer, channel):
        """Implement providing kombu.Consumers with queues/callbacks."""
        return [
            Consumer(
                queues=self.queue,
                callbacks=[self.on_message],
                accept=[self.message_default_format],
                prefetch_count=(
                    REANA_JOB_STATUS_CONSUMER_PREFETCH_COUNT
                    if REANA_JOB_STATUS_CONSUMER_PREFETCH_COUNT
                    else None
                ),
            )
        ]

    def on_message(self, body, message):
        """Process messages on ``jobs-status`` queue for alive workflows.

        This function will ignore events about workflows that have been already
        terminated since a graceful finalisation of the workflow cannot be
        guaranteed if the workflow engine (orchestrator) is not alive.
        """
        try:
            message.ack()
            body_dict = json.loads(body)
            workflow_uuid = body_dict.get("workflow_uuid")
            workflow = (
                Session.query(Workflow)
                .filter(
                    Workflow.id_ == workflow_uuid,
                )
                .one_or_none()
            )
            if workflow and workflow.status in ALIVE_STATUSES:
                next_status = body_dict.get("status")
                if next_status is not None:
                    next_status = RunStatus(next_status)
                    logging.info(
                        f" [x] Received workflow_uuid: {workflow_uuid} status: {next_status}"
                    )

                if workflow.can_transition_to(next_status):
                    logs = body_dict.get("logs") or ""
                    status_changed = _update_workflow_status(
                        workflow, next_status, logs
                    )
                    if "message" in body_dict and body_dict.get("message"):
                        msg = body_dict["message"]
                        # Some workflow engines describe failures in a string.
                        if isinstance(msg, dict) and isinstance(
                            msg.get("progress"), dict
                        ):
                            _update_run_progress(workflow, msg)
                        # Job caching is disabled, so cache information in
                        # status events is ignored.
                    Session.commit()
                    if status_changed:
                        _act_on_workflow_status_change(workflow, next_status)
                else:
                    logging.error(
                        f"Cannot transition workflow {workflow.id_}"
                        f" from status {workflow.status} to"
                        f" {next_status}."
                    )
            elif workflow and workflow.status not in ALIVE_STATUSES:
                logging.warning(
                    f"Event for not alive workflow {workflow.id_} with DB status {workflow.status} received:\n"
                    f"{body}\nIgnoring..."
                )
            else:
                logging.warning(
                    f"Event for workflow {workflow_uuid} that doesn't exist in DB received:\n"
                    f"{body}\nIgnoring..."
                )
        except REANAWorkflowControllerError as e:
            Session.rollback()
            logging.error(str(e))
        except SQLAlchemyError as sae:
            Session.rollback()
            logging.error(
                f"Something went wrong while querying the database for workflow: {workflow_uuid}"
            )
            logging.error(sae, exc_info=True)
        except Exception as e:
            Session.rollback()
            logging.error(
                f"Unexpected error while processing workflow: {e}", exc_info=True
            )
        finally:
            # End the transaction of an ignored event, so that the consumer
            # holds no database connection while it waits for the next one.
            Session.rollback()


def _update_workflow_status(workflow, status, logs, delete_job=False):
    """Change a workflow status, with its logs, in the current transaction.

    Lock the workflow and change its status through reana-db, so that the
    status, its time, its logs and its quota updates are committed together,
    and so that concurrent changes of the workflow wait for each other. For a
    final status, fetch the engine logs and measure the workspace before
    locking the workflow, as both may take a while. The workflow stays locked
    until the transaction ends, so that the caller can add further changes,
    such as the progress, before committing the session. Call
    ``_act_on_workflow_status_change`` after the commit when the status
    changed.

    :param workflow: Workflow to change. It is reloaded when locked.
    :param delete_job: Whether to delete the workflow job of a final status
        before changing the workflow, so that a failed deletion changes
        nothing.
    :return: Whether the status of the workflow changed.
    :raises REANAWorkflowControllerError: The workflow cannot take the status
        any more, as its status changed in the meantime.
    """
    terminated_at = None
    engine_logs = ""
    disk_bytes = None
    if status not in ALIVE_STATUSES and workflow.status != status:
        # Keep the time when the workflow ended, rather than the time when its
        # engine logs were fetched.
        terminated_at = datetime.now()
        engine_logs = _fetch_workflow_engine_logs(workflow)
        disk_bytes = measure_termination_disk_usage(workflow)
        if delete_job:
            # Check again before deleting the job, which cannot be undone.
            _check_status_change(workflow, status)
            _delete_workflow_job(workflow.id_)

    workflow = lock_workflow(workflow)
    if workflow.status not in ALIVE_STATUSES:
        raise _status_change_error(workflow, status)
    try:
        status_changed = change_workflow_status(
            workflow, status, terminated_at=terminated_at, disk_bytes=disk_bytes
        )
    except WorkflowStatusTransitionError:
        raise _status_change_error(workflow, status)
    if status_changed:
        if logs:
            workflow.logs = (workflow.logs or "") + _without_nul(logs) + "\n"
        workflow.logs = (workflow.logs or "") + engine_logs
    return status_changed


def _check_status_change(workflow, status):
    """Check that the stored workflow can still take a status.

    :raises REANAWorkflowControllerError: The workflow cannot take the status.
    """
    Session.refresh(workflow)
    if workflow.status == status or not workflow.can_transition_to(status):
        raise _status_change_error(workflow, status)


def _status_change_error(workflow, status):
    """Return the error for a status that a workflow cannot take."""
    return REANAWorkflowControllerError(
        f"Cannot transition workflow {workflow.id_}"
        f" from status {workflow.status} to {status}."
    )


def _act_on_workflow_status_change(workflow, status, delete_job=True):
    """Clean up and update the commit status after a committed status change.

    Delete the workflow job first, as it stops the execution of the workflow,
    and carry on with each step even if an earlier one fails.

    :param delete_job: Whether to delete the workflow job of a final status,
        unless it was deleted before the status change.
    """
    # Take the UUID from the identity of the workflow, which stays known after
    # the commit, so that deleting the job does not depend on the database.
    workflow_id = inspect(workflow).identity[0]
    # Each step has a description, and says whether its errors are logged in
    # full; GitLab errors are logged without the request address they repeat.
    steps = []
    if status not in ALIVE_STATUSES:
        if delete_job and RunStatus.should_cleanup_job(status):
            steps.append(
                ("delete the job", True, lambda: _delete_workflow_job(workflow_id))
            )
        steps.append(
            (
                "clean up the Dask resources",
                True,
                lambda: _delete_dask_resources(workflow),
            )
        )
    steps.append(
        (
            "update the GitLab commit status",
            False,
            lambda: _update_gitlab_commit_status(workflow, status),
        )
    )

    for description, log_details, step in steps:
        try:
            step()
        except Exception as e:
            # Keep the session usable after a failed database operation.
            Session.rollback()
            message = f"Could not {description} of workflow {workflow_id}"
            if log_details:
                logging.exception(f"{message}.")
            else:
                logging.error(f"{message}: {type(e).__name__}.")
    # End the transaction that reading the workflow started.
    Session.rollback()


def _delete_dask_resources(workflow):
    """Delete the Dask cluster of a workflow, if it has one."""
    if requires_dask(workflow):
        delete_dask_cluster(workflow.id_, workflow.owner_id)


def _update_gitlab_commit_status(workflow, status):
    """Update the commit status of a workflow launched from GitLab."""
    if workflow.git_ref:
        _update_commit_status(workflow, status)


def _without_nul(logs):
    """Remove the NUL characters that PostgreSQL cannot store in text."""
    return logs.replace("\x00", "")


def _fetch_workflow_engine_logs(workflow):
    """Return the engine logs of a workflow, or a line saying they are missing."""
    try:
        return _without_nul(_get_workflow_engine_pod_logs(workflow)) + "\n"
    except Exception:
        logging.exception(
            f"Could not fetch workflow engine pod logs for workflow {workflow.id_}."
        )
        return "Workflow engine logs could not be retrieved.\n"


def _update_commit_status(workflow, status):
    """Update the GitLab commit status of a workflow launched from GitLab."""
    if status == RunStatus.finished:
        state = "success"
    elif status == RunStatus.failed:
        state = "failed"
    elif status == RunStatus.stopped or status == RunStatus.deleted:
        state = "canceled"
    else:
        state = "running"

    user_secrets = UserSecretsStore.fetch(workflow.owner_id)
    gitlab_access_token_secret = user_secrets.get_secret("gitlab_access_token")
    if not gitlab_access_token_secret:
        logging.error(
            f"Skipping updating commit status for workflow {workflow.id_}: GitLab access token not found."
        )
        return
    gitlab_access_token = gitlab_access_token_secret.value_str

    target_url = f"{REANA_URL}/api/workflows/{workflow.id_}/logs"
    workflow_name = urlparse.quote_plus(workflow.git_repo)
    system_name = "reana"
    commit_status_url = (
        f"{REANA_GITLAB_URL}/api/v4/projects/{workflow_name}/statuses/"
        f"{workflow.git_ref}?access_token={gitlab_access_token}&state={state}&"
        f"target_url={target_url}&name={system_name}"
    )

    res = requests.post(commit_status_url, timeout=GITLAB_REQUEST_TIMEOUT)
    if res.status_code >= 400:
        logging.error(
            f"Failed to update commit status for workflow {workflow.id_}: "
            f"status code {res.status_code}"
        )


def _update_run_progress(workflow, msg):
    """Register the progress of the jobs of a workflow.

    Ignore a progress that cannot be read, so that the status of the workflow
    is stored all the same.
    """
    try:
        job_progress = _get_run_progress(workflow, msg)
    except Exception:
        logging.exception(f"Ignoring unreadable progress of workflow {workflow.id_}.")
        return
    workflow.job_progress = job_progress
    flag_modified(workflow, "job_progress")
    Session.add(workflow)


def _get_run_progress(workflow, msg):
    """Return the progress of the jobs of a workflow updated with a message."""
    cached_jobs = None
    job_progress = copy.deepcopy(workflow.job_progress or {})
    if "cached" in msg["progress"]:
        cached_jobs = msg["progress"]["cached"]  # noqa: F841
    for status, _ in PROGRESS_STATUSES:
        if status in msg["progress"]:
            entry = msg["progress"][status]
            if not _is_job_id_list(entry):
                raise ValueError(f"The {status} progress has no list of job IDs.")
            if status == "total" and type(entry.get("total")) is not int:
                raise ValueError("The total progress has no number of jobs.")
            previous_status = job_progress.get(status)
            previous_total = 0
            if previous_status:
                previous_total = previous_status.get("total") or 0
            if status == "total":
                if previous_total > 0:
                    continue
                else:
                    job_progress["total"] = msg["progress"]["total"]
            else:
                # remove invalid job IDs like `None`
                new_job_ids = {
                    job_id for job_id in msg["progress"][status]["job_ids"] if job_id
                }
                if previous_status:
                    new_job_ids |= set(previous_status.get("job_ids") or set())
                job_progress[status] = {
                    "total": len(new_job_ids),
                    "job_ids": list(new_job_ids),
                }
    return job_progress


def _is_job_id_list(entry):
    """Check that a progress entry lists job IDs, possibly with empty ones."""
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("job_ids"), list)
        and all(
            job_id is None or isinstance(job_id, str) for job_id in entry["job_ids"]
        )
    )


def _delete_workflow_job(workflow_id) -> None:
    """Delete the Kubernetes job that runs a workflow, if it still exists."""
    job_name = build_unique_component_name("run-batch", workflow_id)
    try:
        current_k8s_batchv1_api_client.delete_namespaced_job(
            name=job_name,
            namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE,
            propagation_policy="Background",
            _request_timeout=_kubernetes_request_timeout(),
        )
    except ApiException as e:
        if e.status != 404:
            raise


def _get_workflow_engine_pod_logs(workflow: Workflow) -> str:
    pods = current_k8s_corev1_api_client.list_namespaced_pod(
        namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE,
        label_selector=format_label_selector(
            workflow_runtime_selector("batch", workflow.id_)
        ),
        _request_timeout=_kubernetes_request_timeout(),
    )
    for pod in pods.items:
        if str(workflow.id_) in pod.metadata.name:
            # Read raw response body (``_preload_content=False``) and decode
            # it ourselves: kubernetes 36.x applies ``str()`` to ``bytes``
            # payloads in its ``response_type='str'`` deserialiser,
            # producing ``b'...'`` repr strings instead of UTF-8 text.
            pod_log_response = current_k8s_corev1_api_client.read_namespaced_pod_log(
                namespace=pod.metadata.namespace,
                name=pod.metadata.name,
                container="workflow-engine",
                _preload_content=False,
                _request_timeout=_kubernetes_request_timeout(),
            )
            return pod_log_response.data.decode("utf-8", errors="replace")
    # There might not be any pod returned by `list_namespaced_pod`, for example
    # when a workflow fails to be scheduled
    return ""


def _kubernetes_request_timeout():
    """Return the connect and read timeouts of Kubernetes requests."""
    return (KUBERNETES_REQUEST_CONNECT_TIMEOUT, KUBERNETES_REQUEST_READ_TIMEOUT)
