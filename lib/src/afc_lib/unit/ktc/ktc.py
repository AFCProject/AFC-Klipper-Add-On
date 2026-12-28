# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.

# Toolchanging code is inspired and based off klipper-toolchanger project https://github.com/viesturz/klipper-toolchanger
# Originally authored by Viesturs Zariņš and licensed under the GNU General Public License v3.0.
#
# Full license text available at: https://www.gnu.org/licenses/gpl-3.0.html

# Toolchanger unit that works with klipper-toolchanger (KTC), used for `[AFC_Toolchanger]` with
# `backend: ktc`, which is the default. Tool changes run KTC's `SELECT_TOOL` and `UNSELECT_TOOL`,
# or the custom macros of an AFC_extruder. This is the toolchanger from before AFC could change
# tools itself, see AFC_Toolchanger.py for `backend: native`.

from __future__ import annotations

import traceback
from configparser import Error as error

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from configfile import ConfigWrapper
    from gcode import GCodeCommand
    from afc_lib.utils import AFCGcmd
    from extras.AFC_lane import AFCLane, MoveDirection, AFCHomingPoints
    from extras.AFC_functions import afcFunction
    from extras.AFC_stepper import AFCExtruderStepper

try: from afc_lib.utils import ERROR_STR
except: raise error("Error when trying to import afc_lib.utils.ERROR_STR\n{trace}".format(
                    trace=traceback.format_exc()))

try: from afc_lib.toolchanger import DETECT_UNAVAILABLE, sort_lanes_by_tool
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


class AfcKtc(afcUnit):
    # AFC does not change tools itself, KTC does
    native_swap = False

    def __init__(self, config: ConfigWrapper) -> None:
        super().__init__(config)
        self.type = config.get("type", "Toolchanger")
        self.logo       = '<span class=success--text>Toolchanger Ready\n</span>'
        self.logo_error = '<span class=error--text>Toolchanger Not Ready</span>\n'
        self.functions: afcFunction = self.printer.load_object(config, 'AFC_functions')

        self.functions.register_commands(self.afc.show_macros, "AFC_SELECT_TOOL",
                                         self.cmd_AFC_SELECT_TOOL, self.cmd_AFC_SELECT_TOOL_help,
                                         self.cmd_AFC_SELECT_TOOL_options )

        self.functions.register_commands(self.afc.show_macros, "AFC_UNSELECT_TOOL",
                                         self.cmd_AFC_UNSELECT_TOOL, self.cmd_AFC_UNSELECT_TOOL_help)

        self.functions.register_commands(self.afc.show_macros, "AFC_SET_TOOLHEAD_LED",
                                         self.cmd_AFC_SET_TOOLHEAD_LED,
                                         self.cmd_AFC_SET_TOOLHEAD_LED_help,
                                         self.cmd_AFC_SET_TOOLHEAD_LED_options)

    def _warn_missing_macros(self) -> None:
        """
        Warns about tools that change tools with a klipper-toolchanger macro that is not defined.
        A tool is fine for a macro when it sets the custom macro that replaces it, or when
        something defines the macro, klipper-toolchanger or a macro of your own.
        """
        handlers = getattr(self.afc.gcode, "ready_gcode_handlers", {})
        for command, option in (("SELECT_TOOL", "custom_tool_swap"),
                                ("UNSELECT_TOOL", "custom_unselect")):
            if command in handlers:
                continue
            names = [lane.extruder_obj.name for lane in self.lanes.values()
                     if not getattr(lane.extruder_obj, option)]
            if names:
                warning = (f"[AFC_Toolchanger {self.name}] uses klipper-toolchanger but "
                           f"{command} is not defined, so changing tools will fail for "
                           f"{', '.join(names)}. Install klipper-toolchanger, define {command}, "
                           f"or set {option} on those tools.")
                self.logger.warning(warning)

    def handle_ready(self) -> None:
        """
        Orders the lanes by tool number, so the first tool, `extruder`, gets T0. Tools must not
        have a detection_pin of their own, klipper-toolchanger does that. Warns when a tool
        change would call a macro that does not exist.
        """
        super().handle_ready()
        self.lanes = sort_lanes_by_tool(self.lanes)
        for lane in self.lanes.values():
            if lane.extruder_obj.detect_state != DETECT_UNAVAILABLE:
                error_str = (f"[AFC_extruder {lane.extruder_obj.name}] has a detection_pin but "
                             f"[AFC_Toolchanger {self.name}] uses klipper-toolchanger. Set the "
                             "detection_pin in the klipper-toolchanger [tool] section instead.")
                raise error(error_str)
        self._warn_missing_macros()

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
        Overriding method from afcUnit

        return: True, 0, AFCMoveWarning.NONE
        """
        return True, 0, AFCMoveWarning.NONE

    def move_to_load(self, lane: AFCLane, dist: float,
                     dir: MoveDirection, use_homing: bool=True,
                     speed_mode: SpeedMode=SpeedMode.LONG, *, gcmd: AFCGcmd
                ) -> tuple[bool, float|int, AFCMoveWarning]:
        """
        Overriding method from afcUnit

        return: True, 0, AFCMoveWarning.NONE
        """
        return True, 0, AFCMoveWarning.NONE

    def load_then_home(self, lane: AFCLane|AFCExtruderStepper, distance: float,
                       assist_active: AssistActive, endstop: AFCHomingPoints, gcmd: AFCGcmd
                    ) -> tuple[bool, float|int, AFCMoveWarning]:
        """
        Overriding method from afcUnit

        return: True, 0, AFCMoveWarning.NONE
        """
        return True, 0, AFCMoveWarning.NONE

    cmd_AFC_SELECT_TOOL_help = "Select specified tool"
    cmd_AFC_SELECT_TOOL_options = {
        "TOOL": {"type": "string", "default": "extruder"}
    }
    def cmd_AFC_SELECT_TOOL(self, gcmd: GCodeCommand):
        """
        Select's tool based off passed in extruder name

        Usage
        -----
        `AFC_SELECT_TOOL TOOL=<extruder_name>`

        Example
        -----
        ```
        AFC_SELECT_TOOL TOOL=extruder1
        ```
        """
        tool_key = gcmd.get("TOOL")
        # First try by dictionary key
        tool = self.afc.tools.get(tool_key)
        # Now try with afc_extruder.name since adding custom AFC_extruder name, tools need to be
        # looked up this way now since the key for tools is extruder name not AFC_extruder name.
        # This way both extruder and e0 should lookup successfully.
        if tool is None:
            for afc_extruder in self.afc.tools.values():
                if afc_extruder.name == tool_key:
                    tool = afc_extruder
                    break

        if tool:
            if tool.tc_lane is not None:
                self.tool_swap(tool.tc_lane, gcmd=gcmd)
            else:
                self.logger.error(f"Tool '{tool_key}' does not have a valid 'tc_lane' attribute.")
        else:
            self.logger.error(f"Key:{tool_key} invalid for TOOL")

    cmd_AFC_UNSELECT_TOOL_help = "Unselects and docks current tool on shuttle"
    def cmd_AFC_UNSELECT_TOOL(self, gcmd: GCodeCommand):
        """
        Unselects current tool loaded in shuttle by calling klipper-toolchanger UNSELECT_TOOL

        Usage
        -----
        `AFC_UNSELECT_TOOL`

        Example
        -----
        ```
        AFC_UNSELECT_TOOL
        ```
        """
        #TODO: Update description text once moved away from KTC
        self._increase_unselect()
        current_extruder = self.afc.function.get_current_extruder_obj()
        self.afc.current_state = State.TOOL_DOCK
        if current_extruder:
            current_extruder.status = State.TOOL_DOCK
        if (current_extruder
            and current_extruder.custom_unselect):
            self.logger.info(f"Running custom unselect: {current_extruder.custom_unselect}")
            self.afc.run_script(f"{current_extruder.custom_unselect}", gcmd=gcmd)
        else:
            self.afc.run_script("UNSELECT_TOOL", gcmd=gcmd)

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


    def tool_swap(self, lane: AFCLane, set_start_time: bool=True, *, gcmd: AFCGcmd) -> bool:
        """
        Perform a tool swap operation for the specified lane.

        This function handles switching the active extruder/toolhead to the one associated with the given lane.
        It saves the current toolhead position, updates internal state, and issues a SELECT_TOOL command
        to switch to the correct extruder. This is primarily used in multi-extruder/toolchanger setups.

        :param lane: The lane object whose extruder/toolhead should be activated.
        :param set_start_time: Set true to set a starting time for afcDeltaTime.
        :param gcmd: command context to run the select/swap macros through, if any

        :return bool: True, KTC reports a failed swap by raising an error
        """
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
        # Save the current position before switching tools and subtract offsets
        for i in range(0, 3):
            self.afc.last_gcode_position[i] -= self.afc.gcode_move.base_position[i]
        # Perform a tool swap by selecting the appropriate extruder based on the lane's extruder object.
        self.afc.afcDeltaTime.log_with_time("Performing tool swap")
        name = lane.extruder_obj.th_extruder_name
        tool_index = 0 if name == "extruder" else int(name.replace("extruder", ""))

        if lane.extruder_obj.custom_tool_swap:
            self.logger.info(f"Running custom select: {lane.extruder_obj.custom_tool_swap}")
            self.afc.run_script(f"{lane.extruder_obj.custom_tool_swap}", gcmd=gcmd)
        else:
            self.afc.run_script('SELECT_TOOL T={}'.format(tool_index), gcmd=gcmd)
        lane.extruder_obj.next_pickup = False

        if current_extruder:
            current_extruder.status = State.IDLE

        # Switching toolhead extruders, this is mainly for setups with multiple extruders
        lane.activate_toolhead_extruder()
        # Need to call again since KTC activate callback happens before switching to new extruder
        # TODO: Take double call out once transitioned away from KTC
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
        # Update the last_gcode_position to reflect the new base position after the tool swap.
        for i in range(0, 3):
            self.afc.last_gcode_position[i] += self.afc.gcode_move.base_position[i]

        self.afc.function.log_toolhead_pos("After toolswap: ")
        if lane.extruder_obj.estats._stats_ready:
            lane.extruder_obj.estats.tool_selected.increase_count()
        return True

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
