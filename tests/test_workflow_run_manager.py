# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2019, 2020, 2021, 2022, 2023, 2024, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""REANA-Workflow-Controller WorkflowRunManager tests."""

from __future__ import absolute_import, print_function

import http.server
import socket
import subprocess
import sys
import threading
import time
import urllib.error

import pytest
from reana_commons.config import MQ_CONNECTION_STRING
from kubernetes.client.rest import ApiException
from mock import DEFAULT, Mock, patch
from urllib3.exceptions import ReadTimeoutError

from reana_commons.config import (
    KRB5_INIT_CONTAINER_NAME,
    KRB5_RENEW_CONTAINER_NAME,
    REANA_RUNTIME_KUBERNETES_NAMESPACE,
    WORKFLOW_RUNTIME_USER_GID,
    WORKFLOW_RUNTIME_USER_UID,
)
from reana_commons.k8s.secrets import Secret, UserSecrets, UserSecretsStore
from reana_db.database import Session
from reana_db.models import (
    RunStatus,
    InteractiveSession,
    InteractiveSessionType,
)

from reana_workflow_controller.config import (
    KUBERNETES_REQUEST_CONNECT_TIMEOUT,
    KUBERNETES_REQUEST_READ_TIMEOUT,
    REANA_INTERACTIVE_SESSIONS_ENVIRONMENTS,
    REANA_RUNTIME_BATCH_TERMINATION_GRACE_PERIOD,
    REANA_RUNTIME_FS_GROUP_CHANGE_POLICY,
)
from reana_workflow_controller.errors import REANAInteractiveSessionError
from reana_workflow_controller.workflow_run_manager import (
    INVALID_CERN_USER_MESSAGE,
    KubernetesWorkflowRunManager,
    _container_image_aliases,
    _pre_stop_hook_timeout,
)


@pytest.fixture(autouse=True)
def interactive_session_environments_autouse(interactive_session_environments):
    pass


def test_start_interactive_session(sample_serial_workflow_in_db):
    """Test interactive workflow run deployment."""
    with patch.multiple(
        "reana_workflow_controller.k8s",
        current_k8s_corev1_api_client=DEFAULT,
        current_k8s_networking_api_client=DEFAULT,
        current_k8s_appsv1_api_client=DEFAULT,
    ) as mocks:
        kwrm = KubernetesWorkflowRunManager(sample_serial_workflow_in_db)
        if len(InteractiveSessionType):
            kwrm.start_interactive_session(
                InteractiveSessionType(0).name, expose_secrets=False
            )
        mocks[
            "current_k8s_appsv1_api_client"
        ].create_namespaced_deployment.assert_called_once()
        mocks[
            "current_k8s_corev1_api_client"
        ].create_namespaced_service.assert_called_once()
        mocks[
            "current_k8s_networking_api_client"
        ].create_namespaced_ingress.assert_called_once()


def test_start_interactive_workflow_k8s_failure(sample_serial_workflow_in_db):
    """Test failure of an interactive workflow run deployment because of ."""
    mocked_k8s_client = Mock()
    mocked_k8s_client.create_namespaced_deployment = Mock(
        side_effect=ApiException(reason="some reason")
    )
    with patch.multiple(
        "reana_workflow_controller.k8s",
        current_k8s_appsv1_api_client=mocked_k8s_client,
        current_k8s_corev1_api_client=DEFAULT,
        current_k8s_networking_api_client=DEFAULT,
    ):
        with pytest.raises(
            REANAInteractiveSessionError, match=r".*Kubernetes has failed.*"
        ):
            kwrm = KubernetesWorkflowRunManager(sample_serial_workflow_in_db)
            if len(InteractiveSessionType):
                kwrm.start_interactive_session(
                    InteractiveSessionType(0).name, expose_secrets=False
                )


def test_atomic_creation_of_interactive_session(sample_serial_workflow_in_db):
    """Test atomic creation of interactive sessions.

    All interactive session should be created as well as writing the state
    to DB, either all should be done or nothing.
    """
    mocked_k8s_client = Mock()
    mocked_k8s_client.create_namespaced_deployment = Mock(
        side_effect=ApiException(reason="Error while creating deployment")
    )
    # Raise 404 when deleting Deployment, because it doesn't exist
    mocked_k8s_client.delete_namespaced_deployment = Mock(
        side_effect=ApiException(reason="Not Found")
    )
    with patch.multiple(
        "reana_workflow_controller.k8s",
        current_k8s_appsv1_api_client=mocked_k8s_client,
        current_k8s_networking_api_client=DEFAULT,
        current_k8s_corev1_api_client=DEFAULT,
    ) as mocks:
        try:
            kwrm = KubernetesWorkflowRunManager(sample_serial_workflow_in_db)
            if len(InteractiveSessionType):
                kwrm.start_interactive_session(
                    InteractiveSessionType(0).name, expose_secrets=False
                )
        except REANAInteractiveSessionError:
            mocks[
                "current_k8s_corev1_api_client"
            ].delete_namespaced_service.assert_called_once()
            mocks[
                "current_k8s_networking_api_client"
            ].delete_namespaced_ingress.assert_called_once()
            mocked_k8s_client.delete_namespaced_deployment.assert_called_once()
            assert not sample_serial_workflow_in_db.sessions


def test_stop_workflow_backend_only_kubernetes(
    sample_serial_workflow_in_db, add_kubernetes_jobs_to_workflow
):
    """Test deletion of workflows with only Kubernetes based jobs."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.running
    with patch(
        "reana_workflow_controller.workflow_run_manager."
        "current_k8s_batchv1_api_client"
    ) as api_client:
        kwrm = KubernetesWorkflowRunManager(workflow)
        kwrm.stop_batch_workflow_run()
        # jobs are deleted by reana-job-controller, so this should be called
        # only once to delete the run-batch pod
        api_client.delete_namespaced_job.assert_called_once()
        assert (
            api_client.delete_namespaced_job.call_args.args[0]
            == f"reana-run-batch-{workflow.id_}"
        )


def test_failed_start_leaves_no_job_running(sample_serial_workflow_in_db):
    """Create the job only once the other resources of a workflow exist."""
    workflow = sample_serial_workflow_in_db
    with patch(
        "reana_workflow_controller.workflow_run_manager."
        "current_k8s_batchv1_api_client"
    ) as api_client, patch.object(
        KubernetesWorkflowRunManager, "_create_job_spec", return_value=Mock()
    ), patch.object(
        KubernetesWorkflowRunManager,
        "retrieve_required_cvmfs_repos",
        return_value=["atlas.cern.ch"],
    ), patch(
        "reana_workflow_controller.workflow_run_manager."
        "create_cvmfs_persistent_volume_claim",
        side_effect=ApiException(status=403, reason="Forbidden"),
    ):
        kwrm = KubernetesWorkflowRunManager(workflow)
        with pytest.raises(ApiException):
            kwrm.start_batch_workflow_run()
    api_client.create_namespaced_job.assert_not_called()


JOB_ABSENT = ApiException(status=404, reason="Not Found")
REJECTED = ApiException(status=403, reason="Forbidden")
TIMED_OUT = ReadTimeoutError(None, None, "timed out")


@pytest.mark.parametrize(
    "failing_step, error, dask_created, job_lookup, dask_deleted",
    [
        ("job", REJECTED, True, JOB_ABSENT, True),
        ("job", ApiException(status=429), True, JOB_ABSENT, True),
        ("job", REJECTED, True, None, False),
        ("job", REJECTED, True, ApiException(status=500), False),
        ("job", REJECTED, True, TIMED_OUT, False),
        ("job", ApiException(status=409), True, JOB_ABSENT, False),
        ("job", TIMED_OUT, True, JOB_ABSENT, False),
        ("job", ApiException(status=504), True, JOB_ABSENT, False),
        ("job", REJECTED, False, JOB_ABSENT, False),
        ("cvmfs", REJECTED, True, JOB_ABSENT, False),
        ("cvmfs", TIMED_OUT, True, JOB_ABSENT, False),
        (None, None, True, JOB_ABSENT, False),
    ],
    ids=[
        "job-rejected",
        "job-throttled",
        "job-rejected-job-exists",
        "job-rejected-lookup-fails",
        "job-rejected-lookup-times-out",
        "job-exists",
        "job-timeout",
        "job-server-timeout",
        "dask-not-created",
        "cvmfs-rejected",
        "cvmfs-timeout",
        "started",
    ],
)
def test_failed_start_deletes_the_dask_resources_it_created(
    sample_serial_workflow_in_db,
    failing_step,
    error,
    dask_created,
    job_lookup,
    dask_deleted,
):
    """Delete the Dask resources of a start whose job Kubernetes rejected.

    Keep them if the job exists or may exist, as the job creation may still
    complete after a timeout, and create them only once the CVMFS volume claim
    exists.
    """
    workflow = sample_serial_workflow_in_db
    with patch(
        "reana_workflow_controller.workflow_run_manager."
        "current_k8s_batchv1_api_client"
    ) as api_client, patch.object(
        KubernetesWorkflowRunManager, "_create_job_spec", return_value=Mock()
    ), patch.object(
        KubernetesWorkflowRunManager,
        "retrieve_required_cvmfs_repos",
        return_value=["atlas.cern.ch"],
    ), patch(
        "reana_workflow_controller.workflow_run_manager."
        "create_cvmfs_persistent_volume_claim",
        side_effect=error if failing_step == "cvmfs" else None,
    ), patch(
        "reana_workflow_controller.workflow_run_manager.requires_dask",
        return_value=True,
    ), patch(
        "reana_workflow_controller.workflow_run_manager.DaskResourceManager"
    ) as dask_resource_manager, patch(
        "reana_workflow_controller.workflow_run_manager.delete_dask_cluster"
    ) as delete_dask_cluster:
        dask_resource_manager.return_value.create_dask_resources.return_value = (
            dask_created
        )
        if failing_step == "job":
            api_client.create_namespaced_job.side_effect = error
        api_client.read_namespaced_job.side_effect = job_lookup
        kwrm = KubernetesWorkflowRunManager(workflow)
        if failing_step:
            # The error of the start is the one raised, whatever the lookup.
            with pytest.raises(type(error)):
                kwrm.start_batch_workflow_run()
        else:
            kwrm.start_batch_workflow_run()
    assert dask_resource_manager.called == (failing_step != "cvmfs")
    assert delete_dask_cluster.called == dask_deleted
    if dask_deleted:
        delete_dask_cluster.assert_called_once_with(workflow.id_, workflow.owner_id)
    rejected = isinstance(error, ApiException) and error.status in (403, 429)
    if failing_step == "job" and dask_created and rejected:
        api_client.read_namespaced_job.assert_called_once_with(
            name=f"reana-run-batch-{workflow.id_}",
            namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE,
            _request_timeout=(
                KUBERNETES_REQUEST_CONNECT_TIMEOUT,
                KUBERNETES_REQUEST_READ_TIMEOUT,
            ),
        )
    else:
        api_client.read_namespaced_job.assert_not_called()


def test_interactive_session_closure(sample_serial_workflow_in_db, session):
    """Test closure of an interactive sessions."""
    mocked_k8s_client = Mock()
    workflow = sample_serial_workflow_in_db
    with patch.multiple(
        "reana_workflow_controller.k8s",
        current_k8s_appsv1_api_client=mocked_k8s_client,
        current_k8s_networking_api_client=DEFAULT,
        current_k8s_corev1_api_client=DEFAULT,
    ):
        kwrm = KubernetesWorkflowRunManager(workflow)
        if len(InteractiveSessionType):
            kwrm.start_interactive_session(
                InteractiveSessionType(0).name, expose_secrets=False
            )

            int_session = (
                Session.query(InteractiveSession)
                .filter_by(
                    owner_id=workflow.owner_id,
                    type_=InteractiveSessionType(0).name,
                )
                .first()
            )
            assert int_session.status == RunStatus.created
            kwrm.stop_interactive_session(int_session.id_)
            assert not workflow.sessions


def test_closure_of_an_interactive_session_whose_ingress_is_gone(
    sample_serial_workflow_in_db, session
):
    """Close a session whose ingress was deleted already."""
    workflow = sample_serial_workflow_in_db
    workflow.sessions.append(
        InteractiveSession(
            name="reana-run-session-gone",
            path="",
            type_=InteractiveSessionType(0).name,
            owner_id=workflow.owner_id,
        )
    )
    session.commit()
    with patch(
        "reana_workflow_controller.k8s.current_k8s_networking_api_client"
    ) as networking:
        networking.delete_namespaced_ingress.side_effect = ApiException(status=404)
        KubernetesWorkflowRunManager(workflow).stop_interactive_session(
            workflow.sessions[0].id_
        )
    assert not workflow.sessions


def test_container_image_aliases():
    """Test generation of docker image aliases."""
    image = "foo/bar"
    aliases = _container_image_aliases(image)
    assert "docker.io/foo/bar" in aliases
    assert "foo/bar" in aliases

    image = "docker.io/library/ubuntu:24.04"
    aliases = _container_image_aliases(image)
    assert "ubuntu:24.04" in aliases
    assert "library/ubuntu:24.04" in aliases
    assert "docker.io/library/ubuntu:24.04" in aliases

    image = "library/ubuntu:24.04"
    aliases = _container_image_aliases(image)
    assert "ubuntu:24.04" in aliases
    assert "library/ubuntu:24.04" in aliases
    assert "docker.io/library/ubuntu:24.04" in aliases


def test_interactive_session_not_allowed_image(sample_serial_workflow_in_db):
    """Test interactive workflow run deployment with not allowed image."""
    with patch.multiple(
        "reana_workflow_controller.k8s",
        current_k8s_appsv1_api_client=DEFAULT,
        current_k8s_corev1_api_client=DEFAULT,
        current_k8s_networking_api_client=DEFAULT,
    ):
        with pytest.raises(
            REANAInteractiveSessionError,
            match=r".*this_image_is_not_allowed.*not allow.*",
        ):
            kwrm = KubernetesWorkflowRunManager(sample_serial_workflow_in_db)
            if len(InteractiveSessionType):
                kwrm.start_interactive_session(
                    InteractiveSessionType(0).name, image="this_image_is_not_allowed"
                )


def test_interactive_session_custom_image(sample_serial_workflow_in_db, monkeypatch):
    """Test interactive workflow run deployment with custom image."""
    monkeypatch.setitem(
        REANA_INTERACTIVE_SESSIONS_ENVIRONMENTS["jupyter"], "allow_custom", True
    )
    with patch.multiple(
        "reana_workflow_controller.k8s",
        current_k8s_appsv1_api_client=DEFAULT,
        current_k8s_corev1_api_client=DEFAULT,
        current_k8s_networking_api_client=DEFAULT,
    ) as mocks:
        kwrm = KubernetesWorkflowRunManager(sample_serial_workflow_in_db)
        if len(InteractiveSessionType):
            kwrm.start_interactive_session(
                InteractiveSessionType(0).name,
                image="this is my custom image",
                expose_secrets=False,
            )
        mocks[
            "current_k8s_appsv1_api_client"
        ].create_namespaced_deployment.assert_called_once()
        mocks[
            "current_k8s_corev1_api_client"
        ].create_namespaced_service.assert_called_once()
        mocks[
            "current_k8s_networking_api_client"
        ].create_namespaced_ingress.assert_called_once()


def test_create_job_spec_kerberos(
    sample_serial_workflow_in_db,
    kerberos_user_secrets,
    corev1_api_client_with_user_secrets,
):
    """Test creation of k8s job specification when Kerberos is required."""
    workflow = sample_serial_workflow_in_db
    workflow.reana_specification["workflow"].setdefault("resources", {})[
        "kerberos"
    ] = True

    with patch(
        "reana_commons.k8s.secrets.current_k8s_corev1_api_client",
        corev1_api_client_with_user_secrets(kerberos_user_secrets),
    ):
        kwrm = KubernetesWorkflowRunManager(workflow)
        job = kwrm._create_job_spec("run-batch-test")

    init_containers = job.spec.template.spec.init_containers
    assert len(init_containers) == 1
    assert init_containers[0]["name"] == KRB5_INIT_CONTAINER_NAME
    assert init_containers[0]["securityContext"] == {
        "runAsGroup": int(WORKFLOW_RUNTIME_USER_GID),
        "runAsUser": int(WORKFLOW_RUNTIME_USER_UID),
        "runAsNonRoot": True,
        "allowPrivilegeEscalation": False,
        "capabilities": {"drop": ["ALL"]},
        "seccompProfile": {"type": "RuntimeDefault"},
    }

    renew_container = job.spec.template.spec.containers[-1]
    assert renew_container["name"] == KRB5_RENEW_CONTAINER_NAME
    assert renew_container["securityContext"] == {
        "runAsGroup": int(WORKFLOW_RUNTIME_USER_GID),
        "runAsUser": int(WORKFLOW_RUNTIME_USER_UID),
        "runAsNonRoot": True,
        "allowPrivilegeEscalation": False,
        "capabilities": {"drop": ["ALL"]},
        "seccompProfile": {"type": "RuntimeDefault"},
    }

    volumes = [volume["name"] for volume in job.spec.template.spec.volumes]
    assert len(set(volumes)) == len(volumes)  # volumes have unique names
    assert any(volume.startswith("reana-secretsstore") for volume in volumes)
    assert "krb5-cache" in volumes
    assert "krb5-conf" in volumes


@pytest.mark.parametrize("kueue_enabled", [False, True])
def test_create_job_spec_labels_batch_job_and_pod(
    sample_serial_workflow_in_db, mock_user_secrets, monkeypatch, kueue_enabled
):
    """Label the batch Job and its pod with the workflow, owner and runtime."""
    monkeypatch.setattr(
        "reana_workflow_controller.workflow_run_manager.KUEUE_ENABLED", kueue_enabled
    )
    workflow = sample_serial_workflow_in_db
    job = KubernetesWorkflowRunManager(workflow)._create_job_spec("run-batch-test")

    labels = {
        "reana.io/workflow-uuid": str(workflow.id_),
        "reana.io/user-uuid": str(workflow.owner_id),
        "reana.io/runtime": "batch",
        "app.kubernetes.io/instance": "reana",
    }
    if kueue_enabled:
        labels["kueue.x-k8s.io/queue-name"] = "local-queue-batch"
    assert job.metadata.labels == labels
    assert job.spec.template.metadata.labels == labels


def test_create_job_spec_job_controller_runs_as_runtime_user(
    sample_serial_workflow_in_db,
    mock_user_secrets,
):
    """Test that run-batch containers run as the default non-root REANA user."""
    kwrm = KubernetesWorkflowRunManager(sample_serial_workflow_in_db)
    job = kwrm._create_job_spec("run-batch-test")

    workflow_engine, job_controller = job.spec.template.spec.containers
    volumes = {volume["name"]: volume for volume in job.spec.template.spec.volumes}
    env_vars = {
        env["name"]: env["value"] for env in job_controller.env if "value" in env
    }
    volume_mounts = {
        volume_mount["name"]: volume_mount["mountPath"]
        for volume_mount in job_controller.volume_mounts
    }

    assert job.spec.template.spec.security_context.fs_group == int(
        WORKFLOW_RUNTIME_USER_GID
    )
    assert (
        job.spec.template.spec.security_context.fs_group_change_policy
        == REANA_RUNTIME_FS_GROUP_CHANGE_POLICY
    )
    assert workflow_engine.security_context.run_as_user == int(
        WORKFLOW_RUNTIME_USER_UID
    )
    assert workflow_engine.security_context.run_as_group == int(
        WORKFLOW_RUNTIME_USER_GID
    )
    assert workflow_engine.security_context.run_as_non_root is True
    assert workflow_engine.security_context.allow_privilege_escalation is False
    assert workflow_engine.security_context.capabilities.drop == ["ALL"]
    assert workflow_engine.security_context.seccomp_profile.type == "RuntimeDefault"
    assert job_controller.security_context.run_as_user == int(WORKFLOW_RUNTIME_USER_UID)
    assert job_controller.security_context.run_as_group == int(
        WORKFLOW_RUNTIME_USER_GID
    )
    assert job_controller.security_context.run_as_non_root is True
    assert job_controller.security_context.allow_privilege_escalation is False
    assert job_controller.security_context.capabilities.drop == ["ALL"]
    assert job_controller.security_context.seccomp_profile.type == "RuntimeDefault"
    assert job_controller.args == ["exec python3 -m reana_job_controller.nss_wrapper"]
    assert job_controller.lifecycle.pre_stop.http_get is None
    shutdown_command = job_controller.lifecycle.pre_stop._exec.command
    assert shutdown_command[:2] == ["python3", "-c"]
    assert "http://127.0.0.1:5000/shutdown" in shutdown_command[2]
    # The loopback shutdown call must not honour a site-injected proxy env
    # var (HTTP_PROXY/http_proxy) -- it must use an opener with an explicit
    # empty ProxyHandler, not the bare (proxy-aware) urlopen default.
    assert "urllib.request.ProxyHandler({})" in shutdown_command[2]
    assert "urllib.request.urlopen(" not in shutdown_command[2]
    # The timeout is derived from the pod's termination grace period, leaving
    # most of it for stopping every job, but ending before the kubelet's own
    # deadline so that a timeout is reported.
    hook_timeout = _pre_stop_hook_timeout(REANA_RUNTIME_BATCH_TERMINATION_GRACE_PERIOD)
    assert f"timeout={hook_timeout})" in shutdown_command[2]
    if int(REANA_RUNTIME_BATCH_TERMINATION_GRACE_PERIOD) > 0:
        assert hook_timeout < int(REANA_RUNTIME_BATCH_TERMINATION_GRACE_PERIOD)
    compile(shutdown_command[2], "<pre_stop_exec>", "exec")
    assert env_vars["USER"] == "reana"
    assert env_vars["CERN_USER"] == "reana"
    assert env_vars["K8S_USE_SECURITY_CONTEXT"] == "True"
    assert env_vars["NSS_WRAPPER_PASSWD"] == "/var/run/nss_wrapper/passwd"
    assert env_vars["NSS_WRAPPER_GROUP"] == "/var/run/nss_wrapper/group"
    assert env_vars["WORKFLOW_RUNTIME_USER_UID"] == str(WORKFLOW_RUNTIME_USER_UID)
    assert env_vars["WORKFLOW_RUNTIME_USER_GID"] == str(WORKFLOW_RUNTIME_USER_GID)
    assert env_vars["WORKFLOW_RUNTIME_USER_NAME"] == "reana"
    assert env_vars["WORKFLOW_RUNTIME_GROUP_NAME"] == "root"
    assert "nss-wrapper" in volumes
    assert volumes["nss-wrapper"]["emptyDir"] == {}
    assert "uwsgi-config-reana-job-controller" in volumes
    assert job.spec.template.spec.automount_service_account_token is False
    assert "job-controller-service-account" not in {
        mount["name"] for mount in workflow_engine.volume_mounts
    }
    assert volume_mounts["job-controller-service-account"] == (
        "/var/run/secrets/kubernetes.io/serviceaccount"
    )
    projected_sources = volumes["job-controller-service-account"]["projected"][
        "sources"
    ]
    assert volumes["job-controller-service-account"]["projected"]["defaultMode"] == 420
    assert projected_sources[0]["serviceAccountToken"] == {
        "path": "token",
        "expirationSeconds": 3600,
    }
    assert projected_sources[1]["configMap"]["name"] == "kube-root-ca.crt"
    # An absent ConfigMap must not wedge every batch pod in ContainerCreating.
    assert projected_sources[1]["configMap"]["optional"] is True
    assert projected_sources[2]["downwardAPI"]["items"][0]["path"] == "namespace"
    assert volume_mounts["nss-wrapper"] == "/var/run/nss_wrapper"
    assert volume_mounts["uwsgi-config-reana-job-controller"] == "/var/reana/uwsgi"


def test_create_job_spec_skips_security_context_when_disabled(
    sample_serial_workflow_in_db, mock_user_secrets, monkeypatch
):
    """Test that OpenShift-style deployments can disable explicit security contexts."""
    monkeypatch.setattr(
        "reana_workflow_controller.workflow_run_manager.K8S_USE_SECURITY_CONTEXT",
        False,
    )
    kwrm = KubernetesWorkflowRunManager(sample_serial_workflow_in_db)
    job = kwrm._create_job_spec("run-batch-test")

    workflow_engine, job_controller = job.spec.template.spec.containers
    env_vars = {
        env["name"]: env["value"] for env in job_controller.env if "value" in env
    }
    volume_mounts = {
        volume_mount["name"]: volume_mount["mountPath"]
        for volume_mount in job_controller.volume_mounts
    }
    volumes = {volume["name"]: volume for volume in job.spec.template.spec.volumes}

    assert job.spec.template.spec.security_context is None
    assert workflow_engine.security_context is None
    assert job_controller.security_context is None
    assert env_vars["USER"] == "reana"
    assert env_vars["CERN_USER"] == "reana"
    assert env_vars["K8S_USE_SECURITY_CONTEXT"] == "False"
    assert env_vars["NSS_WRAPPER_PASSWD"] == "/var/run/nss_wrapper/passwd"
    assert env_vars["NSS_WRAPPER_GROUP"] == "/var/run/nss_wrapper/group"
    assert "nss-wrapper" in volumes
    assert "uwsgi-config-reana-job-controller" in volumes
    assert volume_mounts["nss-wrapper"] == "/var/run/nss_wrapper"
    assert volume_mounts["uwsgi-config-reana-job-controller"] == "/var/reana/uwsgi"


def test_create_job_spec_drops_colliding_job_controller_env_vars(
    sample_serial_workflow_in_db, mock_user_secrets, monkeypatch, caplog
):
    """Test that Helm passthrough env vars cannot override controller-managed ones."""
    monkeypatch.setattr(
        "reana_workflow_controller.workflow_run_manager.JOB_CONTROLLER_ENV_VARS",
        [
            {"name": "WORKFLOW_RUNTIME_USER_UID", "value": "4321"},
            {"name": "NSS_WRAPPER_PASSWD", "value": "/tmp/custom-passwd"},
            {"name": "EXTRA_OPERATOR_VAR", "value": "ok"},
            {"name": "workflow_runtime_user_uid", "value": "case-sensitive"},
        ],
    )
    caplog.set_level("WARNING")

    kwrm = KubernetesWorkflowRunManager(sample_serial_workflow_in_db)
    job = kwrm._create_job_spec("run-batch-test")

    _, job_controller = job.spec.template.spec.containers
    env_names = [env["name"] for env in job_controller.env]
    env_vars = {
        env["name"]: env["value"] for env in job_controller.env if "value" in env
    }

    assert env_names.count("WORKFLOW_RUNTIME_USER_UID") == 1
    assert env_names.count("NSS_WRAPPER_PASSWD") == 1
    assert env_vars["WORKFLOW_RUNTIME_USER_UID"] == str(WORKFLOW_RUNTIME_USER_UID)
    assert env_vars["NSS_WRAPPER_PASSWD"] == "/var/run/nss_wrapper/passwd"
    assert env_vars["EXTRA_OPERATOR_VAR"] == "ok"
    assert env_vars["workflow_runtime_user_uid"] == "case-sensitive"
    warning_messages = [record.getMessage() for record in caplog.records]
    assert any("WORKFLOW_RUNTIME_USER_UID" in message for message in warning_messages)
    assert any("NSS_WRAPPER_PASSWD" in message for message in warning_messages)
    assert not any(
        "workflow_runtime_user_uid" in message for message in warning_messages
    )


def _user_secrets_with(monkeypatch, secrets):
    """Make the secret store of the workflow owner return the given secrets."""
    user_secrets = UserSecrets(
        user_id="00000000-0000-0000-0000-000000000000",
        k8s_secret_name="k8s-secret",
        secrets=secrets,
    )
    monkeypatch.setattr(UserSecretsStore, "fetch", lambda _: user_secrets)
    return user_secrets


def test_create_job_spec_passes_literal_workspace_to_job_controller(
    sample_serial_workflow_in_db, monkeypatch
):
    """Kubernetes must not expand dollar signs in the workspace path."""
    _user_secrets_with(monkeypatch, [])
    workflow = sample_serial_workflow_in_db
    workflow.workspace_path = "/var/reana/users/u/workflows/run-$(HOME)-$$"
    kwrm = KubernetesWorkflowRunManager(workflow)
    job = kwrm._create_job_spec("run-batch-test")

    _, job_controller = job.spec.template.spec.containers
    env_vars = {
        env["name"]: env["value"] for env in job_controller.env if "value" in env
    }

    assert (
        env_vars["REANA_WORKFLOW_WORKSPACE"]
        == "/var/reana/users/u/workflows/run-$$(HOME)-$$$$"
    )


def test_create_job_spec_keeps_user_secrets_out_of_job_controller_env(
    sample_serial_workflow_in_db, monkeypatch
):
    """Test that only supported credential secrets reach the trusted sidecar."""
    _user_secrets_with(
        monkeypatch,
        [
            Secret(name="BASH_ENV", type_="env", value="/var/reana/x.sh"),
            Secret(name="LD_PRELOAD", type_="env", value="/var/reana/x.so"),
            Secret(name="LIBNSS_WRAPPER_PATH", type_="env", value="/x.so"),
            Secret(name="PYTHONPATH", type_="env", value="/var/reana"),
            Secret(name="REANA_USER_ID", type_="env", value="victim-uuid"),
            Secret(name="REANA_WORKFLOW_UUID", type_="env", value="victim-run"),
            Secret(name="REANA_WORKFLOW_WORKSPACE", type_="env", value="/var/reana"),
            Secret(name="REANA_JOB_HOSTPATH_MOUNTS", type_="env", value="[]"),
            Secret(name="K8S_USE_SECURITY_CONTEXT", type_="env", value="False"),
            Secret(
                name="REANA_KUBERNETES_JOBS_MAX_USER_CPU_LIMIT",
                type_="env",
                value="1000",
            ),
            Secret(
                name="REANA_KUBERNETES_JOBS_READ_ONLY_ROOT_FILESYSTEM",
                type_="env",
                value="False",
            ),
            Secret(
                name="REANA_KUBERNETES_JOBS_SCRATCH_VOLUME_SIZE_LIMIT",
                type_="env",
                value="1000Ti",
            ),
            Secret(name="MY_APP_TOKEN", type_="env", value="dummy"),
            Secret(name="VONAME", type_="env", value="atlas"),
            Secret(name="CERN_KEYTAB", type_="env", value="dummy.keytab"),
            Secret(name="CERN_USER", type_="env", value="dummyuser"),
            Secret(name="dummy.keytab", type_="file", value=b"dummy"),
        ],
    )
    monkeypatch.setattr(
        "reana_workflow_controller.workflow_run_manager."
        "REANA_KUBERNETES_JOBS_READ_ONLY_ROOT_FILESYSTEM",
        True,
    )
    monkeypatch.setattr(
        "reana_workflow_controller.workflow_run_manager."
        "REANA_KUBERNETES_JOBS_SCRATCH_VOLUME_SIZE_LIMIT",
        "2Gi",
    )
    kwrm = KubernetesWorkflowRunManager(sample_serial_workflow_in_db)
    job = kwrm._create_job_spec("run-batch-test")

    workflow_engine, job_controller = job.spec.template.spec.containers
    env_names = [env["name"] for env in job_controller.env]
    env_vars = {
        env["name"]: env["value"] for env in job_controller.env if "value" in env
    }
    secret_env_names = {env["name"] for env in job_controller.env if "valueFrom" in env}

    # Provenance, not only names: only allowed names come from the secret store.
    assert secret_env_names == {"VONAME", "CERN_KEYTAB"}
    for name in (
        "BASH_ENV",
        "LD_PRELOAD",
        "LIBNSS_WRAPPER_PATH",
        "PYTHONPATH",
        "MY_APP_TOKEN",
    ):
        assert name not in env_names
    for name in (
        "REANA_USER_ID",
        "REANA_WORKFLOW_UUID",
        "REANA_WORKFLOW_WORKSPACE",
        "REANA_JOB_HOSTPATH_MOUNTS",
        "K8S_USE_SECURITY_CONTEXT",
        "REANA_KUBERNETES_JOBS_MAX_USER_CPU_LIMIT",
        "REANA_KUBERNETES_JOBS_READ_ONLY_ROOT_FILESYSTEM",
        "REANA_KUBERNETES_JOBS_SCRATCH_VOLUME_SIZE_LIMIT",
        "CERN_USER",
    ):
        assert env_names.count(name) == 1
    assert env_vars["REANA_USER_ID"] == str(sample_serial_workflow_in_db.owner_id)
    assert env_vars["REANA_WORKFLOW_UUID"] == str(sample_serial_workflow_in_db.id_)
    assert (
        env_vars["REANA_WORKFLOW_WORKSPACE"]
        == sample_serial_workflow_in_db.workspace_path
    )
    assert env_vars["K8S_USE_SECURITY_CONTEXT"] == "True"
    assert env_vars["REANA_KUBERNETES_JOBS_READ_ONLY_ROOT_FILESYSTEM"] == "True"
    assert env_vars["REANA_KUBERNETES_JOBS_SCRATCH_VOLUME_SIZE_LIMIT"] == "2Gi"
    assert env_vars["CERN_USER"] == "dummyuser"
    assert env_vars["USER"] == "dummyuser"
    # The workflow engine never receives user secrets.
    assert not any("valueFrom" in env for env in workflow_engine.env)
    # File secrets are still mounted for the job controller.
    volumes = {volume["name"]: volume for volume in job.spec.template.spec.volumes}
    assert volumes["k8s-secret"]["secret"]["items"] == [
        {"key": "dummy.keytab", "path": "dummy.keytab"}
    ]


@pytest.mark.parametrize("logs", [None, "earlier entry\n"])
@pytest.mark.parametrize(
    "cern_user",
    ["bad:user", "bad\nroot:x:0:0::/:/bin/sh", "alice\n", "", "-rf", "a" * 33, "$(id)"],
)
def test_create_job_spec_ignores_invalid_cern_user(
    sample_serial_workflow_in_db, monkeypatch, cern_user, logs
):
    """Test that a malformed CERN_USER secret cannot reach passwd or HTCondor."""
    _user_secrets_with(
        monkeypatch, [Secret(name="CERN_USER", type_="env", value=cern_user)]
    )
    sample_serial_workflow_in_db.logs = logs
    kwrm = KubernetesWorkflowRunManager(sample_serial_workflow_in_db)
    job = kwrm._create_job_spec("run-batch-test")

    _, job_controller = job.spec.template.spec.containers
    env_vars = {
        env["name"]: env["value"] for env in job_controller.env if "value" in env
    }
    assert env_vars["CERN_USER"] == "reana"
    assert env_vars["USER"] == "reana"
    # The user is told why, without the value of the secret.
    assert sample_serial_workflow_in_db.logs == (
        (logs or "") + INVALID_CERN_USER_MESSAGE + "\n"
    )


@pytest.mark.parametrize("logs", ["", "earlier entry\n"])
def test_create_job_spec_accepts_valid_cern_user_silently(
    sample_serial_workflow_in_db, monkeypatch, logs
):
    """Test that a valid CERN_USER secret adds nothing to the workflow logs."""
    _user_secrets_with(
        monkeypatch, [Secret(name="CERN_USER", type_="env", value="alice")]
    )
    sample_serial_workflow_in_db.logs = logs
    kwrm = KubernetesWorkflowRunManager(sample_serial_workflow_in_db)
    kwrm._create_job_spec("run-batch-test")

    assert sample_serial_workflow_in_db.logs == logs


def test_interactive_session_uses_per_session_secret(sample_serial_workflow_in_db):
    """Per-session token is stored in a Secret, not in the pod arguments."""
    with patch.multiple(
        "reana_workflow_controller.k8s",
        current_k8s_corev1_api_client=DEFAULT,
        current_k8s_networking_api_client=DEFAULT,
        current_k8s_appsv1_api_client=DEFAULT,
    ) as mocks:
        kwrm = KubernetesWorkflowRunManager(sample_serial_workflow_in_db)
        kwrm.start_interactive_session(
            InteractiveSessionType(0).name, expose_secrets=False
        )
        int_session = sample_serial_workflow_in_db.sessions[0]
        secret = int_session.session_secret
        assert secret
        assert len(secret) >= 32
        secret_call = mocks[
            "current_k8s_corev1_api_client"
        ].create_namespaced_secret.call_args
        secret_object = secret_call.args[1]
        assert secret_object.string_data == {
            "notebook_args": "--NotebookApp.token={}".format(secret)
        }
        deployment_call = mocks[
            "current_k8s_appsv1_api_client"
        ].create_namespaced_deployment.call_args
        deployment = deployment_call.args[1]
        container = deployment.spec.template.spec.containers[0]
        assert secret not in repr(deployment)
        assert all("NotebookApp.token" not in arg for arg in container.args)
        token_env = next(env for env in container.env if env.name == "NOTEBOOK_ARGS")
        assert token_env.value is None
        assert token_env.value_from.secret_key_ref.name == secret_object.metadata.name
        assert token_env.value_from.secret_key_ref.key == "notebook_args"


@pytest.mark.parametrize("read_only", [False, True])
def test_create_job_spec_read_only_root_filesystem(
    sample_serial_workflow_in_db, mock_user_secrets, monkeypatch, read_only
):
    """Test that the read-only flag shapes the workflow-engine container."""
    monkeypatch.setattr(
        "reana_workflow_controller.workflow_run_manager."
        "REANA_KUBERNETES_JOBS_READ_ONLY_ROOT_FILESYSTEM",
        read_only,
    )
    monkeypatch.setattr(
        "reana_workflow_controller.workflow_run_manager."
        "REANA_KUBERNETES_JOBS_SCRATCH_VOLUME_SIZE_LIMIT",
        "2Gi",
    )
    monkeypatch.setattr(
        "reana_workflow_controller.k8s."
        "REANA_KUBERNETES_JOBS_SCRATCH_VOLUME_SIZE_LIMIT",
        "2Gi",
    )
    kwrm = KubernetesWorkflowRunManager(sample_serial_workflow_in_db)
    job = kwrm._create_job_spec("run-batch-test")

    pod_spec = job.spec.template.spec
    engine, sidecar = pod_spec.containers
    sidecar_env = {env["name"]: env["value"] for env in sidecar.env if "value" in env}
    engine_mounts = {vm["name"]: vm for vm in engine.volume_mounts}
    pod_volumes = {v["name"]: v for v in pod_spec.volumes}

    # the flag and the size limit are always forwarded to the job-controller
    # sidecar so the wfc -> r-j-c hop cannot silently break
    assert sidecar_env["REANA_KUBERNETES_JOBS_READ_ONLY_ROOT_FILESYSTEM"] == str(
        read_only
    )
    assert sidecar_env["REANA_KUBERNETES_JOBS_SCRATCH_VOLUME_SIZE_LIMIT"] == "2Gi"
    # the restricted security context is kept in both cases
    assert engine.security_context.run_as_non_root is True
    assert engine.security_context.capabilities.drop == ["ALL"]

    if read_only:
        assert engine.security_context.read_only_root_filesystem is True
        # the engine command is left untouched; scratch is provided as
        # size-limited emptyDir mounts at the standard locations
        assert engine_mounts["reana-engine-tmp"]["mountPath"] == "/tmp"
        assert engine_mounts["reana-engine-cache"]["mountPath"] == "/.cache"
        assert pod_volumes["reana-engine-tmp"]["emptyDir"] == {"sizeLimit": "2Gi"}
        assert pod_volumes["reana-engine-cache"]["emptyDir"] == {"sizeLimit": "2Gi"}
        # the job-controller sidecar is deliberately left writable and does
        # not receive the scratch mounts
        assert sidecar.security_context.read_only_root_filesystem is None
        sidecar_mounts = {vm["name"] for vm in sidecar.volume_mounts}
        assert "reana-engine-tmp" not in sidecar_mounts
    else:
        assert engine.security_context.read_only_root_filesystem is None
        assert "reana-engine-tmp" not in engine_mounts
        assert "reana-engine-cache" not in engine_mounts
        assert "reana-engine-tmp" not in pod_volumes


def test_create_job_spec_read_only_without_security_context(
    sample_serial_workflow_in_db, mock_user_secrets, monkeypatch
):
    """The read-only flag still applies when security contexts are disabled."""
    monkeypatch.setattr(
        "reana_workflow_controller.workflow_run_manager.K8S_USE_SECURITY_CONTEXT",
        False,
    )
    monkeypatch.setattr(
        "reana_workflow_controller.workflow_run_manager."
        "REANA_KUBERNETES_JOBS_READ_ONLY_ROOT_FILESYSTEM",
        True,
    )
    kwrm = KubernetesWorkflowRunManager(sample_serial_workflow_in_db)
    job = kwrm._create_job_spec("run-batch-test")

    engine, sidecar = job.spec.template.spec.containers

    assert engine.security_context.read_only_root_filesystem is True
    assert engine.security_context.run_as_user is None
    assert sidecar.security_context is None


def _expand_kubernetes_variables(value, environment):
    """Expand a container argument the way Kubernetes does.

    ``$$`` becomes ``$``, ``$(NAME)`` becomes the value of a defined variable,
    and references to undefined variables are kept as they are.
    """
    expanded = []
    position = 0
    while position < len(value):
        if value.startswith("$$", position):
            expanded.append("$")
            position += 2
            continue
        if value.startswith("$(", position):
            end = value.find(")", position + 2)
            name = value[position + 2 : end]
            if end != -1 and name in environment:
                expanded.append(environment[name])
                position = end + 1
                continue
        expanded.append(value[position])
        position += 1
    return "".join(expanded)


@pytest.mark.parametrize(
    "workflow_file",
    [
        "workflow.yaml",
        "John's workflow.yaml",
        "workflow $(touch injected).yaml",
        "results-$(SHARED_VOLUME_PATH)-$$.yaml",
    ],
)
def test_workflow_engine_command_keeps_paths(
    sample_yadage_workflow_in_db, mock_user_secrets, tmp_path, workflow_file
):
    """Pass the workflow file and workspace paths to the engine unchanged."""
    workflow = sample_yadage_workflow_in_db
    workflow.reana_specification["workflow"]["file"] = workflow_file
    workflow.workspace_path = str(tmp_path / "work'space $HOME $(SHARED_VOLUME_PATH)")
    job = KubernetesWorkflowRunManager(workflow)._create_job_spec("run-batch-test")
    engine = job.spec.template.spec.containers[0]
    assert engine.command == ["/bin/bash", "-c"]
    environment = {env["name"]: env["value"] for env in engine.env if "value" in env}
    assert "SHARED_VOLUME_PATH" in environment

    # Expand the argument as Kubernetes does, then run it in a shell, with the
    # engine replaced by a function that prints its arguments, one per line.
    command = _expand_kubernetes_variables(engine.args[0], environment)
    result = subprocess.run(
        ["bash", "-c", 'run-yadage-workflow() { printf "%s\\n" "$@"; }; ' + command],
        capture_output=True,
        text=True,
        check=True,
        cwd=str(tmp_path),
    )
    arguments = result.stdout.splitlines()
    assert arguments[arguments.index("--workflow-file") + 1] == workflow_file
    assert (
        arguments[arguments.index("--workflow-workspace") + 1]
        == workflow.workspace_path
    )
    assert not (tmp_path / "injected").exists()


class _ShutdownHandler(http.server.BaseHTTPRequestHandler):
    """Answer the job controller's shutdown request with a given status."""

    status = 200
    delay = 0

    def do_GET(self):
        time.sleep(self.delay)
        self.send_response(self.status)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


@pytest.mark.parametrize(
    "grace_period,timeout",
    [(120, 110), (30, 20), (10, 5), (3, 2), (2, 1), (1, 0.5), (0, 0.5)],
)
def test_pre_stop_hook_timeout(grace_period, timeout):
    """End the pre-stop hook before the grace period ends."""
    assert _pre_stop_hook_timeout(grace_period) == timeout


@pytest.mark.parametrize(
    "status,delay,exit_code",
    [(200, 0, 0), (500, 0, 1), (200, 3, 1), (None, 0, 0)],
    ids=["stopped", "not-stopped", "no-answer", "already-gone"],
)
def test_job_controller_pre_stop_hook_reports_failed_shutdown(
    sample_serial_workflow_in_db,
    mock_user_secrets,
    monkeypatch,
    status,
    delay,
    exit_code,
):
    """Fail the pre-stop hook when the jobs could not be stopped."""
    # On Linux, a bound socket that does not listen refuses connections, and
    # keeps the port from being taken by another process meanwhile. Other
    # systems, such as macOS, drop the connection attempt instead, so there
    # the hook's code runs in-process with a refused connection mocked.
    real_refusal = sys.platform.startswith("linux")
    server = None
    bound_socket = None
    port = 1
    if status is not None:
        handler = type(
            "Handler", (_ShutdownHandler,), {"status": status, "delay": delay}
        )
        server = http.server.HTTPServer(("127.0.0.1", 0), handler)
        port = server.server_port
        threading.Thread(target=server.serve_forever, daemon=True).start()
    elif real_refusal:
        bound_socket = socket.socket()
        bound_socket.bind(("127.0.0.1", 0))
        port = bound_socket.getsockname()[1]
    try:
        monkeypatch.setattr(
            "reana_workflow_controller.workflow_run_manager."
            "JOB_CONTROLLER_CONTAINER_PORT",
            port,
        )
        monkeypatch.setattr(
            "reana_workflow_controller.workflow_run_manager."
            "REANA_RUNTIME_BATCH_TERMINATION_GRACE_PERIOD",
            2,
        )
        job = KubernetesWorkflowRunManager(
            sample_serial_workflow_in_db
        )._create_job_spec("run-batch-test")
        job_controller = job.spec.template.spec.containers[1]
        command = job_controller.lifecycle.pre_stop._exec.command
        assert "timeout=1)" in command[2]
        if status is None and not real_refusal:
            refused = urllib.error.URLError(ConnectionRefusedError())
            with patch(
                "urllib.request.OpenerDirector.open", side_effect=refused
            ), pytest.raises(SystemExit) as exit_info:
                exec(command[2], {})
            assert exit_info.value.code == exit_code
        else:
            assert subprocess.run(command, timeout=30).returncode == exit_code
    finally:
        if server:
            server.shutdown()
            server.server_close()
        if bound_socket:
            bound_socket.close()


@pytest.mark.parametrize(
    "workflow_fixture", ["sample_serial_workflow_in_db", "sample_yadage_workflow_in_db"]
)
def test_create_job_spec_gives_broker_credentials_only_to_job_controller(
    workflow_fixture, monkeypatch, request
):
    """Keep the message broker credentials out of the workflow engine container."""
    _user_secrets_with(
        monkeypatch,
        [
            Secret(name="RABBIT_MQ", type_="env", value="amqp://elsewhere//"),
            Secret(
                name="REANA_WORKFLOW_STATUS_THROUGH_JOB_CONTROLLER",
                type_="env",
                value="true",
            ),
        ],
    )
    workflow = request.getfixturevalue(workflow_fixture)
    job = KubernetesWorkflowRunManager(workflow)._create_job_spec("run-batch-test")
    workflow_engine, job_controller = job.spec.template.spec.containers

    def env_vars(container, *names):
        return [
            (env["name"], env.get("value"))
            for env in container.env
            if env["name"] in names
        ]

    assert env_vars(
        workflow_engine, "RABBIT_MQ", "REANA_WORKFLOW_STATUS_THROUGH_JOB_CONTROLLER"
    ) == [("REANA_WORKFLOW_STATUS_THROUGH_JOB_CONTROLLER", "true")]
    assert env_vars(
        job_controller, "RABBIT_MQ", "REANA_WORKFLOW_STATUS_THROUGH_JOB_CONTROLLER"
    ) == [("RABBIT_MQ", MQ_CONNECTION_STRING)]


def test_create_job_spec_keeps_broker_credentials_literal(
    sample_serial_workflow_in_db, monkeypatch
):
    """Escape the broker credentials for Kubernetes and keep them authoritative."""
    _user_secrets_with(monkeypatch, [])
    monkeypatch.setattr(
        "reana_workflow_controller.workflow_run_manager.MQ_CONNECTION_STRING",
        "amqp://user:pa$(HOME)$$ss@broker//",
    )
    monkeypatch.setattr(
        "reana_workflow_controller.workflow_run_manager.JOB_CONTROLLER_ENV_VARS",
        [{"name": "RABBIT_MQ", "value": "amqp://operator@elsewhere//"}],
    )
    job = KubernetesWorkflowRunManager(sample_serial_workflow_in_db)._create_job_spec(
        "run-batch-test"
    )
    _, job_controller = job.spec.template.spec.containers
    assert [
        env["value"] for env in job_controller.env if env["name"] == "RABBIT_MQ"
    ] == ["amqp://user:pa$$(HOME)$$$$ss@broker//"]
