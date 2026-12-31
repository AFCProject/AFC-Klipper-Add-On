# Armored Turtle Automated Filament Control
#
# Copyright (C) 2024-2026 Armored Turtle
#
from __future__ import annotations

import os
import json
import re
import traceback
import inspect
import threading
import chelper

from enum import Enum
from functools import cached_property
from queue import Queue
from configfile import error
from klippy import Printer

from typing import Dict, TYPE_CHECKING, Union, Any, Optional, Tuple, List

if TYPE_CHECKING:
    from configfile import ConfigWrapper
    from gcode import GCodeDispatch, GCodeCommand
    from extras.gcode_move import GCodeMove
    from extras.homing import PrinterHoming
    from extras.AFC_lane import AFCLane
    from extras.AFC_extruder import AFCExtruder
    from extras.AFC_functions import afcFunction
    from extras.AFC_hub import afc_hub
    from extras.AFC_spool import AFCSpool
    from extras.AFC_error import afcError
    from extras.AFC_stepper import AFCExtruderStepper
    from afc_lib.unit import afcUnit
    from afc_lib.utils import AFCGcmd

ERROR_STR = "Error trying to import {import_lib}, please rerun install-afc.sh script in your AFC-Klipper-Add-On directory then restart klipper\n\n{trace}"

try: from extras.AFC_lane import (
    AFCLaneState, SpeedMode, AssistActive, MoveDirection, AFCMoveWarning
)
except: raise error(ERROR_STR.format(import_lib="AFC_lane", trace=traceback.format_exc()))

try: from afc_lib.utils import (AFC_logger, AFC_PrintFileMetaData, get_led_color,
                                limit_to_axis_range, mounted_tool_offsets)
except: raise error(ERROR_STR.format(import_lib="afc_lib.utils", trace=traceback.format_exc()))

try:
    from extras.AFC_functions import (
        afcDeltaTime, round_floats,
        get_gcode_absolute_extrude,
        set_gcode_absolute_extrude
    )
except: raise error(ERROR_STR.format(import_lib="AFC_functions", trace=traceback.format_exc()))

try: from afc_lib.sensors import add_filament_switch
except: raise error(ERROR_STR.format(import_lib="afc_lib.sensors", trace=traceback.format_exc()))

try: from afc_lib.moonraker import AFC_moonraker
except: raise error(ERROR_STR.format(import_lib="afc_lib.moonraker", trace=traceback.format_exc()))

try: from afc_lib.stats import AFCStats
except: raise error(ERROR_STR.format(import_lib="afc_lib.stats", trace=traceback.format_exc()))

AFC_VERSION="1.3.8"

# Class for holding different states so its clear what all valid states are
class State(str, Enum):
    INIT            = "Initialized"
    IDLE            = "Idle"
    ERROR           = "Error"
    LOADING         = "Loading"
    UNLOADING       = "Unloading"
    TOOL_SWAP       = "ToolSwap"
    TOOL_DOCK       = "ToolDock"
    TOOL_PICKUP     = "ToolPickup"
    EJECTING_LANE   = "Ejecting"
    MOVING_LANE     = "Moving"
    RESTORING_POS   = "Restoring"

    def __str__(self) -> str:
        # Without this, str(State.IDLE)/f"{State.IDLE}" return "State.IDLE" instead of
        # "Idle" (a quirk of str+Enum mixins prior to Python 3.11's StrEnum).
        return str.__str__(self)

def load_config(config):
    return afc(config)

class afc:
    class sentinel: pass
    def __init__(self, config: ConfigWrapper):
        self.config  = config
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.webhooks = self.printer.load_object(config, 'webhooks')
        self.printer.register_event_handler("klippy:connect",self.handle_connect)
        self.printer.register_event_handler("klippy:ready", self.handle_ready)
        self.printer.register_event_handler("klippy:disconnect", self.join_threads)
        self.logger  = AFC_logger(self.printer, self)

        self.function: afcFunction = self.printer.load_object(config, 'AFC_functions')
        self.spool: AFCSpool = self.printer.load_object(config, 'AFC_spool')
        self.error: afcError = self.printer.load_object(config, 'AFC_error')

        self.function.afc = self
        self.function.logger = self.logger
        self.gcode: GCodeDispatch = self.printer.load_object(config, 'gcode')
        # Newer Kalico's run_script_from_command takes a gcmd and validates the
        # mutex itself instead of racing; older Kalico/mainline Klipper don't.
        try:
            params = inspect.signature(self.gcode.run_script_from_command).parameters
            self._rsfc_accepts_gcmd = "gcmd" in params
        except (TypeError, ValueError):
            self._rsfc_accepts_gcmd = False

        # Registering stepper callback so that mux macro can be set properly with valid lane names
        self.printer.register_event_handler("afc_stepper:register_macros",self.register_lane_macros)
        # Registering for sdcard reset file so that error_state can be reset when starting a print
        self.printer.register_event_handler("virtual_sdcard:reset_file", self._reset_file_callback)
        self.printer.register_event_handler("extruder:activate_extruder",
                                            self.function.handle_activate_extruder_cb)
        # Registering webhooks endpoint for <ip_address>/printer/afc/status
        self.webhooks.register_endpoint("afc/status", self._webhooks_status)

        self.current_loading    = None
        self.next_lane_load     = None
        self.error_state        = False
        self.current_state      = State.INIT
        self.position_saved     = False
        # Set True only by AFC_PAUSE, so save_pos() can tell a pause abandoned via
        # CLEAR_PAUSE apart from an unfinished, unpaused operation's own snapshot.
        self.position_saved_for_pause = False
        self.spoolman           = None
        self.moonraker: Optional[AFC_moonraker] = None
        self.print_data_metadata : Optional[AFC_PrintFileMetaData] = None
        self.afc_stats: Optional[AFCStats] = None
        self.td1_defined        = False
        self._td1_present       = False
        self._last_td1_query:float    = 0
        self.lane_data_enabled  = False
        self.prep_done          = False         # Variable used to hold of save_vars function from saving too early and overriding save before prep can be ran
        self.last_prep_activity_time = 0.0  # eventtime of the last PREP edge on any lane
        self.in_print_timer     = None
        self.activate_cb_done = True
        self.db_backup          = False

        # Objects for everything configured for AFC
        self.units: Dict[str, afcUnit] = {}
        self.tools: Dict[str, AFCExtruder] = {}
        self.lanes: Dict[str, Union[AFCLane, AFCExtruderStepper]] = {}
        self.hubs       = {}
        self.buffers    = {}
        self.tool_cmds  = {}
        self.led_obj    = {}
        self.led_state  = True
        self.bypass     = None
        self.bypass_last_state = False
        self.message_queue = []
        self.monitoring = False
        self.number_of_toolchanges  = 0
        self.current_toolchange     = 0
        self.print_tool_temperatures: List[int] = []
        self.active_led_effects: List[str] = []

        # tool position when tool change was requested
        self.change_tool_pos = None
        self.in_toolchange = False
        self.tool_start = None

        # Save/resume pos variables
        self.base_position = [0.0, 0.0, 0.0, 0.0]
        self.last_gcode_position = [0.0, 0.0, 0.0, 0.0]
        self.last_toolhead_position = [0.0, 0.0, 0.0, 0.0]
        self.homing_position = [0.0, 0.0, 0.0, 0.0]
        self.saved_correction = [0.0, 0.0, 0.0]
        self.speed              = 25.
        self.speed_factor       = 1./60.
        self.absolute_coord     = True
        self.absolute_extrude   = True
        self.extrude_factor     = 1.

        # Config get section
        self.moonraker_port         = config.get("moonraker_port", 7125)             # Port to connect to when interacting with moonraker. Used when there are multiple moonraker/klipper instances on a single host
        self.moonraker_host         = config.get("moonraker_host", "http://localhost")
        self.moonraker_connect_to   = config.get("moonraker_timeout", 30)
        self.unit_order_list        = config.get('unit_order_list','')
        self.VarFile                = config.get('VarFile','../printer_data/config/AFC/AFC.var')# Path to the variables file for AFC configuration.
        self.cfgloc                 = self._remove_after_last(self.VarFile,"/")

        # save_vars() only builds the state dict on the reactor thread; the actual file
        # write happens on this background thread so a slow disk can't stall Klipper.
        # A single worker is created rather than a thread per call to keep writes ordered.
        self._var_write_thread_wait = True
        self._var_write_queue: Queue = Queue()
        self._var_write_thread = threading.Thread(target=self._var_write_worker, daemon=True,
                                                  name="afc_save_vars")
        self._var_write_thread.start()
        self.default_material_temps = config.getlists("default_material_temps",
                                                      ("default: 235", "PLA:210", "PETG:235", "ABS:235", "ASA:235"))# Default temperature to set extruder when loading/unloading lanes. Material needs to be either manually set or uses material from spoolman if extruder temp is not set in spoolman.
        self.default_material_temps = list(self.default_material_temps) if self.default_material_temps is not None else None
        self.default_material_type  = config.get("default_material_type", None)     # Default material type to assign to a spool once loaded into a lane
        self.common_density_values  = config.getlists("common_density_values",
                                                      ("PLA:1.24", "PETG:1.23", "ABS:1.04", "ASA:1.07"))
        self.common_density_values  = list(self.common_density_values)
        self.test_extrude_amt       = config.get('test_extrude_amt', 10)
        self.temp_wait_tolerance    = config.getfloat("temp_wait_tolerance", 5.0)         # Temperature tolerance in degrees Celsius for wait commands like M109

        self.disable_weight_check   = config.getboolean("disable_weight_check", False) # Set to True to disable weight check when loading filament into lane/toolhead
        self.disable_ooze_check     = config.getboolean("disable_ooze_check", True) # Disable ooze check for lanes being on the same extruder in M104/M109 commands
        self.disable_print_temp_check = config.getboolean("disable_print_temp_check", False) # Disables print temperature check when swapping lanes while printing
        # Snapmaker-only: above MAX_UNATTENDED_MAPPING_CHANGES, prompt the user to pick a lane
        # per T(n) instead of cancelling the print.
        self.u1_outside_map_enable = config.getboolean("u1_outside_map_enable", False)

        # Auto spool switch settings
        self.auto_spool_switch: bool              = config.getboolean("auto_spool_switch", False)                    # Trigger spool switch based on remaining filament weight
        self.auto_spool_switch_threshold: float   = config.getfloat("auto_spool_switch_threshold", 25.0, minval=0.)  # Weight threshold in grams

        #LED SETTINGS
        # All variables use: (R,G,B,W) 0 = off, 1 = full brightness.
        self.ind_lights = None
        # led_name is not used, either use or needs to be removed, removing this would break everyone's config as well
        self.led_name               = config.get('led_name',None)
        self.led_off                = "0,0,0,0"
        self.led_fault              = get_led_color(config, 'led_fault','1,0,0,0')                # LED color to set when faults occur in lane
        self.led_ready              = get_led_color(config, 'led_ready','0,0.8,0,0')              # LED color to set when lane is ready
        self.led_not_ready          = get_led_color(config, 'led_not_ready','1,0,0,0')            # LED color to set when lane not ready
        self.led_loading            = get_led_color(config, 'led_loading','1,1,1,0')              # LED color to set when lane is loading
        self.led_prep_loaded        = get_led_color(config, 'led_loading','1,1,1,0')              # LED color to set when lane is loaded
        self.led_unloading          = get_led_color(config, 'led_unloading','1,1,.5,0')           # LED color to set when lane is unloading
        self.led_tool_loaded        = get_led_color(config, 'led_tool_loaded','0,0,1,0')          # LED color to set when lane is loaded into tool
        self.led_tool_loaded_idle   = get_led_color(config, 'led_tool_loaded_idle','0.4,0.4,0,0') # LED color to set when lane is loaded into tool and idle
        self.led_tool_unloaded      = get_led_color(config, 'led_tool_unloaded', '1,0,0,0')       # LED color to set when lanes extruder is unloaded
        self.led_buffer_advancing   = get_led_color(config, 'led_buffer_advancing','0,0,1,0')     # LED color to set when buffer is advancing
        self.led_buffer_trailing    = get_led_color(config, 'led_buffer_trailing','0,1,0,0')      # LED color to set when buffer is trailing
        self.led_buffer_neutral     = get_led_color(config, 'led_buffer_neutral', "1,1,1,1")      # LED color to set when the buffer is neutral
        self.led_buffer_disabled    = get_led_color(config, 'led_buffer_disable', '0,0,0,0.25')   # LED color to set when buffer is disabled
        self.led_spool_illum        = get_led_color(config, 'led_spool_illuminate', "1,1,1,1")    # LED color to illuminate under spool

        # TOOL Cutting Settings
        self.tool                   = ''
        self.tool_cut               = config.getboolean("tool_cut", False)          # Set to True to enable toolhead cutting
        self.tool_cut_threshold     = config.getint("tool_cut_threshold", 10000)
        self.tool_cut_cmd           = config.get('tool_cut_cmd', None)              # Macro to use when doing toolhead cutting. Change macro name if you would like to use your own cutting macro

        # CHOICES
        self.park_pre_load:bool     = config.getboolean("park_pre_load", False)
        self.park_pre_load_cmd:str  = config.get("park_pre_load_cmd", None)
        self.park                   = config.getboolean("park", False)              # Set to True to enable parking during unload
        self.park_cmd               = config.get('park_cmd', None)                  # Macro to use when parking. Change macro name if you would like to use your own park macro
        self.kick                   = config.getboolean("kick", False)              # Set to True to enable poop kicking after lane loads
        self.kick_cmd               = config.get('kick_cmd', None)                  # Macro to use when kicking. Change macro name if you would like to use your own kick macro
        self.wipe                   = config.getboolean("wipe", False)              # Set to True to enable nozzle wiping after lane loads
        self.wipe_cmd               = config.get('wipe_cmd', None)                  # Macro to use when nozzle wiping. Change macro name if you would like to use your own wipe macro
        self.poop                   = config.getboolean("poop", False)              # Set to True to enable pooping(purging color) after lane loads
        self.poop_cmd               = config.get('poop_cmd', None)                  # Macro to use when pooping. Change macro name if you would like to use your own poop/purge macro
        self.enable_standalone_purge: bool = config.getboolean("enable_standalone_purge", True)

        self.post_load_macro        = config.get("post_load_macro", None)
        self.post_unload_macro      = config.get("post_unload_macro", None)

        self.form_tip               = config.getboolean("form_tip", False)          # Set to True to tip forming when unloading lanes
        self.form_tip_cmd           = config.get('form_tip_cmd', None)              # Macro to use when tip forming. Change macro name if you would like to use your own tip forming macro
        self.force_assign_map: bool = config.getboolean("force_assign_map", False)

        # MOVE SETTINGS
        self.quiet_mode             = False                                         # Flag indicating if quiet move is enabled or not
        self.auto_home              = config.getboolean("auto_home", False)         # Flag indicating if homing needs to be done if printer is not already homed
        self.auto_level_macro       = config.get("auto_level_macro", None)          # Set name for macro to run for auto bed leveling before tool change if auto_home is True and printer is not already homed
        self.show_quiet_mode        = config.getboolean("show_quiet_mode", True)    # Flag indicating if quiet move is enabled or not
        self.quiet_moves_speed      = config.getfloat("quiet_moves_speed", 50)      # Max speed in mm/s to move filament during quietmode
        self.long_moves_speed       = config.getfloat("long_moves_speed", 100)      # Speed in mm/s to move filament when doing long moves
        self.long_moves_accel       = config.getfloat("long_moves_accel", 400)      # Acceleration in mm/s squared when doing long moves
        self.short_moves_speed      = config.getfloat("short_moves_speed", 25)      # Speed in mm/s to move filament when doing short moves
        self.short_moves_accel      = config.getfloat("short_moves_accel", 400)     # Acceleration in mm/s squared when doing short moves
        self.short_move_dis         = config.getfloat("short_move_dis", 10)         # Move distance in mm for failsafe moves.
        self.tool_homing_distance   = config.getfloat("tool_homing_distance", 200)  # Distance over which toolhead homing is to be attempted.
        self.max_move_dis           = config.getfloat("max_move_dis", 999999)       # Maximum distance to move filament. AFC breaks filament moves over this number into multiple moves. Useful to lower this number if running into timer too close errors when doing long filament moves.
        self.n20_break_delay_time   = config.getfloat("n20_break_delay_time", 0.200)# Time to wait between breaking n20 motors(nSleep/FWD/RWD all 1) and then releasing the break to allow coasting.
        self.home_to_hub            = config.getboolean("home_to_hub", True)        # Global setting to auto-home to hub during moves
        self.home_to_tool           = config.getboolean("home_to_tool", True)       # Global setting to auto-home to tool during moves
        self.homing_enabled         = config.getboolean("homing_enabled", True)
        self.load_then_home_var     = config.getboolean("load_then_home", True)
        self.load_undershoot        = config.getfloat("load_undershoot", 20)
        # Settle time to allow a buffer's async advance/trailing sensor state to catch
        # up to an already-confirmed homing trigger on the same pin before re-checking it.
        self.pre_sensor_settle_dwell = config.getfloat("pre_sensor_settle_dwell", 0.25)
        # Distance/attempts to nudge filament forward if the pre extruder gear toolhead
        # sensor still isn't triggered after the settle dwell.
        self.pre_sensor_nudge_dist      = config.getfloat("pre_sensor_nudge_dist", 5)
        self.pre_sensor_nudge_attempts  = config.getint("pre_sensor_nudge_attempts", 3, minval=0)

        self.tool_max_unload_attempts= config.getint('tool_max_unload_attempts', 4, minval=0) # Max number of attempts to unload filament from toolhead when using buffer as ramming sensor
        self.tool_max_load_checks   = config.getint('tool_max_load_checks', 4)      # Max number of attempts to check to make sure filament is loaded into toolhead extruder when using buffer as ramming sensor
        self.max_move_tries         = config.getint("max_move_tries", 20)

        self.rev_long_moves_speed_factor 	= config.getfloat("rev_long_moves_speed_factor", 1.)     # scalar speed factor when reversing filamentalist

        self.z_hop                  = config.getfloat("z_hop", 0)                   # Height to move up before and after a tool change completes
        self.xy_resume              = config.getboolean("xy_resume", False)         # Need description or remove as this is currently an unused variable
        self.resume_speed           = config.getfloat("resume_speed", self.speed)   # Speed mm/s of resume move. Set to 0 to use gcode speed
        self.error_timeout: float   = config.getfloat("error_timeout", 36000)      # Timeout in seconds to pause before erroring out when AFC is in error state
        self.resume_z_speed         = config.getfloat("resume_z_speed", self.speed) # Speed mm/s of resume move in Z. Set to 0 to use gcode speed

        self.global_print_current   = config.getfloat("global_print_current", None) # Global variable to set steppers current to a specified current when printing. Going lower than 0.6 may result in TurtleNeck buffer's not working correctly
        self.spool_ratio            = config.getfloat("spool_ratio",2)              # gear ratio for printed gearbox between N20 and spooler wheels
        self.full_weight            = config.getfloat("full_weight",1000, minval=1) # full weight of filament spool (not counting spool itself)
        self.enable_sensors_in_gui  = config.getboolean("enable_sensors_in_gui", False) # Set to True to show all sensor switches as filament sensors in mainsail/fluidd gui
        self.ignore_spoolman_material_temps = config.getboolean("ignore_spoolman_material_temps", False)  # When True, AFC will ignore temperatures set in Spoolman and use default_material_temps instead.
        self.led_use_filament_color:bool = config.getboolean('led_use_filament_color', False)  # When True, uses filament color from color field for lane LEDs instead of configured LED colors
        self.restore_extruder_temp_on_load_or_unload = config.getboolean(
            "restore_extruder_temp_on_load_or_unload", False
        )  # Restore extruder target temp after tool load/unload when not printing
        self.lower_extruder_temp_on_change = config.getboolean('lower_extruder_temp_on_change', True)  # When False, AFC will not lower extruder temp during filament change if already above target - 5
        self.toolchange_temp_drop: float = config.getfloat(
            "toolchange_temp_drop", 0
        )  # Degrees to drop the old extruder's temperature (no wait) after a successful toolchange when the extruder changes.
        self.load_to_hub            = config.getboolean("load_to_hub", True)        # Fast loads filament to hub when inserted, set to False to disable. This is a global setting and can be overridden at AFC_stepper
        self.disable_homing_check   = config.getboolean("disable_homing_check", False)# Disables homing check when doing toolchanges. Only use this if you are using a toolchanger and don't need to home to unload toolheads
        self.assisted_unload        = config.getboolean("assisted_unload", True)    # If True, the unload retract is assisted to prevent loose windings, especially on full spools. This can prevent loops from slipping off the spool
        self.bypass_pause           = config.getboolean("pause_when_bypass_active", False) # When true AFC pauses print when change tool is called and bypass is loaded
        self.unload_on_runout       = config.getboolean("unload_on_runout", False)  # When True AFC will unload lane and then pause when runout is triggered and spool to swap to is not set(infinite spool)
        self.finish_tail_on_runout  = config.getboolean("finish_tail_on_runout", False)  # When True, the print uses up the tail of an empty spool before changing lanes or pausing, without unloading the empty one
        self.tail_size              = config.getfloat("tail_size", 0, minval=0)  # Filament in mm left in the path when a spool runs out. Ends the tail when there is no toolhead sensor. 0 uses dist_hub plus the hub's afc_bowden_length, or dist_hub for a direct hub
        self.purge_tail             = config.getboolean("purge_tail", True)  # When True and a tool change comes while the tail of an empty spool is still in the path, AFC purges the rest of it. Set False to pull the tail out by hand instead
        self.short_stats            = config.getboolean("print_short_stats", False) # Set to true to print AFC_STATS in short form instead of wide form, printing short form is better for smaller in width consoles
        # Setting to True enables espooler assist while printing
        self.enable_assist          = config.getboolean("enable_assist",        True)
        # Weight spool has to be below to activate print assist
        self.enable_assist_weight   = config.getfloat("enable_assist_weight",   500.0)
        self.enable_hub_runout      = config.getboolean("enable_hub_runout",    True)
        self.enable_tool_runout     = config.getboolean("enable_tool_runout",   True)
        self.enable_runout_in_bypass = config.getboolean("enable_runout_in_bypass", False)
        self.debounce_delay         = config.getfloat("debounce_delay",         0.)
        self.standalone_auto_load_unload = config.getboolean("standalone_auto_load_unload", True)

        self.td1_when_loaded        = config.getboolean("capture_td1_when_loaded", False)
        self.debug                  = config.getboolean('debug', False)             # Setting to True turns on more debugging to show on console
        self.log_frame_data         = config.getboolean('log_frame_data', True)
        self.testing                = config.getboolean('testing', False)           # Set to true for testing only so that failure states can be tested without stats being reset
        self.enable_multiple_mapping = config.getboolean("enable_multiple_mapping",False)
        self.manual_home_has_probe_pos_param: bool = False
        self.manual_home_requires_gcmd: bool = False

        # Klippy debuginput start_args can only be passed in when doing tests, this way AFC
        # knows if its running on a printer or a klippy test. This way we can bypass some
        # functionality if needed in a klippy test.
        self._in_klippy_test_env_: bool = self.printer.start_args.get('debuginput') is not None

        # Get debug and cast to boolean
        self.logger.set_debug( self.debug )
        self._update_trsync(config)

        # Setup pin so a virtual filament sensor can be added for bypass and quiet mode
        self.printer.lookup_object("pins").register_chip("afc_virtual_bypass", self)
        self.printer.lookup_object("pins").register_chip("afc_quiet_mode", self)

        # Printing here will not display in console, but it will go to klippy.log
        self.print_version()

        self.BASE_UNLOAD_FILAMENT    = 'UNLOAD_FILAMENT'
        self.RENAMED_UNLOAD_FILAMENT = '_AFC_RENAMED_{}_'.format(self.BASE_UNLOAD_FILAMENT)
        self.BASE_M104               = 'M104'
        self.RENAMED_M104            = '_AFC_RENAMED_{}_'.format(self.BASE_M104)
        self.BASE_M109               = 'M109'
        self.RENAMED_M109            = '_AFC_RENAMED_{}_'.format(self.BASE_M109)

        self.afcDeltaTime = afcDeltaTime(self)

        # Register AFC macros
        self.show_macros = config.getboolean('show_macros',
                                             True)  # Show internal python AFC_ macros in the web interfaces (Mainsail/Fluidd)

        self.function.register_commands(self.show_macros, 'AFC_STATS', self.cmd_AFC_STATS, self.cmd_AFC_STATS_help,
                                        self.cmd_AFC_STATS_options)
        self.function.register_commands(self.show_macros, 'AFC_QUIET_MODE', self.cmd_AFC_QUIET_MODE,
                                        self.cmd_AFC_QUIET_MODE_help, self.cmd_AFC_QUIET_MODE_options)
        self.function.register_commands(self.show_macros, 'TURN_ON_AFC_LED', self.cmd_TURN_ON_AFC_LED,
                                        self.cmd_TURN_ON_AFC_LED_help)
        self.function.register_commands(self.show_macros, 'TURN_OFF_AFC_LED', self.cmd_TURN_OFF_AFC_LED,
                                        self.cmd_TURN_OFF_AFC_LED_help)
        self.function.register_commands(self.show_macros, 'AFC_CHANGE_BLADE', self.cmd_AFC_CHANGE_BLADE,
                                        self.cmd_AFC_CHANGE_BLADE_help)
        self.function.register_commands(self.show_macros, 'AFC_TOGGLE_MACRO', self.cmd_AFC_TOGGLE_MACRO,
                                        self.cmd_AFC_TOGGLE_MACRO_help, self.cmd_AFC_TOGGLE_MACRO_options)
        self.function.register_commands(self.show_macros, 'UNSET_LANE_LOADED', self.cmd_UNSET_LANE_LOADED,
                                        self.cmd_UNSET_LANE_LOADED_help)
        self.function.register_commands(self.show_macros, 'AFC_RESET_STATS', self.cmd_AFC_RESET_STATS,
                                        self.cmd_AFC_RESET_STATS_help, self.cmd_AFC_RESET_STATS_options)
        self.spool.register_commands(self)

    @property
    def current(self):
        return self.function.get_current_lane()

    def _remove_after_last(self, string, char):
        last_index = string.rfind(char)
        if last_index != -1:
            return string[:last_index + 1]
        else:
            return string

    def _update_trsync(self, config):
        # Logic to update trsync values
        update_trsync = config.getboolean("trsync_update", False)                   # Set to true to enable updating trsync value in klipper mcu. Enabling this and updating the timeouts can help with Timer Too Close(TTC) errors
        if update_trsync:
            try:
                import mcu
                trsync_value = config.getfloat("trsync_timeout", 0.05)              # Timeout value to update in klipper mcu. Klipper's default value is 0.025
                trsync_single_value = config.getfloat("trsync_single_timeout", 0.5) # Single timeout value to update in klipper mcu. Klipper's default value is 0.250
                self.logger.info("Applying TRSYNC update")

                # Making sure value exists as kalico(danger klipper) does not have TRSYNC_TIMEOUT value
                if hasattr(mcu, "TRSYNC_TIMEOUT"): mcu.TRSYNC_TIMEOUT = max(mcu.TRSYNC_TIMEOUT, trsync_value)
                else : self.logger.info("TRSYNC_TIMEOUT does not exist in mcu file, not updating")

                if hasattr(mcu, "TRSYNC_SINGLE_MCU_TIMEOUT"): mcu.TRSYNC_SINGLE_MCU_TIMEOUT = max(mcu.TRSYNC_SINGLE_MCU_TIMEOUT, trsync_single_value)
                else : self.logger.info("TRSYNC_SINGLE_MCU_TIMEOUT does not exist in mcu file, not updating")
            except Exception as e:
                self.logger.info("Unable to update TRSYNC_TIMEOUT: {}".format(e))

    @cached_property
    def snapmaker_printer(self):
        """
        Property to check get_snapmaker_config_dir method exists in klippy Printer Class.

        :return bool: Returns True of get_snapmaker_config_dir method is found in Printer class
        """
        return hasattr(Printer, "get_snapmaker_config_dir")

    def register_config_callback(self, option):
        # Function needed for virtual pins, does nothing
        return

    def register_lane_macros(self, lane_obj: AFCLane):
        """
        Callback function to register macros with proper lane names so that klipper errors out correctly when users supply lanes that
        are not valid

        :param lane_obj: object for lane to register
        """
        self.gcode.register_mux_command('LANE_MOVE',    "LANE", lane_obj.name, self.cmd_LANE_MOVE,      desc=self.cmd_LANE_MOVE_help)
        self.gcode.register_mux_command('LANE_UNLOAD',  "LANE", lane_obj.name, self.cmd_LANE_UNLOAD,    desc=self.cmd_LANE_UNLOAD_help)
        self.gcode.register_mux_command('TOOL_LOAD',    "LANE", lane_obj.name, self.cmd_TOOL_LOAD,      desc=self.cmd_TOOL_LOAD_help)
        if lane_obj.unit_obj.type != "ViViD":
            self.gcode.register_mux_command('HUB_LOAD',     "LANE", lane_obj.name, self.cmd_HUB_LOAD,       desc=self.cmd_HUB_LOAD_help)

    def handle_moonraker_connect(self):
        """
        Function that should be called at the beginning of PREP so that moonraker has
        enough time to start before AFC tries to connect. This fixes a race condition that can
        happen between klipper and moonraker when first starting up.
        """

        try:
            self.moonraker = AFC_moonraker(self.moonraker_host, self.moonraker_port, self.logger,
                                           self.reactor)
            if not self.moonraker.wait_for_moonraker(toolhead=self.toolhead,
                                                     timeout=self.moonraker_connect_to):
                return False

            # Remove current lane_data from database before pushing data back up so that
            # stale lane data is not in database
            self.moonraker.delete_lane_data()
            self.spoolman = self.moonraker.get_spoolman_server()
            if self.spoolman is not None:
                self.moonraker.get_spoolman_version()
                # Wait for remote method to be registered
                for i in range(0, 30):
                    if self.spool.SPOOLMAN_REMOTE_METHOD in self.webhooks._remote_methods:
                        self.logger.debug(f"{self.spool.SPOOLMAN_REMOTE_METHOD} registered after {i}s")
                        break

                    self.toolhead.dwell(1)
            self.td1_defined, self._td1_present, self.lane_data_enabled = self.moonraker.check_for_td1()
            self.afc_stats = AFCStats(self.moonraker, self.logger, len(self.tools) > 1)
            self.print_data_metadata = AFC_PrintFileMetaData(moonraker=self.moonraker,
                                                             logger=self.logger)

            self.printer.send_event("afc:moonraker_connect")
        except Exception as e:
            self.logger.debug("Moonraker/Spoolman/afc_stats/td1 error\nError: {}\n{}".format(e, traceback.format_exc()))
            self.spoolman = None                      # set to none if not found

    def handle_connect(self):
        """
        Handle the connection event.
        This function is called when the printer connects. It looks up the toolhead object
        and assigns it to the instance variable `self.toolhead`.
        """
        self.toolhead   = self.printer.lookup_object('toolhead')
        self.idle       = self.printer.lookup_object('idle_timeout')
        self.gcode_move: GCodeMove = self.printer.lookup_object('gcode_move')

        # Inspect manual_home's signature to detect optional/required parameters added
        # by different Klipper/Kalico forks, so AFC passes the right keyword arguments.
        phoming: PrinterHoming = self.printer.lookup_object('homing')
        self._detect_manual_home_signature(phoming)

        # Check if hardware bypass is configured, if not create a virtual bypass sensor
        try:
            self.bypass = self.printer.lookup_object('filament_switch_sensor bypass').runout_helper
        except Exception:
            self.bypass = add_filament_switch("virtual_bypass",
                                              "afc_virtual_bypass:virtual_bypass",
                                              self.printer )[0].runout_helper

        if self.show_quiet_mode:
            self.quiet_switch = add_filament_switch("quiet_mode",
                                                    "afc_quiet_mode:afc_quiet_mode",
                                                    self.printer )[0].runout_helper

        # Register G-Code commands for macros we don't want to show up in mainsail/fluidd
        self.gcode.register_command('TOOL_UNLOAD',          self.cmd_TOOL_UNLOAD,           desc=self.cmd_TOOL_UNLOAD_help)
        self.gcode.register_command('CHANGE_TOOL',          self.cmd_CHANGE_TOOL,           desc=self.cmd_CHANGE_TOOL_help)
        self.gcode.register_command('SET_AFC_TOOLCHANGES',  self.cmd_SET_AFC_TOOLCHANGES,   desc=self.cmd_SET_AFC_TOOLCHANGES_help)
        self.gcode.register_command('AFC_CLEAR_MESSAGE',    self.cmd_AFC_CLEAR_MESSAGE,     desc=self.cmd_AFC_CLEAR_MESSAGE_help)
        self.gcode.register_command('_AFC_TEST_MESSAGES',   self.cmd__AFC_TEST_MESSAGES,    desc=self.cmd__AFC_TEST_MESSAGES_help)
        self.gcode.register_command('AFC_M104',             self.cmd_AFC_M104,             desc=self.cmd_AFC_M104_help)
        self.gcode.register_command('AFC_M109',             self.cmd_AFC_M109,             desc=self.cmd_AFC_M109_help)

        self._rename_macros()

        self.current_state = State.IDLE

    def _detect_manual_home_signature(self, phoming: PrinterHoming) -> None:
        """
        Inspect `manual_home`'s signature to detect optional/required parameters
        added by different Klipper/Kalico forks, so AFC passes the right keyword
        arguments when calling it. `probe_pos` was added by upstream Klipper's
        probing-context homing update (git hash 57c2e0c), while Kalico PR #1052
        made `gcmd` a required parameter so nested gcode contexts can be tracked.

        :param phoming: the printer's `homing` object.
        """
        try:
            sig_params = inspect.signature(phoming.manual_home).parameters
        except (TypeError, ValueError):
            return
        self.manual_home_has_probe_pos_param = "probe_pos" in sig_params
        self.manual_home_requires_gcmd = ("gcmd" in sig_params
                                          and sig_params["gcmd"].default is inspect.Parameter.empty)

    def handle_ready(self):
        """
        Handle the ready event.

        Sorts units base on lane numbering so that units/lanes show up in fluidd/mainsail panels
        in the correct order.
        """
        def natural_lane_num(key: int, lane: AFCLane):
            """
            Helper function for returning lane number, if lane name matches extruder name then this
            is a standalone toolhead and returns 9999 to force Tools to the bottom of this list

            :param key: Key name to extract number from
            :param lane: AFCLane to check if its extruder name matches its name
            :return int: Lane integer if not standalone lane, 9999 if standalone lane
            """
            if lane.extruder_obj.name == lane.name:
                return 9999

            m = re.search(r'\d+', key)
            return int(m.group()) if m else 9999

        def unit_min_lane(unit_dict: dict):
            """
            Helper function for getting minimum lane number found in unit

            :param unit_dict: Units lane dictionary to extract lane numbers from
            :return int: Minimum integer found in units lanes, if no list returns float("inf")
            """
            nums = [
                natural_lane_num(k, lanes) for k, lanes in unit_dict.lanes.items()
            ]

            minimum = float("inf")
            if nums:
                minimum = min(nums)
            return minimum

        sorted_units = dict(
            sorted(
                self.units.items(),
                key=lambda x: unit_min_lane(x[1])
            )
        )

        self.units = sorted_units

    def _rename_macros(self):
        self.function._rename(self.BASE_M104, self.RENAMED_M104, self.cmd_AFC_M104, self.cmd_AFC_M104_help)
        self.function._rename(self.BASE_M109, self.RENAMED_M109, self.cmd_AFC_M109, self.cmd_AFC_M109_help)

    def print_version(self, console_only=False):
        """
        Calculated AFC git version and displays to console and log
        """
        import subprocess
        import os
        afc_dir  = os.path.dirname(os.path.realpath(__file__))
        git_hash = '_'
        git_commit_num = '_'
        try:
            git_hash = subprocess.check_output(['git', '-C', '{}'.format(afc_dir), 'rev-parse', '--short', 'HEAD']).decode('ascii').strip()
            git_commit_num = subprocess.check_output(['git', '-C', '{}'.format(afc_dir), 'rev-list', 'HEAD', '--count']).decode('ascii').strip()
        except:
            self.logger.debug(f"Error fetching repo info: {traceback.format_exc()}")

        string  = "AFC Version: v{}-{}-{}".format(AFC_VERSION, git_commit_num, git_hash)

        self.logger.info(string, console_only)

    def verify_macro_positions(self) -> str:
        """
        Verifies that cut, park, poop, kick, wipe positions are set correctly if these
        macros have been enabled in AFC.cfg file.

        :return str: If a position has not been updated error string is returned with
                     text informing the user they need to update their positions
        """
        error_str = ""
        tool_cut_obj = self.printer.lookup_object('gcode_macro _AFC_CUT_TIP_VARS', None)
        if (self.tool_cut
            and self.tool_cut_cmd == "AFC_CUT"
            and tool_cut_obj):
            pin_loc_xy = tool_cut_obj.variables.get('pin_loc_xy', None)
            if pin_loc_xy and pin_loc_xy == (-99,-99):
                error_str += 'tool_cut is set to True and variable_pin_loc_xy has not been updated.\n'
                error_str += 'Please update variable_pin_loc_xy in AFC\\AFC_Macro_Vars.cfg file.\n\n'

        park_obj = self.printer.lookup_object('gcode_macro _AFC_PARK_VARS', None)
        if (self.park
            and self.park_cmd == "AFC_PARK"
            and park_obj):
            park_loc_xy = park_obj.variables.get('park_loc_xy', None)
            if park_loc_xy and park_loc_xy == (-99,-99):
                error_str += 'park is set to True and variable_park_loc_xy has not been updated.\n'
                error_str += 'Please update variable_park_loc_xy in AFC\\AFC_Macro_Vars.cfg file.\n\n'

        poop_obj = self.printer.lookup_object('gcode_macro _AFC_POOP_VARS', None)
        if (self.poop
            and self.poop_cmd == "AFC_POOP"
            and poop_obj):
            purge_loc_xy = poop_obj.variables.get('purge_loc_xy', None)
            if purge_loc_xy and purge_loc_xy == (-99,-99):
                error_str += 'poop is set to True and variable_purge_loc_xy has not been updated.\n'
                error_str += 'Please update variable_purge_loc_xy in AFC\\AFC_Macro_Vars.cfg file.\n\n'

        kick_obj = self.printer.lookup_object('gcode_macro _AFC_KICK_VARS', None)
        if (self.kick
            and self.kick_cmd == "AFC_KICK"
            and kick_obj):
            kick_start_loc = kick_obj.variables.get('kick_start_loc', None)
            if kick_start_loc and kick_start_loc == (-99,-99,5):
                error_str += 'kick is set to True and variable_kick_start_loc has not been updated.\n'
                error_str += 'Please update variable_kick_start_loc in AFC\\AFC_Macro_Vars.cfg file.\n\n'

        wipe_obj = self.printer.lookup_object('gcode_macro _AFC_BRUSH_VARS', None)
        if (self.wipe
            and self.wipe_cmd == "AFC_BRUSH"
            and wipe_obj):
            brush_loc = wipe_obj.variables.get('brush_loc', None)
            if brush_loc and brush_loc == (-99,-99,-1):
                error_str += 'wipe is set to True and variable_brush_loc has not been updated.\n'
                error_str += 'Please update variable_brush_loc in AFC\\AFC_Macro_Vars.cfg file.\n\n'

        return error_str

    @property
    def td1_present(self):
        present = self._td1_present
        current_time = self.reactor.monotonic()
        if (self.printer.state_message == 'Printer is ready'
            and self.moonraker is not None
            and (current_time - self._last_td1_query) > 30 ):
            if not self.function.is_printing(check_movement=True):
                self._last_td1_query = current_time
                present = self.moonraker.check_for_td1()[1]
                self._td1_present = present

        return present

    def _reset_file_callback(self):
        """
        Set timer to check back to see if printer is printing. This is needed as file and print status is set after
        this callback.

        AFC errors are also reset as well as pause states are cleared in klipper's pause_resume module
        """
        self.in_print_timer = self.reactor.register_timer( self.in_print_reactor_timer, self.reactor.monotonic() + 5 )
        self.error.reset_failure()
        self.run_script('CLEAR_PAUSE', gcmd="sub_command")
        self.number_of_toolchanges = 0
        self.current_toolchange    = -1
        self.print_tool_temperatures = []
        if self.print_data_metadata:
            self.print_data_metadata.reset()
        for lane in self.lanes.values():
            lane.reset_tail_for_print()
        self.save_vars()

    def in_print_reactor_timer(self, eventtime):
        """
        Print timer callback to check if printer is currently in a print. If printer is in a print,
        current filename is looked up and metadata is pulled from moonraker to get total filament change
        count and per-tool temperatures. Also resyncs AFC's T(n) mapping from snapmaker's
        print_task_config, which does nothing on non-snapmaker printers. This runs here rather than
        off a print-start event so the printer has time to finish updating its own state first.

        Metadata is fetched asynchronously since this reactor timer runs while printing and shouldn't
        block on the HTTP round trip to moonraker. _finish_print_start runs once it's ready
        (or immediately if there's no moonraker to query). Once this is done timer callback is
        stopped and unregistered.
        """
        # Remove timer from reactor
        self.reactor.unregister_timer(self.in_print_timer)
        # Check to see if printer is printing and return filament
        in_print, print_filename = self.function.in_print(return_file=True)
        self.logger.debug("In print: {}, Filename: {}".format(in_print, print_filename))
        if in_print:
            self.number_of_toolchanges = 0
            if (self.moonraker is not None
                and self.print_data_metadata):
                self.print_data_metadata.query_filename(print_filename,
                                                        on_fetched=self._finish_print_start)
            else:
                self._finish_print_start()
            self.spool.resync_afc_mapping_from_extruder_map_table(gcmd="force_acquire")

        return self.reactor.NEVER

    def _finish_print_start(self) -> None:
        """
        Completes print-start moonraker file metadata query: applies the toolchange count and
        per-tool temperatures cached by print_data_metadata (if a query was made). Resets
        current_toolchange, and resets the current lane's fault-detection position.

        Runs either immediately from in_print_reactor_timer (no moonraker/print_data_metadata to
        query) or from the completion callback once print_data_metadata.query_filename()
        finishes fetching metadata.
        """
        if (self.moonraker is not None
            and self.print_data_metadata):
            self.number_of_toolchanges = self.print_data_metadata.tool_change_count
            self.print_tool_temperatures = self.print_data_metadata.tool_temperatures
        self.current_toolchange     = -1 # Reset
        self.logger.info("Total number of toolchanges set to {}".format(self.number_of_toolchanges))

        # Get current lane and update position to reset fault detection as sometimes
        # purging in PRINT_START can lead to false positive detections
        current_lane = self.function.get_current_lane_obj()
        if current_lane:
            if current_lane.buffer_obj is not None:
                current_lane.buffer_obj.update_filament_error_pos()

    def _get_default_material_temps(self, cur_lane):
        """
        Helper function to get material temperatures

        Defaults to min extrude temperature + 5 if nothing is found.

        Returns value that user has inputted if using spoolman, or tries to parse manually entered values
        in AFC.cfg and sees if a temperature exists for filament material.

        :param cur_lane: Current lane object
        :return tuple : float for temperature to heat extruder to,
                         bool True if user is using min_extruder_temp value
        """
        try:
            # Try to get default value from list, if it does not exist then default to min_extrude_temp + 5
            temp_value = [val for val in self.default_material_temps if 'default' in val][0].split(":")[1]
        except:
            temp_value = self.heater.min_extrude_temp + 5

        # True when using a fallback/default/min-derived temp instead of an explicit lane or
        # material-specific temp
        using_min_value = True
        if (cur_lane.extruder_temp is not None
            and cur_lane.extruder_temp > 0  # Keep 0 unset if min_extrude_temp is configured below zero.
            and cur_lane.extruder_temp > self.heater.min_extrude_temp):
            temp_value = cur_lane.extruder_temp
            using_min_value = False
        elif self.default_material_temps is not None and cur_lane.material is not None:
            lane_material = str(cur_lane.material).strip().lower()
            for mat in self.default_material_temps:
                m = mat.split(":")
                mat_key = m[0].strip().lower()
                # Use substring match for material name (case-insensitive, ignore whitespace)
                if mat_key in lane_material:
                    temp_value = m[1]
                    using_min_value = False
                    break
        return float(temp_value), using_min_value

    def _check_extruder_temp(self, cur_lane: AFCLane, no_wait: bool=False):
        """
        Helper function that check to see if extruder needs to be heated, and wait for hotend
        to get to temp if needed. During a print with per-tool temperatures available from the
        sliced file's metadata, target temp is looked up from `print_tool_temperatures` instead
        of the lane's configured/default material temp.
        """

        # Prepare extruder and heater.
        # This will need to be done a different way for multiple toolhead extruders
        extruder = cur_lane.extruder_obj.toolhead_extruder
        self.heater = extruder.get_heater()
        pheaters = self.printer.lookup_object('heaters')
        wait = False

        # If extruder can extrude, printing, tool temp is not set or check is disabled,
        #   return and do not update temperature.
        # Don't want to modify extruder temperature during prints, only want to modify/verify if
        # print_tool_temperatures have valid temperatures as its safe to set hotends to a value
        # based off extruder mapping since this is what the slicer will do anyways.
        if (self.heater.can_extrude
            and self.function.is_printing()
            and (self.disable_print_temp_check or not self.print_tool_temperatures)):
            return

        if (self.function.is_printing()
            and self.print_tool_temperatures):
            using_min_value = False
            target_temp = None
            try:
                # cur_lane.current_map is expected to be the tool number as "T<n>" (e.g. "T3"),
                # used here as the index into print_tool_temperatures from the sliced
                # file's metadata. Custom user-assigned maps may not follow this format.
                idx = int(str(cur_lane.current_map).lstrip("T"))
                if idx < 0: raise ValueError("Negative tool index")
                target_temp = self.print_tool_temperatures[idx]
            except IndexError as e:
                self.logger.info(
                    f"Could not resolve print_tool_temperatures index for lane {cur_lane.name}: "
                    f"{e}. Falling back to AFC lane temperature"
                )
                target_temp, using_min_value = self._get_default_material_temps(cur_lane)
            except (ValueError, TypeError, AttributeError) as e:
                # Logging lane.name/e rather than cur_lane.current_map here: if the error came from
                # resolving cur_lane.current_map itself, referencing it again would raise the same error.
                self.logger.info(
                    f"Could not resolve print_tool_temperatures index for lane {cur_lane.name}: {e}"
                )
                # Returning instead of trying to lookup from default material
                return

            if target_temp is None:
                self.logger.info(f"No print_tool_temperatures entry for lane {cur_lane.name}")
                # Returning instead of trying to lookup from default material,
                # don't want to modify extruder temperature to temperatures that could be wrong
                # during prints
                return
        else:
            target_temp, using_min_value = self._get_default_material_temps(cur_lane)

        current_temp = self.heater.get_temp(self.reactor.monotonic())

        # Check if the current temp is below the set temp, if it is heat to set temp
        if current_temp[0] < (self.heater.target_temp-self.temp_wait_tolerance):
            wait = False
            pheaters.set_temperature(extruder.get_heater(), current_temp[0])
            self.logger.info('Current temp {:.1f} is below set temp {}'.format(current_temp[0], target_temp))

        # Check to make sure temp is within +/-5 of target temp, not setting if temp is over target temp and using min_extrude_temp value
        need_lower = self.heater.target_temp >= (target_temp + self.temp_wait_tolerance) and not using_min_value
        need_heat  = self.heater.target_temp <= (target_temp - self.temp_wait_tolerance)
        # Skip lowering if disabled and the actual current temp is already sufficient for the target material
        skip_lower = need_lower and not self.lower_extruder_temp_on_change and current_temp[0] >= (target_temp - self.temp_wait_tolerance)
        if (need_heat or need_lower) and not skip_lower:
            wait = False if need_lower else True
            self.logger.info('Setting extruder temperature to {} {}'.format(target_temp, "and waiting for extruder to reach temperature" if wait else ""))
            pheaters.set_temperature(extruder.get_heater(), target_temp)

        if wait and not no_wait:
            self._wait_for_temp_within_tolerance(self.heater, target_temp, self.temp_wait_tolerance*2)

        return wait

    def capture_toolhead_temp(self, extruder: Optional[AFCExtruder]=None,
                              async_capture: bool=False) -> Optional[dict]:
        """
        Helper function to capture current toolhead target temperature when not printing.

        :param extruder: Pass in extruder to capture current toolhead temperature for, if no extruder
            is passed in, defaults to current active extruder.
        :param async_capture: Set to True to capture temp while printing, this is useful for capturing
            other toolhead hotends on toolchangers.

        :return dict with extruder and target_temp, or None if printing or restore_extruder_temp_on_load_or_unload is False
        """
        if not self.restore_extruder_temp_on_load_or_unload:
            return None

        if (self.function.is_printing()
            and not async_capture):
            return None

        if extruder is None:
            extruder = self.toolhead.get_extruder()
        heater = extruder.get_heater()
        return {"extruder": extruder, "target_temp": heater.target_temp}

    def restore_toolhead_temp(self, temp_state:dict, async_restore: bool=False) -> None:
        """
        Helper function to restore toolhead target temperature after load/unload when not printing AND restore_extruder_temp_on_load_or_unload is True

        :param temp_state: Dictionary containing extruder object and target_temp, or None
        :param async_restore: Set to True to restore while printing, this is useful for restoring
            other toolhead hotends on toolchangers.
        """
        if not self.restore_extruder_temp_on_load_or_unload:
            return

        if (self.function.is_printing()
            and not async_restore):
            return

        try:
            pheaters = self.printer.lookup_object('heaters')
            pheaters.set_temperature(temp_state["extruder"].get_heater(), temp_state["target_temp"], wait=False)
            self.logger.info(f"Restoring extruder temperature to {temp_state['target_temp']} for {temp_state['extruder'].name}")
        except Exception:
            self.logger.debug("Unable to restore extruder temperature")

    def _set_display_status(self, variable: str, value: bool, gcmd: AFCGcmd) -> None:
        """
        Best-effort notification of a display status change during tool-change
        actions (e.g. pushing new filament into the toolhead, retracting it back
        out). Calls the user-defined _AFC_DISPLAY_STATUS macro (if any) with the
        changed variable/value as params, letting any display integration (KNOMI
        or otherwise) decide what to do with it. No-ops silently if the user
        hasn't defined that macro, since this is purely cosmetic and must never
        affect the actual load/unload sequence.

        :param variable: Name of the status variable that changed
        :param value: True/False the variable changed to
        :param gcmd: command context to run the macro through, if any
        """
        if 'gcode_macro _AFC_DISPLAY_STATUS' in self.printer.objects:
            try:
                self.run_script(
                    f"_AFC_DISPLAY_STATUS VARIABLE={variable} VALUE={value}", gcmd=gcmd)
            except Exception:
                self.logger.debug("_AFC_DISPLAY_STATUS macro raised an error")

    def _set_quiet_mode(self, val):
        """
        Helper function to set quiet mode to on or off

        :param val: on or off switch
        """
        if self.show_quiet_mode:
            self.quiet_switch.sensor_enabled = val
            self.quiet_switch.filament_present = val
        else:
            self.quiet_mode = val

    def _get_quiet_mode(self):
        """
        Helper function to return if quiet is on or off

        :return Returns current state of quiet switch
        """
        if self.show_quiet_mode:
            try:
                state = self.quiet_switch.sensor_enabled
                self.quiet_switch.filament_present = state
                return state
            except:
                return False
        else:
            return self.quiet_mode

    def get_bypass_state(self):
        """
        Helper function to return if filament is present in bypass sensor

        :return Returns current state of bypass sensor. If bypass sensor does not exist, always returns False
        """
        bypass_state = False

        try:
            if 'virtual' in self.bypass.name:
                bypass_state = self.bypass.sensor_enabled

                # Make sure lane is not loaded before enabling virtual bypass, force switch
                # to disabled if a lane is loaded
                if bypass_state and self.current is not None:
                    self.logger.error(f"Cannot set virtual bypass, {self.current} is currently loaded.")
                    self.bypass.sensor_enabled = False
                    return False

                # Update filament present to match enable button so it updates in guis
                self.bypass.filament_present = bypass_state

                if self.bypass_last_state != bypass_state:
                    self.bypass_last_state = bypass_state
                    self.save_vars()

            else:
                bypass_state = self.bypass.filament_present
        except:
            pass

        return bypass_state

    def _refuse_during_calibration(self, gcmd: AFCGcmd) -> bool:
        """
        Reports an error while a dock path calibration has the toolhead in a dock, where homing
        or a lift could damage it.

        :param gcmd: command context the error is reported through
        :return bool: True if a calibration is running and the toolhead must not be moved
        """
        return any(unit.refuse_during_calibration(gcmd) for unit in self.units.values())

    def _check_bypass(self, unload: bool=False, *, gcmd: AFCGcmd) -> bool:
        """
        Helper function that checks if bypass has filament loaded

        :param unload: Set True if user is trying to unload, when set to True and filament is loaded AFC runs users renamed stock UNLOAD_FILAMENT macro
        :param gcmd: command context to run the unload macro through, if any
        :return bool: Returns true if filament is present in sensor
        """
        try:
            if self.get_bypass_state():
                if unload:
                    self.logger.info("Bypass detected, calling manual unload filament routine")
                    self._set_display_status('retraction', True, gcmd=gcmd)
                    try:
                        self.run_script(self.RENAMED_UNLOAD_FILAMENT, gcmd=gcmd)
                    finally:
                        self._set_display_status('retraction', False, gcmd=gcmd)
                    self.logger.info("Filament unloaded")
                else:
                    msg = "Filament loaded in bypass, not doing tool load"
                    # If printing report as error, only pause if in a print and bypass_pause variable is True
                    self.error.AFC_error(msg, pause=(self.function.in_print() and self.bypass_pause),
                                         stack_name=inspect.currentframe().f_back.f_code.co_name,
                                         gcmd=gcmd)
                return True
        except:
            pass
        return False

    def run_script(self, script: str, gcmd: AFCGcmd) -> None:
        """
        Run a gcode script, acquiring the gcode mutex only if not already held.

        :param script: gcode script to run
        :param gcmd: command context the script is run through: a real gcmd, `"callback"` for a true
            async context with no mutex held (hardware/sensor callbacks, reactor timers, deferred
            completion callbacks), `"sub_command"` for an event handler fired synchronously from
            inside another command's own gcode context (which can't release the mutex until this
            call stack returns to it), or `"force_acquire"`, same as `"callback"` but always run
            through `gcode.run_script()` regardless of Kalico's capabilities
        """
        if gcmd == "sub_command":
            # The caller guarantees the mutex is already held by its own
            # enclosing synchronous command context.
            self.gcode.run_script_from_command(script)
        elif (self._rsfc_accepts_gcmd
              or gcmd == "force_acquire"):
            # force_acquire always takes this branch, even on older Kalico/Klipper, since it must
            # never fall back to run_script_from_command() below.
            if (gcmd == "callback"
                or gcmd == "force_acquire"):
                # run_script_from_command() with no gcmd would create a legacy g-code context on new
                # Kalico; a later recursive run_script call through that context hits the mutex
                # error again.
                self.gcode.run_script(script)
            else:
                gcmd.run_script(script)
        else:
            self.gcode.run_script_from_command(script)

    cmd_AFC_TOGGLE_MACRO_help = "Enable/disable TOOL_CUT/PARK/POOP/KICK/WIPE/FORM_TIP macros"
    cmd_AFC_TOGGLE_MACRO_options = {"TOOL_CUT": {"type": "int", "default": 0},
                                    "PARK": {"type": "int", "default": 0},
                                    "POOP": {"type": "int", "default": 0},
                                    "KICK": {"type": "int", "default": 0},
                                    "WIPE": {"type": "int", "default": 0},
                                    "FORM_TIP": {"type": "int", "default": 0}}
    def cmd_AFC_TOGGLE_MACRO(self, gcmd):
        """
        Enable/disable TOOL_CUT/PARK/POOP/KICK/WIPE/FORM_TIP macros.

        Usage
        -------
        `AFC_TOGGLE_MACRO TOOL_CUT=<0/1> PARK=<0/1> POOP=<0/1> KICK=<0/1> WIPE=<0/1> FORM_TIP=<0/1> `

        Example
        -------
        ```
        AFC_TOGGLE_MACRO TOOL_CUT=0
        ```
        """
        self.tool_cut = bool(gcmd.get_int("TOOL_CUT", self.tool_cut, minval=0, maxval=1))
        self.park = bool(gcmd.get_int("PARK", self.park, minval=0, maxval=1))
        self.kick = bool(gcmd.get_int("KICK", self.kick, minval=0, maxval=1))
        self.poop = bool(gcmd.get_int("POOP", self.poop, minval=0, maxval=1))
        self.wipe = bool(gcmd.get_int("WIPE", self.wipe, minval=0, maxval=1))
        self.form_tip = bool(gcmd.get_int("FORM_TIP", self.form_tip, minval=0, maxval=1))

        self.logger.info("Tool Cut {}, Park {}".format(self.tool_cut, self.park))
        self.logger.info("Kick {}, Poop {}".format(self.kick, self.poop))
        self.logger.info("Wipe {}, Form tip {}".format(self.wipe, self.form_tip))

    cmd_AFC_QUIET_MODE_help = "Set quiet mode speed and enable/disable quiet mode"
    cmd_AFC_QUIET_MODE_options = {"SPEED": {"type": "float", "default": 50},
                                  "ENABLE": {"type": "int", "default": 0}}
    def cmd_AFC_QUIET_MODE(self, gcmd):
        """
        Set lower speed on any filament moves.

        Mainly this would be used to turn down motor noise during late quiet runs. Only exceptions are during bowden calibration and lane reset, which are manually triggered

        Usage
        -------
        `AFC_QUIET_MODE SPEED=<new quietmode speed> ENABLE=<1 or 0>`

        Example
        -------
        ```
        AFC_QUIET_MODE SPEED=75 ENABLE=1
        ```
        """
        self._set_quiet_mode(bool(gcmd.get_int("ENABLE", self._get_quiet_mode(), minval=0, maxval=1)))
        self.quiet_moves_speed = gcmd.get_float("SPEED", self.quiet_moves_speed, minval=10, maxval=400)
        self.logger.info("QuietMode {}, max speed of {} mm/sec".format(self._get_quiet_mode(), self.quiet_moves_speed))

    cmd_UNSET_LANE_LOADED_help = "Removes active lane loaded from toolhead loaded status"
    def cmd_UNSET_LANE_LOADED(self, gcmd):
        """
        Unsets the current lane from AFC loaded status.

        Mainly this would be used if AFC thinks that there is a lane loaded into the toolhead but nothing is actually
        loaded.

        Usage
        -------
        `UNSET_LANE_LOADED`

        Example
        -------
        ```
        UNSET_LANE_LOADED
        ```
        """
        self.function.unset_lane_loaded(gcmd)

    cmd_SET_AFC_TOOLCHANGES_help = "Sets number of toolchanges for AFC to keep track of"
    def cmd_SET_AFC_TOOLCHANGES(self, gcmd):
        """
        This macro can be used to set the total number of tool changes from the slicer. AFC will keep track of tool changes and print out
        the current tool change number when a T(n) command is called from G-code.

        The following call can be added to the slicer by adding the following lines to the Change filament G-code section in your slicer.

        You may already have `T[next_extruder]`, just make sure the tool change call is after your T(n) call:

        `T[next_extruder] { if toolchange_count == 1 }SET_AFC_TOOLCHANGES TOOLCHANGES=[total_toolchanges]{endif }`

        The following can also be added to your `PRINT_END` section in your slicer to set the number of tool changes back to zero:

        `SET_AFC_TOOLCHANGES TOOLCHANGES=0`

        Usage
        -----
        `SET_AFC_TOOLCHANGES TOOLCHANGES=<number>`

        Example
        -------
        ```
        SET_AFC_TOOLCHANGES TOOLCHANGES=100
        ```

        """
        number_of_toolchanges  = gcmd.get_int("TOOLCHANGES")
        if number_of_toolchanges > 0:
            warning_text  = "Please remove SET_AFC_TOOLCHANGES from your slicers 'Change Filament G-Code' section as SET_AFC_TOOLCHANGES "
            warning_text += "is now deprecated and number of toolchanges will be fetched from files metadata in moonraker when a print starts.\n"
            warning_text += "Verify that moonrakers version is at least v0.9.3-64 to utilize this feature."
            self.logger.info(f"<span class=warning--text>{warning_text}</span>")
            self.message_queue.append((warning_text, "warning"))

    cmd_LANE_MOVE_help = "Lane Manual Movements"
    cmd_LANE_MOVE_options = {"LANE": {"type": "string", "default": "lane1"}, "DISTANCE": {"type": "int", "default": 20}, "FORCE": {"type": "int", "default": 0}}
    def cmd_LANE_MOVE(self, gcmd):
        """
        This function handles the manual movement of a specified lane. It retrieves the lane
        specified by the 'LANE' parameter and moves it by the distance specified by the 'DISTANCE' parameter.

        Distance's lower than 200 moves extruder at short_move_speed/accel, values above 200 move extruder at long_move_speed/accel

        The 'FORCE' parameter overrides the is_printing() check, use with caution. Enable when not
        paused (e.g. in a macro) to move a lane independent of the toolhead extruder.

        Usage
        -----
        `LANE_MOVE LANE=<lane> DISTANCE=<distance> FORCE=<0/1>`

        Example
        -----
        ```
        LANE_MOVE LANE=lane1 DISTANCE=100
        ```
        """
        force = gcmd.get_int('FORCE', 0) == 1
        if self.function.is_printing() and not force:
            self.error.AFC_error("Cannot move lane while printer is printing",
                                 pause=False, gcmd=gcmd)
            return
        lane = gcmd.get('LANE', None)
        distance = gcmd.get_float('DISTANCE', 0)

        if distance == 0:
            self.error.AFC_error("Distance to move cannot be zero", pause=False, gcmd=gcmd)
            return

        if lane not in self.lanes:
            self.logger.info('{} Unknown'.format(lane))
            return
        cur_lane = self.lanes[lane]
        self.current_state = State.MOVING_LANE

        speed_mode = SpeedMode.SHORT
        if abs(distance) >= 200: speed_mode = SpeedMode.LONG

        cur_lane.set_load_current(gcmd=gcmd) # Making current is set correctly when doing lane moves
        cur_lane.move_advanced(distance, speed_mode, assist_active = AssistActive.YES, gcmd=gcmd)
        cur_lane.do_enable(False)
        self.current_state = State.IDLE
        cur_lane.unit_obj.return_to_home(gcmd=gcmd)
        # Put CAM back to lane if it is loaded to the toolhead
        self.function.select_loaded_lane(gcmd=gcmd)

    def _get_resume_speed(self):
        """
        Common function for return resume speed
        """
        return self.resume_speed if self.resume_speed > 0 else self.speed

    def _get_resume_speedz(self):
        """
        Common function for return resume z speed
        """
        return self.resume_z_speed if self.resume_z_speed > 0 else self.speed

    def limit_z_height(self, z_pos: float) -> float:
        """
        Limits a gcode z position so the toolhead does not exceed max height.

        :param z_pos: Gcode z position to move to
        :return float: Z position, at most 1mm below the z maximum. Lower when the mounted tool's
            z offset and the bed mesh add more than 1mm
        """
        toolhead_status = self.toolhead.get_status(0)
        # What the move transforms add at the current position: the mounted tool's z offset and
        # the bed mesh. A tool swap resets the last position, so this is the new tool's offset.
        z_offset = self.toolhead.get_position()[2] - self.gcode_move.last_position[2]
        bed_mesh = self.printer.lookup_object("bed_mesh", None)
        mesh = bed_mesh.get_mesh() if bed_mesh is not None else None
        if mesh is not None:
            # The highest mesh point, so an XY move at the limited height stays in range too
            tool_z_offset = mounted_tool_offsets(self.gcode_move.move_transform)[2]
            z_offset = max(z_offset, tool_z_offset + mesh.get_z_range()[1])
        max_z: float = toolhead_status['axis_maximum'][2]
        return min(max_z - 1, limit_to_axis_range(z_pos, z_offset, 2, toolhead_status))

    def move_z_pos(self, z_amount: float, string: str="", wait_moves: bool=False,
                   lowest_z: Optional[float]=None) -> float:
        """
        Common function helper to lift z, also does a check for max z so toolhead does not exceed
        max height. Only lowers the toolhead when `lowest_z` allows it, even when the max z check
        limits the lift.

        :param z_amount: Gcode z position to lift to
        :param string: String to write to log, this can be used
        :param wait_moves: Set to True to wait on toolhead moves to finish before moving on
        :param lowest_z: Lowest gcode z position to move to, None for the current height

        :return newpos: Position list with updated z position
        """
        newpos = self.gcode_move.last_position
        if lowest_z is None:
            lowest_z = newpos[2]
        newpos[2] = max(lowest_z, self.limit_z_height(z_amount))

        self.gcode_move.move_with_transform(newpos, self._get_resume_speedz())

        if wait_moves:
            self.toolhead.wait_moves()

        self.function.log_toolhead_pos(f"move_z_pos({string}): ")

        return newpos[2]

    def move_e_pos( self, e_amount, speed, log_string="", wait_tool=False):
        """
        Common function helper to move extruder position

        :param e_amount: Amount to move extruder either positive(extruder) or negative(retract)
        :param speed: Speed to perform move at
        :param log_string: Additional string or name to log to logger when recording toolhead
            position in log
        :param wait_tool: Set to True to wait on toolhead moves
        """
        newpos = self.gcode_move.last_position
        newpos[3] += e_amount

        self.gcode_move.move_with_transform(newpos, speed)

        if wait_tool: self.toolhead.wait_moves()

    def save_pos(self):
        """
        Only save previous location on the first toolchange call to keep an error state from
        overwriting the location
        """
        if not self.function.is_homed(for_move=True):
            self.function.log_toolhead_pos(
                f"Not Saving unhomed position, Error State: {self.error_state}, "
                f"Is Paused {self.function.is_paused()}, Position_saved {self.position_saved}, "
                f"in toolchange: {self.in_toolchange}, POS: "
            )
            return
        if not self.in_toolchange:
            if (self.position_saved
                and self.position_saved_for_pause
                and not self.function.is_paused()):
                # This pause was cleared without going through AFC_RESUME, so the
                # snapshot is stale. Discard it rather than restore an old position.
                self.logger.debug("Discarding stale saved position from an abandoned pause")
                self.position_saved           = False
                self.position_saved_for_pause = False
            if (not self.error_state
                and not self.function.is_paused()
                and not self.position_saved):
                self.position_saved         = True
                self.last_toolhead_position = self.toolhead.get_position()
                self.base_position          = list(self.gcode_move.base_position)
                self.last_gcode_position    = list(self.gcode_move.last_position)
                self.homing_position        = list(self.gcode_move.homing_position)
                # What bed mesh and similar transforms add at this position, without tool offsets
                tool_offsets = mounted_tool_offsets(self.gcode_move.move_transform)
                self.saved_correction       = [
                    self.last_toolhead_position[i] - self.last_gcode_position[i] - tool_offsets[i]
                    for i in range(3)]
                self.speed                  = self.gcode_move.speed
                self.speed_factor           = self.gcode_move.speed_factor
                self.absolute_coord         = self.gcode_move.absolute_coord
                self.absolute_extrude       = get_gcode_absolute_extrude(self.gcode_move)
                self.extrude_factor         = self.gcode_move.extrude_factor
                # Only rounded for the log message below, stored position values keep full precision
                msg = f"Saving position {round_floats(self.last_toolhead_position)}"
                msg += f" Base position: {round_floats(self.base_position)}"
                msg += f" last_gcode_position: {round_floats(self.last_gcode_position)}"
                msg += f" homing_position: {round_floats(self.homing_position)}"
                msg += f" speed: {round_floats(self.speed)}"
                msg += f" speed_factor: {round_floats(self.speed_factor)}"
                msg += f" absolute_coord: {self.absolute_coord}"
                msg += f" absolute_extrude: {self.absolute_extrude}"
                msg += f" extrude_factor: {round_floats(self.extrude_factor)}\n"
                self.logger.debug(msg)
            else:
                self.function.log_toolhead_pos(
                    f"Not Saving, Error State: {self.error_state}, "
                    f"Is Paused {self.function.is_paused()}, "
                    f"Position_saved {self.position_saved}, POS: "
                )
        else:
            self.function.log_toolhead_pos(
                f"Not Saving In a toolchange, Error State: {self.error_state}, "
                f"Is Paused {self.function.is_paused()}, Position_saved {self.position_saved}, "
                f"in toolchange: {self.in_toolchange}, POS: "
            )

    def _limited_restore_position(self) -> List[float]:
        """
        Saved gcode position, limited to the axis range for the tool that is now mounted. Its
        offsets can differ from those of the tool the position was saved with.

        :return List[float]: X, Y and Z position, as saved when the tool did not change
        """
        tool_offsets = mounted_tool_offsets(self.gcode_move.move_transform)
        toolhead_status = self.toolhead.get_status(0)
        restore_position: List[float] = []
        for i, axis in enumerate("XYZ"):
            saved = self.last_gcode_position[i]
            limited = limit_to_axis_range(saved, self.saved_correction[i] + tool_offsets[i], i,
                                          toolhead_status, self.last_toolhead_position[i])
            if limited != saved:
                self.logger.info(f"Restoring {axis} to {limited:.3f} instead of {saved:.3f}, "
                                 "which is out of range for the mounted tool")
            restore_position.append(limited)
        return restore_position

    def restore_pos(self, move_z_first=True):
        """
        restore_pos function restores the previous saved position, speed and coord type. The resume uses
        the z_hop value to lift, move to previous x,y coords, then lower to saved z position.
        The position is limited to the axis range when the tool changed since it was saved.

        :param move_z_first: Enable to move z before moving x,y
        """
        # Only restore position if a valid position was saved, otherwise just return
        if not self.position_saved:
            self.function.log_toolhead_pos(
                f"Not restoring position, Error State: {self.error_state}, "
                f"Is Paused {self.function.is_paused()}, Position_saved {self.position_saved}, "
                f"in toolchange: {self.in_toolchange}, POS: "
            )
            return

        # Only rounded for the log message below, restore logic below uses full precision
        msg = f"Restoring Position {round_floats(self.last_toolhead_position)}"
        msg += f" Base position: {round_floats(self.base_position)}"
        msg += f" last_gcode_position: {round_floats(self.last_gcode_position)}"
        msg += f" homing_position: {round_floats(self.homing_position)}"
        msg += f" speed: {round_floats(self.speed)}"
        msg += f" speed_factor: {round_floats(self.speed_factor)}"
        msg += f" absolute_coord: {self.absolute_coord}"
        msg += f" absolute_extrude: {self.absolute_extrude}"
        msg += f" extrude_factor: {round_floats(self.extrude_factor)}\n"
        self.logger.debug(msg)
        self.function.log_toolhead_pos("Resume initial pos: ")

        self.current_state = State.RESTORING_POS
        newpos = self.gcode_move.last_position

        restore_position = self._limited_restore_position()

        # Move toolhead to previous z location with z-hop added. Without move_z_first z only
        # moves when the toolhead is too high to travel back in range
        travel_z = restore_position[2] + self.z_hop if move_z_first else newpos[2]
        if (move_z_first
            or self.limit_z_height(travel_z) < travel_z):
            newpos[2] = self.move_z_pos(travel_z, "restore_pos", lowest_z=restore_position[2])

        # Move to previous x,y location
        newpos[:2] = restore_position[:2]
        self.gcode_move.move_with_transform(newpos, self._get_resume_speed() )
        self.function.log_toolhead_pos("Resume prev xy: ")

        # Update GCODE STATE variables
        self.gcode_move.base_position       = list(self.base_position)
        self.gcode_move.homing_position     = list(self.homing_position)

        # Restore absolute coords
        self.gcode_move.absolute_coord      = self.absolute_coord
        set_gcode_absolute_extrude(self.gcode_move, self.absolute_extrude)
        self.gcode_move.extrude_factor      = self.extrude_factor
        self.gcode_move.speed               = self.speed
        self.gcode_move.speed_factor        = self.speed_factor

        # Restore the relative E position
        e_diff = self.gcode_move.last_position[3] - self.last_gcode_position[3]
        self.gcode_move.base_position[3] += e_diff
        self.gcode_move.last_position[:3] = restore_position

        # Return to previous xyz
        self.gcode_move.move_with_transform(self.gcode_move.last_position,
                                            self._get_resume_speedz() )
        self.function.log_toolhead_pos(
            f"Resume final z, Error State: {self.error_state}, Is Paused {self.function.is_paused()}, "
            f"Position_saved {self.position_saved}, in toolchange: {self.in_toolchange}, POS: "
        )

        self.current_state = State.IDLE
        self.position_saved           = False
        self.position_saved_for_pause = False

    def save_vars(self) -> None:
        """
        save_vars function saves lane variables to var file and prints with indents to
                  make it more readable for users
        """

        # Return early if prep is not done so that file is not overridden until prep is at least done
        if not self.prep_done: return
        str = {}
        for UNIT in self.units.keys():
            cur_unit=self.units[UNIT]
            str[cur_unit.name]={}
            name=[]
            for NAME in cur_unit.lanes:
                cur_lane=self.lanes[NAME]
                str[cur_unit.name][cur_lane.name]=cur_lane.get_status(save_to_file=True)
                name.append(cur_lane.name)

        str["system"]={}
        str["system"]['current_load']= self.current
        str["system"]['num_units'] = len(self.units)
        str["system"]['num_lanes'] = len(self.lanes)
        str["system"]['num_extruders'] = len(self.tools)
        str["system"]["extruders"]={}
        str["system"]["bypass"] = {"enabled": self.get_bypass_state() }

        for extrude in self.tools.keys():
            cur_extruder = self.tools[extrude]
            str["system"]["extruders"][cur_extruder.name]={}
            str["system"]["extruders"][cur_extruder.name]['lane_loaded'] = cur_extruder.lane_loaded
            if getattr(cur_extruder, "tool_start", None) == "virtual":
                extruder_entry = str["system"]["extruders"][cur_extruder.name]
                extruder_entry['virtual_tool_start'] = bool(cur_extruder.tool_start_state)

        mounted_tools = {unit.name: {"mounted_tool": unit.mounted_tool_name()}
                         for unit in self.units.values()
                         if unit.persist_active_tool}
        if mounted_tools:
            str["system"]["toolchangers"] = mounted_tools

        # Handing off to the background writer thread so a slow disk doesn't
        # block the reactor; queue.put_nowait never blocks the caller here
        self._var_write_queue.put_nowait(str)

    def join_threads(self) -> None:
        """
        Method is called when a klipper:disconnect happens so that all threads can be cleaned up
        correctly
        """
        self._var_write_queue.put_nowait(self.sentinel)
        self._var_write_thread_wait = False
        self._var_write_thread.join()
        if self.moonraker is not None:
            self.moonraker.join_thread()

    def _var_write_worker(self) -> None:
        """
        Background thread loop that pulls queued save_vars() values and
        writes them to VarFile.unit file in the order they were queued. Runs for
        the life of the process (daemon thread) so it needs no explicit shutdown.
        """
        try:
            thread_name = threading.current_thread().name
            chelper.get_ffi()[1].set_thread_name(thread_name.encode("utf-8"))
        except:
            pass

        while self._var_write_thread_wait:
            data = self._var_write_queue.get()
            if data is self.sentinel:
                return
            self._write_vars_snapshot(data)

    def _write_vars_snapshot(self, data: dict) -> None:
        """
        Writes a single save_vars() values to VarFile.unit. Called from the
        background writer thread, so a slow disk only blocks that thread and
        not the reactor.

        :param data: Dictionary of lane/unit/system state to write to VarFile.unit
        """
        try:
            # Writing to temp directory first and them renaming to correct file so that a file
            # does not get half written if klipper decides to crash in the middle of AFC writing
            # to file.
            target_file = self.VarFile + '.unit'
            temp_path = target_file + ".tmp"
            with open(temp_path, 'w') as f:
                f.write(json.dumps(data, indent=4))
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_path, target_file)
        except Exception as e:
            err = f"Error:{e}\n{traceback.format_exc()}"
            # Push back onto the reactor thread before logging: AFC_logger
            # touches gcode/webhooks state that isn't safe to call from here
            self.reactor.register_async_callback(
                lambda et, err=err: self._log_save_vars_error(err))

    def _log_save_vars_error(self, err: str) -> None:
        """
        Logs a save_vars file-write failure. Called back on the reactor thread
        via register_async_callback since the write happens on a background thread.

        :param err: Formatted error/traceback string to log
        """
        self.logger.error("Error happened when trying to save variables, check AFC.log for error")
        self.logger.debug(err, only_debug=True)

    # HUB COMMANDS
    cmd_HUB_LOAD_help = "Load lane into hub"
    def cmd_HUB_LOAD(self, gcmd):
        """
        This function handles the loading of a specified lane into the hub. It performs
        several checks and movements to ensure the lane is properly loaded.

        Usage
        -----
        `HUB_LOAD LANE=<lane>`

        Example
        -----
        ```
        HUB_LOAD LANE=lane1
        ```
        """
        # TODO: Add a check to make sure hub is not already loaded
        if self.function.is_printing():
            self.error.AFC_error("Cannot load lane to hub while printer is printing",
                                 pause=False, gcmd=gcmd)
            return

        lane = gcmd.get('LANE', None)
        if lane not in self.lanes:
            self.logger.info('{} Unknown'.format(lane))
            return
        cur_lane = self.lanes[lane]
        cur_hub = cur_lane.hub_obj
        if not cur_lane.prep_state: return
        cur_lane.status = AFCLaneState.HUB_LOADING
        if not cur_lane.load_state:
            while not cur_lane.load_state:
                # TODO: add timout routine here
                cur_lane.move_to(cur_hub.move_dis, SpeedMode.SHORT,
                                 endstop=cur_lane.load_es,
                                 assist_active=AssistActive.DYNAMIC,
                                 use_homing=self.homing_enabled, gcmd=gcmd)

        if not cur_lane.loaded_to_hub:
            dist_to_hub = cur_lane.dist_hub
            if self.homing_enabled:
                dist_to_hub = cur_lane.dist_hub + cur_hub.move_dis
            cur_lane.unit_obj.move_to_hub(cur_lane, dist_to_hub, MoveDirection.POS,
                                          self.homing_enabled, gcmd=gcmd)

        while not cur_hub.state:
            # TODO: add timout routine here
            cur_lane.unit_obj.move_to_hub(cur_lane, cur_hub.move_dis, MoveDirection.POS,
                                          self.homing_enabled, gcmd=gcmd)

        cur_lane.move_to(cur_hub.hub_clear_move_dis*MoveDirection.NEG, SpeedMode.HUB,
                         assist_active=AssistActive.YES, use_homing=False, gcmd=gcmd)

        cur_lane.status = AFCLaneState.NONE
        cur_lane.do_enable(False)
        cur_lane.loaded_to_hub = True
        self.save_vars()
        cur_lane.unit_obj.return_to_home(gcmd=gcmd)
        # Put CAM back to lane if its loaded to toolhead
        self.function.select_loaded_lane(gcmd=gcmd)

    cmd_LANE_UNLOAD_help = "Unload lane from extruder"
    def cmd_LANE_UNLOAD(self, gcmd):
        """
        This function handles the unloading of a specified lane from the extruder. It performs
        several checks and movements to ensure the lane is properly unloaded.

        Usage
        -----
        `LANE_UNLOAD LANE=<lane>`

        Example
        -----
        ```
        LANE_UNLOAD LANE=lane1
        ```

        """
        if self.function.is_printing():
            self.error.AFC_error("Cannot eject lane while printer is printing",
                                 pause=False, gcmd=gcmd)
            return

        lane = gcmd.get('LANE', None)
        if lane not in self.lanes:
            self.logger.info('{} Unknown'.format(lane))
            return
        cur_lane = self.lanes[lane]
        self.LANE_UNLOAD( cur_lane, gcmd=gcmd )

    def LANE_UNLOAD(self, cur_lane: AFCLane, gcmd: AFCGcmd):
        """
        Ejects a lane's filament back out of the unit, when the lane is not in use.

        Refusals are logged as warnings so they reach the message queue, and from there
        AFC.message in get_status. Clients cannot see them otherwise: this method never
        raises, so a refused eject and a completed one look identical from the outside.

        :param cur_lane: AFCLane object for the lane to eject
        :param gcmd: command context to run the current-change macro through, if any
        """
        # TODO: update this to unload from toolhead and move all the way back to load
        # when homing is enabled

        self.current_state = State.EJECTING_LANE

        # TODO: add a check for multi-tools to verify lane is not loaded to toolhead before trying to unload
        if (cur_lane.name != cur_lane.extruder_obj.lane_loaded
		    and not cur_lane.extruder_obj.is_standalone()):
            # Setting status as ejecting so if filament is removed and de-activates the prep sensor while
            # extruder motors are still running it does not trigger infinite spool or pause logic
            # once user removes filament lanes status will go to None
            cur_lane.unit_obj.lane_unloading(cur_lane, gcmd=gcmd)
            cur_lane.status = AFCLaneState.EJECTING
            self.save_vars()

            # Calling unit specific eject function
            cur_lane.unit_obj.eject_lane(cur_lane, gcmd=gcmd)

            cur_lane.loaded_to_hub = False
            cur_lane.status = AFCLaneState.NONE
            cur_lane.unit_obj.return_to_home(gcmd=gcmd)
            # Put CAM back to lane if its loaded to toolhead
            self.function.select_loaded_lane(gcmd=gcmd)
            self.save_vars()

            # Removing spool from vars since it was ejected
            self.spool.set_spoolID(cur_lane, None, gcmd=gcmd)
            self.logger.info("LANE {} eject done".format(cur_lane.name))
            cur_lane.unit_obj.lane_unloaded(cur_lane, gcmd=gcmd)
        elif cur_lane.extruder_obj.is_standalone() and cur_lane.extruder_obj.lane_loaded:
            cur_lane.status = AFCLaneState.EJECTING
            cur_lane.extruder_obj.load_unload_sequence(cur_lane.extruder_obj.tool_stn_unload*-1,
                                                       gcmd=gcmd)
            self.save_vars()

        elif cur_lane.name == cur_lane.extruder_obj.lane_loaded:
            self.logger.warning(f"LANE {cur_lane.name} is loaded in toolhead, can't unload. "
                                "Run TOOL_UNLOAD first.")
        else:
            # Standalone extruder with nothing loaded: no arm above applies, so the lane
            # is left untouched. Warn rather than return silently.
            self.logger.warning(f"LANE {cur_lane.name} not ejected: standalone extruder "
                                "reports no lane loaded.")

        self.current_state = State.IDLE

    def do_poop_kick_wipe(self, cur_lane: AFCLane, cur_extruder: AFCExtruder, *,
                          purge_length: Optional[float]=None, gcmd: AFCGcmd):
        """
        Helper method for easily calling poop,kick,wipe macros. Macros only run if users have them
        enabled

        :param cur_lane: Current lane that is in toolhead
        :param cur_extruder: Current active toolhead extruder
        :param purge_length: Length to purge filament
        :param gcmd: command context to run the macros through, if any
        """
        if self.poop:
            if purge_length is not None:
                self.run_script(
                    f"{self.poop_cmd} PURGE_LENGTH={purge_length} EXTRUDER={cur_extruder.name}",
                    gcmd=gcmd)
            else:
                self.run_script(f"{self.poop_cmd} EXTRUDER={cur_extruder.name}", gcmd=gcmd)


            self.afcDeltaTime.log_with_time("TOOL_LOAD: After poop")
            self.function.log_toolhead_pos()

            if self.wipe:
                self.run_script(f"{self.wipe_cmd} EXTRUDER={cur_extruder.name}", gcmd=gcmd)
                self.afcDeltaTime.log_with_time("TOOL_LOAD: After first wipe")
                self.function.log_toolhead_pos()

        if self.kick:
            self.run_script(f"{self.kick_cmd} EXTRUDER={cur_extruder.name}", gcmd=gcmd)
            self.afcDeltaTime.log_with_time("TOOL_LOAD: After kick")
            self.function.log_toolhead_pos()

        if self.wipe:
            self.run_script(f"{self.wipe_cmd} EXTRUDER={cur_extruder.name}", gcmd=gcmd)
            self.afcDeltaTime.log_with_time("TOOL_LOAD: After second wipe")
            self.function.log_toolhead_pos()

        # Wait for moves to finish
        self.toolhead.wait_moves()
        # Always clear since some people could have poop turned off
        cur_lane.need_purge = False

    cmd_TOOL_LOAD_help = "Load lane into tool"
    def cmd_TOOL_LOAD(self, gcmd):
        """
        This function handles the loading of a specified lane into the tool. It retrieves
        the lane specified by the 'LANE' parameter and calls the TOOL_LOAD method to perform
        the loading process.

        Optionally setting PURGE_LENGTH parameter to pass a value into poop macro.

        Usage
        -----
        `TOOL_LOAD LANE=<lane> PURGE_LENGTH=<purge_length>(optional value)`

        Example
        -----
        ```
        TOOL_LOAD LANE=lane1 PURGE_LENGTH=80
        ```
        """
        lane = gcmd.get('LANE', None)
        if lane not in self.lanes:
            self.logger.info('{} Unknown'.format(lane))
            return

        cur_lane = self.lanes[lane]
        if cur_lane.extruder_obj.lane_loaded == cur_lane.name:
            self.error.AFC_error("Not loading {}, already loaded".format(lane),
                                 pause=self.function.in_print(), gcmd=gcmd)
            return

        purge_length = gcmd.get('PURGE_LENGTH', None)

        if not self.TOOL_LOAD(cur_lane, purge_length, gcmd=gcmd):
            # Error happened, reset toolchanges without error count
            # and increase load error count
            if self.afc_stats is not None:
                self.afc_stats.increase_load_error_count(self)

    def TOOL_LOAD(self, cur_lane: AFCLane, purge_length: Optional[float]=None,
                  set_start_time: bool=False, load_to_gears: bool=False,
                  restore_temp: bool=True, *, gcmd: AFCGcmd) -> bool:
        """
        This function handles the loading of a specified lane into the tool. It performs
        several checks and movements to ensure the lane is properly loaded.

        :param cur_lane: The lane object to be loaded into the tool.
        :param purge_length: Amount of filament to poop (optional).
        :param set_start_time: Set true to set a starting time for afcDeltaTime.
        :param load_to_gears: Stop after loading filament to the extruder gears or sensor.
        :param restore_temp: Set False to skip restoring the toolhead's temperature when
                             done, needed when the caller manages temperature itself.
        :param gcmd: command context to run load macros through, if any
        :return bool: True if load was successful, False if an error occurred.
        """
        if self._refuse_during_calibration(gcmd): return False

        if not self.function.check_homed(gcmd=gcmd):
            return False

        if set_start_time:
            self.afcDeltaTime.set_start_time()

        error_str = self.verify_macro_positions()
        if error_str:
            self.error.AFC_error(
                f"Error occurred when verifying macro positions, TOOL_LOAD aborted.\n{error_str}",
                pause=self.function.in_print(), gcmd=gcmd
            )
            return False

        if cur_lane is None:
            self.error.AFC_error("No lane provided to load, not loading any lane.",
                                 pause=self.function.in_print(), gcmd=gcmd)
            # Exit early if no lane is provided.
            return False

        # custom_load_cmd is opaque user gcode, so gear-only loading can't be honored. Reject
        # it here, before any tool swap or unload of another lane moves filament.
        if (load_to_gears
            and cur_lane.custom_load_cmd):
            error_str = (f"Lane {cur_lane.name}: custom load command does not support "
                        "gear-only loading.")
            self.error.AFC_error(error_str, pause=self.function.in_print(), gcmd=gcmd)
            return False

        # Check if the bypass filament sensor is triggered; abort loading if filament is already present.
        if self._check_bypass(gcmd=gcmd): return False

        # Verify that printer is in absolute mode
        self.function.check_absolute_mode("TOOL_LOAD")

        # If the current extruder is not the one associated with the lane, switch to it.
        if (self.function.get_current_extruder() != cur_lane.extruder_obj.th_extruder_name
            and not cur_lane.tool_swap(gcmd=gcmd)):
            return False

        # After a tool swap the newly active extruder may already have a different lane
        # loaded (e.g. after a restart). Unload it before attempting to load the new lane.
        cur_extruder_obj = cur_lane.extruder_obj
        if cur_extruder_obj.lane_loaded is not None and cur_extruder_obj.lane_loaded != cur_lane.name:
            lane_name = cur_extruder_obj.lane_loaded
            if lane_name not in self.lanes:
                self.error.AFC_error(
                    'Extruder "{}" has lane {} that is not in configured lanes.'.format(
                        cur_extruder_obj.name, lane_name),
                    pause=self.function.in_print(), gcmd=gcmd)
                return False
            if not self.TOOL_UNLOAD(self.lanes[lane_name], set_start_time=False, gcmd=gcmd):
                msg = ('Failed to unload currently loaded lane {} from extruder {} before loading new lane {}.'.format(
                    lane_name, cur_extruder_obj.name, cur_lane.name))
                self.error.fix(msg, self.lanes[lane_name], gcmd=gcmd)
                if self.afc_stats is not None:
                    self.afc_stats.increase_unload_error_count(self)
                return False

        if cur_lane.name != self.current:
            # Lookup extruder and hub objects associated with the lane.
            cur_hub = cur_lane.hub_obj

            # Check if the lane is in a state ready to load and hub is clear.
            if cur_lane.load_state and (not cur_hub.state or cur_lane.is_direct_hub()):

                self.logger.info("Loading {}".format(cur_lane.name))

                cur_extruder = cur_lane.extruder_obj

                self.current_state = State.LOADING
                self.current_loading = cur_lane.name

                # Set the lane status to 'loading' and activate the loading LED.
                cur_lane.status = AFCLaneState.TOOL_LOADING
                self.save_vars()
                cur_lane.unit_obj.lane_loading( cur_lane, gcmd=gcmd )

                temp_state = self.capture_toolhead_temp()
                try:
                    # Run the load sequence, which may include custom gcode commands.
                    self._set_display_status('pushing', True, gcmd=gcmd)
                    try:
                        success = self.load_sequence(cur_lane, cur_hub, cur_extruder,
                                                     load_to_gears, gcmd=gcmd)
                    finally:
                        self._set_display_status('pushing', False, gcmd=gcmd)
                    if not success:
                        # A failure that didn't pause (outside a print) would
                        # otherwise leave AFC stuck in LOADING.
                        if self.current_state == State.LOADING:
                            self.current_state = State.IDLE
                        return success

                    # Activate the tool-loaded LED and handle filament operations if enabled.
                    cur_lane.unit_obj.lane_tool_loaded( cur_lane, gcmd=gcmd )
                    if not load_to_gears:
                        cur_lane.espooler.do_assist_move()
                        self.do_poop_kick_wipe(cur_lane=cur_lane, cur_extruder=cur_extruder,
                                               purge_length=purge_length, gcmd=gcmd)
                        self.function.reset_snapmaker_retract(cur_lane)

                    cur_lane.enable_fault_detection()
                    # Update lane and extruder state for tracking.
                    cur_extruder.lane_loaded = cur_lane.name
                    self.spool.set_active_spool(cur_lane.spool_id)
                    cur_lane.unit_obj.lane_tool_loaded( cur_lane, gcmd=gcmd )
                    self.save_vars()
                    self.current_state = State.IDLE
                    if not load_to_gears:
                        cur_lane.get_td1_data_load()
                        load_time = self.afcDeltaTime.log_major_delta(
                            f"{cur_lane.name} is now loaded in toolhead", False)
                        if self.afc_stats is not None:
                            self.afc_stats.average_tool_load_time.average_time(load_time)

                        # Increment stat counts. estats fields and lane_load_count are only
                        # assigned once moonraker connects, so stay unset if it never does.
                        if cur_lane.extruder_obj.estats._stats_ready:
                            cur_lane.extruder_obj.estats.tc_tool_load.increase_count()
                        if cur_lane.lane_load_count is not None:
                            cur_lane.lane_load_count.increase_count()
                        cur_lane.espooler.stats.update_database()

                        if self.post_load_macro is not None:
                            self.run_script(self.post_load_macro, gcmd=gcmd)
                            # TODO: Add afcDeltaTime log
                finally:
                    if restore_temp:
                        self.restore_toolhead_temp(temp_state)

            else:
                # Handle errors if the hub is not clear or the lane is not ready for loading.
                if cur_hub is not None and cur_hub.state:
                    message = 'Hub not clear when trying to load.\nPlease check that hub does not contain broken filament and is clear'
                    if self.function.in_print():
                        message += f'\nOnce issue is resolved please manually load {cur_lane.name} '
                        message += f'with {cur_lane.current_map} macro and click resume to continue printing.'
                    self.error.handle_lane_failure(cur_lane, message,
                                                   pause=self.function.in_print(), gcmd=gcmd)
                    return False
                if not cur_lane.load_state:
                    message = 'Current lane not loaded, LOAD TRIGGER NOT TRIGGERED\n||==>--||----||-----||\nTRG   LOAD   HUB   TOOL'
                    message += '\nPlease load lane before continuing.'
                    if self.function.in_print():
                        message += f'\nOnce issue is resolved please manually load {cur_lane.name} '
                        message += f'with {cur_lane.current_map} macro and click resume to continue printing.'
                    self.error.handle_lane_failure(cur_lane, message,
                                                   pause=self.function.in_print(), gcmd=gcmd)
                    return False

        # Check if toolhead needs to purge, this normally should only apply for standalone toolheads
        if (cur_lane.need_purge
            and not load_to_gears):
            temp_state = self.capture_toolhead_temp()
            try:
                self.logger.info(f"Flag set to purge for {cur_lane.extruder_obj.name}:{cur_lane.current_map}")
                # Make sure toolhead is up to temp before purging
                if self._check_extruder_temp(cur_lane):
                    self.afcDeltaTime.log_with_time("Done heating toolhead")
                self.do_poop_kick_wipe(cur_lane=cur_lane, cur_extruder=cur_lane.extruder_obj,
                                    purge_length=purge_length, gcmd=gcmd)

                if self.post_load_macro is not None:
                    self.run_script(self.post_load_macro, gcmd=gcmd)
                    # TODO: Add afcDeltaTime log
            except Exception as e:
                self.error.AFC_error(
                    (f"Error occurred when trying to purge {cur_lane.extruder_obj.name}."
                     " See AFC.log for error trace."),
                    pause=self.function.in_print(), gcmd=gcmd
                )
                self.logger.debug(f"Exception: {e}\n{traceback.format_exc()}")
                return False
            finally:
                self.restore_toolhead_temp(temp_state)
                self.save_vars()

        return True

    def load_to_tool_end(self, cur_lane: AFCLane, cur_extruder: AFCExtruder,
                         tool_attempts: int=0, *, gcmd: AFCGcmd) -> bool:
        """
        Extrude in `short_move_dis` steps until the post extruder gear sensor (`tool_end`)
        triggers. `tool_stn` is measured from where this stops.

        :param cur_lane: Lane being loaded, synced to the extruder.
        :param cur_extruder: Extruder whose `tool_end` sensor is checked between moves.
        :param tool_attempts: Load attempts already used, counted toward the limit.
        :param gcmd: command context passed through to the failure handler
        :return bool: True once `tool_end` triggers, False if it never does
        """
        while not cur_extruder.tool_end_state:
            tool_attempts += 1
            self.move_e_pos(cur_lane.short_move_dis, cur_extruder.tool_load_speed, "Tool end",
                            wait_tool=True)
            if tool_attempts > 20:
                message = ("filament failed to trigger post extruder gear toolhead sensor, "
                           "CHECK FILAMENT PATH\n||=====||====||==>--||\nTRG   LOAD   HUB   TOOL")
                message += ("\nTo resolve set lane loaded with "
                            f"`SET_LANE_LOADED LANE={cur_lane.name}` macro.")
                message += ("\nAlso might be a good idea to verify that post extruder gear "
                            "toolhead sensor is working.")
                if self.function.in_print():
                    message += "\nOnce issue is resolved click resume to continue printing"
                self.error.handle_lane_failure(cur_lane, message, gcmd=gcmd)
                return False

        self.afcDeltaTime.log_with_time("Filament loaded to post-sensor")
        return True

    def _confirm_pre_sensor_after_homed_move(self, cur_lane: AFCLane, homed: bool, *,
                                             gcmd: AFCGcmd) -> bool:
        """
        Checks whether a lane's pre extruder gear toolhead sensor is triggered, giving a
        just-confirmed homing move's sensor state time to catch up and nudging the lane
        forward if it still hasn't.

        A homing move's endstop and a buffer's advance/trailing sensor state are reported
        through separate MCU polling paths, so the sensor can briefly lag behind an
        already-confirmed homing trigger. Only waits and nudges when `homed` is True and
        homing to the toolhead is enabled, otherwise just reports the sensor's current state.

        :param cur_lane: lane whose pre extruder gear toolhead sensor is being confirmed
        :param homed: whether the most recent move to the toolhead/buffer endstop reported a trigger
        :param gcmd: command context the nudge move is run through, if lane selection fails
        :return bool: True once the pre extruder gear toolhead sensor reports triggered
        """
        if cur_lane.get_toolhead_pre_sensor_state():
            return True
        if not (homed
                and self.homing_enabled
                and self.home_to_tool):
            return False

        self.reactor.pause(self.reactor.monotonic() + self.pre_sensor_settle_dwell)
        if cur_lane.get_toolhead_pre_sensor_state():
            self.logger.debug(f"Lane {cur_lane.name}: pre extruder gear toolhead sensor confirmed "
                              "after settle dwell.")
            return True

        for attempt in range(1, self.pre_sensor_nudge_attempts + 1):
            cur_lane.move_to(self.pre_sensor_nudge_dist, SpeedMode.SHORT, use_homing=False,
                             gcmd=gcmd)
            self.reactor.pause(self.reactor.monotonic() + self.pre_sensor_settle_dwell)
            if cur_lane.get_toolhead_pre_sensor_state():
                self.logger.debug(
                    f"Lane {cur_lane.name}: pre extruder gear toolhead sensor triggered "
                    f"after nudging filament forward {attempt} time(s), endstop trigger "
                    "alone was not enough."
                )
                return True

        self.logger.debug(
            f"Lane {cur_lane.name}: pre extruder gear toolhead sensor still not triggered "
            f"after settle dwell and {self.pre_sensor_nudge_attempts} nudge attempt(s)."
        )
        return False

    def load_sequence(self, cur_lane: AFCLane, cur_hub: afc_hub,
                      cur_extruder: AFCExtruder, load_to_gears: bool=False, *,
                      gcmd: AFCGcmd) -> bool:
        """
        This function controls the loading sequence and allows for custom gcode commands to be executed
        during the loading process.

        :param cur_lane: The lane object to be loaded.
        :param cur_hub: The hub object associated with the lane.
        :param cur_extruder: The extruder object associated with the lane.
        :param load_to_gears: Stop after loading filament to the extruder gears or sensor.
        :param gcmd: command context to run load macros through, if any
        :return bool: True when loading succeeds, otherwise False
        """
        # Reject before the pre-load macro/temperature prep run
        if (cur_lane.custom_load_cmd
            and load_to_gears):
            error_str = (f"Lane {cur_lane.name}: custom load command does not support "
                         "gear-only loading.")
            self.error.AFC_error(error_str, pause=self.function.in_print(), gcmd=gcmd)
            return False

        if (self.park_pre_load
            and self.park_pre_load_cmd):
            self.run_script(self.park_pre_load_cmd, gcmd=gcmd)

        # Prepare the extruder and hotend for loading.
        if self._check_extruder_temp(cur_lane):
            self.afcDeltaTime.log_with_time("Done heating toolhead")

        # Placeholder for custom load sequence
        if cur_lane.custom_load_cmd:
            self.logger.info("Running custom load command for lane {}".format(cur_lane.name))

            self.run_script(cur_lane.custom_load_cmd, gcmd=gcmd)
            if cur_lane.get_toolhead_pre_sensor_state():
                cur_lane.status = AFCLaneState.TOOL_LOADED
                self.save_vars()
            else:
                message = 'Custom load command did not trigger pre extruder gear toolhead sensor, CHECK FILAMENT PATH\n||=====||====||==>--||\nTRG   LOAD   HUB   TOOL'
                message += '\nTo resolve set lane loaded with `SET_LANE_LOADED LANE={}` macro.'.format(cur_lane.name)
                message += '\nManually move filament until filament is right before toolhead extruder gears,'
                message += '\nthen load into extruder gears with extrude button in your gui of choice until the color fully changes'
                if self.function.in_print():
                    message += '\nOnce filament is fully loaded click resume to continue printing'
                self.error.handle_lane_failure(cur_lane, message, gcmd=gcmd)
                return False
        elif hasattr(cur_lane.unit_obj, "unit_load_lane"):
            if not cur_lane.unit_obj.unit_load_lane(cur_lane, cur_extruder,
                                                    load_to_gears=load_to_gears, gcmd=gcmd):
                return False
        else:
            use_direct_dist = False
            if (cur_lane.hub_obj
                and getattr(cur_lane.hub_obj, "use_dist_hub", False)):
                use_direct_dist = True

            # Tracks whether the most recent move that homed to the toolhead/buffer
            # endstop reported a trigger
            homed = False

            # Move filament to the hub if it's not already loaded there.
            if (not cur_lane.loaded_to_hub
                or cur_lane.is_direct_hub()):
                dist_to_hub = cur_lane.dist_hub
                if (self.homing_enabled
                    and not cur_lane.is_direct_hub()):
                    dist_to_hub += cur_hub.move_dis

                if cur_lane.is_direct_hub():
                    home_endstop= cur_lane.get_toolhead_endstop()
                    homed, _, warn = cur_lane.unit_obj.load_then_home(cur_lane, dist_to_hub,
                                                                      AssistActive.DYNAMIC,
                                                                      home_endstop, gcmd=gcmd)
                else:
                    _, _, warn = cur_lane.unit_obj.move_to_hub(cur_lane, dist_to_hub,
                                                               MoveDirection.POS,
                                                               self.homing_enabled,
                                                               speed_mode=SpeedMode.LONG, gcmd=gcmd)
                # Check for error and return, if error state is set then AFC tried pausing
                # during the homing
                if warn == AFCMoveWarning.ERROR:
                    self.error.AFC_error("Homing error occurred when trying to move to"\
                                         f" hub sensor for {cur_lane.name}", pause=False, gcmd=gcmd)
                    return False
                self.afcDeltaTime.log_with_time(
                    f"Loaded to {'hub' if not cur_lane.is_direct_hub() else 'toolhead'}"
                )

            cur_lane.loaded_to_hub = True
            hub_attempts = 0

            # Ensure filament moves past the hub.
            while not cur_hub.state and not cur_lane.is_direct_hub():
                _, _, warn = cur_lane.unit_obj.move_to_hub(cur_lane, cur_hub.move_dis,
                                                           MoveDirection.POS,
                                                           self.homing_enabled, gcmd=gcmd)
                # Check for error and return, if error state is set then AFC tried pausing
                # during the homing
                if warn == AFCMoveWarning.ERROR:
                    self.error.AFC_error("Homing error occurred when trying to short move to"\
                                         f" hub sensor for {cur_lane.name}", pause=False, gcmd=gcmd)
                    return False
                hub_attempts += 1
                if hub_attempts > 20:
                    message = 'filament did not trigger hub sensor, CHECK FILAMENT PATH\n||=====||==>--||-----||\nTRG   LOAD   HUB   TOOL.'
                    if self.function.in_print():
                        message += f'\nOnce issue is resolved please manually load {cur_lane.name} '
                        message += f'with {cur_lane.current_map} macro and click resume to continue '
                        message += 'printing. \nIf you have to retract filament back, use '
                        message += f'LANE_MOVE macro for {cur_lane.name}.'
                    self.error.handle_lane_failure(cur_lane, message, gcmd=gcmd)
                    return False

            self.afcDeltaTime.log_with_time("Filament loaded to hub")

            # Move filament towards the toolhead.
            if not cur_lane.is_direct_hub():
                distance = cur_lane.dist_hub if use_direct_dist else cur_hub.afc_bowden_length
                homed, _, warn = cur_lane.unit_obj.load_then_home(cur_lane,
                                                                  distance,
                                                                  AssistActive.DYNAMIC,
                                                                  cur_lane.get_toolhead_endstop(),
                                                                  gcmd=gcmd)
                # Check for error and return, if error state is set then AFC tried pausing
                # during the homing
                if warn == AFCMoveWarning.ERROR:
                    self.error.AFC_error("Homing error occurred when trying to move to"\
                                         f" toolhead for {cur_lane.name}", pause=False, gcmd=gcmd)
                    return False
            # Ensure filament reaches the toolhead.
            tool_attempts = 0
            # A virtual tool_start sensor has no hardware to confirm against,
            # the distance move above is the whole load
            if cur_extruder.has_toolhead_sensor:
                while (not cur_lane.get_toolhead_pre_sensor_state()
                       or warn == AFCMoveWarning.WARN):
                    tool_attempts += 1
                    move_distance = cur_lane.short_move_dis
                    max_attempts = int(self.tool_homing_distance/cur_lane.short_move_dis)

                    if (warn != AFCMoveWarning.WARN
                        and self._confirm_pre_sensor_after_homed_move(cur_lane, homed, gcmd=gcmd)):
                        break

                    if (self.homing_enabled
                        and self.home_to_tool):
                        move_distance = cur_hub.afc_bowden_length if not cur_lane.is_direct_hub() and not use_direct_dist else cur_lane.dist_hub
                        max_attempts = 2
                        self.logger.info("Distance stopped short of commanded distance to toolhead, "\
                                        "backing up and retrying load.")
                        _, _, warn = cur_lane.move_to(100 * MoveDirection.NEG, SpeedMode.SHORT,
                                        use_homing=False, gcmd=gcmd)

                    homed, dist, warn = cur_lane.move_to(move_distance, SpeedMode.SHORT,
                                                    endstop=cur_lane.get_toolhead_endstop(),
                                                    use_homing=self.homing_enabled and self.home_to_tool,
                                                    gcmd=gcmd)
                    # Check for error and return, if error state is set then AFC tried pausing
                    # during the homing
                    if warn == AFCMoveWarning.ERROR:
                        self.error.AFC_error("Homing error occurred when trying to slow move to"\
                                             f" toolhead for {cur_lane.name}",
                                             pause=False, gcmd=gcmd)
                        return False

                    if (warn != AFCMoveWarning.WARN
                        and self._confirm_pre_sensor_after_homed_move(cur_lane, homed, gcmd=gcmd)):
                        break

                    if (dist > 50.0
                        and self.homing_enabled):
                        warn = AFCMoveWarning.NONE
                    if tool_attempts >= max_attempts:
                        message = 'filament failed to trigger pre extruder gear toolhead sensor, CHECK FILAMENT PATH\n||=====||====||==>--||\nTRG   LOAD   HUB   TOOL'
                        message += f'\nTo resolve set lane loaded with `SET_LANE_LOADED LANE={cur_lane.name}` macro.'
                        message += f'\nManually move filament with LANE_MOVE macro for {cur_lane.name} until filament is right before toolhead extruder gears,'
                        message += ' then load into extruder gears with extrude button in your gui of choice until the color fully changes'
                        if self.homing_enabled:
                            message += "\nFilament can also be reset back to hub by running AFC_RESET "
                            message += f"command then select {cur_lane.name} to reset"
                            message += f"back to hub. Once lane is reset try reload lane with {cur_lane.current_map} macro."
                        if self.function.in_print():
                            message += '\nOnce filament is fully loaded click resume to continue printing'
                        self.error.handle_lane_failure(cur_lane, message, gcmd=gcmd)
                        return False

            self.afcDeltaTime.log_with_time("Filament loaded to pre-sensor")

            # Synchronize lane's extruder stepper and finalize tool loading.
            cur_lane.status = AFCLaneState.TOOL_LOADED
            self.save_vars()
            cur_lane.sync_to_extruder(gcmd=gcmd)
            cur_lane.unit_obj.lane_tool_loaded_gears(cur_lane, gcmd=gcmd)

            if load_to_gears:
                cur_lane.set_tool_loaded(normal_toolchange=True, gcmd=gcmd)
                cur_lane.enable_buffer(disable_fault=True)
                self.save_vars()
                return True

            if (cur_extruder.tool_end
                and not self.load_to_tool_end(cur_lane, cur_extruder, tool_attempts, gcmd=gcmd)):
                return False

            # Adjust tool position for loading.
            self.move_e_pos( cur_extruder.tool_stn, cur_extruder.tool_load_speed, "tool stn" )

            self.afcDeltaTime.log_with_time("Filament loaded to nozzle")

            # Check if ramming is enabled, if it is, go through ram load sequence.
            # Lane will load until Advance sensor is True
            # After the tool_stn distance the lane will retract off the sensor to confirm load and reset buffer
            if cur_extruder.tool_start == "buffer":
                cur_lane.unsync_to_extruder(gcmd=gcmd)
                load_checks = 0
                while cur_lane.get_toolhead_pre_sensor_state():
                    cur_lane.move_advanced(cur_lane.short_move_dis * -1, SpeedMode.SHORT, gcmd=gcmd)
                    load_checks += 1
                    self.reactor.pause(self.reactor.monotonic() + 0.1)
                    if load_checks > self.tool_max_load_checks:
                        msg = ''
                        msg += "Buffer did not become compressed after {} short moves.\n".format(self.tool_max_load_checks)
                        msg += "Setting and increasing 'tool_max_load_checks' in AFC.cfg may improve loading reliability.\n\n"
                        msg += "Check that the filament is properly loaded into the toolhead extruder. If filament is loaded\n"
                        msg += f"into toolhead extruders gears, then manually run SET_LANE_LOADED LANE={cur_lane.name} then\n"
                        msg += "manually extrude filament and clean nozzle."
                        if self.function.in_print():
                            msg += '\nOnce issue is resolved click resume to continue printing'
                        self.error.handle_lane_failure(cur_lane, msg, gcmd=gcmd)
                        return False
                cur_lane.sync_to_extruder(gcmd=gcmd)

        # Update tool and lane status.
        cur_lane.set_tool_loaded(normal_toolchange=True, gcmd=gcmd)
        # Setting disable_fault so that fault detection is turned off for users
        # that utilize poop
        cur_lane.enable_buffer(disable_fault=True)
        self.save_vars()

        return True

    cmd_TOOL_UNLOAD_help = "Unload from tool head"
    def cmd_TOOL_UNLOAD(self, gcmd):
        """
        This function handles the unloading of a specified lane from the tool head. It retrieves
        the lane specified by the 'LANE' parameter or uses the currently loaded lane if no parameter
        is provided, and calls the TOOL_UNLOAD method to perform the unloading process.

        Usage
        -----
        `TOOL_UNLOAD LANE=<lane>`

        Example
        -----
        ```
        TOOL_UNLOAD LANE=lane1
        ```
        """
        # TODO figure this out if moving to cur_lane.extruder_obj.lane_loaded structure, maybe get current extruder from toolhead?
        # How would you deal with multiple extruders....

        # Check if the bypass filament sensor detects filament; if so unload filament and abort the tool load.
        if self._check_bypass(unload=True, gcmd=gcmd): return False

        lane = gcmd.get('LANE', self.current)
        if lane is None:
            return
        if lane not in self.lanes:
            self.logger.info('{} Unknown'.format(lane))
            return
        cur_lane = self.lanes[lane]
        if not self.TOOL_UNLOAD(cur_lane, gcmd=gcmd):
            # Error happened, reset toolchanges without error count
            # and increase unload error count
            if self.afc_stats is not None:
                self.afc_stats.increase_unload_error_count(self)
            return

        # User manually unloaded spool from toolhead, remove spool from active status
        self.spool.set_active_spool(None)

    def TOOL_UNLOAD(self, cur_lane: AFCLane, set_start_time: bool=True, force_unload: bool=False,
                    restore_temp: bool=True, *, gcmd: AFCGcmd) -> bool:
        """
        This function handles the unloading of a specified lane from the tool. It performs
        several checks and movements to ensure the lane is properly unloaded.

        :param cur_lane: The lane object to be unloaded from the tool.
        :param set_start_time: Set True to set a starting time for afcDeltaTime.
        :param force_unload: Set to True to always force unload a lane, needed for infinite runout
                             to unload the lane so lane can be ejected before swapping to another
                             toolhead.
        :param restore_temp: Set False to skip restoring the toolhead's temperature when
                             done, needed when the caller manages temperature itself.
        :param gcmd: command context to run unload macros through, if any
        :return bool: True if unloading was successful, False if an error occurred.
        """
        if self._refuse_during_calibration(gcmd): return False

        # Check if the bypass filament sensor detects filament; if so unload filament and abort the tool load.
        if self._check_bypass(unload=True, gcmd=gcmd): return False

        if set_start_time:
            self.afcDeltaTime.set_start_time()

        if not self.function.check_homed(gcmd=gcmd):
            return False

        error_str = self.verify_macro_positions()
        if error_str:
            self.error.AFC_error(
                f"Error occurred when verifying macro positions, TOOL_UNLOAD aborted.\n{error_str}",
                pause=self.function.in_print(), gcmd=gcmd
            )
            return False

        if cur_lane is None:
            # If no lane is provided, exit the function early with a failure.
            self.error.AFC_error("No lane is currently loaded, nothing to unload",
                                 pause=self.function.in_print(), gcmd=gcmd)
            return False

        # Lookup current extruder object using the lane's information.
        cur_extruder = cur_lane.extruder_obj

        # Verify that printer is in absolute mode
        self.function.check_absolute_mode("TOOL_UNLOAD")

        # Perform Z-hop to avoid collisions during unloading.
        # toolhead wait is needed here as it will cause TTC for some if wait does not occur
        self.move_z_pos(self.gcode_move.last_position[2] + self.z_hop, "Tool_Unload quick pull",
                        wait_moves=True)

        # Default to true
        unload_toolhead = True
        if not force_unload:
            # Check if the current extruder is loaded with the lane to be unloaded.
            next_lookup_lane_name = cur_lane.name
            if self.next_lane_load is not None:
                next_lookup_lane_name = self.next_lane_load

            next_lane       = self.lanes.get(next_lookup_lane_name)
            if next_lane is None:
                self.error.AFC_error(f"Lane '{next_lookup_lane_name}' not found in AFC lane mapping during unload operation.",
                                    pause=self.function.in_print(), gcmd=gcmd)
                return False

            next_extruder   = next_lane.extruder_obj.th_extruder_name
            # TODO: need to check if its just a tool swap, or tool swap with a lane unload

            # If the next extruder is specified and it is not the current extruder, perform a tool swap.
            if (next_extruder is not None
                and self.function.get_current_extruder() != next_extruder):
                if not next_lane.tool_swap(gcmd=gcmd):
                    return False

                # Lookup the current extruder and lane objects based on the next lane to load.
                # This is necessary to ensure the correct extruder and lane are used for unloading.
                cur_extruder = self.function.get_current_extruder_obj()
                if cur_extruder and cur_extruder.lane_loaded is not None:
                    cur_lane = self.function.get_current_lane_obj()
                else:
                    cur_lane = None

                self.logger.debug(f"Current extruder: {cur_extruder}, current lane:{cur_lane}")

            if self.next_lane_load is not None:
                if (self.next_lane_load in cur_extruder.lanes
                    and self.next_lane_load != cur_extruder.lane_loaded):
                    unload_toolhead = True
                    # TODO: Also force unload here for infinite runout...
                else:
                    unload_toolhead = False

            self.logger.debug(f"Next lane load:{self.next_lane_load}, lanes:{cur_extruder.lanes}, current lane:{cur_lane}, unload_toolhead:{unload_toolhead}")

        if (self.current is not None
            and unload_toolhead
            and cur_lane is not None):
            self.current_state  = State.UNLOADING
            self.current_loading = cur_lane.name
            self.logger.info("Unloading {}".format(cur_lane.name))
            cur_lane.status = AFCLaneState.TOOL_UNLOADING
            self.save_vars()

            # Lookup current hub object using the lane's information.
            cur_hub = cur_lane.hub_obj

            temp_state = self.capture_toolhead_temp()
            try:
                # Run the unload sequence, which may include custom gcode commands.
                self._set_display_status('retraction', True, gcmd=gcmd)
                try:
                    success = self.unload_sequence(cur_lane, cur_hub, cur_extruder, gcmd=gcmd)
                finally:
                    self._set_display_status('retraction', False, gcmd=gcmd)
                    cur_lane.unit_obj.finish_unload(cur_lane)
                if not success:
                    # A failure that didn't pause (outside a print) would
                    # otherwise leave AFC stuck in UNLOADING.
                    if self.current_state == State.UNLOADING:
                        self.current_state = State.IDLE
                    return success
            finally:
                if restore_temp: self.restore_toolhead_temp(temp_state)

            unload_time = self.afcDeltaTime.log_major_delta("Lane {} unload done".format(cur_lane.name if cur_lane is not None else "None"))
            if self.afc_stats is not None:
                self.afc_stats.average_tool_unload_time.average_time(unload_time)
            if cur_lane is not None and cur_lane.hub == 'direct_load':
                self.LANE_UNLOAD(cur_lane, gcmd=gcmd)
        self.current_state = State.IDLE
        return True

    def do_tool_cut_tip_form(self, cur_lane: AFCLane, cur_extruder: AFCExtruder,
                             gcmd: AFCGcmd) -> None:
        """
        Performs filament cutting/parking and tip forming during unload, if enabled in config.

        :param cur_lane: The lane object being unloaded.
        :param cur_extruder: The extruder object associated with the lane.
        :param gcmd: command context to run the cut/park/tip macros through, if any
        """
        # Perform filament cutting and parking if specified.
        if self.tool_cut:
            cur_lane.extruder_obj.estats.increase_cut_total()
            self.run_script(f"{self.tool_cut_cmd} EXTRUDER={cur_extruder.name}", gcmd=gcmd)
            self.afcDeltaTime.log_with_time("TOOL_UNLOAD: After cut")
            self.function.log_toolhead_pos()

            if self.park:
                self.run_script(f"{self.park_cmd} EXTRUDER={cur_extruder.name}", gcmd=gcmd)
                self.afcDeltaTime.log_with_time("TOOL_UNLOAD: After park")
                self.function.log_toolhead_pos()

        # Form filament tip if necessary.
        if self.form_tip:
            if self.park:
                self.run_script(f"{self.park_cmd} EXTRUDER={cur_extruder.name}", gcmd=gcmd)
                self.afcDeltaTime.log_with_time("TOOL_UNLOAD: After form tip park")
                self.function.log_toolhead_pos()

            if self.form_tip_cmd == "AFC":
                self.tip = self.printer.lookup_object('AFC_form_tip')
                self.tip.tip_form()
                self.afcDeltaTime.log_with_time("TOOL_UNLOAD: After afc form tip")
                self.function.log_toolhead_pos()

            else:
                self.run_script(self.form_tip_cmd, gcmd=gcmd)
                self.afcDeltaTime.log_with_time("TOOL_UNLOAD: After custom form tip")
                self.function.log_toolhead_pos()

    def unload_sequence(self, cur_lane: AFCLane, cur_hub: afc_hub, cur_extruder: AFCExtruder,
                        gcmd: AFCGcmd):
        """
        This function controls the unloading sequence and allows for custom gcode commands to be executed
        during the loading process.

        :param cur_lane: The lane object to be loaded.
        :param cur_hub: The hub object associated with the lane.
        :param cur_extruder: The extruder object associated with the lane.
        :param gcmd: command context to run unload macros through, if any
        """

        # Activate LED indicator for unloading.
        cur_lane.unit_obj.lane_unloading(cur_lane, gcmd=gcmd)

        # Prepare the extruder and hotend for unloading.
        if self._check_extruder_temp(cur_lane):
            self.afcDeltaTime.log_with_time("Done heating toolhead")

        skip_unload = cur_lane.skip_unload
        if (cur_lane.tail_pending
            and not skip_unload):
            # A change came while the tail was still in the path, which the unit can't retract
            if not cur_lane.purge_tail(gcmd=gcmd):
                return False
            skip_unload = True

        if skip_unload:
            # The tail was printed, so there is nothing left to cut or retract
            cur_lane.unsync_to_extruder(gcmd=gcmd)

            if self.post_unload_macro is not None:
                self.run_script(self.post_unload_macro, gcmd=gcmd)

            cur_lane.set_tool_unloaded(normal_toolchange=True, gcmd=gcmd)
            cur_lane.status = AFCLaneState.NONE
            self.save_vars()
        elif cur_lane.custom_unload_cmd:
            self.logger.info("Running custom unload command for lane {}".format(cur_lane.name))

            cur_lane.status = AFCLaneState.TOOL_UNLOADING
            self.run_script(cur_lane.custom_unload_cmd, gcmd=gcmd)

            if self.post_unload_macro is not None:
                self.run_script(self.post_unload_macro, gcmd=gcmd)
                # TODO: Add afcDeltaTime log

            cur_lane.set_tool_unloaded(normal_toolchange=True, gcmd=gcmd)
            cur_lane.status = AFCLaneState.NONE
            self.save_vars()
        elif hasattr(cur_lane.unit_obj, "unit_unload_lane"):
            if not cur_lane.unit_obj.unit_unload_lane(cur_lane, cur_extruder, gcmd=gcmd):
                return False
        else:
            use_direct_dist = False
            if (cur_lane.hub_obj
                and getattr(cur_lane.hub_obj, "use_dist_hub", False)):
                use_direct_dist = True

            # Quick pull to prevent oozing.
            self.move_e_pos( -2, cur_extruder.tool_unload_speed, "Quick Pull", wait_tool=False)
            self.function.log_toolhead_pos("TOOL_UNLOAD quick pull: ")

            # Disable the buffer if it's active.
            cur_lane.disable_buffer()

            # Synchronize the extruder stepper with the lane.
            cur_lane.sync_to_extruder(gcmd=gcmd)

            cur_lane.select_lane(gcmd=gcmd)

            self.do_tool_cut_tip_form(cur_lane, cur_extruder, gcmd=gcmd)

            # Attempt to unload the filament from the extruder, retrying if needed.
            num_tries = 0
            if cur_extruder.tool_start == "buffer":
                # if ramming is enabled, AFC will retract to collapse buffer before unloading
                cur_lane.unsync_to_extruder(gcmd=gcmd)
                while not cur_lane.get_trailing() and cur_lane.tool_max_unload_attempts > 0:
                    num_tries += 1
                    self.afcDeltaTime.log_with_time(
                        f'TOOL_UNLOAD: Retracting Buffer, Try:{num_tries}'
                    )
                    # attempt to return buffer to trailing pin
                    cur_lane.move_advanced(cur_lane.short_move_dis * -1, SpeedMode.SHORT, gcmd=gcmd)
                    self.reactor.pause(self.reactor.monotonic() + 0.5)
                    if num_tries > cur_lane.tool_max_unload_attempts:
                        msg = ''
                        msg += "Buffer did not become compressed after {} short moves.\n".format(cur_lane.tool_max_unload_attempts)
                        msg += "Setting and increasing 'tool_max_unload_attempts' in AFC.cfg may improve unloading reliability\n\n"
                        msg += "Please check to make sure filament is unloaded from the toolhead's extruder. If filament is still\n"
                        msg += "loaded manually retract back until its free, then run UNSET_LANE_LOADED and then do manual\n"
                        msg += "moves with BT_LANE_MOVE until filament is retracted behind your hub. Or you can run AFC_RESET\n"
                        msg += f"and select {cur_lane.name}, then AFC will slowly move lane until hub is no longer triggered.\n"
                        if self.next_lane_load is not None:
                            msg += f"\nOnce lane is behind hub and hub is no longer triggered manually load {self.next_lane_load}\n"
                            msg += f"with {self.lanes[self.next_lane_load].current_map} macro.\n"
                            if self.function.in_print():
                                msg += "Once lane is loaded click resume to continue printing"
                        self.error.handle_lane_failure(cur_lane, msg, gcmd=gcmd)
                        return False
                cur_lane.sync_to_extruder(False, gcmd=gcmd)
                # we only need to do this if we need to move off the extruder gears
                if cur_extruder.tool_stn_unload > 0:
                    self.afcDeltaTime.log_with_time(
                        'TOOL_UNLOAD: Buffer-Unloading from toolhead(tool_stn_unload)'
                    )
                    with cur_lane.assist_move(cur_extruder.tool_unload_speed, True, cur_lane.assisted_unload):
                        self.move_e_pos( cur_extruder.tool_stn_unload * -1, cur_extruder.tool_unload_speed, "Buffer Move")

                self.function.log_toolhead_pos("Buffer move after ")
            else:

                if cur_extruder.tool_stn_unload == 0:
                    cur_lane.unsync_to_extruder(gcmd=gcmd)
                    while cur_lane.get_toolhead_pre_sensor_state():
                        num_tries += 1
                        self.afcDeltaTime.log_with_time(
                            f'TOOL_UNLOAD: Sensor-Unloading from toolhead(tool_stn_unload==0), Try:{num_tries}'
                        )
                        # attempt to move filament back from sensor without moving extruder
                        cur_lane.move_advanced(cur_lane.short_move_dis * -1, SpeedMode.SHORT,
                                               gcmd=gcmd)
                        if num_tries > cur_lane.tool_max_unload_attempts:
                            # note that this will break out of the loop and immediately fall into the error
                            # condition of the next loop for messaging to the user
                            break
                        self.reactor.pause(self.reactor.monotonic() + 0.1)

                while cur_lane.get_toolhead_pre_sensor_state() or cur_extruder.tool_end_state:
                    num_tries += 1
                    if num_tries > cur_lane.tool_max_unload_attempts:
                        # Handle failure if the filament cannot be unloaded.
                        message = 'Failed to unload filament from toolhead. Filament stuck in toolhead.'
                        if self.function.in_print():
                            message += "\nRetract filament fully with retract button in gui of choice to remove from extruder gears if needed,"
                            message += "\n  and then use LANE_MOVE to fully retract behind hub so its not triggered anymore."
                            message += "\nThen Manually run UNSET_LANE_LOADED to let AFC know nothing is loaded into toolhead"
                            # Check to make sure next_lane_loaded is not None before adding instructions on how to manually load next lane
                            if self.next_lane_load is not None:
                                map_str = self.lanes[self.next_lane_load].current_map
                                message += f"\nThen manually load {self.next_lane_load} with {map_str} macro"
                                if self.function.in_print():
                                    message += "\nOnce lane is loaded click resume to continue printing"
                        self.error.handle_lane_failure(cur_lane, message, gcmd=gcmd)
                        return False

                    self.afcDeltaTime.log_with_time(
                        f'TOOL_UNLOAD: Sensor-Unloading from toolhead(tool_stn_unload), Try:{num_tries}'
                    )
                    cur_lane.sync_to_extruder(gcmd=gcmd)

                    with cur_lane.assist_move(cur_extruder.tool_unload_speed, True, cur_lane.assisted_unload):
                        self.move_e_pos( cur_extruder.tool_stn_unload * -1, cur_extruder.tool_unload_speed, "Sensor move", wait_tool=True)

                    self.function.log_toolhead_pos("Sensor move after ")
                    if cur_lane.extruder_obj.is_standalone():
                        break

            self.afcDeltaTime.log_with_time("Unloaded from toolhead")

            # Move filament past the sensor after the extruder, if applicable.
            if cur_extruder.tool_sensor_after_extruder > 0:
                with cur_lane.assist_move(cur_extruder.tool_unload_speed, True, cur_lane.assisted_unload):
                    self.move_e_pos(cur_extruder.tool_sensor_after_extruder * -1, cur_extruder.tool_unload_speed, "After extruder")

                self.afcDeltaTime.log_with_time("Tool sensor after extruder move done")

            self.save_vars()
            # Synchronize and move filament out of the hub.
            cur_lane.unsync_to_extruder(gcmd=gcmd)
            if not cur_lane.is_direct_hub():
                distance = cur_lane.dist_hub if use_direct_dist else cur_hub.afc_unload_bowden_length
                _, _, warn = cur_lane.unit_obj.move_to_hub(cur_lane, distance,
                                                           MoveDirection.NEG, self.homing_enabled,
                                                           speed_mode=SpeedMode.LONG, gcmd=gcmd)
                # Check for error and return, if error state is set then AFC tried pausing
                # during the homing
                if warn == AFCMoveWarning.ERROR:
                    self.error.AFC_error("Homing error occurred when trying to move back to"\
                                         f" hub sensor for {cur_lane.name}", gcmd=gcmd)
                    return False
            else:
                _, _, warn = cur_lane.move_to(cur_lane.dist_hub * -1, SpeedMode.LONG,
                                              assist_active = AssistActive.DYNAMIC,
                                              endstop=cur_lane.load_es,
                                              use_homing=self.homing_enabled, gcmd=gcmd)
                # Check for error and return, if error state is set then AFC tried pausing
                # during the homing
                if warn == AFCMoveWarning.ERROR:
                    self.error.AFC_error("Homing error occurred when trying to move back to"\
                                         f" load sensor for {cur_lane.name}", gcmd=gcmd)
                    return False

            self.afcDeltaTime.log_with_time("Long retract done")

            # Clear toolhead's loaded state for easier error handling later.
            cur_lane.set_tool_unloaded(normal_toolchange=True, gcmd=gcmd)
            self.save_vars()

            # Ensure filament is fully cleared from the hub.
            num_tries = 0
            while cur_hub.state:
                max_attempts = (cur_hub.afc_unload_bowden_length / cur_lane.short_move_dis)
                move_dist = cur_lane.short_move_dis
                if self.homing_enabled:
                    max_attempts = 2
                    move_dist = cur_hub.afc_unload_bowden_length
                _, _, warn = cur_lane.unit_obj.move_to_hub(cur_lane, move_dist,
                                                           MoveDirection.NEG, self.homing_enabled,
                                                           gcmd=gcmd)
                # Check for error and return, if error state is set then AFC tried pausing
                # during the homing
                if warn == AFCMoveWarning.ERROR:
                    self.error.AFC_error("Homing error occurred when trying to move back to"\
                                         f" hub sensor for {cur_lane.name}", pause=False, gcmd=gcmd)
                    return False
                num_tries += 1
                if num_tries >= max_attempts:
                    # Handle failure if the filament doesn't clear the hub.
                    message = 'Hub is not clearing, filament may be stuck in hub'
                    message += '\nPlease check to make sure filament has not broken off and caused the sensor to stay stuck'
                    message += '\nIf you have to retract filament back, use LANE_MOVE macro for {}.'.format(cur_lane.name)
                    if self.function.in_print():
                        # Check to make sure next_lane_loaded is not None before adding instructions on how to manually load next lane
                        if self.next_lane_load is not None:
                            map_str = self.lanes[self.next_lane_load].current_map
                            message += f"\nOnce hub is clear, manually load {self.next_lane_load} with {map_str} macro"
                            if self.function.in_print():
                                message += "\nOnce lane is loaded click resume to continue printing"

                    self.error.handle_lane_failure(cur_lane, message, gcmd=gcmd)
                    return False

            self.afcDeltaTime.log_with_time("Hub cleared")

            #Move to make sure hub path is clear based on the move_clear_dis var
            if not cur_lane.is_direct_hub():
                cur_lane.move_advanced(cur_hub.hub_clear_move_dis * -1, SpeedMode.SHORT,
                                       assist_active=AssistActive.YES, gcmd=gcmd)

                # Cut filament at the hub, if configured.
                if cur_hub.cut:
                    if cur_hub.cut_cmd == 'AFC':
                        cur_hub.hub_cut(cur_lane, gcmd=gcmd)
                    else:
                        self.run_script(cur_hub.cut_cmd, gcmd=gcmd)

                    # Confirm the hub is clear after the cut.
                    while cur_hub.state:
                        cur_lane.move_advanced(cur_lane.short_move_dis * -1, SpeedMode.SHORT,
                                               assist_active=AssistActive.YES, gcmd=gcmd)
                        num_tries += 1
                        # TODO: Figure out max number of tries
                        if num_tries > (cur_hub.afc_unload_bowden_length / cur_lane.short_move_dis):
                            message = 'HUB NOT CLEARING after hub cut\n'
                            self.error.handle_lane_failure(cur_lane, message, gcmd=gcmd)
                            return False

                    self.afcDeltaTime.log_with_time("Hub cut done")

            # Finalize unloading and reset lane state.
            cur_lane.loaded_to_hub = True
            cur_lane.unit_obj.lane_loaded(cur_lane, gcmd=gcmd)
            cur_lane.status = AFCLaneState.NONE

            if (cur_lane.is_direct_hub()
                and not cur_lane.extruder_obj.is_standalone()):
                park_tries = 0
                while not cur_lane.raw_load_state and cur_lane.prep_state:
                    park_tries += 1
                    cur_lane.move_advanced(cur_lane.short_move_dis, SpeedMode.SHORT, gcmd=gcmd)
                    if park_tries >= 5:
                        break

            if self.post_unload_macro is not None:
                self.run_script(self.post_unload_macro, gcmd=gcmd)
                # TODO: Add afcDeltaTime log

            cur_lane.do_enable(False)
            cur_lane.unit_obj.return_to_home(gcmd=gcmd)

            cur_lane.espooler.stats.update_database()

            self.save_vars()

        # Update tool and lane status.
        cur_lane.disable_buffer()
        cur_lane.do_enable(False)
        # estats fields are only assigned once moonraker connects, stay unset if it never does.
        if cur_lane.extruder_obj.estats._stats_ready:
            cur_lane.extruder_obj.estats.tc_tool_unload.increase_count()
        self.save_vars()
        return True

    cmd_CHANGE_TOOL_help = "change filaments in tool head"
    def cmd_CHANGE_TOOL(self, gcmd):
        """
        This function handles the tool change process. It retrieves the lane specified by the 'LANE' parameter,
        checks the filament sensor, saves the current position, and performs the tool change by unloading the
        current lane and loading the new lane.

        Optionally setting PURGE_LENGTH parameter to pass a value into poop macro.

        Optionally setting NEW_EXTRUDER_TEMP to set and wait for that temperature on the new extruder before
        performing the tool change.

        Usage
        -----
        `CHANGE_TOOL LANE=<lane> PURGE_LENGTH=<purge_length>(optional) NEW_EXTRUDER_TEMP=<temp>(optional)`

        Example
        ------
        ```
        CHANGE_TOOL LANE=lane1 PURGE_LENGTH=100 NEW_EXTRUDER_TEMP=220
        ```
        """
        # Following code originally by J0eB0l
        # U1 power resume and temperature commands pass A=0 to activate the
        # extruder without a full tool change.  Rebuild in extended-param
        # format (A=<val>) because the renamed handler (_T0) is registered
        # as a non-traditional command and expects key=value syntax.
        a_param: str = gcmd.get('A', None)
        if (a_param is not None
            and self.snapmaker_printer):
            cmd: str = gcmd.get_commandline().split()[0].upper()
            renamed = f"_{cmd}"
            if renamed in self.gcode.ready_gcode_handlers:
                sm_command = f"{renamed} A={a_param}"
                self.logger.info(f"Calling snapmakers T(n) command: {sm_command}")
                self.run_script(sm_command, gcmd=gcmd)
                return

        if self._refuse_during_calibration(gcmd): return

        # Check if the bypass filament sensor detects filament; if so, abort the tool change.
        if self._check_bypass(unload=False, gcmd=gcmd): return

        if not self.function.check_homed(gcmd=gcmd):
            return False

        purge_length = gcmd.get('PURGE_LENGTH', None)

        # Klipper macros that start with a single letter (ie T0) parse the parameter values with the equals sign
        # for some sort of backwards compatibility, so for example: T0 PURGE_LENGTH=200, the purge_length would be
        # equal to "=200". So run this check to remove it:
        if purge_length is not None:
            try:
                purge_length = float(purge_length.lstrip('='))
            except ValueError:
                self.error.AFC_error("PURGE_LENGTH must be a numeric value", pause=False, gcmd=gcmd)
                return

        new_extruder_temp = gcmd.get('NEW_EXTRUDER_TEMP', None)
        if new_extruder_temp is not None:
            try:
                new_extruder_temp = float(new_extruder_temp.lstrip('='))
            except ValueError:
                self.error.AFC_error("NEW_EXTRUDER_TEMP must be a numeric value",
                                     pause=False, gcmd=gcmd)
                return

        command_line = gcmd.get_commandline()
        self.logger.debug("CHANGE_TOOL: cmd-{}".format(command_line))

        # Remove everything after ; since it could contain strings like CHANGE in a comment and should be ignored
        command = re.sub( ';.*', '', command_line)
        command = command.split(' ')[0].upper()
        tmp = gcmd.get_commandline()
        cmd = tmp.upper()
        Tcmd = ''
        if 'CHANGE' in command:
            lane = gcmd.get('LANE', None)
            if lane is not None:
                for key in self.tool_cmds.keys():
                    if self.tool_cmds[key].upper() == lane.upper():
                        Tcmd = key
                        break
        else:
            Tcmd = command

        if Tcmd == '':
            self.error.AFC_error("I did not understand the change -- " + cmd,
                                 pause=self.function.in_print(), gcmd=gcmd)
            return

        change_to_lane_name: str = self.tool_cmds.get(Tcmd, "")
        change_to_lane = self.lanes.get(change_to_lane_name, None)
        if change_to_lane:
            change_to_lane.current_map = Tcmd
            self.CHANGE_TOOL(change_to_lane, purge_length, new_extruder_temp=new_extruder_temp,
                             gcmd=gcmd)
        else:
            self.error.AFC_error(f"Error trying to lookup lane for {Tcmd}", gcmd=gcmd)

    def CHANGE_TOOL(self, cur_lane: AFCLane, purge_length: Optional[float]=None,
                    restore_pos: bool=True, new_extruder_temp: Optional[float]=None, *,
                    gcmd: AFCGcmd) -> None:
        """
        Perform a tool change: unload the currently loaded lane (if any) and
        load `cur_lane`, heating/cooling extruders and handling infinite
        runout along the way.

        :param cur_lane: lane to change into
        :param purge_length: amount of filament to poop, passed through to TOOL_LOAD
        :param restore_pos: set False to skip `restore_pos`'s own saved-position restore after
            loading. A toolchanger's own restore after picking up a tool always runs, since
            that is needed for the swap itself, not just to resume printing.
        :param new_extruder_temp: temperature to heat the new extruder to before loading
        :param gcmd: command context to run macros through, if any
        """
        try:
            self.afcDeltaTime.set_start_time()
            # Check if the bypass filament sensor detects filament; if so, abort the tool change.
            if self._check_bypass(unload=False, gcmd=gcmd):
                return

            self.next_lane_load = cur_lane.name
            next_extruder = cur_lane.extruder_obj.th_extruder_name
            infinite_runout: bool = cur_lane.status == AFCLaneState.INFINITE_RUNOUT
            adjusting_temperature: bool = new_extruder_temp is not None or \
                (infinite_runout and self.function.get_current_extruder() != next_extruder)

            _last_lane = None
            if adjusting_temperature:
                # Heat the next extruder FIRST so that _heat_next_extruder reads the
                # current target temperature before it is changed by the cooldown below.
                next_temp = None if infinite_runout else new_extruder_temp
                result = self._heat_next_extruder(wait=False, next_temp=next_temp, gcmd=gcmd)
                if not result:
                    self.error.fix("Failed to select or heat next extruder", self.next_lane_load,
                                   gcmd=gcmd)
                    return
                if infinite_runout:
                    cur_lane.status = AFCLaneState.LOADED
                next_extruder_obj = result[0]
                target_temp = result[1]

                # Capture the old extruder (self.current changes during the toolchange,
                # so capture the reference here after heating is already queued).
                if self.current is not None:
                    _last_lane = self.lanes.get(self.current)
                    # Now cool down the old extruder when not doing infinite runout
                    if (_last_lane is not None
                        and not infinite_runout
                        and _last_lane.extruder_obj.th_extruder_name != next_extruder):
                        self._cooldown_last_extruder(_last_lane.extruder_obj, infinite_runout)

            # If the requested lane is not the current lane, proceed with the tool change.
            if cur_lane.name != self.current:
                # Save the current toolhead position to allow restoration after the tool change.
                self.save_pos()
                # Set the in_toolchange flag to prevent overwriting the saved position during potential failures.
                self.in_toolchange = True

                current_lane_name: Optional[str] = None
                unload_lane: Optional[AFCLane] = None

                # Check if the lane has completed the preparation process required for tool changes.
                if cur_lane._afc_prep_done:
                    # Log the tool change operation for debugging or informational purposes.
                    self.logger.info("Tool Change - {} -> {}".format(self.current, cur_lane.name))
                    if not self.error_state and self.number_of_toolchanges != 0 and self.current_toolchange != self.number_of_toolchanges:
                        self.current_toolchange += 1
                        self.logger.raw("//      Change {} out of {}".format(self.current_toolchange, self.number_of_toolchanges))

                    # If a current lane is loaded, unload it first.
                    current_lane_name = self.current
                    if current_lane_name is not None:
                        unload_lane = self.lanes.get(current_lane_name, None)
                        if unload_lane is None:
                            self.error.AFC_error('{} Unknown'.format(current_lane_name), gcmd=gcmd)
                            return
                        force_unload = (infinite_runout and not unload_lane.extruder_obj.is_standalone())
                        if not self.TOOL_UNLOAD(unload_lane, set_start_time=False,
                                                force_unload=force_unload, gcmd=gcmd):
                            # Abort if the unloading process fails.
                            msg = (' UNLOAD ERROR NOT CLEARED')
                            self.error.fix(msg, unload_lane, gcmd=gcmd)  #send to error handling
                            # Error happened, reset toolchanges without error count
                            # and increase unload error count
                            if self.afc_stats is not None:
                                self.afc_stats.increase_unload_error_count(self)
                            return

                        if (force_unload
                            and not unload_lane.is_direct_hub()):
                            # Eject spool before loading next lane for infinite rollover
                            self.LANE_UNLOAD(unload_lane, gcmd=gcmd)

                if adjusting_temperature:
                    # Now cool down last lanes extruder only when doing infinite runout since
                    # TOOL_UNLOAD should now be done
                    if (_last_lane is not None
                        and infinite_runout
                        and _last_lane.extruder_obj.th_extruder_name != next_extruder):
                        self._cooldown_last_extruder(_last_lane.extruder_obj, infinite_runout)

                    self.logger.info("Heating and waiting for {} for {}".format(next_extruder_obj.name,
                        "infinite runout" if infinite_runout else "tool change."))
                    if (current_lane_name is not None
                        and infinite_runout
                        and self.park
                        and self.park_cmd is not None):
                        self.logger.info("Parking while waiting for extruder to heat.")
                        self.run_script(
                            f"{self.park_cmd} EXTRUDER={unload_lane.extruder_obj.name}", gcmd=gcmd
                        )

                    next_heater = next_extruder_obj.get_heater()
                    self._wait_for_temp_within_tolerance(next_heater, target_temp, next_extruder_obj.deadband)
                    self.logger.info("{} heated and ready to print".format(next_extruder_obj.name))

                    # TODO: should do_purge_kick_wipe be called here instead?
                    if (current_lane_name is not None
                        and infinite_runout
                        and self.wipe
                        and self.wipe_cmd is not None):
                        self.logger.info("Wiping ooze...")
                        self.run_script(
                            f"{self.wipe_cmd} EXTRUDER={unload_lane.extruder_obj.name}", gcmd=gcmd)

                # Load the new lane and restore the toolhead position if successful. A manual
                # tool change run while still paused must not consume the pause's saved
                # position/mode, since AFC_RESUME still needs to restore it.
                if (self.TOOL_LOAD(cur_lane, purge_length, set_start_time=False, gcmd=gcmd)
                    and not self.error_state):
                    if (restore_pos
                        and not self.function.is_paused()):
                        self.restore_pos()
                    total_time = self.afcDeltaTime.log_total_time("Total change time:")
                    if self.afc_stats is not None:
                        self.afc_stats.average_toolchange_time.average_time(total_time)
                    self.in_toolchange = False
                    cur_lane.extruder_obj.estats.increase_toolcount_change()
                else:
                    # Error happened, reset toolchanges without error count
                    # and increase load error count
                    if self.afc_stats is not None:
                        self.afc_stats.increase_load_error_count(self)
            else:
                # Make sure lanes are synced, the active extruder may have been changed outside
                # of AFC (ACTIVATE_EXTRUDER) and the lane might not be synced properly
                self.function.handle_activate_extruder(0, gcmd=gcmd)
                self.logger.info("{} already loaded".format(cur_lane.name))
                if not self.error_state and self.current_toolchange == -1:
                    self.current_toolchange += 1
        # Copilot yes this is a bare exception, ignore please since this is being done on purpose
        # to make sure all exceptions are catched
        except Exception:
            trace = traceback.format_exc()
            self.logger.error("Unexpected error during CHANGE_TOOL:\n", traceback=trace)
            self.error.AFC_error(
                "An unexpected error occurred during CHANGE_TOOL. Please check the logs and report this issue to developers.",
                pause=self.function.in_print(), gcmd=gcmd
            )
        finally:
            self.next_lane_load = None
            self.function.log_toolhead_pos("Final Change Tool: Error State: {}, Is Paused {}, Position_saved {}, in toolchange: {}, POS: ".format(
                    self.error_state, self.function.is_paused(), self.position_saved, self.in_toolchange ))

    def _get_message(self, clear=False):
        """
        Helper function to return a message from the error message queue

        :param clear: Set to true to pop the first item out of the list
        : return Dictionary in {"message":"", "type":""} format
        """
        message = {"message":"", "type":""}
        try:
            message['message'], message["type"] = self.message_queue[0]
            if clear:
                message['message'], message["type"] = self.message_queue.pop(0)
        except IndexError:
            pass
        return message

    def get_status(self, eventtime=None):
        """
        Displays current status of AFC for webhooks
        """
        str = {}
        str['version']                  = AFC_VERSION
        str['current_load']             = self.current
        str['current_lane']             = self.current_loading
        str['next_lane']                = self.next_lane_load
        str['current_state']            = self.current_state
        str["current_toolchange"]       = self.current_toolchange if self.current_toolchange >= 0 else 0
        str["number_of_toolchanges"]    = self.number_of_toolchanges
        str['spoolman']                 = self.spoolman
        str["td1_present"]              = self.td1_present
        str["lane_data_enabled"]        = self.lane_data_enabled
        str['error_state']              = self.error_state
        str["bypass_state"]             = bool(self.get_bypass_state())
        str["quiet_mode"]               = bool(self._get_quiet_mode())
        str["position_saved"]           = self.position_saved

        unitdisplay =[]
        for UNIT in self.units.keys():
            CUR_UNIT=self.units[UNIT]
            type  =CUR_UNIT.type.replace(" ","_")
            if len(self.units[UNIT].lanes) > 0:
                unitdisplay.append(type.replace("'","") + " " + CUR_UNIT.name)
        str['units'] = list(unitdisplay)
        str['lanes'] = list(self.lanes.keys())
        str["maps"] = list(self.tool_cmds.keys())
        str["extruders"] = [e.name for e in self.tools.values()]
        str["hubs"] = list(self.hubs.keys())
        str["buffers"] = list(self.buffers.keys())
        str["message"] = self._get_message()
        str["led_state"] = self.led_state

        str["multiple_tool_mapping"] = self.enable_multiple_mapping
        return str

    def _webhooks_status(self, web_request):
        """
        Webhooks callback for <ip_address>/printer/afc/status, and displays current AFC status for everything
        """
        str = {}
        numoflanes = 0
        for unit in self.units.values():
            str.update({unit.name: { "system": {}}})
            name=[]
            for lane in unit.lanes.values():
                str[unit.name][lane.name]=lane.get_status()
                numoflanes +=1
                name.append(lane.name)
            str[unit.name]['system']['type']       = unit.type
            str[unit.name]['system']['hub_loaded'] = unit.hub_obj.state if unit.hub_obj is not None else None

        str["system"]                           = {}
        str["system"]['version']                = AFC_VERSION
        str["system"]['current_load']           = self.current
        str["system"]['num_units']              = len(self.units)
        str["system"]['num_lanes']              = numoflanes
        str["system"]['num_extruders']          = len(self.tools)
        str["system"]['spoolman']               = self.spoolman
        str["system"]["td1_present"]            = self.td1_present
        str["system"]["lane_data_enabled"]      = self.lane_data_enabled
        str["system"]["current_toolchange"]     = self.current_toolchange
        str["system"]["number_of_toolchanges"]  = self.number_of_toolchanges
        str["system"]["extruders"]              = {}
        str["system"]["hubs"]                   = {}
        str["system"]["buffers"]                = {}
        str["system"]["led_state"] = self.led_state

        for extruder in self.tools.values():
            str["system"]["extruders"][extruder.name] = extruder.get_status()

        for hub in self.hubs.values():
            str["system"]["hubs"][hub.name] = hub.get_status()

        for buffer in self.buffers.values():
            str["system"]["buffers"][buffer.name] = buffer.get_status()

        web_request.send( {"status:" : {"AFC": str}})

    cmd_AFC_M104_help = "Set extruder temperature"
    def cmd_AFC_M104(self, gcmd):
        """
        Overrides Klipper's default M104 command to set extruder temperature
        without waiting. Extends klippers default behavior by adding support for tool number (T) parameter.

        T - Tool number to set temperature for. Defaults to current extruder if not specified.<br>
        S - Temperature to set. Defaults to 0 if not specified.

        Usage
        -----
        `AFC_M104 T<extruder> S<temperature>`<br>
        or<br>
        `M104 T<extruder> S<temperature>`

        Example
        -----
        ```
        M104 T1 S250
        ```

        Example
        -----
        ```
        M104 S250
        ```
        """
        self.cmd_AFC_M109(gcmd, wait=False)

    cmd_AFC_M109_help = "Set extruder temperature and wait for it to reach the target"
    def cmd_AFC_M109(self, gcmd: GCodeCommand, wait: bool = True) -> None:
        """
        Overrides Klipper's default M109 command to set extruder temperature and wait for it to be reached.
        Extends klippers default behavior by adding support for tool number (T) and deadband (D) parameters.

        T - Tool number to set temperature for. Defaults to current extruder if not specified.<br>
        S - Temperature to set. Defaults to 0 if not specified.<br>
        D - Deadband in degrees Celsius. When specified, AFC will wait until the extruder is within
            +/- this value of the target temperature before continuing.

        Without T, raises an error instead of heating when the current extruder is not mounted after
        an AFC error or a failed tool change, so a macro can't go on to heat and purge a docked
        tool.

        Usage
        -----
        `AFC_M109 T<extruder> S<temperature> D<deadband>`<br>
        or<br>
        `M109 T<extruder> S<temperature> D<deadband>`

        Example
        -----
        ```
        M109 T1 S250 D5
        ```

        Example
        -----
        ```
        M109 S250
        ```
        """
        self.logger.debug(f"AFC_M104/M109 raw cmd: {gcmd.get_commandline()}")
        # TODO: this currently does not work correctly when lanes are remapped and a toolchanger
        # pickup macro calls M109
        toolnum: int = gcmd.get_int('T', None, minval=0)
        temp: float  = gcmd.get_float('S', 0.0)
        deadband: float = gcmd.get_float('D', None)
        snapmaker_param_a: int = gcmd.get_int('A', None)

        curr_extruder = self.function.get_current_extruder_obj()

        if toolnum is not None:
            map = "T{}".format(toolnum)
            lane = self.function.get_lane_by_map(map)
            # If A(n) is in commandline and AFC is running on a snapmaker printer lookup extruder
            # by T param. For snapmaker printers M109/M104 normally passes in `A0` when resuming, or
            # resuming from power loss.
            #
            # Example command: M104 S220 T0 A0
            # Result, AFC will heat hotend for extruder instead of the TO lane that could be mapped
            # to a different toolhead.
            if (snapmaker_param_a is not None
                and self.snapmaker_printer):
                th_extruder_name = "extruder"
                if toolnum > 0:
                    th_extruder_name = f"extruder{toolnum}"
                self.logger.debug(f"Snapmaker Temp extruder name {th_extruder_name}")

                extruder = self.tools.get(th_extruder_name, self.toolhead.get_extruder())
            elif lane is not None:
                extruder = lane.extruder_obj

                # Checking if slicer is trying to set temperature(ooze prevention) for another lane
                #   thats connected to the currently loaded extruder. Bypass this check if current
                #   extruder does not have a lane loaded, so that M109 can set temperature in a
                #   start macro for the initial tool, prior to loading filament.
                if (not self.disable_ooze_check
                    and curr_extruder
                    and curr_extruder.lane_loaded is not None):
                    for curr_extr_lane in curr_extruder.lanes:
                        lane_obj = self.lanes.get(curr_extr_lane, None)
                        if lane_obj:
                            if (lane_obj.name == curr_extruder.lane_loaded
                                and map in lane_obj.map):
                                break
                            elif (map in lane_obj.map):
                                self.logger.raw(
                                    ("<span class=warning--text>WARNING: "
                                    f"Not setting temperature for {map} since another lane is loaded for {curr_extruder.name}</span>")
                                )
                                return
                self.logger.debug("Setting temperature for {} to {}".format(lane.extruder_obj, temp))
                if extruder is None:
                    self.logger.error("extruder not configured for T{}".format(toolnum))
                    return
            else:
                self.logger.error("extruder not configured for T{}".format(toolnum))
                return
        else:
            extruder = self.toolhead.get_extruder()
            tool = self.tools.get(extruder.name)
            # An error pauses the print but not the macro that started it. During a tool change the
            # macros may heat, the new tool is not mounted yet.
            if (wait
                and temp > 0
                and (self.error_state
                     or self.error.tool_change_failed)
                and self.current_state != State.TOOL_SWAP
                and tool is not None
                and not tool.on_shuttle()):
                error_str = (f"M109: not heating {extruder.name}, it is not mounted after an "
                             "error. Use the T parameter to heat a docked tool.")
                raise gcmd.error(error_str)

        pheaters = self.printer.lookup_object('heaters')
        heater = extruder.get_heater()
        pheaters.set_temperature(heater, temp, False)  # Always set temp, don't wait yet

        # If deadband is specified, wait for temp within tolerance
        if wait and deadband is not None and temp > 0:
            self._wait_for_temp_within_tolerance(heater, temp, deadband)
            return

        # Default: wait if needed
        current_temp = heater.get_temp(self.reactor.monotonic())[0]
        should_wait = wait and abs(current_temp - temp) > self.temp_wait_tolerance
        pheaters.set_temperature(heater, temp, should_wait)
        self.logger.debug("Done setting temp")

    def _heat_next_extruder(
        self, wait=True, next_temp: Optional[float]=None, *, gcmd: AFCGcmd
    ) -> Union[Tuple[AFCExtruder, float], bool]:
        """
        Heats the next extruder if it is not the current extruder.
        This function checks if the next lane to load is specified and if it is different from the current extruder.
        If so, it retrieves the next extruder object and its heater, sets a target temperature for it, and can wait for the
        extruder to reach that temperature before proceeding with the tool change.

        :param wait: Whether to wait for the next extruder to reach the target temperature before proceeding with the tool change
        :param next_temp: The temperature to set for the next extruder. If None, uses the current toolhead extruder heater's
            target temperature as the setpoint for the next extruder.
        :param gcmd: command context to run the pause through, if any
        :return: A tuple of the next extruder object and the target temperature if successful, or False if there was an error
        """
        # Check if the current extruder is loaded with the lane to be unloaded.
        if self.next_lane_load is not None:
            next_extruder = self.lanes[self.next_lane_load].extruder_obj
        else:
            # Add correct error state if next lane load is None
            self.error.AFC_error("Next lane load is None, cannot proceed with tool change",
                                 pause=self.function.in_print(), gcmd=gcmd)
            next_extruder = None
            return False

        # get the current extruder from the toolhead and it's current temperature
        pheaters = self.printer.lookup_object('heaters')
        if next_temp is None:
            extruder = self.toolhead.get_extruder()
            current_heater = extruder.get_heater()
            current_temp = current_heater.get_temp(self.reactor.monotonic())
            set_temp = current_temp[1]
        else:
            set_temp = next_temp
        next_heater = next_extruder.get_heater()
        pheaters.set_temperature(next_heater, set_temp, False)
        self.logger.info("Heating next extruder: {} to {}".format(next_extruder.name, set_temp))

        # If the next extruder is specified and it is not the current extruder, heat the next extruder.
        if wait and (next_extruder is not None and self.function.get_current_extruder() != next_extruder.name):
            deadband = next_extruder.deadband
            self._wait_for_temp_within_tolerance(next_heater, set_temp, deadband)

        return next_extruder, set_temp

    def _cooldown_last_extruder(self, last_extruder: AFCExtruder, is_infinite_runout: bool) -> None:
        """
        Cools down the last extruder by setting its temperature to the specified value.
        This function retrieves the heater of the last extruder and sets its temperature to the specified value.

        :param last_extruder: The last/previously used extruder object to be cooled down
        :param is_infinite_runout: True if this is considered an infinite runout state and should be cooled to 0, or False for toolchange temperature drop
        :return: None
        """
        pheaters = self.printer.lookup_object('heaters')
        last_heater = last_extruder.get_heater()
        temperature = 0 if is_infinite_runout \
            else max(0, last_heater.target_temp - last_extruder.toolchange_temp_drop)
        self.logger.info("Cooling down last extruder: {} to {}".format(last_extruder.name, temperature))
        pheaters.set_temperature(last_heater, temperature, False)

    def _wait_for_temp_within_tolerance(self, heater, target_temp, tolerance=20):
        """
        Waits until the heater's temperature is within the specified tolerance.
        """
        if tolerance is None or target_temp <= 0:
            return

        min_temp = target_temp - (tolerance / 2)
        max_temp = target_temp + (tolerance / 2)

        reactor = self.printer.get_reactor()
        eventtime = reactor.monotonic()
        while not self.printer.is_shutdown():
            cur_temp, _ = heater.get_temp(eventtime)
            if min_temp <= cur_temp <= max_temp:
                return
            self.logger.debug(f"{heater.get_name()} temp: {cur_temp:.2f}C (waiting for {min_temp:.1f}..{max_temp:.1f})")
            eventtime = reactor.pause(eventtime + 1.0)

    cmd_TURN_OFF_AFC_LED_help = "Turns off all LEDs for AFC_led configurations"
    def cmd_TURN_OFF_AFC_LED(self, gcmd: Any) -> None:
        """
        This macro handles turning off all LEDs for AFC_led configurations. Color for LEDs are saved if colors
        are changed while they are turned off.

        Usage
        -----
        `TURN_OFF_AFC_LED`

        Example
        -----
        ```
        TURN_OFF_AFC_LED
        ```
        """
        self.led_state = False
        for led in self.led_obj.values():
            led.turn_off_leds()

    cmd_TURN_ON_AFC_LED_help = "Turns on all LEDs for AFC_led configurations and restores state"
    def cmd_TURN_ON_AFC_LED(self, gcmd):
        """
        This macro handles turning on all LEDs for AFC_led configurations. LEDs are restored to last previous state.

        Usage
        -----
        `TURN_ON_AFC_LED`

        Example
        -----
        ```
        TURN_ON_AFC_LED
        ```
        """
        self.led_state = True
        for led in self.led_obj.values():
            led.turn_on_leds()

    cmd_AFC_STATS_help ="Prints AFC toolchange statistics to console"
    cmd_AFC_STATS_options = {"SHORT": {"type": "int", "default": 1}}
    def cmd_AFC_STATS(self, gcmd):
        """
        This macro handles printing toolchange statistics to console.

        Optional Values
        ----
        Set SHORT=1 to have a smaller print that fits better on smaller screens. Setting `print_short_stats`
        variable in `[AFC]` section in the AFC.cfg file to True will always print statistics in short form.

        Usage
        -----
        `AFC_STATS SHORT=<1|0>`

        Example
        -----
        ```
        AFC_STATS
        ```
        """
        short = bool(gcmd.get_int("SHORT", self.short_stats))

        if self.afc_stats is None:
            self.logger.info("AFC stats are not available, Moonraker never connected.")
            return
        self.afc_stats.print_stats(afc_obj=self, short=short)

    cmd_AFC_CHANGE_BLADE_help = "Sets cutter blade changed date and resets total count since blade was changed"
    def cmd_AFC_CHANGE_BLADE(self, gcmd: GCodeCommand):
        """
        This macro handles resetting cut total since blade was last changed and updates the data
        the blade was last changed to current date time when this macro was run.

        Extruder variable is optional and will default to 'extruder'

        Usage
        -----
        `AFC_CHANGE_BLADE EXTRUDER=<extruder>`

        Example
        -----
        ```
        AFC_CHANGE_BLADE EXTRUDER=extruder1
        ```
        """
        extruder: str = gcmd.get("EXTRUDER", "extruder")
        extruder_obj = self.tools.get(extruder, None)
        if extruder_obj:
            extruder_obj.estats.last_blade_changed.set_current_time()
            extruder_obj.estats.cut_total_since_changed.reset_count()
            self.logger.info(f"Cutter blade stats reset for {extruder}")
        else:
            self.logger.error(f"{extruder} is not a valid extruder name")

    cmd_AFC_RESET_STATS_help ="Resets stats for a given extruder or lane"
    cmd_AFC_RESET_STATS_options = {"EXTRUDER": {"type": "string", "default":''},
                                   "LANE": {"type":"string", "default": ''}}
    def cmd_AFC_RESET_STATS(self, gcmd: GCodeCommand):
        """
        This macro handles resetting extruder(s) and lane(s) change total's. You can reset
        each extruder or lane one by one or use `all`. When using the command,
        moonrakers database will be backedup just incase you want to restore the old data.

        When using `all` for extruders, this will trigger AFC will to start using a different
        calculation when printing lane change times. AFC will now keep track of the total
        times and divide by the number of changes.

        For example the following will reset extruder change times/counts and start using the
        new calculation.

        `AFC_RESET_STATS EXTRUDER=all`

        Usage
        -----
        `AFC_RESET_STATS EXTRUDER=<extruder_name> LANE=<lane_name>`

        Example
        -----
        ```
        AFC_RESET_STATS EXTRUDER=extruder LANE=lane1
        ```
        """
        extruder: str = gcmd.get('EXTRUDER', None)
        lane: str = gcmd.get("LANE", None)

        def reset_lane(lane: AFCLane):
            lane.lane_load_count.reset_count()
            self.logger.info(f'Lane stats reset for {lane.name}')

        def reset_extruder(extruder: AFCExtruder):
            extruder.estats.reset_stats()
            self.logger.info(f'Extruder stats reset for {extruder.name}')

        if extruder or lane:
            if not self.db_backup and self.moonraker is not None:
                error = self.moonraker.trigger_db_backup()
                if error: return
                self.db_backup = True

        if extruder:
            if "all" in extruder.lower():
                for extruder_obj in self.tools.values():
                    reset_extruder(extruder_obj)
                if self.afc_stats is not None:
                    self.afc_stats.average_tool_load_time.reset_count()
                    self.afc_stats.reset_average_times()
            else:
                extruder_obj: AFCExtruder = self.tools.get(extruder, None)
                if extruder_obj:
                    reset_extruder(extruder_obj)
                else:
                    self.logger.error(f"{extruder} is not a valid extruder name")

        if lane:
            if "all" in lane.lower():
                for lane_obj in self.lanes.values():
                    reset_lane(lane_obj)
            else:
                lane_obj: AFCLane = self.lanes.get(lane, None)
                if lane_obj:
                    reset_lane(lane_obj)
                else:
                    self.logger.error(f"{lane} is not a valid lane name")

        if extruder is None and lane is None:
            self.logger.info("A valid EXTRUDER or LANE needs to be specified to reset")

    cmd_AFC_CLEAR_MESSAGE_help = "Macro to clear error and warning message from AFC message queue"
    def cmd_AFC_CLEAR_MESSAGE(self, gcmd):
        """
        This macro handles clearing one message at a time for messages that show up mainsail/klipperscreen/fluidd gui's.

        USAGE
        -----
        `AFC_CLEAR_MESSAGE`

        Example
        -----
        ```
        AFC_CLEAR_MESSAGE
        ```
        """
        self._get_message(clear=True)

    cmd__AFC_TEST_MESSAGES_help = "Macro to send test messages for testing"
    def cmd__AFC_TEST_MESSAGES(self, gcmd):
        self.logger.error("Test Message 1")
        self.logger.error("Test Message 2")
        self.logger.error("Test Message 3")
