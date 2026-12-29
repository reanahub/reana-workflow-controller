# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2017, 2018, 2019, 2020, 2021, 2022, 2023, 2024, 2025, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.
"""REANA-Workflow-Controller module tests."""

import datetime
import io
import json
import os
import shutil
import threading
import uuid
from zipfile import ZipFile

import fs
import mock
import pytest
import requests
from flask import current_app, url_for
from kubernetes.client.rest import ApiException
from reana_commons.config import WORKFLOW_RUNTIME_USER_GID, WORKFLOW_RUNTIME_USER_UID
from reana_commons.k8s.secrets import Secret, UserSecrets
from reana_db.database import Session
from reana_db.models import (
    InteractiveSession,
    Job,
    JobCache,
    RunStatus,
    Service,
    ServiceLog,
    ServiceType,
    Workflow,
    WorkspaceRetentionRule,
    UserWorkflow,
)
from reana_workflow_controller.config import (
    REANA_RUNTIME_FS_GROUP_CHANGE_POLICY,
    REANA_RUNTIME_SESSIONS_SUPPLEMENTAL_GROUPS,
)
from reana_workflow_controller.rest.utils import (
    create_workflow_workspace,
    delete_workflow,
)
from reana_workflow_controller.rest.workflows_status import START, STOP
from reana_workflow_controller.workflow_run_manager import WorkflowRunManager
from reana_db.utils import store_workflow_disk_quota, update_users_disk_quota
from sqlalchemy import create_engine, event, text
from werkzeug.utils import secure_filename

status_dict = {
    START: RunStatus.pending,
    STOP: RunStatus.finished,
}


def test_get_workflows(app, session, user0, cwl_workflow_with_name):
    """Test listing all workflows."""
    with app.test_client() as client:
        workflow_uuid = uuid.uuid4()
        workflow_name = "my_test_workflow"
        workflow = Workflow(
            id_=workflow_uuid,
            name=workflow_name,
            status=RunStatus.finished,
            owner_id=user0.id_,
            reana_specification=cwl_workflow_with_name["reana_specification"],
            type_=cwl_workflow_with_name["reana_specification"]["type"],
            logs="",
        )
        session.add(workflow)
        session.commit()
        res = client.get(
            url_for("workflows.get_workflows"),
            query_string={"user": user0.id_, "type": "batch"},
        )
        assert res.status_code == 200
        response_data = json.loads(res.get_data(as_text=True))["items"]
        expected_data = [
            {
                "id": str(workflow.id_),
                "name": workflow.name + ".1",  # Add run_number
                "status": workflow.status.name,
                "user": str(workflow.owner_id),
                "created": response_data[0]["created"],
                "progress": response_data[0]["progress"],
                "services": response_data[0]["services"],
                "size": {"raw": None, "human_readable": None},
                "launcher_url": None,
                "owner_email": user0.email,
                "shared_with": [],
            }
        ]

        assert response_data == expected_data


def test_get_workflows_wrong_user(app):
    """Test list of workflows for unknown user."""
    with app.test_client() as client:
        random_user_uuid = uuid.uuid4()
        res = client.get(
            url_for("workflows.get_workflows"),
            query_string={"user": random_user_uuid, "type": "batch"},
        )
        assert res.status_code == 404


def test_get_workflows_missing_user(app):
    """Test listing all workflows with missing user."""
    with app.test_client() as client:
        res = client.get(
            url_for("workflows.get_workflows"), query_string={"type": "batch"}
        )
        assert res.status_code == 400


def test_get_workflows_missing_type(app, user0):
    """Test listing all workflows with missing type."""
    with app.test_client() as client:
        res = client.get(
            url_for("workflows.get_workflows"), query_string={"user": user0.id_}
        )
        assert res.status_code == 400


def test_get_workflows_include_progress(app, user0, sample_yadage_workflow_in_db):
    """Test listing all workflows without including progress."""
    workflow = sample_yadage_workflow_in_db
    with app.test_client() as client:
        res = client.get(
            url_for("workflows.get_workflows"),
            query_string={
                "user": user0.id_,
                "type": "batch",
                "verbose": "true",
                "include_progress": "false",
            },
        )
        assert res.status_code == 200
        response_data = json.loads(res.get_data(as_text=True))["items"][0]
        assert response_data["id"] == str(workflow.id_)
        # full progress is not included even though verbose is set to True
        assert "finished" not in response_data["progress"]


@pytest.mark.parametrize(
    "quota_usage, expected_size",
    [
        (
            {"disk": {"usage": {"raw": 0, "human_readable": "0 Bytes"}}},
            {"raw": 0, "human_readable": "0 Bytes"},
        ),
        (
            {"disk": {"usage": {"raw": 1024, "human_readable": "1 KiB"}}},
            {"raw": 1024, "human_readable": "1 KiB"},
        ),
        ({}, {"raw": None, "human_readable": None}),
    ],
)
def test_get_workflows_include_workspace_size(
    app, user0, sample_yadage_workflow_in_db, quota_usage, expected_size
):
    """Test listing workflows with recorded and unknown workspace sizes."""
    with app.test_client() as client, mock.patch(
        "reana_db.models.Workflow.get_quota_usage", return_value=quota_usage
    ):
        res = client.get(
            url_for("workflows.get_workflows"),
            query_string={
                "user": user0.id_,
                "type": "batch",
                "include_workspace_size": "true",
            },
        )
        assert res.status_code == 200
        response_data = json.loads(res.get_data(as_text=True))["items"][0]
        assert response_data["size"] == expected_size


def test_get_workflows_include_retention_rules(
    app, user0, sample_yadage_workflow_in_db
):
    """Test listing all workflows without including retention rules."""
    workflow = sample_yadage_workflow_in_db
    with app.test_client() as client:
        res = client.get(
            url_for("workflows.get_workflows"),
            query_string={
                "user": user0.id_,
                "type": "batch",
                "verbose": "true",
                "include_retention_rules": "false",
            },
        )
        assert res.status_code == 200
        response_data = json.loads(res.get_data(as_text=True))["items"][0]
        assert response_data["id"] == str(workflow.id_)
        assert "retention_rules" not in response_data


def test_get_workflows_shared(
    app, user1, user2, sample_yadage_workflow_in_db_owned_by_user1
):
    """Test listing shared workflows."""
    workflow = sample_yadage_workflow_in_db_owned_by_user1
    with app.test_client() as client:
        # share workflow with user2
        res = client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={"user": str(user1.id_)},
            content_type="application/json",
            data=json.dumps({"user_email_to_share_with": user2.email}),
        )
        assert res.status_code == 200

        # list shared workflows for user2
        res = client.get(
            url_for("workflows.get_workflows"),
            query_string={"user": user1.id_, "shared": True, "type": "batch"},
        )
        assert res.status_code == 200
        response_data = json.loads(res.get_data(as_text=True))["items"]
        assert len(response_data) == 1
        assert response_data[0]["id"] == str(workflow.id_)
        assert response_data[0]["shared_with"] == [user2.email]
        assert response_data[0]["owner_email"] == user1.email


def test_get_workflows_shared_by(
    app, user1, user2, sample_yadage_workflow_in_db_owned_by_user1
):
    """Test listing workflows shared by a user."""
    workflow = sample_yadage_workflow_in_db_owned_by_user1
    with app.test_client() as client:
        # share workflow with user2
        res = client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={"user": str(user1.id_)},
            content_type="application/json",
            data=json.dumps({"user_email_to_share_with": user2.email}),
        )
        assert res.status_code == 200

        # list shared workflows for user1
        res = client.get(
            url_for("workflows.get_workflows"),
            query_string={
                "user": user2.id_,
                "shared_by": user1.email,
                "type": "batch",
            },
        )
        assert res.status_code == 200
        response_data = json.loads(res.get_data(as_text=True))["items"]
        assert len(response_data) == 1
        assert response_data[0]["id"] == str(workflow.id_)
        assert response_data[0]["owner_email"] == user1.email


@pytest.mark.parametrize("valid_until_days, is_listed", [(0, True), (-1, False)])
def test_get_workflows_shared_with_me_ignores_expired_shares(
    app,
    session,
    user1,
    user2,
    sample_yadage_workflow_in_db_owned_by_user1,
    valid_until_days,
    is_listed,
):
    """A recipient lists a shared workflow until the share expires."""
    workflow = sample_yadage_workflow_in_db_owned_by_user1
    today = datetime.datetime.combine(datetime.date.today(), datetime.time.min)
    session.add(
        UserWorkflow(
            workflow_id=workflow.id_,
            user_id=user2.id_,
            valid_until=today + datetime.timedelta(days=valid_until_days),
        )
    )
    session.commit()

    with app.test_client() as client:
        for query_string in ({"shared": True}, {"shared_by": "anybody"}):
            res = client.get(
                url_for("workflows.get_workflows"),
                query_string={"user": user2.id_, "type": "batch", **query_string},
            )
            assert res.status_code == 200
            listed_ids = [item["id"] for item in res.json["items"]]
            assert listed_ids == ([str(workflow.id_)] if is_listed else [])


@pytest.mark.parametrize("valid_until_days, has_access", [(1, True), (-1, False)])
def test_workflow_endpoints_apply_share_expiry(
    app,
    session,
    user0,
    user1,
    user2,
    sample_serial_workflow_in_db_owned_by_user1,
    valid_until_days,
    has_access,
):
    """A recipient reads a shared workflow until the share expires."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    today = datetime.datetime.combine(datetime.date.today(), datetime.time.min)
    session.add_all(
        [
            UserWorkflow(
                workflow_id=workflow.id_,
                user_id=user2.id_,
                valid_until=today + datetime.timedelta(days=valid_until_days),
            ),
            # The active share of another user must not give access to user2.
            UserWorkflow(workflow_id=workflow.id_, user_id=user0.id_),
        ]
    )
    session.commit()
    with open(os.path.join(workflow.workspace_path, "result.txt"), "w") as f:
        f.write("result")

    endpoints = [
        ("statuses.get_workflow_status", {}),
        ("statuses.get_workflow_logs", {}),
        ("workspaces.get_files", {}),
        ("workspaces.download_file", {"file_name": "result.txt"}),
    ]
    with app.test_client() as client:
        for endpoint, kwargs in endpoints:
            for user, expected_status in (
                (user1, 200),
                (user2, 200 if has_access else 404),
            ):
                res = client.get(
                    url_for(endpoint, workflow_id_or_name=str(workflow.id_), **kwargs),
                    query_string={"user": str(user.id_)},
                )
                assert res.status_code == expected_status, endpoint

    session.query(UserWorkflow).filter_by(workflow_id=workflow.id_).delete()


def test_get_workflows_shared_with(
    app, user1, user2, sample_yadage_workflow_in_db_owned_by_user1
):
    """Test listing workflows shared with a user."""
    workflow = sample_yadage_workflow_in_db_owned_by_user1
    with app.test_client() as client:
        # share workflow with user2
        res = client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={"user": str(user1.id_)},
            content_type="application/json",
            data=json.dumps({"user_email_to_share_with": user2.email}),
        )
        assert res.status_code == 200

        # list shared workflows for user2
        res = client.get(
            url_for("workflows.get_workflows"),
            query_string={
                "user": user1.id_,
                "shared_with": user2.email,
                "type": "batch",
            },
        )
        assert res.status_code == 200
        response_data = json.loads(res.get_data(as_text=True))["items"]
        assert len(response_data) == 1
        assert response_data[0]["id"] == str(workflow.id_)
        assert response_data[0]["shared_with"] == [user2.email]


def test_get_workflows_shared_by_and_shared_with(
    app, user1, user2, sample_yadage_workflow_in_db_owned_by_user1
):
    """Test listing workflows shared by and shared with a user."""
    workflow = sample_yadage_workflow_in_db_owned_by_user1
    with app.test_client() as client:
        # share workflow with user2
        res = client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={
                "user": str(user1.id_),
                "user_email_to_share_with": user2.email,
            },
        )

        # list shared workflows for user2
        res = client.get(
            url_for("workflows.get_workflows"),
            query_string={
                "user": user2.id_,
                "shared_with": user1.email,
                "shared_by": user1.email,
                "type": "batch",
            },
        )
        assert res.status_code == 400
        response_data = res.get_json()
        assert response_data["message"] == (
            "You cannot filter by shared_by and shared_with at the same time."
        )


def test_create_workflow_with_name(
    app, session, user0, cwl_workflow_with_name, tmp_shared_volume_path
):
    """Test create workflow and its workspace by specifying a name."""
    with app.test_client() as client:
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )
        assert res.status_code == 201
        response_data = json.loads(res.get_data(as_text=True))
        # Check workflow fetch by id
        workflow_by_id = (
            Session.query(Workflow)
            .filter(Workflow.id_ == response_data.get("workflow_id"))
            .first()
        )
        assert workflow_by_id

        # Check workflow fetch by name and that name of created workflow
        # is the same that was supplied to `api.create_workflow`
        workflow_by_name = (
            Session.query(Workflow).filter(Workflow.name == "my_test_workflow").first()
        )
        assert workflow_by_name

        workflow = workflow_by_id

        # Check that the workflow workspace exists
        assert os.path.exists(workflow.workspace_path)


def test_create_workflow_without_name(
    app, session, user0, cwl_workflow_without_name, tmp_shared_volume_path
):
    """Test create workflow and its workspace without specifying a name."""
    with app.test_client() as client:
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(cwl_workflow_without_name),
        )

        assert res.status_code == 201
        response_data = json.loads(res.get_data(as_text=True))

        # Check workflow fetch by id
        workflow_by_id = (
            Session.query(Workflow)
            .filter(Workflow.id_ == response_data.get("workflow_id"))
            .first()
        )
        assert workflow_by_id

        # Check workflow fetch by name and that name of created workflow
        # is the same that was supplied to `api.create_workflow`

        import reana_workflow_controller

        default_workflow_name = (
            reana_workflow_controller.config.DEFAULT_NAME_FOR_WORKFLOWS
        )

        workflow_by_name = (
            Session.query(Workflow)
            .filter(Workflow.name == default_workflow_name)
            .first()
        )
        assert workflow_by_name

        workflow = workflow_by_id

        # Check that the workflow workspace exists
    assert os.path.exists(workflow.workspace_path)


def test_create_workflow_accepts_preallocated_uuid(
    app, session, user0, cwl_workflow_with_name, tmp_shared_volume_path
):
    """The server can reserve the workspace before exposing the workflow row."""
    workflow_id = str(uuid.uuid4())
    payload = dict(cwl_workflow_with_name)
    payload["workflow_id"] = workflow_id

    with app.test_client() as client:
        response = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            json=payload,
        )

    assert response.status_code == 201
    assert response.json["workflow_id"] == workflow_id
    workflow = session.query(Workflow).filter_by(id_=workflow_id).one()
    assert workflow.workspace_path.endswith(workflow_id)


def test_create_workflow_rolls_back_row_and_rules_on_workspace_failure(
    app,
    session,
    user0,
    cwl_workflow_with_name,
    tmp_shared_volume_path,
    monkeypatch,
):
    """Controller creation is one DB unit and cleans partial workspace state."""
    workflow_id = str(uuid.uuid4())
    payload = dict(cwl_workflow_with_name)
    payload.update(
        {
            "workflow_id": workflow_id,
            "retention_rules": [{"workspace_files": "results/**", "retention_days": 7}],
        }
    )
    created_paths = []

    def _partially_create_then_fail(path, **kwargs):
        os.makedirs(path, exist_ok=True)
        created_paths.append(path)
        raise RuntimeError("workspace creation failed")

    monkeypatch.setattr(
        "reana_workflow_controller.rest.workflows.create_workflow_workspace",
        _partially_create_then_fail,
    )

    with app.test_client() as client:
        response = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            json=payload,
        )

    assert response.status_code == 500
    assert session.query(Workflow).filter_by(id_=workflow_id).first() is None
    assert (
        session.query(WorkspaceRetentionRule).filter_by(workflow_id=workflow_id).first()
        is None
    )
    assert len(created_paths) == 1
    assert not os.path.exists(created_paths[0])


def test_create_workflow_wrong_user(
    app, session, tmp_shared_volume_path, cwl_workflow_with_name
):
    """Test create workflow providing unknown user."""
    with app.test_client() as client:
        random_user_uuid = uuid.uuid4()
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": random_user_uuid,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )

        assert res.status_code == 404
        response_data = json.loads(res.get_data(as_text=True))
        workflow = (
            Session.query(Workflow)
            .filter(Workflow.id_ == response_data.get("workflow_id"))
            .first()
        )
        # workflow exists in DB
        assert not workflow


def test_download_missing_file(
    app, user0, cwl_workflow_with_name, tmp_shared_volume_path
):
    """Test download missing file."""
    with app.test_client() as client:
        # create workflow
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )

        assert res.status_code == 201
        response_data = json.loads(res.get_data(as_text=True))
        workflow_uuid = response_data.get("workflow_id")
        file_name = "input.csv"
        res = client.get(
            url_for(
                "workspaces.download_file",
                workflow_id_or_name=workflow_uuid,
                file_name=file_name,
            ),
            query_string={"user": user0.id_},
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )

        assert res.status_code == 404
        response_data = json.loads(res.get_data(as_text=True))
        assert response_data == {"message": "input.csv does not exist."}


def test_download_file(
    app,
    session,
    user0,
    tmp_shared_volume_path,
    cwl_workflow_with_name,
    sample_serial_workflow_in_db,
):
    """Test download file from workspace."""
    with app.test_client() as client:
        # create workflow
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )

        response_data = json.loads(res.get_data(as_text=True))
        workflow_uuid = response_data.get("workflow_id")
        workflow = Session.query(Workflow).filter(Workflow.id_ == workflow_uuid).first()
        # create file
        file_name = "output name.csv"
        file_binary_content = b"1,2,3,4\n5,6,7,8"
        # write file in the workflow workspace under `outputs` directory:
        # we use `secure_filename` here because
        # we use it in server side when adding
        # files
        absolute_path_workflow_workspace = workflow.workspace_path
        file_path = os.path.join(absolute_path_workflow_workspace, file_name)
        # because outputs directory doesn't exist by default
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        with open(file_path, "wb+") as f:
            f.write(file_binary_content)
        res = client.get(
            url_for(
                "workspaces.download_file",
                workflow_id_or_name=workflow_uuid,
                file_name=file_name,
            ),
            query_string={"user": user0.id_},
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )
        assert res.data == file_binary_content


def test_download_file_with_path(
    app, session, user0, tmp_shared_volume_path, cwl_workflow_with_name
):
    """Test download file prepended with path."""
    with app.test_client() as client:
        # create workflow
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )

        response_data = json.loads(res.get_data(as_text=True))
        workflow_uuid = response_data.get("workflow_id")
        workflow = Session.query(Workflow).filter(Workflow.id_ == workflow_uuid).first()
        # create file
        file_name = "first/1991/output.csv"
        file_binary_content = b"1,2,3,4\n5,6,7,8"
        # write file in the workflow workspace under `outputs` directory:
        # we use `secure_filename` here because
        # we use it in server side when adding
        # files
        file_path = os.path.join(workflow.workspace_path, file_name)
        # because outputs directory doesn't exist by default
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        with open(file_path, "wb+") as f:
            f.write(file_binary_content)
        res = client.get(
            url_for(
                "workspaces.download_file",
                workflow_id_or_name=workflow_uuid,
                file_name=file_name,
            ),
            query_string={"user": user0.id_},
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )
        assert res.data == file_binary_content


def test_download_dir_with_refused_file(
    app,
    session,
    user0,
    tmp_shared_volume_path,
    cwl_workflow_with_name,
):
    """Report a file that cannot be downloaded before streaming starts."""
    with app.test_client() as client:
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )
        workflow_uuid = json.loads(res.get_data(as_text=True)).get("workflow_id")
        workflow = Session.query(Workflow).filter(Workflow.id_ == workflow_uuid).first()
        results = os.path.join(workflow.workspace_path, "results")
        os.makedirs(results)
        with open(os.path.join(results, "result.txt"), "w") as f:
            f.write("result")
        os.symlink("result.txt", os.path.join(results, "link.txt"))

        res = client.get(
            url_for(
                "workspaces.download_file",
                workflow_id_or_name=workflow_uuid,
                file_name="results",
            ),
            query_string={"user": user0.id_},
        )
        assert res.status_code == 400
        assert "link.txt" in res.json["message"]


def test_download_dir_or_wildcard(
    app, session, user0, tmp_shared_volume_path, cwl_workflow_with_name
):
    """Test download directory or file(s) matching a wildcard pattern."""

    def _download(pattern, workflow_uuid):
        return client.get(
            url_for(
                "workspaces.download_file",
                workflow_id_or_name=workflow_uuid,
                file_name=pattern,
            ),
            query_string={"user": user0.id_},
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )

    with app.test_client() as client:
        # create workflow
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )

        response_data = json.loads(res.get_data(as_text=True))
        workflow_uuid = response_data.get("workflow_id")
        workflow = Session.query(Workflow).filter(Workflow.id_ == workflow_uuid).first()
        # create files
        files = {
            "foo/1.txt": b"txt in foo dir",
            "foo/bar/1.csv": b"csv in bar dir",
            "foo/bar/baz/2.csv": b"csv in baz dir",
        }
        for file_name, file_binary_content in files.items():
            file_path = os.path.join(workflow.workspace_path, file_name)
            os.makedirs(os.path.dirname(file_path), exist_ok=True)
            with open(file_path, "wb+") as f:
                f.write(file_binary_content)

        # download directory by name
        res = _download("foo", workflow_uuid)
        assert res.headers.get("Content-Type") == "application/zip"
        zipfile = ZipFile(io.BytesIO(res.data))
        assert len(zipfile.filelist) == 3
        for file_name, file_binary_content in files.items():
            assert zipfile.read(file_name) == file_binary_content

        res = _download("foo/bar", workflow_uuid)
        assert res.headers.get("Content-Type") == "application/zip"
        zipfile = ZipFile(io.BytesIO(res.data))
        assert len(zipfile.filelist) == 2
        zipped_file_names = [f.filename for f in zipfile.filelist]
        assert "foo/1.txt" not in zipped_file_names
        assert zipfile.read("foo/bar/1.csv") == files["foo/bar/1.csv"]
        assert zipfile.read("foo/bar/baz/2.csv") == files["foo/bar/baz/2.csv"]

        # download by glob pattern
        res = _download("**/*.csv", workflow_uuid)
        assert res.headers.get("Content-Type") == "application/zip"
        zipfile = ZipFile(io.BytesIO(res.data))
        assert len(zipfile.filelist) == 2
        res = _download("**/1.*", workflow_uuid)
        assert res.headers.get("Content-Type") == "application/zip"
        zipfile = ZipFile(io.BytesIO(res.data))
        assert len(zipfile.filelist) == 2
        res = _download("*/*.txt", workflow_uuid)
        assert res.headers.get("Content-Type") != "application/zip"
        assert res.data == files["foo/1.txt"]


def test_get_files(app, session, user0, tmp_shared_volume_path, cwl_workflow_with_name):
    """Test get files list."""
    with app.test_client() as client:
        # create workflow
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )

        response_data = json.loads(res.get_data(as_text=True))
        workflow_uuid = response_data.get("workflow_id")
        workflow = Session.query(Workflow).filter(Workflow.id_ == workflow_uuid).first()
        # create file
        absolute_path_workflow_workspace = workflow.workspace_path
        fs_ = fs.open_fs(absolute_path_workflow_workspace)
        test_files = []
        for i in range(5):
            file_name = "{0}.csv".format(i)
            subdir_name = str(uuid.uuid4())
            subdir = fs.path.join(subdir_name)
            fs_.makedirs(subdir)
            fs_.touch("{0}/{1}".format(subdir, file_name))
            test_files.append(os.path.join(subdir_name, file_name))

        res = client.get(
            url_for("workspaces.get_files", workflow_id_or_name=workflow_uuid),
            query_string={"user": user0.id_},
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )
        for file_ in json.loads(res.data.decode())["items"]:
            assert file_.get("name") in test_files


def test_htcondor_file_transfer_directory_is_hidden_from_workspace_readers(
    app,
    session,
    user1,
    user2,
    sample_serial_workflow_in_db_owned_by_user1,
):
    """Test hiding internal HTCondor transfer files from workspace readers."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    session.add(UserWorkflow(workflow_id=workflow.id_, user_id=user2.id_))
    session.commit()

    files = {
        "first.txt": b"first result",
        "second.txt": b"second result",
        "reana_job.123.filetransfer/credential.cc": b"kerberos credential",
    }
    for file_name, contents in files.items():
        file_path = os.path.join(workflow.workspace_path, file_name)
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        with open(file_path, "wb") as workspace_file:
            workspace_file.write(contents)

    with app.test_client() as client:
        for user in (user1, user2):
            response = client.get(
                url_for("workspaces.get_files", workflow_id_or_name=workflow.id_),
                query_string={"user": user.id_},
            )
            assert response.status_code == 200
            listed_names = {file_["name"] for file_ in response.get_json()["items"]}
            assert listed_names == {"first.txt", "second.txt"}

            response = client.get(
                url_for("workspaces.get_files", workflow_id_or_name=workflow.id_),
                query_string={"user": user.id_, "file_name": "**/*"},
            )
            assert response.status_code == 200
            listed_names = {file_["name"] for file_ in response.get_json()["items"]}
            assert listed_names == {"first.txt", "second.txt"}

            response = client.get(
                url_for(
                    "workspaces.download_file",
                    workflow_id_or_name=workflow.id_,
                    file_name="**/*",
                ),
                query_string={"user": user.id_},
            )
            assert response.status_code == 200
            with ZipFile(io.BytesIO(response.data)) as archive:
                assert set(archive.namelist()) == {"first.txt", "second.txt"}

            response = client.get(
                url_for(
                    "workspaces.download_file",
                    workflow_id_or_name=workflow.id_,
                    file_name="reana_job.123.filetransfer/credential.cc",
                ),
                query_string={"user": user.id_},
            )
            assert response.status_code == 404


def test_get_files_deleted_workflow(
    app, user0, tmp_shared_volume_path, cwl_workflow_with_name
):
    """Test get files list of a deleted workflow without a workspace."""
    with app.test_client() as client:
        # create workflow
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )

        response_data = json.loads(res.get_data(as_text=True))
        workflow_uuid = response_data.get("workflow_id")

        # delete workflow
        res = client.put(
            url_for(
                "statuses.set_workflow_status",
                workflow_id_or_name=workflow_uuid,
            ),
            query_string={"user": user0.id_, "status": "deleted"},
            content_type="application/json",
            data=json.dumps({}),
        )
        assert res.status_code == 200

        workflow = Session.query(Workflow).filter(Workflow.id_ == workflow_uuid).first()
        assert workflow.status == RunStatus.deleted
        assert not os.path.exists(workflow.workspace_path)

        # get list of files
        res = client.get(
            url_for("workspaces.get_files", workflow_id_or_name=workflow_uuid),
            query_string={"user": user0.id_},
            content_type="application/json",
        )
        assert res.status_code == 404


def test_get_files_unknown_workflow(app, user0):
    """Test get list of files for non existing workflow."""
    with app.test_client() as client:
        # create workflow
        random_workflow_uuid = str(uuid.uuid4())
        res = client.get(
            url_for("workspaces.get_files", workflow_id_or_name=random_workflow_uuid),
            query_string={"user": user0.id_},
            content_type="application/json",
        )

        assert res.status_code == 404
        response_data = json.loads(res.get_data(as_text=True))
        expected_data = {
            "message": "REANA_WORKON is set to {0}, but "
            "that workflow does not exist. "
            "Please set your REANA_WORKON environment "
            "variable appropriately.".format(random_workflow_uuid)
        }
        assert response_data == expected_data


def test_get_workflow_status_with_uuid(
    app, session, user0, cwl_workflow_with_name, tmp_shared_volume_path
):
    """Test get workflow status."""
    with app.test_client() as client:
        # create workflow
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )

        response_data = json.loads(res.get_data(as_text=True))
        workflow_uuid = response_data.get("workflow_id")
        workflow = Session.query(Workflow).filter(Workflow.id_ == workflow_uuid).first()

        res = client.get(
            url_for("statuses.get_workflow_status", workflow_id_or_name=workflow_uuid),
            query_string={"user": user0.id_},
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )
        json_response = json.loads(res.data.decode())
        assert json_response.get("status") == workflow.status.name
        workflow.status = RunStatus.finished
        session.commit()

        res = client.get(
            url_for("statuses.get_workflow_status", workflow_id_or_name=workflow_uuid),
            query_string={"user": user0.id_},
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )
        json_response = json.loads(res.data.decode())
        assert json_response.get("status") == workflow.status.name


def test_get_workflow_status_with_name(app, session, user0, cwl_workflow_with_name):
    """Test get workflow status."""
    with app.test_client() as client:
        # create workflow
        workflow_uuid = uuid.uuid4()
        workflow_name = "my_test_workflow"
        workflow = Workflow(
            id_=workflow_uuid,
            name=workflow_name,
            status=RunStatus.finished,
            owner_id=user0.id_,
            reana_specification=cwl_workflow_with_name["reana_specification"],
            type_=cwl_workflow_with_name["reana_specification"]["type"],
            logs="",
        )
        session.add(workflow)
        session.commit()

        workflow = (
            Session.query(Workflow).filter(Workflow.name == workflow_name).first()
        )

        res = client.get(
            url_for(
                "statuses.get_workflow_status", workflow_id_or_name=workflow_name + ".1"
            ),
            query_string={"user": user0.id_},
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )
        json_response = json.loads(res.data.decode())

        assert json_response.get("status") == workflow.status.name
        workflow.status = RunStatus.finished
        session.commit()

        res = client.get(
            url_for(
                "statuses.get_workflow_status", workflow_id_or_name=workflow_name + ".1"
            ),
            query_string={"user": user0.id_},
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )
        json_response = json.loads(res.data.decode())
        assert json_response.get("status") == workflow.status.name


def test_get_workflow_status_does_not_fetch_job_logs(
    app, user0, sample_serial_workflow_in_db
):
    """The status reply has no job logs, and fetching it reads none."""
    workflow = sample_serial_workflow_in_db
    with app.test_client() as client, mock.patch(
        "reana_workflow_controller.rest.workflows_status.build_workflow_logs"
    ) as build_logs, mock.patch(
        "reana_workflow_controller.opensearch.build_opensearch_log_fetcher"
    ) as build_fetcher:
        res = client.get(
            url_for("statuses.get_workflow_status", workflow_id_or_name=workflow.id_),
            query_string={"user": user0.id_},
        )
    assert res.status_code == 200
    assert "logs" not in res.json
    assert res.json["id"] == str(workflow.id_)
    assert res.json["status"] == workflow.status.name
    build_logs.assert_not_called()
    build_fetcher.assert_not_called()


def test_get_workflow_status_does_not_read_job_log_column(
    app, session, user0, sample_serial_workflow_in_db
):
    """No SQL statement of a status request reads the logs of jobs."""
    workflow = sample_serial_workflow_in_db
    session.add(
        Job(
            workflow_uuid=workflow.id_,
            job_name="gendata",
            prettified_cmd="python gendata.py",
            logs="job output",
        )
    )
    session.commit()
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", record)
    try:
        with app.test_client() as client:
            res = client.get(
                url_for(
                    "statuses.get_workflow_status", workflow_id_or_name=workflow.id_
                ),
                query_string={"user": user0.id_},
            )
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert res.status_code == 200
    assert res.json["progress"]["current_step_name"] == "gendata"
    assert res.json["progress"]["current_command"] == "python gendata.py"
    job_selects = [s for s in statements if "FROM __reana.job" in s]
    assert job_selects
    assert not any("job.logs" in s for s in job_selects)


def test_get_workflow_status_unauthorized(
    app, user0, cwl_workflow_with_name, tmp_shared_volume_path
):
    """Test get workflow status unauthorized."""
    with app.test_client() as client:
        # create workflow
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )

        response_data = json.loads(res.get_data(as_text=True))
        workflow_created_uuid = response_data.get("workflow_id")
        random_user_uuid = uuid.uuid4()
        res = client.get(
            url_for(
                "statuses.get_workflow_status",
                workflow_id_or_name=workflow_created_uuid,
            ),
            query_string={"user": random_user_uuid},
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )
        assert res.status_code == 404


def test_get_workflow_status_unknown_workflow(app, user0, cwl_workflow_with_name):
    """Test get workflow status for unknown workflow."""
    with app.test_client() as client:
        # create workflow
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={"user": user0.id_},
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )
        random_workflow_uuid = uuid.uuid4()
        res = client.get(
            url_for(
                "statuses.get_workflow_status", workflow_id_or_name=random_workflow_uuid
            ),
            query_string={"user": user0.id_},
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )
        assert res.status_code == 404


def test_set_workflow_status(
    app,
    corev1_api_client_with_user_secrets,
    user_secrets,
    session,
    user0,
    yadage_workflow_with_name,
    tmp_shared_volume_path,
):
    """Test set workflow status "Start"."""
    with app.test_client() as client:
        # create workflow
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(yadage_workflow_with_name),
        )

        response_data = json.loads(res.get_data(as_text=True))
        workflow_created_uuid = response_data.get("workflow_id")
        workflow = (
            Session.query(Workflow)
            .filter(Workflow.id_ == workflow_created_uuid)
            .first()
        )
        assert workflow.status == RunStatus.created
        payload = START
        with mock.patch(
            "reana_workflow_controller.workflow_run_manager."
            "current_k8s_batchv1_api_client"
        ) as k8s_api_client:
            # provide user secret store
            with mock.patch(
                "reana_commons.k8s.secrets." "current_k8s_corev1_api_client",
                corev1_api_client_with_user_secrets(user_secrets),
            ):
                # set workflow status to START
                res = client.put(
                    url_for(
                        "statuses.set_workflow_status",
                        workflow_id_or_name=workflow_created_uuid,
                    ),
                    query_string={"user": user0.id_, "status": "start"},
                )
                json_response = json.loads(res.data.decode())
                assert json_response.get("status") == status_dict[payload].name
                k8s_api_client.create_namespaced_job.assert_called_once()


def test_start_already_started_workflow(
    app,
    session,
    user0,
    corev1_api_client_with_user_secrets,
    user_secrets,
    yadage_workflow_with_name,
    tmp_shared_volume_path,
):
    """Test start workflow twice."""
    with app.test_client() as client:
        os.environ["TESTS"] = "True"
        # create workflow
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(yadage_workflow_with_name),
        )

        response_data = json.loads(res.get_data(as_text=True))
        workflow_created_uuid = response_data.get("workflow_id")
        workflow = (
            Session.query(Workflow)
            .filter(Workflow.id_ == workflow_created_uuid)
            .first()
        )
        assert workflow.status == RunStatus.created
        payload = START
        with mock.patch(
            "reana_workflow_controller.workflow_run_manager."
            "current_k8s_batchv1_api_client"
        ):
            # provide user secret store
            with mock.patch(
                "reana_commons.k8s.secrets." "current_k8s_corev1_api_client",
                corev1_api_client_with_user_secrets(user_secrets),
            ):
                # set workflow status to START
                res = client.put(
                    url_for(
                        "statuses.set_workflow_status",
                        workflow_id_or_name=workflow_created_uuid,
                    ),
                    query_string={"user": user0.id_, "status": "start"},
                )
                json_response = json.loads(res.data.decode())
                assert json_response.get("status") == status_dict[payload].name
                res = client.put(
                    url_for(
                        "statuses.set_workflow_status",
                        workflow_id_or_name=workflow_created_uuid,
                    ),
                    query_string={"user": user0.id_, "status": "start"},
                )
                json_response = json.loads(res.data.decode())
                assert res.status_code == 409
                expected_message = (
                    "Workflow {0} could not be started because"
                    " it is already pending."
                ).format(workflow_created_uuid)
                assert json_response.get("message") == expected_message


@pytest.mark.parametrize(
    "current_status, expected_status, expected_http_status_code, "
    "k8s_stop_call_count, should_update_logs",
    [
        (RunStatus.created, RunStatus.created, 409, 0, False),
        (RunStatus.running, RunStatus.stopped, 200, 1, True),
        (RunStatus.failed, RunStatus.failed, 409, 0, False),
        (RunStatus.finished, RunStatus.finished, 409, 0, False),
    ],
)
def test_stop_workflow(
    current_status,
    expected_status,
    expected_http_status_code,
    k8s_stop_call_count,
    should_update_logs,
    app,
    user0,
    yadage_workflow_with_name,
    sample_serial_workflow_in_db,
    session,
):
    """Test stop workflow."""
    with app.test_client() as client:
        sample_serial_workflow_in_db.status = current_status
        session.add(sample_serial_workflow_in_db)
        session.commit()
        workflow_engine_logs = "these are the logs of workflow-engine"
        with mock.patch(
            "reana_workflow_controller.consumer.current_k8s_batchv1_api_client"
        ) as batch_api_mock, mock.patch(
            "reana_workflow_controller.consumer._get_workflow_engine_pod_logs"
        ) as get_logs_mock:
            get_logs_mock.return_value = workflow_engine_logs
            res = client.put(
                url_for(
                    "statuses.set_workflow_status",
                    workflow_id_or_name=sample_serial_workflow_in_db.name,
                ),
                query_string={"user": user0.id_, "status": "stop"},
            )
            assert sample_serial_workflow_in_db.status == expected_status
            assert res.status_code == expected_http_status_code
            assert (
                batch_api_mock.delete_namespaced_job.call_count == k8s_stop_call_count
            )
            if should_update_logs:
                assert workflow_engine_logs in sample_serial_workflow_in_db.logs


def test_stop_workflow_despite_gitlab_errors(
    app, user0, sample_serial_workflow_in_db, session
):
    """Stop a workflow launched from GitLab while GitLab cannot be reached."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.running
    workflow.git_repo = "foo/bar"
    workflow.git_ref = "abc123"
    session.commit()
    with app.test_client() as client, mock.patch(
        "reana_workflow_controller.consumer.current_k8s_batchv1_api_client"
    ) as batch_api_mock, mock.patch(
        "reana_workflow_controller.consumer._get_workflow_engine_pod_logs",
        return_value="engine logs",
    ), mock.patch(
        "reana_workflow_controller.consumer._update_commit_status",
        side_effect=requests.ConnectionError("GitLab cannot be reached"),
    ):
        res = client.put(
            url_for(
                "statuses.set_workflow_status",
                workflow_id_or_name=workflow.name,
            ),
            query_string={"user": user0.id_, "status": "stop"},
        )
    assert res.status_code == 200
    assert res.json["status"] == "stopped"
    assert workflow.status == RunStatus.stopped
    batch_api_mock.delete_namespaced_job.assert_called_once()


def test_stop_workflow_reports_failed_job_deletion(
    app, user0, sample_serial_workflow_in_db, session
):
    """Report a stop that failed, and keep the workflow running."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.running
    session.commit()
    with app.test_client() as client, mock.patch(
        "reana_workflow_controller.consumer.current_k8s_batchv1_api_client"
    ) as batch_api_mock, mock.patch(
        "reana_workflow_controller.consumer._get_workflow_engine_pod_logs",
        return_value="engine logs",
    ):
        batch_api_mock.delete_namespaced_job.side_effect = ApiException(
            reason="Internal Server Error", status=500
        )
        res = client.put(
            url_for(
                "statuses.set_workflow_status",
                workflow_id_or_name=workflow.name,
            ),
            query_string={"user": user0.id_, "status": "stop"},
        )
    assert res.status_code == 500
    assert res.json["message"] == (
        f"Workflow {workflow.id_} could not be stopped. Please try again."
    )
    assert workflow.status == RunStatus.running


def test_set_workflow_status_unauthorized(
    app, user0, yadage_workflow_with_name, tmp_shared_volume_path
):
    """Test set workflow status unauthorized."""
    with app.test_client() as client:
        # create workflow
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(yadage_workflow_with_name),
        )

        response_data = json.loads(res.get_data(as_text=True))
        workflow_created_uuid = response_data.get("workflow_id")
        random_user_uuid = uuid.uuid4()
        payload = START
        res = client.put(
            url_for(
                "statuses.set_workflow_status",
                workflow_id_or_name=workflow_created_uuid,
            ),
            query_string={"user": random_user_uuid, "status": payload},
            content_type="application/json",
        )
        assert res.status_code == 404


def test_set_workflow_status_unknown_workflow(
    app, user0, yadage_workflow_with_name, tmp_shared_volume_path
):
    """Test set workflow status for unknown workflow."""
    with app.test_client() as client:
        # create workflow
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(yadage_workflow_with_name),
        )
        random_workflow_uuid = uuid.uuid4()
        payload = START
        res = client.put(
            url_for(
                "statuses.set_workflow_status", workflow_id_or_name=random_workflow_uuid
            ),
            query_string={"user": user0.id_, "status": payload},
            content_type="application/json",
            data=json.dumps({}),
        )
        assert res.status_code == 404


def test_upload_file(
    app, session, user0, tmp_shared_volume_path, cwl_workflow_with_name
):
    """Test upload file."""
    with app.test_client() as client:
        # create workflow
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )

        response_data = json.loads(res.get_data(as_text=True))
        workflow_uuid = response_data.get("workflow_id")
        workflow = Session.query(Workflow).filter(Workflow.id_ == workflow_uuid).first()
        # create file
        file_name = "dataset.csv"
        file_binary_content = b"1,2,3,4\n5,6,7,8"

        res = client.post(
            url_for("workspaces.upload_file", workflow_id_or_name=workflow_uuid),
            query_string={"user": user0.id_, "file_name": file_name},
            content_type="application/octet-stream",
            input_stream=io.BytesIO(file_binary_content),
        )
        assert res.status_code == 200
        # remove workspace directory from path
        workflow_workspace = workflow.workspace_path

        # we use `secure_filename` here because
        # we use it in server side when adding
        # files
        absolute_file_path = os.path.join(
            workflow_workspace, secure_filename(file_name)
        )

        with open(absolute_file_path, "rb") as f:
            assert f.read() == file_binary_content


def test_upload_file_unknown_workflow(app, user0):
    """Test upload file to non existing workflow."""
    with app.test_client() as client:
        random_workflow_uuid = uuid.uuid4()
        # create file
        file_name = "dataset.csv"
        file_binary_content = b"1,2,3,4\n5,6,7,8"

        res = client.post(
            url_for("workspaces.upload_file", workflow_id_or_name=random_workflow_uuid),
            query_string={"user": user0.id_, "file_name": file_name},
            content_type="application/octet-stream",
            input_stream=io.BytesIO(file_binary_content),
        )
        assert res.status_code == 404


def test_delete_file(app, user0, sample_serial_workflow_in_db):
    """Test delete file."""
    # Move to fixture
    from flask import current_app

    create_workflow_workspace(sample_serial_workflow_in_db.workspace_path)
    file_name = "dataset.csv"
    file_binary_content = b"1,2,3,4\n5,6,7,8"
    abs_path_to_file = os.path.join(
        sample_serial_workflow_in_db.workspace_path, file_name
    )
    with open(abs_path_to_file, "wb+") as f:
        f.write(file_binary_content)
    assert os.path.exists(abs_path_to_file)
    with app.test_client() as client:
        res = client.delete(
            url_for(
                "workspaces.delete_file",
                workflow_id_or_name=sample_serial_workflow_in_db.id_,
                file_name=file_name,
            ),
            query_string={"user": user0.id_},
        )
        assert res.status_code == 200
        assert not os.path.exists(abs_path_to_file)


def _stored_disk_usage(workflow):
    """Return the stored disk usage of a workflow and of its owner.

    Read them through a connection of their own, so as to see only what was
    committed.
    """
    engine = create_engine(current_app.config["SQLALCHEMY_DATABASE_URI"])
    try:
        with engine.connect() as connection:
            workflow_usage = connection.execute(
                text(
                    "SELECT wr.quota_used FROM __reana.workflow_resource wr"
                    " JOIN __reana.resource r ON r.id_ = wr.resource_id"
                    " WHERE wr.workflow_id = :workflow AND r.type_ = 'disk'"
                ),
                {"workflow": str(workflow.id_)},
            ).scalar()
            user_usage = connection.execute(
                text(
                    "SELECT ur.quota_used FROM __reana.user_resource ur"
                    " JOIN __reana.resource r ON r.id_ = ur.resource_id"
                    " WHERE ur.user_id = :user AND r.type_ = 'disk'"
                ),
                {"user": str(workflow.owner_id)},
            ).scalar()
    finally:
        engine.dispose()
    return workflow_usage or 0, user_usage or 0


def _upload(client, workflow, content):
    """Upload a file to the workspace of a workflow."""
    return client.post(
        url_for("workspaces.upload_file", workflow_id_or_name=workflow.id_),
        query_string={"user": workflow.owner_id, "file_name": "dataset.csv"},
        content_type="application/octet-stream",
        input_stream=io.BytesIO(content),
    )


def _delete(client, workflow):
    """Delete a file from the workspace of a workflow."""
    return client.delete(
        url_for(
            "workspaces.delete_file",
            workflow_id_or_name=workflow.id_,
            file_name="dataset.csv",
        ),
        query_string={"user": workflow.owner_id},
    )


_DISK_QUOTA_UPDATES = mock.patch(
    "reana_db.utils.WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY", ["disk"]
)
"""Enable the disk usage updates, which tests skip by default."""


@_DISK_QUOTA_UPDATES
@pytest.mark.parametrize("change", [_upload, _delete])
def test_workspace_disk_usage_updates_are_stored_together(
    app, session, user0, sample_serial_workflow_in_db, change
):
    """Store the workflow and user disk usage of a file change together."""
    workflow = sample_serial_workflow_in_db
    create_workflow_workspace(workflow.workspace_path)
    with open(os.path.join(workflow.workspace_path, "dataset.csv"), "wb") as f:
        f.write(b"1,2,3,4")
    store_workflow_disk_quota(workflow, disk_bytes=100, override_policy_checks=True)
    stored = _stored_disk_usage(workflow)
    with mock.patch(
        "reana_workflow_controller.rest.workflows_workspace.update_users_disk_quota",
        side_effect=RuntimeError("The user usage cannot be updated."),
    ):
        with app.test_client() as client:
            arguments = (b"5,6,7,8",) if change is _upload else ()
            res = change(client, workflow, *arguments)
    assert res.status_code == 500
    assert _stored_disk_usage(workflow) == stored


@_DISK_QUOTA_UPDATES
def test_upload_is_counted_once_despite_a_user_usage_recalculation(
    app, session, user0, sample_serial_workflow_in_db
):
    """Count an uploaded file once when the user usage is recalculated meanwhile."""
    workflow = sample_serial_workflow_in_db
    create_workflow_workspace(workflow.workspace_path)
    # Start from a stored usage, to which the upload adds its size.
    store_workflow_disk_quota(workflow, disk_bytes=0, override_policy_checks=True)
    user_id = workflow.owner_id
    content = b"1,2,3,4\n5,6,7,8"

    recalculated_first = []

    def recalculate():
        # Run in a session of its own, as a concurrent request would.
        from reana_db.models import User

        try:
            user = Session.query(User).filter(User.id_ == user_id).one()
            update_users_disk_quota(user=user, override_policy_checks=True)
        finally:
            Session.remove()

    def recalculate_then_update(*args, **kwargs):
        thread = threading.Thread(target=recalculate)
        thread.start()
        thread.join(10)
        recalculated_first.append(not thread.is_alive())
        return update_users_disk_quota(*args, **kwargs)

    with mock.patch(
        "reana_workflow_controller.rest.workflows_workspace.update_users_disk_quota",
        side_effect=recalculate_then_update,
    ), mock.patch(
        "threading.excepthook",
        side_effect=lambda args: recalculated_first.append(False),
    ):
        with app.test_client() as client:
            res = _upload(client, workflow, content)
    assert res.status_code == 200
    # The recalculation ended, without errors, before the user usage update.
    assert recalculated_first == [True]
    assert _stored_disk_usage(workflow) == (len(content), len(content))


def test_owner_can_delete_htcondor_file_transfer_cache(
    app, user0, sample_serial_workflow_in_db
):
    """Test that owners can delete internal HTCondor transfer files."""
    workflow = sample_serial_workflow_in_db
    directory_name = "reana_job.123.filetransfer"
    directory_path = os.path.join(workflow.workspace_path, directory_name)
    os.makedirs(directory_path)
    cache_path = os.path.join(directory_path, "credential.cc")
    with open(cache_path, "wb") as cache:
        cache.write(b"kerberos credential")

    with app.test_client() as client:
        res = client.delete(
            url_for(
                "workspaces.delete_file",
                workflow_id_or_name=workflow.id_,
                file_name=os.path.join(directory_name, "credential.cc"),
            ),
            query_string={"user": user0.id_},
        )

    assert res.status_code == 200
    assert not os.path.exists(cache_path)


@pytest.mark.parametrize(
    "opensearch_return_value",
    [
        ("test logs\ntest logs\n"),
        (""),
        (None),
    ],
)
def test_get_created_workflow_logs(
    opensearch_return_value,
    app,
    user0,
    cwl_workflow_with_name,
    tmp_shared_volume_path,
    session,
):
    """Test get workflow logs."""
    from reana_workflow_controller.opensearch import OpenSearchLogFetcher

    with mock.patch.object(
        OpenSearchLogFetcher, "fetch_logs", return_value=opensearch_return_value
    ) as mock_method, mock.patch(
        "reana_workflow_controller.opensearch.REANA_OPENSEARCH_ENABLED", True
    ):
        with app.test_client() as client:
            # create workflow
            res = client.post(
                url_for("workflows.create_workflow"),
                query_string={
                    "user": user0.id_,
                    "workspace_root_path": tmp_shared_volume_path,
                },
                content_type="application/json",
                data=json.dumps(cwl_workflow_with_name),
            )
            response_data = json.loads(res.get_data(as_text=True))
            workflow_uuid = response_data.get("workflow_id")
            workflow_name = response_data.get("workflow_name")

            # create a job for the workflow
            workflow_job = Job(
                id_=uuid.UUID("9a22c3a4-6d72-4812-93e7-7e0efdeb985d"),
                workflow_uuid=workflow_uuid,
            )
            workflow_job.status = "running"
            workflow_job.logs = "test job logs"
            session.add(workflow_job)
            session.commit()

            res = client.get(
                url_for(
                    "statuses.get_workflow_logs", workflow_id_or_name=workflow_uuid
                ),
                query_string={"user": user0.id_},
                content_type="application/json",
                data=json.dumps(None),
            )
            assert res.status_code == 200
            response_data = json.loads(res.get_data(as_text=True))
            expected_data = {
                "workflow_id": workflow_uuid,
                "workflow_name": workflow_name,
                "user": str(user0.id_),
                "live_logs_enabled": False,
                "page": 1,
                "size": None,
                "total": 1,
                "has_next": False,
                "has_prev": False,
                "logs": {
                    "workflow_logs": opensearch_return_value or "",
                    "job_logs": [
                        {
                            "id": str(workflow_job.id_),
                            "job_name": None,
                            "status": workflow_job.status.name,
                            "compute_backend": None,
                            "backend_job_id": None,
                            "docker_img": None,
                            "cmd": None,
                            "logs": opensearch_return_value or workflow_job.logs,
                            "started_at": None,
                            "finished_at": None,
                        }
                    ],
                    "service_logs": {},
                    "engine_specific": None,
                },
            }
            assert response_data == expected_data
            assert mock_method.call_count == 2


def test_get_created_workflow_logs_by_steps(
    app,
    user0,
    cwl_workflow_with_name,
    tmp_shared_volume_path,
    session,
):
    """Test get workflow logs, filtering by steps."""
    with app.test_client() as client:
        # Create the workflow
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(cwl_workflow_with_name),
        )

        # Get the generated workflow UUID
        response_data = json.loads(res.get_data(as_text=True))
        workflow_uuid = response_data.get("workflow_id")
        workflow_name = response_data.get("workflow_name")

        # Create a job for the workflow
        workflow_job = Job(
            id_=uuid.UUID("9a22c3a4-6d72-4812-93e7-7e0efdeb985d"),
            workflow_uuid=workflow_uuid,
        )
        workflow_job.status = "running"
        workflow_job.logs = "test job logs"
        workflow_job.job_name = "gendata"
        session.add(workflow_job)
        session.commit()

        # Call the API to fetch the workflow logs, filtering by steps
        res = client.get(
            url_for("statuses.get_workflow_logs", workflow_id_or_name=workflow_uuid),
            query_string={"user": user0.id_},
            content_type="application/json",
            data=json.dumps(["gendata", "fitdata"]),
        )

        # Expect a successful response
        assert res.status_code == 200

        # Check the response data is as expected
        response_data = json.loads(res.get_data(as_text=True))
        expected_data = {
            "workflow_id": workflow_uuid,
            "workflow_name": workflow_name,
            "user": str(user0.id_),
            "live_logs_enabled": False,
            "page": 1,
            "size": None,
            "total": 1,
            "has_next": False,
            "has_prev": False,
            "logs": {
                "workflow_logs": None,
                "job_logs": [
                    {
                        "id": str(workflow_job.id_),
                        "job_name": workflow_job.job_name,
                        "status": workflow_job.status.name,
                        "compute_backend": None,
                        "backend_job_id": None,
                        "docker_img": None,
                        "cmd": None,
                        "logs": "test job logs",
                        "started_at": None,
                        "finished_at": None,
                    }
                ],
                "service_logs": {},
                "engine_specific": None,
            },
        }
        assert response_data == expected_data


def _get_logs(app, workflow, query=None):
    """Return the logs reply of a workflow."""
    with app.test_client() as client:
        res = client.get(
            url_for("statuses.get_workflow_logs", workflow_id_or_name=workflow.id_),
            query_string={"user": workflow.owner_id, **(query or {})},
        )
    assert res.status_code == 200
    return res.json


def _add_jobs(session, workflow, jobs):
    """Add jobs with the given UUIDs, names and creation times."""
    for id_, name, created in jobs:
        session.add(
            Job(
                id_=uuid.UUID(id_),
                workflow_uuid=workflow.id_,
                job_name=name,
                created=created,
                logs=f"{name} output",
            )
        )
    session.commit()


JOBS = [
    ("00000000-0000-4000-8000-000000000003", "fit", datetime.datetime(2026, 1, 2)),
    ("00000000-0000-4000-8000-000000000002", "gen", datetime.datetime(2026, 1, 1)),
    ("00000000-0000-4000-8000-000000000001", "gen", datetime.datetime(2026, 1, 1)),
]


def test_get_workflow_logs_orders_jobs(app, session, sample_serial_workflow_in_db):
    """Jobs come in creation order, with the job UUID breaking ties."""
    _add_jobs(session, sample_serial_workflow_in_db, JOBS)
    reply = _get_logs(app, sample_serial_workflow_in_db)
    assert [job["id"] for job in reply["logs"]["job_logs"]] == [
        JOBS[2][0],
        JOBS[1][0],
        JOBS[0][0],
    ]
    assert "workflow_uuid" not in reply["logs"]["job_logs"][0]


@pytest.mark.parametrize(
    "query, ids, pagination",
    [
        (
            {"page": 2, "size": 1},
            [JOBS[1][0]],
            {"page": 2, "size": 1, "total": 3, "has_next": True, "has_prev": True},
        ),
        (
            {"page": 2, "size": 2},
            [JOBS[0][0]],
            {"page": 2, "size": 2, "total": 3, "has_next": False, "has_prev": True},
        ),
        (
            {"page": 5, "size": 2},
            [],
            {"page": 5, "size": 2, "total": 3, "has_next": False, "has_prev": True},
        ),
        (
            {"page": 3},
            [JOBS[2][0], JOBS[1][0], JOBS[0][0]],
            {"page": 1, "size": None, "total": 3, "has_next": False, "has_prev": False},
        ),
    ],
)
def test_get_workflow_logs_paginates_jobs(
    app, session, sample_serial_workflow_in_db, query, ids, pagination
):
    """Only the jobs are paginated, and the reply says how."""
    _add_jobs(session, sample_serial_workflow_in_db, JOBS)
    reply = _get_logs(app, sample_serial_workflow_in_db, query)
    assert [job["id"] for job in reply["logs"]["job_logs"]] == ids
    assert {key: reply[key] for key in pagination} == pagination


def test_get_workflow_logs_counts_jobs_of_steps(
    app, session, sample_serial_workflow_in_db
):
    """The total counts the jobs of the requested steps."""
    _add_jobs(session, sample_serial_workflow_in_db, JOBS)
    with app.test_client() as client:
        res = client.get(
            url_for(
                "statuses.get_workflow_logs",
                workflow_id_or_name=sample_serial_workflow_in_db.id_,
            ),
            query_string={
                "user": sample_serial_workflow_in_db.owner_id,
                "page": 1,
                "size": 1,
            },
            json=["gen"],
        )
    assert res.json["total"] == 2
    assert res.json["has_next"] is True
    assert [job["id"] for job in res.json["logs"]["job_logs"]] == [JOBS[2][0]]


@pytest.mark.parametrize(
    "stored, returned", [("", ""), (None, None), ("output", "output")]
)
def test_get_workflow_logs_keeps_empty_logs(
    app, session, sample_serial_workflow_in_db, stored, returned
):
    """A recorded empty log stays empty, and a missing one is null."""
    workflow = sample_serial_workflow_in_db
    session.add(Job(workflow_uuid=workflow.id_, job_name="", logs=stored))
    workflow.logs = stored
    session.commit()
    reply = _get_logs(app, workflow)
    job = reply["logs"]["job_logs"][0]
    assert job["logs"] == returned
    assert job["job_name"] is None
    assert reply["logs"]["workflow_logs"] == returned


@pytest.mark.parametrize(
    "stored, returned",
    [("", None), ({}, {}), ({"dag": {"edges": []}}, {"dag": {"edges": []}})],
)
def test_get_workflow_logs_returns_engine_specific_objects(
    app, session, sample_serial_workflow_in_db, stored, returned
):
    """Only an object is returned as engine-specific information."""
    sample_serial_workflow_in_db.engine_specific = stored
    session.commit()
    reply = _get_logs(app, sample_serial_workflow_in_db)
    assert reply["logs"]["engine_specific"] == returned


def test_get_workflow_logs_returns_service_logs(
    app, session, sample_serial_workflow_in_db
):
    """Scheduler logs come first, and older entries get null pod details."""
    workflow = sample_serial_workflow_in_db
    service = Service(name="dask-service-1", uri="uri", type_=ServiceType.dask)
    workflow.services.append(service)
    session.add(service)
    session.commit()
    first = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
    second = datetime.datetime(2026, 1, 2, tzinfo=datetime.timezone.utc)
    session.add_all(
        [
            ServiceLog(
                service_id=service.id_,
                event_time=first,
                log={"component": "worker", "content": "old worker"},
            ),
            ServiceLog(
                service_id=service.id_,
                event_time=second,
                log={
                    "component": "scheduler",
                    "pod": "pod-s",
                    "pod_uid": "uid-s",
                    "content": "scheduler",
                },
            ),
            ServiceLog(
                service_id=service.id_,
                event_time=second,
                log={"component": None, "pod": "pod-w", "content": None},
            ),
        ]
    )
    session.commit()
    try:
        reply = _get_logs(app, workflow)
    finally:
        # Service logs have no cascade; remove them before the fixtures.
        session.query(ServiceLog).delete()
        session.commit()
    assert reply["logs"]["service_logs"] == {
        "dask-service-1": [
            {
                "component": "scheduler",
                "pod": "pod-s",
                "pod_uid": "uid-s",
                "content": "scheduler",
            },
            {
                "component": "worker",
                "pod": None,
                "pod_uid": None,
                "content": "old worker",
            },
            {"component": None, "pod": "pod-w", "pod_uid": None, "content": ""},
        ]
    }


def test_get_created_workflow_opensearch_disabled(
    app, user0, cwl_workflow_with_name, tmp_shared_volume_path
):
    """Test get workflow logs when Opensearch is disabled (default)."""
    from reana_workflow_controller.opensearch import OpenSearchLogFetcher

    with mock.patch.object(
        OpenSearchLogFetcher, "fetch_logs", return_value=None
    ) as mock_method:
        with app.test_client() as client:
            # create workflow
            res = client.post(
                url_for("workflows.create_workflow"),
                query_string={
                    "user": user0.id_,
                    "workspace_root_path": tmp_shared_volume_path,
                },
                content_type="application/json",
                data=json.dumps(cwl_workflow_with_name),
            )
            response_data = json.loads(res.get_data(as_text=True))
            workflow_uuid = response_data.get("workflow_id")
            workflow_name = response_data.get("workflow_name")
            res = client.get(
                url_for(
                    "statuses.get_workflow_logs", workflow_id_or_name=workflow_uuid
                ),
                query_string={"user": user0.id_},
                content_type="application/json",
                data=json.dumps(None),
            )
            assert res.status_code == 200
            response_data = json.loads(res.get_data(as_text=True))
            expected_data = {
                "workflow_id": workflow_uuid,
                "workflow_name": workflow_name,
                "user": str(user0.id_),
                "live_logs_enabled": False,
                "page": 1,
                "size": None,
                "total": 0,
                "has_next": False,
                "has_prev": False,
                "logs": {
                    "workflow_logs": "",
                    "job_logs": [],
                    "service_logs": {},
                    "engine_specific": None,
                },
            }
            assert response_data == expected_data
            mock_method.assert_not_called()


def test_get_unknown_workflow_logs(
    app, user0, yadage_workflow_with_name, tmp_shared_volume_path
):
    """Test set workflow status for unknown workflow."""
    with app.test_client() as client:
        # create workflow
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(yadage_workflow_with_name),
        )
        random_workflow_uuid = uuid.uuid4()
        res = client.get(
            url_for(
                "statuses.get_workflow_logs", workflow_id_or_name=random_workflow_uuid
            ),
            query_string={"user": user0.id_},
            content_type="application/json",
        )
        assert res.status_code == 404


def test_get_workflow_logs_unauthorized(
    app, user0, yadage_workflow_with_name, tmp_shared_volume_path
):
    """Test set workflow status for unknown workflow."""
    with app.test_client() as client:
        # create workflow
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(yadage_workflow_with_name),
        )
        response_data = json.loads(res.get_data(as_text=True))
        workflow_uuid = response_data.get("workflow_id")
        random_user_uuid = uuid.uuid4()
        res = client.get(
            url_for("statuses.get_workflow_logs", workflow_id_or_name=workflow_uuid),
            query_string={"user": random_user_uuid},
            content_type="application/json",
        )
        assert res.status_code == 404


def test_start_input_parameters(
    app,
    session,
    user0,
    user_secrets,
    corev1_api_client_with_user_secrets,
    sample_serial_workflow_in_db,
):
    """Test start workflow with inupt parameters."""
    with app.test_client() as client:
        # create workflow
        sample_serial_workflow_in_db.status = RunStatus.created
        workflow_created_uuid = sample_serial_workflow_in_db.id_
        session.add(sample_serial_workflow_in_db)
        session.commit()
        workflow = (
            Session.query(Workflow)
            .filter(Workflow.id_ == workflow_created_uuid)
            .first()
        )
        assert workflow.status == RunStatus.created
        payload = START
        parameters = {"input_parameters": {"first": "test"}, "operational_options": {}}
        with mock.patch(
            "reana_workflow_controller.workflow_run_manager."
            "current_k8s_batchv1_api_client"
        ):
            # provide user secret store
            with mock.patch(
                "reana_commons.k8s.secrets." "current_k8s_corev1_api_client",
                corev1_api_client_with_user_secrets(user_secrets),
            ):
                # set workflow status to START and pass parameters
                res = client.put(
                    url_for(
                        "statuses.set_workflow_status",
                        workflow_id_or_name=workflow_created_uuid,
                    ),
                    query_string={"user": user0.id_, "status": "start"},
                    content_type="application/json",
                    data=json.dumps(parameters),
                )
                json_response = json.loads(res.data.decode())
                assert json_response.get("status") == status_dict[payload].name
                workflow = (
                    Session.query(Workflow)
                    .filter(Workflow.id_ == workflow_created_uuid)
                    .first()
                )
                assert workflow.input_parameters == parameters["input_parameters"]


def test_start_no_input_parameters(
    app,
    session,
    user0,
    user_secrets,
    corev1_api_client_with_user_secrets,
    sample_serial_workflow_in_db,
):
    """Test start workflow with inupt parameters."""
    workflow = sample_serial_workflow_in_db
    workflow_uuid = str(sample_serial_workflow_in_db.id_)

    with app.test_client() as client:
        # create workflow
        workflow.status = RunStatus.created
        session.add(workflow)
        session.commit()

        payload = START
        parameters = {"operational_options": {}}
        with mock.patch(
            "reana_workflow_controller.workflow_run_manager."
            "current_k8s_batchv1_api_client"
        ):
            # provide user secret store
            with mock.patch(
                "reana_commons.k8s.secrets.current_k8s_corev1_api_client",
                corev1_api_client_with_user_secrets(user_secrets),
            ):
                # set workflow status to START and pass parameters
                res = client.put(
                    url_for(
                        "statuses.set_workflow_status",
                        workflow_id_or_name=workflow_uuid,
                    ),
                    query_string={"user": user0.id_, "status": "start"},
                    content_type="application/json",
                    data=json.dumps(parameters),
                )
        json_response = json.loads(res.data.decode())
        assert json_response["status"] == status_dict[payload].name
        workflow = Session.query(Workflow).filter(Workflow.id_ == workflow_uuid).first()
        assert workflow.input_parameters == dict()


def test_start_workflow_db_failure(
    app,
    session,
    user0,
    sample_serial_workflow_in_db,
):
    """Test starting workflow with a DB failure."""
    mock_session_cls = mock.Mock()
    mock_session = mock.Mock()
    mock_session_cls.object_session.return_value = mock_session
    from sqlalchemy.exc import SQLAlchemyError

    mock_session.commit = mock.Mock(
        side_effect=SQLAlchemyError("Could not connect to the server.")
    )
    mock_k8s_run_manager_cls = mock.Mock()
    k8s_workflow_run_manager = mock.Mock()
    mock_k8s_run_manager_cls.return_value = k8s_workflow_run_manager
    with mock.patch.multiple(
        "reana_workflow_controller.rest.utils",
        Session=mock_session_cls,
        KubernetesWorkflowRunManager=mock_k8s_run_manager_cls,
    ):
        with app.test_client() as client:
            res = client.put(
                url_for(
                    "statuses.set_workflow_status",
                    workflow_id_or_name=sample_serial_workflow_in_db.id_,
                ),
                query_string={"user": user0.id_, "status": "start"},
                content_type="application/json",
                data=json.dumps({}),
            )
            assert res.status_code == 502


def test_start_workflow_kubernetes_failure(
    app,
    session,
    user0,
    sample_serial_workflow_in_db,
):
    """Test starting workflow with a Kubernetes failure when creating jobs."""
    mock_k8s_run_manager_cls = mock.Mock()
    k8s_workflow_run_manager = mock.Mock()
    from kubernetes.client.rest import ApiException

    k8s_workflow_run_manager.start_batch_workflow_run = mock.Mock(
        side_effect=ApiException("Could not connect to Kubernetes.")
    )
    mock_k8s_run_manager_cls.return_value = k8s_workflow_run_manager
    with mock.patch.multiple(
        "reana_workflow_controller.rest.utils",
        KubernetesWorkflowRunManager=mock_k8s_run_manager_cls,
    ):
        with app.test_client() as client:
            res = client.put(
                url_for(
                    "statuses.set_workflow_status",
                    workflow_id_or_name=sample_serial_workflow_in_db.id_,
                ),
                query_string={"user": user0.id_, "status": "start"},
                content_type="application/json",
                data=json.dumps({}),
            )
            assert res.status_code == 502


@pytest.mark.parametrize(
    "status",
    [
        RunStatus.created,
        RunStatus.failed,
        RunStatus.finished,
        RunStatus.deleted,
        pytest.param(RunStatus.running, marks=pytest.mark.xfail(strict=True)),
    ],
)
def test_delete_workflow(app, session, user0, sample_yadage_workflow_in_db, status):
    """Test deletion of a workflow in all possible statuses."""
    sample_yadage_workflow_in_db.status = status
    session.add(sample_yadage_workflow_in_db)
    session.commit()
    with app.test_client() as client:
        client.put(
            url_for(
                "statuses.set_workflow_status",
                workflow_id_or_name=sample_yadage_workflow_in_db.id_,
            ),
            query_string={"user": user0.id_, "status": "deleted"},
            content_type="application/json",
            data=json.dumps({}),
        )
        assert sample_yadage_workflow_in_db.status == RunStatus.deleted


def test_deletion_of_a_running_workflow_answers_409(
    app, session, user0, sample_yadage_workflow_in_db
):
    """Refuse to delete a running workflow as a conflict, changing nothing."""
    workflow = sample_yadage_workflow_in_db
    workflow.status = RunStatus.running
    session.add(workflow)
    session.commit()
    os.makedirs(workflow.workspace_path, exist_ok=True)
    with app.test_client() as client:
        res = client.put(
            url_for("statuses.set_workflow_status", workflow_id_or_name=workflow.id_),
            query_string={"user": user0.id_, "status": "deleted"},
            content_type="application/json",
            data=json.dumps({"workspace": True}),
        )
    assert res.status_code == 409
    assert "currently running" in res.json["message"]
    session.refresh(workflow)
    assert workflow.status == RunStatus.running
    assert os.path.exists(workflow.workspace_path)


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
        session.commit()

    first_workflow = (
        session.query(Workflow)
        .filter_by(name=yadage_workflow_with_name["name"])
        .first()
    )
    with app.test_client() as client:
        client.put(
            url_for(
                "statuses.set_workflow_status", workflow_id_or_name=first_workflow.id_
            ),
            query_string={"user": user0.id_, "status": "deleted"},
            content_type="application/json",
            data=json.dumps({"all_runs": True}),
        )
    for workflow in session.query(Workflow).filter_by(name=first_workflow.name).all():
        assert workflow.status == RunStatus.deleted


@pytest.mark.parametrize(
    "workspace", [True, pytest.param(False, marks=pytest.mark.xfail(strict=True))]
)
def test_workspace_deletion(
    app,
    session,
    user0,
    yadage_workflow_with_name,
    tmp_shared_volume_path,
    workspace,
):
    """Test workspace deletion."""
    with app.test_client() as client:
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(yadage_workflow_with_name),
        )
        assert res.status_code == 201
        response_data = json.loads(res.get_data(as_text=True))

        workflow = (
            Session.query(Workflow)
            .filter(Workflow.id_ == response_data.get("workflow_id"))
            .first()
        )
        assert workflow

        # create a job for the workflow
        workflow_job = Job(id_=uuid.uuid4(), workflow_uuid=workflow.id_)
        job_cache_entry = JobCache(job_id=workflow_job.id_)
        session.add(workflow_job)
        session.commit()
        session.add(job_cache_entry)
        session.commit()

        # check that the workflow workspace exists
        assert os.path.exists(workflow.workspace_path)
        with app.test_client() as client:
            res = client.put(
                url_for(
                    "statuses.set_workflow_status", workflow_id_or_name=workflow.id_
                ),
                query_string={"user": user0.id_, "status": "deleted"},
                content_type="application/json",
                data=json.dumps({"workspace": workspace}),
            )
            assert res.status_code == 200
        if workspace:
            assert not os.path.exists(workflow.workspace_path)

        # check that all cache entries for jobs
        # of the deleted workflow are removed
        cache_entries_after_delete = (
            Session.query(JobCache).filter_by(job_id=workflow_job.id_).all()
        )
        assert not cache_entries_after_delete


def test_deletion_of_workspace_of_an_already_deleted_workflow(
    app, session, user0, yadage_workflow_with_name, tmp_shared_volume_path
):
    """Test workspace deletion of an already deleted workflow."""
    with app.test_client() as client:
        res = client.post(
            url_for("workflows.create_workflow"),
            query_string={
                "user": user0.id_,
                "workspace_root_path": tmp_shared_volume_path,
            },
            content_type="application/json",
            data=json.dumps(yadage_workflow_with_name),
        )
        assert res.status_code == 201
        response_data = json.loads(res.get_data(as_text=True))

        workflow = (
            Session.query(Workflow)
            .filter(Workflow.id_ == response_data.get("workflow_id"))
            .first()
        )
        assert workflow

        # check that the workflow workspace exists
        assert os.path.exists(workflow.workspace_path)
        with app.test_client() as client:
            res = client.put(
                url_for(
                    "statuses.set_workflow_status", workflow_id_or_name=workflow.id_
                ),
                query_string={"user": user0.id_, "status": "deleted"},
                content_type="application/json",
                data=json.dumps({"workspace": False}),
            )
        assert os.path.exists(workflow.workspace_path)

        delete_workflow(workflow, workspace=True)
        assert not os.path.exists(workflow.workspace_path)


def test_get_workflow_diff(
    app,
    user0,
    sample_yadage_workflow_in_db,
    sample_serial_workflow_in_db,
    tmp_shared_volume_path,
):
    """Test set workflow status for unknown workflow."""
    with app.test_client() as client:
        res = client.get(
            url_for(
                "workflows.get_workflow_diff",
                workflow_id_or_name_a=sample_serial_workflow_in_db.id_,
                workflow_id_or_name_b=sample_yadage_workflow_in_db.id_,
            ),
            query_string={"user": user0.id_},
            content_type="application/json",
        )
        assert res.status_code == 200
        response_data = json.loads(res.get_data(as_text=True))
        assert isinstance(response_data["workspace_listing"], str)
        specification_diff = response_data["reana_specification"]
        assert isinstance(specification_diff, dict)
        assert all(
            isinstance(lines, list) and all(isinstance(line, str) for line in lines)
            for lines in specification_diff.values()
        )
        workflow_diff = specification_diff["workflow"]
        entire_diff_as_string = "".join(workflow_diff)
        # the following should be present in the diff
        assert "serial" in entire_diff_as_string
        assert "yadage" in entire_diff_as_string
        assert (
            json.dumps(
                sample_serial_workflow_in_db.reana_specification["workflow"][
                    "specification"
                ]["steps"][0]["commands"]
            )
            in entire_diff_as_string
        )
        # single line of the entire specification is tested
        # get_workflow_diff() returns extra characters between lines
        assert (
            sample_yadage_workflow_in_db.reana_specification["workflow"][
                "specification"
            ]["first"]
            in entire_diff_as_string
        )


def test_get_workflow_diff_without_differences(
    app, user0, sample_serial_workflow_in_db
):
    """Comparing a workflow with itself gives empty sections and listing."""
    workflow = sample_serial_workflow_in_db
    os.makedirs(workflow.workspace_path, exist_ok=True)
    with app.test_client() as client:
        res = client.get(
            url_for(
                "workflows.get_workflow_diff",
                workflow_id_or_name_a=workflow.id_,
                workflow_id_or_name_b=workflow.id_,
            ),
            query_string={"user": user0.id_},
        )
    assert res.status_code == 200
    assert res.json == {
        "reana_specification": {
            section: [] for section in workflow.reana_specification
        },
        "workspace_listing": "",
        "workspace_warnings": [],
    }


def test_get_workflow_diff_with_missing_workspace(
    app, user0, sample_yadage_workflow_in_db, sample_serial_workflow_in_db
):
    """Keep the specification differences when a workspace does not exist."""
    workflow_a, workflow_b = sample_serial_workflow_in_db, sample_yadage_workflow_in_db
    os.makedirs(workflow_a.workspace_path, exist_ok=True)
    shutil.rmtree(workflow_b.workspace_path, ignore_errors=True)
    with app.test_client() as client:
        res = client.get(
            url_for(
                "workflows.get_workflow_diff",
                workflow_id_or_name_a=workflow_a.id_,
                workflow_id_or_name_b=workflow_b.id_,
            ),
            query_string={"user": user0.id_},
        )
    assert res.status_code == 200
    assert res.json["reana_specification"]["workflow"]
    assert res.json["workspace_listing"] is None
    assert res.json["workspace_warnings"] == [
        f"Workspace of {workflow_b.name}.{workflow_b.run_number} does not exist."
    ]


def test_get_workspace_diff(
    app,
    user0,
    sample_yadage_workflow_in_db,
    sample_serial_workflow_in_db,
    tmp_shared_volume_path,
):
    """Test get workspace differences."""
    # create the workspaces for the two workflows
    workspace_path_a = sample_serial_workflow_in_db.workspace_path
    workspace_path_b = sample_yadage_workflow_in_db.workspace_path
    # Create files that differ in one line
    csv_line = "1,2,3,4"
    file_name = "test.csv"
    for index, workspace in enumerate([workspace_path_a, workspace_path_b]):
        with open(
            os.path.join(workspace, file_name),
            "w",
        ) as f:
            f.write("# File {}".format(index))
            f.write(os.linesep)
            f.write(csv_line)
            f.flush()
        internal_directory = os.path.join(workspace, "reana_job.123.filetransfer")
        os.makedirs(internal_directory)
        with open(os.path.join(internal_directory, "credential.cc"), "w") as cache:
            cache.write("secret credential {}".format(index))
    with app.test_client() as client:
        res = client.get(
            url_for(
                "workflows.get_workflow_diff",
                workflow_id_or_name_a=sample_serial_workflow_in_db.id_,
                workflow_id_or_name_b=sample_yadage_workflow_in_db.id_,
            ),
            query_string={"user": user0.id_},
            content_type="application/json",
        )
        assert res.status_code == 200
        response_data = json.loads(res.get_data(as_text=True))
        assert "# File" in response_data["workspace_listing"]
        assert "reana_job.123.filetransfer" not in response_data["workspace_listing"]
        assert "secret credential" not in response_data["workspace_listing"]


@pytest.mark.parametrize(
    "query_string, status_code",
    [
        ({"context_lines": "many"}, 400),
        ({"context_lines": "-1"}, 400),
        ({"brief": "true", "context_lines": "-1"}, 200),
    ],
)
def test_get_workspace_diff_validates_context_lines(
    app,
    user0,
    sample_yadage_workflow_in_db,
    sample_serial_workflow_in_db,
    tmp_shared_volume_path,
    query_string,
    status_code,
):
    """Refuse invalid context line numbers, which brief comparisons ignore."""
    with app.test_client() as client:
        res = client.get(
            url_for(
                "workflows.get_workflow_diff",
                workflow_id_or_name_a=sample_serial_workflow_in_db.id_,
                workflow_id_or_name_b=sample_yadage_workflow_in_db.id_,
            ),
            query_string={"user": user0.id_, **query_string},
        )
    assert res.status_code == status_code
    if status_code == 400:
        assert res.json == {
            "message": "The number of context lines must be a non-negative integer."
        }


def test_create_interactive_session(
    app, user0, sample_serial_workflow_in_db, interactive_session_environments
):
    """Test create interactive session."""
    wrm = WorkflowRunManager(sample_serial_workflow_in_db)
    expected_data = {"path": wrm._generate_interactive_workflow_path()}
    with app.test_client() as client:
        # create workflow
        with mock.patch.multiple(
            "reana_workflow_controller.k8s",
            current_k8s_corev1_api_client=mock.DEFAULT,
            current_k8s_networking_api_client=mock.DEFAULT,
            current_k8s_appsv1_api_client=mock.DEFAULT,
            UserSecretsStore=mock.DEFAULT,
        ) as mocks:
            res = client.post(
                url_for(
                    "workflows_session.open_interactive_session",
                    workflow_id_or_name=sample_serial_workflow_in_db.id_,
                    interactive_session_type="jupyter",
                ),
                query_string={"user": user0.id_},
            )
            assert res.json == expected_data
            deployment = mocks[
                "current_k8s_appsv1_api_client"
            ].create_namespaced_deployment.call_args[0][1]
            pod = deployment.spec.template.spec
            container = pod.containers[0]

            assert pod.security_context.fs_group == int(WORKFLOW_RUNTIME_USER_GID)
            assert (
                pod.security_context.fs_group_change_policy
                == REANA_RUNTIME_FS_GROUP_CHANGE_POLICY
            )
            assert (
                pod.security_context.supplemental_groups
                == REANA_RUNTIME_SESSIONS_SUPPLEMENTAL_GROUPS
            )
            assert container.security_context.run_as_user == int(
                WORKFLOW_RUNTIME_USER_UID
            )
            assert container.security_context.run_as_group == int(
                WORKFLOW_RUNTIME_USER_GID
            )
            assert container.security_context.run_as_non_root is True
            assert container.security_context.allow_privilege_escalation is False
            assert container.security_context.capabilities.drop == ["ALL"]
            assert container.security_context.seccomp_profile.type == "RuntimeDefault"


def test_create_interactive_session_rejects_reserved_env_var_name(
    app, user0, sample_serial_workflow_in_db, interactive_session_environments
):
    """Reserved-name user secret is rejected with 400, not a 500."""
    user_secrets = UserSecrets(
        user_id=str(user0.id_),
        k8s_secret_name="k8s-secret",
        secrets=[Secret(name="NOTEBOOK_ARGS", type_="env", value="override")],
    )
    with app.test_client() as client:
        with mock.patch.multiple(
            "reana_workflow_controller.k8s",
            current_k8s_corev1_api_client=mock.DEFAULT,
            current_k8s_networking_api_client=mock.DEFAULT,
            current_k8s_appsv1_api_client=mock.DEFAULT,
            UserSecretsStore=mock.DEFAULT,
        ) as mocks:
            mocks["UserSecretsStore"].fetch.return_value = user_secrets
            res = client.post(
                url_for(
                    "workflows_session.open_interactive_session",
                    workflow_id_or_name=sample_serial_workflow_in_db.id_,
                    interactive_session_type="jupyter",
                ),
                query_string={"user": user0.id_},
            )
            assert res.status_code == 400
            assert "NOTEBOOK_ARGS" in res.json["message"]


def test_create_interactive_session_skips_security_context_when_disabled(
    app,
    user0,
    sample_serial_workflow_in_db,
    interactive_session_environments,
    monkeypatch,
):
    """Test create interactive session without explicit security contexts."""
    wrm = WorkflowRunManager(sample_serial_workflow_in_db)
    expected_data = {"path": wrm._generate_interactive_workflow_path()}
    monkeypatch.setattr("reana_workflow_controller.k8s.K8S_USE_SECURITY_CONTEXT", False)

    with app.test_client() as client:
        with mock.patch.multiple(
            "reana_workflow_controller.k8s",
            current_k8s_corev1_api_client=mock.DEFAULT,
            current_k8s_networking_api_client=mock.DEFAULT,
            current_k8s_appsv1_api_client=mock.DEFAULT,
            UserSecretsStore=mock.DEFAULT,
        ) as mocks:
            res = client.post(
                url_for(
                    "workflows_session.open_interactive_session",
                    workflow_id_or_name=sample_serial_workflow_in_db.id_,
                    interactive_session_type="jupyter",
                ),
                query_string={"user": user0.id_},
            )
            assert res.json == expected_data
            deployment = mocks[
                "current_k8s_appsv1_api_client"
            ].create_namespaced_deployment.call_args[0][1]
            pod = deployment.spec.template.spec

            assert pod.security_context is None
            assert pod.containers[0].security_context is None


def test_create_interactive_session_unknown_type(
    app, user0, sample_serial_workflow_in_db, interactive_session_environments
):
    """Test create interactive session for unknown interactive type."""
    with app.test_client() as client:
        # create workflow
        res = client.post(
            url_for(
                "workflows_session.open_interactive_session",
                workflow_id_or_name=sample_serial_workflow_in_db.id_,
                interactive_session_type="terminal",
            ),
            query_string={"user": user0.id_},
        )
        assert res.status_code == 404


def test_create_interactive_session_custom_image(
    app, user0, sample_serial_workflow_in_db, interactive_session_environments
):
    """Create an interactive session with custom image."""
    custom_image = "docker_image_2"
    interactive_session_configuration = {"image": custom_image}
    with app.test_client() as client:
        # create workflow
        with mock.patch.multiple(
            "reana_workflow_controller.k8s",
            current_k8s_corev1_api_client=mock.DEFAULT,
            current_k8s_networking_api_client=mock.DEFAULT,
            current_k8s_appsv1_api_client=mock.DEFAULT,
            UserSecretsStore=mock.DEFAULT,
        ) as mocks:
            client.post(
                url_for(
                    "workflows_session.open_interactive_session",
                    workflow_id_or_name=sample_serial_workflow_in_db.id_,
                    interactive_session_type="jupyter",
                ),
                query_string={"user": user0.id_},
                content_type="application/json",
                data=json.dumps(interactive_session_configuration),
            )
            fargs, _ = mocks[
                "current_k8s_appsv1_api_client"
            ].create_namespaced_deployment.call_args
            assert fargs[1].spec.template.spec.containers[0].image == custom_image


def test_close_interactive_session(app, session, user0, sample_serial_workflow_in_db):
    """Test close an interactive session."""
    expected_data = {"message": "The interactive session has been closed"}
    path = "/5d9b30fd-f225-4615-9107-b1373afec070"
    name = "interactive-jupyter-5d9b30fd-f225-4615-9107-b1373afec070-5lswkp"
    int_session = InteractiveSession(
        name=name,
        path=path,
        owner_id=sample_serial_workflow_in_db.owner_id,
    )
    sample_serial_workflow_in_db.sessions.append(int_session)
    session.add(sample_serial_workflow_in_db)
    session.commit()
    with app.test_client() as client:
        with mock.patch(
            "reana_workflow_controller.k8s" ".current_k8s_networking_api_client"
        ):
            res = client.post(
                url_for(
                    "workflows_session.close_interactive_session",
                    workflow_id_or_name=sample_serial_workflow_in_db.id_,
                ),
                query_string={"user": user0.id_},
                content_type="application/json",
            )
        assert res.json == expected_data


def test_close_interactive_session_not_opened(
    app, session, user0, sample_serial_workflow_in_db
):
    """Test close an interactive session when session is not opened."""
    expected_data = {
        "message": "Workflow - {} has no open interactive session.".format(
            sample_serial_workflow_in_db.id_
        )
    }
    with app.test_client() as client:
        sample_serial_workflow_in_db.sessions = []
        session.add(sample_serial_workflow_in_db)
        session.commit()
        res = client.post(
            url_for(
                "workflows_session.close_interactive_session",
                workflow_id_or_name=sample_serial_workflow_in_db.id_,
            ),
            query_string={"user": user0.id_},
            content_type="application/json",
        )
        assert res.json == expected_data
        assert res._status_code == 404


def test_get_workflow_retention_rules(app, sample_serial_workflow_with_retention_rule):
    """Test get_workflow_retention_rules for a workflow without retention rules."""
    workflow = sample_serial_workflow_with_retention_rule
    with app.test_client() as client:
        res = client.get(
            url_for(
                "workflows.get_workflow_retention_rules",
                workflow_id_or_name=workflow.id_,
            ),
            query_string={"user": workflow.owner.id_},
        )
        assert res.status_code == 200
        assert res.json["workflow_id"] == str(workflow.id_)
        assert res.json["workflow_name"] == workflow.get_full_workflow_name()
        assert res.json["retention_rules"] == [
            rule.serialize() for rule in workflow.retention_rules
        ]


def test_get_workflow_retention_rules_no_rules(app, sample_serial_workflow_in_db):
    """Test get_workflow_retention_rules for a workflow without retention rules."""
    workflow = sample_serial_workflow_in_db
    with app.test_client() as client:
        res = client.get(
            url_for(
                "workflows.get_workflow_retention_rules",
                workflow_id_or_name=workflow.id_,
            ),
            query_string={"user": workflow.owner.id_},
        )
        assert res.status_code == 200
        assert res.json["workflow_id"] == str(workflow.id_)
        assert res.json["workflow_name"] == workflow.get_full_workflow_name()
        assert res.json["retention_rules"] == []


def test_get_workflow_retention_rules_invalid_workflow(app, user0):
    """Test get_workflow_retention_rules for invalid workflow."""
    with app.test_client() as client:
        res = client.get(
            url_for(
                "workflows.get_workflow_retention_rules",
                workflow_id_or_name="invalid_name",
            ),
            query_string={"user": user0.id_},
        )
        assert res.status_code == 404
        assert b"invalid_name" in res.data


def test_get_workflow_retention_rules_invalid_user(app, sample_serial_workflow_in_db):
    """Test get_workflow_retention_rules for invalid user."""
    workflow = sample_serial_workflow_in_db
    with app.test_client() as client:
        res = client.get(
            url_for(
                "workflows.get_workflow_retention_rules",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={"user": uuid.uuid4()},
        )
        assert res.status_code == 404


def test_share_workflow(
    app, session, user1, user2, sample_serial_workflow_in_db_owned_by_user1
):
    """Test share workflow."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    share_details = {
        "user_email_to_share_with": user2.email,
    }
    with app.test_client() as client:
        res = client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={
                "user": str(user1.id_),
            },
            content_type="application/json",
            data=json.dumps(share_details),
        )
        assert res.status_code == 200
        response_data = res.get_json()
        assert response_data["message"] == "The workflow has been shared with the user."

    session.query(UserWorkflow).filter_by(user_id=user2.id_).delete()


def test_share_workflow_with_message_and_valid_until(
    app, session, user1, user2, sample_serial_workflow_in_db_owned_by_user1
):
    """Test share workflow with a message and a valid until date."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    share_details = {
        "user_email_to_share_with": user2.email,
        "message": "This is a shared workflow with a message.",
        "valid_until": "2999-12-31",
    }
    with app.test_client() as client:
        res = client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={
                "user": str(user1.id_),
            },
            content_type="application/json",
            data=json.dumps(share_details),
        )
        assert res.status_code == 200
        response_data = res.get_json()
        assert response_data["message"] == "The workflow has been shared with the user."

    session.query(UserWorkflow).filter_by(user_id=user2.id_).delete()


def test_share_workflow_invalid_email(
    app, user2, sample_serial_workflow_in_db_owned_by_user1
):
    """Test share workflow with invalid email format."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    invalid_emails = [
        "invalid_email",
        "invalid_email@",
        "@invalid_email.com",
        "invalid_email.com",
        "invalid@ email.com",  # Contains a space
        "invalid email@domain.com",  # Contains a space
        "invalid_email@.com",  # Empty domain
        "invalid_email@com.",  # Empty top-level domain
        "invalid_email@com",  # Missing top-level domain
        "invalid_email@com.",  # Extra dot in top-level domain
    ]

    with app.test_client() as client:
        for invalid_email in invalid_emails:
            share_details = {
                "user_email_to_share_with": invalid_email,
            }

            res = client.post(
                url_for(
                    "workflows.share_workflow",
                    workflow_id_or_name=str(workflow.id_),
                ),
                query_string={
                    "user": str(user2.id_),
                },
                content_type="application/json",
                data=json.dumps(share_details),
            )
            assert res.status_code == 404
            response_data = res.get_json()
            assert (
                response_data["message"]
                == f"User with email '{invalid_email}' does not exist."
            )


def test_share_workflow_with_valid_email_but_unexisting_user(
    app, user1, user2, sample_serial_workflow_in_db_owned_by_user1
):
    """Test share workflow with valid email but unexisting user."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    valid_emails = [
        "valid_email@example.com",
        "another_valid_email@test.org",
        "john.doe@email-domain.net",
        "alice.smith@sub.domain.co.uk",
        "user2234@gmail.com",
        "admin@company.com",
        "support@website.org",
        "marketing@example.net",
        "jane_doe@sub.example.co",
        "user.name@sub.domain.co.uk",
    ]

    with app.test_client() as client:
        for valid_email in valid_emails:
            share_details = {
                "user_email_to_share_with": valid_email,
            }

            res = client.post(
                url_for(
                    "workflows.share_workflow",
                    workflow_id_or_name=str(workflow.id_),
                ),
                query_string={
                    "user": str(user1.id_),
                },
                content_type="application/json",
                data=json.dumps(share_details),
            )
            assert res.status_code == 404
            response_data = res.get_json()
            assert (
                response_data["message"]
                == f"User with email '{valid_email}' does not exist."
            )


def test_share_workflow_with_invalid_date_format(
    app, user1, user2, sample_serial_workflow_in_db_owned_by_user1
):
    """Test share workflow with an invalid date format for 'valid_until'."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    share_details = {
        "user_email_to_share_with": user2.email,
        "valid_until": "invalid date",  # Invalid format
    }
    with app.test_client() as client:
        res = client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={
                "user": str(user1.id_),
            },
            content_type="application/json",
            data=json.dumps(share_details),
        )
        assert res.status_code == 400
        response_data = res.get_json()
        assert (
            response_data["message"]
            == "Field 'valid_until': Date format is not valid. Please use YYYY-MM-DD format."
        )


def test_share_non_existent_workflow(app, user1, user2):
    """Test sharing a non-existent workflow."""
    non_existent_workflow_id = "non_existent_workflow_id"
    share_details = {
        "user_email_to_share_with": user2.email,
    }
    with app.test_client() as client:
        res = client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=non_existent_workflow_id,
            ),
            query_string={
                "user": str(user1.id_),
            },
            content_type="application/json",
            data=json.dumps(share_details),
        )
        assert res.status_code == 400
        response_data = res.get_json()
        assert (
            response_data["message"]
            == f"REANA_WORKON is set to {non_existent_workflow_id}, but that workflow does not exist. Please set your REANA_WORKON environment variable appropriately."
        )


def test_share_workflow_with_self(
    app, user1, sample_serial_workflow_in_db_owned_by_user1
):
    """Test attempting to share a workflow with yourself."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    share_details = {
        "user_email_to_share_with": user1.email,
    }
    with app.test_client() as client:
        res = client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={
                "user": str(user1.id_),
            },
            content_type="application/json",
            data=json.dumps(share_details),
        )
        assert res.status_code == 400
        response_data = res.get_json()
        assert response_data["message"] == "Unable to share a workflow with yourself."


def test_share_workflow_already_shared(
    app, session, user1, user2, sample_serial_workflow_in_db_owned_by_user1
):
    """Test attempting to share a workflow that is already shared with the user."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    share_details = {
        "user_email_to_share_with": user2.email,
    }
    with app.test_client() as client:
        client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={
                "user": str(user1.id_),
            },
            content_type="application/json",
            data=json.dumps(share_details),
        )

    # Attempt to share the same workflow again
    with app.test_client() as client:
        res = client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={
                "user": str(user1.id_),
            },
            content_type="application/json",
            data=json.dumps(share_details),
        )
        assert res.status_code == 409
        response_data = res.get_json()
        assert (
            response_data["message"]
            == f"{workflow.get_full_workflow_name()} is already shared with {user2.email}."
        )

    session.query(UserWorkflow).filter_by(user_id=user2.id_).delete()


def test_share_workflow_already_shared_expired(
    app, session, user1, user2, sample_serial_workflow_in_db_owned_by_user1
):
    """Test sharing a workflow again after the earlier share has expired."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    session.add(
        UserWorkflow(
            workflow_id=workflow.id_,
            user_id=user2.id_,
            valid_until=datetime.datetime(2026, 10, 15),
        )
    )
    session.commit()

    with app.test_client() as client:
        res = client.post(
            url_for("workflows.share_workflow", workflow_id_or_name=str(workflow.id_)),
            query_string={"user": str(user1.id_)},
            content_type="application/json",
            data=json.dumps({"user_email_to_share_with": user2.email}),
        )
        assert res.status_code == 409
        assert res.get_json()["message"] == (
            f"{workflow.get_full_workflow_name()} was shared with {user2.email} "
            "until 2026-10-15. That share has expired. "
            "Remove it before you share the workflow again."
        )

    session.query(UserWorkflow).filter_by(user_id=user2.id_).delete()


def test_share_workflow_with_past_valid_until_date(
    app, user1, user2, sample_serial_workflow_in_db_owned_by_user1
):
    """Test share workflow with a 'valid_until' date in the past."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    share_details = {
        "user_email_to_share_with": user2.email,
        "valid_until": "2021-01-01",  # A date in the past
    }
    with app.test_client() as client:
        res = client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={
                "user": str(user1.id_),
            },
            content_type="application/json",
            data=json.dumps(share_details),
        )
        assert res.status_code == 400
        response_data = res.get_json()
        assert (
            response_data["message"] == "The 'valid_until' date cannot be in the past."
        )


def test_share_workflow_with_long_message(
    app, user1, user2, sample_serial_workflow_in_db_owned_by_user1
):
    """Test share workflow with a message exceeding 5000 characters."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    long_message = "A" * 5001  # A message exceeding the 5000-character limit
    share_details = {
        "user_email_to_share_with": user2.email,
        "message": long_message,
    }
    with app.test_client() as client:
        res = client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={
                "user": str(user1.id_),
            },
            content_type="application/json",
            data=json.dumps(share_details),
        )
        assert res.status_code == 400
        response_data = res.get_json()
        assert (
            response_data["message"]
            == "Field 'message': Message is too long. Please keep it under 5000 characters."
        )


def test_share_multiple_workflows(
    app,
    session,
    user1,
    user2,
    sample_serial_workflow_in_db_owned_by_user1,
    sample_yadage_workflow_in_db_owned_by_user1,
):
    """Test sharing multiple workflows with different users."""
    workflow1 = sample_serial_workflow_in_db_owned_by_user1
    share_details = {
        "user_email_to_share_with": user2.email,
    }
    with app.test_client() as client:
        res = client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=str(workflow1.id_),
            ),
            query_string={
                "user": str(user1.id_),
            },
            content_type="application/json",
            data=json.dumps(share_details),
        )
        assert res.status_code == 200
        response_data = res.get_json()
        assert response_data["message"] == "The workflow has been shared with the user."

    workflow2 = sample_yadage_workflow_in_db_owned_by_user1
    with app.test_client() as client:
        res = client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=str(workflow2.id_),
            ),
            query_string={
                "user": str(user1.id_),
            },
            content_type="application/json",
            data=json.dumps(share_details),
        )
        assert res.status_code == 200
        response_data = res.get_json()
        assert response_data["message"] == "The workflow has been shared with the user."

    session.query(UserWorkflow).filter_by(user_id=user2.id_).delete()


def test_unshare_workflow(
    app, user1, user2, sample_serial_workflow_in_db_owned_by_user1
):
    """Test unshare workflow."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    with app.test_client() as client:
        # share workflow
        res = client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={"user": str(user1.id_)},
            content_type="application/json",
            data=json.dumps({"user_email_to_share_with": user2.email}),
        )
        assert res.status_code == 200
        # unshare workflow
        res = client.post(
            url_for(
                "workflows.unshare_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={
                "user": str(user1.id_),
                "user_email_to_unshare_with": user2.email,
            },
        )
        assert res.status_code == 200
        response_data = res.get_json()
        assert (
            response_data["message"] == "The workflow has been unshared with the user."
        )


def test_unshare_workflow_not_shared(
    app, user1, user2, sample_serial_workflow_in_db_owned_by_user1
):
    """Test unshare workflow that is not shared with the user."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    with app.test_client() as client:
        # unshare workflow
        res = client.post(
            url_for(
                "workflows.unshare_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={
                "user": str(user1.id_),
                "user_email_to_unshare_with": user2.email,
            },
        )
        assert res.status_code == 409
        response_data = res.get_json()
        assert (
            response_data["message"]
            == f"{workflow.get_full_workflow_name()} is not shared with {user2.email}."
        )


def test_unshare_workflow_with_self(
    app, user1, sample_serial_workflow_in_db_owned_by_user1
):
    """Test attempting to unshare a workflow with yourself."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    with app.test_client() as client:
        res = client.post(
            url_for(
                "workflows.unshare_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={
                "user": str(user1.id_),
                "user_email_to_unshare_with": user1.email,
            },
        )
        assert res.status_code == 400
        response_data = res.get_json()
        assert response_data["message"] == "Unable to unshare a workflow with yourself."


def test_unshare_workflow_with_invalid_email(
    app, user1, user2, sample_serial_workflow_in_db_owned_by_user1
):
    """Test unshare workflow with invalid email format."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    invalid_emails = [
        "invalid_email",
        "invalid_email@",
        "@invalid_email.com",
        "invalid_email.com",
        "invalid@ email.com",  # Contains a space
        "invalid @email",  # Contains a space
        "invalid_email@.com",  # Empty domain
        "invalid_email@com.",  # Empty top-level domain
        "invalid_email@com",  # Missing top-level domain
        "invalid_email@com.",  # Extra dot in top-level domain
    ]

    with app.test_client() as client:
        for invalid_email in invalid_emails:
            res = client.post(
                url_for(
                    "workflows.unshare_workflow",
                    workflow_id_or_name=str(workflow.id_),
                ),
                query_string={
                    "user": str(user1.id_),
                    "user_email_to_unshare_with": invalid_email,
                },
            )
            assert res.status_code == 404
            response_data = res.get_json()
            assert (
                response_data["message"]
                == f"User with email '{invalid_email}' does not exist."
            )


def test_unshare_workflow_with_valid_email_but_unexisting_user(
    app, user1, user2, sample_serial_workflow_in_db_owned_by_user1
):
    """Test unshare workflow with valid email but unexisting user."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    valid_emails = [
        "valid_email@example.com",
        "another_valid_email@test.org",
        "john.doe@email-domain.net",
        "alice.smith@sub.domain.co.uk",
        "user2234@gmail.com",
        "admin@company.com",
        "support@website.org",
        "marketing@example.net",
        "jane_doe@sub.example.co",
        "user.name@sub.domain.co.uk",
    ]

    with app.test_client() as client:
        for valid_email in valid_emails:
            res = client.post(
                url_for(
                    "workflows.unshare_workflow",
                    workflow_id_or_name=str(workflow.id_),
                ),
                query_string={
                    "user": str(user1.id_),
                    "user_email_to_unshare_with": valid_email,
                },
            )
            assert res.status_code == 404
            response_data = res.get_json()
            assert (
                response_data["message"]
                == f"User with email '{valid_email}' does not exist."
            )


def test_unshare_non_existent_workflow(app, user1, user2):
    """Test unsharing a non-existent workflow."""
    non_existent_workflow_id = "non_existent_workflow_id"
    with app.test_client() as client:
        res = client.post(
            url_for(
                "workflows.unshare_workflow",
                workflow_id_or_name=non_existent_workflow_id,
            ),
            query_string={
                "user": str(user1.id_),
                "user_email_to_unshare_with": user2.email,
            },
        )
        assert res.status_code == 400
        response_data = res.get_json()
        assert (
            response_data["message"]
            == f"REANA_WORKON is set to {non_existent_workflow_id}, but that workflow does not exist. Please set your REANA_WORKON environment variable appropriately."
        )


def test_unshare_workflow_already_unshared(
    app, user1, user2, sample_serial_workflow_in_db_owned_by_user1
):
    """Test unsharing a workflow that is already unshared with the user."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    with app.test_client() as client:
        # unshare workflow
        res = client.post(
            url_for(
                "workflows.unshare_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={
                "user": str(user1.id_),
                "user_email_to_unshare_with": user2.email,
            },
        )
        assert res.status_code == 409
        response_data = res.get_json()
        assert (
            response_data["message"]
            == f"{workflow.get_full_workflow_name()} is not shared with {user2.email}."
        )


def test_unshare_multiple_workflows(
    app,
    user1,
    user2,
    sample_serial_workflow_in_db_owned_by_user1,
    sample_yadage_workflow_in_db_owned_by_user1,
):
    """Test unsharing multiple workflows with different users."""
    workflow1 = sample_serial_workflow_in_db_owned_by_user1
    with app.test_client() as client:
        # share workflow
        res = client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=str(workflow1.id_),
            ),
            query_string={"user": str(user1.id_)},
            content_type="application/json",
            data=json.dumps({"user_email_to_share_with": user2.email}),
        )
        assert res.status_code == 200
        # unshare workflow
        res = client.post(
            url_for(
                "workflows.unshare_workflow",
                workflow_id_or_name=str(workflow1.id_),
            ),
            query_string={
                "user": str(user1.id_),
                "user_email_to_unshare_with": user2.email,
            },
        )
        assert res.status_code == 200
        response_data = res.get_json()
        assert (
            response_data["message"] == "The workflow has been unshared with the user."
        )

    workflow2 = sample_yadage_workflow_in_db_owned_by_user1
    with app.test_client() as client:
        # share workflow
        res = client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=str(workflow2.id_),
            ),
            query_string={"user": str(user1.id_)},
            content_type="application/json",
            data=json.dumps({"user_email_to_share_with": user2.email}),
        )
        assert res.status_code == 200
        # unshare workflow
        res = client.post(
            url_for(
                "workflows.unshare_workflow",
                workflow_id_or_name=str(workflow2.id_),
            ),
            query_string={
                "user": str(user1.id_),
                "user_email_to_unshare_with": user2.email,
            },
        )
        assert res.status_code == 200
        response_data = res.get_json()
        assert (
            response_data["message"] == "The workflow has been unshared with the user."
        )


def test_unshare_workflow_with_message_and_valid_until(
    app, user1, user2, sample_serial_workflow_in_db_owned_by_user1
):
    """Test unshare workflow with a message and a valid until date."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    message = "This is a shared workflow with a message."
    valid_until = "2123-12-31"
    with app.test_client() as client:
        # share workflow
        res = client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={"user": str(user1.id_)},
            content_type="application/json",
            data=json.dumps(
                {
                    "user_email_to_share_with": user2.email,
                    "message": message,
                    "valid_until": valid_until,
                }
            ),
        )
        assert res.status_code == 200
        # unshare workflow
        res = client.post(
            url_for(
                "workflows.unshare_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={
                "user": str(user1.id_),
                "user_email_to_unshare_with": user2.email,
            },
        )
        assert res.status_code == 200
        response_data = res.get_json()
        assert (
            response_data["message"] == "The workflow has been unshared with the user."
        )


def test_get_workflow_share_status(
    app, user1, user2, sample_serial_workflow_in_db_owned_by_user1
):
    """Test get_workflow_share_status."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    with app.test_client() as client:
        # share workflow
        res = client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={"user": str(user1.id_)},
            content_type="application/json",
            data=json.dumps({"user_email_to_share_with": user2.email}),
        )
        assert res.status_code == 200
        # get workflow share status
        res = client.get(
            url_for(
                "workflows.get_workflow_share_status",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={
                "user": str(user1.id_),
                "user_email_to_check": user2.email,
            },
        )
        assert res.status_code == 200
        response_data = res.get_json()
        assert response_data["shared_with"][0]["user_email"] == "user2@reana.io"


def test_get_workflow_share_status_not_shared(
    app, user1, user2, sample_serial_workflow_in_db_owned_by_user1
):
    """Test get_workflow_share_status for a workflow that is not shared."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    with app.test_client() as client:
        # get workflow share status
        res = client.get(
            url_for(
                "workflows.get_workflow_share_status",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={
                "user": str(user1.id_),
            },
        )
        assert res.status_code == 200
        response_data = res.get_json()
        assert response_data["shared_with"] == []


def test_get_workflow_share_status_valid_until_not_set(
    app, user1, user2, sample_serial_workflow_in_db_owned_by_user1
):
    workflow = sample_serial_workflow_in_db_owned_by_user1
    with app.test_client() as client:
        # Share the workflow without setting valid_until
        res = client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={"user": str(user1.id_)},
            content_type="application/json",
            data=json.dumps({"user_email_to_share_with": user2.email}),
        )
        assert res.status_code == 200
        res = client.get(
            url_for(
                "workflows.get_workflow_share_status",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={
                "user": str(user1.id_),
            },
        )
        assert res.status_code == 200
        response_data = res.get_json()
        shared_with = response_data["shared_with"][0]
        assert shared_with["valid_until"] is None


def test_get_workflow_share_status_valid_until_set(
    app, user1, user2, sample_serial_workflow_in_db_owned_by_user1
):
    workflow = sample_serial_workflow_in_db_owned_by_user1
    valid_until = "2123-12-31"
    with app.test_client() as client:
        # Share the workflow setting valid_until
        res = client.post(
            url_for(
                "workflows.share_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={"user": str(user1.id_)},
            content_type="application/json",
            data=json.dumps(
                {
                    "user_email_to_share_with": user2.email,
                    "valid_until": valid_until,
                }
            ),
        )
        assert res.status_code == 200
        res = client.get(
            url_for(
                "workflows.get_workflow_share_status",
                workflow_id_or_name=str(workflow.id_),
            ),
            query_string={
                "user": str(user1.id_),
            },
        )
        assert res.status_code == 200
        response_data = res.get_json()
        shared_with = response_data["shared_with"][0]
        assert shared_with["valid_until"] == valid_until + "T00:00:00"


def test_repeated_user_argument_is_refused_before_download(
    app, user0, user1, sample_serial_workflow_in_db
):
    """Refuse a download naming the owner and then another user."""
    workflow = sample_serial_workflow_in_db
    os.makedirs(workflow.workspace_path, exist_ok=True)
    with open(os.path.join(workflow.workspace_path, "secret.txt"), "w") as f:
        f.write("owner only")
    url = url_for(
        "workspaces.download_file",
        workflow_id_or_name=str(workflow.id_),
        file_name="secret.txt",
    )
    with app.test_client() as client:
        owner = client.get(url, query_string={"user": str(user0.id_)})
        repeated = client.get(
            url, query_string=[("user", str(user0.id_)), ("user", str(user1.id_))]
        )
    assert owner.status_code == 200
    assert repeated.status_code == 400
    assert b"owner only" not in repeated.data


@pytest.mark.parametrize(
    "method,endpoint,kwargs",
    [
        ("get", "workflows.get_workflows", {}),
        (
            "get",
            "workspaces.download_file",
            {"workflow_id_or_name": "my-workflow", "file_name": "secret.txt"},
        ),
        ("post", "workspaces.upload_file", {"workflow_id_or_name": "my-workflow"}),
    ],
)
def test_repeated_user_argument_is_refused(app, user0, user1, method, endpoint, kwargs):
    """Refuse requests naming several users before reaching the view."""
    with app.test_client() as client:
        res = getattr(client, method)(
            url_for(endpoint, **kwargs),
            query_string=[("user", str(user1.id_)), ("user", str(user0.id_))],
        )
    assert res.status_code == 400
    assert "only once" in res.get_json()["message"]
