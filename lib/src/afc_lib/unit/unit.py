# Armored Turtle Automated Filament Control
#
# Copyright (C) 2024-2026 Armored Turtle
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from __future__ import annotations

import traceback
import re

from configfile import error as config_error
from datetime import datetime, timedelta

from typing import TYPE_CHECKING, Any, Dict, Optional

if TYPE_CHECKING:
    from extras.AFC_lane import afc, AFCLane, AFCMoveWarning
    from extras.AFC_stepper import AFCExtruderStepper
    from extras.AFC_buffer import AFCBuffer
    from extras.AFC_hub import afc_hub
    from extras.AFC_extruder import AFCExtruder
    from gcode import GCodeCommand
    from afc_lib.toolchanger import AfcZProbe
    from afc_lib.utils import AFCGcmd
    from configfile import ConfigWrapper

try: from afc_lib.utils import ERROR_STR, get_led_color, section_in_config
except:
    trace=traceback.format_exc()
    err_str = f"Error when trying to import afc_lib.utils\n{trace}"
    raise config_error(err_str)

try: from afc_lib.prompt import AFCprompt
except: raise config_error(
    ERROR_STR.format(import_lib="afc_lib.prompt", trace=traceback.format_exc()))

try: from extras.AFC_lane import SpeedMode, AssistActive, AFCHomingPoints, MoveDirection
except:
    err_str = ERROR_STR.format(import_lib="AFC_lane", trace=traceback.format_exc())
    raise config_error(err_str)

# Common message to be used when and displayed when lanes need to be ejected to calibrate dist_hub
CALI_WARN = "The following lanes ({lanes}) have already been calibrated, if you continue "
CALI_WARN += "with calibration then the filament for selected lanes will be ejected. "
CALI_WARN += "Once filament is reinserted, then lanes will be calibrated.\n"

SENSORLESS_UNITS = ["OpenAMS"]

class afcUnit:
    HOMING_DELTA = 300  # Delta for which to warn if homing move delta is not within this amount from
                        # command move distance.
    # True for units that save the mounted tool to the vars file and restore it during PREP
    persist_active_tool: bool = False
    # True for toolchanger units where AFC docks and picks up the tools itself
    native_swap: bool = False
    # Probe that measures the Z offsets of the tools, only toolchanger units can have one
    z_probe: Optional[AfcZProbe] = None
    def __init__(self, config: ConfigWrapper) -> None:
        self.printer        = config.get_printer()
        self.gcode          = self.printer.load_object(config, 'gcode')
        self.printer.register_event_handler("klippy:connect", self.handle_connect)
        self.printer.register_event_handler("klippy:ready", self.handle_ready)
        self.printer.register_event_handler("afc:moonraker_connect", self.handle_moonraker_connect)
        self.afc: afc       = self.printer.load_object(config, 'AFC')
        self.reactor        = self.printer.get_reactor()
        self.function       = self.afc.function
        self.logger         = self.afc.logger
        self.type           = ""

        self.lanes: Dict[str, AFCLane] = {}
        self._eject_to_calibrate = False

        # Objects
        self.buffer_obj: Optional[AFCBuffer] = None
        self.hub_obj: Optional[afc_hub]       = None
        self.extruder_obj: Optional[AFCExtruder] = None
        self.drive_stepper_obj: Optional[AFCExtruderStepper] = None
        self.selector_stepper_obj: Optional[AFCExtruderStepper] = None
        self.stepperless_drive: bool = False

        # Config get section
        self.full_name                   = config.get_name().split()
        self.name                        = self.full_name[-1]
        self.screen_mac                  = config.get('screen_mac', None)
        self.hub                         = config.get("hub", None)                                           # Hub name(AFC_hub) that belongs to this unit, can be overridden in AFC_stepper section
        self.extruder                    = config.get("extruder", None)                                      # Extruder name(AFC_extruder) that belongs to this unit, can be overridden in AFC_stepper section
        self.buffer_name                 = config.get('buffer', None)                                        # Buffer name(AFC_buffer) that belongs to this unit, can be overridden in AFC_stepper section

        self.remember_spool              = config.getboolean('remember_spool', False)                        # Turns on/off ability to remember last ejected spool values for all lanes in this unit, can be overridden in AFC_stepper section
        # LED SETTINGS
        # All variables use: (R,G,B,W) 0 = off, 1 = full brightness. Setting value here overrides values set in AFC.cfg file
        self.led_fault                   = get_led_color(config, 'led_fault', self.afc.led_fault)                       # LED color to set when faults occur in lane
        self.led_ready                   = get_led_color(config, 'led_ready', self.afc.led_ready)                       # LED color to set when lane is ready
        self.led_not_ready               = get_led_color(config, 'led_not_ready', self.afc.led_not_ready)               # LED color to set when lane not ready
        self.led_loading                 = get_led_color(config, 'led_loading', self.afc.led_loading)                   # LED color to set when lane is loading
        self.led_prep_loaded             = get_led_color(config, 'led_loading', self.afc.led_loading)                   # LED color to set when lane is loaded
        self.led_unloading               = get_led_color(config, 'led_unloading', self.afc.led_unloading)               # LED color to set when lane is unloading
        self.led_tool_loaded             = get_led_color(config, 'led_tool_loaded', self.afc.led_tool_loaded)           # LED color to set when lane is loaded into tool
        self.led_tool_loaded_idle        = get_led_color(config, 'led_tool_loaded_idle', self.afc.led_tool_loaded_idle) # LED color to set when lane is loaded into tool and idle
        self.led_tool_unloaded           = get_led_color(config, 'led_tool_unloaded', self.afc.led_tool_unloaded)       # LED color to set when lanes extruder is unloaded
        self.led_spool_illum             = get_led_color(config, 'led_spool_illuminate', self.afc.led_spool_illum)      # LED color to illuminate under spool
        self.led_logo_index              = config.get('led_logo_index', None)                                # LED Logo index
        self.led_logo_color              = self.afc.function.HexConvert(get_led_color(config, 'led_logo_color', '0,0,0,0'))# Default logo color when nothing is loaded
        self.led_logo_loading            = self.afc.function.HexConvert(get_led_color(config, 'led_logo_loading', self.led_loading ))

        self.led_use_filament_color:bool  = config.getboolean('led_use_filament_color', self.afc.led_use_filament_color)  # When True, uses filament color from color field for lane LEDs instead of configured LED colors

        self.long_moves_speed            = config.getfloat("long_moves_speed", self.afc.long_moves_speed)   # Speed in mm/s to move filament when doing long moves. Setting value here overrides values set in AFC.cfg file
        self.long_moves_accel            = config.getfloat("long_moves_accel", self.afc.long_moves_accel)   # Acceleration in mm/s squared when doing long moves. Setting value here overrides values set in AFC.cfg file
        self.short_moves_speed           = config.getfloat("short_moves_speed", self.afc.short_moves_speed) # Speed in mm/s to move filament when doing short moves. Setting value here overrides values set in AFC.cfg file
        self.short_moves_accel           = config.getfloat("short_moves_accel", self.afc.short_moves_accel) # Acceleration in mm/s squared when doing short moves. Setting value here overrides values set in AFC.cfg file
        self.short_move_dis              = config.getfloat("short_move_dis", self.afc.short_move_dis)       # Move distance in mm for failsafe moves. Setting value here overrides values set in AFC.cfg file
        self.max_move_dis                = config.getfloat("max_move_dis", self.afc.max_move_dis)            # Maximum distance to move filament. AFC breaks filament moves over this number into multiple moves. Useful to lower this number if running into timer too close errors when doing long filament moves. Setting value here overrides values set in AFC.cfg file
        self.homing_overshoot            = config.getfloat("homing_overshoot", 50)                           # Amount to add to homing distance so that distance is long enough to actually hit endstop
        self.homing_delta                = config.getfloat("homing_delta", self.HOMING_DELTA)                # Delta for which to warn if homing move delta is not within this amount from command move distance.
        self.load_then_home_var          = config.getboolean("load_then_home", self.afc.load_then_home_var)
        self.load_undershoot             = config.getfloat("load_undershoot", self.afc.load_undershoot)
        self.debug                       = config.getboolean("debug",            False)                      # Turns on/off debug messages to console
        self.rev_long_moves_speed_factor = config.getfloat("rev_long_moves_speed_factor", self.afc.rev_long_moves_speed_factor)
        self.extruder_clear_dis          = config.getfloat("extruder_clear_dis", 50)                        # Amount to move to clear extruder gears when ejecting filament
        self.enable_buffer_tool_check    = config.getboolean("enable_buffer_tool_check", False)
        self.tool_max_unload_attempts    = config.getint('tool_max_unload_attempts', self.afc.tool_max_unload_attempts, minval=0) # Max number of attempts to unload filament from toolhead when using buffer as ramming sensor

        # Espooler defines
        # Time in seconds to wait between breaking n20 motors(nSleep/FWD/RWD all 1) and then releasing the break to allow coasting. Setting value here overrides values set in AFC.cfg file
        self.n20_break_delay_time   = config.getfloat("n20_break_delay_time",   self.afc.n20_break_delay_time)
        # Setting to True enables espooler assist while printing
        self.enable_assist          = config.getboolean("enable_assist",        self.afc.enable_assist)
        # Weight spool has to be below to activate print assist
        self.enable_assist_weight   = config.getfloat("enable_assist_weight",   self.afc.enable_assist_weight)
        # Number of seconds to wait before checking filament movement for espooler assist
        self.timer_delay            = config.getfloat("timer_delay",            5)
        # Setting to True enables full speed espoolers for kick_start_time amount
        self.enable_kick_start      = config.getboolean("enable_kick_start",    True)
        self.spool_ratio            = config.getfloat("spool_ratio",2) #gear ratio for printed gearbox between N20 and spooler wheels
        self.full_weight            = config.getfloat("full_weight",1000)           # full weight of filament spool (no counting spool itself)
        self.espool_rot_dist        = config.getfloat("espool_rot_dist",132.9)

        # Time in seconds to enable spooler at full speed to help with getting the spool to spin
        self.kick_start_time        = config.getfloat("kick_start_time",        0.070)
        # Delta amount in mm from last move to trigger assist
        self.delta_movement         = config.getfloat("delta_movement",         150)
        # Scaling factor for the following variables: kick_start_time, spool_outer_diameter, delta_movement
        self.scaling                = config.getfloat("spoolrate",              1.0)

        # If True, the unload retract is assisted to prevent loose windings, especially on full spools. This can prevent loops from slipping off the spool. Setting value here overrides values set in AFC.cfg file
        self.assisted_unload    = config.getboolean("assisted_unload", self.afc.assisted_unload)
        # When True AFC will unload lane and then pause when runout is triggered and spool to swap to is not set(infinite spool). Setting value here overrides values set in AFC.cfg file
        self.unload_on_runout   = config.getboolean("unload_on_runout", self.afc.unload_on_runout)
        # When True, the print uses up the tail of an empty spool before changing lanes or pausing, without unloading the empty one. Setting value here overrides values set in AFC.cfg file
        self.finish_tail_on_runout = config.getboolean("finish_tail_on_runout", self.afc.finish_tail_on_runout)
        # Filament in mm left in the path when a spool runs out. Ends the tail when there is no toolhead sensor. 0 uses dist_hub plus the hub's afc_bowden_length, or dist_hub for a direct hub. Setting value here overrides values set in AFC.cfg file
        self.tail_size          = config.getfloat("tail_size", self.afc.tail_size, minval=0)

        # When True and a tool change comes while the tail of an empty spool is still in the path, AFC purges the rest of it. Set False to pull the tail out by hand instead. Setting value here overrides values set in AFC.cfg file
        self.purge_tail         = config.getboolean("purge_tail", self.afc.purge_tail)

        # TD-1 variables
        self.td1_when_loaded    = config.getboolean("capture_td1_when_loaded", self.afc.td1_when_loaded)
        self.td1_device_id      = config.get("td1_device_id", None)

        self.post_prep_macro    = config.get("post_prep_macro", "AFC_POST_PREP")  # Macro to call after loading filament during prep callback

    def __str__(self):
        return self.name

    def _check_and_errorout(
            self, check_obj: Any, config_name: str, variable_name:str) -> tuple[bool, str]:
        """
        Helper method for checking if object was loaded correctly for specific variable

        :param check_obj: Object to check if it's None
        :param config_name: Config name to add into error string
        :param variable_name: Variable name in config that caused error

        :return tuple: Returns True of object is None and string is a common error string with
                       config name, variable name and full name of current unit to aid in easily
                       fixing a config issue.
        """
        error_string = f"Error: [{config_name}] config not found for {variable_name} in "\
                       f"{self.full_name} config section. Please make sure [{config_name}] " \
                       "section exists in your config.\n"
        if check_obj is None:
            return True, error_string
        return False, ""


    def _lookup_objects(self, config: ConfigWrapper) -> None:
        """
        Helper method for looking up drive and selector stepper config sections in config file
        and loading their respective object. If config is not found and error is raised. This should
        only be called if Unit relies on drive stepper and selector steppers.

        :param config: Config object to search for config sections
        """
        error_string = ""
        error_bool   = False
        config_name = f'AFC_stepper {self.drive_stepper}'
        if section_in_config(config, config_name):
            self.drive_stepper_obj  = self.printer.load_object(config, config_name, None)
        error, rtn_str = self._check_and_errorout(self.drive_stepper_obj, config_name,
                                                  "drive_stepper")
        error_string += rtn_str
        error_bool |= error

        config_name = f'AFC_stepper {self.selector_stepper}'
        if section_in_config(config, config_name):
            self.selector_stepper_obj = self.printer.load_object(config, config_name, None)

        error, rtn_str = self._check_and_errorout(self.selector_stepper_obj, config_name,
                                                  "selector_stepper")
        error_string += rtn_str
        error_bool |= error
        if error_bool:
            raise config_error(error_string)

    def handle_connect(self):
        """
        Handles klippy:connect event, and does error checking to make sure users have hub/extruder/buffers sections if these variables are defined at the unit level
        """
        self.afc = self.printer.lookup_object('AFC')
        self.afc.units[self.name] = self

        # Error checking for hub
        # TODO: once supported add check if users is not using a hub
        if self.hub is not None:
            try:
                self.hub_obj = self.printer.lookup_object("AFC_hub {}".format(self.hub))
            except:
                error_string = 'Error: No config found for hub: {hub} in [AFC_{unit_type} {unit_name}]. Please make sure [AFC_hub {hub}] section exists in your config'.format(
                hub=self.hub, unit_type=self.type.replace("_", ""), unit_name=self.name )
                raise config_error(error_string)

        # Error checking for extruder
        if self.extruder is not None:
            try:
                self.extruder_obj = self.printer.lookup_object("AFC_extruder {}".format(self.extruder))
            except:
                error_string = 'Error: No config found for extruder: {extruder} in [AFC_{unit_type} {unit_name}]. Please make sure [AFC_extruder {extruder}] section exists in your config'.format(
                    extruder=self.extruder, unit_type=self.type.replace("_", ""), unit_name=self.name )
                raise config_error(error_string)

        # Error checking for buffer
        if self.buffer_name is not None:
            try:
                self.buffer_obj = self.printer.lookup_object('AFC_buffer {}'.format(self.buffer_name))
            except:
                error_string = 'Error: No config found for buffer: {buffer} in [AFC_{unit_type} {unit_name}]. Please make sure [AFC_buffer {buffer}] section exists in your config'.format(
                    buffer=self.buffer_name, unit_type=self.type.replace("_", ""), unit_name=self.name )
                raise config_error(error_string)

        # Send out event so lanes can store units object
        self.printer.send_event("AFC_unit_{}:connect".format(self.name), self)

        self.gcode.register_mux_command('UNIT_CALIBRATION', "UNIT", self.name, self.cmd_UNIT_CALIBRATION, desc=self.cmd_UNIT_CALIBRATION_help)
        self.gcode.register_mux_command('UNIT_LANE_CALIBRATION', "UNIT", self.name, self.cmd_UNIT_LANE_CALIBRATION, desc=self.cmd_UNIT_LANE_CALIBRATION_help)
        self.gcode.register_mux_command('UNIT_BOW_CALIBRATION', "UNIT", self.name, self.cmd_UNIT_BOW_CALIBRATION, desc=self.cmd_UNIT_BOW_CALIBRATION_help)

    def handle_ready(self):
        """
        Handles klippy:ready event, sorts lanes so they they will show up in the correct
        natural order.
        """
        sorted_lanes = dict(sorted(
            self.lanes.items(),
            key=lambda x: int(m.group()) if (m := re.search(r"\d+", x[0])) else 9999
        ))
        self.lanes = sorted_lanes

    def mounted_tool_name(self) -> Optional[str]:
        """
        Name of the tool mounted on the toolhead, saved to the vars file for units that set
        `persist_active_tool`.

        :return Optional[str]: Name of the mounted tool, None when no tool is mounted
        """
        return None

    def restore_mounted_tool(self, saved_name: Optional[str]) -> None:
        """
        Makes the tool saved to the vars file the mounted one again. Does nothing for units that
        can tell the mounted tool from their hardware.

        :param saved_name: Name of the tool saved as mounted, None if none was saved
        """

    def refuse_during_calibration(self, gcmd: AFCGcmd) -> bool:
        """
        Reports an error while a calibration of the unit has the toolhead in a dock.

        :param gcmd: command context the error is reported through
        :return bool: True if the toolhead must not be moved, never without docks
        """
        return False

    def handle_moonraker_connect(self):
        """
        Registers macros commands after moonrakers connection has been established so that endpoint can be queried successfully
        to check if TD-1 is defined in users moonrakers.conf file.
        """
        if self.afc.td1_defined:
            self.gcode.register_mux_command('AFC_UNIT_TD_ONE_CALIBRATION', "UNIT", self.name, self.cmd_AFC_UNIT_TD_ONE_CALIBRATION, desc=self.cmd_AFC_UNIT_TD_ONE_CALIBRATION_help)

    def get_status(self, eventtime=None):
        response = {}
        response['lanes'] = [lane.name for lane in self.lanes.values()]
        response["extruders"]=[]
        response["hubs"] = []
        response["buffers"] = []

        for lane in self.lanes.values():
            if lane.hub is not None and not lane.is_direct_hub() and lane.hub not in response["hubs"]: response["hubs"].append(lane.hub)
            if lane.afc_extruder_name is not None and lane.afc_extruder_name not in response["extruders"]: response["extruders"].append(lane.afc_extruder_name)
            if lane.buffer_name is not None and lane.buffer_name not in response["buffers"]: response["buffers"].append(lane.buffer_name)

        return response

    cmd_UNIT_CALIBRATION_help = 'open prompt to calibrate the dist hub for lanes in selected unit'
    def cmd_UNIT_CALIBRATION(self, gcmd):
        """
        Open a prompt to calibrate either the distance between the extruder and the hub or the Bowden length
        for the selected unit. Provides buttons for lane calibration, Bowden length calibration, and a back option.

        Usage
        -----
        `UNIT_CALIBRATION UNIT=<unit>`

        Example
        -----
        ```
        UNIT_CALIBRATION UNIT=Turtle_1
        ```
        """
        if len(self.lanes) == 0:
            self.logger.warning(f"No lanes to calibrate for {self.name}")
            return

        prompt = AFCprompt(gcmd, self.logger)
        buttons = []
        title = '{} Calibration'.format(self.name)
        text = 'Select to calibrate the distance from extruder to hub or bowden length'
        # Selection buttons
        buttons.append(("Calibrate Lanes", "UNIT_LANE_CALIBRATION UNIT={}".format(self.name), "primary"))

        direct_hubs = any( lane.is_direct_dist() for lane in self.lanes.values())
        lanes_loaded = any( (lane.load_state and not getattr(lane.hub_obj, "use_dist_hub", False)) and not lane.is_direct_hub() for lane in self.lanes.values())
        any_lane_has_td1_ids = any( lane.td1_device_id is not None for lane in self.lanes.values())

        if not direct_hubs or lanes_loaded:
            buttons.append(("Calibrate afc_bowden_length", "UNIT_BOW_CALIBRATION UNIT={}".format(self.name), "secondary"))

        # Add button for TD-1 calibration if user has one connected and defined
        if self.afc.td1_defined and any_lane_has_td1_ids:
            buttons.append(("Calibrate TD-1 Length", "AFC_UNIT_TD_ONE_CALIBRATION UNIT={}".format(self.name), "primary"))

        # Button back to previous step
        back = [('Back to unit selection', 'AFC_CALIBRATION', 'info')]

        prompt.create_custom_p(title, text, buttons, True, None, back)

    cmd_UNIT_LANE_CALIBRATION_help = 'open prompt to calibrate the length from extruder to hub'
    def cmd_UNIT_LANE_CALIBRATION(self, gcmd):
        """
        Open a prompt to calibrate the extruder-to-hub distance for each lane in the selected unit. Creates buttons
        for each lane, grouped in sets of two, and allows calibration for all lanes or individual lanes.

        Usage
        -----
        `UNIT_LANE_CALIBRATION UNIT=<unit>`

        Example
        -----
        ```
        UNIT_LANE_CALIBRATION UNIT=Turtle_1
        ```
        """
        prompt = AFCprompt(gcmd, self.logger)
        buttons = []
        group_buttons = []
        index = 0
        title = '{} Lane Calibration'.format(self.name)

        text = ""
        # Check to see if lanes that need to be ejected have already been calibrated and add
        # message so user knows which lanes will be ejected and then calibrated on next filament
        # load.
        lanes = self.get_calibrated_lanes()
        if lanes is not None:
            lanes = ", ".join(lanes)
            text = CALI_WARN.format(lanes=lanes)
        text += ('Select a loaded lane from {} to calibrate length from extruder to hub. '
                 'Config option: dist_hub').format(self.name)

        # Create buttons for each lane and group every 4 lanes together
        for lane in self.lanes.values():
            if (self.lane_ready_for_lane_calibration(lane)
                and not lane.tool_loaded):
                button_label = "{}".format(lane)
                button_command = self.lane_calibration_command(lane)
                button_style = "primary" if index % 2 == 0 else "secondary"
                group_buttons.append((button_label, button_command, button_style))

                # Add group to buttons list after every 4 lanes
                if (index + 1) % 2 == 0 or index == len(self.lanes) - 1:
                    buttons.append(list(group_buttons))
                    group_buttons = []
                index += 1

        if group_buttons:
            buttons.append(list(group_buttons))

        total_buttons = sum(len(group) for group in buttons)
        if total_buttons > 1:
            all_lanes = [('All lanes', self.lane_calibration_all_command(), 'default')]
        else:
            all_lanes = None
        if total_buttons == 0:
            text = 'No lanes are loaded, please load before calibration'

        # 'Back' button
        back = [('Back', 'UNIT_CALIBRATION UNIT={}'.format(self.name), 'info')]

        prompt.create_custom_p(title, text, all_lanes,
                               True, buttons, back)

    cmd_UNIT_BOW_CALIBRATION_help = 'open prompt to calibrate the afc_bowden_length from a lane in the unit'
    def cmd_UNIT_BOW_CALIBRATION(self, gcmd):
        """
        Open a prompt to calibrate the Bowden length for a specific lane in the selected unit. Provides buttons
        for each lane, with a note to only calibrate one lane per unit.

        Usage
        -----
        `UNIT_BOW_CALIBRATION UNIT=<unit>`

        Example
        -----
        ```
        UNIT_BOW_CALIBRATION UNIT=Turtle_1
        ```
        """
        prompt = AFCprompt(gcmd, self.logger)
        buttons = []
        group_buttons = []
        index = 0
        title = 'Bowden Calibration {}'.format(self.name)
        text = ('Select a loaded lane from {} to measure Bowden length. '
                'ONLY CALIBRATE BOWDEN USING 1 LANE PER UNIT/hub.'
                'Config option: afc_bowden_length').format(self.name)

        for lane in self.lanes.values():
            if (lane.load_state
                and not lane.is_direct_hub()
                and not getattr(lane.hub_obj, "use_dist_hub", False)):
                # Create a button for each lane
                button_label = "{}".format(lane)
                button_command = "CALIBRATE_AFC BOWDEN={}".format(lane)
                button_style = "primary" if index % 2 == 0 else "secondary"
                group_buttons.append((button_label, button_command, button_style))

                # Add group to buttons list after every 4 lanes
                if (index + 1) % 2 == 0 or index == len(self.lanes) - 1:
                    buttons.append(list(group_buttons))
                    group_buttons = []
                index += 1

        if group_buttons:
            buttons.append(list(group_buttons))

        total_buttons = sum(len(group) for group in buttons)
        if total_buttons == 0:
            text = 'No lanes are loaded, please load before calibration'

        back = [('Back', 'UNIT_CALIBRATION UNIT={}'.format(self.name), 'info')]

        prompt.create_custom_p(title, text, None,
                               True, buttons, back)

    cmd_AFC_UNIT_TD_ONE_CALIBRATION_help = 'open prompt to calibrate the td1_bowden_length from a lane in the unit'
    def cmd_AFC_UNIT_TD_ONE_CALIBRATION(self, gcmd):
        """
        Open a prompt to calibrate the Bowden length to a TD-1 device for a specific lane in the selected unit. Provides buttons
        for each lane, with a note to only calibrate one lane per unit.

        Usage
        -----
        `AFC_UNIT_TD_ONE_CALIBRATION UNIT=<unit>`

        Example
        -----
        ```
        AFC_UNIT_TD_ONE_CALIBRATION UNIT=Turtle_1
        ```
        """
        prompt = AFCprompt(gcmd, self.logger)
        buttons = []
        group_buttons = []
        index = 0
        title = 'TD-1 Bowden Calibration {}'.format(self.name)
        text = ('Select a loaded lane from {} to measure Bowden length to your TD-1 Device. '
                'ONLY CALIBRATE BOWDEN USING 1 LANE PER UNIT/hub. '
                'WARNING: This could take some time to complete. '
                'Config option: td1_bowden_length').format(self.name)

        for lane in self.lanes.values():
            if (lane.td1_device_id
                and lane.load_state):
                # Create a button for each lane
                button_label = "{}".format(lane)
                button_command = "CALIBRATE_AFC TD1={} DISTANCE=50".format(lane)
                button_style = "primary" if index % 2 == 0 else "secondary"
                group_buttons.append((button_label, button_command, button_style))

                # Add group to buttons list after every 4 lanes
                if (index + 1) % 2 == 0 or index == len(self.lanes) - 1:
                    buttons.append(list(group_buttons))
                    group_buttons = []
                index += 1

        if group_buttons:
            buttons.append(list(group_buttons))

        total_buttons = sum(len(group) for group in buttons)
        if total_buttons == 0:
            text = 'No lanes are loaded, please load before calibration'

        back = [('Back', 'UNIT_CALIBRATION UNIT={}'.format(self.name), 'info')]

        prompt.create_custom_p(title, text, None,
                               True, buttons, back)

    def set_logo_color(self, color: Optional[str]=None) -> None:
        """
        Common function for setting a units logo led's

        :param color: Color to set logo led's, can be hex value or comma seperated list
        """
        if color is not None and color:
            led_color = self.afc.function.HexToLedString(color.replace("#", ""))
            self.afc.function.afc_led( led_color, self.led_logo_index )

    def _stop_led_effects(self , targets: Optional[list[str]]=None, *, gcmd: AFCGcmd) -> None:
        """
        Iterates through active led effects that were successfully applied by AFC and disables
        them. When targets is supplied, only effects whose prefix matches a target name are
        stopped.

        :param targets: List of names(lane or extruder) to stop
        :param gcmd: command context the macro is run through, if any
        """
        remaining = []
        for effect in self.afc.active_led_effects:
            if (targets is not None
                and not any(effect.startswith(f"{t}_") for t in targets)):
                remaining.append(effect)
                continue
            try:
                script = f'SET_LED_EFFECT EFFECT={effect} STOP=1'
                self.afc.run_script(script, gcmd=gcmd)
            except Exception:
                pass

        self.afc.active_led_effects = remaining

    def _call_led_effect(self, name: str, effect_suffix: str, gcmd: AFCGcmd) -> None:
        """
        Common method of calling SET_LED_EFFECT with effect name, method constructs effect name as
        <name>_<effect_suffix>, only called if the correct led_effects object exists.

        :param name: Prefix name to add to effect_suffix, eg. lane/extruder name
        :param effect_suffix: Effect name to apply, eg. loading, unloading, etc.
        :param gcmd: command context the macro is run through, if any
        """
        try:
            effect_name = f"{name}_{effect_suffix}"
            if f"led_effect {effect_name}" in self.printer.objects:
                self.afc.run_script(f"SET_LED_EFFECT EFFECT={effect_name}", gcmd=gcmd)
                self.afc.active_led_effects.append(effect_name)
        except Exception:
            pass

    def _trigger_led_state(self, lane: Optional[AFCLane]=None,
                           extruder: Optional[AFCExtruder]=None,
                           static_color: Optional[str]=None,
                           extruder_static_color: Optional[str]=None,
                           effect_suffix: Optional[str]=None, *, gcmd: AFCGcmd) -> None:
        """
        Method to apply led effects to lane or extruder leds, gcode is only called if
        `led_effect <lane_name/extruder_name>_<effect_suffix>` is found in printer objects

        :param lane: AFCLane to apply led effect to
        :param extruder: AFCExtruder to apply led effect to
        :param static_color: Color to always apply to led
        :param extruder_static_color: Extruder color to apply to extruder led, if `extruder` is
            passed in a this is not set, then extruder led defaults to `static_color` variable
        :param effect_suffix: Suffix to add to lane/extruder name for when calling SET_LED_EFFECT macro
        :param gcmd: command context the macro is run through, if any
        """
        if (lane is None
            and extruder is None):
            return
        names_to_stop = []
        if lane is not None:
            names_to_stop.append(lane.name)
        if extruder is not None:
            names_to_stop.append(extruder.name)

        # Clear running effects started by AFC
        self._stop_led_effects(names_to_stop, gcmd=gcmd)

        # Always apply the standard AFC static color first
        if static_color is not None:
            if lane is not None:
                self.afc.function.afc_led(static_color, lane.led_index)
            if extruder is not None:
                color = extruder_static_color if extruder_static_color is not None else static_color
                extruder.set_status_led(color)

        # If an animation is requested, try to overlay it
        if effect_suffix:
            if lane is not None:
                self._call_led_effect(lane.name, effect_suffix, gcmd=gcmd)

            if extruder is not None:
                self._call_led_effect(extruder.name, effect_suffix, gcmd=gcmd)

    def _get_lane_color(self, lane: AFCLane, fallback: str) -> str:
        """
        Use filament color if available, otherwise use the default LED color.
        When a spool has a color set (via SET_COLOR or SET_SPOOL_ID) and
        use_filament_color is enabled, that color is used for the lane LED.
        Otherwise falls back to the configured state color (led_ready,
        led_tool_loaded, etc.).

        :param lane: Lane object to get color for
        :param fallback: Default LED color to use if no filament color is set
        :return: LED color value (list of floats or config color string)
        """
        if lane.led_use_filament_color and lane.color:
            # TODO: add ability to display TD color instead of users inputted color
            hex_str = lane.color.replace("#", "").strip().upper()
            if len(hex_str) in (6, 8) and all(c in "0123456789ABCDEF" for c in hex_str):
                return self.afc.function.HexToLedString(hex_str)
        return fallback

    def _check_led_state(self, lane: AFCLane, state: str) -> bool:
        """
        Checks if led state is already set for specified lane. If the pass in state is not set, then
        lanes `current_led_state` is set to the passed in state.

        :param lane: AFCLane to check state against
        :param state: Led state to compare and change internal variable to
        :return bool: Return false if current led state matches passed in state. Returns True if
            led state does not match passed in state.
        """
        if lane.current_led_state == state:
            return False
        else:
            lane.current_led_state = state
            return True

    def lane_not_ready(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        Common function for setting a lanes led when a lane is not ready, aka filament not loaded
        into a lane (prep and load both False). If a lane has an illumination led defined, its turned
        off with this call.

        :param lane: Lane object to set led
        :param gcmd: command context the led macro is run through, if any
        """
        if not self._check_led_state(lane, "not_ready"): return
        self._trigger_led_state(lane, static_color=lane.led_not_ready, effect_suffix="not_ready",
                                gcmd=gcmd)
        if lane.led_spool_index is not None:
            self.afc.function.afc_led(self.afc.led_off, lane.led_spool_index)

    def lane_loaded(self, lane: AFCLane, force: bool=False, *, gcmd: AFCGcmd) -> None:
        """
        Common function for setting a lanes led when lane is loaded, normally this is called when
        filament in lane is staged behind hub. If a lane has an illumination led defined, its turned
        on with this call.

        :param lane: Lane object to set led
        :param force: Set True to re-apply the led even when the state is unchanged, used when
            only the filament color changed
        :param gcmd: command context the led macro is run through, if any
        """
        if not self._check_led_state(lane, "loaded") and not force: return
        color = self._get_lane_color(lane, lane.led_ready)
        self._trigger_led_state(lane, static_color=color, effect_suffix="loaded", gcmd=gcmd)
        # TODO: double check quattrobox led sets
        if lane.led_spool_index is not None:
            self.afc.function.afc_led(lane.led_spool_illum, lane.led_spool_index)

    def lane_unloading(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        Common function for setting a lanes led when lane is unloading, this can be called when
        unloading from toolhead and when ejecting a lane.

        :param lane: Lane object to set led
        :param gcmd: command context the led macro is run through, if any
        """
        if not self._check_led_state(lane, "unloading"): return
        self._trigger_led_state(lane, static_color=lane.led_unloading, effect_suffix="unloading",
                                gcmd=gcmd)

    def stop_feed_assist(self, lane: AFCLane) -> None:
        """
        Stops feed assist for a lane. No-op by default; override on units
        that have their own feed assist to stop it.

        :param lane: Lane whose feed assist to stop.
        """
        pass

    def lane_unloaded(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        Common function for setting a lanes led when lane is unloaded but prep state is still True

        :param lane: Lane object to set led
        :param gcmd: command context the led macro is run through, if any
        """
        if not self._check_led_state(lane, "unloaded"): return
        self._trigger_led_state(lane, static_color=lane.led_not_ready, effect_suffix="unloaded",
                                gcmd=gcmd)

    def finish_unload(self, lane: AFCLane) -> None:
        """
        AFC calls this after every unload_sequence exit, success, failure, or a
        custom_unload_cmd/heating-error path that bypasses unit_unload_lane, so a
        unit can release any state it set up in lane_unloading/prepare_unload.
        No-op here; override for units that need guaranteed cleanup.

        :param lane: Lane that finished (or aborted) an unload.
        """

    def lane_loading(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        Common function for setting a lanes led when lane is loading, this can be called when
        loading to toolhead or when loading spool into lane.

        :param lane: Lane object to set led
        :param gcmd: command context the led macro is run through, if any
        """
        if not self._check_led_state(lane, "loading"): return
        self._trigger_led_state(lane, static_color=lane.led_loading, effect_suffix="loading",
                                gcmd=gcmd)

    def lane_tool_loaded_gears(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        Common function for setting a lanes led when lane is loaded before the toolhead gears

        :param lane: Lane object to set led
        :param gcmd: command context the led macro is run through, if any
        """
        if not self._check_led_state(lane, "tool_loaded_gears"): return
        self._trigger_led_state(lane, lane.extruder_obj, effect_suffix="tool_loaded_gears",
                                gcmd=gcmd)

    def lane_tool_loaded(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        Common function for setting a lanes led when lane is tool loaded,
        also sets toolheads led status color

        :param lane: Lane object to set led
        :param gcmd: command context the led macro is run through, if any
        """
        if not self._check_led_state(lane, "tool_loaded"): return
        self._trigger_led_state(lane, lane.extruder_obj, static_color=lane.led_tool_loaded,
                                effect_suffix="tool_loaded", gcmd=gcmd)

    def lane_tool_unloaded(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        Common function for setting a lanes led when lane is tool unloaded,
        also sets toolheads led status color

        :param lane: Lane object to set led
        :param gcmd: command context the led macro is run through, if any
        """
        if not self._check_led_state(lane, "tool_unloaded"): return
        color = self._get_lane_color(lane, lane.led_ready)
        self._trigger_led_state(lane, lane.extruder_obj, static_color=color,
                                extruder_static_color=lane.led_tool_unloaded,
                                effect_suffix="tool_unloaded", gcmd=gcmd)

    def lane_tool_loaded_idle(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        Common function for setting a lanes led when its loaded into a tool
        and tool is docked(for toolchangers). Function also sets toolheads led
        status color.

        :param lane: Lane object to set led
        :param gcmd: command context the led macro is run through, if any
        """
        if not self._check_led_state(lane, "tool_loaded_idle"): return
        color = self._get_lane_color(lane, lane.led_tool_loaded_idle)
        # Extruder LED also shows filament color when tool is parked/idle,
        # gives a visual indicator of what's loaded. Reverts to config color
        # when tool becomes active (lane_tool_loaded) or unloads (lane_tool_unloaded).
        self._trigger_led_state(lane, static_color=color, extruder=lane.extruder_obj,
                                effect_suffix="tool_loaded_idle", gcmd=gcmd)

    def lane_illuminate_spool(self, lane: AFCLane) -> None:
        """
        Common function for setting lane illumination leds

        :param lane: Lane object to set led
        """
        if lane.led_spool_index is not None:
            self.afc.function.afc_led(lane.led_spool_illum, lane.led_spool_index)

    def lane_fault(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        Common function for setting a lanes led when a fault happens

        :param lane: Lane object to set led
        :param gcmd: command context the led macro is run through, if any
        """
        if not self._check_led_state(lane, "fault"): return
        self._trigger_led_state(lane, static_color=lane.led_fault, effect_suffix="fault",
                                gcmd=gcmd)

    def select_lane(self, lane: AFCLane, sel_dir: bool=False,
                    disable_selector: bool=False, *, gcmd: AFCGcmd) -> tuple[bool, float|int]:
        """
        Common method to select a units lane.

        Override in unit specific file if needed

        :param lane: AFCLane object for lane to select
        :param sel_dir: Set to True when selection happens as part of loading a lane,
                        so units with a direction-sensitive selector can move toward
                        the load direction
        :param disable_selector: Set to True to disable the selector motor after selecting
        :param gcmd: command context the homing pause is run through, if homing fails
        :return type: tuple of (homed, distance moved)
        """
        return True, 0.0

    def _selector_cal_dis_adjust(self, lane: AFCLane, *, gcmd: AFCGcmd) -> None:
        """
        Helper function for moving selector selector_cal_dis amount if specified in users config.
        Moving selector_cal_dis is a fine adjustment that can help put more pressure on the filament
        so that filament is not slipping in the gears when moving.

        :param lane: Lane to check if selector_cal_dis is specified and move selector this amount
        :param gcmd: command context the move is run through
        """
        if (self.selector_stepper_obj
            and lane.selector_cal_dis is not None
            and lane.selector_cal_dis != 0.0):
            self.selector_stepper_obj.move(lane.selector_cal_dis, lane.short_moves_speed,
                                           lane.short_moves_accel, False, gcmd=gcmd)

    def return_to_home(self, prep=False, *, gcmd: AFCGcmd):
        """
        Function to home unit if unit has homing sensor

        :param prep: Set to True when called from within prep
        :param gcmd: command context the homing-failure pause is run through
        """
        return

    def check_runout(self, cur_lane):
        """
        Function to check if runout logic should be triggered, override in specific unit
        """
        return False

    # Functions are below are placeholders so the function exists for all units, override these function in your unit files
    def _print_function_not_defined(self, name):
        self.afc.logger.error("{} function not defined for {}".format(name, self.name))

    # Function that other units can create so that they are specific to the unit
    def system_Test(self, cur_lane, delay, assignTcmd, enable_movement, gcmd: AFCGcmd) -> bool:
        self._print_function_not_defined(self.system_Test.__name__)
        return False

    def calibrate_bowden(self, cur_lane: AFCLane, dis: float, tol: float,
                         gcmd: GCodeCommand) -> tuple[bool, str, float]:
        """
        Placeholder, overridden by units that support bowden/dist_hub calibration.

        :param cur_lane: Lane to use for calibration
        :param dis: Distance step to move when calibrating
        :param tol: Tolerance for fine adjustments during calibration
        :param gcmd: command context the calibration is run through
        :return type: tuple of (success, message, calibrated length)
        """
        self._print_function_not_defined(self.calibrate_bowden.__name__)
        return False, "", 0.0

    def calibrate_td1(self, cur_lane, dis, tol, gcmd: AFCGcmd):
        self._print_function_not_defined(self.calibrate_td1.__name__)

    def calibrate_hub(self, cur_lane, tol, gcmd: AFCGcmd):
        self._print_function_not_defined(self.calibrate_hub.__name__)

    def move_until_state(self, cur_lane, state, move_dis, tolerance, short_move, pos=0, *,
                         gcmd: AFCGcmd):
        self._print_function_not_defined(self.move_until_state.__name__)

    def calc_position(self, cur_lane, state, pos, short_move, tolerance, *, gcmd: AFCGcmd):
        self._print_function_not_defined(self.calc_position.__name__)

    def calibrate_lane(self, cur_lane: AFCLane, tol: float,
                       gcmd: GCodeCommand) -> tuple[bool, str, float]:
        """
        Placeholder, overridden by units that support dist_hub calibration.

        :param cur_lane: Lane to use for calibration
        :param tol: Tolerance for fine adjustments during calibration
        :param gcmd: command context the calibration is run through
        :return type: tuple of (success, message, calibrated length)
        """
        self._print_function_not_defined(self.calibrate_lane.__name__)
        return False, "", 0.0

    def unselect_lane(self, move_distance: float=50, *, gcmd: AFCGcmd):
        """
        Placeholder, overridden by units whose lanes share a selector, to disengage it.

        :param move_distance: Distance in millimeters the selector should move to unselect
        :param gcmd: command context the move is run through
        """
        return

    def _move_lane(self, lane: AFCLane|AFCExtruderStepper, delay: float, enable_movement: bool=True,
                   *, gcmd: AFCGcmd) -> bool:
        self._print_function_not_defined(self._move_lane.__name__)

    def calibration_lane_message(self) -> str:
        return ""

    def get_calibrated_lanes(self) -> Optional[list[str]]:
        """
        Helper method to return lanes in a unit that have already been calibrated and require
        lane to be ejected to be calibrated correctly.

        :return list: List of lanes that have already been calibrated
        """
        lanes = None
        if self._eject_to_calibrate:
            lanes = [ lane.name for lane in self.lanes.values()
                      if (self.lane_ready_for_lane_calibration(lane)
                          and lane.calibrated_lane
                          and not lane.tool_loaded)]
        return lanes

    def lane_load_state_follows_staging(self, lane: AFCLane) -> bool:
        """
        Whether a lane's `load_state` is its staged (`loaded_to_hub`) flag on every hub type,
        instead of its load sensor on a real hub. Units whose lanes have no load sensor
        override this.

        :param lane: Lane to check
        :return bool: True when `load_state` follows `loaded_to_hub`
        """
        return False

    def lane_ready_for_lane_calibration(self, lane: AFCLane) -> bool:
        """
        Whether a lane is in position for a dist_hub (lane) calibration. Units whose lanes
        must start somewhere other than the load sensor override this.

        :param lane: Lane to check
        :return bool: True when the lane's load sensor sees filament
        """
        return lane.load_state

    def lane_calibration_command(self, lane: AFCLane) -> str:
        """
        gcode command a UNIT_LANE_CALIBRATION button runs for this lane. Units
        whose calibration needs its own flow override this.

        :param lane: Lane the button is for
        :return str: gcode command string
        """
        if (lane.is_direct_hub()
            or getattr(lane.hub_obj, "use_dist_hub", False)):
            return f"CALIBRATE_AFC BOWDEN={lane.name}"
        return f"CALIBRATE_AFC LANE={lane.name}"

    def lane_calibration_all_command(self) -> str:
        """
        gcode command the "All lanes" button in UNIT_LANE_CALIBRATION runs.

        :return str: gcode command string
        """
        return f"CALIBRATE_AFC LANE=all UNIT={self.name}"

    def get_td1_data(self, cur_lane: AFCLane, compare_time: datetime, ignore_time: bool=False, *,
                     gcmd: AFCGcmd) -> bool:
        """
        Queries moonrakers endpoint to get td1 data and check to see if data is valid and time
        in data is greater than passed in time as this is how determination is made that filament
        made it TD-1 device. Once filament is detected and valued, information is save to passed in lane.

        :param cur_lane: Current lane to apply TD-1 data to, also check's to see if lane has a specific TD-1 ID
                         assigned to the lane.
        :param compare_time: Time to compare returned data to, which helps verify that the data is valid and
                             filament has reached TD-1 device
        :param ignore_time: Override to just capture TD-1 data anyways, useful when loading filament to toolhead
                            and want to capture data once loaded.
        :param gcmd: command context the AFC_error pause would be run through, if TD-1 ID is invalid

        :return boolean: True once filament is detected in TD-1 device
        """
        td1_data = self.afc.moonraker.get_td1_data()
        return self._apply_td1_data(cur_lane, compare_time, td1_data, ignore_time, gcmd=gcmd)

    def _apply_td1_data(
        self, cur_lane: AFCLane, compare_time: datetime, td1_data: Optional[dict],
        ignore_time: bool=False, *, gcmd: AFCGcmd
    ) -> bool:
        """
        Validates and applies an already-fetched TD-1 data payload to a lane,
        without fetching it itself.

        :param cur_lane: Current lane to apply TD-1 data to, also check's to see if lane has a specific TD-1 ID
                         assigned to the lane.
        :param compare_time: Time to compare returned data to, which helps verify that the data is valid and
                             filament has reached TD-1 device
        :param td1_data: TD-1 devices dict already fetched, None if the fetch failed
        :param ignore_time: Override to just capture TD-1 data anyways, useful when loading filament to toolhead
                            and want to capture data once loaded.
        :param gcmd: command context the AFC_error pause would be run through, if TD-1 ID is invalid

        :return boolean: True once filament is detected in TD-1 device
        """
        t_delta = timedelta(seconds = 10)
        valid_data = False

        if td1_data is not None and len(td1_data) > 0:
            self.logger.debug(f"Data: {td1_data}, Compare_time: {compare_time}")

            if cur_lane.td1_device_id in td1_data:
                data = td1_data[cur_lane.td1_device_id]
            else:
                self.afc.error.AFC_error(
                    f"TD-1 Device ID ({cur_lane.td1_device_id}) supplied, but ID not found.",
                    pause=False, gcmd=gcmd)
                return False

            if data["scan_time"] is None:
                return False

            if data["scan_time"].endswith("+00:00Z"):
                scan_time = data["scan_time"][:-1]
            else:
                scan_time = data["scan_time"][:-1]+"+00:00"
            try:
                scan_time = datetime.fromisoformat( scan_time ).astimezone()
            except (AttributeError, ValueError) as e:
                self.afc.logger.error("Error trying to format TD-1 scan time, check AFC.log for more information", f"{e}")
                return False

            if scan_time > compare_time.astimezone():
                valid_data = True
            elif ( compare_time.astimezone() - scan_time ) < t_delta:
                valid_data = True

            if ( (valid_data or ignore_time)
                 and data['td'] is not None
                 and data['color'] is not None ):
                cur_lane.td1_data = data
                self.logger.info(f"{cur_lane.name} TD-1 data captured")
                self.afc.save_vars()
                return True
        return False

    def prep_load(self, lane: AFCLane, gcmd: AFCGcmd):
        """
        Helper method for initially loading spools when prep sensor is triggered.
        Need to override in specific unit

        See unit specific function for how this is unique per unit type.

        :param lane: AFCLane object for which to activate and load filament to load sensor
        :param gcmd: command context the moves/led macros are run through, if any
        """
        self._print_function_not_defined(self.prep_load.__name__)

    def prep_post_load(self, lane: AFCLane, gcmd: AFCGcmd):
        """
        Helper method to run after prep_load has been successful for a specific unit.
        Need to override in specific unit

        See unit specific function for how this is unique per unit type.

        :param lane: AFCLane object for which to perform prep_post_load action on
        :param gcmd: command context the moves are run through, if any
        """
        self._print_function_not_defined(self.prep_post_load.__name__)

    def eject_lane(self, lane: AFCLane, gcmd: AFCGcmd):
        """
        Method to eject spool from Unit/lane.
        Need to override in specific unit

        :param lane: AFCLane object for which to perform eject action on
        :param gcmd: command context the eject is run through, if any
        """
        self._print_function_not_defined(self.eject_lane.__name__)

    def on_filament_insert(self, lane: AFCLane, gcmd: AFCGcmd):
        """
        Called when filament is inserted into a lane. Sends the afc:lane_inserted event.
        Units can override to add unit-specific insert handling.

        :param lane: AFCLane object that had filament inserted
        :param gcmd: command context the insert is run through, if any
        """
        self.printer.send_event("afc:lane_inserted", lane)

    def on_filament_remove(self, lane: AFCLane, gcmd: AFCGcmd):
        """
        Called when filament is removed from a lane. No-op by default; units can override
        to add unit-specific removal handling.

        :param lane: AFCLane object that had filament removed
        :param gcmd: command context the removal is run through, if any
        """
        return

    def move_to_hub(self, lane: AFCLane, dist: float,
                    dir: MoveDirection, use_homing: bool=True,
                    speed_mode: SpeedMode=SpeedMode.HUB,
                    assist_active: AssistActive=AssistActive.DYNAMIC, *, gcmd: AFCGcmd
                ) -> tuple[bool, float|int, AFCMoveWarning]:
        """
        Helper method to move filament to hub sensor, calls lanes move_to method with HUB as trigger
        point when homing is enabled.

        This can be overridden if needed for unit specific functionality

        :param lane: AFCLane object to move
        :param dist: Distance in mm to move filament
        :param dir: Direction(+/-) to move filament
        :param use_homing: When enabled home_to logic is used, else move_advance logic is used
        :param speed_mode: SpeedMode type to use when moving stepper
        :param assist_active: Set appropriate to enabled/disable or use Dynamic logic to enabled/disable
                              spoolers based off move distance.
        :param gcmd: command context the pause is run through, if homing fails

        :return tuple[bool, float|int, AFCMoveWarning]: A tuple containing:

            - Returns True if move was successful
            - Total distance moved
            - AFCMoveWarning.WARN set if movement moved is not within 300mm of total distance,
                  AFCMoveWarning.ERROR when error is detected during homing, AFCMoveWarning.NONE
                  when no error or not full movement detected. When homing is disabled, always returns
                  True, 0, AFCMoveWarning.NONE.
        """
        return lane.move_to(dist * dir, speed_mode, assist_active=assist_active,
                            endstop=lane.hub_endstop_name, use_homing=use_homing, gcmd=gcmd)

    def move_to_load(self, lane: AFCLane, dist: float,
                     dir: MoveDirection, use_homing: bool=True,
                     speed_mode: SpeedMode=SpeedMode.LONG, *, gcmd: AFCGcmd
                ) -> tuple[bool, float|int, AFCMoveWarning]:
        """
        Helper method to move filament to load sensor, calls lane's move_to method with the load
        sensor endpoint (lane.load_es) as trigger point when homing is enabled.

        This can be overridden if needed for unit specific functionality

        Active assist is set to Dynamic and SpeedMode is set to Long by default when calling lanes
        move_to method.

        :param lane: AFCLane object to move
        :param dist: Distance in mm to move filament
        :param dir: Direction(+/-) to move filament
        :param use_homing: When enabled home_to logic is used, else move_advance logic is used
        :param speed_mode: SpeedMode type to use when moving stepper
        :param gcmd: command context the pause is run through, if homing fails

        :return tuple[bool, float|int, AFCMoveWarning]: A tuple containing:

            - Returns True if move was successful
            - Total distance moved
            - AFCMoveWarning.WARN set if movement moved is not within 300mm of total distance,
                  AFCMoveWarning.ERROR when error is detected during homing, AFCMoveWarning.NONE
                  when no error or not full movement detected. When homing is disabled, always returns
                  True, 0, AFCMoveWarning.NONE.
        """
        return lane.move_to(dist * dir, speed_mode, endstop=lane.load_es,
                            assist_active=AssistActive.DYNAMIC, use_homing=use_homing, gcmd=gcmd)

    def load_then_home(self, lane: AFCLane|AFCExtruderStepper, distance: float,
                       assist_active: AssistActive, endstop: AFCHomingPoints, gcmd: AFCGcmd
                    ) -> tuple[bool, float|int, AFCMoveWarning]:
        """
        Helper method to move filament to toolhead. If load_then_home boolean is set, AFC will do
        a normal move without homing enabled for a distance of: distance - load_undershoot.
        Once this move is done, AFC will them home the rest of the way to toolhead sensor or buffer for ramming.

        If load_then_home is set false, then AFC will do a homing move from hub to toolhead.

        :param lane: AFCLane object to move
        :param distance: Total distance in mm to move filament
        :param assist_active: Set appropriate to enabled/disable or use Dynamic logic to enabled/disable
                              spoolers based off move distance.
        :param endstop: Endstop to use when loading to toolhead
        :param gcmd: command context the pause is run through, if homing fails

        :return tuple: Returns if move was successful, distance moved, and boolean set to true if
                       movement moved is not within 300mm of total distance. When homing is
                       disabled, always returns True, 0, False.
        """
        total_distance = distance
        speed_mode = SpeedMode.LONG
        # Only do load then home if user has buffer defined and load then home enabled
        home_to_tool = self.afc.homing_enabled and self.afc.home_to_tool
        # Adding in check to make sure distance is greater than load_undershoot value for lane
        # when load_then_home is enabled
        load_and_home = lane.load_then_home_var and distance > lane.load_undershoot
        if (load_and_home
            and lane.extruder_obj.tool_start == "buffer"):
            load_length = distance - lane.load_undershoot
            home, dist, warn = lane.move_to(load_length, speed_mode, assist_active=assist_active,
                                            endstop=endstop, use_homing=False, gcmd=gcmd)
            total_distance -= load_length
            speed_mode = SpeedMode.SHORT
        home, dist, warn = lane.move_to(total_distance, speed_mode, assist_active=assist_active,
                                        endstop=endstop, use_homing=home_to_tool, gcmd=gcmd)

        return home, dist, warn

    def _buffer_toolhead_load_check(self, lane: AFCLane|AFCExtruderStepper, *, gcmd: AFCGcmd):
        """
        Method for checking if filament is loaded to toolhead when using buffer in ramming mode.
        If homing is not enabled or enable_buffer_tool_check is not enabled, lanes tool_loaded status
        is returned.

        When homing is enabled and enable_buffer_tool_check is enabled, this method will try to
        move the filament so that both advance and trail sensor in buffer are hit. If this is
        successful, then it's deemed that filament is actually loaded to the toolhead.

        :param lane: Lane to check if filament is loaded to toolhead.
        :param gcmd: command context the move is run through, or `"callback"`
        :return: Returns true if check is successful.
        """
        loaded = False
        homed = False
        if (not self.afc.homing_enabled
            or not self.enable_buffer_tool_check):
            loaded = lane.tool_loaded
        else:
            homed, move_dis, _ = lane.move_to(200, SpeedMode.SHORT, AFCHomingPoints.BUFFER,
                                              gcmd=gcmd)

            if not homed:
                msg = f"Buffer toolhead loaded check failed for {lane.name}. Please verify"
                msg +=f" that {lane.name} is loaded to toolhead. If lane is not loaded to "
                msg +=f"toolhead then run AFC_RESET and choose {lane.name} to reset back to hub."
                msg +=" Once lane is reset run UNSET_LANE_LOADED macro."
                self.afc.error.AFC_error(msg, False, gcmd=gcmd)
            else:
                lane.move(move_dis * MoveDirection.NEG, lane.short_moves_speed,
                          lane.short_moves_accel, False, gcmd=gcmd)
            loaded = homed
        return loaded

    cmd_AFC_SELECT_LANE_help = "Command to home to lane selector for specified lane in selector style units."
    cmd_AFC_SELECT_LANE_options = {"LANE": {"type":"string", "default":"lane1"}}
    def cmd_AFC_SELECT_LANE(self, gcmd: GCodeCommand):
        """
        Macro handles selecting specific lane for selector style units.

        Usage
        -----
        `AFC_SELECT_LANE LANE=<lane>`

        Example
        -----
        ```
        AFC_SELECT_LANE LANE=lane1`
        ```
        """
        lane = gcmd.get("LANE")
        lane_obj = self.afc.lanes.get(lane, None)
        if lane_obj:
            homed, distance = self.select_lane(lane_obj, gcmd=gcmd)
            if homed:
                self.logger.info(f"Successfully homed to {lane_obj.name} selector after {distance}mm")
            else:
                self.logger.error(f"Failed to home to {lane_obj.name}")
        else:
            error_string = f"Invalid lane {lane}"
            gcmd.error(error_string)

    cmd_AFC_UNSELECT_LANE_help = "Command to move selector to free filament from currently selected lane." \
                               " Selector only moves if any lanes selector is currently triggered unless" \
                               " force is passed in."
    cmd_AFC_UNSELECT_LANE_options = {"UNIT": {"type":"string", "default":""},
                                     "FORCE" : {"type":"int", "default":0},
                                     "MOVE_DIST" : {"type":"int", "default":100}}
    def cmd_AFC_UNSELECT_LANE(self, gcmd: GCodeCommand):
        """
        Command to move selector to free filament from currently selected lane. Selector only moves
        if any lanes selector is currently triggered unless force is passed in.

        Optional Parameter:
        FORCE: pass in 1 to always move selector
        MOVE_DIST: amount to move selector, defaults to 100mm

        Usage
        -----
        `AFC_UNSELECT_LANE UNIT=<unit_name> FORCE=<0|1> MOVE_DIST=<amount to move selector>`

        Example
        -----
        ```
        AFC_UNSELECT_LANE UNIT=ViViD_1`
        ```
        Example
        -----
        ```
        AFC_UNSELECT_LANE UNIT=ViViD_1 FORCE=1`
        ```
        """
        force: int = gcmd.get_int("FORCE", 0)
        move_dist: float = gcmd.get_float("MOVE_DIST", 100.0)
        force = force != 0
        any_selected = any(True if lane._selector_state else False for lane in self.lanes.values())
        if any_selected or force:
            self.unselect_lane(move_distance=move_dist, gcmd=gcmd)
            self.logger.info(f"{self.name} selector moved")