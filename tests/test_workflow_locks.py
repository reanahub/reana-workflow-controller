# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""REANA-Workflow-Controller operation lock tests."""

import json
import uuid
from contextlib import contextmanager

import mock
import pytest
from flask import current_app, url_for
from reana_db.database import Session
from reana_db.models import InteractiveSession, RunStatus, Workflow
from reana_db.testing import force_workflow_status
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from reana_workflow_controller.errors import (
    REANAWorkflowBusyError,
    REANAWorkflowLockUnavailableError,
)
from reana_workflow_controller.workflow_locks import (
    WORKFLOW_OPERATION_LOCK_CLASS,
    _workflow_key,
    workflow_operation_locks,
)


@contextmanager
def _engine():
    """Return an engine with connections of its own."""
    engine = create_engine(current_app.config["SQLALCHEMY_DATABASE_URI"])
    try:
        yield engine
    finally:
        engine.dispose()


def _lock_parameters(workflow_id):
    return {"class_": WORKFLOW_OPERATION_LOCK_CLASS, "key": _workflow_key(workflow_id)}


@contextmanager
def _held_by_another_operation(workflow_id):
    """Hold the operation lock of a workflow through a connection of its own."""
    with _engine() as engine, engine.connect() as connection, connection.begin():
        connection.execute(
            text("SELECT pg_advisory_xact_lock(:class_, :key)"),
            _lock_parameters(workflow_id),
        )
        yield


def _is_free(workflow_id):
    """Return whether another connection can take the lock of a workflow."""
    with _engine() as engine, engine.connect() as connection, connection.begin():
        return connection.execute(
            text("SELECT pg_try_advisory_xact_lock(:class_, :key)"),
            _lock_parameters(workflow_id),
        ).scalar()


def _store_status(workflow_id, status):
    """Store a workflow status through a connection of its own."""
    with _engine() as engine, engine.begin() as connection:
        connection.execute(
            text("UPDATE __reana.workflow SET status = :status WHERE id_ = :id"),
            {"status": status.name, "id": str(workflow_id)},
        )


def _stored_status(workflow_id):
    """Return the committed status of a workflow."""
    with _engine() as engine, engine.connect() as connection:
        return connection.execute(
            text("SELECT status FROM __reana.workflow WHERE id_ = :id"),
            {"id": str(workflow_id)},
        ).scalar()


def _set_status(workflow, status):
    force_workflow_status(workflow, status)
    Session.commit()


def test_operation_locks_are_held_until_the_operation_ends(
    app, session, sample_serial_workflow_in_db
):
    """Hold the lock during the operation and release it afterwards."""
    workflow_id = sample_serial_workflow_in_db.id_
    with workflow_operation_locks([workflow_id]):
        assert not _is_free(workflow_id)
    assert _is_free(workflow_id)


def test_operation_locks_refuse_a_workflow_held_elsewhere(
    app, session, sample_serial_workflow_in_db
):
    """Refuse at once, releasing the locks already taken."""
    workflow_id = sample_serial_workflow_in_db.id_
    other_ids = [uuid.uuid4() for _ in range(3)]
    with _held_by_another_operation(workflow_id):
        with pytest.raises(REANAWorkflowBusyError, match="being modified"):
            with workflow_operation_locks(other_ids + [workflow_id]):
                pytest.fail("The operation ran without its lock.")
    assert all(_is_free(other_id) for other_id in other_ids)


def _unavailable_locks():
    return mock.patch(
        "reana_workflow_controller.workflow_locks._get_lock_engine",
        side_effect=OperationalError("SELECT", {}, Exception("down")),
    )


def test_operation_locks_report_an_unavailable_database(app):
    """Report locks that cannot be taken as temporarily unavailable."""
    with _unavailable_locks():
        with pytest.raises(REANAWorkflowLockUnavailableError, match="unavailable"):
            with workflow_operation_locks([uuid.uuid4()]):
                pytest.fail("The operation ran without its lock.")


@pytest.mark.parametrize("operation", ["start", "deleted", "open"])
def test_operations_answer_503_when_their_lock_is_unavailable(
    app,
    session,
    user0,
    sample_serial_workflow_in_db,
    interactive_session_environments,
    operation,
):
    """Answer 503, declared publicly, when the locks cannot be taken."""
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, RunStatus.queued)
    with _unavailable_locks(), mock.patch(
        "reana_workflow_controller.rest.utils.KubernetesWorkflowRunManager"
    ) as kwrm, app.test_client() as client:
        if operation == "open":
            response = _open_session(client, workflow, user0.id_)
        else:
            response = _set_workflow_status(client, workflow, operation, user0.id_)
    assert response.status_code == 503
    assert "temporarily unavailable" in response.json["message"]
    kwrm.assert_not_called()
    assert _stored_status(workflow.id_) == "queued"


def _set_workflow_status(client, workflow, status, user_id):
    return client.put(
        url_for("statuses.set_workflow_status", workflow_id_or_name=workflow.id_),
        query_string={"user": user_id, "status": status},
        content_type="application/json",
        data=json.dumps({}),
    )


def test_start_of_a_workflow_being_modified_is_retryable(
    app, session, user0, sample_serial_workflow_in_db
):
    """Answer 503, which the scheduler retries, without creating resources."""
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, RunStatus.queued)
    with mock.patch(
        "reana_workflow_controller.rest.utils.KubernetesWorkflowRunManager"
    ) as kwrm, _held_by_another_operation(workflow.id_), app.test_client() as client:
        response = _set_workflow_status(client, workflow, "start", user0.id_)
    assert response.status_code == 503
    assert "being modified" in response.json["message"]
    kwrm.assert_not_called()
    assert _stored_status(workflow.id_) == "queued"


def test_start_reads_the_workflow_again_once_locked(
    app, session, user0, sample_serial_workflow_in_db
):
    """Refuse a workflow deleted before the lock, without creating resources."""
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, RunStatus.queued)
    assert workflow.status == RunStatus.queued
    _store_status(workflow.id_, RunStatus.deleted)
    with mock.patch(
        "reana_workflow_controller.rest.utils.KubernetesWorkflowRunManager"
    ) as kwrm, app.test_client() as client:
        response = _set_workflow_status(client, workflow, "start", user0.id_)
    assert response.status_code == 404
    assert "already deleted" in response.json["message"]
    kwrm.assert_not_called()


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


@pytest.mark.parametrize("held", ["workflow", "sharer"])
def test_deletion_of_a_workflow_being_modified_is_refused(
    app, session, user0, sample_serial_workflow_in_db, held
):
    """Refuse to delete while the workflow or a workspace sharer is modified."""
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, RunStatus.finished)
    restart = _restart_of(workflow, RunStatus.queued)
    held_id = workflow.id_ if held == "workflow" else restart.id_
    with _held_by_another_operation(held_id), app.test_client() as client:
        response = _set_workflow_status(client, workflow, "deleted", user0.id_)
    assert response.status_code == 409
    assert response.json["message"] == (
        "Workflow sample_serial_workflow_1.1 is being modified. Please try again."
    )
    assert _stored_status(workflow.id_) == "finished"


@contextmanager
def _session_kubernetes(instantiate=None):
    """Mock the Kubernetes objects of an interactive session."""
    with mock.patch.multiple(
        "reana_workflow_controller.k8s",
        current_k8s_corev1_api_client=mock.DEFAULT,
        current_k8s_networking_api_client=mock.DEFAULT,
        current_k8s_appsv1_api_client=mock.DEFAULT,
        UserSecretsStore=mock.DEFAULT,
    ), mock.patch(
        "reana_workflow_controller.workflow_run_manager"
        ".instantiate_chained_k8s_objects",
        side_effect=instantiate,
    ) as instantiate_objects, mock.patch(
        "reana_workflow_controller.workflow_run_manager.delete_k8s_objects_if_exist"
    ) as delete_objects:
        yield instantiate_objects, delete_objects


def _open_session(client, workflow, user_id):
    return client.post(
        url_for(
            "workflows_session.open_interactive_session",
            workflow_id_or_name=workflow.id_,
            interactive_session_type="jupyter",
        ),
        query_string={"user": user_id},
    )


def test_session_opening_of_a_workflow_being_modified_is_refused(
    app, session, user0, sample_serial_workflow_in_db, interactive_session_environments
):
    """Answer 409 without creating the session objects."""
    workflow = sample_serial_workflow_in_db
    with _session_kubernetes() as (
        instantiate_objects,
        _,
    ), _held_by_another_operation(workflow.id_), app.test_client() as client:
        response = _open_session(client, workflow, user0.id_)
    assert response.status_code == 409
    assert "being modified" in response.json["message"]
    instantiate_objects.assert_not_called()


def test_session_of_a_workflow_deleted_meanwhile_is_removed(
    app, session, user0, sample_serial_workflow_in_db, interactive_session_environments
):
    """Remove the session objects of a workflow deleted during their creation."""
    workflow = sample_serial_workflow_in_db
    _set_status(workflow, RunStatus.queued)

    def delete_meanwhile(*args):
        _store_status(workflow.id_, RunStatus.deleted)

    with _session_kubernetes(delete_meanwhile) as (
        _,
        delete_objects,
    ), app.test_client() as client:
        response = _open_session(client, workflow, user0.id_)
    assert response.status_code == 404
    assert response.json["message"] == (
        "Interactive session can't be opened from a deleted workflow"
    )
    delete_objects.assert_called_once()
    Session.expire_all()
    assert not Session.query(InteractiveSession).count()
    assert _is_free(workflow.id_)


def _row_is_locked(workflow_id):
    """Return whether another transaction holds the row lock of a workflow."""
    with _engine() as engine, engine.connect() as connection, connection.begin():
        try:
            connection.execute(
                text(
                    "SELECT id_ FROM __reana.workflow WHERE id_ = :id "
                    "FOR UPDATE NOWAIT"
                ),
                {"id": str(workflow_id)},
            )
        except OperationalError:
            return True
        return False


def test_failed_session_recording_releases_the_workflow_first(
    app, session, user0, sample_serial_workflow_in_db, interactive_session_environments
):
    """Release the row lock of the workflow before removing the session objects."""
    workflow = sample_serial_workflow_in_db
    locked_during_removal = []
    with _session_kubernetes() as (_, delete_objects), mock.patch(
        "sqlalchemy.orm.session.Session.commit",
        side_effect=OperationalError("COMMIT", {}, Exception("down")),
    ), app.test_client() as client:
        delete_objects.side_effect = lambda *args: locked_during_removal.append(
            _row_is_locked(workflow.id_)
        )
        response = _open_session(client, workflow, user0.id_)
    assert response.status_code == 500
    assert locked_during_removal == [False]
