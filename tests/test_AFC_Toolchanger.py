# Unit tests for extras/AFC_Toolchanger.py

from __future__ import annotations

import sys
import importlib.util
import configparser
from types import SimpleNamespace
from unittest.mock import MagicMock, call
import pytest

from extras.AFC_Toolchanger import AfcToolchanger, AFCToolGcodeTransform
from extras.AFC_utils import DETECT_ABSENT, DETECT_PRESENT, DETECT_UNAVAILABLE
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
    """Build a real AfcToolchanger via its actual __init__ (mocking config/
    printer/reactor dependencies), rather than bypassing construction with
    __new__. self.afc ends up a real MockAFC (not a bare MagicMock), so
    self.afc.tools/.function/.gcode/.spool/.gcode_move/.last_gcode_position
    all come pre-wired the same way they would in production.
    """
    config = _make_config_for_init(values=values)
    tool = AfcToolchanger(config)
    # Real numbers for the position restore that select and unselect run
    tool.afc.z_hop = 0.0
    tool.afc.toolhead.get_status.return_value = {"axis_maximum": [350.0, 350.0, 300.0, 0.0]}
    tool.gcode_move.get_status.return_value = {"gcode_position": [0.0, 0.0, 0.0, 0.0],
                                               "position": [0.0, 0.0, 0.0, 0.0],
                                               "homing_origin": [0.0, 0.0, 0.0, 0.0]}
    return tool

def _make_extruder_for_toolchanger(toolchanger, afc_name="e0", extruder_name="extruder"):
    extruder = _make_extruder_obj(afc_name)
    extruder.th_extruder_name = extruder_name
    extruder.tc_lane = MagicMock()
    toolchanger.afc.tools[extruder.th_extruder_name] = extruder
    return extruder


# ── system_Test ──────────────────────────────────────────────────────────────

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
        result = tool.system_Test(lane, delay=0, assignTcmd=False, enable_movement=True, gcmd=_build_gcmd())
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


# ── _increase_unselect ───────────────────────────────────────────────────────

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


# ── move_to_hub / move_to_load / load_then_home ───────────────────────────────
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


# ── __init__ ─────────────────────────────────────────────────────────────────

def _make_config_for_init(name="AFC_Toolchanger my_tc", values=None):
    from tests.conftest import MockConfig, MockPrinter, MockAFC
    afc = MockAFC()
    printer = MockPrinter(afc=afc)
    return MockConfig(name=name, printer=printer, values=values)


class TestAfcToolchangerInit:
    def test_type_defaults_to_toolchanger(self):
        config = _make_config_for_init()
        tool = AfcToolchanger(config)
        assert tool.type == "Toolchanger"

    def test_type_uses_config_value_when_provided(self):
        config = _make_config_for_init(values={"type": "CustomToolchanger"})
        tool = AfcToolchanger(config)
        assert tool.type == "CustomToolchanger"

    def test_registers_select_tool_command(self):
        config = _make_config_for_init()
        tool = AfcToolchanger(config)
        calls = tool.functions.register_commands.call_args_list
        names = [c.args[1] for c in calls]
        assert "AFC_SELECT_TOOL" in names

    def test_registers_unselect_tool_command(self):
        config = _make_config_for_init()
        tool = AfcToolchanger(config)
        calls = tool.functions.register_commands.call_args_list
        names = [c.args[1] for c in calls]
        assert "AFC_UNSELECT_TOOL" in names

    def test_the_tool_z_calibration_gets_no_macro_button(self):
        config = _make_config_for_init()
        config.get_printer()._afc.show_macros = True
        tool = AfcToolchanger(config)
        calls = [c for c in tool.functions.register_commands.call_args_list
                 if c.args[1] == "AFC_CALIBRATE_TOOL_Z"]
        assert [c.args for c in calls] == [
            (False, "AFC_CALIBRATE_TOOL_Z", tool.cmd_AFC_CALIBRATE_TOOL_Z,
             tool.cmd_AFC_CALIBRATE_TOOL_Z_help)]

    def test_registers_set_active_tool_command(self):
        tool = AfcToolchanger(_make_config_for_init())
        names = [c.args[1] for c in tool.functions.register_commands.call_args_list]
        assert names.count("AFC_SET_ACTIVE_TOOL") == 1

    def test_the_dock_path_calibration_belongs_to_the_unit(self):
        tool = AfcToolchanger(_make_config_for_init())
        assert tool.dock_path.unit is tool
        assert tool.dock_path.session is None

    def test_registers_set_toolhead_led_command(self):
        config = _make_config_for_init()
        tool = AfcToolchanger(config)
        calls = tool.functions.register_commands.call_args_list
        names = [c.args[1] for c in calls]
        assert "AFC_SET_TOOLHEAD_LED" in names


# ── load_config_prefix / load_config ────────────────────────────────────────

class TestLoadConfigPrefix:
    def test_default_backend_is_klipper_toolchanger(self):
        from extras.AFC_Toolchanger import load_config_prefix
        from extras.AFC_ktc import AfcKtc
        instance = load_config_prefix(_make_config_for_init())
        assert type(instance) is AfcKtc

    def test_ktc_backend_regardless_of_case(self):
        from extras.AFC_Toolchanger import load_config_prefix
        from extras.AFC_ktc import AfcKtc
        instance = load_config_prefix(_make_config_for_init(values={"backend": "KTC"}))
        assert type(instance) is AfcKtc

    def test_native_backend_is_the_base_class_regardless_of_case(self):
        from extras.AFC_Toolchanger import load_config_prefix
        instance = load_config_prefix(_make_config_for_init(values={"backend": "Native"}))
        assert type(instance) is AfcToolchanger

    def test_atc_backend_regardless_of_case(self):
        from extras.AFC_Toolchanger import load_config_prefix
        from extras.AFC_atc import AfcAtc
        instance = load_config_prefix(_make_config_for_init(values={"backend": "Atc"}))
        assert type(instance) is AfcAtc

    def test_invalid_backend_raises_listing_valid_options(self):
        from configparser import Error as ConfigError
        from extras.AFC_Toolchanger import load_config_prefix
        config = _make_config_for_init(values={"backend": "bogus"})
        with pytest.raises(ConfigError) as exc:
            load_config_prefix(config)
        assert str(exc.value) == ("[AFC_Toolchanger my_tc] invalid backend 'bogus', "
                                  "valid options: atc, ktc, native")

    @pytest.mark.parametrize("backend,module", [("atc", "AFC_atc"), ("ktc", "AFC_ktc")])
    def test_import_failure_names_the_module(self, monkeypatch, backend, module):
        from configparser import Error as ConfigError
        from extras.AFC_Toolchanger import load_config_prefix
        monkeypatch.setitem(sys.modules, f"extras.{module}", None)
        config = _make_config_for_init(values={"backend": backend})
        with pytest.raises(ConfigError) as exc:
            load_config_prefix(config)
        assert str(exc.value).startswith(f"Error trying to import {module}, "
                                         "please rerun install-afc.sh")


class TestLoadConfig:
    def test_returns_a_klipper_toolchanger_unit_by_default(self):
        from extras.AFC_Toolchanger import load_config
        from extras.AFC_ktc import AfcKtc
        instance = load_config(_make_config_for_init())
        assert type(instance) is AfcKtc

    def test_follows_the_backend_option(self):
        from extras.AFC_Toolchanger import load_config
        instance = load_config(_make_config_for_init(values={"backend": "native"}))
        assert type(instance) is AfcToolchanger


class TestAfcToolchangerNativeSwap:
    def test_afc_changes_tools_itself(self):
        assert AfcToolchanger.native_swap is True


class TestcmdAFCSelectTool:
    def test_dict_tool_name(self):
        tool = _make_toolchanger()
        tool.tool_swap = MagicMock()
        extruder = _make_extruder_for_toolchanger(tool)
        extruder1 = _make_extruder_for_toolchanger(tool, "e1", "extruder1")

        key_tool = "extruder"
        gcmd = _build_gcmd({"TOOL": key_tool})

        tool.cmd_AFC_SELECT_TOOL(gcmd)
        tool.tool_swap.assert_called_once_with(extruder.tc_lane, gcmd=gcmd,
                                               restore_axes="XYZ")
    
    def test_afc_extruder_tool_name(self):
        tool = _make_toolchanger()
        tool.tool_swap = MagicMock()
        extruder = _make_extruder_for_toolchanger(tool)
        extruder1 = _make_extruder_for_toolchanger(tool, "e1", "extruder1")
        
        key_tool = "e1"
        gcmd = _build_gcmd({"TOOL": key_tool})

        tool.cmd_AFC_SELECT_TOOL(gcmd)
        tool.tool_swap.assert_called_once_with(extruder1.tc_lane, gcmd=gcmd,
                                               restore_axes="XYZ")
    
    def test_failed_swap_raises(self):
        tool = _make_toolchanger()
        tool.tool_swap = MagicMock(return_value=False)
        _make_extruder_for_toolchanger(tool)
        gcmd = _build_gcmd({"TOOL": "extruder"})
        with pytest.raises(Exception):
            tool.cmd_AFC_SELECT_TOOL(gcmd)
        gcmd.error.assert_called_once_with("Tool change to extruder failed")

    def test_not_homed_stops_before_swapping(self):
        tool = _make_toolchanger()
        tool.tool_swap = MagicMock(return_value=True)
        tool.afc.function.check_homed.return_value = False
        _make_extruder_for_toolchanger(tool)
        gcmd = _build_gcmd({"TOOL": "extruder"})
        with pytest.raises(Exception):
            tool.cmd_AFC_SELECT_TOOL(gcmd)
        tool.afc.function.check_homed.assert_called_once_with(
            "Please home printer before changing tools", gcmd=gcmd)
        gcmd.error.assert_called_once_with("Printer is not homed")
        tool.tool_swap.assert_not_called()

    @pytest.mark.parametrize("custom_swap", [None, "MY_SWAP"])
    def test_a_running_calibration_refuses_before_homing(self, custom_swap):
        tool = _make_toolchanger()
        tool.tool_swap = MagicMock(return_value=True)
        tool.dock_path.session = MagicMock()
        extruder = _make_extruder_for_toolchanger(tool)
        extruder.custom_tool_swap = custom_swap
        gcmd = _build_gcmd({"TOOL": "extruder"})
        with pytest.raises(Exception):
            tool.cmd_AFC_SELECT_TOOL(gcmd)
        gcmd.error.assert_called_once_with("Tool change to extruder failed")
        assert tool.afc.error.AFC_error.call_count == 1
        tool.afc.function.check_homed.assert_not_called()
        tool.tool_swap.assert_not_called()

    def test_homed_printer_swaps(self):
        tool = _make_toolchanger()
        tool.tool_swap = MagicMock(return_value=True)
        tool.afc.function.check_homed.return_value = True
        extruder = _make_extruder_for_toolchanger(tool)
        gcmd = _build_gcmd({"TOOL": "extruder"})
        tool.cmd_AFC_SELECT_TOOL(gcmd)
        tool.tool_swap.assert_called_once_with(extruder.tc_lane, gcmd=gcmd,
                                               restore_axes="XYZ")

    def test_successful_swap_does_not_raise(self):
        tool = _make_toolchanger()
        tool.tool_swap = MagicMock(return_value=True)
        _make_extruder_for_toolchanger(tool)
        gcmd = _build_gcmd({"TOOL": "extruder"})
        tool.cmd_AFC_SELECT_TOOL(gcmd)
        gcmd.error.assert_not_called()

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
        assert any(f"Tool '{key_tool}' does not have a valid 'tc_lane' attribute." in m for m in error_msg)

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


# ── cmd_AFC_UNSELECT_TOOL ───────────────────────────────────────────────────

def _make_toolchanger_for_unselect(current_extruder=None, current_lane=None):
    tool = _make_toolchanger()
    tool.afc.function.get_current_extruder_obj.return_value = current_extruder
    tool.afc.function.get_current_lane_obj.return_value = current_lane
    tool.active_tool = current_extruder or MagicMock(t_command_restore_axis="XYZ",
                                                     gcode_z_offset=0.0)
    return tool


class TestCmdAFCUnselectTool:
    @pytest.mark.parametrize("custom_unselect", [None, "MY_UNSELECT"])
    def test_a_running_calibration_refuses_before_homing(self, custom_unselect):
        extruder = _make_extruder_obj()
        extruder.custom_unselect = custom_unselect
        extruder.status = State.IDLE
        tool = _make_toolchanger_for_unselect(current_extruder=extruder)
        tool.afc.current_state = State.IDLE
        tool.afc.run_script = MagicMock()
        tool.dock_path.session = MagicMock()
        gcmd = _build_gcmd()
        with pytest.raises(Exception):
            tool.cmd_AFC_UNSELECT_TOOL(gcmd)
        gcmd.error.assert_called_once_with("Unselecting the tool failed")
        assert tool.afc.error.AFC_error.call_count == 1
        tool.afc.function.check_homed.assert_not_called()
        tool.afc.run_script.assert_not_called()
        assert tool.active_tool is extruder
        assert (tool.afc.current_state, extruder.status) == (State.IDLE, State.IDLE)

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
        gcmd = _build_gcmd({"RESTORE_AXIS": ""})

        tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        assert call_order == ["script", "wait_moves", "handle_activate_extruder"]

    def test_waits_for_moves_before_activating_extruder_default_script(self):
        """Independent coverage of the falsy `custom_unselect` branch: the native
        dock that replaces the default UNSELECT_TOOL script must order the same way."""
        extruder = _make_extruder_obj()
        extruder.custom_unselect = None
        tool = _make_toolchanger_for_unselect(current_extruder=extruder)
        call_order = []
        tool._native_swap = MagicMock(
            side_effect=lambda *a, **k: call_order.append("script") or True)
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
            return True

        tool._native_swap = MagicMock(side_effect=_capture)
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
            return True

        tool._native_swap = MagicMock(side_effect=_capture)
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
        gcmd = _build_gcmd({"RESTORE_AXIS": ""})

        tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        tool.afc.gcode.run_script_from_command.assert_called_once_with("MY_CUSTOM_UNSELECT")
        info_msgs = [m for lvl, m in tool.logger.messages if lvl == "info"]
        assert any("MY_CUSTOM_UNSELECT" in m for m in info_msgs)

    def test_docks_natively_when_no_custom_unselect(self):
        """Covers the `current_extruder.custom_unselect` falsy half of the
        combined condition, with current_extruder itself still truthy."""
        extruder = _make_extruder_obj()
        extruder.custom_unselect = None
        tool = _make_toolchanger_for_unselect(current_extruder=extruder)
        tool._native_swap = MagicMock(return_value=True)
        gcmd = _build_gcmd({"RESTORE_AXIS": ""})

        tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        tool._native_swap.assert_called_once_with(None, gcmd, "")
        tool.afc.gcode.run_script_from_command.assert_not_called()

    def test_docks_natively_when_no_current_extruder(self):
        """Covers the `current_extruder` falsy half of the combined condition."""
        tool = _make_toolchanger_for_unselect(current_extruder=None)
        tool._native_swap = MagicMock(return_value=True)
        gcmd = _build_gcmd()

        tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        tool._native_swap.assert_called_once_with(None, gcmd, "XYZ")

    def test_custom_unselect_does_not_dock_natively(self):
        extruder = _make_extruder_obj()
        extruder.custom_unselect = "MY_CUSTOM_UNSELECT"
        tool = _make_toolchanger_for_unselect(current_extruder=extruder)
        tool._native_swap = MagicMock(return_value=True)

        tool.cmd_AFC_UNSELECT_TOOL(_build_gcmd())

        tool._native_swap.assert_not_called()

    def test_failed_dock_stops_and_idles_extruder(self):
        extruder = _make_extruder_obj()
        extruder.custom_unselect = None
        lane_obj = MagicMock()
        tool = _make_toolchanger_for_unselect(current_extruder=extruder, current_lane=lane_obj)
        tool._native_swap = MagicMock(return_value=False)
        gcmd = _build_gcmd()

        with pytest.raises(Exception):
            tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        gcmd.error.assert_called_once_with("Unselecting the tool failed")
        assert extruder.status == State.IDLE
        tool.afc.function.handle_activate_extruder.assert_not_called()
        tool.afc.spool.set_active_spool.assert_not_called()
        lane_obj.unit_obj.lane_tool_loaded_idle.assert_not_called()

    def test_failed_dock_without_error_state_returns_to_idle(self):
        tool = _make_toolchanger_for_unselect(current_extruder=None)
        tool._native_swap = MagicMock(return_value=False)
        with pytest.raises(Exception):
            tool.cmd_AFC_UNSELECT_TOOL(_build_gcmd())
        assert tool.afc.current_state == State.IDLE

    def test_failed_dock_keeps_error_state(self):
        tool = _make_toolchanger_for_unselect(current_extruder=None)

        def _fail(*_a):
            tool.afc.current_state = State.ERROR
            return False

        tool._native_swap = MagicMock(side_effect=_fail)
        with pytest.raises(Exception):
            tool.cmd_AFC_UNSELECT_TOOL(_build_gcmd())
        assert tool.afc.current_state == State.ERROR

    def test_not_homed_stops_before_docking(self):
        tool = _make_toolchanger_for_unselect(current_extruder=None)
        tool.afc.function.check_homed.return_value = False
        tool._native_swap = MagicMock(return_value=True)
        gcmd = _build_gcmd()
        with pytest.raises(Exception):
            tool.cmd_AFC_UNSELECT_TOOL(gcmd)
        tool.afc.function.check_homed.assert_called_once_with(
            "Please home printer before changing tools", gcmd=gcmd)
        gcmd.error.assert_called_once_with("Printer is not homed")
        tool._native_swap.assert_not_called()
        assert tool.afc.current_state != State.TOOL_DOCK

    def test_custom_unselect_clears_the_active_tool(self):
        extruder = _make_extruder_obj()
        extruder.custom_unselect = "MY_CUSTOM_UNSELECT"
        tool = _make_toolchanger_for_unselect(current_extruder=extruder)
        mounted = _make_native_tool(tool)
        tool.active_tool = mounted
        tool.transform.tool = mounted
        tool.cmd_AFC_UNSELECT_TOOL(_build_gcmd())
        assert tool.active_tool is None
        assert tool.transform.tool is None

    def test_failed_dock_without_current_extruder_still_stops(self):
        tool = _make_toolchanger_for_unselect(current_extruder=None)
        tool._native_swap = MagicMock(return_value=False)

        with pytest.raises(Exception):
            tool.cmd_AFC_UNSELECT_TOOL(_build_gcmd())

        tool.afc.function.handle_activate_extruder.assert_not_called()
        tool.afc.spool.set_active_spool.assert_not_called()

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


# ── tool_swap ────────────────────────────────────────────────────────────────

class TestRefuseDuringCalibration:
    def test_without_a_calibration_nothing_is_refused(self):
        tool = _make_toolchanger()
        assert tool.refuse_during_calibration(_build_gcmd()) is False
        tool.afc.error.AFC_error.assert_not_called()

    @pytest.mark.parametrize("printing", [True, False])
    def test_a_running_calibration_is_reported(self, printing):
        tool = _make_toolchanger()
        tool.function.in_print.return_value = printing
        tool.dock_path.session = MagicMock()
        gcmd = _build_gcmd()
        assert tool.refuse_during_calibration(gcmd) is True
        tool.afc.error.AFC_error.assert_called_once_with(
            "my_tc: a dock path calibration is running. Apply it or run AFC_DOCK_PATH_CANCEL "
            "before changing tools.", pause=printing, gcmd=gcmd)


def _make_toolchanger_for_tool_swap():
    # Real __init__ already wires self.function = self.afc.function (see
    # afcUnit.__init__), so both tool_swap()'s own current-extruder lookup
    # and _increase_unselect()'s resolve to the same mock without needing to
    # alias them by hand. self.afc.gcode_move is a bare MagicMock though, so
    # base_position/homing_position still need to be real (indexable) lists.
    # afcDeltaTime/afc_stats aren't part of MockAFC's defaults, so tool_swap()
    # needs them added explicitly. The native dock/pickup sequence has its own
    # test class, so it is stubbed out here.
    tool = _make_toolchanger()
    tool.afc.gcode_move.base_position = [0.0, 0.0, 0.0, 0.0]
    tool.afc.gcode_move.homing_position = [0.0, 0.0, 0.0, 0.0]
    tool.afc.afcDeltaTime = MagicMock()
    tool.afc.afc_stats = MagicMock()
    tool._native_swap = MagicMock(return_value=True)
    return tool


def _make_lane_for_tool_swap(extruder_name="extruder1"):
    lane = MagicMock()
    lane.extruder_obj = _make_extruder_obj(extruder_name)
    lane.extruder_obj.th_extruder_name = extruder_name
    lane.extruder_obj.custom_tool_swap = None
    return lane


class TestToolSwap:
    @pytest.mark.parametrize("custom_swap", [None, "MY_SWAP"])
    def test_a_running_calibration_refuses_native_and_custom_swaps(self, custom_swap):
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        tool._custom_swap = MagicMock()
        tool.dock_path.session = MagicMock()
        lane = _make_lane_for_tool_swap()
        lane.extruder_obj.custom_tool_swap = custom_swap
        assert tool.tool_swap(lane, gcmd=_build_gcmd()) is False
        assert tool.afc.error.AFC_error.call_count == 1
        tool._native_swap.assert_not_called()
        tool._custom_swap.assert_not_called()
        assert lane.extruder_obj.next_pickup is False
        assert lane.extruder_obj.status == State.IDLE
        assert tool.afc.current_state == State.IDLE

    def test_lane_extruder_status_pickup_and_next_pickup_during_swap(self):
        """lane.extruder_obj.status is TOOL_PICKUP and next_pickup is True
        while the dock/pickup sequence runs."""
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        lane = _make_lane_for_tool_swap()
        captured = {}

        def _capture(*_a, **_k):
            captured["status"] = lane.extruder_obj.status
            captured["next_pickup"] = lane.extruder_obj.next_pickup
            return True

        tool._native_swap.side_effect = _capture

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

    def test_current_state_is_tool_swap_during_swap(self):
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        lane = _make_lane_for_tool_swap()
        captured = {}

        def _capture(*_a, **_k):
            captured["state"] = tool.afc.current_state
            return True

        tool._native_swap.side_effect = _capture

        tool.tool_swap(lane, gcmd=_build_gcmd())

        assert captured["state"] == State.TOOL_SWAP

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
            return True

        tool._native_swap.side_effect = _capture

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

    def test_native_swap_used_when_no_custom_tool_swap(self):
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        lane = _make_lane_for_tool_swap()
        gcmd = _build_gcmd()

        tool.tool_swap(lane, gcmd=gcmd)

        tool._native_swap.assert_called_once_with(lane, gcmd, "XYZ")
        tool.afc.gcode.run_script_from_command.assert_not_called()

    def test_custom_tool_swap_used_when_defined(self):
        """Covers the `lane.extruder_obj.custom_tool_swap` truthy branch:
        the custom macro is run instead of the native sequence, and logged."""
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        lane = _make_lane_for_tool_swap()
        lane.extruder_obj.custom_tool_swap = "MY_CUSTOM_SWAP"

        tool.tool_swap(lane, gcmd=_build_gcmd())

        tool._native_swap.assert_not_called()
        tool.afc.gcode.run_script_from_command.assert_called_once_with("MY_CUSTOM_SWAP")
        info_msgs = [m for lvl, m in tool.logger.messages if lvl == "info"]
        assert info_msgs == ["Running custom select: MY_CUSTOM_SWAP"]

    def test_returns_true_when_swap_finishes(self):
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None

        assert tool.tool_swap(_make_lane_for_tool_swap(), gcmd=_build_gcmd()) is True

    def test_custom_swap_returns_true(self):
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        lane = _make_lane_for_tool_swap()
        lane.extruder_obj.custom_tool_swap = "MY_CUSTOM_SWAP"

        assert tool.tool_swap(lane, gcmd=_build_gcmd()) is True

    def test_failed_swap_returns_false_and_skips_finish_steps(self):
        tool = _make_toolchanger_for_tool_swap()
        current_extruder = _make_extruder_obj("extruder0")
        tool.function.get_current_extruder_obj.return_value = current_extruder
        tool._native_swap.return_value = False
        lane = _make_lane_for_tool_swap()
        tool.afc.current_state = State.ERROR

        result = tool.tool_swap(lane, gcmd=_build_gcmd())

        assert result is False
        tool.afc.function.handle_activate_extruder.assert_not_called()
        tool.afc.toolhead.wait_moves.assert_not_called()
        lane.extruder_obj.estats.tool_selected.increase_count.assert_not_called()
        tool.afc.afcDeltaTime.log_with_time.assert_called_once_with("Performing tool swap")

    def test_failed_swap_resets_statuses_but_keeps_error_state(self):
        tool = _make_toolchanger_for_tool_swap()
        current_extruder = _make_extruder_obj("extruder0")
        tool.function.get_current_extruder_obj.return_value = current_extruder

        def _fail(*_a):
            # AFC_error puts AFC into the error state
            tool.afc.current_state = State.ERROR
            return False

        tool._native_swap.side_effect = _fail
        lane = _make_lane_for_tool_swap()

        tool.tool_swap(lane, gcmd=_build_gcmd())

        assert lane.extruder_obj.next_pickup is False
        assert lane.extruder_obj.status == State.IDLE
        assert current_extruder.status == State.IDLE
        assert tool.afc.current_state == State.ERROR

    def test_failed_swap_without_error_state_returns_to_idle(self):
        tool = _make_toolchanger_for_tool_swap()
        tool._native_swap.return_value = False
        tool.tool_swap(_make_lane_for_tool_swap(), gcmd=_build_gcmd())
        assert tool.afc.current_state == State.IDLE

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

    def test_handles_activation_after_swap(self):
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        lane = _make_lane_for_tool_swap()
        gcmd = _build_gcmd()

        tool.tool_swap(lane, gcmd=gcmd)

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

    def test_base_and_homing_position_copied_after_swap(self):
        """base_position/homing_position are copied (not aliased) from gcode_move."""
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        tool.afc.gcode_move.base_position = [1.0, 2.0, 3.0, 4.0]
        tool.afc.gcode_move.homing_position = [0.5, 0.5, 0.5, 0.5]
        lane = _make_lane_for_tool_swap()

        tool.tool_swap(lane, gcmd=_build_gcmd())

        assert tool.afc.base_position == [1.0, 2.0, 3.0, 4.0]
        assert tool.afc.homing_position == [0.5, 0.5, 0.5, 0.5]
        assert tool.afc.base_position is not tool.afc.gcode_move.base_position
        assert tool.afc.homing_position is not tool.afc.gcode_move.homing_position

    def test_native_swap_leaves_saved_gcode_position_untouched(self):
        """The native sequence restores base_position itself, so the saved
        position does not need to be shifted around it."""
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        tool.afc.last_gcode_position = [10.0, 20.0, 5.0, 100.0]
        tool.afc.gcode_move.base_position = [1.0, 2.0, 3.0, 4.0]
        lane = _make_lane_for_tool_swap()

        tool.tool_swap(lane, gcmd=_build_gcmd())

        assert tool.afc.last_gcode_position == [10.0, 20.0, 5.0, 100.0]


class TestCustomSwap:
    def test_runs_custom_macro_and_activates_toolhead_extruder(self):
        tool = _make_toolchanger_for_tool_swap()
        lane = _make_lane_for_tool_swap()
        lane.extruder_obj.custom_tool_swap = "MY_CUSTOM_SWAP"

        tool._custom_swap(lane, _build_gcmd())

        tool.afc.gcode.run_script_from_command.assert_called_once_with("MY_CUSTOM_SWAP")
        lane.activate_toolhead_extruder.assert_called_once_with()

    def test_saved_position_shifted_by_base_position_around_macro(self):
        """A macro that changes base_position leaves the saved gcode position at the
        same spot relative to the new base position."""
        tool = _make_toolchanger_for_tool_swap()
        tool.afc.last_gcode_position = [10.0, 20.0, 5.0, 100.0]
        tool.afc.gcode_move.base_position = [1.0, 2.0, 3.0, 4.0]
        lane = _make_lane_for_tool_swap()
        lane.extruder_obj.custom_tool_swap = "MY_CUSTOM_SWAP"
        seen = {}

        def _macro(script):
            seen["during"] = list(tool.afc.last_gcode_position)
            tool.afc.gcode_move.base_position = [1.5, 2.5, 3.5, 4.0]

        tool.afc.gcode.run_script_from_command = MagicMock(side_effect=_macro)

        tool._custom_swap(lane, _build_gcmd())

        assert seen["during"] == [9.0, 18.0, 2.0, 100.0]
        assert tool.afc.last_gcode_position == [10.5, 20.5, 5.5, 100.0]

    def test_tracks_the_tool_the_macro_mounted(self):
        tool = _make_toolchanger_for_tool_swap()
        previous = _make_native_tool(tool, "e0", "extruder", 0)
        tool.active_tool = previous
        tool.transform.tool = previous
        lane = _make_lane_for_tool_swap()
        lane.extruder_obj.custom_tool_swap = "MY_CUSTOM_SWAP"
        tool._custom_swap(lane, _build_gcmd())
        assert tool.active_tool is lane.extruder_obj
        assert tool.transform.tool is lane.extruder_obj

    def test_logs_macro_name(self):
        tool = _make_toolchanger_for_tool_swap()
        lane = _make_lane_for_tool_swap()
        lane.extruder_obj.custom_tool_swap = "MY_CUSTOM_SWAP"

        tool._custom_swap(lane, _build_gcmd())

        assert tool.logger.messages == [("info", "Running custom select: MY_CUSTOM_SWAP")]


class TestEnsureHomed:
    def test_homed_printer_does_not_raise(self):
        tool = _make_toolchanger()
        tool.afc.function.check_homed.return_value = True
        gcmd = _build_gcmd()
        tool._ensure_homed(gcmd)
        tool.afc.function.check_homed.assert_called_once_with(
            "Please home printer before changing tools", gcmd=gcmd)
        gcmd.error.assert_not_called()

    def test_printer_that_cannot_be_homed_raises(self):
        tool = _make_toolchanger()
        tool.afc.function.check_homed.return_value = False
        gcmd = _build_gcmd()
        with pytest.raises(Exception):
            tool._ensure_homed(gcmd)
        gcmd.error.assert_called_once_with("Printer is not homed")


class TestSetTransformTool:
    def test_applies_the_tool_and_resets_the_last_position(self):
        tool = _make_toolchanger()
        ext = _make_native_tool(tool, offsets=(1.0, 2.0, 3.0))
        tool._set_transform_tool(ext)
        assert tool.transform.tool is ext
        tool.gcode_move.reset_last_position.assert_called_once_with()

    def test_none_removes_the_offsets(self):
        tool = _make_toolchanger()
        tool.transform.tool = _make_native_tool(tool)
        tool._set_transform_tool(None)
        assert tool.transform.tool is None
        tool.gcode_move.reset_last_position.assert_called_once_with()


class TestRunCustomMacro:
    def _setup(self):
        tool = _make_toolchanger()
        mounted = _make_native_tool(tool, "e0", "extruder", 0, (1.0, 2.0, 3.0))
        tool.active_tool = mounted
        tool.transform.tool = mounted
        return tool, mounted

    def test_macro_runs_without_offsets_and_with_swapping_set(self):
        tool, mounted = self._setup()
        seen = {}

        def _macro(script):
            seen["script"] = script
            seen["transform"] = tool.transform.tool
            seen["swapping"] = tool.swapping
            seen["resets"] = tool.gcode_move.reset_last_position.call_count

        tool.afc.gcode.run_script_from_command = MagicMock(side_effect=_macro)
        new = _make_native_tool(tool, "e1", "extruder1", 1)
        tool._run_custom_macro("MY_MACRO", new, None, _build_gcmd())
        assert seen == {"script": "MY_MACRO", "transform": None, "swapping": True,
                        "resets": 1}

    def test_the_new_tool_is_tracked_and_swapping_cleared_afterwards(self):
        tool, mounted = self._setup()
        new = _make_native_tool(tool, "e1", "extruder1", 1)
        tool._run_custom_macro("MY_MACRO", new, None, _build_gcmd())
        assert tool.swapping is False
        assert tool.active_tool is new
        assert tool.transform.tool is new

    def test_none_tool_docks_without_activating_an_extruder(self):
        tool, mounted = self._setup()
        tool._run_custom_macro("MY_UNSELECT", None, None, _build_gcmd())
        assert tool.swapping is False
        assert tool.active_tool is None
        assert tool.transform.tool is None

    def test_lane_extruder_is_activated_after_the_macro(self):
        tool, mounted = self._setup()
        lane = MagicMock()
        order = []
        tool.afc.gcode.run_script_from_command = MagicMock(
            side_effect=lambda script: order.append("macro"))
        lane.activate_toolhead_extruder.side_effect = lambda: order.append("activate")
        tool._run_custom_macro("MY_MACRO", mounted, lane, _build_gcmd())
        assert order == ["macro", "activate"]

    def test_no_lane_activates_nothing(self):
        tool, mounted = self._setup()
        lane = MagicMock()
        tool._run_custom_macro("MY_MACRO", mounted, None, _build_gcmd())
        lane.activate_toolhead_extruder.assert_not_called()

    def test_a_failing_macro_restores_the_offsets_and_clears_swapping(self):
        tool, mounted = self._setup()
        tool.afc.gcode.run_script_from_command = MagicMock(side_effect=ValueError("boom"))
        new = _make_native_tool(tool, "e1", "extruder1", 1)
        with pytest.raises(ValueError):
            tool._run_custom_macro("MY_MACRO", new, None, _build_gcmd())
        assert tool.swapping is False
        assert tool.active_tool is mounted
        assert tool.transform.tool is mounted
        assert tool.gcode_move.reset_last_position.call_count == 2

    def _failing_macro_setup(self, detected_state_of_new, detected_state_of_old):
        tool = _make_toolchanger()
        old = _make_native_tool(tool, "e0", "extruder", 0, (1.0, 2.0, 3.0),
                                detect_state=detected_state_of_old)
        new = _make_native_tool(tool, "e1", "extruder1", 1, (4.0, 5.0, 6.0),
                                detect_state=detected_state_of_new)
        tool.active_tool = old
        tool.transform.tool = old
        tool.has_detection = True
        tool.afc.gcode.run_script_from_command = MagicMock(side_effect=ValueError("boom"))
        return tool, old, new

    def test_a_failing_macro_adopts_the_tool_detection_sees(self):
        tool, old, new = self._failing_macro_setup(DETECT_PRESENT, DETECT_ABSENT)
        with pytest.raises(ValueError):
            tool._run_custom_macro("MY_MACRO", new, None, _build_gcmd())
        assert tool.swapping is False
        assert tool.active_tool is new
        assert tool.transform.tool is new
        assert tool.detected_tool is new

    def test_a_failing_macro_keeps_the_tool_detection_still_sees(self):
        tool, old, new = self._failing_macro_setup(DETECT_ABSENT, DETECT_PRESENT)
        with pytest.raises(ValueError):
            tool._run_custom_macro("MY_MACRO", new, None, _build_gcmd())
        assert tool.active_tool is old
        assert tool.transform.tool is old

    def test_a_failing_macro_clears_the_tool_when_detection_sees_none(self):
        tool, old, new = self._failing_macro_setup(DETECT_ABSENT, DETECT_ABSENT)
        with pytest.raises(ValueError):
            tool._run_custom_macro("MY_MACRO", new, None, _build_gcmd())
        assert tool.active_tool is None
        assert tool.transform.tool is None

    def test_a_failing_macro_without_detection_keeps_the_active_tool(self):
        tool, old, new = self._failing_macro_setup(DETECT_PRESENT, DETECT_ABSENT)
        tool.has_detection = False
        with pytest.raises(ValueError):
            tool._run_custom_macro("MY_MACRO", new, None, _build_gcmd())
        assert tool.active_tool is old
        assert tool.transform.tool is old

    def test_a_failing_lane_activation_restores_the_offsets(self):
        tool, mounted = self._setup()
        lane = MagicMock()
        lane.activate_toolhead_extruder.side_effect = ValueError("boom")
        with pytest.raises(ValueError):
            tool._run_custom_macro("MY_MACRO", mounted, lane, _build_gcmd())
        assert tool.swapping is False
        assert tool.transform.tool is mounted

    def test_pin_changes_do_not_move_the_tool_while_the_macro_runs(self):
        tool, mounted = self._setup()
        other = _make_native_tool(tool, "e1", "extruder1", 1, detect_state=DETECT_PRESENT)
        seen = {}

        def _macro(script):
            tool.detected_tool = other
            tool._adopt_detected_tool()
            seen["active"] = tool.active_tool

        tool.afc.gcode.run_script_from_command = MagicMock(side_effect=_macro)
        tool._run_custom_macro("MY_MACRO", mounted, None, _build_gcmd())
        assert seen["active"] is mounted


class TestTrackTool:
    def test_follows_the_tool_a_custom_macro_mounted(self):
        tool = _make_toolchanger()
        new = _make_native_tool(tool, "e1", "extruder1", 1, (1.0, 2.0, 3.0))
        tool._transfer_fan = MagicMock()
        gcmd = _build_gcmd()
        tool._track_tool(new, gcmd)
        assert tool.active_tool is new
        assert tool.transform.tool is new
        tool.gcode_move.reset_last_position.assert_called_once_with()
        tool._transfer_fan.assert_called_once_with(new, gcmd)

    def test_none_clears_the_active_tool(self):
        tool = _make_toolchanger()
        old = _make_native_tool(tool)
        tool.active_tool = old
        tool.transform.tool = old
        tool._track_tool(None, _build_gcmd())
        assert tool.active_tool is None
        assert tool.transform.tool is None


# native toolchanger helpers

TEMPLATE_NAMES = ("pickup_gcode", "dropoff_gcode", "before_change_gcode", "after_change_gcode")


def _make_native_tool(toolchanger, name="e0", th_name="extruder", number=0,
                      offsets=(0.0, 0.0, 0.0), detect_state=DETECT_UNAVAILABLE):
    """AFC_extruder stand-in that belongs to `toolchanger`, with templates that render
    to '<template>:<name>' so the exact script sequence can be asserted."""
    ext = MagicMock()
    ext.name = name
    ext.th_extruder_name = th_name
    ext.tool_number = number
    ext.gcode_x_offset, ext.gcode_y_offset, ext.gcode_z_offset = offsets
    ext.detect_state = detect_state
    ext.custom_tool_swap = None
    ext.t_command_restore_axis = "XYZ"
    ext.uses_native_swap.return_value = True
    ext.tc_unit_obj = toolchanger
    ext.tool = None
    ext.get_tool_status.return_value = {"name": name, "tool_number": number}
    for template_name in TEMPLATE_NAMES:
        template = MagicMock()
        template.render.return_value = f"{template_name}:{name}"
        setattr(ext, template_name, template)
    toolchanger.afc.tools[th_name] = ext
    return ext


def _make_lane_for(ext):
    lane = MagicMock()
    lane.extruder_obj = ext
    return lane


def _make_native_toolchanger(position=(10.0, 20.0, 5.0, 0.0), origin=(0.0, 0.0, 0.2, 0.0)):
    tool = _make_toolchanger()
    tool.gcode_move.get_status.return_value = {"gcode_position": list(position),
                                               "position": list(position),
                                               "homing_origin": list(origin)}
    tool.gcode_macro.create_template_context.return_value = {"printer": "ctx"}
    tool.function.in_print.return_value = False
    tool.restore_gcode = MagicMock()
    tool.restore_gcode.render.side_effect = (
        lambda ctx: f"restore_gcode:{ctx['tool']['name'] if ctx['tool'] else None}")
    return tool


def _record_events(tool, lane=None):
    """Record scripts, transform tool and other side effects in the order they happen."""
    events = []

    def _script(script):
        events.append((script, tool.transform.tool, tool.active_tool))

    tool.afc.gcode.run_script_from_command = MagicMock(side_effect=_script)
    tool.gcode_move.reset_last_position.side_effect = lambda: events.append("reset_last_position")
    if lane is not None:
        lane.activate_toolhead_extruder.side_effect = lambda: events.append("activate")
    return events


# AFCToolGcodeTransform

def _make_transform(tool=None, position=None):
    transform = AFCToolGcodeTransform()
    transform.next_transform = MagicMock()
    transform.tool = tool
    if position is not None:
        transform.next_transform.get_position.return_value = list(position)
    return transform


def _offset_tool(x, y, z):
    tool = MagicMock()
    tool.gcode_x_offset, tool.gcode_y_offset, tool.gcode_z_offset = x, y, z
    return tool


class TestAFCToolGcodeTransform:
    def test_starts_without_tool_or_next_transform(self):
        transform = AFCToolGcodeTransform()
        assert transform.tool is None
        assert transform.next_transform is None


class TestAFCToolGcodeTransformMove:
    def test_no_tool_passes_move_unchanged(self):
        transform = _make_transform()
        transform.move([1.0, 2.0, 3.0, 4.0], 50.0)
        transform.next_transform.move.assert_called_once_with([1.0, 2.0, 3.0, 4.0], 50.0)

    def test_tool_offsets_added_to_xyz_only(self):
        transform = _make_transform(_offset_tool(0.5, -1.5, 0.25))
        transform.move([10.0, 20.0, 30.0, 7.0], 50.0)
        transform.next_transform.move.assert_called_once_with([10.5, 18.5, 30.25, 7.0], 50.0)

    def test_caller_position_list_is_not_modified(self):
        transform = _make_transform(_offset_tool(1.0, 1.0, 1.0))
        newpos = [10.0, 20.0, 30.0, 7.0]
        transform.move(newpos, 50.0)
        assert newpos == [10.0, 20.0, 30.0, 7.0]


class TestAFCToolGcodeTransformGetPosition:
    def test_no_tool_returns_position_unchanged(self):
        transform = _make_transform(position=(10.5, 18.5, 30.25, 7.0))
        assert transform.get_position() == [10.5, 18.5, 30.25, 7.0]

    def test_tool_offsets_taken_back_out(self):
        transform = _make_transform(_offset_tool(0.5, -1.5, 0.25),
                                    position=(10.5, 18.5, 30.25, 7.0))
        assert transform.get_position() == [10.0, 20.0, 30.0, 7.0]

    def test_same_gcode_position_lands_at_each_tools_own_offset(self):
        """Two tools with different offsets: the same gcode position moves the toolhead to
        a different spot for each, and reading the position back gives the gcode position."""
        gcode_position = [50.0, 60.0, 10.0, 0.0]
        landed = {}
        for name, tool in (("a", _offset_tool(0.0, 0.0, 0.0)),
                           ("b", _offset_tool(1.2, -0.7, 0.3))):
            transform = _make_transform(tool)
            transform.move(list(gcode_position), 100.0)
            landed[name] = transform.next_transform.move.call_args.args[0]
            transform.next_transform.get_position.return_value = landed[name]
            assert transform.get_position() == pytest.approx(gcode_position)
        assert landed["a"] == [50.0, 60.0, 10.0, 0.0]
        assert landed["b"] == pytest.approx([51.2, 59.3, 10.3, 0.0])


# __init__ (native toolchanger additions)

class TestAfcToolchangerInitNative:
    def test_registers_verify_tool_detected_command(self):
        tool = _make_toolchanger()
        names = [c.args[1] for c in tool.functions.register_commands.call_args_list]
        assert "AFC_VERIFY_TOOL_DETECTED" in names

    def test_loads_template_gcode_move_and_rounded_path_objects(self):
        tool = _make_toolchanger()
        objects = tool.printer._objects
        assert tool.gcode_macro is objects["gcode_macro"]
        assert tool.gcode_move is objects["gcode_move"]
        assert "AFC_rounded_path" in objects

    def test_starts_with_no_tool_selected_or_detected(self):
        tool = _make_toolchanger()
        assert tool.active_tool is None
        assert tool.detected_tool is None
        assert tool.has_detection is False
        assert isinstance(tool.transform, AFCToolGcodeTransform)
        assert tool.transform.tool is None


# handle_connect

class TestHandleConnect:
    def test_raises_when_klipper_toolchanger_is_loaded(self):
        tool = _make_toolchanger()
        tool.printer._objects["toolchanger"] = MagicMock()
        with pytest.raises(configparser.Error) as exc_info:
            tool.handle_connect()
        assert str(exc_info.value) == (
            "[toolchanger] from klipper-toolchanger is loaded together with "
            "[AFC_Toolchanger my_tc] with backend: native. This backend changes tools "
            "itself, remove the klipper-toolchanger sections or set backend: ktc to keep using "
            "klipper-toolchanger.")

    def test_no_error_without_klipper_toolchanger(self):
        tool = _make_toolchanger()
        tool.handle_connect()
        assert tool.afc.units["my_tc"] is tool


# handle_ready

class TestHandleReady:
    def test_no_tools_installs_nothing(self):
        tool = _make_toolchanger()
        tool.handle_ready()
        tool.gcode_move.set_move_transform.assert_not_called()
        assert tool.has_detection is False
        assert tool.active_tool is None

    def test_native_tools_install_transform_chained_to_existing_one(self):
        tool = _make_toolchanger()
        _make_native_tool(tool)
        previous = object()
        tool.gcode_move.set_move_transform.return_value = previous
        tool.handle_ready()
        tool.gcode_move.set_move_transform.assert_called_once_with(tool.transform, force=True)
        assert tool.transform.next_transform is previous

    def test_custom_swap_tools_do_not_install_transform(self):
        tool = _make_toolchanger()
        ext = _make_native_tool(tool)
        ext.uses_native_swap.return_value = False
        tool.handle_ready()
        tool.gcode_move.set_move_transform.assert_not_called()

    def test_one_native_tool_among_custom_ones_installs_transform(self):
        tool = _make_toolchanger()
        custom = _make_native_tool(tool, "e0", "extruder", 0)
        custom.uses_native_swap.return_value = False
        _make_native_tool(tool, "e1", "extruder1", 1)
        tool.handle_ready()
        tool.gcode_move.set_move_transform.assert_called_once()

    def test_tools_of_other_units_are_ignored(self):
        tool = _make_toolchanger()
        other = _make_native_tool(tool)
        other.tc_unit_obj = MagicMock()
        tool.handle_ready()
        tool.gcode_move.set_move_transform.assert_not_called()

    def test_without_detection_pins_no_tool_is_active(self):
        tool = _make_toolchanger()
        _make_native_tool(tool, "e0", "extruder", 0)
        _make_native_tool(tool, "e1", "extruder1", 1)
        tool.handle_ready()
        assert tool.has_detection is False
        assert tool.active_tool is None
        assert tool.transform.tool is None

    def test_detected_tool_becomes_active_with_its_offsets(self):
        tool = _make_toolchanger()
        _make_native_tool(tool, "e0", "extruder", 0, detect_state=DETECT_ABSENT)
        mounted = _make_native_tool(tool, "e1", "extruder1", 1, detect_state=DETECT_PRESENT)
        tool.handle_ready()
        assert tool.has_detection is True
        assert tool.detected_tool is mounted
        assert tool.active_tool is mounted
        assert tool.transform.tool is mounted

    def test_all_tools_absent_leaves_no_active_tool(self):
        tool = _make_toolchanger()
        _make_native_tool(tool, "e0", "extruder", 0, detect_state=DETECT_ABSENT)
        _make_native_tool(tool, "e1", "extruder1", 1, detect_state=DETECT_ABSENT)
        tool.handle_ready()
        assert tool.has_detection is True
        assert tool.active_tool is None
        assert tool.transform.tool is None

    def test_some_tools_missing_detection_pin_raises(self):
        tool = _make_toolchanger()
        _make_native_tool(tool, "e0", "extruder", 0, detect_state=DETECT_PRESENT)
        _make_native_tool(tool, "e1", "extruder1", 1)
        with pytest.raises(configparser.Error) as exc_info:
            tool.handle_ready()
        assert str(exc_info.value) == (
            "[AFC_Toolchanger my_tc] some tools have a detection_pin and some do not. "
            "Either every tool needs a detection_pin or none.")

    def test_a_tool_with_a_klipper_toolchanger_tool_raises(self):
        tool = _make_toolchanger()
        ext = _make_native_tool(tool, "e1", "extruder1", 1)
        ext.name = "extruder1"
        ext.tool = "tool T1"
        with pytest.raises(configparser.Error) as exc_info:
            tool.handle_ready()
        assert str(exc_info.value) == (
            "[AFC_extruder extruder1] has a klipper-toolchanger 'tool' but "
            "[AFC_Toolchanger my_tc] does not use klipper-toolchanger. Remove the option, or "
            "set backend: ktc to keep using klipper-toolchanger.")
        assert tool.active_tool is None

    def test_lanes_without_an_extruder_are_sorted_naturally_by_name(self):
        tool = _make_toolchanger()
        lane2, lane10, lane1 = MagicMock(), MagicMock(), MagicMock()
        for lane in (lane2, lane10, lane1):
            lane.extruder_obj = None
        tool.lanes = {"lane10": lane10, "lane2": lane2, "lane1": lane1}
        tool.handle_ready()
        assert list(tool.lanes) == ["lane1", "lane2", "lane10"]

    def test_the_first_tool_stays_first_even_though_its_name_has_no_digits(self):
        tool = _make_toolchanger()
        tool.lanes = {name: _make_tool_lane(number) for name, number in
                      (("extruder1", 1), ("extruder", 0), ("extruder2", 2))}
        tool.handle_ready()
        assert list(tool.lanes) == ["extruder", "extruder1", "extruder2"]


def _make_tool_lane(number):
    """Lane of a tool, as far as the ordering of lanes is concerned."""
    lane = MagicMock()
    lane.extruder_obj.tool_number = number
    return lane


class TestSortLanesByTool:
    def _sorted(self, lanes):
        from extras.AFC_Toolchanger import sort_lanes_by_tool
        return list(sort_lanes_by_tool(dict(lanes)))

    def test_it_returns_a_new_dict_and_leaves_the_input_alone(self):
        from extras.AFC_Toolchanger import sort_lanes_by_tool
        lanes = {"extruder1": _make_tool_lane(1), "extruder": _make_tool_lane(0)}
        result = sort_lanes_by_tool(lanes)
        assert list(lanes) == ["extruder1", "extruder"]
        assert list(result) == ["extruder", "extruder1"]
        assert result["extruder"] is lanes["extruder"]

    def test_tool_zero_comes_first_although_its_name_has_no_digits(self):
        order = self._sorted([("extruder1", _make_tool_lane(1)), ("extruder", _make_tool_lane(0))])
        assert order == ["extruder", "extruder1"]

    def test_tool_ten_comes_after_tool_nine(self):
        lanes = [("extruder10", _make_tool_lane(10)), ("extruder9", _make_tool_lane(9)),
                 ("extruder", _make_tool_lane(0)), ("extruder2", _make_tool_lane(2))]
        assert self._sorted(lanes) == ["extruder", "extruder2", "extruder9", "extruder10"]

    def test_the_order_follows_the_tool_number_not_the_name(self):
        lanes = [("a_tool", _make_tool_lane(2)), ("z_tool", _make_tool_lane(1))]
        assert self._sorted(lanes) == ["z_tool", "a_tool"]

    def test_a_lane_without_an_extruder_goes_after_every_tool(self):
        lane = MagicMock()
        lane.extruder_obj = None
        lanes = [("extruder1", _make_tool_lane(1)), ("spare", lane),
                 ("extruder", _make_tool_lane(0))]
        assert self._sorted(lanes) == ["extruder", "extruder1", "spare"]

    def test_lanes_with_the_same_tool_number_are_ordered_naturally_by_name(self):
        lanes = [("lane10", _make_tool_lane(0)), ("lane2", _make_tool_lane(0)),
                 ("lane1", _make_tool_lane(0))]
        assert self._sorted(lanes) == ["lane1", "lane2", "lane10"]

    def test_no_lanes_is_fine(self):
        assert self._sorted([]) == []


class TestSortLanesByToolMethod:
    def test_the_unit_keeps_its_lanes_in_tool_order(self):
        tool = _make_toolchanger()
        tool.lanes = {"extruder1": _make_tool_lane(1), "extruder": _make_tool_lane(0)}
        tool._sort_lanes_by_tool()
        assert list(tool.lanes) == ["extruder", "extruder1"]


# _unit_tools / detection

class TestUnitTools:
    def test_only_tools_of_this_unit(self):
        tool = _make_toolchanger()
        mine = _make_native_tool(tool, "e0", "extruder", 0)
        other = _make_native_tool(tool, "e1", "extruder1", 1)
        other.tc_unit_obj = MagicMock()
        assert tool._unit_tools() == [mine]

    def test_empty_when_no_tools(self):
        assert _make_toolchanger()._unit_tools() == []


class TestUpdateDetectedTool:
    def test_single_mounted_tool_is_detected(self):
        tool = _make_toolchanger()
        _make_native_tool(tool, "e0", "extruder", 0, detect_state=DETECT_ABSENT)
        mounted = _make_native_tool(tool, "e1", "extruder1", 1, detect_state=DETECT_PRESENT)
        tool._update_detected_tool()
        assert tool.detected_tool is mounted

    def test_no_mounted_tool_means_none(self):
        tool = _make_toolchanger()
        _make_native_tool(tool, detect_state=DETECT_ABSENT)
        tool.detected_tool = MagicMock()
        tool._update_detected_tool()
        assert tool.detected_tool is None

    def test_several_mounted_tools_mean_none(self):
        tool = _make_toolchanger()
        _make_native_tool(tool, "e0", "extruder", 0, detect_state=DETECT_PRESENT)
        _make_native_tool(tool, "e1", "extruder1", 1, detect_state=DETECT_PRESENT)
        tool.detected_tool = MagicMock()
        tool._update_detected_tool()
        assert tool.detected_tool is None


class TestSetActiveTool:
    def test_sets_the_active_tool(self):
        tool = _make_toolchanger()
        ext = _make_native_tool(tool)
        tool._set_active_tool(ext)
        assert tool.active_tool is ext

    def test_none_clears_the_active_tool(self):
        tool = _make_toolchanger()
        tool.active_tool = _make_native_tool(tool)
        tool._set_active_tool(None)
        assert tool.active_tool is None


class TestMountedToolName:
    def test_names_the_active_tool(self):
        tool = _make_toolchanger()
        tool.active_tool = _make_native_tool(tool, "e1", "extruder1", 1)
        assert tool.mounted_tool_name() == "e1"

    def test_no_active_tool_has_no_name(self):
        tool = _make_toolchanger()
        tool.active_tool = None
        assert tool.mounted_tool_name() is None


class TestAdoptTool:
    def test_tool_becomes_active_and_gets_the_transform(self):
        tool = _make_toolchanger()
        ext = _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan")
        tool._adopt_tool(ext)
        assert tool.active_tool is ext
        assert tool.transform.tool is ext

    def test_tool_with_a_fan_takes_over_the_fan(self):
        tool = _make_toolchanger()
        ext = _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan")
        tool.pending_fan_speed = 0.5
        tool._adopt_tool(ext)
        assert tool.fan_tool is ext
        assert tool.pending_fan_speed is None

    def test_tool_without_a_fan_leaves_the_fan_state_alone(self):
        tool = _make_toolchanger()
        ext = _make_fan_tool(tool, "e1", "extruder1", 1, None)
        tool.pending_fan_speed = 0.5
        tool._adopt_tool(ext)
        assert tool.active_tool is ext
        assert tool.fan_tool is None
        assert tool.pending_fan_speed == 0.5

    def test_tool_is_set_through_set_active_tool(self):
        tool = _make_toolchanger()
        ext = _make_fan_tool(tool, "e1", "extruder1", 1, None)
        tool._set_active_tool = MagicMock()
        tool._adopt_tool(ext)
        tool._set_active_tool.assert_called_once_with(ext)

    def test_no_tool_clears_the_active_tool_and_the_transform(self):
        tool = _make_toolchanger()
        ext = _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan")
        tool._adopt_tool(ext)
        tool.gcode_move.reset_last_position.reset_mock()
        tool.pending_fan_speed = 0.5
        tool._adopt_tool(None)
        assert tool.active_tool is None
        assert tool.transform.tool is None
        tool.gcode_move.reset_last_position.assert_called_once_with()
        assert tool.fan_tool is ext
        assert tool.pending_fan_speed == 0.5


class TestActivateMountedTool:
    def _setup(self):
        tool = _make_toolchanger()
        order = []
        tool.afc.run_script = MagicMock(side_effect=lambda script, gcmd: order.append(script))
        tool.afc.toolhead.wait_moves.side_effect = lambda: order.append("wait_moves")
        tool.afc.function.handle_activate_extruder.side_effect = (
            lambda eventtime, gcmd: order.append("refresh"))
        return tool, order

    def test_a_tool_is_activated_and_its_lane_refreshed(self):
        tool, order = self._setup()
        gcmd = _build_gcmd()
        tool._activate_mounted_tool(_make_native_tool(tool, "e1", "extruder1", 1), gcmd)
        assert order == ["ACTIVATE_EXTRUDER EXTRUDER=extruder1", "wait_moves", "refresh"]
        assert tool.afc.run_script.call_args.kwargs == {"gcmd": gcmd}
        tool.afc.function.handle_activate_extruder.assert_called_once_with(0, gcmd=gcmd)

    def test_no_tool_only_refreshes_the_lanes(self):
        tool, order = self._setup()
        gcmd = _build_gcmd()
        tool._activate_mounted_tool(None, gcmd)
        assert order == ["wait_moves", "refresh"]
        tool.afc.function.handle_activate_extruder.assert_called_once_with(0, gcmd=gcmd)


class TestAdoptDetectedTool:
    def _setup(self):
        tool = _make_toolchanger()
        ext = _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan")
        tool.detected_tool = ext
        return tool, ext

    def test_detected_tool_becomes_active_with_offsets_and_fan(self):
        tool, ext = self._setup()
        tool.pending_fan_speed = 0.5
        tool._adopt_detected_tool()
        assert tool.active_tool is ext
        assert tool.transform.tool is ext
        assert tool.fan_tool is ext
        assert tool.pending_fan_speed is None

    def test_tool_without_fan_leaves_fan_state_alone(self):
        tool, ext = self._setup()
        ext.fan_name = None
        tool.pending_fan_speed = 0.5
        tool._adopt_detected_tool()
        assert tool.active_tool is ext
        assert tool.fan_tool is None
        assert tool.pending_fan_speed == 0.5

    def test_nothing_detected_and_nothing_active_changes_nothing(self):
        tool, ext = self._setup()
        tool.detected_tool = None
        tool._set_active_tool = MagicMock()
        tool._adopt_detected_tool()
        tool._set_active_tool.assert_not_called()
        assert tool.active_tool is None
        assert tool.transform.tool is None
        tool.gcode_move.reset_last_position.assert_not_called()

    def test_nothing_detected_clears_the_active_tool(self):
        tool, ext = self._setup()
        tool.active_tool = ext
        tool.transform.tool = ext
        tool.fan_tool = ext
        tool.detected_tool = None
        tool._adopt_detected_tool()
        assert tool.active_tool is None
        assert tool.transform.tool is None
        tool.gcode_move.reset_last_position.assert_called_once_with()

    def test_clearing_the_active_tool_keeps_the_fan_state(self):
        tool, ext = self._setup()
        tool.active_tool = ext
        tool.fan_tool = ext
        tool.pending_fan_speed = 0.5
        tool.detected_tool = None
        tool._adopt_detected_tool()
        assert tool.fan_tool is ext
        assert tool.pending_fan_speed == 0.5

    def test_active_tool_follows_a_different_detected_tool(self):
        tool, ext = self._setup()
        other = _make_native_tool(tool, "e0", "extruder", 0)
        tool.active_tool = other
        tool.transform.tool = other
        tool._adopt_detected_tool()
        assert tool.active_tool is ext
        assert tool.transform.tool is ext
        assert tool.fan_tool is ext
        tool.gcode_move.reset_last_position.assert_called_once_with()

    def test_already_active_detected_tool_changes_nothing(self):
        tool, ext = self._setup()
        tool.active_tool = ext
        tool.transform.tool = ext
        tool.pending_fan_speed = 0.5
        tool._set_active_tool = MagicMock()
        tool._adopt_detected_tool()
        tool._set_active_tool.assert_not_called()
        assert tool.fan_tool is None
        assert tool.pending_fan_speed == 0.5
        tool.gcode_move.reset_last_position.assert_not_called()

    def test_not_adopted_while_swapping(self):
        tool, ext = self._setup()
        tool.swapping = True
        tool._adopt_detected_tool()
        assert tool.active_tool is None
        assert tool.transform.tool is None

    def test_active_tool_kept_while_swapping_even_if_nothing_detected(self):
        tool, ext = self._setup()
        tool.active_tool = ext
        tool.transform.tool = ext
        tool.detected_tool = None
        tool.swapping = True
        tool._adopt_detected_tool()
        assert tool.active_tool is ext
        assert tool.transform.tool is ext

    def test_adoption_goes_through_set_active_tool(self):
        tool, ext = self._setup()
        tool._set_active_tool = MagicMock()
        tool._adopt_detected_tool()
        tool._set_active_tool.assert_called_once_with(ext)


class TestNoteDetectChange:
    def test_recomputes_detected_tool(self):
        tool = _make_toolchanger()
        ext = _make_native_tool(tool, detect_state=DETECT_ABSENT)
        tool._update_detected_tool()
        assert tool.detected_tool is None
        ext.detect_state = DETECT_PRESENT
        tool.note_detect_change(123.0)
        assert tool.detected_tool is ext

    def test_detected_tool_is_adopted_when_none_active(self):
        tool = _make_toolchanger()
        ext = _make_native_tool(tool, detect_state=DETECT_PRESENT)
        tool.note_detect_change(123.0)
        assert tool.active_tool is ext
        assert tool.transform.tool is ext

    def test_active_tool_follows_the_pins(self):
        tool = _make_toolchanger()
        ext = _make_native_tool(tool, detect_state=DETECT_PRESENT)
        tool.note_detect_change(1.0)
        ext.detect_state = DETECT_ABSENT
        tool.note_detect_change(2.0)
        assert tool.detected_tool is None
        assert tool.active_tool is None
        assert tool.transform.tool is None
        ext.detect_state = DETECT_PRESENT
        tool.note_detect_change(3.0)
        assert tool.active_tool is ext
        assert tool.transform.tool is ext

    def test_tool_that_starts_present_is_cleared_when_pins_report_absent(self):
        """Pins start as present, so the first tool is adopted at ready until Klipper reports
        the real value."""
        tool = _make_toolchanger()
        ext = _make_native_tool(tool, detect_state=DETECT_PRESENT)
        tool.handle_ready()
        assert tool.active_tool is ext
        ext.detect_state = DETECT_ABSENT
        tool.note_detect_change(5.0)
        assert tool.active_tool is None
        assert tool.transform.tool is None

    def test_startup_pins_report_after_ready(self):
        """Klipper reports pins only after they change from 0, shortly after ready. At ready
        every tool still has its initial state, so the mounted tool is found afterwards."""
        tool = _make_toolchanger()
        docked = [_make_native_tool(tool, f"e{i}", f"extruder{i}", i,
                                    detect_state=DETECT_PRESENT) for i in range(1, 3)]
        mounted = _make_fan_tool(tool, "e0", "extruder", 0, "T0_partfan")
        mounted.detect_state = DETECT_PRESENT

        tool.handle_ready()
        assert tool.active_tool is None
        assert tool.transform.tool is None

        for ext in docked:
            ext.detect_state = DETECT_ABSENT
            tool.note_detect_change(10.0)

        assert tool.detected_tool is mounted
        assert tool.active_tool is mounted
        assert tool.transform.tool is mounted
        assert tool.fan_tool is mounted

    def test_not_adopted_during_a_swap(self):
        tool = _make_toolchanger()
        _make_native_tool(tool, detect_state=DETECT_PRESENT)
        tool.swapping = True
        tool.note_detect_change(123.0)
        assert tool.active_tool is None


# get_status

class TestGetStatus:
    def test_idle_unit_status(self):
        tool = _make_toolchanger()
        status = tool.get_status()
        assert status["name"] == "my_tc"
        assert status["tool"] is None
        assert status["tool_number"] == -1
        assert status["detected_tool"] is None
        assert status["detected_tool_number"] == -1
        assert status["has_detection"] is False
        assert status["tool_names"] == []
        assert status["tool_numbers"] == []

    def test_includes_base_unit_status(self):
        tool = _make_toolchanger()
        lane = MagicMock()
        lane.name = "lane1"
        lane.hub = None
        lane.afc_extruder_name = "e0"
        lane.buffer_name = None
        tool.lanes = {"lane1": lane}
        status = tool.get_status()
        assert status["lanes"] == ["lane1"]
        assert status["extruders"] == ["e0"]

    def test_active_and_detected_tools(self):
        tool = _make_toolchanger()
        active = _make_native_tool(tool, "e2", "extruder2", 2)
        detected = _make_native_tool(tool, "e3", "extruder3", 3)
        tool.active_tool = active
        tool.detected_tool = detected
        tool.has_detection = True
        status = tool.get_status()
        assert status["tool"] == "e2"
        assert status["tool_number"] == 2
        assert status["detected_tool"] == "e3"
        assert status["detected_tool_number"] == 3
        assert status["has_detection"] is True

    def test_tools_listed_in_tool_number_order(self):
        tool = _make_toolchanger()
        _make_native_tool(tool, "e3", "extruder3", 3)
        _make_native_tool(tool, "e0", "extruder", 0)
        _make_native_tool(tool, "e1", "extruder1", 1)
        status = tool.get_status()
        assert status["tool_names"] == ["e0", "e1", "e3"]
        assert status["tool_numbers"] == [0, 1, 3]


# _find_tool

class TestFindTool:
    def test_by_toolhead_extruder_name(self):
        tool = _make_toolchanger()
        ext = _make_native_tool(tool, "e1", "extruder1", 1)
        assert tool._find_tool("extruder1") is ext

    def test_by_afc_extruder_name(self):
        tool = _make_toolchanger()
        ext = _make_native_tool(tool, "e1", "extruder1", 1)
        assert tool._find_tool("e1") is ext

    def test_unknown_key_returns_none(self):
        tool = _make_toolchanger()
        _make_native_tool(tool, "e1", "extruder1", 1)
        assert tool._find_tool("e9") is None


# _start_position

class TestStartPosition:
    def test_no_tool_is_gcode_position_plus_homing_origin(self):
        tool = _make_native_toolchanger(position=(10.0, 20.0, 5.0, 0.0),
                                        origin=(1.0, 2.0, 0.2, 0.0))
        assert tool._start_position(None) == pytest.approx({"X": 11.0, "Y": 22.0, "Z": 5.2})

    def test_tool_offsets_are_added(self):
        tool = _make_native_toolchanger(position=(10.0, 20.0, 5.0, 0.0),
                                        origin=(1.0, 2.0, 0.2, 0.0))
        ext = _make_native_tool(tool, offsets=(0.5, -0.25, 0.1))
        assert tool._start_position(ext) == pytest.approx({"X": 11.5, "Y": 21.75, "Z": 5.3})


# _run_template

class TestRunTemplate:
    def test_renders_with_full_context_and_runs_result(self):
        tool = _make_native_toolchanger()
        tool.get_status = MagicMock(return_value={"name": "my_tc"})
        ext = _make_native_tool(tool)
        template = MagicMock()
        template.render.return_value = "G0 X1"
        gcmd = _build_gcmd()

        tool._run_template(template, ext, {"pickup_tool": "e1"}, gcmd)

        template.render.assert_called_once_with({"printer": "ctx",
                                                 "tool": {"name": "e0", "tool_number": 0},
                                                 "toolchanger": {"name": "my_tc"},
                                                 "pickup_tool": "e1"})
        tool.afc.gcode.run_script_from_command.assert_called_once_with("G0 X1")

    def test_extra_context_wins_over_defaults(self):
        tool = _make_native_toolchanger()
        ext = _make_native_tool(tool)
        template = MagicMock()
        template.render.return_value = ""

        tool._run_template(template, ext, {"printer": "mine"}, _build_gcmd())

        assert template.render.call_args.args[0]["printer"] == "mine"


# _verify_detected

class TestSeesTool:
    @pytest.mark.parametrize("state, seen", [(DETECT_PRESENT, True), (DETECT_ABSENT, False),
                                             (DETECT_UNAVAILABLE, False)])
    def test_the_pin_of_that_tool_decides(self, state, seen):
        tool = _make_toolchanger()
        _make_native_tool(tool, "e1", "extruder1", 1, detect_state=DETECT_PRESENT)
        ext = _make_native_tool(tool, detect_state=state)
        assert tool._sees_tool(ext) is seen


class TestCmdAFCSetActiveTool:
    """The checks shared with an ATC are tested there, these are the ones on the pins per tool."""

    def _setup(self, *states):
        tool = _make_native_toolchanger()
        exts = [_make_native_tool(tool, f"e{i}", f"extruder{i or ''}", i, detect_state=state)
                for i, state in enumerate(states)]
        for ext in exts:
            ext.fan_name = None
        tool.has_detection = states[0] != DETECT_UNAVAILABLE
        tool.afc.run_script = MagicMock()
        return tool, exts

    def test_the_tool_its_pin_sees_becomes_active(self):
        tool, exts = self._setup(DETECT_ABSENT, DETECT_PRESENT)
        gcmd = _build_gcmd({"EXTRUDER": "extruder1"})
        tool.cmd_AFC_SET_ACTIVE_TOOL(gcmd)
        assert tool.active_tool is exts[1]
        tool.afc.run_script.assert_called_once_with("ACTIVATE_EXTRUDER EXTRUDER=extruder1",
                                                    gcmd=gcmd)
        assert tool.logger.messages == [("info", "my_tc tool e1 set as mounted")]

    def test_a_tool_is_refused_when_only_another_pin_sees_one(self):
        tool, _ = self._setup(DETECT_ABSENT, DETECT_PRESENT)
        with pytest.raises(Exception) as exc:
            tool.cmd_AFC_SET_ACTIVE_TOOL(_build_gcmd({"EXTRUDER": "extruder"}))
        assert str(exc.value) == "e0 is not mounted, the detection pin does not see it"
        assert tool.active_tool is None

    def test_a_tool_is_refused_when_other_pins_see_one_too(self):
        tool, _ = self._setup(DETECT_PRESENT, DETECT_PRESENT, DETECT_ABSENT, DETECT_PRESENT)
        with pytest.raises(Exception) as exc:
            tool.cmd_AFC_SET_ACTIVE_TOOL(_build_gcmd({"EXTRUDER": "extruder"}))
        assert str(exc.value) == ("Can't set e0 as mounted, the detection pins also see e1, e3")
        assert tool.active_tool is None
        tool.afc.run_script.assert_not_called()

    def test_none_is_refused_when_any_pin_sees_a_tool(self):
        tool, exts = self._setup(DETECT_ABSENT, DETECT_PRESENT)
        tool.active_tool = exts[1]
        with pytest.raises(Exception) as exc:
            tool.cmd_AFC_SET_ACTIVE_TOOL(_build_gcmd({"EXTRUDER": "none"}))
        assert str(exc.value) == "A tool is mounted, the detection pin of my_tc sees one"
        assert tool.active_tool is exts[1]

    def test_without_pins_the_user_is_trusted(self):
        tool, exts = self._setup(DETECT_UNAVAILABLE, DETECT_UNAVAILABLE)
        tool.cmd_AFC_SET_ACTIVE_TOOL(_build_gcmd({"EXTRUDER": "extruder"}))
        assert tool.active_tool is exts[0]


class TestVerifyDetected:
    """Covers the behavior shared across detection backends: waiting, the sensor-settle pause,
    the `toolhead_detect_ran` flag, and pass/fail logging. The actual pin comparison is a
    separate method, `_check_detected`, overridden per backend, see TestCheckDetected for its
    branch coverage."""
    def test_waits_for_moves_and_sensors_before_checking(self):
        tool = _make_native_toolchanger()
        tool.reactor.pause = MagicMock()
        tool._check_detected = MagicMock()
        order = []
        tool.afc.toolhead.wait_moves.side_effect = lambda: order.append("wait_moves")
        tool.reactor.pause.side_effect = lambda until: order.append(("pause", until))

        tool._verify_detected(None)

        assert order == ["wait_moves", ("pause", 100.2)]

    def test_passing_check_logs_the_tool_name(self):
        tool = _make_native_toolchanger()
        ext = _make_native_tool(tool)
        tool._check_detected = MagicMock()
        tool._verify_detected(ext)
        assert tool.logger.messages == [("debug", "Verified tool e0 is mounted")]

    def test_passing_check_with_no_tool_logs_that_none_is_mounted(self):
        tool = _make_native_toolchanger()
        tool._check_detected = MagicMock()
        tool._verify_detected(None)
        assert tool.logger.messages == [("debug", "Verified no tool is mounted")]

    def test_sets_toolhead_detect_ran(self):
        tool = _make_native_toolchanger()
        tool._check_detected = MagicMock()
        tool.toolhead_detect_ran = False
        tool._verify_detected(_make_native_tool(tool))
        assert tool.toolhead_detect_ran is True

    def test_a_failing_check_still_marks_detection_as_ran(self):
        """The flag is set before `_check_detected` runs, since a failing check still means a
        template's own `AFC_VERIFY_TOOL_DETECTED` call should not be duplicated by a backstop."""
        tool = _make_native_toolchanger()
        tool._check_detected = MagicMock(side_effect=tool.printer.command_error("boom"))
        tool.toolhead_detect_ran = False
        with pytest.raises(Exception):
            tool._verify_detected(_make_native_tool(tool))
        assert tool.toolhead_detect_ran is True

    def test_a_failing_check_does_not_log(self):
        tool = _make_native_toolchanger()
        tool._check_detected = MagicMock(side_effect=tool.printer.command_error("boom"))
        with pytest.raises(Exception):
            tool._verify_detected(_make_native_tool(tool))
        assert tool.logger.messages == []

    def test_runs_the_check_even_when_toolhead_detect_ran_is_already_true(self):
        """An explicit `AFC_VERIFY_TOOL_DETECTED` must never be skipped, only the native
        swap's own backstop call sites consult `toolhead_detect_ran` to skip themselves."""
        tool = _make_native_toolchanger()
        tool._check_detected = MagicMock()
        tool.toolhead_detect_ran = True

        tool._verify_detected(_make_native_tool(tool))

        tool._check_detected.assert_called_once()
        tool.afc.toolhead.wait_moves.assert_called_once()


class TestCheckDetected:
    def test_matching_tool_does_not_raise(self):
        tool = _make_native_toolchanger()
        ext = _make_native_tool(tool)
        tool.detected_tool = ext
        tool._check_detected(ext)

    def test_no_tool_expected_and_none_detected_does_not_raise(self):
        tool = _make_native_toolchanger()
        _make_native_tool(tool, "e0", "extruder", 0, detect_state=DETECT_ABSENT)
        _make_native_tool(tool, "e1", "extruder1", 1, detect_state=DETECT_ABSENT)
        tool.detected_tool = None
        tool._check_detected(None)

    def test_no_tool_expected_with_conflicting_pins_raises(self):
        tool = _make_native_toolchanger()
        _make_native_tool(tool, "e0", "extruder", 0, detect_state=DETECT_PRESENT)
        _make_native_tool(tool, "e1", "extruder1", 1, detect_state=DETECT_PRESENT)
        _make_native_tool(tool, "e2", "extruder2", 2, detect_state=DETECT_ABSENT)
        tool.detected_tool = None
        with pytest.raises(Exception) as exc_info:
            tool._check_detected(None)
        assert str(exc_info.value) == "Expected tool None but detected e0, e1"

    def test_tool_expected_with_conflicting_pins_raises(self):
        tool = _make_native_toolchanger()
        expected = _make_native_tool(tool, "e0", "extruder", 0, detect_state=DETECT_PRESENT)
        _make_native_tool(tool, "e1", "extruder1", 1, detect_state=DETECT_PRESENT)
        tool.detected_tool = None
        with pytest.raises(Exception) as exc_info:
            tool._check_detected(expected)
        assert str(exc_info.value) == "Expected tool e0 but detected None"

    def test_other_tool_detected_raises(self):
        tool = _make_native_toolchanger()
        expected = _make_native_tool(tool, "e1", "extruder1", 1)
        tool.detected_tool = _make_native_tool(tool, "e0", "extruder", 0)
        with pytest.raises(Exception) as exc_info:
            tool._check_detected(expected)
        assert str(exc_info.value) == "Expected tool e1 but detected e0"

    def test_nothing_detected_raises(self):
        tool = _make_native_toolchanger()
        expected = _make_native_tool(tool, "e1", "extruder1", 1)
        tool.detected_tool = None
        with pytest.raises(Exception) as exc_info:
            tool._check_detected(expected)
        assert str(exc_info.value) == "Expected tool e1 but detected None"

    def test_tool_detected_when_none_expected_raises(self):
        tool = _make_native_toolchanger()
        tool.detected_tool = _make_native_tool(tool, "e0", "extruder", 0,
                                               detect_state=DETECT_PRESENT)
        with pytest.raises(Exception) as exc_info:
            tool._check_detected(None)
        assert str(exc_info.value) == "Expected tool None but detected e0"


# cmd_AFC_VERIFY_TOOL_DETECTED

class TestCmdAFCVerifyToolDetected:
    def test_does_nothing_without_detection(self):
        tool = _make_native_toolchanger()
        tool._verify_detected = MagicMock()
        tool.cmd_AFC_VERIFY_TOOL_DETECTED(_build_gcmd({"EXTRUDER": "extruder"}))
        tool._verify_detected.assert_not_called()

    def test_defaults_to_active_tool(self):
        tool = _make_native_toolchanger()
        tool.has_detection = True
        tool.active_tool = _make_native_tool(tool)
        tool._verify_detected = MagicMock()
        tool.cmd_AFC_VERIFY_TOOL_DETECTED(_build_gcmd())
        tool._verify_detected.assert_called_once_with(tool.active_tool)

    def test_extruder_param_selects_tool_by_name(self):
        tool = _make_native_toolchanger()
        tool.has_detection = True
        tool.active_tool = _make_native_tool(tool, "e0", "extruder", 0)
        other = _make_native_tool(tool, "e1", "extruder1", 1)
        tool._verify_detected = MagicMock()
        tool.cmd_AFC_VERIFY_TOOL_DETECTED(_build_gcmd({"EXTRUDER": "e1"}))
        tool._verify_detected.assert_called_once_with(other)

    def test_none_expects_no_tool_even_with_active_tool(self):
        tool = _make_native_toolchanger()
        tool.has_detection = True
        tool.active_tool = _make_native_tool(tool, "e0", "extruder", 0)
        tool._verify_detected = MagicMock()
        tool.cmd_AFC_VERIFY_TOOL_DETECTED(_build_gcmd({"EXTRUDER": "None"}))
        tool._verify_detected.assert_called_once_with(None)

    def test_none_mismatch_error_propagates(self):
        tool = _make_native_toolchanger()
        tool.has_detection = True
        tool.detected_tool = _make_native_tool(tool, "e0", "extruder", 0,
                                               detect_state=DETECT_PRESENT)
        with pytest.raises(Exception, match="Expected tool None but detected e0"):
            tool.cmd_AFC_VERIFY_TOOL_DETECTED(_build_gcmd({"EXTRUDER": "none"}))

    def test_unknown_extruder_raises(self):
        tool = _make_native_toolchanger()
        tool.has_detection = True
        tool._verify_detected = MagicMock()
        gcmd = _build_gcmd({"EXTRUDER": "e9"})
        with pytest.raises(Exception):
            tool.cmd_AFC_VERIFY_TOOL_DETECTED(gcmd)
        gcmd.error.assert_called_once_with("Key:e9 invalid for EXTRUDER")
        tool._verify_detected.assert_not_called()

    def test_mismatch_error_propagates(self):
        tool = _make_native_toolchanger()
        tool.has_detection = True
        tool.active_tool = _make_native_tool(tool, "e1", "extruder1", 1)
        tool.detected_tool = None
        with pytest.raises(Exception, match="Expected tool e1 but detected None"):
            tool.cmd_AFC_VERIFY_TOOL_DETECTED(_build_gcmd())

    def test_passing_check_calls_verify_detected_without_logging_itself(self):
        """Logging on a passing check now happens inside `_verify_detected` itself, see
        `TestVerifyDetected`, so this method does not log anything on its own."""
        tool = _make_native_toolchanger()
        tool.has_detection = True
        tool._verify_detected = MagicMock()
        _make_native_tool(tool, "e1", "extruder1", 1)
        tool.cmd_AFC_VERIFY_TOOL_DETECTED(_build_gcmd({"EXTRUDER": "e1"}))
        assert tool.logger.messages == []

    def test_failing_check_logs_nothing(self):
        tool = _make_native_toolchanger()
        tool.has_detection = True
        tool.active_tool = _make_native_tool(tool, "e1", "extruder1", 1)
        tool.detected_tool = None
        with pytest.raises(Exception):
            tool.cmd_AFC_VERIFY_TOOL_DETECTED(_build_gcmd())
        assert tool.logger.messages == []

    def test_check_without_detection_logs_nothing(self):
        tool = _make_native_toolchanger()
        tool.cmd_AFC_VERIFY_TOOL_DETECTED(_build_gcmd({"EXTRUDER": "none"}))
        assert tool.logger.messages == []


# _native_swap

class TestNativeSwapRestorePosition:
    def _context(self, axes):
        tool = _make_native_toolchanger()
        new = _make_native_tool(tool, "e1", "extruder1", 1)
        assert tool._native_swap(_make_lane_for(new), _build_gcmd(), axes) is True
        return new.pickup_gcode.render.call_args.args[0]

    def test_templates_only_get_the_restored_axes(self):
        context = self._context("Z")
        assert context["restore_position"] == {"Z": pytest.approx(5.2)}
        assert sorted(context["start_position"]) == ["X", "Y", "Z"]

    def test_no_axes_gives_an_empty_restore_position(self):
        assert self._context("")["restore_position"] == {}

    def test_restore_gcode_only_gets_the_restored_axes(self):
        """The final restore move must use the same filtered mapping as the pickup template's
        own `restore_position`, not the unfiltered `start_position`, so a custom `restore_gcode`
        that checks `'X' in restore_position` sees only the axes that were actually requested."""
        tool = _make_native_toolchanger()
        new = _make_native_tool(tool, "e1", "extruder1", 1)
        assert tool._native_swap(_make_lane_for(new), _build_gcmd(), "Z") is True
        restore_context = tool.restore_gcode.render.call_args.args[0]
        assert restore_context["restore_position"] == {"Z": pytest.approx(5.2)}


class TestToolSwapRestoreAxes:
    def _axes_passed(self, **kwargs):
        tool = _make_toolchanger_for_tool_swap()
        tool.function.get_current_extruder_obj.return_value = None
        lane = _make_lane_for_tool_swap()
        lane.extruder_obj.t_command_restore_axis = "Z"
        tool._native_swap.return_value = False
        tool.tool_swap(lane, gcmd=_build_gcmd(), **kwargs)
        return tool._native_swap.call_args.args[2]

    def test_defaults_to_the_axes_of_the_new_tool(self):
        assert self._axes_passed() == "Z"

    def test_given_axes_win(self):
        assert self._axes_passed(restore_axes="") == ""


class TestNativeSwap:
    def _setup(self, old_offsets=(0.0, 0.0, 0.0), new_offsets=(1.0, 2.0, 0.5)):
        tool = _make_native_toolchanger()
        old = _make_native_tool(tool, "e0", "extruder", 0, old_offsets)
        new = _make_native_tool(tool, "e1", "extruder1", 1, new_offsets)
        tool.active_tool = old
        tool.transform.tool = old
        lane = _make_lane_for(new)
        return tool, old, new, lane

    def test_full_sequence_between_two_tools(self):
        tool, old, new, lane = self._setup()
        events = _record_events(tool, lane)

        assert tool._native_swap(lane, _build_gcmd(), "XYZ") is True

        assert events == [
            ("SAVE_GCODE_STATE NAME=_afc_toolchange", old, old),
            ("before_change_gcode:e0", old, old),
            "reset_last_position",
            ("SET_GCODE_OFFSET X=0.0 Y=0.0 Z=0.0", None, old),
            ("dropoff_gcode:e0", None, old),
            ("pickup_gcode:e1", None, new),
            ("restore_gcode:e1", None, new),
            "activate",
            ("after_change_gcode:e1", None, new),
            "reset_last_position",
            ("RESTORE_GCODE_STATE NAME=_afc_toolchange MOVE=0", new, new),
        ]

    def test_a_successful_swap_saves_the_vars(self):
        tool, old, new, lane = self._setup()
        tool.afc.save_vars.reset_mock()
        assert tool._native_swap(lane, _build_gcmd(), "XYZ") is True
        tool.afc.save_vars.assert_called_once_with()

    def test_the_vars_are_saved_after_the_pickup_not_before(self):
        tool, old, new, lane = self._setup()
        events = _record_events(tool, lane)
        tool.afc.save_vars = MagicMock(side_effect=lambda: events.append("save"))
        tool._native_swap(lane, _build_gcmd(), "XYZ")
        names = [e if isinstance(e, str) else e[0] for e in events]
        assert names.index("pickup_gcode:e1") < names.index("save")
        assert names.count("save") == 1

    def test_a_failed_swap_saves_the_vars_once_through_recovery(self):
        tool, old, new, lane = self._setup()
        new.pickup_gcode.render.side_effect = Exception("boom")
        tool.afc.save_vars.reset_mock()
        assert tool._native_swap(lane, _build_gcmd(), "XYZ") is False
        tool.afc.save_vars.assert_called_once_with()

    def test_activate_after_pickup_runs_after_pickup_and_restore(self):
        tool, old, new, lane = self._setup()
        tool.activate_after_pickup = True
        events = _record_events(tool, lane)

        assert tool._native_swap(lane, _build_gcmd(), "XYZ") is True

        names = [e if isinstance(e, str) else e[0] for e in events]
        assert names.count("activate") == 1
        assert (names.index("dropoff_gcode:e0")
                < names.index("pickup_gcode:e1")
                < names.index("restore_gcode:e1")
                < names.index("activate")
                < names.index("after_change_gcode:e1"))

    def test_activate_after_pickup_skips_activation_before_pickup(self):
        tool, old, new, lane = self._setup()
        tool.activate_after_pickup = True
        events = _record_events(tool, lane)
        tool._native_swap(lane, _build_gcmd(), "XYZ")
        names = [e if isinstance(e, str) else e[0] for e in events]
        assert names.index("pickup_gcode:e1") < names.index("activate")

    def test_activate_after_pickup_does_not_activate_when_pickup_fails(self):
        tool, old, new, lane = self._setup()
        tool.activate_after_pickup = True
        new.pickup_gcode.render.side_effect = Exception("boom")
        assert tool._native_swap(lane, _build_gcmd(), "XYZ") is False
        lane.activate_toolhead_extruder.assert_not_called()

    def test_activate_after_pickup_defaults_to_on(self):
        assert AfcToolchanger.activate_after_pickup is True
        assert _make_toolchanger().activate_after_pickup is True

    def test_activate_after_pickup_can_be_turned_off_in_the_config(self):
        tool = _make_toolchanger({"activate_after_pickup": False})
        assert tool.activate_after_pickup is False
        assert AfcToolchanger.activate_after_pickup is True

    def test_activate_after_pickup_set_to_true_in_the_config_stays_on(self):
        assert _make_toolchanger({"activate_after_pickup": True}).activate_after_pickup is True

    def _config_swap_events(self, values):
        tool = _make_toolchanger(values)
        tool.gcode_macro.create_template_context.return_value = {}
        old = _make_native_tool(tool, "e0", "extruder", 0)
        new = _make_native_tool(tool, "e1", "extruder1", 1)
        lane = MagicMock()
        lane.extruder_obj = new
        tool.active_tool = old
        events = _record_events(tool, lane)
        tool._native_swap(lane, _build_gcmd(), "XYZ")
        return [e if isinstance(e, str) else e[0] for e in events]

    def test_config_option_off_activates_the_extruder_before_the_pickup(self):
        names = self._config_swap_events({"activate_after_pickup": False})
        assert names.index("dropoff_gcode:e0") < names.index("activate") < names.index(
            "pickup_gcode:e1")

    def test_config_default_activates_the_extruder_after_the_pickup(self):
        names = self._config_swap_events(None)
        assert names.index("pickup_gcode:e1") < names.index("activate") < names.index(
            "after_change_gcode:e1")

    def test_activate_after_pickup_unselect_activates_nothing(self):
        tool, old, new, lane = self._setup()
        tool.activate_after_pickup = True
        tool._native_swap(None, _build_gcmd(), "XYZ")
        lane.activate_toolhead_extruder.assert_not_called()

    def test_new_tool_becomes_active_and_gets_transform(self):
        tool, old, new, lane = self._setup()
        tool._native_swap(lane, _build_gcmd(), "XYZ")
        assert tool.active_tool is new
        assert tool.transform.tool is new

    def test_new_tool_is_set_through_set_active_tool(self):
        tool, old, new, lane = self._setup()
        tool._set_active_tool = MagicMock()
        tool._native_swap(lane, _build_gcmd(), "XYZ")
        tool._set_active_tool.assert_called_once_with(new)

    def test_templates_get_dock_and_pickup_context(self):
        tool, old, new, lane = self._setup(new_offsets=(1.0, 2.0, 0.5))
        tool._native_swap(lane, _build_gcmd(), "XYZ")

        expected_position = {"X": 11.0, "Y": 22.0, "Z": 5.7}
        context = new.pickup_gcode.render.call_args.args[0]
        assert context["dropoff_tool"] == "e0"
        assert context["pickup_tool"] == "e1"
        assert context["start_position"] == pytest.approx(expected_position)
        assert context["restore_position"] == pytest.approx(expected_position)
        assert context["tool"] == {"name": "e1", "tool_number": 1}
        assert context["printer"] == "ctx"
        dropoff_context = old.dropoff_gcode.render.call_args.args[0]
        assert dropoff_context["tool"] == {"name": "e0", "tool_number": 0}
        assert dropoff_context["pickup_tool"] == "e1"

    def test_before_change_comes_from_the_tool_being_dropped_off(self):
        tool, old, new, lane = self._setup()
        tool._native_swap(lane, _build_gcmd(), "XYZ")
        old.before_change_gcode.render.assert_called_once()
        new.before_change_gcode.render.assert_not_called()

    def test_first_pickup_without_active_tool_skips_dropoff(self):
        tool, old, new, lane = self._setup()
        tool.active_tool = None
        tool.transform.tool = None
        events = _record_events(tool, lane)

        assert tool._native_swap(lane, _build_gcmd(), "XYZ") is True

        assert [e[0] for e in events if isinstance(e, tuple)] == [
            "SAVE_GCODE_STATE NAME=_afc_toolchange",
            "before_change_gcode:e1",
            "SET_GCODE_OFFSET X=0.0 Y=0.0 Z=0.0",
            "pickup_gcode:e1",
            "restore_gcode:e1",
            "after_change_gcode:e1",
            "RESTORE_GCODE_STATE NAME=_afc_toolchange MOVE=0",
        ]
        old.dropoff_gcode.render.assert_not_called()
        assert new.pickup_gcode.render.call_args.args[0]["dropoff_tool"] is None

    def test_unselect_only_docks_and_clears_active_tool(self):
        tool, old, new, lane = self._setup()
        events = _record_events(tool)

        assert tool._native_swap(None, _build_gcmd(), "XYZ") is True

        assert [e[0] for e in events if isinstance(e, tuple)] == [
            "SAVE_GCODE_STATE NAME=_afc_toolchange",
            "before_change_gcode:e0",
            "SET_GCODE_OFFSET X=0.0 Y=0.0 Z=0.0",
            "dropoff_gcode:e0",
            "RESTORE_GCODE_STATE NAME=_afc_toolchange MOVE=0",
        ]
        assert tool.active_tool is None
        assert tool.transform.tool is None
        context = old.dropoff_gcode.render.call_args.args[0]
        assert context["pickup_tool"] is None
        assert context["start_position"] == pytest.approx({"X": 10.0, "Y": 20.0, "Z": 5.2})

    def test_unselect_does_not_activate_an_extruder(self):
        tool, old, new, lane = self._setup()
        tool._native_swap(None, _build_gcmd(), "XYZ")
        lane.activate_toolhead_extruder.assert_not_called()

    def test_selecting_the_active_tool_runs_no_gcode_but_syncs_the_extruder(self):
        tool, old, new, lane = self._setup()
        tool.active_tool = new
        assert tool._native_swap(lane, _build_gcmd(), "XYZ") is True
        tool.afc.gcode.run_script_from_command.assert_not_called()
        lane.activate_toolhead_extruder.assert_called_once_with()

    def test_swapping_flag_is_set_during_swap_and_cleared_after(self):
        tool, old, new, lane = self._setup()
        seen = []
        tool.afc.gcode.run_script_from_command = MagicMock(
            side_effect=lambda script: seen.append(tool.swapping))

        tool._native_swap(lane, _build_gcmd(), "XYZ")

        assert set(seen) == {True}
        assert tool.swapping is False

    def test_swapping_flag_is_cleared_after_a_failed_swap(self):
        tool, old, new, lane = self._setup()
        new.pickup_gcode.render.side_effect = Exception("boom")
        tool._native_swap(lane, _build_gcmd(), "XYZ")
        assert tool.swapping is False

    def test_swapping_flag_stays_clear_when_nothing_to_swap(self):
        tool, old, new, lane = self._setup()
        tool.active_tool = new
        tool._native_swap(lane, _build_gcmd(), "XYZ")
        assert tool.swapping is False

    def test_unselect_with_no_active_tool_does_nothing(self):
        tool = _make_native_toolchanger()
        assert tool._native_swap(None, _build_gcmd(), "XYZ") is True
        tool.afc.gcode.run_script_from_command.assert_not_called()

    def test_without_detection_no_backstop_check_runs(self):
        """Covers the `self.has_detection` falsy half of the backstop's condition,
        independent of `toolhead_detect_ran`."""
        tool, old, new, lane = self._setup()
        tool._verify_detected = MagicMock()
        tool._native_swap(lane, _build_gcmd(), "XYZ")
        tool._verify_detected.assert_not_called()

    def test_swap_runs_a_backstop_check_after_dropoff_and_after_pickup(self):
        """A template that never calls `AFC_VERIFY_TOOL_DETECTED` itself still gets a
        backstop check from `_native_swap`, covering the `toolhead_detect_ran` falsy half
        of the backstop's condition, independent of `self.has_detection`."""
        tool, old, new, lane = self._setup()
        tool.has_detection = True
        tool._verify_detected = MagicMock()
        assert tool._native_swap(lane, _build_gcmd(), "XYZ") is True
        tool._verify_detected.assert_has_calls([call(None), call(new)])

    def test_unselect_runs_a_backstop_check_after_dropoff(self):
        tool, old, new, lane = self._setup()
        tool.has_detection = True
        tool._verify_detected = MagicMock()
        assert tool._native_swap(None, _build_gcmd(), "XYZ") is True
        tool._verify_detected.assert_called_once_with(None)

    def test_first_pickup_without_an_old_tool_only_checks_after_pickup(self):
        tool, old, new, lane = self._setup()
        tool.active_tool = None
        tool.transform.tool = None
        tool.has_detection = True
        tool._verify_detected = MagicMock()
        assert tool._native_swap(lane, _build_gcmd(), "XYZ") is True
        tool._verify_detected.assert_called_once_with(new)

    def test_dropoff_template_running_its_own_check_skips_the_backstop(self):
        """Proves the skip is real: without it, `old` still showing DETECT_PRESENT below
        would make the dropoff backstop raise, since the dropoff template never actually
        reports the tool as unmounted in this test. `detected_tool` is set to `new` so the
        unrelated pickup backstop still passes normally."""
        tool, old, new, lane = self._setup()
        tool.has_detection = True
        tool.detected_tool = new
        old.detect_state = DETECT_PRESENT

        def _dropoff_checks_itself(ctx):
            tool.toolhead_detect_ran = True
            return "dropoff_gcode:e0"

        old.dropoff_gcode.render.side_effect = _dropoff_checks_itself

        assert tool._native_swap(lane, _build_gcmd(), "XYZ") is True

    def test_pickup_template_running_its_own_check_skips_the_backstop(self):
        tool, old, new, lane = self._setup()
        tool.has_detection = True
        tool.detected_tool = old

        def _pickup_checks_itself(ctx):
            tool.toolhead_detect_ran = True
            return "pickup_gcode:e1"

        new.pickup_gcode.render.side_effect = _pickup_checks_itself

        assert tool._native_swap(lane, _build_gcmd(), "XYZ") is True

    def test_pickup_backstop_still_runs_after_the_dropoff_template_checked_itself(self):
        """Each phase resets `toolhead_detect_ran` independently: the dropoff template
        checking itself must not suppress the pickup backstop too."""
        tool, old, new, lane = self._setup()
        tool.has_detection = True
        tool.detected_tool = old

        def _dropoff_checks_itself(ctx):
            tool.toolhead_detect_ran = True
            return "dropoff_gcode:e0"

        old.dropoff_gcode.render.side_effect = _dropoff_checks_itself

        assert tool._native_swap(lane, _build_gcmd(), "XYZ") is False
        tool.afc.error.AFC_error.assert_called_once()
        assert "Expected tool e1 but detected e0" in tool.afc.error.AFC_error.call_args.args[0]

    def test_failed_pickup_returns_false_and_reports_error(self):
        tool, old, new, lane = self._setup()
        gcmd = _build_gcmd()

        def _script(script):
            if script == "pickup_gcode:e1":
                raise Exception("boom")

        tool.afc.gcode.run_script_from_command = MagicMock(side_effect=_script)

        assert tool._native_swap(lane, gcmd, "XYZ") is False

        tool.afc.error.AFC_error.assert_called_once_with(
            "Tool change failed on my_tc: boom", pause=False, gcmd=gcmd)

    def test_failed_swap_pauses_when_printing(self):
        tool, old, new, lane = self._setup()
        tool.function.in_print.return_value = True
        new.pickup_gcode.render.side_effect = Exception("bad template")
        gcmd = _build_gcmd()

        assert tool._native_swap(lane, gcmd, "XYZ") is False

        tool.afc.error.AFC_error.assert_called_once_with(
            "Tool change failed on my_tc: bad template", pause=True, gcmd=gcmd)

    def test_failed_swap_restores_gcode_state_and_drops_unknown_tool(self):
        tool, old, new, lane = self._setup()
        scripts = []

        def _script(script):
            scripts.append(script)
            if script == "pickup_gcode:e1":
                raise Exception("boom")

        tool.afc.gcode.run_script_from_command = MagicMock(side_effect=_script)

        tool._native_swap(lane, _build_gcmd(), "XYZ")

        assert scripts[-1] == "RESTORE_GCODE_STATE NAME=_afc_toolchange MOVE=0"
        assert tool.active_tool is None
        assert tool.transform.tool is None

    def test_failure_before_state_is_saved_does_not_restore(self):
        tool, old, new, lane = self._setup()
        scripts = []

        def _script(script):
            scripts.append(script)
            raise Exception("save failed")

        tool.afc.gcode.run_script_from_command = MagicMock(side_effect=_script)

        assert tool._native_swap(lane, _build_gcmd(), "XYZ") is False

        assert scripts == ["SAVE_GCODE_STATE NAME=_afc_toolchange"]
        tool.gcode_move.reset_last_position.assert_not_called()

    def test_fan_is_transferred_before_pickup_and_activation(self):
        tool, old, new, lane = self._setup()
        events = _record_events(tool, lane)
        tool._transfer_fan = MagicMock(side_effect=lambda t, g: events.append(("fan", t)))
        gcmd = _build_gcmd()

        tool._native_swap(lane, gcmd, "XYZ")

        names = [e if isinstance(e, str) else e[0] for e in events]
        assert names.index("fan") < names.index("pickup_gcode:e1") < names.index("activate")
        tool._transfer_fan.assert_called_once_with(new, gcmd)

    def test_fan_is_transferred_after_activation_when_activating_before_pickup(self):
        tool, old, new, lane = self._setup()
        tool.activate_after_pickup = False
        events = _record_events(tool, lane)
        tool._transfer_fan = MagicMock(side_effect=lambda t, g: events.append(("fan", t)))
        tool._native_swap(lane, _build_gcmd(), "XYZ")
        names = [e if isinstance(e, str) else e[0] for e in events]
        assert names.index("activate") < names.index("fan") < names.index("pickup_gcode:e1")

    def test_unselect_asks_fan_transfer_for_no_tool(self):
        tool, old, new, lane = self._setup()
        tool._transfer_fan = MagicMock()
        gcmd = _build_gcmd()

        tool._native_swap(None, gcmd, "XYZ")

        tool._transfer_fan.assert_called_once_with(None, gcmd)

    def test_two_tools_with_different_offsets_keep_the_gcode_position(self):
        """Tool A at gcode (50, 60, 10) swaps to tool B with a different offset. With the
        real transform installed the same gcode position reaches a different toolhead
        position, and the offsets are only applied again once the swap is done."""
        tool, old, new, lane = self._setup(old_offsets=(0.0, 0.0, 0.0),
                                           new_offsets=(1.2, -0.7, 0.3))
        tool.transform.next_transform = MagicMock()
        tool.gcode_move.get_status.return_value = {"gcode_position": [50.0, 60.0, 10.0, 0.0],
                                                   "position": [50.0, 60.0, 10.0, 0.0],
                                                   "homing_origin": [0.0, 0.0, 0.0, 0.0]}
        moves = {}

        def _script(script):
            if script == "pickup_gcode:e1":
                tool.transform.move([5.0, 5.0, 5.0, 0.0], 50.0)
                moves["during_swap"] = tool.transform.next_transform.move.call_args.args[0]

        tool.afc.gcode.run_script_from_command = MagicMock(side_effect=_script)

        tool._native_swap(lane, _build_gcmd(), "XYZ")
        tool.transform.move([50.0, 60.0, 10.0, 0.0], 50.0)

        assert moves["during_swap"] == [5.0, 5.0, 5.0, 0.0]
        assert tool.transform.next_transform.move.call_args.args[0] == pytest.approx(
            [51.2, 59.3, 10.3, 0.0])


# _recover_from_swap_error

class TestRecoverFromSwapError:
    def test_saved_state_is_restored(self):
        tool = _make_native_toolchanger()
        gcmd = _build_gcmd()
        tool._recover_from_swap_error(True, gcmd)
        tool.gcode_move.reset_last_position.assert_called_once_with()
        tool.afc.gcode.run_script_from_command.assert_called_once_with(
            "RESTORE_GCODE_STATE NAME=_afc_toolchange MOVE=0")

    def test_unsaved_state_is_not_restored(self):
        tool = _make_native_toolchanger()
        tool._recover_from_swap_error(False, _build_gcmd())
        tool.gcode_move.reset_last_position.assert_not_called()
        tool.afc.gcode.run_script_from_command.assert_not_called()

    def test_without_detection_no_tool_is_active(self):
        tool = _make_native_toolchanger()
        ext = _make_native_tool(tool)
        tool.active_tool = ext
        tool.transform.tool = ext
        tool.detected_tool = ext
        tool.has_detection = False
        tool._recover_from_swap_error(False, _build_gcmd())
        assert tool.active_tool is None
        assert tool.transform.tool is None

    def test_with_detection_detected_tool_is_active(self):
        tool = _make_native_toolchanger()
        ext = _make_native_tool(tool)
        tool.detected_tool = ext
        tool.has_detection = True
        tool._recover_from_swap_error(False, _build_gcmd())
        assert tool.active_tool is ext
        assert tool.transform.tool is ext

    def test_recovery_goes_through_set_active_tool(self):
        tool = _make_native_toolchanger()
        ext = _make_native_tool(tool)
        tool.detected_tool = ext
        tool.has_detection = True
        tool._set_active_tool = MagicMock()
        tool._recover_from_swap_error(False, _build_gcmd())
        tool._set_active_tool.assert_called_once_with(ext)

    def test_with_detection_and_nothing_detected_no_tool_is_active(self):
        tool = _make_native_toolchanger()
        tool.active_tool = _make_native_tool(tool)
        tool.detected_tool = None
        tool.has_detection = True
        tool._recover_from_swap_error(False, _build_gcmd())
        assert tool.active_tool is None


# part fans

def _make_fan_tool(toolchanger, name="e0", th_name="extruder", number=0, fan_name="T0_partfan",
                   speed=0.0):
    ext = _make_native_tool(toolchanger, name, th_name, number)
    ext.fan_name = fan_name
    ext.fan = MagicMock()
    ext.fan.get_status.return_value = {"speed": speed}
    return ext


def _scripts(tool):
    return [c.args[0] for c in tool.afc.gcode.run_script_from_command.call_args_list]


class TestRegisterFanCommands:
    def test_registers_m106_and_m107(self):
        tool = _make_toolchanger()
        tool._register_fan_commands()
        assert tool.gcode._commands["M106"] == tool.cmd_M106
        assert tool.gcode._commands["M107"] == tool.cmd_M107

    def test_fan_section_conflicts_with_tool_fans(self):
        tool = _make_toolchanger()
        tool.printer._objects["fan"] = MagicMock()
        with pytest.raises(configparser.Error) as exc_info:
            tool._register_fan_commands()
        assert str(exc_info.value) == (
            "[AFC_Toolchanger my_tc] tools have a fan but a [fan] section exists. "
            "Use [fan_generic] for the tool fans and remove [fan].")
        assert "M106" not in tool.gcode._commands

    def test_ready_registers_commands_when_a_tool_has_a_fan(self):
        tool = _make_toolchanger()
        _make_fan_tool(tool, "e0", "extruder", 0)
        _make_native_tool(tool, "e1", "extruder1", 1).fan_name = None
        tool.handle_ready()
        assert "M106" in tool.gcode._commands
        assert "M107" in tool.gcode._commands

    def test_ready_does_not_register_commands_without_tool_fans(self):
        tool = _make_toolchanger()
        ext = _make_native_tool(tool)
        ext.fan_name = None
        tool.handle_ready()
        assert "M106" not in tool.gcode._commands
        assert "M107" not in tool.gcode._commands


class TestToolForFanCommand:
    def test_defaults_to_active_tool(self):
        tool = _make_toolchanger()
        tool.active_tool = _make_fan_tool(tool)
        assert tool._tool_for_fan_command(_build_gcmd()) == (True, tool.active_tool)

    def test_no_active_tool_gives_none(self):
        assert _make_toolchanger()._tool_for_fan_command(_build_gcmd()) == (True, None)

    def test_p_selects_tool_by_extruder_number(self):
        tool = _make_toolchanger()
        _make_fan_tool(tool, "e0", "extruder", 0)
        wanted = _make_fan_tool(tool, "e2", "extruder2", 2, "T2_partfan")
        tool.active_tool = tool.afc.tools["extruder"]
        assert tool._tool_for_fan_command(_build_gcmd({"P": 2})) == (True, wanted)

    def test_p_zero_is_a_tool_number_not_unset(self):
        tool = _make_toolchanger()
        first = _make_fan_tool(tool, "e0", "extruder", 0)
        tool.active_tool = _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan")
        assert tool._tool_for_fan_command(_build_gcmd({"P": 0})) == (True, first)

    def test_unknown_tool_number_is_ignored_with_a_warning(self):
        tool = _make_toolchanger()
        _make_fan_tool(tool)
        gcmd = _build_gcmd({"P": 5}, commandline="M106 P5")
        gcmd._command = "M106"
        assert tool._tool_for_fan_command(gcmd) == (False, None)
        assert tool.logger.messages == [
            ("warning", "No tool with number 5 in [AFC_Toolchanger my_tc], ignoring M106 P5")]


class TestSetFanSpeed:
    def test_sets_the_tools_fan(self):
        tool = _make_toolchanger()
        ext = _make_fan_tool(tool, fan_name="T0_partfan")
        tool._set_fan_speed(ext, 0.5, _build_gcmd())
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T0_partfan SPEED=0.5"]
        assert tool.pending_fan_speed is None

    def test_no_tool_keeps_speed_for_the_next_tool(self):
        tool = _make_toolchanger()
        tool._set_fan_speed(None, 0.75, _build_gcmd())
        assert _scripts(tool) == []
        assert tool.pending_fan_speed == 0.75

    def test_tool_without_fan_keeps_speed_for_the_next_tool(self):
        tool = _make_toolchanger()
        ext = _make_native_tool(tool)
        ext.fan_name = None
        tool._set_fan_speed(ext, 0.25, _build_gcmd())
        assert _scripts(tool) == []
        assert tool.pending_fan_speed == 0.25


class TestStopFan:
    def test_stops_the_fan_and_returns_its_speed(self):
        tool = _make_toolchanger()
        owner = _make_fan_tool(tool, "e0", "extruder", 0, "T0_partfan", speed=0.7)
        tool.fan_tool = owner
        assert tool._stop_fan(_build_gcmd()) == 0.7
        owner.fan.get_status.assert_called_once_with(0)
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T0_partfan SPEED=0.0"]
        assert tool.fan_tool is owner

    def test_no_fan_owner_returns_none_and_runs_nothing(self):
        tool = _make_toolchanger()
        assert tool._stop_fan(_build_gcmd()) is None
        assert _scripts(tool) == []


class TestTransferFan:
    def test_no_new_tool_does_nothing(self):
        tool = _make_toolchanger()
        tool.pending_fan_speed = 0.5
        tool._transfer_fan(None, _build_gcmd())
        assert _scripts(tool) == []
        assert tool.pending_fan_speed == 0.5
        assert tool.fan_tool is None

    def test_docking_stops_the_fan_and_keeps_its_speed_for_the_next_tool(self):
        tool = _make_toolchanger()
        old = _make_fan_tool(tool, "e0", "extruder", 0, "T0_partfan", speed=0.6)
        tool.fan_tool = old
        tool.pending_fan_speed = 0.2
        tool._transfer_fan(None, _build_gcmd())
        old.fan.get_status.assert_called_once_with(0)
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T0_partfan SPEED=0.0"]
        assert tool.pending_fan_speed == 0.6
        assert tool.fan_tool is None

    def test_the_kept_speed_goes_to_the_next_tools_fan(self):
        tool = _make_toolchanger()
        old = _make_fan_tool(tool, "e0", "extruder", 0, "T0_partfan", speed=0.6)
        new = _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan")
        tool.fan_tool = old
        tool._transfer_fan(None, _build_gcmd())
        tool.afc.gcode.run_script_from_command.reset_mock()
        tool._transfer_fan(new, _build_gcmd())
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T1_partfan SPEED=0.6"]
        assert tool.pending_fan_speed is None
        assert tool.fan_tool is new

    def test_new_tool_without_fan_releases_the_old_fan(self):
        tool = _make_toolchanger()
        ext = _make_native_tool(tool)
        ext.fan_name = None
        old = _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan", speed=0.6)
        tool.fan_tool = old
        tool._transfer_fan(ext, _build_gcmd())
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T1_partfan SPEED=0.0"]
        assert tool.fan_tool is None
        assert tool.pending_fan_speed == 0.6

    def test_new_tool_without_fan_and_no_fan_owner_does_nothing(self):
        tool = _make_toolchanger()
        ext = _make_native_tool(tool)
        ext.fan_name = None
        tool.pending_fan_speed = 0.3
        tool._transfer_fan(ext, _build_gcmd())
        assert _scripts(tool) == []
        assert tool.fan_tool is None
        assert tool.pending_fan_speed == 0.3

    def test_reselecting_the_old_fan_tool_applies_the_released_speed(self):
        tool = _make_toolchanger()
        fanless = _make_native_tool(tool, "e1", "extruder1", 1)
        fanless.fan_name = None
        first = _make_fan_tool(tool, "e0", "extruder", 0, "T0_partfan", speed=0.6)
        tool.fan_tool = first
        tool._transfer_fan(fanless, _build_gcmd())
        tool.pending_fan_speed = 0.0
        tool.afc.gcode.run_script_from_command.reset_mock()
        tool._transfer_fan(first, _build_gcmd())
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T0_partfan SPEED=0.0"]
        assert tool.fan_tool is first

    def test_new_tool_that_already_owns_the_fan_does_nothing(self):
        tool = _make_toolchanger()
        ext = _make_fan_tool(tool, speed=0.6)
        tool.fan_tool = ext
        tool._transfer_fan(ext, _build_gcmd())
        assert _scripts(tool) == []

    def test_first_fan_gets_pending_speed(self):
        tool = _make_toolchanger()
        tool.pending_fan_speed = 0.8
        new = _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan")
        tool._transfer_fan(new, _build_gcmd())
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T1_partfan SPEED=0.8"]
        assert tool.pending_fan_speed is None
        assert tool.fan_tool is new

    def test_first_fan_without_pending_speed_is_left_alone(self):
        tool = _make_toolchanger()
        new = _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan")
        tool._transfer_fan(new, _build_gcmd())
        assert _scripts(tool) == []
        assert tool.fan_tool is new

    def test_speed_moves_from_old_fan_to_new_fan(self):
        tool = _make_toolchanger()
        old = _make_fan_tool(tool, "e0", "extruder", 0, "T0_partfan", speed=0.4)
        new = _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan")
        tool.fan_tool = old
        tool.pending_fan_speed = 0.9
        tool._transfer_fan(new, _build_gcmd())
        old.fan.get_status.assert_called_once_with(0)
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T0_partfan SPEED=0.0",
                                  "SET_FAN_SPEED FAN=T1_partfan SPEED=0.4"]
        assert tool.fan_tool is new
        assert tool.pending_fan_speed is None

    def test_stopped_old_fan_starts_new_fan_stopped(self):
        tool = _make_toolchanger()
        old = _make_fan_tool(tool, "e0", "extruder", 0, "T0_partfan", speed=0.0)
        new = _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan")
        tool.fan_tool = old
        tool._transfer_fan(new, _build_gcmd())
        assert _scripts(tool)[-1] == "SET_FAN_SPEED FAN=T1_partfan SPEED=0.0"


class TestCmdM106:
    def test_defaults_to_full_speed_on_active_tool(self):
        tool = _make_toolchanger()
        tool.active_tool = _make_fan_tool(tool, fan_name="T0_partfan")
        tool.cmd_M106(_build_gcmd())
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T0_partfan SPEED=1.0"]

    def test_speed_is_scaled_from_0_255(self):
        tool = _make_toolchanger()
        tool.active_tool = _make_fan_tool(tool, fan_name="T0_partfan")
        tool.cmd_M106(_build_gcmd({"S": 51}))
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T0_partfan SPEED=0.2"]

    def test_zero_speed_turns_fan_off(self):
        tool = _make_toolchanger()
        tool.active_tool = _make_fan_tool(tool, fan_name="T0_partfan")
        tool.cmd_M106(_build_gcmd({"S": 0}))
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T0_partfan SPEED=0.0"]

    def test_negative_speed_raises(self):
        tool = _make_toolchanger()
        tool.active_tool = _make_fan_tool(tool)
        with pytest.raises(Exception):
            tool.cmd_M106(_build_gcmd({"S": -1}))
        assert _scripts(tool) == []

    def test_p_targets_another_tools_fan(self):
        tool = _make_toolchanger()
        tool.active_tool = _make_fan_tool(tool, "e0", "extruder", 0, "T0_partfan")
        _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan")
        tool.cmd_M106(_build_gcmd({"S": 255, "P": 1}))
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T1_partfan SPEED=1.0"]

    def test_unknown_p_is_ignored(self):
        tool = _make_toolchanger()
        tool.active_tool = _make_fan_tool(tool, fan_name="T0_partfan")
        tool.pending_fan_speed = 0.3
        tool.cmd_M106(_build_gcmd({"S": 255, "P": 2}))
        assert _scripts(tool) == []
        assert tool.pending_fan_speed == 0.3

    def test_without_active_tool_speed_waits_for_next_tool(self):
        tool = _make_toolchanger()
        tool.cmd_M106(_build_gcmd({"S": 102}))
        assert _scripts(tool) == []
        assert tool.pending_fan_speed == pytest.approx(0.4)


class TestCmdM107:
    def test_turns_off_active_tools_fan(self):
        tool = _make_toolchanger()
        tool.active_tool = _make_fan_tool(tool, fan_name="T0_partfan")
        tool.cmd_M107(_build_gcmd())
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T0_partfan SPEED=0.0"]

    def test_p_targets_another_tools_fan(self):
        tool = _make_toolchanger()
        tool.active_tool = _make_fan_tool(tool, "e0", "extruder", 0, "T0_partfan")
        _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan")
        tool.cmd_M107(_build_gcmd({"P": 1}))
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T1_partfan SPEED=0.0"]

    def test_unknown_p_is_ignored(self):
        tool = _make_toolchanger()
        tool.active_tool = _make_fan_tool(tool, fan_name="T0_partfan")
        tool.pending_fan_speed = 0.3
        tool.cmd_M107(_build_gcmd({"P": 3}))
        assert _scripts(tool) == []
        assert tool.pending_fan_speed == 0.3

    def test_without_active_tool_clears_to_pending_zero(self):
        tool = _make_toolchanger()
        tool.pending_fan_speed = 0.7
        tool.cmd_M107(_build_gcmd())
        assert tool.pending_fan_speed == 0.0


# ── cmd_AFC_SET_TOOLHEAD_LED ────────────────────────────────────────────────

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

def _exec_afc_toolchanger_with_blocked_dependency(blocked_module_name):
    """Execute a throw-away copy of extras/AFC_Toolchanger.py's module-level code
    with `blocked_module_name` forced to fail import, to exercise the file's
    top-level ``try: from X import Y / except: raise error(...)`` guards.

    This never touches the real, already-imported ``extras.AFC_Toolchanger``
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
        """The very first guard imports ERROR_STR itself from AFC_utils, so
        it can't use ERROR_STR.format(...) in its own except clause."""
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_toolchanger_with_blocked_dependency("extras.AFC_utils")
        assert str(exc_info.value).startswith(
            "Error when trying to import AFC_utils.ERROR_STR"
        )

    def test_afc_unit_import_failure_raises_configparser_error(self):
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_toolchanger_with_blocked_dependency("extras.AFC_unit")
        assert str(exc_info.value).startswith(
            "Error trying to import AFC_unit, please rerun install-afc.sh"
        )

    def test_afc_import_failure_raises_configparser_error(self):
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_toolchanger_with_blocked_dependency("extras.AFC")
        assert str(exc_info.value).startswith(
            "Error trying to import AFC, please rerun install-afc.sh"
        )

    def test_afc_lane_import_failure_raises_configparser_error(self):
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_toolchanger_with_blocked_dependency("extras.AFC_lane")
        assert str(exc_info.value).startswith(
            "Error trying to import AFC_lane, please rerun install-afc.sh"
        )

    def test_afc_dock_path_import_failure_raises_configparser_error(self):
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_toolchanger_with_blocked_dependency("extras.AFC_dock_path")
        assert str(exc_info.value).startswith(
            "Error trying to import AFC_dock_path, please rerun install-afc.sh"
        )

    def test_afc_dock_position_import_failure_raises_configparser_error(self):
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_toolchanger_with_blocked_dependency("extras.AFC_dock_position")
        assert str(exc_info.value).startswith(
            "Error trying to import AFC_dock_position, please rerun install-afc.sh"
        )

    def test_afc_respond_import_failure_raises_configparser_error(self):
        # AFC_dock_path is already imported, so this reaches the guard of this module
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_toolchanger_with_blocked_dependency("extras.AFC_respond")
        assert str(exc_info.value).startswith(
            "Error trying to import AFC_respond, please rerun install-afc.sh"
        )

    def test_afc_z_probe_import_failure_raises_configparser_error(self):
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_toolchanger_with_blocked_dependency("extras.AFC_z_probe")
        assert str(exc_info.value).startswith(
            "Error trying to import AFC_z_probe, please rerun install-afc.sh"
        )


# z probe

Z_PROBE_VALUES = {"z_probe": "cartographer", "z_probe_x": 175, "z_probe_y": 160}


class TestReadZProbeConfig:
    def test_no_probe_when_the_option_is_not_set(self):
        tool = _make_toolchanger()
        assert tool.z_probe_name is None
        assert tool.z_probe is None

    def test_the_probe_is_created_from_the_name(self):
        from extras.AFC_z_probe import CartographerZProbe
        tool = _make_toolchanger(values=Z_PROBE_VALUES)
        assert tool.z_probe_name == "cartographer"
        assert isinstance(tool.z_probe, CartographerZProbe)
        assert tool.z_probe.afc is tool.afc

    def test_the_beacon_probe_is_created_from_the_name(self):
        from extras.AFC_z_probe import BeaconZProbe
        tool = _make_toolchanger(values={**Z_PROBE_VALUES, "z_probe": "beacon"})
        assert isinstance(tool.z_probe, BeaconZProbe)

    def test_the_tap_probe_is_created_from_the_name(self):
        from extras.AFC_z_probe import TapZProbe
        tool = _make_toolchanger(values={**Z_PROBE_VALUES, "z_probe": "tap"})
        assert isinstance(tool.z_probe, TapZProbe)

    def test_defaults(self):
        tool = _make_toolchanger(values=Z_PROBE_VALUES)
        assert tool.z_probe_temp == 150.0
        assert tool.z_probe_height == 10.0
        assert tool.z_probe_speed == 150.0
        assert tool.z_probe_lift_speed == 10.0

    def test_preheating_the_next_tool_is_off_by_default(self):
        tool = _make_toolchanger(values=Z_PROBE_VALUES)
        assert tool.z_probe_preheat_next is False

    def test_preheating_the_next_tool_can_be_turned_on(self):
        tool = _make_toolchanger(values={**Z_PROBE_VALUES, "z_probe_preheat_next": True})
        assert tool.z_probe_preheat_next is True

    def test_docking_after_the_probe_is_on_by_default(self):
        tool = _make_toolchanger(values=Z_PROBE_VALUES)
        assert tool.z_probe_dock_after is True

    def test_docking_after_the_probe_can_be_turned_off(self):
        tool = _make_toolchanger(values={**Z_PROBE_VALUES, "z_probe_dock_after": False})
        assert tool.z_probe_dock_after is False

    def test_docking_is_not_read_without_a_probe(self):
        tool = _make_toolchanger()
        assert not hasattr(tool, "z_probe_dock_after")

    def test_preheating_is_not_read_without_a_probe(self):
        tool = _make_toolchanger()
        assert not hasattr(tool, "z_probe_preheat_next")

    def test_values_come_from_the_config(self):
        values = {**Z_PROBE_VALUES, "z_probe_temp": 170, "z_probe_height": 6,
                  "z_probe_speed": 200, "z_probe_lift_speed": 5}
        tool = _make_toolchanger(values=values)
        assert tool.z_probe_x == 175.0
        assert tool.z_probe_y == 160.0
        assert tool.z_probe_temp == 170.0
        assert tool.z_probe_height == 6.0
        assert tool.z_probe_speed == 200.0
        assert tool.z_probe_lift_speed == 5.0

    def test_an_unknown_probe_raises(self):
        values = {**Z_PROBE_VALUES, "z_probe": "magic"}
        with pytest.raises(Exception, match="z_probe 'magic' is not supported. Use one of: "
                                            "beacon, cartographer, tap"):
            _make_toolchanger(values=values)

    def test_the_probe_position_is_required(self):
        values = {"z_probe": "cartographer", "z_probe_y": 160}
        with pytest.raises(Exception, match="z_probe_x"):
            _make_toolchanger(values=values)
        values = {"z_probe": "cartographer", "z_probe_x": 175}
        with pytest.raises(Exception, match="z_probe_y"):
            _make_toolchanger(values=values)

    def test_the_position_is_not_read_without_a_probe(self):
        tool = _make_toolchanger()
        assert not hasattr(tool, "z_probe_x")

    def test_registers_the_calibrate_command(self):
        tool = _make_toolchanger()
        names = [c.args[1] for c in tool.functions.register_commands.call_args_list]
        assert "AFC_CALIBRATE_TOOL_Z" in names


def _make_z_tool(tools=2, homed=True, printing=False, values=None):
    tool = _make_toolchanger(values=values or Z_PROBE_VALUES)
    exts = [_make_native_tool(tool, f"e{i}", "extruder" if i == 0 else f"extruder{i}", i)
            for i in range(tools)]
    for ext in exts:
        ext.fullname = f"AFC_extruder {ext.name}"
        ext.gcode_z_offset = 0.0
    tool.function.is_homed.return_value = homed
    tool.function.in_print.return_value = printing
    tool.afc.run_script = MagicMock()
    tool.afc.toolhead = MagicMock()
    tool.afc.function.ConfigRewrite = MagicMock()
    tool.afc.wipe = False
    tool.afc.wipe_cmd = "AFC_BRUSH"
    tool.z_probe = MagicMock()
    return tool, exts


class TestProbeToolZ:
    def test_the_sequence_of_a_tool_that_is_not_first(self):
        tool, exts = _make_z_tool()
        events = []
        tool.afc.run_script.side_effect = lambda s, g: events.append(s)
        tool.afc.toolhead.manual_move.side_effect = lambda c, s: events.append((c, s))
        tool.z_probe.probe.side_effect = lambda g: events.append("probe") or 0.25
        gcmd = _build_gcmd()

        assert tool._probe_tool_z(exts[1], 150.0, False, None, gcmd) == 0.25

        assert events == [
            "AFC_SELECT_TOOL TOOL=extruder1",
            "M104 S150.0",
            ([175.0, 160.0, None], 150.0),
            ([None, None, 10.0], 10.0),
            "M109 S150.0",
            "probe",
            "M104 S0",
            ([None, None, 10.0], 10.0)]
        tool.z_probe.home.assert_not_called()
        tool.z_probe.probe.assert_called_once_with(gcmd)

    def test_the_first_tool_homes_before_it_probes(self):
        tool, exts = _make_z_tool()
        events = []
        tool.z_probe.home.side_effect = lambda g: events.append("home")
        tool.z_probe.probe.side_effect = lambda g: events.append("probe") or 0.0
        gcmd = _build_gcmd()
        tool._probe_tool_z(exts[0], 150.0, True, None, gcmd)
        assert events == ["home", "probe"]
        tool.z_probe.home.assert_called_once_with(gcmd)

    def test_the_selection_and_temperature_use_the_given_values(self):
        tool, exts = _make_z_tool()
        tool.z_probe.probe.return_value = 0.0
        gcmd = _build_gcmd()
        tool._probe_tool_z(exts[1], 175.0, False, None, gcmd)
        assert [c.args for c in tool.afc.run_script.call_args_list] == [
            ("AFC_SELECT_TOOL TOOL=extruder1", gcmd), ("M104 S175.0", gcmd),
            ("M109 S175.0", gcmd), ("M104 S0", gcmd)]

    def test_logs_the_tool_being_measured(self):
        tool, exts = _make_z_tool()
        tool.z_probe.probe.return_value = 0.0
        tool._probe_tool_z(exts[1], 150.0, False, None, _build_gcmd())
        assert tool.logger.messages == [
            ("info", "my_tc measuring Z of e1"),
            ("info", "my_tc waiting for e1 to reach 150C before probing")]

    def _run_events(self, tool, ext, next_tool=None):
        events = []
        tool.afc.run_script.side_effect = lambda s, g: events.append(s)
        tool.afc.toolhead.manual_move.side_effect = lambda c, s: events.append("move")
        tool.z_probe.probe.side_effect = lambda g: events.append("probe") or 0.0
        tool._probe_tool_z(ext, 150.0, False, next_tool, _build_gcmd())
        return events

    def test_without_wipe_the_heater_wait_comes_after_the_travel(self):
        tool, exts = _make_z_tool()
        assert self._run_events(tool, exts[1]) == [
            "AFC_SELECT_TOOL TOOL=extruder1", "M104 S150.0", "move", "move", "M109 S150.0",
            "probe", "M104 S0", "move"]

    def test_wipe_waits_for_the_heat_then_brushes_before_the_travel(self):
        tool, exts = _make_z_tool()
        tool.afc.wipe = True
        assert self._run_events(tool, exts[1]) == [
            "AFC_SELECT_TOOL TOOL=extruder1", "M104 S150.0", "M109 S150.0",
            "AFC_BRUSH EXTRUDER=e1", "move", "move", "probe", "M104 S0", "move"]

    def test_wipe_logs_the_wait_and_the_brush_in_order(self):
        tool, exts = _make_z_tool()
        tool.afc.wipe = True
        tool.z_probe.probe.return_value = 0.0
        tool._probe_tool_z(exts[1], 172.5, False, None, _build_gcmd())
        assert tool.logger.messages == [
            ("info", "my_tc measuring Z of e1"),
            ("info", "my_tc waiting for e1 to reach 172.5C before probing"),
            ("info", "my_tc wiping e1 on the brush")]

    def test_wipe_uses_the_configured_wipe_macro(self):
        tool, exts = _make_z_tool()
        tool.afc.wipe = True
        tool.afc.wipe_cmd = "MY_WIPE"
        tool.z_probe.probe.return_value = 0.0
        tool._probe_tool_z(exts[1], 150.0, False, None, _build_gcmd())
        scripts = [c.args[0] for c in tool.afc.run_script.call_args_list]
        assert "MY_WIPE EXTRUDER=e1" in scripts
        assert "AFC_BRUSH EXTRUDER=e1" not in scripts

    def test_wipe_without_a_wipe_macro_does_not_brush(self):
        tool, exts = _make_z_tool()
        tool.afc.wipe = True
        tool.afc.wipe_cmd = None
        events = self._run_events(tool, exts[1])
        assert events == [
            "AFC_SELECT_TOOL TOOL=extruder1", "M104 S150.0", "move", "move", "M109 S150.0",
            "probe", "M104 S0", "move"]

    def test_a_wipe_macro_with_wipe_disabled_does_not_brush(self):
        tool, exts = _make_z_tool()
        tool.afc.wipe = False
        tool.afc.wipe_cmd = "AFC_BRUSH"
        events = self._run_events(tool, exts[1])
        assert not any(e.startswith("AFC_BRUSH") for e in events)
        assert events.index("move") < events.index("M109 S150.0")

    def test_the_next_tool_heats_after_this_one_is_hot_and_before_the_probe(self):
        tool, exts = _make_z_tool(tools=3, values={**Z_PROBE_VALUES, "z_probe_preheat_next": True})
        events = self._run_events(tool, exts[1], exts[2])
        assert events == [
            "AFC_SELECT_TOOL TOOL=extruder1", "M104 S150.0", "move", "move", "M109 S150.0",
            "SET_HEATER_TEMPERATURE HEATER=extruder2 TARGET=150.0", "probe", "M104 S0", "move"]

    def test_the_next_tool_is_not_heated_without_the_option(self):
        tool, exts = _make_z_tool(tools=3)
        events = self._run_events(tool, exts[1], exts[2])
        assert not any(e.startswith("SET_HEATER_TEMPERATURE") for e in events)

    def test_the_last_tool_has_no_next_tool_to_heat(self):
        tool, exts = _make_z_tool(values={**Z_PROBE_VALUES, "z_probe_preheat_next": True})
        events = self._run_events(tool, exts[1], None)
        assert not any(e.startswith("SET_HEATER_TEMPERATURE") for e in events)

    def test_the_next_tool_heats_to_the_given_temperature(self):
        tool, exts = _make_z_tool(values={**Z_PROBE_VALUES, "z_probe_preheat_next": True})
        tool.z_probe.probe.return_value = 0.0
        gcmd = _build_gcmd()
        tool._probe_tool_z(exts[0], 190.0, True, exts[1], gcmd)
        assert ("SET_HEATER_TEMPERATURE HEATER=extruder1 TARGET=190.0", gcmd) in [
            c.args for c in tool.afc.run_script.call_args_list]


class TestWaitForTemp:
    def test_logs_the_hotend_being_waited_on_then_waits(self):
        tool, exts = _make_z_tool()
        events = []
        tool.afc.run_script.side_effect = lambda s, g: events.append(
            (s, list(tool.logger.messages)))
        gcmd = _build_gcmd()
        tool._wait_for_temp(exts[1], 180.0, gcmd)
        assert events == [("M109 S180.0",
                           [("info", "my_tc waiting for e1 to reach 180C before probing")])]
        tool.afc.run_script.assert_called_once_with("M109 S180.0", gcmd)

    def test_a_fractional_temperature_keeps_its_decimals(self):
        tool, exts = _make_z_tool()
        tool._wait_for_temp(exts[0], 172.5, _build_gcmd())
        assert tool.logger.messages == [
            ("info", "my_tc waiting for e0 to reach 172.5C before probing")]


class TestPreheatOff:
    def test_turns_off_the_heater_of_each_tool(self):
        tool, exts = _make_z_tool(tools=3)
        gcmd = _build_gcmd()
        tool._preheat_off(exts[1:], gcmd)
        assert [c.args for c in tool.afc.run_script.call_args_list] == [
            ("SET_HEATER_TEMPERATURE HEATER=extruder1 TARGET=0", gcmd),
            ("SET_HEATER_TEMPERATURE HEATER=extruder2 TARGET=0", gcmd)]
        assert tool.logger.messages == []

    def test_no_tools_runs_nothing(self):
        tool, _ = _make_z_tool()
        tool._preheat_off([], _build_gcmd())
        tool.afc.run_script.assert_not_called()

    def test_a_failure_is_logged_and_the_rest_are_still_turned_off(self):
        tool, exts = _make_z_tool(tools=3)
        tool.afc.run_script.side_effect = [tool.printer.command_error("no heater"), None]
        gcmd = _build_gcmd()
        tool._preheat_off(exts[1:], gcmd)
        assert tool.afc.run_script.call_count == 2
        assert tool.afc.run_script.call_args_list[1].args == (
            "SET_HEATER_TEMPERATURE HEATER=extruder2 TARGET=0", gcmd)
        assert tool.logger.messages == [
            ("error", "my_tc could not turn the heater of e1 off: no heater")]


class TestHeaterOff:
    def test_turns_the_heater_off(self):
        tool, _ = _make_z_tool()
        gcmd = _build_gcmd()
        tool._heater_off(gcmd)
        tool.afc.run_script.assert_called_once_with("M104 S0", gcmd)
        assert tool.logger.messages == []

    def test_a_failure_is_logged_not_raised(self):
        tool, _ = _make_z_tool()
        tool.afc.run_script.side_effect = tool.printer.command_error("no heater")
        tool._heater_off(_build_gcmd())
        assert tool.logger.messages == [
            ("error", "my_tc could not turn the heater off: no heater")]


class TestSetToolZOffset:
    def test_applies_and_saves_the_offset(self):
        tool, exts = _make_z_tool()
        exts[1].gcode_z_offset = 0.01
        tool._set_tool_z_offset(exts[1], 0.0412, True)
        assert exts[1].gcode_z_offset == 0.0412
        tool.afc.function.ConfigRewrite.assert_called_once_with(
            "AFC_extruder e1", "gcode_z_offset", 0.0412,
            "\n e1 gcode_z_offset: New: 0.0412 Old: 0.01")
        assert tool.logger.messages == []

    def test_applies_the_offset_without_saving(self):
        tool, exts = _make_z_tool()
        exts[1].gcode_z_offset = 0.02
        tool._set_tool_z_offset(exts[1], -0.01, False)
        assert exts[1].gcode_z_offset == -0.01
        tool.afc.function.ConfigRewrite.assert_not_called()
        assert tool.logger.messages == [
            ("info", "my_tc e1 gcode_z_offset: New: -0.01 Old: 0.02 (not saved)")]


class TestConfirmToolZ:
    def test_tells_what_will_happen_and_offers_both_ways_to_start(self):
        tool, exts = _make_z_tool()
        tool._confirm_tool_z(exts, 162.5, _build_gcmd())
        assert tool.logger.messages == [("raw", f"// action:{line}") for line in (
            "prompt_begin Tool Z calibration",
            "prompt_text This picks up e0, e1 in turn, heats each to 162.5C and touches the bed "
            "at X175 Y160.",
            "prompt_text The Z offsets are set relative to e0.",
            "prompt_text Make sure the bed is clear and the nozzles are clean before starting.",
            "prompt_button Start and save|AFC_CALIBRATE_TOOL_Z TEMP=162.5 SAVE=1|primary",
            "prompt_button Start without saving|AFC_CALIBRATE_TOOL_Z TEMP=162.5 SAVE=0|secondary",
            "prompt_footer_button Back|AFC_CALIBRATION|info",
            "prompt_footer_button Cancel|RESPOND TYPE=command MSG=action:prompt_end|warning",
            "prompt_show")]


class TestCmdAFCCalibrateToolZ:
    def test_prompt_only_asks_and_neither_heats_nor_moves(self):
        tool, exts = _make_z_tool()
        exts[0].tool_number, exts[1].tool_number = 1, 0
        tool._confirm_tool_z = MagicMock()
        gcmd = _build_gcmd({"PROMPT": "1", "TEMP": "170"})
        tool.cmd_AFC_CALIBRATE_TOOL_Z(gcmd)
        tool._confirm_tool_z.assert_called_once_with([exts[1], exts[0]], 170.0, gcmd)
        tool.afc.run_script.assert_not_called()
        tool.afc.toolhead.manual_move.assert_not_called()
        tool.z_probe.probe.assert_not_called()
        assert tool.logger.messages == []

    def test_prompt_is_refused_like_the_calibration_itself(self):
        tool, _ = _make_z_tool(homed=False)
        with pytest.raises(Exception) as exc:
            tool.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd({"PROMPT": "1"}))
        assert str(exc.value) == "Home the printer before calibrating the tool Z offsets"
        assert tool.logger.messages == []

    @pytest.mark.parametrize("params", [{}, {"PROMPT": "0"}])
    def test_without_prompt_it_closes_the_dialog_and_starts(self, params):
        tool, _ = _make_z_tool()
        self._probe_results(tool, [0.0, 0.05])
        tool.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd(params))
        assert tool.logger.messages == [
            ("raw", "// action:prompt_end"),
            ("info", "my_tc measuring Z of e0"),
            ("info", "my_tc waiting for e0 to reach 150C before probing"),
            ("info", "my_tc measuring Z of e1"),
            ("info", "my_tc waiting for e1 to reach 150C before probing"),
            ("info", "my_tc docking e1")]
        assert tool.z_probe.probe.call_count == 2

    def _probe_results(self, tool, results):
        tool.z_probe.probe.side_effect = results

    def test_no_probe_refuses(self):
        tool, _ = _make_z_tool()
        tool.z_probe = None
        gcmd = _build_gcmd()
        with pytest.raises(Exception):
            tool.cmd_AFC_CALIBRATE_TOOL_Z(gcmd)
        gcmd.error.assert_called_once_with("[AFC_Toolchanger my_tc] has no z_probe set")

    def test_not_homed_refuses(self):
        tool, _ = _make_z_tool(homed=False)
        gcmd = _build_gcmd()
        with pytest.raises(Exception):
            tool.cmd_AFC_CALIBRATE_TOOL_Z(gcmd)
        gcmd.error.assert_called_once_with(
            "Home the printer before calibrating the tool Z offsets")
        tool.function.is_homed.assert_called_once_with(for_move=True)
        tool.afc.run_script.assert_not_called()

    def test_during_a_print_refuses(self):
        tool, _ = _make_z_tool(printing=True)
        gcmd = _build_gcmd()
        with pytest.raises(Exception):
            tool.cmd_AFC_CALIBRATE_TOOL_Z(gcmd)
        gcmd.error.assert_called_once_with("Can't calibrate the tool Z offsets during a print")
        tool.afc.run_script.assert_not_called()

    def test_no_tools_refuses(self):
        tool, _ = _make_z_tool(tools=0)
        gcmd = _build_gcmd()
        with pytest.raises(Exception):
            tool.cmd_AFC_CALIBRATE_TOOL_Z(gcmd)
        gcmd.error.assert_called_once_with("[AFC_Toolchanger my_tc] has no tools to calibrate")

    def test_offsets_are_relative_to_the_first_tool(self):
        tool, exts = _make_z_tool(tools=3)
        self._probe_results(tool, [0.02, 0.0534, -0.0111])
        tool.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        assert [e.gcode_z_offset for e in exts] == [0.0, 0.0334, -0.0311]

    def test_the_first_tool_is_the_one_with_the_lowest_tool_number(self):
        tool, exts = _make_z_tool(tools=2)
        exts[0].tool_number = 1
        exts[1].tool_number = 0
        self._probe_results(tool, [0.1, 0.3])
        tool.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        selected = [c.args[0] for c in tool.afc.run_script.call_args_list
                    if c.args[0].startswith("AFC_SELECT_TOOL")]
        assert selected == ["AFC_SELECT_TOOL TOOL=extruder1", "AFC_SELECT_TOOL TOOL=extruder"]
        assert exts[1].gcode_z_offset == 0.0
        assert exts[0].gcode_z_offset == 0.2

    def test_saves_the_offsets_by_default(self):
        tool, exts = _make_z_tool()
        self._probe_results(tool, [0.0, 0.05])
        tool.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        assert [c.args for c in tool.afc.function.ConfigRewrite.call_args_list] == [
            ("AFC_extruder e0", "gcode_z_offset", 0.0,
             "\n e0 gcode_z_offset: New: 0.0 Old: 0.0"),
            ("AFC_extruder e1", "gcode_z_offset", 0.05,
             "\n e1 gcode_z_offset: New: 0.05 Old: 0.0")]

    def test_save_zero_only_applies_the_offsets(self):
        tool, exts = _make_z_tool()
        self._probe_results(tool, [0.0, 0.05])
        tool.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd({"SAVE": "0"}))
        assert exts[1].gcode_z_offset == 0.05
        tool.afc.function.ConfigRewrite.assert_not_called()

    def test_uses_the_configured_temperature_by_default(self):
        tool, _ = _make_z_tool()
        self._probe_results(tool, [0.0, 0.0])
        tool.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        heats = [c.args[0] for c in tool.afc.run_script.call_args_list
                 if c.args[0].startswith("M109")]
        assert heats == ["M109 S150.0", "M109 S150.0"]

    def test_the_temp_parameter_overrides_the_configured_temperature(self):
        tool, _ = _make_z_tool()
        self._probe_results(tool, [0.0, 0.0])
        tool.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd({"TEMP": "190"}))
        heats = [c.args[0] for c in tool.afc.run_script.call_args_list
                 if c.args[0].startswith("M109")]
        assert heats == ["M109 S190.0", "M109 S190.0"]

    def test_only_the_first_tool_homes(self):
        tool, _ = _make_z_tool(tools=3)
        self._probe_results(tool, [0.0, 0.0, 0.0])
        gcmd = _build_gcmd()
        tool.cmd_AFC_CALIBRATE_TOOL_Z(gcmd)
        tool.z_probe.home.assert_called_once_with(gcmd)
        assert tool.z_probe.probe.call_count == 3

    def test_the_heater_is_turned_off_at_the_end(self):
        tool, _ = _make_z_tool()
        self._probe_results(tool, [0.0, 0.0])
        tool.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        scripts = [c.args[0] for c in tool.afc.run_script.call_args_list]
        assert scripts[-2:] == ["M104 S0", "AFC_UNSELECT_TOOL"]

    def test_the_last_tool_is_docked_after_the_offsets_are_saved(self):
        tool, exts = _make_z_tool()
        events = []
        tool.afc.function.ConfigRewrite.side_effect = lambda *a: events.append("saved")
        tool.afc.run_script.side_effect = lambda s, g: events.append(s)
        self._probe_results(tool, [0.0, 0.05])
        gcmd = _build_gcmd()
        tool.cmd_AFC_CALIBRATE_TOOL_Z(gcmd)
        assert events[-3:] == ["saved", "saved", "AFC_UNSELECT_TOOL"]
        assert tool.afc.run_script.call_args_list[-1].args == ("AFC_UNSELECT_TOOL", gcmd)
        assert tool.logger.messages[-1] == ("info", "my_tc docking e1")

    def test_the_tool_stays_mounted_when_docking_after_is_off(self):
        tool, exts = _make_z_tool(values={**Z_PROBE_VALUES, "z_probe_dock_after": False})
        self._probe_results(tool, [0.0, 0.05])
        tool.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        scripts = [c.args[0] for c in tool.afc.run_script.call_args_list]
        assert "AFC_UNSELECT_TOOL" not in scripts
        assert scripts[-1] == "M104 S0"
        assert not any(msg == ("info", "my_tc docking e1") for msg in tool.logger.messages)

    def test_a_failed_dock_keeps_the_applied_offsets(self):
        tool, exts = _make_z_tool()
        self._probe_results(tool, [0.0, 0.05])
        tool.afc.run_script.side_effect = (
            lambda s, g: (_ for _ in ()).throw(tool.printer.command_error("dock failed"))
            if s == "AFC_UNSELECT_TOOL" else None)
        with pytest.raises(Exception, match="dock failed"):
            tool.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        assert [e.gcode_z_offset for e in exts] == [0.0, 0.05]
        assert tool.afc.function.ConfigRewrite.call_count == 2

    def test_each_tool_is_given_the_tool_measured_after_it(self):
        tool, exts = _make_z_tool(tools=3, values={**Z_PROBE_VALUES, "z_probe_preheat_next": True})
        self._probe_results(tool, [0.0, 0.0, 0.0])
        tool.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        heats = [c.args[0] for c in tool.afc.run_script.call_args_list
                 if c.args[0].startswith("SET_HEATER_TEMPERATURE")
                 and "TARGET=150" in c.args[0]]
        assert heats == ["SET_HEATER_TEMPERATURE HEATER=extruder1 TARGET=150.0",
                         "SET_HEATER_TEMPERATURE HEATER=extruder2 TARGET=150.0"]

    def test_preheated_heaters_are_turned_off_at_the_end_when_the_option_is_on(self):
        tool, exts = _make_z_tool(tools=3, values={**Z_PROBE_VALUES, "z_probe_preheat_next": True,
                                                   "z_probe_dock_after": False})
        self._probe_results(tool, [0.0, 0.0, 0.0])
        tool.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        assert [c.args[0] for c in tool.afc.run_script.call_args_list[-3:]] == [
            "M104 S0", "SET_HEATER_TEMPERATURE HEATER=extruder1 TARGET=0",
            "SET_HEATER_TEMPERATURE HEATER=extruder2 TARGET=0"]

    def test_a_failed_probe_still_turns_off_the_preheated_heaters(self):
        tool, exts = _make_z_tool(tools=3, values={**Z_PROBE_VALUES, "z_probe_preheat_next": True})
        self._probe_results(tool, [0.0, tool.printer.command_error("Touch failed")])
        with pytest.raises(Exception, match="Touch failed"):
            tool.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        scripts = [c.args[0] for c in tool.afc.run_script.call_args_list]
        assert scripts[-3:] == ["M104 S0", "SET_HEATER_TEMPERATURE HEATER=extruder1 TARGET=0",
                                "SET_HEATER_TEMPERATURE HEATER=extruder2 TARGET=0"]

    def test_no_other_heaters_are_touched_when_the_option_is_off(self):
        tool, _ = _make_z_tool(tools=3)
        self._probe_results(tool, [0.0, 0.0, 0.0])
        tool.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        assert not any(c.args[0].startswith("SET_HEATER_TEMPERATURE")
                       for c in tool.afc.run_script.call_args_list)

    def test_a_failed_probe_stops_turns_the_heater_off_and_changes_no_offsets(self):
        tool, exts = _make_z_tool(tools=3)
        exts[0].gcode_z_offset = 0.5
        self._probe_results(tool, [0.0, tool.printer.command_error("Touch failed")])
        with pytest.raises(Exception, match="Touch failed"):
            tool.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        assert tool.z_probe.probe.call_count == 2
        assert tool.afc.run_script.call_args_list[-1].args[0] == "M104 S0"
        assert [e.gcode_z_offset for e in exts] == [0.5, 0.0, 0.0]
        tool.afc.function.ConfigRewrite.assert_not_called()


# RESTORE_AXIS and restore_gcode

def _restore_status(position, base_z=0.0):
    toolhead_position = list(position)
    toolhead_position[2] += base_z
    return {"gcode_position": list(position), "position": toolhead_position}


def _make_restore_toolchanger(position=(10.0, 20.5, 3.0, 0.0), z_hop=0.5, base_z=0.0,
                              max_z=300.0):
    tool = _make_toolchanger()
    tool.gcode_move.get_status.return_value = _restore_status(position, base_z)
    tool.afc.toolhead.get_status = MagicMock(return_value={"axis_maximum": [350, 350, max_z, 0]})
    tool.afc.z_hop = z_hop
    tool.afc.run_script = MagicMock()
    tool.gcode_macro.create_template_context = MagicMock(return_value={"printer": "ctx"})
    tool.get_status = MagicMock(return_value={"name": "tc"})
    tool.restore_gcode = MagicMock()
    tool.restore_gcode.render.return_value = "RENDERED_RESTORE"
    return tool


class TestAfcToolchangerInitRestoreGcode:
    def test_loads_restore_gcode_with_the_default_template(self):
        from extras.AFC_utils import DEFAULT_RESTORE_GCODE
        tool = _make_toolchanger()
        load_calls = tool.gcode_macro.load_template.call_args_list
        restore_calls = [c for c in load_calls if c.args[1] == "restore_gcode"]
        assert len(restore_calls) == 1
        assert restore_calls[0].args[2] == DEFAULT_RESTORE_GCODE
        assert tool.restore_gcode is tool.gcode_macro.load_template.return_value

    def test_no_ui_default_overrides_the_configured_axes(self):
        tool = _make_toolchanger()
        calls = {c.args[1]: c for c in tool.functions.register_commands.call_args_list}
        assert calls["AFC_UNSELECT_TOOL"].args[4] == {}
        assert calls["AFC_SELECT_TOOL"].args[4] == {
            "TOOL": {"type": "string", "default": "extruder"}}


class TestRestoreAxes:
    def test_defaults_to_all_axes(self):
        tool = _make_restore_toolchanger()
        assert tool._restore_axes(_build_gcmd(), None) == "XYZ"

    def test_lower_case_is_accepted(self):
        tool = _make_restore_toolchanger()
        assert tool._restore_axes(_build_gcmd({"RESTORE_AXIS": "xy"}), None) == "XY"

    def test_empty_restores_nothing(self):
        tool = _make_restore_toolchanger()
        assert tool._restore_axes(_build_gcmd({"RESTORE_AXIS": ""}), None) == ""

    def test_axes_come_back_in_xyz_order_without_repeats(self):
        tool = _make_restore_toolchanger()
        assert tool._restore_axes(_build_gcmd({"RESTORE_AXIS": "zxz"}), None) == "XZ"

    def test_an_invalid_axis_raises_naming_it(self):
        tool = _make_restore_toolchanger()
        gcmd = _build_gcmd({"RESTORE_AXIS": "XEA"})
        with pytest.raises(Exception, match="invalid"):
            tool._restore_axes(gcmd, None)
        gcmd.error.assert_called_once_with(
            "RESTORE_AXIS 'XEA' is invalid, use any of XYZ and not AE")

    def test_defaults_to_the_axes_of_the_tool(self):
        tool = _make_restore_toolchanger()
        extruder = MagicMock(t_command_restore_axis="Z")
        assert tool._restore_axes(_build_gcmd(), extruder) == "Z"

    def test_parameter_wins_over_the_axes_of_the_tool(self):
        tool = _make_restore_toolchanger()
        extruder = MagicMock(t_command_restore_axis="Z")
        assert tool._restore_axes(_build_gcmd({"RESTORE_AXIS": "X"}), extruder) == "X"


class TestStartGcodePosition:
    def test_returns_only_the_requested_axes(self):
        tool = _make_restore_toolchanger(position=(10.0, 20.5, 3.0, 7.0))
        assert tool._start_gcode_position("XZ") == {"X": 10.0, "Z": 3.0}

    def test_no_axes_gives_an_empty_position(self):
        tool = _make_restore_toolchanger()
        assert tool._start_gcode_position("") == {}


class TestRestorePosition:
    def test_no_axes_runs_nothing(self):
        tool = _make_restore_toolchanger()
        tool._restore_position("", {}, None, _build_gcmd())
        tool.restore_gcode.render.assert_not_called()
        tool.afc.run_script.assert_not_called()

    def test_runs_the_rendered_template_with_axes_and_position(self):
        tool = _make_restore_toolchanger(z_hop=0.5)
        extruder = MagicMock(gcode_z_offset=0.0)
        extruder.get_tool_status.return_value = {"name": "e1"}
        gcmd = _build_gcmd()
        tool._restore_position("XY", {"X": 1.0, "Y": 2.0}, extruder, gcmd)
        tool.restore_gcode.render.assert_called_once_with({
            "printer": "ctx", "tool": {"name": "e1"}, "toolchanger": {"name": "tc"},
            "restore_axis": "XY", "restore_position": {"X": 1.0, "Y": 2.0}, "z_hop": 0.5})
        tool.afc.run_script.assert_called_once_with("RENDERED_RESTORE", gcmd=gcmd)

    def test_without_a_tool_the_template_gets_none(self):
        tool = _make_restore_toolchanger()
        tool._restore_position("Z", {"Z": 3.0}, None, _build_gcmd())
        assert tool.restore_gcode.render.call_args.args[0]["tool"] is None


class TestLimitZHop:
    def test_full_z_hop_below_the_maximum(self):
        tool = _make_restore_toolchanger(z_hop=5.0, max_z=300.0)
        assert tool._limit_z_hop(100.0) == 5.0

    def test_reduced_near_the_maximum(self):
        tool = _make_restore_toolchanger(z_hop=5.0, max_z=300.0)
        assert tool._limit_z_hop(297.0) == 2.0

    def test_never_negative(self):
        tool = _make_restore_toolchanger(z_hop=5.0, max_z=300.0)
        assert tool._limit_z_hop(300.0) == 0.0

    def test_counts_the_gcode_base_position_and_tool_offset(self):
        tool = _make_restore_toolchanger(position=(0.0, 0.0, 295.0, 0.0), z_hop=5.0,
                                         base_z=1.0, max_z=300.0)
        tool.transform.tool = MagicMock(gcode_z_offset=0.5)
        assert tool._limit_z_hop(295.0) == 2.5

    def test_offset_of_a_docked_tool_is_not_counted(self):
        tool = _make_restore_toolchanger(z_hop=5.0, max_z=300.0)
        docked = MagicMock(gcode_z_offset=1.5)
        tool._restore_position("Z", {"Z": 297.0}, docked, _build_gcmd())
        assert tool.restore_gcode.render.call_args.args[0]["z_hop"] == 2.0

    def test_restore_position_passes_the_limited_z_hop(self):
        tool = _make_restore_toolchanger(z_hop=5.0, max_z=300.0)
        tool._restore_position("Z", {"Z": 297.0}, None, _build_gcmd())
        assert tool.restore_gcode.render.call_args.args[0]["z_hop"] == 2.0

    def test_restore_position_without_z_leaves_z_hop_alone(self):
        tool = _make_restore_toolchanger(z_hop=5.0, max_z=300.0)
        tool._restore_position("X", {"X": 1.0}, None, _build_gcmd())
        assert tool.restore_gcode.render.call_args.args[0]["z_hop"] == 5.0
        tool.afc.toolhead.get_status.assert_not_called()


class TestDefaultRestoreGcode:
    @staticmethod
    def _render(axes, position, z_hop):
        import jinja2
        from extras.AFC_utils import DEFAULT_RESTORE_GCODE
        env = jinja2.Environment("{%", "%}", "{", "}", trim_blocks=True)
        text = env.from_string(DEFAULT_RESTORE_GCODE).render(
            restore_axis=axes, restore_position=position, z_hop=z_hop)
        return [line.strip() for line in text.splitlines() if line.strip()]

    def test_all_axes_lift_travel_then_lower(self):
        lines = self._render("XYZ", {"X": 10.0, "Y": 20.5, "Z": 3.0}, 0.5)
        assert lines == ["SAVE_GCODE_STATE NAME=_afc_restore", "G90", "G0 Z3.500",
                         "G0 X10.000 Y20.500", "G0 Z3.000",
                         "RESTORE_GCODE_STATE NAME=_afc_restore MOVE=0"]

    def test_no_lift_without_z_hop(self):
        lines = self._render("XYZ", {"X": 10.0, "Y": 20.5, "Z": 3.0}, 0)
        assert lines[2:-1] == ["G0 X10.000 Y20.500", "G0 Z3.000"]

    def test_xy_only_has_no_z_move(self):
        lines = self._render("XY", {"X": 10.0, "Y": 20.5}, 0.5)
        assert lines[2:-1] == ["G0 X10.000 Y20.500"]

    def test_one_xy_axis_only_moves_that_axis(self):
        lines = self._render("Y", {"Y": 20.5}, 0.5)
        assert lines[2:-1] == ["G0 Y20.500"]

    def test_z_only_has_no_lift_and_no_xy_move(self):
        lines = self._render("Z", {"Z": 3.0}, 0.5)
        assert lines[2:-1] == ["G0 Z3.000"]

    def test_x_without_z_has_no_lift_even_with_z_hop(self):
        lines = self._render("X", {"X": 10.0}, 0.5)
        assert lines[2:-1] == ["G0 X10.000"]


class TestCmdAFCSelectToolRestore:
    def _setup(self, params):
        tool = _make_restore_toolchanger()
        tool.tool_swap = MagicMock(return_value=True)
        extruder = _make_extruder_for_toolchanger(tool)
        extruder.get_tool_status = MagicMock(return_value={"name": "e0"})
        tool._ensure_homed = MagicMock()
        return tool, extruder, _build_gcmd({"TOOL": "extruder", **params})

    def test_restores_all_axes_by_default_after_the_swap(self):
        """`cmd_AFC_SELECT_TOOL` no longer runs `restore_gcode` itself, it only forwards
        `restore_axes` to `tool_swap`. A native swap restores position inside
        `_native_swap`, see `TestNativeSwapRestorePosition`; a `custom_tool_swap` macro is
        responsible for restoring position itself, see docs/Toolchanger_Migration.md."""
        tool, extruder, gcmd = self._setup({})
        order = []
        tool.tool_swap.side_effect = lambda *a, **k: order.append("swap") or True
        tool.cmd_AFC_SELECT_TOOL(gcmd)
        assert order == ["swap"]
        tool.tool_swap.assert_called_once_with(extruder.tc_lane, gcmd=gcmd, restore_axes="XYZ")

    def test_only_the_set_axes_are_passed(self):
        tool, extruder, gcmd = self._setup({"RESTORE_AXIS": "xz"})
        tool.cmd_AFC_SELECT_TOOL(gcmd)
        tool.tool_swap.assert_called_once_with(extruder.tc_lane, gcmd=gcmd, restore_axes="XZ")

    def test_empty_axis_still_swaps(self):
        tool, extruder, gcmd = self._setup({"RESTORE_AXIS": ""})
        tool.cmd_AFC_SELECT_TOOL(gcmd)
        tool.tool_swap.assert_called_once_with(extruder.tc_lane, gcmd=gcmd,
                                               restore_axes="")
        tool.afc.run_script.assert_not_called()

    def test_an_invalid_axis_raises_before_swapping(self):
        tool, extruder, gcmd = self._setup({"RESTORE_AXIS": "Q"})
        with pytest.raises(Exception, match="invalid"):
            tool.cmd_AFC_SELECT_TOOL(gcmd)
        tool.tool_swap.assert_not_called()

    def test_an_unknown_tool_does_not_swap(self):
        tool, extruder, gcmd = self._setup({"TOOL": "missing"})
        tool.cmd_AFC_SELECT_TOOL(gcmd)
        tool.tool_swap.assert_not_called()
        assert tool.logger.messages == [("error", "Key:missing invalid for TOOL")]


    def test_selecting_the_mounted_tool_does_not_home_or_move(self):
        tool, extruder, gcmd = self._setup({})
        extruder.custom_tool_swap = None
        tool.active_tool = extruder
        tool.cmd_AFC_SELECT_TOOL(gcmd)
        tool._ensure_homed.assert_not_called()
        tool.tool_swap.assert_called_once_with(extruder.tc_lane, gcmd=gcmd, restore_axes="")

    def test_another_tool_without_a_custom_swap_homes_and_passes_restore_axes(self):
        tool, extruder, gcmd = self._setup({})
        extruder.custom_tool_swap = None
        tool.active_tool = MagicMock()
        tool.cmd_AFC_SELECT_TOOL(gcmd)
        tool._ensure_homed.assert_called_once_with(gcmd)
        tool.tool_swap.assert_called_once_with(extruder.tc_lane, gcmd=gcmd, restore_axes="XYZ")

    def test_mounted_tool_with_a_custom_swap_still_homes_and_swaps(self):
        """A `custom_tool_swap` macro restores its own position, see
        docs/Toolchanger_Migration.md, so `restore_axes` here is only relevant to AFC's
        own native swap and is not used by the custom macro."""
        tool, extruder, gcmd = self._setup({})
        extruder.custom_tool_swap = "MY_SWAP"
        tool.active_tool = extruder
        tool.cmd_AFC_SELECT_TOOL(gcmd)
        tool._ensure_homed.assert_called_once_with(gcmd)
        tool.tool_swap.assert_called_once_with(extruder.tc_lane, gcmd=gcmd, restore_axes="XYZ")

    def test_default_axes_come_from_the_selected_tool(self):
        tool, extruder, gcmd = self._setup({})
        extruder.t_command_restore_axis = "Z"
        tool.cmd_AFC_SELECT_TOOL(gcmd)
        tool.tool_swap.assert_called_once_with(extruder.tc_lane, gcmd=gcmd, restore_axes="Z")


class TestCmdAFCUnselectToolRestore:
    def _setup(self, params, custom=None):
        extruder = _make_extruder_obj()
        extruder.custom_unselect = custom
        tool = _make_toolchanger_for_unselect(current_extruder=extruder)
        restore = _make_restore_toolchanger()
        tool.gcode_move.get_status.return_value = restore.gcode_move.get_status.return_value
        tool.afc.z_hop = 0.5
        tool.afc.toolhead.get_status = restore.afc.toolhead.get_status
        tool.afc.run_script = MagicMock()
        tool.gcode_macro.create_template_context = MagicMock(return_value={"printer": "ctx"})
        tool.get_status = MagicMock(return_value={"name": "tc"})
        tool.restore_gcode = restore.restore_gcode
        tool._native_swap = MagicMock(return_value=True)
        tool._ensure_homed = MagicMock()
        return tool, _build_gcmd(params)

    def test_restores_all_axes_by_default_after_the_dock(self):
        tool, gcmd = self._setup({})
        order = []
        tool.active_tool = _make_extruder_obj("e1")
        tool.active_tool.get_tool_status.return_value = {"name": "e1"}

        def _dock(*_a):
            order.append("dock")
            tool.active_tool = None
            return True

        tool._native_swap.side_effect = _dock
        tool.afc.run_script.side_effect = lambda *a, **k: order.append("restore")
        tool.cmd_AFC_UNSELECT_TOOL(gcmd)
        assert order == ["dock", "restore"]
        context = tool.restore_gcode.render.call_args.args[0]
        assert context["restore_axis"] == "XYZ"
        assert context["restore_position"] == {"X": 10.0, "Y": 20.5, "Z": 3.0}
        assert context["tool"] == {"name": "e1"}
        assert tool.afc.current_state == State.IDLE

    def test_only_the_set_axes_are_passed(self):
        tool, gcmd = self._setup({"RESTORE_AXIS": "Y"})
        tool.cmd_AFC_UNSELECT_TOOL(gcmd)
        context = tool.restore_gcode.render.call_args.args[0]
        assert context["restore_axis"] == "Y"
        assert context["restore_position"] == {"Y": 20.5}

    def test_empty_axis_skips_the_restore(self):
        tool, gcmd = self._setup({"RESTORE_AXIS": ""})
        tool.cmd_AFC_UNSELECT_TOOL(gcmd)
        tool._native_swap.assert_called_once_with(None, gcmd, "")
        tool.restore_gcode.render.assert_not_called()

    def test_custom_unselect_also_restores(self):
        tool, gcmd = self._setup({}, custom="MY_UNSELECT")
        tool._run_custom_macro = MagicMock()
        tool.cmd_AFC_UNSELECT_TOOL(gcmd)
        tool._native_swap.assert_not_called()
        tool.restore_gcode.render.assert_called_once()
        tool.afc.run_script.assert_called_once_with("RENDERED_RESTORE", gcmd=gcmd)

    def test_nothing_mounted_does_not_home_or_move(self):
        tool, gcmd = self._setup({})
        tool.active_tool = None
        tool.cmd_AFC_UNSELECT_TOOL(gcmd)
        tool._ensure_homed.assert_not_called()
        tool.restore_gcode.render.assert_not_called()
        tool._native_swap.assert_called_once_with(None, gcmd, "")

    def test_no_tool_and_no_current_extruder_does_not_home_or_move(self):
        tool, gcmd = self._setup({})
        tool.active_tool = None
        tool.afc.function.get_current_extruder_obj.return_value = None
        tool.cmd_AFC_UNSELECT_TOOL(gcmd)
        tool._ensure_homed.assert_not_called()
        tool.restore_gcode.render.assert_not_called()

    def test_default_axes_fall_back_to_the_current_extruder(self):
        tool, gcmd = self._setup({}, custom="MY_UNSELECT")
        tool.active_tool = None
        tool._run_custom_macro = MagicMock()
        current = tool.afc.function.get_current_extruder_obj.return_value
        current.t_command_restore_axis = "Z"
        current.get_tool_status.return_value = {"name": "current"}
        tool.cmd_AFC_UNSELECT_TOOL(gcmd)
        context = tool.restore_gcode.render.call_args.args[0]
        assert context["restore_axis"] == "Z"
        assert context["tool"] == {"name": "current"}

    def test_custom_unselect_without_a_known_tool_still_restores(self):
        tool, gcmd = self._setup({}, custom="MY_UNSELECT")
        tool.active_tool = None
        tool._run_custom_macro = MagicMock()
        tool.cmd_AFC_UNSELECT_TOOL(gcmd)
        tool._ensure_homed.assert_called_once_with(gcmd)
        tool.restore_gcode.render.assert_called_once()

    def test_default_axes_come_from_the_mounted_tool(self):
        tool, gcmd = self._setup({})
        tool.active_tool.t_command_restore_axis = "Z"
        tool.cmd_AFC_UNSELECT_TOOL(gcmd)
        assert tool.restore_gcode.render.call_args.args[0]["restore_axis"] == "Z"
        tool._native_swap.assert_called_once_with(None, gcmd, "Z")

    def test_a_failed_dock_does_not_restore(self):
        tool, gcmd = self._setup({})
        tool._native_swap.return_value = False
        with pytest.raises(Exception, match="failed"):
            tool.cmd_AFC_UNSELECT_TOOL(gcmd)
        tool.restore_gcode.render.assert_not_called()

    def test_an_invalid_axis_raises_before_docking(self):
        tool, gcmd = self._setup({"RESTORE_AXIS": "A"})
        with pytest.raises(Exception, match="invalid"):
            tool.cmd_AFC_UNSELECT_TOOL(gcmd)
        tool._native_swap.assert_not_called()

    def test_a_failed_restore_after_a_successful_dock_still_idles(self):
        """The dock itself already succeeded by the time restore runs, so a restore
        failure must still clear the transient TOOL_DOCK status instead of leaving it
        stuck, while re-raising the original restore error unchanged."""
        tool, gcmd = self._setup({})
        extruder = tool.afc.function.get_current_extruder_obj.return_value
        restore_error = tool.printer.command_error("restore failed")
        tool.afc.run_script.side_effect = restore_error

        with pytest.raises(Exception) as excinfo:
            tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        assert excinfo.value is restore_error
        assert tool.afc.current_state == State.IDLE
        assert extruder.status == State.IDLE

    def test_a_failed_restore_after_a_successful_dock_skips_the_rest_of_the_finish(self):
        tool, gcmd = self._setup({})
        tool.afc.run_script.side_effect = tool.printer.command_error("restore failed")

        with pytest.raises(Exception):
            tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        tool.afc.toolhead.wait_moves.assert_not_called()
        tool.afc.function.handle_activate_extruder.assert_not_called()
        tool.afc.spool.set_active_spool.assert_not_called()

    def test_a_failed_restore_without_a_current_extruder_still_idles(self):
        """Covers the `if current_extruder:` falsy branch inside the restore-failure
        cleanup specifically, independent of the truthy case above."""
        tool, gcmd = self._setup({})
        tool.afc.function.get_current_extruder_obj.return_value = None
        restore_error = tool.printer.command_error("restore failed")
        tool.afc.run_script.side_effect = restore_error

        with pytest.raises(Exception) as excinfo:
            tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        assert excinfo.value is restore_error
        assert tool.afc.current_state == State.IDLE

    def test_a_failed_restore_after_a_successful_custom_unselect_still_idles(self):
        tool, gcmd = self._setup({}, custom="MY_UNSELECT")
        tool._run_custom_macro = MagicMock()
        extruder = tool.afc.function.get_current_extruder_obj.return_value
        restore_error = tool.printer.command_error("restore failed")
        tool.afc.run_script.side_effect = restore_error

        with pytest.raises(Exception) as excinfo:
            tool.cmd_AFC_UNSELECT_TOOL(gcmd)

        assert excinfo.value is restore_error
        assert tool.afc.current_state == State.IDLE
        assert extruder.status == State.IDLE


class TestAfcToolchangerWrapPressureAdvance:
    def _gcode_with_mux(self, unit):
        unit.afc.gcode.mux_commands = {"SET_PRESSURE_ADVANCE": ("EXTRUDER", {None: MagicMock()})}

    def test_command_is_renamed_and_replaced(self):
        unit = _make_toolchanger()
        self._gcode_with_mux(unit)
        stepper = MagicMock()
        unit._wrap_pressure_advance(stepper)
        unit.afc.function._rename.assert_called_once_with(
            "SET_PRESSURE_ADVANCE", "_AFC_RENAMED_SET_PRESSURE_ADVANCE_",
            unit.cmd_SET_PRESSURE_ADVANCE, unit.cmd_SET_PRESSURE_ADVANCE_help)
        assert unit.pressure_advance_stepper is stepper

    def test_nothing_is_renamed_without_the_klipper_command(self):
        unit = _make_toolchanger()
        unit.afc.gcode.mux_commands = {}
        unit._wrap_pressure_advance(MagicMock())
        unit.afc.function._rename.assert_not_called()
        assert not hasattr(unit, "pressure_advance_stepper")

    def test_nothing_is_renamed_when_gcode_has_no_mux_table(self):
        unit = _make_toolchanger()
        assert not hasattr(unit.afc.gcode, "mux_commands")
        unit._wrap_pressure_advance(MagicMock())
        unit.afc.function._rename.assert_not_called()
        assert not hasattr(unit, "pressure_advance_stepper")


class TestAfcToolchangerCmdSetPressureAdvance:
    def _unit(self, active_extruder):
        unit = _make_toolchanger()
        unit.pressure_advance_stepper = MagicMock()
        unit.afc.run_script = MagicMock()
        unit.printer._objects["toolhead"] = SimpleNamespace(
            get_extruder=lambda: active_extruder)
        return unit

    def _gcmd(self, params):
        gcmd = _build_gcmd(params)
        gcmd.get_raw_command_parameters = lambda: "ADVANCE=0.02"
        return gcmd

    def test_extruder_without_stepper_uses_the_motor(self):
        unit = self._unit(SimpleNamespace(extruder_stepper=None))
        gcmd = self._gcmd({"ADVANCE": "0.02"})
        unit.cmd_SET_PRESSURE_ADVANCE(gcmd)
        unit.pressure_advance_stepper.cmd_SET_PRESSURE_ADVANCE.assert_called_once_with(gcmd)
        unit.afc.run_script.assert_not_called()

    def test_extruder_without_the_attribute_uses_the_motor(self):
        unit = self._unit(SimpleNamespace())
        gcmd = self._gcmd({"ADVANCE": "0.02"})
        unit.cmd_SET_PRESSURE_ADVANCE(gcmd)
        unit.pressure_advance_stepper.cmd_SET_PRESSURE_ADVANCE.assert_called_once_with(gcmd)
        unit.afc.run_script.assert_not_called()

    def test_extruder_with_stepper_runs_the_renamed_command(self):
        unit = self._unit(SimpleNamespace(extruder_stepper=MagicMock()))
        gcmd = self._gcmd({"ADVANCE": "0.02"})
        unit.cmd_SET_PRESSURE_ADVANCE(gcmd)
        unit.afc.run_script.assert_called_once_with(
            "_AFC_RENAMED_SET_PRESSURE_ADVANCE_ ADVANCE=0.02", gcmd)
        unit.pressure_advance_stepper.cmd_SET_PRESSURE_ADVANCE.assert_not_called()

    def test_named_extruder_runs_the_renamed_command_even_without_stepper(self):
        unit = self._unit(SimpleNamespace(extruder_stepper=None))
        gcmd = self._gcmd({"ADVANCE": "0.02", "EXTRUDER": "extruder1"})
        unit.cmd_SET_PRESSURE_ADVANCE(gcmd)
        unit.afc.run_script.assert_called_once_with(
            "_AFC_RENAMED_SET_PRESSURE_ADVANCE_ ADVANCE=0.02", gcmd)
        unit.pressure_advance_stepper.cmd_SET_PRESSURE_ADVANCE.assert_not_called()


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
