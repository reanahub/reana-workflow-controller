# This file is part of REANA.
# Copyright (C) 2024, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from kubernetes import client
from kubernetes.client.rest import ApiException
import pytest
from reana_commons.config import WORKFLOW_RUNTIME_USER_GID, WORKFLOW_RUNTIME_USER_UID
from reana_commons.k8s.secrets import Secret, UserSecrets, UserSecretsStore
from reana_workflow_controller.config import (
    REANA_RUNTIME_FS_GROUP_CHANGE_POLICY,
    REANA_RUNTIME_SESSIONS_SUPPLEMENTAL_GROUPS,
)
from reana_workflow_controller.errors import ReservedEnvironmentVariableError
from reana_workflow_controller.k8s import (
    InteractiveDeploymentK8sBuilder,
    build_interactive_jupyter_deployment_k8s_objects,
    delete_job_objects,
    delete_k8s_objects_if_exist,
    delete_session_objects,
    get_compatible_kerberos_k8s_config,
    get_workflows_with_running_pods,
    instantiate_chained_k8s_objects,
    limit_credential_cache_volumes,
)


def test_session_secret_is_supported_by_create_and_delete(monkeypatch):
    """Session lifecycle creates and deletes per-session Secret objects."""
    create_secret = Mock(
        return_value=SimpleNamespace(
            _metadata=SimpleNamespace(uid="uid", name="session-auth"),
            _kind="Secret",
            _api_version="v1",
        )
    )
    delete_secret = Mock()
    monkeypatch.setattr(
        "reana_workflow_controller.k8s.current_k8s_corev1_api_client",
        SimpleNamespace(
            create_namespaced_secret=create_secret,
            delete_namespaced_secret=delete_secret,
            create_namespaced_service=Mock(),
            delete_namespaced_service=Mock(),
        ),
    )
    monkeypatch.setattr(
        "reana_workflow_controller.k8s.current_k8s_appsv1_api_client",
        SimpleNamespace(
            create_namespaced_deployment=Mock(),
            delete_namespaced_deployment=Mock(),
        ),
    )
    monkeypatch.setattr(
        "reana_workflow_controller.k8s.current_k8s_networking_api_client",
        SimpleNamespace(
            create_namespaced_ingress=Mock(),
            delete_namespaced_ingress=Mock(),
        ),
    )
    secret = client.V1Secret(
        metadata=client.V1ObjectMeta(name="session-auth"),
        string_data={"notebook_args": "--NotebookApp.token=not-in-a-pod-spec"},
    )

    instantiate_chained_k8s_objects({"secret": secret}, "default")
    delete_k8s_objects_if_exist({"secret": secret}, "default")

    create_secret.assert_called_once_with("default", secret)
    delete_secret.assert_called_once_with("session-auth", "default")


def test_interactive_deployment_k8s_builder_user_secrets(monkeypatch):
    """Expose user secrets in interactive sessions"""
    user_id = uuid4()
    user_secrets = UserSecrets(
        user_id=str(user_id),
        k8s_secret_name="k8s-secret",
        secrets=[Secret(name="third_env", type_="env", value="3")],
    )
    monkeypatch.setattr(
        UserSecretsStore,
        "fetch",
        lambda _: user_secrets,
    )

    builder = InteractiveDeploymentK8sBuilder(
        "name", "workflow_id", "owner_id", "workspace", "docker_image", "port", "path"
    )

    builder.add_command_arguments(["args"])
    builder.add_reana_shared_storage()
    builder.add_user_secrets()
    builder.add_environment_variable("first_env", "1")
    builder.add_environment_variable("second_env", "2")
    builder.add_run_with_runtime_user_permissions()
    objs = builder.get_deployment_objects()

    deployment = objs["deployment"]
    pod = deployment.spec.template.spec
    assert len(pod.containers) == 1
    assert any(v["name"] == "k8s-secret" for v in pod.volumes)
    assert any(vm["name"] == "k8s-secret" for vm in pod.containers[0].volume_mounts)
    assert any(e["name"] == "third_env" for e in pod.containers[0].env)
    assert pod.security_context.fs_group == int(WORKFLOW_RUNTIME_USER_GID)
    assert (
        pod.security_context.fs_group_change_policy
        == REANA_RUNTIME_FS_GROUP_CHANGE_POLICY
    )
    assert (
        pod.security_context.supplemental_groups
        == REANA_RUNTIME_SESSIONS_SUPPLEMENTAL_GROUPS
    )
    assert pod.containers[0].security_context.run_as_user == int(
        WORKFLOW_RUNTIME_USER_UID
    )
    assert pod.containers[0].security_context.run_as_group == int(
        WORKFLOW_RUNTIME_USER_GID
    )
    assert pod.containers[0].security_context.run_as_non_root is True
    assert pod.containers[0].security_context.allow_privilege_escalation is False
    assert pod.containers[0].security_context.capabilities.drop == ["ALL"]
    assert pod.containers[0].security_context.seccomp_profile.type == "RuntimeDefault"


def test_interactive_deployment_k8s_builder_labels_session_objects(monkeypatch):
    """Label all session objects and select the session pod by its workflow."""
    monkeypatch.setattr(
        "reana_workflow_controller.labels.REANA_COMPONENT_PREFIX", "worker-lab"
    )
    workflow_id, owner_id = uuid4(), uuid4()
    builder = InteractiveDeploymentK8sBuilder(
        "session-name", workflow_id, owner_id, "workspace", "image", 8888, "/path"
    )
    builder.add_session_secret("not-in-labels")
    objs = builder.get_deployment_objects()

    labels = {
        "reana.io/workflow-uuid": str(workflow_id),
        "reana.io/user-uuid": str(owner_id),
        "reana.io/runtime": "session",
        "app.kubernetes.io/instance": "worker-lab",
    }
    selector = {
        "reana.io/workflow-uuid": str(workflow_id),
        "reana.io/runtime": "session",
        "app.kubernetes.io/instance": "worker-lab",
    }
    deployment = objs["deployment"]
    for kind in ("ingress", "secret", "service", "deployment"):
        assert objs[kind].metadata.labels == labels, kind
    assert objs["secret"].metadata.name == "session-name-auth"
    assert deployment.spec.template.metadata.labels == labels
    assert deployment.spec.selector.match_labels == selector
    assert objs["service"].spec.selector == selector


@pytest.mark.parametrize("reserved_name", ["NOTEBOOK_ARGS", "REANA_WORKSPACE"])
def test_interactive_deployment_rejects_reserved_user_secret(
    monkeypatch, reserved_name
):
    """User secrets cannot replace controller-managed session configuration.

    A colliding secret must reject session start with a clear error, not
    silently drop the user's secret: a dropped secret produces no signal
    anywhere the user or an admin would see it, leaving it permanently and
    invisibly excluded from every future interactive session.
    """
    user_secrets = UserSecrets(
        user_id="owner_id",
        k8s_secret_name="k8s-secret",
        secrets=[
            Secret(name=reserved_name, type_="env", value="override"),
            Secret(name="own_env", type_="env", value="kept"),
        ],
    )
    monkeypatch.setattr(UserSecretsStore, "fetch", lambda _: user_secrets)
    builder = InteractiveDeploymentK8sBuilder(
        "name", "workflow_id", "owner_id", "workspace", "image", 8080, "/path"
    )
    builder.add_session_secret("notebook-session-secret")

    with pytest.raises(ReservedEnvironmentVariableError, match=reserved_name):
        builder.add_user_secrets()


def test_interactive_deployment_k8s_builder_skips_security_context_when_disabled(
    monkeypatch,
):
    """Do not force interactive-session UID/GID when disabled."""
    monkeypatch.setattr("reana_workflow_controller.k8s.K8S_USE_SECURITY_CONTEXT", False)

    builder = InteractiveDeploymentK8sBuilder(
        "name", "workflow_id", "owner_id", "workspace", "docker_image", "port", "path"
    )

    builder.add_run_with_runtime_user_permissions()

    assert (
        builder.get_deployment_objects()[
            "deployment"
        ].spec.template.spec.security_context
        is None
    )
    assert (
        builder.get_deployment_objects()["deployment"]
        .spec.template.spec.containers[0]
        .security_context
        is None
    )


def test_interactive_deployment_k8s_builder_omits_empty_supplemental_groups(
    monkeypatch,
):
    """Do not serialise supplementalGroups when the config is empty."""
    monkeypatch.setattr(
        "reana_workflow_controller.k8s.REANA_RUNTIME_SESSIONS_SUPPLEMENTAL_GROUPS",
        [],
    )

    builder = InteractiveDeploymentK8sBuilder(
        "name", "workflow_id", "owner_id", "workspace", "docker_image", "port", "path"
    )

    assert builder.get_deployment_objects()[
        "deployment"
    ].spec.template.spec.security_context.supplemental_groups in (None, [])


def test_get_compatible_kerberos_k8s_config_supports_old_commons_api(monkeypatch):
    """Retry Kerberos config calls without the new optional kwarg when needed."""
    calls = []

    def old_get_kerberos_k8s_config(user_secrets, kubernetes_uid):
        calls.append((user_secrets, kubernetes_uid))
        return "kerberos-config"

    monkeypatch.setattr(
        "reana_workflow_controller.k8s.get_kerberos_k8s_config",
        old_get_kerberos_k8s_config,
    )

    kerberos_config = get_compatible_kerberos_k8s_config("secrets", 1000)

    assert kerberos_config == "kerberos-config"
    assert calls == [("secrets", 1000)]


def test_get_compatible_kerberos_k8s_config_backfills_partial_security_context(
    monkeypatch,
):
    """Backfill missing PSA fields from released commons Kerberos specs."""

    def partially_hardened_get_kerberos_k8s_config(
        user_secrets, kubernetes_uid, use_security_context=True
    ):
        return SimpleNamespace(
            init_container={
                "securityContext": {
                    "runAsUser": int(kubernetes_uid),
                    "runAsNonRoot": True,
                }
            },
            renew_container={
                "securityContext": {
                    "runAsUser": int(kubernetes_uid),
                    "runAsNonRoot": True,
                }
            },
        )

    monkeypatch.setattr(
        "reana_workflow_controller.k8s.get_kerberos_k8s_config",
        partially_hardened_get_kerberos_k8s_config,
    )

    kerberos_config = get_compatible_kerberos_k8s_config("secrets", 1000)

    expected_security_context = {
        "runAsGroup": int(WORKFLOW_RUNTIME_USER_GID),
        "runAsUser": int(WORKFLOW_RUNTIME_USER_UID),
        "runAsNonRoot": True,
        "allowPrivilegeEscalation": False,
        "capabilities": {"drop": ["ALL"]},
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    assert (
        kerberos_config.init_container["securityContext"] == expected_security_context
    )
    assert (
        kerberos_config.renew_container["securityContext"] == expected_security_context
    )


def _build_jupyter_session(monkeypatch, read_only, size_limit="5Gi"):
    """Build a Jupyter interactive session pod spec with the given flag."""
    monkeypatch.setattr(
        "reana_workflow_controller.k8s."
        "REANA_KUBERNETES_JOBS_READ_ONLY_ROOT_FILESYSTEM",
        read_only,
    )
    monkeypatch.setattr(
        "reana_workflow_controller.k8s."
        "REANA_KUBERNETES_JOBS_SCRATCH_VOLUME_SIZE_LIMIT",
        size_limit,
    )
    objs = build_interactive_jupyter_deployment_k8s_objects(
        "session-name",
        "/workspace",
        "/access-path",
        "docker.io/jupyter/scipy-notebook",
        "notebook-session-secret",
        owner_id=str(uuid4()),
        workflow_id=str(uuid4()),
        expose_secrets=False,
    )
    return objs["deployment"].spec.template.spec


@pytest.mark.parametrize(
    "size_limit, expected_empty_dir",
    [("5Gi", {"sizeLimit": "5Gi"}), ("", {})],
)
def test_interactive_session_read_only_root_filesystem_enabled(
    monkeypatch, size_limit, expected_empty_dir
):
    """Jupyter session gets ephemeral scratch and a writable home."""
    pod_spec = _build_jupyter_session(
        monkeypatch, read_only=True, size_limit=size_limit
    )
    container = pod_spec.containers[0]
    env = {e.name: e.value for e in container.env}
    mounts = {vm["name"]: vm for vm in container.volume_mounts}
    volumes = {v["name"]: v for v in pod_spec.volumes}

    assert container.security_context.read_only_root_filesystem is True
    # the read-only flag must not replace the restricted security context
    assert container.security_context.run_as_non_root is True
    assert container.security_context.capabilities.drop == ["ALL"]
    # HOME points at a writable emptyDir, from which Jupyter/ipython/pip
    # derive their cache, runtime and config directories
    assert env["HOME"] == "/home/reana"
    assert mounts["reana-session-home"]["mountPath"] == "/home/reana"
    assert mounts["reana-session-tmp"]["mountPath"] == "/tmp"
    assert volumes["reana-session-home"]["emptyDir"] == expected_empty_dir
    assert volumes["reana-session-tmp"]["emptyDir"] == expected_empty_dir
    # the default startup command is preserved (no wrapper)
    assert container.args[0] == "start-notebook.sh"


def test_interactive_session_read_only_root_filesystem_disabled(monkeypatch):
    """Without the flag the session keeps its default home and no scratch."""
    pod_spec = _build_jupyter_session(monkeypatch, read_only=False)
    container = pod_spec.containers[0]
    env = {e.name: e.value for e in container.env}
    mount_names = {vm["name"] for vm in container.volume_mounts}

    assert container.security_context.read_only_root_filesystem is None
    assert "HOME" not in env
    assert "reana-session-tmp" not in mount_names
    assert "reana-session-home" not in mount_names
    assert container.args[0] == "start-notebook.sh"


def test_interactive_session_read_only_without_security_context(monkeypatch):
    """The read-only flag still applies when security contexts are disabled."""
    monkeypatch.setattr("reana_workflow_controller.k8s.K8S_USE_SECURITY_CONTEXT", False)
    pod_spec = _build_jupyter_session(monkeypatch, read_only=True)
    security_context = pod_spec.containers[0].security_context

    assert security_context.read_only_root_filesystem is True
    assert security_context.run_as_user is None


@pytest.mark.parametrize("read_only", [False, True])
def test_limit_credential_cache_volumes(monkeypatch, read_only):
    """Credential caches are size-limited only in read-only root pods."""
    monkeypatch.setattr(
        "reana_workflow_controller.k8s.REANA_KUBERNETES_JOBS_READ_ONLY_ROOT_FILESYSTEM",
        read_only,
    )
    volumes = [
        {"name": "krb5-cache", "emptyDir": {}},
        {"name": "krb5-conf", "configMap": {"name": "krb5-conf"}},
    ]

    limit_credential_cache_volumes(volumes)

    expected_empty_dir = {"sizeLimit": "10Mi"} if read_only else {}
    assert volumes[0]["emptyDir"] == expected_empty_dir
    # volumes that are not emptyDir volumes are not changed
    assert volumes[1] == {"name": "krb5-conf", "configMap": {"name": "krb5-conf"}}


WORKLOAD_ID = "9eef9a08-5629-420d-8e97-29d498d88e20"


def _objects(*names):
    """Return a Kubernetes object list with the given names."""
    return SimpleNamespace(
        items=[SimpleNamespace(metadata=SimpleNamespace(name=name)) for name in names]
    )


def test_delete_session_objects_deletes_every_kind_of_session_object():
    """Delete the session objects by name, counting absent ones as deleted."""
    corev1, appsv1, networking = Mock(), Mock(), Mock()
    networking.delete_namespaced_ingress.side_effect = ApiException(status=404)
    with patch.multiple(
        "reana_workflow_controller.k8s",
        current_k8s_corev1_api_client=corev1,
        current_k8s_appsv1_api_client=appsv1,
        current_k8s_networking_api_client=networking,
    ):
        delete_session_objects(WORKLOAD_ID)
    name = f"reana-run-session-{WORKLOAD_ID}"
    for delete_object, object_name in (
        (networking.delete_namespaced_ingress, name),
        (corev1.delete_namespaced_service, name),
        (appsv1.delete_namespaced_deployment, name),
        (corev1.delete_namespaced_secret, f"{name}-auth"),
    ):
        delete_object.assert_called_once()
        assert delete_object.call_args.kwargs["name"] == object_name
    # The controller may delete these kinds of objects, but not list them.
    for api_client in (corev1, appsv1, networking):
        assert not [call for call in api_client.method_calls if "list" in call[0]]


def test_delete_session_objects_reports_other_errors():
    """Report an error other than an absent object."""
    networking = Mock()
    networking.delete_namespaced_ingress.side_effect = ApiException(status=403)
    with patch.multiple(
        "reana_workflow_controller.k8s",
        current_k8s_corev1_api_client=Mock(),
        current_k8s_appsv1_api_client=Mock(),
        current_k8s_networking_api_client=networking,
    ), pytest.raises(ApiException):
        delete_session_objects(WORKLOAD_ID)


def test_delete_job_objects_deletes_the_jobs_of_the_workflow():
    """Delete every job of the workflow, retained or suspended ones included."""
    batchv1 = Mock()
    batchv1.list_namespaced_job.return_value = _objects("reana-run-job-1")
    with patch("reana_workflow_controller.k8s.current_k8s_batchv1_api_client", batchv1):
        delete_job_objects(WORKLOAD_ID)
    assert batchv1.list_namespaced_job.call_args.kwargs["label_selector"] == (
        f"reana.io/workflow-uuid in ({WORKLOAD_ID}),"
        "app.kubernetes.io/instance=reana,reana.io/runtime=job"
    )
    deletion = batchv1.delete_namespaced_job.call_args.kwargs
    assert deletion["name"] == "reana-run-job-1"
    assert deletion["propagation_policy"] == "Background"


def test_get_workflows_with_running_pods_ignores_ended_pods():
    """Return the workflows with pods in another phase than an ended one."""
    other_id = str(uuid4())

    def pod(workflow_id, phase):
        return SimpleNamespace(
            metadata=SimpleNamespace(labels={"reana.io/workflow-uuid": workflow_id}),
            status=SimpleNamespace(phase=phase),
        )

    corev1 = Mock()
    corev1.list_namespaced_pod.return_value = SimpleNamespace(
        items=[
            pod(WORKLOAD_ID, "Succeeded"),
            pod(WORKLOAD_ID, "Failed"),
            pod(other_id, "Pending"),
        ]
    )
    with patch("reana_workflow_controller.k8s.current_k8s_corev1_api_client", corev1):
        assert get_workflows_with_running_pods([WORKLOAD_ID, other_id]) == {other_id}
        assert get_workflows_with_running_pods([]) == set()
    assert corev1.list_namespaced_pod.call_count == 1
    assert corev1.list_namespaced_pod.call_args.kwargs["label_selector"] == (
        f"reana.io/workflow-uuid in ({','.join(sorted([WORKLOAD_ID, other_id]))}),"
        "app.kubernetes.io/instance=reana"
    )


def test_get_workflows_with_running_pods_checks_many_workflows_in_batches():
    """List the pods of many workflows in several requests."""
    workflow_ids = sorted(str(uuid4()) for _ in range(120))
    corev1 = Mock()
    corev1.list_namespaced_pod.return_value = SimpleNamespace(items=[])
    with patch("reana_workflow_controller.k8s.current_k8s_corev1_api_client", corev1):
        assert get_workflows_with_running_pods(workflow_ids) == set()
    selected = [
        call.kwargs["label_selector"].split("(")[1].split(")")[0].split(",")
        for call in corev1.list_namespaced_pod.call_args_list
    ]
    assert [len(ids) for ids in selected] == [50, 50, 20]
    assert sum(selected, []) == workflow_ids
