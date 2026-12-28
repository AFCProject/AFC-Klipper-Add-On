"""
Unit tests for lib/src/afc_lib/stats/espooler_stats.py

All test objects are built through their real __init__ (mocking only the
Klipper-level dependencies -- config/printer/reactor/pins via MockConfig/
MockPrinter), rather than bypassing construction with __new__.

Covers:
  - EspoolerDir: direction constants
  - AFCEspoolerStats: direction/start_time/end_time getters+setters,
    _convert_value, n20_runtime_fwd/rwd, reset_runtimes, update_database
"""

from __future__ import annotations

import sys
import importlib.util

from unittest.mock import MagicMock
import pytest

from afc_lib.assist import Espooler
from afc_lib.stats import AFCEspoolerStats, EspoolerDir


# ── Helpers ───────────────────────────────────────────────────────────────────
#
# All helpers below build test objects through their real __init__ (mocking
# only the Klipper-level dependencies -- config/printer/reactor/pins). A real
# Espooler is used as AFCEspoolerStats's collaborator since the class reaches
# into espooler_obj.logger/espooler_obj.afc.moonraker.

ESPOOLER_VALUES_CONFIG = {
    "max_motor_rpm": 6000.0,
    "espool_rot_dist": 5.0,
    "spool_ratio": 2.0,
    "full_weight": 1000.0,
    "spool_outer_diameter": 200.0,
    "spool_inner_diameter": 100.0,
    "delta_movement": 10.0,
    "spoolrate": 1.0,
    "kick_start_time": 0.5,
}


def _make_real_espooler(has_rwd=True, has_fwd=True, has_enb=False, debug=False,
                        enable_assist_weight=500.0, weight=100.0, **config_overrides):
    """Builds a real Espooler via its actual __init__, using MockConfig/
    MockPrinter to supply Klipper's config/printer/reactor dependencies."""
    from tests.conftest import MockConfig, MockPrinter, MockAFC

    afc = MockAFC()
    afc.gcode.register_mux_command = MagicMock(wraps=afc.gcode.register_mux_command)
    printer = MockPrinter(afc=afc)
    values = dict(ESPOOLER_VALUES_CONFIG)
    values["enable_assist_weight"] = enable_assist_weight
    values["debug"] = debug
    if has_rwd:
        values["afc_motor_rwd"] = "some_mcu:RWD"
    if has_fwd:
        values["afc_motor_fwd"] = "some_mcu:FWD"
    if has_enb:
        values["afc_motor_enb"] = "some_mcu:ENB"
    values.update(config_overrides)
    config = MockConfig(printer=printer, values=values)

    espooler = Espooler("lane1", config)
    espooler.lane_obj = MagicMock(weight=weight)
    return espooler


def _make_espooler_stats(espooler=None):
    """Build a real AFCEspoolerStats via its actual __init__, then run
    handle_moonraker_stats() (as production code does during PREP) so
    _n20_runtime_fwd/_n20_runtime_rwd are real AFCStats_var objects instead
    of the placeholder ints __init__ leaves them at."""
    espooler = espooler or _make_real_espooler()
    stats = AFCEspoolerStats("lane1", espooler)
    stats.handle_moonraker_stats()
    return stats


# ── EspoolerDir ───────────────────────────────────────────────────────────────

class TestEspoolerDir:
    def test_fwd_constant(self):
        assert EspoolerDir.FWD == "Forwards"

    def test_rwd_constant(self):
        assert EspoolerDir.RWD == "Reverse"


# ── AFCEspoolerStats._convert_value ────────────────────────────────────────────

class TestConvertValue:
    def test_value_under_threshold_stays_seconds(self):
        stats = _make_espooler_stats()
        value, unit = stats._convert_value(5000)
        assert value == 5000
        assert unit == 's'

    def test_value_over_threshold_converts_to_minutes(self):
        """20000 > 9999 -> minutes; the resulting 333.3.. is NOT > 9999,
        so it must not also convert to hours."""
        stats = _make_espooler_stats()
        value, unit = stats._convert_value(20000)
        assert value == pytest.approx(20000 / 60)
        assert unit == 'm'

    def test_value_far_over_threshold_converts_to_hours(self):
        """700000 > 9999 -> minutes (11666.67), which is ALSO > 9999 ->
        hours. Proves the second check re-evaluates the already-divided
        value, not the original."""
        stats = _make_espooler_stats()
        value, unit = stats._convert_value(700000)
        expected = (700000 / 60) / 60
        assert value == pytest.approx(expected)
        assert unit == 'h'


# ── AFCEspoolerStats: n20_runtime_fwd / n20_runtime_rwd ────────────────────────

class TestN20RuntimeProperties:
    def test_fwd_property_formats_seconds(self):
        stats = _make_espooler_stats()
        stats._n20_runtime_fwd.value = 12.3456
        assert stats.n20_runtime_fwd == "12.35s"

    def test_rwd_property_formats_seconds(self):
        stats = _make_espooler_stats()
        stats._n20_runtime_rwd.value = 8.0
        assert stats.n20_runtime_rwd == "8.00s"

    def test_fwd_property_formats_minutes(self):
        stats = _make_espooler_stats()
        stats._n20_runtime_fwd.value = 20000
        assert stats.n20_runtime_fwd == f"{20000/60:.2f}m"


# ── AFCEspoolerStats: direction setter ────────────────────────────────────────

class TestAFCEspoolerStatsDirection:
    def test_direction_set_when_none(self):
        stats = _make_espooler_stats()
        stats.direction = EspoolerDir.FWD
        assert stats._direction == EspoolerDir.FWD

    def test_direction_not_overwritten_when_already_set(self):
        stats = _make_espooler_stats()
        stats._direction = EspoolerDir.FWD
        stats.direction = EspoolerDir.RWD
        assert stats._direction == EspoolerDir.FWD

    def test_direction_getter_returns_current_value(self):
        stats = _make_espooler_stats()
        stats._direction = EspoolerDir.RWD
        assert stats.direction == EspoolerDir.RWD


# ── AFCEspoolerStats: start_time setter ───────────────────────────────────────

class TestAFCEspoolerStatsStartTime:
    def test_start_time_set_when_none(self):
        stats = _make_espooler_stats()
        stats.start_time = 100.0
        assert stats._direction_start == 100.0

    def test_start_time_not_overwritten_when_set(self):
        stats = _make_espooler_stats()
        stats._direction_start = 50.0
        stats.start_time = 200.0
        assert stats._direction_start == 50.0

    def test_start_time_getter_returns_current_value(self):
        stats = _make_espooler_stats()
        stats._direction_start = 77.0
        assert stats.start_time == 77.0

# ── AFCEspoolerStats: end_time setter ─────────────────────────────────────────

class TestAFCEspoolerStatsEndTime:
    def test_end_time_when_no_direction_does_nothing(self):
        """If _direction is None, end_time setter returns early (no delta calc)."""
        stats = _make_espooler_stats()
        stats.end_time = 200.0
        assert stats._direction is None  # nothing changed

    def test_end_time_getter_returns_current_value(self):
        stats = _make_espooler_stats()
        stats._direction_end = 88.0
        assert stats.end_time == 88.0

    def test_fwd_runtime_incremented(self):
        stats = _make_espooler_stats()
        stats._direction = EspoolerDir.FWD
        stats._direction_start = 100.0
        stats._n20_runtime_fwd.value = 0
        stats.end_time = 105.0
        assert stats._fwd_updated is True
        assert stats._n20_runtime_fwd.value == 5.0

    def test_rwd_runtime_incremented(self):
        stats = _make_espooler_stats()
        stats._direction = EspoolerDir.RWD
        stats._direction_start = 100.0
        stats._n20_runtime_rwd.value = 0
        stats.end_time = 108.0
        assert stats._rwd_updated is True
        assert stats._n20_runtime_rwd.value == 8.0

    def test_state_reset_after_end_time_set(self):
        stats = _make_espooler_stats()
        stats._direction = EspoolerDir.FWD
        stats._direction_start = 100.0
        stats.end_time = 105.0
        assert stats._direction is None
        assert stats._direction_start is None
        assert stats._direction_end is None

    def test_no_delta_when_end_not_after_start(self):
        """When end_time <= start_time, no delta is applied."""
        stats = _make_espooler_stats()
        stats._direction = EspoolerDir.FWD
        stats._direction_start = 100.0
        stats._n20_runtime_fwd.value = 0
        stats.end_time = 99.0  # end < start → no update
        assert stats._fwd_updated is False


# ── AFCEspoolerStats: reset_runtimes ─────────────────────────────────────────

class TestResetRuntimes:
    def test_fwd_reset_to_zero_and_pushed_to_moonraker(self):
        stats = _make_espooler_stats()
        stats._n20_runtime_fwd.value = 42
        stats.reset_runtimes()
        assert stats._n20_runtime_fwd.value == 0
        assert stats._n20_runtime_fwd.new_average is True
        key = f"{stats._n20_runtime_fwd.parent_name}.{stats._n20_runtime_fwd.name}"
        assert stats._n20_runtime_fwd.moonraker._stats[key] == 0

    def test_rwd_reset_to_zero_and_pushed_to_moonraker(self):
        stats = _make_espooler_stats()
        stats._n20_runtime_rwd.value = 17
        stats.reset_runtimes()
        assert stats._n20_runtime_rwd.value == 0
        assert stats._n20_runtime_rwd.new_average is True
        key = f"{stats._n20_runtime_rwd.parent_name}.{stats._n20_runtime_rwd.name}"
        assert stats._n20_runtime_rwd.moonraker._stats[key] == 0


# ── AFCEspoolerStats: update_database ────────────────────────────────────────

class TestUpdateDatabase:
    def test_fwd_database_updated_when_flag_set(self):
        stats = _make_espooler_stats()
        stats._fwd_updated = True
        stats._n20_runtime_fwd.value = 5.0
        stats.update_database()
        key = f"{stats._n20_runtime_fwd.parent_name}.{stats._n20_runtime_fwd.name}"
        assert stats._n20_runtime_fwd.moonraker._stats[key] == 5.0
        assert stats._fwd_updated is False

    def test_rwd_database_updated_when_flag_set(self):
        stats = _make_espooler_stats()
        stats._rwd_updated = True
        stats._n20_runtime_rwd.value = 7.0
        stats.update_database()
        key = f"{stats._n20_runtime_rwd.parent_name}.{stats._n20_runtime_rwd.name}"
        assert stats._n20_runtime_rwd.moonraker._stats[key] == 7.0
        assert stats._rwd_updated is False

    def test_no_update_when_neither_flag_set(self):
        stats = _make_espooler_stats()
        stats._n20_runtime_fwd.value = 5.0
        stats._n20_runtime_rwd.value = 7.0
        stats.update_database()
        # Neither _fwd_updated nor _rwd_updated was set, so update_database()
        # should never have pushed these values into moonraker's stats dict
        fwd_key = f"{stats._n20_runtime_fwd.parent_name}.{stats._n20_runtime_fwd.name}"
        rwd_key = f"{stats._n20_runtime_rwd.parent_name}.{stats._n20_runtime_rwd.name}"
        assert fwd_key not in stats._n20_runtime_fwd.moonraker._stats
        assert rwd_key not in stats._n20_runtime_rwd.moonraker._stats



# ═════════════════════════════════════════════════════════════════════════
# Module-level import guard
# ═════════════════════════════════════════════════════════════════════════

def _exec_espooler_stats_with_blocked_dependency(blocked_module_name):
    """Execute a throw-away copy of afc_lib/stats/espooler_stats.py's
    module-level code with `blocked_module_name` forced to fail import, to
    exercise the file's top-level ``try: from X import Y / except: raise
    error(...)`` guard.

    This never touches the real, already-imported
    ``afc_lib.stats.espooler_stats`` module that the rest of this test suite
    depends on: the copy is loaded under a throwaway module name and
    discarded afterward, whether or not it raises. Blocking an import via
    ``sys.modules[name] = None`` is a standard Python mechanism -- it makes
    any ``import``/``from ... import`` of that name raise ImportError
    immediately, without touching the module itself.

    Cleanup restores the *exact same* pre-existing module object in
    sys.modules (not just removes the block) -- simply deleting the entry
    would let it get re-imported fresh the next time anything touches it,
    producing new, distinct class objects that no longer match what other
    test files already imported and bound references to.
    """
    import afc_lib.stats.espooler_stats as real_module
    fresh_name = "afc_lib.stats.espooler_stats_import_guard_probe"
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
    """Covers the single module-level `try/except: raise error(...)` guard
    in afc_lib/stats/espooler_stats.py, around its import of
    afc_lib.stats.stats.AFCStats_var.

    afc_lib/stats/espooler_stats.py imports `error` from `configfile`
    -- under this test suite's Klipper stubs that's a distinct exception
    type from configparser.Error, so we import it fresh here rather than
    assuming configparser.Error applies."""

    def test_afc_stats_stats_import_failure_raises_configfile_error(self):
        from configfile import error as KlipperError
        with pytest.raises(KlipperError) as exc_info:
            _exec_espooler_stats_with_blocked_dependency("afc_lib.stats.stats")
        assert str(exc_info.value).startswith(
            "Error when trying to import afc_lib.stats.stats")
