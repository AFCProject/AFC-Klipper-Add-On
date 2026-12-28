"""
Unit tests for lib/src/afc_lib/assist/espooler.py

All test objects are built through their real __init__ (mocking only the
Klipper-level dependencies -- config/printer/reactor/pins via MockConfig/
MockPrinter), rather than bypassing construction with __new__.

Covers:
  - Espooler: init (pin-combination branches, macro registration),
    handle_ready, handle_connect, handle_moonraker_connect,
    timer_stats_callback, timer_callback (incl. its 4-condition guard),
    _get_print_time, _kick_start, set_enable_pin, do_assist_move,
    move_forwards/move_reverse, assist, break_espooler, enable_timer/
    disable_timer, get_spooler_stats, and all cmd_* gcode macros
  - Module-level import guards around afc_lib.utils.ERROR_STR,
    afc_lib.assist.motor, afc_lib.assist.espooler_values, and
    afc_lib.stats.espooler_stats
"""

from __future__ import annotations

import math
import sys
import importlib.util

from unittest.mock import MagicMock
import pytest

from afc_lib.assist import AFCassistMotor, Espooler
from afc_lib.stats import AFCEspoolerStats, EspoolerDir

PIN_MIN_TIME = 0.100  # Must match source constant


# ── Helpers ───────────────────────────────────────────────────────────────────
#
# All helpers below build test objects through their real __init__ (mocking
# only the Klipper-level dependencies -- config/printer/reactor/pins).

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


def _expected_cruise_time(weight, cfg=ESPOOLER_VALUES_CONFIG):
    """Independently computes the same formula as Espooler_values.calculate_cruise_time,
    so tests aren't just trusting the code under test to grade itself."""
    rps = cfg["max_motor_rpm"] / 60
    outer_circ = cfg["spool_outer_diameter"] * math.pi
    delta_circ = (cfg["spool_outer_diameter"] - cfg["spool_inner_diameter"]) * math.pi
    spool_rot_s = (cfg["espool_rot_dist"] * (rps / cfg["spool_ratio"])) / outer_circ
    w_r = ((weight / cfg["full_weight"]) + 1) * delta_circ
    return cfg["delta_movement"] / w_r / spool_rot_s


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


def _connect_stats(espooler):
    """Populates espooler.stats with a real AFCEspoolerStats, without going
    through the rest of handle_connect's lane_obj.unit_obj fallback logic --
    for tests that only need a working .stats collaborator."""
    espooler.stats = AFCEspoolerStats(espooler.name, espooler)
    espooler.stats.handle_moonraker_stats()
    return espooler.stats


# ── Espooler.__init__ ───────────────────────────────────────────────────────

class TestEspoolerInit:
    def test_rwd_only_constructs_rwd_motor_no_macros(self):
        espooler = _make_real_espooler(has_rwd=True, has_fwd=False, has_enb=False)
        assert isinstance(espooler.afc_motor_rwd, AFCassistMotor)
        assert espooler.afc_motor_fwd is None
        assert espooler.afc_motor_enb is None

    def test_fwd_only_constructs_fwd_motor_and_registers_macros(self):
        espooler = _make_real_espooler(has_rwd=False, has_fwd=True, has_enb=False)
        assert isinstance(espooler.afc_motor_fwd, AFCassistMotor)
        registered = [c.args[0] for c in espooler.afc.gcode.register_mux_command.call_args_list]
        assert "SET_ESPOOLER_VALUES" in registered
        assert "TEST_ESPOOLER_ASSIST" in registered
        assert "ENABLE_ESPOOLER_ASSIST" in registered
        assert "DISABLE_ESPOOLER_ASSIST" in registered

    def test_no_fwd_pin_registers_no_espooler_macros(self):
        espooler = _make_real_espooler(has_rwd=True, has_fwd=False, has_enb=False)
        espooler.afc.gcode.register_mux_command.assert_not_called()

    def test_enb_pin_constructs_enb_motor(self):
        espooler = _make_real_espooler(has_enb=True)
        assert isinstance(espooler.afc_motor_enb, AFCassistMotor)

    def test_no_enb_pin_leaves_enb_none(self):
        espooler = _make_real_espooler(has_enb=False)
        assert espooler.afc_motor_enb is None

    def test_fwd_or_rwd_present_registers_reset_motor_time_macro(self):
        espooler = _make_real_espooler(has_rwd=True, has_fwd=False)
        espooler.function.register_mux_command.assert_called_once()
        assert espooler.function.register_mux_command.call_args.args[1] == "AFC_RESET_MOTOR_TIME"

    def test_neither_fwd_nor_rwd_skips_reset_motor_time_macro(self):
        espooler = _make_real_espooler(has_rwd=False, has_fwd=False)
        espooler.function.register_mux_command.assert_not_called()

    def test_name_stored(self):
        espooler = _make_real_espooler()
        assert espooler.name == "lane1"

    def test_lane_obj_initially_none(self):
        from tests.conftest import MockConfig, MockPrinter, MockAFC
        afc = MockAFC()
        printer = MockPrinter(afc=afc)
        config = MockConfig(printer=printer, values=dict(ESPOOLER_VALUES_CONFIG))
        espooler = Espooler("lane1", config)
        assert espooler.lane_obj is None

    def test_past_extruder_position_initially_negative_one(self):
        espooler = _make_real_espooler()
        assert espooler.past_extruder_position == -1


# ── Espooler.handle_ready ───────────────────────────────────────────────────

class TestHandleReady:
    def test_fwd_present_starts_stats_timer(self):
        espooler = _make_real_espooler(has_rwd=False, has_fwd=True)
        espooler.reactor.update_timer = MagicMock()
        espooler.reactor.monotonic = MagicMock(return_value=1000.0)

        espooler.handle_ready()

        espooler.reactor.update_timer.assert_called_once_with(
            espooler.stats_timer, 1030.0)
        assert espooler.logger.messages == []

    def test_rwd_present_starts_stats_timer(self):
        espooler = _make_real_espooler(has_rwd=True, has_fwd=False)
        espooler.reactor.update_timer = MagicMock()
        espooler.reactor.monotonic = MagicMock(return_value=500.0)

        espooler.handle_ready()

        espooler.reactor.update_timer.assert_called_once_with(
            espooler.stats_timer, 530.0)
        assert espooler.logger.messages == []

    def test_neither_motor_logs_and_does_not_start_timer(self):
        espooler = _make_real_espooler(has_rwd=False, has_fwd=False)
        espooler.reactor.update_timer = MagicMock()

        espooler.handle_ready()

        espooler.reactor.update_timer.assert_not_called()
        assert espooler.logger.messages == [("debug", "Not starting timer for lane1")]


# ── Espooler.handle_connect ─────────────────────────────────────────────────

class TestEspoolerHandleConnect:
    def _make_lane_obj(self):
        lane = MagicMock()
        lane.printer = "sentinel_printer"
        lane.outer_diameter = 111.0
        lane.inner_diameter = 22.0
        lane.max_motor_rpm = 3000.0
        lane.unit_obj.n20_break_delay_time = 0.25
        lane.unit_obj.timer_delay = 1.5
        lane.unit_obj.enable_assist = True
        lane.unit_obj.enable_assist_weight = 750.0
        lane.unit_obj.debug = True
        lane.unit_obj.enable_kick_start = True
        lane.unit_obj.kick_start_time = 0.9
        lane.unit_obj.espool_rot_dist = 9.0
        lane.unit_obj.delta_movement = 8.0
        lane.unit_obj.scaling = 2.0
        lane.unit_obj.spool_ratio = 4.0
        lane.unit_obj.full_weight = 1500.0
        return lane

    def test_unset_fields_fall_back_to_unit_obj(self):
        espooler = _make_real_espooler(
            n20_break_delay_time=None, timer_delay=None, enable_assist=None,
            enable_assist_weight=None, debug=None, enable_kick_start=None,
        )
        lane = self._make_lane_obj()

        espooler.handle_connect(lane)

        assert espooler.n20_break_delay_time == 0.25
        assert espooler.timer_delay == 1.5
        assert espooler.enable_assist is True
        assert espooler.enable_assist_weight == 750.0
        assert espooler.debug is True
        assert espooler.enable_kick_start is True

    def test_already_set_fields_not_overridden(self):
        espooler = _make_real_espooler(
            n20_break_delay_time=0.1, timer_delay=2.0, enable_assist=False,
            enable_assist_weight=100.0, debug=False, enable_kick_start=False,
        )
        lane = self._make_lane_obj()

        espooler.handle_connect(lane)

        assert espooler.n20_break_delay_time == 0.1
        assert espooler.timer_delay == 2.0
        assert espooler.enable_assist is False
        assert espooler.enable_assist_weight == 100.0
        assert espooler.debug is False
        assert espooler.enable_kick_start is False

    def test_stats_becomes_real_afc_espooler_stats(self):
        espooler = _make_real_espooler()
        lane = self._make_lane_obj()
        assert espooler.stats is None

        espooler.handle_connect(lane)

        assert isinstance(espooler.stats, AFCEspoolerStats)

    def test_lane_obj_stored(self):
        espooler = _make_real_espooler()
        lane = self._make_lane_obj()

        espooler.handle_connect(lane)

        assert espooler.lane_obj is lane

    def test_espooler_values_handle_connect_delegated(self):
        espooler = _make_real_espooler()
        lane = self._make_lane_obj()

        espooler.handle_connect(lane)

        # espooler_values.handle_connect recomputes cruise_time from full_weight
        assert espooler.espooler_values.cruise_time == pytest.approx(
            _expected_cruise_time(ESPOOLER_VALUES_CONFIG["full_weight"]))


# ── Espooler.handle_moonraker_connect ───────────────────────────────────────

class TestHandleMoonrakerConnect:
    def test_delegates_to_stats(self):
        espooler = _make_real_espooler()
        espooler.handle_connect(MagicMock(unit_obj=MagicMock()))
        espooler.stats.handle_moonraker_stats = MagicMock()

        espooler.handle_moonraker_connect()

        espooler.stats.handle_moonraker_stats.assert_called_once_with()


# ── Espooler.timer_stats_callback ───────────────────────────────────────────

class TestTimerStatsCallback:
    def test_updates_database_when_not_printing(self):
        espooler = _make_real_espooler()
        espooler.handle_connect(MagicMock(unit_obj=MagicMock()))
        espooler.afc.function.is_printing = MagicMock(return_value=False)
        espooler.stats.update_database = MagicMock()
        espooler.reactor.monotonic = MagicMock(return_value=100.0)

        result = espooler.timer_stats_callback(0.0)

        espooler.afc.function.is_printing.assert_called_once_with(True)
        espooler.stats.update_database.assert_called_once()
        assert result == 130.0

    def test_skips_update_when_printing(self):
        espooler = _make_real_espooler()
        espooler.handle_connect(MagicMock(unit_obj=MagicMock()))
        espooler.afc.function.is_printing = MagicMock(return_value=True)
        espooler.stats.update_database = MagicMock()

        espooler.timer_stats_callback(0.0)

        espooler.stats.update_database.assert_not_called()


# ── Espooler.timer_callback ─────────────────────────────────────────────────

class TestTimerCallback:
    def _setup(self, enable_assist=True, in_print=True, is_paused=False, in_toolchange=False,
              past_extruder_position=-1, extruder_pos=0.0, delta_movement=5.0, debug=False):
        espooler = _make_real_espooler(delta_movement=delta_movement, debug=debug)
        espooler.enable_assist = enable_assist
        espooler.afc.function.in_print = MagicMock(return_value=in_print)
        espooler.afc.function.is_paused = MagicMock(return_value=is_paused)
        espooler.afc.in_toolchange = in_toolchange
        espooler.afc.function.get_extruder_pos = MagicMock(return_value=extruder_pos)
        espooler.past_extruder_position = past_extruder_position
        espooler.do_assist_move = MagicMock()
        espooler.reactor.monotonic = MagicMock(return_value=1000.0)
        espooler.timer_delay = 2.0
        return espooler

    def test_returns_monotonic_plus_timer_delay_regardless_of_branch(self):
        espooler = self._setup(enable_assist=False)
        result = espooler.timer_callback(0.0)
        assert result == 1002.0
        assert espooler.logger.messages == []

    def test_enable_assist_false_blocks_even_when_others_true(self):
        espooler = self._setup(enable_assist=False, in_print=True, is_paused=False, in_toolchange=False)
        espooler.timer_callback(0.0)
        espooler.afc.function.get_extruder_pos.assert_not_called()
        assert espooler.logger.messages == []

    def test_not_in_print_blocks_even_when_others_true(self):
        espooler = self._setup(enable_assist=True, in_print=False, is_paused=False, in_toolchange=False)
        espooler.timer_callback(0.0)
        espooler.afc.function.get_extruder_pos.assert_not_called()
        assert espooler.logger.messages == []

    def test_is_paused_blocks_even_when_others_true(self):
        espooler = self._setup(enable_assist=True, in_print=True, is_paused=True, in_toolchange=False)
        espooler.timer_callback(0.0)
        espooler.afc.function.get_extruder_pos.assert_not_called()
        assert espooler.logger.messages == []

    def test_in_toolchange_blocks_even_when_others_true(self):
        espooler = self._setup(enable_assist=True, in_print=True, is_paused=False, in_toolchange=True)
        espooler.timer_callback(0.0)
        espooler.afc.function.get_extruder_pos.assert_not_called()
        assert espooler.logger.messages == []

    def test_all_conditions_true_proceeds(self):
        espooler = self._setup(enable_assist=True, in_print=True, is_paused=False, in_toolchange=False)
        espooler.timer_callback(0.0)
        espooler.afc.function.get_extruder_pos.assert_called_once_with(0.0, -1)
        assert espooler.logger.messages == []  # debug defaults to False

    def test_initial_position_negative_one_just_records_position(self):
        espooler = self._setup(past_extruder_position=-1, extruder_pos=42.0)
        espooler.timer_callback(0.0)
        assert espooler.past_extruder_position == 42.0
        espooler.do_assist_move.assert_not_called()
        assert espooler.logger.messages == []

    def test_delta_exceeds_threshold_triggers_assist_move(self):
        espooler = self._setup(past_extruder_position=10.0, extruder_pos=20.0, delta_movement=5.0)
        espooler._get_print_time = MagicMock(return_value=999.0)
        espooler.timer_callback(0.0)
        assert espooler.past_extruder_position == 20.0
        espooler.do_assist_move.assert_called_once_with(999.0)
        assert espooler.logger.messages == []

    def test_delta_within_threshold_does_not_trigger_assist_move(self):
        espooler = self._setup(past_extruder_position=10.0, extruder_pos=12.0, delta_movement=5.0)
        espooler.timer_callback(0.0)
        assert espooler.past_extruder_position == 10.0
        espooler.do_assist_move.assert_not_called()
        assert espooler.logger.messages == []

    def test_debug_true_logs_message(self):
        espooler = self._setup(past_extruder_position=10.0, extruder_pos=20.0, delta_movement=5.0, debug=True)
        espooler._get_print_time = MagicMock(return_value=999.0)
        espooler.timer_callback(1.5)
        expected = "Timer Callback 1.500 e:20.000 d:10.000 p:20.000"
        assert espooler.logger.messages == [("info", expected)]

    def test_debug_false_no_log(self):
        espooler = self._setup(past_extruder_position=10.0, extruder_pos=20.0, delta_movement=5.0, debug=False)
        espooler.timer_callback(0.0)
        assert espooler.logger.messages == []


# ── Espooler._get_print_time ────────────────────────────────────────────────

class TestGetPrintTime:
    def test_uses_current_monotonic_when_systime_none(self):
        espooler = _make_real_espooler()
        espooler.reactor.monotonic = MagicMock(return_value=100.0)
        espooler.mcu.estimated_print_time = MagicMock(return_value=555.0)

        result = espooler._get_print_time(None)

        espooler.mcu.estimated_print_time.assert_called_once_with(100.0 + PIN_MIN_TIME)
        assert result == 555.0

    def test_uses_provided_systime_when_given(self):
        espooler = _make_real_espooler()
        espooler.reactor.monotonic = MagicMock(return_value=100.0)
        espooler.mcu.estimated_print_time = MagicMock(return_value=777.0)

        result = espooler._get_print_time(200.0)

        espooler.mcu.estimated_print_time.assert_called_once_with(200.0)
        assert result == 777.0

    def test_clamps_to_minimum_pin_time_when_systime_too_close(self):
        espooler = _make_real_espooler()
        espooler.reactor.monotonic = MagicMock(return_value=100.0)
        espooler.mcu.estimated_print_time = MagicMock(return_value=42.0)

        espooler._get_print_time(100.01)

        espooler.mcu.estimated_print_time.assert_called_once_with(100.0 + PIN_MIN_TIME)


# ── Espooler._kick_start ────────────────────────────────────────────────────

class TestKickStart:
    def test_forward_calls_move_forwards_not_move_reverse(self):
        espooler = _make_real_espooler()
        espooler.move_forwards = MagicMock()
        espooler.move_reverse = MagicMock()

        result = espooler._kick_start(1000.0, reverse=False)

        espooler.move_forwards.assert_called_once_with(1000.0, 1)
        espooler.move_reverse.assert_not_called()
        assert result == pytest.approx(1000.0 + espooler.espooler_values.kick_start_time)

    def test_reverse_calls_move_reverse_not_move_forwards(self):
        espooler = _make_real_espooler()
        espooler.move_forwards = MagicMock()
        espooler.move_reverse = MagicMock()

        result = espooler._kick_start(1000.0, reverse=True)

        espooler.move_reverse.assert_called_once_with(1000.0, 1)
        espooler.move_forwards.assert_not_called()
        assert result == pytest.approx(1000.0 + espooler.espooler_values.kick_start_time)

    def test_default_direction_is_forward(self):
        espooler = _make_real_espooler()
        espooler.move_forwards = MagicMock()
        espooler.move_reverse = MagicMock()

        espooler._kick_start(1000.0)

        espooler.move_forwards.assert_called_once()
        espooler.move_reverse.assert_not_called()


# ── Espooler.set_enable_pin ─────────────────────────────────────────────────

class TestSetEnablePin:
    def test_enb_present_and_value_zero_sets_end_time(self):
        espooler = _make_real_espooler(has_enb=True)
        _connect_stats(espooler)
        espooler.afc_motor_enb.last_value = 1.0  # so _set_pin sees a real transition
        espooler.stats._direction = EspoolerDir.FWD  # avoid end_time's own no-op guard
        espooler.stats._direction_start = 500.0  # must be set + < print_time for the real setter to run cleanly

        espooler.set_enable_pin(1000.0, 0)

        assert espooler.afc_motor_enb.last_value == 0
        # end_time's setter resets _direction_end back to None once it
        # applies the delta -- confirm it actually ran via the real
        # observable side effect (the runtime delta) rather than the
        # transient getter.
        assert espooler.stats._n20_runtime_fwd.value == 500.0
        assert espooler.stats.start_time is None

    def test_enb_present_and_nonzero_value_sets_start_time(self):
        espooler = _make_real_espooler(has_enb=True)
        _connect_stats(espooler)

        espooler.set_enable_pin(1000.0, 1)

        assert espooler.afc_motor_enb.last_value == 1
        assert espooler.stats.start_time == 1000.0
        assert espooler.stats.end_time is None

    def test_enb_absent_still_sets_end_time_for_zero_value(self):
        espooler = _make_real_espooler(has_enb=False)
        _connect_stats(espooler)
        espooler.stats._direction = EspoolerDir.FWD  # avoid end_time's own no-op guard
        espooler.stats._direction_start = 500.0  # must be set + < print_time for the real setter to run cleanly

        espooler.set_enable_pin(1000.0, 0)

        assert espooler.stats._n20_runtime_fwd.value == 500.0

    def test_enb_absent_still_sets_start_time_for_nonzero_value(self):
        espooler = _make_real_espooler(has_enb=False)
        _connect_stats(espooler)

        espooler.set_enable_pin(1000.0, 1)

        assert espooler.stats.start_time == 1000.0


# ── do_assist_move ──────────────────────────────────────────────────────────
class TestDoAssistMove:

    def test_returns_early_when_no_fwd_motor(self):
        espooler = _make_real_espooler(has_fwd=False, debug=True)
        espooler._kick_start = MagicMock()
        espooler.move_forwards = MagicMock()
        espooler.set_enable_pin = MagicMock()

        espooler.do_assist_move(1000.0)

        espooler._kick_start.assert_not_called()
        espooler.move_forwards.assert_not_called()
        espooler.set_enable_pin.assert_not_called()
        assert espooler.logger.messages == []

    def test_does_not_return_early_when_rwd_missing_but_fwd_defined(self):
        """Regression test: do_assist_move only ever operates on afc_motor_fwd
        internally (kick-start/move_forwards/final _set_pin), never on
        afc_motor_rwd -- so a lane with rwd undefined but fwd defined must
        still run the assist move, not be skipped."""
        espooler = _make_real_espooler(has_rwd=False, has_fwd=True,
                                       weight=100.0, enable_assist_weight=500.0)
        espooler._kick_start = MagicMock(return_value=1050.0)
        espooler.move_forwards = MagicMock()
        espooler.set_enable_pin = MagicMock()

        espooler.do_assist_move(1000.0)

        espooler._kick_start.assert_called_once_with(1000.0)
        espooler.move_forwards.assert_called_once_with(1050.0, 1)
        espooler.set_enable_pin.assert_called_once()
        assert espooler.logger.messages == []  # debug defaults to False

    def test_uses_provided_print_time_without_calling_get_print_time(self):
        # weight above threshold keeps this isolated to just the ternary
        espooler = _make_real_espooler(weight=900.0, enable_assist_weight=500.0)
        espooler._get_print_time = MagicMock()

        espooler.do_assist_move(1000.0)

        espooler._get_print_time.assert_not_called()
        assert espooler.logger.messages == []

    def test_computes_print_time_when_none_provided(self):
        espooler = _make_real_espooler(weight=900.0, enable_assist_weight=500.0)
        espooler._get_print_time = MagicMock(return_value=2000.0)
        espooler.espooler_values.cruise_time = 0.0  # simulate handle_connect having run

        espooler.do_assist_move(None)

        espooler._get_print_time.assert_called_once_with()
        assert espooler.logger.messages == []

    def test_weight_below_threshold_triggers_assist_move(self):
        espooler = _make_real_espooler(weight=100.0, enable_assist_weight=500.0)
        espooler._kick_start = MagicMock(return_value=1050.0)
        espooler.move_forwards = MagicMock()
        espooler.set_enable_pin = MagicMock()
        # move_forwards is mocked away for isolation, but in the real flow it
        # would have set afc_motor_fwd to 1 before the following _set_pin(0)
        # call -- without that, _set_pin's own same-value early-return would
        # make the transition to 0 a no-op, since last_value already starts
        # at 0. Simulate that prior state explicitly.
        espooler.afc_motor_fwd.last_value = 1.0

        espooler.do_assist_move(1000.0)

        espooler._kick_start.assert_called_once_with(1000.0)
        espooler.move_forwards.assert_called_once_with(1050.0, 1)

        expected_cruise_time = _expected_cruise_time(100.0)
        assert espooler.espooler_values.cruise_time == pytest.approx(expected_cruise_time)

        expected_final_print_time = 1050.0 + expected_cruise_time
        # afc_motor_fwd._set_pin runs for real (not mocked) -- assert its
        # actual resulting state rather than just that it was called.
        assert espooler.afc_motor_fwd.last_value == 0
        assert espooler.afc_motor_fwd.last_print_time == pytest.approx(expected_final_print_time)

        espooler.set_enable_pin.assert_called_once()
        call_args = espooler.set_enable_pin.call_args.args
        assert call_args[0] == pytest.approx(expected_final_print_time)
        assert call_args[1] == 0
        assert espooler.logger.messages == []  # debug defaults to False

    def test_weight_above_threshold_skips_assist_move(self):
        espooler = _make_real_espooler(weight=900.0, enable_assist_weight=500.0)
        espooler.espooler_values.cruise_time = 0.05  # pre-existing value from handle_connect
        espooler._kick_start = MagicMock()
        espooler.move_forwards = MagicMock()
        espooler.set_enable_pin = MagicMock()
        original_last_value = espooler.afc_motor_fwd.last_value

        espooler.do_assist_move(1000.0)

        espooler._kick_start.assert_not_called()
        espooler.move_forwards.assert_not_called()
        espooler.set_enable_pin.assert_not_called()
        # cruise_time must NOT be recomputed when the branch is skipped
        assert espooler.espooler_values.cruise_time == 0.05
        assert espooler.afc_motor_fwd.last_value == original_last_value
        assert espooler.logger.messages == []

    def test_weight_exactly_equal_to_threshold_skips_assist_move(self):
        """Proves the comparison is strictly `<`, not `<=` -- weight equal to
        the threshold must NOT trigger the assist move."""
        espooler = _make_real_espooler(weight=500.0, enable_assist_weight=500.0)
        espooler.espooler_values.cruise_time = 0.05
        espooler._kick_start = MagicMock()
        espooler.move_forwards = MagicMock()
        espooler.set_enable_pin = MagicMock()

        espooler.do_assist_move(1000.0)

        espooler._kick_start.assert_not_called()
        espooler.move_forwards.assert_not_called()
        espooler.set_enable_pin.assert_not_called()
        assert espooler.espooler_values.cruise_time == 0.05
        assert espooler.logger.messages == []

    def test_debug_true_logs_message_with_correct_content_on_assist_branch(self):
        espooler = _make_real_espooler(weight=100.0, enable_assist_weight=500.0, debug=True)
        espooler._kick_start = MagicMock(return_value=1050.0)
        espooler.move_forwards = MagicMock()
        espooler.set_enable_pin = MagicMock()

        espooler.do_assist_move(1000.0)

        expected_cruise_time = _expected_cruise_time(100.0)
        expected_print_time = 1050.0 + expected_cruise_time
        expected_msg = (
            f"Cruise time: {expected_cruise_time:0.03f} "
            f"1000.000 {expected_print_time:0.03f}, "
            f"Weight: 100.0, Enable weight: 500.0"
        )
        assert espooler.logger.messages == [("debug", expected_msg)]

    def test_debug_true_logs_message_with_correct_content_on_skip_branch(self):
        """The debug log is a separate top-level `if`, not nested inside the
        weight-check block -- proves it still fires (with the unmodified
        time/print_time/cruise_time) even when the assist move is skipped."""
        espooler = _make_real_espooler(weight=900.0, enable_assist_weight=500.0, debug=True)
        espooler.espooler_values.cruise_time = 0.05
        espooler._kick_start = MagicMock()
        espooler.move_forwards = MagicMock()
        espooler.set_enable_pin = MagicMock()

        espooler.do_assist_move(1000.0)

        expected_msg = "Cruise time: 0.050 1000.000 1000.000, Weight: 900.0, Enable weight: 500.0"
        assert espooler.logger.messages == [("debug", expected_msg)]

    def test_debug_false_does_not_log_on_assist_branch(self):
        espooler = _make_real_espooler(weight=100.0, enable_assist_weight=500.0, debug=False)
        espooler._kick_start = MagicMock(return_value=1050.0)
        espooler.move_forwards = MagicMock()
        espooler.set_enable_pin = MagicMock()

        espooler.do_assist_move(1000.0)

        assert espooler.logger.messages == []

    def test_debug_false_does_not_log_on_skip_branch(self):
        espooler = _make_real_espooler(weight=900.0, enable_assist_weight=500.0, debug=False)
        espooler.espooler_values.cruise_time = 0.05
        espooler._kick_start = MagicMock()
        espooler.move_forwards = MagicMock()
        espooler.set_enable_pin = MagicMock()

        espooler.do_assist_move(1000.0)

        assert espooler.logger.messages == []


# ── Espooler.move_forwards / move_reverse ───────────────────────────────────

class TestMoveForwardsReverse:
    def test_move_forwards_sets_fwd_direction_and_pin(self):
        espooler = _make_real_espooler()
        _connect_stats(espooler)
        espooler.set_enable_pin = MagicMock()

        espooler.move_forwards(1000.0, 0.8)

        assert espooler.stats._direction == EspoolerDir.FWD
        espooler.set_enable_pin.assert_called_once_with(1000.0, 1)
        assert espooler.afc_motor_fwd.last_value == 0.8

    def test_move_reverse_sets_rwd_direction_and_pin(self):
        espooler = _make_real_espooler()
        _connect_stats(espooler)
        espooler.set_enable_pin = MagicMock()

        espooler.move_reverse(1000.0, 0.6)

        assert espooler.stats._direction == EspoolerDir.RWD
        espooler.set_enable_pin.assert_called_once_with(1000.0, 1)
        assert espooler.afc_motor_rwd.last_value == 0.6


# ── Espooler.break_espooler ─────────────────────────────────────────────────

class TestBreakEspooler:
    def test_enb_present_brakes_then_releases_fwd_and_rwd(self):
        espooler = _make_real_espooler(has_enb=True)
        _connect_stats(espooler)
        espooler._get_print_time = MagicMock(return_value=1000.0)
        espooler.n20_break_delay_time = 0.5
        espooler.set_enable_pin = MagicMock()
        espooler.afc_motor_rwd._set_pin = MagicMock(wraps=espooler.afc_motor_rwd._set_pin)
        espooler.afc_motor_fwd._set_pin = MagicMock(wraps=espooler.afc_motor_fwd._set_pin)

        espooler.break_espooler()

        # brake phase: rwd + fwd set to 1 at print_time
        assert espooler.afc_motor_rwd._set_pin.call_args_list[0].args == (1000.0, 1)
        assert espooler.afc_motor_fwd._set_pin.call_args_list[0].args == (1000.0, 1)
        # release phase: rwd + fwd set to 0 at print_time + break_delay
        assert espooler.afc_motor_rwd._set_pin.call_args_list[1].args == (1000.5, 0)
        assert espooler.afc_motor_fwd._set_pin.call_args_list[1].args == (1000.5, 0)
        assert espooler.set_enable_pin.call_args_list == [
            ((1000.0, 1),), ((1000.5, 0),)
        ]
        # final resting state after brake+release
        assert espooler.afc_motor_rwd.last_value == 0
        assert espooler.afc_motor_fwd.last_value == 0

    def test_enb_present_but_no_fwd_disables_rwd_and_enb_directly(self):
        """Without both direction pins there's no electronic-brake trick to
        do, so this falls to the single-pin path: no brake-to-1 step, just
        an immediate disable of whatever pins actually exist (rwd + enb;
        fwd doesn't exist to touch)."""
        espooler = _make_real_espooler(has_rwd=True, has_fwd=False, has_enb=True)
        _connect_stats(espooler)
        espooler._get_print_time = MagicMock(return_value=1000.0)
        espooler.n20_break_delay_time = 0.5
        espooler.set_enable_pin = MagicMock()

        espooler.break_espooler()  # should not raise despite afc_motor_fwd is None

        espooler.set_enable_pin.assert_called_once_with(1000.0, 0)
        assert espooler.afc_motor_rwd.last_value == 0

    def test_enb_present_but_no_rwd_disables_fwd_and_enb_directly(self):
        """Symmetric to the no-fwd case above: rwd doesn't exist to touch,
        but fwd + enb must still be disabled directly."""
        espooler = _make_real_espooler(has_rwd=False, has_fwd=True, has_enb=True)
        _connect_stats(espooler)
        espooler._get_print_time = MagicMock(return_value=1000.0)
        espooler.set_enable_pin = MagicMock()

        espooler.break_espooler()  # should not raise despite afc_motor_rwd is None

        espooler.set_enable_pin.assert_called_once_with(1000.0, 0)
        assert espooler.afc_motor_fwd.last_value == 0

    def test_fwd_only_no_enb_still_disables_fwd(self):
        """The original regression: a fwd-only espooler with no enable pin
        must still have its fwd motor zeroed, not silently left running."""
        espooler = _make_real_espooler(has_rwd=False, has_fwd=True, has_enb=False)
        _connect_stats(espooler)
        espooler._get_print_time = MagicMock(return_value=1000.0)
        espooler.assist(1.0)
        assert espooler.afc_motor_fwd.last_value == 1.0  # sanity: motor is running

        espooler.assist(0)  # routes through break_espooler()

        assert espooler.afc_motor_fwd.last_value == 0

    def test_enb_absent_both_directions_present_disables_both_directly(self):
        """Without enb there's no way to actually engage the h-bridge brake
        (per the datasheet, driving both direction pins high does nothing
        unless the driver is enabled), so both direction pins are zeroed
        directly -- a single call each, not the brake-to-1-then-release-to-0
        sequence used when all three pins exist. The call-count assertion is
        what actually distinguishes this from the full-cycle branch;
        previously (before either fix) only rwd was ever touched here,
        silently leaving fwd energized."""
        espooler = _make_real_espooler(has_enb=False)
        _connect_stats(espooler)
        espooler._get_print_time = MagicMock(return_value=1000.0)
        espooler.n20_break_delay_time = 0.5
        espooler.set_enable_pin = MagicMock()
        espooler.afc_motor_rwd._set_pin = MagicMock(wraps=espooler.afc_motor_rwd._set_pin)
        espooler.afc_motor_fwd._set_pin = MagicMock(wraps=espooler.afc_motor_fwd._set_pin)

        espooler.break_espooler()

        espooler.set_enable_pin.assert_not_called()
        espooler.afc_motor_rwd._set_pin.assert_called_once_with(1000.0, 0)
        espooler.afc_motor_fwd._set_pin.assert_called_once_with(1000.0, 0)

    def test_no_motors_only_disables_enb(self):
        """With neither direction pin configured there is nothing to brake
        or zero, but a stray enable pin (an unusual config) is still
        disabled defensively."""
        espooler = _make_real_espooler(has_rwd=False, has_fwd=False, has_enb=True)
        _connect_stats(espooler)
        espooler._get_print_time = MagicMock(return_value=1000.0)
        espooler.set_enable_pin = MagicMock()

        espooler.break_espooler()  # should not raise despite no motors configured

        espooler.set_enable_pin.assert_called_once_with(1000.0, 0)

    def test_nothing_configured_is_a_true_noop(self):
        espooler = _make_real_espooler(has_rwd=False, has_fwd=False, has_enb=False)
        _connect_stats(espooler)
        espooler._get_print_time = MagicMock(return_value=1000.0)
        espooler.set_enable_pin = MagicMock()

        espooler.break_espooler()  # should not raise despite nothing configured

        espooler.set_enable_pin.assert_not_called()


# ── Espooler.assist ──────────────────────────────────────────────────────────

class TestAssist:
    def test_positive_value_drives_forward_even_without_rwd_motor(self):
        """A missing RWD motor must not block FWD-bound assist calls -- only
        the top-level "both pins missing" guard and each direction's own
        motor check should gate early return."""
        espooler = _make_real_espooler(has_rwd=False, has_fwd=True, pwm=True)
        _connect_stats(espooler)
        espooler._get_print_time = MagicMock(return_value=1000.0)

        espooler.assist(0.5)

        assert espooler.stats._direction == EspoolerDir.FWD
        assert espooler.stats.start_time == 1000.0
        assert espooler.afc_motor_fwd.last_value == pytest.approx(0.5)

    def test_negative_value_returns_early_when_no_rwd_motor(self):
        """A reverse-bound value with no RWD motor configured must still
        short-circuit -- verified via state that would have changed had
        execution continued past the guard."""
        espooler = _make_real_espooler(has_rwd=False, has_fwd=True)
        _connect_stats(espooler)
        original_fwd_value = espooler.afc_motor_fwd.last_value

        espooler.assist(-0.5)

        assert espooler.stats._direction is None
        assert espooler.stats.start_time is None
        assert espooler.afc_motor_fwd.last_value == original_fwd_value

    def test_returns_early_when_both_motors_missing(self):
        """With neither pin configured, assist(0) must not fall through to
        break_espooler() -- the value==0 branch has no per-motor check of
        its own, so the top-level guard is the only thing stopping it."""
        espooler = _make_real_espooler(has_rwd=False, has_fwd=False)
        _connect_stats(espooler)
        espooler.break_espooler = MagicMock()

        espooler.assist(0)

        espooler.break_espooler.assert_not_called()
        assert espooler.stats.end_time is None

    def test_negative_value_drives_reverse(self):
        espooler = _make_real_espooler(has_rwd=True, has_fwd=True, pwm=True)
        _connect_stats(espooler)
        espooler._get_print_time = MagicMock(return_value=1000.0)

        espooler.assist(-0.5)

        assert espooler.stats._direction == EspoolerDir.RWD
        assert espooler.stats.start_time == 1000.0
        assert espooler.afc_motor_rwd.last_value == pytest.approx(0.5)

    def test_positive_value_drives_forward(self):
        espooler = _make_real_espooler(has_rwd=True, has_fwd=True, pwm=True)
        _connect_stats(espooler)
        espooler._get_print_time = MagicMock(return_value=1000.0)

        espooler.assist(0.5)

        assert espooler.stats._direction == EspoolerDir.FWD
        assert espooler.stats.start_time == 1000.0
        assert espooler.afc_motor_fwd.last_value == pytest.approx(0.5)

    def test_positive_value_returns_early_when_no_fwd_motor(self):
        espooler = _make_real_espooler(has_rwd=True, has_fwd=False)
        _connect_stats(espooler)

        espooler.assist(0.5)  # should not raise despite afc_motor_fwd is None

        assert espooler.stats._direction is None  # never got that far

    def test_zero_value_brakes_and_sets_end_time(self):
        espooler = _make_real_espooler(has_rwd=True, has_fwd=True)
        _connect_stats(espooler)
        espooler.stats._direction = EspoolerDir.FWD
        espooler.stats._direction_start = 1.0
        espooler._get_print_time = MagicMock(return_value=1000.0)
        espooler.break_espooler = MagicMock()

        espooler.assist(0)

        espooler.break_espooler.assert_called_once()
        # end_time's setter resets _direction_end after applying the delta --
        # confirm the real side effect (the runtime got a delta added) fired.
        assert espooler.stats._n20_runtime_fwd.value == pytest.approx(999.0)

    def test_non_comparable_value_falls_through_to_brake_not_crash(self):
        """value < 0, value > 0, and value == 0 are all False for NaN -- the
        only float that satisfies none of them. Rather than leaving that as
        an unhandled gap (previously an UnboundLocalError from the unset
        assist_motor), it now falls through to the same safe disable/brake
        path as value == 0, matching the docstring's stated 3-way contract
        (negative/positive/anything-else)."""
        espooler = _make_real_espooler(has_rwd=True, has_fwd=True)
        _connect_stats(espooler)
        espooler.stats._direction = EspoolerDir.FWD
        espooler.stats._direction_start = 1.0
        espooler._get_print_time = MagicMock(return_value=1000.0)
        espooler.break_espooler = MagicMock()

        espooler.assist(float("nan"))  # should not raise

        espooler.break_espooler.assert_called_once()
        assert espooler.stats._n20_runtime_fwd.value == pytest.approx(999.0)

    def test_digital_motor_clamps_fractional_value_to_one(self):
        """Non-PWM motors only support 0/1 -- a fractional positive value
        must clamp to 1, not error or stay fractional."""
        espooler = _make_real_espooler(has_rwd=True, has_fwd=True)
        _connect_stats(espooler)
        espooler._get_print_time = MagicMock(return_value=1000.0)
        assert espooler.afc_motor_fwd.is_pwm is False

        espooler.assist(0.3)

        assert espooler.afc_motor_fwd.last_value == 1

    def test_enb_present_gets_enabled_for_nonzero_value(self):
        espooler = _make_real_espooler(has_rwd=True, has_fwd=True, has_enb=True)
        _connect_stats(espooler)
        espooler._get_print_time = MagicMock(return_value=1000.0)

        espooler.assist(0.5)

        assert espooler.afc_motor_enb.last_value == 1

    def test_enable_kick_start_true_offsets_print_time(self):
        espooler = _make_real_espooler(has_rwd=True, has_fwd=True, enable_kick_start=True)
        _connect_stats(espooler)
        espooler._get_print_time = MagicMock(return_value=1000.0)
        espooler.move_forwards = MagicMock()  # avoid the kick-start's own side effects

        espooler.assist(0.5)

        expected_kicked_time = 1000.0 + espooler.espooler_values.kick_start_time
        assert espooler.afc_motor_fwd.last_print_time == pytest.approx(expected_kicked_time)

    def test_enable_kick_start_false_uses_original_print_time(self):
        espooler = _make_real_espooler(has_rwd=True, has_fwd=True, enable_kick_start=False)
        _connect_stats(espooler)
        espooler._get_print_time = MagicMock(return_value=1000.0)

        espooler.assist(0.5)

        assert espooler.afc_motor_fwd.last_print_time == 1000.0


# ── Espooler.enable_timer / disable_timer ───────────────────────────────────

class TestEnableTimer:
    def test_returns_early_when_no_fwd_motor(self):
        espooler = _make_real_espooler(has_fwd=False)
        espooler.past_extruder_position = 42.0
        espooler.reactor.update_timer = MagicMock()

        espooler.enable_timer()

        assert espooler.past_extruder_position == 42.0  # untouched
        espooler.reactor.update_timer.assert_not_called()
        assert espooler.logger.messages == []

    def test_resets_position_but_skips_timer_when_assist_disabled(self):
        espooler = _make_real_espooler(has_fwd=True)
        espooler.enable_assist = False
        espooler.past_extruder_position = 42.0
        espooler.reactor.update_timer = MagicMock()

        espooler.enable_timer()

        assert espooler.past_extruder_position == -1
        espooler.reactor.update_timer.assert_not_called()
        assert espooler.logger.messages == []

    def test_starts_timer_when_assist_enabled(self):
        espooler = _make_real_espooler(has_fwd=True)
        espooler.enable_assist = True
        espooler.timer_delay = 5.0
        espooler.debug = False
        espooler.reactor.update_timer = MagicMock()
        espooler.reactor.monotonic = MagicMock(return_value=100.0)

        espooler.enable_timer()

        espooler.reactor.update_timer.assert_called_once_with(espooler.callback_timer, 105.0)
        assert espooler.logger.messages == []

    def test_debug_true_logs_when_timer_started(self):
        espooler = _make_real_espooler(has_fwd=True)
        espooler.enable_assist = True
        espooler.debug = True
        espooler.timer_delay = 1.0
        espooler.reactor.update_timer = MagicMock()

        espooler.enable_timer()

        assert espooler.logger.messages == [("info", "lane1 espooler timer enabled")]


class TestDisableTimer:
    def test_returns_early_when_no_fwd_motor(self):
        espooler = _make_real_espooler(has_fwd=False)
        espooler.past_extruder_position = 42.0
        espooler.reactor.update_timer = MagicMock()

        espooler.disable_timer()

        assert espooler.past_extruder_position == 42.0
        espooler.reactor.update_timer.assert_not_called()

    def test_resets_position_and_disables_timer(self):
        espooler = _make_real_espooler(has_fwd=True)
        espooler.past_extruder_position = 42.0
        espooler.reactor.update_timer = MagicMock()

        espooler.disable_timer()

        assert espooler.past_extruder_position == -1
        espooler.reactor.update_timer.assert_called_once_with(
            espooler.callback_timer, espooler.reactor.NEVER)


# ── Espooler.get_spooler_stats ──────────────────────────────────────────────

class TestGetSpoolerStats:
    def test_neither_motor_returns_empty_string(self):
        espooler = _make_real_espooler(has_fwd=False, has_rwd=False)
        assert espooler.get_spooler_stats() == ""

    def test_fwd_only_long_format(self):
        espooler = _make_real_espooler(has_fwd=True, has_rwd=False)
        _connect_stats(espooler)
        espooler.stats._n20_runtime_fwd.value = 12.0

        result = espooler.get_spooler_stats(short=False)

        assert result == f"N20 active time: fwd:{'12.00s':>8}"

    def test_rwd_only_long_format(self):
        """With no fwd, the skipped " fwd:########" slot (13 chars) is
        padded with spaces so "rwd:" still lands in the same column it
        would if fwd were present -- computed independently rather than
        mirroring the source's own format spec."""
        espooler = _make_real_espooler(has_fwd=False, has_rwd=True)
        _connect_stats(espooler)
        espooler.stats._n20_runtime_rwd.value = 8.0

        result = espooler.get_spooler_stats(short=False)

        assert result == f"N20 active time:{'':>13} rwd:{'8.00s':>8}"

    def test_rwd_column_aligns_whether_or_not_fwd_is_present(self):
        """"rwd:" must start at the same character index in both the
        both-motors and rwd-only long-format outputs."""
        both = _make_real_espooler(has_fwd=True, has_rwd=True)
        _connect_stats(both)
        both.stats._n20_runtime_fwd.value = 12.0
        both.stats._n20_runtime_rwd.value = 8.0

        rwd_only = _make_real_espooler(has_fwd=False, has_rwd=True)
        _connect_stats(rwd_only)
        rwd_only.stats._n20_runtime_rwd.value = 8.0

        both_result = both.get_spooler_stats(short=False)
        rwd_only_result = rwd_only.get_spooler_stats(short=False)

        assert both_result.index("rwd:") == rwd_only_result.index("rwd:")

    def test_both_motors_long_format(self):
        espooler = _make_real_espooler(has_fwd=True, has_rwd=True)
        _connect_stats(espooler)
        espooler.stats._n20_runtime_fwd.value = 12.0
        espooler.stats._n20_runtime_rwd.value = 8.0

        result = espooler.get_spooler_stats(short=False)

        assert result == f"N20 active time: fwd:{'12.00s':>8} rwd:{'8.00s':>8}"

    def test_both_motors_short_format(self):
        espooler = _make_real_espooler(has_fwd=True, has_rwd=True)
        _connect_stats(espooler)
        espooler.stats._n20_runtime_fwd.value = 12.0
        espooler.stats._n20_runtime_rwd.value = 8.0

        result = espooler.get_spooler_stats(short=True)

        ret_str = "N20 active time:"
        ret_str += " fwd:"
        ret_str = f"{ret_str:{' '}>32}{'12.00s':>8}  |\n"
        ret_str += "|" + f"{'rwd:':{' '}>32}{'8.00s':>8}  "
        assert result == ret_str

    def test_fwd_only_short_format(self):
        """With only fwd configured, short format has no rwd row appended
        (no trailing "|\\n"), and the fwd row aligns the same way it does
        when rwd is also present."""
        espooler = _make_real_espooler(has_fwd=True, has_rwd=False)
        _connect_stats(espooler)
        espooler.stats._n20_runtime_fwd.value = 12.0

        result = espooler.get_spooler_stats(short=True)

        # Computed independently rather than mirroring the source's own
        # format spec: "N20 active time: fwd:" is 21 chars, right-justified
        # to 32 -- 11 leading spaces -- then the value padded to 8 and a
        # 2-space trailer, with no closing "|\n" since there's no rwd row.
        assert result == "           N20 active time: fwd:  12.00s  "

    def test_rwd_only_short_format(self):
        """With only rwd configured (no fwd), the rwd row must still align
        under the exact same column "fwd:" would occupy if it were the one
        present -- built as its own "N20 active time: rwd:" prefix
        right-justified to the same width, not glued onto a bare "N20
        active time:" prefix with no line break."""
        espooler = _make_real_espooler(has_fwd=False, has_rwd=True)
        _connect_stats(espooler)
        espooler.stats._n20_runtime_rwd.value = 8.0

        result = espooler.get_spooler_stats(short=True)

        # Computed independently: "N20 active time: rwd:" is 21 chars,
        # right-justified to 32 -- 11 leading spaces -- then the value
        # padded to 8 and a 2-space trailer.
        assert result == "           N20 active time: rwd:   8.00s  "


# ── Espooler gcode macros ────────────────────────────────────────────────────

class TestCmdTestEspoolerAssist:
    def test_delegates_to_do_assist_move_with_computed_print_time(self):
        espooler = _make_real_espooler()
        espooler._get_print_time = MagicMock(return_value=1234.0)
        espooler.do_assist_move = MagicMock()

        espooler.cmd_TEST_ESPOOLER_ASSIST(MagicMock())

        espooler.do_assist_move.assert_called_once_with(1234.0)


class TestCmdEnableEspoolerAssist:
    def test_current_lane_matches_enables_timer_and_logs(self):
        espooler = _make_real_espooler()
        espooler.afc.function.get_current_lane = MagicMock(return_value="lane1")
        espooler.enable_timer = MagicMock()

        espooler.cmd_ENABLE_ESPOOLER_ASSIST(MagicMock())

        assert espooler.enable_assist is True
        espooler.enable_timer.assert_called_once()
        assert espooler.logger.messages == [("info", "Espooler assist enabled for lane1")]

    def test_current_lane_differs_skips_timer_and_logs_alternate_message(self):
        espooler = _make_real_espooler()
        espooler.afc.function.get_current_lane = MagicMock(return_value="lane2")
        espooler.enable_timer = MagicMock()

        espooler.cmd_ENABLE_ESPOOLER_ASSIST(MagicMock())

        assert espooler.enable_assist is True
        espooler.enable_timer.assert_not_called()
        assert espooler.logger.messages == [
            ("info", "lane1 currently not loaded only enabling assist, not enabling timer")
        ]


class TestCmdDisableEspoolerAssist:
    def test_disables_timer_and_assist_and_logs(self):
        espooler = _make_real_espooler()
        espooler.enable_assist = True
        espooler.disable_timer = MagicMock()

        espooler.cmd_DISABLE_ESPOOLER_ASSIST(MagicMock())

        espooler.disable_timer.assert_called_once()
        assert espooler.enable_assist is False
        assert espooler.logger.messages == [("info", "Espooler assist disabled for lane1")]


class TestCmdSetEspoolerValues:
    def _make_gcmd_passthrough(self):
        """gcode_get_value's 3rd positional arg is the current value to fall
        back to when the gcmd doesn't override it -- returning it unchanged
        simulates 'no override supplied' for every field."""
        return MagicMock(side_effect=lambda gcmd, getter, current, *a, **kw: current)

    def test_all_fields_left_unchanged_when_gcmd_supplies_nothing(self):
        espooler = _make_real_espooler()
        espooler.handle_connect(MagicMock(unit_obj=MagicMock()))
        espooler.lane_obj.fullname = "lane1"
        original_break_delay = espooler.n20_break_delay_time
        original_timer_delay = espooler.timer_delay
        espooler.function.gcode_get_value = self._make_gcmd_passthrough()

        espooler.cmd_SET_ESPOOLER_VALUES(MagicMock())

        assert espooler.n20_break_delay_time == original_break_delay
        assert espooler.timer_delay == original_timer_delay

    def test_queries_every_field_with_correct_gcode_param_name(self):
        espooler = _make_real_espooler()
        espooler.handle_connect(MagicMock(unit_obj=MagicMock()))
        espooler.lane_obj.fullname = "lane1"
        espooler.function.gcode_get_value = self._make_gcmd_passthrough()

        espooler.cmd_SET_ESPOOLER_VALUES(MagicMock())

        queried_params = [c.args[3] for c in espooler.function.gcode_get_value.call_args_list]
        for expected_param in ("BREAK_DELAY", "KICK_START_TIME", "SPOOL_OUTER_DIAMETER",
                               "SPOOL_INNER_DIAMETER", "FULL_WEIGHT", "SPOOL_RATIO",
                               "MAX_MOTOR_RPM", "ESPOOL_ROT_DIST", "DELTA_MOVEMENT",
                               "SPOOLRATE", "TIMER_DELAY", "ASSIST_WEIGHT",
                               "ENABLE_ASSIST", "DEBUG", "ENABLE_KICK_START"):
            assert expected_param in queried_params, f"{expected_param} was not queried"

    def test_gcmd_override_is_applied(self):
        espooler = _make_real_espooler()
        espooler.handle_connect(MagicMock(unit_obj=MagicMock()))
        espooler.lane_obj.fullname = "lane1"

        def side_effect(gcmd, getter, current, param_name, *a, **kw):
            if param_name == "BREAK_DELAY":
                return 0.75
            return current
        espooler.function.gcode_get_value = MagicMock(side_effect=side_effect)

        espooler.cmd_SET_ESPOOLER_VALUES(MagicMock())

        assert espooler.n20_break_delay_time == 0.75

    def test_recomputes_cruise_time_from_full_weight(self):
        espooler = _make_real_espooler()
        espooler.handle_connect(MagicMock(unit_obj=MagicMock()))
        espooler.lane_obj.fullname = "lane1"
        espooler.function.gcode_get_value = self._make_gcmd_passthrough()

        espooler.cmd_SET_ESPOOLER_VALUES(MagicMock())

        assert espooler.espooler_values.cruise_time == pytest.approx(
            _expected_cruise_time(ESPOOLER_VALUES_CONFIG["full_weight"]))

    def test_every_override_lands_on_the_correct_attribute(self):
        """Gives every one of the 15 GCODE params a distinct override value
        and confirms each lands on its own specific attribute -- catches a
        copy-paste bug that swapped two fields' destinations, which
        test_gcmd_override_is_applied (checking only BREAK_DELAY) would not."""
        espooler = _make_real_espooler()
        espooler.handle_connect(MagicMock(unit_obj=MagicMock()))
        espooler.lane_obj.fullname = "lane1"

        overrides = {
            "BREAK_DELAY": 1.1,
            "KICK_START_TIME": 2.2,
            "SPOOL_OUTER_DIAMETER": 3.3,
            "SPOOL_INNER_DIAMETER": 4.4,
            "FULL_WEIGHT": 5.5,
            "SPOOL_RATIO": 6.6,
            "MAX_MOTOR_RPM": 7.7,
            "ESPOOL_ROT_DIST": 8.8,
            "DELTA_MOVEMENT": 9.9,
            "SPOOLRATE": 1.0,  # keep at 1.0 so the scaled getters below stay simple
            "TIMER_DELAY": 11.11,
            "ASSIST_WEIGHT": 12.12,
            "ENABLE_ASSIST": True,
            "DEBUG": True,
            "ENABLE_KICK_START": True,
        }

        def side_effect(gcmd, getter, current, param_name, *a, **kw):
            return overrides[param_name]
        espooler.function.gcode_get_value = MagicMock(side_effect=side_effect)

        espooler.cmd_SET_ESPOOLER_VALUES(MagicMock())

        assert espooler.n20_break_delay_time == 1.1
        assert espooler.espooler_values._kick_start_time == 2.2
        assert espooler.espooler_values._spool_outer_diameter == 3.3
        assert espooler.espooler_values._spool_inner_diameter == 4.4
        assert espooler.espooler_values._full_weight == 5.5
        assert espooler.espooler_values._spool_ratio == 6.6
        assert espooler.espooler_values._max_motor_rpm == 7.7
        assert espooler.espooler_values._espool_rot_dist == 8.8
        assert espooler.espooler_values._delta_movement == 9.9
        assert espooler.espooler_values._scaling == 1.0
        assert espooler.timer_delay == 11.11
        assert espooler.enable_assist_weight == 12.12
        assert espooler.enable_assist is True
        assert espooler.debug is True
        assert espooler.enable_kick_start is True
        # cruise_time recompute uses all the just-overridden values, not the
        # module-level defaults
        overridden_cfg = {
            "max_motor_rpm": 7.7,
            "espool_rot_dist": 8.8,
            "spool_ratio": 6.6,
            "full_weight": 5.5,
            "spool_outer_diameter": 3.3,
            "spool_inner_diameter": 4.4,
            "delta_movement": 9.9,
        }
        assert espooler.espooler_values.cruise_time == pytest.approx(
            _expected_cruise_time(5.5, cfg=overridden_cfg))


class TestCmdAfcResetMotorTime:
    def test_resets_runtimes_and_logs(self):
        espooler = _make_real_espooler()
        _connect_stats(espooler)
        espooler.stats.reset_runtimes = MagicMock()

        espooler.cmd_AFC_RESET_MOTOR_TIME(MagicMock())

        espooler.stats.reset_runtimes.assert_called_once()
        assert espooler.logger.messages == [
            ("info", "N20 active time has been reset for lane1")
        ]




# ═════════════════════════════════════════════════════════════════════════
# Module-level import guards
# ═════════════════════════════════════════════════════════════════════════

def _exec_espooler_with_blocked_dependency(blocked_module_name):
    """Execute a throw-away copy of afc_lib/assist/espooler.py's module-level
    code with `blocked_module_name` forced to fail import, to exercise the
    file's top-level ``try: from X import Y / except: raise error(...)``
    guards.

    This never touches the real, already-imported ``afc_lib.assist.espooler``
    module that the rest of this test suite depends on: the copy is loaded
    under a throwaway module name and discarded afterward, whether or not it
    raises. Blocking an import via ``sys.modules[name] = None`` is a standard
    Python mechanism -- it makes any ``import``/``from ... import`` of that
    name raise ImportError immediately, without touching the module itself.

    Cleanup restores the *exact same* pre-existing module object in
    sys.modules (not just removes the block) -- simply deleting the entry
    would let it get re-imported fresh the next time anything touches it,
    producing new, distinct class objects that no longer match what other
    test files already imported and bound references to.
    """
    import afc_lib.assist.espooler as real_module
    fresh_name = "afc_lib.assist.espooler_import_guard_probe"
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
    """Covers the four module-level `try/except: raise error(...)` guards
    around afc_lib/assist/espooler.py's imports of afc_lib.utils.ERROR_STR,
    afc_lib.assist.motor, afc_lib.assist.espooler_values, and
    afc_lib.stats.espooler_stats.

    afc_lib/assist/espooler.py imports `error` from `configfile` (unlike
    AFC_buffer.py, which imports it from `configparser` directly) -- under
    this test suite's Klipper stubs that's a distinct exception type, so we
    import it fresh here rather than assuming configparser.Error applies."""

    def test_afc_utils_import_failure_raises_configfile_error(self):
        from configfile import error as KlipperError
        with pytest.raises(KlipperError) as exc_info:
            _exec_espooler_with_blocked_dependency("afc_lib.utils")
        assert str(exc_info.value).startswith(
            "Error when trying to import afc_lib.utils.ERROR_STR")

    def test_afc_assist_motor_import_failure_raises_configfile_error(self):
        from configfile import error as KlipperError
        with pytest.raises(KlipperError) as exc_info:
            _exec_espooler_with_blocked_dependency("afc_lib.assist.motor")
        assert str(exc_info.value).startswith(
            "Error trying to import afc_lib.assist.motor, please rerun install-afc.sh script")

    def test_afc_assist_values_import_failure_raises_configfile_error(self):
        from configfile import error as KlipperError
        with pytest.raises(KlipperError) as exc_info:
            _exec_espooler_with_blocked_dependency("afc_lib.assist.espooler_values")
        assert str(exc_info.value).startswith(
            "Error trying to import afc_lib.assist.espooler_values, please rerun install-afc.sh script")

    def test_afc_stats_espooler_stats_import_failure_raises_configfile_error(self):
        from configfile import error as KlipperError
        with pytest.raises(KlipperError) as exc_info:
            _exec_espooler_with_blocked_dependency("afc_lib.stats.espooler_stats")
        assert str(exc_info.value).startswith(
            "Error trying to import afc_lib.stats.espooler_stats, please rerun install-afc.sh script")
