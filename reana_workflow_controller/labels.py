# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""Kubernetes labels of REANA runtime objects."""

from reana_commons.config import REANA_COMPONENT_PREFIX

WORKFLOW_UUID_LABEL = "reana.io/workflow-uuid"
"""Label holding the UUID of the workflow of a runtime object."""

USER_UUID_LABEL = "reana.io/user-uuid"
"""Label holding the UUID of the owner of a runtime object."""

RUNTIME_LABEL = "reana.io/runtime"
"""Label holding the kind of a runtime object, such as ``batch`` or ``dask``."""

INSTANCE_LABEL = "app.kubernetes.io/instance"
"""Label holding the component prefix of the REANA installation."""


def runtime_labels(runtime, workflow_id=None, user_id=None, component_prefix=None):
    """Return the labels of a runtime object.

    :param runtime: Kind of runtime object: ``batch``, ``session``, ``dask``
        or ``validation``.
    :param workflow_id: UUID of the workflow of the object, if any.
    :param user_id: UUID of the owner of the object, if any.
    :param component_prefix: Component prefix of the REANA installation, by
        default the one of this installation.
    """
    labels = {}
    if workflow_id is not None:
        labels[WORKFLOW_UUID_LABEL] = str(workflow_id)
    if user_id is not None:
        labels[USER_UUID_LABEL] = str(user_id)
    labels[RUNTIME_LABEL] = runtime
    labels[INSTANCE_LABEL] = component_prefix or REANA_COMPONENT_PREFIX
    return labels


def workflow_runtime_selector(runtime, workflow_id):
    """Return the labels that select the objects of one runtime of a workflow."""
    return runtime_labels(runtime, workflow_id=workflow_id)


def format_label_selector(labels):
    """Format labels as a Kubernetes label selector string."""
    return ",".join(f"{key}={value}" for key, value in labels.items())
