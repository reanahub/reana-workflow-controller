# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2025, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

import importlib

import pytest

import reana_workflow_controller.config as config


def _reload_config():
    """Reload configuration module after environment changes."""
    return importlib.reload(config)


def test_parse_comma_separated_list():
    assert config._parse_comma_separated_list("") == []
    assert config._parse_comma_separated_list("ls") == ["ls"]
    assert config._parse_comma_separated_list("ls,list") == ["ls", "list"]
    assert config._parse_comma_separated_list(" ls, list ,rm,, ") == [
        "ls",
        "list",
        "rm",
    ]

    parsed = config._parse_comma_separated_list("ls,list")
    assert "ls" in parsed
    assert "list" in parsed
    assert "l" not in parsed  # ensures no more substring matching


def test_parse_spec_validation_env_vars():
    """Benign validator settings are converted to Kubernetes env entries."""
    assert config._parse_spec_validation_env_vars(
        '{"REANA_LOG_LEVEL": "DEBUG", "FEATURE_FLAG": true}'
    ) == [
        {"name": "REANA_LOG_LEVEL", "value": "DEBUG"},
        {"name": "FEATURE_FLAG", "value": "True"},
    ]


@pytest.mark.parametrize(
    "raw_env_vars",
    [
        '["REANA_LOG_LEVEL"]',
        '{"REANA_VALIDATION_INPUT_DIR": "/tmp/escape"}',
        '{"PYTHONPATH": "/tmp/escape"}',
        '{"LD_PRELOAD": "/tmp/inject.so"}',
    ],
)
def test_parse_spec_validation_env_vars_rejects_unsafe_values(raw_env_vars):
    """Validator configuration cannot override the loader security contract."""
    with pytest.raises(ValueError):
        config._parse_spec_validation_env_vars(raw_env_vars)


def test_force_garbage_collection_rejects_invalid_values(monkeypatch):
    """Test FORCE_GARBAGE_COLLECTION rejects unsupported command values."""
    with monkeypatch.context() as m:
        m.setenv("FORCE_GARBAGE_COLLECTION", "lis,delet")
        with pytest.raises(ValueError) as exc_info:
            _reload_config()
        message = str(exc_info.value)
        assert "Invalid FORCE_GARBAGE_COLLECTION values:" in message
        assert "delet" in message
        assert "lis" in message
        assert "Valid values: delete, list, ls, rm" in message

    _reload_config()


def test_force_garbage_collection_accepts_valid_values(monkeypatch):
    """Test FORCE_GARBAGE_COLLECTION accepts supported command values."""
    with monkeypatch.context() as m:
        m.setenv("FORCE_GARBAGE_COLLECTION", "ls,list,rm,delete")
        reloaded_config = _reload_config()
        assert reloaded_config.FORCE_GARBAGE_COLLECTION == [
            "ls",
            "list",
            "rm",
            "delete",
        ]

    _reload_config()


def test_runtime_fs_group_change_policy_defaults_to_on_root_mismatch(monkeypatch):
    """Test runtime fsGroup change policy defaults to OnRootMismatch."""
    with monkeypatch.context() as m:
        m.delenv("REANA_RUNTIME_FS_GROUP_CHANGE_POLICY", raising=False)
        reloaded_config = _reload_config()
        assert reloaded_config.REANA_RUNTIME_FS_GROUP_CHANGE_POLICY == "OnRootMismatch"

    _reload_config()


def test_runtime_fs_group_change_policy_accepts_always(monkeypatch):
    """Test runtime fsGroup change policy accepts supported values."""
    with monkeypatch.context() as m:
        m.setenv("REANA_RUNTIME_FS_GROUP_CHANGE_POLICY", "Always")
        reloaded_config = _reload_config()
        assert reloaded_config.REANA_RUNTIME_FS_GROUP_CHANGE_POLICY == "Always"

    _reload_config()


def test_runtime_fs_group_change_policy_rejects_invalid_value(monkeypatch):
    """Test runtime fsGroup change policy rejects unsupported values."""
    with monkeypatch.context() as m:
        m.setenv("REANA_RUNTIME_FS_GROUP_CHANGE_POLICY", "Never")
        with pytest.raises(ValueError) as exc_info:
            _reload_config()
        assert (
            str(exc_info.value)
            == "Invalid REANA_RUNTIME_FS_GROUP_CHANGE_POLICY value: Never. "
            "Valid values: Always, OnRootMismatch"
        )

    _reload_config()


def test_runtime_sessions_supplemental_groups_defaults_to_users_gid(monkeypatch):
    """Test session supplemental groups default to the Jupyter users group."""
    with monkeypatch.context() as m:
        m.delenv("REANA_RUNTIME_SESSIONS_SUPPLEMENTAL_GROUPS", raising=False)
        reloaded_config = _reload_config()
        assert reloaded_config.REANA_RUNTIME_SESSIONS_SUPPLEMENTAL_GROUPS == [100]

    _reload_config()


def test_runtime_sessions_supplemental_groups_accepts_empty_string(monkeypatch):
    """Test empty supplemental groups omit the pod supplementalGroups field."""
    with monkeypatch.context() as m:
        m.setenv("REANA_RUNTIME_SESSIONS_SUPPLEMENTAL_GROUPS", "")
        reloaded_config = _reload_config()
        assert reloaded_config.REANA_RUNTIME_SESSIONS_SUPPLEMENTAL_GROUPS == []

    _reload_config()


def test_runtime_sessions_supplemental_groups_parses_integers(monkeypatch):
    """Test runtime session supplemental groups parse comma-separated integers."""
    with monkeypatch.context() as m:
        m.setenv("REANA_RUNTIME_SESSIONS_SUPPLEMENTAL_GROUPS", "100, 2000,")
        reloaded_config = _reload_config()
        assert reloaded_config.REANA_RUNTIME_SESSIONS_SUPPLEMENTAL_GROUPS == [
            100,
            2000,
        ]

    _reload_config()


def test_runtime_sessions_supplemental_groups_reject_invalid_values(monkeypatch):
    """Test runtime session supplemental groups reject invalid values."""
    with monkeypatch.context() as m:
        m.setenv("REANA_RUNTIME_SESSIONS_SUPPLEMENTAL_GROUPS", "100,abc")
        with pytest.raises(ValueError) as exc_info:
            _reload_config()
        assert (
            str(exc_info.value)
            == "Invalid REANA_RUNTIME_SESSIONS_SUPPLEMENTAL_GROUPS value: abc. "
            "Values must be non-negative integers."
        )

    _reload_config()


@pytest.mark.parametrize(
    "value", ["5Gi", "512Mi", "1.5G", "1e9", "1e+09", "5.36870912e+09", ""]
)
def test_scratch_volume_size_limit_accepts_valid_values(monkeypatch, value):
    """Test scratch volume size limit accepts positive sizes and no limit."""
    with monkeypatch.context() as m:
        m.setenv("REANA_KUBERNETES_JOBS_SCRATCH_VOLUME_SIZE_LIMIT", value)
        reloaded_config = _reload_config()
        assert reloaded_config.REANA_KUBERNETES_JOBS_SCRATCH_VOLUME_SIZE_LIMIT == value

    _reload_config()


@pytest.mark.parametrize(
    "value", ["0", "0Gi", "-5Gi", "Infinity", "1_000", "5GB", "5Gi\n", "1e++9"]
)
def test_scratch_volume_size_limit_rejects_invalid_values(monkeypatch, value):
    """Test scratch volume size limit rejects values that are not positive sizes."""
    with monkeypatch.context() as m:
        m.setenv("REANA_KUBERNETES_JOBS_SCRATCH_VOLUME_SIZE_LIMIT", value)
        with pytest.raises(ValueError, match="SCRATCH_VOLUME_SIZE_LIMIT"):
            _reload_config()

    _reload_config()


@pytest.mark.parametrize("name", ["reana", "root", "_reana", "reana.user-1", "a" * 32])
def test_check_runtime_name_accepts_valid_names(name):
    """Valid runtime user and group names are accepted."""
    config._check_runtime_name("WORKFLOW_RUNTIME_GROUP_NAME", name)


@pytest.mark.parametrize(
    "name", ["", "1000", "-reana", "reana user", "reana:x", "reana\n", "a" * 33]
)
def test_check_runtime_name_rejects_invalid_names(name):
    """Invalid runtime user and group names are refused with the setting name."""
    with pytest.raises(ValueError, match="Invalid WORKFLOW_RUNTIME_GROUP_NAME value"):
        config._check_runtime_name("WORKFLOW_RUNTIME_GROUP_NAME", name)


@pytest.mark.parametrize(
    "setting", ["WORKFLOW_RUNTIME_USER_NAME", "WORKFLOW_RUNTIME_GROUP_NAME"]
)
def test_invalid_runtime_name_stops_config_loading(monkeypatch, setting):
    """The configuration does not load with an invalid runtime name."""
    import reana_commons.config

    monkeypatch.setattr(reana_commons.config, setting, "1000")
    try:
        with pytest.raises(ValueError, match=f"Invalid {setting} value: '1000'"):
            _reload_config()
    finally:
        monkeypatch.undo()
        _reload_config()


@pytest.mark.parametrize(
    "env_value,expected,warns",
    [(None, 1024, False), ("65536", 65536, False)]
    + [("0", 1024, True), ("-5", 1024, True), ("1MiB", 1024, True)],
)
def test_get_positive_int_env_variable(monkeypatch, caplog, env_value, expected, warns):
    """Fall back to the default for missing, invalid or non-positive values."""
    if env_value is None:
        monkeypatch.delenv("REANA_TEST_POSITIVE_INT", raising=False)
    else:
        monkeypatch.setenv("REANA_TEST_POSITIVE_INT", env_value)
    with caplog.at_level("WARNING"):
        value = config._get_positive_int_env_variable("REANA_TEST_POSITIVE_INT", 1024)
    assert value == expected
    assert ("REANA_TEST_POSITIVE_INT" in caplog.text) == warns


@pytest.mark.parametrize(
    "env_value,expected,warns",
    [("200", 200, False), ("201", 100, True)],
)
def test_get_positive_int_env_variable_with_maximum(
    monkeypatch, caplog, env_value, expected, warns
):
    """Fall back to the default for values above the maximum."""
    monkeypatch.setenv("REANA_TEST_POSITIVE_INT", env_value)
    with caplog.at_level("WARNING"):
        value = config._get_positive_int_env_variable(
            "REANA_TEST_POSITIVE_INT", 100, maximum=200
        )
    assert value == expected
    assert ("at most 200" in caplog.text) == warns


def test_workspace_diff_max_depth_stays_within_recursion_limit(monkeypatch):
    """Refuse comparison depths that could exhaust the recursion limit."""
    monkeypatch.setenv("REANA_WORKSPACE_DIFF_MAX_DEPTH", "1000")
    try:
        assert _reload_config().WORKSPACE_DIFF_MAX_DEPTH == 100
    finally:
        monkeypatch.undo()
        _reload_config()
