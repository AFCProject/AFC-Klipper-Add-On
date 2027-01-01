"""
Unit tests for lib/src/afc_lib/unit/unit.py

Covers:
  - afcUnit.__str__: returns name
  - afcUnit._check_and_errorout: None vs non-None object
  - afcUnit.get_status: correct keys and content
  - afcUnit.check_runout: returns False
  - afcUnit.return_to_home: returns None
  - afcUnit.unselect_lane: returns None
  - afcUnit.lane_loaded/unloaded/loading/tool_loaded/tool_unloaded: call afc_led
  - afcUnit.set_logo_color: calls afc_led when color present, skips when None/empty
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, call

import pytest

from afc_lib.unit import afcUnit


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_unit(name="Turtle_1"):
    """Build an afcUnit bypassing the complex __init__."""
    unit = afcUnit.__new__(afcUnit)

    from tests.conftest import MockAFC, MockPrinter, MockLogger
    from extras.AFC_error import afcError
    afc = MockAFC()
    printer = MockPrinter(afc=afc)
    afc.logger = MockLogger()
    afc.error = afcError.__new__(afcError)
    afc.error.logger = afc.logger
    unit.printer = printer
    unit.afc = afc
    unit.logger = afc.logger
    unit.name = name
    unit.full_name = ["AFC_BoxTurtle", name]
    unit.lanes = {}
    unit.hub_obj = None
    unit.extruder_obj = None
    unit.buffer_obj = None
    unit.hub = None
    unit.extruder = None
    unit.buffer_name = None
    unit.td1_defined = False
    unit.type = "Box_Turtle"
    unit.gcode = afc.gcode
    unit.led_logo_index = None
    unit.enable_buffer_tool_check = True

    return unit


def _make_lane(name="lane1", hub="hub1", extruder="ext1", buffer_name="buf1"):
    from extras.AFC_lane import AFCLane
    lane = AFCLane.__new__(AFCLane)
    lane.unit_obj = MagicMock()
    lane.name = name
    lane.hub = hub
    lane.afc_extruder_name = extruder
    lane.buffer_name = buffer_name
    lane.led_ready = "0,1,0,0"
    lane.led_not_ready = "0,0,0,0.25"
    lane.led_loading = "0,0,1,0"
    lane.led_unloading = "0,0,1,0.5"
    lane.led_tool_loaded = "0,0,1,1"
    lane.led_tool_unloaded = "1,0,1,0"
    lane.led_tool_loaded_idle = "0,0.5,0,0"
    lane.led_fault = "1,0,0,0"
    lane.led_index = "1"
    lane.led_spool_illum = "1,1,1,0"
    lane.led_use_filament_color = False
    lane._load_state = True
    lane.unit_obj.lane_load_state_follows_staging.return_value = False
    lane.short_moves_speed = 50
    lane.short_moves_accel = 50
    lane.led_spool_index = None
    lane.current_led_state = ""
    return lane


def _make_configured_unit(values: dict[str, object]) -> afcUnit:
    """Build an afcUnit through its real __init__ so config parsing is
    exercised. `values` maps config option -> raw value, mimicking what a
    user wrote in the `[AFC_BoxTurtle ...]` section."""
    from tests.conftest import MockConfig, MockPrinter
    printer = MockPrinter()
    config = MockConfig(name="AFC_BoxTurtle Turtle_1", printer=printer, values=values)
    return afcUnit(config)


# ── __str__ ───────────────────────────────────────────────────────────────────

class TestStr:
    def test_str_returns_name(self):
        unit = _make_unit("Turtle_1")
        assert str(unit) == "Turtle_1"

    def test_str_reflects_different_name(self):
        unit = _make_unit("NightOwl_2")
        assert str(unit) == "NightOwl_2"


# ── _check_and_errorout ────────────────────────────────────────────────────────

class TestCheckAndErrorOut:
    def test_returns_true_when_obj_is_none(self):
        unit = _make_unit()
        error, msg = unit._check_and_errorout(None, "AFC_hub testname", "hub")
        assert error is True

    def test_error_msg_not_empty_when_obj_none(self):
        unit = _make_unit()
        _, msg = unit._check_and_errorout(None, "AFC_hub testname", "hub")
        assert len(msg) > 0

    def test_error_msg_contains_config_name(self):
        unit = _make_unit()
        _, msg = unit._check_and_errorout(None, "AFC_hub testname", "hub")
        assert "AFC_hub testname" in msg

    def test_returns_false_when_obj_present(self):
        unit = _make_unit()
        obj = MagicMock()
        error, msg = unit._check_and_errorout(obj, "AFC_hub", "hub")
        assert error is False

    def test_msg_empty_when_obj_present(self):
        unit = _make_unit()
        obj = MagicMock()
        _, msg = unit._check_and_errorout(obj, "AFC_hub", "hub")
        assert msg == ""


# ── get_status ────────────────────────────────────────────────────────────────

class TestGetStatus:
    def test_has_lanes_key(self):
        unit = _make_unit()
        status = unit.get_status()
        assert "lanes" in status

    def test_has_extruders_key(self):
        unit = _make_unit()
        status = unit.get_status()
        assert "extruders" in status

    def test_has_hubs_key(self):
        unit = _make_unit()
        status = unit.get_status()
        assert "hubs" in status

    def test_has_buffers_key(self):
        unit = _make_unit()
        status = unit.get_status()
        assert "buffers" in status

    def test_lanes_list_contains_lane_name(self):
        unit = _make_unit()
        lane = _make_lane("lane1")
        unit.lanes = {"lane1": lane}
        status = unit.get_status()
        assert "lane1" in status["lanes"]

    def test_extruder_name_collected_from_lanes(self):
        unit = _make_unit()
        lane = _make_lane("lane1", extruder="my_extruder")
        unit.lanes = {"lane1": lane}
        status = unit.get_status()
        assert "my_extruder" in status["extruders"]

    def test_hub_name_collected_from_lanes(self):
        unit = _make_unit()
        lane = _make_lane("lane1", hub="my_hub")
        unit.lanes = {"lane1": lane}
        status = unit.get_status()
        assert "my_hub" in status["hubs"]

    def test_hub_name_collected_from_lanes_direct_hub(self):
        unit = _make_unit()
        lane = _make_lane("lane1", hub="direct")
        unit.lanes = {"lane1": lane}
        status = unit.get_status()
        assert "direct" not in status["hubs"]

    def test_hub_name_collected_from_lanes_direct_load_hub(self):
        unit = _make_unit()
        lane = _make_lane("lane1", hub="direct_load")
        unit.lanes = {"lane1": lane}
        status = unit.get_status()
        assert "direct_load" not in status["hubs"]

    def test_buffer_name_collected_from_lanes(self):
        unit = _make_unit()
        lane = _make_lane("lane1", buffer_name="my_buffer")
        unit.lanes = {"lane1": lane}
        status = unit.get_status()
        assert "my_buffer" in status["buffers"]

    def test_duplicate_extruder_not_repeated(self):
        """Two lanes sharing the same extruder should appear only once."""
        unit = _make_unit()
        lane1 = _make_lane("lane1", extruder="shared_ext")
        lane2 = _make_lane("lane2", extruder="shared_ext")
        unit.lanes = {"lane1": lane1, "lane2": lane2}
        status = unit.get_status()
        assert status["extruders"].count("shared_ext") == 1

    def test_empty_lanes_returns_empty_lists(self):
        unit = _make_unit()
        unit.lanes = {}
        status = unit.get_status()
        assert status["lanes"] == []
        assert status["extruders"] == []
        assert status["hubs"] == []
        assert status["buffers"] == []


# ── check_runout ──────────────────────────────────────────────────────────────

class TestPersistActiveTool:
    def test_a_plain_unit_does_not_persist_the_active_tool(self):
        assert afcUnit.persist_active_tool is False


class TestMountedToolName:
    def test_a_plain_unit_has_no_mounted_tool(self):
        assert _make_unit().mounted_tool_name() is None


class TestRestoreMountedTool:
    def test_a_plain_unit_ignores_the_saved_tool(self):
        unit = _make_unit()
        assert unit.restore_mounted_tool("extruder1") is None
        assert unit.logger.messages == []


class TestCheckRunout:
    def test_returns_false(self):
        unit = _make_unit()
        assert unit.check_runout("lane") is False


# ── select_lane ───────────────────────────────────────────────────────────────

class TestSelectLane:
    """The base placeholder always reports success without moving anything;
    sel_dir/disable_selector exist only so overrides share the same
    parameters, and have no effect here."""

    def test_returns_true_and_zero_default_args(self):
        unit = _make_unit()
        assert unit.select_lane("lane", gcmd=MagicMock()) == (True, 0.0)

    def test_sel_dir_true_has_no_effect(self):
        unit = _make_unit()
        assert unit.select_lane("lane", sel_dir=True, gcmd=MagicMock()) == (True, 0.0)

    def test_disable_selector_true_has_no_effect(self):
        unit = _make_unit()
        assert unit.select_lane("lane", disable_selector=True, gcmd=MagicMock()) == (True, 0.0)


# ── _selector_cal_dis_adjust ─────────────────────────────────────────────────

class TestSelectorCalDisAdjust:
    def test_moves_selector_when_configured(self):
        unit = _make_unit()
        unit.selector_stepper_obj = MagicMock()
        lane = _make_lane("lane1")
        lane.selector_cal_dis = 2.5
        unit._selector_cal_dis_adjust(lane, gcmd="callback")
        unit.selector_stepper_obj.move.assert_called_once_with(2.5, 50, 50, False, gcmd="callback")

    def test_skipped_when_no_selector_stepper_obj(self):
        """Proven independently of selector_cal_dis's own value: a valid,
        non-zero selector_cal_dis alone isn't enough without a selector
        stepper object."""
        unit = _make_unit()
        unit.selector_stepper_obj = None
        lane = _make_lane("lane1")
        lane.selector_cal_dis = 2.5
        unit._selector_cal_dis_adjust(lane, gcmd="callback")
        # No selector_stepper_obj to assert on; move never gets a chance to
        # be called since the object itself is None here.

    def test_skipped_when_selector_cal_dis_is_none(self):
        unit = _make_unit()
        unit.selector_stepper_obj = MagicMock()
        lane = _make_lane("lane1")
        lane.selector_cal_dis = None
        unit._selector_cal_dis_adjust(lane, gcmd="callback")
        unit.selector_stepper_obj.move.assert_not_called()

    def test_skipped_when_selector_cal_dis_is_zero(self):
        unit = _make_unit()
        unit.selector_stepper_obj = MagicMock()
        lane = _make_lane("lane1")
        lane.selector_cal_dis = 0.0
        unit._selector_cal_dis_adjust(lane, gcmd="callback")
        unit.selector_stepper_obj.move.assert_not_called()


# ── return_to_home ────────────────────────────────────────────────────────────

class TestReturnToHome:
    def test_returns_none(self):
        unit = _make_unit()
        result = unit.return_to_home(gcmd="callback")
        assert result is None


class TestUnselectLane:
    def test_returns_none_and_has_no_side_effects(self):
        """Base placeholder for units with no selector to disengage; units whose lanes
        share one (e.g. ViViD) override this instead of relying on this no-op."""
        unit = _make_configured_unit({})
        result = unit.unselect_lane(gcmd="callback")
        assert result is None
        assert unit.logger.messages == []

    def test_accepts_a_custom_move_distance(self):
        unit = _make_configured_unit({})
        result = unit.unselect_lane(move_distance=25, gcmd="callback")
        assert result is None
        assert unit.logger.messages == []


# ── on_filament_insert / on_filament_remove ──────────────────────────────────

class TestOnFilamentInsert:
    def test_sends_afc_lane_inserted_event_with_lane(self):
        unit = _make_unit()
        unit.printer.send_event = MagicMock()
        lane = MagicMock()

        unit.on_filament_insert(lane, gcmd="callback")

        unit.printer.send_event.assert_called_once_with("afc:lane_inserted", lane)


class TestOnFilamentRemove:
    def test_returns_none_and_has_no_side_effects(self):
        unit = _make_unit()
        unit.printer.send_event = MagicMock()
        lane = MagicMock()

        result = unit.on_filament_remove(lane, gcmd="callback")

        assert result is None
        unit.printer.send_event.assert_not_called()


class TestFinishUnload:
    def test_returns_none_and_has_no_side_effects(self):
        unit = _make_unit()
        lane = MagicMock()

        result = unit.finish_unload(lane)

        assert result is None
        assert lane.method_calls == []


# ── LED helpers ───────────────────────────────────────────────────────────────

class TestLaneStatusLeds:
    def test_lane_not_ready_calls_afc_led_with_not_ready_color(self):
        unit = _make_unit()
        lane = _make_lane()
        unit.lane_not_ready(lane, gcmd="callback")
        unit.afc.function.afc_led.assert_called_once_with(lane.led_not_ready, lane.led_index)

    def test_lane_not_ready_turns_off_spool_led_when_spool_index_set(self):
        """Covers the `lane.led_spool_index is not None` True branch."""
        unit = _make_unit()
        lane = _make_lane()
        lane.led_spool_index = "2"
        unit.lane_not_ready(lane, gcmd="callback")
        unit.afc.function.afc_led.assert_any_call(unit.afc.led_off, "2")

    def test_lane_not_ready_skips_spool_led_when_spool_index_none(self):
        """Covers the `lane.led_spool_index is not None` False branch."""
        unit = _make_unit()
        lane = _make_lane()
        lane.led_spool_index = None
        unit.lane_not_ready(lane, gcmd="callback")
        for c in unit.afc.function.afc_led.call_args_list:
            assert c[0][0] != unit.afc.led_off

    def test_lane_loaded_calls_afc_led_with_ready_color(self):
        unit = _make_unit()
        lane = _make_lane()
        unit.lane_loaded(lane, gcmd="callback")
        unit.afc.function.afc_led.assert_called_once_with(lane.led_ready, lane.led_index)

    def test_lane_loaded_illuminates_spool_led_when_spool_index_set(self):
        """Covers the `lane.led_spool_index is not None` True branch."""
        unit = _make_unit()
        lane = _make_lane()
        lane.led_spool_index = "2"
        unit.lane_loaded(lane, gcmd="callback")
        unit.afc.function.afc_led.assert_any_call(lane.led_spool_illum, "2")

    def test_lane_unloading_calls_afc_led_with_unloading_color(self):
        unit = _make_unit()
        lane = _make_lane()
        unit.lane_unloading(lane, gcmd="callback")
        unit.afc.function.afc_led.assert_called_once_with(lane.led_unloading, lane.led_index)

    def test_lane_unloaded_calls_afc_led_with_not_ready_color(self):
        unit = _make_unit()
        lane = _make_lane()
        unit.lane_unloaded(lane, gcmd="callback")
        unit.afc.function.afc_led.assert_called_once_with(lane.led_not_ready, lane.led_index)

    def test_lane_unloaded_does_not_touch_spool_led(self):
        """lane_unloaded no longer manages the spool illumination LED --
        that responsibility moved to lane_not_ready."""
        unit = _make_unit()
        lane = _make_lane()
        lane.led_spool_index = "2"
        unit.lane_unloaded(lane, gcmd="callback")
        for c in unit.afc.function.afc_led.call_args_list:
            assert c[0][0] != unit.afc.led_off

    def test_lane_loading_calls_afc_led_with_loading_color(self):
        unit = _make_unit()
        lane = _make_lane()
        unit.lane_loading(lane, gcmd="callback")
        unit.afc.function.afc_led.assert_called_once_with(lane.led_loading, lane.led_index)

    def test_lane_tool_loaded_gears_does_not_set_a_static_color(self):
        """Unlike its siblings, lane_tool_loaded_gears passes no static_color
        to _trigger_led_state -- it only overlays the effect."""
        unit = _make_unit()
        lane = _make_lane()
        lane.extruder_obj = MagicMock()
        unit.lane_tool_loaded_gears(lane, gcmd="callback")
        unit.afc.function.afc_led.assert_not_called()
        lane.extruder_obj.set_status_led.assert_not_called()

    def test_lane_tool_loaded_calls_afc_led_with_tool_loaded_color(self):
        unit = _make_unit()
        lane = _make_lane()
        lane.extruder_obj = MagicMock()
        unit.lane_tool_loaded(lane, gcmd="callback")
        unit.afc.function.afc_led.assert_called_once_with(lane.led_tool_loaded, lane.led_index)
        lane.extruder_obj.set_status_led.assert_called_once_with(lane.led_tool_loaded)

    def test_lane_tool_unloaded_calls_afc_led_with_ready_color(self):
        unit = _make_unit()
        lane = _make_lane()
        lane.extruder_obj = MagicMock()
        unit.lane_tool_unloaded(lane, gcmd="callback")
        unit.afc.function.afc_led.assert_called_once_with(lane.led_ready, lane.led_index)
        lane.extruder_obj.set_status_led.assert_called_once_with(lane.led_tool_unloaded)

    def test_lane_tool_loaded_idle_calls_afc_led_with_idle_color(self):
        unit = _make_unit()
        lane = _make_lane()
        lane.extruder_obj = MagicMock()
        unit.lane_tool_loaded_idle(lane, gcmd="callback")
        unit.afc.function.afc_led.assert_called_once_with(lane.led_tool_loaded_idle, lane.led_index)
        lane.extruder_obj.set_status_led.assert_called_once_with(lane.led_tool_loaded_idle)

    def test_lane_fault_calls_afc_led_with_fault_color(self):
        unit = _make_unit()
        lane = _make_lane()
        unit.lane_fault(lane, gcmd="callback")
        unit.afc.function.afc_led.assert_called_once_with(lane.led_fault, lane.led_index)


# ── stop_feed_assist ─────────────────────────────────────────────────

class TestStopFeedAssist:
    def test_base_implementation_is_a_noop(self):
        """No hardware feed assist to stop by default; units that have one
        override this."""
        from tests.test_AFC_lane import _make_real_afc_lane
        unit = _make_configured_unit({})
        lane = _make_real_afc_lane()
        assert unit.stop_feed_assist(lane) is None
        unit.afc.function.afc_led.assert_not_called()


# ── _check_led_state ─────────────────────────────────────────────────────────

class TestCheckLedState:
    def test_new_state_returns_true(self):
        unit = _make_unit()
        lane = _make_lane()
        lane.current_led_state = "loaded"
        assert unit._check_led_state(lane, "not_ready") is True

    def test_new_state_updates_current_led_state(self):
        unit = _make_unit()
        lane = _make_lane()
        lane.current_led_state = "loaded"
        unit._check_led_state(lane, "not_ready")
        assert lane.current_led_state == "not_ready"

    def test_matching_state_returns_false(self):
        unit = _make_unit()
        lane = _make_lane()
        lane.current_led_state = "loaded"
        assert unit._check_led_state(lane, "loaded") is False

    def test_matching_state_leaves_current_led_state_unchanged(self):
        unit = _make_unit()
        lane = _make_lane()
        lane.current_led_state = "loaded"
        unit._check_led_state(lane, "loaded")
        assert lane.current_led_state == "loaded"

    def test_empty_initial_state_is_not_a_match(self):
        """The AFCLane default ("") must not collide with a real state name,
        so the very first lane_* call for a lane isn't accidentally deduped."""
        unit = _make_unit()
        lane = _make_lane()
        lane.current_led_state = ""
        assert unit._check_led_state(lane, "not_ready") is True


# ── lane_* LED-state dedup guards ──────────────────────────────────────────────

class TestLedStateDedup:
    """Each lane_* method must skip re-triggering the LED when called again
    with the lane already in that state, and must proceed when the state
    actually changes -- verified via _trigger_led_state's call count, which
    would differ between the two branches, rather than just "no error"."""

    def test_lane_not_ready_skips_when_already_not_ready(self):
        unit = _make_unit()
        lane = _make_lane()
        unit._trigger_led_state = MagicMock()
        unit.lane_not_ready(lane, gcmd="callback")
        unit.lane_not_ready(lane, gcmd="callback")
        assert unit._trigger_led_state.call_count == 1

    def test_lane_not_ready_runs_again_after_state_changes(self):
        unit = _make_unit()
        lane = _make_lane()
        unit._trigger_led_state = MagicMock()
        unit.lane_loaded(lane, gcmd="callback")
        unit.lane_not_ready(lane, gcmd="callback")
        assert unit._trigger_led_state.call_count == 2

    def test_lane_loaded_skips_when_already_loaded(self):
        unit = _make_unit()
        lane = _make_lane()
        unit._trigger_led_state = MagicMock()
        unit.lane_loaded(lane, gcmd="callback")
        unit.lane_loaded(lane, gcmd="callback")
        assert unit._trigger_led_state.call_count == 1

    def test_lane_loaded_force_true_reapplies_even_when_already_loaded(self):
        """force=True bypasses the dedup skip, used when only the filament
        color changed while the lane stayed in the "loaded" state."""
        unit = _make_unit()
        lane = _make_lane()
        unit._trigger_led_state = MagicMock()
        unit.lane_loaded(lane, gcmd="callback")
        unit.lane_loaded(lane, force=True, gcmd="callback")
        assert unit._trigger_led_state.call_count == 2

    def test_lane_loaded_force_false_default_still_skips_when_already_loaded(self):
        """Covers force's default value (False) taking the normal dedup path."""
        unit = _make_unit()
        lane = _make_lane()
        unit._trigger_led_state = MagicMock()
        unit.lane_loaded(lane, gcmd="callback")
        unit.lane_loaded(lane, force=False, gcmd="callback")
        assert unit._trigger_led_state.call_count == 1

    def test_lane_unloading_skips_when_already_unloading(self):
        unit = _make_unit()
        lane = _make_lane()
        unit._trigger_led_state = MagicMock()
        unit.lane_unloading(lane, gcmd="callback")
        unit.lane_unloading(lane, gcmd="callback")
        assert unit._trigger_led_state.call_count == 1

    def test_lane_unloaded_skips_when_already_unloaded(self):
        unit = _make_unit()
        lane = _make_lane()
        unit._trigger_led_state = MagicMock()
        unit.lane_unloaded(lane, gcmd="callback")
        unit.lane_unloaded(lane, gcmd="callback")
        assert unit._trigger_led_state.call_count == 1

    def test_lane_loading_skips_when_already_loading(self):
        unit = _make_unit()
        lane = _make_lane()
        unit._trigger_led_state = MagicMock()
        unit.lane_loading(lane, gcmd="callback")
        unit.lane_loading(lane, gcmd="callback")
        assert unit._trigger_led_state.call_count == 1

    def test_lane_tool_loaded_gears_skips_when_already_tool_loaded_gears(self):
        unit = _make_unit()
        lane = _make_lane()
        lane.extruder_obj = MagicMock()
        unit._trigger_led_state = MagicMock()
        unit.lane_tool_loaded_gears(lane, gcmd="callback")
        unit.lane_tool_loaded_gears(lane, gcmd="callback")
        assert unit._trigger_led_state.call_count == 1

    def test_lane_tool_loaded_skips_when_already_tool_loaded(self):
        unit = _make_unit()
        lane = _make_lane()
        lane.extruder_obj = MagicMock()
        unit._trigger_led_state = MagicMock()
        unit.lane_tool_loaded(lane, gcmd="callback")
        unit.lane_tool_loaded(lane, gcmd="callback")
        assert unit._trigger_led_state.call_count == 1

    def test_lane_tool_unloaded_skips_when_already_tool_unloaded(self):
        unit = _make_unit()
        lane = _make_lane()
        lane.extruder_obj = MagicMock()
        unit._trigger_led_state = MagicMock()
        unit.lane_tool_unloaded(lane, gcmd="callback")
        unit.lane_tool_unloaded(lane, gcmd="callback")
        assert unit._trigger_led_state.call_count == 1

    def test_lane_tool_loaded_idle_skips_when_already_tool_loaded_idle(self):
        unit = _make_unit()
        lane = _make_lane()
        lane.extruder_obj = MagicMock()
        unit._trigger_led_state = MagicMock()
        unit.lane_tool_loaded_idle(lane, gcmd="callback")
        unit.lane_tool_loaded_idle(lane, gcmd="callback")
        assert unit._trigger_led_state.call_count == 1

    def test_lane_fault_skips_when_already_fault(self):
        unit = _make_unit()
        lane = _make_lane()
        unit._trigger_led_state = MagicMock()
        unit.lane_fault(lane, gcmd="callback")
        unit.lane_fault(lane, gcmd="callback")
        assert unit._trigger_led_state.call_count == 1

    def test_different_lanes_are_deduped_independently(self):
        """current_led_state lives on the lane, not the unit, so one lane's
        state must not suppress another lane's first LED update."""
        unit = _make_unit()
        lane1 = _make_lane("lane1")
        lane2 = _make_lane("lane2")
        unit._trigger_led_state = MagicMock()
        unit.lane_loaded(lane1, gcmd="callback")
        unit.lane_loaded(lane2, gcmd="callback")
        assert unit._trigger_led_state.call_count == 2


# ── _stop_led_effects ────────────────────────────────────────────────────────

class TestStopLedEffects:
    def test_no_active_effects_does_not_call_gcode(self):
        unit = _make_unit()
        unit.afc.active_led_effects = []
        unit._stop_led_effects(gcmd="callback")
        unit.gcode.run_script_from_command.assert_not_called()

    def test_stops_each_active_effect(self):
        unit = _make_unit()
        unit.afc.active_led_effects = ["lane1_loaded", "lane2_fault"]
        unit._stop_led_effects(gcmd="callback")
        unit.gcode.run_script_from_command.assert_has_calls([
            call("SET_LED_EFFECT EFFECT=lane1_loaded STOP=1"),
            call("SET_LED_EFFECT EFFECT=lane2_fault STOP=1"),
        ])
        assert unit.gcode.run_script_from_command.call_count == 2

    def test_clears_active_led_effects_after_stopping(self):
        unit = _make_unit()
        unit.afc.active_led_effects = ["lane1_loaded", "lane2_fault"]
        unit._stop_led_effects(gcmd="callback")
        assert unit.afc.active_led_effects == []

    def test_exception_from_gcode_is_swallowed(self):
        unit = _make_unit()
        unit.afc.active_led_effects = ["lane1_loaded"]
        unit.gcode.run_script_from_command.side_effect = Exception("boom")
        unit._stop_led_effects(gcmd="callback")  # must not raise

    def test_exception_on_one_effect_does_not_skip_remaining_effects(self):
        """The try/except is now per-iteration, not around the whole loop:
        a failure stopping one effect must not prevent the rest from being
        attempted too."""
        unit = _make_unit()
        unit.afc.active_led_effects = ["lane1_loaded", "lane2_fault"]
        unit.gcode.run_script_from_command.side_effect = [Exception("boom"), None]
        unit._stop_led_effects(gcmd="callback")
        unit.gcode.run_script_from_command.assert_has_calls([
            call("SET_LED_EFFECT EFFECT=lane1_loaded STOP=1"),
            call("SET_LED_EFFECT EFFECT=lane2_fault STOP=1"),
        ])
        assert unit.gcode.run_script_from_command.call_count == 2

    def test_clears_active_led_effects_even_when_stopping_raised(self):
        unit = _make_unit()
        unit.afc.active_led_effects = ["lane1_loaded"]
        unit.gcode.run_script_from_command.side_effect = Exception("boom")
        unit._stop_led_effects(gcmd="callback")
        assert unit.afc.active_led_effects == []

    # ── targets ────────────────────────────────────────────────────────────────

    def test_targets_only_stops_matching_effects(self):
        unit = _make_unit()
        unit.afc.active_led_effects = ["lane1_loaded", "lane2_fault"]
        unit._stop_led_effects(["lane1"], gcmd="callback")
        unit.gcode.run_script_from_command.assert_called_once_with(
            "SET_LED_EFFECT EFFECT=lane1_loaded STOP=1")

    def test_targets_leaves_non_matching_effects_in_active_list(self):
        unit = _make_unit()
        unit.afc.active_led_effects = ["lane1_loaded", "lane2_fault"]
        unit._stop_led_effects(["lane1"], gcmd="callback")
        assert unit.afc.active_led_effects == ["lane2_fault"]

    def test_targets_matches_multiple_names(self):
        unit = _make_unit()
        unit.afc.active_led_effects = ["lane1_loaded", "lane2_fault", "extruder1_tool_loaded"]
        unit._stop_led_effects(["lane1", "extruder1"], gcmd="callback")
        assert unit.afc.active_led_effects == ["lane2_fault"]

    def test_targets_no_match_stops_nothing(self):
        unit = _make_unit()
        unit.afc.active_led_effects = ["lane2_fault"]
        unit._stop_led_effects(["lane1"], gcmd="callback")
        unit.gcode.run_script_from_command.assert_not_called()
        assert unit.afc.active_led_effects == ["lane2_fault"]

    def test_targets_empty_list_stops_nothing(self):
        """An empty target list is distinct from targets=None -- neither
        matches any effect, so everything is preserved rather than cleared."""
        unit = _make_unit()
        unit.afc.active_led_effects = ["lane1_loaded"]
        unit._stop_led_effects([], gcmd="callback")
        unit.gcode.run_script_from_command.assert_not_called()
        assert unit.afc.active_led_effects == ["lane1_loaded"]

    def test_targets_does_not_prefix_match_across_similar_names(self):
        """Target "lane1" must not match "lane10_loaded" -- the match requires
        the full "<target>_" prefix, not just a substring."""
        unit = _make_unit()
        unit.afc.active_led_effects = ["lane10_loaded"]
        unit._stop_led_effects(["lane1"], gcmd="callback")
        unit.gcode.run_script_from_command.assert_not_called()
        assert unit.afc.active_led_effects == ["lane10_loaded"]


# ── _trigger_led_state ───────────────────────────────────────────────────────

class TestTriggerLedState:
    def test_stops_only_lane_effects_when_only_lane_given(self):
        unit = _make_unit()
        lane = _make_lane()
        unit._stop_led_effects = MagicMock()
        unit._trigger_led_state(lane, static_color=lane.led_ready, gcmd="callback")
        unit._stop_led_effects.assert_called_once_with([lane.name], gcmd="callback")

    def test_stops_only_extruder_effects_when_only_extruder_given(self):
        unit = _make_unit()
        extruder = MagicMock()
        extruder.name = "extruder1"
        unit._stop_led_effects = MagicMock()
        unit._trigger_led_state(extruder=extruder, static_color="0,1,0,0", gcmd="callback")
        unit._stop_led_effects.assert_called_once_with(["extruder1"], gcmd="callback")

    def test_stops_both_lane_and_extruder_effects_when_both_given(self):
        unit = _make_unit()
        lane = _make_lane()
        extruder = MagicMock()
        extruder.name = "extruder1"
        unit._stop_led_effects = MagicMock()
        unit._trigger_led_state(lane, extruder=extruder, static_color=lane.led_ready,
                                gcmd="callback")
        unit._stop_led_effects.assert_called_once_with([lane.name, "extruder1"], gcmd="callback")

    def test_applies_static_color(self):
        unit = _make_unit()
        lane = _make_lane()
        unit._trigger_led_state(lane, static_color=lane.led_ready, gcmd="callback")
        unit.afc.function.afc_led.assert_called_once_with(lane.led_ready, lane.led_index)

    def test_none_static_color_skips_afc_led(self):
        """Covers the `static_color is not None` guard's False branch."""
        unit = _make_unit()
        lane = _make_lane()
        unit._trigger_led_state(lane, static_color=None, gcmd="callback")
        unit.afc.function.afc_led.assert_not_called()

    def test_no_effect_suffix_does_not_call_call_led_effect(self):
        """Covers the `if effect_suffix:` guard's False branch (default None)."""
        unit = _make_unit()
        lane = _make_lane()
        unit._call_led_effect = MagicMock()
        unit._trigger_led_state(lane, static_color=lane.led_ready, gcmd="callback")
        unit._call_led_effect.assert_not_called()

    def test_empty_string_effect_suffix_does_not_call_call_led_effect(self):
        """Covers `if effect_suffix:` treating "" as falsy, distinct from None."""
        unit = _make_unit()
        lane = _make_lane()
        unit._call_led_effect = MagicMock()
        unit._trigger_led_state(lane, static_color=lane.led_ready, effect_suffix="",
                                gcmd="callback")
        unit._call_led_effect.assert_not_called()

    def test_effect_suffix_calls_call_led_effect_with_lane_name(self):
        unit = _make_unit()
        lane = _make_lane()
        unit._call_led_effect = MagicMock()
        unit._trigger_led_state(lane, static_color=lane.led_ready, effect_suffix="loaded",
                                gcmd="callback")
        unit._call_led_effect.assert_called_once_with(lane.name, "loaded", gcmd="callback")

    # ── lane is None / extruder is None combinations ──────────────────────────

    def test_lane_none_and_extruder_none_returns_early(self):
        """Covers the new `lane is None and extruder is None` guard."""
        unit = _make_unit()
        unit._trigger_led_state(static_color="0,1,0,0", effect_suffix="loaded", gcmd="callback")
        unit.afc.function.afc_led.assert_not_called()
        unit.gcode.run_script_from_command.assert_not_called()

    def test_lane_none_and_extruder_none_does_not_stop_effects(self):
        """The early return now happens before _stop_led_effects() runs, so
        neither lane nor extruder being given must skip it entirely --
        there's nothing to scope the stop to."""
        unit = _make_unit()
        unit._stop_led_effects = MagicMock()
        unit._trigger_led_state(gcmd="callback")
        unit._stop_led_effects.assert_not_called()

    def test_extruder_only_sets_extruder_led_not_lane_led(self):
        unit = _make_unit()
        extruder = MagicMock()
        unit._trigger_led_state(extruder=extruder, static_color="0,1,0,0", gcmd="callback")
        unit.afc.function.afc_led.assert_not_called()
        extruder.set_status_led.assert_called_once_with("0,1,0,0")

    def test_lane_and_extruder_both_get_static_color_when_no_override(self):
        unit = _make_unit()
        lane = _make_lane()
        extruder = MagicMock()
        unit._trigger_led_state(lane, extruder=extruder, static_color=lane.led_ready,
                                gcmd="callback")
        unit.afc.function.afc_led.assert_called_once_with(lane.led_ready, lane.led_index)
        extruder.set_status_led.assert_called_once_with(lane.led_ready)

    def test_extruder_static_color_overrides_static_color_for_extruder_only(self):
        unit = _make_unit()
        lane = _make_lane()
        extruder = MagicMock()
        unit._trigger_led_state(lane, extruder=extruder, static_color=lane.led_ready,
                                extruder_static_color=lane.led_tool_unloaded, gcmd="callback")
        unit.afc.function.afc_led.assert_called_once_with(lane.led_ready, lane.led_index)
        extruder.set_status_led.assert_called_once_with(lane.led_tool_unloaded)

    def test_extruder_static_color_ignored_when_extruder_not_given(self):
        """extruder_static_color must not affect the lane's own LED."""
        unit = _make_unit()
        lane = _make_lane()
        unit._trigger_led_state(lane, static_color=lane.led_ready,
                                extruder_static_color=lane.led_tool_unloaded, gcmd="callback")
        unit.afc.function.afc_led.assert_called_once_with(lane.led_ready, lane.led_index)

    # ── extruder LED effect delegation ─────────────────────────────────────────

    def test_effect_suffix_calls_call_led_effect_with_extruder_name(self):
        unit = _make_unit()
        extruder = MagicMock(name="extruder")
        extruder.name = "extruder1"
        unit._call_led_effect = MagicMock()
        unit._trigger_led_state(extruder=extruder, static_color="0,1,0,0",
                                effect_suffix="tool_loaded", gcmd="callback")
        unit._call_led_effect.assert_called_once_with("extruder1", "tool_loaded", gcmd="callback")

    def test_lane_none_only_calls_call_led_effect_for_extruder(self):
        unit = _make_unit()
        extruder = MagicMock(name="extruder")
        extruder.name = "extruder1"
        unit._call_led_effect = MagicMock()
        unit._trigger_led_state(extruder=extruder, static_color="0,1,0,0",
                                effect_suffix="tool_loaded", gcmd="callback")
        unit._call_led_effect.assert_called_once_with("extruder1", "tool_loaded", gcmd="callback")

    def test_extruder_none_only_calls_call_led_effect_for_lane(self):
        unit = _make_unit()
        lane = _make_lane()
        unit._call_led_effect = MagicMock()
        unit._trigger_led_state(lane, static_color=lane.led_ready, effect_suffix="loaded",
                                gcmd="callback")
        unit._call_led_effect.assert_called_once_with(lane.name, "loaded", gcmd="callback")

    def test_lane_and_extruder_both_call_call_led_effect_independently(self):
        unit = _make_unit()
        lane = _make_lane()
        extruder = MagicMock(name="extruder")
        extruder.name = "extruder1"
        unit._call_led_effect = MagicMock()
        unit._trigger_led_state(lane, extruder=extruder, static_color=lane.led_tool_loaded,
                                effect_suffix="tool_loaded", gcmd="callback")
        assert unit._call_led_effect.call_args_list == [
            call(lane.name, "tool_loaded", gcmd="callback"),
            call("extruder1", "tool_loaded", gcmd="callback"),
        ]


# ── _call_led_effect ─────────────────────────────────────────────────────────

class TestCallLedEffect:
    def test_effect_present_calls_set_led_effect_with_constructed_name(self):
        unit = _make_unit()
        unit.printer.objects["led_effect lane1_loaded"] = MagicMock()
        unit._call_led_effect("lane1", "loaded", gcmd="callback")
        unit.gcode.run_script_from_command.assert_called_once_with(
            "SET_LED_EFFECT EFFECT=lane1_loaded")

    def test_effect_present_appends_constructed_name_to_active_led_effects(self):
        unit = _make_unit()
        unit.printer.objects["led_effect lane1_loaded"] = MagicMock()
        unit._call_led_effect("lane1", "loaded", gcmd="callback")
        assert unit.afc.active_led_effects == ["lane1_loaded"]

    def test_effect_present_appends_to_existing_active_led_effects_without_clearing(self):
        unit = _make_unit()
        unit.printer.objects["led_effect lane1_loaded"] = MagicMock()
        unit.afc.active_led_effects = ["lane2_fault"]
        unit._call_led_effect("lane1", "loaded", gcmd="callback")
        assert unit.afc.active_led_effects == ["lane2_fault", "lane1_loaded"]

    def test_effect_not_present_skips_set_led_effect(self):
        unit = _make_unit()
        # printer.objects has no "led_effect lane1_loaded" entry
        unit._call_led_effect("lane1", "loaded", gcmd="callback")
        unit.gcode.run_script_from_command.assert_not_called()

    def test_effect_not_present_does_not_append_to_active_led_effects(self):
        unit = _make_unit()
        # printer.objects has no "led_effect lane1_loaded" entry
        unit._call_led_effect("lane1", "loaded", gcmd="callback")
        assert unit.afc.active_led_effects == []

    def test_exception_does_not_raise(self):
        unit = _make_unit()
        unit.printer.objects["led_effect lane1_loaded"] = MagicMock()
        unit.gcode.run_script_from_command.side_effect = Exception("boom")
        unit._call_led_effect("lane1", "loaded", gcmd="callback")  # must not raise

    def test_exception_prevents_append_to_active_led_effects(self):
        unit = _make_unit()
        unit.printer.objects["led_effect lane1_loaded"] = MagicMock()
        unit.gcode.run_script_from_command.side_effect = Exception("boom")
        unit._call_led_effect("lane1", "loaded", gcmd="callback")
        assert unit.afc.active_led_effects == []


# ── lane_* -> _trigger_led_state suffix wiring ────────────────────────────────

class TestLedEffectSuffixMapping:
    """Each lane_* status method must delegate to _trigger_led_state with its
    own distinct effect suffix, so a `led_effect <lane>_<suffix>` macro can
    target that specific state independently of the others."""

    def test_lane_not_ready_uses_not_ready_suffix(self):
        unit = _make_unit()
        lane = _make_lane()
        unit._trigger_led_state = MagicMock()
        unit.lane_not_ready(lane, gcmd="callback")
        unit._trigger_led_state.assert_called_once_with(
            lane, static_color=lane.led_not_ready, effect_suffix="not_ready", gcmd="callback")

    def test_lane_loaded_uses_loaded_suffix(self):
        unit = _make_unit()
        lane = _make_lane()
        unit._trigger_led_state = MagicMock()
        unit.lane_loaded(lane, gcmd="callback")
        unit._trigger_led_state.assert_called_once_with(
            lane, static_color=lane.led_ready, effect_suffix="loaded", gcmd="callback")

    def test_lane_unloading_uses_unloading_suffix(self):
        unit = _make_unit()
        lane = _make_lane()
        unit._trigger_led_state = MagicMock()
        unit.lane_unloading(lane, gcmd="callback")
        unit._trigger_led_state.assert_called_once_with(
            lane, static_color=lane.led_unloading, effect_suffix="unloading", gcmd="callback")

    def test_lane_unloaded_uses_unloaded_suffix_not_not_ready(self):
        """lane_unloaded used to just call lane_not_ready() (suffix
        "not_ready"); it now applies its own "unloaded" suffix so the two
        states can trigger independent LED effect macros."""
        unit = _make_unit()
        lane = _make_lane()
        unit._trigger_led_state = MagicMock()
        unit.lane_unloaded(lane, gcmd="callback")
        unit._trigger_led_state.assert_called_once_with(
            lane, static_color=lane.led_not_ready, effect_suffix="unloaded", gcmd="callback")

    def test_lane_loading_uses_loading_suffix(self):
        unit = _make_unit()
        lane = _make_lane()
        unit._trigger_led_state = MagicMock()
        unit.lane_loading(lane, gcmd="callback")
        unit._trigger_led_state.assert_called_once_with(
            lane, static_color=lane.led_loading, effect_suffix="loading", gcmd="callback")

    def test_lane_tool_loaded_gears_uses_tool_loaded_gears_suffix(self):
        unit = _make_unit()
        lane = _make_lane()
        lane.extruder_obj = MagicMock()
        unit._trigger_led_state = MagicMock()
        unit.lane_tool_loaded_gears(lane, gcmd="callback")
        unit._trigger_led_state.assert_called_once_with(
            lane, lane.extruder_obj, effect_suffix="tool_loaded_gears", gcmd="callback")

    def test_lane_tool_loaded_uses_tool_loaded_suffix(self):
        unit = _make_unit()
        lane = _make_lane()
        lane.extruder_obj = MagicMock()
        unit._trigger_led_state = MagicMock()
        unit.lane_tool_loaded(lane, gcmd="callback")
        unit._trigger_led_state.assert_called_once_with(
            lane, lane.extruder_obj, static_color=lane.led_tool_loaded,
            effect_suffix="tool_loaded", gcmd="callback")

    def test_lane_tool_unloaded_uses_tool_unloaded_suffix(self):
        unit = _make_unit()
        lane = _make_lane()
        lane.extruder_obj = MagicMock()
        unit._trigger_led_state = MagicMock()
        unit.lane_tool_unloaded(lane, gcmd="callback")
        unit._trigger_led_state.assert_called_once_with(
            lane, lane.extruder_obj, static_color=lane.led_ready,
            extruder_static_color=lane.led_tool_unloaded, effect_suffix="tool_unloaded",
            gcmd="callback")

    def test_lane_tool_loaded_idle_uses_tool_loaded_idle_suffix(self):
        unit = _make_unit()
        lane = _make_lane()
        lane.extruder_obj = MagicMock()
        unit._trigger_led_state = MagicMock()
        unit.lane_tool_loaded_idle(lane, gcmd="callback")
        unit._trigger_led_state.assert_called_once_with(
            lane, static_color=lane.led_tool_loaded_idle, extruder=lane.extruder_obj,
            effect_suffix="tool_loaded_idle", gcmd="callback")

    def test_lane_fault_uses_fault_suffix(self):
        unit = _make_unit()
        lane = _make_lane()
        unit._trigger_led_state = MagicMock()
        unit.lane_fault(lane, gcmd="callback")
        unit._trigger_led_state.assert_called_once_with(
            lane, static_color=lane.led_fault, effect_suffix="fault", gcmd="callback")


# ── lane_illuminate_spool ────────────────────────────────────────────────────

class TestLaneIlluminateSpool:
    def test_illuminates_spool_led_when_spool_index_set(self):
        unit = _make_unit()
        lane = _make_lane()
        lane.led_spool_index = "2"
        unit.lane_illuminate_spool(lane)
        unit.afc.function.afc_led.assert_called_once_with(lane.led_spool_illum, "2")

    def test_no_call_when_spool_index_is_none(self):
        """Covers the `lane.led_spool_index is not None` False branch."""
        unit = _make_unit()
        lane = _make_lane()
        lane.led_spool_index = None
        unit.lane_illuminate_spool(lane)
        unit.afc.function.afc_led.assert_not_called()


# ── led_use_filament_color ─────────────────────────────────────────────────────

class TestLedUseFilamentColor:
    def test_filament_color_used_when_enabled_and_color_set(self):
        """When led_use_filament_color=True and lane has a color, LED uses the filament color."""
        unit = _make_unit()
        lane = _make_lane()
        lane.led_use_filament_color = True
        lane.color = "#FF0000"
        unit.afc.function.HexToLedString.return_value = "1,0,0,0"
        unit.lane_loaded(lane, gcmd="callback")
        unit.afc.function.HexToLedString.assert_called_once_with("FF0000")
        unit.afc.function.afc_led.assert_called_once_with("1,0,0,0", lane.led_index)

    def test_fallback_to_state_color_when_enabled_but_no_color(self):
        """When led_use_filament_color=True but lane has no color, falls back to state color."""
        unit = _make_unit()
        lane = _make_lane()
        lane.led_use_filament_color = True
        lane.color = ""
        unit.lane_loaded(lane, gcmd="callback")
        unit.afc.function.afc_led.assert_called_once_with(lane.led_ready, lane.led_index)

    def test_state_color_used_when_disabled(self):
        """When led_use_filament_color=False, LED uses the configured state color."""
        unit = _make_unit()
        lane = _make_lane()
        lane.led_use_filament_color = False
        lane.color = "#FF0000"
        unit.lane_loaded(lane, gcmd="callback")
        unit.afc.function.afc_led.assert_called_once_with(lane.led_ready, lane.led_index)

    def test_filament_color_with_hash_prefix(self):
        """Color with # prefix is handled correctly."""
        unit = _make_unit()
        lane = _make_lane()
        lane.led_use_filament_color = True
        lane.color = "#00FF00"
        unit.afc.function.HexToLedString.return_value = "0,1,0,0"
        unit.lane_loaded(lane, gcmd="callback")
        unit.afc.function.HexToLedString.assert_called_once_with("00FF00")

    def test_filament_color_invalid_hex_falls_back(self):
        """Invalid hex color falls back to state color."""
        unit = _make_unit()
        lane = _make_lane()
        lane.led_use_filament_color = True
        lane.color = "not-a-color"
        unit.lane_loaded(lane, gcmd="callback")
        unit.afc.function.afc_led.assert_called_once_with(lane.led_ready, lane.led_index)


# ── set_logo_color ────────────────────────────────────────────────────────────

class TestSetLogoColor:
    def test_calls_afc_led_when_color_present(self):
        unit = _make_unit()
        unit.led_logo_index = "0"
        unit.afc.function.HexToLedString = MagicMock(return_value="0,0,0,0")
        unit.set_logo_color("FF0000")
        unit.afc.function.afc_led.assert_called()

    def test_no_call_when_color_is_none(self):
        unit = _make_unit()
        unit.set_logo_color(None)
        unit.afc.function.afc_led.assert_not_called()

    def test_no_call_when_color_omitted(self):
        """Covers color's new default value (None) when called with no argument."""
        unit = _make_unit()
        unit.set_logo_color()
        unit.afc.function.afc_led.assert_not_called()

    def test_no_call_when_color_is_empty_string(self):
        unit = _make_unit()
        unit.set_logo_color("")
        unit.afc.function.afc_led.assert_not_called()


# ── _buffer_toolhead_load_check ────────────────────────────────────────────────────────────
class TestBufferToolheadLoadCheck:
    def test_homing_not_enabled_not_loaded(self):
        unit = _make_unit()
        lane = _make_lane()
        unit.afc.homing_enabled = False
        lane.tool_loaded = False
        result = unit._buffer_toolhead_load_check(lane, gcmd="callback")
        assert result is False
    
    def test_homing_not_enabled_loaded(self):
        unit = _make_unit()
        lane = _make_lane()
        unit.afc.homing_enabled = False
        lane.tool_loaded = True
        result = unit._buffer_toolhead_load_check(lane, gcmd="callback")
        assert result is True

    def test_homing_enabled_disable_buffer_tool_check_loaded(self):
        unit = _make_unit()
        lane = _make_lane()
        unit.afc.homing_enabled = True
        lane.tool_loaded = True
        unit.enable_buffer_tool_check = False
        result = unit._buffer_toolhead_load_check(lane, gcmd="callback")
        assert result is True

    def test_homing_enabled_loaded_fail_extend(self):
        unit = _make_unit()
        lane = _make_lane()
        lane.buffer_obj = MagicMock()
        unit.afc.homing_enabled = True
        lane.tool_loaded = True
        lane.buffer_obj.advance_state = False
        lane.move_to = MagicMock()
        lane.move_to.return_value = (False, 200, False)
        result = unit._buffer_toolhead_load_check(lane, gcmd="callback")
        assert result is False
        error_msgs = [m for lvl, m in unit.logger.messages if lvl == "error"]
        assert any(f"Buffer toolhead loaded check failed for {lane.name}. Please verify" in m for m in error_msgs)
    
    def test_homing_enabled_loaded_extended(self):
        from extras.AFC_lane import MoveDirection
        SIDE_EFFECT_DIST = 200
        unit = _make_unit()
        lane = _make_lane()
        lane.buffer_obj = MagicMock()
        unit.afc.homing_enabled = True
        lane.tool_loaded = True
        lane.buffer_obj.advance_state = False
        lane.move_to = MagicMock()
        lane.move = MagicMock()
        lane.move_to.side_effect = [(True, SIDE_EFFECT_DIST, False)]
        result = unit._buffer_toolhead_load_check(lane, gcmd="callback")
        call_args = lane.move.call_args[0]
        assert result is True
        assert call_args[0] == (SIDE_EFFECT_DIST * MoveDirection.NEG)


class TestLaneOrdering:
    def test_lane_in_correct_order(self):
        # Tests to verify that lanes are in correct natural number order
        unit = _make_unit()
        lane = _make_lane()

        unit.lanes = {"lane2": lane, "lane1": lane, "custom_name4":lane, "lane3": lane, "lane10": lane}
        unit.handle_ready()

        assert list(unit.lanes.keys()) == ["lane1", "lane2", "lane3", "custom_name4", "lane10"]


# ── get_td1_data / _apply_td1_data ───────────────────────────────────────────

def _make_td1_lane():
    lane = _make_lane()
    lane.td1_device_id = "SN1"
    lane.td1_data = None
    return lane


def _make_td1_device(scan_time="2024-01-01T12:00:00Z", td="PLA", color="#FF0000"):
    return {"scan_time": scan_time, "td": td, "color": color}


class TestGetTd1Data:
    def test_fetches_then_delegates_to_apply(self):
        unit = _make_unit()
        lane = _make_td1_lane()
        unit.afc.moonraker = MagicMock()
        unit.afc.moonraker.get_td1_data.return_value = {"SN1": _make_td1_device()}
        unit._apply_td1_data = MagicMock(return_value=True)
        compare_time = datetime.now()

        result = unit.get_td1_data(lane, compare_time, ignore_time=True, gcmd="callback")

        unit.afc.moonraker.get_td1_data.assert_called_once_with()
        unit._apply_td1_data.assert_called_once_with(
            lane, compare_time, {"SN1": _make_td1_device()}, True, gcmd="callback")
        assert result is True


class TestApplyTd1Data:
    def test_none_data_returns_false(self):
        """Covers td1_data being None (a failed fetch) without crashing."""
        unit = _make_unit()
        lane = _make_td1_lane()
        result = unit._apply_td1_data(lane, datetime.now(), None, gcmd="callback")
        assert result is False
        assert unit.logger.messages == []

    def test_empty_data_returns_false(self):
        unit = _make_unit()
        lane = _make_td1_lane()
        result = unit._apply_td1_data(lane, datetime.now(), {}, gcmd="callback")
        assert result is False
        assert unit.logger.messages == []

    def test_device_id_not_in_data_logs_error_and_returns_false(self):
        unit = _make_unit()
        lane = _make_td1_lane()
        compare_time = datetime.now()
        td1_data = {"OTHER": _make_td1_device()}

        result = unit._apply_td1_data(lane, compare_time, td1_data, gcmd="callback")

        assert result is False
        assert unit.logger.messages == [
            ("debug", f"Data: {td1_data}, Compare_time: {compare_time}"),
            ("error", "TD-1 Device ID (SN1) supplied, but ID not found."),
        ]

    def test_none_scan_time_returns_false(self):
        unit = _make_unit()
        lane = _make_td1_lane()
        compare_time = datetime.now()
        td1_data = {"SN1": _make_td1_device(scan_time=None)}

        result = unit._apply_td1_data(lane, compare_time, td1_data, gcmd="callback")

        assert result is False
        assert unit.logger.messages == [
            ("debug", f"Data: {td1_data}, Compare_time: {compare_time}"),
        ]

    def test_unparseable_scan_time_logs_error_and_returns_false(self):
        unit = _make_unit()
        lane = _make_td1_lane()
        compare_time = datetime.now()
        td1_data = {"SN1": _make_td1_device(scan_time="not-a-timestamp")}

        result = unit._apply_td1_data(lane, compare_time, td1_data, gcmd="callback")

        assert result is False
        assert unit.logger.messages == [
            ("debug", f"Data: {td1_data}, Compare_time: {compare_time}"),
            ("error", "Error trying to format TD-1 scan time, check AFC.log for more information"),
        ]

    # scan_time (from the device payload) is always parsed as a UTC instant;
    # compare_time is built the same way here (rather than a naive local
    # datetime) so these comparisons don't depend on the test machine's
    # local timezone.

    def test_scan_time_after_compare_time_is_valid_and_applies(self):
        unit = _make_unit()
        lane = _make_td1_lane()
        compare_time = datetime(2024, 1, 1, 11, 0, 0, tzinfo=timezone.utc)
        device = _make_td1_device(scan_time="2024-01-01T12:00:00Z")
        td1_data = {"SN1": device}

        result = unit._apply_td1_data(lane, compare_time, td1_data, gcmd="callback")

        assert result is True
        assert lane.td1_data == device
        unit.afc.save_vars.assert_called_once_with()
        assert unit.logger.messages == [
            ("debug", f"Data: {td1_data}, Compare_time: {compare_time}"),
            ("info", f"{lane.name} TD-1 data captured"),
        ]

    def test_scan_time_shortly_before_compare_time_is_still_valid(self):
        """Covers the `(compare_time - scan_time) < t_delta` grace-period branch."""
        unit = _make_unit()
        lane = _make_td1_lane()
        compare_time = datetime(2024, 1, 1, 12, 0, 5, tzinfo=timezone.utc)
        device = _make_td1_device(scan_time="2024-01-01T12:00:00Z")
        td1_data = {"SN1": device}

        result = unit._apply_td1_data(lane, compare_time, td1_data, gcmd="callback")

        assert result is True
        assert unit.logger.messages == [
            ("debug", f"Data: {td1_data}, Compare_time: {compare_time}"),
            ("info", f"{lane.name} TD-1 data captured"),
        ]

    def test_scan_time_already_ending_in_offset_is_parsed(self):
        """Covers the `scan_time.endswith("+00:00Z")` True branch, distinct
        from the plain "Z"-suffixed format used by the other tests here."""
        unit = _make_unit()
        lane = _make_td1_lane()
        compare_time = datetime(2024, 1, 1, 11, 0, 0, tzinfo=timezone.utc)
        device = _make_td1_device(scan_time="2024-01-01T12:00:00+00:00Z")
        td1_data = {"SN1": device}

        result = unit._apply_td1_data(lane, compare_time, td1_data, gcmd="callback")

        assert result is True
        assert unit.logger.messages == [
            ("debug", f"Data: {td1_data}, Compare_time: {compare_time}"),
            ("info", f"{lane.name} TD-1 data captured"),
        ]

    def test_stale_scan_time_without_ignore_time_is_not_valid(self):
        unit = _make_unit()
        lane = _make_td1_lane()
        compare_time = datetime(2024, 1, 1, 13, 0, 0, tzinfo=timezone.utc)
        device = _make_td1_device(scan_time="2024-01-01T12:00:00Z")
        td1_data = {"SN1": device}

        result = unit._apply_td1_data(lane, compare_time, td1_data, ignore_time=False, gcmd="callback")

        assert result is False
        assert lane.td1_data is None
        assert unit.logger.messages == [
            ("debug", f"Data: {td1_data}, Compare_time: {compare_time}"),
        ]

    def test_stale_scan_time_with_ignore_time_still_applies(self):
        unit = _make_unit()
        lane = _make_td1_lane()
        compare_time = datetime(2024, 1, 1, 13, 0, 0, tzinfo=timezone.utc)
        device = _make_td1_device(scan_time="2024-01-01T12:00:00Z")
        td1_data = {"SN1": device}

        result = unit._apply_td1_data(lane, compare_time, td1_data, ignore_time=True, gcmd="callback")

        assert result is True
        assert lane.td1_data == device
        assert unit.logger.messages == [
            ("debug", f"Data: {td1_data}, Compare_time: {compare_time}"),
            ("info", f"{lane.name} TD-1 data captured"),
        ]

    def test_missing_td_skips_apply_even_when_valid(self):
        unit = _make_unit()
        lane = _make_td1_lane()
        compare_time = datetime.now()
        td1_data = {"SN1": _make_td1_device(td=None)}

        result = unit._apply_td1_data(lane, compare_time, td1_data, ignore_time=True, gcmd="callback")

        assert result is False
        assert lane.td1_data is None
        assert unit.logger.messages == [
            ("debug", f"Data: {td1_data}, Compare_time: {compare_time}"),
        ]

    def test_missing_color_skips_apply_even_when_valid(self):
        unit = _make_unit()
        lane = _make_td1_lane()
        compare_time = datetime.now()
        td1_data = {"SN1": _make_td1_device(color=None)}

        result = unit._apply_td1_data(lane, compare_time, td1_data, ignore_time=True, gcmd="callback")

        assert result is False
        assert lane.td1_data is None
        assert unit.logger.messages == [
            ("debug", f"Data: {td1_data}, Compare_time: {compare_time}"),
        ]


# ── remember_spool config parsing (issue #806) ───────────────────────────────

class TestRememberSpoolConfig:
    """Unit-level `remember_spool` must be read as a boolean. It used to be
    read with `config.get`, which returns the raw string "False" when the
    option is present; lanes then inherit it via `bool(unit.remember_spool)`
    and `bool("False")` is True -- silently inverting an explicit opt-out."""

    def test_explicit_false_is_boolean_false(self):
        unit = _make_configured_unit({"remember_spool": "False"})
        assert unit.remember_spool is False

    def test_explicit_false_does_not_inherit_as_true(self):
        """The lane inheritance step: `bool(unit_obj.remember_spool)`."""
        unit = _make_configured_unit({"remember_spool": "False"})
        assert bool(unit.remember_spool) is False

    def test_explicit_true_is_boolean_true(self):
        unit = _make_configured_unit({"remember_spool": "True"})
        assert unit.remember_spool is True

    def test_absent_option_defaults_to_false(self):
        unit = _make_configured_unit({})
        assert unit.remember_spool is False


def _make_unit_with_global_tail(values, finish_tail=False, tail_size=0.0, purge_tail=True):
    """Build an afcUnit through its real __init__ with these `[AFC]` runout tail values."""
    from tests.conftest import MockAFC, MockConfig, MockPrinter
    afc = MockAFC()
    afc.finish_tail_on_runout = finish_tail
    afc.tail_size = tail_size
    afc.purge_tail = purge_tail
    config = MockConfig(name="AFC_BoxTurtle Turtle_1", printer=MockPrinter(afc=afc), values=values)
    return afcUnit(config)


class TestFinishTailConfig:
    def test_finish_tail_on_runout_defaults_to_false(self):
        unit = _make_configured_unit({})
        assert unit.finish_tail_on_runout is False

    def test_finish_tail_on_runout_inherits_the_global_value(self):
        unit = _make_unit_with_global_tail({}, finish_tail=True)
        assert unit.finish_tail_on_runout is True

    def test_finish_tail_on_runout_unit_value_overrides_a_true_global(self):
        unit = _make_unit_with_global_tail({"finish_tail_on_runout": "False"}, finish_tail=True)
        assert unit.finish_tail_on_runout is False

    def test_finish_tail_on_runout_unit_value_overrides_a_false_global(self):
        unit = _make_unit_with_global_tail({"finish_tail_on_runout": "True"}, finish_tail=False)
        assert unit.finish_tail_on_runout is True

    def test_tail_size_defaults_to_zero(self):
        unit = _make_configured_unit({})
        assert unit.tail_size == 0.0

    def test_tail_size_inherits_the_global_value(self):
        unit = _make_unit_with_global_tail({}, tail_size=250.0)
        assert unit.tail_size == 250.0

    def test_tail_size_unit_value_overrides_the_global_value(self):
        unit = _make_unit_with_global_tail({"tail_size": "412.5"}, tail_size=250.0)
        assert unit.tail_size == 412.5

    def test_purge_tail_defaults_to_true(self):
        unit = _make_configured_unit({})
        assert unit.purge_tail is True

    def test_purge_tail_inherits_the_global_value(self):
        unit = _make_unit_with_global_tail({}, purge_tail=False)
        assert unit.purge_tail is False

    def test_purge_tail_unit_value_overrides_a_true_global(self):
        unit = _make_unit_with_global_tail({"purge_tail": "False"}, purge_tail=True)
        assert unit.purge_tail is False

    def test_purge_tail_unit_value_overrides_a_false_global(self):
        unit = _make_unit_with_global_tail({"purge_tail": "True"}, purge_tail=False)
        assert unit.purge_tail is True


class TestAFCUnitLedColorValidation:
    OPTIONS = {
        "led_fault": "led_fault",
        "led_ready": "led_ready",
        "led_not_ready": "led_not_ready",
        "led_loading": "led_loading",
        "led_unloading": "led_unloading",
        "led_tool_loaded": "led_tool_loaded",
        "led_tool_loaded_idle": "led_tool_loaded_idle",
        "led_tool_unloaded": "led_tool_unloaded",
        "led_spool_illuminate": "led_spool_illum",
        "led_logo_color": "led_logo_color",
        "led_logo_loading": "led_logo_loading",
    }

    @pytest.mark.parametrize("option", list(OPTIONS))
    def test_invalid_color_raises_at_init(self, option):
        from configfile import error
        with pytest.raises(error) as exc:
            _make_configured_unit({option: "0.1.0,0,0"})
        assert str(exc.value) == (
            f"[AFC_BoxTurtle Turtle_1] option '{option}' has invalid LED color "
            f"'0.1.0,0,0', expected 3 or 4 comma separated numbers from 0 to 1 "
            f"(R,G,B[,W])")

    @pytest.mark.parametrize("option", list(OPTIONS))
    def test_valid_color_stored_on_attribute(self, option):
        unit = _make_configured_unit({option: "0.2,0.4,0.6,0.8"})
        assert getattr(unit, self.OPTIONS[option]) == "0.2,0.4,0.6,0.8"


# ── lane calibration readiness ───────────────────────────────────────────────

def _cal_lane(name: str, load: bool, tool_loaded: bool = False, calibrated: bool = False):
    """A lane on a real (pinned) hub whose load sensor reads `load`."""
    lane = _make_lane(name=name)
    lane.hub_obj = MagicMock(is_virtual_pin=MagicMock(return_value=False))
    lane.hub_obj.use_dist_hub = False
    lane.hub = "hub1"
    lane._load_state = load
    lane.loaded_to_hub = not load
    lane.tool_loaded = tool_loaded
    lane.calibrated_lane = calibrated
    return lane


class TestLaneLoadStateFollowsStaging:
    def test_base_unit_reads_the_load_sensor(self):
        unit = _make_unit()

        assert unit.lane_load_state_follows_staging(_cal_lane("lane1", load=True)) is False


class TestLaneReadyForLaneCalibration:
    def test_follows_the_load_sensor(self):
        unit = _make_unit()

        assert unit.lane_ready_for_lane_calibration(_cal_lane("lane1", load=True)) is True
        assert unit.lane_ready_for_lane_calibration(_cal_lane("lane2", load=False)) is False


class TestLaneCalibrationCommand:
    def test_default_lane_routes_to_lane_calibration(self):
        unit = _make_unit()
        lane = _cal_lane("lane1", load=True)

        assert unit.lane_calibration_command(lane) == "CALIBRATE_AFC LANE=lane1"

    def test_direct_hub_lane_alone_routes_to_bowden(self):
        unit = _make_unit()
        lane = _cal_lane("lane1", load=True)
        lane.hub = "direct"

        assert unit.lane_calibration_command(lane) == "CALIBRATE_AFC BOWDEN=lane1"

    def test_use_dist_hub_alone_routes_to_bowden(self):
        unit = _make_unit()
        lane = _cal_lane("lane1", load=True)
        lane.hub_obj.use_dist_hub = True

        assert unit.lane_calibration_command(lane) == "CALIBRATE_AFC BOWDEN=lane1"

    def test_missing_hub_obj_does_not_raise_and_routes_to_lane_calibration(self):
        unit = _make_unit()
        lane = _cal_lane("lane1", load=True)
        lane.hub_obj = None

        assert unit.lane_calibration_command(lane) == "CALIBRATE_AFC LANE=lane1"


class TestLaneCalibrationAllCommand:
    def test_formats_unit_name(self):
        unit = _make_unit()

        assert unit.lane_calibration_all_command() == "CALIBRATE_AFC LANE=all UNIT=Turtle_1"


class TestGetCalibratedLanes:
    def test_disabled_returns_none(self):
        unit = _make_unit()
        unit._eject_to_calibrate = False
        unit.lanes = {"lane1": _cal_lane("lane1", load=True, calibrated=True)}

        assert unit.get_calibrated_lanes() is None

    def test_lists_ready_calibrated_untooled_lanes(self):
        unit = _make_unit()
        unit._eject_to_calibrate = True
        unit.lanes = {
            "lane1": _cal_lane("lane1", load=True, calibrated=True),
            "lane2": _cal_lane("lane2", load=False, calibrated=True),
            "lane3": _cal_lane("lane3", load=True, calibrated=False),
            "lane4": _cal_lane("lane4", load=True, calibrated=True, tool_loaded=True),
        }

        assert unit.get_calibrated_lanes() == ["lane1"]

    def test_unit_hook_decides_readiness(self):
        unit = _make_unit()
        unit._eject_to_calibrate = True
        unit.lanes = {"lane1": _cal_lane("lane1", load=False, calibrated=True)}
        unit.lane_ready_for_lane_calibration = MagicMock(return_value=True)

        assert unit.get_calibrated_lanes() == ["lane1"]
        unit.lane_ready_for_lane_calibration.assert_called_once_with(unit.lanes["lane1"])


class TestCmdUnitLaneCalibration:
    @staticmethod
    def _run(unit, monkeypatch):
        """
        Run UNIT_LANE_CALIBRATION and return the prompt's create_custom_p call.
        """
        prompt = MagicMock()
        monkeypatch.setattr("afc_lib.unit.unit.AFCprompt", MagicMock(return_value=prompt))
        unit._eject_to_calibrate = False
        unit.cmd_UNIT_LANE_CALIBRATION(MagicMock())
        prompt.create_custom_p.assert_called_once()
        return prompt.create_custom_p.call_args

    def test_lists_only_ready_untooled_lanes(self, monkeypatch):
        unit = _make_unit()
        unit.lanes = {
            "lane1": _cal_lane("lane1", load=True),
            "lane2": _cal_lane("lane2", load=False),
            "lane3": _cal_lane("lane3", load=True, tool_loaded=True),
        }
        for lane in unit.lanes.values():
            lane.is_direct_hub = MagicMock(return_value=False)

        args = self._run(unit, monkeypatch).args

        title, text, all_lanes, cancel, groups, back = args
        assert title == "Turtle_1 Lane Calibration"
        assert text == ("Select a loaded lane from Turtle_1 to calibrate length from extruder "
                        "to hub. Config option: dist_hub")
        assert all_lanes is None
        assert groups == [[("lane1", "CALIBRATE_AFC LANE=lane1", "primary")]]
        assert back == [("Back", "UNIT_CALIBRATION UNIT=Turtle_1", "info")]

    def test_two_ready_lanes_show_all_lanes_button_using_the_unit_hook(self, monkeypatch):
        unit = _make_unit()
        unit.lanes = {
            "lane1": _cal_lane("lane1", load=True),
            "lane2": _cal_lane("lane2", load=True),
        }
        for lane in unit.lanes.values():
            lane.is_direct_hub = MagicMock(return_value=False)
        unit.lane_calibration_all_command = MagicMock(return_value="SENTINEL_ALL_COMMAND")

        args = self._run(unit, monkeypatch).args

        title, text, all_lanes, cancel, groups, back = args
        assert all_lanes == [("All lanes", "SENTINEL_ALL_COMMAND", "default")]
        unit.lane_calibration_all_command.assert_called_once_with()

    def test_no_ready_lane_says_so(self, monkeypatch):
        unit = _make_unit()
        unit.lanes = {"lane1": _cal_lane("lane1", load=False)}

        title, text, all_lanes, cancel, groups, back = self._run(unit, monkeypatch).args

        assert text == "No lanes are loaded, please load before calibration"
        assert groups == []

    def test_unit_hook_lists_a_lane_without_load_state(self, monkeypatch):
        unit = _make_unit()
        unit.lanes = {"lane1": _cal_lane("lane1", load=False)}
        unit.lanes["lane1"].is_direct_hub = MagicMock(return_value=False)
        unit.lane_ready_for_lane_calibration = MagicMock(return_value=True)

        title, text, all_lanes, cancel, groups, back = self._run(unit, monkeypatch).args

        assert groups == [[("lane1", "CALIBRATE_AFC LANE=lane1", "primary")]]


class TestRefuseDuringCalibration:
    def test_a_unit_without_docks_never_refuses(self):
        unit = _make_unit()
        assert unit.refuse_during_calibration(MagicMock()) is False
        assert unit.logger.messages == []
