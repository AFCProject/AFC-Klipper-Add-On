# Unit tests for extras/AFC_Toolchanger.py

from __future__ import annotations

import configparser
import importlib.util
import sys

import pytest

from extras.AFC_ktc import AfcKtc
from extras.AFC_Toolchanger import load_config, load_config_prefix


def _make_config():
    from tests.conftest import MockAFC, MockConfig, MockPrinter
    printer = MockPrinter(afc=MockAFC())
    return MockConfig(name="AFC_Toolchanger my_tc", printer=printer)


class TestLoadConfigPrefix:
    def test_returns_a_klipper_toolchanger_unit(self):
        instance = load_config_prefix(_make_config())
        assert isinstance(instance, AfcKtc)
        assert instance.name == "my_tc"


class TestLoadConfig:
    def test_returns_a_klipper_toolchanger_unit(self):
        instance = load_config(_make_config())
        assert isinstance(instance, AfcKtc)
        assert instance.name == "my_tc"


def _exec_afc_toolchanger_with_blocked_dependency(blocked_module_name):
    """Execute a throw-away copy of extras/AFC_Toolchanger.py with
    `blocked_module_name` forced to fail import, to exercise its module-level
    import guards. The real imported module is left untouched."""
    import extras.AFC_Toolchanger as real_module
    fresh_name = "extras.AFC_Toolchanger_import_guard_probe"
    original_blocked_module = sys.modules.get(blocked_module_name)
    sys.modules[blocked_module_name] = None
    try:
        spec = importlib.util.spec_from_file_location(fresh_name, real_module.__file__)
        fresh = importlib.util.module_from_spec(spec)
        sys.modules[fresh_name] = fresh
        try:
            spec.loader.exec_module(fresh)
        finally:
            sys.modules.pop(fresh_name, None)
    finally:
        if original_blocked_module is not None:
            sys.modules[blocked_module_name] = original_blocked_module
        else:
            sys.modules.pop(blocked_module_name, None)


class TestModuleImportGuard:
    """Covers the module-level `try/except: raise error(...)` guards in
    AFC_Toolchanger.py, one per dependency import."""

    def test_afc_utils_import_failure_raises_configparser_error(self):
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_toolchanger_with_blocked_dependency("extras.AFC_utils")
        assert str(exc_info.value).startswith(
            "Error when trying to import AFC_utils.ERROR_STR"
        )

    def test_afc_ktc_import_failure_raises_configparser_error(self):
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_toolchanger_with_blocked_dependency("extras.AFC_ktc")
        assert str(exc_info.value).startswith(
            "Error trying to import AFC_ktc, please rerun install-afc.sh"
        )
