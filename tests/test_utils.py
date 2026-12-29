# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2018, 2019, 2020, 2021, 2022, 2023, 2025, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.
"""REANA-Workflow-Controller utility tests."""

import errno
import io
import json
import os
import shutil
import stat
import subprocess
import uuid
from contextlib import contextmanager, nullcontext as does_not_raise
from pathlib import Path
from types import SimpleNamespace
from typing import ContextManager
from zipfile import ZipFile

import mock
import pytest
from flask import current_app
from kubernetes.client.rest import ApiException
from reana_commons import workspace as reana_workspace
from reana_commons.errors import REANAWorkspaceError
from reana_db.database import Session
from reana_db.models import (
    InteractiveSession,
    InteractiveSessionType,
    Job,
    JobCache,
    ResourceType,
    RunStatus,
    UserResource,
    Workflow,
    WorkflowResource,
    WorkspaceRetentionRule,
    WorkspaceRetentionRuleStatus,
)
from reana_db.testing import force_workflow_status
from reana_db.utils import (
    get_default_quota_resource,
    get_disk_usage_or_zero,
    lock_workflows,
    store_workflow_disk_quota,
    update_users_disk_quota,
)
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from urllib3.exceptions import ReadTimeoutError

from reana_workflow_controller.errors import (
    REANAExternalCallError,
    REANAWorkflowBusyError,
    REANAWorkflowControllerError,
    REANAWorkflowDeletionError,
    REANAWorkflowStatusError,
)
from reana_workflow_controller.config import compose_reana_url
from reana_workflow_controller.rest import utils as utils_module
from reana_workflow_controller.rest.utils import (
    create_workflow_workspace,
    delete_workflow,
    download_files_recursive_wildcard,
    get_previewable_mime_type,
    get_specification_diff,
    get_workspace_diff,
    is_htcondor_file_transfer_path,
    list_directory_files,
    list_files_recursive_wildcard,
    mv_files,
    remove_files_recursive_wildcard,
    start_workflow,
    WorkspaceDiff,
)
from werkzeug.exceptions import NotFound


@pytest.mark.parametrize(
    "status",
    [
        RunStatus.created,
        RunStatus.failed,
        RunStatus.finished,
        RunStatus.pending,
        RunStatus.stopped,
        RunStatus.deleted,
        pytest.param(RunStatus.running, marks=pytest.mark.xfail(strict=True)),
    ],
)
def test_delete_workflow(app, session, user0, sample_yadage_workflow_in_db, status):
    """Test deletion of a workflow in all possible statuses."""
    sample_yadage_workflow_in_db.status = status
    session.add(sample_yadage_workflow_in_db)
    session.commit()

    delete_workflow(sample_yadage_workflow_in_db)
    assert sample_yadage_workflow_in_db.status == RunStatus.deleted


def test_delete_all_workflow_runs(app, session, user0, yadage_workflow_with_name):
    """Test deletion of all runs of a given workflow."""
    # add 5 workflows in the database with the same name
    for i in range(5):
        workflow = Workflow(
            id_=uuid.uuid4(),
            name=yadage_workflow_with_name["name"],
            owner_id=user0.id_,
            reana_specification=yadage_workflow_with_name["reana_specification"],
            operational_options={},
            type_=yadage_workflow_with_name["reana_specification"]["workflow"]["type"],
            logs="",
        )
        session.add(workflow)
        if i == 4:
            workflow.status = RunStatus.running
            not_deleted_one = workflow.id_
        session.commit()

    first_workflow = (
        session.query(Workflow)
        .filter_by(name=yadage_workflow_with_name["name"])
        .first()
    )
    delete_workflow(first_workflow, all_runs=True)
    for workflow in session.query(Workflow).filter_by(name=first_workflow.name).all():
        if not_deleted_one == workflow.id_:
            assert workflow.status == RunStatus.running
        else:
            assert workflow.status == RunStatus.deleted


def test_delete_workflow_with_interactive_session(
    app, session, sample_yadage_workflow_in_db
):
    """Test deletion of a workflow with an open session attached to the workspace."""
    workflow = sample_yadage_workflow_in_db
    create_workflow_workspace(sample_yadage_workflow_in_db.workspace_path)

    # Create an interactive session and attach it to the workflow
    int_session = InteractiveSession(
        name=workflow.name,
        path="",
        type_=InteractiveSessionType(0).name,
        owner_id=workflow.owner_id,
    )
    workflow.sessions.append(int_session)
    session.add(workflow)
    session.commit()
    int_session_id = int_session.id_

    # Test deletion of a workflow with attached interactive session
    with mock.patch.multiple(
        "reana_workflow_controller.k8s",
        current_k8s_networking_api_client=mock.DEFAULT,
    ):
        response, http_response = delete_workflow(workflow)
        data = json.loads(response.get_data())
        assert "Workflow successfully deleted" in data["message"]
        assert http_response == 200
        assert not workflow.sessions
        assert (
            not session.query(InteractiveSession).filter_by(id_=int_session_id).count()
        )


@pytest.mark.parametrize("workspace", [True, False])
@mock.patch("reana_workflow_controller.rest.utils.store_workflow_disk_quota")
@mock.patch("reana_workflow_controller.rest.utils.update_users_disk_quota")
@mock.patch("reana_db.utils.WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY", "disk")
def test_workspace_deletion(
    mock_update_user_quota,
    mock_update_workflow_quota,
    app,
    session,
    user0,
    sample_yadage_workflow_in_db,
    workspace,
):
    """Test workspace deletion."""
    workflow = sample_yadage_workflow_in_db
    create_workflow_workspace(sample_yadage_workflow_in_db.workspace_path)

    # Add file to the worskpace
    file_size = 123
    file_path = os.path.join(sample_yadage_workflow_in_db.workspace_path, "temp.txt")
    with open(file_path, "w") as f:
        f.write("A" * file_size)

    # Get disk usage
    disk_usage = get_disk_usage_or_zero(sample_yadage_workflow_in_db.workspace_path)
    assert disk_usage

    # Update disk quotas
    store_workflow_disk_quota(sample_yadage_workflow_in_db)
    update_users_disk_quota(sample_yadage_workflow_in_db.owner)

    # create a job for the workflow
    workflow_job = Job(id_=uuid.uuid4(), workflow_uuid=workflow.id_)
    job_cache_entry = JobCache(job_id=workflow_job.id_)
    session.add(workflow_job)
    session.commit()
    session.add(job_cache_entry)
    session.commit()

    # create cached workspace
    cache_dir_path = os.path.join(
        sample_yadage_workflow_in_db.workspace_path,
        "..",
        "archive",
        str(workflow_job.id_),
    )

    os.makedirs(cache_dir_path)

    # check that the workflow workspace exists
    assert os.path.exists(sample_yadage_workflow_in_db.workspace_path)
    assert os.path.exists(cache_dir_path)
    delete_workflow(workflow, workspace=workspace)
    if workspace:
        assert not os.path.exists(sample_yadage_workflow_in_db.workspace_path)
        mock_update_user_quota.assert_called_once_with(
            sample_yadage_workflow_in_db.owner,
            override_policy_checks=True,
            commit=False,
        )
        mock_update_workflow_quota.assert_called_once_with(
            sample_yadage_workflow_in_db,
            disk_bytes=0,
            override_policy_checks=True,
            commit=False,
        )
    else:
        assert not mock_update_user_quota.called
        assert not mock_update_workflow_quota.called

    # check that all cache entries for jobs
    # of the deleted workflow are removed
    cache_entries_after_delete = (
        Session.query(JobCache).filter_by(job_id=workflow_job.id_).all()
    )
    assert not cache_entries_after_delete
    assert not os.path.exists(cache_dir_path)


def test_deletion_of_workspace_of_an_already_deleted_workflow(
    app, session, user0, sample_yadage_workflow_in_db
):
    """Test workspace deletion of an already deleted workflow."""
    create_workflow_workspace(sample_yadage_workflow_in_db.workspace_path)
    # check that the workflow workspace exists
    assert os.path.exists(sample_yadage_workflow_in_db.workspace_path)
    delete_workflow(sample_yadage_workflow_in_db, workspace=False)
    assert os.path.exists(sample_yadage_workflow_in_db.workspace_path)

    delete_workflow(sample_yadage_workflow_in_db, workspace=True)
    assert not os.path.exists(sample_yadage_workflow_in_db.workspace_path)


def _restart_of(workflow, status):
    """Add a restarted run sharing the workspace of a workflow."""
    restart = Workflow(
        id_=uuid.uuid4(),
        name=workflow.name,
        owner_id=workflow.owner_id,
        reana_specification=workflow.reana_specification,
        type_=workflow.type_,
        status=status,
        workspace_path=workflow.workspace_path,
        restart=True,
    )
    Session.add(restart)
    Session.commit()
    return restart


def _store_workspace_files(workflow):
    """Add a file to the workspace of a workflow and store its disk usage."""
    with open(os.path.join(workflow.workspace_path, "data.txt"), "w") as f:
        f.write("A" * 123)
    store_workflow_disk_quota(workflow, override_policy_checks=True)
    update_users_disk_quota(workflow.owner, override_policy_checks=True)
    return _stored_disk_usage(workflow)[0]


def _stored_disk_usage(workflow):
    """Return the stored disk usage of a workflow and of its owner."""
    Session.expire_all()
    disk = get_default_quota_resource(ResourceType.disk.name)
    return (
        Session.query(WorkflowResource.quota_used)
        .filter_by(workflow_id=workflow.id_, resource_id=disk.id_)
        .scalar(),
        Session.query(UserResource.quota_used)
        .filter_by(user_id=workflow.owner_id, resource_id=disk.id_)
        .scalar(),
    )


def _retention_rule_status(workflow):
    Session.expire_all()
    return (
        Session.query(WorkspaceRetentionRule.status)
        .filter_by(workflow_id=workflow.id_)
        .scalar()
    )


@pytest.mark.parametrize("restart_status", [RunStatus.finished, RunStatus.deleted])
def test_deletion_keeps_a_workspace_shared_with_a_remaining_run(
    app, session, sample_serial_workflow_with_retention_rule, restart_status
):
    """Keep a shared workspace until the last run using it is deleted."""
    workflow = sample_serial_workflow_with_retention_rule
    _set_status(workflow, RunStatus.finished)
    restart = _restart_of(workflow, restart_status)
    usage = _store_workspace_files(workflow)
    assert usage

    _, status_code = delete_workflow(restart, workspace=True)
    assert status_code == 200
    assert _stored_workflow_start(restart.id_).status == "deleted"
    assert os.path.exists(workflow.workspace_path)
    assert _retention_rule_status(workflow) == WorkspaceRetentionRuleStatus.created
    assert _stored_disk_usage(workflow) == (usage, usage)

    _, status_code = delete_workflow(workflow, workspace=True)
    assert status_code == 200
    assert not os.path.exists(workflow.workspace_path)
    assert _retention_rule_status(workflow) == WorkspaceRetentionRuleStatus.inactive
    assert _stored_disk_usage(workflow) == (0, 0)
    assert _stored_disk_usage(restart)[0] in (None, 0)


@pytest.mark.parametrize(
    "removal_error",
    [
        OSError(errno.EIO, os.strerror(errno.EIO)),
        PermissionError(errno.EACCES, os.strerror(errno.EACCES)),
        FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT)),
    ],
)
def test_failed_workspace_removal_can_be_retried(
    app, session, sample_serial_workflow_in_db, removal_error
):
    """Keep the disk usage of a workspace not removed, and remove it on a retry."""
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, RunStatus.finished)
    usage = _store_workspace_files(workflow)
    with mock.patch(
        "reana_workflow_controller.rest.utils.shutil.rmtree",
        side_effect=removal_error,
    ):
        response, status_code = delete_workflow(workflow, workspace=True)
    assert status_code == 500
    assert json.loads(response.get_data())["message"] == (
        "Workflow sample_serial_workflow_1.1 could not be deleted completely. "
        "Please try again."
    )
    assert _stored_workflow_start(workflow.id_).status == "deleted"
    assert os.path.exists(workflow.workspace_path)
    assert _stored_disk_usage(workflow) == (usage, usage)

    _, status_code = delete_workflow(workflow, workspace=True)
    assert status_code == 200
    assert not os.path.exists(workflow.workspace_path)
    assert _stored_disk_usage(workflow) == (0, 0)


def test_deletion_of_an_absent_workspace_succeeds(
    app, session, sample_serial_workflow_in_db
):
    """Count a workspace that is absent already as removed."""
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, RunStatus.finished)
    _store_workspace_files(workflow)
    shutil.rmtree(workflow.workspace_path)
    _, status_code = delete_workflow(workflow, workspace=True)
    assert status_code == 200
    assert _stored_disk_usage(workflow) == (0, 0)


def test_deletion_refuses_a_restart_joining_the_workspace_meanwhile(
    app, session, sample_serial_workflow_in_db
):
    """Refuse a deletion if a restart joined the workspace before the locks."""
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, RunStatus.finished)
    restarts = []

    def lock_after_a_restart(workflow_ids):
        restarts.append(_restart_of(workflow, RunStatus.created))
        return lock_workflows(workflow_ids)

    with mock.patch(
        "reana_workflow_controller.rest.utils.lock_workflows",
        side_effect=lock_after_a_restart,
    ):
        with pytest.raises(REANAWorkflowBusyError, match="being modified"):
            delete_workflow(workflow, workspace=True)
    assert _stored_workflow_start(workflow.id_).status == "finished"
    assert _stored_workflow_start(restarts[0].id_).status == "created"
    assert os.path.exists(workflow.workspace_path)


def test_deletion_of_a_workflow_running_meanwhile_is_refused(
    app, session, sample_serial_workflow_in_db
):
    """Refuse to delete a workflow found running once locked."""
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, RunStatus.pending)
    _store_workflow_status(workflow.id_, RunStatus.running)
    with pytest.raises(REANAWorkflowDeletionError, match="currently running"):
        delete_workflow(workflow, workspace=True)
    assert _stored_workflow_start(workflow.id_).status == "running"
    assert os.path.exists(workflow.workspace_path)


def test_deletion_stops_workloads_before_removing_the_workspace(
    app, session, sample_serial_workflow_in_db, kubernetes_workloads
):
    """Delete the producers, then the jobs, and remove the workspace last."""
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, RunStatus.pending)
    calls = mock.Mock()
    for name, function in kubernetes_workloads.items():
        calls.attach_mock(function, name)
    with mock.patch(
        "reana_workflow_controller.rest.utils.requires_dask", return_value=True
    ), mock.patch(
        "reana_workflow_controller.rest.utils.delete_dask_cluster"
    ) as delete_dask_cluster, mock.patch(
        "reana_workflow_controller.rest.utils.remove_workflow_workspace",
        side_effect=utils_module.remove_workflow_workspace,
    ) as remove_workspace:
        calls.attach_mock(delete_dask_cluster, "delete_dask_cluster")
        calls.attach_mock(remove_workspace, "remove_workflow_workspace")
        _, status_code = delete_workflow(workflow, workspace=True)
    assert status_code == 200
    assert [call[0] for call in calls.mock_calls] == [
        "delete_session_objects",
        "_delete_workflow_job",
        "delete_dask_cluster",
        "get_workflows_with_running_pods",
        "delete_job_objects",
        "get_workflows_with_running_pods",
        "remove_workflow_workspace",
    ]
    assert kubernetes_workloads["get_workflows_with_running_pods"].call_args_list == [
        mock.call([workflow.id_], "batch"),
        mock.call([workflow.id_], None),
    ]
    assert not os.path.exists(workflow.workspace_path)


@pytest.mark.parametrize("runtime", ["batch", None])
def test_deletion_keeps_the_workspace_while_pods_run(
    app, session, sample_serial_workflow_in_db, kubernetes_workloads, runtime
):
    """Answer 500 while pods run, and complete the deletion on a retry."""
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, RunStatus.pending)
    usage = _store_workspace_files(workflow)
    running_pods = kubernetes_workloads["get_workflows_with_running_pods"]
    running_pods.side_effect = lambda ids, kind: (
        {str(workflow.id_)} if kind == runtime else set()
    )
    with mock.patch(
        "reana_workflow_controller.rest.utils.WORKFLOW_DELETION_POD_TIMEOUT", 0
    ):
        _, status_code = delete_workflow(workflow, workspace=True)
    assert status_code == 500
    assert _stored_workflow_start(workflow.id_).status == "deleted"
    assert os.path.exists(workflow.workspace_path)
    assert _stored_disk_usage(workflow) == (usage, usage)
    # The jobs that a running batch pod could still create are deleted later.
    assert kubernetes_workloads["delete_job_objects"].called == (runtime is None)

    running_pods.side_effect = None
    _, status_code = delete_workflow(workflow, workspace=True)
    assert status_code == 200
    kubernetes_workloads["delete_job_objects"].assert_called_with(workflow.id_)
    assert not os.path.exists(workflow.workspace_path)
    assert _stored_disk_usage(workflow) == (0, 0)


def test_deletion_waits_for_pods_to_end(
    app, session, sample_serial_workflow_in_db, kubernetes_workloads
):
    """Remove the workspace once the pods end, within the time limit."""
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, RunStatus.pending)
    kubernetes_workloads["get_workflows_with_running_pods"].side_effect = [
        {str(workflow.id_)},
        set(),
        {str(workflow.id_)},
        set(),
    ]
    with mock.patch("reana_workflow_controller.rest.utils.time.sleep") as sleep:
        _, status_code = delete_workflow(workflow, workspace=True)
    assert status_code == 200
    assert sleep.call_count == 2
    assert not os.path.exists(workflow.workspace_path)


CLEANUP_OPERATIONS = (
    "delete_session_objects",
    "_delete_session_rows",
    "_delete_workflow_job",
    "delete_dask_cluster",
    "delete_job_objects",
)


@pytest.mark.parametrize(
    "failing, skipped",
    [
        ("delete_session_objects", {"_delete_session_rows"}),
        ("_delete_session_rows", set()),
        ("_delete_workflow_job", {"delete_job_objects"}),
        ("delete_dask_cluster", set()),
        ("get_workflows_with_running_pods", {"delete_job_objects"}),
        ("delete_job_objects", set()),
    ],
)
def test_failed_workload_deletion_keeps_the_workspace(
    app, session, sample_serial_workflow_in_db, kubernetes_workloads, failing, skipped
):
    """Answer 500 and keep the workspace when a workload cannot be deleted.

    Attempt the other cleanup operations all the same, deleting the jobs only
    once the batch pods have ended.
    """
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, RunStatus.pending)
    error = (
        OperationalError("DELETE", {}, Exception("down"))
        if failing == "_delete_session_rows"
        else ApiException(status=500, reason="Internal Server Error")
    )
    with mock.patch(
        "reana_workflow_controller.rest.utils.requires_dask", return_value=True
    ), mock.patch(
        "reana_workflow_controller.rest.utils.delete_dask_cluster"
    ) as delete_dask_cluster, mock.patch(
        "reana_workflow_controller.rest.utils._delete_session_rows"
    ) as delete_session_rows:
        operations = dict(
            kubernetes_workloads,
            delete_dask_cluster=delete_dask_cluster,
            _delete_session_rows=delete_session_rows,
        )
        operations[failing].side_effect = error
        response, status_code = delete_workflow(workflow, workspace=True)
    assert status_code == 500
    assert (
        "could not be deleted completely" in json.loads(response.get_data())["message"]
    )
    assert {name for name in CLEANUP_OPERATIONS if operations[name].called} == (
        set(CLEANUP_OPERATIONS) - skipped
    )
    assert _stored_workflow_start(workflow.id_).status == "deleted"
    assert os.path.exists(workflow.workspace_path)


def test_failed_cleanup_of_one_run_continues_with_the_others(
    app, session, sample_serial_workflow_in_db, kubernetes_workloads
):
    """Clean up after every run of a name, even if one cleanup fails."""
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, RunStatus.finished)
    other = _restart_of(workflow, RunStatus.finished)
    kubernetes_workloads["delete_session_objects"].side_effect = lambda workflow_id: (
        _raise(ApiException(status=403)) if workflow_id == workflow.id_ else None
    )
    _, status_code = delete_workflow(workflow, all_runs=True, workspace=True)
    assert status_code == 500
    assert sorted(
        call.args[0] for call in kubernetes_workloads["delete_job_objects"].mock_calls
    ) == sorted([workflow.id_, other.id_])
    assert os.path.exists(workflow.workspace_path)


def _raise(error):
    raise error


@pytest.mark.parametrize("deleted_run", ["restart", "workflow"])
def test_deletion_stops_workloads_of_the_runs_whose_workspace_goes(
    app, session, sample_serial_workflow_in_db, kubernetes_workloads, deleted_run
):
    """Stop the workloads of earlier deleted runs, not those of remaining ones."""
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, RunStatus.finished)
    restart = _restart_of(workflow, RunStatus.deleted)
    if deleted_run == "restart":
        delete_workflow(restart, workspace=True)
        stopped = {restart.id_}
    else:
        delete_workflow(workflow, workspace=True)
        stopped = {workflow.id_, restart.id_}
    assert {
        call.args[0]
        for call in kubernetes_workloads["delete_job_objects"].call_args_list
    } == stopped
    assert os.path.exists(workflow.workspace_path) == (deleted_run == "restart")


def test_delete_recursive_wildcard(tmp_shared_volume_path):
    """Test recursive wildcard deletion of files."""
    file_binary_content = b"1,2,3,4\n5,6,7,8"
    size = 0
    directory_path = Path(tmp_shared_volume_path, "rm_files_test")
    pattern = "**/*.csv"
    files_to_remove = ["file1.csv", "subdir/file2.csv"]
    files_to_keep = ["file3.md", "subdir/file4.txt"]
    for file_name in files_to_remove + files_to_keep:
        posix_file_path = Path(directory_path, file_name)
        posix_file_path.parent.mkdir(parents=True, exist_ok=True)
        posix_file_path.touch()
        size = posix_file_path.write_bytes(file_binary_content)
        assert posix_file_path.exists()

    deleted_files = remove_files_recursive_wildcard(directory_path, pattern)

    for file_path in files_to_remove:
        assert not Path(directory_path, file_path).exists()
        assert file_path in deleted_files["deleted"]
        assert deleted_files["deleted"][file_path]["size"] == size
    for file_path in files_to_keep:
        assert Path(directory_path, file_path).exists()
        assert file_path not in deleted_files["deleted"]
    assert not len(deleted_files["failed"])


def test_list_recursive_wildcard(tmp_shared_volume_path):
    """Test recursive wildcard deletion of files."""
    file_binary_content = b"1,2,3,4\n5,6,7,8"
    directory_path = Path(tmp_shared_volume_path, "ls_files_test")
    files_to_list = ["file1.csv", "subdir/file2.csv", "file3.txt", "subdir/file4.txt"]
    posix_path_to_listed_files = []
    for file_name in files_to_list:
        posix_file_path = Path(directory_path, file_name)
        posix_file_path.parent.mkdir(parents=True, exist_ok=True)
        posix_file_path.touch()
        posix_file_path.write_bytes(file_binary_content)
        assert posix_file_path.exists()
        posix_path_to_listed_files.append(posix_file_path)

    listed_files = list_files_recursive_wildcard(directory_path, "**/*.csv")
    listed_files_names = set(file["name"] for file in listed_files)
    assert listed_files_names == set(
        filter(lambda x: x.endswith(".csv"), files_to_list)
    )

    listed_files = list_files_recursive_wildcard(directory_path, "*.txt")
    listed_files_names = set(file["name"] for file in listed_files)
    assert listed_files_names == set(["file3.txt"])


@pytest.mark.parametrize(
    "path, expected",
    [
        ("reana_job.123.filetransfer", True),
        ("reana_job.123.filetransfer/credential.cc", True),
        ("./reana_job.123.filetransfer/credential.cc", True),
        ("output/../reana_job.123.filetransfer/credential.cc", True),
        ("../reana_job.123.filetransfer/credential.cc", True),
        ("output/reana_job.123.filetransfer/result.txt", False),
        ("reana_job.123.filetransfer.txt", False),
        ("result.txt", False),
    ],
)
def test_is_htcondor_file_transfer_path(path, expected):
    """Test recognising internal HTCondor file-transfer paths."""
    assert is_htcondor_file_transfer_path(path) is expected


def test_workspace_file_listings_hide_htcondor_file_transfer_directory(
    tmp_shared_volume_path,
):
    """Test hiding internal HTCondor file-transfer directories from listings."""
    workspace_path = Path(tmp_shared_volume_path, "htcondor-listing-test")
    visible_file = workspace_path / "result.txt"
    internal_file = workspace_path / "reana_job.123.filetransfer" / "credential.cc"
    nested_file = (
        workspace_path / "output" / "reana_job.123.filetransfer" / "user-result.txt"
    )
    for path in (visible_file, internal_file, nested_file):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(path.name)

    listed_files = list_directory_files(workspace_path)
    listed_names = {file_["name"] for file_ in listed_files}
    assert listed_names == {
        "result.txt",
        "output/reana_job.123.filetransfer/user-result.txt",
    }

    listed_files = list_files_recursive_wildcard(workspace_path, "**/*")
    listed_names = {file_["name"] for file_ in listed_files}
    assert listed_names == {
        "output",
        "output/reana_job.123.filetransfer",
        "output/reana_job.123.filetransfer/user-result.txt",
        "result.txt",
    }


def test_workspace_downloads_hide_htcondor_file_transfer_directory(
    app, tmp_shared_volume_path
):
    """Test excluding internal HTCondor file-transfer files from downloads."""
    workspace_path = Path(tmp_shared_volume_path, "htcondor-download-test")
    files = {
        "first.txt": b"first result",
        "second.txt": b"second result",
        "reana_job.123.filetransfer/credential.cc": b"kerberos credential",
    }
    for file_name, contents in files.items():
        path = workspace_path / file_name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)

    with app.test_request_context("/?preview=false"):
        response = download_files_recursive_wildcard("workflow.1", workspace_path, "")
        response.direct_passthrough = False
        with ZipFile(io.BytesIO(response.get_data())) as archive:
            assert set(archive.namelist()) == {"first.txt", "second.txt"}

        response = download_files_recursive_wildcard(
            "workflow.1", workspace_path, "**/*"
        )
        response.direct_passthrough = False
        with ZipFile(io.BytesIO(response.get_data())) as archive:
            assert set(archive.namelist()) == {"first.txt", "second.txt"}

        with pytest.raises(NotFound):
            download_files_recursive_wildcard(
                "workflow.1",
                workspace_path,
                "reana_job.123.filetransfer/credential.cc",
            )


@pytest.mark.parametrize("contents", ["empty", "empty-subdirectory", "staging-only"])
@pytest.mark.parametrize("pattern", ["", "**/*"])
def test_workspace_downloads_reject_empty_results(app, tmp_path, contents, pattern):
    """Reject downloads that contain no visible files after filtering."""
    if contents == "empty-subdirectory":
        (tmp_path / "output").mkdir()
    elif contents == "staging-only":
        staging = tmp_path / "reana_job.123.filetransfer"
        staging.mkdir()
        (staging / "credential.cc").write_text("credential")

    with app.test_request_context("/?preview=false"), pytest.raises(NotFound):
        download_files_recursive_wildcard("workflow.1", tmp_path, pattern)


def test_workspace_zip_download_is_streamed(app, tmp_path, monkeypatch):
    """Stream zip downloads file by file instead of building them in memory."""
    chunk_size = 256 * 1024
    monkeypatch.setattr(
        "reana_workflow_controller.rest.utils.WORKSPACE_DOWNLOAD_CHUNK_SIZE",
        chunk_size,
        raising=False,
    )
    files = {
        "results/large.bin": os.urandom(4 * 1024 * 1024),
        "results/small.txt": b"small result",
        "results/empty.txt": b"",
    }
    for name, contents in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(contents)
    open_file = reana_workspace.open_file
    opened = []

    def recording_open_file(workspace_path, path, *args, **kwargs):
        opened.append(str(path))
        return open_file(workspace_path, path, *args, **kwargs)

    with app.test_request_context("/?preview=false"), mock.patch.object(
        reana_workspace, "open_file", side_effect=recording_open_file
    ):
        response = download_files_recursive_wildcard(
            "workflow.1", str(tmp_path), "results"
        )
        assert response.mimetype == "application/zip"
        assert response.headers["Content-Disposition"].startswith(
            "attachment; filename=download_workflow.1_results_"
        )
        # Every file is checked once before the response starts.
        assert sorted(opened) == sorted(files)
        opened.clear()
        pieces = iter(response.response)
        first_piece = next(piece for piece in pieces if piece)
        # The first piece is streamed before the other files are opened again.
        assert len(opened) == 1
        remaining_pieces = [piece for piece in pieces if piece]
        archive_bytes = first_piece + b"".join(remaining_pieces)

    # The large file goes out in pieces of about the configured chunk size.
    assert len(remaining_pieces) >= len(files["results/large.bin"]) // chunk_size
    assert max(len(piece) for piece in remaining_pieces) < 2 * chunk_size

    assert sorted(opened) == sorted(files)
    with ZipFile(io.BytesIO(archive_bytes)) as archive:
        assert archive.testzip() is None
        for name, contents in files.items():
            assert archive.read(name) == contents


@pytest.mark.parametrize("pattern", ["results", "results/*"])
def test_workspace_zip_download_file_limit(app, tmp_path, monkeypatch, pattern):
    """Refuse zip downloads with too many files before the response starts."""
    monkeypatch.setattr(
        "reana_workflow_controller.rest.utils.WORKSPACE_DOWNLOAD_MAX_FILES", 2
    )
    (tmp_path / "results").mkdir()
    for index in range(2):
        (tmp_path / "results" / f"{index}.txt").write_text(str(index))

    with app.test_request_context("/?preview=false"):
        response = download_files_recursive_wildcard(
            "workflow.1", str(tmp_path), pattern
        )
        archive_bytes = b"".join(response.response)
        with ZipFile(io.BytesIO(archive_bytes)) as archive:
            assert len(archive.namelist()) == 2

        (tmp_path / "results" / "2.txt").write_text("2")
        with pytest.raises(REANAWorkspaceError, match="more than 2 files"):
            download_files_recursive_wildcard("workflow.1", str(tmp_path), pattern)


class _CountingScandir:
    """Wrap ``os.scandir()``, recording the entries listed and open listings."""

    scandir = os.scandir
    listed = []
    open_listings = 0
    max_open_listings = 0
    on_entry = None

    def __init__(self, path):
        self._entries = self.scandir(path)
        cls = type(self)
        cls.open_listings += 1
        cls.max_open_listings = max(cls.max_open_listings, cls.open_listings)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()

    def __iter__(self):
        return self

    def __next__(self):
        entry = next(self._entries)
        type(self).listed.append(entry.name)
        if type(self).on_entry:
            type(self).on_entry(entry)
        return entry

    def close(self):
        if self._entries is not None:
            self._entries.close()
            self._entries = None
            type(self).open_listings -= 1


@pytest.fixture
def counting_scandir(monkeypatch):
    """Count the directory entries listed by the download helpers."""
    counting = type("CountingScandir", (_CountingScandir,), {"listed": []})
    monkeypatch.setattr("reana_workflow_controller.rest.utils.os.scandir", counting)
    return counting


def test_workspace_zip_download_stops_listing_at_file_limit(
    app, tmp_path, monkeypatch, counting_scandir
):
    """Stop listing a directory at the first file over the limit."""
    monkeypatch.setattr(
        "reana_workflow_controller.rest.utils.WORKSPACE_DOWNLOAD_MAX_FILES", 2
    )
    (tmp_path / "results").mkdir()
    for index in range(5):
        (tmp_path / "results" / f"{index}.txt").write_text(str(index))

    with app.test_request_context("/?preview=false"), pytest.raises(
        REANAWorkspaceError, match="more than 2 files"
    ):
        download_files_recursive_wildcard("workflow.1", str(tmp_path), "results")
    assert len(counting_scandir.listed) == 3
    assert counting_scandir.open_listings == 0


def test_workspace_zip_download_lists_depth_first(app, tmp_path, counting_scandir):
    """Keep one open listing per level, however many directories there are."""
    results = tmp_path / "results"
    for index in range(50):
        (results / f"empty-{index}").mkdir(parents=True)
    (results / "a" / "b" / "c").mkdir(parents=True)
    (results / "a" / "b" / "c" / "deep.txt").write_text("deep")
    (results / "top.txt").write_text("top")

    with app.test_request_context("/?preview=false"):
        response = download_files_recursive_wildcard(
            "workflow.1", str(tmp_path), "results"
        )
        archive_bytes = b"".join(response.response)
    with ZipFile(io.BytesIO(archive_bytes)) as archive:
        assert sorted(archive.namelist()) == [
            "results/a/b/c/deep.txt",
            "results/top.txt",
        ]
    # One listing for each of results, a, b and c at most.
    assert counting_scandir.max_open_listings <= 4
    assert counting_scandir.open_listings == 0


def test_workspace_zip_download_refuses_swapped_directory(
    app, tmp_path, counting_scandir
):
    """Refuse a directory replaced by a symbolic link while being listed."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    workspace_path = tmp_path / "workspace"
    (workspace_path / "results" / "sub").mkdir(parents=True)
    (workspace_path / "results" / "sub" / "result.txt").write_text("result")

    def swap(entry):
        if entry.name == "sub":
            sub = workspace_path / "results" / "sub"
            sub.rename(workspace_path / "results" / "moved")
            sub.symlink_to(outside)

    counting_scandir.on_entry = staticmethod(swap)
    with app.test_request_context("/?preview=false"), pytest.raises(
        REANAWorkspaceError, match="sub"
    ):
        download_files_recursive_wildcard("workflow.1", str(workspace_path), "results")
    assert "secret.txt" not in counting_scandir.listed
    assert counting_scandir.open_listings == 0


@pytest.mark.parametrize("failing_listing", [1, 2])
def test_workspace_zip_download_closes_directory_on_listing_error(
    app, tmp_path, monkeypatch, failing_listing
):
    """Close a directory descriptor whose listing cannot be started."""
    (tmp_path / "results" / "sub").mkdir(parents=True)
    (tmp_path / "results" / "sub" / "result.txt").write_text("result")
    scandir = os.scandir
    descriptors = []

    def failing_scandir(directory_fd):
        descriptors.append(directory_fd)
        if len(descriptors) == failing_listing:
            raise OSError(errno.EMFILE, "Too many open files")
        return scandir(directory_fd)

    monkeypatch.setattr(
        "reana_workflow_controller.rest.utils.os.scandir", failing_scandir
    )
    with app.test_request_context("/?preview=false"), pytest.raises(OSError):
        download_files_recursive_wildcard("workflow.1", str(tmp_path), "results")
    for directory_fd in descriptors:
        with pytest.raises(OSError):
            os.fstat(directory_fd)


def test_workspace_zip_download_refuses_linked_directory(app, tmp_path):
    """Refuse a requested directory that is a symbolic link."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    workspace_path = tmp_path / "workspace"
    workspace_path.mkdir()
    (workspace_path / "results").symlink_to(outside)

    with app.test_request_context("/?preview=false"), pytest.raises(
        REANAWorkspaceError
    ):
        download_files_recursive_wildcard("workflow.1", str(workspace_path), "results")


def test_workspace_zip_download_stops_matching_at_file_limit(
    app, tmp_path, monkeypatch
):
    """Request at most one match over the limit from the pattern matching."""
    monkeypatch.setattr(
        "reana_workflow_controller.rest.utils.WORKSPACE_DOWNLOAD_MAX_FILES", 2
    )
    for index in range(5):
        (tmp_path / f"{index}.txt").write_text(str(index))
    glob = reana_workspace.glob
    matched = []

    def counting_glob(*args, **kwargs):
        for path in glob(*args, **kwargs):
            matched.append(path)
            yield path

    monkeypatch.setattr(reana_workspace, "glob", counting_glob)
    with app.test_request_context("/?preview=false"), pytest.raises(
        REANAWorkspaceError, match="more than 2 files"
    ):
        download_files_recursive_wildcard("workflow.1", str(tmp_path), "*.txt")
    assert len(matched) == 3


@pytest.fixture
def workspace_diff_workflows(tmp_path):
    """Create two empty workspaces for filesystem comparisons."""
    workflows = []
    for run_number in (1, 2):
        workspace_path = tmp_path / str(run_number)
        workspace_path.mkdir()
        workflows.append(
            SimpleNamespace(
                workspace_path=str(workspace_path),
                name="workflow",
                run_number=run_number,
            )
        )
    return workflows


def _get_workspace_roots(workflows):
    """Return the workspace directories of the compared workflows."""
    return [Path(workflow.workspace_path) for workflow in workflows]


def _get_complete_workspace_diff(*args, **kwargs):
    """Return the differences of a workspace comparison expected to be complete."""
    workspace_diff = get_workspace_diff(*args, **kwargs)
    assert workspace_diff.warnings == []
    return workspace_diff.listing


@pytest.mark.parametrize("brief", [False, True])
def test_workspace_diff_reports_differences(workspace_diff_workflows, brief):
    """Report differences in the format of ``diff -r``."""
    for run_number, root in enumerate(
        _get_workspace_roots(workspace_diff_workflows), 1
    ):
        (root / "same.txt").write_text("same\n")
        (root / "text.txt").write_text(f"line 1\nline {run_number}\nline 3\n")
        (root / "binary.dat").write_bytes(b"\0" + bytes([run_number]))
        nested = root / "output" / "reana_job.123.filetransfer"
        nested.mkdir(parents=True)
        (nested / "result.txt").write_text(f"result {run_number}\n")
        (root / "same-link").symlink_to("same.txt")
        (root / "link").symlink_to("same.txt" if run_number == 1 else "text.txt")
        staging = root / "reana_job.123.filetransfer"
        staging.mkdir()
        (staging / "credential.cc").write_text(f"internal {run_number}\n")
        (root / "reana_job.file.filetransfer").write_text(f"internal {run_number}\n")
        if run_number == 1:
            (root / "only-left.txt").write_text("one-sided result\n")
            (root / "different-type").write_text("regular file\n")
            (root / "empty-vs-directory").write_text("")
            (root / "link-vs-file").symlink_to("same.txt")
            os.mkfifo(root / "fifo-vs-file")
        else:
            (root / "only-right").mkdir()
            (root / "only-right" / "inside.txt").write_text("not listed\n")
            (root / "different-type").mkdir()
            (root / "empty-vs-directory").mkdir()
            (root / "link-vs-file").write_text("same\n")
            (root / "fifo-vs-file").write_text("regular file\n")

    actual = _get_complete_workspace_diff(
        *workspace_diff_workflows, brief=brief, context_lines=2
    )

    result = "workflow.{}/output/reana_job.123.filetransfer/result.txt"
    expected = [
        ("Files" if brief else "Binary files")
        + " workflow.1/binary.dat and workflow.2/binary.dat differ",
        "File workflow.1/different-type is a regular file"
        " while file workflow.2/different-type is a directory",
        "File workflow.1/empty-vs-directory is a regular empty file"
        " while file workflow.2/empty-vs-directory is a directory",
        "File workflow.1/fifo-vs-file is a fifo"
        " while file workflow.2/fifo-vs-file is a regular file",
        "Symbolic links workflow.1/link and workflow.2/link differ",
        "File workflow.1/link-vs-file is a symbolic link"
        " while file workflow.2/link-vs-file is a regular file",
        "Only in workflow.1: only-left.txt",
        "Only in workflow.2: only-right",
    ]
    if brief:
        expected += [
            f"Files {result.format(1)} and {result.format(2)} differ",
            "Files workflow.1/text.txt and workflow.2/text.txt differ",
        ]
    else:
        expected += [
            f"diff '--unified=2' -r {result.format(1)} {result.format(2)}",
            f"--- {result.format(1)}",
            f"+++ {result.format(2)}",
            "@@ -1 +1 @@",
            "-result 1",
            "+result 2",
            "diff '--unified=2' -r workflow.1/text.txt workflow.2/text.txt",
            "--- workflow.1/text.txt",
            "+++ workflow.2/text.txt",
            "@@ -1,3 +1,3 @@",
            " line 1",
            "-line 1",
            "+line 2",
            " line 3",
        ]
    assert actual == "\n".join(expected) + "\n"


@pytest.mark.parametrize("brief", [False, True])
def test_workspace_diff_does_not_follow_symbolic_links(
    workspace_diff_workflows, tmp_path, brief
):
    """Compare symbolic links as links, without reading what they point to."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "outside.txt").write_text("outside content\n")
    root_a, root_b = _get_workspace_roots(workspace_diff_workflows)
    (root_a / "file").symlink_to(outside / "outside.txt")
    (root_b / "file").write_text("other content\n")
    (root_a / "directory").symlink_to(outside)
    (root_b / "directory").mkdir()
    (root_b / "directory" / "outside.txt").write_text("other content\n")

    actual = _get_complete_workspace_diff(
        *workspace_diff_workflows, brief=brief, context_lines=2
    )

    assert actual == (
        "File workflow.1/directory is a symbolic link"
        " while file workflow.2/directory is a directory\n"
        "File workflow.1/file is a symbolic link"
        " while file workflow.2/file is a regular file\n"
    )


def test_workspace_diff_warns_about_files_replaced_by_links(
    workspace_diff_workflows, tmp_path, monkeypatch
):
    """Warn about a file that becomes a symbolic link during the comparison."""
    outside = tmp_path / "outside.txt"
    outside.write_text("outside content\n")
    root_a, root_b = _get_workspace_roots(workspace_diff_workflows)
    (root_a / "changed").symlink_to(outside)
    (root_b / "changed").write_text("other content\n")
    original_lstat = os.lstat

    def lstat_before_change(path, *, dir_fd=None):
        entry_stat = original_lstat(path, dir_fd=dir_fd)
        if path == "changed":
            return os.stat_result((stat.S_IFREG | 0o644,) + tuple(entry_stat)[1:])
        return entry_stat

    monkeypatch.setattr(os, "lstat", lstat_before_change)

    assert get_workspace_diff(*workspace_diff_workflows) == WorkspaceDiff(
        "",
        [
            "Cannot compare workflow.1/changed and workflow.2/changed, as they"
            " changed during the comparison."
        ],
    )


def test_workspace_diff_shows_text_that_is_not_utf8(workspace_diff_workflows):
    """Show line differences of files that are not valid UTF-8."""
    for run_number, root in enumerate(
        _get_workspace_roots(workspace_diff_workflows), 1
    ):
        (root / "latin1.txt").write_bytes(b"caf\xe9 %d\n" % run_number)

    actual = _get_complete_workspace_diff(*workspace_diff_workflows, context_lines=0)

    assert actual.endswith("-caf� 1\n+caf� 2\n")


def test_workspace_diff_limits_file_size(workspace_diff_workflows, monkeypatch):
    """Only say whether files above the size limit differ."""
    monkeypatch.setattr(
        "reana_workflow_controller.rest.utils.WORKSPACE_DIFF_MAX_FILE_SIZE", 4
    )
    for run_number, root in enumerate(
        _get_workspace_roots(workspace_diff_workflows), 1
    ):
        (root / "large.txt").write_text(f"large {run_number}\n")

    assert (
        _get_complete_workspace_diff(*workspace_diff_workflows)
        == "Files workflow.1/large.txt and workflow.2/large.txt differ\n"
    )


def test_workspace_diff_limits_entries(workspace_diff_workflows, monkeypatch):
    """Stop before a directory whose entries would exceed the entry limit."""
    monkeypatch.setattr(
        "reana_workflow_controller.rest.utils.WORKSPACE_DIFF_MAX_ENTRIES", 3
    )
    root_a, root_b = _get_workspace_roots(workspace_diff_workflows)
    (root_a / "a.txt").write_text("only left\n")
    for root in (root_a, root_b):
        (root / "sub").mkdir()
        (root / "sub" / "same.txt").write_text("same\n")
    (root_a / "sub" / "x.txt").write_text("only left\n")

    assert get_workspace_diff(*workspace_diff_workflows) == WorkspaceDiff(
        "Only in workflow.1: a.txt\n",
        [
            "The workspace comparison stops here, as the workspaces have more than"
            " 3 entries."
        ],
    )


def test_workspace_diff_lists_directories_within_entry_limit(
    workspace_diff_workflows, monkeypatch
):
    """Stop listing a directory as soon as it exceeds the entry limit.

    The workspaces are not compared at all when their top directories exceed it.
    """
    monkeypatch.setattr(
        "reana_workflow_controller.rest.utils.WORKSPACE_DIFF_MAX_ENTRIES", 2
    )
    for root in _get_workspace_roots(workspace_diff_workflows):
        for index in range(40):
            (root / f"file-{index}.txt").write_text("same\n")
    original_scandir = os.scandir
    listed_names = []

    class CountingScandir:
        def __init__(self, directory_fd):
            self.entries = original_scandir(directory_fd)

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            self.entries.close()

        def __iter__(self):
            for entry in self.entries:
                listed_names.append(entry.name)
                yield entry

    monkeypatch.setattr(os, "scandir", CountingScandir)

    assert get_workspace_diff(*workspace_diff_workflows) == WorkspaceDiff(
        None,
        [
            "The workspace comparison stops here, as the workspaces have more than"
            " 2 entries."
        ],
    )
    assert len(listed_names) <= 3


def test_workspace_diff_limits_directory_depth(workspace_diff_workflows, monkeypatch):
    """Do not descend into directories nested deeper than the depth limit."""
    monkeypatch.setattr(
        "reana_workflow_controller.rest.utils.WORKSPACE_DIFF_MAX_DEPTH", 2
    )
    for run_number, root in enumerate(
        _get_workspace_roots(workspace_diff_workflows), 1
    ):
        nested = root / "a" / "b" / "c"
        nested.mkdir(parents=True)
        (nested / "deep.txt").write_text(f"deep {run_number}\n")
        (root / "a" / "b" / "shallow.txt").write_text(f"shallow {run_number}\n")

    assert get_workspace_diff(*workspace_diff_workflows, brief=True) == WorkspaceDiff(
        "Files workflow.1/a/b/shallow.txt and workflow.2/a/b/shallow.txt differ\n",
        [
            "Directories workflow.1/a/b/c and workflow.2/a/b/c are not compared,"
            " as they are nested more than 2 levels deep."
        ],
    )


def test_workspace_diff_says_one_level_in_the_singular(
    workspace_diff_workflows, monkeypatch
):
    """Say "level" for a depth limit of one."""
    monkeypatch.setattr(utils_module, "WORKSPACE_DIFF_MAX_DEPTH", 1)
    for root in _get_workspace_roots(workspace_diff_workflows):
        (root / "a" / "b").mkdir(parents=True)

    assert get_workspace_diff(*workspace_diff_workflows).warnings == [
        "Directories workflow.1/a/b and workflow.2/a/b are not compared, as they"
        " are nested more than 1 level deep."
    ]


def test_workspace_diff_descends_to_the_largest_depth_limit(
    workspace_diff_workflows, monkeypatch
):
    """Descend to the largest configurable depth within the recursion limit."""
    monkeypatch.setattr(utils_module, "WORKSPACE_DIFF_MAX_DEPTH", 200)
    for root in _get_workspace_roots(workspace_diff_workflows):
        directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for _ in range(202):
                os.mkdir("d", dir_fd=directory_fd)
                next_fd = os.open(
                    "d", os.O_RDONLY | os.O_DIRECTORY, dir_fd=directory_fd
                )
                os.close(directory_fd)
                directory_fd = next_fd
        finally:
            os.close(directory_fd)

    actual = get_workspace_diff(*workspace_diff_workflows)

    assert actual.listing == ""
    assert len(actual.warnings) == 1
    assert actual.warnings[0].endswith(
        " are not compared, as they are nested more than 200 levels deep."
    )


@pytest.mark.parametrize("word", ["line", "\u00e9" * 10])
@pytest.mark.parametrize("brief", [False, True])
def test_workspace_diff_limits_output_size(
    workspace_diff_workflows, monkeypatch, brief, word
):
    """End the output at the size limit in bytes, after a complete line."""
    monkeypatch.setattr(
        "reana_workflow_controller.rest.utils.WORKSPACE_DIFF_MAX_OUTPUT_SIZE", 400
    )
    for run_number, root in enumerate(
        _get_workspace_roots(workspace_diff_workflows), 1
    ):
        (root / "long.txt").write_text(
            "".join(f"{word} {line} of run {run_number}\n" for line in range(1000))
        )
    (_get_workspace_roots(workspace_diff_workflows)[0] / "z.txt").write_text("z\n")

    actual = get_workspace_diff(*workspace_diff_workflows, brief=brief)

    if brief:
        assert actual == WorkspaceDiff(
            "Files workflow.1/long.txt and workflow.2/long.txt differ\n"
            "Only in workflow.1: z.txt\n",
            [],
        )
    else:
        assert actual.listing.startswith(
            "diff '--unified=5' -r workflow.1/long.txt workflow.2/long.txt\n"
        )
        assert actual.listing.endswith("\n")
        assert len(actual.listing.encode()) <= 400
        assert "\ufffd" not in actual.listing
        assert actual.warnings == [
            "The workspace comparison output ends here, as it exceeds 400 bytes."
        ]


def test_workspace_diff_ends_output_within_cut_diff_output(
    workspace_diff_workflows, monkeypatch
):
    """Write no other message when the output of diff is cut at the limit."""
    monkeypatch.setattr(
        "reana_workflow_controller.rest.utils.WORKSPACE_DIFF_MAX_OUTPUT_SIZE", 64
    )
    for run_number, root in enumerate(
        _get_workspace_roots(workspace_diff_workflows), 1
    ):
        (root / "binary.dat").write_bytes(b"\0" + bytes([run_number]))

    assert get_workspace_diff(*workspace_diff_workflows) == WorkspaceDiff(
        "", ["The workspace comparison output ends here, as it exceeds 64 bytes."]
    )


def test_workspace_diff_reads_files_completely(workspace_diff_workflows, monkeypatch):
    """Find identical files identical when reads return fewer bytes than asked."""
    monkeypatch.setattr(
        "reana_workflow_controller.rest.utils.WORKSPACE_DIFF_READ_SIZE", 8
    )
    for root in _get_workspace_roots(workspace_diff_workflows):
        (root / "same.txt").write_text("identical content\n")
    original_read = os.read
    short_read_fds = []

    def read_with_short_reads(fd, size):
        if size <= 8:
            if not short_read_fds:
                short_read_fds.append(fd)
            if fd == short_read_fds[0]:
                size = min(size, 3)
        return original_read(fd, size)

    monkeypatch.setattr(os, "read", read_with_short_reads)

    assert _get_complete_workspace_diff(*workspace_diff_workflows, brief=True) == ""


def test_workspace_diff_warns_when_diff_finds_no_differences(
    workspace_diff_workflows, monkeypatch
):
    """Warn about files found different first and identical by diff later."""
    for root in _get_workspace_roots(workspace_diff_workflows):
        (root / "same.txt").write_text("same\n")
    monkeypatch.setattr(
        "reana_workflow_controller.rest.utils._have_same_content",
        lambda file_fds: False,
    )

    assert get_workspace_diff(*workspace_diff_workflows) == WorkspaceDiff(
        "",
        [
            "Cannot compare workflow.1/same.txt and workflow.2/same.txt, as they"
            " changed during the comparison."
        ],
    )


def test_workspace_diff_runs_diff_in_c_locale(workspace_diff_workflows, monkeypatch):
    """Run diff with English messages whatever the locale of the controller."""
    for run_number, root in enumerate(
        _get_workspace_roots(workspace_diff_workflows), 1
    ):
        (root / "text.txt").write_text(f"text {run_number}\n")
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    original_popen = subprocess.Popen
    popen_kwargs = {}

    def record_popen(*args, **kwargs):
        popen_kwargs.update(kwargs)
        return original_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", record_popen)

    assert _get_complete_workspace_diff(*workspace_diff_workflows).startswith(
        "diff '--unified=5' -r workflow.1/text.txt workflow.2/text.txt\n"
    )
    assert popen_kwargs["env"]["LC_ALL"] == "C"


@pytest.mark.parametrize("context_lines", ["-1", "many", None])
def test_workspace_diff_requires_valid_context_lines(
    workspace_diff_workflows, context_lines
):
    """Refuse context line numbers that are not non-negative integers."""
    with pytest.raises(ValueError, match="context lines"):
        get_workspace_diff(*workspace_diff_workflows, context_lines=context_lines)
    for run_number, root in enumerate(
        _get_workspace_roots(workspace_diff_workflows), 1
    ):
        (root / "text.txt").write_text(f"text {run_number}\n")
    assert (
        _get_complete_workspace_diff(
            *workspace_diff_workflows, brief=True, context_lines=context_lines
        )
        == "Files workflow.1/text.txt and workflow.2/text.txt differ\n"
    )


@pytest.mark.parametrize("brief", [False, True])
def test_workspace_diff_reports_unreadable_entries(
    workspace_diff_workflows, monkeypatch, brief
):
    """Warn about entries that cannot be read instead of treating them as equal."""
    for root in _get_workspace_roots(workspace_diff_workflows):
        (root / "file.txt").write_text("same size 1\n")
        (root / "sub").mkdir()
    (_get_workspace_roots(workspace_diff_workflows)[1] / "file.txt").write_text(
        "same size 2\n"
    )

    def unreadable_file(file_fds):
        raise OSError(errno.EIO, "Input/output error")

    original_list = utils_module._list_workspace_directory

    def unreadable_subdirectory(directory_fd, limit, top_level):
        if not top_level:
            raise PermissionError(errno.EACCES, "Permission denied")
        return original_list(directory_fd, limit, top_level)

    monkeypatch.setattr(utils_module, "_have_same_content", unreadable_file)
    monkeypatch.setattr(
        utils_module, "_list_workspace_directory", unreadable_subdirectory
    )

    assert get_workspace_diff(*workspace_diff_workflows, brief=brief) == WorkspaceDiff(
        "",
        [
            "Cannot compare workflow.1/file.txt and workflow.2/file.txt:"
            " Input/output error.",
            "Cannot compare workflow.1/sub and workflow.2/sub: Permission denied.",
        ],
    )


def test_workspace_diff_escapes_line_breaks_in_names(workspace_diff_workflows):
    """Keep every message on one line, whatever the file names contain."""
    root_a, root_b = _get_workspace_roots(workspace_diff_workflows)
    for run_number, root in enumerate((root_a, root_b), 1):
        (root / "result.txt\n").write_text(f"result {run_number}\n")
    (root_a / "a\n+fake\u2028line").write_text("only left\n")

    actual = _get_complete_workspace_diff(*workspace_diff_workflows, context_lines=0)

    assert actual == (
        "Only in workflow.1: a\\n+fake\\u2028line\n"
        "diff '--unified=0' -r workflow.1/result.txt\\n workflow.2/result.txt\\n\n"
        "--- workflow.1/result.txt\\n\n"
        "+++ workflow.2/result.txt\\n\n"
        "@@ -1 +1 @@\n"
        "-result 1\n"
        "+result 2\n"
    )
    assert all(actual.splitlines())


def test_workspace_diff_shows_distinct_names_distinctly(workspace_diff_workflows):
    """Show a name with a line break and one with a backslash differently."""
    root_a, _ = _get_workspace_roots(workspace_diff_workflows)
    (root_a / "x\n").write_text("line break\n")
    (root_a / "x\\n").write_text("backslash\n")

    assert _get_complete_workspace_diff(*workspace_diff_workflows) == (
        "Only in workflow.1: x\\n\n" "Only in workflow.1: x\\\\n\n"
    )


def test_workspace_diff_reports_missing_diff_command(
    workspace_diff_workflows, monkeypatch
):
    """Report that ``diff`` cannot run instead of hiding the differences."""
    for run_number, root in enumerate(
        _get_workspace_roots(workspace_diff_workflows), 1
    ):
        (root / "text.txt").write_text(f"text {run_number}\n")

    def missing_command(*args, **kwargs):
        raise FileNotFoundError("diff")

    monkeypatch.setattr(subprocess, "Popen", missing_command)

    with pytest.raises(RuntimeError, match="Cannot compare files with diff"):
        get_workspace_diff(*workspace_diff_workflows)


def test_workspace_diff_warns_about_missing_workspaces(workspace_diff_workflows):
    """Compare nothing, and name every workspace that does not exist."""
    for root in _get_workspace_roots(workspace_diff_workflows):
        root.rmdir()

    assert get_workspace_diff(*workspace_diff_workflows) == WorkspaceDiff(
        None,
        [
            "Workspace of workflow.1 does not exist.",
            "Workspace of workflow.2 does not exist.",
        ],
    )


def test_workspace_diff_warns_about_workspaces_that_cannot_be_opened(
    workspace_diff_workflows, monkeypatch
):
    """Compare nothing when a workspace cannot be opened."""
    root_b = str(_get_workspace_roots(workspace_diff_workflows)[1])
    original_open = os.open

    def open_refusing_workspace(path, *args, **kwargs):
        if path == root_b:
            raise PermissionError(errno.EACCES, "Permission denied")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_refusing_workspace)

    assert get_workspace_diff(*workspace_diff_workflows) == WorkspaceDiff(
        None, ["Cannot open the workspace of workflow.2: Permission denied."]
    )


def test_workspace_diff_warns_about_workspaces_that_cannot_be_listed(
    workspace_diff_workflows, monkeypatch
):
    """Compare nothing when a workspace cannot be listed."""

    def unlistable_workspace(directory_fd, limit, top_level):
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(utils_module, "_list_workspace_directory", unlistable_workspace)

    assert get_workspace_diff(*workspace_diff_workflows) == WorkspaceDiff(
        None, ["Cannot list the workspace of workflow.1: Input/output error."]
    )


def test_workspace_diff_warns_about_entries_that_disappear(
    workspace_diff_workflows, monkeypatch
):
    """Warn about an entry that disappears after the directories are listed."""
    for root in _get_workspace_roots(workspace_diff_workflows):
        (root / "gone.txt").write_text("same\n")
    original_lstat = os.lstat

    def lstat_after_removal(path, *, dir_fd=None):
        if path == "gone.txt":
            raise FileNotFoundError(errno.ENOENT, "No such file or directory")
        return original_lstat(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "lstat", lstat_after_removal)

    assert get_workspace_diff(*workspace_diff_workflows) == WorkspaceDiff(
        "",
        [
            "Cannot compare workflow.1/gone.txt and workflow.2/gone.txt, as they"
            " changed during the comparison."
        ],
    )


def test_workspace_diff_warns_about_files_replaced_by_other_files(
    workspace_diff_workflows, monkeypatch
):
    """Warn about a regular file replaced by another one before it is opened."""
    for root in _get_workspace_roots(workspace_diff_workflows):
        (root / "replaced.txt").write_text("same\n")
    original_lstat = os.lstat

    def lstat_of_previous_file(path, *, dir_fd=None):
        entry_stat = original_lstat(path, dir_fd=dir_fd)
        if path == "replaced.txt":
            fields = list(entry_stat)
            fields[stat.ST_INO] += 1
            return os.stat_result(fields)
        return entry_stat

    monkeypatch.setattr(os, "lstat", lstat_of_previous_file)

    assert get_workspace_diff(*workspace_diff_workflows) == WorkspaceDiff(
        "",
        [
            "Cannot compare workflow.1/replaced.txt and workflow.2/replaced.txt,"
            " as they changed during the comparison."
        ],
    )


def test_workspace_diff_warns_about_special_files(workspace_diff_workflows):
    """Warn about special files of the same type, which are not compared."""
    for root in _get_workspace_roots(workspace_diff_workflows):
        os.mkfifo(root / "pipe")

    assert get_workspace_diff(*workspace_diff_workflows) == WorkspaceDiff(
        "",
        [
            "Files workflow.1/pipe and workflow.2/pipe are not compared, as they"
            " are fifos."
        ],
    )


@pytest.mark.parametrize("run_numbers", [(1, 1), (1, 2)], ids=["itself", "restart"])
def test_workspace_diff_of_a_shared_workspace(
    workspace_diff_workflows, monkeypatch, run_numbers
):
    """A workspace compared with itself has no differences, whatever it holds."""
    root = _get_workspace_roots(workspace_diff_workflows)[0]
    (root / "data").mkdir()
    (root / "data" / "result.txt").write_text("result\n")
    os.mkfifo(root / "pipe")
    os.mkfifo(root / "data" / "pipe")
    monkeypatch.setattr(
        "reana_workflow_controller.rest.utils.WORKSPACE_DIFF_MAX_ENTRIES", 1
    )
    workflows = [
        SimpleNamespace(
            workspace_path=str(root), name="workflow", run_number=run_number
        )
        for run_number in run_numbers
    ]

    assert get_workspace_diff(*workflows) == WorkspaceDiff("", [])


def test_workspace_diff_of_a_missing_workspace_with_itself(workspace_diff_workflows):
    """A missing workspace compared with itself gives one warning."""
    workflow = workspace_diff_workflows[0]
    os.rmdir(workflow.workspace_path)

    assert get_workspace_diff(workflow, workflow) == WorkspaceDiff(
        None, ["Workspace of workflow.1 does not exist."]
    )


def test_workspace_diff_compares_hard_links_as_equal(workspace_diff_workflows):
    """Special files that are the same file, as hard links, are equal."""
    roots = _get_workspace_roots(workspace_diff_workflows)
    os.mkfifo(roots[0] / "pipe")
    os.link(roots[0] / "pipe", roots[1] / "pipe")

    assert get_workspace_diff(*workspace_diff_workflows) == WorkspaceDiff("", [])


def test_workspace_diff_of_a_shared_workspace_without_metadata(
    workspace_diff_workflows, monkeypatch
):
    """A shared workspace root without metadata is compared entry by entry."""
    root = _get_workspace_roots(workspace_diff_workflows)[0]
    (root / "result.txt").write_text("result\n")
    workflows = [
        SimpleNamespace(workspace_path=str(root), name="workflow", run_number=1)
    ] * 2

    def failing_fstat(fd):
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(os, "fstat", failing_fstat)

    assert get_workspace_diff(*workflows) == WorkspaceDiff("", [])


def test_workspace_diff_compares_directories_of_the_same_inode(
    workspace_diff_workflows, monkeypatch
):
    """Directories are compared even when they look like the same directory."""
    roots = _get_workspace_roots(workspace_diff_workflows)
    for index, root in enumerate(roots, start=1):
        (root / "data").mkdir()
        (root / "data" / f"only-{index}.txt").write_text("result\n")
    original_lstat = os.lstat
    data_stat = original_lstat(roots[0] / "data")

    def lstat_of_one_directory(path, *, dir_fd=None):
        if path == "data":
            return data_stat
        return original_lstat(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "lstat", lstat_of_one_directory)

    assert get_workspace_diff(*workspace_diff_workflows) == WorkspaceDiff(
        "Only in workflow.1/data: only-1.txt\nOnly in workflow.2/data: only-2.txt\n",
        [],
    )


def test_workspace_diff_ignores_zero_inode_numbers(
    workspace_diff_workflows, monkeypatch
):
    """Files without inode numbers are never taken for the same file."""
    for root in _get_workspace_roots(workspace_diff_workflows):
        os.mkfifo(root / "pipe")
    original_lstat = os.lstat

    def lstat_without_inode_numbers(path, *, dir_fd=None):
        entry_stat = original_lstat(path, dir_fd=dir_fd)
        fields = list(entry_stat)
        fields[stat.ST_INO] = 0
        fields[stat.ST_DEV] = 0
        return os.stat_result(fields)

    monkeypatch.setattr(os, "lstat", lstat_without_inode_numbers)

    assert get_workspace_diff(*workspace_diff_workflows) == WorkspaceDiff(
        "",
        [
            "Files workflow.1/pipe and workflow.2/pipe are not compared, as they"
            " are fifos."
        ],
    )


@pytest.mark.parametrize(
    "script, reason",
    [
        ('printf -- "--- partial\\n"\nexit 2', "diff exited with status 2"),
        ("exit 2", "diff exited with status 2"),
        ("kill -9 $$", "diff stopped with signal 9"),
    ],
    ids=["partial output", "no output", "signal"],
)
def test_workspace_diff_warns_when_diff_fails(
    workspace_diff_workflows, tmp_path, monkeypatch, script, reason
):
    """Say that files differ, and warn that diff cannot show how."""
    for run_number, root in enumerate(
        _get_workspace_roots(workspace_diff_workflows), 1
    ):
        (root / "text.txt").write_text(f"text {run_number}\n")
    bin_path = tmp_path / "bin"
    bin_path.mkdir()
    fake_diff = bin_path / "diff"
    fake_diff.write_text(f"#!/bin/sh\n{script}\n")
    fake_diff.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_path}{os.pathsep}{os.environ['PATH']}")

    assert get_workspace_diff(*workspace_diff_workflows) == WorkspaceDiff(
        "Files workflow.1/text.txt and workflow.2/text.txt differ\n",
        [
            "Cannot show the line differences of workflow.1/text.txt and"
            f" workflow.2/text.txt, as {reason}."
        ],
    )


def test_workspace_diff_limits_warnings(workspace_diff_workflows, monkeypatch):
    """Count warnings above the limit, keeping the reason the comparison stops."""
    monkeypatch.setattr(utils_module, "WORKSPACE_DIFF_MAX_WARNINGS", 2)
    monkeypatch.setattr(
        "reana_workflow_controller.rest.utils.WORKSPACE_DIFF_MAX_ENTRIES", 7
    )
    for root in _get_workspace_roots(workspace_diff_workflows):
        for index in range(4):
            os.mkfifo(root / f"pipe-{index}")
        (root / "sub").mkdir()
        for index in range(3):
            (root / "sub" / f"file-{index}.txt").write_text("same\n")

    actual = get_workspace_diff(*workspace_diff_workflows)

    assert actual.listing == ""
    assert actual.warnings == [
        "Files workflow.1/pipe-0 and workflow.2/pipe-0 are not compared, as they"
        " are fifos.",
        "Files workflow.1/pipe-1 and workflow.2/pipe-1 are not compared, as they"
        " are fifos.",
        "A further 2 warnings were omitted.",
        "The workspace comparison stops here, as the workspaces have more than"
        " 7 entries.",
    ]


def test_workspace_diff_counts_one_omitted_warning(
    workspace_diff_workflows, monkeypatch
):
    """Say that one warning was omitted in the singular."""
    monkeypatch.setattr(utils_module, "WORKSPACE_DIFF_MAX_WARNINGS", 1)
    for root in _get_workspace_roots(workspace_diff_workflows):
        for index in range(2):
            os.mkfifo(root / f"pipe-{index}")

    assert get_workspace_diff(*workspace_diff_workflows).warnings == [
        "Files workflow.1/pipe-0 and workflow.2/pipe-0 are not compared, as they"
        " are fifos.",
        "A further warning was omitted.",
    ]


def test_workspace_diff_limits_warnings_size(workspace_diff_workflows, monkeypatch):
    """Count warnings above the size limit, measured as JSON strings."""
    warnings = [
        f"Files workflow.1/{name} and workflow.2/{name} are not compared, as they"
        " are fifos."
        for name in ("pipe-\\x01", "pipe-x")
    ]
    # The warnings would fit if measured in bytes, as JSON doubles backslashes.
    monkeypatch.setattr(
        utils_module,
        "WORKSPACE_DIFF_MAX_WARNINGS_SIZE",
        len(json.dumps(warnings[0])) + len(warnings[1].encode()) - 1,
    )
    for root in _get_workspace_roots(workspace_diff_workflows):
        os.mkfifo(root / "pipe-\u0001")
        os.mkfifo(root / "pipe-x")

    assert get_workspace_diff(*workspace_diff_workflows).warnings == [
        warnings[0],
        "A further warning was omitted.",
    ]


def test_workspace_permissions(
    app, session, user0, sample_yadage_workflow_in_db, tmp_shared_volume_path
):
    """Test workspace dir permissions."""
    create_workflow_workspace(sample_yadage_workflow_in_db.workspace_path)
    expected_worspace_permissions = "drwxrwxr-x"
    workspace_permissions = stat.filemode(
        os.stat(sample_yadage_workflow_in_db.workspace_path).st_mode
    )
    assert os.path.exists(sample_yadage_workflow_in_db.workspace_path)
    assert workspace_permissions == expected_worspace_permissions
    delete_workflow(sample_yadage_workflow_in_db, workspace=True)


@pytest.mark.parametrize(
    "filename, mime_type",
    [
        ("report.html", "text/html"),
        ("foo/bar/report.html", "text/html"),
        ("results/plot.png", "image/png"),
        ("results/plot.jpeg", "image/jpeg"),
        ("steps/fitdata.root", None),
        ("steps/gendata.c", None),
        ("res/dag.gif", "image/gif"),
    ],
)
def test_get_previewable_mime_type(filename: str, mime_type: str) -> None:
    """Test obtaining previewable mime types from file path."""
    assert get_previewable_mime_type(filename) == mime_type


@pytest.mark.parametrize(
    "source, target, expectation",
    [
        ("a", "c", does_not_raise()),
        ("dir/b", "dir/c", does_not_raise()),
        ("dir", "newdir", does_not_raise()),
        ("a", "dir/b", does_not_raise()),
        ("a", "newdir/a", pytest.raises(REANAWorkflowControllerError)),
        ("not_existing", "c", pytest.raises(REANAWorkflowControllerError)),
        ("/a", "c", pytest.raises(REANAWorkflowControllerError)),
        ("a", "/c", pytest.raises(REANAWorkflowControllerError)),
    ],
)
def test_mv_files(
    source: str,
    target: str,
    expectation: ContextManager,
    sample_serial_workflow_in_db: Workflow,
    tmp_path: Path,
):
    """Test moving files in a workspace."""
    workflow = sample_serial_workflow_in_db
    workspace = tmp_path / "workspace"
    workflow.workspace_path = str(workspace)

    files = ["a", "dir/b"]
    for file in files:
        path = workspace / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(file)

    source_path = workspace / source
    target_path = workspace / target

    try:
        source_content = source_path.read_text()
    except (FileNotFoundError, IsADirectoryError):
        source_content = None

    with expectation:
        mv_files(source, target, workflow)
        assert not source_path.exists()
        assert target_path.exists()
        if source_content:
            assert target_path.read_text() == source_content


# Note that this function is inside config.py file and not in
# `rest/utils.py file due to circular import issues.` However,
# it is a utility function so it does not hurt to test it in
# this file.
@pytest.mark.parametrize(
    "hostname, hostport, expected_url",
    [
        ("reana.cern.ch", 443, "https://reana.cern.ch"),
        ("reana.cern.ch", 30443, "https://reana.cern.ch:30443"),
        ("example.com", 443, "https://example.com"),
        ("example.com", 8080, "https://example.com:8080"),
    ],
)
def test_compose_reana_url(hostname, hostport, expected_url):
    """Test composing base reana url."""
    assert compose_reana_url(hostname, hostport) == expected_url


@pytest.mark.parametrize(
    "a_has_outputs, expected_outputs",
    [
        (False, ["@@ -0,0 +1 @@", "+{'files': ['result.txt']}"]),
        (True, ["@@ -1 +0,0 @@", "-{'files': ['result.txt']}"]),
    ],
    ids=["added", "removed"],
)
def test_specification_diff_covers_sections_of_both_workflows(
    a_has_outputs, expected_outputs
):
    """A section that only one workflow has shows as added or removed."""
    workflow = {"type": "serial", "specification": {"steps": []}}
    with_outputs = SimpleNamespace(
        reana_specification={
            "workflow": workflow,
            "outputs": {"files": ["result.txt"]},
        },
        input_parameters={},
    )
    without_outputs = SimpleNamespace(
        reana_specification={"workflow": workflow}, input_parameters={}
    )
    workflow_a, workflow_b = (
        (with_outputs, without_outputs)
        if a_has_outputs
        else (without_outputs, with_outputs)
    )
    assert get_specification_diff(workflow_a, workflow_b) == {
        "outputs": expected_outputs,
        "workflow": [],
    }


def test_specification_diff_shows_start_parameters_without_inputs_section():
    """Parameters given at start count as inputs, also without the section."""
    workflow = {"type": "serial", "specification": {"steps": []}}
    workflow_a = SimpleNamespace(
        reana_specification={"workflow": workflow, "inputs": {}},
        input_parameters={},
    )
    workflow_b = SimpleNamespace(
        reana_specification={"workflow": workflow},
        input_parameters={"nevents": 200000},
    )
    assert get_specification_diff(workflow_a, workflow_b) == {
        "inputs": ["@@ -1 +1 @@", "-{}", "+{'parameters': {'nevents': 200000}}"],
        "workflow": [],
    }


def _stored_workflow_start(workflow_id):
    """Return the stored status and input parameters of a workflow.

    Read them through a connection of its own, so as to see only what was
    committed.
    """
    engine = create_engine(current_app.config["SQLALCHEMY_DATABASE_URI"])
    try:
        with engine.connect() as connection:
            return connection.execute(
                text(
                    "SELECT status, input_parameters FROM __reana.workflow"
                    " WHERE id_ = :id"
                ),
                {"id": str(workflow_id)},
            ).one()
    finally:
        engine.dispose()


def _store_workflow_status(workflow_id, status):
    """Store a workflow status through a connection of its own."""
    engine = create_engine(current_app.config["SQLALCHEMY_DATABASE_URI"])
    try:
        with engine.begin() as connection:
            connection.execute(
                text("UPDATE __reana.workflow SET status = :status WHERE id_ = :id"),
                {"status": status.name, "id": str(workflow_id)},
            )
    finally:
        engine.dispose()


@contextmanager
def _mocked_start_resources(provision=None):
    """Mock the Kubernetes resources of a start.

    :param provision: Optional side effect of creating the resources.
    :return: The mocked run manager, job deletion and Dask cluster deletion.
    """
    kwrm = mock.Mock()
    kwrm.start_batch_workflow_run.side_effect = provision
    with mock.patch(
        "reana_workflow_controller.rest.utils.KubernetesWorkflowRunManager",
        return_value=kwrm,
    ), mock.patch(
        "reana_workflow_controller.rest.utils.requires_dask", return_value=True
    ), mock.patch(
        "reana_workflow_controller.rest.utils._delete_workflow_job"
    ) as delete_job, mock.patch(
        "reana_workflow_controller.rest.utils.delete_dask_cluster"
    ) as delete_dask_cluster:
        try:
            yield SimpleNamespace(
                kwrm=kwrm,
                delete_job=delete_job,
                delete_dask_cluster=delete_dask_cluster,
            )
        finally:
            Session.rollback()


def _set_status(workflow, status):
    """Store a workflow status for a test."""
    force_workflow_status(workflow, status)
    Session.commit()


def _store_meanwhile(workflow_id, status):
    """Return a provisioning side effect storing a status meanwhile."""
    return lambda **kwargs: _store_workflow_status(workflow_id, status)


@pytest.mark.parametrize(
    "status, restart",
    [
        (RunStatus.created, False),
        (RunStatus.queued, False),
        (RunStatus.failed, True),
        (RunStatus.finished, True),
        (RunStatus.queued, True),
        (RunStatus.pending, True),
    ],
)
def test_start_marks_the_workflow_pending(
    session, sample_serial_workflow_in_db, status, restart
):
    """Store the pending status of a started workflow with its parameters."""
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, status)
    with _mocked_start_resources() as resources:
        start_workflow(workflow, {"restart": restart, "input_parameters": {"x": 1}})
    stored_status, input_parameters = _stored_workflow_start(workflow.id_)
    assert stored_status == "pending"
    assert input_parameters == {"x": 1}
    resources.delete_job.assert_not_called()
    resources.delete_dask_cluster.assert_not_called()


@pytest.mark.parametrize(
    "status, restart, status_meanwhile, error",
    [
        (RunStatus.queued, False, RunStatus.deleted, REANAWorkflowStatusError),
        (RunStatus.pending, True, RunStatus.finished, REANAWorkflowControllerError),
        (RunStatus.queued, True, RunStatus.failed, REANAWorkflowControllerError),
    ],
)
def test_start_of_a_workflow_changed_meanwhile_is_refused(
    session, sample_serial_workflow_in_db, status, restart, status_meanwhile, error
):
    """Keep a status stored meanwhile and remove the resources of the start."""
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, status)
    workflow_id, owner_id = workflow.id_, workflow.owner_id
    with _mocked_start_resources(
        _store_meanwhile(workflow_id, status_meanwhile)
    ) as resources:
        with pytest.raises(error, match=f"already {status_meanwhile.name}"):
            start_workflow(workflow, {"restart": restart})
    assert _stored_workflow_start(workflow_id).status == status_meanwhile.name
    resources.delete_job.assert_called_once_with(workflow_id)
    resources.delete_dask_cluster.assert_called_once_with(workflow_id, owner_id)


def test_start_of_a_workflow_run_by_another_start_keeps_it_running(
    session, sample_serial_workflow_in_db
):
    """Refuse a second start of a running workflow, keeping its resources."""
    workflow = sample_serial_workflow_in_db
    workflow.input_parameters = {"x": 1}
    _set_status(workflow, RunStatus.queued)
    workflow_id = workflow.id_
    with _mocked_start_resources(
        _store_meanwhile(workflow_id, RunStatus.running)
    ) as resources:
        with pytest.raises(REANAWorkflowControllerError, match="already running"):
            start_workflow(workflow, {"input_parameters": {"x": 2}})
    assert _stored_workflow_start(workflow_id) == ("running", {"x": 1})
    resources.delete_job.assert_not_called()
    resources.delete_dask_cluster.assert_not_called()


def test_start_leaves_existing_resources_alone_when_kubernetes_fails(
    session, sample_serial_workflow_in_db
):
    """Keep the job of a pending workflow when creating another one fails."""
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, RunStatus.pending)

    def provision(**kwargs):
        raise ApiException(status=409, reason="AlreadyExists")

    with _mocked_start_resources(provision) as resources:
        with pytest.raises(REANAExternalCallError, match="Kubernetes"):
            start_workflow(workflow, {"restart": True})
    assert _stored_workflow_start(workflow.id_).status == "pending"
    resources.delete_job.assert_not_called()
    resources.delete_dask_cluster.assert_not_called()


def _failing_session():
    """Return a database session whose commits fail."""
    failing_session = mock.Mock()
    failing_session.commit.side_effect = SQLAlchemyError("The database is down.")
    return mock.patch(
        "reana_workflow_controller.rest.utils.Session.object_session",
        return_value=failing_session,
    )


def test_start_removes_its_resources_when_the_status_cannot_be_stored(
    session, sample_serial_workflow_in_db
):
    """Remove the job and the Dask resources when the commit fails."""
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, RunStatus.queued)
    workflow_id, owner_id = workflow.id_, workflow.owner_id
    with _mocked_start_resources() as resources, _failing_session():
        with pytest.raises(REANAExternalCallError, match="Database"):
            start_workflow(workflow, {})
    assert _stored_workflow_start(workflow_id).status == "queued"
    resources.delete_job.assert_called_once_with(workflow_id)
    resources.delete_dask_cluster.assert_called_once_with(workflow_id, owner_id)


def test_start_removes_the_dask_resources_despite_a_job_deletion_error(
    session, sample_serial_workflow_in_db
):
    """Remove the Dask resources and report the start error if the job stays."""
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, RunStatus.queued)
    workflow_id, owner_id = workflow.id_, workflow.owner_id
    with _mocked_start_resources(
        _store_meanwhile(workflow_id, RunStatus.deleted)
    ) as resources:
        resources.delete_job.side_effect = ReadTimeoutError(None, None, "Timed out.")
        with pytest.raises(REANAWorkflowStatusError, match="already deleted"):
            start_workflow(workflow, {})
    resources.delete_dask_cluster.assert_called_once_with(workflow_id, owner_id)


def test_restart_that_started_running_meanwhile_keeps_its_job(
    session, sample_serial_workflow_in_db
):
    """Keep the job of a restarted workflow whose engine reported running."""
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, RunStatus.finished)
    workflow_id = workflow.id_
    with _mocked_start_resources(
        _store_meanwhile(workflow_id, RunStatus.running)
    ) as resources:
        start_workflow(workflow, {"restart": True, "input_parameters": {"x": 1}})
    assert _stored_workflow_start(workflow_id) == ("running", {"x": 1})
    resources.delete_job.assert_not_called()
    resources.delete_dask_cluster.assert_not_called()


def test_restart_running_meanwhile_keeps_its_job_when_the_commit_fails(
    session, sample_serial_workflow_in_db
):
    """Keep the job of a running restart when its parameters cannot be stored."""
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, RunStatus.finished)
    workflow_id = workflow.id_
    with _mocked_start_resources(
        _store_meanwhile(workflow_id, RunStatus.running)
    ) as resources, _failing_session():
        with pytest.raises(REANAExternalCallError, match="Database"):
            start_workflow(workflow, {"restart": True})
    assert _stored_workflow_start(workflow_id).status == "running"
    resources.delete_job.assert_not_called()
    resources.delete_dask_cluster.assert_not_called()
