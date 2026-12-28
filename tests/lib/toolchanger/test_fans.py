# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.

# Unit tests for afc_lib's afc_lib/toolchanger/fans.py

from __future__ import annotations

import configparser
from unittest.mock import MagicMock

import pytest

from tests.test_AFC_Toolchanger import (_build_gcmd, _make_fan_tool, _make_native_tool,
                                        _make_toolchanger, _scripts)


class TestInit:
    def test_starts_without_a_fan_owner_or_a_kept_speed(self):
        tool = _make_toolchanger()
        assert tool.fans.unit is tool
        assert tool.fans.fan_tool is None
        assert tool.fans.pending_fan_speed is None


class TestRegisterFanCommands:
    def test_registers_m106_and_m107(self):
        tool = _make_toolchanger()
        tool.fans.register_fan_commands()
        assert tool.gcode._commands["M106"] == tool.fans.cmd_M106
        assert tool.gcode._commands["M107"] == tool.fans.cmd_M107

    def test_fan_section_conflicts_with_tool_fans(self):
        tool = _make_toolchanger()
        tool.printer._objects["fan"] = MagicMock()
        with pytest.raises(configparser.Error) as exc_info:
            tool.fans.register_fan_commands()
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
        assert tool.fans._tool_for_fan_command(_build_gcmd()) == (True, tool.active_tool)

    def test_no_active_tool_gives_none(self):
        assert _make_toolchanger().fans._tool_for_fan_command(_build_gcmd()) == (True, None)

    def test_p_selects_tool_by_extruder_number(self):
        tool = _make_toolchanger()
        _make_fan_tool(tool, "e0", "extruder", 0)
        wanted = _make_fan_tool(tool, "e2", "extruder2", 2, "T2_partfan")
        tool.active_tool = tool.afc.tools["extruder"]
        assert tool.fans._tool_for_fan_command(_build_gcmd({"P": 2})) == (True, wanted)

    def test_p_zero_is_a_tool_number_not_unset(self):
        tool = _make_toolchanger()
        first = _make_fan_tool(tool, "e0", "extruder", 0)
        tool.active_tool = _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan")
        assert tool.fans._tool_for_fan_command(_build_gcmd({"P": 0})) == (True, first)

    def test_unknown_tool_number_is_ignored_with_a_warning(self):
        tool = _make_toolchanger()
        _make_fan_tool(tool)
        gcmd = _build_gcmd({"P": 5}, commandline="M106 P5")
        gcmd._command = "M106"
        assert tool.fans._tool_for_fan_command(gcmd) == (False, None)
        assert tool.logger.messages == [
            ("warning", "No tool with number 5 in [AFC_Toolchanger my_tc], ignoring M106 P5")]


class TestSetFanSpeed:
    def test_sets_the_tools_fan(self):
        tool = _make_toolchanger()
        ext = _make_fan_tool(tool, fan_name="T0_partfan")
        tool.fans._set_fan_speed(ext, 0.5, _build_gcmd())
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T0_partfan SPEED=0.5"]
        assert tool.fans.pending_fan_speed is None

    def test_no_tool_keeps_speed_for_the_next_tool(self):
        tool = _make_toolchanger()
        tool.fans._set_fan_speed(None, 0.75, _build_gcmd())
        assert _scripts(tool) == []
        assert tool.fans.pending_fan_speed == 0.75

    def test_tool_without_fan_keeps_speed_for_the_next_tool(self):
        tool = _make_toolchanger()
        ext = _make_native_tool(tool)
        ext.fan_name = None
        tool.fans._set_fan_speed(ext, 0.25, _build_gcmd())
        assert _scripts(tool) == []
        assert tool.fans.pending_fan_speed == 0.25


class TestStopFan:
    def test_stops_the_fan_and_returns_its_speed(self):
        tool = _make_toolchanger()
        owner = _make_fan_tool(tool, "e0", "extruder", 0, "T0_partfan", speed=0.7)
        tool.fans.fan_tool = owner
        assert tool.fans._stop_fan(_build_gcmd()) == 0.7
        owner.fan.get_status.assert_called_once_with(0)
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T0_partfan SPEED=0.0"]
        assert tool.fans.fan_tool is owner

    def test_no_fan_owner_returns_none_and_runs_nothing(self):
        tool = _make_toolchanger()
        assert tool.fans._stop_fan(_build_gcmd()) is None
        assert _scripts(tool) == []


class TestTransferFan:
    def test_no_new_tool_does_nothing(self):
        tool = _make_toolchanger()
        tool.fans.pending_fan_speed = 0.5
        tool.fans.transfer_fan(None, _build_gcmd())
        assert _scripts(tool) == []
        assert tool.fans.pending_fan_speed == 0.5
        assert tool.fans.fan_tool is None

    def test_docking_stops_the_fan_and_keeps_its_speed_for_the_next_tool(self):
        tool = _make_toolchanger()
        old = _make_fan_tool(tool, "e0", "extruder", 0, "T0_partfan", speed=0.6)
        tool.fans.fan_tool = old
        tool.fans.pending_fan_speed = 0.2
        tool.fans.transfer_fan(None, _build_gcmd())
        old.fan.get_status.assert_called_once_with(0)
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T0_partfan SPEED=0.0"]
        assert tool.fans.pending_fan_speed == 0.6
        assert tool.fans.fan_tool is None

    def test_the_kept_speed_goes_to_the_next_tools_fan(self):
        tool = _make_toolchanger()
        old = _make_fan_tool(tool, "e0", "extruder", 0, "T0_partfan", speed=0.6)
        new = _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan")
        tool.fans.fan_tool = old
        tool.fans.transfer_fan(None, _build_gcmd())
        tool.afc.gcode.run_script_from_command.reset_mock()
        tool.fans.transfer_fan(new, _build_gcmd())
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T1_partfan SPEED=0.6"]
        assert tool.fans.pending_fan_speed is None
        assert tool.fans.fan_tool is new

    def test_new_tool_without_fan_releases_the_old_fan(self):
        tool = _make_toolchanger()
        ext = _make_native_tool(tool)
        ext.fan_name = None
        old = _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan", speed=0.6)
        tool.fans.fan_tool = old
        tool.fans.transfer_fan(ext, _build_gcmd())
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T1_partfan SPEED=0.0"]
        assert tool.fans.fan_tool is None
        assert tool.fans.pending_fan_speed == 0.6

    def test_new_tool_without_fan_and_no_fan_owner_does_nothing(self):
        tool = _make_toolchanger()
        ext = _make_native_tool(tool)
        ext.fan_name = None
        tool.fans.pending_fan_speed = 0.3
        tool.fans.transfer_fan(ext, _build_gcmd())
        assert _scripts(tool) == []
        assert tool.fans.fan_tool is None
        assert tool.fans.pending_fan_speed == 0.3

    def test_reselecting_the_old_fan_tool_applies_the_released_speed(self):
        tool = _make_toolchanger()
        fanless = _make_native_tool(tool, "e1", "extruder1", 1)
        fanless.fan_name = None
        first = _make_fan_tool(tool, "e0", "extruder", 0, "T0_partfan", speed=0.6)
        tool.fans.fan_tool = first
        tool.fans.transfer_fan(fanless, _build_gcmd())
        tool.fans.pending_fan_speed = 0.0
        tool.afc.gcode.run_script_from_command.reset_mock()
        tool.fans.transfer_fan(first, _build_gcmd())
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T0_partfan SPEED=0.0"]
        assert tool.fans.fan_tool is first

    def test_new_tool_that_already_owns_the_fan_does_nothing(self):
        tool = _make_toolchanger()
        ext = _make_fan_tool(tool, speed=0.6)
        tool.fans.fan_tool = ext
        tool.fans.transfer_fan(ext, _build_gcmd())
        assert _scripts(tool) == []

    def test_first_fan_gets_pending_speed(self):
        tool = _make_toolchanger()
        tool.fans.pending_fan_speed = 0.8
        new = _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan")
        tool.fans.transfer_fan(new, _build_gcmd())
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T1_partfan SPEED=0.8"]
        assert tool.fans.pending_fan_speed is None
        assert tool.fans.fan_tool is new

    def test_first_fan_without_pending_speed_is_left_alone(self):
        tool = _make_toolchanger()
        new = _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan")
        tool.fans.transfer_fan(new, _build_gcmd())
        assert _scripts(tool) == []
        assert tool.fans.fan_tool is new

    def test_speed_moves_from_old_fan_to_new_fan(self):
        tool = _make_toolchanger()
        old = _make_fan_tool(tool, "e0", "extruder", 0, "T0_partfan", speed=0.4)
        new = _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan")
        tool.fans.fan_tool = old
        tool.fans.pending_fan_speed = 0.9
        tool.fans.transfer_fan(new, _build_gcmd())
        old.fan.get_status.assert_called_once_with(0)
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T0_partfan SPEED=0.0",
                                  "SET_FAN_SPEED FAN=T1_partfan SPEED=0.4"]
        assert tool.fans.fan_tool is new
        assert tool.fans.pending_fan_speed is None

    def test_stopped_old_fan_starts_new_fan_stopped(self):
        tool = _make_toolchanger()
        old = _make_fan_tool(tool, "e0", "extruder", 0, "T0_partfan", speed=0.0)
        new = _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan")
        tool.fans.fan_tool = old
        tool.fans.transfer_fan(new, _build_gcmd())
        assert _scripts(tool)[-1] == "SET_FAN_SPEED FAN=T1_partfan SPEED=0.0"


class TestCmdM106:
    def test_defaults_to_full_speed_on_active_tool(self):
        tool = _make_toolchanger()
        tool.active_tool = _make_fan_tool(tool, fan_name="T0_partfan")
        tool.fans.cmd_M106(_build_gcmd())
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T0_partfan SPEED=1.0"]

    def test_speed_is_scaled_from_0_255(self):
        tool = _make_toolchanger()
        tool.active_tool = _make_fan_tool(tool, fan_name="T0_partfan")
        tool.fans.cmd_M106(_build_gcmd({"S": 51}))
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T0_partfan SPEED=0.2"]

    def test_zero_speed_turns_fan_off(self):
        tool = _make_toolchanger()
        tool.active_tool = _make_fan_tool(tool, fan_name="T0_partfan")
        tool.fans.cmd_M106(_build_gcmd({"S": 0}))
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T0_partfan SPEED=0.0"]

    def test_negative_speed_raises(self):
        tool = _make_toolchanger()
        tool.active_tool = _make_fan_tool(tool)
        with pytest.raises(Exception):
            tool.fans.cmd_M106(_build_gcmd({"S": -1}))
        assert _scripts(tool) == []

    def test_p_targets_another_tools_fan(self):
        tool = _make_toolchanger()
        tool.active_tool = _make_fan_tool(tool, "e0", "extruder", 0, "T0_partfan")
        _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan")
        tool.fans.cmd_M106(_build_gcmd({"S": 255, "P": 1}))
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T1_partfan SPEED=1.0"]

    def test_unknown_p_is_ignored(self):
        tool = _make_toolchanger()
        tool.active_tool = _make_fan_tool(tool, fan_name="T0_partfan")
        tool.fans.pending_fan_speed = 0.3
        tool.fans.cmd_M106(_build_gcmd({"S": 255, "P": 2}))
        assert _scripts(tool) == []
        assert tool.fans.pending_fan_speed == 0.3

    def test_without_active_tool_speed_waits_for_next_tool(self):
        tool = _make_toolchanger()
        tool.fans.cmd_M106(_build_gcmd({"S": 102}))
        assert _scripts(tool) == []
        assert tool.fans.pending_fan_speed == pytest.approx(0.4)


class TestCmdM107:
    def test_turns_off_active_tools_fan(self):
        tool = _make_toolchanger()
        tool.active_tool = _make_fan_tool(tool, fan_name="T0_partfan")
        tool.fans.cmd_M107(_build_gcmd())
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T0_partfan SPEED=0.0"]

    def test_p_targets_another_tools_fan(self):
        tool = _make_toolchanger()
        tool.active_tool = _make_fan_tool(tool, "e0", "extruder", 0, "T0_partfan")
        _make_fan_tool(tool, "e1", "extruder1", 1, "T1_partfan")
        tool.fans.cmd_M107(_build_gcmd({"P": 1}))
        assert _scripts(tool) == ["SET_FAN_SPEED FAN=T1_partfan SPEED=0.0"]

    def test_unknown_p_is_ignored(self):
        tool = _make_toolchanger()
        tool.active_tool = _make_fan_tool(tool, fan_name="T0_partfan")
        tool.fans.pending_fan_speed = 0.3
        tool.fans.cmd_M107(_build_gcmd({"P": 3}))
        assert _scripts(tool) == []
        assert tool.fans.pending_fan_speed == 0.3

    def test_without_active_tool_clears_to_pending_zero(self):
        tool = _make_toolchanger()
        tool.fans.pending_fan_speed = 0.7
        tool.fans.cmd_M107(_build_gcmd())
        assert tool.fans.pending_fan_speed == 0.0
