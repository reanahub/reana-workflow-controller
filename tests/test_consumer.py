# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2021, 2022, 2024, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""REANA Workflow Controller consumer tests."""

import logging
import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import requests
from flask import current_app
from kubernetes.client.rest import ApiException
from mock import Mock, patch
from reana_commons.config import MQ_DEFAULT_QUEUES
from reana_commons.consumer import BaseConsumer
from reana_commons.publisher import WorkflowStatusPublisher
from reana_commons.k8s.secrets import UserSecrets, Secret
from reana_db.database import Session
from reana_db.models import RunStatus, Workflow
from reana_db.utils import change_workflow_status, lock_workflow
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from urllib3.exceptions import ReadTimeoutError

from reana_workflow_controller.consumer import (
    JobStatusConsumer,
    _act_on_workflow_status_change,
    _delete_workflow_job,
    _get_workflow_engine_pod_logs,
    _update_commit_status,
)
from reana_workflow_controller.errors import (
    REANAWorkflowControllerError,
    REANAWorkflowStopError,
)
from reana_workflow_controller.rest.utils import stop_workflow


def test_workflow_finish_and_kubernetes_not_available(
    in_memory_queue_connection,
    session,
    sample_serial_workflow_in_db,
    consume_queue,
):
    """Test workflow finish with a Kubernetes connection troubles."""
    sample_serial_workflow_in_db.status = RunStatus.running
    session.commit()
    next_status = RunStatus.failed
    job_status_consumer = JobStatusConsumer(connection=in_memory_queue_connection)
    workflow_status_publisher = WorkflowStatusPublisher(
        connection=in_memory_queue_connection, queue=job_status_consumer.queue
    )
    workflow_status_publisher.publish_workflow_status(
        str(sample_serial_workflow_in_db.id_),
        next_status.value,
    )
    k8s_corev1_api_client_mock = Mock()
    k8s_corev1_api_client_mock.list_namespaced_pod.return_value = Mock(items=[])
    k8s_batchv1_api_client_mock = Mock()
    k8s_batchv1_api_client_mock.delete_namespaced_job = Mock(
        side_effect=ApiException(reason="Could not delete job.", status=500)
    )
    with patch(
        "reana_workflow_controller.consumer.current_k8s_corev1_api_client",
        k8s_corev1_api_client_mock,
    ), patch(
        "reana_workflow_controller.consumer.current_k8s_batchv1_api_client",
        k8s_batchv1_api_client_mock,
    ):
        consume_queue(job_status_consumer, limit=1)
    assert sample_serial_workflow_in_db.status == next_status
    k8s_batchv1_api_client_mock.delete_namespaced_job.assert_called_once()


@pytest.mark.parametrize(
    "status,gitlab_status",
    [
        (RunStatus.created, "running"),
        (RunStatus.deleted, "canceled"),
        (RunStatus.failed, "failed"),
        (RunStatus.finished, "success"),
        (RunStatus.pending, "running"),
        (RunStatus.queued, "running"),
        (RunStatus.running, "running"),
        (RunStatus.stopped, "canceled"),
    ],
)
def test_update_commit_status(
    session, sample_serial_workflow_in_db, status, gitlab_status
):
    """Test update commit status."""
    workflow = sample_serial_workflow_in_db
    workflow.git_repo = "foo/bar"
    session.add(workflow)
    session.commit()

    post_mock = Mock()
    post_mock.return_value.status_code = 200
    secrets = UserSecrets(
        user_id=str(workflow.owner_id),
        k8s_secret_name="k8s-secret",
        secrets=[Secret(name="gitlab_access_token", type_="env", value="my-token")],
    )
    fetch_mock = Mock()
    fetch_mock.return_value = secrets
    with patch("requests.post", post_mock), patch(
        "reana_commons.k8s.secrets.UserSecretsStore.fetch", fetch_mock
    ):
        _update_commit_status(workflow, status)
        fetch_mock.assert_called_once_with(workflow.owner_id)
        post_mock.assert_called_once()
        url = post_mock.call_args.args[0]
        assert "access_token=my-token" in url
        assert f"state={gitlab_status}" in url
        assert post_mock.call_args.kwargs["timeout"] == 30


def test_get_workflow_engine_pod_logs_preserves_newlines(sample_serial_workflow_in_db):
    """Raw engine pod log bytes are decoded to str with newlines preserved.

    Guards against kubernetes 36.x's str-deserialiser regression that
    turns ``bytes`` payloads into ``"b'...'"`` repr strings with literal
    backslash-n inside.
    """
    workflow = sample_serial_workflow_in_db
    pod_log_bytes = b"adage | MainThread | INFO | workflow completed successfully.\n"
    pod = Mock()
    pod.metadata.name = f"run-batch-{workflow.id_}"
    pod.metadata.namespace = "default"
    pods = Mock()
    pods.items = [pod]
    k8s_corev1_api_client_mock = Mock()
    k8s_corev1_api_client_mock.list_namespaced_pod = Mock(return_value=pods)
    k8s_corev1_api_client_mock.read_namespaced_pod_log = Mock(
        return_value=Mock(data=pod_log_bytes)
    )
    with patch(
        "reana_workflow_controller.consumer.current_k8s_corev1_api_client",
        k8s_corev1_api_client_mock,
    ):
        logs = _get_workflow_engine_pod_logs(workflow)
        assert k8s_corev1_api_client_mock.list_namespaced_pod.call_args.kwargs[
            "label_selector"
        ] == (
            f"reana.io/workflow-uuid={workflow.id_},"
            "reana.io/runtime=batch,"
            "app.kubernetes.io/instance=reana"
        )
        assert isinstance(logs, str)
        assert pod_log_bytes.decode("utf-8") == logs
        assert "b'" not in logs
        assert "\\n" not in logs
        # Lock in the kubernetes 36.x workaround: the call MUST pass
        # ``_preload_content=False`` so we get raw bytes from urllib3
        # instead of the broken str-deserialiser output.
        assert k8s_corev1_api_client_mock.read_namespaced_pod_log.called
        for call in k8s_corev1_api_client_mock.read_namespaced_pod_log.call_args_list:
            assert call.kwargs.get("_preload_content") is False
        # Bound both requests, so that the final status is stored in time.
        for call in (
            k8s_corev1_api_client_mock.list_namespaced_pod.call_args,
            k8s_corev1_api_client_mock.read_namespaced_pod_log.call_args,
        ):
            assert call.kwargs.get("_request_timeout") == (10, 60)


def test_update_commit_status_without_token(session, sample_serial_workflow_in_db):
    """Test updating commit status without valid GitLab token."""
    workflow = sample_serial_workflow_in_db
    workflow.git_repo = "foo/bar"
    session.add(workflow)
    session.commit()

    post_mock = Mock()
    secrets = UserSecrets(
        user_id=str(workflow.owner_id),
        k8s_secret_name="k8s-secret",
    )
    fetch_mock = Mock()
    fetch_mock.return_value = secrets
    with patch("requests.post", post_mock), patch(
        "reana_commons.k8s.secrets.UserSecretsStore.fetch", fetch_mock
    ):
        _update_commit_status(workflow, RunStatus.finished)
        fetch_mock.assert_called_once_with(workflow.owner_id)
        post_mock.assert_not_called()


def test_status_change_deletes_the_job_despite_dask_errors(
    session, sample_serial_workflow_in_db
):
    """Delete the workflow job even when its Dask resources cannot be deleted."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.failed
    session.commit()
    with patch(
        "reana_workflow_controller.consumer.requires_dask", return_value=True
    ), patch(
        "reana_workflow_controller.consumer.delete_dask_cluster",
        side_effect=RuntimeError("Errors occurred during resource deletion"),
    ), patch(
        "reana_workflow_controller.consumer._delete_workflow_job"
    ) as delete_workflow_job:
        _act_on_workflow_status_change(workflow, RunStatus.failed)
    delete_workflow_job.assert_called_once_with(workflow.id_)


@pytest.mark.parametrize(
    "message",
    [
        "Job submission failed for a step without progress",
        {"caching_info": {"job_id": "job", "workflow_workspace": "/etc"}},
        {"progress": None},
    ],
)
def test_workflow_failure_with_string_or_cache_message(
    in_memory_queue_connection,
    session,
    sample_serial_workflow_in_db,
    consume_queue,
    message,
):
    """Apply status events whose message is a string or holds no usable progress."""
    sample_serial_workflow_in_db.status = RunStatus.running
    session.commit()
    job_status_consumer = JobStatusConsumer(connection=in_memory_queue_connection)
    workflow_status_publisher = WorkflowStatusPublisher(
        connection=in_memory_queue_connection, queue=job_status_consumer.queue
    )
    workflow_status_publisher.publish_workflow_status(
        str(sample_serial_workflow_in_db.id_),
        RunStatus.failed.value,
        message=message,
    )
    with patch(
        "reana_workflow_controller.consumer._get_workflow_engine_pod_logs",
        return_value="",
    ), patch("reana_workflow_controller.consumer._delete_workflow_job"), patch(
        "reana_workflow_controller.consumer._update_run_progress"
    ) as update_run_progress:
        consume_queue(job_status_consumer, limit=1)
    assert sample_serial_workflow_in_db.status == RunStatus.failed
    update_run_progress.assert_not_called()


def _stored_workflow(workflow_id):
    """Return the stored status, logs and progress of a workflow.

    Read them through a connection of its own, so as to see only what the
    consumer committed.
    """
    engine = create_engine(current_app.config["SQLALCHEMY_DATABASE_URI"])
    try:
        with engine.connect() as connection:
            return connection.execute(
                text(
                    "SELECT status, logs, job_progress, run_finished_at"
                    " FROM __reana.workflow WHERE id_ = :id"
                ),
                {"id": str(workflow_id)},
            ).one()
    finally:
        engine.dispose()


def _store_status(workflow_id, status):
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


def _publish_status(connection, workflow, status, **kwargs):
    """Publish a status event of a workflow and return its consumer."""
    consumer = JobStatusConsumer(connection=connection)
    WorkflowStatusPublisher(
        connection=connection, queue=consumer.queue
    ).publish_workflow_status(str(workflow.id_), status.value, **kwargs)
    return consumer


_FINISHED_PROGRESS = {
    "progress": {
        "total": {"total": 1, "job_ids": []},
        "finished": {"total": 1, "job_ids": ["job1"]},
    }
}


def test_final_status_is_stored_with_the_engine_logs(
    in_memory_queue_connection, session, sample_serial_workflow_in_db, consume_queue
):
    """Store the final status, both logs and the progress in one commit."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.running
    session.commit()
    stored_during_fetch = []

    def get_engine_logs(workflow):
        stored_during_fetch.append(_stored_workflow(workflow.id_))
        return "engine logs"

    consumer = _publish_status(
        in_memory_queue_connection,
        workflow,
        RunStatus.finished,
        logs="message logs",
        message=_FINISHED_PROGRESS,
    )
    with patch(
        "reana_workflow_controller.consumer._get_workflow_engine_pod_logs",
        side_effect=get_engine_logs,
    ), patch("reana_workflow_controller.consumer._delete_workflow_job"):
        consume_queue(consumer, limit=1)

    status, logs, job_progress, _ = stored_during_fetch[0]
    assert status == "running"
    assert not logs
    assert not job_progress
    status, logs, job_progress, _ = _stored_workflow(workflow.id_)
    assert status == "finished"
    assert logs == "message logs\nengine logs\n"
    assert job_progress["finished"] == {"total": 1, "job_ids": ["job1"]}


def test_final_status_keeps_the_time_when_the_workflow_ended(
    in_memory_queue_connection, session, sample_serial_workflow_in_db, consume_queue
):
    """Record the end of a workflow before its engine logs are fetched."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.running
    session.commit()
    ended_at = datetime.now() - timedelta(hours=1)
    consumer = _publish_status(in_memory_queue_connection, workflow, RunStatus.failed)
    with patch("reana_workflow_controller.consumer.datetime") as datetime_mock, patch(
        "reana_workflow_controller.consumer._get_workflow_engine_pod_logs",
        return_value="",
    ), patch("reana_workflow_controller.consumer._delete_workflow_job"):
        datetime_mock.now.return_value = ended_at
        consume_queue(consumer, limit=1)
    assert _stored_workflow(workflow.id_).run_finished_at == ended_at


def test_final_status_of_a_workflow_stopped_meanwhile_is_dropped(
    in_memory_queue_connection, session, sample_serial_workflow_in_db, consume_queue
):
    """Keep a status stored while the engine logs were fetched."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.running
    session.commit()

    def get_engine_logs(workflow):
        _store_status(workflow.id_, RunStatus.stopped)
        return "engine logs"

    consumer = _publish_status(
        in_memory_queue_connection, workflow, RunStatus.finished, logs="message logs"
    )
    with patch(
        "reana_workflow_controller.consumer._get_workflow_engine_pod_logs",
        side_effect=get_engine_logs,
    ), patch(
        "reana_workflow_controller.consumer._act_on_workflow_status_change"
    ) as act_on_workflow_status_change:
        consume_queue(consumer, limit=1)
    status, logs, _, _ = _stored_workflow(workflow.id_)
    assert status == "stopped"
    assert not logs
    act_on_workflow_status_change.assert_not_called()


@pytest.mark.parametrize(
    "stored_status, message",
    [
        (RunStatus.pending, {}),
        (RunStatus.running, {"message": _FINISHED_PROGRESS}),
    ],
)
def test_status_of_a_workflow_deleted_meanwhile_is_dropped(
    in_memory_queue_connection,
    session,
    sample_serial_workflow_in_db,
    consume_queue,
    stored_status,
    message,
):
    """Keep a workflow deleted after its status event was read."""
    workflow = sample_serial_workflow_in_db
    workflow.status = stored_status
    session.commit()

    def delete_and_lock(workflow):
        _store_status(workflow.id_, RunStatus.deleted)
        return lock_workflow(workflow)

    consumer = _publish_status(
        in_memory_queue_connection,
        workflow,
        RunStatus.running,
        logs="message logs",
        **message,
    )
    with patch(
        "reana_workflow_controller.consumer.lock_workflow",
        side_effect=delete_and_lock,
    ), patch(
        "reana_workflow_controller.consumer._act_on_workflow_status_change"
    ) as act_on_workflow_status_change:
        consume_queue(consumer, limit=1)
    status, logs, job_progress, _ = _stored_workflow(workflow.id_)
    assert status == "deleted"
    assert not logs
    assert not job_progress
    act_on_workflow_status_change.assert_not_called()


def test_final_status_waits_for_a_concurrent_status_change(
    in_memory_queue_connection, session, sample_serial_workflow_in_db, consume_queue
):
    """Wait for a concurrent status change to end before changing the status."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.running
    session.commit()
    workflow_id = str(workflow.id_)
    database_uri = current_app.config["SQLALCHEMY_DATABASE_URI"]
    locked = threading.Event()
    logs_fetched = threading.Event()

    def stop_while_locked():
        engine = create_engine(database_uri)
        try:
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "SELECT id_ FROM __reana.workflow"
                        " WHERE id_ = :id FOR NO KEY UPDATE"
                    ),
                    {"id": workflow_id},
                )
                locked.set()
                # Let the consumer reach the lock after its unlocked reads.
                logs_fetched.wait(10)
                time.sleep(0.3)
                connection.execute(
                    text(
                        "UPDATE __reana.workflow SET status = 'stopped'"
                        " WHERE id_ = :id"
                    ),
                    {"id": workflow_id},
                )
        finally:
            engine.dispose()

    def get_engine_logs(workflow):
        logs_fetched.set()
        return "engine logs"

    thread = threading.Thread(target=stop_while_locked)
    thread.start()
    assert locked.wait(10)
    consumer = _publish_status(in_memory_queue_connection, workflow, RunStatus.finished)
    with patch(
        "reana_workflow_controller.consumer._get_workflow_engine_pod_logs",
        side_effect=get_engine_logs,
    ), patch(
        "reana_workflow_controller.consumer._act_on_workflow_status_change"
    ) as act_on_workflow_status_change:
        consume_queue(consumer, limit=1)
    thread.join(10)
    status, logs, _, _ = _stored_workflow(workflow.id_)
    assert status == "stopped"
    assert not logs
    act_on_workflow_status_change.assert_not_called()


def test_final_status_measures_the_workspace_before_locking(
    in_memory_queue_connection, session, sample_serial_workflow_in_db, consume_queue
):
    """Measure the workspace before locking, and pass the result on."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.running
    session.commit()
    calls = []

    def measure(workflow):
        calls.append("measure")
        return 1234

    def lock(workflow):
        calls.append("lock")
        return lock_workflow(workflow)

    consumer = _publish_status(in_memory_queue_connection, workflow, RunStatus.finished)
    with patch(
        "reana_workflow_controller.consumer._get_workflow_engine_pod_logs",
        return_value="",
    ), patch(
        "reana_workflow_controller.consumer.measure_termination_disk_usage",
        side_effect=measure,
    ), patch(
        "reana_workflow_controller.consumer.lock_workflow", side_effect=lock
    ), patch(
        "reana_workflow_controller.consumer.change_workflow_status",
        wraps=change_workflow_status,
    ) as change, patch(
        "reana_workflow_controller.consumer._act_on_workflow_status_change"
    ):
        consume_queue(consumer, limit=1)
    assert calls == ["measure", "lock"]
    assert change.call_args.kwargs["disk_bytes"] == 1234
    assert _stored_workflow(workflow.id_).status == "finished"


def test_stop_of_a_workflow_finished_meanwhile_is_refused(
    session, sample_serial_workflow_in_db
):
    """Refuse to stop a workflow that ended while its engine logs were fetched."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.running
    session.commit()

    def get_engine_logs(workflow):
        _store_status(workflow.id_, RunStatus.finished)
        return "engine logs"

    with patch(
        "reana_workflow_controller.consumer._get_workflow_engine_pod_logs",
        side_effect=get_engine_logs,
    ), patch(
        "reana_workflow_controller.rest.utils._act_on_workflow_status_change"
    ) as act_on_workflow_status_change:
        with pytest.raises(REANAWorkflowControllerError, match="is not running"):
            stop_workflow(workflow)
    assert _stored_workflow(workflow.id_).status == "finished"
    act_on_workflow_status_change.assert_not_called()


def _stored_stop_times(workflow_id):
    """Return the stored stop and end times of a workflow."""
    engine = create_engine(current_app.config["SQLALCHEMY_DATABASE_URI"])
    try:
        with engine.connect() as connection:
            return connection.execute(
                text(
                    "SELECT run_stopped_at, run_finished_at"
                    " FROM __reana.workflow WHERE id_ = :id"
                ),
                {"id": str(workflow_id)},
            ).one()
    finally:
        engine.dispose()


def test_stop_keeps_the_workflow_running_until_its_job_is_deleted(
    session, sample_serial_workflow_in_db
):
    """Store nothing when the job cannot be deleted, and stop on a retry."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.running
    session.commit()
    batch_api = Mock()
    batch_api.delete_namespaced_job.side_effect = [
        ApiException(reason="Forbidden", status=403),
        None,
    ]
    with patch(
        "reana_workflow_controller.consumer.current_k8s_batchv1_api_client",
        batch_api,
    ), patch(
        "reana_workflow_controller.consumer._get_workflow_engine_pod_logs",
        return_value="engine logs",
    ), patch(
        "reana_workflow_controller.rest.utils._act_on_workflow_status_change"
    ) as act_on_workflow_status_change:
        with pytest.raises(REANAWorkflowStopError, match="Please try again"):
            stop_workflow(workflow)
        status, logs, _, _ = _stored_workflow(workflow.id_)
        assert status == "running"
        assert not logs
        assert _stored_stop_times(workflow.id_) == (None, None)
        act_on_workflow_status_change.assert_not_called()

        stop_workflow(workflow)
    status, logs, _, _ = _stored_workflow(workflow.id_)
    assert status == "stopped"
    assert logs == "engine logs\n"
    run_stopped_at, run_finished_at = _stored_stop_times(workflow.id_)
    assert run_stopped_at and run_stopped_at == run_finished_at
    assert batch_api.delete_namespaced_job.call_count == 2
    act_on_workflow_status_change.assert_called_once_with(
        workflow, RunStatus.stopped, delete_job=False
    )


def test_stop_reports_a_stopped_status_that_cannot_be_stored(
    session, sample_serial_workflow_in_db
):
    """Report a failed commit after the job deletion safely, and stop on a retry."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.running
    session.commit()
    batch_api = Mock()
    batch_api.delete_namespaced_job.side_effect = [
        None,
        ApiException(reason="Not Found", status=404),
    ]
    with patch(
        "reana_workflow_controller.consumer.current_k8s_batchv1_api_client",
        batch_api,
    ), patch(
        "reana_workflow_controller.consumer._get_workflow_engine_pod_logs",
        return_value="engine logs",
    ), patch(
        "reana_workflow_controller.rest.utils._act_on_workflow_status_change"
    ) as act_on_workflow_status_change:
        with patch(
            "reana_workflow_controller.rest.utils.Session", wraps=Session
        ) as session_mock:
            session_mock.commit.side_effect = SQLAlchemyError(
                "UPDATE __reana.workflow SET logs='engine logs'"
            )
            with pytest.raises(REANAWorkflowStopError) as error:
                stop_workflow(workflow)
        assert str(error.value) == (
            f"Workflow {workflow.id_} could not be stopped. Please try again."
        )
        status, logs, _, _ = _stored_workflow(workflow.id_)
        assert status == "running"
        assert not logs
        act_on_workflow_status_change.assert_not_called()

        stop_workflow(workflow)
    assert _stored_workflow(workflow.id_).status == "stopped"
    assert batch_api.delete_namespaced_job.call_count == 2
    act_on_workflow_status_change.assert_called_once_with(
        workflow, RunStatus.stopped, delete_job=False
    )


def test_stop_of_a_workflow_whose_job_is_gone(session, sample_serial_workflow_in_db):
    """Stop a workflow whose job does not exist any more."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.running
    session.commit()
    batch_api = Mock()
    batch_api.delete_namespaced_job.side_effect = ApiException(
        reason="Not Found", status=404
    )
    with patch(
        "reana_workflow_controller.consumer.current_k8s_batchv1_api_client",
        batch_api,
    ), patch(
        "reana_workflow_controller.consumer._get_workflow_engine_pod_logs",
        return_value="",
    ):
        stop_workflow(workflow)
    assert _stored_workflow(workflow.id_).status == "stopped"
    batch_api.delete_namespaced_job.assert_called_once()


def test_stop_of_a_workflow_finished_during_job_deletion_is_refused(
    session, sample_serial_workflow_in_db
):
    """Keep a final status stored while the job was deleted."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.running
    session.commit()

    def delete_job(**kwargs):
        _store_status(workflow.id_, RunStatus.finished)

    batch_api = Mock()
    batch_api.delete_namespaced_job.side_effect = delete_job
    with patch(
        "reana_workflow_controller.consumer.current_k8s_batchv1_api_client",
        batch_api,
    ), patch(
        "reana_workflow_controller.consumer._get_workflow_engine_pod_logs",
        return_value="engine logs",
    ), patch(
        "reana_workflow_controller.rest.utils._act_on_workflow_status_change"
    ) as act_on_workflow_status_change:
        with pytest.raises(REANAWorkflowControllerError, match="is not running"):
            stop_workflow(workflow)
    status, logs, _, _ = _stored_workflow(workflow.id_)
    assert status == "finished"
    assert not logs
    assert _stored_stop_times(workflow.id_) == (None, None)
    act_on_workflow_status_change.assert_not_called()


@pytest.mark.parametrize(
    "get_engine_logs",
    [
        Mock(return_value="engine\x00 logs"),
        Mock(side_effect=ReadTimeoutError(None, "/api/v1/pods", "Read timed out.")),
    ],
    ids=["nul-characters", "kubernetes-timeout"],
)
def test_final_status_is_stored_whatever_the_engine_logs(
    in_memory_queue_connection,
    session,
    sample_serial_workflow_in_db,
    consume_queue,
    get_engine_logs,
):
    """Store the final status despite engine logs that cannot be stored as such."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.running
    session.commit()
    consumer = _publish_status(
        in_memory_queue_connection, workflow, RunStatus.failed, logs="message\x00 logs"
    )
    with patch(
        "reana_workflow_controller.consumer._get_workflow_engine_pod_logs",
        get_engine_logs,
    ), patch("reana_workflow_controller.consumer._delete_workflow_job"):
        consume_queue(consumer, limit=1)
    status, logs, _, _ = _stored_workflow(workflow.id_)
    assert status == "failed"
    if get_engine_logs.side_effect:
        assert logs == "message logs\nWorkflow engine logs could not be retrieved.\n"
    else:
        assert logs == "message logs\nengine logs\n"


@pytest.mark.parametrize(
    "progress",
    [
        {"failed": {"total": 1}},
        {"failed": {"total": 1, "job_ids": "job1"}},
        {"total": 2},
        {"total": {"total": 2}},
        {"total": {"job_ids": []}},
        {"total": {"total": True, "job_ids": []}},
        {"total": {"total": 1, "job_ids": [1]}},
        {"failed": {"job_ids": [123]}},
    ],
)
def test_final_status_is_stored_despite_an_unreadable_progress(
    in_memory_queue_connection,
    session,
    sample_serial_workflow_in_db,
    consume_queue,
    progress,
):
    """Store the final status and ignore a progress that cannot be read."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.running
    session.commit()
    _, _, previous_progress, _ = _stored_workflow(workflow.id_)
    consumer = _publish_status(
        in_memory_queue_connection,
        workflow,
        RunStatus.failed,
        message={"progress": progress},
    )
    with patch(
        "reana_workflow_controller.consumer._get_workflow_engine_pod_logs",
        return_value="",
    ), patch("reana_workflow_controller.consumer._delete_workflow_job"):
        consume_queue(consumer, limit=1)
    status, _, job_progress, _ = _stored_workflow(workflow.id_)
    assert status == "failed"
    assert job_progress == previous_progress


def test_repeated_status_updates_the_progress_only(
    in_memory_queue_connection, session, sample_serial_workflow_in_db, consume_queue
):
    """Update the progress of a running workflow without acting on its status."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.running
    session.commit()
    consumer = _publish_status(
        in_memory_queue_connection,
        workflow,
        RunStatus.running,
        message=_FINISHED_PROGRESS,
    )
    with patch(
        "reana_workflow_controller.consumer._act_on_workflow_status_change"
    ) as act_on_workflow_status_change:
        consume_queue(consumer, limit=1)
    status, _, job_progress, _ = _stored_workflow(workflow.id_)
    assert status == "running"
    assert job_progress["finished"] == {"total": 1, "job_ids": ["job1"]}
    act_on_workflow_status_change.assert_not_called()


def test_status_change_is_not_acted_on_when_it_cannot_be_stored(
    in_memory_queue_connection, session, sample_serial_workflow_in_db, consume_queue
):
    """Leave the job and the commit status alone when the commit fails."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.running
    session.commit()
    commit = session.commit

    def commit_unless_status_changes():
        # The status change is flushed into the transaction before the commit.
        if workflow.status == RunStatus.failed:
            raise SQLAlchemyError("The database is not available.")
        commit()

    consumer = _publish_status(in_memory_queue_connection, workflow, RunStatus.failed)
    with patch(
        "reana_workflow_controller.consumer._get_workflow_engine_pod_logs",
        return_value="",
    ), patch.object(session, "commit", side_effect=commit_unless_status_changes), patch(
        "reana_workflow_controller.consumer._act_on_workflow_status_change"
    ) as act_on_workflow_status_change:
        consume_queue(consumer, limit=1)
    assert _stored_workflow(workflow.id_).status == "running"
    act_on_workflow_status_change.assert_not_called()


def _gitlab_user_secrets(workflow):
    """Return user secrets with a GitLab access token."""
    return UserSecrets(
        user_id=str(workflow.owner_id),
        k8s_secret_name="k8s-secret",
        secrets=[Secret(name="gitlab_access_token", type_="env", value="my-token")],
    )


@pytest.mark.parametrize("gitlab_error", [requests.ConnectionError, requests.Timeout])
def test_final_status_is_acted_on_despite_gitlab_errors(
    in_memory_queue_connection,
    session,
    sample_serial_workflow_in_db,
    consume_queue,
    caplog,
    gitlab_error,
):
    """Delete the job before reporting to GitLab, and log no GitLab address."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.running
    workflow.git_repo = "foo/bar"
    workflow.git_ref = "abc123"
    session.commit()
    calls = Mock()

    def post(url, **kwargs):
        calls.post()
        # Requests repeats the address of a failed request in its message.
        raise gitlab_error(f"Request to {url} failed")

    consumer = _publish_status(
        in_memory_queue_connection, workflow, RunStatus.failed, logs="message logs"
    )
    with caplog.at_level(logging.DEBUG), patch(
        "reana_workflow_controller.consumer._get_workflow_engine_pod_logs",
        return_value="engine logs",
    ), patch(
        "reana_workflow_controller.consumer._delete_workflow_job",
        side_effect=lambda workflow_id: calls.delete_job(),
    ), patch(
        "reana_commons.k8s.secrets.UserSecretsStore.fetch",
        return_value=_gitlab_user_secrets(workflow),
    ), patch(
        "reana_workflow_controller.consumer.requests.post", side_effect=post
    ):
        consume_queue(consumer, limit=1)

    status, logs, _, _ = _stored_workflow(workflow.id_)
    assert status == "failed"
    assert logs == "message logs\nengine logs\n"
    assert [call[0] for call in calls.mock_calls] == ["delete_job", "post"]
    assert "Could not update the GitLab commit status" in caplog.text
    assert "my-token" not in caplog.text


def test_status_change_is_acted_on_despite_a_failed_dask_transaction(
    session, sample_serial_workflow_in_db
):
    """Keep the session usable after the Dask clean-up fails in the database."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.failed
    workflow.git_repo = "foo/bar"
    workflow.git_ref = "abc123"
    session.commit()

    def delete_dask_cluster(workflow_id, owner_id):
        session.execute(text("SELECT 1 / 0"))

    def update_commit_status(workflow, status):
        # Read the workflow again, which needs a usable session.
        assert workflow.git_repo == "foo/bar"

    with patch(
        "reana_workflow_controller.consumer.requires_dask", return_value=True
    ), patch(
        "reana_workflow_controller.consumer.delete_dask_cluster",
        side_effect=delete_dask_cluster,
    ), patch(
        "reana_workflow_controller.consumer._delete_workflow_job"
    ) as delete_workflow_job, patch(
        "reana_workflow_controller.consumer._update_commit_status",
        side_effect=update_commit_status,
    ) as update_commit_status_mock:
        _act_on_workflow_status_change(workflow, RunStatus.failed)
    delete_workflow_job.assert_called_once_with(workflow.id_)
    update_commit_status_mock.assert_called_once_with(workflow, RunStatus.failed)
    assert session.query(Workflow).filter_by(id_=workflow.id_).one().status == (
        RunStatus.failed
    )


def test_workflow_job_deletion_is_bounded(sample_serial_workflow_in_db):
    """Bound the request that deletes the workflow job."""
    with patch(
        "reana_workflow_controller.consumer.current_k8s_batchv1_api_client"
    ) as batch_api_client:
        _delete_workflow_job(sample_serial_workflow_in_db.id_)
    call = batch_api_client.delete_namespaced_job.call_args
    assert call.kwargs["_request_timeout"] == (10, 60)


def test_status_change_deletes_the_job_without_reading_the_workflow(
    session, sample_serial_workflow_in_db
):
    """Delete the workflow job even when the workflow cannot be read."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.stopped
    workflow_id = workflow.id_
    session.commit()
    with patch.object(
        session(), "execute", side_effect=SQLAlchemyError("The database is down.")
    ) as execute, patch(
        "reana_workflow_controller.consumer._delete_workflow_job"
    ) as delete_workflow_job:
        _act_on_workflow_status_change(workflow, RunStatus.stopped)
    assert execute.called
    delete_workflow_job.assert_called_once_with(workflow_id)
    assert not session().in_transaction()


def test_created_status_event_is_logged_by_name(
    in_memory_queue_connection,
    session,
    sample_serial_workflow_in_db,
    consume_queue,
    caplog,
):
    """Log an event with the created status, whose value is zero, by name."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.running
    session.commit()
    consumer = _publish_status(in_memory_queue_connection, workflow, RunStatus.created)
    with caplog.at_level(logging.INFO):
        consume_queue(consumer, limit=1)
    assert (
        f"Received workflow_uuid: {workflow.id_} status: RunStatus.created"
        in caplog.text
    )
    assert (
        f"Cannot transition workflow {workflow.id_} from status"
        f" RunStatus.running to RunStatus.created." in caplog.text
    )
    assert _stored_workflow(workflow.id_).status == "running"


@pytest.mark.parametrize(
    "stored_status, published_status",
    [
        (RunStatus.finished, RunStatus.running),
        (RunStatus.running, RunStatus.created),
        (None, RunStatus.running),
    ],
    ids=["finished-workflow", "impossible-transition", "unknown-workflow"],
)
def test_ignored_status_leaves_no_transaction_open(
    in_memory_queue_connection,
    session,
    sample_serial_workflow_in_db,
    consume_queue,
    stored_status,
    published_status,
):
    """End the transaction that reading the workflow of an event starts."""
    workflow = sample_serial_workflow_in_db
    if stored_status:
        workflow.status = stored_status
        session.commit()
    else:
        workflow = SimpleNamespace(id_=uuid4())
    consumer = _publish_status(in_memory_queue_connection, workflow, published_status)
    consume_queue(consumer, limit=1)
    assert not session().in_transaction()


def test_status_change_leaves_no_transaction_open(
    session, sample_serial_workflow_in_db
):
    """End the transaction that acting on a status change starts."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.finished
    session.commit()
    with patch("reana_workflow_controller.consumer._delete_workflow_job"):
        _act_on_workflow_status_change(workflow, RunStatus.finished)
    assert not session().in_transaction()
