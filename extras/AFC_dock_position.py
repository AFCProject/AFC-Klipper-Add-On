# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.

# Interactive calibration of `params_park_x`, `params_park_y` and `params_park_z` of a unit that
# changes tools itself. The user jogs a mounted tool into its dock from a dialog and saves the
# position. The pickup and dropoff paths are relative to it.

from __future__ import annotations

import traceback
from configparser import Error as error
from typing import TYPE_CHECKING, List, Optional

if TYPE_CHECKING:
    from gcode import GCodeCommand
    from extras.AFC_Toolchanger import AfcToolchanger
    from extras.AFC_extruder import AFCExtruder

try: from extras.AFC_utils import ERROR_STR
except:
    err_str = f"Error when trying to import AFC_utils.ERROR_STR\n{traceback.format_exc()}"
    raise error(err_str)

try: from extras.AFC_dock_path import (DEFAULT_STEP, JOG_SPEED, MAX_JOG, PARK_PARAMS,
                                       AFCDockCalibration)
except:
    err_str = ERROR_STR.format(import_lib="AFC_dock_path", trace=traceback.format_exc())
    raise error(err_str)

try: from extras.AFC_respond import AFCprompt
except:
    err_str = ERROR_STR.format(import_lib="AFC_respond", trace=traceback.format_exc())
    raise error(err_str)


class AFCDockPositionCalibration(AFCDockCalibration):
    """
    Gcode command and dialog that find the dock position of the tools of a toolchanger unit.
    """
    def __init__(self, unit: AfcToolchanger) -> None:
        """
        Registers the command.

        :param unit: Toolchanger unit whose tools are calibrated
        """
        super().__init__(unit)
        self.step = DEFAULT_STEP
        # False keeps the command from adding a macro button to the web gui
        unit.functions.register_commands(False, "AFC_CALIBRATE_DOCK", self.cmd_AFC_CALIBRATE_DOCK,
                                         self.cmd_AFC_CALIBRATE_DOCK_help)

    def _check_ready(self, gcmd: GCodeCommand) -> None:
        """
        Raises when no dock position can be calibrated right now.

        :param gcmd: command the error is raised through
        """
        if self.unit.function.in_print():
            error_str = "Can't calibrate the dock positions during a print"
            raise gcmd.error(error_str)
        # A jog would move the toolhead away from the position the path calibration tracks
        if self.unit.dock_path.session is not None:
            error_str = ("Finish the dock path calibration or run AFC_DOCK_PATH_CANCEL before "
                         "calibrating a dock position")
            raise gcmd.error(error_str)

    def _get_tool(self, tool_key: str, gcmd: GCodeCommand) -> AFCExtruder:
        """
        Looks up a tool, raises when its dock position can't be calibrated.

        :param tool_key: Extruder name of the tool
        :param gcmd: command the error is raised through
        :return AFCExtruder: The tool
        """
        tool = self._find_unit_tool(tool_key, gcmd)
        if not tool.uses_native_swap():
            error_str = f"{tool.name} uses custom_tool_swap, it has no dock position to calibrate"
            raise gcmd.error(error_str)
        if not self.unit.function.is_homed(for_move=True):
            error_str = "Home the printer before calibrating a dock position"
            raise gcmd.error(error_str)
        return tool

    def _position_text(self) -> str:
        """
        Current position, rounded like it is saved.

        :return str: X, Y and Z position
        """
        x, y, z = (round(value, 3) for value in self._position())
        return f"X: {x} Y: {y} Z: {z}"

    def _save_position(self, tool: AFCExtruder) -> None:
        """
        Makes the current position the dock position of a tool, for the next tool change and in
        the config file.

        :param tool: Tool that is seated in its dock
        """
        for option, position in zip(PARK_PARAMS, self._position()):
            value = round(position, 3)
            change_msg = f"\n {tool.name} {option}: New: {value} Old: {tool.params.get(option)}"
            tool.params[option] = value
            self.afc.function.ConfigRewrite(tool.fullname, option, value, change_msg,
                                            uncomment=True)

    def _saved_text(self, tool: AFCExtruder) -> str:
        """
        Saved dock position of a tool, with `not set` for a missing value.

        :param tool: Tool to read the position of
        :return str: X, Y and Z position
        """
        return " ".join(f"{axis}: {tool.params.get(option, 'not set')}"
                        for axis, option in zip("XYZ", PARK_PARAMS))

    def _report(self, tools: List[AFCExtruder]) -> str:
        """
        Lists the dock position of every tool.

        :param tools: Tools to list
        :return str: One line per tool below a title line
        """
        return "\n".join([f"{self.unit.name} dock positions:",
                          *(f"{tool.name} {self._saved_text(tool)}" for tool in tools)])

    def _show_selection(self, tools: List[AFCExtruder], gcmd: GCodeCommand) -> None:
        """
        Shows the dock positions with a button for each tool that can be calibrated.

        :param tools: Tools to list
        :param gcmd: command context of the dialog
        """
        text = (f"{self._report(tools)}\nMount a tool on the carriage by hand and select it "
                "to calibrate its dock.")
        buttons = [(tool.name, f"AFC_CALIBRATE_DOCK EXTRUDER={tool.th_extruder_name}", "primary")
                   for tool in tools if tool.uses_native_swap()]
        AFCprompt(gcmd, self.logger).create_custom_p("Dock position calibration", text, buttons,
                                                     True, None,
                                                     [("Back", "AFC_CALIBRATION", "info")])

    def _show_jog(self, tool: AFCExtruder, gcmd: GCodeCommand,
                  notice: Optional[str] = None) -> None:
        """
        Shows the dialog to jog and save, with the saved position once every axis is set.

        :param tool: Tool being calibrated
        :param gcmd: command context of the dialog
        :param notice: Extra line at the top of the dialog
        """
        command = f"AFC_CALIBRATE_DOCK EXTRUDER={tool.th_extruder_name}"
        lines = [notice] if notice else []
        lines += [f"Jog step: {self.step:g} mm",
                  f"Jog until {tool.name} is in its dock at the 0 point of its paths, with the "
                  "toolhead still attached. If the tool slides to lock, save before the slide. "
                  "Keep the motors on, a toolhead moved by hand is not tracked.",
                  f"Position: {self._position_text()}. A jog logs the new position in the console, "
                  "Refresh updates it here."]
        groups = self._cross_buttons(command, self.step, ("Refresh", command, "info"))
        groups.append([("Back to tools", "AFC_CALIBRATE_DOCK", "info")])
        footer = [("Save", f"{command} SAVE=1", "primary")]
        if self._has_dock_position(tool):
            lines.append(f"Saved: {self._saved_text(tool)}")
        AFCprompt(gcmd, self.logger).create_custom_p(f"{tool.name} dock position",
                                                     "\n".join(lines), None, True, groups, footer)

    cmd_AFC_CALIBRATE_DOCK_help = "Jog a mounted tool into its dock and save the position"
    def cmd_AFC_CALIBRATE_DOCK(self, gcmd: GCodeCommand) -> None:
        """
        Finds the dock position of a tool. Opens a dialog to jog the toolhead until the mounted
        tool is in its dock, then saves that position as `params_park_x`, `params_park_y` and
        `params_park_z` of the tool. If the tool slides to lock, save before the slide. Mount the
        tool on the carriage by hand and home the printer first. The toolhead can also be jogged
        with the controls of the web interface. Record the paths afterwards with
        `AFC_CALIBRATE_DOCK_PATH`, it needs the dock position.

        `EXTRUDER` - extruder of the mounted tool, leave out to pick one from a list

        `X`, `Y`, `Z` - distance to jog in mm, at most 50 each

        `STEP` - distance the jog buttons of the dialog move

        `SAVE` - 1 to save the current position as the dock position

        `REPORT` - 1 to only log the dock position of every tool

        Usage
        -------
        `AFC_CALIBRATE_DOCK EXTRUDER=<extruder> X=<mm> Y=<mm> Z=<mm> STEP=<mm> SAVE=<1 or 0>`

        `AFC_CALIBRATE_DOCK REPORT=1`

        Example
        -------
        ```
        AFC_CALIBRATE_DOCK EXTRUDER=extruder1
        ```
        """
        tools = sorted(self.unit._unit_tools(), key=lambda tool: tool.tool_number)
        if gcmd.get_int("REPORT", 0):
            self.logger.info(self._report(tools))
            return
        self._check_ready(gcmd)
        tool_key = gcmd.get("EXTRUDER", "")
        if not tool_key:
            self._show_selection(tools, gcmd)
            return
        tool = self._get_tool(tool_key, gcmd)

        if gcmd.get_int("SAVE", 0):
            self._save_position(tool)
            self._show_jog(tool, gcmd, f"SUCCESS: {tool.name} dock position saved")
            return
        step = gcmd.get_float("STEP", self.step, above=0.0, maxval=MAX_JOG)
        jog = [gcmd.get_float(axis, 0.0, minval=-MAX_JOG, maxval=MAX_JOG) for axis in "XYZ"]
        if any(jog):
            self._move([start + dist for start, dist in zip(self._position(), jog)], JOG_SPEED)
            self.logger.info(f"{tool.name} position: {self._position_text()}")
            # Showing the dialog again on every jog would make it flicker
            if step == self.step:
                return
        self.step = step
        self._show_jog(tool, gcmd)
