# This file is part of REANA.
# Copyright (C) 2019, 2020, 2021, 2022, 2023, 2024, 2025, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""Workflow run manager interface."""

import base64
import copy
import json
import logging
import os
import secrets
import shlex
from typing import List, Optional

from flask import current_app
from kubernetes import client
from kubernetes.client.models.v1_delete_options import V1DeleteOptions
from kubernetes.client.rest import ApiException
from reana_commons.config import (
    MQ_CONNECTION_STRING,
    K8S_CERN_EOS_AVAILABLE,
    K8S_USE_SECURITY_CONTEXT,
    WORKFLOW_RUNTIME_GROUP_NAME,
    REANA_COMPONENT_NAMING_SCHEME,
    REANA_COMPONENT_PREFIX,
    REANA_INFRASTRUCTURE_KUBERNETES_NAMESPACE,
    REANA_JOB_HOSTPATH_MOUNTS,
    REANA_JOB_CONTROLLER_CONNECTION_CHECK_SLEEP,
    REANA_RUNTIME_KUBERNETES_KEEP_ALIVE_JOBS_WITH_STATUSES,
    REANA_RUNTIME_KUBERNETES_NAMESPACE,
    REANA_RUNTIME_BATCH_KUBERNETES_NODE_LABEL,
    REANA_RUNTIME_JOBS_KUBERNETES_NODE_LABEL,
    REANA_RUNTIME_KUBERNETES_SERVICEACCOUNT_NAME,
    REANA_STORAGE_BACKEND,
    WORKFLOW_RUNTIME_USER_GID,
    WORKFLOW_RUNTIME_USER_NAME,
    WORKFLOW_RUNTIME_USER_UID,
    WORKSPACE_PATHS,
)
from reana_commons.k8s.api_client import current_k8s_batchv1_api_client
from reana_commons.k8s.secrets import UserSecretsStore
from reana_commons.k8s.volumes import (
    create_cvmfs_persistent_volume_claim,
    get_workspace_volume,
)
from reana_commons.utils import (
    build_unique_component_name,
    format_cmd,
    get_dask_component_name,
)
from reana_db.config import SQLALCHEMY_DATABASE_URI
from reana_db.database import Session
from reana_db.models import (
    InteractiveSession,
    InteractiveSessionType,
    Job,
    JobStatus,
    RunStatus,
)
from reana_db.utils import lock_workflow

from reana_workflow_controller.labels import runtime_labels
from reana_workflow_controller.errors import (
    REANAInteractiveSessionError,
    REANAWorkflowStatusError,
    ReservedEnvironmentVariableError,
)

from reana_workflow_controller.dask import (
    DaskResourceManager,
    delete_dask_cluster,
    requires_dask,
)

from reana_workflow_controller.k8s import (
    build_interactive_k8s_objects,
    delete_k8s_ingress_object,
    delete_k8s_objects_if_exist,
    get_compatible_kerberos_k8s_config,
    get_scratch_volume,
    instantiate_chained_k8s_objects,
    limit_credential_cache_volumes,
)

from reana_workflow_controller.config import (  # isort:skip
    CONTAINER_IMAGE_ALIAS_PREFIXES,
    IMAGE_PULL_SECRETS,
    JOB_CONTROLLER_CONTAINER_PORT,
    JOB_CONTROLLER_ENV_VARS,
    JOB_CONTROLLER_SHUTDOWN_ENDPOINT,
    KUBERNETES_REQUEST_CONNECT_TIMEOUT,
    KUBERNETES_REQUEST_READ_TIMEOUT,
    REANA_INTERACTIVE_SESSIONS_DEFAULT_IMAGES,
    REANA_INTERACTIVE_SESSIONS_ENVIRONMENTS,
    REANA_INTERACTIVE_SESSIONS_RECOMMENDED_IMAGES,
    REANA_RUNTIME_BATCH_TERMINATION_GRACE_PERIOD,
    REANA_KUBERNETES_JOBS_CPU_REQUEST,
    REANA_KUBERNETES_JOBS_CPU_LIMIT,
    REANA_KUBERNETES_JOBS_MEMORY_REQUEST,
    REANA_KUBERNETES_JOBS_MEMORY_LIMIT,
    REANA_KUBERNETES_JOBS_TIMEOUT_LIMIT,
    REANA_KUBERNETES_JOBS_MAX_USER_CPU_REQUEST,
    REANA_KUBERNETES_JOBS_MAX_USER_CPU_LIMIT,
    REANA_KUBERNETES_JOBS_MAX_USER_MEMORY_REQUEST,
    REANA_KUBERNETES_JOBS_MAX_USER_MEMORY_LIMIT,
    REANA_KUBERNETES_JOBS_MAX_USER_TIMEOUT_LIMIT,
    REANA_KUBERNETES_JOBS_MIN_USER_UID,
    REANA_KUBERNETES_JOBS_READ_ONLY_ROOT_FILESYSTEM,
    REANA_KUBERNETES_JOBS_SCRATCH_VOLUME_SIZE_LIMIT,
    REANA_RUNTIME_FS_GROUP_CHANGE_POLICY,
    REANA_WORKFLOW_ENGINE_IMAGE_CWL,
    REANA_WORKFLOW_ENGINE_IMAGE_SERIAL,
    REANA_WORKFLOW_ENGINE_IMAGE_SNAKEMAKE,
    REANA_WORKFLOW_ENGINE_IMAGE_YADAGE,
    RUNTIME_NAME_PATTERN,
    WORKFLOW_ENGINE_COMMON_ENV_VARS,
    DEBUG_ENV_VARS,
    WORKFLOW_ENGINE_CWL_ENV_VARS,
    WORKFLOW_ENGINE_SERIAL_ENV_VARS,
    WORKFLOW_ENGINE_SNAKEMAKE_ENV_VARS,
    WORKFLOW_ENGINE_YADAGE_ENV_VARS,
    REANA_DASK_CLUSTER_DEFAULT_NUMBER_OF_WORKERS,
    REANA_DASK_CLUSTER_DEFAULT_SINGLE_WORKER_MEMORY,
    REANA_DASK_CLUSTER_DEFAULT_SINGLE_WORKER_THREADS,
    KUEUE_ENABLED,
    KUEUE_LOCAL_QUEUE_NAME,
)

NSS_WRAPPER_VOLUME_NAME = "nss-wrapper"
NSS_WRAPPER_MOUNT_PATH = "/var/run/nss_wrapper"
NSS_WRAPPER_PASSWD_PATH = f"{NSS_WRAPPER_MOUNT_PATH}/passwd"
NSS_WRAPPER_GROUP_PATH = f"{NSS_WRAPPER_MOUNT_PATH}/group"
LOGGER = logging.getLogger(__name__)

DELETED_WORKFLOW_SESSION_ERROR = (
    "Interactive session can't be opened from a deleted workflow"
)
"""Error message of an interactive session opened from a deleted workflow."""


def _restricted_security_context(uid: int, gid: int) -> client.V1SecurityContext:
    """Return a PSA-restricted container security context."""
    return client.V1SecurityContext(
        run_as_group=int(gid),
        run_as_user=int(uid),
        run_as_non_root=True,
        allow_privilege_escalation=False,
        capabilities=client.V1Capabilities(drop=["ALL"]),
        seccomp_profile=client.V1SeccompProfile(type="RuntimeDefault"),
    )


JOB_CONTROLLER_USER_SECRET_ENV_ALLOW_LIST = frozenset(
    {
        "CERN_KEYTAB",
        "HELMHOLTZ_TOP",
        "RUCIO_AUTH_HOST",
        "RUCIO_RUCIO_HOST",
        "RUCIO_USERNAME",
        "VOMSPROXY_FILE",
        "VONAME",
    }
)
"""User environment secrets that the job-controller sidecar itself consumes.

Every other user secret stays out of the sidecar process environment. User
jobs still receive all secrets, because the job controller builds their
specification from the secret store and not from its own environment.
``CERN_USER`` is not in this list, because the controller sets it itself.
"""


def _filter_job_controller_user_secrets(env_secrets, managed_env_vars):
    """Keep only the user env secrets that the job controller consumes."""
    managed_names = {env_var["name"] for env_var in managed_env_vars}
    return [
        env_secret
        for env_secret in env_secrets
        if env_secret["name"] in JOB_CONTROLLER_USER_SECRET_ENV_ALLOW_LIST
        and env_secret["name"] not in managed_names
    ]


INVALID_CERN_USER_MESSAGE = (
    "The CERN_USER secret is not a valid user name, so the job controller uses "
    "the default user name '{}' instead. Kerberos authentication may fail. A "
    "valid user name has 1 to 32 characters, starts with an ASCII letter or an "
    "underscore, and contains only ASCII letters, digits, underscores, dots and "
    "hyphens. For example, use 'alice' and not 'alice@cern.ch'."
).format(WORKFLOW_RUNTIME_USER_NAME)
"""Workflow log message for a ``CERN_USER`` secret that is not accepted."""


def _get_runtime_user_name(user_secrets, workflow):
    """Return the runtime user name, from a valid ``CERN_USER`` secret if set.

    An invalid secret is reported in the workflow logs, without its value.
    """
    user_secret = user_secrets.get_secret("CERN_USER")
    if not user_secret:
        return WORKFLOW_RUNTIME_USER_NAME
    user_name = user_secret.value_str
    if not RUNTIME_NAME_PATTERN.fullmatch(user_name):
        LOGGER.warning(
            "Ignoring the CERN_USER secret because it is not a valid user name."
        )
        workflow.logs = (workflow.logs or "") + INVALID_CERN_USER_MESSAGE + "\n"
        return WORKFLOW_RUNTIME_USER_NAME
    return user_name


def _filter_job_controller_env_var_collisions(existing_env_vars, additional_env_vars):
    """Drop operator-supplied env vars that collide with controller-managed ones."""
    authoritative_names = {env_var["name"] for env_var in existing_env_vars}
    filtered_env_vars = []
    for env_var in additional_env_vars:
        env_name = env_var["name"]
        if env_name in authoritative_names:
            LOGGER.warning(
                "Ignoring operator-supplied job-controller env var %s because "
                "the workflow-controller-managed value is authoritative.",
                env_name,
            )
            continue
        filtered_env_vars.append(env_var)
    return filtered_env_vars


def _container_image_aliases(
    image: str, prefixes=CONTAINER_IMAGE_ALIAS_PREFIXES
) -> List[str]:
    """Return possible aliases for a docker image reference.

    Aliases are obtained by adding/removing default prefixes like "docker.io/".
    Some of the returned aliases might not be valid docker image references,
    in particular when adding default prefixes to references that are already
    fully qualified.

    Example: the returned aliases for `docker.io/library/ubuntu:24.04` are:
      - `docker.io/library/ubuntu:24.04`
      - `library/ubuntu:24.04`
      - `ubuntu:24.04`
      - `library/docker.io/library/ubuntu:24.04` (not valid)
    """
    aliases = [image]
    for prefix in prefixes:
        if image.startswith(prefix):
            # remove prefix
            aliases.append(image[len(prefix) :])
        else:
            # add prefix
            aliases.append(prefix + image)
    return aliases


def _validate_interactive_session_image(type_: str, user_image: Optional[str]) -> str:
    if type_ not in REANA_INTERACTIVE_SESSIONS_ENVIRONMENTS:
        raise REANAInteractiveSessionError(
            f"Missing environment configuration for {type_}."
        )

    config = REANA_INTERACTIVE_SESSIONS_ENVIRONMENTS[type_]
    # recommended_images can be empty
    recommended_images = REANA_INTERACTIVE_SESSIONS_RECOMMENDED_IMAGES[type_]
    # default_image can be `None`
    default_image = REANA_INTERACTIVE_SESSIONS_DEFAULT_IMAGES[type_]
    image = user_image or default_image

    if not image:
        raise REANAInteractiveSessionError("Container image must be specified.")

    if not config["allow_custom"]:
        # check if one of the aliases is in the recommended list
        aliases = _container_image_aliases(image)
        # normally only one alias should match, unless multiple aliases of the same
        # image are present in the recommended list
        allowed_alias = next(
            (alias for alias in aliases if alias in recommended_images), None
        )
        if not allowed_alias:
            raise REANAInteractiveSessionError(
                f"Custom container image {image} is not allowed."
            )
        return allowed_alias
    else:
        return image


def _quote_engine_argument(value):
    """Quote a value for the workflow engine command.

    Paths can contain spaces, quotes or other special characters. The command
    runs in a shell, so the value is shell-quoted, and Kubernetes expands
    ``$(VAR)`` references and ``$$`` in container arguments before the shell
    runs, so dollar signs are doubled.
    """
    return shlex.quote(value).replace("$", "$$")


def _pre_stop_hook_timeout(grace_period):
    """Return the timeout of the job controller's pre-stop hook.

    The kubelet starts the termination grace period before running the hook,
    so the hook times out earlier, to give Kubernetes time to record the
    failure. Keep 10 seconds of headroom, or half of a shorter grace period.
    Below 2 seconds, use half a second. (With no grace period at all,
    Kubernetes does not run the hook.)
    """
    grace_period = int(grace_period)
    if grace_period < 2:
        return 0.5
    return max(1, grace_period - min(10, grace_period // 2))


def _is_rejected_request(error):
    """Return whether Kubernetes rejected a request, leaving everything as it was.

    A conflict means that the object exists already, while a timeout, a server
    error or a lost response leaves open whether the request took effect.
    """
    return (
        isinstance(error, ApiException)
        and isinstance(error.status, int)
        and 400 <= error.status < 500
        and error.status not in (408, 409)
    )


class WorkflowRunManager:
    """Interface which specifies how to manage workflow runs."""

    if os.getenv("FLASK_DEBUG", "").lower() in ("1", "true"):
        WORKFLOW_ENGINE_COMMON_ENV_VARS.extend(DEBUG_ENV_VARS)

    engine_mapping = {
        "cwl": {
            "image": "{}".format(REANA_WORKFLOW_ENGINE_IMAGE_CWL),
            "command": (
                "run-cwl-workflow "
                "--workflow-uuid {id} "
                "--workflow-workspace {workspace} "
                "--workflow-json '{workflow_json}' "
                "--workflow-file {workflow_file} "
                "--workflow-parameters '{parameters}' "
                "--operational-options '{options}' "
            ),
            "environment_variables": WORKFLOW_ENGINE_COMMON_ENV_VARS
            + WORKFLOW_ENGINE_CWL_ENV_VARS,
        },
        "yadage": {
            "image": "{}".format(REANA_WORKFLOW_ENGINE_IMAGE_YADAGE),
            "command": (
                "run-yadage-workflow "
                "--workflow-uuid {id} "
                "--workflow-workspace {workspace} "
                "--workflow-json '{workflow_json}' "
                "--workflow-file {workflow_file} "
                "--workflow-parameters '{parameters}' "
                "--operational-options '{options}' "
            ),
            "environment_variables": WORKFLOW_ENGINE_COMMON_ENV_VARS
            + WORKFLOW_ENGINE_YADAGE_ENV_VARS,
        },
        "serial": {
            "image": "{}".format(REANA_WORKFLOW_ENGINE_IMAGE_SERIAL),
            "command": (
                "run-serial-workflow "
                "--workflow-uuid {id} "
                "--workflow-workspace {workspace} "
                "--workflow-json '{workflow_json}' "
                "--workflow-parameters '{parameters}' "
                "--operational-options '{options}' "
            ),
            "environment_variables": WORKFLOW_ENGINE_COMMON_ENV_VARS
            + WORKFLOW_ENGINE_SERIAL_ENV_VARS,
        },
        "snakemake": {
            "image": "{}".format(REANA_WORKFLOW_ENGINE_IMAGE_SNAKEMAKE),
            "command": (
                "run-snakemake-workflow "
                "--workflow-uuid {id} "
                "--workflow-workspace {workspace} "
                "--workflow-file {workflow_file} "
                "--workflow-parameters '{parameters}' "
                "--operational-options '{options}' "
            ),
            "environment_variables": WORKFLOW_ENGINE_COMMON_ENV_VARS
            + WORKFLOW_ENGINE_SNAKEMAKE_ENV_VARS,
        },
    }
    """Mapping between engines and their basis configuration."""

    def __init__(self, workflow):
        """Initialise a WorkflowRunManager.

        :param workflow: An instance of :class:`reana_db.models.Workflow`.
        """
        self.workflow = workflow

    def _workflow_run_name_generator(self, mode):
        """Generate the name to be given to a workflow run.

        :param mode: Mode in which the workflow runs: ``workflow`` or
            ``session``.
        """
        return build_unique_component_name(f"run-{mode}", self.workflow.id_)

    def _generate_interactive_workflow_path(self):
        """Generate the path to access the interactive workflow."""
        return "/{}".format(self.workflow.id_)

    def _get_merged_workflow_input_parameters(self, overwrite=None):
        """Return workflow input parameters merged with live ones, if given."""
        overwrite = overwrite or {}
        input_parameters = dict(self.workflow.get_input_parameters(), **overwrite)
        if self.workflow.input_parameters:
            input_parameters = dict(input_parameters, **self.workflow.input_parameters)
        return input_parameters

    def _get_merged_workflow_operational_options(self, overwrite=None):
        """Return workflow input parameters merged with live ones, if given."""
        overwrite = overwrite or {}
        return dict(self.workflow.operational_options, **overwrite)

    def start_batch_workflow_run(
        self, overwrite_input_params=None, overwrite_operational_options=None
    ):
        """Start a batch workflow run."""
        raise NotImplementedError("")

    def start_interactive_session(self):
        """Start an interactive workflow run."""
        raise NotImplementedError("")

    def stop_batch_workflow_run(self):
        """Stop a batch workflow run."""
        raise NotImplementedError("")

    def _workflow_engine_image(self):
        """Return the correct image for the current workflow type."""
        return WorkflowRunManager.engine_mapping[self.workflow.type_]["image"]

    def _workflow_engine_command(
        self, overwrite_input_parameters=None, overwrite_operational_options=None
    ):
        """Return the command to be run for a given workflow engine."""
        workflow_file = self.workflow.reana_specification.get("workflow").get("file")
        return WorkflowRunManager.engine_mapping[self.workflow.type_]["command"].format(
            id=self.workflow.id_,
            workspace=_quote_engine_argument(self.workflow.workspace_path),
            workflow_json=base64.standard_b64encode(
                json.dumps(self.workflow.get_specification()).encode()
            ),
            workflow_file=_quote_engine_argument(workflow_file or ""),
            parameters=base64.standard_b64encode(
                json.dumps(
                    self._get_merged_workflow_input_parameters(
                        overwrite=overwrite_input_parameters
                    )
                ).encode()
            ),
            options=base64.standard_b64encode(
                json.dumps(
                    self._get_merged_workflow_operational_options(
                        overwrite=overwrite_operational_options
                    )
                ).encode()
            ),
        )

    def retrieve_required_cvmfs_repos(self):
        """Build the list of needed CVMFS repos."""
        required_resources = self.workflow.reana_specification["workflow"].get(
            "resources", {}
        )
        return required_resources.get("cvmfs", [])

    def _workflow_engine_env_vars(self):
        """Return necessary environment variables for the workflow engine."""
        env_vars = copy.deepcopy(
            WorkflowRunManager.engine_mapping[self.workflow.type_][
                "environment_variables"
            ]
        )
        env_vars.extend(
            [
                {"name": "REANA_USER_ID", "value": str(self.workflow.owner_id)},
                {
                    "name": "REANA_WORKFLOW_KERBEROS",
                    "value": str(self.requires_kerberos()),
                },
            ]
        )

        cvmfs_volumes = self.retrieve_required_cvmfs_repos()
        if cvmfs_volumes:
            env_vars.append(
                {
                    "name": "REANA_MOUNT_CVMFS",
                    "value": str(cvmfs_volumes),
                }
            )

        return env_vars

    def get_workflow_running_jobs(self):
        """Get all running jobs of a workflow.

        :return: A list of :class:`reana_db.models.Job` instances.
        """
        session = Session.object_session(self.workflow)
        rows = session.query(Job).filter_by(
            workflow_uuid=str(self.workflow.id_), status=JobStatus.running
        )
        return rows.all()

    def get_workflow_running_jobs_as_backend_ids(self):
        """Get all running jobs of a workflow as backend job IDs."""
        return [j.backend_job_id for j in self.get_workflow_running_jobs()]

    def requires_kerberos(self) -> bool:
        """Check whether Kerberos is necessary to run the workflow engine."""
        return (
            self.workflow.reana_specification["workflow"]
            .get("resources", {})
            .get("kerberos", False)
        )

    def requires_voms_proxy(self) -> bool:
        """Check whether Voms_proxy is necessary to run the workflow engine."""
        return (
            self.workflow.reana_specification["workflow"]
            .get("resources", {})
            .get("voms_proxy", False)
        )

    def requires_rucio(self) -> bool:
        """Check whether Rucio is necessary to run the workflow engine."""
        return (
            self.workflow.reana_specification["workflow"]
            .get("resources", {})
            .get("rucio", False)
        )


def _add_read_only_root_filesystem(container: client.V1Container) -> List[dict]:
    """Make the root filesystem of the workflow engine container read-only.

    With a read-only root filesystem the workflow engine cannot write to the
    scratch and cache paths baked into its image (e.g. Snakemake's
    ``XDG_CACHE_HOME=/.cache``). Mount ephemeral ``emptyDir`` volumes at
    ``/tmp`` and ``/.cache`` so the engines keep working without any writable
    surface that persists or escapes onto the workspace volume.

    :param container: Workflow engine container to change in place.
    :returns: Scratch volumes that have to be added to the pod.
    """
    if container.security_context is None:
        container.security_context = client.V1SecurityContext()
    container.security_context.read_only_root_filesystem = True

    scratch_volumes = []
    for scratch_name, scratch_path in (
        ("reana-engine-tmp", "/tmp"),
        ("reana-engine-cache", "/.cache"),
    ):
        container.volume_mounts.append(
            {"name": scratch_name, "mountPath": scratch_path}
        )
        scratch_volumes.append(get_scratch_volume(scratch_name))
    return scratch_volumes


class KubernetesWorkflowRunManager(WorkflowRunManager):
    """Implementation of WorkflowRunManager for Kubernetes."""

    def start_batch_workflow_run(
        self, overwrite_input_params=None, overwrite_operational_options=None
    ):
        """Start a batch workflow run.

        :param overwrite_input_params: Dictionary with parameters to be
            overwritten or added to the current workflow run.
        :param type: Dict
        :param overwrite_operational_options: Dictionary with operational
            options to be overwritten or added to the current workflow run.
        :param type: Dict
        """
        workflow_run_name = self._workflow_run_name_generator("batch")
        job = self._create_job_spec(
            workflow_run_name,
            overwrite_input_parameters=overwrite_input_params,
            overwrite_operational_options=overwrite_operational_options,
        )

        dask_created = False
        try:
            # Create the shared PVC needed for CVMFS repos first, so that only
            # the job remains to be created once the Dask cluster exists.
            if self.retrieve_required_cvmfs_repos():
                create_cvmfs_persistent_volume_claim()

            if requires_dask(self.workflow):
                dask_created = DaskResourceManager(
                    workflow_id=self.workflow.id_,
                    workflow_spec=self.workflow.reana_specification["workflow"],
                    workflow_workspace=self.workflow.workspace_path,
                    user_id=self.workflow.owner_id,
                    num_of_workers=self.workflow.reana_specification["workflow"]
                    .get("resources", {})
                    .get("dask", {})
                    .get(
                        "number_of_workers",
                        REANA_DASK_CLUSTER_DEFAULT_NUMBER_OF_WORKERS,
                    ),
                    single_worker_memory=self.workflow.reana_specification["workflow"]
                    .get("resources", {})
                    .get("dask", {})
                    .get(
                        "single_worker_memory",
                        REANA_DASK_CLUSTER_DEFAULT_SINGLE_WORKER_MEMORY,
                    ),
                    num_of_threads=self.workflow.reana_specification["workflow"]
                    .get("resources", {})
                    .get("dask", {})
                    .get(
                        "single_worker_threads",
                        REANA_DASK_CLUSTER_DEFAULT_SINGLE_WORKER_THREADS,
                    ),
                    kerberos=self.requires_kerberos(),
                    voms_proxy=self.requires_voms_proxy(),
                    rucio=self.requires_rucio(),
                ).create_dask_resources()

            current_k8s_batchv1_api_client.create_namespaced_job(
                namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE, body=job
            )

        except Exception as e:
            msg = "Workflow engine/job controller pod " "creation failed {}".format(e)
            logging.error(msg, exc_info=True)
            # Delete the Dask resources created here when Kubernetes rejected
            # the job and no job exists that could need them. Keep them when
            # the outcome of the job creation is unknown, as the job may still
            # appear: a retried start reuses them, and the failure that the
            # scheduler reports when it gives up removes them, as does a
            # deletion of the workflow.
            if (
                dask_created
                and _is_rejected_request(e)
                and not self._job_may_exist(workflow_run_name)
            ):
                try:
                    delete_dask_cluster(self.workflow.id_, self.workflow.owner_id)
                except Exception:
                    logging.exception(
                        "Could not delete the Dask resources of workflow "
                        f"{self.workflow.id_}."
                    )
            raise

    def _job_may_exist(self, job_name):
        """Return whether a job may exist after Kubernetes rejected its creation.

        A rejected creation leaves in place a job that exists already, such as
        one that an earlier start created.
        """
        try:
            current_k8s_batchv1_api_client.read_namespaced_job(
                name=job_name,
                namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE,
                _request_timeout=(
                    KUBERNETES_REQUEST_CONNECT_TIMEOUT,
                    KUBERNETES_REQUEST_READ_TIMEOUT,
                ),
            )
        except ApiException as error:
            if error.status == 404:
                return False
            logging.exception(f"Could not check whether job {job_name} exists.")
        except Exception:
            logging.exception(f"Could not check whether job {job_name} exists.")
        return True

    def start_interactive_session(self, interactive_session_type, image=None, **kwargs):
        """Start an interactive workflow run.

        :param interactive_session_type: One of the available interactive
            session types.
        :param image: Docker image to use for the interactive session.
        :return: Relative path to access the interactive session.
        """
        if interactive_session_type not in InteractiveSessionType.__members__:
            raise REANAInteractiveSessionError(
                f"Interactive type {interactive_session_type} does not exist."
            )

        validated_image = _validate_interactive_session_image(
            interactive_session_type, image
        )

        action_completed = True
        kubernetes_objects = None
        try:
            access_path = self._generate_interactive_workflow_path()
            workflow_run_name = self._workflow_run_name_generator("session")
            # Random per-session secret used as the notebook access token,
            # so that no user credential ever reaches the runtime layer.
            session_secret = secrets.token_urlsafe(32)
            kubernetes_objects = build_interactive_k8s_objects[
                interactive_session_type
            ](
                workflow_run_name,
                self.workflow.workspace_path,
                access_path,
                validated_image,
                session_secret=session_secret,
                cvmfs_repos=self.retrieve_required_cvmfs_repos(),
                owner_id=self.workflow.owner_id,
                workflow_id=self.workflow.id_,
                **kwargs,
            )

            # Create PVC needed for CVMFS repos
            if self.retrieve_required_cvmfs_repos():
                create_cvmfs_persistent_volume_claim()

            instantiate_chained_k8s_objects(
                kubernetes_objects, REANA_RUNTIME_KUBERNETES_NAMESPACE
            )

            # Record the session only if the workflow was not deleted meanwhile,
            # for example by reana-server after a failed request.
            if lock_workflow(self.workflow).status == RunStatus.deleted:
                raise REANAWorkflowStatusError(DELETED_WORKFLOW_SESSION_ERROR)

            # Save interactive session to the database
            int_session = InteractiveSession(
                name=workflow_run_name,
                path=access_path,
                type_=interactive_session_type,
                owner_id=self.workflow.owner_id,
                session_secret=session_secret,
            )
            self.workflow.sessions.append(int_session)
            current_db_sessions = Session.object_session(self.workflow)
            current_db_sessions.add(self.workflow)
            current_db_sessions.commit()

            return access_path

        except KeyError:
            action_completed = False
            raise REANAInteractiveSessionError(
                "Unsupported interactive session type {}.".format(
                    interactive_session_type
                )
            )
        except ApiException as api_exception:
            action_completed = False
            raise REANAInteractiveSessionError(
                "Connection to Kubernetes has failed:\n{}".format(api_exception)
            )
        except (ReservedEnvironmentVariableError, REANAWorkflowStatusError):
            # A user-input error (reserved secret name) or a deleted workflow,
            # not a server/infra fault -- re-raised as-is so the REST layer can
            # still tell it apart from the generic wrapping below and map it to
            # 4xx.
            action_completed = False
            raise
        except Exception as e:
            action_completed = False
            raise REANAInteractiveSessionError(
                "Unkown error while starting interactive workflow run:\n{}".format(e)
            )
        finally:
            # Release the lock of the workflow before calling Kubernetes.
            if not action_completed:
                Session.rollback()
            if not action_completed and kubernetes_objects:
                try:
                    delete_k8s_objects_if_exist(
                        kubernetes_objects, REANA_RUNTIME_KUBERNETES_NAMESPACE
                    )
                except Exception:
                    # Never let a cleanup failure here replace the original
                    # exception already propagating out of this function --
                    # an exception raised inside `finally` silently discards
                    # whatever was being raised from the `except` clauses
                    # above, so the caller and logs would see only "could
                    # not delete Secret X" instead of the real root cause
                    # (e.g. a quota error). Log it and leave the orphaned
                    # object(s) for manual/administrative cleanup instead.
                    LOGGER.exception(
                        "Failed to roll back Kubernetes objects %s in "
                        "namespace %s after a failed interactive session "
                        "start; they may be orphaned.",
                        list(kubernetes_objects.keys()),
                        REANA_RUNTIME_KUBERNETES_NAMESPACE,
                    )

    def stop_interactive_session(self, interactive_session_id):
        """Stop an interactive workflow run."""
        int_session = (
            Session.query(InteractiveSession)
            .filter_by(id_=interactive_session_id)
            .first()
        )

        if not int_session:
            raise REANAInteractiveSessionError(
                "Interactive session for workflow {} does not exist.".format(
                    self.workflow.name
                )
            )
        action_completed = True
        try:
            delete_k8s_ingress_object(
                ingress_name=int_session.name,
                namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE,
            )
        except Exception as e:
            action_completed = False
            raise REANAInteractiveSessionError(
                "Unkown error while stopping interactive session:\n{}".format(e)
            )
        finally:
            if action_completed:
                # TODO: once multiple sessions will be supported instead of
                # deleting a session, its status should be changed to "stopped"
                # int_session.status = RunStatus.stopped
                current_db_sessions = Session.object_session(self.workflow)
                current_db_sessions.delete(int_session)
                current_db_sessions.commit()

    def _delete_k8s_job_quiet(self, job_name):
        """Delete a Kubernetes job.

        This method will not raise an exception if the deletion fails, but will
        only log the error.

        :param job_name: Name of the Kubernetes job to be deleted.
        :type job_name: str
        :return: True if the job was deleted successfully, False otherwise.
        """
        try:
            current_k8s_batchv1_api_client.delete_namespaced_job(
                job_name,
                REANA_RUNTIME_KUBERNETES_NAMESPACE,
                body=V1DeleteOptions(
                    grace_period_seconds=0, propagation_policy="Background"
                ),
            )
        except ApiException:
            logging.error(
                f"Error while trying to stop {self.workflow.id_}"
                f": Kubernetes job {job_name} could not be deleted.",
                exc_info=True,
            )
            return False
        return True

    def stop_batch_workflow_run(self):
        """Stop a batch workflow run along with all its dependent jobs."""
        workflow_run_name = self._workflow_run_name_generator("batch")
        self._delete_k8s_job_quiet(workflow_run_name)

    def _create_job_spec(
        self,
        name,
        command=None,
        image=None,
        env_vars=None,
        overwrite_input_parameters=None,
        overwrite_operational_options=None,
    ):
        """Instantiate a Kubernetes job.

        :param name: Name of the job.
        :param image: Docker image to use to run the job on.
        :param command: List of commands to run on the given job.
        :param env_vars: List of environment variables (dictionaries) to
            inject into the workflow engine container.
        :param interactive_session_type: One of the available interactive
            session types.
        :param overwrite_input_params: Dictionary with parameters to be
            overwritten or added to the current workflow run.
        :param type: Dict
        :param overwrite_operational_options: Dictionary with operational
            options to be overwritten or added to the current workflow run.
        :param type: Dict
        """
        image = image or self._workflow_engine_image()
        command = command or self._workflow_engine_command(
            overwrite_input_parameters=overwrite_input_parameters,
            overwrite_operational_options=overwrite_operational_options,
        )
        workflow_engine_env_vars = env_vars or self._workflow_engine_env_vars()
        owner_id = str(self.workflow.owner_id)
        command = format_cmd(command)
        workspace_mount, workspace_volume = get_workspace_volume(
            self.workflow.workspace_path
        )

        labels = runtime_labels("batch", self.workflow.id_, owner_id)

        if KUEUE_ENABLED:
            labels["kueue.x-k8s.io/queue-name"] = KUEUE_LOCAL_QUEUE_NAME

        workflow_metadata = client.V1ObjectMeta(
            name=name,
            labels=labels,
            namespace=REANA_RUNTIME_KUBERNETES_NAMESPACE,
        )

        user_secrets = UserSecretsStore.fetch(owner_id)
        kerberos = None
        if self.requires_kerberos():
            kerberos = get_compatible_kerberos_k8s_config(
                user_secrets,
                kubernetes_uid=WORKFLOW_RUNTIME_USER_UID,
            )
            limit_credential_cache_volumes(kerberos.volumes)

        job = client.V1Job()
        job.api_version = "batch/v1"
        job.kind = "Job"
        job.metadata = workflow_metadata
        spec = client.V1JobSpec(template=client.V1PodTemplateSpec())
        spec.template.metadata = workflow_metadata

        workflow_engine_container = client.V1Container(
            name=current_app.config["WORKFLOW_ENGINE_NAME"],
            image=image,
            image_pull_policy="IfNotPresent",
            env=[],
            volume_mounts=[],
            command=["/bin/bash", "-c"],
            args=command,
        )

        workflow_engine_env_vars.extend(
            [
                {
                    "name": "REANA_JOB_CONTROLLER_SERVICE_PORT_HTTP",
                    "value": str(current_app.config["JOB_CONTROLLER_CONTAINER_PORT"]),
                },
                {"name": "REANA_JOB_CONTROLLER_SERVICE_HOST", "value": "localhost"},
                {"name": "REANA_COMPONENT_PREFIX", "value": REANA_COMPONENT_PREFIX},
                {
                    "name": "REANA_COMPONENT_NAMING_SCHEME",
                    "value": REANA_COMPONENT_NAMING_SCHEME,
                },
                {
                    "name": "REANA_INFRASTRUCTURE_KUBERNETES_NAMESPACE",
                    "value": REANA_INFRASTRUCTURE_KUBERNETES_NAMESPACE,
                },
                {
                    "name": "REANA_RUNTIME_KUBERNETES_NAMESPACE",
                    "value": REANA_RUNTIME_KUBERNETES_NAMESPACE,
                },
                {
                    "name": "REANA_JOB_CONTROLLER_CONNECTION_CHECK_SLEEP",
                    "value": str(REANA_JOB_CONTROLLER_CONNECTION_CHECK_SLEEP),
                },
            ]
        )
        workflow_engine_container.env.extend(workflow_engine_env_vars)
        if K8S_USE_SECURITY_CONTEXT:
            workflow_engine_container.security_context = _restricted_security_context(
                WORKFLOW_RUNTIME_USER_UID,
                WORKFLOW_RUNTIME_USER_GID,
            )
        workflow_engine_container.volume_mounts = [workspace_mount]

        read_only_scratch_volumes = []
        if REANA_KUBERNETES_JOBS_READ_ONLY_ROOT_FILESYSTEM:
            read_only_scratch_volumes = _add_read_only_root_filesystem(
                workflow_engine_container
            )

        if kerberos:
            workflow_engine_container.volume_mounts += kerberos.volume_mounts
            workflow_engine_container.env += kerberos.env

        job_controller_env_secrets = user_secrets.get_env_secrets_as_k8s_spec()

        user = _get_runtime_user_name(user_secrets, self.workflow)

        job_controller_container = client.V1Container(
            name=current_app.config["JOB_CONTROLLER_NAME"],
            image=current_app.config["JOB_CONTROLLER_IMAGE"],
            image_pull_policy="IfNotPresent",
            env=[],
            volume_mounts=[],
            command=["/bin/bash", "-c"],
            args=self._create_job_controller_startup_cmd(),
            ports=[],
            # Make sure that all the jobs are stopped before the deletion of the run-batch pod
            lifecycle=client.V1Lifecycle(
                pre_stop=client.V1LifecycleHandler(
                    _exec=client.V1ExecAction(
                        command=[
                            "python3",
                            "-c",
                            (
                                # A purely local call must not honour a
                                # site-injected HTTP_PROXY/http_proxy env var
                                # (e.g. via components.reana_job_controller
                                # .environment) -- urllib.request.urlopen's
                                # default global opener would otherwise route
                                # this loopback shutdown request through the
                                # proxy, and a NO_PROXY entry covering
                                # 127.0.0.1 is not guaranteed. Build an
                                # opener with an explicit empty ProxyHandler
                                # to always bypass it. The timeout matches
                                # the pod's own termination grace period
                                # (previously a hardcoded 10s, which could
                                # cut off /shutdown before it finished
                                # stopping every job), minus some headroom,
                                # to give Kubernetes time to record a timeout
                                # before its own deadline. The hook fails when
                                # the job controller reports that it could
                                # not stop some jobs, or does not answer in
                                # time, so that Kubernetes records a
                                # FailedPreStopHook event; the pod is still
                                # deleted. A refused connection means that
                                # the job controller is already gone, a
                                # common, benign teardown case.
                                "import sys, urllib.error, urllib.request\n"
                                "try:\n"
                                "    urllib.request.build_opener("
                                "urllib.request.ProxyHandler({{}})"
                                ").open("
                                "'http://127.0.0.1:{}{}', timeout={}).read()\n"
                                "except urllib.error.URLError as error:\n"
                                "    sys.exit(0 if isinstance("
                                "error.reason, ConnectionRefusedError) else 1)\n"
                                "except Exception:\n"
                                "    sys.exit(1)"
                            ).format(
                                JOB_CONTROLLER_CONTAINER_PORT,
                                JOB_CONTROLLER_SHUTDOWN_ENDPOINT,
                                _pre_stop_hook_timeout(
                                    REANA_RUNTIME_BATCH_TERMINATION_GRACE_PERIOD
                                ),
                            ),
                        ]
                    )
                )
            ),
        )
        if K8S_USE_SECURITY_CONTEXT:
            job_controller_container.security_context = _restricted_security_context(
                WORKFLOW_RUNTIME_USER_UID,
                WORKFLOW_RUNTIME_USER_GID,
            )

        job_controller_container.env.extend(
            [
                {"name": "REANA_USER_ID", "value": owner_id},
                # The current workflow, whose jobs the job controller verifies.
                {"name": "REANA_WORKFLOW_UUID", "value": str(self.workflow.id_)},
                # The job controller publishes the status of the workflow.
                # Kubernetes expands $(VAR) references and $$ in values.
                {"name": "RABBIT_MQ", "value": MQ_CONNECTION_STRING.replace("$", "$$")},
                {
                    "name": "REANA_WORKFLOW_WORKSPACE",
                    # Kubernetes expands $(VAR) references and $$ in values.
                    "value": self.workflow.workspace_path.replace("$", "$$"),
                },
                {"name": "CERN_USER", "value": user},
                {"name": "USER", "value": user},  # Required by HTCondor
                {
                    "name": "K8S_USE_SECURITY_CONTEXT",
                    "value": str(K8S_USE_SECURITY_CONTEXT),
                },
                {"name": "K8S_CERN_EOS_AVAILABLE", "value": K8S_CERN_EOS_AVAILABLE},
                {
                    "name": "NSS_WRAPPER_GROUP",
                    "value": NSS_WRAPPER_GROUP_PATH,
                },
                {
                    "name": "NSS_WRAPPER_PASSWD",
                    "value": NSS_WRAPPER_PASSWD_PATH,
                },
                {"name": "IMAGE_PULL_SECRETS", "value": ",".join(IMAGE_PULL_SECRETS)},
                {"name": "KUEUE_ENABLED", "value": str(KUEUE_ENABLED)},
                {
                    "name": "REANA_SQLALCHEMY_DATABASE_URI",
                    "value": SQLALCHEMY_DATABASE_URI,
                },
                # reduce the number of open database connections kept in the pool
                {"name": "SQLALCHEMY_POOL_SIZE", "value": "1"},
                {"name": "REANA_STORAGE_BACKEND", "value": REANA_STORAGE_BACKEND},
                {"name": "REANA_COMPONENT_PREFIX", "value": REANA_COMPONENT_PREFIX},
                {
                    "name": "REANA_COMPONENT_NAMING_SCHEME",
                    "value": REANA_COMPONENT_NAMING_SCHEME,
                },
                {
                    "name": "REANA_INFRASTRUCTURE_KUBERNETES_NAMESPACE",
                    "value": REANA_INFRASTRUCTURE_KUBERNETES_NAMESPACE,
                },
                {
                    "name": "REANA_RUNTIME_KUBERNETES_NAMESPACE",
                    "value": REANA_RUNTIME_KUBERNETES_NAMESPACE,
                },
                {
                    "name": "WORKFLOW_RUNTIME_GROUP_NAME",
                    "value": WORKFLOW_RUNTIME_GROUP_NAME,
                },
                {
                    "name": "WORKFLOW_RUNTIME_USER_GID",
                    "value": str(WORKFLOW_RUNTIME_USER_GID),
                },
                {
                    "name": "WORKFLOW_RUNTIME_USER_NAME",
                    "value": WORKFLOW_RUNTIME_USER_NAME,
                },
                {
                    "name": "WORKFLOW_RUNTIME_USER_UID",
                    "value": str(WORKFLOW_RUNTIME_USER_UID),
                },
                {
                    "name": "REANA_JOB_HOSTPATH_MOUNTS",
                    "value": json.dumps(REANA_JOB_HOSTPATH_MOUNTS),
                },
                {
                    "name": "REANA_RUNTIME_KUBERNETES_KEEP_ALIVE_JOBS_WITH_STATUSES",
                    "value": ",".join(
                        REANA_RUNTIME_KUBERNETES_KEEP_ALIVE_JOBS_WITH_STATUSES
                    ),
                },
                {
                    "name": "REANA_KUBERNETES_JOBS_CPU_REQUEST",
                    "value": REANA_KUBERNETES_JOBS_CPU_REQUEST,
                },
                {
                    "name": "REANA_KUBERNETES_JOBS_CPU_LIMIT",
                    "value": REANA_KUBERNETES_JOBS_CPU_LIMIT,
                },
                {
                    "name": "REANA_KUBERNETES_JOBS_MEMORY_REQUEST",
                    "value": REANA_KUBERNETES_JOBS_MEMORY_REQUEST,
                },
                {
                    "name": "REANA_KUBERNETES_JOBS_MEMORY_LIMIT",
                    "value": REANA_KUBERNETES_JOBS_MEMORY_LIMIT,
                },
                {
                    "name": "REANA_KUBERNETES_JOBS_MAX_USER_CPU_REQUEST",
                    "value": REANA_KUBERNETES_JOBS_MAX_USER_CPU_REQUEST,
                },
                {
                    "name": "REANA_KUBERNETES_JOBS_MAX_USER_CPU_LIMIT",
                    "value": REANA_KUBERNETES_JOBS_MAX_USER_CPU_LIMIT,
                },
                {
                    "name": "REANA_KUBERNETES_JOBS_MAX_USER_MEMORY_REQUEST",
                    "value": REANA_KUBERNETES_JOBS_MAX_USER_MEMORY_REQUEST,
                },
                {
                    "name": "REANA_KUBERNETES_JOBS_MAX_USER_MEMORY_LIMIT",
                    "value": REANA_KUBERNETES_JOBS_MAX_USER_MEMORY_LIMIT,
                },
                {
                    "name": "REANA_KUBERNETES_JOBS_TIMEOUT_LIMIT",
                    "value": REANA_KUBERNETES_JOBS_TIMEOUT_LIMIT,
                },
                {
                    "name": "REANA_KUBERNETES_JOBS_MAX_USER_TIMEOUT_LIMIT",
                    "value": REANA_KUBERNETES_JOBS_MAX_USER_TIMEOUT_LIMIT,
                },
                {
                    "name": "REANA_KUBERNETES_JOBS_READ_ONLY_ROOT_FILESYSTEM",
                    "value": str(REANA_KUBERNETES_JOBS_READ_ONLY_ROOT_FILESYSTEM),
                },
                {
                    "name": "REANA_KUBERNETES_JOBS_SCRATCH_VOLUME_SIZE_LIMIT",
                    "value": REANA_KUBERNETES_JOBS_SCRATCH_VOLUME_SIZE_LIMIT,
                },
                {"name": "WORKSPACE_PATHS", "value": json.dumps(WORKSPACE_PATHS)},
            ]
        )
        if REANA_KUBERNETES_JOBS_MIN_USER_UID:
            job_controller_container.env.append(
                {
                    "name": "REANA_KUBERNETES_JOBS_MIN_USER_UID",
                    "value": REANA_KUBERNETES_JOBS_MIN_USER_UID,
                },
            )
        job_controller_container.env.extend(
            _filter_job_controller_env_var_collisions(
                job_controller_container.env,
                copy.deepcopy(JOB_CONTROLLER_ENV_VARS),
            )
        )
        job_controller_container.env.extend(
            _filter_job_controller_user_secrets(
                job_controller_env_secrets, job_controller_container.env
            )
        )
        if REANA_RUNTIME_JOBS_KUBERNETES_NODE_LABEL:
            job_controller_container.env.append(
                {
                    "name": "REANA_RUNTIME_JOBS_KUBERNETES_NODE_LABEL",
                    "value": os.getenv("REANA_RUNTIME_JOBS_KUBERNETES_NODE_LABEL"),
                },
            )
        if requires_dask(self.workflow):
            job_controller_container.env.append(
                {
                    "name": "DASK_SCHEDULER_URI",
                    "value": get_dask_component_name(
                        self.workflow.id_,
                        "dashboard_service_uri",
                        REANA_RUNTIME_KUBERNETES_NAMESPACE,
                    ),
                },
            )

        secrets_volume_mount = user_secrets.get_secrets_volume_mount_as_k8s_spec()
        service_account_volume_mount = {
            "name": "job-controller-service-account",
            "mountPath": "/var/run/secrets/kubernetes.io/serviceaccount",
            "readOnly": True,
        }
        uwsgi_config_mount = {
            "name": "uwsgi-config-reana-job-controller",
            "mountPath": "/var/reana/uwsgi",
        }
        job_controller_container.volume_mounts = [
            workspace_mount,
            secrets_volume_mount,
            service_account_volume_mount,
            uwsgi_config_mount,
            {"name": NSS_WRAPPER_VOLUME_NAME, "mountPath": NSS_WRAPPER_MOUNT_PATH},
        ]

        job_controller_container.ports = [
            {"containerPort": current_app.config["JOB_CONTROLLER_CONTAINER_PORT"]}
        ]
        containers = [workflow_engine_container, job_controller_container]
        pod_security_context = None
        if K8S_USE_SECURITY_CONTEXT:
            pod_security_context = client.V1PodSecurityContext(
                fs_group=int(WORKFLOW_RUNTIME_USER_GID),
                fs_group_change_policy=REANA_RUNTIME_FS_GROUP_CHANGE_POLICY,
            )
        spec.template.spec = client.V1PodSpec(
            # The workflow-engine container executes user-supplied workflow
            # code. Never let Kubernetes inject the pod ServiceAccount token
            # into every container; the explicitly projected credential below
            # is mounted only into the trusted job-controller sidecar.
            automount_service_account_token=False,
            containers=containers,
            node_selector=REANA_RUNTIME_BATCH_KUBERNETES_NODE_LABEL,
            init_containers=[],
            security_context=pod_security_context,
            termination_grace_period_seconds=REANA_RUNTIME_BATCH_TERMINATION_GRACE_PERIOD,
        )
        spec.template.spec.service_account_name = (
            REANA_RUNTIME_KUBERNETES_SERVICEACCOUNT_NAME
        )
        uwsgi_config_volume = {
            "name": "uwsgi-config-reana-job-controller",
            "configMap": {
                "defaultMode": 420,
                "name": "uwsgi-config-reana-job-controller",
            },
        }
        service_account_volume = {
            "name": "job-controller-service-account",
            "projected": {
                "defaultMode": 0o644,
                "sources": [
                    {
                        "serviceAccountToken": {
                            "path": "token",
                            "expirationSeconds": 3600,
                        }
                    },
                    {
                        "configMap": {
                            "name": "kube-root-ca.crt",
                            "items": [{"key": "ca.crt", "path": "ca.crt"}],
                            # An absent ConfigMap (a non-standard cluster
                            # setup, or a namespace where it hasn't been
                            # provisioned yet) must not wedge every batch
                            # pod in ContainerCreating; this projection is
                            # a best-effort convenience, not a hard
                            # requirement for the job-controller container
                            # to run.
                            "optional": True,
                        }
                    },
                    {
                        "downwardAPI": {
                            "items": [
                                {
                                    "path": "namespace",
                                    "fieldRef": {
                                        "apiVersion": "v1",
                                        "fieldPath": "metadata.namespace",
                                    },
                                }
                            ]
                        }
                    },
                ],
            },
        }
        volumes = [
            workspace_volume,
            {"name": NSS_WRAPPER_VOLUME_NAME, "emptyDir": {}},
            user_secrets.get_file_secrets_volume_as_k8s_specs(),
            service_account_volume,
            uwsgi_config_volume,
        ]
        volumes += read_only_scratch_volumes

        if kerberos:
            volumes += kerberos.volumes
            spec.template.spec.init_containers.append(kerberos.init_container)

        # filter out volumes with the same name
        spec.template.spec.volumes = list({v["name"]: v for v in volumes}.values())

        if os.getenv("FLASK_DEBUG", "").lower() in ("1", "true"):
            code_volume_name = "reana-code"
            code_mount_path = "/code"
            k8s_code_volume = client.V1Volume(name=code_volume_name)
            k8s_code_volume.host_path = client.V1HostPathVolumeSource(code_mount_path)
            spec.template.spec.volumes.append(k8s_code_volume)

            for container in spec.template.spec.containers:
                # container.env.extend(current_app.config["DEBUG_ENV_VARS"])
                sub_path = f"reana-{container.name}"
                if container.name == "workflow-engine":
                    sub_path += f"-{self.workflow.type_}"
                container.volume_mounts.append(
                    {
                        "name": code_volume_name,
                        "mountPath": code_mount_path,
                        "subPath": sub_path,
                    }
                )

        if kerberos:
            spec.template.spec.containers.append(kerberos.renew_container)

        job.spec = spec
        job.spec.template.spec.restart_policy = "Never"

        job.spec.backoff_limit = 0
        return job

    def _create_job_controller_startup_cmd(self):
        """Create rootless job controller startup command.

        Shared workspaces are expected to stay writable via the common GID=0
        contract and group-writable workspace creation umask, so no recursive
        workspace chown is needed here.
        """
        return ["exec python3 -m reana_job_controller.nss_wrapper"]
