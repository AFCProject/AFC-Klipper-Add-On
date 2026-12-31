# Armored Turtle Automated Filament Control
#
# Copyright (C) 2025 Armored Turtle
#
# This file may be distributed under the terms of the GNU GPLv3 license.

# Toolchanging code is inspired and based off klipper-toolchanger project https://github.com/viesturz/klipper-toolchanger
# Originally authored by Viesturs Zariņš and licensed under the GNU General Public License v3.0.
#
# Full license text available at: https://www.gnu.org/licenses/gpl-3.0.html

from __future__ import annotations

import traceback
from configparser import Error as error

from typing import TYPE_CHECKING, Any, Dict, List, Optional, Union, cast

if TYPE_CHECKING:
    from configfile import ConfigWrapper
    from gcode import GCodeCommand
    from afc_lib.utils import AFCGcmd
    from extras.AFC_lane import AFCLane, MoveDirection, AFCHomingPoints
    from extras.AFC_functions import afcFunction
    from extras.AFC_stepper import AFCExtruderStepper
    from extras.AFC_extruder import AFCExtruder
    from afc_lib.unit.ktc import AfcKtc
    from kinematics.extruder import ExtruderStepper
    from extras.gcode_macro import PrinterGCodeMacro, TemplateWrapper
    from extras.gcode_move import GCodeMove

try: from afc_lib.utils import ERROR_STR, limit_to_axis_range
except: raise error("Error when trying to import afc_lib.utils.ERROR_STR\n{trace}".format(
                    trace=traceback.format_exc()))

try: from afc_lib.toolchanger import (DETECT_UNAVAILABLE, DETECT_PRESENT, DEFAULT_RESTORE_GCODE,
                                      RESTORE_AXES, AFCDockPathCalibration,
                                      AFCDockPositionCalibration, AFCToolFans,
                                      AFCToolGcodeTransform, AFCToolZCalibration,
                                      parse_restore_axes, sort_lanes_by_tool)
except:
    error_str = ERROR_STR.format(import_lib="afc_lib.toolchanger", trace=traceback.format_exc())
    raise error(error_str)

try: from afc_lib.unit import afcUnit
except:
    error_str = ERROR_STR.format(import_lib="afc_lib.unit", trace=traceback.format_exc())
    raise error(error_str)

try: from extras.AFC import State
except: raise error(ERROR_STR.format(import_lib="AFC", trace=traceback.format_exc()))

try: from extras.AFC_lane import AFCMoveWarning, SpeedMode, AssistActive
except: raise error(ERROR_STR.format(import_lib="AFC_lane", trace=traceback.format_exc()))

try: from extras.AFC_error import MissingTool
except:
    error_str = ERROR_STR.format(import_lib="AFC_error", trace=traceback.format_exc())
    raise error(error_str)

# Either backend of a toolchanger unit
AFCToolchangerUnit = Union["AfcToolchanger", "AfcKtc"]

# Klipper command that fails when the active extruder has no stepper
PRESSURE_ADVANCE_CMD = "SET_PRESSURE_ADVANCE"
RENAMED_PRESSURE_ADVANCE_CMD = f"_AFC_RENAMED_{PRESSURE_ADVANCE_CMD}_"

class AfcToolchanger(afcUnit):
    # AFC changes tools itself, with the pickup and dropoff gcode of the tools
    native_swap = True
    # Value of the backend option that selects this class
    backend_name = "native"
    # Default of the activate_after_pickup option, True activates the klipper extruder after the
    # pickup and not before it
    activate_after_pickup = True
    # Stepper that pressure advance is applied to, set by `_wrap_pressure_advance`
    pressure_advance_stepper: ExtruderStepper

    def __init__(self, config: ConfigWrapper) -> None:
        """
        Reads the toolchanger config and registers its gcode commands.

        :param config: AFC_Toolchanger config section
        """
        super().__init__(config)
        self.activate_after_pickup: bool = config.getboolean("activate_after_pickup",
                                                             type(self).activate_after_pickup)
        self.type = config.get("type", "Toolchanger")
        self.logo       = '<span class=success--text>Toolchanger Ready\n</span>'
        self.logo_error = '<span class=error--text>Toolchanger Not Ready</span>\n'
        self.functions: afcFunction = self.printer.load_object(config, 'AFC_functions')

        self.functions.register_commands(self.afc.show_macros, "AFC_SELECT_TOOL",
                                         self.cmd_AFC_SELECT_TOOL, self.cmd_AFC_SELECT_TOOL_help,
                                         self.cmd_AFC_SELECT_TOOL_options )

        self.functions.register_commands(self.afc.show_macros, "AFC_UNSELECT_TOOL",
                                         self.cmd_AFC_UNSELECT_TOOL,
                                         self.cmd_AFC_UNSELECT_TOOL_help,
                                         self.cmd_AFC_UNSELECT_TOOL_options)

        self.functions.register_commands(self.afc.show_macros, "AFC_SET_TOOLHEAD_LED",
                                         self.cmd_AFC_SET_TOOLHEAD_LED,
                                         self.cmd_AFC_SET_TOOLHEAD_LED_help,
                                         self.cmd_AFC_SET_TOOLHEAD_LED_options)

        self.functions.register_commands(self.afc.show_macros, "AFC_VERIFY_TOOL_DETECTED",
                                         self.cmd_AFC_VERIFY_TOOL_DETECTED,
                                         self.cmd_AFC_VERIFY_TOOL_DETECTED_help,
                                         self.cmd_AFC_VERIFY_TOOL_DETECTED_options)

        self.functions.register_commands(self.afc.show_macros, "AFC_SET_ACTIVE_TOOL",
                                         self.cmd_AFC_SET_ACTIVE_TOOL,
                                         self.cmd_AFC_SET_ACTIVE_TOOL_help,
                                         self.cmd_AFC_SET_ACTIVE_TOOL_options)
        self.dock_path = AFCDockPathCalibration(self)
        self.dock_position = AFCDockPositionCalibration(self)
        self.tool_z = AFCToolZCalibration(self, config)
        self.z_probe = self.tool_z.z_probe
        self.fans = AFCToolFans(self)

        self.gcode_macro: PrinterGCodeMacro = self.printer.load_object(config, 'gcode_macro')
        self.gcode_move: GCodeMove = self.printer.load_object(config, 'gcode_move')
        self.restore_gcode: TemplateWrapper = self.gcode_macro.load_template(
            config, "restore_gcode", DEFAULT_RESTORE_GCODE)
        # Registers ROUNDED_G0 for dock macros
        self.printer.load_object(config, 'AFC_rounded_path')

        self.transform = AFCToolGcodeTransform()
        self.active_tool: Optional[AFCExtruder] = None
        self.detected_tool: Optional[AFCExtruder] = None
        self.has_detection: bool = False
        self.swapping: bool = False
        # Set by _verify_detected, so a dropoff/pickup_gcode template's own
        # AFC_VERIFY_TOOL_DETECTED call suppresses a redundant backstop call from _native_swap.
        self.toolhead_detect_ran: bool = False

    def handle_connect(self) -> None:
        """
        Makes sure klipper-toolchanger is not loaded, it uses the same gcode commands.
        """
        super().handle_connect()
        if self.printer.lookup_object("toolchanger", None) is not None:
            error_str = ("[toolchanger] from klipper-toolchanger is loaded together with "
                         f"[AFC_Toolchanger {self.name}] with backend: {self.backend_name}. This "
                         "backend changes tools itself, remove the klipper-toolchanger sections "
                         "or set backend: ktc to keep using klipper-toolchanger.")
            raise error(error_str)

    def _sort_lanes_by_tool(self) -> None:
        """
        Orders the unit's lanes by tool number, see `sort_lanes_by_tool`.
        """
        self.lanes = sort_lanes_by_tool(self.lanes)

    def handle_ready(self) -> None:
        """
        Orders the lanes by tool number, finds the tool mounted at startup, and installs the
        offset transform when this unit has tools AFC swaps natively.
        """
        super().handle_ready()
        self._sort_lanes_by_tool()
        tools = self._unit_tools()
        for tool in tools:
            if tool.tool is not None:
                error_str = (f"[AFC_extruder {tool.name}] has a klipper-toolchanger 'tool' but "
                             f"[AFC_Toolchanger {self.name}] does not use klipper-toolchanger. "
                             "Remove the option, or set backend: ktc to keep using "
                             "klipper-toolchanger.")
                raise error(error_str)
        with_pin = [tool for tool in tools if tool.detect_state != DETECT_UNAVAILABLE]
        if (with_pin
            and len(with_pin) != len(tools)):
            error_str = (f"[AFC_Toolchanger {self.name}] some tools have a detection_pin and "
                         "some do not. Either every tool needs a detection_pin or none.")
            raise error(error_str)
        self.has_detection = len(with_pin) > 0
        self._update_detected_tool()
        if any(tool.uses_native_swap() for tool in tools):
            self.transform.next_transform = self.gcode_move.set_move_transform(self.transform,
                                                                               force=True)
        self._adopt_detected_tool()
        if any(tool.fan_name for tool in tools):
            self.fans.register_fan_commands()

    def _wrap_pressure_advance(self, stepper: ExtruderStepper) -> None:
        """
        Renames klipper's `SET_PRESSURE_ADVANCE` and registers `cmd_SET_PRESSURE_ADVANCE` in its
        place. Klipper's handler for a command without `EXTRUDER` fails when the active extruder
        is a tool without a stepper, which is the case for every tool that does not own the
        motor. Nothing is renamed when klipper has no such command.

        :param stepper: Stepper that pressure advance is applied to when the active extruder has
                        none, normally the one shared motor of the unit
        """
        if PRESSURE_ADVANCE_CMD not in getattr(self.afc.gcode, "mux_commands", {}):
            return
        self.pressure_advance_stepper = stepper
        self.afc.function._rename(PRESSURE_ADVANCE_CMD, RENAMED_PRESSURE_ADVANCE_CMD,
                                  self.cmd_SET_PRESSURE_ADVANCE,
                                  self.cmd_SET_PRESSURE_ADVANCE_help)

    cmd_SET_PRESSURE_ADVANCE_help = ("Set pressure advance, on the unit's stepper when the "
                                     "active extruder has none")

    def cmd_SET_PRESSURE_ADVANCE(self, gcmd: GCodeCommand) -> None:
        """
        Applies a `SET_PRESSURE_ADVANCE` without `EXTRUDER` to the unit's stepper when the active
        extruder has none. Otherwise klipper's own command runs under its renamed name.

        Usage
        -------
        `SET_PRESSURE_ADVANCE ADVANCE=<value> SMOOTH_TIME=<value> EXTRUDER=<name>`

        Example
        -------
        ```
        SET_PRESSURE_ADVANCE ADVANCE=0.02
        ```
        """
        extruder = self.printer.lookup_object("toolhead").get_extruder()
        if (gcmd.get("EXTRUDER", None) is None
            and getattr(extruder, "extruder_stepper", None) is None):
            self.pressure_advance_stepper.cmd_SET_PRESSURE_ADVANCE(gcmd)
            return
        script = f"{RENAMED_PRESSURE_ADVANCE_CMD} {gcmd.get_raw_command_parameters()}"
        self.afc.run_script(script, gcmd)

    def mounted_tool_name(self) -> Optional[str]:
        """
        Name of the active tool, saved to the vars file for units that set `persist_active_tool`.

        :return Optional[str]: Name of the active tool, None if no tool is active
        """
        return self.active_tool.name if self.active_tool is not None else None

    def _unit_tools(self) -> List[AFCExtruder]:
        """
        Extruders that belong to this toolchanger unit.

        :return List[AFCExtruder]: The unit's extruders
        """
        return [tool for tool in self.afc.tools.values() if tool.tc_unit_obj is self]

    def _update_detected_tool(self) -> None:
        """
        Sets `detected_tool` to the one mounted tool, or None if none or several are detected.
        """
        mounted = [tool for tool in self._unit_tools() if tool.detect_state == DETECT_PRESENT]
        self.detected_tool = mounted[0] if len(mounted) == 1 else None

    def _set_active_tool(self, tool: Optional[AFCExtruder]) -> None:
        """
        Records the tool mounted on the toolhead. Every change of `active_tool` goes through
        here so a backend can follow it, for example by moving a shared motor to the tool.

        :param tool: Tool now mounted, None if no tool is mounted
        """
        self.active_tool = tool

    def _set_transform_tool(self, tool: Optional[AFCExtruder]) -> None:
        """
        Applies the gcode offsets of a tool to moves, and resets the last position so the gcode
        position matches the new offsets.

        :param tool: Tool whose offsets to apply, None for no offsets
        """
        self.transform.tool = tool
        self.gcode_move.reset_last_position()

    def _adopt_detected_tool(self) -> None:
        """
        Makes the active tool follow the detected tool, including none, so its offsets and fan
        apply. Detection pins start as present and are corrected after startup, so a tool that
        is not mounted must be cleared again. A running swap sets the active tool itself.
        """
        tool = self.detected_tool
        if (self.swapping
            or tool is self.active_tool):
            return
        self._adopt_tool(tool)

    def _adopt_tool(self, tool: Optional[AFCExtruder]) -> None:
        """
        Makes a tool the active one so its offsets and fan apply.

        :param tool: Tool mounted on the toolhead, None if no tool is mounted
        """
        self._set_active_tool(tool)
        self._set_transform_tool(tool)
        if (tool is not None
            and tool.fan_name):
            self.fans.fan_tool = tool
            self.fans.pending_fan_speed = None

    def _activate_mounted_tool(self, tool: Optional[AFCExtruder], gcmd: AFCGcmd) -> None:
        """
        Activates the extruder of a tool that was mounted without a tool change, and makes the
        lanes, buffers and spool follow it. They are refreshed explicitly, since klipper sends no
        event when the extruder is already active and none is activated without a tool.

        :param tool: Tool now mounted, None if no tool is mounted
        :param gcmd: command context the extruder is activated through
        """
        if tool is not None:
            self.afc.run_script(f"ACTIVATE_EXTRUDER EXTRUDER={tool.th_extruder_name}", gcmd=gcmd)
        # Moves have to finish before the lane steppers are synced
        self.afc.toolhead.wait_moves()
        self.afc.function.handle_activate_extruder(0, gcmd=gcmd)

    def note_detect_change(self, eventtime: float) -> None:
        """
        Called by a tool's detection pin callback when its state changed.

        :param eventtime: Time of the pin change
        """
        self._update_detected_tool()
        self._adopt_detected_tool()
        self.dock_path.note_detect_change()

    def get_status(self, eventtime: Optional[float] = None) -> Dict[str, Any]:
        """
        Unit status, also exposed to toolchanger gcode templates as `toolchanger`.

        :param eventtime: Time of the status request
        :return Dict[str, Any]: Unit status plus active/detected tool info
        """
        response: Dict[str, Any] = super().get_status(eventtime)
        tools = sorted(self._unit_tools(), key=lambda tool: tool.tool_number)
        active = self.active_tool
        detected = self.detected_tool
        response['name'] = self.name
        response['tool'] = active.name if active is not None else None
        response['tool_number'] = active.tool_number if active is not None else -1
        response['detected_tool'] = detected.name if detected is not None else None
        response['detected_tool_number'] = detected.tool_number if detected is not None else -1
        response['has_detection'] = self.has_detection
        response['tool_names'] = [tool.name for tool in tools]
        response['tool_numbers'] = [tool.tool_number for tool in tools]
        return response

    def system_Test(self, cur_lane: AFCLane, delay: float, assignTcmd: str, enable_movement: bool,
                    gcmd: AFCGcmd):
        if assignTcmd: self.afc.function.TcmdAssign(cur_lane)
        # Now that a T command is assigned, send lane data to moonraker
        cur_lane.send_lane_data()
        msg = ""
        if( cur_lane.prep_state
            and cur_lane.load_state
            and cur_lane.extruder_obj.lane_loaded == cur_lane.name):
            msg = "<span class=success--text>LOADED</span>"
            msg += cur_lane.extruder_obj.prep_on_shuttle_check(cur_lane, gcmd=gcmd)

        self.logger.raw(f'{cur_lane.name} tool cmd: {cur_lane.map_to_string():3} {msg}')
        cur_lane.set_afc_prep_done()
        return True

    def _increase_unselect(self) -> None:
        """
        Helper function to lookup current selected extruder and increase tool unselected count
        """
        current_extruder = self.afc.function.get_current_extruder_obj()
        # The stats only exist once moonraker has connected
        if (current_extruder
            and current_extruder.estats._stats_ready):
            current_extruder.estats.tool_unselected.increase_count()

    def move_to_hub(self, lane: AFCLane, dist: float,
                    dir: MoveDirection, use_homing: bool=True,
                    speed_mode: SpeedMode=SpeedMode.HUB,
                    assist_active: AssistActive=AssistActive.DYNAMIC, *, gcmd: AFCGcmd
                ) -> tuple[bool, float|int, AFCMoveWarning]:
        """
        Overriding method from AFC_unit

        return: True, 0, AFCMoveWarning.NONE
        """
        return True, 0, AFCMoveWarning.NONE

    def move_to_load(self, lane: AFCLane, dist: float,
                     dir: MoveDirection, use_homing: bool=True,
                     speed_mode: SpeedMode=SpeedMode.LONG, *, gcmd: AFCGcmd
                ) -> tuple[bool, float|int, AFCMoveWarning]:
        """
        Overriding method from AFC_unit

        return: True, 0, AFCMoveWarning.NONE
        """
        return True, 0, AFCMoveWarning.NONE

    def load_then_home(self, lane: AFCLane|AFCExtruderStepper, distance: float,
                       assist_active: AssistActive, endstop: AFCHomingPoints, gcmd: AFCGcmd
                    ) -> tuple[bool, float|int, AFCMoveWarning]:
        """
        Overriding method from AFC_unit

        return: True, 0, AFCMoveWarning.NONE
        """
        return True, 0, AFCMoveWarning.NONE

    def _find_tool(self, tool_key: str) -> Optional[AFCExtruder]:
        """
        Look up a tool by toolhead extruder name (`extruder1`) or AFC_extruder name (`e1`).

        :param tool_key: Extruder name to look up
        :return Optional[AFCExtruder]: The tool, None if not found
        """
        # Tools are keyed by toolhead extruder name, the AFC_extruder name can differ from it
        tool = self.afc.tools.get(tool_key)
        if tool is None:
            for afc_extruder in self.afc.tools.values():
                if afc_extruder.name == tool_key:
                    tool = afc_extruder
                    break
        return tool

    def _ensure_homed(self, gcmd: AFCGcmd) -> None:
        """
        Makes sure the printer is homed before a swap, homing and running `auto_level_macro`
        when `auto_home` is set. Raises so a calling macro stops when that is not possible.

        :param gcmd: command context the homing macros are run through
        """
        error_msg = "Please home printer before changing tools"
        if not self.afc.function.check_homed(error_msg, gcmd=gcmd):
            error_str = "Printer is not homed"
            raise gcmd.error(error_str)

    def _restore_axes(self, gcmd: GCodeCommand, tool: Optional[AFCExtruder]) -> str:
        """
        Reads `RESTORE_AXIS`, the axes to move back to the starting position after the command.

        :param gcmd: command to read `RESTORE_AXIS` from
        :param tool: Tool whose `t_command_restore_axis` is the default, None for all axes
        :return str: Upper case axes in X, Y, Z order, empty to restore nothing
        """
        default = tool.t_command_restore_axis if tool is not None else RESTORE_AXES
        try:
            return parse_restore_axes(gcmd.get("RESTORE_AXIS", default))
        except ValueError as e:
            error_str = f"RESTORE_AXIS {e}"
            raise gcmd.error(error_str)

    def _start_gcode_position(self, axes: str) -> Dict[str, float]:
        """
        Current gcode position of the axes to restore, read before the tool changes.

        :param axes: Axes to read, as returned by `_restore_axes`
        :return Dict[str, float]: Position by axis name, only the axes in `axes`
        """
        position = self.gcode_move.get_status()['gcode_position']
        return {axis: position[RESTORE_AXES.index(axis)] for axis in axes}

    def _restore_position(self, axes: str, position: Dict[str, float],
                          tool: Optional[AFCExtruder], gcmd: AFCGcmd) -> None:
        """
        Runs `restore_gcode` to move back to the position saved before the tool changed. Nothing
        is run when no axis is set. The position is in gcode coordinates, so the offsets of the
        tool that is now mounted apply to it. It is limited to the axis range, those offsets can
        put a position out of range that the previous tool could reach.

        :param axes: Axes to restore, as returned by `_restore_axes`
        :param position: Position by axis name, only the axes in `axes`
        :param tool: Tool exposed to the template as `tool`, the docked one after an unselect
        :param gcmd: command context the rendered script is run through
        """
        if not axes:
            return
        position = self._limit_position(position, self._gcode_offsets())
        z_hop = self.afc.z_hop
        if "Z" in axes:
            z_hop = self._limit_z_hop(position["Z"])
        context = {**self.gcode_macro.create_template_context(),
                   'tool': tool.get_tool_status() if tool is not None else None,
                   'toolchanger': self.get_status(),
                   'restore_axis': axes,
                   'restore_position': position,
                   'z_hop': z_hop}
        self.afc.run_script(self.restore_gcode.render(context), gcmd=gcmd)

    def _gcode_offsets(self) -> List[float]:
        """
        Distance from a gcode position to the toolhead position. Only the offsets of a mounted
        tool count, a docked one no longer applies to moves.

        :return List[float]: X, Y and Z offset
        """
        status = self.gcode_move.get_status()
        offsets = [status['position'][i] - status['gcode_position'][i] for i in range(3)]
        tool = self.transform.tool
        if tool is not None:
            offsets = [offsets[0] + tool.gcode_x_offset,
                       offsets[1] + tool.gcode_y_offset,
                       offsets[2] + tool.gcode_z_offset]
        return offsets

    def _g92_offsets(self) -> List[float]:
        """
        Distance from a gcode position to the toolhead position that is left when no tool is
        mounted and `SET_GCODE_OFFSET` is cleared, which is the origin set by `G92`.

        :return List[float]: X, Y and Z offset
        """
        status = self.gcode_move.get_status()
        return [status['position'][i] - status['gcode_position'][i] - status['homing_origin'][i]
                for i in range(3)]

    def _limit_position(self, position: Dict[str, float],
                        offsets: List[float]) -> Dict[str, float]:
        """
        Limits a position so the toolhead stays inside the axis range, and logs each limited axis.

        :param position: Position by axis name
        :param offsets: X, Y and Z distance from the position to the toolhead position
        :return Dict[str, float]: Position by axis name, with the same axes
        """
        status = self.afc.toolhead.get_status(0)
        limited: Dict[str, float] = {}
        for name, value in position.items():
            axis = RESTORE_AXES.index(name)
            limited[name] = limit_to_axis_range(value, offsets[axis], axis, status)
            if limited[name] != value:
                self.logger.info(f"{self.name}: restoring {name} to {limited[name]:.3f} instead "
                                 f"of {value:.3f}, which is out of range")
        return limited

    def _limit_z_hop(self, z: float) -> float:
        """
        `z_hop` of `[AFC]`, reduced so the lift stays below the Z axis maximum.

        :param z: Gcode Z position that is lifted from
        :return float: Lift distance, never negative
        """
        offset = self._gcode_offsets()[2]
        max_z = self.afc.toolhead.get_status(0)['axis_maximum'][2]
        z_hop: float = max(0.0, min(self.afc.z_hop, max_z - 1 - z - offset))
        return z_hop

    cmd_AFC_SELECT_TOOL_help = "Select specified tool"
    cmd_AFC_SELECT_TOOL_options = {
        "TOOL": {"type": "string", "default": "extruder"}
    }
    def cmd_AFC_SELECT_TOOL(self, gcmd: GCodeCommand) -> None:
        """
        Select's tool based off passed in extruder name. A failed swap is reported and then
        raised, so a calling macro stops like it does with klipper-toolchanger.

        Usage
        -----
        `AFC_SELECT_TOOL TOOL=<extruder_name> RESTORE_AXIS=<axes>`

        `RESTORE_AXIS` is the axes to move back to the starting position once the tool is
        mounted, using `restore_gcode`. It defaults to the tool's `t_command_restore_axis`, empty
        restores nothing. Nothing is moved when the tool is already mounted.

        Example
        -----
        ```
        AFC_SELECT_TOOL TOOL=extruder1 RESTORE_AXIS=XY
        ```
        """
        tool_key = gcmd.get("TOOL")
        tool = self._find_tool(tool_key)
        axes = self._restore_axes(gcmd, tool)

        if tool:
            if tool.tc_lane is not None:
                # Homing would move the toolhead inside the dock
                if self.refuse_during_calibration(gcmd):
                    error_str = f"Tool change to {tool_key} failed"
                    raise gcmd.error(error_str)
                # A custom swap macro always runs, so only the native swap can be a no-op
                if (tool is self.active_tool
                    and not tool.custom_tool_swap):
                    axes = ""
                else:
                    self._ensure_homed(gcmd)
                if not self.tool_swap(tool.tc_lane, gcmd=gcmd, restore_axes=axes):
                    error_str = f"Tool change to {tool_key} failed"
                    raise gcmd.error(error_str)
            else:
                self.logger.error(f"Tool '{tool_key}' does not have a valid 'tc_lane' attribute.")
        else:
            self.logger.error(f"Key:{tool_key} invalid for TOOL")

    cmd_AFC_UNSELECT_TOOL_help = "Unselects and docks current tool on shuttle"
    # No options to prompt for, an empty dict still makes the UI macro forward parameters
    cmd_AFC_UNSELECT_TOOL_options: Dict[str, Dict[str, str]] = {}
    def cmd_AFC_UNSELECT_TOOL(self, gcmd: GCodeCommand) -> None:
        """
        Unselects the current tool and docks it, using the tool's dropoff_gcode or custom_unselect.
        A failed dock is reported and then raised, so a calling macro stops like it does with
        klipper-toolchanger.

        Usage
        -----
        `AFC_UNSELECT_TOOL RESTORE_AXIS=<axes>`

        `RESTORE_AXIS` is the axes to move back to the starting position once the tool is
        docked, using `restore_gcode`. It defaults to the tool's `t_command_restore_axis`, empty
        restores nothing. Nothing is moved when no tool is mounted.

        Example
        -----
        ```
        AFC_UNSELECT_TOOL RESTORE_AXIS=XY
        ```
        """
        # Homing would move the toolhead inside the dock
        if self.refuse_during_calibration(gcmd):
            error_str = "Unselecting the tool failed"
            raise gcmd.error(error_str)
        current_extruder = self.afc.function.get_current_extruder_obj()
        # Captured before docking clears the active tool
        docked_tool = self.active_tool or current_extruder
        axes = self._restore_axes(gcmd, docked_tool)
        custom_unselect = current_extruder.custom_unselect if current_extruder else None
        if (self.active_tool is None
            and not custom_unselect):
            axes = ""
        else:
            self._ensure_homed(gcmd)
        start = self._start_gcode_position(axes)
        self._increase_unselect()
        self.afc.current_state = State.TOOL_DOCK
        if current_extruder:
            current_extruder.status = State.TOOL_DOCK
        if (current_extruder
            and current_extruder.custom_unselect):
            self.logger.info(f"Running custom unselect: {current_extruder.custom_unselect}")
            self._run_custom_macro(f"{current_extruder.custom_unselect}", None, None, gcmd)
        elif not self._native_swap(None, gcmd, axes):
            if self.afc.current_state == State.TOOL_DOCK:
                self.afc.current_state = State.IDLE
            if current_extruder:
                current_extruder.status = State.IDLE
            error_str = "Unselecting the tool failed"
            raise gcmd.error(error_str)

        try:
            self._restore_position(axes, start, docked_tool, gcmd)
        except self.printer.command_error:
            # The dock itself already succeeded, so only the transient TOOL_DOCK status is
            # cleared here. The original restore error is re-raised unchanged.
            self.afc.current_state = State.IDLE
            if current_extruder:
                current_extruder.status = State.IDLE
            raise

        # Need to wait for moves to finish before calling activate again to prevent race condition
        self.afc.toolhead.wait_moves()
        self.afc.function.handle_activate_extruder(0, gcmd=gcmd)

        lane_obj = self.afc.function.get_current_lane_obj()
        if lane_obj:
            if (lane_obj.prep_state
                and lane_obj.load_state):
                if lane_obj.tool_loaded:
                    lane_obj.unit_obj.lane_tool_loaded_idle(lane_obj, gcmd=gcmd)
                else:
                    lane_obj.unit_obj.lane_tool_unloaded(lane_obj, gcmd=gcmd)
            else:
                lane_obj.extruder_obj.set_status_led(lane_obj.led_tool_unloaded)

        self.afc.spool.set_active_spool('')
        self.afc.current_state = State.IDLE
        if current_extruder:
            current_extruder.status = State.IDLE


    def refuse_during_calibration(self, gcmd: AFCGcmd) -> bool:
        """
        Reports an error while a dock path calibration has the toolhead in a dock.

        :param gcmd: command context the error is reported through
        :return bool: True if a calibration is running and the tool must not be changed
        """
        if self.dock_path.session is None:
            return False
        error_str = (f"{self.name}: a dock path calibration is running. Apply it or run "
                     "AFC_DOCK_PATH_CANCEL before changing tools.")
        self.afc.error.AFC_error(error_str, pause=self.function.in_print(), gcmd=gcmd)
        return True

    def tool_swap(self, lane: AFCLane, set_start_time: bool=True, *, gcmd: AFCGcmd,
                  restore_axes: Optional[str]=None) -> bool:
        """
        Perform a tool swap operation for the specified lane.

        Docks the active tool and picks up the lane's tool, either with `custom_tool_swap` or
        with the tools' dropoff_gcode/pickup_gcode. Errors are reported through AFC_error. A swap
        is refused while a dock path calibration has the toolhead in a dock.

        :param lane: The lane object whose extruder/toolhead should be activated.
        :param set_start_time: Set true to set a starting time for afcDeltaTime.
        :param gcmd: command context to run the select/swap macros through, if any
        :param restore_axes: Axes in the `restore_position` of the templates, None for the
            `t_command_restore_axis` of the lane's tool
        :return bool: True if the swap finished, False if an error was reported
        """
        if restore_axes is None:
            restore_axes = lane.extruder_obj.t_command_restore_axis
        if set_start_time:
            self.afc.afcDeltaTime.set_start_time()

        current_extruder = self.function.get_current_extruder_obj()
        if current_extruder:
            current_extruder.status = State.TOOL_DOCK

        self.afc.current_state = State.TOOL_SWAP
        lane.extruder_obj.status = State.TOOL_PICKUP
        lane.extruder_obj.next_pickup = True
        self._increase_unselect()
        self.afc.function.log_toolhead_pos("Before toolswap: ")
        self.afc.afcDeltaTime.log_with_time("Performing tool swap")
        # Read before the swap, a failure pauses. A swap run by hand while paused does not change
        # the tool the print needs.
        needed_by_print = (self.function.in_print()
                           and not self.function.is_paused())

        success = False
        try:
            if self.refuse_during_calibration(gcmd):
                return False
            if lane.extruder_obj.custom_tool_swap:
                self._custom_swap(lane, gcmd)
                success = True
            else:
                success = self._native_swap(lane, gcmd, restore_axes)
        finally:
            # A failing custom swap macro raises
            lane.extruder_obj.next_pickup = False
            self.afc.error.tool_change_failed = not success
            if needed_by_print:
                self.afc.error.missing_tool = (None if success
                                               else MissingTool(lane.current_map, lane))
            if current_extruder:
                current_extruder.status = State.IDLE
            if not success:
                lane.extruder_obj.status = State.IDLE
                # AFC_error leaves the error state in place, any other state is stale
                if self.afc.current_state == State.TOOL_SWAP:
                    self.afc.current_state = State.IDLE
        if not success:
            return False

        self.afc.function.handle_activate_extruder(0, gcmd=gcmd)

        self.afc.toolhead.wait_moves()
        self.afc.afcDeltaTime.log_with_time("Tool swap done", debug=False)
        if (self.afc.afc_stats is not None
            and self.afc.afc_stats.average_tool_swap_time):
            self.afc.afc_stats.average_tool_swap_time.average_time(self.afc.afcDeltaTime.delta_time)
        lane.extruder_obj.status = self.afc.current_state = State.IDLE
        # Update the base position and homing position after the tool swap.
        self.afc.base_position   = list(self.afc.gcode_move.base_position)
        self.afc.homing_position = list(self.afc.gcode_move.homing_position)

        self.afc.function.log_toolhead_pos("After toolswap: ")
        if lane.extruder_obj.estats._stats_ready:
            lane.extruder_obj.estats.tool_selected.increase_count()
        return True

    def _custom_swap(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        Swap with the extruder's `custom_tool_swap` macro. The macro can change the gcode base
        position, so the saved position is kept relative to it.

        :param lane: Lane whose extruder to swap to
        :param gcmd: command context the macro is run through
        """
        saved_position = list(self.afc.last_gcode_position)
        # Save the current position before switching tools and subtract offsets
        for i in range(0, 3):
            self.afc.last_gcode_position[i] -= self.afc.gcode_move.base_position[i]
        self.logger.info(f"Running custom select: {lane.extruder_obj.custom_tool_swap}")
        try:
            self._run_custom_macro(f"{lane.extruder_obj.custom_tool_swap}", lane.extruder_obj,
                                   lane, gcmd)
        except Exception:
            # The saved base position does not change either, so RESUME returns to the print
            self.afc.last_gcode_position = saved_position
            raise
        # Update the last_gcode_position to reflect the new base position after the tool swap.
        for i in range(0, 3):
            self.afc.last_gcode_position[i] += self.afc.gcode_move.base_position[i]

    def _run_custom_macro(self, script: str, new_tool: Optional[AFCExtruder],
                          lane: Optional[AFCLane], gcmd: AFCGcmd) -> None:
        """
        Runs a custom swap or unselect macro in toolhead coordinates, then follows the tool it
        mounted. The tool offsets are removed and detection pins can't change the active tool
        while the macro runs. A failing macro puts the active tool's offsets back, then follows
        the detection pins in case the macro mounted a tool before it failed.

        :param script: Macro to run
        :param new_tool: Tool the macro mounts, None if it docks the tool
        :param lane: Lane whose toolhead extruder to activate after the macro, None for none
        :param gcmd: command context the macro is run through
        """
        self.swapping = True
        try:
            self._set_transform_tool(None)
            self.afc.run_script(script, gcmd=gcmd)
            if lane is not None:
                # Switching toolhead extruders, this is mainly for setups with multiple extruders
                lane.activate_toolhead_extruder()
        except Exception:
            self.swapping = False
            self._set_transform_tool(self.active_tool)
            if self.has_detection:
                self._update_detected_tool()
                self._adopt_detected_tool()
            raise
        self.swapping = False
        self._track_tool(new_tool, gcmd)

    def _track_tool(self, tool: Optional[AFCExtruder], gcmd: AFCGcmd) -> None:
        """
        Follows a tool change done by a custom macro, so the unit's active tool, offsets and
        fan match the tool the macro mounted.

        :param tool: Tool now mounted, None if the macro docked the tool
        :param gcmd: command context the fan commands are run through
        """
        self._set_active_tool(tool)
        self._set_transform_tool(tool)
        self.fans.transfer_fan(tool, gcmd)

    def _native_swap(self, lane: Optional[AFCLane], gcmd: AFCGcmd, restore_axes: str) -> bool:
        """
        Dock the active tool with its dropoff_gcode and pick up the lane's tool with its
        pickup_gcode. The klipper extruder is activated before the pickup, or after it and the
        sensor check when `activate_after_pickup` is set. Gcode offsets are zeroed while docking
        so macros work in toolhead coordinates. The position is not moved back here, AFC
        restores it after the toolchange.

        Detection is verified once after each template, unless the template already called
        `AFC_VERIFY_TOOL_DETECTED` itself, in which case the backstop check here is skipped.

        :param lane: Lane whose tool to pick up, None to only dock the active tool
        :param gcmd: command context the templates are run through
        :param restore_axes: Axes in the `restore_position` of the templates
        :return bool: True if the swap finished, False if an error was reported
        """
        new_tool = lane.extruder_obj if lane is not None else None
        old_tool = self.active_tool
        if new_tool is old_tool:
            if lane is not None:
                lane.activate_toolhead_extruder()
            return True

        first_tool = cast("AFCExtruder", old_tool or new_tool)
        start = self._start_position(new_tool)
        context: Dict[str, Any] = {
            'dropoff_tool': old_tool.name if old_tool is not None else None,
            'pickup_tool': new_tool.name if new_tool is not None else None,
            'start_position': start,
            'restore_position': self._limit_position({axis: start[axis] for axis in restore_axes},
                                                     self._g92_offsets()),
        }
        state_saved = False
        self.swapping = True
        try:
            self.afc.run_script("SAVE_GCODE_STATE NAME=_afc_toolchange", gcmd=gcmd)
            state_saved = True
            self._run_template(first_tool.before_change_gcode, first_tool, context, gcmd)
            self._set_transform_tool(None)
            self.afc.run_script("SET_GCODE_OFFSET X=0.0 Y=0.0 Z=0.0", gcmd=gcmd)
            if old_tool is not None:
                self.toolhead_detect_ran = False
                self._run_template(old_tool.dropoff_gcode, old_tool, context, gcmd)
                if (self.has_detection
                    and not self.toolhead_detect_ran):
                    self._verify_detected(None)
            self._set_active_tool(new_tool)
            if (lane is not None
                and not self.activate_after_pickup):
                lane.activate_toolhead_extruder()
            self.fans.transfer_fan(new_tool, gcmd)
            if new_tool is not None:
                self.toolhead_detect_ran = False
                self._run_template(new_tool.pickup_gcode, new_tool, context, gcmd)
                if (self.has_detection
                    and not self.toolhead_detect_ran):
                    self._verify_detected(new_tool)

            if new_tool is not None:
                self._restore_position(restore_axes, context['restore_position'], new_tool, gcmd)
                if (lane is not None
                    and self.activate_after_pickup):
                    lane.activate_toolhead_extruder()
                self._run_template(new_tool.after_change_gcode, new_tool, context, gcmd)
            self._set_transform_tool(new_tool)

            self.afc.run_script("RESTORE_GCODE_STATE NAME=_afc_toolchange MOVE=0", gcmd=gcmd)
            self.afc.save_vars()
        except self.printer.command_error as e:
            self._recover_from_swap_error(state_saved, gcmd)
            error_str = f"Tool change failed on {self.name}: {e}"
            self.afc.error.AFC_error(error_str, pause=self.function.in_print(), gcmd=gcmd)
            return False
        finally:
            self.swapping = False
        return True

    def _recover_from_swap_error(self, state_saved: bool, gcmd: AFCGcmd) -> None:
        """
        After a failed swap the mounted tool is only known when detection pins are available.
        Puts that tool and the saved gcode offsets back.

        :param state_saved: True if the gcode state was saved before the failure
        :param gcmd: command context the state restore is run through
        """
        self._set_active_tool(self.detected_tool if self.has_detection else None)
        # Resets the last position too, so it matches the offsets of the tool that is mounted now
        self._set_transform_tool(self.active_tool)
        if state_saved:
            self.afc.run_script("RESTORE_GCODE_STATE NAME=_afc_toolchange MOVE=0", gcmd=gcmd)
        self.afc.save_vars()

    def _start_position(self, tool: Optional[AFCExtruder]) -> Dict[str, float]:
        """
        Current gcode position as toolhead coordinates for `tool`, given to templates as
        `start_position` and `restore_position`.

        :param tool: Tool whose gcode offsets to include, None for no offsets
        :return Dict[str, float]: X, Y and Z position
        """
        status = self.gcode_move.get_status()
        position = status['gcode_position']
        origin = status['homing_origin']
        offsets = ([tool.gcode_x_offset, tool.gcode_y_offset, tool.gcode_z_offset]
                   if tool is not None else [0.0, 0.0, 0.0])
        return {axis: position[i] + origin[i] + offsets[i] for i, axis in enumerate("XYZ")}

    def _run_template(self, template: TemplateWrapper, tool: AFCExtruder,
                      extra_context: Dict[str, Any], gcmd: AFCGcmd) -> None:
        """
        Render a tool gcode template and run it.

        :param template: Template to run
        :param tool: Tool exposed to the template as `tool`
        :param extra_context: Extra template values like `pickup_tool` and `start_position`
        :param gcmd: command context the rendered script is run through
        """
        context = {**self.gcode_macro.create_template_context(),
                   'tool': tool.get_tool_status(),
                   'toolchanger': self.get_status(),
                   **extra_context}
        self.afc.run_script(template.render(context), gcmd=gcmd)

    def _sees_tool(self, tool: AFCExtruder) -> bool:
        """
        Checks the detection pin of a tool.

        :param tool: Tool to look for
        :return bool: True if the pin sees the tool mounted
        """
        return tool.detect_state == DETECT_PRESENT

    def _verify_detected(self, expected: Optional[AFCExtruder]) -> None:
        """
        Waits for moves to finish, then checks that detection agrees with the expected tool.
        Always runs the check, so an explicit `AFC_VERIFY_TOOL_DETECTED` is never skipped.
        Marks `toolhead_detect_ran`, so a native swap's own backstop call can skip itself when a
        dropoff/pickup_gcode template already called this for the current phase.

        :param expected: Tool that should be mounted, None if no tool should be
        """
        self.toolhead_detect_ran = True
        self.afc.toolhead.wait_moves()
        # Wait some more to allow tool sensors to update
        self.reactor.pause(self.reactor.monotonic() + 0.2)
        self._check_detected(expected)
        if expected is None:
            self.logger.debug("Verified no tool is mounted")
        else:
            self.logger.debug(f"Verified tool {expected.name} is mounted")

    def _check_detected(self, expected: Optional[AFCExtruder]) -> None:
        """
        Raises if the detection pins of this unit's tools disagree with the expected tool.

        :param expected: Tool that should be mounted, None if no tool should be
        """
        if expected is None:
            mounted = [tool.name for tool in self._unit_tools()
                       if tool.detect_state == DETECT_PRESENT]
            if mounted:
                error_str = f"Expected tool None but detected {', '.join(mounted)}"
                raise self.printer.command_error(error_str)
        elif self.detected_tool is not expected:
            detected_name = self.detected_tool.name if self.detected_tool is not None else "None"
            error_str = f"Expected tool {expected.name} but detected {detected_name}"
            raise self.printer.command_error(error_str)

    cmd_AFC_VERIFY_TOOL_DETECTED_help = "Check that the expected tool is mounted"
    cmd_AFC_VERIFY_TOOL_DETECTED_options = {
        "EXTRUDER": {"type": "string", "default": ""}
    }
    def cmd_AFC_VERIFY_TOOL_DETECTED(self, gcmd: GCodeCommand) -> None:
        """
        Errors if the tool seen by the detection pins is not the expected one. Does nothing when
        tools have no detection_pin. Dock macros can call this in the middle of a pickup path.
        A passing check is logged as debug, shown in the console when `debug: True` is set.

        `EXTRUDER` - extruder of the expected tool, defaults to the active tool. Use `none` to
        expect that no tool is mounted.

        Usage
        -----
        `AFC_VERIFY_TOOL_DETECTED EXTRUDER=<extruder_name or none>`

        Example
        -----
        ```
        AFC_VERIFY_TOOL_DETECTED EXTRUDER=extruder1
        ```
        """
        if not self.has_detection:
            return
        tool_key = gcmd.get("EXTRUDER", "")
        tool = self.active_tool
        if tool_key.lower() == "none":
            tool = None
        elif tool_key:
            tool = self._find_tool(tool_key)
            if tool is None:
                error_str = f"Key:{tool_key} invalid for EXTRUDER"
                raise gcmd.error(error_str)
        self._verify_detected(tool)

    cmd_AFC_SET_ACTIVE_TOOL_help = "Tell AFC which tool is mounted on the toolhead"
    cmd_AFC_SET_ACTIVE_TOOL_options = {
        "EXTRUDER": {"type": "string", "default": ""}
    }
    def cmd_AFC_SET_ACTIVE_TOOL(self, gcmd: GCodeCommand) -> None:
        """
        Sets the active tool without moving. Use it when AFC lost track of the mounted tool, for
        example after a tool was swapped by hand. With detection pins it must match what they
        see. During a print the print must be paused first.

        `EXTRUDER` - extruder of the mounted tool, `none` when no tool is mounted

        Usage
        -----
        `AFC_SET_ACTIVE_TOOL EXTRUDER=<extruder_name or none>`

        Example
        -----
        ```
        AFC_SET_ACTIVE_TOOL EXTRUDER=extruder1
        ```
        """
        tool_key = gcmd.get("EXTRUDER", "")
        no_tool = tool_key.lower() == "none"
        tool = None
        if not no_tool:
            tool = self._find_tool(tool_key)
        if self.swapping:
            error_str = "Can't set the active tool during a tool change"
            raise gcmd.error(error_str)
        if (self.function.in_print()
            and not self.function.is_paused()):
            error_str = "Pause the print before setting the active tool"
            raise gcmd.error(error_str)
        if (not no_tool
            and (tool is None
                 or tool.tc_unit_obj is not self)):
            error_str = f"Key:{tool_key} invalid for EXTRUDER"
            raise gcmd.error(error_str)
        if (self.has_detection
            and no_tool
            and any(self._sees_tool(other) for other in self._unit_tools())):
            error_str = f"A tool is mounted, the detection pin of {self.name} sees one"
            raise gcmd.error(error_str)
        if (self.has_detection
            and tool is not None
            and not self._sees_tool(tool)):
            error_str = f"{tool.name} is not mounted, the detection pin does not see it"
            raise gcmd.error(error_str)
        # Tools of an ATC have no pin of their own, so its shared pin never conflicts
        others = [other.name for other in self._unit_tools()
                  if other is not tool
                  and other.detect_state == DETECT_PRESENT]
        if (tool is not None
            and others):
            error_str = (f"Can't set {tool.name} as mounted, the detection pins also see "
                         f"{', '.join(others)}")
            raise gcmd.error(error_str)
        self.afc.error.tool_change_failed = False
        if tool is None:
            self._adopt_tool(None)
            self._activate_mounted_tool(None, gcmd)
            self.logger.info(f"{self.name} no tool is mounted")
            self.afc.save_vars()
            return
        self._adopt_tool(tool)
        self._activate_mounted_tool(tool, gcmd)
        self.logger.info(f"{self.name} tool {tool.name} set as mounted")
        self.afc.save_vars()

    cmd_AFC_SET_TOOLHEAD_LED_help = "Turns on leds for toolhead specified by mapping, does not affect status led if status_led_idx variable is provided"
    cmd_AFC_SET_TOOLHEAD_LED_options = {
        "MAP": {"type": "string", "default": "T0"},
        "TURN_ON": {"type": "int", "default": 1}
    }
    def cmd_AFC_SET_TOOLHEAD_LED(self, gcmd: GCodeCommand):
        """
        Macro to set nozzle led in toolhead based on lane/tool mapping. Led config name needs to be
        set to AFC_extruder `led_name` variable. Status led in toolhead will not be affected if `status_led_idx`
        is set in AFC_extruder config. If `nozzle_led_idx` is set in AFC_extruder configuration then just
        those leds will be turned on. If `nozzle_led_idx` is not provided then all LEDs not in defined in
        `status_led_idx` will be turned on.

        `MAP` - is the mapped toolhead to set. ex(T0,T1,etc)

        `TURN_ON` - set to 1 to turn on leds, set to 0 to turn off leds. If not supplied, defaults to 1

        Usage
        -----
        `AFC_SET_TOOLHEAD_LED MAP=<T(n) mapping> TURN_ON=<0/1>`

        Example
        -----
        ```
        AFC_SET_TOOLHEAD_LED MAP=T2 TURN_ON=1
        ```

        """
        mapping = gcmd.get("MAP")
        state = gcmd.get_int("TURN_ON", 1)

        lane_obj = self.afc.function.get_lane_by_map(mapping)
        if lane_obj is None:
            error_string = f"{mapping} mapping not found when trying to set toolhead led"
            self.logger.error(error_string)
            raise gcmd.error(error_string)

        success, error_string = lane_obj.extruder_obj.set_print_leds(state)

        if not success:
            raise gcmd.error(error_string)

def load_config_prefix(config: ConfigWrapper) -> afcUnit:
    """
    Builds the toolchanger unit class matching the `backend` option, `ktc` when it is not set.

    :param config: AFC_Toolchanger config section
    :return afcUnit: Toolchanger unit for the configured backend
    """
    backend = config.get("backend", "ktc").lower()
    if backend == "ktc":
        # Imported here so afc_lib.unit.ktc is only loaded when it is used
        try: from afc_lib.unit.ktc import AfcKtc
        except:
            error_str = ERROR_STR.format(import_lib="afc_lib.unit.ktc",
                                         trace=traceback.format_exc())
            raise error(error_str)
        return AfcKtc(config)

    if backend == "native":
        return AfcToolchanger(config)

    if backend == "atc":
        # Imported here since AfcAtc subclasses AfcToolchanger from this module
        try: from afc_lib.unit.atc.atc import AfcAtc
        except:
            error_str = ERROR_STR.format(import_lib="afc_lib.unit.atc.atc",
                                         trace=traceback.format_exc())
            raise error(error_str)
        return AfcAtc(config)

    error_str = (f"[{config.get_name()}] invalid backend '{backend}', "
                 "valid options: atc, ktc, native")
    raise error(error_str)

def load_config(config: ConfigWrapper):
    return load_config_prefix(config)