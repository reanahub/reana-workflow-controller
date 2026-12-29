# This file is part of REANA.
# Copyright (C) 2024, 2025, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""Dask resource manager."""

import logging
import os
import yaml

from flask import current_app
from kubernetes import client
from kubernetes.client.rest import ApiException

from reana_db.database import Session
from reana_db.models import Service, ServiceStatus, WorkflowService
from reana_commons.config import (
    REANA_COMPONENT_PREFIX,
    K8S_CERN_EOS_AVAILABLE,
    K8S_CERN_EOS_MOUNT_CONFIGURATION,
    K8S_USE_SECURITY_CONTEXT,
    KRB5_STATUS_FILE_LOCATION,
    REANA_INFRASTRUCTURE_KUBERNETES_NAMESPACE,
    REANA_JOB_HOSTPATH_MOUNTS,
    REANA_WORKFLOW_UMASK,
    WORKFLOW_RUNTIME_USER_GID,
    WORKFLOW_RUNTIME_USER_UID,
    REANA_RUNTIME_KUBERNETES_NAMESPACE,
    REANA_RUNTIME_JOBS_KUBERNETES_NODE_LABEL,
)
from reana_commons.k8s.api_client import (
    current_k8s_networking_api_client,
    current_k8s_custom_objects_api_client,
)
from reana_commons.k8s.secrets import UserSecretsStore
from reana_commons.k8s.volumes import (
    get_workspace_volume,
    get_reana_shared_volume,
)
from reana_commons.utils import get_dask_component_name

from reana_workflow_controller.config import (
    DASK_AUTOSCALER_ENABLED,
    REANA_INGRESS_HOST,
    REANA_INGRESS_CLASS_NAME,
    REANA_INGRESS_ANNOTATIONS,
    REANA_KUBERNETES_JOBS_READ_ONLY_ROOT_FILESYSTEM,
    REANA_RUNTIME_FS_GROUP_CHANGE_POLICY,
    TRAEFIK_ENABLED,
    TRAEFIK_EXTERNAL,
)
from reana_workflow_controller.labels import (
    INSTANCE_LABEL,
    RUNTIME_LABEL,
    WORKFLOW_UUID_LABEL,
    runtime_labels,
    workflow_runtime_selector,
)
from reana_workflow_controller.k8s import (
    get_compatible_kerberos_k8s_config,
    get_scratch_volume,
    limit_credential_cache_volumes,
)

DASK_SCHEDULER_PORT = 8786
"""Port on which the Dask scheduler accepts clients and workers."""

DASK_DASHBOARD_PORT = 8787
"""Port of the Dask scheduler dashboard."""

DASK_OPERATOR_POD_LABELS = {"app.kubernetes.io/name": "dask-kubernetes-operator"}
"""Labels of the Dask operator pods, which scale and retire Dask workers."""

WORKFLOW_RUNTIMES = ("batch", "job", "session", "dask")
"""Runtimes of a workflow whose pods may connect to its Dask cluster."""


def get_dask_network_policy_name(workflow_id):
    """Return the name of the network policy of the Dask cluster of a workflow.

    Unlike the other Dask resource names, it holds the whole workflow UUID, so
    that it cannot be the name of the policy of another workflow.
    """
    return f"{REANA_COMPONENT_PREFIX}-run-dask-{workflow_id}"


def build_dask_network_policy(workflow_id, user_id):
    """Build the network policy of the Dask cluster of a workflow.

    The scheduler and the workers accept connections only from the pods of
    the same Dask cluster and of the same workflow, and from the Dask
    operator. The scheduler dashboard stays reachable from anywhere, as it is
    through its ingress. Dask pods are recognised by the workflow and runtime
    labels that the Dask operator copies from the cluster. The policy takes
    effect where the cluster network plugin enforces network policies.
    """
    cluster_pods = client.V1LabelSelector(
        match_labels=workflow_runtime_selector("dask", workflow_id)
    )
    workflow_pods = client.V1NetworkPolicyPeer(
        pod_selector=client.V1LabelSelector(
            match_labels={
                WORKFLOW_UUID_LABEL: str(workflow_id),
                INSTANCE_LABEL: REANA_COMPONENT_PREFIX,
            },
            match_expressions=[
                client.V1LabelSelectorRequirement(
                    key=RUNTIME_LABEL, operator="In", values=list(WORKFLOW_RUNTIMES)
                )
            ],
        )
    )
    dask_operator = client.V1NetworkPolicyPeer(
        namespace_selector=client.V1LabelSelector(
            match_labels={
                "kubernetes.io/metadata.name": REANA_INFRASTRUCTURE_KUBERNETES_NAMESPACE
            }
        ),
        pod_selector=client.V1LabelSelector(match_labels=DASK_OPERATOR_POD_LABELS),
    )

    def tcp_ports(*ports):
        return [client.V1NetworkPolicyPort(port=port, protocol="TCP") for port in ports]

    return client.V1NetworkPolicy(
        api_version="networking.k8s.io/v1",
        kind="NetworkPolicy",
        metadata=client.V1ObjectMeta(
            name=get_dask_network_policy_name(workflow_id),
            namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE,
            labels=runtime_labels("dask", workflow_id, user_id),
        ),
        spec=client.V1NetworkPolicySpec(
            pod_selector=cluster_pods,
            policy_types=["Ingress"],
            ingress=[
                client.V1NetworkPolicyIngressRule(_from=[workflow_pods]),
                client.V1NetworkPolicyIngressRule(
                    _from=[dask_operator],
                    ports=tcp_ports(DASK_SCHEDULER_PORT, DASK_DASHBOARD_PORT),
                ),
                client.V1NetworkPolicyIngressRule(ports=tcp_ports(DASK_DASHBOARD_PORT)),
            ],
        ),
    )


def _restricted_pod_security_context(kubernetes_uid: int) -> dict:
    """Return a pod security context for non-root Dask pods."""
    return {
        "fsGroup": int(WORKFLOW_RUNTIME_USER_GID),
        "fsGroupChangePolicy": REANA_RUNTIME_FS_GROUP_CHANGE_POLICY,
        "runAsGroup": int(WORKFLOW_RUNTIME_USER_GID),
        "runAsUser": int(kubernetes_uid),
        "runAsNonRoot": True,
    }


def _restricted_container_security_context(
    kubernetes_uid: int | None = None,
) -> dict:
    """Return a PSA-restricted container security context."""
    security_context = {
        "runAsNonRoot": True,
        "allowPrivilegeEscalation": False,
        "capabilities": {"drop": ["ALL"]},
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    if kubernetes_uid is not None:
        security_context["runAsGroup"] = int(WORKFLOW_RUNTIME_USER_GID)
        security_context["runAsUser"] = int(kubernetes_uid)
    return security_context


class DaskResourceManager:
    """Dask resource manager."""

    def __init__(
        self,
        workflow_id,
        workflow_spec,
        workflow_workspace,
        user_id,
        num_of_workers,
        num_of_threads,
        single_worker_memory,
        kerberos=False,
        voms_proxy=False,
        rucio=False,
    ):
        """Instantiate Dask resource manager.

        :param cluster_name: Name of the cluster
        :type cluster_name: str
        :param workflow_spec: REANA workflow specification
        :type workflow_spec: dict
        :param workflow_workspace: Workflow workspace path
        :type workflow_workspace: str
        :param user_id: Id of the user
        :type user_id: str
        """
        self.cluster_name = get_dask_component_name(workflow_id, "cluster")
        self.num_of_workers = num_of_workers
        self.single_worker_memory = single_worker_memory
        self.num_of_threads = num_of_threads
        self.workflow_spec = workflow_spec
        self.workflow_workspace = workflow_workspace
        self.workflow_id = str(workflow_id)
        self.user_id = str(user_id)

        self.cluster_spec = workflow_spec.get("resources", {}).get("dask", [])
        self.cluster_body = self._load_dask_cluster_template()
        self.cluster_image = self.cluster_spec["image"]
        self.dask_scheduler_uri = get_dask_component_name(
            workflow_id, "dashboard_service_uri", REANA_RUNTIME_KUBERNETES_NAMESPACE
        )

        self.secrets_store = UserSecretsStore.fetch(self.user_id)
        self.secret_env_vars = self.secrets_store.get_env_secrets_as_k8s_spec()
        self.secrets_volume_mount = (
            self.secrets_store.get_secrets_volume_mount_as_k8s_spec()
        )
        self.kubernetes_uid = int(WORKFLOW_RUNTIME_USER_UID)

        self.kerberos = kerberos
        self.voms_proxy = voms_proxy
        self.rucio = rucio

        if DASK_AUTOSCALER_ENABLED:
            self.autoscaler_name = get_dask_component_name(workflow_id, "autoscaler")
            self.autoscaler_body = self._load_dask_autoscaler_template()

    def _load_dask_cluster_template(self):
        """Load Dask cluster template from YAML file."""
        with open(
            "reana_workflow_controller/templates/dask_cluster.yaml", "r"
        ) as dask_cluster_yaml:
            dask_cluster_body = yaml.safe_load(dask_cluster_yaml)
            dask_cluster_body["spec"]["worker"]["spec"]["initContainers"] = []
            dask_cluster_body["spec"]["worker"]["spec"]["containers"][0]["env"] = []
            dask_cluster_body["spec"]["worker"]["spec"]["containers"][0][
                "volumeMounts"
            ] = []
            dask_cluster_body["spec"]["worker"]["spec"]["volumes"] = []

            return dask_cluster_body

    def _load_dask_autoscaler_template(self):
        """Load Dask autoscaler template from YAML file."""
        with open(
            "reana_workflow_controller/templates/dask_autoscaler.yaml", "r"
        ) as dask_autoscaler_yaml:
            dask_autoscaler_body = yaml.safe_load(dask_autoscaler_yaml)

            return dask_autoscaler_body

    def create_dask_resources(self):
        """Create necessary Dask resources for the workflow.

        :return: Whether the Dask cluster was created here and kept, so that a
            start failing afterwards knows to delete it.
        """
        cluster_created = False
        try:
            self._prepare_cluster()
            # The policy exists before the pods it applies to.
            self._create_network_policy()
            cluster = self._create_dask_cluster()
            cluster_created = True
            self._attach_network_policy(cluster)

            if DASK_AUTOSCALER_ENABLED:
                self._prepare_autoscaler()
                self._create_dask_autoscaler()

            if TRAEFIK_ENABLED or TRAEFIK_EXTERNAL:
                create_dask_dashboard_ingress(self.workflow_id, self.user_id)

        except Exception as e:
            logging.error(
                f"An error occured while trying to create dask cluster. Error message:\n{e}"
            )
            # Delete only a cluster created here, as Dask resource names are
            # shared by workflows whose UUIDs start alike, and an existing
            # cluster may be running.
            if not cluster_created:
                return False
            try:
                delete_dask_cluster(self.workflow_id, self.user_id)
            except Exception:
                logging.exception(
                    "Failed to clean up Dask resources after creation error."
                )
            return False
        return cluster_created

    def _prepare_cluster(self):
        """Prepare Dask cluster body by adding necessary image-pull secrets, volumes, volume mounts, init containers and sidecar containers."""
        self._add_image_pull_secrets()
        self._add_hostpath_volumes()
        self._add_workspace_volume()
        self._add_shared_volume()
        self._add_eos_volume()

        # Add the name of the cluster, used in scheduler service name
        self.cluster_body["metadata"] = {
            "name": self.cluster_name,
            "labels": runtime_labels("dask", self.workflow_id, self.user_id),
        }

        # self.cluster_body["spec"]["worker"]["spec"]["metadata"] = {"name": "amcik"}

        self.cluster_body["spec"]["scheduler"]["service"]["selector"][
            "dask.org/cluster-name"
        ] = self.cluster_name

        # Add image to worker and scheduler
        self.cluster_body["spec"]["worker"]["spec"]["containers"][0][
            "image"
        ] = self.cluster_image
        self.cluster_body["spec"]["scheduler"]["spec"]["containers"][0][
            "image"
        ] = self.cluster_image

        # Create the worker command
        self.cluster_body["spec"]["worker"]["spec"]["containers"][0]["args"] = [
            f"cd {self.workflow_workspace} && umask {REANA_WORKFLOW_UMASK:04o} && exec dask-worker --name $(DASK_WORKER_NAME) --dashboard --dashboard-address 8788 --nthreads {self.num_of_threads} --memory-limit {self.single_worker_memory}"
        ]

        # Set resource limits for workers
        self.cluster_body["spec"]["worker"]["spec"]["containers"][0]["resources"] = {
            "limits": {"memory": f"{self.single_worker_memory}", "cpu": "1"}
        }

        self.cluster_body["spec"]["worker"]["replicas"] = (
            0 if DASK_AUTOSCALER_ENABLED else self.num_of_workers
        )

        # Add DASK SCHEDULER URI env variable
        self.cluster_body["spec"]["worker"]["spec"]["containers"][0]["env"].append(
            {"name": "DASK_SCHEDULER_URI", "value": self.dask_scheduler_uri},
        )

        # Add kubernetes node label if exists
        if REANA_RUNTIME_JOBS_KUBERNETES_NODE_LABEL:
            self.cluster_body["spec"]["scheduler"]["spec"][
                "nodeSelector"
            ] = REANA_RUNTIME_JOBS_KUBERNETES_NODE_LABEL
            self.cluster_body["spec"]["worker"]["spec"][
                "nodeSelector"
            ] = REANA_RUNTIME_JOBS_KUBERNETES_NODE_LABEL

        if K8S_USE_SECURITY_CONTEXT:
            self.cluster_body["spec"]["scheduler"]["spec"]["securityContext"] = (
                _restricted_pod_security_context(self.kubernetes_uid)
            )
            self.cluster_body["spec"]["worker"]["spec"]["securityContext"] = (
                _restricted_pod_security_context(self.kubernetes_uid)
            )
            self.cluster_body["spec"]["scheduler"]["spec"]["containers"][0][
                "securityContext"
            ] = _restricted_container_security_context()
            self.cluster_body["spec"]["worker"]["spec"]["containers"][0][
                "securityContext"
            ] = _restricted_container_security_context()

        # Add secrets
        self.cluster_body["spec"]["worker"]["spec"]["containers"][0]["env"].extend(
            self.secret_env_vars
        )

        self.cluster_body["spec"]["worker"]["spec"]["containers"][0][
            "volumeMounts"
        ].append(self.secrets_volume_mount)

        self.cluster_body["spec"]["worker"]["spec"]["volumes"].append(
            self.secrets_store.get_file_secrets_volume_as_k8s_specs()
        )

        if REANA_KUBERNETES_JOBS_READ_ONLY_ROOT_FILESYSTEM:
            self._add_read_only_root_filesystem()

        if self.kerberos:
            self._add_krb5_containers()
        if self.voms_proxy:
            self._add_voms_proxy_init_container()
        if self.rucio:
            self._add_rucio_init_container()

    def _prepare_autoscaler(self):
        """Prepare Dask autoscaler body."""
        # Add the name of the dask autoscaler
        self.autoscaler_body["metadata"] = {
            "name": self.autoscaler_name,
            "labels": runtime_labels("dask", self.workflow_id, self.user_id),
        }

        # Connect autoscaler to the cluster
        self.autoscaler_body["spec"]["cluster"] = self.cluster_name

        # Set max limit on autoscaler
        self.autoscaler_body["spec"]["maximum"] = self.num_of_workers

    def _add_image_pull_secrets(self):
        """Attach the configured image pull secrets to scheduler and worker pods."""
        image_pull_secrets = []
        for secret_name in current_app.config["IMAGE_PULL_SECRETS"]:
            if secret_name:
                image_pull_secrets.append({"name": secret_name})

        self.cluster_body["spec"]["worker"]["spec"][
            "imagePullSecrets"
        ] = image_pull_secrets

        self.cluster_body["spec"]["scheduler"]["spec"][
            "imagePullSecrets"
        ] = image_pull_secrets

    def _add_workspace_volume(self):
        """Add workspace volume to Dask workers."""
        volume_mount, volume = get_workspace_volume(self.workflow_workspace)
        self._add_volumes([(volume_mount, volume)])

    def _add_eos_volume(self):
        """Add EOS volume to Dask cluster body."""
        if K8S_CERN_EOS_AVAILABLE:
            self._add_volumes(
                [
                    (
                        K8S_CERN_EOS_MOUNT_CONFIGURATION["volumeMounts"],
                        K8S_CERN_EOS_MOUNT_CONFIGURATION["volume"],
                    )
                ]
            )

    def _add_shared_volume(self):
        """Add shared CephFS volume to Dask workers."""
        shared_volume = get_reana_shared_volume()

        if not any(
            v["name"] == shared_volume["name"]
            for v in self.cluster_body["spec"]["worker"]["spec"]["volumes"]
        ):
            self.cluster_body["spec"]["worker"]["spec"]["volumes"].append(shared_volume)

    def _add_hostpath_volumes(self):
        """Add hostPath mounts from configuration to the Dask workers."""
        volumes_to_mount = []
        for mount in REANA_JOB_HOSTPATH_MOUNTS:
            volume_mount = {
                "name": mount["name"],
                "mountPath": mount.get("mountPath", mount["hostPath"]),
                "readOnly": mount.get(
                    "readOnly", REANA_KUBERNETES_JOBS_READ_ONLY_ROOT_FILESYSTEM
                ),
            }
            volume = {"name": mount["name"], "hostPath": {"path": mount["hostPath"]}}
            volumes_to_mount.append((volume_mount, volume))

        self._add_volumes(volumes_to_mount)

    def _add_read_only_root_filesystem(self):
        """Enforce a read-only root filesystem on Dask scheduler and worker pods.

        Ephemeral ``emptyDir`` scratch volumes are mounted at ``/tmp`` and
        ``/.cache`` on both the worker and the scheduler, so no writable
        surface persists or escapes onto the workspace volume. On the workers,
        a host-path mount configured at the same path replaces the scratch
        volume.
        """
        hostpath_mount_paths = {
            mount.get("mountPath", mount["hostPath"])
            for mount in REANA_JOB_HOSTPATH_MOUNTS
        }
        for component in ("worker", "scheduler"):
            component_spec = self.cluster_body["spec"][component]["spec"]
            container = component_spec["containers"][0]
            container.setdefault("securityContext", {})["readOnlyRootFilesystem"] = True
            container.setdefault("volumeMounts", [])
            component_spec.setdefault("volumes", [])
            for name, mount_path in (
                (f"dask-{component}-tmp", "/tmp"),
                (f"dask-{component}-cache", "/.cache"),
            ):
                if component == "worker" and mount_path in hostpath_mount_paths:
                    continue
                container["volumeMounts"].append(
                    {"name": name, "mountPath": mount_path}
                )
                component_spec["volumes"].append(get_scratch_volume(name))

    def _add_volumes(self, volumes):
        """Add provided volumes to Dask cluster body."""
        for volume_mount, volume in volumes:
            self.cluster_body["spec"]["worker"]["spec"]["containers"][0][
                "volumeMounts"
            ].append(volume_mount)
            self.cluster_body["spec"]["worker"]["spec"]["volumes"].append(volume)

    def _add_krb5_containers(self):
        """Add krb5 init and renew containers for Dask workers."""
        krb5_config = get_compatible_kerberos_k8s_config(
            self.secrets_store,
            kubernetes_uid=self.kubernetes_uid,
        )

        limit_credential_cache_volumes(krb5_config.volumes)
        self.cluster_body["spec"]["worker"]["spec"]["volumes"].extend(
            krb5_config.volumes
        )
        self.cluster_body["spec"]["worker"]["spec"]["containers"][0][
            "volumeMounts"
        ].extend(krb5_config.volume_mounts)
        # Add the Kerberos token cache file location to the job container
        # so every instance of Kerberos picks it up even if it doesn't read
        # the configuration file.
        self.cluster_body["spec"]["worker"]["spec"]["containers"][0]["env"].extend(
            krb5_config.env
        )
        # Add Kerberos init container used to generate ticket
        self.cluster_body["spec"]["worker"]["spec"]["initContainers"].append(
            krb5_config.init_container
        )

        # Add Kerberos renew container to renew ticket periodically for long-running jobs
        self.cluster_body["spec"]["worker"]["spec"]["containers"].append(
            krb5_config.renew_container
        )

        # Extend the main job command to create a file after it's finished
        existing_args = self.cluster_body["spec"]["worker"]["spec"]["containers"][0][
            "args"
        ]

        self.cluster_body["spec"]["worker"]["spec"]["containers"][0]["args"] = [
            f"trap 'touch {KRB5_STATUS_FILE_LOCATION}' EXIT; " + existing_args[0]
        ]

    def _get_voms_proxy_secrets(self, secrets_store):
        """Get VOMS proxy secrets from secrets store.

        Args:
            secrets_store: User secrets store instance

        Returns:
            dict: Dictionary containing VOMS proxy secrets with empty string defaults
        """
        secret_keys = ["VONAME", "VOMSPROXY_FILE", "VOMSPROXY_PASS"]
        secrets = {}

        for key in secret_keys:
            secret = secrets_store.get_secret(key)
            secrets[key.lower()] = secret.value_str if secret else ""

        return {
            "vo": secrets["voname"],
            "file": secrets["vomsproxy_file"],
            "pass": secrets["vomsproxy_pass"],
        }

    def _add_voms_proxy_init_container(self):
        """Add sidecar container for Dask workers."""
        ticket_cache_volume = {"name": "voms-proxy-cache", "emptyDir": {}}
        limit_credential_cache_volumes([ticket_cache_volume])
        volume_mounts = [
            {
                "name": ticket_cache_volume["name"],
                "mountPath": current_app.config["VOMSPROXY_CERT_CACHE_LOCATION"],
            }
        ]

        voms_proxy_file_path = os.path.join(
            current_app.config["VOMSPROXY_CERT_CACHE_LOCATION"],
            current_app.config["VOMSPROXY_CERT_CACHE_FILENAME"],
        )

        voms_proxy_secrets = self._get_voms_proxy_secrets(self.secrets_store)
        voms_proxy_vo = voms_proxy_secrets["vo"]
        voms_proxy_user_file = voms_proxy_secrets["file"]
        voms_proxy_pass = voms_proxy_secrets["pass"]

        if voms_proxy_user_file:
            # multi-user deployment mode, where we rely on VOMS proxy file supplied by the user
            voms_proxy_container = {
                "image": current_app.config["VOMSPROXY_CONTAINER_IMAGE"],
                "command": ["/bin/bash"],
                "args": [
                    "-c",
                    'if [ ! -f "/etc/reana/secrets/{voms_proxy_user_file}" ]; then \
                        echo "[ERROR] VOMSPROXY_FILE {voms_proxy_user_file} does not exist in user secrets."; \
                        exit; \
                     fi; \
                     cp /etc/reana/secrets/{voms_proxy_user_file} {voms_proxy_file_path}'.format(
                        voms_proxy_user_file=voms_proxy_user_file,
                        voms_proxy_file_path=voms_proxy_file_path,
                    ),
                ],
                "name": current_app.config["VOMSPROXY_CONTAINER_NAME"],
                "imagePullPolicy": "IfNotPresent",
                "volumeMounts": [self.secrets_volume_mount] + volume_mounts,
                "env": self.secret_env_vars,
            }
            if K8S_USE_SECURITY_CONTEXT:
                voms_proxy_container["securityContext"] = (
                    _restricted_container_security_context(self.kubernetes_uid)
                )
        else:
            # single-user deployment mode, where we generate VOMS proxy file in the sidecar from user secrets
            voms_proxy_container = {
                "image": current_app.config["VOMSPROXY_CONTAINER_IMAGE"],
                "command": ["/bin/bash"],
                "args": [
                    "-c",
                    'if [ ! -f "/etc/reana/secrets/userkey.pem" ]; then \
                        echo "[ERROR] File userkey.pem does not exist in user secrets."; \
                        exit; \
                     fi; \
                     if [ ! -f "/etc/reana/secrets/usercert.pem" ]; then \
                        echo "[ERROR] File usercert.pem does not exist in user secrets."; \
                        exit; \
                     fi; \
                     if [ -z "{voms_proxy_pass}" ]; then \
                        echo "[ERROR] Environment variable VOMSPROXY_PASS is not set in user secrets."; \
                        exit; \
                     fi; \
                     if [ -z "{voms_proxy_vo}" ]; then \
                        echo "[ERROR] Environment variable VONAME is not set in user secrets."; \
                        exit; \
                     fi; \
                     cp /etc/reana/secrets/userkey.pem /tmp/userkey.pem; \
                         chmod 400 /tmp/userkey.pem; \
                         echo {voms_proxy_pass} | base64 -d | voms-proxy-init \
                         --voms {voms_proxy_vo} --key /tmp/userkey.pem \
                         --cert $(readlink -f /etc/reana/secrets/usercert.pem) \
                         --pwstdin --out {voms_proxy_file_path}'.format(
                        voms_proxy_vo=voms_proxy_vo.lower(),
                        voms_proxy_file_path=voms_proxy_file_path,
                        voms_proxy_pass=voms_proxy_pass,
                    ),
                ],
                "name": current_app.config["VOMSPROXY_CONTAINER_NAME"],
                "imagePullPolicy": "IfNotPresent",
                "volumeMounts": [self.secrets_volume_mount] + volume_mounts,
                "env": self.secret_env_vars,
            }
            if K8S_USE_SECURITY_CONTEXT:
                voms_proxy_container["securityContext"] = (
                    _restricted_container_security_context(self.kubernetes_uid)
                )

        self.cluster_body["spec"]["worker"]["spec"]["volumes"].extend(
            [ticket_cache_volume]
        )
        self.cluster_body["spec"]["worker"]["spec"]["containers"][0][
            "volumeMounts"
        ].extend(volume_mounts)

        # XrootD will look for a valid grid proxy in the location pointed to
        # by the environment variable $X509_USER_PROXY
        self.cluster_body["spec"]["worker"]["spec"]["containers"][0]["env"].append(
            {"name": "X509_USER_PROXY", "value": voms_proxy_file_path}
        )

        self.cluster_body["spec"]["worker"]["spec"]["initContainers"].append(
            voms_proxy_container
        )

    def _get_rucio_secrets(self, secrets_store):
        """Get Rucio secrets from secrets store.

        Args:
            secrets_store: User secrets store instance

        Returns:
            dict: Dictionary containing Rucio secrets with empty string defaults
        """
        secret_keys = [
            "VONAME",
            "RUCIO_USERNAME",
            "RUCIO_RUCIO_HOST",
            "RUCIO_AUTH_HOST",
        ]
        secrets = {}

        for key in secret_keys:
            secret = secrets_store.get_secret(key)
            secrets[key.lower()] = secret.value_str if secret else ""

        # Handle default Rucio hosts based on VO name if not explicitly set
        if not secrets["rucio_rucio_host"]:
            vo_name = secrets["voname"]
            if vo_name == "atlas":
                secrets["rucio_rucio_host"] = "https://voatlasrucio-server-prod.cern.ch"
            else:
                secrets["rucio_rucio_host"] = f"https://{vo_name}-rucio.cern.ch"

        if not secrets["rucio_auth_host"]:
            vo_name = secrets["voname"]
            if vo_name == "atlas":
                secrets["rucio_auth_host"] = "https://voatlasrucio-auth-prod.cern.ch"
            else:
                secrets["rucio_auth_host"] = f"https://{vo_name}-rucio-auth.cern.ch"

        return {
            "vo": secrets["voname"],
            "rucio_account": secrets["rucio_username"],
            "rucio_host": secrets["rucio_rucio_host"],
            "auth_host": secrets["rucio_auth_host"],
        }

    def _add_rucio_init_container(self):
        """Add sidecar container for Dask workers."""
        ticket_cache_volume = {"name": "rucio-cache", "emptyDir": {}}
        limit_credential_cache_volumes([ticket_cache_volume])
        volume_mounts = [
            {
                "name": ticket_cache_volume["name"],
                "mountPath": current_app.config["RUCIO_CACHE_LOCATION"],
            }
        ]

        rucio_config_file_path = os.path.join(
            current_app.config["RUCIO_CACHE_LOCATION"],
            current_app.config["RUCIO_CFG_CACHE_FILENAME"],
        )

        cern_bundle_path = os.path.join(
            current_app.config["RUCIO_CACHE_LOCATION"],
            current_app.config["RUCIO_CERN_BUNDLE_CACHE_FILENAME"],
        )

        rucio_secrets = self._get_rucio_secrets(self.secrets_store)

        rucio_config_container = {
            "image": current_app.config["RUCIO_CONTAINER_IMAGE"],
            "command": ["/bin/bash"],
            "args": [
                "-c",
                'if [ -z "{vo}" ]; then \
                    echo "[ERROR] Environment variable VONAME is not set in user secrets."; \
                    exit; \
                 fi; \
                 if [ -z "{rucio_account}" ]; then \
                    echo "[ERROR] Environment variable RUCIO_USERNAME is not set in user secrets."; \
                    exit; \
                 fi; \
                 export RUCIO_CFG_ACCOUNT={rucio_account} \
                    RUCIO_CFG_CLIENT_VO={vo} \
                    RUCIO_CFG_RUCIO_HOST={rucio_host} \
                    RUCIO_CFG_AUTH_HOST={rucio_auth_host}; \
                cp /etc/pki/tls/certs/CERN-bundle.pem {cern_bundle_path}; \
                j2 /opt/user/rucio.cfg.j2 > {rucio_config_file_path}'.format(
                    vo=rucio_secrets["vo"],
                    rucio_account=rucio_secrets["rucio_account"],
                    rucio_host=rucio_secrets["rucio_host"],
                    rucio_auth_host=rucio_secrets["auth_host"],
                    cern_bundle_path=cern_bundle_path,
                    rucio_config_file_path=rucio_config_file_path,
                ),
            ],
            "name": current_app.config["RUCIO_CONTAINER_NAME"],
            "imagePullPolicy": "IfNotPresent",
            "volumeMounts": [self.secrets_volume_mount] + volume_mounts,
            "env": self.secret_env_vars,
        }
        if K8S_USE_SECURITY_CONTEXT:
            rucio_config_container["securityContext"] = (
                _restricted_container_security_context(self.kubernetes_uid)
            )

        self.cluster_body["spec"]["worker"]["spec"]["volumes"].extend(
            [ticket_cache_volume]
        )
        self.cluster_body["spec"]["worker"]["spec"]["containers"][0][
            "volumeMounts"
        ].extend(volume_mounts)

        self.cluster_body["spec"]["worker"]["spec"]["containers"][0]["env"].append(
            {"name": "RUCIO_CONFIG", "value": rucio_config_file_path}
        )

        self.cluster_body["spec"]["worker"]["spec"]["initContainers"].append(
            rucio_config_container
        )

    def _create_network_policy(self):
        """Create the network policy of the Dask cluster.

        An existing policy of the workflow, left by an earlier attempt or
        attached to its running cluster, is replaced, keeping its owner.
        """
        policy = build_dask_network_policy(self.workflow_id, self.user_id)
        try:
            current_k8s_networking_api_client.create_namespaced_network_policy(
                namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE, body=policy
            )
            return
        except ApiException as error:
            if error.status != 409:
                raise
        existing_policy = (
            current_k8s_networking_api_client.read_namespaced_network_policy(
                name=policy.metadata.name, namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE
            )
        )
        policy.metadata.resource_version = existing_policy.metadata.resource_version
        policy.metadata.owner_references = existing_policy.metadata.owner_references
        current_k8s_networking_api_client.replace_namespaced_network_policy(
            name=policy.metadata.name,
            namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE,
            body=policy,
        )

    def _attach_network_policy(self, cluster):
        """Make the Dask cluster own its network policy, deleting both together.

        Failing to do so leaves the policy behind after the cluster, which is
        logged and does not affect the cluster.
        """
        cluster_uid = ((cluster or {}).get("metadata") or {}).get("uid")
        policy_name = get_dask_network_policy_name(self.workflow_id)
        try:
            if not cluster_uid:
                raise ValueError("The created Dask cluster has no UID.")
            policy = current_k8s_networking_api_client.read_namespaced_network_policy(
                name=policy_name, namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE
            )
            policy.metadata.owner_references = [
                client.V1OwnerReference(
                    api_version="kubernetes.dask.org/v1",
                    kind="DaskCluster",
                    name=self.cluster_name,
                    uid=cluster_uid,
                )
            ]
            current_k8s_networking_api_client.replace_namespaced_network_policy(
                name=policy_name,
                namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE,
                body=policy,
            )
        except Exception:
            logging.exception(
                f"Could not attach network policy {policy_name} to its Dask "
                "cluster, so it will not be deleted with the cluster."
            )

    def _create_dask_cluster(self):
        """Create Dask cluster resource.

        :return: The created Dask cluster resource.
        """
        try:
            return (
                current_k8s_custom_objects_api_client.create_namespaced_custom_object(
                    group="kubernetes.dask.org",
                    version="v1",
                    plural="daskclusters",
                    namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE,
                    body=self.cluster_body,
                )
            )
        except Exception as e:
            logging.exception(
                "An error occurred while trying to create a Dask cluster."
            )
            raise e

    def _create_dask_autoscaler(self):
        """Create Dask autoscaler resource."""
        try:
            current_k8s_custom_objects_api_client.create_namespaced_custom_object(
                group="kubernetes.dask.org",
                version="v1",
                plural="daskautoscalers",
                namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE,
                body=self.autoscaler_body,
            )
        except Exception:
            logging.exception(
                "An error occurred while trying to create a Dask autoscaler."
            )
            raise


def requires_dask(workflow):
    """Check whether Dask is necessary to run the workflow."""
    return bool(
        workflow.reana_specification["workflow"].get("resources", {}).get("dask", False)
    )


def delete_dask_cluster(workflow_id, user_id) -> None:
    """Delete the Dask cluster resources.

    Dask resource names are shared by workflows whose UUIDs start alike, so the
    resources are left alone when the Dask cluster of the name belongs to
    another workflow. The network policy is deleted only once the cluster is.
    """
    workflow_id = str(workflow_id)
    errors = []  # Collect errors during deletion attempts

    def attempt(description, step):
        """Run a deletion step, collecting its error."""
        try:
            step(workflow_id)
        except Exception as e:
            errors.append(f"Error {description} for workflow {workflow_id}: {e}")
            return False
        return True

    try:
        cluster_workflow_id = _get_dask_cluster_workflow_id(workflow_id)
    except Exception as e:
        errors.append(f"Error reading Dask cluster for workflow {workflow_id}: {e}")
        owned = cluster_deleted = False
    else:
        # A cluster of this name without the workflow label is not ours.
        owned = cluster_workflow_id in (None, workflow_id)
        if cluster_workflow_id is None:
            cluster_deleted = True
        elif owned:
            cluster_deleted = attempt("deleting Dask cluster", _delete_dask_cluster)
        else:
            cluster_deleted = True
            owner = (
                f"workflow {cluster_workflow_id}"
                if cluster_workflow_id
                else "no workflow"
            )
            logging.warning(
                f"Dask cluster for workflow {workflow_id} belongs to {owner}, "
                "leaving its resources alone."
            )

    if cluster_deleted:
        attempt("deleting Dask network policy", _delete_unattached_dask_network_policy)
    if owned and DASK_AUTOSCALER_ENABLED:
        attempt("deleting Dask autoscaler", _delete_dask_autoscaler)
    if owned and (TRAEFIK_ENABLED or TRAEFIK_EXTERNAL):
        attempt("deleting Dask dashboard ingress", delete_dask_dashboard_ingress)
    attempt(
        "updating Dask Service model status in database", _mark_dask_service_deleted
    )

    # Raise collected errors if any
    if errors:
        logging.error("Errors occurred during resource deletion:\n" + "\n".join(errors))
        raise RuntimeError(
            "Errors occurred during resource deletion:\n" + "\n".join(errors)
        )


def _get_dask_cluster_workflow_id(workflow_id):
    """Return the workflow UUID label of the Dask cluster named after a workflow.

    :return: The label value, an empty string for a cluster without the label,
        or None if no Dask cluster of this name exists.
    """
    try:
        cluster = current_k8s_custom_objects_api_client.get_namespaced_custom_object(
            group="kubernetes.dask.org",
            version="v1",
            plural="daskclusters",
            namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE,
            name=get_dask_component_name(workflow_id, "cluster"),
        )
    except ApiException as error:
        if error.status == 404:
            return None
        raise
    labels = (cluster.get("metadata") or {}).get("labels") or {}
    return labels.get(WORKFLOW_UUID_LABEL, "")


def _ignore_absent(delete, *args, **kwargs):
    """Delete a Kubernetes object, counting an absent object as deleted."""
    try:
        delete(*args, **kwargs)
    except ApiException as error:
        if error.status != 404:
            raise


def _delete_dask_cluster(workflow_id):
    """Delete the Dask cluster of a workflow."""
    _ignore_absent(
        current_k8s_custom_objects_api_client.delete_namespaced_custom_object,
        group="kubernetes.dask.org",
        version="v1",
        plural="daskclusters",
        namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE,
        name=get_dask_component_name(workflow_id, "cluster"),
    )
    logging.info(f"Dask cluster for workflow {workflow_id} deleted successfully.")


def _delete_dask_autoscaler(workflow_id):
    """Delete the Dask autoscaler of a workflow."""
    _ignore_absent(
        current_k8s_custom_objects_api_client.delete_namespaced_custom_object,
        group="kubernetes.dask.org",
        version="v1",
        plural="daskautoscalers",
        namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE,
        name=get_dask_component_name(workflow_id, "autoscaler"),
    )
    logging.info(f"Dask autoscaler for workflow {workflow_id} deleted successfully.")


def _mark_dask_service_deleted(workflow_id):
    """Mark the Dask service of a workflow as deleted in the database."""
    dask_service = (
        Session.query(Service)
        .join(WorkflowService, WorkflowService.service_id == Service.id_)
        .filter(
            Service.name
            == get_dask_component_name(workflow_id, "database_model_service"),
            WorkflowService.workflow_id == workflow_id,
        )
        .one_or_none()
    )
    if dask_service:
        dask_service.status = ServiceStatus.deleted
        Session.object_session(dask_service).commit()
        logging.info(
            f"Dask service model for workflow {workflow_id} status updated to 'deleted' in database."
        )


def _delete_unattached_dask_network_policy(workflow_id):
    """Delete the network policy of a Dask cluster if it is not attached to it.

    An attached policy is deleted together with its cluster. A policy that
    could not be attached is deleted here, which needs the permission to
    delete network policies; without it, the policy is left behind.
    """
    policy_name = get_dask_network_policy_name(workflow_id)
    try:
        policy = current_k8s_networking_api_client.read_namespaced_network_policy(
            name=policy_name, namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE
        )
        if policy.metadata.owner_references:
            return
        current_k8s_networking_api_client.delete_namespaced_network_policy(
            name=policy_name, namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE
        )
    except ApiException as error:
        if error.status == 404:
            return
        if error.status == 403:
            logging.warning(
                f"Network policy {policy_name} is left behind, as REANA may not "
                "delete network policies."
            )
            return
        raise


def create_dask_dashboard_ingress(workflow_id, user_id):
    """Create K8S Ingress object for Dask dashboard."""
    # Define the middleware spec
    middleware_spec = {
        "apiVersion": "traefik.io/v1alpha1",
        "kind": "Middleware",
        "metadata": {
            "name": get_dask_component_name(
                workflow_id, "dashboard_ingress_middleware"
            ),
            "labels": runtime_labels("dask", workflow_id, user_id),
            "namespace": REANA_RUNTIME_KUBERNETES_NAMESPACE,
        },
        "spec": {
            "replacePathRegex": {
                "regex": f"/{workflow_id}/dashboard/*",
                "replacement": "/$1",
            }
        },
    }

    middlewares_key = "traefik.ingress.kubernetes.io/router.middlewares"
    dashboard_middleware_ref = (
        f"{REANA_RUNTIME_KUBERNETES_NAMESPACE}-"
        f"{get_dask_component_name(workflow_id, 'dashboard_ingress_middleware')}"
        "@kubernetescrd"
    )
    # Append to, rather than replace, any router.middlewares REANA_INGRESS_ANNOTATIONS
    # already carries (e.g. an administrator-configured one, or the auth-rework
    # Referrer-Policy middleware the chart now sets by default): a dict literal
    # would otherwise silently discard it for this ingress alone.
    dashboard_annotations = dict(REANA_INGRESS_ANNOTATIONS)
    existing_middlewares = dashboard_annotations.get(middlewares_key)
    dashboard_annotations[middlewares_key] = (
        f"{existing_middlewares},{dashboard_middleware_ref}"
        if existing_middlewares
        else dashboard_middleware_ref
    )

    ingress = client.V1Ingress(
        api_version="networking.k8s.io/v1",
        kind="Ingress",
        metadata=client.V1ObjectMeta(
            name=get_dask_component_name(workflow_id, "dashboard_ingress"),
            annotations=dashboard_annotations,
            labels=runtime_labels("dask", workflow_id, user_id),
        ),
        spec=client.V1IngressSpec(
            rules=[
                client.V1IngressRule(
                    host=REANA_INGRESS_HOST,
                    http=client.V1HTTPIngressRuleValue(
                        paths=[
                            client.V1HTTPIngressPath(
                                path=f"/{workflow_id}/dashboard",
                                path_type="Prefix",
                                backend=client.V1IngressBackend(
                                    service=client.V1IngressServiceBackend(
                                        name=get_dask_component_name(
                                            workflow_id, "dashboard_service"
                                        ),
                                        port=client.V1ServiceBackendPort(number=8787),
                                    )
                                ),
                            )
                        ]
                    ),
                )
            ]
        ),
    )
    if REANA_INGRESS_CLASS_NAME:
        ingress.spec.ingress_class_name = REANA_INGRESS_CLASS_NAME

    # Create middleware for ingress
    current_k8s_custom_objects_api_client.create_namespaced_custom_object(
        group="traefik.io",
        version="v1alpha1",
        namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE,
        plural="middlewares",
        body=middleware_spec,
    )
    # Create the ingress resource
    current_k8s_networking_api_client.create_namespaced_ingress(
        namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE, body=ingress
    )


def delete_dask_dashboard_ingress(workflow_id):
    """Delete K8S Ingress Object for Dask dashboard."""
    errors = []  # Collect errors during deletion attempts
    try:
        _ignore_absent(
            current_k8s_networking_api_client.delete_namespaced_ingress,
            get_dask_component_name(workflow_id, "dashboard_ingress"),
            namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE,
            body=client.V1DeleteOptions(),
        )
    except Exception as e:
        errors.append(
            f"Error deleting Dask dashboard ingress for workflow {workflow_id}: {e}"
        )

    try:
        _ignore_absent(
            current_k8s_custom_objects_api_client.delete_namespaced_custom_object,
            group="traefik.io",
            version="v1alpha1",
            namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE,
            plural="middlewares",
            name=get_dask_component_name(workflow_id, "dashboard_ingress_middleware"),
        )
    except Exception as e:
        errors.append(
            f"Error deleting Dask dashboard ingress middleware for workflow {workflow_id}: {e}"
        )

    # Raise collected errors if any
    if errors:
        raise RuntimeError("\n".join(errors))
