"""
Unit tests for afc_lib/buffer/switched.py

Covers:
  - get_fault_sensitivity: formula validation
  - fault_detection_enabled / disable / restore
  - buffer_status: returns last_state
  - disable_buffer / enable_buffer: toggles enable flag
  - advance_callback / trailing_callback: state tracking
  - pause_on_error: respects enable and min_event_systime
  - update_filament_error_pos / get_extruder_pos
  - start/stop fault timers
  - cmd_QUERY_BUFFER string construction
  - cmd_ENABLE_BUFFER / cmd_DISABLE_BUFFER GCode commands
  - cmd_AFC_SET_ERROR_SENSITIVITY GCode command
  - TRAILING_STATE_NAME / ADVANCING_STATE_NAME constants
  - module-level import guards around afc_lib.sensors / afc_lib.utils
"""

from __future__ import annotations

import sys
import importlib.util
import configparser

from unittest.mock import MagicMock, call, patch
import pytest

from afc_lib.buffer.switched import (
    AFCBuffer,
    TRAILING_STATE_NAME,
    ADVANCING_STATE_NAME,
    NEUTRAL_STATE_NAME,
    CHECK_RUNOUT_TIMEOUT,
)
from tests.test_AFC_lane import _make_afc_lane


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_buffer(name="TN", error_sensitivity=0.0):
    """Build an AFCBuffer via real construction (__init__ runs normally),
    then override/mock the pieces individual tests need standardized."""
    from tests.conftest import MockAFC, MockConfig, MockPrinter

    afc = MockAFC()
    printer = MockPrinter(afc=afc)
    # advance_pin/trailing_pin have no config.get(...) default; real Klipper
    # requires them whenever type == "switched" (the default type here).
    config = MockConfig(name="AFC_buffer {}".format(name), printer=printer,
                        values={"advance_pin": "PA0", "trailing_pin": "PA1"})
    with patch("afc_lib.buffer.switched.add_filament_switch",
               return_value=(MagicMock(), MagicMock())):
        buf = AFCBuffer(config)

    buf.lanes = {}
    buf.last_state = "Unknown"
    buf.enable = False
    buf.current_lane = None
    buf.advance_state = False
    buf.trailing_state = False

    buf.error_sensitivity = error_sensitivity
    buf.fault_sensitivity = buf.get_fault_sensitivity(error_sensitivity)
    buf.filament_error_pos = None
    buf.past_extruder_position = None
    buf.extruder_pos_timer = None
    buf.fault_timer = None

    buf.multiplier_high = 1.1
    buf.multiplier_low = 0.9
    buf._last_multiplier = 1

    buf.led = False
    buf.led_index = None
    buf.led_advancing = "0,0,1,0"
    buf.led_trailing = "0,1,0,0"
    buf.led_neutral = "0,1,0,0"
    buf.led_buffer_disabled = "0,0,0,0.25"

    buf.min_event_systime = 0.0
    buf.type = "switched"

    return buf

def _make_lane(buf):
    lane = _make_afc_lane()
    lane.buffer_obj = buf
    buf.lanes[lane.name] = lane
    return lane


def _make_gcmd(values=None, floats=None):
    """General-purpose gcmd mock backed by MockGCodeCommand: values/floats
    are merged into one params dict, mirroring real Klipper's single
    underlying params dict (get()/get_float() differ only in how they parse
    the same stored value, not in where it comes from)."""
    from tests.conftest import MockGCodeCommand
    params = {**(values or {}), **(floats or {})}
    return MockGCodeCommand(params=params)

# ── Constants ─────────────────────────────────────────────────────────────────

def _build_real_buffer(values=None):
    """Construct a real AFCBuffer via __init__ (not the attribute-bypass
    helper), for exercising __init__'s own logic. add_filament_switch does
    real Klipper config-object wiring that isn't worth reproducing under
    test, so it's patched out.

    advance_pin/trailing_pin have no config.get(...) default, so real
    Klipper requires them whenever type == "switched" (the default type);
    supplied here so the default construction path succeeds the same way a
    real, valid user config would. Callers testing a non-"switched" type can
    still omit them via values={"type": ...}.
    """
    from tests.conftest import MockConfig, MockPrinter, MockAFC

    all_values = {"advance_pin": "PA0", "trailing_pin": "PA1"}
    if values:
        all_values.update(values)

    afc = MockAFC()
    printer = MockPrinter(afc=afc)
    config = MockConfig(name="AFC_buffer TN", printer=printer, values=all_values)
    with patch("afc_lib.buffer.switched.add_filament_switch",
               return_value=(MagicMock(), MagicMock())):
        buf = AFCBuffer(config)
    return buf, afc, printer


class TestAFCBufferInit:
    def test_defaults(self):
        buf, afc, printer = _build_real_buffer()
        assert buf.name == "TN"
        assert buf.type == "switched"
        assert buf.enable is False
        assert buf.lanes == {}
        assert buf.last_state == "Unknown"
        assert buf.current_lane is None
        assert buf.advance_state is False
        assert buf.trailing_state is False
        assert buf.toolhead is None
        assert buf.debug is False
        assert buf.multiplier_high == 1.1
        assert buf.multiplier_low == 0.9
        assert buf._last_multiplier == 1
        assert buf.error_sensitivity == 0
        assert buf.fault_sensitivity == 0
        assert buf.filament_error_pos is None
        assert buf.past_extruder_position is None
        assert buf.extruder_pos_timer is None
        assert buf.fault_timer is None
        assert buf.min_event_systime == buf.reactor.NEVER
        assert buf.led is False
        # advance_pin/trailing_pin have no config default and are required
        # whenever type == "switched" (the default type); _build_real_buffer
        # supplies them the same way a valid real config would.
        assert buf.advance_pin == "PA0"
        assert buf.trailing_pin == "PA1"
        assert buf.buffer_distance is None

    def test_registers_ready_event_handler(self):
        buf, afc, printer = _build_real_buffer()
        assert printer._event_handlers["klippy:ready"][-1] == buf._handle_ready

    def test_led_colors_use_afc_defaults_when_not_configured(self):
        buf, afc, printer = _build_real_buffer()
        assert buf.led_advancing == afc.led_buffer_advancing
        assert buf.led_trailing == afc.led_buffer_trailing
        assert buf.led_neutral == afc.led_buffer_neutral
        assert buf.led_buffer_disabled == afc.led_buffer_disabled

    def test_led_colors_config_overrides_afc_defaults(self):
        buf, afc, printer = _build_real_buffer(values={
            "led_buffer_advancing": "1,1,1,1",
            "led_buffer_trailing": "0.2,0.2,0.2,0.2",
            "led_buffer_neutral": "0.3,0.3,0.3,0.3",
            "led_buffer_disable": "0.4,0.4,0.4,0.4",
        })
        assert buf.led_advancing == "1,1,1,1"
        assert buf.led_trailing == "0.2,0.2,0.2,0.2"
        assert buf.led_neutral == "0.3,0.3,0.3,0.3"
        assert buf.led_buffer_disabled == "0.4,0.4,0.4,0.4"

    def test_led_index_config_reread_after_enabling_led(self):
        buf, afc, printer = _build_real_buffer(values={"led_index": "afc_led:3"})
        assert buf.led_index == "afc_led:3"

    def test_switched_type_creates_filament_switches_from_mocked_return(self):
        adv_sensor, trail_sensor = MagicMock(), MagicMock()
        from tests.conftest import MockConfig, MockPrinter, MockAFC
        afc = MockAFC()
        printer = MockPrinter(afc=afc)
        config = MockConfig(name="AFC_buffer TN", printer=printer,
                            values={"advance_pin": "P1.0", "trailing_pin": "P1.1"})
        with patch("afc_lib.buffer.switched.add_filament_switch",
                   side_effect=[(adv_sensor, MagicMock()), (trail_sensor, MagicMock())]):
            buf = AFCBuffer(config)
        assert buf.fila_adv is adv_sensor
        assert buf.fila_trail is trail_sensor

    def test_registers_query_buffer_mux_command(self):
        from tests.conftest import MockConfig, MockPrinter, MockAFC
        afc = MockAFC()
        afc.function = MagicMock()
        printer = MockPrinter(afc=afc)
        config = MockConfig(name="AFC_buffer TN", printer=printer,
                            values={"advance_pin": "PA0", "trailing_pin": "PA1"})
        with patch("afc_lib.buffer.switched.add_filament_switch",
                   return_value=(MagicMock(), MagicMock())):
            buf = AFCBuffer(config)
        buf.function.register_mux_command.assert_called_once_with(
            buf.show_macros, "QUERY_BUFFER", "BUFFER", buf.name,
            buf.cmd_QUERY_BUFFER, buf.cmd_QUERY_BUFFER_help,
            buf.cmd_QUERY_BUFFER_options)

    def test_registers_itself_on_afc_buffers(self):
        buf, afc, printer = _build_real_buffer()
        assert afc.buffers["TN"] is buf

    def test_led_index_none_leaves_led_disabled(self):
        buf, afc, printer = _build_real_buffer()
        assert buf.led is False

    def test_led_index_set_enables_led(self):
        buf, afc, printer = _build_real_buffer(values={"led_index": "afc_led:0"})
        assert buf.led is True
        assert buf.led_index == "afc_led:0"

    def test_switched_type_registers_advance_and_trailing_pins(self):
        from tests.conftest import MockConfig, MockPrinter, MockAFC
        afc = MockAFC()
        printer = MockPrinter(afc=afc)
        buttons = printer.lookup_object("buttons")  # pre-seed so __init__ reuses it
        config = MockConfig(name="AFC_buffer TN", printer=printer,
                            values={"advance_pin": "P1.0", "trailing_pin": "P1.1"})
        with patch("afc_lib.buffer.switched.add_filament_switch",
                   return_value=(MagicMock(), MagicMock())):
            buf = AFCBuffer(config)
        assert buf.advance_pin == "P1.0"
        assert buf.trailing_pin == "P1.1"
        buttons.register_buttons.assert_any_call(["P1.0"], buf.advance_callback)
        buttons.register_buttons.assert_any_call(["P1.1"], buf.trailing_callback)

    def test_non_switched_type_skips_pin_registration(self):
        from tests.conftest import MockConfig, MockPrinter, MockAFC
        afc = MockAFC()
        printer = MockPrinter(afc=afc)
        buttons = printer.lookup_object("buttons")
        config = MockConfig(name="AFC_buffer TN", printer=printer, values={"type": "FPS_PSF"})
        with patch("afc_lib.buffer.switched.add_filament_switch",
                   return_value=(MagicMock(), MagicMock())):
            AFCBuffer(config)
        buttons.register_buttons.assert_not_called()

    def test_error_sensitivity_from_config(self):
        buf, afc, printer = _build_real_buffer(
            values={"filament_error_sensitivity": 6.0})
        assert buf.error_sensitivity == 6.0
        assert buf.fault_sensitivity == buf.get_fault_sensitivity(6.0)

    def test_enable_sensors_in_gui_falls_back_to_afc_default(self):
        from tests.conftest import MockConfig, MockPrinter, MockAFC
        afc = MockAFC()
        afc.enable_sensors_in_gui = True
        printer = MockPrinter(afc=afc)
        config = MockConfig(name="AFC_buffer TN", printer=printer,
                            values={"advance_pin": "PA0", "trailing_pin": "PA1"})
        with patch("afc_lib.buffer.switched.add_filament_switch",
                   return_value=(MagicMock(), MagicMock())):
            buf = AFCBuffer(config)
        assert buf.enable_sensors_in_gui is True

    def test_enable_sensors_in_gui_config_overrides_afc_default(self):
        buf, afc, printer = _build_real_buffer(values={"enable_sensors_in_gui": True})
        assert buf.enable_sensors_in_gui is True

    def test_registers_gcode_mux_commands(self):
        from tests.conftest import MockConfig, MockPrinter, MockAFC
        afc = MockAFC()
        afc.gcode.register_mux_command = MagicMock(wraps=afc.gcode.register_mux_command)
        printer = MockPrinter(afc=afc)
        config = MockConfig(name="AFC_buffer TN", printer=printer,
                            values={"advance_pin": "PA0", "trailing_pin": "PA1"})
        with patch("afc_lib.buffer.switched.add_filament_switch",
                   return_value=(MagicMock(), MagicMock())):
            AFCBuffer(config)
        names = [c[0][0] for c in afc.gcode.register_mux_command.call_args_list]
        assert "ENABLE_BUFFER" in names
        assert "DISABLE_BUFFER" in names
        assert "AFC_SET_ERROR_SENSITIVITY" in names
        assert "SET_ROTATION_FACTOR" in names
        assert "SET_BUFFER_MULTIPLIER" in names



    def test_trailing_state_name(self):
        assert TRAILING_STATE_NAME == "Trailing"

    def test_advancing_state_name(self):
        assert ADVANCING_STATE_NAME == "Advancing"
    
    def test_neutral_state_name(self):
        assert NEUTRAL_STATE_NAME  == "Neutral"

    def test_check_runout_timeout_positive(self):
        assert CHECK_RUNOUT_TIMEOUT > 0
        assert CHECK_RUNOUT_TIMEOUT == 0.5

class TestStringName:
    def test_name_return(self):
        buf = _make_buffer()

        assert buf.name == f"{buf}"

class TestHandleReady:
    def test_setup_fault_timer_and_verify_led_not_called(self):
        buf = _make_buffer()
        buf.led_index = None
        buf.error_sensitivity = 0
        buf.printer.lookup_object = MagicMock(return_value="Toolhead1")
        buf.reactor.monotonic = MagicMock(return_value=100)
        buf.afc.function.verify_led_object = MagicMock()
        buf.setup_fault_timer = MagicMock()

        buf._handle_ready()

        assert 100+2 == buf.min_event_systime
        assert "Toolhead1" == buf.toolhead
        buf.setup_fault_timer.assert_not_called()
        buf.afc.function.verify_led_object.assert_not_called()
    
    def test_setup_fault_timer_called(self):
        buf = _make_buffer()
        buf.led_index = None
        buf.error_sensitivity = 5
        buf.printer.lookup_object = MagicMock(return_value="Toolhead1")
        buf.reactor.monotonic = MagicMock(return_value=100)
        buf.afc.function.verify_led_object = MagicMock()
        buf.setup_fault_timer = MagicMock()

        buf._handle_ready()
        buf.setup_fault_timer.assert_called_once()
    
    def test_verify_led_called_error_not_raised(self):
        buf = _make_buffer()
        buf.led_index = 1
        buf.error_sensitivity = 0
        buf.printer.lookup_object = MagicMock(return_value="Toolhead1")
        buf.reactor.monotonic = MagicMock(return_value=100)
        buf.afc.function.verify_led_object = MagicMock(return_value=("", False))
        buf.setup_fault_timer = MagicMock()

        buf._handle_ready()
        assert True
        buf.afc.function.verify_led_object.assert_called_once_with(buf.led_index)
    
    def test_verify_led_called_error_raised(self):
        from configparser import Error as config_error
        buf = _make_buffer()
        buf.led_index = 1
        buf.error_sensitivity = 0
        buf.printer.lookup_object = MagicMock(return_value="Toolhead1")
        buf.reactor.monotonic = MagicMock(return_value=100)
        buf.afc.function.verify_led_object = MagicMock(return_value=("TEst", None))
        buf.setup_fault_timer = MagicMock()

        with pytest.raises(config_error):
            buf._handle_ready()
        buf.afc.function.verify_led_object.assert_called_once_with(buf.led_index)

# ── get_fault_sensitivity ─────────────────────────────────────────────────────

class TestGetFaultSensitivity:
    def test_zero_sensitivity_returns_zero(self):
        buf = _make_buffer()
        assert buf.get_fault_sensitivity(0) == 0

    def test_min_sensitivity_one(self):
        buf = _make_buffer()
        # (11 - 1) * 10 = 100
        assert buf.get_fault_sensitivity(1) == 100.0

    def test_max_sensitivity_ten(self):
        buf = _make_buffer()
        # (11 - 10) * 10 = 10
        assert buf.get_fault_sensitivity(10) == 10.0

    def test_mid_sensitivity_five(self):
        buf = _make_buffer()
        # (11 - 5) * 10 = 60
        assert buf.get_fault_sensitivity(5) == 60.0

    def test_higher_sensitivity_means_smaller_fault_distance(self):
        buf = _make_buffer()
        low = buf.get_fault_sensitivity(2)
        high = buf.get_fault_sensitivity(8)
        assert high < low


# ── fault_detection_enabled / disable / restore ───────────────────────────────

class TestFaultDetection:
    def test_enabled_when_sensitivity_positive(self):
        buf = _make_buffer(error_sensitivity=5.0)
        assert buf.fault_detection_enabled() is True

    def test_disabled_when_sensitivity_zero(self):
        buf = _make_buffer(error_sensitivity=0.0)
        assert buf.fault_detection_enabled() is False

    def test_disable_fault_sensitivity_sets_to_zero(self):
        buf = _make_buffer(error_sensitivity=5.0)
        buf.disable_fault_sensitivity()
        assert buf.fault_sensitivity == 0

    def test_restore_fault_sensitivity_restores_from_error_sensitivity(self):
        buf = _make_buffer(error_sensitivity=5.0)
        buf.disable_fault_sensitivity()
        buf.restore_fault_sensitivity()
        expected = buf.get_fault_sensitivity(5.0)
        assert buf.fault_sensitivity == expected

class TestSetupFaultTimer:
    def test_setup_fault_extruder_pos_none(self):
        buf = _make_buffer()
        buf.extruder_pos_timer = None
        buf.extruder_pos_update_event = 10
        buf.update_filament_error_pos = MagicMock()
        buf.reactor.register_timer = MagicMock(return_value="MockTimer")

        buf.setup_fault_timer()
        buf.update_filament_error_pos.assert_called_once()
        buf.reactor.register_timer.assert_called_once_with(buf.extruder_pos_update_event)
        assert "MockTimer" == buf.extruder_pos_timer
    
    def test_setup_fault_extruder_pos_not_none(self):
        buf = _make_buffer()
        buf.extruder_pos_timer = "MockTimer"
        buf.update_filament_error_pos = MagicMock()
        buf.reactor.register_timer = MagicMock(return_value="MockTimer")

        buf.setup_fault_timer()
        buf.update_filament_error_pos.assert_called_once()
        buf.reactor.register_timer.assert_not_called()



# ── buffer_status ─────────────────────────────────────────────────────────────

class TestBufferStatus:
    def test_returns_last_state(self):
        buf = _make_buffer()
        buf.last_state = TRAILING_STATE_NAME
        assert buf.buffer_status() == TRAILING_STATE_NAME

    def test_returns_unknown_when_unset(self):
        buf = _make_buffer()
        assert buf.buffer_status() == "Unknown"


# ── disable_buffer / enable_buffer ───────────────────────────────────────────

class TestBufferToggle:
    def test_disable_buffer_current_lane_none(self):
        buf = _make_buffer()
        buf.current_lane = None
        buf.enable = True
        buf.disable_buffer()
        assert not buf.enable
        assert 0 == len(buf.logger.messages) # Verifying that return happened and logger.debug was not called
    
    def test_disable_buffer_has_led(self):
        buf = _make_buffer()
        lane = _make_lane(buf)
        buf.afc.function.afc_led = MagicMock()
        buf.led = "Something"
        buf.led_index = 1
        buf.current_lane = lane
        buf.enable = True
        buf.reset_multiplier = MagicMock()

        buf.disable_buffer()
        buf.afc.function.afc_led.assert_called_once_with(buf.led_buffer_disabled, buf.led_index)
        debug_msgs = [m for lvl, m in buf.logger.messages if lvl == "debug"]
        assert any(f"{buf.name} buffer disabled for {lane.name}" in m for m in debug_msgs)
        assert None == buf.current_lane
    
    def test_disable_buffer_error_sensitivity_set_extruder_pos_none(self):
        buf = _make_buffer(error_sensitivity=5)
        lane = _make_lane(buf)
        buf.current_lane = lane
        buf.enable = True
        buf.extruder_pos_timer = None
        buf.reset_multiplier = MagicMock()
        buf.stop_fault_timer = MagicMock()

        buf.disable_buffer()
        buf.stop_fault_timer.assert_not_called()
        assert None == buf.current_lane
    
    def test_disable_buffer_error_sensitivity_set_extruder_pos_set(self):
        buf = _make_buffer(error_sensitivity=5)
        lane = _make_lane(buf)
        buf.current_lane = lane
        buf.enable = True
        buf.extruder_pos_timer = "NotNone"
        buf.reset_multiplier = MagicMock()
        buf.stop_fault_timer = MagicMock()
        buf.reactor.monotonic = MagicMock(return_value=1234)

        buf.disable_buffer()
        buf.stop_fault_timer.assert_called_once_with(1234)
        assert None == buf.current_lane

    def test_disable_buffer_sets_enable_false(self):
        lane = _make_afc_lane()
        buf = _make_buffer()
        lane = _make_lane(buf)
        buf.current_lane = lane
        buf.enable = True
        buf.lane = lane
        buf.reset_multiplier = MagicMock()
        buf.disable_buffer()
        assert buf.enable is False

    def test_disable_buffer_calls_reset_multiplier(self):
        buf = _make_buffer()
        lane = _make_lane(buf)
        buf.current_lane = lane
        buf.enable = True
        buf.reset_multiplier = MagicMock()
        buf.disable_buffer()
        buf.reset_multiplier.assert_called_once()

    def test_enable_buffer_sets_enable_true(self):
        buf = _make_buffer()
        lane = _make_lane(buf)
        buf.set_multiplier = MagicMock()
        buf.logger = MagicMock()
        buf.enable_buffer(lane)
        assert buf.enable is True
        buf.logger.debug.assert_called_once_with(
            "{} buffer enabled for {}".format(buf.name, lane.name))
    
    def test_enable_buffer_sets_enable_true_has_led(self):
        buf = _make_buffer()
        lane = _make_lane(buf)
        buf.led = "LedSet"
        buf.led_index = 2
        buf.set_multiplier = MagicMock()
        buf.afc.function.afc_led = MagicMock()

        buf.enable_buffer(lane)
        assert buf.enable is True
        buf.afc.function.afc_led.assert_called_once_with(buf.led_buffer_disabled,
                                                         buf.led_index)
    
    def test_enable_buffer_sets_current_lane(self):
        buf = _make_buffer()
        lane = _make_lane(buf)
        buf.set_multiplier = MagicMock()
        buf.enable_buffer(lane)
        assert buf.current_lane == lane

    def test_enable_buffer_applies_multiplier_trailing(self):
        buf = _make_buffer()
        lane = _make_lane(buf)
        buf.set_multiplier = MagicMock()
        buf.last_state = TRAILING_STATE_NAME
        buf.enable_buffer(lane)
        call_arg = buf.set_multiplier.call_args[0][0]
        assert call_arg < 1.0  # should be multiplier_low or derivative
    
    def test_enable_buffer_applies_multiplier_trailing_fault_enabled(self):
        buf = _make_buffer(error_sensitivity=5)
        lane = _make_lane(buf)
        multiplier = (buf.multiplier_low*2)/5
        buf.set_multiplier = MagicMock()
        buf.start_fault_detection = MagicMock()
        buf.last_state = TRAILING_STATE_NAME
        buf.enable_buffer(lane)
        buf.start_fault_detection.assert_called_once_with(0, multiplier)

    def test_enable_buffer_applies_multiplier_advancing(self):
        buf = _make_buffer()
        buf.set_multiplier = MagicMock()
        lane = _make_lane(buf)
        buf.last_state = ADVANCING_STATE_NAME
        buf.enable_buffer(lane)
        call_arg = buf.set_multiplier.call_args[0][0]
        assert call_arg > 1.0  # should be multiplier_high or derivative
    
    def test_enable_buffer_applies_multiplier_advancing_fault_enabled(self):
        buf = _make_buffer(error_sensitivity=5)
        lane = _make_lane(buf)
        multiplier = buf.multiplier_high * 1.5
        buf.set_multiplier = MagicMock()
        buf.start_fault_detection = MagicMock()
        buf.last_state = ADVANCING_STATE_NAME

        buf.enable_buffer(lane)
        buf.start_fault_detection.assert_called_once_with(0, multiplier)

    def test_enable_buffer_compressed_overrides_trailing_last_state(self):
        # Buffer already on its compressed switch with a stale trailing state: feed faster
        buf = _make_buffer()
        lane = _make_lane(buf)
        buf.set_multiplier = MagicMock()
        buf.last_state = TRAILING_STATE_NAME
        buf.trailing_state = True
        buf.enable_buffer(lane)
        buf.set_multiplier.assert_called_once_with(buf.multiplier_high)
        assert buf.enable is True
        assert buf.current_lane is lane
        assert buf.logger.messages == [("debug", "TN buffer enabled for lane1")]

    def test_enable_buffer_compressed_overrides_trailing_last_state_fault_enabled(self):
        buf = _make_buffer(error_sensitivity=5)
        lane = _make_lane(buf)
        buf.start_fault_detection = MagicMock()
        buf.last_state = TRAILING_STATE_NAME
        buf.trailing_state = True
        buf.enable_buffer(lane)
        buf.start_fault_detection.assert_called_once_with(0, pytest.approx(1.65))
        assert buf.enable is True
        assert buf.current_lane is lane
        assert buf.logger.messages == [("debug", "TN buffer enabled for lane1")]

    def test_enable_buffer_expanded_overrides_advancing_last_state(self):
        # Buffer already on its expanded switch with a stale advancing state: feed slower
        buf = _make_buffer()
        lane = _make_lane(buf)
        buf.set_multiplier = MagicMock()
        buf.last_state = ADVANCING_STATE_NAME
        buf.advance_state = True
        buf.enable_buffer(lane)
        buf.set_multiplier.assert_called_once_with(buf.multiplier_low)
        assert buf.enable is True
        assert buf.current_lane is lane
        assert buf.logger.messages == [("debug", "TN buffer enabled for lane1")]

    def test_enable_buffer_expanded_overrides_advancing_last_state_fault_enabled(self):
        buf = _make_buffer(error_sensitivity=5)
        lane = _make_lane(buf)
        buf.start_fault_detection = MagicMock()
        buf.last_state = ADVANCING_STATE_NAME
        buf.advance_state = True
        buf.enable_buffer(lane)
        buf.start_fault_detection.assert_called_once_with(0, pytest.approx(0.36))
        assert buf.enable is True
        assert buf.current_lane is lane
        assert buf.logger.messages == [("debug", "TN buffer enabled for lane1")]

    def test_enable_buffer_toolchange_onto_compressed_buffer(self):
        # Previous lane last slowed (trailing state). The new lane's load leaves the buffer on its
        # compressed switch; load_sequence enables without fault detection, then
        # enable_fault_detection enables again with it. Both must feed faster.
        buf = _make_buffer(error_sensitivity=5)
        lane = _make_lane(buf)
        buf.last_state = TRAILING_STATE_NAME
        buf.trailing_state = True
        buf.set_multiplier = MagicMock()
        buf.start_fault_detection = MagicMock()

        buf.disable_fault_sensitivity()
        assert buf.fault_sensitivity == 0
        buf.enable_buffer(lane)
        buf.set_multiplier.assert_called_once_with(buf.multiplier_high)
        assert buf.enable is True
        assert buf.current_lane is lane
        assert buf.logger.messages == [("debug", "TN buffer enabled for lane1")]

        buf.restore_fault_sensitivity()
        assert buf.fault_sensitivity == 60
        buf.enable_buffer(lane)
        buf.start_fault_detection.assert_called_once_with(0, pytest.approx(1.65))
        assert buf.enable is True
        assert buf.current_lane is lane
        assert buf.logger.messages == [("debug", "TN buffer enabled for lane1"),
                                       ("debug", "TN buffer enabled for lane1")]

class TestSetMultiplier:
    def test_set_multi_not_enabled(self):
        buf = _make_buffer()

        buf.set_multiplier(1)
        assert 0 == len(buf.logger.messages) # Verifying that return happened and logger.debug was not called
    
    def test_set_multi_current_lane_none(self):
        buf = _make_buffer()
        buf.enable = True

        buf.set_multiplier(1)
        assert 0 == len(buf.logger.messages) # Verifying that return happened and logger.debug was not called

    def test_set_multi_current_lane_extruder_none(self):
        buf = _make_buffer()
        lane = _make_lane(buf)
        lane.extruder_stepper = None
        buf.enable = True
        buf.current_lane = lane

        buf.set_multiplier(10)
        assert 0 == len(buf.logger.messages) # Verifying that return happened and logger.debug was not called 

    def test_set_multi_multiplier_greater_than_1(self):
        rotation_return_value = 23.12345
        multiplier = 1.15
        buf = _make_buffer()
        lane = _make_lane(buf)
        lane.update_rotation_distance = MagicMock()
        lane.extruder_stepper = MagicMock()
        lane.extruder_stepper.stepper.get_rotation_distance = MagicMock(return_value=[rotation_return_value])
        buf.enable = True
        buf.current_lane = lane
        buf.afc.function.afc_led = MagicMock()

        buf.set_multiplier(multiplier)
        lane.update_rotation_distance.assert_called_once_with(multiplier)
        buf.afc.function.afc_led.assert_not_called()
        assert ADVANCING_STATE_NAME == buf.last_state
        assert buf._last_multiplier == multiplier
        debug_msgs = [m for lvl, m in buf.logger.messages if lvl == "debug"]
        assert any(f"New rotation distance for {lane.name} after applying factor: {rotation_return_value:.4f}" in m for m in debug_msgs)

    def test_set_multi_multiplier_greater_than_1_has_led(self):
        rotation_return_value = 23.12345
        multiplier = 1.15
        buf = _make_buffer()
        lane = _make_lane(buf)
        lane.update_rotation_distance = MagicMock()
        lane.extruder_stepper = MagicMock()
        lane.extruder_stepper.stepper.get_rotation_distance = MagicMock(return_value=[rotation_return_value])
        buf.enable = True
        buf.current_lane = lane
        buf.led = "Valid"
        buf.led_index = 1
        buf.afc.function.afc_led = MagicMock()

        buf.set_multiplier(multiplier)
        buf.afc.function.afc_led.assert_called_once_with(buf.led_trailing, buf.led_index)
    
    def test_set_multi_multiplier_less_than_1(self):
        rotation_return_value = 23.12345
        multiplier = .9
        buf = _make_buffer()
        lane = _make_lane(buf)
        lane.update_rotation_distance = MagicMock()
        lane.extruder_stepper = MagicMock()
        lane.extruder_stepper.stepper.get_rotation_distance = MagicMock(return_value=[rotation_return_value])
        buf.enable = True
        buf.current_lane = lane
        buf.afc.function.afc_led = MagicMock()

        buf.set_multiplier(multiplier)
        lane.update_rotation_distance.assert_called_once_with(multiplier)
        buf.afc.function.afc_led.assert_not_called()
        assert TRAILING_STATE_NAME == buf.last_state
        debug_msgs = [m for lvl, m in buf.logger.messages if lvl == "debug"]
        assert any(f"New rotation distance for {lane.name} after applying factor: {rotation_return_value:.4f}" in m for m in debug_msgs)

    def test_set_multi_multiplier_less_than_1_has_led(self):
        rotation_return_value = 23.12345
        multiplier = .9
        buf = _make_buffer()
        lane = _make_lane(buf)
        lane.update_rotation_distance = MagicMock()
        lane.extruder_stepper = MagicMock()
        lane.extruder_stepper.stepper.get_rotation_distance = MagicMock(return_value=[rotation_return_value])
        buf.enable = True
        buf.current_lane = lane
        buf.led = "Valid"
        buf.led_index = 1
        buf.afc.function.afc_led = MagicMock()

        buf.set_multiplier(multiplier)
        buf.afc.function.afc_led.assert_called_once_with(buf.led_advancing, buf.led_index)
    
    def test_set_multi_multiplier_is_one(self):
        rotation_return_value = 23.12345
        multiplier = 1
        buf = _make_buffer()
        lane = _make_lane(buf)
        lane.update_rotation_distance = MagicMock()
        lane.extruder_stepper = MagicMock()
        lane.extruder_stepper.stepper.get_rotation_distance = MagicMock(return_value=[rotation_return_value])
        buf.enable = True
        buf.current_lane = lane
        buf.led = "Valid"
        buf.led_index = 1
        buf.afc.function.afc_led = MagicMock()
        buf.last_state = "test_state"

        buf.set_multiplier(multiplier)
        buf.afc.function.afc_led.assert_not_called()
        # Verify that last state did not change
        assert "test_state" == buf.last_state


# ── advance_callback / trailing_callback ─────────────────────────────────────

class TestCallbacks:
    def test_advance_callback_records_advance_state(self):
        buf = _make_buffer()
        buf.advance_callback(100.0, True)
        assert buf.advance_state is True

    def test_advance_callback_records_false_state(self):
        buf = _make_buffer()
        buf.advance_state = True
        buf.advance_callback(100.0, False)
        assert buf.advance_state is False

    def test_advance_callback_sets_last_state_trailing(self):
        """After an advance event, last_state → TRAILING_STATE_NAME."""
        buf = _make_buffer()
        buf.advance_callback(100.0, True)
        assert buf.last_state == TRAILING_STATE_NAME

    def test_advance_callback_skipped_when_printer_not_ready(self):
        """printer.state_message != 'Printer is ready' -> inner block skipped
        even though enable=True and current_lane/state would otherwise fire it."""
        buf = _make_buffer()
        buf.printer.state_message = "Printer is not ready"
        buf.enable = True
        buf.current_lane = _make_lane(buf)
        buf.set_multiplier = MagicMock()
        buf.advance_callback(100.0, True)
        buf.set_multiplier.assert_not_called()

    def test_advance_callback_skipped_when_not_enabled(self):
        """enable=False -> inner block skipped even with printer ready."""
        buf = _make_buffer()
        buf.printer.state_message = "Printer is ready"
        buf.enable = False
        buf.current_lane = _make_lane(buf)
        buf.set_multiplier = MagicMock()
        buf.advance_callback(100.0, True)
        buf.set_multiplier.assert_not_called()

    def test_advance_true_no_fault_detection_sets_low_multiplier(self):
        buf = _make_buffer()
        buf.enable = True
        buf.current_lane = _make_lane(buf)
        buf.error_sensitivity = 0
        buf.multiplier_low = 0.7
        buf.set_multiplier = MagicMock()
        buf.advance_callback(100.0, True)
        buf.set_multiplier.assert_called_once_with(0.7)

    def test_advance_true_with_fault_detection_starts_detection(self):
        buf = _make_buffer()
        buf.enable = True
        buf.current_lane = _make_lane(buf)
        buf.error_sensitivity = 5
        buf.fault_sensitivity = buf.get_fault_sensitivity(5)
        buf.multiplier_low = 0.5
        buf.start_fault_detection = MagicMock()
        buf.set_multiplier = MagicMock()
        buf.advance_callback(100.0, True)
        buf.start_fault_detection.assert_called_once_with(100.0, 0.2)  # (0.5*2)/5
        buf.set_multiplier.assert_not_called()

    def test_advance_false_current_lane_none_no_fault_detection_noop(self):
        """current_lane is None -> the `state` branch is False regardless of
        state, and with fault detection off nothing happens."""
        buf = _make_buffer()
        buf.enable = True
        buf.current_lane = None
        buf.error_sensitivity = 0
        buf.set_multiplier = MagicMock()
        buf.stop_fault_timer = MagicMock()
        buf.advance_callback(100.0, True)
        buf.set_multiplier.assert_not_called()
        buf.stop_fault_timer.assert_not_called()

    def test_advance_false_with_fault_detection_stops_timer_and_resets(self):
        buf = _make_buffer()
        buf.enable = True
        buf.current_lane = _make_lane(buf)
        buf.error_sensitivity = 5
        buf.fault_sensitivity = buf.get_fault_sensitivity(5)
        buf.multiplier_low = 0.6
        buf.stop_fault_timer = MagicMock()
        buf.set_multiplier = MagicMock()
        buf.logger = MagicMock()
        buf.advance_callback(100.0, False)
        buf.stop_fault_timer.assert_called_once_with(100.0)
        buf.set_multiplier.assert_called_once_with(0.6)
        buf.logger.debug.assert_called_once_with("Buffer Triggered State: Advanced")

    def test_advance_false_no_fault_detection_is_noop(self):
        buf = _make_buffer()
        buf.enable = True
        buf.current_lane = _make_lane(buf)
        buf.error_sensitivity = 0
        buf.set_multiplier = MagicMock()
        buf.advance_callback(100.0, False)
        buf.set_multiplier.assert_not_called()

    def test_advance_callback_debug_log_on_trigger(self):
        buf = _make_buffer()
        buf.enable = True
        lane = _make_lane(buf)
        lane.extruder_stepper = MagicMock()
        lane.extruder_stepper.stepper.get_rotation_distance.return_value = [22.5]
        buf.current_lane = lane
        buf.error_sensitivity = 0
        buf.logger = MagicMock()
        buf.advance_callback(100.0, True)
        assert any(
            c.args and "Buffer Triggered State: Advanced" in c.args[0]
            for c in buf.logger.debug.call_args_list)

    def test_trailing_callback_records_trailing_state(self):
        buf = _make_buffer()
        buf.trailing_callback(100.0, True)
        assert buf.trailing_state is True

    def test_trailing_callback_sets_last_state_advancing(self):
        """After a trailing event, last_state → ADVANCING_STATE_NAME."""
        buf = _make_buffer()
        buf.trailing_callback(100.0, True)
        assert buf.last_state == ADVANCING_STATE_NAME

    def test_trailing_callback_skipped_when_printer_not_ready(self):
        buf = _make_buffer()
        buf.printer.state_message = "Printer is not ready"
        buf.enable = True
        buf.current_lane = _make_lane(buf)
        buf.set_multiplier = MagicMock()
        buf.trailing_callback(100.0, True)
        buf.set_multiplier.assert_not_called()

    def test_trailing_callback_skipped_when_not_enabled(self):
        buf = _make_buffer()
        buf.printer.state_message = "Printer is ready"
        buf.enable = False
        buf.current_lane = _make_lane(buf)
        buf.set_multiplier = MagicMock()
        buf.trailing_callback(100.0, True)
        buf.set_multiplier.assert_not_called()

    def test_trailing_true_no_fault_detection_sets_high_multiplier(self):
        buf = _make_buffer()
        buf.enable = True
        buf.current_lane = _make_lane(buf)
        buf.error_sensitivity = 0
        buf.multiplier_high = 1.3
        buf.set_multiplier = MagicMock()
        buf.trailing_callback(100.0, True)
        buf.set_multiplier.assert_called_once_with(1.3)

    def test_trailing_true_with_fault_detection_starts_detection(self):
        buf = _make_buffer()
        buf.enable = True
        buf.current_lane = _make_lane(buf)
        buf.error_sensitivity = 5
        buf.fault_sensitivity = buf.get_fault_sensitivity(5)
        buf.multiplier_high = 1.2
        buf.start_fault_detection = MagicMock()
        buf.set_multiplier = MagicMock()
        buf.trailing_callback(100.0, True)
        buf.start_fault_detection.assert_called_once_with(100.0, pytest.approx(1.8))  # 1.2*1.5
        buf.set_multiplier.assert_not_called()

    def test_trailing_false_current_lane_none_no_fault_detection_noop(self):
        buf = _make_buffer()
        buf.enable = True
        buf.current_lane = None
        buf.error_sensitivity = 0
        buf.set_multiplier = MagicMock()
        buf.stop_fault_timer = MagicMock()
        buf.trailing_callback(100.0, True)
        buf.set_multiplier.assert_not_called()
        buf.stop_fault_timer.assert_not_called()

    def test_trailing_false_with_fault_detection_stops_timer_and_resets(self):
        buf = _make_buffer()
        buf.enable = True
        buf.current_lane = _make_lane(buf)
        buf.error_sensitivity = 5
        buf.fault_sensitivity = buf.get_fault_sensitivity(5)
        buf.multiplier_high = 1.4
        buf.stop_fault_timer = MagicMock()
        buf.set_multiplier = MagicMock()
        buf.logger = MagicMock()
        buf.trailing_callback(100.0, False)
        buf.stop_fault_timer.assert_called_once_with(100.0)
        buf.set_multiplier.assert_called_once_with(1.4)
        buf.logger.debug.assert_called_once_with("Buffer Triggered State: Trailing")

    def test_trailing_false_no_fault_detection_is_noop(self):
        buf = _make_buffer()
        buf.enable = True
        buf.current_lane = _make_lane(buf)
        buf.error_sensitivity = 0
        buf.set_multiplier = MagicMock()
        buf.trailing_callback(100.0, False)
        buf.set_multiplier.assert_not_called()

    def test_trailing_callback_debug_log_on_trigger(self):
        buf = _make_buffer()
        buf.enable = True
        lane = _make_lane(buf)
        lane.extruder_stepper = MagicMock()
        lane.extruder_stepper.stepper.get_rotation_distance.return_value = [22.5]
        buf.current_lane = lane
        buf.error_sensitivity = 0
        buf.logger = MagicMock()
        buf.trailing_callback(100.0, True)
        assert any(
            c.args and "Buffer Triggered State: Trailing" in c.args[0]
            for c in buf.logger.debug.call_args_list)


# ── reset_multiplier ─────────────────────────────────────────────────────────

class TestResetMultiplier:
    def test_no_current_lane_returns_early(self):
        buf = _make_buffer()
        buf.current_lane = None
        buf.logger = MagicMock()
        buf.reset_multiplier()  # must not raise
        buf.logger.debug.assert_called_once_with("Buffer multiplier reset")

    def test_no_extruder_stepper_returns_early(self):
        buf = _make_buffer()
        lane = _make_lane(buf)
        lane.extruder_stepper = None
        buf.current_lane = lane
        buf.reset_multiplier()  # must not raise

    def test_resets_rotation_distance_and_logs(self):
        buf = _make_buffer()
        lane = _make_lane(buf)
        lane.extruder_stepper = MagicMock()
        lane.extruder_stepper.stepper.get_rotation_distance.return_value = [22.5]
        lane.update_rotation_distance = MagicMock()
        buf.current_lane = lane
        buf.logger = MagicMock()

        buf.reset_multiplier()

        lane.update_rotation_distance.assert_called_once_with(1)
        assert any(
            c.args and "Rotation distance reset for" in c.args[0]
            and "22.5000" in c.args[0]
            for c in buf.logger.info.call_args_list)


# ── pause_on_error ────────────────────────────────────────────────────────────

class TestCmdSetBufferMultiplier:
    def _ready_buf(self):
        buf = _make_buffer()
        buf.enable = True
        lane = _make_lane(buf)
        lane.extruder_stepper = MagicMock()
        lane.extruder_stepper.stepper.get_rotation_distance.return_value = [20.0]
        lane.update_rotation_distance = MagicMock()
        buf.current_lane = lane
        buf.logger = MagicMock()
        return buf, lane

    def test_no_current_lane_is_noop(self):
        buf = _make_buffer()
        buf.enable = True
        buf.current_lane = None
        buf.logger = MagicMock()
        buf.cmd_SET_BUFFER_MULTIPLIER(_make_gcmd({"MULTIPLIER": "HIGH"}, {"FACTOR": 1.2}))
        buf.logger.info.assert_not_called()

    def test_not_enabled_is_noop(self):
        buf = _make_buffer()
        buf.enable = False
        buf.current_lane = _make_lane(buf)
        buf.logger = MagicMock()
        buf.cmd_SET_BUFFER_MULTIPLIER(_make_gcmd({"MULTIPLIER": "HIGH"}, {"FACTOR": 1.2}))
        buf.logger.info.assert_not_called()

    def test_missing_multiplier_logs_and_returns(self):
        buf, lane = self._ready_buf()
        buf.cmd_SET_BUFFER_MULTIPLIER(_make_gcmd({}, {"FACTOR": 1.2}))
        buf.logger.info.assert_called_once_with("Multiplier must be provided, HIGH or LOW")

    def test_factor_not_positive_logs_and_returns(self):
        buf, lane = self._ready_buf()
        buf.cmd_SET_BUFFER_MULTIPLIER(_make_gcmd({"MULTIPLIER": "HIGH"}, {"FACTOR": 0.0}))
        buf.logger.info.assert_called_once_with("FACTOR must be greater than 0")

    def test_high_with_factor_over_one_sets_multiplier_high(self):
        buf, lane = self._ready_buf()
        buf.type = "switched"
        buf.last_state = ADVANCING_STATE_NAME
        buf.cmd_SET_BUFFER_MULTIPLIER(_make_gcmd({"MULTIPLIER": "high"}, {"FACTOR": 1.3}))
        assert buf.multiplier_high == 1.3
        assert buf._last_multiplier == 1.3
        assert buf.last_state == ADVANCING_STATE_NAME
        lane.update_rotation_distance.assert_called_once_with(1.3)
        assert [c.args[0] for c in buf.logger.info.call_args_list] == [
            "multiplier_high set to 1.3",
            "multiplier_high: 1.3 MUST be updated under buffer config for value to be saved",
        ]

    def test_high_not_switched_type_skips_set_multiplier(self):
        buf, lane = self._ready_buf()
        buf.type = "FPS_PSF"
        buf.last_state = ADVANCING_STATE_NAME
        buf.cmd_SET_BUFFER_MULTIPLIER(_make_gcmd({"MULTIPLIER": "HIGH"}, {"FACTOR": 1.3}))
        assert buf.multiplier_high == 1.3
        assert buf._last_multiplier == 1
        lane.update_rotation_distance.assert_not_called()

    def test_low_with_factor_under_one_sets_multiplier_low(self):
        buf, lane = self._ready_buf()
        buf.type = "switched"
        buf.last_state = TRAILING_STATE_NAME
        buf.cmd_SET_BUFFER_MULTIPLIER(_make_gcmd({"MULTIPLIER": "low"}, {"FACTOR": 0.8}))
        assert buf.multiplier_low == 0.8
        assert buf._last_multiplier == 0.8
        assert buf.last_state == TRAILING_STATE_NAME
        lane.update_rotation_distance.assert_called_once_with(0.8)
        assert [c.args[0] for c in buf.logger.info.call_args_list] == [
            "multiplier_low set to 0.8",
            "multiplier_low: 0.8 MUST be updated under buffer config for value to be saved",
        ]

    def test_low_not_switched_type_skips_set_multiplier(self):
        buf, lane = self._ready_buf()
        buf.type = "FPS_PSF"
        buf.last_state = TRAILING_STATE_NAME
        buf.cmd_SET_BUFFER_MULTIPLIER(_make_gcmd({"MULTIPLIER": "LOW"}, {"FACTOR": 0.8}))
        assert buf.multiplier_low == 0.8
        assert buf._last_multiplier == 1
        lane.update_rotation_distance.assert_not_called()

    def _fault_buf(self, last_state, fault_enabled, advance_state=False, trailing_state=False):
        buf, lane = self._ready_buf()
        buf.type = "switched"
        buf.last_state = last_state
        buf.fault_sensitivity = 5.0 if fault_enabled else 0.0
        buf.advance_state = advance_state
        buf.trailing_state = trailing_state
        buf.start_fault_detection = MagicMock()
        return buf, lane

    def test_high_fault_detection_switch_held_applies_boosted_multiplier(self):
        buf, lane = self._fault_buf(ADVANCING_STATE_NAME, True, trailing_state=True)
        buf.cmd_SET_BUFFER_MULTIPLIER(_make_gcmd({"MULTIPLIER": "HIGH"}, {"FACTOR": 1.3}))
        assert buf.multiplier_high == 1.3
        assert buf._last_multiplier == pytest.approx(1.95)
        assert buf.last_state == ADVANCING_STATE_NAME
        lane.update_rotation_distance.assert_called_once_with(pytest.approx(1.95))
        buf.start_fault_detection.assert_not_called()
        assert [c.args[0] for c in buf.logger.info.call_args_list] == [
            "multiplier_high set to 1.3",
            "multiplier_high: 1.3 MUST be updated under buffer config for value to be saved",
        ]

    def test_high_fault_detection_switch_released_applies_plain_multiplier(self):
        buf, lane = self._fault_buf(ADVANCING_STATE_NAME, True, trailing_state=False)
        buf.cmd_SET_BUFFER_MULTIPLIER(_make_gcmd({"MULTIPLIER": "HIGH"}, {"FACTOR": 1.3}))
        assert buf.multiplier_high == 1.3
        assert buf._last_multiplier == 1.3
        lane.update_rotation_distance.assert_called_once_with(1.3)
        assert [c.args[0] for c in buf.logger.info.call_args_list] == [
            "multiplier_high set to 1.3",
            "multiplier_high: 1.3 MUST be updated under buffer config for value to be saved",
        ]

    def test_high_no_fault_detection_switch_held_applies_plain_multiplier(self):
        buf, lane = self._fault_buf(ADVANCING_STATE_NAME, False, trailing_state=True)
        buf.cmd_SET_BUFFER_MULTIPLIER(_make_gcmd({"MULTIPLIER": "HIGH"}, {"FACTOR": 1.3}))
        assert buf.multiplier_high == 1.3
        assert buf._last_multiplier == 1.3
        lane.update_rotation_distance.assert_called_once_with(1.3)
        assert [c.args[0] for c in buf.logger.info.call_args_list] == [
            "multiplier_high set to 1.3",
            "multiplier_high: 1.3 MUST be updated under buffer config for value to be saved",
        ]

    def test_low_fault_detection_switch_held_applies_reduced_multiplier(self):
        buf, lane = self._fault_buf(TRAILING_STATE_NAME, True, advance_state=True)
        buf.cmd_SET_BUFFER_MULTIPLIER(_make_gcmd({"MULTIPLIER": "LOW"}, {"FACTOR": 0.8}))
        assert buf.multiplier_low == 0.8
        assert buf._last_multiplier == pytest.approx(0.32)
        assert buf.last_state == TRAILING_STATE_NAME
        lane.update_rotation_distance.assert_called_once_with(pytest.approx(0.32))
        buf.start_fault_detection.assert_not_called()
        assert [c.args[0] for c in buf.logger.info.call_args_list] == [
            "multiplier_low set to 0.8",
            "multiplier_low: 0.8 MUST be updated under buffer config for value to be saved",
        ]

    def test_low_fault_detection_switch_released_applies_plain_multiplier(self):
        buf, lane = self._fault_buf(TRAILING_STATE_NAME, True, advance_state=False)
        buf.cmd_SET_BUFFER_MULTIPLIER(_make_gcmd({"MULTIPLIER": "LOW"}, {"FACTOR": 0.8}))
        assert buf.multiplier_low == 0.8
        assert buf._last_multiplier == 0.8
        lane.update_rotation_distance.assert_called_once_with(0.8)
        assert [c.args[0] for c in buf.logger.info.call_args_list] == [
            "multiplier_low set to 0.8",
            "multiplier_low: 0.8 MUST be updated under buffer config for value to be saved",
        ]

    def test_low_no_fault_detection_switch_held_applies_plain_multiplier(self):
        buf, lane = self._fault_buf(TRAILING_STATE_NAME, False, advance_state=True)
        buf.cmd_SET_BUFFER_MULTIPLIER(_make_gcmd({"MULTIPLIER": "LOW"}, {"FACTOR": 0.8}))
        assert buf.multiplier_low == 0.8
        assert buf._last_multiplier == 0.8
        lane.update_rotation_distance.assert_called_once_with(0.8)
        assert [c.args[0] for c in buf.logger.info.call_args_list] == [
            "multiplier_low set to 0.8",
            "multiplier_low: 0.8 MUST be updated under buffer config for value to be saved",
        ]

    def test_high_with_factor_not_over_one_falls_to_else(self):
        buf, lane = self._ready_buf()
        buf.cmd_SET_BUFFER_MULTIPLIER(_make_gcmd({"MULTIPLIER": "HIGH"}, {"FACTOR": 0.9}))
        assert any(
            "multiplier_high must be greater than or equal to 1" in c.args[0]
            for c in buf.logger.info.call_args_list)

    def test_low_with_factor_not_under_one_falls_to_else(self):
        buf, lane = self._ready_buf()
        buf.cmd_SET_BUFFER_MULTIPLIER(_make_gcmd({"MULTIPLIER": "LOW"}, {"FACTOR": 1.1}))
        assert any(
            "multiplier_high must be greater than or equal to 1" in c.args[0]
            for c in buf.logger.info.call_args_list)

    def test_unrecognized_multiplier_falls_to_else(self):
        buf, lane = self._ready_buf()
        buf.cmd_SET_BUFFER_MULTIPLIER(_make_gcmd({"MULTIPLIER": "SIDEWAYS"}, {"FACTOR": 1.1}))
        assert any(
            "multiplier_high must be greater than or equal to 1" in c.args[0]
            for c in buf.logger.info.call_args_list)

    def test_high_with_factor_one_sets_multiplier_high(self):
        buf, lane = self._ready_buf()
        buf.type = "switched"
        buf.last_state = ADVANCING_STATE_NAME
        buf.cmd_SET_BUFFER_MULTIPLIER(_make_gcmd({"MULTIPLIER": "high"}, {"FACTOR": 1.0}))
        assert buf.multiplier_high == 1.0
        assert lane.update_rotation_distance.call_args[0][0] == 1.0
        assert any(
            c.args == ("multiplier_high set to 1.0",)
            for c in buf.logger.info.call_args_list)
        assert any(
            "multiplier_high: 1.0 MUST be updated under buffer config" in c.args[0]
            for c in buf.logger.info.call_args_list)

    def test_low_with_factor_one_sets_multiplier_low(self):
        buf, lane = self._ready_buf()
        buf.type = "switched"
        buf.last_state = TRAILING_STATE_NAME
        buf.cmd_SET_BUFFER_MULTIPLIER(_make_gcmd({"MULTIPLIER": "low"}, {"FACTOR": 1.0}))
        assert buf.multiplier_low == 1.0
        assert lane.update_rotation_distance.call_args[0][0] == 1.0
        assert any(
            c.args == ("multiplier_low set to 1.0",)
            for c in buf.logger.info.call_args_list)
        assert any(
            "multiplier_low: 1.0 MUST be updated under buffer config" in c.args[0]
            for c in buf.logger.info.call_args_list)

    def test_set_multiplier_low_cant_change_buffer_state(self):
        buf, lane = self._ready_buf()
        buf.trailing_callback(100.0, True)
        assert buf.last_state == ADVANCING_STATE_NAME
        buf.logger.reset_mock()
        buf.cmd_SET_BUFFER_MULTIPLIER(_make_gcmd({"MULTIPLIER": "LOW"}, {"FACTOR": 0.8}))
        assert buf.multiplier_low == 0.8
        buf.cmd_QUERY_BUFFER(_make_gcmd())
        assert buf.last_state == ADVANCING_STATE_NAME
        assert [c.args[0] for c in buf.logger.info.call_args_list] == [
            "multiplier_low set to 0.8",
            "multiplier_low: 0.8 MUST be updated under buffer config for value to be saved",
            f"TN : Advancing (buffer is expanding)\n{lane.name} Rotation distance: 20.0000",
        ]

    def test_set_multiplier_high_cant_change_buffer_state(self):
        buf, lane = self._ready_buf()
        buf.advance_callback(100.0, True)
        assert buf.last_state == TRAILING_STATE_NAME
        buf.logger.reset_mock()
        buf.cmd_SET_BUFFER_MULTIPLIER(_make_gcmd({"MULTIPLIER": "High"}, {"FACTOR": 1.2}))
        assert buf.multiplier_high == 1.2
        buf.cmd_QUERY_BUFFER(_make_gcmd())
        assert buf.last_state == TRAILING_STATE_NAME
        assert [c.args[0] for c in buf.logger.info.call_args_list] == [
            "multiplier_high set to 1.2",
            "multiplier_high: 1.2 MUST be updated under buffer config for value to be saved",
            f"TN : Trailing (buffer is compressing)\n{lane.name} Rotation distance: 20.0000",
        ]


class TestCmdSetRotationFactor:
    def _ready_buf(self):
        buf = _make_buffer()
        buf.enable = True
        lane = _make_lane(buf)
        lane.extruder_stepper = MagicMock()
        lane.extruder_stepper.stepper.get_rotation_distance.return_value = [20.0]
        lane.update_rotation_distance = MagicMock()
        buf.current_lane = lane
        buf.logger = MagicMock()
        return buf, lane

    def test_not_enabled_logs_not_enabled_message(self):
        buf = _make_buffer()
        buf.name = "TN"
        buf.enable = False
        buf.current_lane = _make_lane(buf)
        buf.logger = MagicMock()
        buf.cmd_SET_ROTATION_FACTOR(_make_gcmd({}, {"FACTOR": 1.2}))
        buf.logger.info.assert_called_once_with("BUFFER TN NOT ENABLED")

    def test_no_current_lane_logs_not_enabled_message(self):
        buf = _make_buffer()
        buf.name = "TN"
        buf.enable = True
        buf.current_lane = None
        buf.logger = MagicMock()
        buf.cmd_SET_ROTATION_FACTOR(_make_gcmd({}, {"FACTOR": 1.2}))
        buf.logger.info.assert_called_once_with("BUFFER TN NOT ENABLED")

    def test_factor_not_positive_logs_and_returns(self):
        buf, lane = self._ready_buf()
        buf.cmd_SET_ROTATION_FACTOR(_make_gcmd({}, {"FACTOR": 0.0}))
        buf.logger.info.assert_called_once_with("FACTOR must be greater than 0")
        lane.update_rotation_distance.assert_not_called()

    def test_factor_of_one_resets_to_base(self):
        buf, lane = self._ready_buf()
        buf.cmd_SET_ROTATION_FACTOR(_make_gcmd({}, {"FACTOR": 1.0}))
        lane.update_rotation_distance.assert_called_once_with(1)
        buf.logger.info.assert_called_once_with("Rotation distance reset to base value")

    def test_default_factor_when_not_provided_resets_to_base(self):
        buf, lane = self._ready_buf()
        buf.cmd_SET_ROTATION_FACTOR(_make_gcmd({}, {}))  # FACTOR defaults to 1.0
        lane.update_rotation_distance.assert_called_once_with(1)

    def test_nontrivial_factor_applies_directly(self):
        buf, lane = self._ready_buf()
        buf.cmd_SET_ROTATION_FACTOR(_make_gcmd({}, {"FACTOR": 1.25}))
        lane.update_rotation_distance.assert_called_once_with(1.25)


class TestCmdQueryBufferBase:
    """cmd_QUERY_BUFFER on the AFCBuffer (switched/turtleneck) base class."""

    def test_reports_state_without_extra_when_disabled(self):
        buf = _make_buffer()
        buf.last_state = NEUTRAL_STATE_NAME
        buf.enable = False
        buf.logger = MagicMock()
        buf.cmd_QUERY_BUFFER(_make_gcmd())
        msg = buf.logger.info.call_args[0][0]
        assert "Neutral" in msg
        assert "Rotation distance" not in msg

    def test_trailing_state_appends_compressing_label(self):
        buf = _make_buffer()
        buf.last_state = TRAILING_STATE_NAME
        buf.logger = MagicMock()
        buf.cmd_QUERY_BUFFER(_make_gcmd())
        msg = buf.logger.info.call_args[0][0]
        assert "(buffer is compressing)" in msg

    def test_advancing_state_appends_expanding_label(self):
        buf = _make_buffer()
        buf.last_state = ADVANCING_STATE_NAME
        buf.logger = MagicMock()
        buf.cmd_QUERY_BUFFER(_make_gcmd())
        msg = buf.logger.info.call_args[0][0]
        assert "(buffer is expanding)" in msg

    def test_enabled_with_lane_reports_rotation_distance(self):
        buf = _make_buffer()
        buf.enable = True
        lane = _make_lane(buf)
        lane.extruder_stepper = MagicMock()
        lane.extruder_stepper.stepper.get_rotation_distance.return_value = [18.75]
        buf.current_lane = lane
        buf.error_sensitivity = 0
        buf.logger = MagicMock()
        buf.cmd_QUERY_BUFFER(_make_gcmd())
        msg = buf.logger.info.call_args[0][0]
        assert "18.7500" in msg
        assert lane.name in msg

    def _enabled_buf_with_lane(self):
        buf = _make_buffer()
        buf.enable = True
        buf.last_state = NEUTRAL_STATE_NAME
        buf.error_sensitivity = 4.0
        buf.logger = MagicMock()
        lane = _make_lane(buf)
        lane.name = "lane1"
        buf.current_lane = lane
        return buf, lane

    def test_lane_without_extruder_stepper_skips_rotation_distance(self):
        buf, lane = self._enabled_buf_with_lane()
        lane.extruder_stepper = None
        buf.cmd_QUERY_BUFFER(_make_gcmd())
        expected = (f"{buf.name} : {NEUTRAL_STATE_NAME}"
                    "\nFault detection enabled, sensitivity 4.0")
        assert buf.logger.info.call_args_list == [call(expected)]

    def test_lane_with_none_stepper_skips_rotation_distance(self):
        buf, lane = self._enabled_buf_with_lane()
        lane.extruder_stepper = MagicMock()
        lane.extruder_stepper.stepper = None
        buf.cmd_QUERY_BUFFER(_make_gcmd())
        expected = (f"{buf.name} : {NEUTRAL_STATE_NAME}"
                    "\nFault detection enabled, sensitivity 4.0")
        assert buf.logger.info.call_args_list == [call(expected)]

    def test_lane_with_stepper_reports_rotation_distance_exact(self):
        buf, lane = self._enabled_buf_with_lane()
        lane.extruder_stepper = MagicMock()
        lane.extruder_stepper.stepper.get_rotation_distance.return_value = [18.75]
        buf.cmd_QUERY_BUFFER(_make_gcmd())
        expected = (f"{buf.name} : {NEUTRAL_STATE_NAME}"
                    "\nlane1 Rotation distance: 18.7500"
                    "\nFault detection enabled, sensitivity 4.0")
        assert buf.logger.info.call_args_list == [call(expected)]

    def test_enabled_no_lane_skips_rotation_distance(self):
        buf = _make_buffer()
        buf.enable = True
        buf.current_lane = None
        buf.error_sensitivity = 0
        buf.last_state = NEUTRAL_STATE_NAME
        buf.logger = MagicMock()
        buf.cmd_QUERY_BUFFER(_make_gcmd())
        assert buf.logger.info.call_args_list == [call(f"{buf.name} : {NEUTRAL_STATE_NAME}")]

    def test_enabled_with_fault_detection_reports_sensitivity(self):
        buf = _make_buffer()
        buf.enable = True
        buf.current_lane = None
        buf.error_sensitivity = 4.0
        buf.logger = MagicMock()
        buf.cmd_QUERY_BUFFER(_make_gcmd())
        msg = buf.logger.info.call_args[0][0]
        assert "Fault detection enabled, sensitivity 4.0" in msg

    def test_disabled_skips_fault_detection_report_even_if_configured(self):
        buf = _make_buffer()
        buf.enable = False
        buf.error_sensitivity = 4.0
        buf.logger = MagicMock()
        buf.cmd_QUERY_BUFFER(_make_gcmd())
        msg = buf.logger.info.call_args[0][0]
        assert "Fault detection" not in msg


class TestPauseOnError:
    def test_does_not_pause_when_disabled(self):
        buf = _make_buffer()
        buf.enable = False
        buf.afc.error = MagicMock()
        buf.pause_on_error("fault", pause=True, gcmd="callback")
        buf.afc.error.AFC_error.assert_not_called()

    def test_does_not_pause_before_min_event_systime(self):
        buf = _make_buffer()
        buf.enable = True
        buf.min_event_systime = 9_999_999.0  # far in the future
        buf.afc.error = MagicMock()
        buf.afc.function.is_paused.return_value = False
        buf.pause_on_error("fault", pause=True, gcmd="callback")
        buf.afc.error.AFC_error.assert_not_called()

    def test_does_not_pause_when_already_paused(self):
        buf = _make_buffer()
        buf.enable = True
        buf.min_event_systime = 0.0
        buf.afc.error = MagicMock()
        buf.afc.function.is_paused.return_value = True
        buf.pause_on_error("fault", pause=True, gcmd="callback")
        buf.afc.error.AFC_error.assert_not_called()

    def test_pauses_when_all_conditions_met(self):
        buf = _make_buffer()
        buf.enable = True
        buf.min_event_systime = 0.0
        buf.afc.error = MagicMock()
        buf.afc.function.is_paused.return_value = False
        buf.last_state = TRAILING_STATE_NAME
        buf.pause_on_error("Something went wrong", pause=True, gcmd="callback")
        buf.afc.error.AFC_error.assert_called_once()
    
    def test_pauses_when_all_conditions_met_pause_false(self):
        buf = _make_buffer()
        buf.enable = True
        buf.min_event_systime = 0.0
        buf.afc.error = MagicMock()
        buf.afc.function.is_paused.return_value = False
        buf.last_state = TRAILING_STATE_NAME
        buf.pause_on_error("Something went wrong", pause=False, gcmd="callback")
        buf.afc.error.AFC_error.assert_not_called()

    def test_clog_message_appended_when_trailing(self):
        buf = _make_buffer()
        buf.enable = True
        buf.min_event_systime = 0.0
        buf.afc.error = MagicMock()
        buf.afc.function.is_paused.return_value = False
        buf.last_state = TRAILING_STATE_NAME
        buf.pause_on_error("Base message", pause=True, gcmd="callback")
        call_msg = buf.afc.error.AFC_error.call_args[0][0]
        assert "CLOG DETECTED" in call_msg

    def test_not_feeding_message_appended_when_advancing(self):
        buf = _make_buffer()
        buf.enable = True
        buf.min_event_systime = 0.0
        buf.afc.error = MagicMock()
        buf.afc.function.is_paused.return_value = False
        buf.last_state = ADVANCING_STATE_NAME
        buf.pause_on_error("Base message", pause=True, gcmd="callback")
        call_msg = buf.afc.error.AFC_error.call_args[0][0]
        assert "AFC NOT FEEDING" in call_msg


# ── fault timer helpers ───────────────────────────────────────────────────────

class TestFaultTimers:
    def test_start_fault_timer_sets_fault_timer_running(self):
        buf = _make_buffer()
        buf.extruder_pos_timer = MagicMock()
        buf.reactor.update_timer = MagicMock()

        buf.start_fault_timer(100.0)
        assert buf.fault_timer == "Running"
        buf.reactor.update_timer.assert_called_once_with(buf.extruder_pos_timer,
                                                         buf.reactor.NOW)

    def test_start_fault_timer_extruder_pos_timer_none(self):
        buf = _make_buffer()
        buf.extruder_pos_timer = None
        buf.reactor.update_timer = MagicMock()

        buf.start_fault_timer(100)
        assert None == buf.extruder_pos_timer
        buf.reactor.update_timer.assert_not_called()

    def test_stop_fault_timer_sets_fault_timer_stopped(self):
        buf = _make_buffer()
        buf.extruder_pos_timer = MagicMock()
        buf.reactor.update_timer = MagicMock()

        buf.stop_fault_timer(100.0)
        assert buf.fault_timer == "Stopped"
        buf.reactor.update_timer.assert_called_once_with(buf.extruder_pos_timer,
                                                         buf.reactor.NEVER)

    def test_stop_fault_timer_extruder_pos_timer_none(self):
        buf = _make_buffer()
        buf.extruder_pos_timer = MagicMock()
        buf.reactor.update_timer = MagicMock()
        buf.extruder_pos_timer = None

        buf.stop_fault_timer(100.0)
        assert None == buf.extruder_pos_timer
        buf.reactor.update_timer.assert_not_called()

class TestStartFaultDetection:
    def test_start_fault_detection(self):
        buf = _make_buffer()
        buf.set_multiplier = MagicMock()
        buf.update_filament_error_pos = MagicMock()
        buf.start_fault_timer = MagicMock()

        time = 100
        mult = 1.25

        buf.start_fault_detection(time, mult)
        buf.set_multiplier.assert_called_once_with(mult)
        buf.update_filament_error_pos.assert_called_once()
        buf.start_fault_timer.assert_called_once_with(time)
    
class TestGetExtruderPos:
    def test_get_extruder_pos_cur_pos_none(self):
        buf = _make_buffer()
        past_extruder_position = 1000
        buf.past_extruder_position = past_extruder_position
        buf.afc.function.get_extruder_pos = MagicMock(return_value=None)

        assert None == buf.get_extruder_pos()
        buf.afc.function.get_extruder_pos.assert_called_once_with(past_extruder_position=past_extruder_position)
    
    def test_get_extruder_pos_cur_pos_not_none(self):
        return_extruder_pos = 1500
        past_extruder_position = 1000
        buf = _make_buffer()
        buf.past_extruder_position = past_extruder_position
        buf.afc.function.get_extruder_pos = MagicMock(return_value=return_extruder_pos)

        assert return_extruder_pos == buf.get_extruder_pos()
        buf.afc.function.get_extruder_pos.assert_called_once_with(past_extruder_position=past_extruder_position)
        assert buf.past_extruder_position == return_extruder_pos


class TestUpdateFilamentErrorPos:
    def test_filament_error_pos_no_updated(self):
        buf = _make_buffer()
        error_pos = 10
        buf.filament_error_pos = error_pos
        buf.get_extruder_pos = MagicMock(return_value=None)

        buf.update_filament_error_pos()
        assert buf.filament_error_pos == error_pos
    
    def test_filament_error_pos_updated(self):
        buf = _make_buffer()
        error_pos = 10
        buf.filament_error_pos = error_pos
        buf.fault_sensitivity = 10
        buf.get_extruder_pos = MagicMock(return_value=20)

        buf.update_filament_error_pos()
        assert buf.filament_error_pos == 20 + buf.fault_sensitivity

# ── extruder_pos_update_event ─────────────────────────────────────────────────

class TestExtruderPosUpdateEvent:
    def test_returns_eventtime_plus_timeout_current_lane_none(self):
        buf = _make_buffer()
        buf.pause_on_error = MagicMock()
        buf.filament_error_pos = 50.0
        buf.get_extruder_pos = MagicMock(return_value=100)
        buf.afc.function.is_printing.return_value = False
        result = buf.extruder_pos_update_event(50)
        assert result == 50.0 + CHECK_RUNOUT_TIMEOUT
        buf.pause_on_error.assert_not_called()
    
    def test_returns_eventtime_plus_timeout_current_lane_none_is_printing_extruder_pos_none(self):
        buf = _make_buffer()
        buf.pause_on_error = MagicMock()
        buf.filament_error_pos = 50.0
        buf.get_extruder_pos = MagicMock(return_value=None)
        buf.afc.function.is_printing.return_value = True
        result = buf.extruder_pos_update_event(50)
        assert result == 50.0 + CHECK_RUNOUT_TIMEOUT
        buf.pause_on_error.assert_not_called()
    
    def test_returns_eventtime_plus_timeout_current_lane_none_is_printing_extruder_pos_is_not_none_filament_error_pos_none(self):
        buf = _make_buffer()
        buf.pause_on_error = MagicMock()
        buf.filament_error_pos = None
        buf.get_extruder_pos = MagicMock(return_value=100)
        buf.afc.function.is_printing.return_value = True
        result = buf.extruder_pos_update_event(50)
        assert result == 50.0 + CHECK_RUNOUT_TIMEOUT
        buf.pause_on_error.assert_not_called()
    
    def test_under_threshold_true_path(self):
        buf = _make_buffer()
        buf.pause_on_error = MagicMock()
        buf.filament_error_pos = 50
        buf.get_extruder_pos = MagicMock(return_value=40)
        buf.afc.function.is_printing.return_value = True
        result = buf.extruder_pos_update_event(50)
        assert result == 50.0 + CHECK_RUNOUT_TIMEOUT
        buf.pause_on_error.assert_not_called()

    def test_triggers_pause_when_extruder_pos_exceeds_threshold_not_stepperless_no_lane(self):
        buf = _make_buffer(error_sensitivity=5.0)
        buf.enable = True
        buf.min_event_systime = 0.0
        buf.filament_error_pos = 50.0
        buf.afc.error = MagicMock()
        buf.afc.function.is_paused.return_value = False
        buf.afc.function.is_printing.return_value = True
        buf.get_extruder_pos = MagicMock(return_value=55.0)  # > 50.0
        buf.update_filament_error_pos = MagicMock()
        buf.extruder_pos_update_event(100.0)
        buf.afc.error.AFC_error.assert_called_once_with(
            "AFC filament fault detected! Take necessary action.", True, gcmd="callback")
        buf.update_filament_error_pos.assert_called_once()
    
    def test_triggers_pause_when_extruder_pos_exceeds_threshold_not_stepperless_lane(self):
        buf = _make_buffer(error_sensitivity=5.0)
        lane = _make_lane(buf)
        buf.current_lane = lane
        buf.enable = True
        buf.min_event_systime = 0.0
        buf.filament_error_pos = 50.0
        buf.afc.error = MagicMock()
        buf.afc.function.is_paused.return_value = False
        buf.afc.function.is_printing.return_value = True
        buf.get_extruder_pos = MagicMock(return_value=55.0)  # > 50.0
        buf.update_filament_error_pos = MagicMock()
        lane.unit_obj.stepperless_drive = None
        buf.extruder_pos_update_event(100.0)
        buf.afc.error.AFC_error.assert_called_once_with(
            "AFC filament fault detected! Take necessary action.", True, gcmd="callback")
        buf.update_filament_error_pos.assert_called_once()
    
    def test_triggers_pause_when_extruder_pos_exceeds_threshold_stepperless_lane(self):
        buf = _make_buffer(error_sensitivity=5.0)
        lane = _make_lane(buf)
        buf.current_lane = lane
        buf.enable = True
        buf.min_event_systime = 0.0
        buf.filament_error_pos = 50.0
        buf.afc.error = MagicMock()
        buf.afc.function.is_paused.return_value = False
        buf.afc.function.is_printing.return_value = True
        buf.get_extruder_pos = MagicMock(return_value=55.0)  # > 50.0
        buf.update_filament_error_pos = MagicMock()
        lane.unit_obj.stepperless_drive = True
        buf.extruder_pos_update_event(100.0)
        buf.afc.error.AFC_error.assert_not_called()
        buf.update_filament_error_pos.assert_not_called()


# ── get_status ────────────────────────────────────────────────────────────────

class TestGetStatus:
    def test_returns_dict_with_expected_keys(self):
        buf = _make_buffer()
        buf.afc.function.get_current_lane_obj.return_value = None
        result = buf.get_status()
        for key in ("state", "lanes", "enabled", "rotation_distance",
                    "fault_detection_enabled", "error_sensitivity",
                    "fault_timer", "distance_to_fault", "multiplier"):
            assert key in result, f"Missing key: {key}"

    def test_enabled_false_by_default(self):
        buf = _make_buffer()
        buf.afc.function.get_current_lane_obj.return_value = None
        result = buf.get_status()
        assert result["enabled"] is False
        assert result["active_lane"] is None
        assert result["multiplier_high"] == buf.multiplier_high
        assert result["multiplier_low"] == buf.multiplier_low

    def test_rotation_distance_none_when_not_enabled(self):
        buf = _make_buffer()
        result = buf.get_status()
        assert result["rotation_distance"] is None
        assert result["active_lane"] is None

    def test_reports_multiplier_high_and_low(self):
        buf = _make_buffer()
        buf.multiplier_high = 1.23
        buf.multiplier_low = 0.77
        result = buf.get_status()
        assert result["multiplier_high"] == 1.23
        assert result["multiplier_low"] == 0.77

    def test_enabled_with_lane_reports_rotation_distance_and_active_lane(self):
        buf = _make_buffer()
        buf.enable = True
        lane = _make_lane(buf)
        lane.extruder_stepper = MagicMock()
        lane.extruder_stepper.stepper.get_rotation_distance.return_value = [19.5]
        buf.current_lane = lane
        result = buf.get_status()
        assert result["rotation_distance"] == 19.5
        assert result["active_lane"] == lane.name

    def test_enabled_with_lane_but_no_extruder_stepper_skips_rotation_distance(self):
        buf = _make_buffer()
        buf.enable = True
        lane = _make_lane(buf)
        lane.extruder_stepper = None
        buf.current_lane = lane
        result = buf.get_status()
        assert "rotation_distance" not in result
        assert result["active_lane"] == lane.name

    def test_enabled_with_lane_but_no_stepper_object_skips_rotation_distance(self):
        buf = _make_buffer()
        buf.enable = True
        lane = _make_lane(buf)
        lane.extruder_stepper = MagicMock()
        lane.extruder_stepper.stepper = None
        buf.current_lane = lane
        result = buf.get_status()
        assert "rotation_distance" not in result

    def test_distance_to_fault_reported_when_tracking(self):
        buf = _make_buffer()
        buf.error_sensitivity = 5.0
        buf.filament_error_pos = 100.0
        buf.get_extruder_pos = MagicMock(return_value=40.0)
        result = buf.get_status()
        assert result["distance_to_fault"] == 60.0
        assert result["filament_error_pos"] == 100.0
        assert result["current_pos"] == 40.0

    def test_distance_to_fault_none_when_extruder_pos_unavailable(self):
        buf = _make_buffer()
        buf.error_sensitivity = 5.0
        buf.filament_error_pos = 100.0
        buf.get_extruder_pos = MagicMock(return_value=None)
        result = buf.get_status()
        assert result["distance_to_fault"] is None
        assert "filament_error_pos" not in result

    def test_distance_to_fault_none_when_not_tracking(self):
        buf = _make_buffer()
        buf.error_sensitivity = 0
        buf.filament_error_pos = None
        result = buf.get_status()
        assert result["distance_to_fault"] is None


# ── cmd_ENABLE_BUFFER ─────────────────────────────────────────────────────────

class TestCmdEnableBuffer:
    def test_delegates_to_enable_buffer(self):
        """cmd_ENABLE_BUFFER should call enable_buffer() exactly once."""
        buf = _make_buffer()
        lane = _make_lane(buf)
        gcmd = _make_gcmd({"LANE": "lane1"})
        buf.enable_buffer = MagicMock()
        buf.cmd_ENABLE_BUFFER(gcmd)
        buf.enable_buffer.assert_called_once()

    def test_buffer_is_enabled_after_command(self):
        """Issuing ENABLE_BUFFER leaves enable set to True."""
        buf = _make_buffer()
        lane = _make_lane(buf)
        buf.set_multiplier = MagicMock()
        gcmd = _make_gcmd({"LANE": "lane1"})
        buf.cmd_ENABLE_BUFFER(gcmd)
        assert buf.enable is True
        assert buf.current_lane == lane

    def test_unassigned_lane_raises_gcmd_error(self):
        buf = _make_buffer()
        gcmd = _make_gcmd({"LANE": "not_a_real_lane"})
        with pytest.raises(Exception, match="not_a_real_lane not assigned"):
            buf.cmd_ENABLE_BUFFER(gcmd)


# ── cmd_DISABLE_BUFFER ────────────────────────────────────────────────────────

class TestCmdDisableBuffer:
    def test_delegates_to_disable_buffer(self):
        """cmd_DISABLE_BUFFER should call disable_buffer() exactly once."""
        buf = _make_buffer()
        lane = _make_lane(buf)
        buf.current_lane = lane
        buf.disable_buffer = MagicMock()
        buf.cmd_DISABLE_BUFFER(MagicMock())
        buf.disable_buffer.assert_called_once()

    def test_buffer_is_disabled_after_command(self):
        """Issuing DISABLE_BUFFER leaves enable set to False."""
        buf = _make_buffer()
        lane = _make_lane(buf)
        buf.current_lane = lane
        buf.enable = True
        buf.reset_multiplier = MagicMock()
        buf.cmd_DISABLE_BUFFER(MagicMock())
        assert buf.enable is False


# ── cmd_AFC_SET_ERROR_SENSITIVITY ─────────────────────────────────────────────

def _gcmd(sensitivity):
    """Return a mock gcmd whose get_float('SENSITIVITY', ...) returns the
    given sensitivity."""
    return _make_gcmd(floats={"SENSITIVITY": sensitivity})


class TestCmdSetErrorSensitivity:
    def test_updates_error_sensitivity(self):
        """The new sensitivity value is stored on the buffer."""
        buf = _make_buffer(error_sensitivity=0.0)
        buf.setup_fault_timer = MagicMock()
        buf.start_fault_detection = MagicMock()
        buf.cmd_AFC_SET_ERROR_SENSITIVITY(_gcmd(5.0))
        assert buf.error_sensitivity == 5.0

    def test_updates_fault_sensitivity(self):
        """fault_sensitivity is recalculated from the new error_sensitivity."""
        buf = _make_buffer(error_sensitivity=0.0)
        buf.setup_fault_timer = MagicMock()
        buf.start_fault_detection = MagicMock()
        buf.cmd_AFC_SET_ERROR_SENSITIVITY(_gcmd(5.0))
        assert buf.fault_sensitivity == buf.get_fault_sensitivity(5.0)

    # ── 0 → >0 transition ────────────────────────────────────────────────────

    def test_disabled_to_enabled_calls_setup_fault_timer(self):
        """Transitioning from 0 to >0 calls setup_fault_timer."""
        buf = _make_buffer(error_sensitivity=0.0)
        buf.setup_fault_timer = MagicMock()
        buf.start_fault_detection = MagicMock()
        buf.cmd_AFC_SET_ERROR_SENSITIVITY(_gcmd(5.0))
        buf.setup_fault_timer.assert_called_once()

    def test_disabled_to_enabled_but_fault_detection_not_enabled_skips_setup(self):
        """If fault_detection_enabled() somehow comes back False right after
        computing fault_sensitivity from a sensitivity>0 value (defensive
        case -- not reachable through the real get_fault_sensitivity formula,
        but the code guards for it), setup_fault_timer/start_fault_detection
        must not run."""
        buf = _make_buffer(error_sensitivity=0.0)
        buf.setup_fault_timer = MagicMock()
        buf.start_fault_detection = MagicMock()
        buf.fault_detection_enabled = MagicMock(return_value=False)
        buf.cmd_AFC_SET_ERROR_SENSITIVITY(_gcmd(5.0))
        buf.setup_fault_timer.assert_not_called()
        buf.start_fault_detection.assert_not_called()

    def test_disabled_to_enabled_calls_start_fault_detection(self):
        """Transitioning from 0 to >0 calls start_fault_detection."""
        buf = _make_buffer(error_sensitivity=0.0)
        buf.setup_fault_timer = MagicMock()
        buf.start_fault_detection = MagicMock()
        buf.cmd_AFC_SET_ERROR_SENSITIVITY(_gcmd(5.0))
        buf.start_fault_detection.assert_called_once()

    def test_disabled_to_enabled_uses_multiplier_low_when_trailing(self):
        """Transitioning 0 → >0 with trailing state passes multiplier_low."""
        buf = _make_buffer(error_sensitivity=0.0)
        buf.last_state = TRAILING_STATE_NAME
        buf.setup_fault_timer = MagicMock()
        buf.start_fault_detection = MagicMock()
        buf.cmd_AFC_SET_ERROR_SENSITIVITY(_gcmd(5.0))
        _, multiplier = buf.start_fault_detection.call_args[0]
        assert multiplier == buf.multiplier_low

    def test_disabled_to_enabled_uses_multiplier_high_when_advancing(self):
        """Transitioning 0 → >0 with advancing state passes multiplier_high."""
        buf = _make_buffer(error_sensitivity=0.0)
        buf.last_state = ADVANCING_STATE_NAME
        buf.setup_fault_timer = MagicMock()
        buf.start_fault_detection = MagicMock()
        buf.cmd_AFC_SET_ERROR_SENSITIVITY(_gcmd(5.0))
        _, multiplier = buf.start_fault_detection.call_args[0]
        assert multiplier == buf.multiplier_high

    def test_disabled_to_enabled_non_switched_type_uses_fixed_args(self):
        """Non-switched buffer types (e.g. FPS_PSF) skip the last_state
        branch entirely and always start_fault_detection(0, 1.0)."""
        buf = _make_buffer(error_sensitivity=0.0)
        buf.type = "FPS_PSF"
        buf.setup_fault_timer = MagicMock()
        buf.start_fault_detection = MagicMock()
        buf.cmd_AFC_SET_ERROR_SENSITIVITY(_gcmd(5.0))
        buf.start_fault_detection.assert_called_once_with(0, 1.0)

    # ── >0 → 0 transition ────────────────────────────────────────────────────

    def test_enabled_to_disabled_calls_stop_fault_timer(self):
        """Transitioning from >0 to 0 calls stop_fault_timer."""
        buf = _make_buffer(error_sensitivity=5.0)
        buf.stop_fault_timer = MagicMock()
        buf.cmd_AFC_SET_ERROR_SENSITIVITY(_gcmd(0.0))
        buf.stop_fault_timer.assert_called_once()

    def test_enabled_to_disabled_does_not_call_setup_fault_timer(self):
        """Transitioning from >0 to 0 does not call setup_fault_timer."""
        buf = _make_buffer(error_sensitivity=5.0)
        buf.stop_fault_timer = MagicMock()
        buf.setup_fault_timer = MagicMock()
        buf.cmd_AFC_SET_ERROR_SENSITIVITY(_gcmd(0.0))
        buf.setup_fault_timer.assert_not_called()

    # ── >0 → >0 transition ───────────────────────────────────────────────────

    def test_enabled_to_enabled_calls_update_filament_error_pos(self):
        """Transitioning from >0 to another >0 calls update_filament_error_pos."""
        buf = _make_buffer(error_sensitivity=3.0)
        buf.update_filament_error_pos = MagicMock()
        buf.cmd_AFC_SET_ERROR_SENSITIVITY(_gcmd(7.0))
        buf.update_filament_error_pos.assert_called_once()

    def test_enabled_to_enabled_does_not_call_stop_fault_timer(self):
        """Transitioning from >0 to another >0 does not call stop_fault_timer."""
        buf = _make_buffer(error_sensitivity=3.0)
        buf.update_filament_error_pos = MagicMock()
        buf.stop_fault_timer = MagicMock()
        buf.cmd_AFC_SET_ERROR_SENSITIVITY(_gcmd(7.0))
        buf.stop_fault_timer.assert_not_called()

    def test_enabled_to_enabled_does_not_call_setup_fault_timer(self):
        """Transitioning from >0 to another >0 does not call setup_fault_timer."""
        buf = _make_buffer(error_sensitivity=3.0)
        buf.update_filament_error_pos = MagicMock()
        buf.setup_fault_timer = MagicMock()
        buf.cmd_AFC_SET_ERROR_SENSITIVITY(_gcmd(7.0))
        buf.setup_fault_timer.assert_not_called()

    def test_stays_disabled_skips_all_transition_branches(self):
        """0 -> 0 (still disabled): none of the transition branches fire,
        just falls through to the final log line."""
        buf = _make_buffer(error_sensitivity=0.0)
        buf.setup_fault_timer = MagicMock()
        buf.start_fault_detection = MagicMock()
        buf.stop_fault_timer = MagicMock()
        buf.update_filament_error_pos = MagicMock()
        buf.cmd_AFC_SET_ERROR_SENSITIVITY(_gcmd(0.0))
        buf.setup_fault_timer.assert_not_called()
        buf.start_fault_detection.assert_not_called()
        buf.stop_fault_timer.assert_not_called()
        buf.update_filament_error_pos.assert_not_called()

    # ── logging ───────────────────────────────────────────────────────────────

    def test_logs_info_with_new_sensitivity(self):
        """Setting sensitivity logs an info message containing the new value."""
        buf = _make_buffer(error_sensitivity=0.0)
        buf.setup_fault_timer = MagicMock()
        buf.start_fault_detection = MagicMock()
        buf.logger = MagicMock()
        buf.cmd_AFC_SET_ERROR_SENSITIVITY(_gcmd(5.0))
        buf.logger.info.assert_called_once()
        msg = buf.logger.info.call_args[0][0]
        assert "5.0" in msg

class TestExtruderProperty:
    def test_extruder_property_is_none(self):
        buf = _make_buffer()
        buf.toolhead = None
        assert None == buf.extruder

    def test_extruder_property_is_not_none(self):
        toolhead = MagicMock()
        toolhead.get_extruder = MagicMock(return_value="Test")
        buf = _make_buffer()
        buf.toolhead = toolhead
        assert "Test" == buf.extruder
        toolhead.get_extruder.assert_called_once()

# ═════════════════════════════════════════════════════════════════════════
# AFCFPSBuffer
# ═════════════════════════════════════════════════════════════════════════



def _exec_switched_with_blocked_dependency(blocked_module_name):
    """Execute a throw-away copy of afc_lib/buffer/switched.py's module-level
    code with `blocked_module_name` forced to fail import, to exercise the
    file's top-level ``try: from X import Y / except: raise error(...)``
    guards.

    This never touches the real, already-imported ``afc_lib.buffer.switched``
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
    import afc_lib.buffer.switched as real_module
    fresh_name = "afc_lib.buffer.switched_import_guard_probe"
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
    """Covers the module-level try/except: raise error(...) guards around
    switched.py's imports of afc_lib.sensors.add_filament_switch and
    afc_lib.utils.get_led_color."""

    def test_sensors_import_failure_raises_configparser_error(self):
        with pytest.raises(configparser.Error) as exc_info:
            _exec_switched_with_blocked_dependency("afc_lib.sensors")
        message = str(exc_info.value)
        assert message.startswith(
            "Error when trying to import afc_lib.sensors.add_filament_switch")
        assert "Traceback (most recent call last):" in message

    def test_utils_import_failure_raises_configparser_error(self):
        with pytest.raises(configparser.Error) as exc_info:
            _exec_switched_with_blocked_dependency("afc_lib.utils")
        message = str(exc_info.value)
        assert message.startswith(
            "Error when trying to import afc_lib.utils.get_led_color")
        assert "Traceback (most recent call last):" in message

    def test_utils_import_failure_raises_configparser_error(self):
        with pytest.raises(configparser.Error) as exc_info:
            _exec_switched_with_blocked_dependency("afc_lib.utils")
        assert str(exc_info.value).startswith(
            "Error when trying to import afc_lib.utils.get_led_color")


class TestAFCBufferLedColorValidation:
    OPTIONS = {
        "led_buffer_advancing": "led_advancing",
        "led_buffer_trailing": "led_trailing",
        "led_buffer_neutral": "led_neutral",
        "led_buffer_disable": "led_buffer_disabled",
    }

    @pytest.mark.parametrize("option", list(OPTIONS))
    def test_invalid_color_raises_at_init(self, option):
        from configfile import error
        with pytest.raises(error) as exc:
            _build_real_buffer(values={option: "0.1.0,0,0"})
        assert str(exc.value) == (
            f"[AFC_buffer TN] option '{option}' has invalid LED color '0.1.0,0,0', "
            f"expected 3 or 4 comma separated numbers from 0 to 1 (R,G,B[,W])")

    @pytest.mark.parametrize("option", list(OPTIONS))
    def test_valid_color_stored_on_attribute(self, option):
        buf, _, _ = _build_real_buffer(values={option: "0.2,0.4,0.6,0.8"})
        assert getattr(buf, self.OPTIONS[option]) == "0.2,0.4,0.6,0.8"
