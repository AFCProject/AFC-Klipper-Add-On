# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.

# Unit tests for afc_lib's afc_lib/toolchanger/dock_position.py

from __future__ import annotations

import importlib.util
import sys
from configparser import Error as ConfigError
from unittest.mock import MagicMock, call, patch

import pytest

from afc_lib.toolchanger import dock_position
from afc_lib.toolchanger.dock_position import AFCDockPositionCalibration
from tests.lib.toolchanger.test_dock_path import _make, _raises
from tests.test_AFC_Toolchanger import _build_gcmd

COMMAND = "AFC_CALIBRATE_DOCK EXTRUDER=extruder1"
CANCEL = ("raw", "// action:prompt_footer_button Cancel|RESPOND TYPE=command "
                 "MSG=action:prompt_end|warning")
SHOW = ("raw", "// action:prompt_show")
# Position the toolhead of `_make` starts at
START_TEXT = "X: 50.0 Y: 60.0 Z: 5.0"
PARK_TEXT = "X: 100.0 Y: 10.0 Z: 300.0"
UNSET_TEXT = "X: not set Y: not set Z: not set"


def _make_position(saved=False, tools=2):
    """Unit with tools ready to calibrate, their dock positions are only set with `saved`."""
    unit, exts, _ = _make(start=False, tools=tools)
    if not saved:
        for ext in exts:
            ext.params = {}
    unit.afc.function.ConfigRewrite = MagicMock()
    return unit, exts, unit.dock_position


def _selection_messages(report_lines, buttons):
    return [("raw", "// action:prompt_begin Dock position calibration"),
            *[("raw", f"// action:prompt_text {line}") for line in report_lines],
            ("raw", "// action:prompt_text Mount a tool on the carriage by hand and select it "
                    "to calibrate its dock."),
            *[("raw", f"// action:prompt_button {button}|primary") for button in buttons],
            ("raw", "// action:prompt_footer_button Back|AFC_CALIBRATION|info"), CANCEL, SHOW]


def _jog_messages(position, saved=None, step="1", notice=None):
    rows = [[f"{size}|{COMMAND} STEP={size}|{'primary' if size == step else 'secondary'}"
             for size in ("0.1", "0.5", "1", "5", "25")],
            [f"Y+|{COMMAND} Y={step}|info"],
            [f"X-|{COMMAND} X=-{step}|info", f"Refresh|{COMMAND}|info",
             f"X+|{COMMAND} X={step}|info"],
            [f"Y-|{COMMAND} Y=-{step}|info"],
            [f"Z+|{COMMAND} Z={step}|info", f"Z-|{COMMAND} Z=-{step}|info"],
            ["Back to tools|AFC_CALIBRATE_DOCK|info"]]
    lines = [f"Jog step: {step} mm",
             "Jog until extruder1 is in its dock at the 0 point of its paths, with the toolhead "
             "still attached. If the tool slides to lock, save before the slide. Keep the motors "
             "on, a toolhead moved by hand is not tracked.",
             f"Position: {position}. Refresh to see new position"]
    footer = [f"Save|{COMMAND} SAVE=1|primary"]
    if notice is not None:
        lines.insert(0, notice)
    if saved is not None:
        lines.append(f"Saved: {saved}")
    messages = ["prompt_begin Extruder1 dock position", *[f"prompt_text {ln}" for ln in lines]]
    for row in rows:
        messages += ["prompt_button_group_start", *[f"prompt_button {button}" for button in row],
                     "prompt_button_group_end"]
    messages += [f"prompt_footer_button {button}" for button in footer]
    return [*[("raw", f"// action:{message}") for message in messages], CANCEL, SHOW]


class TestModuleImportGuards:
    @pytest.mark.parametrize("module, message", [
        ("afc_lib.utils", "Error when trying to import afc_lib.utils.ERROR_STR"),
        ("afc_lib.toolchanger.dock_path",
         "Error trying to import afc_lib.toolchanger.dock_path, please rerun install-afc.sh"),
        ("afc_lib.prompt", "Error trying to import afc_lib.prompt, please rerun install-afc.sh"),
    ])
    def test_a_missing_module_raises_the_install_error(self, module, message):
        spec = importlib.util.spec_from_file_location("afc_lib.toolchanger.dock_position_probe",
                                                      dock_position.__file__)
        fresh = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {module: None}):
            with pytest.raises(ConfigError) as exc:
                spec.loader.exec_module(fresh)
        assert str(exc.value).startswith(message)


class TestInit:
    def test_the_command_is_registered_without_a_macro_button(self):
        unit, _, _ = _make_position()
        unit.functions.register_commands.reset_mock()
        cal = AFCDockPositionCalibration(unit)
        assert cal.step == 1.0
        unit.functions.register_commands.assert_called_once_with(
            False, "AFC_CALIBRATE_DOCK", cal.cmd_AFC_CALIBRATE_DOCK,
            cal.cmd_AFC_CALIBRATE_DOCK_help)


class TestCheckReady:
    def test_nothing_is_raised_when_ready(self):
        _, _, cal = _make_position()
        assert cal._check_ready(_build_gcmd()) is None

    def test_a_print_is_refused(self):
        unit, _, cal = _make_position()
        unit.function.in_print.return_value = True
        _raises(cal._check_ready, _build_gcmd(),
                "Can't calibrate the dock positions during a print")

    def test_a_running_path_calibration_is_refused(self):
        unit, _, cal = _make_position()
        unit.dock_path.session = MagicMock()
        _raises(cal._check_ready, _build_gcmd(),
                "Finish the dock path calibration or run AFC_DOCK_PATH_CANCEL before "
                "calibrating a dock position")


class TestGetTool:
    def _refused(self, cal, tool_key, message):
        _raises(lambda gcmd: cal._get_tool(tool_key, gcmd), _build_gcmd(), message)

    def test_a_ready_tool_is_returned(self):
        unit, exts, cal = _make_position()
        assert cal._get_tool("extruder1", _build_gcmd()) is exts[1]
        unit.function.is_homed.assert_called_once_with(for_move=True)

    def test_an_unknown_extruder_is_refused(self):
        _, _, cal = _make_position()
        self._refused(cal, "bogus", "Key:bogus invalid for EXTRUDER")

    def test_a_tool_of_another_unit_is_refused(self):
        _, exts, cal = _make_position()
        exts[1].tc_unit_obj = MagicMock()
        self._refused(cal, "extruder1", "Key:extruder1 invalid for EXTRUDER")

    def test_a_tool_with_a_custom_swap_is_refused(self):
        _, exts, cal = _make_position()
        exts[1].uses_native_swap.return_value = False
        self._refused(cal, "extruder1",
                      "extruder1 uses custom_tool_swap, it has no dock position to calibrate")

    def test_an_unhomed_printer_is_refused(self):
        unit, _, cal = _make_position()
        unit.function.is_homed.return_value = False
        self._refused(cal, "extruder1", "Home the printer before calibrating a dock position")


class TestPositionText:
    def test_rounds_the_position_below_the_tool_offsets(self):
        unit, exts, cal = _make_position()
        exts[0].gcode_x_offset = 9.0
        unit.transform.tool = exts[0]
        unit.transform.next_transform.position = [142.20049, -6.0, 308.1996, 0.0]
        assert cal._position_text() == "X: 142.2 Y: -6.0 Z: 308.2"


class TestSavePosition:
    def test_applies_and_writes_each_axis(self):
        unit, exts, cal = _make_position()
        exts[1].params = {"params_park_x": 140, "params_safe_y": 120}
        unit.transform.next_transform.position = [142.20049, -6.0, 308.1996, 0.0]
        cal._save_position(exts[1])
        assert exts[1].params == {"params_park_x": 142.2, "params_park_y": -6.0,
                                  "params_park_z": 308.2, "params_safe_y": 120}
        assert unit.afc.function.ConfigRewrite.call_args_list == [
            call("AFC_extruder extruder1", "params_park_x", 142.2,
                 "\n extruder1 params_park_x: New: 142.2 Old: 140", uncomment=True),
            call("AFC_extruder extruder1", "params_park_y", -6.0,
                 "\n extruder1 params_park_y: New: -6.0 Old: None", uncomment=True),
            call("AFC_extruder extruder1", "params_park_z", 308.2,
                 "\n extruder1 params_park_z: New: 308.2 Old: None", uncomment=True)]
        assert unit.logger.messages == []


class TestSavedText:
    def test_missing_values_are_not_set(self):
        _, exts, cal = _make_position()
        exts[0].params = {"params_park_x": 0, "params_park_z": 308.2}
        assert cal._saved_text(exts[0]) == "X: 0 Y: not set Z: 308.2"


class TestReport:
    def test_lists_every_tool(self):
        unit, exts, cal = _make_position(saved=True)
        exts[1].params = {}
        assert cal._report(exts) == (f"{unit.name} dock positions:\nextruder {PARK_TEXT}\n"
                                     f"extruder1 {UNSET_TEXT}")


class TestShowSelection:
    def test_a_tool_with_a_custom_swap_has_no_button(self):
        unit, exts, cal = _make_position()
        exts[0].uses_native_swap.return_value = False
        cal._show_selection(exts, _build_gcmd())
        assert unit.logger.messages == _selection_messages(
            [f"{unit.name} dock positions:", f"extruder {UNSET_TEXT}", f"extruder1 {UNSET_TEXT}"],
            [f"extruder1|{COMMAND}"])


class TestShowJog:
    def test_an_unsaved_position_is_left_out(self):
        unit, exts, cal = _make_position()
        cal._show_jog(exts[1], _build_gcmd())
        assert unit.logger.messages == _jog_messages(START_TEXT)

    def test_a_saved_position_is_shown(self):
        unit, exts, cal = _make_position(saved=True)
        cal.step = 0.5
        cal._show_jog(exts[1], _build_gcmd())
        assert unit.logger.messages == _jog_messages(START_TEXT, PARK_TEXT, step="0.5")

    @pytest.mark.parametrize("missing", ["params_park_x", "params_park_y", "params_park_z"])
    def test_an_incomplete_position_is_left_out(self, missing):
        unit, exts, cal = _make_position(saved=True)
        del exts[1].params[missing]
        cal._show_jog(exts[1], _build_gcmd())
        assert unit.logger.messages == _jog_messages(START_TEXT)


class TestCmdAFCCalibrateDock:
    def _run(self, cal, **params):
        cal.cmd_AFC_CALIBRATE_DOCK(_build_gcmd(params))

    def test_the_report_runs_when_nothing_else_can(self):
        unit, exts, cal = _make_position()
        exts[0].tool_number, exts[1].tool_number = 1, 0
        unit.function.in_print.return_value = True
        unit.function.is_homed.return_value = False
        unit.dock_path.session = MagicMock()
        self._run(cal, REPORT=1)
        assert unit.logger.messages == [
            ("info", f"{unit.name} dock positions:\nextruder1 {UNSET_TEXT}\n"
                     f"extruder {UNSET_TEXT}")]

    def test_a_print_is_refused_before_the_selection(self):
        unit, _, cal = _make_position()
        unit.function.in_print.return_value = True
        _raises(cal.cmd_AFC_CALIBRATE_DOCK, _build_gcmd(),
                "Can't calibrate the dock positions during a print")
        assert unit.logger.messages == []

    def test_without_an_extruder_shows_the_selection(self):
        unit, _, cal = _make_position()
        self._run(cal)
        assert unit.logger.messages == _selection_messages(
            [f"{unit.name} dock positions:", f"extruder {UNSET_TEXT}", f"extruder1 {UNSET_TEXT}"],
            ["extruder|AFC_CALIBRATE_DOCK EXTRUDER=extruder", f"extruder1|{COMMAND}"])

    def test_an_extruder_shows_the_dialog_without_moving(self):
        unit, _, cal = _make_position()
        self._run(cal, EXTRUDER="extruder1")
        assert unit.logger.messages == _jog_messages(START_TEXT)
        assert unit.transform.next_transform.moves == []

    def test_an_invalid_extruder_does_not_move(self):
        unit, _, cal = _make_position()
        _raises(cal.cmd_AFC_CALIBRATE_DOCK, _build_gcmd({"EXTRUDER": "bogus", "X": 1}),
                "Key:bogus invalid for EXTRUDER")
        assert unit.transform.next_transform.moves == []

    def test_a_jog_is_one_move_and_only_logs_the_position(self):
        unit, _, cal = _make_position()
        self._run(cal, EXTRUDER="extruder1", X=-10, Z=0.5)
        assert unit.transform.next_transform.moves == [([40.0, 60.0, 5.5, 7.0], 10.0)]
        assert unit.logger.messages == [("info", "Extruder1 position: X: 40.0 Y: 60.0 Z: 5.5")]

    def test_a_new_step_is_kept_and_shown(self):
        unit, _, cal = _make_position()
        self._run(cal, EXTRUDER="extruder1", STEP=5)
        assert cal.step == 5.0
        assert unit.transform.next_transform.moves == []
        assert unit.logger.messages == _jog_messages(START_TEXT, step="5")

    def test_a_jog_with_a_new_step_does_both(self):
        unit, _, cal = _make_position()
        self._run(cal, EXTRUDER="extruder1", Y=2, STEP=0.1)
        assert cal.step == 0.1
        assert unit.logger.messages == [
            ("info", "Extruder1 position: X: 50.0 Y: 62.0 Z: 5.0"),
            *_jog_messages("X: 50.0 Y: 62.0 Z: 5.0", step="0.1")]

    @pytest.mark.parametrize("name, value", [("X", 50.1), ("Y", -50.1), ("Z", 50.1),
                                             ("STEP", 50.1), ("STEP", 0)])
    def test_a_distance_out_of_range_is_refused(self, name, value):
        unit, _, cal = _make_position()
        with pytest.raises(Exception, match=name):
            self._run(cal, EXTRUDER="extruder1", **{name: value})
        assert unit.transform.next_transform.moves == []
        assert cal.step == 1.0

    def test_save_stores_and_shows_the_position_without_moving(self):
        unit, exts, cal = _make_position()
        self._run(cal, EXTRUDER="extruder1", SAVE=1, X=1)
        assert exts[0].params == {}
        assert exts[1].params == {"params_park_x": 50.0, "params_park_y": 60.0,
                                  "params_park_z": 5.0}
        assert unit.transform.next_transform.moves == []
        assert unit.logger.messages == _jog_messages(
            START_TEXT, START_TEXT, notice="SUCCESS: extruder1 dock position saved")

    def test_the_confirmation_is_gone_when_the_dialog_is_refreshed(self):
        unit, _, cal = _make_position()
        self._run(cal, EXTRUDER="extruder1", SAVE=1)
        unit.logger.messages.clear()
        self._run(cal, EXTRUDER="extruder1")
        assert unit.logger.messages == _jog_messages(START_TEXT, START_TEXT)
