"""
Unit tests for extras/AFC_buffer.py

Covers:
  - load_config_prefix: dispatches to AFCBuffer/AFCFPSBuffer by buffer type
  - module-level import guard around afc_lib.buffer
"""

from __future__ import annotations

import sys
import importlib.util
import configparser

from unittest.mock import MagicMock, patch
import pytest

from extras.AFC_buffer import load_config_prefix
from afc_lib.buffer import AFCBuffer, AFCFPSBuffer


class _FakeADC:
    """Stand-in for the Klipper/Kalico ADC pin object, just enough surface
    for AFCFPSBuffer.__init__ to complete construction."""

    def __init__(self):
        self._mcu = MagicMock()
        self.setup_minmax = MagicMock()
        self.setup_adc_sample = MagicMock()
        self.setup_adc_callback = MagicMock()

    def get_mcu(self):
        return self._mcu


class TestLoadConfigPrefix:
    def test_switched_type_builds_afcbuffer(self):
        from tests.conftest import MockConfig, MockPrinter, MockAFC
        afc = MockAFC()
        printer = MockPrinter(afc=afc)
        config = MockConfig(name="AFC_buffer TN", printer=printer,
                            values={"type": "switched", "advance_pin": "PA0",
                                    "trailing_pin": "PA1"})
        with patch("afc_lib.buffer.switched.add_filament_switch",
                   return_value=(MagicMock(), MagicMock())):
            result = load_config_prefix(config)
        assert isinstance(result, AFCBuffer)
        assert not isinstance(result, AFCFPSBuffer)

    def test_default_type_builds_afcbuffer(self):
        from tests.conftest import MockConfig, MockPrinter, MockAFC
        afc = MockAFC()
        printer = MockPrinter(afc=afc)
        config = MockConfig(name="AFC_buffer TN", printer=printer,
                            values={"advance_pin": "PA0", "trailing_pin": "PA1"})
        with patch("afc_lib.buffer.switched.add_filament_switch",
                   return_value=(MagicMock(), MagicMock())):
            result = load_config_prefix(config)
        assert isinstance(result, AFCBuffer)

    def test_fps_psf_type_builds_afcfpsbuffer(self):
        from tests.conftest import MockConfig, MockPrinter, MockAFC
        afc = MockAFC()
        printer = MockPrinter(afc=afc)
        printer.lookup_object("pins").setup_pin = MagicMock(return_value=_FakeADC())
        config = MockConfig(name="AFC_FPS FPS1", printer=printer,
                            values={"type": "FPS_PSF", "adc_pin": "PA5"})
        result = load_config_prefix(config)
        assert isinstance(result, AFCFPSBuffer)

    def test_comp_type_builds_afcfpsbuffer(self):
        """type=COMP shares AFCFPSBuffer with FPS_PSF (see the
        AFC_stepper.py FPS_PSF-endstop tests for the one place their
        behavior actually diverges)."""
        from tests.conftest import MockConfig, MockPrinter, MockAFC
        afc = MockAFC()
        printer = MockPrinter(afc=afc)
        printer.lookup_object("pins").setup_pin = MagicMock(return_value=_FakeADC())
        config = MockConfig(name="AFC_FPS FPS1", printer=printer,
                            values={"type": "COMP", "adc_pin": "PA5"})
        result = load_config_prefix(config)
        assert isinstance(result, AFCFPSBuffer)

    def test_unrecognized_type_raises(self):
        from tests.conftest import MockConfig, MockPrinter, MockAFC
        afc = MockAFC()
        printer = MockPrinter(afc=afc)
        config = MockConfig(name="AFC_buffer TN", printer=printer, values={"type": "bogus"})
        with pytest.raises(Exception, match="not valid"):
            load_config_prefix(config)


# ═════════════════════════════════════════════════════════════════════════
# Module-level import guard
# ═════════════════════════════════════════════════════════════════════════

def _exec_afc_buffer_with_blocked_dependency(blocked_module_name):
    """Execute a throw-away copy of extras/AFC_buffer.py's module-level code
    with `blocked_module_name` forced to fail import, to exercise the file's
    top-level ``try: from X import Y / except: raise error(...)`` guard.

    This never touches the real, already-imported ``extras.AFC_buffer``
    module that the rest of this test suite depends on: the copy is loaded
    under a throwaway module name and discarded afterward, whether or not it
    raises. Blocking an import via ``sys.modules[name] = None`` is a standard
    Python mechanism, it makes any ``import``/``from ... import`` of that
    name raise ImportError immediately, without touching the module itself.

    Cleanup restores the exact same pre-existing module object in
    sys.modules, not just removes the block, since simply deleting the entry
    would let it get re-imported fresh the next time anything touches it,
    producing new, distinct class objects that no longer match what other
    test files already imported and bound references to.
    """
    import extras.AFC_buffer as real_module
    fresh_name = "extras.AFC_buffer_import_guard_probe"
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
    """Covers the module-level try/except: raise error(...) guard around
    AFC_buffer.py's import of afc_lib.buffer."""

    def test_afc_lib_buffer_import_failure_raises_configparser_error(self):
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_buffer_with_blocked_dependency("afc_lib.buffer")
        assert str(exc_info.value).startswith(
            "Error when trying to import afc_lib.buffer")
