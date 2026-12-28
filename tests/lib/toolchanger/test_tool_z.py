# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.

# Unit tests for afc_lib's afc_lib/toolchanger/tool_z.py

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from afc_lib.toolchanger.z_probe import BeaconZProbe, CartographerZProbe, TapZProbe
from extras.AFC_Toolchanger import AfcToolchanger
from tests.test_AFC_Toolchanger import (_build_gcmd, _make_config_for_init, _make_native_tool,
                                        _make_toolchanger)


Z_PROBE_VALUES = {"z_probe": "cartographer", "z_probe_x": 175, "z_probe_y": 160}


class TestInit:
    def test_registers_the_command_without_a_macro_button(self):
        config = _make_config_for_init()
        config.get_printer()._afc.show_macros = True
        tool = AfcToolchanger(config)
        calls = [c for c in tool.functions.register_commands.call_args_list
                 if c.args[1] == "AFC_CALIBRATE_TOOL_Z"]
        assert [c.args for c in calls] == [
            (False, "AFC_CALIBRATE_TOOL_Z", tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z,
             tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z_help)]

    def test_the_unit_shares_the_probe(self):
        tool = _make_toolchanger(values=Z_PROBE_VALUES)
        assert isinstance(tool.z_probe, CartographerZProbe)
        assert tool.z_probe is tool.tool_z.z_probe

    def test_the_unit_has_no_probe_when_none_is_set(self):
        assert _make_toolchanger().z_probe is None


class TestReadZProbeConfig:
    def test_no_probe_when_the_option_is_not_set(self):
        tool = _make_toolchanger()
        assert tool.tool_z.z_probe_name is None
        assert tool.tool_z.z_probe is None

    def test_the_probe_is_created_from_the_name(self):
        tool = _make_toolchanger(values=Z_PROBE_VALUES)
        assert tool.tool_z.z_probe_name == "cartographer"
        assert isinstance(tool.tool_z.z_probe, CartographerZProbe)
        assert tool.tool_z.z_probe.afc is tool.afc

    def test_the_beacon_probe_is_created_from_the_name(self):
        tool = _make_toolchanger(values={**Z_PROBE_VALUES, "z_probe": "beacon"})
        assert isinstance(tool.tool_z.z_probe, BeaconZProbe)

    def test_the_tap_probe_is_created_from_the_name(self):
        tool = _make_toolchanger(values={**Z_PROBE_VALUES, "z_probe": "tap"})
        assert isinstance(tool.tool_z.z_probe, TapZProbe)

    def test_defaults(self):
        tool = _make_toolchanger(values=Z_PROBE_VALUES)
        assert tool.tool_z.z_probe_temp == 150.0
        assert tool.tool_z.z_probe_height == 10.0
        assert tool.tool_z.z_probe_speed == 150.0
        assert tool.tool_z.z_probe_lift_speed == 10.0

    def test_preheating_the_next_tool_is_off_by_default(self):
        tool = _make_toolchanger(values=Z_PROBE_VALUES)
        assert tool.tool_z.z_probe_preheat_next is False

    def test_preheating_the_next_tool_can_be_turned_on(self):
        tool = _make_toolchanger(values={**Z_PROBE_VALUES, "z_probe_preheat_next": True})
        assert tool.tool_z.z_probe_preheat_next is True

    def test_docking_after_the_probe_is_on_by_default(self):
        tool = _make_toolchanger(values=Z_PROBE_VALUES)
        assert tool.tool_z.z_probe_dock_after is True

    def test_docking_after_the_probe_can_be_turned_off(self):
        tool = _make_toolchanger(values={**Z_PROBE_VALUES, "z_probe_dock_after": False})
        assert tool.tool_z.z_probe_dock_after is False

    def test_docking_is_not_read_without_a_probe(self):
        tool = _make_toolchanger()
        assert not hasattr(tool.tool_z, "z_probe_dock_after")

    def test_preheating_is_not_read_without_a_probe(self):
        tool = _make_toolchanger()
        assert not hasattr(tool.tool_z, "z_probe_preheat_next")

    def test_values_come_from_the_config(self):
        values = {**Z_PROBE_VALUES, "z_probe_temp": 170, "z_probe_height": 6,
                  "z_probe_speed": 200, "z_probe_lift_speed": 5}
        tool = _make_toolchanger(values=values)
        assert tool.tool_z.z_probe_x == 175.0
        assert tool.tool_z.z_probe_y == 160.0
        assert tool.tool_z.z_probe_temp == 170.0
        assert tool.tool_z.z_probe_height == 6.0
        assert tool.tool_z.z_probe_speed == 200.0
        assert tool.tool_z.z_probe_lift_speed == 5.0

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
        assert not hasattr(tool.tool_z, "z_probe_x")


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
    tool.tool_z.z_probe = MagicMock()
    return tool, exts


class TestProbeToolZ:
    def test_the_sequence_of_a_tool_that_is_not_first(self):
        tool, exts = _make_z_tool()
        events = []
        tool.afc.run_script.side_effect = lambda s, g: events.append(s)
        tool.afc.toolhead.manual_move.side_effect = lambda c, s: events.append((c, s))
        tool.tool_z.z_probe.probe.side_effect = lambda g: events.append("probe") or 0.25
        gcmd = _build_gcmd()

        assert tool.tool_z._probe_tool_z(exts[1], 150.0, False, None, gcmd) == 0.25

        assert events == [
            "AFC_SELECT_TOOL TOOL=extruder1",
            "M104 S150.0",
            ([175.0, 160.0, None], 150.0),
            ([None, None, 10.0], 10.0),
            "M109 S150.0",
            "probe",
            "M104 S0",
            ([None, None, 10.0], 10.0)]
        tool.tool_z.z_probe.home.assert_not_called()
        tool.tool_z.z_probe.probe.assert_called_once_with(gcmd)

    def test_the_first_tool_homes_before_it_probes(self):
        tool, exts = _make_z_tool()
        events = []
        tool.tool_z.z_probe.home.side_effect = lambda g: events.append("home")
        tool.tool_z.z_probe.probe.side_effect = lambda g: events.append("probe") or 0.0
        gcmd = _build_gcmd()
        tool.tool_z._probe_tool_z(exts[0], 150.0, True, None, gcmd)
        assert events == ["home", "probe"]
        tool.tool_z.z_probe.home.assert_called_once_with(gcmd)

    def test_the_selection_and_temperature_use_the_given_values(self):
        tool, exts = _make_z_tool()
        tool.tool_z.z_probe.probe.return_value = 0.0
        gcmd = _build_gcmd()
        tool.tool_z._probe_tool_z(exts[1], 175.0, False, None, gcmd)
        assert [c.args for c in tool.afc.run_script.call_args_list] == [
            ("AFC_SELECT_TOOL TOOL=extruder1", gcmd), ("M104 S175.0", gcmd),
            ("M109 S175.0", gcmd), ("M104 S0", gcmd)]

    def test_logs_the_tool_being_measured(self):
        tool, exts = _make_z_tool()
        tool.tool_z.z_probe.probe.return_value = 0.0
        tool.tool_z._probe_tool_z(exts[1], 150.0, False, None, _build_gcmd())
        assert tool.logger.messages == [
            ("info", "my_tc measuring Z of e1"),
            ("info", "my_tc waiting for e1 to reach 150C before probing")]

    def _run_events(self, tool, ext, next_tool=None):
        events = []
        tool.afc.run_script.side_effect = lambda s, g: events.append(s)
        tool.afc.toolhead.manual_move.side_effect = lambda c, s: events.append("move")
        tool.tool_z.z_probe.probe.side_effect = lambda g: events.append("probe") or 0.0
        tool.tool_z._probe_tool_z(ext, 150.0, False, next_tool, _build_gcmd())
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
        tool.tool_z.z_probe.probe.return_value = 0.0
        tool.tool_z._probe_tool_z(exts[1], 172.5, False, None, _build_gcmd())
        assert tool.logger.messages == [
            ("info", "my_tc measuring Z of e1"),
            ("info", "my_tc waiting for e1 to reach 172.5C before probing"),
            ("info", "my_tc wiping e1 on the brush")]

    def test_wipe_uses_the_configured_wipe_macro(self):
        tool, exts = _make_z_tool()
        tool.afc.wipe = True
        tool.afc.wipe_cmd = "MY_WIPE"
        tool.tool_z.z_probe.probe.return_value = 0.0
        tool.tool_z._probe_tool_z(exts[1], 150.0, False, None, _build_gcmd())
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
        tool.tool_z.z_probe.probe.return_value = 0.0
        gcmd = _build_gcmd()
        tool.tool_z._probe_tool_z(exts[0], 190.0, True, exts[1], gcmd)
        assert ("SET_HEATER_TEMPERATURE HEATER=extruder1 TARGET=190.0", gcmd) in [
            c.args for c in tool.afc.run_script.call_args_list]


class TestWaitForTemp:
    def test_logs_the_hotend_being_waited_on_then_waits(self):
        tool, exts = _make_z_tool()
        events = []
        tool.afc.run_script.side_effect = lambda s, g: events.append(
            (s, list(tool.logger.messages)))
        gcmd = _build_gcmd()
        tool.tool_z._wait_for_temp(exts[1], 180.0, gcmd)
        assert events == [("M109 S180.0",
                           [("info", "my_tc waiting for e1 to reach 180C before probing")])]
        tool.afc.run_script.assert_called_once_with("M109 S180.0", gcmd)

    def test_a_fractional_temperature_keeps_its_decimals(self):
        tool, exts = _make_z_tool()
        tool.tool_z._wait_for_temp(exts[0], 172.5, _build_gcmd())
        assert tool.logger.messages == [
            ("info", "my_tc waiting for e0 to reach 172.5C before probing")]


class TestPreheatOff:
    def test_turns_off_the_heater_of_each_tool(self):
        tool, exts = _make_z_tool(tools=3)
        gcmd = _build_gcmd()
        tool.tool_z._preheat_off(exts[1:], gcmd)
        assert [c.args for c in tool.afc.run_script.call_args_list] == [
            ("SET_HEATER_TEMPERATURE HEATER=extruder1 TARGET=0", gcmd),
            ("SET_HEATER_TEMPERATURE HEATER=extruder2 TARGET=0", gcmd)]
        assert tool.logger.messages == []

    def test_no_tools_runs_nothing(self):
        tool, _ = _make_z_tool()
        tool.tool_z._preheat_off([], _build_gcmd())
        tool.afc.run_script.assert_not_called()

    def test_a_failure_is_logged_and_the_rest_are_still_turned_off(self):
        tool, exts = _make_z_tool(tools=3)
        tool.afc.run_script.side_effect = [tool.printer.command_error("no heater"), None]
        gcmd = _build_gcmd()
        tool.tool_z._preheat_off(exts[1:], gcmd)
        assert tool.afc.run_script.call_count == 2
        assert tool.afc.run_script.call_args_list[1].args == (
            "SET_HEATER_TEMPERATURE HEATER=extruder2 TARGET=0", gcmd)
        assert tool.logger.messages == [
            ("error", "my_tc could not turn the heater of e1 off: no heater")]


class TestHeaterOff:
    def test_turns_the_heater_off(self):
        tool, _ = _make_z_tool()
        gcmd = _build_gcmd()
        tool.tool_z._heater_off(gcmd)
        tool.afc.run_script.assert_called_once_with("M104 S0", gcmd)
        assert tool.logger.messages == []

    def test_a_failure_is_logged_not_raised(self):
        tool, _ = _make_z_tool()
        tool.afc.run_script.side_effect = tool.printer.command_error("no heater")
        tool.tool_z._heater_off(_build_gcmd())
        assert tool.logger.messages == [
            ("error", "my_tc could not turn the heater off: no heater")]


class TestSetToolZOffset:
    def test_applies_and_saves_the_offset(self):
        tool, exts = _make_z_tool()
        exts[1].gcode_z_offset = 0.01
        tool.tool_z._set_tool_z_offset(exts[1], 0.0412, True)
        assert exts[1].gcode_z_offset == 0.0412
        tool.afc.function.ConfigRewrite.assert_called_once_with(
            "AFC_extruder e1", "gcode_z_offset", 0.0412,
            "\n e1 gcode_z_offset: New: 0.0412 Old: 0.01")
        assert tool.logger.messages == []

    def test_applies_the_offset_without_saving(self):
        tool, exts = _make_z_tool()
        exts[1].gcode_z_offset = 0.02
        tool.tool_z._set_tool_z_offset(exts[1], -0.01, False)
        assert exts[1].gcode_z_offset == -0.01
        tool.afc.function.ConfigRewrite.assert_not_called()
        assert tool.logger.messages == [
            ("info", "my_tc e1 gcode_z_offset: New: -0.01 Old: 0.02 (not saved)")]


class TestConfirmToolZ:
    def test_tells_what_will_happen_and_offers_both_ways_to_start(self):
        tool, exts = _make_z_tool()
        tool.tool_z._confirm_tool_z(exts, 162.5, _build_gcmd())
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
        tool.tool_z._confirm_tool_z = MagicMock()
        gcmd = _build_gcmd({"PROMPT": "1", "TEMP": "170"})
        tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(gcmd)
        tool.tool_z._confirm_tool_z.assert_called_once_with([exts[1], exts[0]], 170.0, gcmd)
        tool.afc.run_script.assert_not_called()
        tool.afc.toolhead.manual_move.assert_not_called()
        tool.tool_z.z_probe.probe.assert_not_called()
        assert tool.logger.messages == []

    def test_prompt_is_refused_like_the_calibration_itself(self):
        tool, _ = _make_z_tool(homed=False)
        with pytest.raises(Exception) as exc:
            tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd({"PROMPT": "1"}))
        assert str(exc.value) == "Home the printer before calibrating the tool Z offsets"
        assert tool.logger.messages == []

    @pytest.mark.parametrize("params", [{}, {"PROMPT": "0"}])
    def test_without_prompt_it_closes_the_dialog_and_starts(self, params):
        tool, _ = _make_z_tool()
        self._probe_results(tool, [0.0, 0.05])
        tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd(params))
        assert tool.logger.messages == [
            ("raw", "// action:prompt_end"),
            ("info", "my_tc measuring Z of e0"),
            ("info", "my_tc waiting for e0 to reach 150C before probing"),
            ("info", "my_tc measuring Z of e1"),
            ("info", "my_tc waiting for e1 to reach 150C before probing"),
            ("info", "my_tc docking e1")]
        assert tool.tool_z.z_probe.probe.call_count == 2

    def _probe_results(self, tool, results):
        tool.tool_z.z_probe.probe.side_effect = results

    def test_no_probe_refuses(self):
        tool, _ = _make_z_tool()
        tool.tool_z.z_probe = None
        gcmd = _build_gcmd()
        with pytest.raises(Exception):
            tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(gcmd)
        gcmd.error.assert_called_once_with("[AFC_Toolchanger my_tc] has no z_probe set")

    def test_not_homed_refuses(self):
        tool, _ = _make_z_tool(homed=False)
        gcmd = _build_gcmd()
        with pytest.raises(Exception):
            tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(gcmd)
        gcmd.error.assert_called_once_with(
            "Home the printer before calibrating the tool Z offsets")
        tool.function.is_homed.assert_called_once_with(for_move=True)
        tool.afc.run_script.assert_not_called()

    def test_during_a_print_refuses(self):
        tool, _ = _make_z_tool(printing=True)
        gcmd = _build_gcmd()
        with pytest.raises(Exception):
            tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(gcmd)
        gcmd.error.assert_called_once_with("Can't calibrate the tool Z offsets during a print")
        tool.afc.run_script.assert_not_called()

    def test_no_tools_refuses(self):
        tool, _ = _make_z_tool(tools=0)
        gcmd = _build_gcmd()
        with pytest.raises(Exception):
            tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(gcmd)
        gcmd.error.assert_called_once_with("[AFC_Toolchanger my_tc] has no tools to calibrate")

    def test_offsets_are_relative_to_the_first_tool(self):
        tool, exts = _make_z_tool(tools=3)
        self._probe_results(tool, [0.02, 0.0534, -0.0111])
        tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        assert [e.gcode_z_offset for e in exts] == [0.0, 0.0334, -0.0311]

    def test_the_first_tool_is_the_one_with_the_lowest_tool_number(self):
        tool, exts = _make_z_tool(tools=2)
        exts[0].tool_number = 1
        exts[1].tool_number = 0
        self._probe_results(tool, [0.1, 0.3])
        tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        selected = [c.args[0] for c in tool.afc.run_script.call_args_list
                    if c.args[0].startswith("AFC_SELECT_TOOL")]
        assert selected == ["AFC_SELECT_TOOL TOOL=extruder1", "AFC_SELECT_TOOL TOOL=extruder"]
        assert exts[1].gcode_z_offset == 0.0
        assert exts[0].gcode_z_offset == 0.2

    def test_saves_the_offsets_by_default(self):
        tool, exts = _make_z_tool()
        self._probe_results(tool, [0.0, 0.05])
        tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        assert [c.args for c in tool.afc.function.ConfigRewrite.call_args_list] == [
            ("AFC_extruder e0", "gcode_z_offset", 0.0,
             "\n e0 gcode_z_offset: New: 0.0 Old: 0.0"),
            ("AFC_extruder e1", "gcode_z_offset", 0.05,
             "\n e1 gcode_z_offset: New: 0.05 Old: 0.0")]

    def test_save_zero_only_applies_the_offsets(self):
        tool, exts = _make_z_tool()
        self._probe_results(tool, [0.0, 0.05])
        tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd({"SAVE": "0"}))
        assert exts[1].gcode_z_offset == 0.05
        tool.afc.function.ConfigRewrite.assert_not_called()

    def test_uses_the_configured_temperature_by_default(self):
        tool, _ = _make_z_tool()
        self._probe_results(tool, [0.0, 0.0])
        tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        heats = [c.args[0] for c in tool.afc.run_script.call_args_list
                 if c.args[0].startswith("M109")]
        assert heats == ["M109 S150.0", "M109 S150.0"]

    def test_the_temp_parameter_overrides_the_configured_temperature(self):
        tool, _ = _make_z_tool()
        self._probe_results(tool, [0.0, 0.0])
        tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd({"TEMP": "190"}))
        heats = [c.args[0] for c in tool.afc.run_script.call_args_list
                 if c.args[0].startswith("M109")]
        assert heats == ["M109 S190.0", "M109 S190.0"]

    def test_only_the_first_tool_homes(self):
        tool, _ = _make_z_tool(tools=3)
        self._probe_results(tool, [0.0, 0.0, 0.0])
        gcmd = _build_gcmd()
        tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(gcmd)
        tool.tool_z.z_probe.home.assert_called_once_with(gcmd)
        assert tool.tool_z.z_probe.probe.call_count == 3

    def test_the_heater_is_turned_off_at_the_end(self):
        tool, _ = _make_z_tool()
        self._probe_results(tool, [0.0, 0.0])
        tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        scripts = [c.args[0] for c in tool.afc.run_script.call_args_list]
        assert scripts[-2:] == ["M104 S0", "AFC_UNSELECT_TOOL"]

    def test_the_last_tool_is_docked_after_the_offsets_are_saved(self):
        tool, exts = _make_z_tool()
        events = []
        tool.afc.function.ConfigRewrite.side_effect = lambda *a: events.append("saved")
        tool.afc.run_script.side_effect = lambda s, g: events.append(s)
        self._probe_results(tool, [0.0, 0.05])
        gcmd = _build_gcmd()
        tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(gcmd)
        assert events[-3:] == ["saved", "saved", "AFC_UNSELECT_TOOL"]
        assert tool.afc.run_script.call_args_list[-1].args == ("AFC_UNSELECT_TOOL", gcmd)
        assert tool.logger.messages[-1] == ("info", "my_tc docking e1")

    def test_the_tool_stays_mounted_when_docking_after_is_off(self):
        tool, exts = _make_z_tool(values={**Z_PROBE_VALUES, "z_probe_dock_after": False})
        self._probe_results(tool, [0.0, 0.05])
        tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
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
            tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        assert [e.gcode_z_offset for e in exts] == [0.0, 0.05]
        assert tool.afc.function.ConfigRewrite.call_count == 2

    def test_each_tool_is_given_the_tool_measured_after_it(self):
        tool, exts = _make_z_tool(tools=3, values={**Z_PROBE_VALUES, "z_probe_preheat_next": True})
        self._probe_results(tool, [0.0, 0.0, 0.0])
        tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        heats = [c.args[0] for c in tool.afc.run_script.call_args_list
                 if c.args[0].startswith("SET_HEATER_TEMPERATURE")
                 and "TARGET=150" in c.args[0]]
        assert heats == ["SET_HEATER_TEMPERATURE HEATER=extruder1 TARGET=150.0",
                         "SET_HEATER_TEMPERATURE HEATER=extruder2 TARGET=150.0"]

    def test_preheated_heaters_are_turned_off_at_the_end_when_the_option_is_on(self):
        tool, exts = _make_z_tool(tools=3, values={**Z_PROBE_VALUES, "z_probe_preheat_next": True,
                                                   "z_probe_dock_after": False})
        self._probe_results(tool, [0.0, 0.0, 0.0])
        tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        assert [c.args[0] for c in tool.afc.run_script.call_args_list[-3:]] == [
            "M104 S0", "SET_HEATER_TEMPERATURE HEATER=extruder1 TARGET=0",
            "SET_HEATER_TEMPERATURE HEATER=extruder2 TARGET=0"]

    def test_a_failed_probe_still_turns_off_the_preheated_heaters(self):
        tool, exts = _make_z_tool(tools=3, values={**Z_PROBE_VALUES, "z_probe_preheat_next": True})
        self._probe_results(tool, [0.0, tool.printer.command_error("Touch failed")])
        with pytest.raises(Exception, match="Touch failed"):
            tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        scripts = [c.args[0] for c in tool.afc.run_script.call_args_list]
        assert scripts[-3:] == ["M104 S0", "SET_HEATER_TEMPERATURE HEATER=extruder1 TARGET=0",
                                "SET_HEATER_TEMPERATURE HEATER=extruder2 TARGET=0"]

    def test_no_other_heaters_are_touched_when_the_option_is_off(self):
        tool, _ = _make_z_tool(tools=3)
        self._probe_results(tool, [0.0, 0.0, 0.0])
        tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        assert not any(c.args[0].startswith("SET_HEATER_TEMPERATURE")
                       for c in tool.afc.run_script.call_args_list)

    def test_a_failed_probe_stops_turns_the_heater_off_and_changes_no_offsets(self):
        tool, exts = _make_z_tool(tools=3)
        exts[0].gcode_z_offset = 0.5
        self._probe_results(tool, [0.0, tool.printer.command_error("Touch failed")])
        with pytest.raises(Exception, match="Touch failed"):
            tool.tool_z.cmd_AFC_CALIBRATE_TOOL_Z(_build_gcmd())
        assert tool.tool_z.z_probe.probe.call_count == 2
        assert tool.afc.run_script.call_args_list[-1].args[0] == "M104 S0"
        assert [e.gcode_z_offset for e in exts] == [0.5, 0.0, 0.0]
        tool.afc.function.ConfigRewrite.assert_not_called()
