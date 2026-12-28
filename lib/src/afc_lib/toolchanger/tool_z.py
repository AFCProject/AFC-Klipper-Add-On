# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.

# Calibration of the `gcode_z_offset` of every tool of a toolchanger unit. Each tool touches the
# bed with the probe set by the unit's `z_probe` option.

from __future__ import annotations

from configparser import Error as error
from typing import TYPE_CHECKING, List, Optional, cast

from afc_lib.prompt import AFCprompt
from afc_lib.toolchanger.z_probe import AfcZProbe, Z_PROBES

if TYPE_CHECKING:
    from configfile import ConfigWrapper
    from gcode import GCodeCommand
    from afc_lib.utils import AFCGcmd
    from extras.AFC_Toolchanger import AfcToolchanger
    from extras.AFC_extruder import AFCExtruder


class AFCToolZCalibration:
    """
    Gcode command and dialog that measure the Z offsets of the tools of a toolchanger unit.
    """
    def __init__(self, unit: AfcToolchanger, config: ConfigWrapper) -> None:
        """
        Reads the probe options and registers the command.

        :param unit: Toolchanger unit whose tools are calibrated
        :param config: AFC_Toolchanger config section
        """
        self.unit = unit
        self.afc = unit.afc
        self.logger = unit.logger
        self._read_z_probe_config(config)
        # False keeps the command from adding a macro button to the web gui
        unit.functions.register_commands(False, "AFC_CALIBRATE_TOOL_Z",
                                         self.cmd_AFC_CALIBRATE_TOOL_Z,
                                         self.cmd_AFC_CALIBRATE_TOOL_Z_help)

    def _read_z_probe_config(self, config: ConfigWrapper) -> None:
        """
        Reads the options for measuring the Z offsets of the tools with a probe. Nothing is read
        when no `z_probe` is set.

        :param config: AFC_Toolchanger config section
        """
        self.z_probe_name: Optional[str] = config.get("z_probe", None)
        self.z_probe: Optional[AfcZProbe] = None
        if self.z_probe_name is None:
            return
        if self.z_probe_name not in Z_PROBES:
            error_str = (f"[AFC_Toolchanger {self.unit.name}] z_probe '{self.z_probe_name}' is not "
                         f"supported. Use one of: {', '.join(Z_PROBES)}")
            raise error(error_str)
        self.z_probe_temp: float = config.getfloat("z_probe_temp", 150.0)
        self.z_probe_x: float = config.getfloat("z_probe_x")
        self.z_probe_y: float = config.getfloat("z_probe_y")
        self.z_probe_height: float = config.getfloat("z_probe_height", 10.0)
        self.z_probe_speed: float = config.getfloat("z_probe_speed", 150.0)
        self.z_probe_lift_speed: float = config.getfloat("z_probe_lift_speed", 10.0)
        self.z_probe_preheat_next: bool = config.getboolean("z_probe_preheat_next", False)
        self.z_probe_dock_after: bool = config.getboolean("z_probe_dock_after", True)
        self.z_probe = Z_PROBES[self.z_probe_name](self.unit.printer, self.afc)

    cmd_AFC_CALIBRATE_TOOL_Z_help = "Measure the Z offset of every tool with the z probe"
    def cmd_AFC_CALIBRATE_TOOL_Z(self, gcmd: GCodeCommand) -> None:
        """
        Touches the bed with every tool of the unit and sets each `gcode_z_offset` relative to
        the first tool, which keeps an offset of 0. Needs `z_probe` set in the unit and the
        printer homed. Tools are heated to `z_probe_temp` while they touch the bed. If wipe is
        enabled in AFC, each tool is wiped on the brush once it is hot. With `z_probe_dock_after`
        the last tool is docked once the offsets are applied.

        `TEMP` - nozzle temperature to touch at, defaults to `z_probe_temp`

        `SAVE` - 1 to also write the offsets to the config, 0 to only apply them, defaults to 1

        `PROMPT` - 1 to ask for confirmation in a dialog before anything heats or moves,
        defaults to 0

        Usage
        -----
        `AFC_CALIBRATE_TOOL_Z TEMP=<temperature> SAVE=<1 or 0> PROMPT=<1 or 0>`

        Example
        -----
        ```
        AFC_CALIBRATE_TOOL_Z TEMP=150 SAVE=1
        ```
        """
        if self.z_probe is None:
            error_str = f"[AFC_Toolchanger {self.unit.name}] has no z_probe set"
            raise gcmd.error(error_str)
        if not self.unit.function.is_homed(for_move=True):
            error_str = "Home the printer before calibrating the tool Z offsets"
            raise gcmd.error(error_str)
        if self.unit.function.in_print():
            error_str = "Can't calibrate the tool Z offsets during a print"
            raise gcmd.error(error_str)
        tools = sorted(self.unit._unit_tools(), key=lambda tool: tool.tool_number)
        if not tools:
            error_str = f"[AFC_Toolchanger {self.unit.name}] has no tools to calibrate"
            raise gcmd.error(error_str)
        temp = gcmd.get_float("TEMP", 0) or self.z_probe_temp
        save = bool(gcmd.get_int("SAVE", 1))
        if gcmd.get_int("PROMPT", 0):
            self._confirm_tool_z(tools, temp, gcmd)
            return
        # Closes the confirmation dialog in case it is open
        AFCprompt(gcmd, self.logger).p_end()

        results: List[float] = []
        try:
            for index, tool in enumerate(tools):
                next_tool = tools[index + 1] if index + 1 < len(tools) else None
                results.append(self._probe_tool_z(tool, temp, index == 0, next_tool, gcmd))
        finally:
            self._heater_off(gcmd)
            if self.z_probe_preheat_next:
                self._preheat_off(tools[1:], gcmd)
        for tool, result in zip(tools, results):
            self._set_tool_z_offset(tool, round(result - results[0], 4), save)
        if self.z_probe_dock_after:
            self.logger.info(f"{self.unit.name} docking {tools[-1].name}")
            self.afc.run_script("AFC_UNSELECT_TOOL", gcmd)

    def _confirm_tool_z(self, tools: List[AFCExtruder], temp: float, gcmd: AFCGcmd) -> None:
        """
        Shows a dialog that tells what the tool Z calibration will do and starts it.

        :param tools: Tools that will be measured, the reference tool first
        :param temp: Nozzle temperature to touch at
        :param gcmd: command context of the dialog
        """
        names = ", ".join(tool.name for tool in tools)
        text = (f"This picks up {names} in turn, heats each to {temp:g}C and touches the bed at "
                f"X{self.z_probe_x:g} Y{self.z_probe_y:g}.\n"
                f"The Z offsets are set relative to {tools[0].name}.\n"
                "Make sure the bed is clear and the nozzles are clean before starting.")
        start = f"AFC_CALIBRATE_TOOL_Z TEMP={temp:g}"
        buttons = [("Start and save", f"{start} SAVE=1", "primary"),
                   ("Start without saving", f"{start} SAVE=0", "secondary")]
        AFCprompt(gcmd, self.logger).create_custom_p("Tool Z calibration", text, buttons, True,
                                                     None, [("Back", "AFC_CALIBRATION", "info")])

    def _probe_tool_z(self, tool: AFCExtruder, temp: float, first: bool,
                      next_tool: Optional[AFCExtruder], gcmd: AFCGcmd) -> float:
        """
        Picks up a tool, heats it and touches the bed at the probe position. The first tool also
        homes Z on the bed. Moves are in toolhead coordinates so tool offsets don't apply. The
        heater is started before the moves, so the nozzle warms up while the toolhead travels.
        With wipe enabled the tool is wiped on the brush once hot, before it travels to the probe.
        With `z_probe_preheat_next` the next tool starts heating once this one is hot.

        :param tool: Tool to measure
        :param temp: Nozzle temperature to touch at
        :param first: True for the first tool, which homes Z before probing
        :param next_tool: Tool measured after this one, None for the last
        :param gcmd: command context the gcode is run through
        :return float: Toolhead Z position where the tool touched the bed
        """
        probe = cast("AfcZProbe", self.z_probe)
        wipe = bool(self.afc.wipe
                    and self.afc.wipe_cmd)
        self.logger.info(f"{self.unit.name} measuring Z of {tool.name}")
        self.afc.run_script(f"AFC_SELECT_TOOL TOOL={tool.th_extruder_name}", gcmd)
        self.afc.run_script(f"M104 S{temp}", gcmd)
        if wipe:
            self._wait_for_temp(tool, temp, gcmd)
            self.logger.info(f"{self.unit.name} wiping {tool.name} on the brush")
            self.afc.run_script(f"{self.afc.wipe_cmd} EXTRUDER={tool.name}", gcmd)
        self.afc.toolhead.manual_move([self.z_probe_x, self.z_probe_y, None], self.z_probe_speed)
        self.afc.toolhead.manual_move([None, None, self.z_probe_height], self.z_probe_lift_speed)
        if not wipe:
            self._wait_for_temp(tool, temp, gcmd)
        if (self.z_probe_preheat_next
            and next_tool is not None):
            heater = next_tool.th_extruder_name
            self.afc.run_script(f"SET_HEATER_TEMPERATURE HEATER={heater} TARGET={temp}", gcmd)
        if first:
            probe.home(gcmd)
        result = probe.probe(gcmd)
        self.afc.run_script("M104 S0", gcmd)
        self.afc.toolhead.manual_move([None, None, self.z_probe_height], self.z_probe_lift_speed)
        return result

    def _wait_for_temp(self, tool: AFCExtruder, temp: float, gcmd: AFCGcmd) -> None:
        """
        Tells the user which hotend is being waited on, then waits for the mounted tool to reach
        a temperature.

        :param tool: Tool whose hotend is waited on
        :param temp: Nozzle temperature to wait for
        :param gcmd: command context the gcode is run through
        """
        self.logger.info(f"{self.unit.name} waiting for {tool.name} to reach {temp:g}C "
                         "before probing")
        self.afc.run_script(f"M109 S{temp}", gcmd)

    def _preheat_off(self, tools: List[AFCExtruder], gcmd: AFCGcmd) -> None:
        """
        Turns off the heaters of tools that may have been preheated, also after a failed
        measurement. A heater that cannot be set is logged and the rest are still turned off.

        :param tools: Tools whose heaters are turned off
        :param gcmd: command context the gcode is run through
        """
        for tool in tools:
            try:
                self.afc.run_script(
                    f"SET_HEATER_TEMPERATURE HEATER={tool.th_extruder_name} TARGET=0", gcmd)
            except self.unit.printer.command_error as e:
                self.logger.error(f"{self.unit.name} could not turn the heater of {tool.name} "
                                  f"off: {e}")

    def _heater_off(self, gcmd: AFCGcmd) -> None:
        """
        Turns the heater of the mounted tool off, also after a failed measurement.

        :param gcmd: command context the gcode is run through
        """
        try:
            self.afc.run_script("M104 S0", gcmd)
        except self.unit.printer.command_error as e:
            self.logger.error(f"{self.unit.name} could not turn the heater off: {e}")

    def _set_tool_z_offset(self, tool: AFCExtruder, offset: float, save: bool) -> None:
        """
        Applies a measured Z offset to a tool and writes it to the config when asked to. The
        console shows the new and the old offset, with the saved config section when saving.

        :param tool: Tool to set the offset of
        :param offset: New `gcode_z_offset`
        :param save: True to also write the offset to the config file
        """
        old_offset = tool.gcode_z_offset
        tool.gcode_z_offset = offset
        if save:
            change_msg = f"\n {tool.name} gcode_z_offset: New: {offset} Old: {old_offset}"
            self.afc.function.ConfigRewrite(tool.fullname, "gcode_z_offset", offset, change_msg)
        else:
            self.logger.info(f"{self.unit.name} {tool.name} gcode_z_offset: New: {offset} "
                             f"Old: {old_offset} (not saved)")
