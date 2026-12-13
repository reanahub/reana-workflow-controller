# This file is part of REANA.
# Copyright (C) 2024, 2025, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

import pytest
from uuid import uuid4

from flask import current_app
from mock import patch, MagicMock

from reana_commons.config import (
    REANA_WORKFLOW_UMASK,
    WORKFLOW_RUNTIME_USER_GID,
    WORKFLOW_RUNTIME_USER_UID,
)

from reana_workflow_controller.config import REANA_RUNTIME_FS_GROUP_CHANGE_POLICY
from reana_workflow_controller.dask import create_dask_dashboard_ingress, requires_dask


@pytest.mark.parametrize(
    "workflow_fixture, expected_result",
    [
        ("sample_serial_workflow_in_db", False),
        ("sample_serial_workflow_in_db_with_dask", True),
    ],
)
def test_requires_dask(workflow_fixture, expected_result, request):
    """Test requires_dask with 2 workflows one of which uses Dask and other not."""
    workflow = request.getfixturevalue(workflow_fixture)
    result = requires_dask(workflow)
    assert (
        result == expected_result
    ), f"Expected requires_dask to return {expected_result} for {workflow_fixture}"


def test_create_dask_cluster(mock_k8s_client, dask_resource_manager):
    """Test creation of dask cluster."""
    # Arrange
    dask_resource_manager.cluster_body = {"mock": "cluster_body"}

    # Act
    dask_resource_manager._create_dask_cluster()

    # Assert
    mock_k8s_client.create_namespaced_custom_object.assert_called_once_with(
        group="kubernetes.dask.org",
        version="v1",
        plural="daskclusters",
        namespace="default",
        body={"mock": "cluster_body"},
    )


def test_create_dask_autoscaler(
    mock_k8s_client, dask_resource_manager, mock_user_secrets
):
    """Test creation of dask autoscaler."""
    # Arrange
    dask_resource_manager.autoscaler_body = {"mock": "autoscaler_body"}

    # Act
    dask_resource_manager._create_dask_autoscaler()

    # Assert
    mock_k8s_client.create_namespaced_custom_object.assert_called_once_with(
        group="kubernetes.dask.org",
        version="v1",
        plural="daskautoscalers",
        namespace="default",
        body={"mock": "autoscaler_body"},
    )


def test_add_image_pull_secrets(dask_resource_manager):
    """Test _add_image_pull_secrets function."""
    # Arrange
    with patch.object(current_app, "config", {"IMAGE_PULL_SECRETS": ["my-secret"]}):
        dask_resource_manager.cluster_body = {
            "spec": {
                "worker": {"spec": {"containers": [{}]}},
                "scheduler": {"spec": {"containers": [{}]}},
            }
        }

        # Act
        dask_resource_manager._add_image_pull_secrets()

        # Assert
        expected_image_pull_secrets = [{"name": "my-secret"}]
        assert (
            dask_resource_manager.cluster_body["spec"]["worker"]["spec"][
                "imagePullSecrets"
            ]
            == expected_image_pull_secrets
        )
        assert (
            dask_resource_manager.cluster_body["spec"]["scheduler"]["spec"][
                "imagePullSecrets"
            ]
            == expected_image_pull_secrets
        )


def test_add_hostpath_volumes_with_mounts(
    mock_k8s_client, dask_resource_manager, mock_user_secrets
):
    """Test _add_hostpath_volumes function."""
    REANA_JOB_HOSTPATH_MOUNTS = [
        {
            "name": "volume1",
            "hostPath": "/host/path/volume1",
            "mountPath": "/container/path/volume1",
        },
        {
            "name": "volume2",
            "hostPath": "/host/path/volume2",
        },
    ]
    # Arrange
    with patch(
        "reana_workflow_controller.dask.REANA_JOB_HOSTPATH_MOUNTS",
        REANA_JOB_HOSTPATH_MOUNTS,
    ):
        dask_resource_manager.cluster_body = {
            "spec": {
                "worker": {
                    "spec": {"containers": [{"volumeMounts": []}], "volumes": []}
                },
            }
        }

        # Act
        dask_resource_manager._add_hostpath_volumes()

        # Assert
        expected_volume_mounts = [
            {
                "name": "volume1",
                "mountPath": "/container/path/volume1",
                "readOnly": False,
            },
            {
                "name": "volume2",
                "mountPath": "/host/path/volume2",
                "readOnly": False,
            },
        ]
        expected_volumes = [
            {"name": "volume1", "hostPath": {"path": "/host/path/volume1"}},
            {"name": "volume2", "hostPath": {"path": "/host/path/volume2"}},
        ]
        assert (
            dask_resource_manager.cluster_body["spec"]["worker"]["spec"]["containers"][
                0
            ]["volumeMounts"]
            == expected_volume_mounts
        )
        assert (
            dask_resource_manager.cluster_body["spec"]["worker"]["spec"]["volumes"]
            == expected_volumes
        )


def test_create_dask_resources_cleanup_error_is_swallowed(dask_resource_manager):
    """Test that cleanup errors after creation failure do not propagate."""
    with patch.object(
        dask_resource_manager,
        "_prepare_cluster",
    ), patch.object(
        dask_resource_manager,
        "_create_dask_cluster",
        side_effect=Exception("CRD not found"),
    ), patch(
        "reana_workflow_controller.dask.delete_dask_cluster",
        side_effect=RuntimeError("cleanup failed"),
    ):
        # Should not raise despite both creation and cleanup failing
        dask_resource_manager.create_dask_resources()


def test_create_dask_resources(dask_resource_manager):
    """Test create_dask_resources method."""
    # Patch internal methods that should be called
    with patch.object(
        dask_resource_manager, "_prepare_cluster"
    ) as mock_prepare_cluster, patch.object(
        dask_resource_manager, "_create_dask_cluster"
    ) as mock_create_cluster, patch.object(
        dask_resource_manager, "_create_dask_autoscaler"
    ) as mock_create_autoscaler, patch(
        "reana_workflow_controller.dask.create_dask_dashboard_ingress"
    ) as mock_create_dashboard_ingress:

        # Act
        dask_resource_manager.create_dask_resources()

        # Assert
        mock_prepare_cluster.assert_called_once()
        mock_create_cluster.assert_called_once()
        mock_create_autoscaler.assert_called_once()
        mock_create_dashboard_ingress.assert_called_once_with(
            dask_resource_manager.workflow_id, dask_resource_manager.user_id
        )


def test_add_workspace_volume(dask_resource_manager):
    """Test _add_workspace_volume method."""
    # Mock the get_workspace_volume function
    with patch(
        "reana_workflow_controller.dask.get_workspace_volume"
    ) as mock_get_workspace_volume, patch.object(
        dask_resource_manager, "_add_volumes"
    ) as mock_add_volumes:

        mock_volume_mount = {"name": "workspace-volume-mount"}
        mock_volume = {"name": "workspace-volume"}
        mock_get_workspace_volume.return_value = (mock_volume_mount, mock_volume)

        # Act
        dask_resource_manager._add_workspace_volume()

        # Assert
        mock_get_workspace_volume.assert_called_once_with(
            dask_resource_manager.workflow_workspace
        )
        mock_add_volumes.assert_called_once_with([(mock_volume_mount, mock_volume)])


def test_add_eos_volume_when_eos_is_available(dask_resource_manager):
    """Test _add_eos_volume method when EOS is available."""
    # Mock the configuration and the method _add_volumes
    with patch("reana_workflow_controller.dask.K8S_CERN_EOS_AVAILABLE", True), patch(
        "reana_workflow_controller.dask.K8S_CERN_EOS_MOUNT_CONFIGURATION",
        {
            "volumeMounts": {"name": "eos-volume-mount"},
            "volume": {"name": "eos-volume"},
        },
    ), patch.object(dask_resource_manager, "_add_volumes") as mock_add_volumes:

        # Act
        dask_resource_manager._add_eos_volume()

        # Assert
        mock_add_volumes.assert_called_once_with(
            [({"name": "eos-volume-mount"}, {"name": "eos-volume"})]
        )


def test_add_eos_volume_when_eos_is_not_available(dask_resource_manager):
    """Test _add_eos_volume method when EOS is not available."""
    with patch(
        "reana_workflow_controller.dask.K8S_CERN_EOS_AVAILABLE", False
    ), patch.object(dask_resource_manager, "_add_volumes") as mock_add_volumes:

        # Act
        dask_resource_manager._add_eos_volume()

        # Assert
        mock_add_volumes.assert_not_called()


def test_add_shared_volume_not_already_added(dask_resource_manager):
    """Test _add_shared_volume when shared volume is not already in the list."""
    with patch(
        "reana_workflow_controller.dask.get_reana_shared_volume"
    ) as mock_get_shared_volume:

        mock_shared_volume = {"name": "shared-volume"}
        mock_get_shared_volume.return_value = mock_shared_volume

        dask_resource_manager.cluster_body = {
            "spec": {"worker": {"spec": {"volumes": []}}}
        }

        # Act
        dask_resource_manager._add_shared_volume()

        # Assert
        assert (
            mock_shared_volume
            in dask_resource_manager.cluster_body["spec"]["worker"]["spec"]["volumes"]
        )
        mock_get_shared_volume.assert_called_once()


def test_add_shared_volume_already_added(dask_resource_manager):
    """Test _add_shared_volume when shared volume is already in the list."""
    with patch(
        "reana_workflow_controller.dask.get_reana_shared_volume"
    ) as mock_get_shared_volume:

        mock_shared_volume = {"name": "shared-volume"}
        mock_get_shared_volume.return_value = mock_shared_volume

        dask_resource_manager.cluster_body = {
            "spec": {
                "worker": {
                    "spec": {
                        "volumes": [
                            mock_shared_volume
                        ]  # Already contains the shared volume
                    }
                }
            }
        }

        # Act
        dask_resource_manager._add_shared_volume()

        # Assert
        assert (
            len(dask_resource_manager.cluster_body["spec"]["worker"]["spec"]["volumes"])
            == 1
        )
        assert (
            dask_resource_manager.cluster_body["spec"]["worker"]["spec"]["volumes"][0]
            == mock_shared_volume
        )
        mock_get_shared_volume.assert_called_once()


def test_add_krb5_containers(dask_resource_manager):
    """Test _add_krb5_containers method."""
    with patch(
        "reana_workflow_controller.dask.get_compatible_kerberos_k8s_config"
    ) as mock_get_krb5_config, patch(
        "reana_workflow_controller.dask.KRB5_STATUS_FILE_LOCATION", "/tmp/krb5_status"
    ):

        KRB5_STATUS_FILE_LOCATION = "/tmp/krb5_status"

        mock_krb5_config = MagicMock()
        mock_krb5_config.volumes = [{"name": "krb5-volume"}]
        mock_krb5_config.volume_mounts = [{"mountPath": "/krb5"}]
        mock_krb5_config.env = [{"name": "KRB5CCNAME", "value": "/tmp/krb5cc"}]
        mock_krb5_config.init_container = {"name": "krb5-init-container"}
        mock_krb5_config.renew_container = {"name": "krb5-renew-container"}
        mock_get_krb5_config.return_value = mock_krb5_config

        dask_resource_manager.cluster_body = {
            "spec": {
                "worker": {
                    "spec": {
                        "volumes": [],
                        "containers": [
                            {"volumeMounts": [], "env": [], "args": ["some-command"]}
                        ],
                        "initContainers": [],
                    }
                }
            }
        }

        # Act
        dask_resource_manager._add_krb5_containers()

        # Assert
        assert {"name": "krb5-volume"} in dask_resource_manager.cluster_body["spec"][
            "worker"
        ]["spec"]["volumes"]

        assert {"mountPath": "/krb5"} in dask_resource_manager.cluster_body["spec"][
            "worker"
        ]["spec"]["containers"][0]["volumeMounts"]

        assert {
            "name": "KRB5CCNAME",
            "value": "/tmp/krb5cc",
        } in dask_resource_manager.cluster_body["spec"]["worker"]["spec"]["containers"][
            0
        ][
            "env"
        ]

        assert {"name": "krb5-init-container"} in dask_resource_manager.cluster_body[
            "spec"
        ]["worker"]["spec"]["initContainers"]

        assert {"name": "krb5-renew-container"} in dask_resource_manager.cluster_body[
            "spec"
        ]["worker"]["spec"]["containers"]

        expected_args = [f"trap 'touch {KRB5_STATUS_FILE_LOCATION}' EXIT; some-command"]
        assert (
            dask_resource_manager.cluster_body["spec"]["worker"]["spec"]["containers"][
                0
            ]["args"]
            == expected_args
        )


def test_prepare_cluster(dask_resource_manager):
    """Test _prepare_cluster method."""
    # Mock the private methods that should be called
    with patch.object(
        dask_resource_manager, "_add_image_pull_secrets"
    ) as mock_add_image_pull_secrets, patch.object(
        dask_resource_manager, "_add_hostpath_volumes"
    ) as mock_add_hostpath_volumes, patch.object(
        dask_resource_manager, "_add_workspace_volume"
    ) as mock_add_workspace_volume, patch.object(
        dask_resource_manager, "_add_shared_volume"
    ) as mock_add_shared_volume, patch.object(
        dask_resource_manager, "_add_eos_volume"
    ) as mock_add_eos_volume, patch.object(
        dask_resource_manager.secrets_store, "get_file_secrets_volume_as_k8s_specs"
    ) as mock_get_file_secrets_volume:

        mock_get_file_secrets_volume.return_value = {"name": "secrets-volume"}

        dask_resource_manager.cluster_body = {
            "spec": {
                "worker": {
                    "spec": {
                        "containers": [
                            {"args": ["worker-command"], "env": [], "volumeMounts": []}
                        ],
                        "volumes": [],
                    }
                },
                "scheduler": {
                    "spec": {"containers": [{}]},
                    "service": {"selector": {}},
                },
            }
        }
        dask_resource_manager.autoscaler_body = {"spec": {}}

        # Act
        dask_resource_manager._prepare_cluster()

        # Assert
        mock_add_image_pull_secrets.assert_called_once()
        mock_add_hostpath_volumes.assert_called_once()
        mock_add_workspace_volume.assert_called_once()
        mock_add_shared_volume.assert_called_once()
        mock_add_eos_volume.assert_called_once()

        assert (
            dask_resource_manager.cluster_body["metadata"]["name"]
            == dask_resource_manager.cluster_name
        )

        assert {
            "name": "DASK_SCHEDULER_URI",
            "value": dask_resource_manager.dask_scheduler_uri,
        } in dask_resource_manager.cluster_body["spec"]["worker"]["spec"]["containers"][
            0
        ][
            "env"
        ]

        expected_command = f"cd {dask_resource_manager.workflow_workspace} && umask {REANA_WORKFLOW_UMASK:04o} && exec dask-worker --name $(DASK_WORKER_NAME) --dashboard --dashboard-address 8788 --nthreads 8 --memory-limit 256Mi"
        assert (
            dask_resource_manager.cluster_body["spec"]["worker"]["spec"]["containers"][
                0
            ]["args"][0]
            == expected_command
        )

        assert (
            dask_resource_manager.cluster_body["spec"]["worker"]["spec"]["containers"][
                0
            ]["image"]
            == dask_resource_manager.cluster_image
        )
        assert (
            dask_resource_manager.cluster_body["spec"]["scheduler"]["spec"][
                "containers"
            ][0]["image"]
            == dask_resource_manager.cluster_image
        )
        assert dask_resource_manager.cluster_body["spec"]["scheduler"]["spec"][
            "securityContext"
        ] == {
            "fsGroup": int(WORKFLOW_RUNTIME_USER_GID),
            "fsGroupChangePolicy": REANA_RUNTIME_FS_GROUP_CHANGE_POLICY,
            "runAsGroup": int(WORKFLOW_RUNTIME_USER_GID),
            "runAsUser": int(WORKFLOW_RUNTIME_USER_UID),
            "runAsNonRoot": True,
        }
        assert dask_resource_manager.cluster_body["spec"]["worker"]["spec"][
            "securityContext"
        ] == {
            "fsGroup": int(WORKFLOW_RUNTIME_USER_GID),
            "fsGroupChangePolicy": REANA_RUNTIME_FS_GROUP_CHANGE_POLICY,
            "runAsGroup": int(WORKFLOW_RUNTIME_USER_GID),
            "runAsUser": int(WORKFLOW_RUNTIME_USER_UID),
            "runAsNonRoot": True,
        }
        assert dask_resource_manager.cluster_body["spec"]["scheduler"]["spec"][
            "containers"
        ][0]["securityContext"] == {
            "runAsNonRoot": True,
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
            "seccompProfile": {"type": "RuntimeDefault"},
        }
        assert dask_resource_manager.cluster_body["spec"]["worker"]["spec"][
            "containers"
        ][0]["securityContext"] == {
            "runAsNonRoot": True,
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
            "seccompProfile": {"type": "RuntimeDefault"},
        }

        assert (
            dask_resource_manager.secrets_volume_mount
            in dask_resource_manager.cluster_body["spec"]["worker"]["spec"][
                "containers"
            ][0]["volumeMounts"]
        )
        assert {"name": "secrets-volume"} in dask_resource_manager.cluster_body["spec"][
            "worker"
        ]["spec"]["volumes"]

        assert (
            dask_resource_manager.cluster_body["spec"]["scheduler"]["service"][
                "selector"
            ]["dask.org/cluster-name"]
            == dask_resource_manager.cluster_name
        )


def test_prepare_cluster_skips_security_context_when_disabled(dask_resource_manager):
    """Test _prepare_cluster omits explicit security contexts when disabled."""
    with patch.object(dask_resource_manager, "_add_image_pull_secrets"), patch.object(
        dask_resource_manager, "_add_hostpath_volumes"
    ), patch.object(dask_resource_manager, "_add_workspace_volume"), patch.object(
        dask_resource_manager, "_add_shared_volume"
    ), patch.object(
        dask_resource_manager, "_add_eos_volume"
    ), patch.object(
        dask_resource_manager.secrets_store, "get_file_secrets_volume_as_k8s_specs"
    ) as mock_get_file_secrets_volume, patch(
        "reana_workflow_controller.dask.K8S_USE_SECURITY_CONTEXT", False
    ):
        mock_get_file_secrets_volume.return_value = {"name": "secrets-volume"}
        dask_resource_manager.cluster_body = {
            "spec": {
                "worker": {
                    "spec": {
                        "containers": [
                            {"args": ["worker-command"], "env": [], "volumeMounts": []}
                        ],
                        "volumes": [],
                    }
                },
                "scheduler": {
                    "spec": {"containers": [{}]},
                    "service": {"selector": {}},
                },
            }
        }
        dask_resource_manager.autoscaler_body = {"spec": {}}

        dask_resource_manager._prepare_cluster()

        assert (
            "securityContext"
            not in dask_resource_manager.cluster_body["spec"]["scheduler"]["spec"]
        )
        assert (
            "securityContext"
            not in dask_resource_manager.cluster_body["spec"]["worker"]["spec"]
        )
        assert (
            "securityContext"
            not in dask_resource_manager.cluster_body["spec"]["scheduler"]["spec"][
                "containers"
            ][0]
        )
        assert (
            "securityContext"
            not in dask_resource_manager.cluster_body["spec"]["worker"]["spec"][
                "containers"
            ][0]
        )


def test_create_dask_dashboard_ingress_appends_to_existing_middlewares(
    mock_k8s_client,
):
    """The dashboard's own middleware must not clobber a pre-existing one.

    REANA_INGRESS_ANNOTATIONS can already carry a router.middlewares value
    (e.g. the chart's auth-rework Referrer-Policy middleware, or an
    administrator-configured one) -- the dashboard ingress must append its
    own middleware reference to that value, not replace it via a dict
    literal.
    """
    with patch(
        "reana_workflow_controller.dask.REANA_INGRESS_ANNOTATIONS",
        {
            "traefik.ingress.kubernetes.io/router.middlewares": "default-existing@kubernetescrd"
        },
    ), patch(
        "reana_workflow_controller.dask.current_k8s_networking_api_client"
    ) as mock_networking_client:
        create_dask_dashboard_ingress(workflow_id="wf-123", user_id="user-123")

    created_ingress = mock_networking_client.create_namespaced_ingress.call_args.kwargs[
        "body"
    ]
    middlewares = created_ingress.metadata.annotations[
        "traefik.ingress.kubernetes.io/router.middlewares"
    ]
    assert middlewares.startswith("default-existing@kubernetescrd,")
    assert middlewares.count(",") == 1


def test_create_dask_dashboard_ingress_sets_middleware_when_none_configured(
    mock_k8s_client,
):
    """No pre-existing router.middlewares value: the dashboard's own is used alone."""
    with patch("reana_workflow_controller.dask.REANA_INGRESS_ANNOTATIONS", {}), patch(
        "reana_workflow_controller.dask.current_k8s_networking_api_client"
    ) as mock_networking_client:
        create_dask_dashboard_ingress(workflow_id="wf-456", user_id="user-456")

    created_ingress = mock_networking_client.create_namespaced_ingress.call_args.kwargs[
        "body"
    ]
    middlewares = created_ingress.metadata.annotations[
        "traefik.ingress.kubernetes.io/router.middlewares"
    ]
    assert "," not in middlewares
    assert middlewares.endswith("@kubernetescrd")


def test_add_hostpath_volumes_read_only_root_filesystem(dask_resource_manager):
    """Test that hostPath mounts default to read-only when the flag is on."""
    hostpath_mounts = [
        {"name": "data", "hostPath": "/host/data"},
        {"name": "scratch", "hostPath": "/host/scratch", "readOnly": False},
    ]
    with patch(
        "reana_workflow_controller.dask.REANA_JOB_HOSTPATH_MOUNTS", hostpath_mounts
    ), patch(
        "reana_workflow_controller.dask."
        "REANA_KUBERNETES_JOBS_READ_ONLY_ROOT_FILESYSTEM",
        True,
    ):
        dask_resource_manager.cluster_body = {
            "spec": {
                "worker": {
                    "spec": {"containers": [{"volumeMounts": []}], "volumes": []}
                },
            }
        }
        dask_resource_manager._add_hostpath_volumes()

    volume_mounts = {
        volume_mount["name"]: volume_mount
        for volume_mount in dask_resource_manager.cluster_body["spec"]["worker"][
            "spec"
        ]["containers"][0]["volumeMounts"]
    }
    # the default follows the flag, an explicit per-mount setting wins
    assert volume_mounts["data"]["readOnly"] is True
    assert volume_mounts["scratch"]["readOnly"] is False


def _minimal_cluster_body():
    """Return a cluster body shaped like the loaded Dask template."""
    return {
        "spec": {
            "worker": {
                "spec": {
                    "containers": [
                        {"args": ["exec dask-worker"], "env": [], "volumeMounts": []}
                    ],
                    "volumes": [],
                }
            },
            "scheduler": {
                "spec": {"containers": [{"args": ["dask-scheduler"]}]},
                "service": {"selector": {}},
            },
        }
    }


@pytest.mark.parametrize(
    "size_limit, expected_empty_dir",
    [("5Gi", {"sizeLimit": "5Gi"}), ("", {})],
)
def test_add_read_only_root_filesystem(
    dask_resource_manager, size_limit, expected_empty_dir
):
    """Test that the read-only flag hardens both Dask worker and scheduler."""
    dask_resource_manager.cluster_body = _minimal_cluster_body()
    with patch(
        "reana_workflow_controller.k8s."
        "REANA_KUBERNETES_JOBS_SCRATCH_VOLUME_SIZE_LIMIT",
        size_limit,
    ):
        dask_resource_manager._add_read_only_root_filesystem()

    for component in ("worker", "scheduler"):
        component_spec = dask_resource_manager.cluster_body["spec"][component]["spec"]
        container = component_spec["containers"][0]
        mounts = {vm["name"]: vm for vm in container["volumeMounts"]}
        volumes = {v["name"]: v for v in component_spec["volumes"]}

        # both containers get a read-only root filesystem
        assert container["securityContext"]["readOnlyRootFilesystem"] is True

        # ephemeral scratch is provided as size-limited emptyDir mounts at
        # the standard scratch and cache locations
        assert mounts[f"dask-{component}-tmp"]["mountPath"] == "/tmp"
        assert mounts[f"dask-{component}-cache"]["mountPath"] == "/.cache"
        assert volumes[f"dask-{component}-tmp"]["emptyDir"] == expected_empty_dir
        assert volumes[f"dask-{component}-cache"]["emptyDir"] == expected_empty_dir

    # the worker command is left untouched
    worker = dask_resource_manager.cluster_body["spec"]["worker"]["spec"]["containers"][
        0
    ]
    assert worker["args"] == ["exec dask-worker"]


@pytest.mark.parametrize(
    "read_only_setting, expected_read_only",
    [({}, True), ({"readOnly": False}, False)],
)
def test_add_read_only_root_filesystem_hostpath_replaces_worker_scratch(
    dask_resource_manager, read_only_setting, expected_read_only
):
    """Test that a host-path mount at /tmp replaces the worker /tmp scratch.

    The replacing mount is read-only unless it sets ``readOnly`` to false.
    """
    hostpath_mounts = [
        {
            "name": "site-tmp",
            "hostPath": "/mnt/job-tmp",
            "mountPath": "/tmp",
            **read_only_setting,
        },
    ]
    dask_resource_manager.cluster_body = _minimal_cluster_body()
    with patch(
        "reana_workflow_controller.dask.REANA_JOB_HOSTPATH_MOUNTS", hostpath_mounts
    ), patch(
        "reana_workflow_controller.dask."
        "REANA_KUBERNETES_JOBS_READ_ONLY_ROOT_FILESYSTEM",
        True,
    ):
        dask_resource_manager._add_read_only_root_filesystem()
        dask_resource_manager._add_hostpath_volumes()

    worker_spec = dask_resource_manager.cluster_body["spec"]["worker"]["spec"]
    worker_mounts = worker_spec["containers"][0]["volumeMounts"]
    worker_volumes = {v["name"] for v in worker_spec["volumes"]}
    scheduler_spec = dask_resource_manager.cluster_body["spec"]["scheduler"]["spec"]
    scheduler_volumes = {v["name"] for v in scheduler_spec["volumes"]}

    # Kubernetes refuses a pod with two mounts at the same path
    tmp_mounts = [vm for vm in worker_mounts if vm["mountPath"] == "/tmp"]
    assert [vm["name"] for vm in tmp_mounts] == ["site-tmp"]
    assert tmp_mounts[0]["readOnly"] is expected_read_only
    assert "dask-worker-tmp" not in worker_volumes
    assert "dask-worker-cache" in worker_volumes
    # host-path mounts are not added to the scheduler, so it keeps its scratch
    assert "dask-scheduler-tmp" in scheduler_volumes


@pytest.mark.parametrize("use_security_context", [True, False])
def test_prepare_cluster_applies_read_only_root_filesystem(
    dask_resource_manager, use_security_context
):
    """Test that _prepare_cluster keeps the read-only flag next to PSA fields."""
    with patch(
        "reana_workflow_controller.dask."
        "REANA_KUBERNETES_JOBS_READ_ONLY_ROOT_FILESYSTEM",
        True,
    ), patch(
        "reana_workflow_controller.dask.K8S_USE_SECURITY_CONTEXT",
        use_security_context,
    ), patch.object(
        dask_resource_manager, "_add_image_pull_secrets"
    ), patch.object(
        dask_resource_manager, "_add_hostpath_volumes"
    ), patch.object(
        dask_resource_manager, "_add_workspace_volume"
    ), patch.object(
        dask_resource_manager, "_add_shared_volume"
    ), patch.object(
        dask_resource_manager, "_add_eos_volume"
    ), patch.object(
        dask_resource_manager.secrets_store,
        "get_file_secrets_volume_as_k8s_specs",
        return_value={"name": "secrets-volume"},
    ):
        dask_resource_manager.cluster_body = _minimal_cluster_body()
        dask_resource_manager.autoscaler_body = {"spec": {}}

        dask_resource_manager._prepare_cluster()

    for component in ("worker", "scheduler"):
        security_context = dask_resource_manager.cluster_body["spec"][component][
            "spec"
        ]["containers"][0]["securityContext"]
        assert security_context["readOnlyRootFilesystem"] is True
        # the read-only flag must not replace the restricted security context
        if use_security_context:
            assert security_context["allowPrivilegeEscalation"] is False
            assert security_context["capabilities"] == {"drop": ["ALL"]}
        else:
            assert security_context == {"readOnlyRootFilesystem": True}


def test_prepare_cluster_disables_api_token_and_service_links(dask_resource_manager):
    """Start Dask pods without the API token and service environment variables."""
    with patch.object(dask_resource_manager, "_add_image_pull_secrets"), patch.object(
        dask_resource_manager, "_add_hostpath_volumes"
    ), patch.object(dask_resource_manager, "_add_workspace_volume"), patch.object(
        dask_resource_manager, "_add_shared_volume"
    ), patch.object(
        dask_resource_manager, "_add_eos_volume"
    ), patch.object(
        dask_resource_manager.secrets_store,
        "get_file_secrets_volume_as_k8s_specs",
        return_value={"name": "secrets-volume"},
    ):
        dask_resource_manager._prepare_cluster()

    for component in ("worker", "scheduler"):
        pod_spec = dask_resource_manager.cluster_body["spec"][component]["spec"]
        assert pod_spec["automountServiceAccountToken"] is False
        assert pod_spec["enableServiceLinks"] is False
