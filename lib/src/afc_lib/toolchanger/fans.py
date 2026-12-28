# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.

# Part fans of the tools of a toolchanger unit. M106 and M107 control the fan of the active tool,
# and the fan speed follows the active tool through a tool change.

from __future__ import annotations

from configparser import Error as error
from typing import TYPE_CHECKING, Optional, Tuple

if TYPE_CHECKING:
    from gcode import GCodeCommand
    from afc_lib.utils import AFCGcmd
    from extras.AFC_Toolchanger import AfcToolchanger
    from extras.AFC_extruder import AFCExtruder


class AFCToolFans:
    """
    Gcode commands and state of the part fans of a toolchanger unit.
    """
    def __init__(self, unit: AfcToolchanger) -> None:
        """
        Starts without a tool that owns the fan speed.

        :param unit: Toolchanger unit whose tools have the fans
        """
        self.unit = unit
        self.afc = unit.afc
        self.logger = unit.logger
        self.fan_tool: Optional[AFCExtruder] = None
        self.pending_fan_speed: Optional[float] = None

    def register_fan_commands(self) -> None:
        """
        Registers M106/M107 to control the part fan of the active tool. Part fans of tools need
        to be `[fan_generic]`, a `[fan]` section registers the same commands.
        """
        if self.unit.printer.lookup_object("fan", None) is not None:
            error_str = (f"[AFC_Toolchanger {self.unit.name}] tools have a fan but a [fan] section "
                         "exists. Use [fan_generic] for the tool fans and remove [fan].")
            raise error(error_str)
        self.unit.gcode.register_command("M106", self.cmd_M106, desc=self.cmd_M106_help)
        self.unit.gcode.register_command("M107", self.cmd_M107, desc=self.cmd_M107_help)

    def _tool_for_fan_command(self, gcmd: GCodeCommand) -> Tuple[bool, Optional[AFCExtruder]]:
        """
        Tool an M106/M107 command is for, the one numbered `P` or else the active tool. A `P`
        without a tool of that number is ignored, since slicers also use `P` for auxiliary and
        chamber fans and an error would stop the print.

        :param gcmd: M106/M107 command
        :return Tuple[bool, Optional[AFCExtruder]]: False if `P` has no tool, else True and the
            tool, which is None when no tool is active
        """
        number = gcmd.get_int("P", None)
        if number is None:
            return True, self.unit.active_tool
        for tool in self.unit._unit_tools():
            if tool.tool_number == number:
                return True, tool
        self.logger.warning(f"No tool with number {number} in [AFC_Toolchanger {self.unit.name}], "
                            f"ignoring {gcmd.get_command()} P{number}")
        return False, None

    def _set_fan_speed(self, tool: Optional[AFCExtruder], speed: float,
                       gcmd: AFCGcmd) -> None:
        """
        Sets the fan of `tool`. Without a tool fan the speed is kept and applied to the next
        tool that is picked up.

        :param tool: Tool whose fan to set
        :param speed: Fan speed from 0.0 to 1.0
        :param gcmd: command context the fan command is run through
        """
        if (tool is not None
            and tool.fan_name):
            self.afc.run_script(f"SET_FAN_SPEED FAN={tool.fan_name} SPEED={speed}", gcmd=gcmd)
        else:
            self.pending_fan_speed = speed

    def _stop_fan(self, gcmd: AFCGcmd) -> Optional[float]:
        """
        Stops the fan of the tool that owns the fan speed.

        :param gcmd: command context the fan command is run through
        :return Optional[float]: Speed the fan had, None if no tool owns the fan
        """
        fan_tool = self.fan_tool
        if fan_tool is None:
            return None
        speed = fan_tool.fan.get_status(0)['speed']
        self._set_fan_speed(fan_tool, 0.0, gcmd)
        return speed

    def transfer_fan(self, new_tool: Optional[AFCExtruder], gcmd: AFCGcmd) -> None:
        """
        Moves the fan speed over to the fan of a newly picked up tool and stops the old fan.
        When only docking, or when the new tool has no fan, the old fan is stopped and its speed
        kept for the next tool with a fan.

        :param new_tool: Tool that was picked up, None if only docking
        :param gcmd: command context the fan commands are run through
        """
        if (new_tool is None
            or not new_tool.fan_name):
            released_speed = self._stop_fan(gcmd)
            if released_speed is not None:
                self.pending_fan_speed = released_speed
                self.fan_tool = None
            return
        if new_tool is self.fan_tool:
            return
        speed = self._stop_fan(gcmd)
        if speed is None:
            speed = self.pending_fan_speed
        self.fan_tool = new_tool
        if speed is not None:
            self.pending_fan_speed = None
            self.afc.run_script(f"SET_FAN_SPEED FAN={new_tool.fan_name} SPEED={speed}",
                                gcmd=gcmd)

    cmd_M106_help = "Set the part fan speed of the active tool"
    def cmd_M106(self, gcmd: GCodeCommand) -> None:
        """
        Set the part fan speed of the active tool, or of the tool with extruder number `P`.

        `S` - speed from 0 to 255, defaults to 255

        `P` - extruder number of the tool, defaults to the active tool

        Usage
        -----
        `M106 S<0-255> P<extruder number>`

        Example
        -----
        ```
        M106 S128
        ```
        """
        found, tool = self._tool_for_fan_command(gcmd)
        if not found:
            return
        speed = gcmd.get_float('S', 255., minval=0.) / 255.
        self._set_fan_speed(tool, speed, gcmd)

    cmd_M107_help = "Turn off the part fan of the active tool"
    def cmd_M107(self, gcmd: GCodeCommand) -> None:
        """
        Turn off the part fan of the active tool, or of the tool with extruder number `P`.

        `P` - extruder number of the tool, defaults to the active tool

        Usage
        -----
        `M107 P<extruder number>`

        Example
        -----
        ```
        M107
        ```
        """
        found, tool = self._tool_for_fan_command(gcmd)
        if not found:
            return
        self._set_fan_speed(tool, 0.0, gcmd)
