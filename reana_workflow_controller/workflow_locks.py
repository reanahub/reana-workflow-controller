# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""Serialisation of the operations on workflows across controller processes."""

import hashlib
import logging
import threading
from contextlib import contextmanager

from reana_db.config import SQLALCHEMY_DATABASE_URI
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from reana_workflow_controller.errors import (
    REANAWorkflowBusyError,
    REANAWorkflowLockUnavailableError,
)

WORKFLOW_OPERATION_LOCK_CLASS = int.from_bytes(b"REAN", byteorder="big")
"""First key of the advisory locks of workflow operations.

PostgreSQL keeps the two-key advisory locks apart from the single-key ones, so
these locks never collide with the workspace locks of reana-server.
"""

_engine = None
_engine_guard = threading.Lock()


def _get_lock_engine():
    """Return the unpooled engine of the advisory locks.

    The locks are held on connections of their own, so that they outlive the
    commits and rollbacks of the database session of the operation.
    """
    global _engine
    if _engine is None:
        with _engine_guard:
            if _engine is None:
                _engine = create_engine(
                    SQLALCHEMY_DATABASE_URI, poolclass=NullPool, pool_pre_ping=True
                )
    return _engine


def _workflow_key(workflow_id):
    """Return the second key of the advisory lock of a workflow."""
    digest = hashlib.sha256(str(workflow_id).encode("utf-8")).digest()
    return int.from_bytes(digest[:4], byteorder="big", signed=True)


def _release(connection, transaction):
    """Release the advisory locks, logging the errors."""
    try:
        if transaction is not None and transaction.is_active:
            transaction.rollback()
    except Exception:
        logging.exception("Could not release workflow operation locks.")
    try:
        if connection is not None:
            connection.close()
    except Exception:
        logging.exception("Could not close workflow operation lock connection.")


@contextmanager
def workflow_operation_locks(workflow_ids):
    """Hold the operation locks of workflows, without waiting for them.

    Starting a workflow, opening its interactive session and deleting it hold
    the lock of the workflow from their status check until their changes are
    stored or undone, so that they never interleave.

    :param workflow_ids: UUIDs of the workflows to lock.
    :raises REANAWorkflowBusyError: Another operation holds one of the locks.
    :raises REANAWorkflowLockUnavailableError: The locks cannot be taken.
    """
    connection = transaction = None
    try:
        connection = _get_lock_engine().connect()
        transaction = connection.begin()
        for workflow_id in sorted({str(workflow_id) for workflow_id in workflow_ids}):
            acquired = connection.execute(
                text("SELECT pg_try_advisory_xact_lock(:class_, :key)"),
                {
                    "class_": WORKFLOW_OPERATION_LOCK_CLASS,
                    "key": _workflow_key(workflow_id),
                },
            ).scalar()
            if not acquired:
                raise REANAWorkflowBusyError(
                    f"Workflow {workflow_id} is being modified. Please try again."
                )
    except REANAWorkflowBusyError:
        _release(connection, transaction)
        raise
    except Exception as error:
        _release(connection, transaction)
        logging.exception("Could not take workflow operation locks.")
        raise REANAWorkflowLockUnavailableError(
            "Workflow operations are temporarily unavailable. Please try again."
        ) from error
    try:
        yield
    finally:
        _release(connection, transaction)
