# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.

# Unit tests for afc_lib's afc_lib/toolchanger/dock_path.py

from __future__ import annotations

import ast
import importlib.util
import sys
from configparser import Error as ConfigError
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest

from afc_lib.toolchanger import DETECT_ABSENT, DETECT_PRESENT, dock_path
from afc_lib.toolchanger.dock_path import (AFCDockPathCalibration, AFCDockPathSession,
                                           _capitalize, _on_line, _same_position, _tidy)
from afc_lib.unit.atc import ATC_DEFAULT_TEMPLATES, ATC_DROPOFF_GCODE, ATC_PICKUP_GCODE
from tests.conftest import CommandError
from tests.lib.unit.atc.test_atc import PIN, _make_atc, _with_stepper
from tests.lib.unit.atc.test_gcode import _render, _tool
from tests.test_AFC_Toolchanger import (_build_gcmd, _make_native_tool,
                                        _make_native_toolchanger)

PARK = {"params_park_x": 100.0, "params_park_y": 10.0, "params_park_z": 300.0}
SHARED = {"params_safe_y": 120.0, "params_fast_speed": 30000, "params_path_speed": 1800}
START = [100.0, 120.0, 300.0]
WARN_FIRST = ("X or Z was jogged with or after Y. A tool change goes to the X and Z of the first "
              "point in front of the dock and then moves in along Y.")
WARN_NOT_STRAIGHT = ("The jogs since the last point were not in one straight line. A tool change "
                     "moves straight to this point, record a point at every corner to avoid that.")

PRINT_STARTED = ("A print was started during the dock path calibration. Run AFC_DOCK_PATH_CANCEL, "
                 "or apply the recorded points after the print.")

SLOW_HELP = ("Record slow: tool changes move to this point at 0.5 times params_path_speed. Use it "
             "where the tool latches or releases.")
VERIFY_HELP = ("Record + verify: tool changes check here that the tool is {state}, and stop with "
               "an error if it is not.")
POSITION = "Position: {position}. Refresh to see new position"
START_POSITION = POSITION.format(position="X: 100.0 Y: 120.0 Z: 300.0")
DOCK_POSITION = "Dock position: X: 100.0 Y: 10.0 Z: 300.0"
START_DELTA = "Delta from dock: X: 0.0 Y: 110.0 Z: 0.0"


class FakeToolhead:
    """The transform below the tool offsets, keeps the position like klipper's toolhead does."""
    def __init__(self, position):
        self.position = list(position)
        self.moves = []

    def get_position(self):
        return list(self.position)

    def move(self, newpos, speed):
        self.moves.append((list(newpos), speed))
        self.position = list(newpos)


def _make(kind="pickup", pin=PIN, start=True, tools=2):
    """Unit with `tools` tools ready to calibrate the first one, and a gcmd mock. With `start`
    the calibration is running in front of the dock and the logs of the start are cleared."""
    unit = _make_atc(values={"detection_pin": pin} if pin else None)
    _with_stepper(unit)
    exts = []
    for i in range(tools):
        name = f"extruder{i or ''}"
        ext = _make_native_tool(unit, name, name, i)
        ext.fullname = f"AFC_extruder {name}"
        ext.fan_name = None
        ext.params = {**SHARED, **PARK}
        ext.own_params = set(PARK)
        ext.gcode_text = dict(ATC_DEFAULT_TEMPLATES)
        exts.append(ext)
    unit.function.in_print.return_value = False
    unit.function.is_homed.return_value = True
    unit.has_detection = pin is not None
    unit.tool_mounted = kind == "dropoff"
    unit.active_tool = exts[0] if kind == "dropoff" else None
    unit.transform.next_transform = FakeToolhead([50.0, 60.0, 5.0, 7.0])
    unit.afc.toolhead.get_status.return_value = {"axis_maximum": [350.0, 350.0, 320.0, 0.0]}
    unit.afc.run_script = MagicMock()
    unit.logger.messages.clear()
    if start:
        unit.dock_path.cmd_AFC_CALIBRATE_DOCK_PATH(
            _build_gcmd({"EXTRUDER": "extruder", "PATH": kind}))
        unit.logger.messages.clear()
        unit.transform.next_transform.moves.clear()
        unit.gcode_move.reset_mock()
        unit.afc.toolhead.wait_moves.reset_mock()
    return unit, exts, unit.dock_path


def _make_native(*states):
    """`native` unit with one tool per detection pin state, ready to calibrate."""
    unit = _make_native_toolchanger()
    exts = []
    for i, state in enumerate(states):
        name = f"extruder{i or ''}"
        ext = _make_native_tool(unit, name, name, i, detect_state=state)
        ext.fan_name = None
        ext.params = {**SHARED, **PARK}
        ext.own_params = set(PARK)
        ext.gcode_text = dict(ATC_DEFAULT_TEMPLATES)
        exts.append(ext)
    unit.function.is_homed.return_value = True
    unit.has_detection = True
    unit._update_detected_tool()
    unit._adopt_detected_tool()
    unit.transform.next_transform = FakeToolhead([50.0, 60.0, 5.0, 7.0])
    unit.afc.toolhead.get_status.return_value = {"axis_maximum": [350.0, 350.0, 320.0, 0.0]}
    unit.afc.run_script = MagicMock()
    unit.logger.messages.clear()
    return unit, exts, unit.dock_path


def _jog(cal, **axes):
    cal.cmd_AFC_DOCK_PATH_JOG(_build_gcmd(axes))


def _record(cal, **params):
    cal.cmd_AFC_DOCK_PATH_RECORD(_build_gcmd(params))


def _logs(unit):
    """Log messages without the lines of the dialog."""
    return [entry for entry in unit.logger.messages if entry[0] != "raw"]


def _dialog(unit):
    """Text lines and buttons of the last dialog, buttons as {label: (command, style)}."""
    lines = [msg for level, msg in unit.logger.messages if level == "raw"]
    begin = max(i for i, line in enumerate(lines) if "prompt_begin" in line)
    lines = lines[begin:]
    assert lines[-1] == "// action:prompt_show"
    text = [line.split("prompt_text ", 1)[1] for line in lines if "prompt_text " in line]
    buttons = {}
    for line in lines:
        if "button " in line:
            label, command, style = line.split("button ", 1)[1].split("|")
            buttons[label] = (command, style)
    return lines[0].split("prompt_begin ", 1)[1], text, buttons


def _raises(func, gcmd, message):
    with pytest.raises(CommandError) as exc:
        func(gcmd)
    assert str(exc.value) == message


class TestModuleImportGuards:
    @pytest.mark.parametrize("module, message", [
        ("afc_lib.utils", "Error when trying to import afc_lib.utils.ERROR_STR"),
        ("afc_lib.prompt", "Error trying to import afc_lib.prompt, please rerun install-afc.sh"),
    ])
    def test_a_missing_module_raises_the_install_error(self, module, message):
        spec = importlib.util.spec_from_file_location("afc_lib.toolchanger.dock_path_probe",
                                                      dock_path.__file__)
        fresh = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {module: None}):
            with pytest.raises(ConfigError) as exc:
                spec.loader.exec_module(fresh)
        assert str(exc.value).startswith(message)


class TestSamePosition:
    def test_rounding_noise_is_ignored(self):
        assert _same_position([1.0, 2.0, 3.0], [1.0000001, 2.0, 2.9999999]) is True

    @pytest.mark.parametrize("axis", [0, 1, 2])
    def test_a_difference_on_any_axis_counts(self, axis):
        other = [1.0, 2.0, 3.0]
        other[axis] -= 0.01
        assert _same_position([1.0, 2.0, 3.0], other) is False


class TestOnLine:
    @pytest.mark.parametrize("position, expected", [
        ([2.0, 4.0, 0.0], True), ([10.0, 20.0, 0.0], True), ([-1.0, -2.0, 0.0], True),
        ([2.0, 4.0005, 0.0], True), ([2.0, 4.1, 0.0], False), ([2.0, 4.0, 0.1], False)])
    def test_only_positions_on_the_line_count(self, position, expected):
        assert _on_line([0.0, 0.0, 0.0], [5.0, 10.0, 0.0], position) is expected

    @pytest.mark.parametrize("position, expected", [([1.0, 2.0, 3.0], True),
                                                    ([1.0, 2.0, 4.0], False)])
    def test_a_line_without_length_is_a_point(self, position, expected):
        assert _on_line([1.0, 2.0, 3.0], [1.0, 2.0, 3.0], position) is expected


class TestTidy:
    def test_whole_numbers_become_int(self):
        assert repr(_tidy(-12.0000001)) == "-12"

    def test_fractions_are_rounded_to_a_micron(self):
        assert repr(_tidy(3.5004)) == "3.5"
        assert repr(_tidy(0.12345)) == "0.123"


class TestAFCDockPathSessionInit:
    def test_starts_without_points_at_the_start_position(self):
        tool = SimpleNamespace(params=PARK)
        session = AFCDockPathSession(tool, "pickup", START)
        assert (session.tool, session.kind, session.step) == (tool, "pickup", 1.0)
        assert (session.trail, session.points, session.marks) == ([START], [], [])
        assert session.tool_seen is False


class TestAFCDockPathSessionOption:
    @pytest.mark.parametrize("kind", ["pickup", "dropoff"])
    def test_names_the_config_option_of_the_path(self, kind):
        assert AFCDockPathSession(MagicMock(), kind, START).option == f"params_{kind}_path"


class TestAFCDockPathSessionExpectedTool:
    def test_a_pickup_ends_with_the_tool_and_a_dropoff_without(self):
        tool = MagicMock()
        assert AFCDockPathSession(tool, "pickup", START).expected_tool is tool
        assert AFCDockPathSession(tool, "dropoff", START).expected_tool is None


class TestAFCDockPathSessionAtRecordedPoint:
    @pytest.mark.parametrize("marks, at_point", [([], False), ([0], False), ([0, 1], True)])
    def test_only_the_last_point_at_the_current_position_counts(self, marks, at_point):
        session = AFCDockPathSession(MagicMock(), "pickup", START)
        session.trail = [START, [100.0, 60.0, 300.0]]
        session.marks = marks
        assert session.at_recorded_point is at_point


class TestAFCDockPathSessionFromPark:
    def test_the_park_position_is_subtracted(self):
        session = AFCDockPathSession(SimpleNamespace(params=PARK), "pickup", START)
        assert session.from_park([101.5, 8.0, 288.25]) == {"x": 1.5, "y": -2, "z": -11.75}


class TestAFCDockPathSessionPath:
    def _session(self, *points):
        session = AFCDockPathSession(MagicMock(), "pickup", START)
        session.points = list(points)
        return session

    def test_x_is_left_out_when_it_never_changes(self):
        session = self._session({"x": 0, "y": 2, "z": -12}, {"x": 0, "y": 0, "z": 1, "f": 0.5})
        assert session.path() == [{"y": 2, "z": -12}, {"y": 0, "z": 1, "f": 0.5}]

    def test_x_is_kept_in_every_point_when_one_uses_it(self):
        points = [{"x": 0, "y": 2, "z": -12}, {"x": 3, "y": 2, "z": -12}]
        session = self._session(*points)
        assert session.path() == points
        assert session.path()[0] is not session.points[0]


class TestAFCDockPathSessionReplayWarning:
    def _session(self, trail, marks=()):
        session = AFCDockPathSession(MagicMock(), "pickup", START)
        session.trail = [START] + trail
        session.marks = list(marks)
        return session

    def test_a_first_point_reached_along_y_last_is_fine(self):
        trail = [[101.0, 120.0, 300.0], [101.0, 120.0, 288.0], [101.0, 12.0, 288.0]]
        assert self._session(trail).replay_warning() is None

    @pytest.mark.parametrize("last", [[101.0, 50.0, 300.0], [100.0, 50.0, 288.0]])
    def test_x_or_z_after_y_warns_for_the_first_point(self, last):
        trail = [[100.0, 50.0, 300.0], last]
        assert self._session(trail).replay_warning() == WARN_FIRST

    @pytest.mark.parametrize("target", [[105.0, 115.0, 300.0], [100.0, 115.0, 295.0]])
    def test_a_diagonal_jog_to_the_first_point_warns(self, target):
        assert self._session([target]).replay_warning() == WARN_FIRST

    def test_a_diagonal_jog_back_to_the_starting_y_warns(self):
        trail = [[100.0, 115.0, 300.0], [105.0, 120.0, 300.0]]
        assert self._session(trail).replay_warning() == WARN_FIRST

    def test_one_diagonal_jog_after_a_point_is_replayed_as_jogged(self):
        trail = [[100.0, 12.0, 300.0], [100.0, 10.0, 288.0]]
        assert self._session(trail, [1]).replay_warning() is None

    def test_several_jogs_along_one_axis_are_replayed_as_jogged(self):
        trail = [[100.0, 12.0, 300.0], [100.0, 12.0, 299.0], [100.0, 12.0, 298.0]]
        assert self._session(trail, [1]).replay_warning() is None

    def test_jogs_along_two_axes_after_a_point_warn(self):
        trail = [[100.0, 12.0, 300.0], [100.0, 12.0, 288.0], [100.0, 10.0, 288.0]]
        assert self._session(trail, [1]).replay_warning() == WARN_NOT_STRAIGHT

    def test_a_detour_that_ends_on_one_axis_warns(self):
        trail = [[100.0, 20.0, 300.0], [105.0, 20.0, 300.0], [105.0, 15.0, 300.0],
                 [100.0, 15.0, 300.0]]
        assert self._session(trail, [1]).replay_warning() == WARN_NOT_STRAIGHT

    def test_a_detour_back_to_the_last_point_warns(self):
        trail = [[100.0, 20.0, 300.0], [100.0, 15.0, 300.0], [100.0, 20.0, 300.0]]
        assert self._session(trail, [1]).replay_warning() == WARN_NOT_STRAIGHT

    def test_overshooting_along_the_line_is_fine(self):
        trail = [[100.0, 20.0, 300.0], [100.0, 14.0, 300.0], [100.0, 15.0, 300.0]]
        assert self._session(trail, [1]).replay_warning() is None

    def test_equal_diagonal_jogs_are_replayed_as_jogged(self):
        trail = [[100.0, 20.0, 300.0], [101.0, 19.0, 300.0], [102.0, 18.0, 300.0]]
        assert self._session(trail, [1]).replay_warning() is None

    def test_a_native_backend_tool_is_not_warned_about_the_first_point(self):
        tool = SimpleNamespace(tc_unit_obj=SimpleNamespace(backend_name="native"))
        session = AFCDockPathSession(tool, "pickup", START)
        session.trail = [START, [105.0, 115.0, 300.0]]
        assert session.replay_warning() is None

    def test_an_atc_backend_tool_still_warns_about_the_first_point(self):
        tool = SimpleNamespace(tc_unit_obj=SimpleNamespace(backend_name="atc"))
        session = AFCDockPathSession(tool, "pickup", START)
        session.trail = [START, [105.0, 115.0, 300.0]]
        assert session.replay_warning() == WARN_FIRST


class TestAFCDockPathCalibrationInit:
    def test_commands_are_registered_without_macro_buttons(self):
        unit = MagicMock()
        unit.afc.show_macros = True
        cal = AFCDockPathCalibration(unit)
        assert cal.session is None
        assert (cal.unit, cal.afc, cal.logger) == (unit, unit.afc, unit.logger)
        expected = [call(False, "AFC_CALIBRATE_DOCK_PATH", cal.cmd_AFC_CALIBRATE_DOCK_PATH,
                         cal.cmd_AFC_CALIBRATE_DOCK_PATH_help)]
        for action in ("JOG", "BACK", "RECORD", "REMOVE", "APPLY", "CANCEL"):
            name = f"AFC_DOCK_PATH_{action}"
            expected.append(call(False, name, getattr(cal, f"cmd_{name}"),
                                 getattr(cal, f"cmd_{name}_help")))
        assert unit.functions.register_commands.call_args_list == expected


class TestPosition:
    def test_reads_below_the_tool_offsets(self):
        unit, exts, cal = _make(start=False)
        exts[0].gcode_x_offset = 9.0
        unit.transform.tool = exts[0]
        assert cal._position() == [50.0, 60.0, 5.0]


class TestIsAt:
    @pytest.mark.parametrize("homed, position, expected", [
        (True, [50.0, 60.0, 5.0], True), (False, [50.0, 60.0, 5.0], False),
        (True, [50.0, 60.0, 6.0], False)])
    def test_needs_both_the_homing_and_the_position(self, homed, position, expected):
        unit, _, cal = _make(start=False)
        unit.function.is_homed.return_value = homed
        assert cal._is_at(position) is expected
        unit.function.is_homed.assert_called_once_with(for_move=True)


class TestMove:
    def test_moves_without_extruding_and_waits(self):
        unit, _, cal = _make()
        cal._move([1.0, 2.0, 3.0], 12.0)
        assert unit.transform.next_transform.moves == [([1.0, 2.0, 3.0, 7.0], 12.0)]
        unit.gcode_move.reset_last_position.assert_called_once_with()
        unit.afc.toolhead.wait_moves.assert_called_once_with()


class TestRequireSession:
    def test_returns_the_running_calibration(self):
        _, _, cal = _make()
        assert cal._require_session(_build_gcmd()) is cal.session

    def test_raises_without_one(self):
        _, _, cal = _make(start=False)
        _raises(cal._require_session, _build_gcmd(), "No dock path calibration is running, "
                "start one with AFC_CALIBRATE_DOCK_PATH")


class TestRequireNoPrint:
    def test_nothing_is_raised_without_a_print(self):
        _, _, cal = _make()
        assert cal._require_no_print(_build_gcmd()) is None

    def test_a_print_raises(self):
        unit, _, cal = _make()
        unit.function.in_print.return_value = True
        _raises(cal._require_no_print, _build_gcmd(), PRINT_STARTED)


class TestRequirePosition:
    MESSAGE = ("The toolhead was moved or lost its position during the dock path calibration. "
               "Apply the recorded points or run AFC_DOCK_PATH_CANCEL.")

    def test_returns_the_calibration_while_the_toolhead_is_where_it_was_left(self):
        unit, _, cal = _make()
        assert cal._require_position(_build_gcmd()) is cal.session
        unit.function.is_homed.assert_called_with(for_move=True)

    def test_raises_when_only_the_homing_is_lost(self):
        unit, _, cal = _make()
        unit.function.is_homed.return_value = False
        _raises(cal._require_position, _build_gcmd(), self.MESSAGE)

    def test_raises_when_only_the_position_changed(self):
        unit, _, cal = _make()
        unit.transform.next_transform.position[1] -= 5
        _raises(cal._require_position, _build_gcmd(), self.MESSAGE)

    def test_raises_during_a_print_at_the_same_position(self):
        unit, _, cal = _make()
        unit.function.in_print.return_value = True
        _raises(cal._require_position, _build_gcmd(), PRINT_STARTED)


class TestOccupiedDock:
    def test_the_saved_position_of_a_tool_is_found(self):
        unit, exts, cal = _make(start=False)
        exts[0].params["params_park_x"] = 200.0
        unit.transform.next_transform.position = [100.0, 10.0, 300.0, 0.0]
        assert cal._occupied_dock() is exts[1]

    @pytest.mark.parametrize("position", [[100.1, 10.0, 300.0, 0.0], [100.0, 10.1, 300.0, 0.0],
                                          [100.0, 10.0, 300.1, 0.0]])
    def test_a_toolhead_that_left_the_dock_on_any_axis_is_clear(self, position):
        unit, _, cal = _make(start=False)
        unit.transform.next_transform.position = position
        assert cal._occupied_dock() is None

    def test_a_tool_without_a_full_position_is_skipped(self):
        unit, exts, cal = _make(start=False, tools=1)
        del exts[0].params["params_park_z"]
        unit.transform.next_transform.position = [100.0, 10.0, 300.0, 0.0]
        assert cal._occupied_dock() is None


class TestCheckTool:
    def _check(self, cal, tool, kind, message):
        _raises(lambda gcmd: cal._check_tool(tool, kind, gcmd), _build_gcmd(), message)

    @pytest.mark.parametrize("kind", ["pickup", "dropoff"])
    def test_a_ready_tool_passes(self, kind):
        _, exts, cal = _make(kind, start=False)
        gcmd = _build_gcmd()
        cal._check_tool(exts[0], kind, gcmd)
        gcmd.error.assert_not_called()

    def test_a_print_is_refused(self):
        unit, exts, cal = _make(start=False)
        unit.function.in_print.return_value = True
        self._check(cal, exts[0], "pickup", "Can't calibrate a dock path during a print")

    def test_a_running_tool_change_is_refused(self):
        unit, exts, cal = _make(start=False)
        unit.swapping = True
        self._check(cal, exts[0], "pickup", "Can't calibrate a dock path during a tool change")

    def test_an_unhomed_printer_is_refused(self):
        unit, exts, cal = _make(start=False)
        unit.function.is_homed.return_value = False
        self._check(cal, exts[0], "pickup", "Home the printer before calibrating a dock path")

    def test_a_tool_with_a_custom_swap_is_refused(self):
        _, exts, cal = _make(start=False)
        exts[0].uses_native_swap.return_value = False
        self._check(cal, exts[0], "pickup",
                    "extruder uses custom_tool_swap, it has no dock path")

    def test_a_unit_with_only_custom_swaps_is_refused(self):
        unit, exts, cal = _make(start=False)
        for ext in exts:
            ext.uses_native_swap.return_value = False
        # Only installed when a tool of the unit is changed by AFC itself
        unit.transform.next_transform = None
        self._check(cal, exts[0], "pickup",
                    "extruder uses custom_tool_swap, it has no dock path")

    def test_missing_params_are_named(self):
        _, exts, cal = _make(start=False)
        del exts[0].params["params_park_x"], exts[0].params["params_safe_y"]
        self._check(cal, exts[0], "pickup",
                    "Set params_park_x, params_safe_y for extruder before calibrating its path. "
                    "AFC_CALIBRATE_DOCK finds the dock position")

    def test_the_dock_calibration_is_not_mentioned_when_the_position_is_set(self):
        _, exts, cal = _make(start=False)
        del exts[0].params["params_safe_y"]
        self._check(cal, exts[0], "pickup",
                    "Set params_safe_y for extruder before calibrating its path")

    def test_a_toolhead_that_is_still_in_a_dock_is_refused(self):
        unit, exts, cal = _make("dropoff", start=False)
        exts[1].params["params_park_x"] = 200.0
        unit.transform.next_transform.position = [200.0, 10.0, 300.0, 0.0]
        self._check(cal, exts[0], "dropoff",
                    "The toolhead is still in the dock of extruder1. Jog it clear before "
                    "calibrating a path, which starts with a move to params_safe_y")

    @pytest.mark.parametrize("kind", ["pickup", "dropoff"])
    def test_gcode_that_does_not_use_the_path_is_refused(self, kind):
        _, exts, cal = _make(kind, start=False)
        other = "dropoff" if kind == "pickup" else "pickup"
        exts[0].gcode_text[f"{kind}_gcode"] = f"G0 X{{tool.params_{other}_path}}"
        self._check(cal, exts[0], kind, f"The {kind}_gcode of extruder does not use "
                    f"params_{kind}_path, a recorded path would do nothing")

    def test_native_pins_refuse_a_pickup_while_another_tool_is_seen(self):
        unit, exts, cal = _make_native(DETECT_ABSENT, DETECT_PRESENT)
        unit.active_tool = None
        self._check(cal, exts[0], "pickup",
                    "A tool is mounted. Dock it before calibrating a pickup")

    def test_a_dropoff_needs_the_tool_mounted(self):
        _, exts, cal = _make("dropoff", start=False)
        self._check(cal, exts[1], "dropoff",
                    "extruder1 is not mounted. Mount it and run AFC_SET_ACTIVE_TOOL "
                    "EXTRUDER=extruder1 before calibrating its dropoff")

    def test_a_pickup_is_refused_when_only_afc_knows_a_tool(self):
        unit, exts, cal = _make(start=False)
        unit.active_tool = exts[1]
        self._check(cal, exts[0], "pickup",
                    "A tool is mounted. Dock it before calibrating a pickup")

    def test_a_pickup_is_refused_when_only_the_pin_sees_a_tool(self):
        unit, exts, cal = _make(start=False)
        unit.tool_mounted = True
        self._check(cal, exts[0], "pickup",
                    "A tool is mounted. Dock it before calibrating a pickup")

    def test_the_tool_state_is_ignored_without_a_pin(self):
        unit, exts, cal = _make(pin=None, start=False)
        unit.tool_mounted = True
        gcmd = _build_gcmd()
        cal._check_tool(exts[0], "pickup", gcmd)
        gcmd.error.assert_not_called()


class TestToolSeen:
    @pytest.mark.parametrize("states, seen", [
        ((DETECT_ABSENT, DETECT_ABSENT), False), ((DETECT_ABSENT, DETECT_PRESENT), True)])
    def test_any_pin_of_the_unit_counts(self, states, seen):
        _, _, cal = _make_native(*states)
        assert cal._tool_seen() is seen


class TestApproach:
    def test_lifts_then_moves_y_x_and_z_at_the_path_speed(self):
        unit, exts, cal = _make(start=False)
        assert cal._approach(exts[0], "pickup") == [100.0, 120.0, 300.0]
        assert unit.transform.next_transform.moves == [
            ([50.0, 60.0, 6.0, 7.0], 30.0), ([50.0, 120.0, 6.0, 7.0], 30.0),
            ([100.0, 120.0, 6.0, 7.0], 30.0), ([100.0, 120.0, 300.0, 7.0], 30.0)]

    def test_z_is_the_height_of_the_first_point_of_the_same_path(self):
        _, exts, cal = _make(start=False)
        exts[0].params["params_pickup_path"] = [{"z": -12, "y": 2}, {"z": 4}]
        exts[0].params["params_dropoff_path"] = [{"y": 2}]
        assert cal._approach(exts[0], "pickup")[2] == 288.0
        assert cal._approach(exts[0], "dropoff")[2] == 300.0

    @pytest.mark.parametrize("start_z, lifted_z", [(319.5, 320.0), (320.5, 320.5)])
    def test_the_lift_stops_at_the_top_and_never_lowers(self, start_z, lifted_z):
        unit, exts, cal = _make(start=False)
        unit.transform.next_transform.position[2] = start_z
        cal._approach(exts[0], "pickup")
        assert unit.transform.next_transform.moves[0][0][2] == lifted_z


class TestSyncActiveTool:
    def test_a_picked_up_tool_becomes_active(self):
        unit, exts, cal = _make(start=False)
        gcmd = _build_gcmd()
        cal._sync_active_tool(exts[1], gcmd)
        assert unit.active_tool is exts[1]
        unit.afc.run_script.assert_called_once_with("ACTIVATE_EXTRUDER EXTRUDER=extruder1",
                                                    gcmd=gcmd)
        unit.afc.function.handle_activate_extruder.assert_called_once_with(0, gcmd=gcmd)
        unit.afc.save_vars.assert_called_once_with()

    def test_a_docked_tool_is_no_longer_active(self):
        unit, _, cal = _make("dropoff", start=False)
        gcmd = _build_gcmd()
        cal._sync_active_tool(None, gcmd)
        assert unit.active_tool is None
        unit.afc.run_script.assert_not_called()
        unit.afc.function.handle_activate_extruder.assert_called_once_with(0, gcmd=gcmd)
        unit.afc.save_vars.assert_called_once_with()

    def test_a_tool_that_is_already_active_is_not_adopted_again(self):
        unit, exts, cal = _make("dropoff", start=False)
        unit.gcode_move.reset_mock()
        cal._sync_active_tool(exts[0], _build_gcmd())
        assert unit.active_tool is exts[0]
        unit.gcode_move.reset_last_position.assert_not_called()


class TestShowSelection:
    def test_offers_both_paths_of_every_tool_in_tool_order(self):
        unit, exts, cal = _make(start=False)
        exts[0].tool_number = 5
        cal._show_selection(_build_gcmd())
        title, text, buttons = _dialog(unit)
        assert title == "AFC dock path calibration"
        assert text == [
            "Pick a path to calibrate. The toolhead moves in front of the dock right away.",
            "It starts from params_safe_y, lined up with the park X of the tool. Z is the park Z, "
            "or the height of the first point if the path is already set.",
            "A dropoff needs the tool mounted, a pickup needs an empty toolhead."]
        start = "AFC_CALIBRATE_DOCK_PATH EXTRUDER="
        assert list(buttons.items()) == [
            ("extruder1 dropoff", (f"{start}extruder1 PATH=dropoff", "primary")),
            ("extruder1 pickup", (f"{start}extruder1 PATH=pickup", "secondary")),
            ("extruder dropoff", (f"{start}extruder PATH=dropoff", "primary")),
            ("extruder pickup", (f"{start}extruder PATH=pickup", "secondary")),
            ("Back", ("AFC_CALIBRATION", "info")),
            ("Cancel", ("RESPOND TYPE=command MSG=action:prompt_end", "warning"))]


class TestNoteDetectChange:
    def _check_changes(self, unit, cal, report):
        """`report` makes the pin callback run with what the pin sees."""
        cal.cmd_AFC_CALIBRATE_DOCK_PATH(_build_gcmd({"EXTRUDER": "extruder", "PATH": "pickup"}))
        for seen, text in ((True, "a tool"), (False, "no tool")):
            report(seen)
            assert cal.session.tool_seen is seen
            assert _dialog(unit)[1][1] == f"Detection pin sees {text}"
            unit.logger.messages.clear()
            unit.note_detect_change(2.0)
            assert unit.logger.messages == []

    def test_a_change_of_the_atc_pin_shows_the_dialog_once(self):
        unit, _, cal = _make(start=False)
        self._check_changes(unit, cal, lambda seen: unit._handle_detect(1.0, not seen))

    def test_a_change_of_a_tool_pin_shows_the_dialog_once(self):
        unit, exts, cal = _make_native(DETECT_ABSENT, DETECT_ABSENT)

        def report(seen):
            exts[0].detect_state = DETECT_PRESENT if seen else DETECT_ABSENT
            unit.note_detect_change(1.0)

        self._check_changes(unit, cal, report)

    def test_nothing_is_shown_without_a_calibration(self):
        unit, _, cal = _make(start=False)
        unit.tool_mounted = True
        cal.note_detect_change()
        assert unit.logger.messages == []


class TestCapitalize:
    @pytest.mark.parametrize("name, expected", [("extruder1", "Extruder1"), ("T0", "T0"),
                                                ("leftTool", "LeftTool"), ("", "")])
    def test_only_the_first_letter_changes(self, name, expected):
        assert _capitalize(name) == expected


class TestFormatPosition:
    def test_rounds_every_axis(self):
        _, _, cal = _make()
        assert cal._format_position([142.20049, -6.0, 308.1996]) == "X: 142.2 Y: -6.0 Z: 308.2"


class TestPositionText:
    def test_rounds_the_actual_position(self):
        unit, _, cal = _make()
        unit.transform.next_transform.position = [142.20049, -6.0, 308.1996, 0.0]
        assert cal._position_text() == "X: 142.2 Y: -6.0 Z: 308.2"


class TestDockPosition:
    def test_reads_every_park_param_of_the_tool(self):
        _, exts, cal = _make()
        exts[0].params["params_park_x"] = "101.5"
        assert cal._dock_position(exts[0]) == [101.5, 10.0, 300.0]


class TestLogPosition:
    def test_logs_the_actual_position(self):
        unit, _, cal = _make("dropoff")
        unit.transform.next_transform.position = [101.5, 12.0, 288.0, 7.0]
        cal._log_position(cal.session)
        assert unit.logger.messages == [
            ("info", "Extruder dropoff path position: X: 101.5 Y: 12.0 Z: 288.0")]


class TestShowSession:
    HINT = ("Line up with the dock in X and Z first. Then jog Y to where the head enters the dock "
            "and record the first point. Tool changes move to it at params_fast_speed.")

    def test_a_new_calibration_with_a_pin(self):
        unit, _, cal = _make()
        cal._show_session(cal.session)
        title, text, buttons = _dialog(unit)
        assert title == "Extruder pickup path"
        assert text == ["Jog step: 1 mm", "Detection pin sees no tool", START_POSITION,
                        DOCK_POSITION, START_DELTA, self.HINT,
                        VERIFY_HELP.format(state="mounted")]
        jog, record = "AFC_DOCK_PATH_JOG", "AFC_DOCK_PATH_RECORD"
        assert list(buttons.items()) == [
            ("0.1", (f"{jog} STEP=0.1", "secondary")), ("0.5", (f"{jog} STEP=0.5", "secondary")),
            ("1", (f"{jog} STEP=1", "primary")), ("5", (f"{jog} STEP=5", "secondary")),
            ("25", (f"{jog} STEP=25", "secondary")),
            ("Y+", (f"{jog} Y=1", "info")), ("X-", (f"{jog} X=-1", "info")),
            ("Undo jog", ("AFC_DOCK_PATH_BACK", "warning")), ("X+", (f"{jog} X=1", "info")),
            ("Y-", (f"{jog} Y=-1", "info")), ("Z+", (f"{jog} Z=1", "info")),
            ("Z-", (f"{jog} Z=-1", "info")),
            ("Record", (record, "primary")),
            ("Record + verify", (f"{record} VERIFY=1", "primary")),
            ("Refresh", (jog, "info")),
            ("Remove last point", ("AFC_DOCK_PATH_REMOVE", "warning")),
            ("Cancel", ("AFC_DOCK_PATH_CANCEL", "error"))]

    def test_a_mounted_tool_is_shown(self):
        unit, _, cal = _make("dropoff")
        cal._show_session(cal.session)
        assert _dialog(unit)[1][1] == "Detection pin sees a tool"

    def test_without_a_pin_nothing_can_be_verified(self):
        unit, _, cal = _make(pin=None)
        cal._show_session(cal.session)
        _, text, buttons = _dialog(unit)
        assert text == ["Jog step: 1 mm", START_POSITION, DOCK_POSITION, START_DELTA, self.HINT]
        assert [label for label in buttons if "verify" in label] == []

    def test_points_a_notice_and_the_ways_to_finish(self):
        unit, _, cal = _make()
        cal.session.points = [{"x": 0, "y": 2, "z": -12}]
        cal._show_session(cal.session, "careful")
        _, text, buttons = _dialog(unit)
        assert text == ["WARNING: careful", "Jog step: 1 mm",
                        "Detection pin sees no tool", START_POSITION, DOCK_POSITION, START_DELTA,
                        SLOW_HELP, VERIFY_HELP.format(state="mounted"), "1: {'y': 2, 'z': -12}"]
        assert list(buttons.items())[-4:] == [
            ("Save for all tools", ("AFC_DOCK_PATH_APPLY SAVE=all", "primary")),
            ("Save for extruder", ("AFC_DOCK_PATH_APPLY SAVE=tool", "primary")),
            ("Try unsaved", ("AFC_DOCK_PATH_APPLY SAVE=none", "secondary")),
            ("Cancel", ("AFC_DOCK_PATH_CANCEL", "error"))]

    def test_the_save_buttons_are_a_row_above_the_footer(self):
        unit, _, cal = _make()
        cal.session.points = [{"x": 0, "y": 2, "z": -12}]
        cal._show_session(cal.session)
        assert [msg for _, msg in unit.logger.messages][-7:] == [
            "// action:prompt_button_group_start",
            "// action:prompt_button Save for all tools|AFC_DOCK_PATH_APPLY SAVE=all|primary",
            "// action:prompt_button Save for extruder|AFC_DOCK_PATH_APPLY SAVE=tool|primary",
            "// action:prompt_button_group_end",
            "// action:prompt_footer_button Try unsaved|AFC_DOCK_PATH_APPLY SAVE=none|secondary",
            "// action:prompt_footer_button Cancel|AFC_DOCK_PATH_CANCEL|error",
            "// action:prompt_show"]

    def test_a_tool_with_its_own_path_can_only_save_for_itself(self):
        unit, exts, cal = _make()
        exts[0].own_params.add("params_pickup_path")
        cal.session.points = [{"x": 0, "y": 2, "z": -12}]
        cal._show_session(cal.session)
        assert list(_dialog(unit)[2])[-3:] == ["Save for extruder", "Try unsaved", "Cancel"]


class TestSessionText:
    def test_step_pin_and_points(self):
        unit, _, cal = _make("dropoff")
        cal.session.step = 0.5
        cal.session.tool_seen = True
        cal.session.points = [{"x": 0, "y": 2, "z": 3.5}, {"x": 0, "y": 0, "z": -12, "f": 0.5}]
        unit.transform.next_transform.position = [100.0, 10.0, 288.0, 7.0]
        assert cal._session_text(cal.session) == [
            "Jog step: 0.5 mm", "Detection pin sees a tool",
            POSITION.format(position="X: 100.0 Y: 10.0 Z: 288.0"), DOCK_POSITION,
            "Delta from dock: X: 0.0 Y: 0.0 Z: -12.0", SLOW_HELP,
            VERIFY_HELP.format(state="released"),
            "1: {'y': 2, 'z': 3.5}", "2: {'y': 0, 'z': -12, 'f': 0.5}"]

    def test_without_points_or_a_pin_it_explains_the_first_point(self):
        _, _, cal = _make(pin=None)
        assert cal._session_text(cal.session) == ["Jog step: 1 mm", START_POSITION, DOCK_POSITION,
                                                  START_DELTA, TestShowSession.HINT]


class TestFindUnitTool:
    def test_a_tool_of_the_unit_is_returned(self):
        _, exts, cal = _make(start=False)
        assert cal._find_unit_tool("extruder1", _build_gcmd()) is exts[1]

    def test_an_unknown_name_is_refused(self):
        _, _, cal = _make(start=False)
        _raises(lambda gcmd: cal._find_unit_tool("bogus", gcmd), _build_gcmd(),
                "Key:bogus invalid for EXTRUDER")

    def test_a_tool_of_another_unit_is_refused(self):
        _, exts, cal = _make(start=False)
        exts[1].tc_unit_obj = MagicMock()
        _raises(lambda gcmd: cal._find_unit_tool("extruder1", gcmd), _build_gcmd(),
                "Key:extruder1 invalid for EXTRUDER")


class TestHasDockPosition:
    def test_zero_counts_as_set(self):
        _, exts, cal = _make(start=False)
        exts[0].params = {"params_park_x": 0, "params_park_y": 0, "params_park_z": 0}
        assert cal._has_dock_position(exts[0]) is True

    @pytest.mark.parametrize("missing", ["params_park_x", "params_park_y", "params_park_z"])
    def test_every_axis_is_needed(self, missing):
        _, exts, cal = _make(start=False)
        del exts[0].params[missing]
        assert cal._has_dock_position(exts[0]) is False


class TestCrossButtons:
    def test_every_button_uses_the_command_and_the_step(self):
        _, _, cal = _make(start=False)
        center = ("Middle", "M", "error")
        assert cal._cross_buttons("JOG A=1", 0.5, center) == [
            [("0.1", "JOG A=1 STEP=0.1", "secondary"), ("0.5", "JOG A=1 STEP=0.5", "primary"),
             ("1", "JOG A=1 STEP=1", "secondary"), ("5", "JOG A=1 STEP=5", "secondary"),
             ("25", "JOG A=1 STEP=25", "secondary")],
            [("Y+", "JOG A=1 Y=0.5", "info")],
            [("X-", "JOG A=1 X=-0.5", "info"), center, ("X+", "JOG A=1 X=0.5", "info")],
            [("Y-", "JOG A=1 Y=-0.5", "info")],
            [("Z+", "JOG A=1 Z=0.5", "info"), ("Z-", "JOG A=1 Z=-0.5", "info")]]


class TestJogButtons:
    def test_the_chosen_step_is_highlighted_and_used_by_the_jogs(self):
        _, _, cal = _make()
        cal.session.step = 5.0
        steps, *cross = cal._jog_buttons(cal.session)[:5]
        assert [(label, style) for label, _, style in steps] == [
            ("0.1", "secondary"), ("0.5", "secondary"), ("1", "secondary"), ("5", "primary"),
            ("25", "secondary")]
        assert [[(label, command) for label, command, _ in row] for row in cross] == [
            [("Y+", "AFC_DOCK_PATH_JOG Y=5")],
            [("X-", "AFC_DOCK_PATH_JOG X=-5"), ("Undo jog", "AFC_DOCK_PATH_BACK"),
             ("X+", "AFC_DOCK_PATH_JOG X=5")],
            [("Y-", "AFC_DOCK_PATH_JOG Y=-5")],
            [("Z+", "AFC_DOCK_PATH_JOG Z=5"), ("Z-", "AFC_DOCK_PATH_JOG Z=-5")]]

    @pytest.mark.parametrize("pin, points, buttons", [
        (PIN, [], [("Record", ""), ("Record + verify", " VERIFY=1")]),
        (None, [], [("Record", "")]),
        (PIN, [{"x": 0, "y": 2, "z": 0}],
         [("Record", ""), ("Record slow", " F=0.5"), ("Record + verify", " VERIFY=1"),
          ("Record slow + verify", " F=0.5 VERIFY=1")]),
        (None, [{"x": 0, "y": 2, "z": 0}], [("Record", ""), ("Record slow", " F=0.5")])])
    def test_verify_needs_a_pin_and_slow_an_earlier_point(self, pin, points, buttons):
        _, _, cal = _make(pin=pin)
        cal.session.points = points
        rows = cal._jog_buttons(cal.session)
        assert [button for row in rows[5:-1] for button in row] == [
            (label, f"AFC_DOCK_PATH_RECORD{params}", "primary") for label, params in buttons]


class TestSaveButtons:
    @pytest.mark.parametrize("own, buttons", [
        (set(), [("Save for all tools", "AFC_DOCK_PATH_APPLY SAVE=all", "primary"),
                 ("Save for extruder", "AFC_DOCK_PATH_APPLY SAVE=tool", "primary")]),
        ({"params_pickup_path"}, [("Save for extruder", "AFC_DOCK_PATH_APPLY SAVE=tool",
                                   "primary")])])
    def test_a_tool_with_its_own_path_can_not_save_for_all(self, own, buttons):
        _, exts, cal = _make()
        exts[0].own_params.update(own)
        assert cal._save_buttons(cal.session) == buttons


class TestFinishButtons:
    @pytest.mark.parametrize("points, labels", [
        ([], ["Cancel"]),
        ([{"x": 0, "y": 2, "z": 0}], ["Try unsaved", "Cancel"])])
    def test_the_path_can_only_be_tried_with_points(self, points, labels):
        _, _, cal = _make()
        cal.session.points = points
        assert [label for label, _, _ in cal._finish_buttons(cal.session)] == labels


class TestCmdAFCCalibrateDockPath:
    def test_starts_in_front_of_the_dock(self):
        unit, exts, cal = _make(start=False)
        cal.cmd_AFC_CALIBRATE_DOCK_PATH(_build_gcmd({"EXTRUDER": "extruder", "PATH": "PICKUP"}))
        assert (cal.session.tool, cal.session.kind) == (exts[0], "pickup")
        assert cal.session.trail == [START]
        assert _logs(unit) == [
            ("info", "Extruder pickup path calibration started, current path: None")]
        assert _dialog(unit)[0] == "Extruder pickup path"

    @pytest.mark.parametrize("params", [{}, {"EXTRUDER": "extruder"}, {"PATH": "pickup"}])
    def test_asks_for_a_missing_tool_or_path(self, params):
        unit, _, cal = _make(start=False)
        cal.cmd_AFC_CALIBRATE_DOCK_PATH(_build_gcmd(params))
        assert _dialog(unit)[0] == "AFC dock path calibration"
        assert cal.session is None
        assert unit.transform.next_transform.moves == []

    def test_a_running_calibration_only_shows_its_dialog_again(self):
        unit, _, cal = _make()
        session = cal.session
        cal.cmd_AFC_CALIBRATE_DOCK_PATH(_build_gcmd({"EXTRUDER": "extruder1", "PATH": "pickup"}))
        assert cal.session is session
        assert _dialog(unit)[0] == "Extruder pickup path"
        assert unit.transform.next_transform.moves == []

    def test_an_unknown_path_raises(self):
        _, _, cal = _make(start=False)
        _raises(cal.cmd_AFC_CALIBRATE_DOCK_PATH,
                _build_gcmd({"EXTRUDER": "extruder", "PATH": "side"}),
                "PATH must be pickup or dropoff, not 'side'")

    def test_an_unknown_tool_raises(self):
        _, _, cal = _make(start=False)
        _raises(cal.cmd_AFC_CALIBRATE_DOCK_PATH,
                _build_gcmd({"EXTRUDER": "e9", "PATH": "pickup"}),
                "Key:e9 invalid for EXTRUDER")

    def test_a_tool_of_another_unit_raises(self):
        _, exts, cal = _make(start=False)
        exts[1].tc_unit_obj = MagicMock()
        _raises(cal.cmd_AFC_CALIBRATE_DOCK_PATH,
                _build_gcmd({"EXTRUDER": "extruder1", "PATH": "pickup"}),
                "Key:extruder1 invalid for EXTRUDER")

    def test_a_tool_that_is_not_ready_never_moves(self):
        unit, _, cal = _make(start=False)
        unit.function.is_homed.return_value = False
        _raises(cal.cmd_AFC_CALIBRATE_DOCK_PATH,
                _build_gcmd({"EXTRUDER": "extruder", "PATH": "pickup"}),
                "Home the printer before calibrating a dock path")
        assert cal.session is None
        assert unit.transform.next_transform.moves == []


class TestCmdAFCDockPathJog:
    def test_moves_by_the_distance_and_remembers_it(self):
        unit, _, cal = _make()
        _jog(cal, Y=-5, Z=2)
        assert unit.transform.next_transform.moves == [([100.0, 115.0, 302.0, 7.0], 10.0)]
        assert cal.session.trail == [START, [100.0, 115.0, 302.0]]
        assert cal.session.step == 1.0
        # No dialog is shown, a new one would flicker on every jog
        assert unit.logger.messages == [
            ("info", "Extruder pickup path position: X: 100.0 Y: 115.0 Z: 302.0")]

    def test_a_step_alone_does_not_move(self):
        unit, _, cal = _make()
        _jog(cal, STEP=0.5)
        assert cal.session.step == 0.5
        assert cal.session.trail == [START]
        assert unit.transform.next_transform.moves == []
        assert _dialog(unit)[2]["X-"] == ("AFC_DOCK_PATH_JOG X=-0.5", "info")
        assert _logs(unit) == []

    def test_a_jog_with_a_new_step_logs_and_shows_the_dialog(self):
        unit, _, cal = _make()
        _jog(cal, Y=-5, STEP=0.5)
        assert cal.session.step == 0.5
        assert _logs(unit) == [
            ("info", "Extruder pickup path position: X: 100.0 Y: 115.0 Z: 300.0")]
        assert _dialog(unit)[1][2] == POSITION.format(position="X: 100.0 Y: 115.0 Z: 300.0")

    def test_without_a_distance_the_dialog_shows_the_new_position(self):
        unit, _, cal = _make()
        _jog(cal, Y=-5)
        unit.transform.next_transform.moves.clear()
        unit.logger.messages.clear()
        _jog(cal)
        assert unit.transform.next_transform.moves == []
        assert cal.session.trail == [START, [100.0, 115.0, 300.0]]
        assert cal.session.step == 1.0
        assert _dialog(unit)[1][2] == POSITION.format(position="X: 100.0 Y: 115.0 Z: 300.0")
        assert _logs(unit) == []

    @pytest.mark.parametrize("params", [{"X": 50.1}, {"Y": -50.1}, {"STEP": 0}, {"STEP": 51}])
    def test_values_out_of_range_change_nothing(self, params):
        unit, _, cal = _make()
        with pytest.raises(CommandError):
            _jog(cal, **params)
        assert unit.transform.next_transform.moves == []
        assert cal.session.step == 1.0

    def test_a_move_klipper_refuses_is_not_remembered(self):
        unit, _, cal = _make()
        unit.transform.next_transform.move = MagicMock(side_effect=CommandError("out of range"))
        _raises(cal.cmd_AFC_DOCK_PATH_JOG, _build_gcmd({"Z": 40}), "out of range")
        assert cal.session.trail == [START]

    def test_does_not_move_during_a_print(self):
        unit, _, cal = _make()
        unit.function.in_print.return_value = True
        _raises(cal.cmd_AFC_DOCK_PATH_JOG, _build_gcmd({"Y": -5}), PRINT_STARTED)
        assert unit.transform.next_transform.moves == []
        assert cal.session.trail == [START]


class TestCmdAFCDockPathBack:
    def test_does_not_move_during_a_print(self):
        unit, _, cal = _make()
        _jog(cal, Y=-5)
        unit.transform.next_transform.moves.clear()
        unit.function.in_print.return_value = True
        _raises(cal.cmd_AFC_DOCK_PATH_BACK, _build_gcmd(), PRINT_STARTED)
        assert unit.transform.next_transform.moves == []
        assert len(cal.session.trail) == 2

    def test_moves_back_the_way_it_came(self):
        unit, _, cal = _make()
        _jog(cal, Y=-5)
        _jog(cal, Z=2)
        unit.transform.next_transform.moves.clear()
        unit.logger.messages.clear()
        cal.cmd_AFC_DOCK_PATH_BACK(_build_gcmd())
        cal.cmd_AFC_DOCK_PATH_BACK(_build_gcmd())
        assert unit.transform.next_transform.moves == [([100.0, 115.0, 300.0, 7.0], 10.0),
                                                       ([100.0, 120.0, 300.0, 7.0], 10.0)]
        assert cal.session.trail == [START]
        assert unit.logger.messages == [
            ("info", "Extruder pickup path position: X: 100.0 Y: 115.0 Z: 300.0"),
            ("info", "Extruder pickup path position: X: 100.0 Y: 120.0 Z: 300.0")]

    def test_nothing_to_undo_raises(self):
        _, _, cal = _make()
        _raises(cal.cmd_AFC_DOCK_PATH_BACK, _build_gcmd(), "There is no jog to undo")

    def test_stops_at_a_recorded_point(self):
        unit, _, cal = _make()
        _jog(cal, Y=-5)
        _record(cal)
        _jog(cal, Z=2)
        cal.cmd_AFC_DOCK_PATH_BACK(_build_gcmd())
        unit.transform.next_transform.moves.clear()
        _raises(cal.cmd_AFC_DOCK_PATH_BACK, _build_gcmd(),
                "The toolhead is at a recorded point, remove the point to go back further")
        assert unit.transform.next_transform.moves == []
        assert len(cal.session.trail) == 2


class TestCmdAFCDockPathRecord:
    def test_a_plain_point(self):
        unit, _, cal = _make()
        _jog(cal, Y=-50)
        unit.logger.messages.clear()
        _record(cal)
        assert cal.session.points == [{"x": 0, "y": 60, "z": 0}]
        assert cal.session.marks == [1]
        assert _logs(unit) == [("info", "Extruder pickup path point 1: {'x': 0, 'y': 60, "
                                        "'z': 0}")]

    def test_a_slow_verified_point(self):
        unit, exts, cal = _make()
        unit._verify_detected = MagicMock()
        _record(cal, F=0.5, VERIFY=1)
        assert cal.session.points == [{"x": 0, "y": 110, "z": 0, "f": 0.5, "verify": 1}]
        unit._verify_detected.assert_called_once_with(exts[0])

    def test_a_point_the_pin_disagrees_with_is_not_recorded(self):
        _, _, cal = _make("dropoff")
        with pytest.raises(Exception) as exc:
            _record(cal, VERIFY=1)
        assert str(exc.value) == ("Expected no tool mounted but the detection pin sees a tool "
                                  "mounted")
        assert (cal.session.points, cal.session.marks) == ([], [])

    @pytest.mark.parametrize("pin, params", [(PIN, {}), (None, {"VERIFY": 1})])
    def test_the_pin_is_only_checked_for_a_verified_point_with_a_pin(self, pin, params):
        unit, _, cal = _make(pin=pin)
        unit._verify_detected = MagicMock()
        _record(cal, **params)
        unit._verify_detected.assert_not_called()
        assert len(cal.session.points) == 1

    def test_the_same_position_is_not_recorded_twice(self):
        _, _, cal = _make()
        _record(cal)
        _raises(cal.cmd_AFC_DOCK_PATH_RECORD, _build_gcmd(),
                "This position is already recorded, jog to the next point first")
        assert len(cal.session.points) == 1

    def test_a_point_that_replays_differently_warns_in_the_log_and_the_dialog(self):
        unit, _, cal = _make()
        _record(cal)
        _jog(cal, Y=-5)
        _jog(cal, Z=2)
        unit.logger.messages.clear()
        _record(cal)
        assert cal.session.marks == [0, 2]
        assert _logs(unit) == [("info", "Extruder pickup path point 2: {'x': 0, 'y': 105, "
                                        "'z': 2}"), ("warning", WARN_NOT_STRAIGHT)]
        assert _dialog(unit)[1][0] == f"WARNING: {WARN_NOT_STRAIGHT}"


class TestCmdAFCDockPathRemove:
    def test_removes_the_last_point_without_moving(self):
        unit, _, cal = _make()
        _record(cal)
        _jog(cal, Y=-5)
        _record(cal)
        unit.transform.next_transform.moves.clear()
        cal.cmd_AFC_DOCK_PATH_REMOVE(_build_gcmd())
        assert cal.session.points == [{"x": 0, "y": 110, "z": 0}]
        assert cal.session.marks == [0]
        assert unit.transform.next_transform.moves == []
        assert _dialog(unit)[1][-1] == "1: {'y': 110, 'z': 0}"

    def test_nothing_to_remove_raises(self):
        _, _, cal = _make()
        _raises(cal.cmd_AFC_DOCK_PATH_REMOVE, _build_gcmd(),
                "There is no recorded point to remove")


class TestCmdAFCDockPathApply:
    def _recorded(self, kind="pickup", **kwargs):
        unit, exts, cal = _make(kind, **kwargs)
        _jog(cal, Y=-50)
        _record(cal)
        unit.tool_mounted = kind == "pickup"
        unit.logger.messages.clear()
        unit.transform.next_transform.moves.clear()
        return unit, exts, cal

    def test_a_pickup_leaves_the_dock_with_the_tool_active(self):
        unit, exts, cal = self._recorded()
        cal.cmd_AFC_DOCK_PATH_APPLY(_build_gcmd())
        assert exts[0].params["params_pickup_path"] == [{"y": 60, "z": 0}]
        assert "params_pickup_path" not in exts[1].params
        assert cal.session is None
        assert unit.active_tool is exts[0]
        assert unit.transform.next_transform.moves == [(START + [7.0], 30.0)]
        assert unit.logger.messages == [
            ("debug", "Verified tool extruder is mounted"),
            ("info", "extruder params_pickup_path: New: [{'y': 60, 'z': 0}] Old: None (not "
                     "saved)"), ("raw", "// action:prompt_end")]

    def test_a_dropoff_leaves_no_tool_active(self):
        unit, exts, cal = self._recorded("dropoff")
        cal.cmd_AFC_DOCK_PATH_APPLY(_build_gcmd({"SAVE": "none"}))
        assert exts[0].params["params_dropoff_path"] == [{"y": 60, "z": 0}]
        assert unit.active_tool is None

    def test_a_pin_that_disagrees_keeps_the_calibration_running(self):
        unit, exts, cal = self._recorded()
        unit.tool_mounted = False
        with pytest.raises(Exception) as exc:
            cal.cmd_AFC_DOCK_PATH_APPLY(_build_gcmd())
        assert str(exc.value) == ("Expected tool extruder mounted but the detection pin sees no "
                                  "tool mounted")
        assert cal.session is not None
        assert "params_pickup_path" not in exts[0].params

    def test_without_a_pin_the_path_is_trusted(self):
        unit, exts, cal = self._recorded(pin=None)
        unit.tool_mounted = False
        cal.cmd_AFC_DOCK_PATH_APPLY(_build_gcmd())
        assert unit.active_tool is exts[0]

    def test_a_jog_past_the_last_point_is_refused_until_undone(self):
        unit, exts, cal = self._recorded()
        _jog(cal, Z=1)
        _raises(cal.cmd_AFC_DOCK_PATH_APPLY, _build_gcmd(),
                "The toolhead was jogged since the last recorded point. Record this position or "
                "undo the jogs before applying the path.")
        assert cal.session is not None
        assert "params_pickup_path" not in exts[0].params
        cal.cmd_AFC_DOCK_PATH_BACK(_build_gcmd())
        cal.cmd_AFC_DOCK_PATH_APPLY(_build_gcmd())
        assert cal.session is None
        assert exts[0].params["params_pickup_path"] == [{"y": 60, "z": 0}]

    def test_a_jog_past_the_last_point_is_accepted_once_the_position_is_lost(self):
        unit, exts, cal = self._recorded()
        _jog(cal, Z=1)
        unit.function.is_homed.return_value = False
        unit.logger.messages.clear()
        unit.transform.next_transform.moves.clear()
        cal.cmd_AFC_DOCK_PATH_APPLY(_build_gcmd())
        assert cal.session is None
        assert exts[0].params["params_pickup_path"] == [{"y": 60, "z": 0}]
        assert unit.transform.next_transform.moves == []
        assert unit.logger.messages[-1] == ("warning", TestLeaveDock.WARNING)

    def test_a_print_refuses_and_keeps_the_calibration_running(self):
        unit, exts, cal = self._recorded()
        unit.function.in_print.return_value = True
        _raises(cal.cmd_AFC_DOCK_PATH_APPLY, _build_gcmd(), PRINT_STARTED)
        assert cal.session is not None
        assert "params_pickup_path" not in exts[0].params
        assert unit.transform.next_transform.moves == []

    def test_an_unknown_save_raises(self):
        _, _, cal = self._recorded()
        _raises(cal.cmd_AFC_DOCK_PATH_APPLY, _build_gcmd({"SAVE": "yes"}),
                "SAVE must be all, tool or none, not 'yes'")

    def test_no_points_raises(self):
        _, _, cal = _make()
        _raises(cal.cmd_AFC_DOCK_PATH_APPLY, _build_gcmd(),
                "Record at least one point before applying the path")

    def test_saving_for_all_is_refused_when_the_tool_has_its_own_path(self):
        _, exts, cal = self._recorded()
        exts[0].own_params.add("params_pickup_path")
        _raises(cal.cmd_AFC_DOCK_PATH_APPLY, _build_gcmd({"SAVE": "all"}),
                "extruder has its own params_pickup_path, use SAVE=tool")

    @pytest.mark.parametrize("own, save", [(True, "tool"), (False, "all")])
    def test_the_other_ways_to_save_are_accepted(self, own, save):
        unit, exts, cal = self._recorded()
        if own:
            exts[0].own_params.add("params_pickup_path")
        cal.cmd_AFC_DOCK_PATH_APPLY(_build_gcmd({"SAVE": save}))
        assert unit.afc.function.ConfigRewrite.call_count == 1


class TestStorePath:
    PATH = [{"y": 2, "z": -12}]
    MESSAGE = "extruder params_pickup_path: New: [{'y': 2, 'z': -12}] Old: old"

    def _setup(self):
        unit, exts, cal = _make(tools=3)
        cal.session.points = [{"x": 0, "y": 2, "z": -12}]
        for ext in exts:
            ext.params["params_pickup_path"] = "old"
        exts[2].own_params.add("params_pickup_path")
        return unit, exts, cal

    def test_all_sets_every_tool_that_follows_the_unit(self):
        unit, exts, cal = self._setup()
        cal._store_path(cal.session, "all")
        assert [ext.params["params_pickup_path"] for ext in exts] == [self.PATH, self.PATH, "old"]
        assert exts[0].own_params == set(PARK)
        unit.afc.function.ConfigRewrite.assert_called_once_with(
            "AFC_Toolchanger my_tc", "params_pickup_path", "[{'y': 2, 'z': -12}]", self.MESSAGE)
        assert _logs(unit) == []

    def test_tool_sets_and_saves_only_that_tool(self):
        unit, exts, cal = self._setup()
        cal._store_path(cal.session, "tool")
        assert [ext.params["params_pickup_path"] for ext in exts] == [self.PATH, "old", "old"]
        assert exts[0].own_params == set(PARK) | {"params_pickup_path"}
        unit.afc.function.ConfigRewrite.assert_called_once_with(
            "AFC_extruder extruder", "params_pickup_path", "[{'y': 2, 'z': -12}]", self.MESSAGE)
        assert _logs(unit) == []

    def test_none_sets_only_that_tool_and_saves_nothing(self):
        unit, exts, cal = self._setup()
        cal._store_path(cal.session, "none")
        assert [ext.params["params_pickup_path"] for ext in exts] == [self.PATH, "old", "old"]
        assert exts[0].own_params == set(PARK)
        unit.afc.function.ConfigRewrite.assert_not_called()
        assert _logs(unit) == [("info", f"{self.MESSAGE} (not saved)")]


class TestLeaveDock:
    WARNING = ("The toolhead is not at the last recorded point and was left where it is. Moves "
               "after that point are not part of the path.")

    def _setup(self):
        unit, _, cal = _make()
        _jog(cal, Y=-50)
        _record(cal)
        unit.logger.messages.clear()
        unit.transform.next_transform.moves.clear()
        return unit, cal

    def test_moves_out_to_the_safe_y(self):
        unit, cal = self._setup()
        cal._leave_dock(cal.session)
        assert unit.transform.next_transform.moves == [(START + [7.0], 30.0)]
        assert unit.logger.messages == []

    def test_stays_put_when_jogged_past_the_last_point(self):
        unit, cal = self._setup()
        _jog(cal, Z=1)
        unit.logger.messages.clear()
        unit.transform.next_transform.moves.clear()
        cal._leave_dock(cal.session)
        assert unit.transform.next_transform.moves == []
        assert unit.logger.messages == [("warning", self.WARNING)]

    def test_stays_put_when_not_homed(self):
        unit, cal = self._setup()
        unit.function.is_homed.return_value = False
        cal._leave_dock(cal.session)
        assert unit.transform.next_transform.moves == []
        assert unit.logger.messages == [("warning", self.WARNING)]


class TestCmdAFCDockPathCancel:
    MESSAGE = "Extruder {} path calibration cancelled, the toolhead was left where it is"

    @pytest.mark.parametrize("kind", ["pickup", "dropoff"])
    @pytest.mark.parametrize("mounted", [True, False])
    def test_the_active_tool_follows_the_pin(self, kind, mounted):
        unit, exts, cal = _make(kind)
        unit.tool_mounted = mounted
        cal.cmd_AFC_DOCK_PATH_CANCEL(_build_gcmd())
        assert cal.session is None
        assert unit.active_tool is (exts[0] if mounted else None)
        assert unit.transform.next_transform.moves == []
        assert unit.logger.messages == [("raw", "// action:prompt_end"),
                                        ("info", self.MESSAGE.format(kind))]

    def test_works_during_a_print(self):
        unit, _, cal = _make()
        unit.function.in_print.return_value = True
        cal.cmd_AFC_DOCK_PATH_CANCEL(_build_gcmd())
        assert cal.session is None

    def test_a_tool_set_by_the_user_is_kept(self):
        unit, exts, cal = _make("pickup")
        unit.tool_mounted = True
        unit.cmd_AFC_SET_ACTIVE_TOOL(_build_gcmd({"EXTRUDER": "extruder1"}))
        cal.cmd_AFC_DOCK_PATH_CANCEL(_build_gcmd())
        assert unit.active_tool is exts[1]

    def test_without_a_pin_the_user_is_asked_to_set_the_tool(self):
        unit, exts, cal = _make("dropoff", pin=None)
        cal.cmd_AFC_DOCK_PATH_CANCEL(_build_gcmd())
        assert unit.active_tool is exts[0]
        assert unit.logger.messages == [
            ("raw", "// action:prompt_end"),
            ("info", self.MESSAGE.format("dropoff")
             + ". Run AFC_SET_ACTIVE_TOOL if the mounted tool changed")]


class TestNativeCalibration:
    """A whole calibration on a unit with a detection pin per tool."""

    def _start(self, unit, cal, kind):
        cal.cmd_AFC_CALIBRATE_DOCK_PATH(_build_gcmd({"EXTRUDER": "extruder", "PATH": kind}))
        unit.logger.messages.clear()

    def _report(self, unit, ext, state):
        ext.detect_state = state
        unit.note_detect_change(1.0)

    def test_a_pickup_is_verified_with_the_pin_of_the_tool(self):
        unit, exts, cal = _make_native(DETECT_ABSENT, DETECT_ABSENT)
        self._start(unit, cal, "pickup")
        _jog(cal, Y=-50)
        with pytest.raises(Exception) as exc:
            _record(cal, VERIFY=1)
        assert str(exc.value) == "Expected tool extruder but detected None"
        self._report(unit, exts[0], DETECT_PRESENT)
        _record(cal, VERIFY=1)
        cal.cmd_AFC_DOCK_PATH_APPLY(_build_gcmd())
        assert exts[0].params["params_pickup_path"] == [{"y": 60, "z": 0, "verify": 1}]
        assert unit.active_tool is exts[0]
        assert cal.session is None

    def test_a_dropoff_leaves_no_tool_active(self):
        unit, exts, cal = _make_native(DETECT_PRESENT, DETECT_ABSENT)
        self._start(unit, cal, "dropoff")
        self._report(unit, exts[0], DETECT_ABSENT)
        _record(cal)
        cal.cmd_AFC_DOCK_PATH_APPLY(_build_gcmd())
        assert exts[0].params["params_dropoff_path"] == [{"y": 110, "z": 0}]
        assert unit.active_tool is None

    @pytest.mark.parametrize("state", [DETECT_PRESENT, DETECT_ABSENT])
    def test_after_a_cancel_the_active_tool_follows_its_own_pin(self, state):
        unit, exts, cal = _make_native(DETECT_PRESENT, DETECT_ABSENT)
        self._start(unit, cal, "dropoff")
        self._report(unit, exts[0], state)
        cal.cmd_AFC_DOCK_PATH_CANCEL(_build_gcmd())
        assert unit.active_tool is (exts[0] if state == DETECT_PRESENT else None)

    def test_after_a_cancel_another_tool_seen_by_its_pin_stays_active(self):
        unit, exts, cal = _make_native(DETECT_ABSENT, DETECT_ABSENT)
        self._start(unit, cal, "pickup")
        self._report(unit, exts[1], DETECT_PRESENT)
        cal.cmd_AFC_DOCK_PATH_CANCEL(_build_gcmd())
        assert unit.active_tool is exts[1]


class TestRecordedPathInTheBuiltInGcode:
    """A saved path run by the real templates visits the positions that were recorded."""

    @pytest.mark.parametrize("kind, template", [("pickup", ATC_PICKUP_GCODE),
                                                ("dropoff", ATC_DROPOFF_GCODE)])
    def test_the_template_visits_the_recorded_positions(self, kind, template):
        unit, _, cal = _make(kind)
        unit._verify_detected = MagicMock()
        for axes, params in (({"Z": -12}, None), ({"Y": -50}, None), ({"Y": -50}, {}),
                             ({"Z": 13.5}, {"F": 0.5, "VERIFY": 1}), ({"X": 2.25}, {})):
            _jog(cal, **axes)
            if params is not None:
                _record(cal, **params)
        cal.cmd_AFC_DOCK_PATH_APPLY(_build_gcmd({"SAVE": "all"}))
        saved = ast.literal_eval(unit.afc.function.ConfigRewrite.call_args.args[2])

        lines = _render(template, _tool(**{**SHARED, **PARK, f"params_{kind}_path": saved}))
        moves = [line for line in lines
                 if (line.startswith("G0 X")
                     and " Y" in line
                     and " Z" in line)]
        assert moves == ["G0 X100.0 Y20.0 Z288.0 F1800.0", "G0 X100.0 Y20.0 Z301.5 F900.0",
                         "G0 X102.25 Y20.0 Z301.5 F1800.0"]
