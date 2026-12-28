# Armored Turtle Automated Filament Changer
#
# Copyright (C) 2024-2026 Armored Turtle
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from __future__ import annotations

import ast
import traceback
import chelper
from extras.force_move import calc_move_time

try:
    from printer import message_ready as READY # type: ignore
except ImportError:
    from klippy import message_ready as READY
from configparser import Error as error
from math import ceil

from typing import TYPE_CHECKING, Any, Optional, Union, Dict, cast

if TYPE_CHECKING:
    from klippy import Printer
    from reactor import PollReactor, SelectReactor
    from configfile import ConfigWrapper
    from kinematics.extruder import PrinterExtruder
    from gcode import GCodeCommand
    from afc_lib.utils import AFCGcmd
    from toolhead import ToolHead
    from extras.heaters import Heater
    from extras.AFC import afc
    from extras.AFC_Toolchanger import AFCToolchangerUnit
    from extras.AFC_functions import afcFunction
    from afc_lib.moonraker import AFC_moonraker
    from extras.AFC_lane import AFCLane
    from extras.filament_switch_sensor import SwitchSensor
    from extras.gcode_macro import PrinterGCodeMacro, TemplateWrapper

try: from afc_lib.utils import ERROR_STR
except: raise error("Error when trying to import afc_lib.utils.ERROR_STR\n{trace}".format(
                    trace=traceback.format_exc()))

try: from afc_lib.toolchanger import (RESTORE_AXES, parse_restore_axes, DETECT_UNAVAILABLE,
                                      DETECT_ABSENT, DETECT_PRESENT)
except:
    error_str = ERROR_STR.format(import_lib="afc_lib.toolchanger", trace=traceback.format_exc())
    raise error(error_str)

try: from afc_lib.unit.atc import ATC_DEFAULT_TEMPLATES
except:
    error_str = ERROR_STR.format(import_lib="afc_lib.unit.atc", trace=traceback.format_exc())
    raise error(error_str)

try: from afc_lib.sensors import (add_filament_switch, VirtualFilamentSensor,
                                          PollingEndstopWrapper)
except: raise error(ERROR_STR.format(import_lib="afc_lib.sensors", trace=traceback.format_exc()))

try: from extras.AFC_lane import AFCLane, AFCU1Lane
except: raise error(ERROR_STR.format(import_lib="AFC_lane", trace=traceback.format_exc()))

try: from extras.AFC import AFCLaneState, State
except: raise error(ERROR_STR.format(import_lib="AFC", trace=traceback.format_exc()))

try: from afc_lib.stats import AFCStats_var
except: raise error(ERROR_STR.format(import_lib="afc_lib.stats", trace=traceback.format_exc()))

try: from extras.AFC_stepper import TrapqAppendWrapper, _alloc_x_stepper_kinematics
except: raise error(ERROR_STR.format(import_lib="AFC_stepper", trace=traceback.format_exc()))

LARGE_TIME_OFFSET = 99999.9

class AFCExtruderStats:
    """
    Holds a single value for stat tracking. Also has common functions to
    increment, reset, set time and average time for time values. This class also
    has the ability to update moonrakers database with value.

    Upon initializing this class, value is retrieved from dictionary if it exists
    and sets internal value to this, or zero if it does not exist.

    Parameters
    ----------------
    extruder_name: string
        Extruders name to use when retrieving and storing data in moonraker
    extruder_obj: AFCExtruder
        AFCExtruder object for extruder
    cut_threshold: integer
        Cut threshold set by user in AFC config
    """
    def __init__(self, extruder_name: str, extruder_obj: AFCExtruder, cut_threshold: int):
        self.name = extruder_name
        self.obj  = extruder_obj
        self.logger = extruder_obj.logger
        self.moonraker: AFC_moonraker

        self.cut_total: AFCStats_var
        self.cut_total_since_changed: AFCStats_var
        self.last_blade_changed: AFCStats_var
        self.cut_threshold_for_warning: int  = cut_threshold
        self.threshold_warning_sent     = False
        self.threshold_error_sent       = False

        self.tc_total: AFCStats_var
        self.tc_tool_unload: AFCStats_var
        self.tc_tool_load: AFCStats_var

        # Stats fields above are only assigned once handle_moonraker_stats runs,
        # which requires a successful moonraker connection; guards check_cut_threshold
        # against running before that, e.g. when moonraker never connects.
        self._stats_ready: bool = False

    def handle_moonraker_stats(self):
        """
        Function that should be called at the beginning of PREP so that moonraker has
        enough time to start before AFC tries to connect. This fixes a race condition that can
        happen between klipper and moonraker when first starting up.
        """
        self.moonraker = self.obj.afc.moonraker
        values = self.moonraker.get_afc_stats()

        cut_parent_name = f'{self.name}.cut'
        tool_parent_name = f'{self.name}.change_count'
        if self.name == 'extruder':
            # get the data from cut and toolchange_count
            # after getting data update parent name and delete entry if using old structure
            self.cut_total                  = AFCStats_var("cut", "cut_total", values,
                                                           self.moonraker, cut_parent_name)
            self.cut_total_since_changed    = AFCStats_var("cut", "cut_total_since_changed", values,
                                                           self.moonraker, cut_parent_name)
            self.last_blade_changed         = AFCStats_var("cut", "last_blade_changed", values,
                                                           self.moonraker, cut_parent_name)

            self.tc_total                   = AFCStats_var("toolchange_count", "total", values,
                                                           self.moonraker, tool_parent_name)
            self.tc_tool_unload             = AFCStats_var("toolchange_count", "tool_unload", values,
                                                           self.moonraker, tool_parent_name)
            self.tc_tool_load               = AFCStats_var("toolchange_count", "tool_load", values,
                                                           self.moonraker, tool_parent_name)
        else:
            self.cut_total                  = AFCStats_var(cut_parent_name, "cut_total", values,
                                                           self.moonraker)
            self.cut_total_since_changed    = AFCStats_var(cut_parent_name, "cut_total_since_changed", values,
                                                           self.moonraker)
            self.last_blade_changed         = AFCStats_var(cut_parent_name, "last_blade_changed", values,
                                                           self.moonraker)

            self.tc_total                   = AFCStats_var(cut_parent_name, "total", values,
                                                           self.moonraker)
            self.tc_tool_unload             = AFCStats_var(cut_parent_name, "tool_unload", values,
                                                           self.moonraker)
            self.tc_tool_load               = AFCStats_var(cut_parent_name, "tool_load", values,
                                                           self.moonraker)

        self.tool_selected   = AFCStats_var(tool_parent_name, "tool_selected", values, self.moonraker)
        self.tool_unselected = AFCStats_var(tool_parent_name, "tool_unselected", values, self.moonraker)

        if self.last_blade_changed.value == 0:
            self.last_blade_changed.value = "N/A"
            self.last_blade_changed.update_database()

        self._stats_ready = True

    def check_cut_threshold(self):
        """
        Function checks current cut value against users threshold value, outputs warning when cut is within
        1k cuts of threshold. Outputs errors once number of cuts exceed threshold
        """
        if not self._stats_ready:
            return

        send_message = False
        message_type = None
        blade_changed_date_string = self.last_blade_changed
        span_start = "<span class=warning--text>"
        if 0 == self.last_blade_changed.value:
            blade_changed_date_string = "N/A"

        if self.cut_total_since_changed.value >= self.cut_threshold_for_warning:
            warning_msg_time        = "Time"
            warning_msg_threshold   = "have exceeded"
            span_start              = "<span class=error--text>"
            message_type            = "error"
            if not self.threshold_error_sent:
                self.threshold_error_sent = send_message = True

        elif self.cut_total_since_changed.value >= (self.cut_threshold_for_warning - 1000):
            warning_msg_time        = "Almost time"
            warning_msg_threshold   = "is about to exceeded"
            span_start              = "<span class=warning--text>"
            message_type            = "warning"
            if not self.threshold_warning_sent:
                self.threshold_warning_sent = send_message = True
        else:
            return

        warning_msg = f"{warning_msg_time} to change cutting blade as your blade has performed {self.cut_total_since_changed} cuts\n"
        warning_msg += f"since changed on {blade_changed_date_string}. Number of cuts {warning_msg_threshold} set threshold of {self.cut_threshold_for_warning}.\n"
        warning_msg +=  "Once blade is changed, execute AFC_CHANGE_BLADE macro to reset count and date changed.\n"
        if send_message:
            self.logger.raw( f"{span_start}{warning_msg}</span>")
            self.logger.afc.message_queue.append((warning_msg, message_type))

    def increase_cut_total(self):
        """
        Helper function for increasing all cut counts
        """
        if not self._stats_ready:
            return

        self.cut_total.increase_count()
        self.cut_total_since_changed.increase_count()
        self.check_cut_threshold()

    def increase_toolcount_change(self):
        """
        Helper function for increasing total toolchange count and number of toolchanges with
        error count.
        """
        if not self._stats_ready:
            return

        self.tc_total.increase_count()
        self.obj.afc.afc_stats.increase_toolchange_wo_error()

    def reset_stats(self):
        """
        Resets extruders load/unload/change total/select/unselect values and updates database
        """
        if not self._stats_ready:
            return

        self.tc_total.reset_count()
        self.tc_tool_unload.reset_count()
        self.tc_tool_load.reset_count()
        self.tool_selected.reset_count()
        self.tool_unselected.reset_count()

class AFCExtruder:
    common_error = "[{}] not found in config file for {}"
    def __init__(self, config: ConfigWrapper) -> None:
        """
        Reads the extruder config and sets up the tool and its virtual lane.

        :param config: AFC_extruder config section
        """
        self.printer:Printer = config.get_printer()
        buttons         = self.printer.load_object(config, 'buttons')
        self.afc: afc   = self.printer.load_object(config, 'AFC')
        self.gcode      = self.printer.load_object(config, 'gcode')
        self.logger     = self.afc.logger
        self.reactor: Union[PollReactor, SelectReactor] = self.printer.get_reactor()
        self.printer.register_event_handler("klippy:connect", self.handle_connect)
        self.printer.register_event_handler("afc:moonraker_connect", self.handle_moonraker_connect)
        self.printer.register_event_handler("klippy:ready", self.handle_ready)

        self.extruder_move_timer= self.reactor.register_timer(self.extruder_move_cb)
        self.temp_check_timer   = self.reactor.register_timer(self.temp_check_cb)

        self.toolhead_extruder: PrinterExtruder
        self.fullname                   = config.get_name()

        self.name: str                  = self.fullname.split(' ')[-1]
        self.th_extruder_name: str      = config.get("extruder_name", self.name)
        self._check_extruder_name()

        self.tool_start                 = config.get('pin_tool_start', None)                                            # Pin for sensor before(pre) extruder gears
        self.tool_end                   = config.get('pin_tool_end', None)                                              # Pin for sensor after(post) extruder gears (optional)
        self.tool_stn                   = config.getfloat("tool_stn", 72)                                               # Distance in mm from the toolhead sensor to the tip of the nozzle in mm, if `tool_end` is defined then distance is from this sensor
        self.tool_stn_unload            = config.getfloat("tool_stn_unload", 100)                                       # Distance to move in mm while unloading toolhead
        self.tool_sensor_after_extruder = config.getfloat("tool_sensor_after_extruder", 0)                              # Extra distance to move in mm once the pre- / post-sensors are clear. Useful for when only using post sensor, so this distance can be the amount to move to clear extruder gears
        self.tool_unload_speed          = config.getfloat("tool_unload_speed", 25)                                      # Unload speed in mm/s when unloading toolhead. Default is 25mm/s.
        self.tool_load_speed            = config.getfloat("tool_load_speed", 25)                                        # Load speed in mm/s when loading toolhead. Default is 25mm/s.
        self.buffer_name                = config.get('buffer', None)                                                    # Buffer to use for extruder, this variable can be overridden per lane
        self.enable_sensors_in_gui      = config.getboolean("enable_sensors_in_gui",    self.afc.enable_sensors_in_gui) # Set to True toolhead sensors switches as filament sensors in mainsail/fluidd gui, overrides value set in AFC.cfg
        self.enable_runout              = config.getboolean("enable_tool_runout",       self.afc.enable_tool_runout)
        self.enable_runout_in_bypass    = config.getboolean("enable_runout_in_bypass", self.afc.enable_runout_in_bypass)
        self.debounce_delay             = config.getfloat("debounce_delay",             self.afc.debounce_delay)
        self.deadband                   = config.getfloat("deadband", 2)                                                # Deadband for extruder heater, default is 2 degrees Celsius
        self.toolchange_temp_drop: float = config.getfloat("toolchange_temp_drop",    self.afc.toolchange_temp_drop)  # Degrees to drop this extruder's temperature after it is the old extruder in a toolchange. Overrides global toolchange_temp_drop in AFC.cfg

        self.toolhead_leds              = config.get('led_name', None)
        self.toolhead_status_index      = config.get('status_led_idx', None)
        self.toolhead_nozzle_index      = config.get('nozzle_led_idx', None)
        self.toolhead_led_obj           = None
        self.set_status_color_fn        = None
        self.check_transmit_status_fn   = None
        self.status_led_count:int       = 0
        self._captured_toolhead_temp: Optional[dict] = None
        self.next_pickup: bool          = False
        self.status: State              = State.IDLE

        # U1 only related variables
        self.filament_sensor_name: str  = config.get('u1_filament_sensor_name', None)
        self.park_detector: str         = config.get("u1_park_detector_name", None)

        if self.toolhead_status_index:
            self.toolhead_status_index  = self.afc.function._get_led_indexes(self.toolhead_status_index)

        if self.toolhead_nozzle_index:
            self.toolhead_nozzle_index  = self.afc.function._get_led_indexes(self.toolhead_nozzle_index)

        # If both status and nozzle indexes are provided, verify that they do not overlap
        if (self.toolhead_nozzle_index
            and self.toolhead_status_index):
            led_index_intersection = set(self.toolhead_status_index) & set(self.toolhead_nozzle_index)

            if len(led_index_intersection) > 0:
                raise error(f"{self.fullname} have overlapping led index(s) {list(led_index_intersection)}. Please fix and restart.")

        self.tc_unit_name: Optional[str] = config.get("toolchanger_unit", None)
        self.tc_unit_obj: Optional[AFCToolchangerUnit] = None
        self.tc_lane: Optional[AFCLane|None]            = None
        # klipper-toolchanger tool of this extruder, only used with `backend: ktc`
        self.tool: Optional[str]        = config.get('tool', None)
        self.tool_obj: Any              = None
        self.map: list                  = config.getlist('map', [])
        self.no_lanes                   = False
        self.custom_tool_swap: Optional[str] = config.get("custom_tool_swap", None)
        self.custom_unselect: Optional[str] = config.get("custom_unselect", None)
        self._load_tool_config(config)
        self.enable_standalone_purge: bool  = config.getboolean("enable_standalone_purge",
                                                                self.afc.enable_standalone_purge)
        self.standalone_auto_load_unload: bool  = config.getboolean("standalone_auto_load_unload",
                                                                    self.afc.standalone_auto_load_unload)

        self.lane_loaded: Optional[str] = None
        self.lanes: Dict                = {}
        self.load_active                = False
        self.current_move_distance: float = 0
        self.estats = AFCExtruderStats(self.th_extruder_name, self, self.afc.tool_cut_threshold)

        # U1 only related variables
        self.park_detector_obj   = None

        self.tool_start_state = False
        self.fila_tool_start: SwitchSensor|VirtualFilamentSensor|None=None
        # Software MCU endstop for a U1-style motion sensor (set below when one
        # is configured), so it can be homed against like a pin_tool_start switch.
        self.tool_start_endstop: Optional[PollingEndstopWrapper] = None

        # Per-lane clones of tool_start_endstop, keyed by lane name, so lanes
        # sharing this extruder's U1 sensor each home against their own
        # endstop instead of piling every lane's stepper onto one shared
        # get_steppers() list. See get_tool_start_endstop_for_lane.
        self._lane_tool_start_endstops: Dict[str, PollingEndstopWrapper] = {}
        if self.tool_start is not None:
            if "unknown" == self.tool_start.lower():
                raise error(f"Unknown is not valid for pin_tool_start in [{self.fullname}] config.")

            if self.tool_start == "buffer":
                self.logger.info("Setting up as buffer")
            elif self.tool_start == "virtual":
                # Virtual toolhead sensor for toolheads without a physical sensor (standalone
                # toolchanger lanes only)
                self.fila_tool_start = VirtualFilamentSensor(self.printer,
                                                             f"{self.name}_tool_start", self.logger,
                                                             show_in_gui=self.enable_sensors_in_gui,
                                                             enable_cb=self._virtual_tool_start_toggle)
                self.orig_note_filament_present = self.fila_tool_start.runout_helper.note_filament_present
            else:
                self.fila_tool_start, self.debounce_button_start = add_filament_switch(f"{self.name}_tool_start", self.tool_start, self.printer,
                                                                                    self.enable_sensors_in_gui, self.handle_start_runout, self.enable_runout,
                                                                                    self.debounce_delay )
                buttons.register_buttons([self.tool_start], self.tool_start_callback)
        elif self.filament_sensor_name is not None:
            filament_motion_name = f"filament_motion_sensor {self.filament_sensor_name}"
            try:
                self.fila_tool_start = self.printer.load_object(config, filament_motion_name)
            except error:
                error_str = self.common_error.format(filament_motion_name, self.fullname)
                raise error(error_str)
            self.orig_note_filament_present = self.fila_tool_start.runout_helper.note_filament_present
            self.fila_tool_start.runout_helper.note_filament_present = self.note_tool_start_callback
            self.fila_tool_start.runout_helper.runout_pause = False
            self.fila_tool_start.runout_helper.runout_gcode = 1
            self.fila_tool_start.runout_helper._runout_event_handler = self.handle_start_runout
            # Already a plain boolean, so this just needs a poll loop, not
            # threshold math; any MCU works since the sensor's own MCU isn't reachable from here.
            self.tool_start_endstop = PollingEndstopWrapper(
                self.reactor, lambda: self.printer.lookup_object('mcu'),
                lambda: bool(getattr(self.fila_tool_start, 'runout_buttun_state', False)))
            # Registered here since unit_obj.extruder_obj isn't resolved until
            # connect time; attaching it to a stepper is deferred to handle_unit_connect.
            query_endstops = self.printer.load_object(config, "query_endstops")
            try:
                query_endstops.register_endstop(self.tool_start_endstop,
                                                f"{self.name}_tool_start")
            except Exception as e:
                err_msg = f"Error trying to register tool_start endstop for {self.fullname}.\n Error:{e}"
                raise error(err_msg)

        self.tool_end_state = False
        if self.tool_end is not None:
            if "unknown" == self.tool_end.lower():
                raise error(f"Unknown is not valid for pin_tool_end in [{self.fullname}] config.")

            buttons.register_buttons([self.tool_end], self.tool_end_callback)
            self.fila_tool_end, self.debounce_button_end = add_filament_switch(f"{self.name}_tool_end", self.tool_end, self.printer,
                                                                                self.enable_sensors_in_gui, self.handle_end_runout, self.enable_runout,
                                                                                self.debounce_delay )

        self.common_save_msg = "\nRun SAVE_EXTRUDER_VALUES EXTRUDER={} once done to update values in config".format(self.name)

        if self.tc_unit_name:
            config.fileconfig.set(config.section, "unit", self.tc_unit_name.split()[-1])
            config.fileconfig.set(config.section, "extruder", self.name)
            config.fileconfig.set(config.section, "hub", "direct")
            config.fileconfig.set(config.section, "standalone", "True")
            if self.afc.snapmaker_printer:
                self.tc_lane = AFCU1Lane(config)
            else:
                self.tc_lane = AFCLane(config)
            self.printer.objects[f"AFC_lane {self.name}"] = self.tc_lane
            # TODO: Once homing is in create common function for this and AFC_stepper

            # Check for Klipper new motion queuing update
            try:
                self.motion_queuing = self.printer.load_object(config, "motion_queuing")
            except Exception:
                self.motion_queuing = None

            ffi_main, ffi_lib = chelper.get_ffi()
            self.stepper_kinematics = _alloc_x_stepper_kinematics(ffi_main, ffi_lib)

            trapq_append_wrapper = TrapqAppendWrapper()
            self.prev_sk = self.prev_trapq = None
            if self.motion_queuing is not None:
                self.trapq          = self.motion_queuing.allocate_trapq()
                _trapq_append       = self.motion_queuing.lookup_trapq_append()
            else:
                self.trapq                  = ffi_main.gc(ffi_lib.trapq_alloc(), ffi_lib.trapq_free)
                _trapq_append               = ffi_lib.trapq_append
                self.trapq_finalize_moves   = ffi_lib.trapq_finalize_moves

            self.trapq_append = lambda *args: trapq_append_wrapper.trapq_append(_trapq_append, *args)

        self.show_macros = self.afc.show_macros
        self.function: afcFunction = self.printer.load_object(config, 'AFC_functions')

        self.function.register_mux_command(self.show_macros, 'UPDATE_TOOLHEAD_SENSORS', "EXTRUDER", self.name,
                                           self.cmd_UPDATE_TOOLHEAD_SENSORS, self.cmd_UPDATE_TOOLHEAD_SENSORS_help,
                                           self.cmd_UPDATE_TOOLHEAD_SENSORS_options)
        self.function.register_mux_command(self.show_macros, 'SAVE_EXTRUDER_VALUES', "EXTRUDER", self.name,
                                           self.cmd_SAVE_EXTRUDER_VALUES, self.cmd_SAVE_EXTRUDER_VALUES_help,
                                           self.cmd_SAVE_EXTRUDER_VALUES_options)
        if self.toolhead_leds:
            self.function.register_mux_command(self.show_macros, 'AFC_SET_EXTRUDER_LED', "EXTRUDER", self.name,
                                            self.cmd_AFC_SET_EXTRUDER_LED, self.cmd_AFC_SET_EXTRUDER_LED_help,
                                            self.cmd_AFC_SET_EXTRUDER_LED_options)

    def __str__(self):
        return self.name

    @property
    def tool_number(self) -> int:
        """
        Tool number taken from the toolhead extruder name, `extruder` is 0 and `extruder3` is 3.
        Falls back to 0 if the name has no number.

        :return int: Tool number of the extruder
        """
        if self.th_extruder_name == "extruder":
            return 0
        try:
            return int(self.th_extruder_name.replace("extruder", ""))
        except ValueError:
            return 0

    def _load_tool_config(self, config: ConfigWrapper) -> None:
        """
        Reads the native toolchanger offsets, gcode templates, params and detection pin.
        Options not set here fall back to the values in the `[AFC_Toolchanger]` section.

        :param config: Config wrapper for this `[AFC_extruder]` section
        """
        tc_config: Optional[ConfigWrapper] = None
        if self.tc_unit_name:
            tc_section = f"AFC_Toolchanger {self.tc_unit_name}"
            if config.has_section(tc_section):
                tc_config = config.getsection(tc_section)

        self.gcode_x_offset: float = self._tool_float(config, tc_config, "gcode_x_offset")
        self.gcode_y_offset: float = self._tool_float(config, tc_config, "gcode_y_offset")
        self.gcode_z_offset: float = self._tool_float(config, tc_config, "gcode_z_offset")

        self.params: Dict[str, Any] = {}
        if tc_config is not None:
            self.params.update(self._get_params(tc_config))
        own_params = self._get_params(config)
        self.params.update(own_params)
        # Params set in this section, the others follow the toolchanger section
        self.own_params = set(own_params)

        self.t_command_restore_axis: str = self._tool_restore_axes(config, tc_config)

        # Text of each gcode template by option name, a loaded template does not keep it
        self.gcode_text: Dict[str, str] = {}
        self.pickup_gcode: TemplateWrapper = self._tool_template(config, tc_config, "pickup_gcode")
        self.dropoff_gcode: TemplateWrapper = self._tool_template(config, tc_config,
                                                                  "dropoff_gcode")
        self.before_change_gcode: TemplateWrapper = self._tool_template(config, tc_config,
                                                                        "before_change_gcode")
        self.after_change_gcode: TemplateWrapper = self._tool_template(config, tc_config,
                                                                       "after_change_gcode")

        self.fan_name: Optional[str] = config.get("fan", None)
        self.fan: Any = None
        self.detect_state: str = DETECT_UNAVAILABLE
        self.detection_pin: Optional[str] = config.get("detection_pin", None)
        if self.detection_pin:
            self.printer.load_object(config, "buttons").register_buttons([self.detection_pin],
                                                                         self._handle_detect)
            self.detect_state = DETECT_PRESENT

    def _tool_float(self, config: ConfigWrapper, tc_config: Optional[ConfigWrapper],
                    option: str) -> float:
        """
        Float option from this section, falling back to the toolchanger section, then 0.0.

        :param config: This `[AFC_extruder]` config section
        :param tc_config: `[AFC_Toolchanger]` config section, if any
        :param option: Option name to read
        :return float: Option value
        """
        default = tc_config.getfloat(option, 0.0) if tc_config is not None else 0.0
        return config.getfloat(option, default)

    def _tool_restore_axes(self, config: ConfigWrapper,
                           tc_config: Optional[ConfigWrapper]) -> str:
        """
        `t_command_restore_axis` from this section, falling back to the toolchanger section, then
        all axes.

        :param config: This `[AFC_extruder]` config section
        :param tc_config: `[AFC_Toolchanger]` config section, if any
        :return str: Upper case axes in X, Y, Z order, empty to restore nothing
        """
        option = "t_command_restore_axis"
        default = tc_config.get(option, RESTORE_AXES) if tc_config is not None else RESTORE_AXES
        try:
            return parse_restore_axes(config.get(option, default))
        except ValueError as e:
            error_str = f"[{config.get_name()}] {option} {e}"
            raise error(error_str)

    def _tool_template(self, config: ConfigWrapper, tc_config: Optional[ConfigWrapper],
                       option: str) -> TemplateWrapper:
        """
        Gcode template from this section, falling back to the toolchanger section, then to the
        built-in text of an atc unit, then empty.

        :param config: This `[AFC_extruder]` config section
        :param tc_config: `[AFC_Toolchanger]` config section, if any
        :param option: Option name to read
        :return TemplateWrapper: Loaded template
        """
        default = tc_config.get(option, "") if tc_config is not None else ""
        if (not default
            and tc_config is not None
            and tc_config.get("backend", "ktc").lower() == "atc"):
            default = ATC_DEFAULT_TEMPLATES.get(option, "")
        gcode_macro: PrinterGCodeMacro = self.printer.load_object(config, "gcode_macro")
        self.gcode_text[option] = config.get(option, default)
        template: TemplateWrapper = gcode_macro.load_template(config, option, default)
        return template

    def _get_params(self, config: ConfigWrapper) -> Dict[str, Any]:
        """
        Reads every `params_*` option as a python literal, option names keep the prefix.

        :param config: Config section to read from
        :return Dict[str, Any]: Parsed params
        """
        params: Dict[str, Any] = {}
        for option in config.get_prefix_options("params_"):
            try:
                params[option] = ast.literal_eval(config.get(option))
            except (ValueError, SyntaxError):
                error_str = (f"Option '{option}' in section '{config.get_name()}' is not a "
                             "valid python literal")
                raise error(error_str)
        return params

    def uses_native_swap(self) -> bool:
        """
        True when this extruder is part of a toolchanger that changes tools itself, meaning the
        unit does not use klipper-toolchanger and no `custom_tool_swap` macro is configured.
        False until the toolchanger unit is known.

        :return bool: True for native toolchanger tools
        """
        return (self.tc_unit_obj is not None
                and self.tc_unit_obj.native_swap
                and self.custom_tool_swap is None)

    def _is_active_tool(self) -> bool:
        """
        Checks if the toolchanger has this tool picked up.

        :return bool: True if this tool is the toolchanger's active tool
        """
        return (self.tc_unit_obj is not None
                and getattr(self.tc_unit_obj, "active_tool", None) is self)

    def _handle_detect(self, eventtime: float, is_triggered: bool) -> None:
        """
        Button callback for the detection pin. A triggered pin means the tool is not mounted,
        matching klipper-toolchanger.

        :param eventtime: Time of the pin change
        :param is_triggered: True when the pin is triggered
        """
        self.detect_state = DETECT_ABSENT if is_triggered else DETECT_PRESENT
        # A klipper-toolchanger unit does not follow detection pins
        note_detect_change = getattr(self.tc_unit_obj, "note_detect_change", None)
        if note_detect_change is not None:
            note_detect_change(eventtime)

    def get_tool_status(self) -> Dict[str, Any]:
        """
        Tool values exposed to toolchanger gcode templates as `tool`, same names as
        klipper-toolchanger so existing dock macros keep working.

        :return Dict[str, Any]: `params_*` values plus name, offsets and detection state
        """
        return {**self.params,
                'name': self.name,
                'toolchanger': self.tc_unit_name,
                'detect_state': self.detect_state,
                'tool_number': self.tool_number,
                'extruder': self.th_extruder_name,
                'fan': self.fan_name,
                'active': self._is_active_tool(),
                'gcode_x_offset': self.gcode_x_offset,
                'gcode_y_offset': self.gcode_y_offset,
                'gcode_z_offset': self.gcode_z_offset}

    def get_tool_start_endstop_for_lane(self, lane_name: str) -> Optional[PollingEndstopWrapper]:
        """
        Return a per-lane PollingEndstopWrapper that polls this extruder's U1
        tool_start sensor, creating and registering one on first use. Lanes
        sharing this extruder must each call this instead of adding their
        stepper directly to tool_start_endstop, so one lane's homing move
        doesn't pull in other lanes' steppers via a shared stepper list.

        :param lane_name: Name of the lane requesting its own endstop.
        :return Optional[PollingEndstopWrapper]: Per-lane endstop, or None if
            this extruder has no U1-style software tool_start endstop.
        """
        if self.tool_start_endstop is None:
            return None
        if lane_name not in self._lane_tool_start_endstops:
            query_endstops = self.printer.lookup_object('query_endstops')
            endstop_name = f"{lane_name}_tool_start"
            self._lane_tool_start_endstops[lane_name] = self.tool_start_endstop.for_stepper(
                endstop_name, query_endstops)
        return self._lane_tool_start_endstops[lane_name]

    def _check_extruder_name(self):
        """
        Helper method the verify that "extruder" exists in either the config name or in
        extruder_name variable. If "extruder" is not found, raises a ConfigParser.Error with
        a message to display to the user.
        """
        if "extruder" not in self.th_extruder_name:
            error_str = (f"Missing extruder reference in [{self.fullname}] section. The word " \
                         "extruder must appear either in the section name " \
                         "([AFC_extruder extruder(n)]) or in the extruder_name variable " \
                         "(extruder_name: extruder(n)).")
            raise error(error_str)

    def check_lanes(self):
        # Checks to see if there are multiple lanes per toolhead, remove self created lane if
        # there are more than 1 lanes registered
        if self.tc_lane is None:
            return

        if len(self.lanes) > 1 and self.lanes.get(self.tc_lane.name):
            self.tc_lane.unit_obj.lanes.pop(self.tc_lane.name)
            self.lanes.pop(self.tc_lane.name)
            self.afc.lanes.pop(self.tc_lane.name)
            self.printer.objects.pop(f"AFC_lane {self.name}")

    def handle_ready(self):
        # Check to see if extruder name is currently in `self.lanes`, if it is then that means that
        # no other lanes are setup for this extruder, and that this is a "standalone" toolhead
        if self.name in self.lanes:
            self.no_lanes = True
            self.logger.info(f"{self.name} no lanes")
            # Due to race conditions at startup, these variables might not be set correctly,
            #  set to current tool start state
            self.tc_lane._load_state = self.tc_lane.prep_state = self.tool_start_state

            if self.tool_start_state:
                self.tc_lane.set_loaded(gcmd="callback")
                self.tc_lane.set_tool_loaded(gcmd="callback")

            if self.tool_start == "buffer":
                error_msg = (
                    f"buffer is not valid config for pin_tool_start when using {self.name} "
                    "as a standalone extruder"
                )
                raise error(error_msg)
        else:
            if self.tool_start == "virtual":
                error_msg = (
                    f"{self.fullname} config section cannot have a virtual toolhead sensor when "
                    "lanes are configured for this toolhead."
                )
                raise error(error_msg)

    def handle_connect(self) -> None:
        """
        Handle the connection event.
        This function is called when the printer connects. It looks up AFC info
        and assigns it to the instance variable `self.AFC`.
        """
        self.reactor = self.afc.reactor
        existing = self.afc.tools.get(self.th_extruder_name)
        if (existing is not None
            and existing is not self):
            error_str = (f"Duplicate toolhead extruder mapping '{self.th_extruder_name}' "
                         f"between [{existing.fullname}] and [{self.fullname}]. "
                         "Each AFC_extruder section must map to a unique toolhead extruder.")
            raise error(error_str)
        self.afc.tools[self.th_extruder_name] = self

        self.toolhead_extruder = self.printer.lookup_object(self.th_extruder_name, None)
        if not self.toolhead_extruder:
            error_str = self.common_error.format(self.th_extruder_name, self.fullname)
            raise error(error_str)

        if self.tool:
            self.tool_obj = self.printer.lookup_object(self.tool, None)
            if not self.tool_obj:
                error_str = self.common_error.format(self.tool, self.fullname)
                raise error(error_str)

        if self.fan_name:
            fan_str = f"fan_generic {self.fan_name}"
            self.fan = self.printer.lookup_object(fan_str, None)
            if not self.fan:
                error_str = self.common_error.format(fan_str, self.fullname)
                raise error(error_str)

        if self.park_detector:
            park_dect_str = f"park_detector {self.park_detector}"
            self.park_detector_obj = self.printer.lookup_object(park_dect_str, None)
            if not self.park_detector_obj:
                error_str = self.common_error.format(park_dect_str, self.fullname)
                raise error(error_str)

        if self.tc_unit_name:
            tc_str = f"AFC_Toolchanger {self.tc_unit_name}"
            self.tc_unit_obj = self.printer.lookup_object(tc_str, None)
            if not self.tc_unit_obj:
                error_str = self.common_error.format(tc_str, self.fullname)
                raise error(error_str)
            self.tc_lane.unit_obj = self.tc_unit_obj

        try:
            # Looking up led object if user supplied variable
            if self.toolhead_leds:
                self.toolhead_led_obj = self.printer.lookup_object(
                    f"{self.toolhead_leds}"
                )
                # Setting led_count, status_color function and check_transmit function since
                # these functions are named differently depending on klipper/kalico versions
                if hasattr(self.toolhead_led_obj, "led_helper"):
                    led_helper = self.toolhead_led_obj.led_helper
                    self.status_led_count = led_helper.led_count
                    if hasattr(led_helper, "_set_color"):
                        self.set_status_color_fn = led_helper._set_color
                        self.check_transmit_status_fn = led_helper._check_transmit
                    else:
                        self.set_status_color_fn = led_helper.set_color
                        self.check_transmit_status_fn = led_helper.check_transmit

        except error:
            raise error(
                f"{self.toolhead_leds} not found in config file for led_name variable in " \
                f"{self.fullname} config section"
            )

    def handle_moonraker_connect(self):
        """
        Function that should be called at the beginning of PREP so that moonraker has
        enough time to start before AFC tries to connect. This fixes a race condition that can
        happen between klipper and moonraker when first starting up.
        """
        self.estats.handle_moonraker_stats()

    def _handle_toolhead_sensor_runout(self, state, sensor_name, gcmd: AFCGcmd):
        """
        Handles runout detection at the toolhead sensors (tool_start or tool_end).
        Notifies the currently loaded lane if filament is missing at the toolhead sensor.
        If no lane is loaded (bypass/manual printing mode) and enable_runout_in_bypass
        is set to True, raises an AFC error and pauses the print while printing.
        :param state: Boolean indicating sensor state (True = filament present, False = runout)
        :param sensor_name: Name of the triggering sensor ("tool_start" or "tool_end")
        :param gcmd: command context this runout was triggered through
        """
        # Notify the currently loaded lane if filament is missing at toolhead
        if not state:
            if self.lane_loaded and self.lane_loaded in self.lanes:
                lane = self.lanes[self.lane_loaded]
                if hasattr(lane, "handle_toolhead_runout"):
                    lane.handle_toolhead_runout(sensor=sensor_name, gcmd=gcmd)
            elif (self.enable_runout
                  and self.enable_runout_in_bypass
                  and not self.afc.in_toolchange
                  and not self.afc.error_state
                  and self.on_shuttle()
                  and self.afc.function.is_printing()):
                # We are printing in bypass/manual mode (no lane is loaded).
                # Only pause the print if:
                #   1. Toolhead runout is globally enabled (enable_runout).
                #   2. Bypass runout protection is explicitly enabled (enable_runout_in_bypass).
                #   3. We are NOT in a toolchange sequence (which would cause false pauses during unloads).
                #   4. We are NOT already in an error state (prevents duplicate pauses during async transitions).
                #   5. The toolhead is active on the shuttle (prevents docked/parked toolheads from pausing in multi-tool setups).
                #   6. The printer is actively printing.
                msg = f"Toolhead runout detected by {sensor_name} sensor in bypass/manual mode."
                self.afc.error.AFC_error(msg, gcmd=gcmd)

    def handle_start_runout( self, eventtime):
        """
        Callback function for tool start runout, this is different than `tool_start_callback` function as this function
        can be delayed and is called from filament_switch_sensor class when it detects a runout event.

        Before exiting `min_event_systime` is updated as this mimics how its done in `_exec_gcode` function in RunoutHelper class
        as AFC overrides `_runout_event_handler` function with this function callback. If `min_event_systime` does not get
        updated then future switch changes will not be detected.

        :param eventtime: Event time from the button press
        """
        runout_helper = self.fila_tool_start.runout_helper
        self._handle_toolhead_sensor_runout(runout_helper.filament_present, "tool_start",
                                            gcmd="callback")
        runout_helper.min_event_systime = (self.reactor.monotonic() + runout_helper.event_delay)

    def note_tool_start_callback(self, state, force=False, gcmd: AFCGcmd="callback"):
        """
        Method for overriding runout_helper.note_filament_present for passed in filament_motion_sensor
        object. Currently this is only needed for to allow AFC to work with Snapmakers U1 toolhead
        sensors.

        :param state: Boolean indicating sensor state (True = filament present, False = runout)
        :param force: Set to True to force the filament sensor state, currently not used and pass
                      through to original note_filament_present method.
        """
        self.orig_note_filament_present(state, force)
        self.tool_start_callback(0, state, gcmd=gcmd)

    def tool_start_callback(self, eventtime, state, *, gcmd: AFCGcmd="callback"):
        """
        Callback for the tool_start (pre-extruder) filament sensor.
        Updates the sensor state and triggers runout handling if filament is missing.

        If extruder is its own lane(no BoxTurtle, HTLF, etc connected to this lane) then an async
        automatic load sequence is performed.

        :param eventtime: Event time from the button press
        :param state: Boolean indicating sensor state (True = filament present, False = runout)
        """
        if self.tc_unit_name and self.is_standalone():
            if state != self.tool_start_state:
                self.tc_lane._load_state = state
                self.tc_lane.prep_state = state

                # Check to verify that toolhead is not actively printing to trigger the auto
                # load/unload logic.
                actively_printing = self.afc.function.is_printing() and self.on_shuttle()
                if self.printer.state_message == READY:
                    if (self.tc_lane._afc_prep_done
                        and not actively_printing):
                        if state:
                            # A extruder config with a custom_load_cmd drives the entire
                            # load including the tool_stn advance to the nozzle
                            # and should also return temp back to starting temp.
                            #
                            # This check is mainly for users that have a U1 printer and want to have
                            # their standalone extruder still automatically load into the toolhead.
                            #
                            # If this did not exist then an automatic load without this can crash
                            # klipper since more than one thing is trying to control the toolhead
                            # extruder at once.
                            if (not self.load_active
                                and not getattr(self.tc_lane, 'custom_load_cmd', None)):
                                self.load_unload_sequence(self.tool_stn, gcmd=gcmd)
                        else:
                            self.tc_lane.set_tool_unloaded(gcmd=gcmd)
                            self.tc_lane.set_unloaded(gcmd=gcmd)

                    elif (self.tc_lane._afc_prep_done
                          and actively_printing):
                        self.logger.info(("Cannot trigger auto load/unload when toolhead is "
                                          "actively printing"))
                    if self.tc_lane._afc_prep_done:
                        self.afc.save_vars()
            else:
                self.logger.info("Not loading State matches tool_start_state")

        self.tool_start_state = state

    def _set_standalone_lane_states(self, enabled: bool, gcmd: AFCGcmd) -> None:
        """
        Sync the standalone toolchanger lane's tool-loaded state with the extruder.

        Marks the lane tool-loaded when enabled, or tool-unloaded when not. For a
        virtual tool_start sensor, disabling also clears the lane back to fully
        unloaded since there is no hardware sensor left holding it "prepped".

        :param enabled: True to mark the lane loaded, False to mark it unloaded.
        :param gcmd: command context the lane updates are run through, if any
        """
        lane = self.tc_lane
        if lane is None: return
        if enabled:
            lane.set_loaded(gcmd=gcmd)
            lane.set_tool_loaded(gcmd=gcmd)
            if not self.on_shuttle():
                lane.unit_obj.lane_tool_loaded_idle(lane, gcmd=gcmd)
        else:
            lane.set_tool_unloaded(gcmd=gcmd)
            if self.tool_start == "virtual":
                lane.set_unloaded(gcmd=gcmd)

    def _apply_virtual_tool_start_state(self, enabled: bool) -> None:
        """
        Shared bookkeeping for the virtual tool_start sensor state.

        Keeps the sensor flags (`sensor_enabled`/`filament_present`), `tool_start_state`
        and the standalone lane's loaded state in sync. Filament presence is assigned
        directly instead of going through `note_filament_present` so toggling the switch
        is purely bookkeeping and can never fire a runout.

        :param enabled: New filament-present state for the virtual sensor.
        """
        if self.tool_start != "virtual": return

        enabled = bool(enabled)
        helper = self.fila_tool_start.runout_helper
        helper.sensor_enabled = enabled
        helper.filament_present = enabled
        self.tool_start_state = enabled

    def _virtual_tool_start_toggle(self, enabled: bool, gcmd: AFCGcmd) -> None:
        """
        Callback for the virtual tool_start sensor's GUI switch (SET_FILAMENT_SENSOR
        ENABLE=). The switch state is the filament-present state; no hardware is read.
        For a standalone extruder this routes through the normal tool_start_callback
        auto load/unload chain (which owns persisting any resulting state change),
        same as a real hardware sensor triggering.

        :param enabled: New ENABLE value from SET_FILAMENT_SENSOR.
        """
        self.note_tool_start_callback(enabled, gcmd=gcmd)
        self._apply_virtual_tool_start_state(enabled)
        self.logger.info(f"Virtual toolhead sensor for {self.name} "
                         f"{'enabled.' if enabled else 'disabled'}")
        if self.afc.prep_done:
            self.afc.save_vars()

    def restore_virtual_tool_start(self, enabled: bool, gcmd: AFCGcmd) -> None:
        """
        Restore the virtual tool_start sensor state from the vars file during PREP,
        same pattern as the virtual bypass restore.

        :param enabled: Persisted filament-present state, defaults to False on a
                        fresh install.
        :param gcmd: command context the lane updates are run through, if any
        """
        enabled = bool(enabled)
        if enabled == self.tool_start_state:
            return

        if self.tc_lane is None:
            return

        self._apply_virtual_tool_start_state(enabled)
        self._set_standalone_lane_states(enabled, gcmd=gcmd)
        self.tc_lane._load_state = self.tc_lane.prep_state = enabled
        self.logger.info(f"Virtual toolhead sensor for {self.name} restored as "
                         f"{'enabled, filament loaded' if enabled else 'disabled'}")

    def buffer_trailing_callback(self, eventtime, state):
        self.buffer_trailing = state

    def handle_end_runout( self, eventtime):
        """
        Callback function for tool end runout, this is different than `tool_end_callback` function as this function
        can be delayed and is called from filament_switch_sensor class when it detects a runout event.

        Before exiting `min_event_systime` is updated as this mimics how its done in `_exec_gcode` function in RunoutHelper class
        as AFC overrides `_runout_event_handler` function with this function callback. If `min_event_systime` does not get
        updated then future switch changes will not be detected.

        :param eventtime: Event time from the button press
        """

        # TODO: Need to figure out correct runout for toolheads without units attached (toolchanger setups)
        runout_helper = self.fila_tool_end.runout_helper
        self._handle_toolhead_sensor_runout(runout_helper.filament_present, "tool_end",
                                            gcmd="callback")
        runout_helper.min_event_systime = self.reactor.monotonic() + runout_helper.event_delay

    def tool_end_callback(self, eventtime, state):
        """
        Callback for the tool_end (post-extruder) filament sensor.
        Updates the sensor state and triggers runout handling if filament is missing.

        :param eventtime: Event time from the button press
        :param state: Boolean indicating sensor state (True = filament present, False = runout)
        """
        self.tool_end_state = state

    def get_heater(self) -> Heater:
        """
        Helper function for returning extruders Heater object
        """

        return self.toolhead_extruder.get_heater()

    def load_unload_sequence(self, distance: float, gcmd: AFCGcmd) -> None:
        """
        Starts unloading/loading sequence for extruders, currently only for toolheads without lanes
        attached to a toolhead

        Unloading/Loading sequence:
        - Check extruder temp, starts heating if not up to temp
        - Starts temperature callback timer
        - Once up to temperature move_extruder function is called and callback timer is started for
          the ceiling of the time it takes to move the specified distance.

        This sequence has been setup so that this can happen during a print without causing TTC's

        When `standalone_auto_load_unload` is disabled, the hotend is not heated and no filament is
        moved; only the lane/extruder variables are updated to reflect the requested
        load/unload state, as if the sequence had completed.

        :param distance: distance to load filament, this is set to `self.current_move_distance` so
                         that distance is saved and used in move_extruder function once extruder is
                         up to temperature
        :param gcmd: command context the lane updates are run through, if any. Only used for the
            immediate (standalone_auto_load_unload disabled) path, since the temperature-wait path
            finishes asynchronously on a reactor timer after this function returns.
        """
        info_str = "Loading" if distance > 0 else "Unloading"
        loaded = bool(distance > 0)

        if not self.standalone_auto_load_unload:
            self.tc_lane.status = AFCLaneState.TOOLED if loaded else AFCLaneState.NONE
            self.tc_lane.need_purge = False
            self._set_standalone_lane_states(loaded, gcmd=gcmd)
            self._apply_virtual_tool_start_state(loaded)
            self.logger.info(
                f"{info_str} {self.name} skipped: standalone_auto_load_unload is disabled, "
                "hotend heating and filament move were not performed")
            return

        self.logger.info(f"{info_str} {self.name}")
        self.load_active = True
        self.current_move_distance = distance
        # TODO: maybe make this so this same function can be called normally when lanes are assigned
        # to extruders...
        if distance > 0:
            self.tc_lane.unit_obj.lane_loading(self.tc_lane, gcmd=gcmd)
            self.tc_lane.status = AFCLaneState.TOOL_LOADING
        else:
            self.tc_lane.status = AFCLaneState.TOOL_UNLOADING

        self._captured_toolhead_temp = self.afc.capture_toolhead_temp( extruder=self, async_capture=True)
        self.afc._check_extruder_temp(self.tc_lane, no_wait=True)
        self.reactor.update_timer(self.temp_check_timer,
                                self.reactor.monotonic() +1 )

    def move_extruder(self, distance: float, sync: bool=False) -> None:
        """
        Moves toolhead extruder by specified distance

        Once move is scheduled, timer is updated for extruder move callback for the ceiling of
        the time it takes to move specified distance(dwell_time)

        :param distance: Distance to move extruder, distance of zero will immediately return
        """
        if distance == 0:
            return

        # TODO: put a guard here as well to check if loading is active
        # TODO: make sync work correctly

        self.load_active = True
        toolhead: ToolHead = self.printer.lookup_object("toolhead")
        stepper = self.toolhead_extruder.extruder_stepper.stepper

        self.prev_sk = stepper.set_stepper_kinematics(self.stepper_kinematics)
        self.prev_trapq = stepper.set_trapq(self.trapq)
        stepper.set_position((0., 0., 0.))

        axis_r, accel_t, cruise_t, cruise_v = calc_move_time(distance, self.tool_load_speed, 5)
        print_time = toolhead.get_last_move_time()
        self.trapq_append(self.trapq, print_time, accel_t, cruise_t, accel_t,
                          0., 0., 0., axis_r, 0., 0., 0., cruise_v, 5)
        print_time = print_time + accel_t + cruise_t + accel_t

        if self.motion_queuing is None:
            stepper.generate_steps(print_time)
            self.trapq_finalize_moves(self.trapq, print_time + LARGE_TIME_OFFSET,
                                    print_time + LARGE_TIME_OFFSET)
            toolhead.note_mcu_movequeue_activity(print_time)            # type: ignore
        else:
            self.motion_queuing.note_mcu_movequeue_activity(print_time)

        dwell_time = accel_t + cruise_t + accel_t

        self.reactor.update_timer(self.extruder_move_timer,
                                  self.reactor.monotonic() + ceil(dwell_time))

    def extruder_move_cb(self, eventtime: float) -> float:
        """
        Extruder move callback that is called after scheduling moves in `move_extruder` function,
        this function put back extruder steppers motion queue and disables extruder stepper

        :param eventtime: Event time when callback function is called, currently not used
        :return float: Always returns reactor NEVER to stop function from being called again
        """
        toolhead: ToolHead = self.printer.lookup_object("toolhead")
        stepper = self.toolhead_extruder.extruder_stepper.stepper
        toolhead.flush_step_generation()
        stepper.set_trapq(self.prev_trapq)
        stepper.set_stepper_kinematics(self.prev_sk)
        if self.motion_queuing is not None:
            self.motion_queuing.wipe_trapq(self.trapq)

        self.function.do_enable(False, self.th_extruder_name)
        self.load_active = False

        self.afc.restore_toolhead_temp(temp_state=self._captured_toolhead_temp, async_restore=True)
        self._captured_toolhead_temp = None
        if self.current_move_distance > 0:
            info_str = "loading"
            self.tc_lane.status = AFCLaneState.TOOLED
            self.tc_lane.need_purge = bool(self.enable_standalone_purge)
        else:
            info_str = "unloading"
            self.tc_lane.status = AFCLaneState.NONE
            self.tc_lane.need_purge = False

        self.logger.info(f"{self.name} {info_str} done")

        self.current_move_distance = 0
        self.afc.save_vars()
        return self.reactor.NEVER

    def temp_check_cb(self, eventtime:float) -> float:
        """
        Callback timer to check if extruder is up to temperature, once up to temperature filament
        is moved by `self.current_move_distance` by calling `move_extruder` function

        :param eventtime: Event time when callback function is called
        :return float: Returns current time + 1s if extruder is not up to temperature, returns
                       reactors NEVER if extruder is up to temperature to stop callback timer.
        """
        heater = self.get_heater()
        current_temp, target_temp = heater.get_temp(eventtime)

        if target_temp <= 0:
            self._cancel_temp_wait(gcmd="callback")
            return self.reactor.NEVER

        if (current_temp >= target_temp - self.afc.temp_wait_tolerance
            and current_temp <= target_temp + self.afc.temp_wait_tolerance):
            if self.tool_start_state:
                info_str = "loading to" if self.current_move_distance > 0 else "unloading from"
                self.logger.info(f"{self.th_extruder_name} temp within range, {info_str} nozzle")
                self.move_extruder(self.current_move_distance)
                loaded = bool(self.current_move_distance > 0)

                self._set_standalone_lane_states(loaded, gcmd="callback")
                self._apply_virtual_tool_start_state(loaded)
                if self.tool_start == "virtual":
                    self.tc_lane._load_state = self.tc_lane.prep_state = loaded
            else:
                self.load_active = False
                self.tc_lane.set_unloaded(gcmd="callback")
                self.afc.save_vars()
                self.logger.error(
                    f"Filament is no longer detected at tool start sensor for {self.name}.\n"
                    "Not loading filament to nozzle."
                )
            return self.reactor.NEVER
        else:
            self.logger.debug(f"{self.th_extruder_name}: waiting for temp: {current_temp}")

        return self.reactor.monotonic() + 1

    def _cancel_temp_wait(self, gcmd: AFCGcmd) -> None:
        """
        Cancels a load or unload that is waiting for the hotend after its heater was turned off.
        The lane and the virtual sensor go back to the state from before the sequence started.
        The captured temperature is dropped and not restored, so the heater stays off.

        :param gcmd: command context the lane state changes are run through
        """
        loaded_before = self.current_move_distance < 0
        action = "unload" if loaded_before else "load"
        tc_lane = cast(AFCLane, self.tc_lane)
        self.load_active = False
        self._set_standalone_lane_states(loaded_before, gcmd=gcmd)
        self._apply_virtual_tool_start_state(loaded_before)
        if self.tool_start == "virtual":
            tc_lane._load_state = tc_lane.prep_state = loaded_before
        tc_lane.status = AFCLaneState.TOOLED if loaded_before else AFCLaneState.NONE
        self._captured_toolhead_temp = None
        self.current_move_distance = 0
        self.afc.save_vars()
        self.logger.error(f"{self.th_extruder_name} heater was turned off, {action} of "
                          f"{self.name} cancelled")

    def _update_tool_stn(self, length):
        """
        Helper function to set tool_stn length

        :param length: Length to set to tool_stn parameter
        """
        if length > 0:
            msg = "tool_stn updated old: {}, new: {}".format(self.tool_stn, length)
            msg += self.common_save_msg
            self.tool_stn = length
            self.logger.info(msg)
        else:
            self.logger.error("tool_stn length should be greater than zero")

    def _update_tool_stn_unload(self, length):
        """
        Helper function to set tool_stn_unload length

        :param length: Length to set to tool_stn_unload parameter
        """
        if length >= 0:
            msg = "tool_stn_unload updated old: {}, new: {}".format(self.tool_stn_unload, length)
            msg += self.common_save_msg
            self.tool_stn_unload = length
            self.logger.info(msg)
        else:
            self.logger.error("tool_stn_unload length should be greater than or equal to zero")

    def _update_tool_after_extr(self, length):
        """
        Helper function to set tool_sensor_after_extruder length

        :param length: Length to set to tool_sensor_after_extruder parameter
        """
        if length > 0:
            msg = "tool_sensor_after_extruder updated old: {}, new: {}".format(self.tool_sensor_after_extruder, length)
            msg += self.common_save_msg
            self.tool_sensor_after_extruder = length
            self.logger.info(msg)
        else:
            self.logger.error("tool_sensor_after_extruder length should be greater than zero")

    def set_status_led(self, color):
        """
        Function to set status led indexes on toolhead if user defines `status_led_idx`

        :param color: Color to set led indexes
        """
        if self.toolhead_led_obj is None:
            return

        if self.toolhead_status_index is None:
            return

        if (self.set_status_color_fn is None
            or self.check_transmit_status_fn is None):
            return

        color = tuple(map(float, color.split(',')))
        for idx in self.toolhead_status_index:
            self.set_status_color_fn(idx, color)

        self.check_transmit_status_fn(None)

    def set_print_leds(self, state: int=1, quiet: bool=False):
        """
        Function to set toolhead part led's, currently will set leds in `led_name` objects chain count
        to white. Does not set led's that defined in `status_led_idx`. If `nozzle_led_idx` is defined
        then only sets leds that are defined in that index.

        :param state: Set to 1 to turn on the leds, set to 0 to turn off leds
        :param quiet: Set to True to not print out if toolhead led object is not set, defaults to
                      always print
        :return tuple: Returns a tuple(bool, str) if setting the led was successful, if error
                      occurred message gets passed back with boolean.
        """
        if self.toolhead_led_obj is None:
            error_string = f"led_name variable not set in [{self.fullname}] config section"
            if not quiet:
                self.logger.error(error_string)
            return False, error_string

        if (self.set_status_color_fn is None
            or self.check_transmit_status_fn is None):
            error_string = "Cannot set print leds as status or check_transmit function are None"
            self.logger.error(error_string)
            return False, error_string

        for idx in range(1, self.status_led_count+1):

            if (self.toolhead_status_index
                and idx in self.toolhead_status_index ):
                continue
            else:
                if self.toolhead_nozzle_index:
                    if idx in self.toolhead_nozzle_index:
                        self.set_status_color_fn(idx, (state,)*4)
                else:
                    self.set_status_color_fn(idx, (state,)*4)


        self.check_transmit_status_fn(None)

        return True, ""

    def on_shuttle(self) -> bool:
        """
        Helper function to easily detect if a toolhead is on the shuttle or not. This function is
        for toolchangers and will return True for single toolhead printers.

        :return bool: True if the toolhead is mounted. Always returns True for single toolhead
                      printers and for toolchangers with custom swap macros and no detection.
        """
        if self.tool_obj is not None:
            if hasattr(self.tool_obj, "detect_state"):
                from extras.toolchanger import DETECT_PRESENT as KTC_DETECT_PRESENT
                return bool(
                    self.tool_obj.detect_state == KTC_DETECT_PRESENT
                    or self.tool_obj.main_toolchanger.get_selected_tool() == self.tool_obj
                )
            if self.park_detector_obj is None:
                return False
        if self.detect_state != DETECT_UNAVAILABLE:
            return (self.detect_state == DETECT_PRESENT
                    or self._is_active_tool())
        if self.park_detector_obj is not None:
            if hasattr(self.park_detector_obj, "get_park_detector_status"):
                status = self.park_detector_obj.get_park_detector_status()
                return bool(status.get('state') == 'ACTIVATE')
            return False
        if self.uses_native_swap():
            return self._is_active_tool()
        return True

    def prep_on_shuttle_check(self, lane: AFCLane, gcmd: AFCGcmd) -> str:
        """
        This helper method should only be called during PREP as it's a helper to check
        if toolhead is on the shuttle or not and will set toolhead leds correctly.

        This method also already assumes that current extruder lane_loaded matches
        current lane name.

        :param lane: AFCLane for current extruder to easily set leds though its unit object
        :param gcmd: command context the led macros are run through, if any
        :return str: Message string if lane is loaded to toolhead or in toolhead and on shuttle
        """
        msg = ""
        on_shuttle = ""
        if (self.uses_native_swap()
            or (self.tool_obj
                and self.tc_unit_name)):
            lane.unit_obj.lane_tool_loaded_idle(lane, gcmd=gcmd)
            if self.on_shuttle():
                on_shuttle = " and toolhead on shuttle"
                lane.unit_obj.lane_tool_loaded(lane, gcmd=gcmd)
        msg += f"<span class=primary--text> in ToolHead{on_shuttle}</span>"
        return msg

    def clear_stale_sensor_state(self, lane: AFCLane) -> None:
        """
        Clear stale tool_start_state / filament_present / FPS latch so
        calibration reads real-time sensor values.

        :param lane: AFCLane whose buffer latch state to clear.
        """
        if self.fila_tool_start is not None:
            self.fila_tool_start.runout_helper.filament_present = False
        self.tool_start_state = False
        buffer_obj = getattr(lane, 'buffer_obj', None)
        if (buffer_obj is not None
            and hasattr(buffer_obj, 'clear_advance_latch')):
            buffer_obj.clear_advance_latch()
        self.reactor.pause(self.reactor.monotonic() + 0.5)

    @property
    def has_toolhead_sensor(self) -> bool:
        """
        True when there is a real toolhead sensor to confirm/home against,
        either a pin_tool_start switch/buffer-ramming setup or a U1-style
        motion sensor (u1_filament_sensor_name). False for a virtual sensor
        (no hardware to confirm against) or no toolhead sensor configured.

        :return bool: True if a real toolhead sensor is configured.
        """
        if self.tool_start == "virtual":
            return False
        return bool(self.tool_start) or self.fila_tool_start is not None

    def is_standalone(self):
        """
        Method for returning if extruder is a standalone lane (no unit system attached to it)

        :return bool: Returns True if no unit system is attached to extruder, False if units/lanes
            are attached.
        """
        return self.no_lanes

    cmd_UPDATE_TOOLHEAD_SENSORS_help = "Gives ability to update tool_stn, tool_stn_unload, tool_sensor_after_extruder values without restarting klipper"
    cmd_UPDATE_TOOLHEAD_SENSORS_options = {
        "EXTRUDER": {"type": "string", "default": "extruder"},
        "TOOL_STN": {"type": "float", "default": 0},
        "TOOL_STN_UNLOAD": {"type": "float", "default": 0},
        "TOOL_AFTER_EXTRUDER": {"type": "float", "default": 0}
    }

    def cmd_UPDATE_TOOLHEAD_SENSORS(self, gcmd):
        """
        Macro call to adjust `tool_stn` `tool_stn_unload` `tool_sensor_after_extruder` lengths for specified extruder without having to
        update config file and restart klipper.

        `tool_stn length` is the length from the sensor before extruder gears (tool_start) to nozzle. If sensor after extruder gears(tool_end)
        is set then the value if from tool_end sensor.

        `tool_stn_unload` length is the length to unload so that filament is not in extruder gears anymore. Set this value to `0` if you
        have a cutter above the extruder gears.

        `tool_sensor_after_extruder` length is mainly used for those that have a filament sensor after extruder gears, target this
        length to retract filament enough so that it's not in the extruder gears anymore.  <nl>

        Please pause print if you need to adjust this value while printing

        Usage
        -----
        `UPDATE_TOOLHEAD_SENSORS EXTRUDER=<extruder> TOOL_STN=<length> TOOL_STN_UNLOAD=<length> TOOL_AFTER_EXTRUDER=<length>`

        Example
        -----
        ```
        UPDATE_TOOLHEAD_SENSORS EXTRUDER=extruder TOOL_STN=100
        ```

        """
        tool_stn                    = gcmd.get_float("TOOL_STN",            self.tool_stn)
        tool_stn_unload             = gcmd.get_float("TOOL_STN_UNLOAD",     self.tool_stn_unload)
        tool_sensor_after_extruder  = gcmd.get_float("TOOL_AFTER_EXTRUDER", self.tool_sensor_after_extruder)

        if tool_stn != self.tool_stn:
            self._update_tool_stn( tool_stn )
        if tool_stn_unload != self.tool_stn_unload:
            self._update_tool_stn_unload( tool_stn_unload )
        if tool_sensor_after_extruder != self.tool_sensor_after_extruder:
            self._update_tool_after_extr( tool_sensor_after_extruder )

    cmd_SAVE_EXTRUDER_VALUES_help = ("Saves tool_stn, tool_stn_unload and tool_sensor_after_extruder values to config "
                                     "file.")
    cmd_SAVE_EXTRUDER_VALUES_options = {"EXTRUDER": {"type": "string", "default": "extruder"}}
    def cmd_SAVE_EXTRUDER_VALUES(self, gcmd):
        """
        Macro call to write tool_stn, tool_stn_unload and tool_sensor_after_extruder variables to config file for specified extruder.

        Usage
        -----
        `SAVE_EXTRUDER_VALUES EXTRUDER=<extruder>`

        Example
        -----
        ```
        SAVE_EXTRUDER_VALUES EXTRUDER=extruder
        ```
        """
        self.afc.function.ConfigRewrite(self.fullname, 'tool_stn', self.tool_stn, '')
        self.afc.function.ConfigRewrite(self.fullname, 'tool_stn_unload', self.tool_stn_unload, '')
        self.afc.function.ConfigRewrite(self.fullname, 'tool_sensor_after_extruder', self.tool_sensor_after_extruder, '')

    cmd_AFC_SET_EXTRUDER_LED_help = "Turns on toolhead leds for specified extruder name, does not affect status led if status_led_idx variable is provided"
    cmd_AFC_SET_EXTRUDER_LED_options = {
        "EXTRUDER": {"type": "string", "default": "extruder"},
        "TURN_ON": {"type": "int", "default": 1}
    }
    def cmd_AFC_SET_EXTRUDER_LED(self, gcmd: GCodeCommand):
        """
        Macro call to set print led in toolhead based on extruder name. Led config name needs to be
        set to AFC_extruder `led_name` variable. Status led in toolhead will not be affected if `status_led_idx`
        is set in AFC_extruder config. If `nozzle_led_idx` is set in AFC_extruder configuration then just
        those leds will be turned on. If `nozzle_led_idx` is not provided then all leds not in defined in
        `status_led_idx` will be turned on.

        EXTRUDER - AFC_extruder config name to print leds. If single toolhead, this will always be `extruder`<br>
        TURN_ON - set to 1 to turn on leds, set to 0 to turn off leds. If not supplied, defaults to 1

        Usage
        -----
        `AFC_SET_EXTRUDER_LED EXTRUDER=<extruder name> TURN_ON=<0/1>`

        Example
        -----
        ```
        AFC_SET_EXTRUDER_LED EXTRUDER=extruder TURN_ON=1
        ```

        """
        state = gcmd.get_int("TURN_ON", 1)

        success, error_string = self.set_print_leds(state)

        if not success:
            raise gcmd.error(error_string)

    def get_status(self, eventtime: Optional[float] = None) -> Dict[str, Any]:
        """
        Status of the extruder for the klipper status object.

        :param eventtime: Event time of the status request, unused here
        :return Dict[str, Any]: Extruder values and toolchanger tool state
        """
        self.response = {}
        self.response['tool_stn'] = self.tool_stn
        self.response['tool_stn_unload'] = self.tool_stn_unload
        self.response['tool_sensor_after_extruder'] = self.tool_sensor_after_extruder
        self.response['tool_unload_speed'] = self.tool_unload_speed
        self.response['tool_load_speed'] = self.tool_load_speed
        self.response['buffer'] = self.buffer_name
        self.response['lane_loaded'] = self.lane_loaded
        self.response['tool_start'] = self.tool_start
        self.response['tool_start_status'] = bool(self.tool_start_state)
        self.response['tool_end'] = self.tool_end
        self.response['tool_end_status'] = bool(self.tool_end_state)
        self.response['lanes'] = [lane.name for lane in self.lanes.values()]
        self.response['on_shuttle'] = self.on_shuttle()
        self.response['is_standalone'] = self.is_standalone()
        self.response['next_pickup'] = self.next_pickup
        self.response['status'] = self.status
        self.response['extruder_name'] = self.th_extruder_name
        self.response.update(self.get_tool_status())

        return self.response

def load_config_prefix(config):
    return AFCExtruder(config)
