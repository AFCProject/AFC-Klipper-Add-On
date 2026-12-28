# Unit tests for afc_lib/unit/ktc/ktc.py, restored from the tests of the toolchanger from before
# native toolchanging.

from __future__ import annotations

import sys
import importlib.util
import configparser
from unittest.mock import MagicMock
import pytest

from afc_lib.unit.ktc import AfcKtc
from extras.AFC import State
from extras.AFC_lane import AFCMoveWarning
from tests.test_AFC_extruder import _make_extruder_obj


def _build_gcmd(params=None, commandline=""):
    """Build a gcmd mock backed by MockGCodeCommand, matching real Klipper's
    sentinel-based .get() semantics (raises when a param has no value and no
    default is supplied by the caller under test)."""
    from tests.conftest import MockGCodeCommand
    return MockGCodeCommand(params=params or {}, commandline=commandline)


def _make_toolchanger(values=None):
    """Build a real AfcKtc via its actual __init__ (mocking config/
    printer/reactor dependencies), rather than bypassing construction with
    __new__. self.afc ends up a real MockAFC (not a bare MagicMock), so
    self.afc.tools/.function/.gcode/.spool/.gcode_move/.last_gcode_position
    all come pre-wired the same way they would in production.
    """
    config = _make_config_for_init(values=values)
    return AfcKtc(config)

def _make_extruder_for_toolchanger(toolchanger, afc_name="e0", extruder_name="extruder"):
    extruder = _make_extruder_obj(afc_name)
    extruder.th_extruder_name = extruder_name
    extruder.tc_lane = MagicMock()
    toolchanger.afc.tools[extruder.th_extruder_name] = extruder
    return extruder


# system_Test

def _make_lane_for_system_test(name="lane1", tcmd="T0"):
    lane = MagicMock()
    lane.name = name
    lane.map = [tcmd]
    lane.current_map = tcmd
    lane.map_to_string = MagicMock(return_value=tcmd)
    lane.prep_state = False
    lane.load_state = False
    lane.extruder_obj.lane_loaded = None
    lane.extruder_obj.prep_on_shuttle_check.return_value = ""
    return lane


class TestSystemTest:
    def test_returns_true(self):
        tool = _make_toolchanger()
        lane = _make_lane_for_system_test()
        result = tool.system_Test(lane, delay=0, assignTcmd=False, enable_movement=True,
                                  gcmd=_build_gcmd())
        assert result is True

    def test_assign_tcmd_true_calls_tcmd_assign(self):
        tool = _make_toolchanger()
        lane = _make_lane_for_system_test()
        tool.system_Test(lane, delay=0, assignTcmd=True, enable_movement=True, gcmd=_build_gcmd())
        tool.afc.function.TcmdAssign.assert_called_once_with(lane)

    def test_assign_tcmd_false_does_not_call_tcmd_assign(self):
        """Covers the `assignTcmd` falsy branch, proven independently of the
        truthy case above."""
        tool = _make_toolchanger()
        lane = _make_lane_for_system_test()
        tool.system_Test(lane, delay=0, assignTcmd=False, enable_movement=True, gcmd=_build_gcmd())
        tool.afc.function.TcmdAssign.assert_not_called()

    def test_sends_lane_data(self):
        tool = _make_toolchanger()
        lane = _make_lane_for_system_test()
        tool.system_Test(lane, delay=0, assignTcmd=False, enable_movement=True, gcmd=_build_gcmd())
        lane.send_lane_data.assert_called_once()

    def test_marks_prep_done(self):
        tool = _make_toolchanger()
        lane = _make_lane_for_system_test()
        tool.system_Test(lane, delay=0, assignTcmd=False, enable_movement=True, gcmd=_build_gcmd())
        lane.set_afc_prep_done.assert_called_once()

    def test_loaded_message_when_prepped_loaded_and_lane_loaded_matches_name(self):
        """All three conditions of the combined `if` true -> LOADED message,
        including the extruder's prep_on_shuttle_check() suffix."""
        tool = _make_toolchanger()
        lane = _make_lane_for_system_test(name="lane1")
        lane.prep_state = True
        lane.load_state = True
        lane.extruder_obj.lane_loaded = "lane1"
        lane.extruder_obj.prep_on_shuttle_check.return_value = " [on shuttle]"

        tool.system_Test(lane, delay=0, assignTcmd=False, enable_movement=True, gcmd=_build_gcmd())

        raw_msgs = [m for lvl, m in tool.logger.messages if lvl == "raw"]
        assert raw_msgs == [
            "lane1 tool cmd: T0  <span class=success--text>LOADED</span> [on shuttle]"
        ]

    def test_no_loaded_message_when_prep_state_false(self):
        """Covers the `prep_state` half of the combined condition being falsy
        on its own, with load_state and lane_loaded still satisfied."""
        tool = _make_toolchanger()
        lane = _make_lane_for_system_test(name="lane1")
        lane.prep_state = False
        lane.load_state = True
        lane.extruder_obj.lane_loaded = "lane1"

        tool.system_Test(lane, delay=0, assignTcmd=False, enable_movement=True, gcmd=_build_gcmd())

        raw_msgs = [m for lvl, m in tool.logger.messages if lvl == "raw"]
        assert raw_msgs == ["lane1 tool cmd: T0  "]

    def test_no_loaded_message_when_load_state_false(self):
        """Covers the `load_state` half of the combined condition being falsy
        on its own, with prep_state and lane_loaded still satisfied."""
        tool = _make_toolchanger()
        lane = _make_lane_for_system_test(name="lane1")
        lane.prep_state = True
        lane.load_state = False
        lane.extruder_obj.lane_loaded = "lane1"

        tool.system_Test(lane, delay=0, assignTcmd=False, enable_movement=True, gcmd=_build_gcmd())

        raw_msgs = [m for lvl, m in tool.logger.messages if lvl == "raw"]
        assert raw_msgs == ["lane1 tool cmd: T0  "]

    def test_no_loaded_message_when_lane_loaded_does_not_match_name(self):
        """Covers the `lane_loaded == name` half of the combined condition
        being falsy on its own, with prep_state/load_state still satisfied."""
        tool = _make_toolchanger()
        lane = _make_lane_for_system_test(name="lane1")
        lane.prep_state = True
        lane.load_state = True
        lane.extruder_obj.lane_loaded = "some_other_lane"

        tool.system_Test(lane, delay=0, assignTcmd=False, enable_movement=True, gcmd=_build_gcmd())

        raw_msgs = [m for lvl, m in tool.logger.messages if lvl == "raw"]
        assert raw_msgs == ["lane1 tool cmd: T0  "]


# _increase_unselect

class TestIncreaseUnselect:
    def test_increases_count_when_current_extruder_present(self):
        tool = _make_toolchanger()
        current_extruder = _make_extruder_obj("extruder0")
        tool.afc.function.get_current_extruder_obj.return_value = current_extruder

        tool._increase_unselect()

        current_extruder.estats.tool_unselected.increase_count.assert_called_once()

    def test_does_not_raise_when_no_current_extruder(self):
        """Covers the `current_extruder` falsy branch, proven independently
        of the truthy case above."""
        tool = _make_toolchanger()
        tool.afc.function.get_current_extruder_obj.return_value = None

        # Must not raise despite there being no current extruder.
        tool._increase_unselect()

    def test_skips_the_count_until_the_stats_are_ready(self):
        tool = _make_toolchanger()
        current_extruder = MagicMock()
        current_extruder.estats._stats_ready = False
        tool.afc.function.get_current_extruder_obj.return_value = current_extruder
        tool._increase_unselect()
        current_extruder.estats.tool_unselected.increase_count.assert_not_called()


# move_to_hub / move_to_load / load_then_home
# These are static overrides of AFC_unit's move interface for toolchangers,
# which don't actually move a stepper -- the toolchanger performs moves via
# tool_swap()/SELECT_TOOL instead. They always report success with 0 distance.

class TestMoveToHub:
    def test_returns_success_zero_distance_no_warning(self):
        tool = _make_toolchanger()
        lane = MagicMock()
        result = tool.move_to_hub(lane, dist=50.0, dir=MagicMock(), gcmd=_build_gcmd())
        assert result == (True, 0, AFCMoveWarning.NONE)


class TestMoveToLoad:
    def test_returns_success_zero_distance_no_warning(self):
        tool = _make_toolchanger()
        lane = MagicMock()
        result = tool.move_to_load(lane, dist=50.0, dir=MagicMock(), gcmd=_build_gcmd())
        assert result == (True, 0, AFCMoveWarning.NONE)


class TestLoadThenHome:
    def test_returns_success_zero_distance_no_warning(self):
        tool = _make_toolchanger()
        lane = MagicMock()
        result = tool.load_then_home(lane, distance=50.0, assist_active=MagicMock(),
                                     endstop=MagicMock(), gcmd=_build_gcmd())
        assert result == (True, 0, AFCMoveWarning.NONE)


# __init__

def _make_config_for_init(name="AFC_Toolchanger my_tc", values=None):
    from tests.conftest import MockConfig, MockPrinter, MockAFC
    afc = MockAFC()
    printer = MockPrinter(afc=afc)
    return MockConfig(name=name, printer=printer, values=values)


class TestAfcKtcInit:
    def test_type_defaults_to_toolchanger(self):
        config = _make_config_for_init()
        tool = AfcKtc(config)
        assert tool.type == "Toolchanger"

    def test_type_uses_config_value_when_provided(self):
        config = _make_config_for_init(values={"type": "CustomToolchanger"})
        tool = AfcKtc(config)
        assert tool.type == "CustomToolchanger"

    def test_registers_select_tool_command(self):
        config = _make_config_for_init()
        tool = AfcKtc(config)
        calls = tool.functions.register_commands.call_args_list
        names = [c.args[1] for c in calls]
        assert "AFC_SELECT_TOOL" in names

    def test_registers_unselect_tool_command(self):
        config = _make_config_for_init()
        tool = AfcKtc(config)
        calls = tool.functions.register_commands.call_args_list
        names = [c.args[1] for c in calls]
        assert "AFC_UNSELECT_TOOL" in names

    def test_registers_set_toolhead_led_command(self):
        config = _make_config_for_init()
        tool = AfcKtc(config)
        calls = tool.functions.register_commands.call_args_list
        names = [c.args[1] for c in calls]
        assert "AFC_SET_TOOLHEAD_LED" in names


class TestcmdAFCSelectTool:
    def test_dict_tool_name(self):
        tool = _make_toolchanger()
        tool.tool_swap = MagicMock()
        extruder = _make_extruder_for_toolchanger(tool)
        extruder1 = _make_extruder_for_toolchanger(tool, "e1", "extruder1")

        key_tool = "extruder"
        gcmd = _build_gcmd({"TOOL": key_tool})

        tool.cmd_AFC_SELECT_TOOL(gcmd)
        tool.tool_swap.assert_called_once_with(extruder.tc_lane, gcmd=gcmd)
    
    def test_afc_extruder_tool_name(self):
        tool = _make_toolchanger()
        tool.tool_swap = MagicMock()
        extruder = _make_extruder_for_toolchanger(tool)
        extruder1 = _make_extruder_for_toolchanger(tool, "e1", "extruder1")
        
        key_tool = "e1"
        gcmd = _build_gcmd({"TOOL": key_tool})

        tool.cmd_AFC_SELECT_TOOL(gcmd)
        tool.tool_swap.assert_called_once_with(extruder1.tc_lane, gcmd=gcmd)
    
    def test_invalid_tool_name(self):
        tool = _make_toolchanger()
        tool.tool_swap = MagicMock()
        extruder = _make_extruder_for_toolchanger(tool)
        extruder1 = _make_extruder_for_toolchanger(tool, "e1", "extruder1")
        
        key_tool = "e2"
        gcmd = _build_gcmd({"TOOL": key_tool})

        tool.cmd_AFC_SELECT_TOOL(gcmd)
        tool.tool_swap.assert_not_called()
        error_msg = [m for lvl, m in tool.logger.messages if lvl == "error"]
        assert any(f"Key:{key_tool} invalid for TOOL" in m for m in error_msg)

    def test_invalid_tc_lane(self):
        tool = _make_toolchanger()
        tool.tool_swap = MagicMock()
        extruder = _make_extruder_for_toolchanger(tool)
        extruder1 = _make_extruder_for_toolchanger(tool, "e1", "extruder1")
        extruder1.tc_lane = None

        key_tool = "e1"
        gcmd = _build_gcmd({"TOOL": key_tool})

        tool.cmd_AFC_SELECT_TOOL(gcmd)
        tool.tool_swap.assert_not_called()
        error_msg = [m for lvl, m in tool.logger.messages if lvl == "error"]
        missing = f"Tool '{key_tool}' does not have a valid 'tc_lane' attribute."
        assert any(missing in m for m in error_msg)

    def test_invalid_tool_name_does_not_touch_status(self):
        """When the TOOL key doesn't resolve to any known tool, no status
        transition happens at all (there's no tool object to set it on)."""
        tool = _make_toolchanger()
        tool.tool_swap = MagicMock()
        extruder = _make_extruder_for_toolchanger(tool)
        sentinel = object()
        extruder.status = sentinel

        gcmd = _build_gcmd({"TOOL": "unknown"})

        tool.cmd_AFC_SELECT_TOOL(gcmd)

        tool.tool_swap.assert_not_called()
        assert extruder.status is sentinel


# cmd_AFC_UNSELECT_TOOL

def _make_toolchanger_for_unselect(current_extruder=None, current_lane=None):
    tool = _make_toolchanger()
    tool.afc.function.get_current_extruder_obj.return_value = current_extruder
    tool.afc.function.get_current_lane_obj.return_value = current_lane
    return tool


class TestCmdAFCUnselectTool:
    def test_calls_increase_unselect(self):
        extruder = _make_extruder_obj()
        tool = _make_toolchanger_for_unselect(current_extruder=extruder)
        gcmd = _build_gcmd()

        tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        extruder.estats.tool_unselected.increase_count.assert_called_once()

    def test_calls_handle_activate_extruder(self):
        extruder = _make_extruder_obj()
        tool = _make_toolchanger_for_unselect(current_extruder=extruder)
        gcmd = _build_gcmd()

        tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        tool.afc.function.handle_activate_extruder.assert_called_once_with(0, gcmd=gcmd)

    def test_waits_for_toolhead_moves(self):
        extruder = _make_extruder_obj()
        tool = _make_toolchanger_for_unselect(current_extruder=extruder)
        gcmd = _build_gcmd()

        tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        tool.afc.toolhead.wait_moves.assert_called_once()

    def test_waits_for_moves_before_activating_extruder_custom_script(self):
        """The unselect script, then the wait, must happen before
        handle_activate_extruder runs, not after, to avoid the race condition
        it's guarding against. Covers the custom-unselect script."""
        extruder = _make_extruder_obj()
        extruder.custom_unselect = "MY_CUSTOM_UNSELECT"
        tool = _make_toolchanger_for_unselect(current_extruder=extruder)
        call_order = []
        tool.afc.run_script = MagicMock(
            side_effect=lambda *a, **k: call_order.append("script"))
        tool.afc.toolhead.wait_moves = MagicMock(
            side_effect=lambda: call_order.append("wait_moves"))
        tool.afc.function.handle_activate_extruder = MagicMock(
            side_effect=lambda *a, **k: call_order.append("handle_activate_extruder"))
        gcmd = _build_gcmd()

        tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        assert call_order == ["script", "wait_moves", "handle_activate_extruder"]

    def test_waits_for_moves_before_activating_extruder_default_script(self):
        """Independent coverage of the falsy `custom_unselect` branch: the
        default UNSELECT_TOOL script must order the same way."""
        extruder = _make_extruder_obj()
        extruder.custom_unselect = None
        tool = _make_toolchanger_for_unselect(current_extruder=extruder)
        call_order = []
        tool.afc.run_script = MagicMock(
            side_effect=lambda *a, **k: call_order.append("script"))
        tool.afc.toolhead.wait_moves = MagicMock(
            side_effect=lambda: call_order.append("wait_moves"))
        tool.afc.function.handle_activate_extruder = MagicMock(
            side_effect=lambda *a, **k: call_order.append("handle_activate_extruder"))
        gcmd = _build_gcmd()

        tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        assert call_order == ["script", "wait_moves", "handle_activate_extruder"]

    def test_current_state_goes_tool_dock_during_unselect_then_idle(self):
        extruder = _make_extruder_obj()
        extruder.custom_unselect = None
        tool = _make_toolchanger_for_unselect(current_extruder=extruder)
        captured = {}

        def _capture(*_a, **_k):
            captured["state_during_unselect"] = tool.afc.current_state

        tool.afc.gcode.run_script_from_command = MagicMock(side_effect=_capture)
        gcmd = _build_gcmd()

        tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        assert captured["state_during_unselect"] == State.TOOL_DOCK
        assert tool.afc.current_state == State.IDLE

    def test_extruder_status_goes_tool_dock_during_unselect_then_idle(self):
        extruder = _make_extruder_obj()
        extruder.custom_unselect = None
        tool = _make_toolchanger_for_unselect(current_extruder=extruder)
        captured = {}

        def _capture(*_a, **_k):
            captured["status_during_unselect"] = extruder.status

        tool.afc.gcode.run_script_from_command = MagicMock(side_effect=_capture)
        gcmd = _build_gcmd()

        tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        assert captured["status_during_unselect"] == State.TOOL_DOCK
        assert extruder.status == State.IDLE

    def test_no_current_extruder_does_not_raise_and_still_idles(self):
        """Covers the `current_extruder` falsy branch: no .status assignment
        happens, but current_state still transitions normally."""
        tool = _make_toolchanger_for_unselect(current_extruder=None)
        gcmd = _build_gcmd()

        tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        assert tool.afc.current_state == State.IDLE

    def test_runs_custom_unselect_when_defined(self):
        extruder = _make_extruder_obj()
        extruder.custom_unselect = "MY_CUSTOM_UNSELECT"
        tool = _make_toolchanger_for_unselect(current_extruder=extruder)
        gcmd = _build_gcmd()

        tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        tool.afc.gcode.run_script_from_command.assert_called_once_with("MY_CUSTOM_UNSELECT")
        info_msgs = [m for lvl, m in tool.logger.messages if lvl == "info"]
        assert any("MY_CUSTOM_UNSELECT" in m for m in info_msgs)

    def test_runs_default_unselect_when_no_custom_unselect(self):
        """Covers the `current_extruder.custom_unselect` falsy half of the
        combined condition, with current_extruder itself still truthy."""
        extruder = _make_extruder_obj()
        extruder.custom_unselect = None
        tool = _make_toolchanger_for_unselect(current_extruder=extruder)
        gcmd = _build_gcmd()

        tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        tool.afc.gcode.run_script_from_command.assert_called_once_with("UNSELECT_TOOL")

    def test_runs_default_unselect_when_no_current_extruder(self):
        """Covers the `current_extruder` falsy half of the combined condition."""
        tool = _make_toolchanger_for_unselect(current_extruder=None)
        gcmd = _build_gcmd()

        tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        tool.afc.gcode.run_script_from_command.assert_called_once_with("UNSELECT_TOOL")

    def test_lane_tool_loaded_idle_called_when_prepped_loaded_and_tooled(self):
        lane_obj = MagicMock()
        lane_obj.prep_state = True
        lane_obj.load_state = True
        lane_obj.tool_loaded = True
        tool = _make_toolchanger_for_unselect(current_lane=lane_obj)
        gcmd = _build_gcmd()

        tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        lane_obj.unit_obj.lane_tool_loaded_idle.assert_called_once_with(lane_obj, gcmd=gcmd)
        lane_obj.unit_obj.lane_tool_unloaded.assert_not_called()
        lane_obj.extruder_obj.set_status_led.assert_not_called()

    def test_lane_tool_unloaded_called_when_prepped_loaded_not_tooled(self):
        lane_obj = MagicMock()
        lane_obj.prep_state = True
        lane_obj.load_state = True
        lane_obj.tool_loaded = False
        tool = _make_toolchanger_for_unselect(current_lane=lane_obj)
        gcmd = _build_gcmd()

        tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        lane_obj.unit_obj.lane_tool_unloaded.assert_called_once_with(lane_obj, gcmd=gcmd)
        lane_obj.unit_obj.lane_tool_loaded_idle.assert_not_called()

    def test_set_status_led_when_prep_state_false(self):
        """Covers the `prep_state` half of `prep_state and load_state` being
        falsy on its own, with load_state still true."""
        lane_obj = MagicMock()
        lane_obj.prep_state = False
        lane_obj.load_state = True
        tool = _make_toolchanger_for_unselect(current_lane=lane_obj)
        gcmd = _build_gcmd()

        tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        lane_obj.extruder_obj.set_status_led.assert_called_once_with(lane_obj.led_tool_unloaded)
        lane_obj.unit_obj.lane_tool_loaded_idle.assert_not_called()
        lane_obj.unit_obj.lane_tool_unloaded.assert_not_called()

    def test_set_status_led_when_load_state_false(self):
        """Covers the `load_state` half of `prep_state and load_state` being
        falsy on its own, with prep_state still true."""
        lane_obj = MagicMock()
        lane_obj.prep_state = True
        lane_obj.load_state = False
        tool = _make_toolchanger_for_unselect(current_lane=lane_obj)
        gcmd = _build_gcmd()

        tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        lane_obj.extruder_obj.set_status_led.assert_called_once_with(lane_obj.led_tool_unloaded)

    def test_no_lane_actions_when_no_current_lane(self):
        tool = _make_toolchanger_for_unselect(current_lane=None)
        gcmd = _build_gcmd()

        # Must not raise despite no lane_obj being present.
        tool.cmd_AFC_UNSELECT_TOOL(gcmd)

    def test_sets_active_spool_empty(self):
        tool = _make_toolchanger_for_unselect()
        gcmd = _build_gcmd()

        tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        tool.afc.spool.set_active_spool.assert_called_once_with('')


# tool_swap

def _make_toolchanger_for_tool_swap():
    # Real __init__ already wires self.function = self.afc.function (see
    # afcUnit.__init__), so both tool_swap()'s own current-extruder lookup
    # and _increase_unselect()'s resolve to the same mock without needing to
    # alias them by hand. self.afc.gcode_move is a bare MagicMock though, so
    # base_position/homing_position still need to be real (indexable) lists.
    # afcDeltaTime/afc_stats aren't part of MockAFC's defaults, so tool_swap()
    # needs them added explicitly.
    tool = _make_toolchanger()
    tool.afc.gcode_move.base_position = [0.0, 0.0, 0.0, 0.0]
    tool.afc.gcode_move.homing_position = [0.0, 0.0, 0.0, 0.0]
    tool.afc.afcDeltaTime = MagicMock()
    tool.afc.afc_stats = MagicMock()
    return tool


def _make_lane_for_tool_swap(extruder_name="extruder1"):
    lane = MagicMock()
    lane.extruder_obj = _make_extruder_obj(extruder_name)
    lane.extruder_obj.th_extruder_name = extruder_name
    lane.extruder_obj.custom_tool_swap = None
    return lane


class TestToolSwap:
    def test_returns_true_so_a_load_goes_on(self):
        """AFC stops a load when the swap returns something falsy, klipper-toolchanger
        reports a failed swap by raising an error instead."""
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        result = tool.tool_swap(_make_lane_for_tool_swap(), gcmd=_build_gcmd())
        assert result is True

    def test_lane_extruder_status_pickup_and_next_pickup_during_swap(self):
        """lane.extruder_obj.status is TOOL_PICKUP and next_pickup is True
        while the SELECT_TOOL command is being issued."""
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        lane = _make_lane_for_tool_swap()
        captured = {}

        def _capture(*_a, **_k):
            captured["status"] = lane.extruder_obj.status
            captured["next_pickup"] = lane.extruder_obj.next_pickup

        tool.afc.gcode.run_script_from_command = MagicMock(side_effect=_capture)

        tool.tool_swap(lane, gcmd=_build_gcmd())

        assert captured["status"] == State.TOOL_PICKUP
        assert captured["next_pickup"] is True

    def test_lane_extruder_next_pickup_and_status_reset_after_swap(self):
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        lane = _make_lane_for_tool_swap()

        tool.tool_swap(lane, gcmd=_build_gcmd())

        assert lane.extruder_obj.next_pickup is False
        assert lane.extruder_obj.status == State.IDLE
        assert tool.afc.current_state == State.IDLE

    def test_current_extruder_status_tool_dock_during_swap_then_idle(self):
        """The previously-active extruder (distinct from the lane being
        swapped to) is parked at TOOL_DOCK for the duration of the swap."""
        tool = _make_toolchanger_for_tool_swap()
        current_extruder = _make_extruder_obj("extruder0")
        tool.function.get_current_extruder_obj.return_value = current_extruder
        lane = _make_lane_for_tool_swap()
        captured = {}

        def _capture(*_a, **_k):
            captured["status"] = current_extruder.status

        tool.afc.gcode.run_script_from_command = MagicMock(side_effect=_capture)

        tool.tool_swap(lane, gcmd=_build_gcmd())

        assert captured["status"] == State.TOOL_DOCK
        assert current_extruder.status == State.IDLE

    def test_no_current_extruder_does_not_raise(self):
        """Covers the `current_extruder` falsy branch: no .status assignment
        happens on a None object, and the swap still completes normally."""
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        lane = _make_lane_for_tool_swap()

        tool.tool_swap(lane, gcmd=_build_gcmd())

        assert lane.extruder_obj.status == State.IDLE

    def test_increase_unselect_invoked_during_swap(self):
        """tool_swap() calls self._increase_unselect(), which bumps the
        previously-active extruder's tool_unselected count."""
        tool = _make_toolchanger_for_tool_swap()
        current_extruder = _make_extruder_obj("extruder0")
        tool.function.get_current_extruder_obj.return_value = current_extruder
        lane = _make_lane_for_tool_swap()

        tool.tool_swap(lane, gcmd=_build_gcmd())

        current_extruder.estats.tool_unselected.increase_count.assert_called_once()

    def test_custom_tool_swap_used_when_defined(self):
        """Covers the `lane.extruder_obj.custom_tool_swap` truthy branch:
        the custom macro is run instead of SELECT_TOOL, and logged."""
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        lane = _make_lane_for_tool_swap()
        lane.extruder_obj.custom_tool_swap = "MY_CUSTOM_SWAP"

        tool.tool_swap(lane, gcmd=_build_gcmd())

        tool.afc.gcode.run_script_from_command.assert_called_once_with("MY_CUSTOM_SWAP")
        info_msgs = [m for lvl, m in tool.logger.messages if lvl == "info"]
        assert any("MY_CUSTOM_SWAP" in m for m in info_msgs)

    def test_tool_index_zero_for_plain_extruder_name(self):
        """Covers the "extruder" half of the tool_index ternary: the plain
        `extruder` name maps to index 0."""
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        lane = _make_lane_for_tool_swap(extruder_name="extruder")

        tool.tool_swap(lane, gcmd=_build_gcmd())

        tool.afc.gcode.run_script_from_command.assert_called_once_with("SELECT_TOOL T=0")

    def test_tool_index_parsed_from_numbered_extruder_name(self):
        """Covers the numbered-extruder half of the tool_index ternary: the
        trailing digits of the extruder name are parsed out as the index."""
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        lane = _make_lane_for_tool_swap(extruder_name="extruder2")

        tool.tool_swap(lane, gcmd=_build_gcmd())

        tool.afc.gcode.run_script_from_command.assert_called_once_with("SELECT_TOOL T=2")

    def test_average_tool_swap_time_called_when_set(self):
        """Covers the `self.afc.afc_stats.average_tool_swap_time` truthy branch."""
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        tool.afc.afc_stats.average_tool_swap_time = MagicMock()
        lane = _make_lane_for_tool_swap()

        tool.tool_swap(lane, gcmd=_build_gcmd())

        tool.afc.afc_stats.average_tool_swap_time.average_time.assert_called_once_with(
            tool.afc.afcDeltaTime.delta_time
        )

    def test_average_tool_swap_time_not_called_when_unset(self):
        """Covers the `self.afc.afc_stats.average_tool_swap_time` falsy branch,
        proven independently of the truthy case above."""
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        tool.afc.afc_stats.average_tool_swap_time = None
        lane = _make_lane_for_tool_swap()

        # Must not raise despite average_tool_swap_time being None.
        tool.tool_swap(lane, gcmd=_build_gcmd())

    def test_set_start_time_true_calls_set_start_time(self):
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        lane = _make_lane_for_tool_swap()

        tool.tool_swap(lane, set_start_time=True, gcmd=_build_gcmd())

        tool.afc.afcDeltaTime.set_start_time.assert_called_once()

    def test_set_start_time_false_does_not_call_set_start_time(self):
        """Covers the `set_start_time` falsy branch, proven independently of
        the truthy case above."""
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        lane = _make_lane_for_tool_swap()

        tool.tool_swap(lane, set_start_time=False, gcmd=_build_gcmd())

        tool.afc.afcDeltaTime.set_start_time.assert_not_called()

    def test_activates_toolhead_extruder_and_handles_activation(self):
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        lane = _make_lane_for_tool_swap()
        gcmd = _build_gcmd()

        tool.tool_swap(lane, gcmd=gcmd)

        lane.activate_toolhead_extruder.assert_called_once()
        tool.afc.function.handle_activate_extruder.assert_called_once_with(0, gcmd=gcmd)

    def test_waits_for_toolhead_moves(self):
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        lane = _make_lane_for_tool_swap()

        tool.tool_swap(lane, gcmd=_build_gcmd())

        tool.afc.toolhead.wait_moves.assert_called_once()

    def test_logs_before_and_after_toolhead_pos_in_order(self):
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        lane = _make_lane_for_tool_swap()

        tool.tool_swap(lane, gcmd=_build_gcmd())

        calls = tool.afc.function.log_toolhead_pos.call_args_list
        assert [c.args[0] for c in calls] == ["Before toolswap: ", "After toolswap: "]

    def test_tool_selected_count_increased(self):
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        lane = _make_lane_for_tool_swap()

        tool.tool_swap(lane, gcmd=_build_gcmd())

        lane.extruder_obj.estats.tool_selected.increase_count.assert_called_once()

    def test_position_bookkeeping_after_swap(self):
        """base_position/homing_position are copied (not aliased) from
        gcode_move, and last_gcode_position round-trips back to its original
        values since it's offset by the same base_position before and after."""
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        tool.afc.last_gcode_position = [10.0, 20.0, 5.0, 100.0]
        tool.afc.gcode_move.base_position = [1.0, 2.0, 3.0, 4.0]
        tool.afc.gcode_move.homing_position = [0.5, 0.5, 0.5, 0.5]
        lane = _make_lane_for_tool_swap()

        tool.tool_swap(lane, gcmd=_build_gcmd())

        assert tool.afc.last_gcode_position == [10.0, 20.0, 5.0, 100.0]
        assert tool.afc.base_position == [1.0, 2.0, 3.0, 4.0]
        assert tool.afc.homing_position == [0.5, 0.5, 0.5, 0.5]
        assert tool.afc.base_position is not tool.afc.gcode_move.base_position
        assert tool.afc.homing_position is not tool.afc.gcode_move.homing_position


# cmd_AFC_SET_TOOLHEAD_LED

def _make_gcmd_for_set_toolhead_led(mapping="T0", turn_on=1):
    return _build_gcmd({"MAP": mapping, "TURN_ON": turn_on})


class TestCmdAFCSetToolheadLed:
    def test_raises_and_logs_error_when_map_not_found(self):
        """Covers the `lane_obj is None` branch: an unknown mapping logs and
        raises gcmd.error without touching any lane's LEDs."""
        tool = _make_toolchanger()
        tool.afc.function.get_lane_by_map.return_value = None
        gcmd = _make_gcmd_for_set_toolhead_led(mapping="T9")

        with pytest.raises(Exception, match="T9 mapping not found when trying to set toolhead led"):
            tool.cmd_AFC_SET_TOOLHEAD_LED(gcmd)

        error_msgs = [m for lvl, m in tool.logger.messages if lvl == "error"]
        assert error_msgs == ["T9 mapping not found when trying to set toolhead led"]

    def test_sets_print_leds_on_found_lane(self):
        tool = _make_toolchanger()
        lane_obj = MagicMock()
        lane_obj.extruder_obj.set_print_leds.return_value = (True, "")
        tool.afc.function.get_lane_by_map.return_value = lane_obj
        gcmd = _make_gcmd_for_set_toolhead_led(mapping="T2", turn_on=1)

        tool.cmd_AFC_SET_TOOLHEAD_LED(gcmd)

        lane_obj.extruder_obj.set_print_leds.assert_called_once_with(1)

    def test_turn_on_zero_passed_through(self):
        tool = _make_toolchanger()
        lane_obj = MagicMock()
        lane_obj.extruder_obj.set_print_leds.return_value = (True, "")
        tool.afc.function.get_lane_by_map.return_value = lane_obj
        gcmd = _make_gcmd_for_set_toolhead_led(mapping="T2", turn_on=0)

        tool.cmd_AFC_SET_TOOLHEAD_LED(gcmd)

        lane_obj.extruder_obj.set_print_leds.assert_called_once_with(0)

    def test_success_does_not_raise(self):
        """Covers the `not success` falsy branch, proven independently of
        the failure case below."""
        tool = _make_toolchanger()
        lane_obj = MagicMock()
        lane_obj.extruder_obj.set_print_leds.return_value = (True, "some error we ignore")
        tool.afc.function.get_lane_by_map.return_value = lane_obj
        gcmd = _make_gcmd_for_set_toolhead_led()

        # Must not raise when set_print_leds reports success.
        tool.cmd_AFC_SET_TOOLHEAD_LED(gcmd)

    def test_raises_gcmd_error_when_set_print_leds_fails(self):
        """Covers the `not success` truthy branch."""
        tool = _make_toolchanger()
        lane_obj = MagicMock()
        lane_obj.extruder_obj.set_print_leds.return_value = (False, "led index out of range")
        tool.afc.function.get_lane_by_map.return_value = lane_obj
        gcmd = _make_gcmd_for_set_toolhead_led()

        with pytest.raises(Exception, match="led index out of range"):
            tool.cmd_AFC_SET_TOOLHEAD_LED(gcmd)


# ═════════════════════════════════════════════════════════════════════════
# Module-level import guards
# ═════════════════════════════════════════════════════════════════════════

def _exec_afc_ktc_with_blocked_dependency(blocked_module_name):
    """Execute a throw-away copy of afc_lib/unit/ktc/ktc.py's module-level code
    with `blocked_module_name` forced to fail import, to exercise the file's
    top-level ``try: from X import Y / except: raise error(...)`` guards.

    This never touches the real, already-imported ``afc_lib.unit.ktc.ktc``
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
    import afc_lib.unit.ktc.ktc as real_module
    fresh_name = "afc_lib.unit.ktc.ktc_import_guard_probe"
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
    ktc.py, one per dependency import."""

    def test_afc_utils_import_failure_raises_configparser_error(self):
        """The very first guard imports ERROR_STR itself from afc_lib.utils, so
        it can't use ERROR_STR.format(...) in its own except clause."""
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_ktc_with_blocked_dependency("afc_lib.utils")
        assert str(exc_info.value).startswith(
            "Error when trying to import afc_lib.utils.ERROR_STR"
        )

    def test_afc_lib_toolchanger_import_failure_raises_configparser_error(self):
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_ktc_with_blocked_dependency("afc_lib.toolchanger")
        assert str(exc_info.value).startswith(
            "Error trying to import afc_lib.toolchanger, please rerun install-afc.sh"
        )

    def test_afc_unit_import_failure_raises_configparser_error(self):
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_ktc_with_blocked_dependency("afc_lib.unit")
        assert str(exc_info.value).startswith(
            "Error trying to import afc_lib.unit, please rerun install-afc.sh"
        )

    def test_afc_import_failure_raises_configparser_error(self):
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_ktc_with_blocked_dependency("extras.AFC")
        assert str(exc_info.value).startswith(
            "Error trying to import AFC, please rerun install-afc.sh"
        )

    def test_afc_lane_import_failure_raises_configparser_error(self):
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_ktc_with_blocked_dependency("extras.AFC_lane")
        assert str(exc_info.value).startswith(
            "Error trying to import AFC_lane, please rerun install-afc.sh"
        )


# ═════════════════════════════════════════════════════════════════════════
# What is new compared to the toolchanger from before native toolchanging
# ═════════════════════════════════════════════════════════════════════════

def _make_tool_lane(number, detect_state="unavailable", name=None,
                    custom_tool_swap="PICK_TOOL", custom_unselect="PARK_TOOL"):
    """Lane of a tool, with the extruder values the unit looks at when it is ready. The custom
    macros are set by default so the unit has nothing to warn about."""
    from afc_lib.toolchanger import DETECT_UNAVAILABLE
    lane = MagicMock()
    lane.extruder_obj.tool_number = number
    lane.extruder_obj.custom_tool_swap = custom_tool_swap
    lane.extruder_obj.custom_unselect = custom_unselect
    lane.extruder_obj.name = name or ("extruder" if number == 0 else f"extruder{number}")
    lane.extruder_obj.detect_state = DETECT_UNAVAILABLE if detect_state == "unavailable" \
        else detect_state
    return lane


class TestAfcKtcNativeSwap:
    def test_afc_does_not_change_tools_itself(self):
        assert AfcKtc.native_swap is False

    def test_the_other_backends_do(self):
        from extras.AFC_Toolchanger import AfcToolchanger
        from afc_lib.unit.atc.atc import AfcAtc
        assert AfcToolchanger.native_swap is True
        assert AfcAtc.native_swap is True


class TestAfcKtcHandleReady:
    def test_the_first_tool_is_first_although_its_name_has_no_digits(self):
        tool = _make_toolchanger()
        tool.lanes = {"extruder1": _make_tool_lane(1), "extruder": _make_tool_lane(0),
                      "extruder2": _make_tool_lane(2)}
        tool.handle_ready()
        assert list(tool.lanes) == ["extruder", "extruder1", "extruder2"]

    def test_no_lanes_is_fine(self):
        tool = _make_toolchanger()
        tool.handle_ready()
        assert tool.lanes == {}

    def test_tools_without_a_detection_pin_are_accepted(self):
        tool = _make_toolchanger()
        tool.lanes = {"extruder": _make_tool_lane(0), "extruder1": _make_tool_lane(1)}
        tool.handle_ready()
        assert list(tool.lanes) == ["extruder", "extruder1"]

    def test_a_tool_with_a_detection_pin_raises(self):
        tool = _make_toolchanger()
        tool.lanes = {"extruder": _make_tool_lane(0),
                      "extruder1": _make_tool_lane(1, detect_state="mounted")}
        with pytest.raises(configparser.Error) as exc_info:
            tool.handle_ready()
        assert str(exc_info.value) == (
            "[AFC_extruder extruder1] has a detection_pin but [AFC_Toolchanger my_tc] uses "
            "klipper-toolchanger. Set the detection_pin in the klipper-toolchanger [tool] "
            "section instead.")


def _make_unit_with_tools(handlers=None, **lane_options):
    """Unit with two tools, and a gcode object that has the given commands registered."""
    tool = _make_toolchanger()
    tool.lanes = {"extruder": _make_tool_lane(0, **lane_options),
                  "extruder1": _make_tool_lane(1, **lane_options)}
    if handlers is not None:
        tool.afc.gcode.ready_gcode_handlers = handlers
    tool.logger.messages.clear()
    return tool


def _missing(command, option, names):
    return ("warning",
            f"[AFC_Toolchanger my_tc] uses klipper-toolchanger but {command} is not defined, so "
            f"changing tools will fail for {names}. Install klipper-toolchanger, define "
            f"{command}, or set {option} on those tools.")


class TestAfcKtcWarnMissingMacros:
    def test_both_macros_missing_warns_for_each(self):
        tool = _make_unit_with_tools(handlers={}, custom_tool_swap=None, custom_unselect=None)
        tool._warn_missing_macros()
        assert tool.logger.messages == [
            _missing("SELECT_TOOL", "custom_tool_swap", "extruder, extruder1"),
            _missing("UNSELECT_TOOL", "custom_unselect", "extruder, extruder1")]

    def test_a_gcode_object_without_a_command_table_counts_as_no_commands(self):
        tool = _make_unit_with_tools(custom_tool_swap=None, custom_unselect=None)
        assert not hasattr(tool.afc.gcode, "ready_gcode_handlers")
        tool._warn_missing_macros()
        assert len(tool.logger.messages) == 2

    def test_a_defined_select_tool_only_leaves_the_unselect_warning(self):
        tool = _make_unit_with_tools(handlers={"SELECT_TOOL": object()}, custom_tool_swap=None,
                                     custom_unselect=None)
        tool._warn_missing_macros()
        assert tool.logger.messages == [
            _missing("UNSELECT_TOOL", "custom_unselect", "extruder, extruder1")]

    def test_a_defined_unselect_tool_only_leaves_the_select_warning(self):
        tool = _make_unit_with_tools(handlers={"UNSELECT_TOOL": object()}, custom_tool_swap=None,
                                     custom_unselect=None)
        tool._warn_missing_macros()
        assert tool.logger.messages == [
            _missing("SELECT_TOOL", "custom_tool_swap", "extruder, extruder1")]

    def test_both_macros_defined_does_not_warn(self):
        tool = _make_unit_with_tools(
            handlers={"SELECT_TOOL": object(), "UNSELECT_TOOL": object()},
            custom_tool_swap=None, custom_unselect=None)
        tool._warn_missing_macros()
        assert tool.logger.messages == []

    def test_custom_macros_on_every_tool_do_not_warn(self):
        tool = _make_unit_with_tools(handlers={})
        tool._warn_missing_macros()
        assert tool.logger.messages == []

    def test_a_custom_swap_does_not_cover_the_unselect(self):
        tool = _make_unit_with_tools(handlers={}, custom_unselect=None)
        tool._warn_missing_macros()
        assert tool.logger.messages == [
            _missing("UNSELECT_TOOL", "custom_unselect", "extruder, extruder1")]

    def test_only_the_tools_without_the_custom_macro_are_named(self):
        tool = _make_unit_with_tools(handlers={})
        tool.lanes["extruder1"].extruder_obj.custom_tool_swap = None
        tool._warn_missing_macros()
        assert tool.logger.messages == [_missing("SELECT_TOOL", "custom_tool_swap", "extruder1")]

    def test_no_tools_do_not_warn(self):
        tool = _make_toolchanger()
        tool.afc.gcode.ready_gcode_handlers = {}
        tool.logger.messages.clear()
        tool._warn_missing_macros()
        assert tool.logger.messages == []


class TestAfcKtcHandleReadyWarning:
    def test_it_warns_when_a_macro_is_missing(self):
        tool = _make_unit_with_tools(handlers={}, custom_tool_swap=None, custom_unselect=None)
        tool.handle_ready()
        assert tool.logger.messages == [
            _missing("SELECT_TOOL", "custom_tool_swap", "extruder, extruder1"),
            _missing("UNSELECT_TOOL", "custom_unselect", "extruder, extruder1")]

    def test_it_stays_quiet_when_the_macros_exist(self):
        tool = _make_unit_with_tools(
            handlers={"SELECT_TOOL": object(), "UNSELECT_TOOL": object()},
            custom_tool_swap=None, custom_unselect=None)
        tool.handle_ready()
        assert tool.logger.messages == []

    def test_a_detection_pin_error_comes_before_any_warning(self):
        tool = _make_unit_with_tools(handlers={}, custom_tool_swap=None, custom_unselect=None)
        tool.lanes["extruder1"] = _make_tool_lane(1, detect_state="mounted",
                                                  custom_tool_swap=None, custom_unselect=None)
        with pytest.raises(configparser.Error):
            tool.handle_ready()
        assert tool.logger.messages == []


class TestToolSwapWithoutMoonraker:
    def _swap(self, afc_stats, stats_ready=True):
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        tool.afc.afc_stats = afc_stats
        lane = _make_lane_for_tool_swap()
        lane.extruder_obj.estats._stats_ready = stats_ready
        tool.tool_swap(lane, gcmd=_build_gcmd())
        return tool, lane

    def test_swap_finishes_without_afc_stats(self):
        tool, lane = self._swap(None)
        assert tool.afc.current_state == State.IDLE
        lane.extruder_obj.estats.tool_selected.increase_count.assert_called_once_with()

    def test_average_is_skipped_when_afc_stats_has_none(self):
        afc_stats = MagicMock(average_tool_swap_time=None)
        tool, lane = self._swap(afc_stats)
        assert tool.afc.current_state == State.IDLE

    def test_average_is_recorded_with_afc_stats(self):
        afc_stats = MagicMock()
        tool, lane = self._swap(afc_stats)
        afc_stats.average_tool_swap_time.average_time.assert_called_once_with(
            tool.afc.afcDeltaTime.delta_time)

    def test_selected_count_is_skipped_until_the_stats_are_ready(self):
        tool, lane = self._swap(None, stats_ready=False)
        assert tool.afc.current_state == State.IDLE
        lane.extruder_obj.estats.tool_selected.increase_count.assert_not_called()
