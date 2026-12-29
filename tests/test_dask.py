# This file is part of REANA.
# Copyright (C) 2024, 2025, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

import pytest
from uuid import uuid4

from flask import current_app
from kubernetes import client
from kubernetes.client import ApiClient
from kubernetes.client.rest import ApiException
from mock import patch, MagicMock

from reana_commons.config import (
    REANA_WORKFLOW_UMASK,
    WORKFLOW_RUNTIME_USER_GID,
    WORKFLOW_RUNTIME_USER_UID,
)

from reana_db.models import Service, ServiceStatus, ServiceType

from reana_workflow_controller.config import REANA_RUNTIME_FS_GROUP_CHANGE_POLICY
from reana_workflow_controller.dask import (
    build_dask_network_policy,
    create_dask_dashboard_ingress,
    delete_dask_cluster,
    get_dask_network_policy_name,
    requires_dask,
)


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
        dask_resource_manager, "_create_network_policy"
    ), patch.object(dask_resource_manager, "_create_dask_cluster"), patch.object(
        dask_resource_manager, "_attach_network_policy"
    ), patch.object(
        dask_resource_manager,
        "_create_dask_autoscaler",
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
        dask_resource_manager, "_create_network_policy"
    ), patch.object(
        dask_resource_manager, "_attach_network_policy"
    ), patch.object(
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
        assert dask_resource_manager.cluster_body["metadata"]["labels"] == {
            "reana.io/workflow-uuid": "9eef9a08-5629-420d-8e97-29d498d88e20",
            "reana.io/user-uuid": "user-123",
            "reana.io/runtime": "dask",
            "app.kubernetes.io/instance": "reana",
        }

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


def test_create_dask_dashboard_ingress_labels_and_names_objects(
    mock_k8s_client,
):
    """Name the dashboard objects after the cluster and label them as Dask."""
    workflow_id = "9eef9a08-5629-420d-8e97-29d498d88e20"
    with patch("reana_workflow_controller.dask.REANA_INGRESS_ANNOTATIONS", {}), patch(
        "reana_workflow_controller.dask.REANA_RUNTIME_KUBERNETES_NAMESPACE",
        "reana-runtime",
    ), patch(
        "reana_workflow_controller.dask.current_k8s_networking_api_client"
    ) as mock_networking_client:
        create_dask_dashboard_ingress(workflow_id=workflow_id, user_id="user-123")

    labels = {
        "reana.io/workflow-uuid": workflow_id,
        "reana.io/user-uuid": "user-123",
        "reana.io/runtime": "dask",
        "app.kubernetes.io/instance": "reana",
    }
    middleware = mock_k8s_client.create_namespaced_custom_object.call_args.kwargs[
        "body"
    ]
    ingress = mock_networking_client.create_namespaced_ingress.call_args.kwargs["body"]
    assert middleware["metadata"]["name"] == (
        "reana-run-dask-9eef9a08-dashboard-replacepath"
    )
    assert middleware["metadata"]["labels"] == labels
    assert ingress.metadata.name == "reana-run-dask-9eef9a08-dashboard"
    assert ingress.metadata.labels == labels
    assert ingress.metadata.annotations[
        "traefik.ingress.kubernetes.io/router.middlewares"
    ] == ("reana-runtime-reana-run-dask-9eef9a08-dashboard-replacepath@kubernetescrd")
    backend = ingress.spec.rules[0].http.paths[0].backend.service
    assert backend.name == "reana-run-dask-9eef9a08-scheduler"


def test_prepare_autoscaler_labels_autoscaler(dask_resource_manager):
    """Name the autoscaler after the cluster and label it as Dask."""
    dask_resource_manager.autoscaler_body = {"spec": {}}
    dask_resource_manager._prepare_autoscaler()

    metadata = dask_resource_manager.autoscaler_body["metadata"]
    assert metadata["name"] == "reana-run-dask-9eef9a08-autoscaler"
    assert metadata["labels"] == {
        "reana.io/workflow-uuid": "9eef9a08-5629-420d-8e97-29d498d88e20",
        "reana.io/user-uuid": "user-123",
        "reana.io/runtime": "dask",
        "app.kubernetes.io/instance": "reana",
    }


def test_get_dask_network_policy_name_follows_component_prefix(monkeypatch):
    """Name the network policy after the component prefix and the workflow."""
    monkeypatch.setattr(
        "reana_workflow_controller.dask.REANA_COMPONENT_PREFIX", "worker-lab"
    )
    assert get_dask_network_policy_name(WORKFLOW_ID) == (
        f"worker-lab-run-dask-{WORKFLOW_ID}"
    )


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


WORKFLOW_ID = "9eef9a08-5629-420d-8e97-29d498d88e20"
POLICY_NAME = f"reana-run-dask-{WORKFLOW_ID}"


def test_build_dask_network_policy(monkeypatch):
    """Admit only the cluster, the workflow and the operator, except to the dashboard."""
    monkeypatch.setattr(
        "reana_workflow_controller.dask.REANA_RUNTIME_KUBERNETES_NAMESPACE",
        "reana-runtime",
    )
    monkeypatch.setattr(
        "reana_workflow_controller.dask.REANA_INFRASTRUCTURE_KUBERNETES_NAMESPACE",
        "reana-infrastructure",
    )
    policy = ApiClient().sanitize_for_serialization(
        build_dask_network_policy(WORKFLOW_ID, "user-123")
    )
    dask_pods = {
        "matchLabels": {
            "reana.io/workflow-uuid": WORKFLOW_ID,
            "reana.io/runtime": "dask",
            "app.kubernetes.io/instance": "reana",
        }
    }

    assert policy["metadata"]["name"] == POLICY_NAME
    assert policy["metadata"]["namespace"] == "reana-runtime"
    assert policy["metadata"]["labels"] == {
        "reana.io/workflow-uuid": WORKFLOW_ID,
        "reana.io/user-uuid": "user-123",
        "reana.io/runtime": "dask",
        "app.kubernetes.io/instance": "reana",
    }
    assert policy["spec"]["podSelector"] == dask_pods
    assert policy["spec"]["policyTypes"] == ["Ingress"]
    peers_rule, operator_rule, dashboard_rule = policy["spec"]["ingress"]

    assert peers_rule == {
        "from": [
            {
                "podSelector": {
                    "matchLabels": {
                        "reana.io/workflow-uuid": WORKFLOW_ID,
                        "app.kubernetes.io/instance": "reana",
                    },
                    "matchExpressions": [
                        {
                            "key": "reana.io/runtime",
                            "operator": "In",
                            "values": ["batch", "job", "session", "dask"],
                        }
                    ],
                }
            }
        ]
    }
    assert operator_rule == {
        "from": [
            {
                "namespaceSelector": {
                    "matchLabels": {
                        "kubernetes.io/metadata.name": "reana-infrastructure"
                    }
                },
                "podSelector": {
                    "matchLabels": {
                        "app.kubernetes.io/name": "dask-kubernetes-operator"
                    }
                },
            }
        ],
        "ports": [{"port": 8786, "protocol": "TCP"}, {"port": 8787, "protocol": "TCP"}],
    }
    assert dashboard_rule == {"ports": [{"port": 8787, "protocol": "TCP"}]}


def _existing_policy(resource_version="42", owner_uid=None):
    """Return a network policy as read from Kubernetes."""
    policy = build_dask_network_policy(WORKFLOW_ID, "user-123")
    policy.metadata.resource_version = resource_version
    if owner_uid:
        policy.metadata.owner_references = [
            client.V1OwnerReference(
                api_version="kubernetes.dask.org/v1",
                kind="DaskCluster",
                name="reana-run-dask-9eef9a08",
                uid=owner_uid,
            )
        ]
    return policy


@pytest.fixture
def kubernetes_api():
    """Mock the Kubernetes APIs used for Dask clusters, recording the call order."""
    api = MagicMock()
    with patch(
        "reana_workflow_controller.dask.current_k8s_networking_api_client",
        api.networking,
    ), patch(
        "reana_workflow_controller.dask.current_k8s_custom_objects_api_client",
        api.custom_objects,
    ):
        api.custom_objects.create_namespaced_custom_object.return_value = {
            "metadata": {"uid": "cluster-uid"}
        }
        api.custom_objects.get_namespaced_custom_object.return_value = {
            "metadata": {"labels": {"reana.io/workflow-uuid": WORKFLOW_ID}}
        }
        api.networking.read_namespaced_network_policy.side_effect = (
            lambda name, namespace: _existing_policy()
        )
        yield api


@pytest.fixture
def create_resources(dask_resource_manager, kubernetes_api):
    """Create the Dask resources, returning the mocked cleanup function."""

    def create():
        with patch.object(dask_resource_manager, "_prepare_cluster"), patch(
            "reana_workflow_controller.dask.create_dask_dashboard_ingress"
        ), patch("reana_workflow_controller.dask.delete_dask_cluster") as delete:
            dask_resource_manager.create_dask_resources()
        return delete

    return create


def test_create_dask_resources_creates_network_policy_first(
    create_resources, kubernetes_api
):
    """Create the network policy before the cluster, then attach it to the cluster."""
    create_resources().assert_not_called()

    calls = [name for name, _, _ in kubernetes_api.mock_calls]
    assert calls.index("networking.create_namespaced_network_policy") < calls.index(
        "custom_objects.create_namespaced_custom_object"
    )
    attached = kubernetes_api.networking.replace_namespaced_network_policy.call_args
    assert attached.kwargs["name"] == POLICY_NAME
    (owner,) = attached.kwargs["body"].metadata.owner_references
    assert (owner.kind, owner.name, owner.uid) == (
        "DaskCluster",
        "reana-run-dask-9eef9a08",
        "cluster-uid",
    )


def test_create_dask_resources_requires_the_network_policy(
    create_resources, kubernetes_api
):
    """Create no Dask cluster and delete nothing when the policy cannot be created."""
    kubernetes_api.networking.create_namespaced_network_policy.side_effect = (
        ApiException(status=403)
    )
    create_resources().assert_not_called()
    kubernetes_api.custom_objects.create_namespaced_custom_object.assert_not_called()


def test_create_dask_resources_keeps_an_existing_cluster(
    create_resources, kubernetes_api
):
    """Delete nothing when a Dask cluster of the same name exists already."""
    kubernetes_api.custom_objects.create_namespaced_custom_object.side_effect = (
        ApiException(status=409)
    )
    create_resources().assert_not_called()


def test_create_dask_resources_deletes_a_cluster_it_created(
    create_resources, kubernetes_api
):
    """Delete the created Dask cluster when a later resource cannot be created."""
    kubernetes_api.custom_objects.create_namespaced_custom_object.side_effect = [
        {"metadata": {"uid": "cluster-uid"}},
        ApiException(status=500),
    ]
    create_resources().assert_called_once_with(WORKFLOW_ID, "user-123")


@pytest.mark.parametrize(
    "policy_error, cluster_results, created",
    [
        (None, [{"metadata": {"uid": "cluster-uid"}}] * 2, True),
        (ApiException(status=403), [], False),
        (None, [ApiException(status=409)], False),
        (None, [{"metadata": {"uid": "cluster-uid"}}, ApiException(status=500)], False),
    ],
)
def test_create_dask_resources_reports_a_cluster_it_created(
    dask_resource_manager,
    kubernetes_api,
    monkeypatch,
    policy_error,
    cluster_results,
    created,
):
    """Report whether the Dask cluster was created and kept."""
    monkeypatch.setattr("reana_workflow_controller.dask.DASK_AUTOSCALER_ENABLED", True)
    kubernetes_api.networking.create_namespaced_network_policy.side_effect = (
        policy_error
    )
    kubernetes_api.custom_objects.create_namespaced_custom_object.side_effect = (
        cluster_results
    )
    with patch.object(dask_resource_manager, "_prepare_cluster"), patch.object(
        dask_resource_manager, "_prepare_autoscaler"
    ), patch("reana_workflow_controller.dask.create_dask_dashboard_ingress"), patch(
        "reana_workflow_controller.dask.delete_dask_cluster"
    ):
        assert dask_resource_manager.create_dask_resources() is created


def test_create_network_policy_replaces_a_policy_of_the_workflow(
    dask_resource_manager, kubernetes_api
):
    """Replace an existing policy of the workflow, keeping its owner."""
    kubernetes_api.networking.create_namespaced_network_policy.side_effect = (
        ApiException(status=409)
    )
    kubernetes_api.networking.read_namespaced_network_policy.side_effect = (
        lambda name, namespace: _existing_policy("42", owner_uid="running-cluster")
    )
    dask_resource_manager._create_network_policy()

    replaced = kubernetes_api.networking.replace_namespaced_network_policy.call_args
    assert replaced.kwargs["name"] == POLICY_NAME
    assert replaced.kwargs["body"].metadata.resource_version == "42"
    (owner,) = replaced.kwargs["body"].metadata.owner_references
    assert owner.uid == "running-cluster"


@pytest.mark.parametrize(
    "created_cluster, replace_error",
    [({}, None), ({"metadata": {"uid": "cluster-uid"}}, ApiException(status=403))],
)
def test_attach_network_policy_failure_keeps_the_cluster(
    create_resources, kubernetes_api, created_cluster, replace_error
):
    """Log a failure to attach the network policy without failing the cluster."""
    kubernetes_api.custom_objects.create_namespaced_custom_object.return_value = (
        created_cluster
    )
    kubernetes_api.networking.replace_namespaced_network_policy.side_effect = (
        replace_error
    )
    create_resources().assert_not_called()
    if not created_cluster:
        kubernetes_api.networking.replace_namespaced_network_policy.assert_not_called()


@pytest.mark.parametrize(
    "owner_uid, delete_error, deleted",
    [
        (None, None, True),
        ("cluster-uid", None, False),
        (None, ApiException(status=403), True),
        (None, ApiException(status=404), True),
    ],
)
def test_delete_dask_cluster_deletes_an_unattached_network_policy(
    app, kubernetes_api, owner_uid, delete_error, deleted
):
    """Delete a network policy not attached to its cluster, which deletes it otherwise."""
    kubernetes_api.networking.read_namespaced_network_policy.side_effect = (
        lambda name, namespace: _existing_policy(owner_uid=owner_uid)
    )
    kubernetes_api.networking.delete_namespaced_network_policy.side_effect = (
        delete_error
    )
    delete_dask_cluster(WORKFLOW_ID, "user-123")

    delete_policy = kubernetes_api.networking.delete_namespaced_network_policy
    assert delete_policy.called == deleted
    if deleted:
        assert delete_policy.call_args.kwargs["name"] == POLICY_NAME


def test_delete_dask_cluster_reports_network_policy_errors(app, kubernetes_api):
    """Report errors deleting the network policy other than missing permissions."""
    kubernetes_api.networking.read_namespaced_network_policy.side_effect = ApiException(
        status=500
    )
    with pytest.raises(RuntimeError, match="network policy"):
        delete_dask_cluster(WORKFLOW_ID, "user-123")


def _deleted_kinds(kubernetes_api):
    """Return the kinds of Dask resources and network policies deleted."""
    deleted = {
        call.kwargs["plural"]
        for call in kubernetes_api.custom_objects.delete_namespaced_custom_object.call_args_list
    }
    if kubernetes_api.networking.delete_namespaced_network_policy.called:
        deleted.add("networkpolicies")
    return deleted


@pytest.mark.parametrize(
    "cluster, owned, deleted",
    [
        (
            {"metadata": {"labels": {"reana.io/workflow-uuid": WORKFLOW_ID}}},
            True,
            {"daskclusters", "daskautoscalers", "networkpolicies"},
        ),
        ({"metadata": {}}, False, {"networkpolicies"}),
        (
            {"metadata": {"labels": {"reana-run-dask-workflow-uuid": WORKFLOW_ID}}},
            False,
            {"networkpolicies"},
        ),
        (ApiException(status=404), True, {"daskautoscalers", "networkpolicies"}),
        (
            {"metadata": {"labels": {"reana.io/workflow-uuid": str(uuid4())}}},
            False,
            {"networkpolicies"},
        ),
    ],
)
def test_delete_dask_cluster_leaves_clusters_of_other_workflows(
    app, kubernetes_api, monkeypatch, cluster, owned, deleted
):
    """Delete the resources of the cluster only if it belongs to the workflow."""
    monkeypatch.setattr("reana_workflow_controller.dask.DASK_AUTOSCALER_ENABLED", True)
    monkeypatch.setattr("reana_workflow_controller.dask.TRAEFIK_ENABLED", True)
    if isinstance(cluster, Exception):
        kubernetes_api.custom_objects.get_namespaced_custom_object.side_effect = cluster
    else:
        kubernetes_api.custom_objects.get_namespaced_custom_object.return_value = (
            cluster
        )
    with patch(
        "reana_workflow_controller.dask.delete_dask_dashboard_ingress"
    ) as delete_ingress:
        delete_dask_cluster(WORKFLOW_ID, "user-123")
    assert _deleted_kinds(kubernetes_api) == deleted
    assert delete_ingress.called == owned


def test_delete_dask_cluster_counts_absent_resources_as_deleted(
    app, kubernetes_api, monkeypatch
):
    """Succeed when the Dask resources are gone already, as on a retried deletion."""
    monkeypatch.setattr("reana_workflow_controller.dask.DASK_AUTOSCALER_ENABLED", True)
    monkeypatch.setattr("reana_workflow_controller.dask.TRAEFIK_ENABLED", True)
    absent = ApiException(status=404)
    kubernetes_api.custom_objects.delete_namespaced_custom_object.side_effect = absent
    kubernetes_api.networking.delete_namespaced_ingress.side_effect = absent
    delete_dask_cluster(WORKFLOW_ID, "user-123")
    assert _deleted_kinds(kubernetes_api) == {
        "daskclusters",
        "daskautoscalers",
        "middlewares",
        "networkpolicies",
    }
    kubernetes_api.networking.delete_namespaced_ingress.assert_called_once()


@pytest.mark.parametrize(
    "read_error, delete_error",
    [(ApiException(status=500), None), (None, ApiException(status=500))],
)
def test_delete_dask_cluster_keeps_the_policy_of_a_remaining_cluster(
    app, kubernetes_api, read_error, delete_error
):
    """Keep the network policy while the cluster may still exist."""
    kubernetes_api.custom_objects.get_namespaced_custom_object.side_effect = read_error
    kubernetes_api.custom_objects.delete_namespaced_custom_object.side_effect = (
        delete_error
    )
    with pytest.raises(RuntimeError, match="Dask cluster"):
        delete_dask_cluster(WORKFLOW_ID, "user-123")
    kubernetes_api.networking.read_namespaced_network_policy.assert_not_called()
    kubernetes_api.networking.delete_namespaced_network_policy.assert_not_called()


def test_delete_dask_cluster_marks_the_service_of_the_workflow(
    session, kubernetes_api, sample_serial_workflow_in_db
):
    """Mark as deleted only the Dask service of the workflow."""
    workflow = sample_serial_workflow_in_db
    name = f"dask-service-{str(workflow.id_).split('-')[0]}"
    services = [
        Service(
            name=name, uri=uri, type_=ServiceType.dask, status=ServiceStatus.created
        )
        for uri in ("first", "second")
    ]
    workflow.services.append(services[0])
    session.add_all(services)
    session.commit()

    delete_dask_cluster(workflow.id_, workflow.owner_id)
    assert [service.status for service in services] == [
        ServiceStatus.deleted,
        ServiceStatus.created,
    ]
