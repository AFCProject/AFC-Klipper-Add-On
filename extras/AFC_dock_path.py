# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.

# Interactive calibration of `params_pickup_path` and `params_dropoff_path` of a unit that
# changes tools itself. The user jogs the toolhead through the dock from a dialog and records the
# points of the path.

from __future__ import annotations

import traceback
from configparser import Error as error
from typing import TYPE_CHECKING, Dict, List, Optional, Tuple

if TYPE_CHECKING:
    from gcode import GCodeCommand
    from extras.AFC_Toolchanger import AfcToolchanger
    from extras.AFC_extruder import AFCExtruder
    from extras.AFC_utils import AFCGcmd

try: from extras.AFC_utils import ERROR_STR
except:
    err_str = f"Error when trying to import AFC_utils.ERROR_STR\n{traceback.format_exc()}"
    raise error(err_str)

try: from extras.AFC_respond import AFCprompt
except:
    err_str = ERROR_STR.format(import_lib="AFC_respond", trace=traceback.format_exc())
    raise error(err_str)

# Label, gcode command and style
PromptButton = Tuple[str, str, str]

PICKUP = "pickup"
DROPOFF = "dropoff"

SAVE_ALL = "all"
SAVE_TOOL = "tool"
SAVE_NONE = "none"

STEP_SIZES = (0.1, 0.5, 1.0, 5.0, 25.0)  # mm
DEFAULT_STEP = 1.0  # mm
MAX_JOG = 50.0  # mm
JOG_SPEED = 10.0  # mm/s
SLOW_FACTOR = 0.5
APPROACH_LIFT = 1.0  # mm
POSITION_TOLERANCE = 0.001  # mm

# Dock position of a tool in X, Y and Z order
PARK_PARAMS = ("params_park_x", "params_park_y", "params_park_z")
# Params the built-in dock moves need besides the path itself
REQUIRED_PARAMS = PARK_PARAMS + ("params_safe_y", "params_fast_speed", "params_path_speed")


def _same_position(first: List[float], second: List[float]) -> bool:
    """
    Compares two positions within `POSITION_TOLERANCE`.

    :param first: X, Y and Z position
    :param second: X, Y and Z position
    :return bool: True if every axis matches
    """
    return all(abs(a - b) <= POSITION_TOLERANCE for a, b in zip(first, second))


def _on_line(start: List[float], end: List[float], position: List[float]) -> bool:
    """
    Checks that a position is on the straight line through two others. Going past an end along
    the line still counts as on it.

    :param start: X, Y and Z position the line starts at
    :param end: X, Y and Z position the line goes to, the line is a point if it equals `start`
    :param position: X, Y and Z position to check
    :return bool: True if the position is on the line
    """
    if _same_position(start, end):
        return _same_position(start, position)
    line = [b - a for a, b in zip(start, end)]
    offset = [b - a for a, b in zip(start, position)]
    along = sum(a * b for a, b in zip(line, offset)) / sum(a * a for a in line)
    return _same_position(offset, [along * a for a in line])


def _capitalize(name: str) -> str:
    """
    Makes the first letter upper case and keeps the rest, unlike `str.capitalize`.

    :param name: Name that starts a title or message
    :return str: Capitalized name
    """
    return name[:1].upper() + name[1:]


def _tidy(value: float) -> float:
    """
    Rounds a coordinate for the config, whole numbers are returned as int.

    :param value: Coordinate in mm
    :return float: Rounded coordinate
    """
    rounded = round(value, 3)
    return int(rounded) if rounded == int(rounded) else rounded


class AFCDockPathSession:
    """
    State of one running calibration.
    """
    def __init__(self, tool: AFCExtruder, kind: str, start: List[float]) -> None:
        """
        Starts without points, with the toolhead in front of the dock.

        :param tool: Tool whose dock is used
        :param kind: `PICKUP` or `DROPOFF`
        :param start: Toolhead X, Y and Z in front of the dock
        """
        self.tool = tool
        self.kind = kind
        self.step = DEFAULT_STEP
        # What the detection pin saw when the dialog was last shown
        self.tool_seen = False
        # Every position the toolhead was jogged to, so a jog can be undone the way it came
        self.trail: List[List[float]] = [start]
        self.points: List[Dict[str, float]] = []
        # Index in `trail` of every recorded point
        self.marks: List[int] = []

    @property
    def option(self) -> str:
        """
        Config option this calibration sets.

        :return str: Option name
        """
        return f"params_{self.kind}_path"

    @property
    def expected_tool(self) -> Optional[AFCExtruder]:
        """
        Tool that is mounted once the path is done.

        :return Optional[AFCExtruder]: The tool after a pickup, None after a dropoff
        """
        return self.tool if self.kind == PICKUP else None

    @property
    def at_recorded_point(self) -> bool:
        """
        Checks if the toolhead has not been jogged since the last recorded point.

        :return bool: True if the current position is the last recorded point
        """
        return (bool(self.marks)
                and self.marks[-1] == len(self.trail) - 1)

    def from_park(self, position: List[float]) -> Dict[str, float]:
        """
        Converts a toolhead position to a path point.

        :param position: X, Y and Z position
        :return Dict[str, float]: Position relative to the park position of the tool
        """
        return {axis: _tidy(position[i] - float(self.tool.params[f"params_park_{axis}"]))
                for i, axis in enumerate("xyz")}

    def path(self) -> List[Dict[str, float]]:
        """
        Recorded points as they are written to the config. `x` is left out when the path never
        leaves the park X.

        :return List[Dict[str, float]]: Points of the path
        """
        if any(point["x"] for point in self.points):
            return [dict(point) for point in self.points]
        return [{key: value for key, value in point.items() if key != "x"}
                for point in self.points]

    def replay_warning(self) -> Optional[str]:
        """
        Checks if a tool change reaches the current position along another line than it was
        jogged. The first point is approached along Y, later points in a straight line. Not
        checked for the first point of a `backend: native` unit, whose dock is not shared and does
        not need a straight Y approach.

        :return Optional[str]: Warning for the user, None if the lines match
        """
        target = self.trail[-1]
        if not self.marks:
            if self.tool.tc_unit_obj.backend_name == "native":
                return None
            start_y = self.trail[0][1]
            # A jog along Y has to start and end at the X and Z of the point
            for (x, y, z), (_, next_y, _) in zip(self.trail, self.trail[1:]):
                if (max(abs(y - start_y), abs(next_y - start_y)) > POSITION_TOLERANCE
                    and not _same_position([x, z], [target[0], target[2]])):
                    return ("X or Z was jogged with or after Y. A tool change goes to the X and Z "
                            "of the first point in front of the dock and then moves in along Y.")
            return None
        jogs = self.trail[self.marks[-1]:]
        if all(_on_line(jogs[0], target, position) for position in jogs):
            return None
        return ("The jogs since the last point were not in one straight line. A tool change moves "
                "straight to this point, record a point at every corner to avoid that.")


class AFCDockCalibration:
    """
    Base of the dock calibrations, moves the toolhead and builds the jog buttons.
    """
    def __init__(self, unit: AfcToolchanger) -> None:
        """
        :param unit: Toolchanger unit whose tools are calibrated
        """
        self.unit = unit
        self.afc = unit.afc
        self.logger = unit.logger

    def _position(self) -> List[float]:
        """
        Toolhead position in the coordinates dock gcode moves in, without tool offsets.

        :return List[float]: X, Y and Z position
        """
        return list(self.unit.transform.next_transform.get_position()[:3])

    def _format_position(self, position: List[float]) -> str:
        """
        Formats an X, Y and Z position rounded to 3 decimals.

        :param position: X, Y and Z position
        :return str: Formatted position
        """
        x, y, z = (round(value, 3) for value in position)
        return f"X: {x} Y: {y} Z: {z}"

    def _position_text(self) -> str:
        """
        Current position, rounded to 3 decimals.

        :return str: X, Y and Z position
        """
        return self._format_position(self._position())

    def _dock_position(self, tool: AFCExtruder) -> List[float]:
        """
        Dock position of a tool.

        :param tool: Tool to read the dock position of
        :return List[float]: X, Y and Z position
        """
        return [float(tool.params[option]) for option in PARK_PARAMS]

    def _move(self, target: List[float], speed: float) -> None:
        """
        Moves in the coordinates dock gcode moves in and waits for the move to finish.

        :param target: X, Y and Z position
        :param speed: Speed in mm/s
        """
        transform = self.unit.transform.next_transform
        position = list(transform.get_position())
        position[:3] = target
        transform.move(position, speed)
        self.unit.gcode_move.reset_last_position()
        self.afc.toolhead.wait_moves()

    def _has_dock_position(self, tool: AFCExtruder) -> bool:
        """
        Checks that the dock position of a tool is set for every axis.

        :param tool: Tool to check
        :return bool: True if no axis is missing
        """
        return all(tool.params.get(option) is not None for option in PARK_PARAMS)

    def _find_unit_tool(self, tool_key: str, gcmd: GCodeCommand) -> AFCExtruder:
        """
        Looks up a tool of this unit, raises when there is none with that name.

        :param tool_key: Extruder name of the tool
        :param gcmd: command the error is raised through
        :return AFCExtruder: The tool
        """
        tool = self.unit._find_tool(tool_key)
        if (tool is None
            or tool.tc_unit_obj is not self.unit):
            error_str = f"Key:{tool_key} invalid for EXTRUDER"
            raise gcmd.error(error_str)
        return tool

    def _cross_buttons(self, command: str, step: float,
                       center: PromptButton) -> List[List[PromptButton]]:
        """
        Buttons to set the step and to jog, in the shape of a cross with Y+ at the top.

        :param command: Jog command that takes `STEP`, `X`, `Y` and `Z`
        :param step: Distance a jog moves in mm
        :param center: Button in the middle of the cross
        :return List[List[PromptButton]]: Rows of buttons
        """
        steps = [(f"{size:g}", f"{command} STEP={size:g}",
                  "primary" if size == step else "secondary") for size in STEP_SIZES]
        return [steps,
                [("Y+", f"{command} Y={step:g}", "info")],
                [("X-", f"{command} X=-{step:g}", "info"), center,
                 ("X+", f"{command} X={step:g}", "info")],
                [("Y-", f"{command} Y=-{step:g}", "info")],
                [("Z+", f"{command} Z={step:g}", "info"),
                 ("Z-", f"{command} Z=-{step:g}", "info")]]


class AFCDockPathCalibration(AFCDockCalibration):
    """
    Gcode commands and dialog that record a pickup or dropoff path of a toolchanger unit.
    """
    def __init__(self, unit: AfcToolchanger) -> None:
        """
        Registers the commands, no calibration is running yet.

        :param unit: Toolchanger unit whose tools are calibrated
        """
        super().__init__(unit)
        self.session: Optional[AFCDockPathSession] = None

        register = unit.functions.register_commands
        # False keeps the commands from adding macro buttons to the web gui
        register(False, "AFC_CALIBRATE_DOCK_PATH", self.cmd_AFC_CALIBRATE_DOCK_PATH,
                 self.cmd_AFC_CALIBRATE_DOCK_PATH_help)
        register(False, "AFC_DOCK_PATH_JOG", self.cmd_AFC_DOCK_PATH_JOG,
                 self.cmd_AFC_DOCK_PATH_JOG_help)
        register(False, "AFC_DOCK_PATH_BACK", self.cmd_AFC_DOCK_PATH_BACK,
                 self.cmd_AFC_DOCK_PATH_BACK_help)
        register(False, "AFC_DOCK_PATH_RECORD", self.cmd_AFC_DOCK_PATH_RECORD,
                 self.cmd_AFC_DOCK_PATH_RECORD_help)
        register(False, "AFC_DOCK_PATH_REMOVE", self.cmd_AFC_DOCK_PATH_REMOVE,
                 self.cmd_AFC_DOCK_PATH_REMOVE_help)
        register(False, "AFC_DOCK_PATH_APPLY", self.cmd_AFC_DOCK_PATH_APPLY,
                 self.cmd_AFC_DOCK_PATH_APPLY_help)
        register(False, "AFC_DOCK_PATH_CANCEL", self.cmd_AFC_DOCK_PATH_CANCEL,
                 self.cmd_AFC_DOCK_PATH_CANCEL_help)

    def _is_at(self, position: List[float]) -> bool:
        """
        Checks that the toolhead is homed and at a position.

        :param position: X, Y and Z position
        :return bool: True if the toolhead is there
        """
        return (self.unit.function.is_homed(for_move=True)
                and _same_position(self._position(), position))

    def _require_session(self, gcmd: GCodeCommand) -> AFCDockPathSession:
        """
        Running calibration, raises when there is none.

        :param gcmd: command the error is raised through
        :return AFCDockPathSession: The running calibration
        """
        if self.session is None:
            error_str = ("No dock path calibration is running, start one with "
                         "AFC_CALIBRATE_DOCK_PATH")
            raise gcmd.error(error_str)
        return self.session

    def _require_no_print(self, gcmd: GCodeCommand) -> None:
        """
        Raises when a print was started since the calibration began, it now moves the toolhead.

        :param gcmd: command the error is raised through
        """
        if self.unit.function.in_print():
            error_str = ("A print was started during the dock path calibration. Run "
                         "AFC_DOCK_PATH_CANCEL, or apply the recorded points after the print.")
            raise gcmd.error(error_str)

    def _require_position(self, gcmd: GCodeCommand) -> AFCDockPathSession:
        """
        Running calibration, raises during a print or when the toolhead was homed or moved by
        something else. Jogging from an unknown place could run the toolhead into the dock.

        :param gcmd: command the error is raised through
        :return AFCDockPathSession: The running calibration
        """
        session = self._require_session(gcmd)
        self._require_no_print(gcmd)
        if not self._is_at(session.trail[-1]):
            error_str = ("The toolhead was moved or lost its position during the dock path "
                         "calibration. Apply the recorded points or run AFC_DOCK_PATH_CANCEL.")
            raise gcmd.error(error_str)
        return session

    def _check_tool(self, tool: AFCExtruder, kind: str, gcmd: GCodeCommand) -> None:
        """
        Raises when the path of a tool can't be calibrated right now.

        :param tool: Tool to calibrate
        :param kind: `PICKUP` or `DROPOFF`
        :param gcmd: command the error is raised through
        """
        unit = self.unit
        error_str = None
        missing = [option for option in REQUIRED_PARAMS if tool.params.get(option) is None]
        if unit.function.in_print():
            error_str = "Can't calibrate a dock path during a print"
        elif unit.swapping:
            error_str = "Can't calibrate a dock path during a tool change"
        elif not unit.function.is_homed(for_move=True):
            error_str = "Home the printer before calibrating a dock path"
        elif not tool.uses_native_swap():
            error_str = f"{tool.name} uses custom_tool_swap, it has no dock path"
        elif missing:
            error_str = f"Set {', '.join(missing)} for {tool.name} before calibrating its path"
            if any(option in PARK_PARAMS for option in missing):
                error_str += ". AFC_CALIBRATE_DOCK finds the dock position"
        # Reads the position, which fails unless AFC changes a tool of the unit itself
        elif (occupied := self._occupied_dock()) is not None:
            error_str = (f"The toolhead is still in the dock of {occupied.name}. Jog it clear "
                         "before calibrating a path, which starts with a move to params_safe_y")
        elif f"params_{kind}_path" not in tool.gcode_text[f"{kind}_gcode"]:
            error_str = (f"The {kind}_gcode of {tool.name} does not use params_{kind}_path, a "
                         "recorded path would do nothing")
        elif (kind == DROPOFF
              and unit.active_tool is not tool):
            error_str = (f"{tool.name} is not mounted. Mount it and run AFC_SET_ACTIVE_TOOL "
                         f"EXTRUDER={tool.th_extruder_name} before calibrating its dropoff")
        elif (kind == PICKUP
              and (unit.active_tool is not None
                   or (unit.has_detection
                       and self._tool_seen()))):
            error_str = "A tool is mounted. Dock it before calibrating a pickup"
        if error_str is not None:
            raise gcmd.error(error_str)

    def _occupied_dock(self) -> Optional[AFCExtruder]:
        """
        Finds the tool whose saved dock position the toolhead is at. Leaving from there needs
        the moves of the dock, a straight move out could damage it.

        :return Optional[AFCExtruder]: Tool of that dock, None if the toolhead is at no dock
        """
        position = self._position()
        for tool in self.unit._unit_tools():
            if (self._has_dock_position(tool)
                and _same_position(position, [float(tool.params[option])
                                              for option in PARK_PARAMS])):
                return tool
        return None

    def _tool_seen(self) -> bool:
        """
        Checks if a detection pin sees any tool of the unit on the toolhead.

        :return bool: True if a tool is seen
        """
        return any(self.unit._sees_tool(tool) for tool in self.unit._unit_tools())

    def _approach(self, tool: AFCExtruder, kind: str) -> List[float]:
        """
        Moves in front of the dock in the axis order of a tool change, and stops at
        `params_safe_y`. Z is the height of the first point when a path is already set.

        :param tool: Tool whose dock to approach
        :param kind: `PICKUP` or `DROPOFF`
        :return List[float]: X, Y and Z position in front of the dock
        """
        params = tool.params
        path = params.get(f"params_{kind}_path")
        first_z = float(path[0].get("z", 0)) if path else 0.0
        speed = float(params["params_path_speed"]) / 60.0
        max_z = self.afc.toolhead.get_status(self.unit.reactor.monotonic())["axis_maximum"][2]

        position = self._position()
        position[2] = max(position[2], min(position[2] + APPROACH_LIFT, max_z))
        self._move(position, speed)
        for axis, value in ((1, float(params["params_safe_y"])),
                            (0, float(params["params_park_x"])),
                            (2, float(params["params_park_z"]) + first_z)):
            position[axis] = value
            self._move(position, speed)
        return position

    def _sync_active_tool(self, mounted: Optional[AFCExtruder], gcmd: AFCGcmd) -> None:
        """
        Makes the tool left on the toolhead by the calibration the active one.

        :param mounted: Tool now mounted, None if it is docked
        :param gcmd: command context the extruder is activated through
        """
        if self.unit.active_tool is not mounted:
            self.unit._adopt_tool(mounted)
        self.unit._activate_mounted_tool(mounted, gcmd)
        self.afc.save_vars()

    def _show_selection(self, gcmd: GCodeCommand) -> None:
        """
        Shows a dialog to pick the tool and path to calibrate.

        :param gcmd: command context of the dialog
        """
        groups: List[List[PromptButton]] = []
        for tool in sorted(self.unit._unit_tools(), key=lambda tool: tool.tool_number):
            command = f"AFC_CALIBRATE_DOCK_PATH EXTRUDER={tool.th_extruder_name} PATH="
            groups.append([(f"{tool.name} dropoff", f"{command}{DROPOFF}", "primary"),
                           (f"{tool.name} pickup", f"{command}{PICKUP}", "secondary")])
        text = ("Pick a path to calibrate. The toolhead moves in front of the dock right away.\n"
                "It starts from params_safe_y, lined up with the park X of the tool. Z is the "
                "park Z, or the height of the first point if the path is already set.\n"
                "A dropoff needs the tool mounted, a pickup needs an empty toolhead.")
        AFCprompt(gcmd, self.logger).create_custom_p("AFC dock path calibration", text, None,
                                                     True, groups,
                                                     [("Back", "AFC_CALIBRATION", "info")])

    def note_detect_change(self) -> None:
        """
        Shows the dialog of a running calibration again when a detection pin now sees something
        else than the dialog says.
        """
        if (self.session is not None
            and self._tool_seen() != self.session.tool_seen):
            self._show_session(self.session)

    def _log_position(self, session: AFCDockPathSession) -> None:
        """
        Logs the position after a jog. Showing it in the dialog would make the dialog flicker,
        since a dialog can only be replaced as a whole.

        :param session: Running calibration
        """
        self.logger.info(f"{_capitalize(session.tool.name)} {session.kind} path position: "
                         f"{self._position_text()}")

    def _show_session(self, session: AFCDockPathSession, notice: Optional[str] = None) -> None:
        """
        Shows the dialog to jog, record points and finish the running calibration.

        :param session: Running calibration
        :param notice: Extra line at the top of the dialog
        """
        session.tool_seen = self._tool_seen()
        lines = [f"WARNING: {notice}"] if notice else []
        lines.extend(self._session_text(session))
        groups = self._jog_buttons(session)
        if session.points:
            groups.append(self._save_buttons(session))
        title = f"{_capitalize(session.tool.name)} {session.kind} path"
        AFCprompt(None, self.logger).create_custom_p(title, "\n".join(lines), None, False,
                                                     groups, self._finish_buttons(session))

    def _session_text(self, session: AFCDockPathSession) -> List[str]:
        """
        Text of the dialog: jog step, detection pin, position, what the record buttons do and the
        points.

        :param session: Running calibration
        :return List[str]: Lines of text
        """
        lines = [f"Jog step: {session.step:g} mm"]
        if self.unit.has_detection:
            state = "a tool" if session.tool_seen else "no tool"
            lines.append(f"Detection pin sees {state}")
        lines.append(f"Position: {self._position_text()}. Refresh to see new position")
        dock = self._dock_position(session.tool)
        delta = [current - target for current, target in zip(self._position(), dock)]
        lines.append(f"Dock position: {self._format_position(dock)}")
        lines.append(f"Delta from dock: {self._format_position(delta)}")
        if not session.points:
            lines.append("Line up with the dock in X and Z first. Then jog Y to where the head "
                         "enters the dock and record the first point. Tool changes move to it "
                         "at params_fast_speed.")
        else:
            lines.append(f"Record slow: tool changes move to this point at {SLOW_FACTOR:g} times "
                         "params_path_speed. Use it where the tool latches or releases.")
        if self.unit.has_detection:
            expected = "mounted" if session.kind == PICKUP else "released"
            lines.append("Record + verify: tool changes check here that the tool is "
                         f"{expected}, and stop with an error if it is not.")
        lines.extend(f"{number}: {point}" for number, point in enumerate(session.path(), 1))
        return lines

    def _jog_buttons(self, session: AFCDockPathSession) -> List[List[PromptButton]]:
        """
        Buttons to set the step, jog, and record or undo points. The ones that check the
        detection pin are left out without one. The slow ones are left out for the first point,
        which a tool change reaches at `params_fast_speed`.

        :param session: Running calibration
        :return List[List[PromptButton]]: Rows of buttons
        """
        record = "AFC_DOCK_PATH_RECORD"
        groups = self._cross_buttons("AFC_DOCK_PATH_JOG", session.step,
                                     ("Undo jog", "AFC_DOCK_PATH_BACK", "warning"))
        plain = [("Record", record, "primary")]
        verified = [("Record + verify", f"{record} VERIFY=1", "primary")]
        if session.points:
            slow = f"{record} F={SLOW_FACTOR}"
            plain.append(("Record slow", slow, "primary"))
            verified.append(("Record slow + verify", f"{slow} VERIFY=1", "primary"))
        groups.append(plain)
        if self.unit.has_detection:
            groups.append(verified)
        groups.append([("Refresh", "AFC_DOCK_PATH_JOG", "info"),
                       ("Remove last point", "AFC_DOCK_PATH_REMOVE", "warning")])
        return groups

    def _save_buttons(self, session: AFCDockPathSession) -> List[PromptButton]:
        """
        Buttons to save the recorded path. They are too wide for the footer, which does not wrap.

        :param session: Running calibration
        :return List[PromptButton]: Row of buttons
        """
        row = []
        if session.option not in session.tool.own_params:
            row.append(("Save for all tools", f"AFC_DOCK_PATH_APPLY SAVE={SAVE_ALL}", "primary"))
        row.append((f"Save for {session.tool.name}", f"AFC_DOCK_PATH_APPLY SAVE={SAVE_TOOL}",
                    "primary"))
        return row

    def _finish_buttons(self, session: AFCDockPathSession) -> List[PromptButton]:
        """
        Buttons to try or cancel the calibration. Only `Cancel` is there without points.

        :param session: Running calibration
        :return List[PromptButton]: Footer buttons
        """
        footer = []
        if session.points:
            footer.append(("Try unsaved", f"AFC_DOCK_PATH_APPLY SAVE={SAVE_NONE}", "secondary"))
        footer.append(("Cancel", "AFC_DOCK_PATH_CANCEL", "error"))
        return footer

    cmd_AFC_CALIBRATE_DOCK_PATH_help = "Record the pickup or dropoff path of a tool by jogging"
    def cmd_AFC_CALIBRATE_DOCK_PATH(self, gcmd: GCodeCommand) -> None:
        """
        Moves in front of the dock of a tool and opens a dialog to jog through the dock and
        record `params_pickup_path` or `params_dropoff_path`. Without `EXTRUDER` or `PATH` a
        dialog asks for them. While a calibration is running its dialog is shown again. The
        printer must be homed and the park position, safe Y and speeds of the tool set.

        `EXTRUDER` - extruder of the tool to calibrate

        `PATH` - `pickup` or `dropoff`

        Usage
        -------
        `AFC_CALIBRATE_DOCK_PATH EXTRUDER=<extruder_name> PATH=<pickup or dropoff>`

        Example
        -------
        ```
        AFC_CALIBRATE_DOCK_PATH EXTRUDER=extruder1 PATH=dropoff
        ```
        """
        if self.session is not None:
            self._show_session(self.session)
            return
        tool_key = gcmd.get("EXTRUDER", "")
        kind = gcmd.get("PATH", "").lower()
        if (not tool_key
            or not kind):
            self._show_selection(gcmd)
            return
        if kind not in (PICKUP, DROPOFF):
            error_str = f"PATH must be {PICKUP} or {DROPOFF}, not '{kind}'"
            raise gcmd.error(error_str)
        tool = self._find_unit_tool(tool_key, gcmd)
        self._check_tool(tool, kind, gcmd)

        session = AFCDockPathSession(tool, kind, self._approach(tool, kind))
        self.session = session
        self.logger.info(f"{_capitalize(tool.name)} {kind} path calibration started, current path: "
                         f"{tool.params.get(session.option)}")
        self._show_session(session)

    cmd_AFC_DOCK_PATH_JOG_help = "Jog the toolhead during a dock path calibration"
    def cmd_AFC_DOCK_PATH_JOG(self, gcmd: GCodeCommand) -> None:
        """
        Moves the toolhead by a distance during a dock path calibration. One command is one
        straight move and can move at most 50 mm per axis. The new position is logged. Without a
        distance the dialog is shown again with the current position.

        `X`, `Y`, `Z` - distance to move in mm

        `STEP` - distance the jog buttons of the dialog move

        Usage
        -------
        `AFC_DOCK_PATH_JOG X=<mm> Y=<mm> Z=<mm> STEP=<mm>`

        Example
        -------
        ```
        AFC_DOCK_PATH_JOG Z=-0.5
        ```
        """
        session = self._require_position(gcmd)
        step = gcmd.get_float("STEP", session.step, above=0.0, maxval=MAX_JOG)
        jog = [gcmd.get_float(axis, 0.0, minval=-MAX_JOG, maxval=MAX_JOG) for axis in "XYZ"]
        if any(jog):
            target = [start + dist for start, dist in zip(session.trail[-1], jog)]
            self._move(target, JOG_SPEED)
            session.trail.append(target)
            self._log_position(session)
            if step == session.step:
                return
        session.step = step
        self._show_session(session)

    cmd_AFC_DOCK_PATH_BACK_help = "Undo the last jog of a dock path calibration"
    def cmd_AFC_DOCK_PATH_BACK(self, gcmd: GCodeCommand) -> None:
        """
        Moves back to where the toolhead was before the last jog. Repeat it to leave the dock
        the way the toolhead came in. It stops at a recorded point until that is removed.

        Usage
        -------
        `AFC_DOCK_PATH_BACK`

        Example
        -------
        ```
        AFC_DOCK_PATH_BACK
        ```
        """
        session = self._require_position(gcmd)
        if len(session.trail) == 1:
            error_str = "There is no jog to undo"
            raise gcmd.error(error_str)
        if session.at_recorded_point:
            error_str = "The toolhead is at a recorded point, remove the point to go back further"
            raise gcmd.error(error_str)
        self._move(session.trail[-2], JOG_SPEED)
        session.trail.pop()
        self._log_position(session)

    cmd_AFC_DOCK_PATH_RECORD_help = "Record the toolhead position as a point of the dock path"
    def cmd_AFC_DOCK_PATH_RECORD(self, gcmd: GCodeCommand) -> None:
        """
        Adds the current position to the path. A warning is shown when a tool change would reach
        the point along another line than it was jogged.

        `F` - factor of `params_path_speed` for the move to this point, defaults to 1. The first
        point is reached at `params_fast_speed` whatever the factor is.

        `VERIFY` - 1 to check the detection pin at this point. The pin must already read as
        expected, a tool mounted for a pickup and none for a dropoff.

        Usage
        -------
        `AFC_DOCK_PATH_RECORD F=<factor> VERIFY=<1 or 0>`

        Example
        -------
        ```
        AFC_DOCK_PATH_RECORD F=0.5 VERIFY=1
        ```
        """
        session = self._require_position(gcmd)
        factor = gcmd.get_float("F", 1.0, above=0.0)
        verify = bool(gcmd.get_int("VERIFY", 0))
        if session.at_recorded_point:
            error_str = "This position is already recorded, jog to the next point first"
            raise gcmd.error(error_str)
        if (verify
            and self.unit.has_detection):
            self.unit._verify_detected(session.expected_tool)

        point = session.from_park(session.trail[-1])
        if factor != 1.0:
            point["f"] = factor
        if verify:
            point["verify"] = 1
        warning = session.replay_warning()
        session.points.append(point)
        session.marks.append(len(session.trail) - 1)
        self.logger.info(f"{_capitalize(session.tool.name)} {session.kind} path point "
                         f"{len(session.points)}: {point}")
        if warning is not None:
            self.logger.warning(warning)
        self._show_session(session, warning)

    cmd_AFC_DOCK_PATH_REMOVE_help = "Remove the last recorded point of the dock path"
    def cmd_AFC_DOCK_PATH_REMOVE(self, gcmd: GCodeCommand) -> None:
        """
        Removes the last recorded point without moving.

        Usage
        -------
        `AFC_DOCK_PATH_REMOVE`

        Example
        -------
        ```
        AFC_DOCK_PATH_REMOVE
        ```
        """
        session = self._require_session(gcmd)
        if not session.points:
            error_str = "There is no recorded point to remove"
            raise gcmd.error(error_str)
        session.points.pop()
        session.marks.pop()
        self._show_session(session)

    cmd_AFC_DOCK_PATH_APPLY_help = "Finish a dock path calibration and use the recorded path"
    def cmd_AFC_DOCK_PATH_APPLY(self, gcmd: GCodeCommand) -> None:
        """
        Uses the recorded path right away and ends the calibration. The detection pin must see a
        tool after a pickup and none after a dropoff. From the last point the toolhead moves out
        to `params_safe_y`, as a tool change does. Jogs after the last point have to be recorded
        or undone first.

        `SAVE` - `all` writes the path to the toolchanger unit for every tool, `tool` writes it to
        the calibrated tool only, `none` uses it for the calibrated tool until the next restart.
        Defaults to `none`.

        Usage
        -------
        `AFC_DOCK_PATH_APPLY SAVE=<all, tool or none>`

        Example
        -------
        ```
        AFC_DOCK_PATH_APPLY SAVE=all
        ```
        """
        session = self._require_session(gcmd)
        self._require_no_print(gcmd)
        tool = session.tool
        option = session.option
        save = gcmd.get("SAVE", SAVE_NONE).lower()
        if save not in (SAVE_ALL, SAVE_TOOL, SAVE_NONE):
            error_str = f"SAVE must be {SAVE_ALL}, {SAVE_TOOL} or {SAVE_NONE}, not '{save}'"
            raise gcmd.error(error_str)
        if not session.points:
            error_str = "Record at least one point before applying the path"
            raise gcmd.error(error_str)
        if (save == SAVE_ALL
            and option in tool.own_params):
            error_str = f"{tool.name} has its own {option}, use SAVE={SAVE_TOOL}"
            raise gcmd.error(error_str)
        # A toolhead that lost its position can't be jogged back, so the points can still be used
        if (not session.at_recorded_point
            and self._is_at(session.trail[-1])):
            error_str = ("The toolhead was jogged since the last recorded point. Record this "
                         "position or undo the jogs before applying the path.")
            raise gcmd.error(error_str)
        if self.unit.has_detection:
            self.unit._verify_detected(session.expected_tool)

        self._store_path(session, save)
        self.session = None
        AFCprompt(gcmd, self.logger).p_end()
        self._sync_active_tool(session.expected_tool, gcmd)
        self._leave_dock(session)

    def _store_path(self, session: AFCDockPathSession, save: str) -> None:
        """
        Sets the recorded path on the tools it is for and writes it to the config.

        :param session: Calibration whose path to use
        :param save: `SAVE_ALL`, `SAVE_TOOL` or `SAVE_NONE`
        """
        tool = session.tool
        option = session.option
        path = session.path()
        message = f"{tool.name} {option}: New: {path} Old: {tool.params.get(option)}"
        tools = [tool]
        section = tool.fullname
        if save == SAVE_ALL:
            section = " ".join(self.unit.full_name)
            tools = [other for other in self.unit._unit_tools()
                     if option not in other.own_params]
        for other in tools:
            other.params[option] = path
        if save == SAVE_NONE:
            self.logger.info(f"{message} (not saved)")
            return
        self.afc.function.ConfigRewrite(section, option, str(path), message)
        if save == SAVE_TOOL:
            tool.own_params.add(option)

    def _leave_dock(self, session: AFCDockPathSession) -> None:
        """
        Moves from the last recorded point to `params_safe_y`. Stays put with a warning when the
        toolhead is anywhere else, since the way out is unknown there.

        :param session: Calibration that ended
        """
        if not self._is_at(session.trail[session.marks[-1]]):
            self.logger.warning("The toolhead is not at the last recorded point and was left "
                                "where it is. Moves after that point are not part of the path.")
            return
        params = session.tool.params
        position = self._position()
        position[1] = float(params["params_safe_y"])
        self._move(position, float(params["params_path_speed"]) / 60.0)

    cmd_AFC_DOCK_PATH_CANCEL_help = "Stop a dock path calibration without using its points"
    def cmd_AFC_DOCK_PATH_CANCEL(self, gcmd: GCodeCommand) -> None:
        """
        Ends the calibration and drops the recorded points. The toolhead does not move, undo the
        jogs first to leave the dock.

        Usage
        -------
        `AFC_DOCK_PATH_CANCEL`

        Example
        -------
        ```
        AFC_DOCK_PATH_CANCEL
        ```
        """
        session = self._require_session(gcmd)
        self.session = None
        AFCprompt(gcmd, self.logger).p_end()
        message = (f"{_capitalize(session.tool.name)} {session.kind} path calibration cancelled, "
                   "the toolhead was left where it is")
        if self.unit.has_detection:
            mounted = self.unit.detected_tool
            # The pin of an ATC can see a tool without knowing which one
            if (mounted is None
                and self.unit._sees_tool(session.tool)):
                mounted = session.tool
            self._sync_active_tool(mounted, gcmd)
        else:
            message += ". Run AFC_SET_ACTIVE_TOOL if the mounted tool changed"
        self.logger.info(message)
