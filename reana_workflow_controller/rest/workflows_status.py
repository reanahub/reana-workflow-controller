# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2020, 2021, 2022, 2023, 2024, 2025, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""REANA Workflow Controller status REST API."""

from flask import Blueprint, jsonify, request
import marshmallow
from webargs import fields
from webargs.flaskparser import use_kwargs


from reana_commons.config import WORKFLOW_TIME_FORMAT
from reana_commons.errors import REANASecretDoesNotExist
from reana_db.utils import _get_workflow_with_uuid_or_name

from reana_workflow_controller.config import REANA_OPENSEARCH_ENABLED
from reana_workflow_controller.errors import (
    REANAExternalCallError,
    REANAWorkflowBusyError,
    REANAWorkflowControllerError,
    REANAWorkflowDeletionError,
    REANAWorkflowLockUnavailableError,
    REANAWorkflowStatusError,
)
from reana_workflow_controller.rest.utils import (
    build_service_logs,
    build_workflow_logs,
    delete_workflow,
    get_workflow_name,
    get_workflow_progress,
    start_workflow,
    stop_workflow,
    use_paginate_args,
)

START = "start"
STOP = "stop"
DELETED = "deleted"
STATUSES = {START, STOP, DELETED}

blueprint = Blueprint("statuses", __name__)


@blueprint.route("/workflows/<workflow_id_or_name>/logs", methods=["GET"])
@use_paginate_args()
def get_workflow_logs(workflow_id_or_name, paginate=None, **kwargs):  # noqa
    r"""Get workflow logs from a workflow engine.

    ---
    get:
      summary: Returns logs of a specific workflow from a workflow engine.
      description: >-
        This resource is expecting a workflow UUID and a filename to return
        its outputs.
      operationId: get_workflow_logs
      produces:
        - application/json
      parameters:
        - name: user
          in: query
          description: Required. UUID of workflow owner.
          required: true
          type: string
        - name: workflow_id_or_name
          in: path
          description: Required. Workflow UUID or name.
          required: true
          type: string
        - name: steps
          in: body
          description: Steps of a workflow.
          required: false
          schema:
            type: array
            description: List of step names to get logs for.
            items:
              type: string
              description: Step name.
        - name: page
          in: query
          description: Results page number (pagination).
          required: false
          type: integer
        - name: size
          in: query
          description: Number of results per page (pagination).
          required: false
          type: integer
      responses:
        200:
          description: >-
            Request succeeded. The logs of the workflow, its jobs and its
            services are returned. Only the jobs are paginated.
          schema:
            type: object
            required:
              - workflow_id
              - workflow_name
              - user
              - live_logs_enabled
              - logs
              - page
              - size
              - total
              - has_next
              - has_prev
            properties:
              workflow_id:
                type: string
              workflow_name:
                type: string
              user:
                type: string
              live_logs_enabled:
                type: boolean
              page:
                type: integer
                description: Page of jobs returned, 1 when not paginated.
              size:
                type: integer
                x-nullable: true
                description: >-
                  Number of jobs per page, or null when not paginated.
              total:
                type: integer
                description: >-
                  Number of jobs matching the request, before pagination.
              has_next:
                type: boolean
              has_prev:
                type: boolean
              logs:
                type: object
                required:
                  - workflow_logs
                  - job_logs
                  - service_logs
                  - engine_specific
                properties:
                  workflow_logs:
                    type: string
                    x-nullable: true
                    description: >-
                      Logs of the workflow engine, or null when filtering by
                      steps.
                  job_logs:
                    type: array
                    description: >-
                      Jobs ordered by creation time, with the job UUID
                      breaking ties.
                    items:
                      type: object
                      required:
                        - id
                        - job_name
                        - status
                        - compute_backend
                        - backend_job_id
                        - docker_img
                        - cmd
                        - logs
                        - started_at
                        - finished_at
                      properties:
                        id:
                          type: string
                          description: Job UUID.
                        job_name:
                          type: string
                          x-nullable: true
                        status:
                          type: string
                        compute_backend:
                          type: string
                          x-nullable: true
                        backend_job_id:
                          type: string
                          x-nullable: true
                        docker_img:
                          type: string
                          x-nullable: true
                        cmd:
                          type: string
                          x-nullable: true
                        logs:
                          type: string
                          x-nullable: true
                          description: >-
                            Job logs, or null when no logs were recorded.
                        started_at:
                          type: string
                          x-nullable: true
                        finished_at:
                          type: string
                          x-nullable: true
                  service_logs:
                    type: object
                    description: >-
                      Logs of the services of the workflow, keyed by service
                      name, scheduler logs first.
                    additionalProperties:
                      type: array
                      items:
                        type: object
                        required:
                          - component
                          - pod
                          - pod_uid
                          - content
                        properties:
                          component:
                            type: string
                            x-nullable: true
                          pod:
                            type: string
                            x-nullable: true
                          pod_uid:
                            type: string
                            x-nullable: true
                          content:
                            type: string
                  engine_specific:
                    type: object
                    x-nullable: true
                    description: >-
                      Information specific to the workflow engine, or null.
          examples:
            application/json:
              {
                "workflow_id": "256b25f4-4cfb-4684-b7a8-73872ef455a1",
                "workflow_name": "mytest.1",
                "user": "00000000-0000-0000-0000-000000000000",
                "live_logs_enabled": false,
                "page": 1,
                "size": null,
                "total": 1,
                "has_next": false,
                "has_prev": false,
                "logs": {
                  "workflow_logs": "Workflow engine output.",
                  "job_logs": [
                    {
                      "id": "3c1d7e2a-5b8f-4a6e-9d0c-1f2e3a4b5c6d",
                      "job_name": "gendata",
                      "status": "finished",
                      "compute_backend": "Kubernetes",
                      "backend_job_id": "reana-run-job-3c1d7e2a",
                      "docker_img": "docker.io/reanahub/reana-env-root6:6.18.04",
                      "cmd": "mkdir -p results && root -b -q gendata.C",
                      "logs": "Job output.",
                      "started_at": "2026-12-01T13:11:12",
                      "finished_at": "2026-12-01T13:12:40"
                    }
                  ],
                  "service_logs": {},
                  "engine_specific": null
                }
              }
        400:
          description: >-
            Request failed. The incoming data specification seems malformed.
        404:
          description: >-
            Request failed. User does not exist.
          examples:
            application/json:
              {
                "message": "User 00000000-0000-0000-0000-000000000000 does not
                            exist"
              }
        500:
          description: >-
            Request failed. Internal controller error.
          examples:
            application/json:
              {
                "message": "Internal workflow controller error."
              }
    """
    try:
        user_uuid = request.args["user"]

        workflow = _get_workflow_with_uuid_or_name(workflow_id_or_name, user_uuid, True)

        steps = None
        if request.is_json:
            steps = request.json

        job_logs, pagination = build_workflow_logs(workflow, steps, paginate=paginate)
        if steps:
            logs = {
                "workflow_logs": None,
                "job_logs": job_logs,
                "service_logs": {},
                "engine_specific": None,
            }
        else:
            from reana_workflow_controller.opensearch import (
                build_opensearch_log_fetcher,
            )

            open_search_log_fetcher = build_opensearch_log_fetcher()

            workflow_logs = (
                open_search_log_fetcher.fetch_workflow_logs(workflow.id_)
                if open_search_log_fetcher
                else None
            )
            engine_specific = workflow.engine_specific
            logs = {
                # Keep the stored engine logs when OpenSearch has nothing.
                "workflow_logs": workflow_logs if workflow_logs else workflow.logs,
                "job_logs": job_logs,
                "service_logs": build_service_logs(workflow),
                "engine_specific": (
                    engine_specific if isinstance(engine_specific, dict) else None
                ),
            }

        return (
            jsonify(
                {
                    "workflow_id": workflow.id_,
                    "workflow_name": get_workflow_name(workflow),
                    "user": user_uuid,
                    "live_logs_enabled": REANA_OPENSEARCH_ENABLED,
                    "logs": logs,
                    **pagination,
                }
            ),
            200,
        )

    except ValueError:
        return (
            jsonify(
                {
                    "message": "REANA_WORKON is set to {0}, but "
                    "that workflow does not exist. "
                    "Please set your REANA_WORKON environment "
                    "variable appropriately.".format(workflow_id_or_name)
                }
            ),
            404,
        )
    except KeyError as e:
        return jsonify({"message": str(e)}), 400
    except Exception as e:
        return jsonify({"message": str(e)}), 500


@blueprint.route("/workflows/<workflow_id_or_name>/status", methods=["GET"])
def get_workflow_status(workflow_id_or_name):  # noqa
    r"""Get workflow status.

    ---
    get:
      summary: Get workflow status.
      description: >-
        This resource reports the status of workflow.
      operationId: get_workflow_status
      produces:
        - application/json
      parameters:
        - name: user
          in: query
          description: Required. UUID of workflow owner.
          required: true
          type: string
        - name: workflow_id_or_name
          in: path
          description: Required. Workflow UUID or name.
          required: true
          type: string
      responses:
        200:
          description: >-
            Request succeeded. Info about workflow, including the status is
            returned.
          schema:
            type: object
            properties:
              id:
                type: string
              name:
                type: string
              created:
                type: string
              status:
                type: string
              user:
                type: string
              progress:
                type: object
          examples:
            application/json:
              {
                "id": "256b25f4-4cfb-4684-b7a8-73872ef455a1",
                "name": "mytest-1",
                "created": "2018-06-13T09:47:35.66097",
                "status": "running",
                "user": "00000000-0000-0000-0000-000000000000"
              }
        400:
          description: >-
            Request failed. The incoming data specification seems malformed.
          examples:
            application/json:
              {
                "message": "Malformed request."
              }
        403:
          description: >-
            Request failed. User is not allowed to access workflow.
          examples:
            application/json:
              {
                "message": "User 00000000-0000-0000-0000-000000000000
                            is not allowed to access workflow
                            256b25f4-4cfb-4684-b7a8-73872ef455a1"
              }
        404:
          description: >-
            Request failed. Either User or Workflow does not exist.
          examples:
            application/json:
              {
                "message": "User 00000000-0000-0000-0000-000000000000 does not
                            exist"
              }
            application/json:
              {
                "message": "Workflow 256b25f4-4cfb-4684-b7a8-73872ef455a1
                            does not exist"
              }
        500:
          description: >-
            Request failed. Internal controller error.
    """

    try:
        user_uuid = request.args["user"]
        workflow = _get_workflow_with_uuid_or_name(workflow_id_or_name, user_uuid, True)

        return (
            jsonify(
                {
                    "id": workflow.id_,
                    "name": get_workflow_name(workflow),
                    "created": workflow.created.strftime(WORKFLOW_TIME_FORMAT),
                    "status": workflow.status.name,
                    "progress": get_workflow_progress(workflow, include_progress=True),
                    "user": user_uuid,
                }
            ),
            200,
        )
    except ValueError:
        return (
            jsonify(
                {
                    "message": "REANA_WORKON is set to {0}, but "
                    "that workflow does not exist. "
                    "Please set your REANA_WORKON environment "
                    "variable appropriately.".format(workflow_id_or_name)
                }
            ),
            404,
        )
    except KeyError as e:
        return jsonify({"message": str(e)}), 400
    except Exception as e:
        return jsonify({"message": str(e)}), 500


@blueprint.route("/workflows/<workflow_id_or_name>/status", methods=["PUT"])
@use_kwargs(
    {
        # parameters for "start"
        "input_parameters": fields.Dict(),
        "operational_options": fields.Dict(),
        "restart": fields.Boolean(),
        # parameters for "deleted"
        "all_runs": fields.Boolean(),
        "workspace": fields.Boolean(),
    },
    location="json",
)
@use_kwargs(
    {
        "user": fields.Str(required=True),
        "status": fields.Str(required=True),
    },
    location="query",
    unknown=marshmallow.EXCLUDE,
)
def set_workflow_status(
    workflow_id_or_name: str, user: str, status: str, **parameters: dict
):  # noqa
    r"""Set workflow status.

    ---
    put:
      summary: Set workflow status.
      description: >-
        This resource sets the status of workflow.
      operationId: set_workflow_status
      produces:
        - application/json
      parameters:
        - name: user
          in: query
          description: Required. UUID of workflow owner.
          required: true
          type: string
        - name: workflow_id_or_name
          in: path
          description: Required. Workflow UUID or name.
          required: true
          type: string
        - name: status
          in: query
          description: Required. New status.
          required: true
          type: string
          enum:
            - start
            - stop
            - deleted
        - name: parameters
          in: body
          description: >-
            Optional. Additional parameters to customise the workflow status change.
          required: false
          schema:
            type: object
            properties:
              operational_options:
                description: >-
                  Optional. Additional operational options for workflow execution.
                  Only allowed when status is `start`.
                type: object
              input_parameters:
                description: >-
                  Optional. Additional input parameters that override the ones
                  from the workflow specification. Only allowed when status is `start`.
                type: object
              restart:
                description: >-
                  Optional. If true, the workflow is a restart of an earlier workflow execution.
                  Only allowed when status is `start`.
                type: boolean
              all_runs:
                description: >-
                  Optional. If true, delete all runs of the workflow.
                  Only allowed when status is `deleted`.
                type: boolean
              workspace:
                description: >-
                  Optional, but must be set to true if provided.
                  If true, delete also the workspace of the workflow.
                  Only allowed when status is `deleted`.
                type: boolean
      responses:
        200:
          description: >-
            Request succeeded. Info about workflow, including the status is
            returned.
          schema:
            type: object
            properties:
              message:
                type: string
              workflow_id:
                type: string
              workflow_name:
                type: string
              status:
                type: string
              user:
                type: string
          examples:
            application/json:
              {
                "message": "Workflow successfully launched",
                "workflow_id": "256b25f4-4cfb-4684-b7a8-73872ef455a1",
                "workflow_name": "mytest-1",
                "status": "running",
                "user": "00000000-0000-0000-0000-000000000000"
              }
        400:
          description: >-
            Request failed. The incoming data specification seems malformed.
          examples:
            application/json:
              {
                "message": "Malformed request."
              }
        403:
          description: >-
            Request failed. User is not allowed to access workflow.
          examples:
            application/json:
              {
                "message": "User 00000000-0000-0000-0000-000000000000
                            is not allowed to access workflow
                            256b25f4-4cfb-4684-b7a8-73872ef455a1"
              }
        404:
          description: >-
            Request failed. Either User or Workflow does not exist.
          examples:
            application/json:
              {
                "message": "User 00000000-0000-0000-0000-000000000000 does not
                            exist"
              }
            application/json:
              {
                "message": "Workflow 256b25f4-4cfb-4684-b7a8-73872ef455a1
                            does not exist"
              }
        409:
          description: >-
            Request failed. The workflow could not be started or deleted due
            to a conflict, for example because another operation is modifying
            it.
          examples:
            application/json:
              {
                "message": "Workflow 256b25f4-4cfb-4684-b7a8-73872ef455a1
                            could not be started because it is already
                            running."
              }
        500:
          description: >-
            Request failed. Internal controller error.
        501:
          description: >-
            Request failed. The specified status change is not implemented.
          examples:
            application/json:
              {
                "message": "Status resume is not supported yet."
              }
        502:
          description: >-
            Request failed. Connection to a third party system has failed.
          examples:
            application/json:
              {
                "message": "Connection to database timed out, please retry."
              }
        503:
          description: >-
            Request failed. The workflow could not be started because another
            operation is modifying it, or could not be started or deleted
            because its operations are temporarily unavailable. The request
            can be retried.
          examples:
            application/json:
              {
                "message": "Workflow 256b25f4-4cfb-4684-b7a8-73872ef455a1 is
                            being modified. Please try again."
              }
    """

    try:
        workflow = _get_workflow_with_uuid_or_name(workflow_id_or_name, user)
        if not (status in STATUSES):
            error_msg = f"Status {status} is not one of: {', '.join(STATUSES)}"
            return jsonify({"message": error_msg}), 400

        if status == START:
            start_workflow(workflow, parameters)
            return (
                jsonify(
                    {
                        "message": "Workflow successfully launched",
                        "workflow_id": str(workflow.id_),
                        "workflow_name": get_workflow_name(workflow),
                        "status": workflow.status.name,
                        "user": str(workflow.owner_id),
                    }
                ),
                200,
            )
        elif status == DELETED:
            all_runs = parameters.get("all_runs", False)
            workspace = parameters.get("workspace", True)
            if not workspace:
                return (
                    jsonify(
                        {
                            "message": "Workspace must always be deleted when deleting a workflow.",
                        }
                    ),
                    400,
                )
            return delete_workflow(workflow, all_runs, workspace)
        if status == STOP:
            stop_workflow(workflow)
            return (
                jsonify(
                    {
                        "message": "Workflow successfully stopped",
                        "workflow_id": workflow.id_,
                        "workflow_name": get_workflow_name(workflow),
                        "status": workflow.status.name,
                        "user": str(workflow.owner_id),
                    }
                ),
                200,
            )
        else:
            raise NotImplementedError("Status {} is not supported yet".format(status))
    except ValueError:
        return (
            jsonify(
                {
                    "message": "REANA_WORKON is set to {0}, but "
                    "that workflow does not exist. "
                    "Please set your REANA_WORKON environment "
                    "variable appropriately.".format(workflow_id_or_name)
                }
            ),
            404,
        )
    except REANAWorkflowBusyError as e:
        # The scheduler retries a start answered with 503.
        return jsonify({"message": str(e)}), 503 if status == START else 409
    except REANAWorkflowLockUnavailableError as e:
        return jsonify({"message": str(e)}), 503
    except (REANAWorkflowControllerError, REANAWorkflowDeletionError) as e:
        return jsonify({"message": str(e)}), 409
    except REANAWorkflowStatusError as e:
        return jsonify({"message": str(e)}), 404
    except (REANASecretDoesNotExist, KeyError) as e:
        return jsonify({"message": str(e)}), 400
    except NotImplementedError as e:
        return jsonify({"message": str(e)}), 501
    except REANAExternalCallError as e:
        return jsonify({"message": str(e)}), 502
    except Exception as e:
        return jsonify({"message": str(e)}), 500
