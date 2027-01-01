# Armored Turtle Automated Filament Control
#
# Copyright (C) 2024-2026 Armored Turtle
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# This file includes code modified from the Shaketune Project. https://github.com/Frix-x/klippain-shaketune
# Originally authored by Félix Boisselier and licensed under the GNU General Public License v3.0.
#
# Full license text available at: https://www.gnu.org/licenses/gpl-3.0.html
from __future__ import annotations

import os
import random
import re
import traceback
import configparser
import inspect

from configfile import error
from datetime import datetime
from pathlib import Path

from typing import TYPE_CHECKING, Union, Optional, Any, List

if TYPE_CHECKING:
    from configfile import ConfigWrapper
    from extras.AFC import afc
    from afc_lib.utils import AFCGcmd, AFC_logger
    from extras.AFC_lane import AFCLane
    from extras.AFC_extruder import AFCExtruder
    from extras.AFC_stepper import AFCExtruderStepper
    from extras.AFC_hub import afc_hub
    from extras.AFC_button import AFCButton
    from gcode import GCodeCommand
    from extras.gcode_move import GCodeMove

try: from afc_lib.utils import ERROR_STR
except: raise error("Error when trying to import afc_lib.utils.ERROR_STR\n{trace}".format(
                    trace=traceback.format_exc()))

try: from afc_lib.prompt import AFCprompt
except:
    error_str = ERROR_STR.format(import_lib="afc_lib.prompt", trace=traceback.format_exc())
    raise error(error_str)

try: from extras.AFC_lane import AssistActive, MoveDirection
except: raise error(ERROR_STR.format(import_lib="AFC_lane", trace=traceback.format_exc()))

try: from afc_lib.unit import CALI_WARN
except:
    error_str = ERROR_STR.format(import_lib="afc_lib.unit", trace=traceback.format_exc())
    raise error(error_str)

# BUTTON_CALIBRATION_PRESS_DELTA, BUTTON_CALIBRATION_RANGE, BUTTON_CALIBRATION_SAMPLE_COUNT, and
# ADC_SATURATION_RATIO live on AFCButton itself as per-button config options, since the right value
# for each depends on a given button's wiring/resistor ladder.

# Poll interval for the background ADC watch during button calibration.
BUTTON_CALIBRATION_POLL_TIME = 0.1
# Minimum time between logged resistance readings while polling, so the log isn't flooded at the
# full poll rate.
BUTTON_CALIBRATION_LOG_INTERVAL = 0.5
# Ratio ceiling AFCButton.get_resistance() clamps to; matches its clamp so a saturated button's
# fallback max always covers every value it can report. (There's no literal 1.0:
# resistance_at_ratio(1.0) divides by zero.)
BUTTON_CALIBRATION_SATURATION_MAX_RATIO = 0.99999
# Ratio-space fallback tolerance for release detection, used when the ohm delta exceeds the button's
# calibration_press_delta; resistance blows up for a near-identical ratio close to saturation, where
# ohms alone can't tell.
BUTTON_CALIBRATION_RELEASE_RATIO_TOLERANCE = 0.001
# Maximum time (seconds) a single stage may wait on the user before the session cancels, so a
# stalled ADC reading or an abandoned prompt can't leave button_calibration_active stuck True,
# refusing every AFC button press.
BUTTON_CALIBRATION_STAGE_TIMEOUT = 60.0
# How long a stage may go without an ADC sample before a one-time warning names the stalled pin,
# well short of BUTTON_CALIBRATION_STAGE_TIMEOUT so the user gets an earlier, specific signal
# instead of a silent retry loop.
BUTTON_CALIBRATION_ADC_SAMPLE_TIMEOUT = 5.0
# Ratio-space agreement tolerance for two saturated press readings, used instead of a button's own
# ohms tolerance: resistance is hypersensitive to ratio right at the ADC ceiling, so a tiny
# raw-ratio difference there can look like a huge ohms disagreement and falsely reject a press.
BUTTON_CALIBRATION_SATURATION_AGREEMENT_RATIO_TOLERANCE = BUTTON_CALIBRATION_RELEASE_RATIO_TOLERANCE


def round_floats(value: Any, digits: int = 6) -> Any:
    """
    Recursively rounds floats to the given number of digits, used to keep
    debug logging of toolhead/gcode_move position data readable.

    :param value: Float, or an iterable of floats, to round
    :param digits: Number of decimal digits to round to
    :return Any: Rounded float, list of rounded values, or the original
                value unchanged if it isn't a float or list/tuple
    """
    if isinstance(value, float):
        return round(value, digits)
    if isinstance(value, (list, tuple)):
        # Always returned as a list since toolhead.get_position() returns a namedtuple,
        # whose constructor takes fixed positional args rather than an iterable.
        return [round_floats(v, digits) for v in value]
    return value


def get_gcode_absolute_extrude(gcode_move: GCodeMove) -> bool:
    """
    Read Klipper GCodeMove absolute-extrude state.

    Klipper PR 7349(v0.13.0-741) renamed the internal attribute from absolute_extrude to
    allow_absolute_extrude.

    :param gcode_move: Klipper gcode_move object
    :return bool: Current absolute-extrude flag
    """
    if hasattr(gcode_move, "allow_absolute_extrude"):
        return gcode_move.allow_absolute_extrude
    return getattr(gcode_move, "absolute_extrude", True)


def set_gcode_absolute_extrude(gcode_move: GCodeMove, value: bool) -> None:
    """
    Write Klipper GCodeMove absolute-extrude state.

    Sets allow_absolute_extrude on post-PR-7349 Klipper and absolute_extrude
    on older Klipper (hasattr / getattr compatibility).

    :param gcode_move: Klipper gcode_move object
    :param value: Absolute-extrude flag to restore
    """
    has_new = hasattr(gcode_move, "allow_absolute_extrude")
    has_old = hasattr(gcode_move, "absolute_extrude")
    # New name present, or old name missing: write the post-7349 attribute.
    if has_new or not has_old:
        gcode_move.allow_absolute_extrude = value
    # Old name present, or new name missing: write the legacy attribute.
    if has_old or not has_new:
        gcode_move.absolute_extrude = value

def load_config(config):
    return afcFunction(config)

class afcFunction:
    def __init__(self, config: ConfigWrapper) -> None:
        """
        Initialize AFC helper macros and calibration state.

        :param config: Klipper configuration wrapper
        """
        self.config = config
        self.printer = config.get_printer()
        self.printer.register_event_handler("klippy:connect", self.handle_connect)
        self.printer.register_event_handler("afc_stepper:register_macros",self.register_lane_macros)
        self.printer.register_event_handler("afc_hub:register_macros",self.register_hub_macros)
        self.printer.register_event_handler("afc:moonraker_connect", self.handle_moonraker_connect)
        self.auto_var_file = None
        self.errorLog = {}
        self.pause    = False
        self.afc: afc
        self.logger: AFC_logger
        self.mcu      = None
        self.next_cmd_time = 0.

        self.show_macros = True
        self.cutter_calibration_active: bool = False
        self.cutter_calibration_distance: float = 0.0
        self.cutter_calibration_margin: float = 10.0
        self.cutter_calibration_extruder: Optional[str] = None
        self.cutter_calibration_lane: Optional[str] = None
        self.stn_unload_calibration_active: bool = False
        self.stn_unload_calibration_distance: float = 0.0
        self.stn_unload_calibration_extruder: Optional[str] = None
        self.stn_unload_calibration_lane: Optional[str] = None
        self.stn_calibration_active: bool = False
        self.stn_calibration_distance: float = 0.0
        self.stn_calibration_original: float = 0.0
        self.stn_calibration_extruder: Optional[str] = None
        self.stn_calibration_lane: Optional[str] = None
        self.stn_calibration_buffer_off: bool = False
        self.button_calibration_active: bool = False
        self.button_calibration_queue: List[AFCButton] = []
        self.button_calibration_stage: str = ""
        self.button_calibration_baseline: Optional[float] = None
        self.button_calibration_samples: List[float] = []
        self.button_calibration_first_value: Optional[float] = None
        self.button_calibration_gcmd: Optional[GCodeCommand] = None
        self.button_calibration_timer: Any = None
        self.button_calibration_last_log_time: float = 0.0
        # The just-finished button whose release we're waiting to see, and the baseline it was
        # calibrated against, while stage=="await_release".
        self.button_calibration_await_button: Optional[AFCButton] = None
        self.button_calibration_await_baseline: Optional[float] = None
        # Only set once the completion prompt's Restart Klipper button is shown, so
        # BUTTON_CALIBRATION_RESTART can't be used to force a restart outside of that specific
        # prompt.
        self.button_calibration_restart_pending: bool = False
        # Per-stage timeout
        self.button_calibration_stage_deadline: Optional[float] = None
        self.button_calibration_stage_started: Optional[float] = None
        self.button_calibration_no_sample_warned: bool = False
        # Names of buttons actually saved/skipped so far this session, reported separately once
        # the queue finishes.
        self.button_calibration_saved: List[str] = []
        self.button_calibration_skipped: List[str] = []
        self.register_commands(self.show_macros, 'AFC_CALIBRATION', self.cmd_AFC_CALIBRATION,
                               self.cmd_AFC_CALIBRATION_help)
        self.register_commands(False, 'AFC_BUTTON_CALIBRATION',self.cmd_AFC_BUTTON_CALIBRATION,
                               self.cmd_AFC_BUTTON_CALIBRATION_help)
        self.register_commands(False, 'AFC_TOOLHEAD_CALIBRATION', self.cmd_AFC_TOOLHEAD_CALIBRATION,
                               self.cmd_AFC_TOOLHEAD_CALIBRATION_help,
                               self.cmd_AFC_TOOLHEAD_CALIBRATION_options)
        self.register_commands(False, 'AFC_TOOL_STN_CALIBRATION', self.cmd_AFC_TOOL_STN_CALIBRATION,
                               self.cmd_AFC_TOOL_STN_CALIBRATION_help,
                               self.cmd_AFC_TOOL_STN_CALIBRATION_options)
        self.register_commands(False, 'AFC_TOOL_STN_UNLOAD_CALIBRATION',
                               self.cmd_AFC_TOOL_STN_UNLOAD_CALIBRATION,
                               self.cmd_AFC_TOOL_STN_UNLOAD_CALIBRATION_help,
                               self.cmd_AFC_TOOL_STN_UNLOAD_CALIBRATION_options)
        self.register_commands(False, 'AFC_CUTTER_CALIBRATION', self.cmd_AFC_CUTTER_CALIBRATION,
                               self.cmd_AFC_CUTTER_CALIBRATION_help,
                               self.cmd_AFC_CUTTER_CALIBRATION_options)
        self.register_commands(self.show_macros, 'AFC_RESET', self.cmd_AFC_RESET,
                               self.cmd_AFC_RESET_help, self.cmd_AFC_RESET_options)
        self.register_commands(self.show_macros, 'AFC_TEST_LANES', self.cmd_AFC_TEST_LANES,
                               self.cmd_AFC_TEST_LANES_help)
        # Always adding this so it will show up as a button in guis
        self.register_commands(self.show_macros, 'AFC_GET_TD_ONE_DATA',
                               self.cmd_AFC_GET_TD_ONE_DATA, self.cmd_AFC_GET_TD_ONE_DATA_help)
        self.register_commands(self.show_macros, 'AFC_LOG', self.cmd_AFC_LOG,
                               self.cmd_AFC_LOG_help, self.cmd_AFC_LOG_options)

    def register_lane_macros(self, lane_obj):
        """
        Callback function to register macros with proper lane names so that klipper errors out correctly when users supply lanes names that
        are not valid

        :param lane_obj: object for lane to register
        """
        self.afc.gcode.register_mux_command('TEST', "LANE", lane_obj.name, self.cmd_TEST, desc=self.cmd_TEST_help)
        self.afc.gcode.register_mux_command('HUB_CUT_TEST', "LANE", lane_obj.name, self.cmd_HUB_CUT_TEST, desc=self.cmd_HUB_CUT_TEST_help)

    def register_hub_macros(self, hub_obj):
        """
        Callback function to register macros with proper hub names so that klipper errors out correctly when users supply hub names that
        are not valid

        :param hub_obj: object for hub to register
        """
        self.afc.gcode.register_mux_command('SET_BOWDEN_LENGTH', 'HUB', hub_obj.name, self.cmd_SET_BOWDEN_LENGTH, desc=self.cmd_SET_BOWDEN_LENGTH_help)

    def handle_moonraker_connect(self):
        """
        Registers macros commands after moonrakers connection has been established so that endpoint can be queried successfully
        to check if TD-1 is defined in users moonrakers.conf file.
        """
        if self.afc.td1_defined:
            self.afc.gcode.register_command('AFC_GET_TD_ONE_LANE_DATA', self.cmd_AFC_GET_TD_ONE_LANE_DATA,  desc=self.cmd_AFC_GET_TD_ONE_LANE_DATA_help)
            self.afc.gcode.register_command('AFC_RESET_TD1',            self.cmd_AFC_RESET_TD1,             desc=self.cmd_AFC_RESET_TD1_help)

    def handle_connect(self):
        """
        Handle the connection event.
        This function is called when the printer connects. It looks up AFC info
        and assigns it to the instance variable `self.afc`.
        """
        self.afc = self.printer.lookup_object('AFC')
        self.logger = self.afc.logger
        self.mcu = self.printer.lookup_object('mcu')

        self.auto_var_file = Path(self.afc.VarFile).parent.joinpath("AFC_auto_vars.cfg")
        self.afc.gcode.register_command('CALIBRATE_AFC',   self.cmd_CALIBRATE_AFC,   desc=self.cmd_CALIBRATE_AFC_help)
        self.afc.gcode.register_command('ALL_CALIBRATION', self.cmd_ALL_CALIBRATION, desc=self.cmd_ALL_CALIBRATION_help)
        self.afc.gcode.register_command('BUTTON_CALIBRATION', self.cmd_BUTTON_CALIBRATION,
                                        desc=self.cmd_BUTTON_CALIBRATION_help)
        self.afc.gcode.register_command('BUTTON_CALIBRATION_RESTART',
                                        self.cmd_BUTTON_CALIBRATION_RESTART,
                                        desc=self.cmd_BUTTON_CALIBRATION_RESTART_help)
        self.button_calibration_timer = self.afc.reactor.register_timer(
            self._button_calibration_poll)
        self.afc.gcode.register_command('AFC_CALI_FAIL',   self.cmd_AFC_CALI_FAIL,   desc=self.cmd_AFC_CALI_FAIL_help)
        self.afc.gcode.register_command('AFC_HAPPY_P',     self.cmd_AFC_HAPPY_P,     desc=self.cmd_AFC_HAPPY_P_help)
        self.afc.gcode.register_command('TEST_LANE', self.cmd_TEST_LANE, desc=self.cmd_TEST_LANE_help)
        self.afc.gcode.register_command('TEST_LANE_ITERATIONS', self.cmd_TEST_LANE_ITERATIONS, desc=self.cmd_TEST_LANE_ITERATIONS_help)
        self.afc.gcode.register_command('AFC_LANE_RESET',  self.cmd_AFC_LANE_RESET,  desc=self.cmd_AFC_LANE_RESET_help)


    def _rename(self, base_name, rename_name, rename_macro, rename_help):
        """
        Helper function to get stock macros, rename to something and replace stock macro with AFC functions
        """
        # Renaming users Resume macro so that RESUME calls AFC_Resume function instead
        prev_cmd = self.afc.gcode.register_command(base_name, None)
        if prev_cmd is not None:
            pdesc = "Renamed builtin of '%s'" % (base_name,)
            self.afc.gcode.register_command(rename_name, prev_cmd, desc=pdesc)
        else:
            self.logger.debug("{}Existing command {} not found in gcode_macros{}".format("<span class=warning--text>", base_name, "</span>",))
        self.logger.debug("PREP-renaming macro {}".format(base_name))
        self.afc.gcode.register_command(base_name, rename_macro, desc=rename_help)

    auto_save_top_comment = "# This file is autogenerated and updated when variables are not in your normal AFC config files\n\n"
    def write_auto_variables(self, section_name, value_name, value):
        """
        Function writes variables to a separate file defined by `auto_var_file` variable.
        First checks if section_name exists, if section does not exist its added
        and then key,value is added to section and then config is saved to disk.

        :param section_name: Name of section to add key/value to
        :param value_name: Name of key to add to section
        :param value: Value to assign to key
        """
        config = configparser.RawConfigParser( delimiters=(':', '=') )

        if not os.path.exists(self.auto_var_file):
            open(self.auto_var_file, 'a').close()

        # Read in old config
        with open(self.auto_var_file) as fp:
            config.read_file(fp)

        if not config.has_section( section_name ):
            config.add_section( section_name )

        config.set( section_name, value_name, value )

        with open(self.auto_var_file, 'w') as fp:
            fp.write(self.auto_save_top_comment)
            config.write(fp)

    def _uncomment_option(self, section: str, key: str, value: Any) -> bool:
        """
        Replaces the first commented out line of an option in its config section with an active
        one. Only supports values on a single line.

        :param section: Config section the option is in
        :param key: Option to set
        :param value: New value
        :return bool: True when a commented out option was found and replaced
        """
        section_pattern = re.compile(rf"\[\s*{re.escape(section)}\s*\]")
        # A commented out header also ends the section, the options below it belong to that one
        header_pattern = re.compile(r"(#\s*)?\[")
        key_pattern = re.compile(rf"#\s*{re.escape(key)}\s*[:=][^#\n]*(#.*)?")
        for filename in os.listdir(self.afc.cfgloc):
            file_path = os.path.join(self.afc.cfgloc, filename)
            if (not os.path.isfile(file_path)
                or not filename.endswith(".cfg")):
                continue
            with open(file_path, 'r') as f:
                lines = f.readlines()
            in_section = False
            for index, line in enumerate(lines):
                if header_pattern.match(line):
                    in_section = section_pattern.match(line) is not None
                    continue
                match = key_pattern.match(line) if in_section else None
                if match is None:
                    continue
                comment = f" {match.group(1)}" if match.group(1) else ""
                lines[index] = f"{key}: {value}{comment}\n"
                with open(file_path, 'w') as f:
                    f.writelines(lines)
                return True
        return False

    def ConfigRewrite(self, rawsection: str, rawkey: str, rawvalue: Any, msg: str="",
                      uncomment: bool=False) -> None:
        """
        Replaces the value of an option in the config files, with all its lines when the old
        value spans several. An option that is not found is written to `AFC_auto_vars.cfg`.

        :param rawsection: Config section the option is in
        :param rawkey: Option to set
        :param rawvalue: New value
        :param msg: Text logged in front of the result
        :param uncomment: True to activate a commented out option before falling back to
            `AFC_auto_vars.cfg`
        """
        taskdone = False
        sectionfound = False
        # Creating regex pattern based off rawsection
        pattern = re.compile("^\\[\\s*{}\\s*\\]".format(rawsection))
        # The delimiter keeps options that only start with the same name from matching
        key_pattern = re.compile(rf"{re.escape(rawkey)}\s*[:=]")
        for filename in os.listdir(self.afc.cfgloc):
            file_path = os.path.join(self.afc.cfgloc, filename)
            if os.path.isfile(file_path) and filename.endswith(".cfg"):
                with open(file_path, 'r') as f:
                    dataout = ''
                    in_old_value = False
                    for line in f:
                        if in_old_value:
                            text = line.strip()
                            if (text
                                and not text.startswith(("#", ";"))):
                                # Indented lines continue the value that was replaced
                                if line[0].isspace(): continue
                                in_old_value = False

                        # If previous section found and line starts with bracket, means that this line is another section
                        # need to set section found to false in order to not update wrong sections if raw key is not
                        # found
                        if sectionfound and line.startswith("["): sectionfound = False

                        if re.match(pattern, line) is not None: sectionfound = True
                        if (sectionfound
                            and key_pattern.match(line)):
                            comments = ""
                            comment_index = 0
                            try:
                                comment_index = line.index('#')
                                comments = line[comment_index:-1]
                            except ValueError:
                                pass
                            line = "{}: {}".format(rawkey, rawvalue )
                            # Left justifying comment with spaces so its in original position
                            line = line.ljust(comment_index - 1, " ")

                            line = "{} {}\n".format(line, comments)
                            sectionfound = False
                            taskdone = True
                            in_old_value = True
                        dataout += line
                if taskdone:
                    f=open(file_path, 'w')
                    f.write(dataout)
                    f.close()
                    taskdone = False
                    msg +='\n<span class=info--text>Saved {}:{} in {} section to configuration file</span>'.format(rawkey, rawvalue, rawsection)
                    self.logger.info(msg)
                    return
        if (uncomment
            and self._uncomment_option(rawsection, rawkey, rawvalue)):
            msg += (f"\n<span class=info--text>Saved {rawkey}:{rawvalue} in {rawsection} section "
                    "to configuration file</span>")
            self.logger.info(msg)
            return
        # Variables not found, write section and key to a separate file
        self.write_auto_variables( rawsection, rawkey, rawvalue )
        msg +='\n<span class=info--text>Key {} not found in section {} added to AFC_auto_vars.cfg file</span>'.format(rawkey, rawsection)
        self.logger.info(msg)

    def register_tool_macro(self, lane_name: str, tool_command:str, rename_map: str="") -> None:
        """
        Helper method for registering T(n) macros into klipper

        :param lane_name: Lane name when trying to register T(n) macro, this is only used when
            an error has occurred and logs lane with T(n) macro
        :param tool_command: T(n) macro to register
        :param rename: When a non-empty string is supplied, this method calls _rename with this name
            instead of calling gcode.register_command
        """
        try:
            if rename_map:
                self._rename(tool_command, rename_map, self.afc.cmd_CHANGE_TOOL,
                             self.afc.cmd_CHANGE_TOOL_help)
            else:
                self.afc.gcode.register_command(tool_command, self.afc.cmd_CHANGE_TOOL,
                                                desc=self.afc.cmd_CHANGE_TOOL_help)
        except Exception:
            self.logger.error((f"Error trying to map lane {lane_name} to {tool_command}, "
                               f"please make sure there are no macros already setup for {tool_command}"))

    def TcmdAssign(self, cur_lane: AFCLane) -> None:
        """
        Function automatically tries to generate T(n) macros for lanes. If user has already assigned mapping to `map`
        variable in their configs, this is used instead of an auto assigned command. Before assigning command, checks
        happen to make sure auto generated macro has not already be manually assigned in gcode or by something else.

        Auto generated macro and manually assigned macro is then added to a dictionary to easily look up which lane
        to switch to when T(n) command is called.

        :param cur_lane: Lane to assign auto generated T(n) macro
        """
        if not cur_lane.map:
            for x in range(99):
                cmd = 'T{}'.format(x)
                # Checking to see if cmd exists in lanes that have manually assigned mapping
                # skip cmd and generate next if cmd is manually assigned by user
                manually_assigned = any( cmd in (lane._map or []) for lane in self.afc.lanes.values() )
                if (not manually_assigned and
                    cmd not in self.afc.tool_cmds):
                    # Checking if macro already exists, generate next valid cmd if current generated cmd exists
                    existing = False
                    if not self.afc.force_assign_map:
                        existing = self.afc.gcode.ready_gcode_handlers.get(cmd)
                    if not existing:
                        # Reassigning (not appending in place) so Klipper's
                        # status diff sees a new list and pushes the update
                        cur_lane.map = cur_lane.map + [cmd]
                        break

        # Renaming is needed if one of this lane's current T(n) commands was manually
        # assigned to a lane in the config, even if that assignment now lives on a
        # different lane (e.g. after a swap or multimapping reassignment).
        # Only place this will fail is if a AFC_extruder has a mapping but is not a standalone lane,
        # if this is the case then force_assign_map needs to be set to true in the users AFC config.
        use_rename = (self.afc.force_assign_map
                      or any(m in (lane._map or []) for lane in self.afc.lanes.values()
                             for m in cur_lane.map))
        for map_str in cur_lane.map:
            if map_str == "NONE":
                continue
            self.afc.tool_cmds.update({map_str: cur_lane.name})
            # Set first T(n) macro to current map if its not already set
            if not cur_lane.current_map:
                cur_lane.current_map = map_str
            rename_map = f"_{map_str}" if use_rename else ""
            self.register_tool_macro(cur_lane.name, map_str, rename_map)

        self.afc.save_vars()

    def check_macro_present(self, macro_name):
        """
        Helper function to check if a macro is present in the printer config
        Args:
            macro_name: Name of macro to check for

        Returns:
            boolean: True if macro is present
        """
        try:
            existing_macros = getattr(self.afc.gcode, "ready_gcode_handlers", {})
            if macro_name in existing_macros:
                return True
            return False
        except Exception:
            return False

    def check_homed(self, error_msg: Optional[str]=None, *, gcmd: AFCGcmd) -> bool:
        """
        Helper function to determine if printer is currently homed, if not, then apply G28

        :param error_msg: Error message to report when the printer isn't homed and
            auto_home is disabled, defaults to a generic message
        :param gcmd: command context to run the homing/leveling macros through, if any
        :return boolean: True if xyz is homed
        """
        if not self.is_homed():
            if self.afc.auto_home:
                self.afc.run_script("G28", gcmd=gcmd)
                self.afc.toolhead.wait_moves()
                if self.afc.auto_level_macro is not None:
                    if self.check_macro_present(self.afc.auto_level_macro):
                        self.afc.run_script(self.afc.auto_level_macro, gcmd=gcmd)
                        self.afc.toolhead.wait_moves()
                    else:
                        self.afc.error.AFC_error(
                            "Auto level macro defined, but not found in printer configuration.",
                            False, stack_name=inspect.currentframe().f_back.f_code.co_name,
                            gcmd=gcmd)
                        return False
                return True
            else:
                if error_msg is None:
                    error_msg = "Please home printer before doing a tool load"
                self.afc.error.AFC_error(error_msg, False,
                                         stack_name=inspect.currentframe().f_back.f_code.co_name,
                                         gcmd=gcmd)
                return False
        else:
            return True

    def is_homed(self, for_move: bool=False) -> bool:
        """
        Helper function to determine if printer is currently homed

        :param for_move: True if the check is guarding a move, always returning hardware state
        :return boolean: True if xyz is homed
        """
        curtime = self.afc.reactor.monotonic()
        kin_status = self.afc.toolhead.get_kinematics().get_status(curtime)
        # Always return real homed status if the check is explicitly guarding a move,
        # or if homing_check is not disabled in the config
        homing_check = for_move or not self.afc.disable_homing_check
        if (homing_check and
            ('x' not in kin_status['homed_axes']
            or 'y' not in kin_status['homed_axes']
            or 'z' not in kin_status['homed_axes'])):
            return False
        else:
            return True

    def is_moving(self):
        """
        Helper function to return if the printer is moving or not. This is different from `is_printing` as it will return true if anything in the printer is moving.

        :return boolean: True if anything in the printer is moving
        """
        eventtime = self.afc.reactor.monotonic()
        idle_timeout = self.printer.lookup_object("idle_timeout")
        return idle_timeout.get_status(eventtime)["state"] == "Printing"

    def in_print(self, return_file=False):
        """
        Helper function to help determine if printer is in a print by checking print_stats object. Printer is printing if state is not in standby or error

        :param return_file: Set to True to return current print filename if printer is in a print
        :return boolean: True if state is not standby or error
        """
        print_stats_idle_states = ['standby', 'error', 'complete', 'cancelled']
        eventtime = self.afc.reactor.monotonic()
        print_stats = self.printer.lookup_object("print_stats")
        print_state = print_stats.get_status(eventtime)["state"]

        in_print = print_state not in print_stats_idle_states
        if return_file:
            return in_print, print_stats.get_status(eventtime)["filename"]
        else:
            return in_print

    def is_printing(self, check_movement=False):
        """
        Helper function to return if the printer is printing an object.

        :param check_movement: When set to True will also return True if anything in the printer is also moving

        :return boolean: True if printer is printing an object or if printer is moving when `check_movement` is True
        """
        eventtime = self.afc.reactor.monotonic()
        print_stats = self.printer.lookup_object("print_stats")
        moving = False

        if check_movement:
            moving = self.is_moving()

        return print_stats.get_status(eventtime)["state"] == "printing" or moving

    def is_paused(self):
        """
        Helper function that returns true if printer is currently paused

        :return boolean: True when printer is paused
        """
        eventtime = self.afc.reactor.monotonic()
        pause_resume = self.printer.lookup_object("pause_resume")
        return bool(pause_resume.get_status(eventtime)["is_paused"])

    def reset_snapmaker_retract(self, lane: AFCLane) -> None:
        """
        Clear the retract distance a Snapmaker tracks for a lane's extruder after a paused load.

        Snapmaker only updates `printing_e_pos` while printing, so an unload's retract stays in
        it after a paused reload and RESUME pulls the filament back out. The counter is written
        directly since `G92 E0` would also move the print's E origin.

        :param lane: lane that is now loaded to its toolhead
        """
        if (not self.afc.snapmaker_printer
            or not self.is_paused()):
            return

        extruder = lane.extruder_obj.toolhead_extruder
        name = lane.extruder_obj.th_extruder_name
        if not hasattr(extruder, "printing_e_pos"):
            self.logger.debug(f"{name} has no printing_e_pos, not resetting retract distance")
            return

        self.logger.debug(f"Resetting {name} printing_e_pos from {extruder.printing_e_pos} to 0")
        extruder.printing_e_pos = 0.0

    def get_lane_by_map(self, map_name) -> Optional[AFCLane]:
        """
        Helper function to lookup lane by map name

        :param map_name: Name of lane map to lookup
        :return AFCLane: Lane object if found, None if not found
        """
        lane_obj: Optional[AFCLane] = None
        lane_name: Optional[str] = self.afc.tool_cmds.get(map_name, None)

        if lane_name is None:
            self.logger.info("Lane map {} not found".format(map_name))
        else:
            lane_obj = self.afc.lanes.get(lane_name, None)
        return lane_obj

    def get_current_lane(self):
        """
        Helper function to lookup current lane name loaded into active toolhead

        :return string: Current lane name that is loaded, None if nothing is loaded
        """
        if self.printer.state_message == 'Printer is ready':
            current_extruder = self.get_current_extruder()
            if current_extruder is not None:
                return self.afc.tools[current_extruder].lane_loaded
        return None

    def get_current_lane_obj(self):
        """
        Helper function to lookup and return current lane object that is loaded into the active toolhead

        :return object: None if nothing is loaded, AFC_stepper object if a lane is currently loaded
        """
        curr_lane_obj = None
        curr_lane = self.get_current_lane()
        if curr_lane in self.afc.lanes:
            curr_lane_obj = self.afc.lanes[curr_lane]
        return curr_lane_obj

    def get_current_extruder_obj(self) -> Optional[AFCExtruder]:
        """
        Helper function to lookup current extruder object loaded into active toolhead

        :return Object: Object of current extruder/tool, None if no extruder/tool
        """
        th_extruder_name = self.get_current_extruder()
        if th_extruder_name:
            return self.afc.tools.get(th_extruder_name, None)
        return None

    def get_current_extruder(self) -> Optional[str]:
        """
        Helper function to lookup current extruder name loaded into active toolhead

        :return string: Name of current extruder/tool, None if no extruder/tool
        """
        current_extruder: str = self.afc.toolhead.get_extruder().name
        tool_obj: Optional[AFCExtruder] = self.afc.tools.get(current_extruder, None)
        if tool_obj:
            return current_extruder if tool_obj.on_shuttle() else None
        else:
            return None

    def verify_led_object(self, led_name):
        """
        Helper function to lookup AFC_led object.

        :params led_name: name of AFC_led object to lookup (e.g. "AFC_Indicator:1-4" or "AFC_Indicator")

        :return (string, object): error_string if AFC_led object is not found, led object if found
        """
        error_string = ""
        led = None
        afc_object = 'AFC_led {}'.format(led_name.split(':')[0])
        try:
            led = self.printer.lookup_object(afc_object)
        except:
            error_string = "Error: Cannot find [{}] in config, make sure led_index in config is correct".format(afc_object)
        return error_string, led

    def _get_led_indexes(self, index_values: str) -> List[int]:
        """
        Helper function for creating a list for index values that have dashes and commas
        so the led's can be set correctly.

        eg. 1-4,9,10 would turn in to [1,2,3,4,9,10]

        :params index_value: String of index values to turn into a proper list
        :return list: list of index values for led's
        """
        led_indexes = []
        for idx in index_values.split(","):
            if "-" not in idx:
                led_indexes.append(int(idx))
            else:
                low, high = map(int, idx.split("-"))
                led_indexes += range(low, high+1)
        return led_indexes

    def parse_led_groups(self, idx: str) -> list[tuple[str, str]]:
        """
        Parse an LED index string into groups of (led_name, index_string).

        Supports both single-LED format (``AFC_Indicator:1-4,9,10``) and
        multi-LED format (``RGB1:1-4,RGB2:4-6,RGB3:5``) naming needs to be
        AFC_led config name.

        When a comma-separated segment contains a colon it starts a new LED
        group; otherwise it is appended to the current group's indexes.

        :param idx: raw led_index config string
        :return: list of (led_name, index_string) tuples
        """
        groups = []
        for part in idx.split(","):
            if ":" in part:
                led_name, index_str = part.split(":", 1)
                groups.append((led_name.strip(), index_str.strip()))
            else:
                if groups:
                    # Continuation of the previous group's indexes
                    prev_name, prev_idx = groups[-1]
                    groups[-1] = (prev_name, prev_idx + "," + part.strip())
                else:
                    self.logger.info(
                        "Warning: led_index segment '{}' has no LED name "
                        "and no prior group to attach to, skipping".format(part.strip())
                    )
        return groups

    def afc_led (self, status: list[str]|str, idx=None):
        if idx is None:
            return

        for led_name, index_str in self.parse_led_groups(idx):
            error_string, led = self.verify_led_object(led_name)
            if led is not None:
                range_index = self._get_led_indexes(index_str)
                led.led_change(range_index, status)
            else:
                self.logger.error( error_string )

    def get_filament_status(self, cur_lane):
        if cur_lane.prep_state:
            if cur_lane.load_state:
                if cur_lane.extruder_obj is not None and cur_lane.extruder_obj.lane_loaded == cur_lane.name:
                    return 'In Tool:{}'.format(self.HexConvert(cur_lane.led_tool_loaded).split(':')[-1])
                return "Ready:{}".format(self.HexConvert(cur_lane.led_ready).split(':')[-1])
            return 'Prep:{}'.format(self.HexConvert(cur_lane.led_prep_loaded).split(':')[-1])
        return 'Not Ready:{}'.format(self.HexConvert(cur_lane.led_not_ready).split(':')[-1])

    def handle_activate_extruder_cb(self):
        """
        Function used to deactivate lanes motors and buffers, then enables current extruders lane

        This will also be tied to a callback once multiple extruders are implemented
        """
        # Wait until printer is not moving so klipper does not crash
        # self.reactor.update_timer( self.activate_extruder_cb, self.reactor.monotonic() + 5 )
        self.handle_activate_extruder(0, gcmd="sub_command")

    def handle_activate_extruder(self, eventtime: float, gcmd: AFCGcmd) -> None:
        """
        Syncs lane motors, buffers and leds to the lane loaded in the active toolhead extruder.

        :param eventtime: Unused
        :param gcmd: command context to run the current-change macros through, if any
        """

        cur_lane_loaded = self.get_current_lane_obj()
        self.logger.debug("Activating extruder lane: {}".format(cur_lane_loaded.name if cur_lane_loaded else "None"))

        self.afc.spool.set_active_spool('')
        # Disable extruder steppers for non active lanes
        for key, obj in self.afc.lanes.items():
            if cur_lane_loaded is None or key != cur_lane_loaded.name:
                obj.do_enable(False)
                obj.disable_buffer()
                if (cur_lane_loaded is None
                    or (obj.unit_obj.name != cur_lane_loaded.unit_obj.name)):
                    obj.unit_obj.return_to_home(gcmd=gcmd)
                obj.unsync_to_extruder(gcmd=gcmd)
                if obj.prep_state and obj.load_state:
                    if obj.tool_loaded:
                        # If tool is loaded, set led to tool loaded color
                        obj.unit_obj.lane_tool_loaded_idle(obj, gcmd=gcmd)
                    else:
                        obj.unit_obj.lane_loaded(obj, gcmd=gcmd)
                else:
                    obj.unit_obj.lane_not_ready(obj, gcmd=gcmd)

        # Exit early if lane is None
        if cur_lane_loaded is None:
            return

        # Switch spoolman ID
        self.afc.spool.set_active_spool(cur_lane_loaded.spool_id)
        # Set lanes tool loaded led (uses filament color when available via _get_lane_color)
        cur_lane_loaded.unit_obj.lane_tool_loaded( cur_lane_loaded, gcmd=gcmd )
        # Enable stepper
        cur_lane_loaded.do_enable(True)
        # Enable buffer
        cur_lane_loaded.enable_buffer()
        cur_lane_loaded.sync_to_extruder(gcmd=gcmd)
        cur_lane_loaded.unit_obj.select_lane( cur_lane_loaded, gcmd=gcmd )
        self.logger.debug("Activate extruder done")

    def unset_lane_loaded(self, gcmd: GCodeCommand):
        """
        Helper function to get current lane and unsync lane from toolhead extruder

        :param gcmd: command context to run the current-change macro through
        """
        cur_lane_loaded = self.get_current_lane_obj()
        if cur_lane_loaded is not None:
            # ACE units track feed assist themselves; this correction path skips the
            # normal unload sequence, which would otherwise stop it. A no-op for
            # units with no hardware feed assist to stop.
            cur_lane_loaded.unit_obj.stop_feed_assist(cur_lane_loaded)
            cur_lane_loaded.unsync_to_extruder(gcmd=gcmd)
            cur_lane_loaded.set_tool_unloaded(normal_toolchange=True, gcmd=gcmd)
            cur_lane_loaded.unit_obj.return_to_home(gcmd=gcmd)
            self.afc.function.handle_activate_extruder(0, gcmd=gcmd)
            self.logger.info("Manually removing {} loaded from toolhead".format(cur_lane_loaded.name))
            self.afc.save_vars()

    def select_loaded_lane(self, gcmd: AFCGcmd):
        """
        Function looks up what the current lane loaded is and calls a common `select_lane` function so
        that units that have selectors this makes sure the correct lane is selected if user moves other
        lanes outside of printing

        :param gcmd: command context to run the current-change macro through, if any
        """
        current_lane = self.get_current_lane_obj()
        if current_lane is not None:
            current_lane.unit_obj.select_lane(current_lane, disable_selector=True, gcmd=gcmd)
            # Set current back to print current after lane move
            current_lane.set_print_current(gcmd=gcmd)

    def log_toolhead_pos(self, move_pre: str = "") -> None:
        """
        Helper function for printing position data to log

        :param move_pre: String that get appended before the position data
        """
        msg = f"{move_pre}Position: {round_floats(self.afc.toolhead.get_position())}"
        msg += f" base_position: {round_floats(self.afc.gcode_move.base_position)}"
        msg += f" last_position: {round_floats(self.afc.gcode_move.last_position)}"
        msg += f" speed: {round_floats(self.afc.gcode_move.speed)}"
        msg += f" speed_factor: {round_floats(self.afc.gcode_move.speed_factor)}"
        msg += f" extrude_factor: {round_floats(self.afc.gcode_move.extrude_factor)}"
        msg += f" absolute_coord: {self.afc.gcode_move.absolute_coord}"
        msg += f" absolute_extrude: {get_gcode_absolute_extrude(self.afc.gcode_move)}\n"
        self.logger.debug(msg, only_debug=True)

    def check_absolute_mode( self, func_name:str="" ):
        """
        Function to verifies that coordinates and extruder is in absolute mode, sets back to absolute mode
        if relative mode is set

        :params func_name: String for name of function that function is being called from,
                           this is added to debug log to aid in debugging
        """
        # Verify that printer is in absolute mode, and set True if in relative mode to prevent out of bound moves
        self.log_toolhead_pos("{}: check absolute mode, POS:".format(func_name))
        if not self.afc.gcode_move.absolute_coord:
            self.logger.debug("Printer coords not in absolute mode, setting to absolute mode")
            self.afc.gcode_move.absolute_coord = True
        if not get_gcode_absolute_extrude(self.afc.gcode_move):
            self.logger.debug("Printer extruder not in absolute mode, setting to absolute mode")
            set_gcode_absolute_extrude(self.afc.gcode_move, True)

    def get_extruder_pos(self, eventtime=None, past_extruder_position=None, extruder=None):
        """
        This function find the last position of the filament and only returns a value if it greater than
        the previous passed in position.

        :param eventtime: Current eventtime to calculate the position from, if time is not passed in uses current eventtime
        :param past_extruder_position: Previous extruder position to compare current position against.
        :return float: Returns current extruder position if its greater than previous position, else returns previous position
        """
        if eventtime is None:
            eventtime = self.afc.reactor.monotonic()
        print_time = self.mcu.estimated_print_time(eventtime)
        if extruder is None:
            extruder = self.afc.toolhead.get_extruder()
        last_extruder_position = extruder.find_past_position(print_time)

        if past_extruder_position is None or last_extruder_position > past_extruder_position:
            past_extruder_position = last_extruder_position
            # if last_extruder_position > 0: self.logger.debug("Extruder last position: {}".format(last_extruder_position))
            return last_extruder_position
        else:
            return past_extruder_position

    def sync_print_time(self):
        """
        Helper function to get current print time that compares to previous synced time
        If last print time is greater than current print time, calls a toolhead dwell
        If print time is greater than last, self.new_cmd_time gets updated
        """
        toolhead = self.printer.lookup_object('toolhead')
        print_time = toolhead.get_last_move_time()
        if self.next_cmd_time > print_time:
            toolhead.dwell(self.next_cmd_time - print_time)
        else:
            self.next_cmd_time = print_time

    def do_enable(self, enable: bool, stepper_name: str):
        """
        Helper function to enable/disable stepper motor

        :param enable: Enables/disables stepper motor
        :param stepper_name: Stepper name to enable/disable
        """
        self.sync_print_time()
        stepper_enable = self.printer.lookup_object('stepper_enable')
        se = stepper_enable.lookup_enable(stepper_name)
        if enable:
            se.motor_enable(self.next_cmd_time)
        else:
            se.motor_disable(self.next_cmd_time)
        self.sync_print_time()

    def check_for_td1_error(self, serial_number=None, print_error=True):
        '''
        Function checks to see if all or specific TD-1 devices found have any reported errors

        If specific serial number is provided, this function will only check that specific number for an error

        :param serial_number: Specific serial number to check for error
        :param print_error: Prints error message to logger if set to True
        :return bool,str: Returns tuple of True/False, error message if error occurred
        '''
        td1_data = self.afc.moonraker.get_td1_data()
        return self._check_td1_error_in_data(td1_data, serial_number, print_error)

    def _check_td1_error_in_data(self, td1_data: Optional[dict], serial_number: Optional[str] = None,
                                 print_error: bool = True) -> tuple[bool, str]:
        '''
        Checks an already-fetched TD-1 devices dict for errors, without
        fetching it itself.

        :param td1_data: TD-1 devices dict already fetched, None if the fetch failed
        :param serial_number: Specific serial number to check for error
        :param print_error: Prints error message to logger if set to True
        :return bool,str: Returns tuple of True/False, error message if error occurred
        '''
        error_occurred = False
        error_message = ""
        if td1_data is not None:
            for serial in td1_data:
                error = td1_data[serial].get("error")
                if error is not None:
                    if (serial_number is None
                        or serial == serial_number):
                        error_message = f"Error with TD-1 Serial: {serial}, please fix error with TD-1 and run 'AFC_RESET_TD1 SERIAL={serial}' macro.\n"
                        error_message += "Some errors can occur when first booting machine and filament is in TD-1 device\n"
                        error_message += f"Reported Error: {td1_data[serial]['error']}"
                        error_occurred = True
                        if print_error:
                            self.logger.error(error_message)
        return error_occurred, error_message

    def check_for_td1_id(self, serial_number):
        """
        Function checks if specific serial number exists, if serial number exists checks to make sure
        that specific device does not have any errors.

        :param serial_number: Serial number to check for
        :return bool,str: bool: True if device exists/False if device does not exist or error with device
                          str: error message if device does not exist or an error with TD-1 device
        """
        td1_data = self.afc.moonraker.get_td1_data()
        return self._check_td1_id_in_data(td1_data, serial_number)

    def _check_td1_id_in_data(self, td1_data: Optional[dict], serial_number: Optional[str]) -> tuple[bool, str]:
        """
        Validates a serial number against an already-fetched TD-1 devices dict,
        without fetching it itself.

        :param td1_data: TD-1 devices dict already fetched, None if the fetch failed
        :param serial_number: Serial number to check for
        :return bool,str: bool: True if device exists/False if device does not exist or error with device
                          str: error message if device does not exist or an error with TD-1 device
        """
        if (td1_data is None
            or serial_number not in td1_data):
            return False, f"TD-1 Device ID ({serial_number}) supplied but ID not found."

        no_error, error_message = self._check_td1_error_in_data(td1_data, serial_number, print_error=False)
        return not no_error, error_message

    def gcode_get_value( self, gcmd, get_attr, variable, variable_name, section_name, key_name=None, cast_to_bool=False ):
        """
        Helper type function to get values for macros. This function will also use passed in variable
        as default value. If user passed in a new value for variable_name, then config file is updated
        with new value. Do not call this function if a macro variable is required.

        :param gcmd: Klipper gcode command
        :param get_attr: gcode command get function type. Can only be the following: get, get_int, get_float
        :param variable: Current variable value to use as default
        :param variable_name: Variable name to get from gcode command
        :param section_name: Section name to save variable to if new value is different from old value
        :param key_name: Key name to save value to
        :param cast_to_bool: Set to True to case int to boolean
        :return value: New or current value from gcode command
        """
        if not hasattr(gcmd, get_attr):
            self.logger.error(f"{get_attr} is not a value GCodeCommand function")
            return variable

        old_value = variable
        new_value = getattr( gcmd, get_attr)(variable_name, variable)

        if key_name is None:
            key_name = variable_name.lower()

        if cast_to_bool: new_value = bool(new_value)

        if old_value != new_value:
            self.logger.info(f"Updating {key_name}, New: {new_value} Old: {old_value}")
            self.ConfigRewrite(section_name, key_name, new_value)

        return new_value

    def HexConvert(self,tmp):
        led=tmp.split(',')
        if float(led[0])>0:
            led[0]=int(255*float(led[0]))
        else:
            led[0]=0
        if float(led[1])>0:
            led[1]=int(255*float(led[1]))
        else:
            led[1]=0
        if float(led[2])>0:
            led[2]=int(255*float(led[2]))
        else:
            led[2]=0

        return '#{:02x}{:02x}{:02x}'.format(*led)

    def HexToLedString(self, led_value):
        """
        Helper function for turning a hex value into a comma seperated list

        :param led_value: Hex color value
        :return list: List of comma seperated float values ranging from 0.0 to 1.0
        """
        n = 2
        new_value = [ int(led_value[i:i+n], base=16)/255.0 for i in range(0, len(led_value), n)]
        if led_value == "FFFFFF":
            new_value.append(1.0)
        else:
            new_value.append(0.0)
        return new_value

    def _create_options(self, macro_name, options):
        option_str = ""

        for key, value in options.items():
            option_str += f"{{%set dummy=params.{key}|default('{value['default']}')|{value['type']}%}}\n"

        option_str += f"_{macro_name} {{rawparams}}"
        return option_str

    def _create_no_options(self, macro_name):
        return f"_{macro_name}"

    # Modified from the ShakeTune project
    def register_mux_command(self, show_macros, macro_name, key, value, command, description, options=None):
        gcode = self.printer.lookup_object('gcode')

        # Register AFC macro commands using the official Klipper API (gcode.register_command)
        # Doing this makes the commands available in Klipper, but they are not shown in the web interfaces
        # and are only available by typing the full name in the console (like all the other Klipper commands)
        # for name, command, description in afc_commands:
        gcode.register_mux_command(f'_{macro_name}' if show_macros else macro_name, key, value, command,
                                   desc=description)
        self._register_klipper(show_macros, macro_name, command, description, options)

    # Modified from the ShakeTune project
    def register_commands(self, show_macros, macro_name, command, description, options=None):
        gcode = self.printer.lookup_object('gcode')

        # Register AFC macro commands using the official Klipper API (gcode.register_command)
        # Doing this makes the commands available in Klipper, but they are not shown in the web interfaces
        # and are only available by typing the full name in the console (like all the other Klipper commands)
        # for name, command, description in afc_commands:
        gcode.register_command(f'_{macro_name}' if show_macros else macro_name, command, desc=description)

        self._register_klipper(show_macros, macro_name, command, description, options)

    # Modified from the ShakeTune project
    def _register_klipper(self, show_macros, macro_name, command, description, options=None):
        # Then, a hack to inject the macros into Klipper's config system in order to show them in the web
        # interfaces. This is not a good way to do it, but it's the only way to do it for now to get
        # a good user experience while using AFC (it's indeed easier to just click a macro button)
        if show_macros:
            name = f'gcode_macro {macro_name}'
            if not self.config.fileconfig.has_section(name):
                self.config.fileconfig.add_section(name)
                self.config.fileconfig.set(name, 'description', description)
                if options is not None:
                    self.config.fileconfig.set(name, 'gcode', self._create_options(macro_name, options))
                else:
                    self.config.fileconfig.set(name, 'gcode', self._create_no_options(macro_name))

                for option in self.config.fileconfig.options(name):
                    self.config.access_tracking[(name.lower(), option.lower())] = 1
            self.printer.load_object(self.config, name)

    def _safe_extrude(self, amount_mm, feedrate=100, *, gcmd: AFCGcmd):
        """
        Helper function to safely extrude a given amount of filament, checking if the lane is loaded and
        if the toolhead is in absolute mode.

        :param amount_mm: Amount of filament to extrude in mm
        :param feedrate: Feedrate for extrusion in mm/min
        :param gcmd: command context to run the extrude moves through, if any
        """
        self.afc.run_script("M400", gcmd=gcmd)  # Finish queued moves
        self.afc.run_script("M83", gcmd=gcmd)  # Relative extrusion mode
        self.afc.run_script("G92 E0", gcmd=gcmd)  # Zero extruder
        self.afc.logger.info(f"Extruding {amount_mm}mm")
        self.afc.run_script(f"G1 E{amount_mm} F{feedrate}", gcmd=gcmd)
        self.afc.run_script("M82", gcmd=gcmd)

    def _lane_calibration(self, lanes: str, unit: Optional[str], tol: float, dis: float,
                          gcmd: GCodeCommand) -> tuple[bool, list[str], list[str]]:
        """
        Helper method for calibrating lanes specified by user

        :param lanes: Lane to calibrate, pass in "all" to calibrate all lanes.
        :param unit: Unit to calibrate, if "all" is passed in as lane then all lanes in unit is
                     calibrated
        :param tol: Tolerance to use when calibrating lanes.
        :param dis: Distance to move filament when calibrating direct lanes for bowden length
        :param gcmd: command context to run the calibration macro through
        :return tuple: True/False if calibration was successful,
                       List of strings for lanes that were successfully calibrated,
                       Any additional messages to be displayed on popup to user.
        """
        calibrated = []
        additional_msg = []
        calibrate_lanes: list[AFCLane] = []
        # True by default: skipping a lane is not a failure.
        checked: bool = True
        self.logger.info('Starting AFC distance Calibrations')

        # When a single lane is specified regardless if UNIT is specified or not
        if lanes != "all":
            lane_obj: AFCLane = self.afc.lanes.get(lanes)
            if lane_obj: calibrate_lanes.append(lane_obj)
        # When all lanes are specified and UNIT is not specified
        elif unit is None and lanes == "all":
            calibrate_lanes += list(self.afc.lanes.values())
        # When lanes is not specified or specified as "all" and UNIT is specified
        else:
            cal_unit = self.afc.units.get(unit)
            if cal_unit:
                calibrate_lanes += list(cal_unit.lanes.values())

        calibration_info = {}
        for lane in calibrate_lanes:
            if lane.extruder_obj.is_standalone():
                self.logger.info(f"{lane.name} is a standalone lane, skipping calibration")
                continue
            if (not lane.unit_obj.lane_ready_for_lane_calibration(lane)
                or not lane.prep_state):
                self.logger.info(f"{lane.name} not loaded skipping to next loaded lane")
                continue
            previous_rotation_distance = lane.reset_drive_stepper()
            try:
                # Calibrate the specific lane, call calibrate_bowden if lane is direct hub
                # or its hub has use_dist_hub set
                if lane.is_direct_dist():
                    checked, msg, pos = lane.unit_obj.calibrate_bowden(lane, dis, tol, gcmd=gcmd)
                else:
                    checked, msg, pos = lane.unit_obj.calibrate_lane(lane, tol, gcmd=gcmd)
            finally:
                lane.restore_drive_stepper(previous_rotation_distance)
            if(not checked):
                self.afc.error.AFC_error(msg, False, gcmd=gcmd)

                reset_lane = False
                # Check to see if lane has hub object and thats its triggered, this will control
                # if reset lane message is displayed when errors occur.
                if hasattr(lane, "hub_obj") and hasattr(lane.hub_obj, "state"):
                    reset_lane = lane.hub_obj.state

                self._afc_cali_fail(cali=lane.name, dis=abs(pos), reset_lane=(pos!=0 and reset_lane),
                                    fail_message=msg, gcmd=gcmd)
                return checked, [], []
            else:
                if msg == "calibration_lane":
                    if not calibration_info.get(lane.unit_obj.name):
                        calibration_info.update({lane.unit_obj.name : {"lanes":[], "msg":""}})
                        calibration_info[lane.unit_obj.name]["msg"] = lane.unit_obj.calibration_lane_message()

                    calibration_info[lane.unit_obj.name]["lanes"].append(lane.name)
                else:
                    calibrated.append(lane.name)
        # Generating additional messages to be displayed
        if len(calibration_info.keys()) > 0:
            for value in calibration_info.values():
                temp_lanes = ", ".join(value["lanes"])
                additional_msg.append(value["msg"].format(lanes=temp_lanes))

        self.logger.info("Lane calibration Done!")
        return checked, calibrated, additional_msg


    def _afc_cali_comp(self, cali: str, title: str,
                       additional_msg: str, gcmd: AFCGcmd):
        """
        This method handles the completion of the AFC calibration process by displaying a prompt to the user, asking
        whether they want to perform more calibrations.

        :param cali: String of lanes that calibration was completed for.
        :param title: Title to display in popup
        :param additional_msg: Any additional messages to display in popup box
        :param gcmd: GcodeCommand object to pass into AFCPrompt class
        """
        prompt = AFCprompt(gcmd, self.logger)
        buttons = []
        text = ""
        if len(cali) > 0:
            text += 'Calibration was completed for {}.'.format(cali)

        if additional_msg:
            text += additional_msg

        text += "\nWould you like to do more calibrations?"

        buttons.append(("Yes", "AFC_Calibration", "primary"))
        buttons.append(("No", "AFC_HAPPY_P STEP='AFC Calibration'", "info"))

        prompt.create_custom_p(title, text, buttons,
                               True, None)

    def _afc_cali_fail(self, cali: str, dis: str, reset_lane: bool=True,
                       title: str="AFC Calibration Failed", fail_message: str="", *, gcmd: AFCGcmd):
        """
        This method opens a prompt after an AFC calibration failure. It informs the user about the failure and provides
        instructions to reset the lane and review the error messages in the console. The user is prompted to take corrective
        action and re-run the calibration.

        :param cali: Specifies the lane where the calibration failed.
        :param dis: The distance value that caused the failure.
        :param reset_lane: Set to True to display reset lane message.
        :param title: Dynamic title to set in prompt
        :param fail_message: Dynamic message to display in prompt
        :param gcmd: GcodeCommand object to pass into AFCPrompt class
        """

        prompt = AFCprompt(gcmd, self.logger)
        buttons = []
        footer = []
        text = f'{title} for {cali}. '
        if reset_lane:
            text += 'First: reset lane, Second: review messages and take necessary action and re-run calibration.'
            if dis is not None:
                buttons.append(("Reset lane", "AFC_LANE_RESET LANE={} DISTANCE={}".format(cali, dis), "primary"))
            else:
                buttons.append(("Reset lane", "AFC_LANE_RESET LANE={}".format(cali), "primary"))

        if fail_message:
            text += f"\nFail message: {fail_message}"

        footer.append(('EXIT', 'prompt_end', 'info'))

        prompt.create_custom_p(title, text, buttons,
                               True, None)

    def _calc_length(self, config_length, current_length, new_length):
        """
        Common function to calculate length for afc_bowden_length, afc_unload_bowden_length, and hub_dist

        :param config_length: Current configuration length that's in config file
        :param current_length: Current length for bowden or hub_dist
        :param new_length: New length to set, increase(+), decrease(-), or reset to config value

        :returns length: Calculated length value
        """
        length = 0.0

        if new_length.lower() == 'reset':
            length = config_length
        else:
            if new_length[0] in ('+', '-'):
                try:
                    bowden_value = float(new_length)
                    length = current_length + bowden_value
                except ValueError:
                    length = current_length
                    self.logger.error("Invalid length: {}".format(new_length))
            else:
                length = float(new_length)

        return length

    def _calibration_check_tool_start(self, cur_lane: AFCLane) -> tuple[bool, bool, str]:
        """
        Helper method for bowden calibration to verify that tool_start pin exists. If tool_end
        exists and current lane has a buffer, buffer will be assigned to tool_start if tool_start
        is None

        :param cur_lane: Current lane that bowden calibration is being calibrated with
        :return tuple(bool,bool, str):
            bool: Error set to true when tool_start is None, tool_end is set, but lane does note have a
                valid buffer object
            bool: Set to true when tool_start is none, tool_end is set and lane has a valid buffer object
            str: Error message when error is set to True
        """
        set_tool_start_back_to_none = False
        error = False
        failed_msg = ""
        if cur_lane.extruder_obj.tool_start is None:
            if cur_lane.extruder_obj.fila_tool_start is not None:
                # A U1-style motion sensor already gives get_toolhead_pre_sensor_state()
                # something real to confirm against, same as a switch would.
                pass
            elif cur_lane.extruder_obj.tool_end is not None and cur_lane.buffer_obj is not None:
                self.logger.info("Cannot run calibration using post extruder sensor, using buffer to calibrate bowden length")
                cur_lane.extruder_obj.tool_start = "buffer"
                set_tool_start_back_to_none = True
            else:
                # Cannot calibrate
                failed_msg = (
                    "\nBowden Calibration Error:"
                    "\nCannot calibrate with only post extruder sensor and no turtleneck buffer defined in config"
                )
                error = True
        return error, set_tool_start_back_to_none, failed_msg

    def _resolve_calibration_lane(
        self, extruder_name: str, lane_name: Optional[str],
        gcmd: AFCGcmd
    ) -> Optional[AFCLane]:
        """
        Resolve a lane for toolhead calibration.

        :param extruder_name: AFC extruder being calibrated
        :param lane_name: requested lane name, or None to resolve a single suitable lane
        :param gcmd: command context the pause is run through, if any
        :return AFCLane: resolved lane, or None when a lane cannot be resolved
        """
        extruder = self.afc.tools.get(extruder_name)
        if extruder is None:
            self.afc.error.AFC_error(f"'{extruder_name}' is not a valid extruder", pause=False,
                                     gcmd=gcmd)
            return None

        lane = self.afc.lanes.get(lane_name) if lane_name else None
        if (lane_name
            and lane is None):
            self.afc.error.AFC_error(f"'{lane_name}' is not a valid lane", pause=False,
                                     gcmd=gcmd)
            return None

        if lane is None:
            current_lane = self.afc.lanes.get(self.afc.current)
            if (current_lane is not None
                and current_lane.extruder_obj is extruder):
                lane = current_lane
            else:
                lanes = [candidate for candidate in self.afc.lanes.values()
                         if candidate.extruder_obj is extruder]
                if len(lanes) != 1:
                    self.afc.error.AFC_error(
                        "Select a lane from AFC_TOOLHEAD_CALIBRATION before continuing.",
                        pause=False, gcmd=gcmd)
                    return None
                lane = lanes[0]

        if lane.extruder_obj is not extruder:
            self.afc.error.AFC_error(
                f"Lane '{lane.name}' does not belong to extruder '{extruder_name}'.", pause=False,
                gcmd=gcmd)
            return None

        return lane

    def _check_and_set_temp_for_calibration_lane(self, lane: AFCLane,
                                                 prompt: AFCprompt) -> None:
        """
        Helper method that waits for the toolhead to reach the lane's configured temperature
        before a calibration move, showing a status prompt while it waits.

        :param lane: AFCLane whose configured temperature should be reached
        :param prompt: Calibration status prompt to show progress on
        """
        text = "Checking toolhead temperature and waiting for toolhead to reach temperature"
        prompt.create_custom_p("Checking toolhead temperature", text, None, False, None, None)
        # Check and set hotend temperature
        self.afc._check_extruder_temp(lane)
        prompt.p_end()

    def _load_calibration_lane(self, extruder_name: str,
                               lane_name: str,
                               prompt: AFCprompt) -> Optional[AFCLane]:
        """
        Resolve and fully load a lane for toolhead calibration.

        :param extruder_name: AFC extruder being calibrated
        :param lane_name: requested lane name, or None to resolve a single suitable lane
        :return AFCLane: loaded lane, or None when a lane cannot be resolved or loaded
        """
        lane = self._resolve_calibration_lane(extruder_name, lane_name, gcmd=prompt.gcode)
        if lane is None:
            return None

        if self.afc.current == lane.name:
            return lane

        text = f"Loading {lane.name} into toolhead"
        prompt.create_custom_p("Loading Lane", text, None, False, None, None)
        try:
            self.afc.CHANGE_TOOL(lane, gcmd=prompt.gcode)
            if self.afc.current != lane.name:
                self.afc.error.AFC_error(
                    f"Lane '{lane.name}' did not load for toolhead calibration.", pause=False,
                    gcmd=prompt.gcode)
                return None
        finally:
            prompt.p_end()
        return lane

    def _reset_stn_calibration_values(self) -> None:
        """
        Clears tool_stn calibration session state, ending the session so a
        new AFC_TOOL_STN_CALIBRATION call starts fresh. Turns the buffer back on if
        calibration turned it off and the lane is still loaded, keeping the fault sensitivity
        the load left it with.
        """
        if self.stn_calibration_buffer_off:
            lane = (self.afc.lanes.get(self.stn_calibration_lane)
                    if self.stn_calibration_lane is not None else None)
            if (lane is not None
                and self.afc.current == lane.name):
                lane.enable_buffer()
        self.stn_calibration_buffer_off = False
        self.stn_calibration_active = False
        self.stn_calibration_distance = 0.0
        self.stn_calibration_original = 0.0
        self.stn_calibration_extruder = None
        self.stn_calibration_lane = None

    def _reset_stn_unload_calibration_values(self) -> None:
        """
        Clears tool_stn_unload calibration session state, ending the session
        so a new AFC_TOOL_STN_UNLOAD_CALIBRATION call starts fresh.
        """
        self.stn_unload_calibration_active = False
        self.stn_unload_calibration_distance = 0.0
        self.stn_unload_calibration_extruder = None
        self.stn_unload_calibration_lane = None

    def _reset_cutter_calibration_values(self) -> None:
        """
        Clears cutter retract calibration session state, ending the session
        so a new AFC_CUTTER_CALIBRATION call starts fresh.
        """
        self.cutter_calibration_active = False
        self.cutter_calibration_distance = 0.0
        self.cutter_calibration_extruder = None
        self.cutter_calibration_lane = None
    # ---------------------------------------------------------------------------------------------
    # Macros only below
    # ---------------------------------------------------------------------------------------------
    cmd_AFC_TEST_LANES_help = 'Run load/unload tests on specified lanes'
    def cmd_AFC_TEST_LANES(self, gcmd):
        """
        Run load/unload tests on specified lanes. This command allows users to test the loading and unloading
        mechanisms to serve as a stress test / diagnostic tool for the AFC system with an interactive prompt.

        Usage
        -----
        `AFC_TEST_LANES`

        Example
        -----
        ```
        AFC_TEST_LANES
        ```
        """

        no_lanes_loaded = not any(lane.load_state for lane in self.afc.lanes.values())

        if no_lanes_loaded:
            self.logger.info('No lanes loaded, please load lanes before running tests.')
            return

        if self.afc.current is not None:
            self.logger.info('Toolhead must be unloaded to run tests.')
            return

        error_str = self.afc.verify_macro_positions()
        if error_str:
            self.logger.error(error_str)
            return

        prompt = AFCprompt(gcmd, self.logger)
        buttons = []
        title = 'AFC Test Lanes'
        text = ('The following prompts will allow you to test the loading and unloading of your lanes.'
                ' Lanes must be loaded before running tests.')

        for index, (key, item) in enumerate(self.afc.lanes.items()):
            if item.load_state and item.prep_state:
                button_label = '{}'.format(key)
                button_command = 'TEST_LANE_ITERATIONS LANE={}'.format(key)
                button_style = "primary" if index % 2 == 0 else "secondary"
                buttons.append((button_label, button_command, button_style))

        bow_footer = [("All Lanes", "TEST_LANE_ITERATIONS LANE=all", "primary")]
        prompt.create_custom_p(title, text, buttons,
                               True, None, bow_footer)

    cmd_TEST_LANE_ITERATIONS_help = 'Specify number of iterations for lane tests'
    def cmd_TEST_LANE_ITERATIONS(self, gcmd):
        """
        This function creates a prompt to specify the number of iterations for lane tests.
        """

        prompt = AFCprompt(gcmd, self.logger)
        buttons = []
        lane = gcmd.get('LANE', None)
        title = 'Iteration Count'
        text = ('How many iterations would you like to run?\n'
                'Note: This will run # of iterations * each lane selected.\n'
                'Please let all iterations run to completion before using any commands.')
        iteration_max = 5
        for iteration in range(1, iteration_max + 1):
            button_label = "{}".format(iteration)
            button_style = "primary" if iteration % 2 == 0 else "secondary"
            button_command = "TEST_LANE LANE={} ITERATION={}".format(lane, iteration)
            buttons.append((button_label, button_command, button_style))

        prompt.create_custom_p(title, text, buttons, True, None, None)

    cmd_TEST_LANE_help = 'Run load/unload tests on specified lane(s)'
    def cmd_TEST_LANE(self, gcmd):
        """
        This function runs a load/unload test on a specified lane or all lanes.

        Usage
        -----
        `TEST_LANE LANE=<lane_name> ITERATION=<number_of_iterations>`

        Example
        -----
        ```
        TEST_LANE LANE=lane1 ITERATION=3
        ```
        ```
        TEST_LANE LANE=all ITERATION=5
        ```
        """

        iterations = gcmd.get_int('ITERATION', 1)
        lane = gcmd.get('LANE', None)

        prompt = AFCprompt(gcmd, self.logger)
        prompt.p_end()

        if lane is not None:
            if (self.afc.park
                and self.afc.park_cmd):
                self.afc.run_script(self.afc.park_cmd, gcmd=gcmd)
            self.logger.info('Starting test for lane(s): {}'.format(lane))
            lane_obj = self.afc.lanes.get(lane)
            if lane != 'all':
                self.afc.logger.info('Running {} iterations for lane: {}'.format(iterations, lane))
                for i in range(iterations):
                    self.afc.save_pos()
                    self.afc.logger.info('Loading lane: {}'.format(lane))
                    self.afc.CHANGE_TOOL(lane_obj, gcmd=gcmd)

                    if not self.afc.error_state:
                        self.afc.logger.info("Lane {} loaded successfully (Iteration {})".format(lane, i + 1))
                    else:
                        self.afc.logger.error("Failed to load lane {} on iteration {}".format(lane, i + 1))
                        self.afc.error.reset_failure()
                        break

                    self._safe_extrude(self.afc.test_extrude_amt, gcmd=gcmd)
                    self.logger.info("Unloading lane {}".format(lane))
                    if not self.afc.TOOL_UNLOAD(lane_obj, gcmd=gcmd):
                        self.afc.afc_stats.increase_unload_error_count(self.afc)

                    if not self.afc.error_state:
                        self.afc.logger.info(
                            "Lane {} unloaded successfully for iteration {}/{}".format(lane, i + 1, iterations))
                        self.afc.restore_pos()
                    else:
                        self.afc.logger.error("Failed to unload lane {} at iteration {}".format(lane, i + 1))
                        self.afc.error.reset_failure()
                        return


            else:
                loaded_lanes = [item for key, item in self.afc.lanes.items() if item.load_state and item.prep_state]
                self.afc.logger.info('Running {} iterations for all loaded lanes'.format(iterations))
                for i in range(iterations):
                    random.shuffle(loaded_lanes)
                    for lane_obj in loaded_lanes:
                        self.afc.logger.info('Loading lane: {}'.format(lane_obj))
                        self.afc.CHANGE_TOOL(lane_obj, gcmd=gcmd)
                        if not self.afc.error_state:
                            self.afc.logger.info("Lane {} loaded successfully".format(lane_obj))
                        else:
                            self.afc.logger.error("Failed to load lane {}".format(lane_obj))
                            self.afc.error.reset_failure()
                            return
                        self._safe_extrude(self.afc.test_extrude_amt, gcmd=gcmd)
                        self.logger.info("Unloading lane {}".format(lane_obj))
                    if i == iterations - 1:
                        self.afc.logger.info(
                            "Finished testing with {} iterations for all loaded lanes".format(iterations)
                        )
                        if not self.afc.TOOL_UNLOAD(lane_obj, gcmd=gcmd):
                            self.afc.afc_stats.increase_unload_error_count(self.afc)
        prompt.p_end()

    cmd_AFC_CALIBRATION_help = 'Open prompt to begin calibration by selecting Unit to calibrate'
    def cmd_AFC_CALIBRATION(self, gcmd: GCodeCommand) -> None:
        """
        Open a prompt to start AFC calibration by selecting a unit to calibrate.

        Creates buttons for each unit and allows calibrating all lanes across all units. The dock
        calibrations are only offered with a toolchanger unit that changes tools itself, set
        with `backend: atc` or `backend: native`. The tool Z calibration needs its `z_probe` set.

        Usage
        -------
        `AFC_CALIBRATION`

        Example
        -------
        ```
        AFC_CALIBRATION
        ```
        """
        prompt = AFCprompt(gcmd, self.logger)
        buttons = []
        title = 'AFC Calibration'
        text = ('The following prompts will lead you through the calibration of your AFC '
                'unit(s). First, select a unit to calibrate. *All values will be '
                'automatically updated in the appropriate config sections.')
        # Counts only the buttons actually shown, not units skipped below, so the primary/secondary
        # alternation stays correct regardless of how many units end up filtered out.
        visible_count = 0
        for key, item in self.afc.units.items():
            # Only showing calibrations for units that have lanes
            if len(self.afc.units.get(key).lanes) == 0:
                continue

            # Filter units with only standalone lanes and no assist.
            if all(lane.extruder_obj.is_standalone()
                   for lane in self.afc.units.get(key).lanes.values()):
                continue

            # Create a button for each unit
            button_label = f"{key}"
            button_command = f'UNIT_CALIBRATION UNIT={key}'
            button_style = "primary" if visible_count % 2 == 0 else "secondary"
            buttons.append((button_label, button_command, button_style))
            visible_count += 1

        buttons.append(("Toolhead Calibration", "AFC_TOOLHEAD_CALIBRATION",
                       "primary" if visible_count % 2 == 0 else "secondary"))
        visible_count += 1
        if any(unit.native_swap for unit in self.afc.units.values()):
            buttons.append(("Dock Position Calibration", "AFC_CALIBRATE_DOCK",
                           "primary" if visible_count % 2 == 0 else "secondary"))
            visible_count += 1
            buttons.append(("Dock Path Calibration", "AFC_CALIBRATE_DOCK_PATH",
                           "primary" if visible_count % 2 == 0 else "secondary"))
            visible_count += 1
        if any(unit.z_probe is not None for unit in self.afc.units.values()):
            buttons.append(("Tool Z Calibration", "AFC_CALIBRATE_TOOL_Z PROMPT=1",
                           "primary" if visible_count % 2 == 0 else "secondary"))
            visible_count += 1
        if self._get_adc_buttons():
            buttons.append(("Button Calibration", "AFC_BUTTON_CALIBRATION",
                           "primary" if visible_count % 2 == 0 else "secondary"))

        bow_footer = [("All Lanes in all units", "ALL_CALIBRATION", "secondary")]
        prompt.create_custom_p(title, text, buttons, True, None, bow_footer)

    def _get_adc_buttons(self) -> List[AFCButton]:
        """
        List every configured ADC based AFC_button, in config order.

        :return List[AFCButton]: ADC buttons found, empty when none are configured
        """
        return [button for _, button in self.printer.lookup_objects(module="AFC_button")
                if getattr(button, "is_adc_button", False)]

    cmd_AFC_BUTTON_CALIBRATION_help = 'Open prompt to select which ADC button(s) to calibrate'
    def cmd_AFC_BUTTON_CALIBRATION(self, gcmd: GCodeCommand) -> None:
        """
        Open a prompt to start ADC button calibration by selecting a button.

        Creates a button for each configured ADC button and allows calibrating all of them in one
        pass.

        Usage
        -------
        `AFC_BUTTON_CALIBRATION`

        Example
        -------
        ```
        AFC_BUTTON_CALIBRATION
        ```
        """
        prompt = AFCprompt(gcmd, self.logger)
        title = 'Button Calibration'
        text = ('The following prompts will lead you through calibrating the press '
                'threshold for your ADC based buttons. First, select a button to '
                'calibrate.')
        buttons = []
        for index, button in enumerate(self._get_adc_buttons()):
            button_style = "primary" if index % 2 == 0 else "secondary"
            buttons.append((button.name, f'BUTTON_CALIBRATION BUTTON={button.name}',
                           button_style))

        footer = [("All Buttons", "BUTTON_CALIBRATION ALL=1", "secondary")]
        prompt.create_custom_p(title, text, buttons, True, None, footer)

    def _reset_button_calibration_values(self) -> None:
        """
        Stop the button calibration poll timer and clear session state, so a new BUTTON_CALIBRATION
        call starts fresh.
        """
        self.afc.reactor.update_timer(self.button_calibration_timer, self.afc.reactor.NEVER)
        self.button_calibration_active = False
        self.button_calibration_queue = []
        self.button_calibration_stage = ""
        self.button_calibration_baseline = None
        self.button_calibration_samples = []
        self.button_calibration_first_value = None
        self.button_calibration_gcmd = None
        self.button_calibration_last_log_time = 0.0
        self.button_calibration_await_button = None
        self.button_calibration_await_baseline = None
        self.button_calibration_restart_pending = False
        self.button_calibration_stage_deadline = None
        self.button_calibration_stage_started = None
        self.button_calibration_no_sample_warned = False
        self.button_calibration_saved = []
        self.button_calibration_skipped = []

    def _start_button_calibration_stage_clock(self) -> None:
        """
        (Re)start the per-stage timeout window and no-ADC-sample tracking. Call whenever a new stage
        begins waiting on the user or on the ADC (the initial press_1, each later press_1 from
        `_start_next_button_calibration`, the "release"/"press_2" transitions, and "await_release"),
        so every stage gets its own fresh BUTTON_CALIBRATION_STAGE_TIMEOUT window rather than
        inheriting whatever time was left on the previous one.
        """
        now = self.afc.reactor.monotonic()
        self.button_calibration_stage_deadline = now + BUTTON_CALIBRATION_STAGE_TIMEOUT
        self.button_calibration_stage_started = now
        self.button_calibration_no_sample_warned = False

    def _timeout_button_calibration(self, button: AFCButton, gcmd: AFCGcmd) -> None:
        """
        Cancel the active button calibration session because its current stage exceeded
        BUTTON_CALIBRATION_STAGE_TIMEOUT, so a stalled ADC reading or a user who walked away
        mid-prompt can't permanently disable every AFC button.

        :param button: button whose stage timed out, named in the error
        :param gcmd: command context this timeout was detected under
        """
        stage = self.button_calibration_stage
        stored_gcmd = self.button_calibration_gcmd
        self._reset_button_calibration_values()
        error_str = (f"Button calibration timed out waiting on {button.name} during the "
                    f"'{stage}' stage; calibration was cancelled.")
        self.afc.error.AFC_error(error_str, pause=False, gcmd=gcmd)
        if stored_gcmd is not None:
            prompt = AFCprompt(stored_gcmd, self.logger)
            text = (f"Button calibration timed out waiting on {button.name}. "
                    "Calibration was cancelled.")
            prompt.create_custom_p("Button Calibration Timed Out", text, None, True, None, None)

    def _cancel_button_calibration_for_print(self, gcmd: AFCGcmd) -> None:
        """
        Cancel the active button calibration session because a print started while it was running,
        so a sample or save can't land mid-print.

        :param gcmd: command context this cancellation was detected under
        """
        stored_gcmd = self.button_calibration_gcmd
        self._reset_button_calibration_values()
        error_str = "Button calibration cancelled because a print started."
        self.afc.error.AFC_error(error_str, pause=False, gcmd=gcmd)
        if stored_gcmd is not None:
            prompt = AFCprompt(stored_gcmd, self.logger)
            text = "Button calibration cancelled because a print started."
            prompt.create_custom_p("Button Calibration Cancelled", text, None, True, None, None)

    def _warn_if_adc_stalled(self, button: AFCButton, eventtime: float, gcmd: AFCGcmd) -> None:
        """
        Log a one-time error naming the pin if no ADC sample has arrived for `button` within
        BUTTON_CALIBRATION_ADC_SAMPLE_TIMEOUT seconds of the current stage starting, since a
        silently stalled poll would otherwise just retry at BUTTON_CALIBRATION_POLL_TIME with no
        visible sign anything is wrong until BUTTON_CALIBRATION_STAGE_TIMEOUT eventually cancels
        the whole session.

        :param button: button whose ADC reading is currently unavailable
        :param eventtime: reactor event time of this poll
        :param gcmd: command context this stall was detected under
        """
        if self.button_calibration_no_sample_warned:
            return
        started = self.button_calibration_stage_started
        if (started is not None
            and eventtime - started >= BUTTON_CALIBRATION_ADC_SAMPLE_TIMEOUT):
            self.button_calibration_no_sample_warned = True
            error_str = (f"Button calibration: no ADC reading received for {button.name} "
                        f"(pin {button.pin}) after "
                        f"{BUTTON_CALIBRATION_ADC_SAMPLE_TIMEOUT:.0f}s; still waiting.")
            self.afc.error.AFC_error(error_str, pause=False, gcmd=gcmd)

    def _show_button_calibration_prompt(self, text: str) -> None:
        """
        Show a status prompt during an active button calibration session, with a Cancel button that
        stops the poll timer and resets state.

        :param text: Prompt body text
        """
        prompt = AFCprompt(self.button_calibration_gcmd, self.logger)
        cancel_footer = [("Cancel", "BUTTON_CALIBRATION CANCEL=1", "warning")]
        prompt.create_custom_p("Button Calibration", text, None, False, None, cancel_footer)

    cmd_BUTTON_CALIBRATION_help = 'Interactively calibrate analog_range for one or all ADC buttons'
    def cmd_BUTTON_CALIBRATION(self, gcmd: GCodeCommand) -> None:
        """
        Start, or cancel, ADC button press threshold calibration for one or all configured ADC
        buttons.

        Each selected button is calibrated in turn: the user presses it twice (once released and
        pressed again on prompt) while the ADC pin is watched in the background, and the two
        measured resistances are averaged to derive analog_range.

        Usage
        -------
        `BUTTON_CALIBRATION BUTTON=<name> | ALL=1`

        Example
        -------
        ```
        BUTTON_CALIBRATION ALL=1
        ```
        """
        prompt = AFCprompt(gcmd, self.logger)
        if bool(gcmd.get_int("CANCEL", 0, minval=0, maxval=1)):
            self._reset_button_calibration_values()
            text = "Button calibration cancelled."
            prompt.create_custom_p("Button Calibration Cancelled", text, None, True, None, None)
            return

        if self.button_calibration_active:
            self.afc.error.AFC_error("Button calibration is already running.", pause=False,
                                     gcmd=gcmd)
            return

        if self.in_print():
            prompt.p_end()
            self.afc.error.AFC_error("Button calibration cannot run during a print.", pause=False,
                                     gcmd=gcmd)
            return

        adc_buttons = self._get_adc_buttons()
        queue: List[AFCButton]
        if bool(gcmd.get_int("ALL", 0, minval=0, maxval=1)):
            queue = list(adc_buttons)
        else:
            button_name = gcmd.get("BUTTON", "")
            # An exact name match always wins, even if some button happens to be literally named
            # "all"
            match = next((button for button in adc_buttons if button.name == button_name), None)
            if match is not None:
                queue = [match]
            elif button_name.lower() == "all":
                queue = list(adc_buttons)
            else:
                prompt.p_end()
                self.afc.error.AFC_error(f"'{button_name}' is not a valid ADC button", pause=False,
                                         gcmd=gcmd)
                return

        if not queue:
            prompt.p_end()
            self.afc.error.AFC_error("No ADC buttons are configured to calibrate.", pause=False,
                                     gcmd=gcmd)
            return

        self.button_calibration_active = True
        self.button_calibration_queue = queue
        self.button_calibration_stage = "press_1"
        self.button_calibration_baseline = None
        self.button_calibration_samples = []
        self.button_calibration_first_value = None
        self.button_calibration_gcmd = gcmd
        self.button_calibration_await_button = None
        self.button_calibration_await_baseline = None
        self.button_calibration_restart_pending = False
        self.button_calibration_saved = []
        self.button_calibration_skipped = []
        self._start_button_calibration_stage_clock()

        text = ("You will press each button twice. Only release a button once you are "
                f"told to.\n\nPress and hold the {queue[0].name} button now.")
        prompt.create_custom_p("Button Calibration", text, None, False, None,
                               [("Cancel", "BUTTON_CALIBRATION CANCEL=1", "warning")])

        self.afc.reactor.update_timer(self.button_calibration_timer, self.afc.reactor.NOW)

    cmd_BUTTON_CALIBRATION_RESTART_help = 'Close the calibration prompt and restart Klipper'
    def cmd_BUTTON_CALIBRATION_RESTART(self, gcmd: GCodeCommand) -> None:
        """
        Close the button calibration completion prompt, then restart Klipper so the newly calibrated
        analog_range values take effect. A plain RESTART never sends the prompt_end action by
        itself, so the dialog would otherwise stay open in the UI after the restart.

        Only does anything right after a button calibration session actually completes, so this
        can't be used to force a restart outside of that specific completion prompt. Also refused
        while a print is active, in case one started after calibration completed but before the
        user clicked Restart; `restart_pending` stays set so the restart can still be run once
        printing finishes.

        Usage
        -------
        `BUTTON_CALIBRATION_RESTART`

        Example
        -------
        ```
        BUTTON_CALIBRATION_RESTART
        ```
        """
        if not self.button_calibration_restart_pending:
            self.afc.error.AFC_error("No completed button calibration is pending a restart.",
                                     pause=False, gcmd=gcmd)
            return

        if self.in_print():
            self.afc.error.AFC_error("Cannot restart Klipper during a print; restart manually "
                                     "after it finishes.", pause=False, gcmd=gcmd)
            return

        self.button_calibration_restart_pending = False
        self.afc.gcode.respond_raw("// action:prompt_end")
        self.afc.run_script("RESTART", gcmd)

    def _collect_button_sample(self, button: AFCButton, resistance: float) -> Optional[float]:
        """
        Append one resistance reading to the in-progress sample buffer.

        :param button: button being sampled, for its calibration_sample_count
        :param resistance: resistance just read, in ohms
        :return Optional[float]: the average once button.calibration_sample_count readings have been
            collected (also clears the buffer for the next measurement), else None while still
            collecting
        """
        samples = self.button_calibration_samples
        samples.append(resistance)
        if len(samples) < button.calibration_sample_count:
            return None
        average = sum(samples) / len(samples)
        self.button_calibration_samples = []
        return average

    def _is_released(self, button: AFCButton, resistance: float, baseline: float) -> bool:
        """
        Check whether `resistance` is close enough to `baseline` to count as released, falling back
        to a ratio-space comparison near saturation. Also used, inverted, to detect a press: the
        same ratio-space fallback keeps near-saturation ADC drift from being mistaken for a press.

        :param button: button whose pullup converts resistance to ratio
        :param resistance: resistance just measured, in ohms
        :param baseline: released baseline resistance to compare against, in ohms
        :return bool: True when the two readings are the same (released) reading
        """
        if abs(resistance - baseline) <= button.calibration_press_delta:
            return True
        ratio_delta = abs(button.ratio_at_resistance(resistance)
                          - button.ratio_at_resistance(baseline))
        return ratio_delta <= BUTTON_CALIBRATION_RELEASE_RATIO_TOLERANCE

    def _start_next_button_calibration(self) -> None:
        """
        Prompt the user to press the button now at the head of the queue. Its baseline is sampled
        fresh in the poll loop below rather than read here. Only called once the previously
        calibrated button's own release has been confirmed, so that sampling starts with hands
        already clear of every button.
        """
        next_button = self.button_calibration_queue[0]
        self.button_calibration_stage = "press_1"
        self.button_calibration_baseline = None
        self.button_calibration_samples = []
        self._start_button_calibration_stage_clock()
        self._show_button_calibration_prompt(f"Press and hold the {next_button.name} button now.")

    def _poll_await_release(self, eventtime: float, gcmd: AFCGcmd) -> float:
        """
        Reactor timer callback (stage=="await_release"): watches the just finished button's own
        resistance until it returns near the baseline it was calibrated against, confirming the user
        actually released it, then starts the next button in the queue.

        :param eventtime: Reactor event time of this poll
        :param gcmd: command context this poll is running under
        :return float: next poll time, or reactor.NEVER once the session ends
        """
        button = self.button_calibration_await_button
        baseline = self.button_calibration_await_baseline
        if (button is None
            or baseline is None):
            # Shouldn't happen: await_release is only entered with both set.
            self._start_next_button_calibration()
            return eventtime + BUTTON_CALIBRATION_POLL_TIME

        if (self.button_calibration_stage_deadline is not None
            and eventtime >= self.button_calibration_stage_deadline):
            self._timeout_button_calibration(button, gcmd=gcmd)
            return self.afc.reactor.NEVER

        resistance = button.get_resistance()
        if resistance is None:
            self._warn_if_adc_stalled(button, eventtime, gcmd=gcmd)
            return eventtime + BUTTON_CALIBRATION_POLL_TIME

        if (eventtime - self.button_calibration_last_log_time >= BUTTON_CALIBRATION_LOG_INTERVAL):
            self.button_calibration_last_log_time = eventtime
            raw_ratio = button._get_adc_ratio()
            self.logger.debug(f"Button calibration: waiting for {button.name} to release, "
                              f"resistance={resistance:.1f} ohms (baseline={baseline:.1f}, "
                              f"raw_ratio={raw_ratio})")

        if self._is_released(button, resistance, baseline):
            if self._collect_button_sample(button, resistance) is not None:
                self.button_calibration_await_button = None
                self.button_calibration_await_baseline = None
                self._start_next_button_calibration()
        else:
            self.button_calibration_samples = []

        if not self.button_calibration_active:
            return self.afc.reactor.NEVER
        return eventtime + BUTTON_CALIBRATION_POLL_TIME

    def _button_calibration_poll(self, eventtime: float) -> float:
        """
        Reactor timer callback: watches the active button's ADC resistance and advances the
        calibration state machine as it moves away from (a press) and back to (a release) that
        button's released baseline.

        :param eventtime: Reactor event time of this poll
        :return float: next poll time, or reactor.NEVER once the session ends
        """
        gcmd: AFCGcmd = "callback"
        if (not self.button_calibration_active
            or not self.button_calibration_queue):
            return self.afc.reactor.NEVER

        if self.in_print():
            self._cancel_button_calibration_for_print(gcmd=gcmd)
            return self.afc.reactor.NEVER

        if self.button_calibration_stage == "await_release":
            return self._poll_await_release(eventtime, gcmd=gcmd)

        button = self.button_calibration_queue[0]

        if (self.button_calibration_stage_deadline is not None
            and eventtime >= self.button_calibration_stage_deadline):
            self._timeout_button_calibration(button, gcmd=gcmd)
            return self.afc.reactor.NEVER

        resistance = button.get_resistance()
        if resistance is None:
            self._warn_if_adc_stalled(button, eventtime, gcmd=gcmd)
            return eventtime + BUTTON_CALIBRATION_POLL_TIME

        if (eventtime - self.button_calibration_last_log_time >= BUTTON_CALIBRATION_LOG_INTERVAL):
            self.button_calibration_last_log_time = eventtime
            raw_ratio = button._get_adc_ratio()
            self.logger.debug(f"Button calibration: {button.name} resistance={resistance:.1f} ohms "
                              f"(baseline={self.button_calibration_baseline}, stage="
                              f"{self.button_calibration_stage}, raw_ratio={raw_ratio})")

        baseline = self.button_calibration_baseline
        if baseline is None:
            sampled = self._collect_button_sample(button, resistance)
            if sampled is not None:
                self.button_calibration_baseline = sampled
                self.logger.info(f"Button calibration: baseline resistance for {button.name} is "
                                 f"{sampled:.1f} ohms")
            return eventtime + BUTTON_CALIBRATION_POLL_TIME

        is_pressed = not self._is_released(button, resistance, baseline)
        if self.button_calibration_stage == "press_1":
            if is_pressed:
                sampled = self._collect_button_sample(button, resistance)
                if sampled is not None:
                    self.button_calibration_first_value = sampled
                    self.button_calibration_stage = "release"
                    self._start_button_calibration_stage_clock()
                    self._show_button_calibration_prompt(
                        f"Release the {button.name} button, then press it again.")
            else:
                self.button_calibration_samples = []
        elif self.button_calibration_stage == "release":
            if self._is_released(button, resistance, baseline):
                if self._collect_button_sample(button, resistance) is not None:
                    self.button_calibration_stage = "press_2"
                    self._start_button_calibration_stage_clock()
            else:
                self.button_calibration_samples = []
        elif self.button_calibration_stage == "press_2":
            if is_pressed:
                sampled = self._collect_button_sample(button, resistance)
                if sampled is not None:
                    self._finish_button_measurement(button, sampled, gcmd=gcmd)
            else:
                self.button_calibration_samples = []

        if not self.button_calibration_active:
            return self.afc.reactor.NEVER
        return eventtime + BUTTON_CALIBRATION_POLL_TIME

    def _range_overlaps_other_button(self, button: AFCButton, min_value: float,
                                     max_value: float) -> Optional[AFCButton]:
        """
        Check whether `[min_value, max_value]` overlaps another configured ADC button's current
        analog_range on the same ADC pin, whether that candidate range came from a saturated reading
        or a normal averaged one. Buttons on different pins are registered separately with Klipper
        and can never actually conflict, no matter how their ranges compare.

        :param button: button the range is being derived for, excluded from the check
        :param min_value: candidate analog_range minimum, in ohms
        :param max_value: candidate analog_range maximum, in ohms
        :return Optional[AFCButton]: the first other button whose range overlaps, or `None` when
            there's no conflict
        """
        pin = button.pin.strip()
        for other in self._get_adc_buttons():
            if (other is button
                or other.pin.strip() != pin):
                continue
            if (min_value <= other.analog_max
                and max_value >= other.analog_min):
                return other
        return None

    def _advance_button_calibration_queue(self, button: AFCButton) -> None:
        """
        Pop `button` off the calibration queue and either wait for it to be released before starting
        the next button, or finish the session if it was the last one.

        :param button: button that was just processed (calibrated or skipped)
        """
        finished_baseline = self.button_calibration_baseline
        self.button_calibration_queue.pop(0)
        self.button_calibration_first_value = None

        if self.button_calibration_queue:
            # Wait for button's own resistance to return to its baseline (confirming it was actually
            # released) before reading the next button's baseline, rather than reading it
            # immediately while the user may still be lifting off this one.
            self.button_calibration_stage = "await_release"
            self.button_calibration_await_button = button
            self.button_calibration_await_baseline = finished_baseline
            self.button_calibration_baseline = None
            self._start_button_calibration_stage_clock()
            self._show_button_calibration_prompt(f"Release the {button.name} button.")
        else:
            self.button_calibration_active = False
            self.button_calibration_stage = ""
            self.button_calibration_baseline = None
            saved = self.button_calibration_saved
            skipped = self.button_calibration_skipped
            self.button_calibration_restart_pending = bool(saved)
            prompt = AFCprompt(self.button_calibration_gcmd, self.logger)
            if saved:
                text = f"Calibrated: {', '.join(saved)}."
            else:
                text = "No buttons were calibrated."
            if skipped:
                text += f"\n\nSkipped (not changed): {', '.join(skipped)}."
            if saved:
                text += ("\n\nThe new analog_range values only take effect after a Klipper "
                         "restart. Click Restart button to restart now or Done and restart "
                         "later.")
                footer = ([("Restart Klipper", "BUTTON_CALIBRATION_RESTART", "primary")]
                          + prompt.DONE_BTN)
            else:
                footer = prompt.DONE_BTN
            prompt.create_custom_p("Button Calibration Complete", text, None, False, None, footer)

    def _finish_button_measurement(self, button: AFCButton, second_value: float,
                                   gcmd: AFCGcmd) -> None:
        """
        Average the two captured press resistances for `button` and derive/save its analog_range,
        then advance the calibration queue. A saturated reading derives the range from fixed ADC
        ratios instead of the average; either way, the save is skipped if the two readings disagree,
        aren't far enough from baseline, or conflict with another button's analog_range.

        Saturation is decided once from the two readings actually captured, not a fresh
        `is_adc_saturated()` call, so it can't disagree with the check above about what was
        measured.

        :param button: button whose second press resistance was just captured
        :param second_value: resistance captured on the second press, in ohms
        :param gcmd: command context this measurement completed under
        """
        first_value = self.button_calibration_first_value
        if first_value is None:
            first_value = second_value
        average = (first_value + second_value) / 2.0

        first_ratio = button.ratio_at_resistance(first_value)
        second_ratio = button.ratio_at_resistance(second_value)
        both_saturated = (first_ratio >= button.adc_saturation_ratio
                          and second_ratio >= button.adc_saturation_ratio)

        finished_baseline = self.button_calibration_baseline
        baseline_text = f"{finished_baseline:.1f}" if finished_baseline is not None else "unknown"
        raw_ratio = button._get_adc_ratio()
        self.logger.debug(f"Button calibration: {button.name} baseline={baseline_text} ohms, "
                          f"press1={first_value:.1f} ohms, press2={second_value:.1f} ohms, "
                          f"average={average:.1f} ohms, raw_ratio={raw_ratio}")

        if finished_baseline is not None:
            if both_saturated:
                # Resistance is hypersensitive to ratio right at the ADC ceiling, so compare the two
                # presses in ratio space instead of ohms here; see
                # BUTTON_CALIBRATION_SATURATION_AGREEMENT_RATIO_TOLERANCE.
                disagrees = (abs(first_ratio - second_ratio)
                            > BUTTON_CALIBRATION_SATURATION_AGREEMENT_RATIO_TOLERANCE)
            else:
                disagrees = (abs(first_value - second_value)
                            > 2.0 * button.calibration_range)
            average_delta = abs(average - finished_baseline)
            if (disagrees
                or average_delta <= button.calibration_press_delta):
                error_str = (
                    f"Button calibration: {button.name}'s two press readings "
                    f"({first_value:.1f}, {second_value:.1f} ohms) don't agree closely enough, "
                    f"or aren't far enough from the released baseline ({finished_baseline:.1f} "
                    f"ohms), to trust. Recalibrate {button.name}; its analog_range was not "
                    "changed."
                )
                self.afc.error.AFC_error(error_str, pause=False, gcmd=gcmd)
                self.button_calibration_skipped.append(button.name)
                self._advance_button_calibration_queue(button)
                return

        if both_saturated:
            min_value = button.resistance_at_ratio(button.adc_saturation_ratio)
            max_value = (button.resistance_at_ratio(BUTTON_CALIBRATION_SATURATION_MAX_RATIO)
                        + button.calibration_range)
            self.logger.debug(f"Button calibration: {button.name} press reading is maxed out "
                             f"(average={average:.1f} ohms); using a range derived from the "
                             "ADC ratio instead.")
        else:
            min_value = average - button.calibration_range
            max_value = average + button.calibration_range

        if (finished_baseline is not None
            and min_value <= finished_baseline <= max_value):
            error_str = (
                f"Button calibration: {button.name}'s derived range "
                f"({min_value:.1f},{max_value:.1f}) also contains its own released baseline "
                f"({finished_baseline:.1f} ohms), so Klipper would read it as pressed while idle. "
                f"Recalibrate {button.name}; its analog_range was not changed."
            )
            self.afc.error.AFC_error(error_str, pause=False, gcmd=gcmd)
            self.button_calibration_skipped.append(button.name)
            self._advance_button_calibration_queue(button)
            return

        conflict = self._range_overlaps_other_button(button, min_value, max_value)
        if conflict is not None:
            error_str = (
                f"Button calibration: {button.name}'s derived range "
                f"({min_value:.1f},{max_value:.1f}) overlaps {conflict.name}'s "
                f"analog_range ({conflict.analog_min:.1f},{conflict.analog_max:.1f}). "
                f"Check {button.name}'s wiring and recalibrate it; its analog_range "
                "was not changed."
            )
            self.afc.error.AFC_error(error_str, pause=False, gcmd=gcmd)
            self.button_calibration_skipped.append(button.name)
            self._advance_button_calibration_queue(button)
            return

        msg = f"\n<span class=info--text>Calibrated {button.name}: average={average:.1f}</span>"
        self.ConfigRewrite(button.fullname, "analog_range", f"{min_value:.1f},{max_value:.1f}", msg)
        button.analog_min = min_value
        button.analog_max = max_value

        self.button_calibration_saved.append(button.name)
        self._advance_button_calibration_queue(button)

    cmd_AFC_TOOLHEAD_CALIBRATION_help = 'Open the toolhead variable calibration menu'
    cmd_AFC_TOOLHEAD_CALIBRATION_options = {
        "EXTRUDER": {"default": "", "type": "string"},
        "LANE": {"default": "", "type": "string"}
    }
    def cmd_AFC_TOOLHEAD_CALIBRATION(self, gcmd: GCodeCommand) -> None:
        """
        Open the guided toolhead calibration menu.

        Usage
        -------
        `AFC_TOOLHEAD_CALIBRATION EXTRUDER=<extruder> LANE=<lane>`

        Example
        -------
        ```
        AFC_TOOLHEAD_CALIBRATION EXTRUDER=extruder LANE=lane1
        ```
        """
        prompt = AFCprompt(gcmd, self.logger)
        extruder_name = gcmd.get("EXTRUDER", None)
        lane_name = gcmd.get("LANE", None)

        if not extruder_name:
            if len(self.afc.tools) == 1:
                extruder_name = next(iter(self.afc.tools))
            else:
                buttons = []
                for index, (name, extruder) in enumerate(self.afc.tools.items()):
                    if extruder.is_standalone():
                        continue
                    style = "primary" if index % 2 == 0 else "secondary"
                    command = f"AFC_TOOLHEAD_CALIBRATION EXTRUDER={name}"
                    buttons.append((name, command, style))
                text = "Select the toolhead extruder to calibrate."
                if not buttons:
                    text = "No AFC toolhead extruders are configured."
                prompt.create_custom_p("Toolhead Calibration", text, buttons, True, None, None)
                return

        if extruder_name not in self.afc.tools:
            prompt.p_end()
            self.afc.error.AFC_error(f"'{extruder_name}' is not a valid extruder", pause=False,
                                     gcmd=gcmd)
            return

        extruder = self.afc.tools[extruder_name]
        lanes = []
        for lane in self.afc.lanes.values():
            if (lane.extruder_obj is extruder
                and lane.load_state):
                lanes.append(lane)
        if lane_name:
            lane = self.afc.lanes.get(lane_name)
            if (lane is None
                or lane.extruder_obj is not extruder
                or not lane.load_state):
                prompt.p_end()
                self.afc.error.AFC_error(
                    f"'{lane_name}' is not a valid lane for extruder '{extruder_name}'",
                    pause=False, gcmd=gcmd)
                return
        else:
            current_lane = self.afc.lanes.get(self.afc.current)
            toolchanger_lane = self.afc.lanes.get(extruder.lane_loaded)
            if (current_lane is not None
                and current_lane.extruder_obj is extruder
                and current_lane.load_state):
                lane_name = current_lane.name
            # Check for toolchangers
            elif (toolchanger_lane is not None
                  and toolchanger_lane.load_state):
                lane_name = toolchanger_lane.name
            elif len(lanes) == 1:
                lane_name = lanes[0].name
            else:
                buttons = []
                for index, lane in enumerate(lanes):
                    style = "primary" if index % 2 == 0 else "secondary"
                    command = (f"AFC_TOOLHEAD_CALIBRATION EXTRUDER={extruder_name} "
                               f"LANE={lane.name}")
                    buttons.append((lane.name, command, style))
                text = ("Select a representative lane for toolhead calibration. This only "
                        "needs to be done once per toolhead/extruder, not for every lane.")
                if not buttons:
                    text = f"No loaded lanes are available for extruder '{extruder_name}'."
                prompt.create_custom_p("Toolhead Calibration", text, buttons, True, None, None)
                return

        lane_param = f"EXTRUDER={extruder_name} LANE={lane_name}"
        stn_unload_command = f"AFC_TOOL_STN_UNLOAD_CALIBRATION {lane_param}"
        buttons = []
        if not extruder.lane_loaded:
            buttons.append(("tool_stn", f"AFC_TOOL_STN_CALIBRATION {lane_param}", "primary"))
        buttons += [("Cutter Retract", f"AFC_CUTTER_CALIBRATION {lane_param}", "info"),
                    ("tool_stn_unload", stn_unload_command, "secondary"),
        ]
        text = (f"Calibrate {extruder_name} with {lane_name}.\n"
                "tool_stn controls loading to the nozzle(Note: Button only shows up when toolhead is unloaded)\n"
                "tool_stn_unload controls the movement after cutting that clears the toolhead "
                "sensor or extruder gears.\n"
                "Cutter Retract helps you find how much to retract when cutting.")
        prompt.create_custom_p("Toolhead Calibration", text, buttons, True, None, None)

    cmd_AFC_TOOL_STN_CALIBRATION_help = 'Interactively tune and save tool_stn'
    cmd_AFC_TOOL_STN_CALIBRATION_options = {
        "EXTRUDER": {"default": "extruder", "type": "string"},
        "LANE": {"default": "", "type": "string"},
        "MOVE": {"default": 0, "type": "float"},
        "TEST": {"default": 0, "type": "int"},
        "SAVE": {"default": 0, "type": "int"},
        "CANCEL": {"default": 0, "type": "int"}
    }
    def cmd_AFC_TOOL_STN_CALIBRATION(self, gcmd: GCodeCommand) -> None:
        """
        Measure tool_stn to the nozzle from where a full load starts it: where the load stops
        after `tool_end` triggers when the lane's load steps to it, otherwise the extruder gears
        or sensor.

        Usage
        -------
        `AFC_TOOL_STN_CALIBRATION EXTRUDER=<extruder> LANE=<lane> MOVE=<mm>`

        Example
        -------
        ```
        AFC_TOOL_STN_CALIBRATION EXTRUDER=extruder LANE=lane1 MOVE=1
        ```
        """
        prompt = AFCprompt(gcmd, self.logger)
        extruder_name = gcmd.get("EXTRUDER", "extruder")
        lane_name = gcmd.get("LANE", None)
        if extruder_name not in self.afc.tools:
            prompt.p_end()
            self.afc.error.AFC_error(f"'{extruder_name}' is not a valid extruder", pause=False,
                                     gcmd=gcmd)
            return

        if self.in_print():
            prompt.p_end()
            self.afc.error.AFC_error("tool_stn calibration cannot run during a print.",
                                     pause=False, gcmd=gcmd)
            return

        extruder = self.afc.tools[extruder_name]
        move = gcmd.get_float("MOVE", 0.0)
        test = bool(gcmd.get_int("TEST", 0, minval=0, maxval=1))
        save = bool(gcmd.get_int("SAVE", 0, minval=0, maxval=1))
        cancel = bool(gcmd.get_int("CANCEL", 0, minval=0, maxval=1))

        if not self.stn_calibration_active:
            if (self.stn_unload_calibration_active
                or self.cutter_calibration_active):
                prompt.p_end()
                self.afc.error.AFC_error(
                    "Finish or cancel the active toolhead calibration first.", pause=False,
                    gcmd=gcmd)
                return
            lane = self._resolve_calibration_lane(extruder_name, lane_name, gcmd=gcmd)
            if lane is None:
                prompt.p_end()
                return
            if (self.afc.current is not None
                or extruder.lane_loaded is not None):
                prompt.p_end()
                self.afc.error.AFC_error(
                    "Unload the toolhead before starting tool_stn calibration.", pause=False,
                    gcmd=gcmd)
                return
            text = f"Loading {lane.name} into toolhead"
            prompt.create_custom_p("Loading Lane", text, None, False, None, None)

            try:
                if not self.afc.TOOL_LOAD(lane, load_to_gears=True, restore_temp=False, gcmd=gcmd):
                    prompt.p_end()
                    self.afc.error.AFC_error(
                        f"Lane '{lane.name}' did not load to the extruder gears or sensor.",
                        pause=False, gcmd=gcmd)
                    return
            finally:
                prompt.p_end()
            # A full load makes its tool_end and tool_stn moves with the buffer off and enables
            # it afterwards. The buffer's multiplier changes how far the lane pushes the tip
            # until the extruder gears grip it, so calibrate with the buffer off as well.
            buffer_off = lane.uses_standard_load()
            if buffer_off:
                lane.disable_buffer()
            # Start where a full load of this lane starts its tool_stn move
            started = False
            try:
                if (lane.tool_stn_starts_at_tool_end()
                    and not self.afc.load_to_tool_end(lane, extruder, gcmd=gcmd)):
                    return
                started = True
            finally:
                # A failed or raised tool_end stage leaves the lane loaded, so turn the buffer
                # back on as the other exits do
                if (buffer_off
                    and not started):
                    lane.enable_buffer()

            self.stn_calibration_active = True
            self.stn_calibration_buffer_off = buffer_off
            self.stn_calibration_distance = 0.0
            self.stn_calibration_original = extruder.tool_stn
            self.stn_calibration_extruder = extruder_name
            self.stn_calibration_lane = lane.name
            extruder.tool_stn = 0.0
        else:
            lane = (self.afc.lanes.get(self.stn_calibration_lane)
                    if self.stn_calibration_lane is not None else None)
            if (extruder_name != self.stn_calibration_extruder
                or lane_name not in (None, self.stn_calibration_lane)):
                prompt.p_end()
                self.afc.error.AFC_error(
                    "Finish or cancel the active tool_stn calibration first.",pause=False,
                    gcmd=gcmd)
                return

        if cancel:
            extruder._update_tool_stn(self.stn_calibration_original)
            self._reset_stn_calibration_values()
            text = f"tool_stn calibration cancelled for {extruder_name}."
            prompt.create_custom_p("tool_stn Calibration Cancelled", text, None, True, None, None)
            return

        if (lane is None
            or self.afc.current != self.stn_calibration_lane):
            self._reset_stn_calibration_values()
            prompt.p_end()
            self.afc.error.AFC_error(
                "The calibrated lane is no longer loaded; cancel and restart calibration.",
                pause=False, gcmd=gcmd)
            return

        lane_name = lane.name
        error_text = ""
        if move:
            if abs(move) > 25:
                error_text = "Error: Move must be between -25mm and 25mm.\n "
            new_distance = round(self.stn_calibration_distance + move, 3)
            if new_distance < 0:
                error_text = "Error: tool_stn calibration cannot move behind its starting point.\n "
            if new_distance > 200:
                error_text = "Error: tool_stn calibration cannot exceed 200mm.\n "
            if not error_text:
                prompt.p_end()
                self.afc.move_e_pos(move, extruder.tool_load_speed, "tool_stn calibration", wait_tool=True)
                self.stn_calibration_distance = new_distance
                extruder._update_tool_stn(new_distance)

        if test:
            try:
                self.afc.save_pos()
                text = f"Unloading {lane.name} from toolhead"
                prompt.create_custom_p("Unloading Lane", text, None, False, None, None)
                if not self.afc.TOOL_UNLOAD(lane, restore_temp=False, gcmd=gcmd):
                    self._reset_stn_calibration_values()
                    prompt.p_end()
                    self.afc.error.AFC_error(
                        f"Lane '{lane_name}' did not unload during the tool_stn test.", pause=False,
                        gcmd=gcmd)
                    return

                text = f"Loading {lane.name} into toolhead"
                prompt.create_custom_p("Loading Lane", text, None, False, None, None)
                try:
                    reloaded = self.afc.TOOL_LOAD(lane, restore_temp=False, gcmd=gcmd)
                except Exception:
                    # A raise after the load, such as from post_load_macro, leaves the lane
                    # loaded with the buffer on
                    if (self.stn_calibration_buffer_off
                        and self.afc.current == lane.name):
                        lane.disable_buffer()
                    raise
                if not reloaded:
                    extruder._update_tool_stn(self.stn_calibration_original)
                    self._reset_stn_calibration_values()
                    prompt.p_end()
                    self.afc.error.AFC_error(
                        f"Lane '{lane_name}' did not reload; the original tool_stn was restored.",
                        pause=False, gcmd=gcmd)
                    return
                # The full load enabled the buffer; keep it off until calibration ends
                if self.stn_calibration_buffer_off:
                    lane.disable_buffer()
                self.afc.restore_pos()
                # Following command is needed just in case someone has AFC setup to restore temperature
                # after loading/unloading
                self._check_and_set_temp_for_calibration_lane(lane, prompt)
            finally:
                prompt.p_end()

        if save:
            if self.stn_calibration_distance <= 0:
                prompt.p_end()
                self.afc.error.AFC_error(
                    "Move filament to the nozzle before saving tool_stn.", pause=False, gcmd=gcmd)
                return
            self.ConfigRewrite(extruder.fullname, 'tool_stn', extruder.tool_stn, '')
            text = f"Saved tool_stn {extruder.tool_stn:.3f}mm for {extruder_name}."
            self._reset_stn_calibration_values()
            prompt.create_custom_p("tool_stn Calibration Complete", text, None, False, None,
                                   prompt.DONE_BTN)
            return

        command = f"AFC_TOOL_STN_CALIBRATION EXTRUDER={extruder_name} LANE={lane_name}"
        groups = [
            [("Back 5mm", command + " MOVE=-5", "secondary"),
             ("Back 1mm", command + " MOVE=-1", "secondary")],
            [("Forward 1mm", command + " MOVE=1", "primary"),
             ("Forward 5mm", command + " MOVE=5", "primary")]
        ]
        footer = [("Cancel", command + " CANCEL=1", "secondary"),
                  ("Unload & Reload", command + " TEST=1", "info"),
                  ("Save", command + " SAVE=1", "primary")]
        start = ("where the load stopped after tool_end triggered"
                 if lane.tool_stn_starts_at_tool_end()
                 else "the extruder gears or sensor")
        text = (f"{error_text}Moved {self.stn_calibration_distance:.3f}mm from {start}.\n"
                "Move forward slowly until filament just reaches the nozzle without extruding. "
                "Use Unload & Reload to test the value, then adjust or save it.")
        prompt.create_custom_p("tool_stn Calibration", text, None, False, groups, footer)

    cmd_AFC_TOOL_STN_UNLOAD_CALIBRATION_help = (
        'Measure and save tool_stn_unload after a cutter operation')
    cmd_AFC_TOOL_STN_UNLOAD_CALIBRATION_options = {
        "EXTRUDER": {"default": "extruder", "type": "string"},
        "LANE": {"default": "", "type": "string"},
        "START": {"default": 0, "type": "int"},
        "MOVE": {"default": 0, "type": "float"},
        "COMPLETE": {"default": 0, "type": "int"},
        "CANCEL": {"default": 0, "type": "int"}
    }
    def cmd_AFC_TOOL_STN_UNLOAD_CALIBRATION(self, gcmd: GCodeCommand) -> None:
        """
        Cut and measure the retraction needed to clear the toolhead.

        Usage
        -------
        `AFC_TOOL_STN_UNLOAD_CALIBRATION EXTRUDER=<extruder> LANE=<lane>`

        Example
        -------
        ```
        AFC_TOOL_STN_UNLOAD_CALIBRATION EXTRUDER=extruder LANE=lane1
        ```
        """
        prompt = AFCprompt(gcmd, self.logger)
        extruder_name = gcmd.get("EXTRUDER", "extruder")
        lane_name = gcmd.get("LANE", None)
        if extruder_name not in self.afc.tools:
            prompt.p_end()
            self.afc.error.AFC_error(f"'{extruder_name}' is not a valid extruder", pause=False,
                                     gcmd=gcmd)
            return

        start = bool(gcmd.get_int("START", 0, minval=0, maxval=1))
        move = gcmd.get_float("MOVE", 0.0)
        complete = bool(gcmd.get_int("COMPLETE", 0, minval=0, maxval=1))
        cancel = bool(gcmd.get_int("CANCEL", 0, minval=0, maxval=1))
        active = getattr(self, "stn_unload_calibration_active", False)

        if self.in_print():
            prompt.p_end()
            self.afc.error.AFC_error(
                "tool_stn_unload calibration cannot run during a print.", pause=False, gcmd=gcmd)
            return

        if not active:
            if getattr(self, "cutter_calibration_active", False):
                prompt.p_end()
                self.afc.error.AFC_error("Cutter retract calibration is already active.",
                                         pause=False, gcmd=gcmd)
                return
            if not self.afc.tool_cut:
                prompt.p_end()
                self.afc.error.AFC_error(
                    "tool_stn_unload calibration requires tool cutting, but the cutter is "
                    "disabled.", pause=False, gcmd=gcmd)
                return
            lane = self._load_calibration_lane(extruder_name, lane_name, prompt)
            if lane is None:
                prompt.p_end()
                return

            lane_name = lane.name
            if not start:
                start_command = (f"AFC_TOOL_STN_UNLOAD_CALIBRATION EXTRUDER={extruder_name} "
                                 f"LANE={lane_name} START=1")
                begin = [("Cut & Begin", start_command, "primary")]
                text = ("The selected lane is loaded to the nozzle. Beginning will execute the "
                        "configured cut command. You will then retract slowly until the toolhead "
                        "sensor clears, or until filament leaves the extruder gears when ramming.")
                prompt.create_custom_p("tool_stn_unload Calibration", text, begin, False, None, None)
                return

            self._check_and_set_temp_for_calibration_lane(lane, prompt)

            cutter_command = getattr(self.afc, "tool_cut_cmd", None) or "AFC_CUT"
            self.afc.run_script(f"{cutter_command} EXTRUDER={extruder_name}", gcmd=gcmd)
            self.afc.toolhead.wait_moves()
            self.stn_unload_calibration_active = True
            self.stn_unload_calibration_distance = 0.0
            self.stn_unload_calibration_extruder = extruder_name
            self.stn_unload_calibration_lane = lane_name
        else:
            lane_name = lane_name or self.stn_unload_calibration_lane
            if (self.stn_unload_calibration_extruder != extruder_name
                or self.stn_unload_calibration_lane != lane_name
                or self.afc.current != lane_name):
                prompt.p_end()
                self.afc.error.AFC_error(
                    "Finish or cancel the active tool_stn_unload calibration first.",
                    pause=False, gcmd=gcmd)
                return

        extruder = self.afc.tools[extruder_name]
        tool_start_triggered = (extruder.tool_start is not None
                                and extruder.tool_start != "buffer"
                                and extruder.tool_start_state)
        tool_end_triggered = (extruder.tool_end is not None
                              and extruder.tool_end_state)
        if (complete
            and (tool_start_triggered
                or tool_end_triggered)):
            self._reset_stn_unload_calibration_values()
            prompt.p_end()
            self.afc.error.AFC_error(
                "Cannot save tool_stn_unload while a toolhead sensor is still triggered.",
                pause=False, gcmd=gcmd)
            return
        if (cancel
            or complete):
            measured = self.stn_unload_calibration_distance
            if (complete
                and measured <= 0):
                prompt.p_end()
                self.afc.error.AFC_error(
                    "Retract filament before saving tool_stn_unload.", pause=False, gcmd=gcmd)
                return
            if measured:
                text = f"Moving filament back tool_stn distance({extruder.tool_stn})"
                prompt.create_custom_p("Moving extruder", text, None, False, None, None)
                self.afc.move_e_pos(extruder.tool_stn, extruder.tool_load_speed,
                                    "tool_stn_unload calibration restore",
                                    wait_tool=True)
            self._reset_stn_unload_calibration_values()
            if cancel:
                prompt.p_end()
                self.logger.info("tool_stn_unload calibration cancelled; measured movement "
                                 "was restored.")
                return
            extruder._update_tool_stn_unload(measured)
            self.ConfigRewrite(extruder.fullname, 'tool_stn_unload', measured, '')
            text = (f"Saved tool_stn_unload {measured:.3f}mm for {extruder_name} and restored "
                    "the measured movement. Run a normal unload to verify the cut and unload "
                    "path.")
            prompt.create_custom_p("tool_stn_unload Calibration Complete", text, None, False,
                                   None, prompt.DONE_BTN)
            return

        if move:
            if abs(move) > 25.0:
                prompt.p_end()
                self.afc.error.AFC_error("Calibration MOVE must be between -25mm and 25mm.",
                                         pause=False, gcmd=gcmd)
                return
            if move > 0:
                move = min(move, self.stn_unload_calibration_distance)
            elif self.stn_unload_calibration_distance - move > 200.0:
                prompt.p_end()
                self.afc.error.AFC_error("Calibration is limited to 200mm of retraction.",
                                         pause=False, gcmd=gcmd)
                return
            if move:
                prompt.p_end()
                self.afc.move_e_pos(move, extruder.tool_unload_speed, "tool_stn_unload calibration", wait_tool=True)
                self.stn_unload_calibration_distance = round(
                    self.stn_unload_calibration_distance - move, 3)

        sensor_text = "unavailable; judge when filament clears the extruder gears"
        if (extruder.tool_start is not None
            and extruder.tool_start != "buffer"):
            sensor_text = "triggered" if extruder.tool_start_state else "clear"
        command = (f"AFC_TOOL_STN_UNLOAD_CALIBRATION EXTRUDER={extruder_name} "
                   f"LANE={lane_name}")
        groups = [
            [("Retract 1mm", command + " MOVE=-1", "primary"),
             ("Retract 5mm", command + " MOVE=-5", "secondary")],
            [("Undo 1mm", command + " MOVE=1", "info"),
             ("Undo 5mm", command + " MOVE=5", "info")]
        ]
        footer = [("Cancel & Restore", command + " CANCEL=1", "warning"),
                  ("Restore & Save", command + " COMPLETE=1", "primary")]
        text = (f"Retracted after cut: {self.stn_unload_calibration_distance:.3f}mm.\n"
                f"Tool-start sensor status: {sensor_text}.\nContinue until the sensor is clear or "
                "filament is outside the extruder gears. Once clear hit 'Restore & Save'")
        prompt.create_custom_p("tool_stn_unload Calibration", text, None, False, groups, footer)

    cmd_AFC_CUTTER_CALIBRATION_help = 'Interactively calibrate the toolhead cutter retract length'
    cmd_AFC_CUTTER_CALIBRATION_options = {
        "EXTRUDER": {"default": "", "type": "string"},
        "LANE": {"default": "", "type": "string"},
        "MOVE": {"default": 0, "type": "float"},
        "MARGIN": {"default": 10, "type": "float"},
        "COMPLETE": {"default": 0, "type": "int"},
        "CANCEL": {"default": 0, "type": "int"}
    }
    def cmd_AFC_CUTTER_CALIBRATION(self, gcmd: GCodeCommand) -> None:
        """
        Interactively find the cutter retract length.

        With filament loaded to the nozzle, this command retracts filament in small
        increments while the user applies light pressure to the cutter. Completing
        calibration restores the filament, subtracts a safety margin, and saves the result.

        Usage
        -------
        `AFC_CUTTER_CALIBRATION EXTRUDER=<extruder> LANE=<lane> MARGIN=<safety_margin>`

        Example
        -------
        ```
        AFC_CUTTER_CALIBRATION EXTRUDER=extruder LANE=lane1 MARGIN=10
        ```
        """
        prompt = AFCprompt(gcmd, self.logger)
        extruder_name = gcmd.get("EXTRUDER", None)
        lane_name = gcmd.get("LANE", None)
        move = gcmd.get_float("MOVE", 0.0)
        complete = bool(gcmd.get_int("COMPLETE", 0, minval=0, maxval=1))
        cancel = bool(gcmd.get_int("CANCEL", 0, minval=0, maxval=1))
        active = getattr(self, "cutter_calibration_active", False)

        current_lane = self.afc.lanes.get(self.afc.current)
        if not extruder_name:
            if active:
                extruder_name = self.cutter_calibration_extruder
            elif current_lane is not None:
                extruder_name = current_lane.extruder_obj.name
            elif len(self.afc.tools) == 1:
                extruder_name = next(iter(self.afc.tools))
        if extruder_name not in self.afc.tools:
            prompt.p_end()
            self.afc.error.AFC_error("Select a valid extruder for cutter calibration.",
                                     pause=False, gcmd=gcmd)
            return

        if self.in_print():
            prompt.p_end()
            self.afc.error.AFC_error("Cutter retract calibration cannot run during a print.",
                                     pause=False, gcmd=gcmd)
            return

        if not active:
            if getattr(self, "stn_unload_calibration_active", False):
                prompt.p_end()
                self.afc.error.AFC_error("tool_stn_unload calibration is already active.",
                                         pause=False, gcmd=gcmd)
                return
            if (move
                or complete
                or cancel):
                prompt.p_end()
                self.afc.error.AFC_error(
                    "Start AFC_CUTTER_CALIBRATION before using its prompt actions.", pause=False,
                    gcmd=gcmd)
                return
            prompt.p_end()

            lane = self._load_calibration_lane(extruder_name, lane_name, prompt)

            if lane is None:
                prompt.p_end()
                return

            self._check_and_set_temp_for_calibration_lane(lane, prompt)

            lane_name = lane.name
            self.cutter_calibration_active = True
            self.cutter_calibration_distance = 0.0
            self.cutter_calibration_margin = gcmd.get_float("MARGIN", 10.0, minval=0.0)
            self.cutter_calibration_extruder = extruder_name
            self.cutter_calibration_lane = lane_name
        else:
            lane_name = lane_name or self.cutter_calibration_lane
            if (self.cutter_calibration_extruder != extruder_name
                or self.cutter_calibration_lane != lane_name
                or self.afc.current != lane_name):
                prompt.p_end()
                self.afc.error.AFC_error("Finish or cancel the active cutter calibration first.",
                                         pause=False, gcmd=gcmd)
                return
        extruder = self.afc.tools[extruder_name]
        if cancel:
            if self.cutter_calibration_distance:
                self.afc.move_e_pos(self.cutter_calibration_distance, extruder.tool_unload_speed,
                                    "Cutter calibration restore", wait_tool=True)
            self._reset_cutter_calibration_values()
            prompt.p_end()
            self.logger.info("Cutter retract calibration cancelled; filament restored to its "
                             "starting position.")
            return

        if complete:
            retract_length = round(max(
                self.cutter_calibration_distance - self.cutter_calibration_margin, 0.0), 3)
            if retract_length <= 0:
                prompt.p_end()
                self.afc.error.AFC_error(
                    "Retract filament past the safety margin before saving.",
                    pause=False, gcmd=gcmd)
                return

            prompt.p_end()

            text = "Moving filament back to original position"
            prompt.create_custom_p("Moving extruder", text, None, False, None, None)
            self.afc.move_e_pos(self.cutter_calibration_distance, extruder.tool_unload_speed,
                                "Cutter calibration restore", wait_tool=True)

            macro_name = "_AFC_CUT_TIP_VARS"
            per_tool_macro = f"{macro_name}_{extruder_name}"
            per_tool_object = self.printer.lookup_object(f"gcode_macro {per_tool_macro}", None)
            if per_tool_object is not None:
                macro_name = per_tool_macro
            self.afc.run_script(f"SET_GCODE_VARIABLE MACRO={macro_name} "
                                f"VARIABLE=retract_length "
                                f"VALUE={retract_length}", gcmd=gcmd)
            section_name = f"gcode_macro {macro_name}"
            self.ConfigRewrite(section_name, 'variable_retract_length', retract_length, '')

            measured_distance = self.cutter_calibration_distance
            self._reset_cutter_calibration_values()
            text = (f"Measured {measured_distance:.3f}mm. Saved retract_length "
                    f"{retract_length:.3f}mm after subtracting the "
                    f"{self.cutter_calibration_margin:.3f}mm safety margin. Filament was "
                    "restored to its starting position. Run a normal unload to verify the cut, "
                    "then repeat with a smaller margin if more retraction is needed.")
            prompt.create_custom_p("Cutter Retract Calibration Complete", text, None, False,
                                   None, prompt.DONE_BTN)
            return

        if move:
            prompt.p_end()
            if abs(move) > 25.0:
                prompt.p_end()
                self.afc.error.AFC_error(
                    "Cutter calibration MOVE must be between -25mm and 25mm.", pause=False,
                    gcmd=gcmd)
                return

            # Positive movement is only permitted to undo retraction performed by this calibration.
            if move > 0:
                move = min(move, self.cutter_calibration_distance)
            elif self.cutter_calibration_distance - move > 200.0:
                prompt.p_end()
                self.afc.error.AFC_error(
                    "Cutter calibration is limited to 200mm of total retraction.", pause=False,
                    gcmd=gcmd)
                return

            if move:
                self.afc.move_e_pos(move, extruder.tool_unload_speed, "Cutter retract calibration", wait_tool=True)
                self.cutter_calibration_distance = round(self.cutter_calibration_distance - move, 3)

        text = ("Keep light pressure on the cutter and retract until it can move fully inward. "
                f"Retracted: {self.cutter_calibration_distance:.3f}mm. Safety margin: "
                f"{self.cutter_calibration_margin:.3f}mm. The nozzle must remain hot enough to "
                "move filament.")
        command = f"AFC_CUTTER_CALIBRATION EXTRUDER={extruder_name} LANE={lane_name}"
        groups = [
            [("Retract 1mm", command + " MOVE=-1", "primary"),
             ("Retract 5mm", command + " MOVE=-5", "secondary")],
            [("Undo 1mm", command + " MOVE=1", "info"),
             ("Undo 5mm", command + " MOVE=5", "info")]
        ]
        footer = [
            ("Cancel & Restore", command + " CANCEL=1", "warning"),
            ("Cutter Moves Fully", command + " COMPLETE=1", "primary")
        ]
        prompt.create_custom_p("Cutter Retract Calibration", text, None, False, groups, footer)

    cmd_ALL_CALIBRATION_help = 'open prompt to begin calibration to confirm calibrating all lanes'
    def cmd_ALL_CALIBRATION(self, gcmd):
        """
        Open a prompt to confirm calibration of all lanes in all units. Provides 'Yes' to confirm and 'Back' to
        return to the previous menu.

        Usage
        -----
        `ALL_CALIBRATION`

        Example
        -----
        ```
        ALL_CALIBRATION
        ```
        """
        prompt = AFCprompt(gcmd, self.logger)
        footer = []
        title = 'Calibrate all'

        # Check to see if lanes that need to be ejected have already been calibrated and add
        # message so user knows which lanes will be ejected and then calibrated on next filament
        # load.
        eject_lanes = []
        for unit in self.afc.units.values():
            cal_lanes = unit.get_calibrated_lanes()
            if cal_lanes is not None:
                eject_lanes += cal_lanes

        text = ""
        if eject_lanes:
            text += CALI_WARN.format(lanes=", ".join(eject_lanes))

        text += 'Press Yes to confirm calibrating all lanes in all units'
        footer.append(('Back', 'AFC_CALIBRATION', 'info'))
        footer.append(("Yes", "CALIBRATE_AFC LANE=all", "error"))

        prompt.create_custom_p(title, text, None,
                               True, None, footer)

    cmd_CALIBRATE_AFC_help = 'calibrate the dist hub for lane and then afc_bowden_length'
    def cmd_CALIBRATE_AFC(self, gcmd):
        """
        This function performs the calibration of the hub and Bowden length for one or more lanes within an AFC
        (Automated Filament Control) system. The function uses precise movements to adjust the positions of the
        steppers, check the state of the hubs and tools, and calculate distances for calibration based on the
        user-provided input. If no specific lane is provided, the function defaults to notifying the user that no lane has been selected. The function also includes
        the option to calibrate the Bowden length for a particular lane, if specified.

        Parameters:
        - LANES: Specifies the lane to calibrate. If not provided, calibrates no lanes.
        - DISTANCE: The distance to move during calibration (optional, defaults to 25mm).
        - TOLERANCE: The tolerance for fine adjustments during calibration (optional, defaults to 5mm).
        - BOWDEN: Specifies the lane to perform Bowden length calibration (optional).
        - UNIT: Specifies the unit to be used in calibration (optional)

        Usage
        -----
        `CALIBRATE_AFC LANE=<lane> DISTANCE=<distance> TOLERANCE=<tolerance> BOWDEN=<lane>`

        Example
        -----
        ```
        CALIBRATE_AFC LANE=all Bowden=lane1 DISTANCE=30 TOLERANCE=3
        ```
        ```
        CALIBRATE_AFC BOWDEN=lane1` (Calibrates the Bowden length for 'lane1')
        ```
        """
        prompt = AFCprompt(gcmd, self.logger)
        dis    = gcmd.get_float('DISTANCE' , 25)
        tol    = gcmd.get_float('TOLERANCE', 5)
        afc_bl = gcmd.get(      'BOWDEN'   , None)
        lanes  = gcmd.get(      'LANE'     , None)
        unit   = gcmd.get(      'UNIT'     , None)
        td1    = gcmd.get(      'TD1'      , None)

        prompt.p_end()

        if self.afc.current is not None:
            self.logger.info(f'current afc {self.afc.current} is not None, cannot calibrate')
            self.logger.error('Tool must be unloaded to calibrate system')
            return

        calibrated  = []
        checked     = False
        title       = "AFC Calibration"
        additional_msg = []
        td1_lane_valid = False

        # Check to make sure lane and unit is valid
        if lanes is not None and lanes != 'all' and lanes not in self.afc.lanes:
            self.afc.error.AFC_error(f"'{lanes}' is not a valid lane",pause=False, gcmd=gcmd)
            return

        if (lanes is not None
            and lanes != 'all'
            and self.afc.lanes.get(lanes).extruder_obj.is_standalone()):
            self.afc.error.AFC_error(f"{lanes} is a standalone lane, cannot calibrate", pause=False,
                                     gcmd=gcmd)
            return

        if unit is not None and unit not in self.afc.units:
            self.afc.error.AFC_error(f"'{unit}' is not a valid unit", pause=False,gcmd=gcmd)
            return

        if afc_bl is not None and afc_bl not in self.afc.lanes:
            self.afc.error.AFC_error(f"'{afc_bl}' is not a valid lane to calibrate bowden length",
                                     pause=False, gcmd=gcmd)
            return

        if td1 is not None:
            if not self.afc.td1_present:
                self.afc.error.AFC_error(
                    "TD-1 is not present, will not be able to calibrate bowden length for TD-1",
                    pause=False, gcmd=gcmd)
            else:
                if td1 not in self.afc.lanes:
                    self.afc.error.AFC_error(
                        f"'{td1}' is not a valid lane to calibrate TD-1 bowden length",
                        pause=False, gcmd=gcmd)
                else:
                    td1_lane_valid = True

        # Determine if a specific lane is provided
        try:
            if lanes is not None:
                checked, calibrated, additional_msg = self._lane_calibration(
                    lanes, unit, tol, dis, gcmd)
                if not checked:
                    # _lane_calibration already popped its own fail prompt; stop here
                    # instead of running Bowden/TD-1 against a lane that just failed.
                    return
            else:
                self.logger.info('No lanes selected to calibrate dist_hub')

            # Calibrate Bowden length with specified lane
            if afc_bl is not None:
                set_tool_start_back_to_none = False
                cur_lane=self.afc.lanes[afc_bl]

                # Setting tool start to buffer if only tool_end is set and user has buffer so calibration can run
                failed_check, set_tool_start_back_to_none, msg = self._calibration_check_tool_start(cur_lane)
                if failed_check:
                    additional_msg.append(msg)
                    self.afc.error.AFC_error(msg, pause=False, gcmd=gcmd)
                    checked = False
                    return

                # Need to select the tool first before calibrating for Snapmaker printers. This requires
                # the printer to be homed first. Toolhead needs to be selected because filament can be
                # caught on the inside lip of the toolhead if its docked. By moving the toolhead to Y 120
                # it has been found to make loading filament into the toolhead more reliable.
                snapmaker_tool_selected = False
                previous_rotation_distance: Optional[float] = None
                try:
                    if (self.afc.snapmaker_printer
                        and self.afc.park_pre_load):
                        error_msg = ("Printer needs to be homed before calibrating PTFE length "
                                    "to toolhead")
                        if not self.check_homed(error_msg, gcmd=gcmd):
                            checked = False
                            return
                        select_tool_cmd = f"AFC_SELECT_TOOL TOOL={cur_lane.extruder_obj.name}"
                        self.afc.run_script(select_tool_cmd, gcmd=gcmd)
                        snapmaker_tool_selected = True
                        selected_tool = self.get_current_extruder_obj()
                        if (selected_tool is None
                            or selected_tool.name != cur_lane.extruder_obj.name):
                            self.afc.error.AFC_error(
                                f"Failed to select tool '{cur_lane.extruder_obj.name}' before Bowden calibration",
                                pause=False, gcmd=gcmd,
                            )
                            checked = False
                            return
                        if self.afc.park_pre_load_cmd:
                            self.afc.run_script(f"{self.afc.park_pre_load_cmd}", gcmd=gcmd)

                    self.logger.info('Starting AFC distance Calibrations')

                    previous_rotation_distance = cur_lane.reset_drive_stepper()
                    checked, msg, pos = cur_lane.unit_obj.calibrate_bowden(
                        cur_lane, dis, tol, gcmd=gcmd)
                    if not checked:
                        msg = '{} failed to calibrate bowden length {}'.format(afc_bl, msg)
                        self.afc.error.AFC_error(msg, pause=False, gcmd=gcmd)

                        reset_dis = abs(pos) if pos != 0 else None
                        self._afc_cali_fail(cali=cur_lane.name, dis=reset_dis,
                                            reset_lane=cur_lane.hub_obj.state,
                                            title="AFC Bowden Calibration Failed", fail_message=msg,
                                            gcmd=gcmd)
                        return
                    else: calibrated.append('Bowden_length: {}'.format(afc_bl))

                    self.logger.info("Bowden length calibration Done!")

                finally:
                    cur_lane.restore_drive_stepper(previous_rotation_distance)
                    if set_tool_start_back_to_none:
                        cur_lane.extruder_obj.tool_start = None
                    if snapmaker_tool_selected:
                        self.afc.run_script("AFC_UNSELECT_TOOL", gcmd=gcmd)

            # Calibration for TD-1 bowden length
            if (td1 is not None
                and td1_lane_valid
                and self.afc.td1_present):
                title = "TD-1 Calibration"
                td1_lane = self.afc.lanes[td1]
                if (td1_lane.is_direct_hub()
                    and td1_lane.tool_loaded):
                    msg = f"{td1_lane.name} loaded to toolhead, unload from toolhead before "
                    msg += "trying to calibrate td1_bowden_length."
                    self.afc.error.AFC_error(msg, pause=False, gcmd=gcmd)
                    checked = False
                    return
                if td1_lane.hub_obj.state:
                    msg = f"{td1_lane.hub_obj.name} hub is triggered, make sure hub is clear before trying to calibrate TD-1 bowden length"
                    self.afc.error.AFC_error(msg, pause=False, gcmd=gcmd)
                    fail_cmd = (f"AFC_CALI_FAIL TITLE='{title} Failed' FAIL={td1} DISTANCE=0 "
                               f"msg='{msg}' RESET=0")
                    self.afc.run_script(fail_cmd, gcmd=gcmd)
                    checked = False
                    return

                previous_rotation_distance = td1_lane.reset_drive_stepper()
                try:
                    checked, msg, pos = td1_lane.unit_obj.calibrate_td1(td1_lane, dis, tol,
                                                                        gcmd=gcmd)
                finally:
                    td1_lane.restore_drive_stepper(previous_rotation_distance)
                if not checked:
                    fail_string = f"{td1} failed to calibrate TD-1 bowden length, {msg}"
                    self.afc.error.AFC_error(fail_string, pause=False, gcmd=gcmd)
                    fail_cmd = (f"AFC_CALI_FAIL TITLE='{title} Failed' FAIL={td1} DISTANCE={pos} "
                               f"msg='{fail_string}' RESET=1")
                    self.afc.run_script(fail_cmd, gcmd=gcmd)
                    return
                else:
                    calibrated.append(f"'TD1_Bowden_length: {td1}'")
        finally:
            if checked:
                lanes_calibrated = ', '.join(calibrated)

                msg = ""
                if additional_msg:
                    msg = " ".join(additional_msg)

                self._afc_cali_comp(lanes_calibrated, title, msg, gcmd=gcmd)

    cmd_AFC_HAPPY_P_help = 'Opens prompt after calibration is complete'
    def cmd_AFC_HAPPY_P(self, gcmd):
        """
        This function opens a prompt after calibration is complete, displaying a message to the user that the calibration
        step has been successfully completed.

        Usage: `AFC_HAPPY_P STEP=<step>`

        Examples:
            - `AFC_HAPPY_P STEP='AFC Calibration lane3'` (Shows the completion message for AFC Calibration)

        Args:
            gcmd: The G-code command object containing the parameters for the command.
                Parameters:
                - STEP: Specifies the step that has been completed (e.g., AFC Calibration, Extruder Calibration).

        Returns:
            None
        NO_DOC: True
        """

        step = gcmd.get("STEP", None)

        prompt = AFCprompt(gcmd, self.logger)
        buttons = None
        footer = []
        title = '{} Completed'.format(step)
        text = 'Happy Printing!'
        prompt.create_custom_p(title, text, buttons,
                               False, None, footer)
        self.afc.reactor.pause(self.afc.reactor.monotonic() + 3)
        self.afc.gcode.respond_raw("// action:prompt_end")

    cmd_AFC_CALI_FAIL_help = 'Opens prompt after calibration fails'
    def cmd_AFC_CALI_FAIL(self, gcmd):
        """
        This function opens a prompt after an AFC calibration failure. It informs the user about the failure and provides
        instructions to reset the lane and review the error messages in the console. The user is prompted to take corrective
        action and re-run the calibration.

        Usage: `AFC_CALI_FAIL FAIL=<lane> DISTANCE=<distance>`

        Examples:
            - `AFC_CALI_FAIL FAIL=lane1 DISTANCE=30` (Indicates that the calibration for lane1 failed at a 30mm distance)

        Args:
            gcmd: The G-code command object containing the parameters for the command.
                Parameters:
                - FAIL: Specifies the lane where the calibration failed.
                - DISTANCE: The distance value that caused the failure (optional).
                - RESET: Set to 1 to display reset lane message
                - TITLE: Dynamic title to set in prompt
                - MSG: Dynamic message to display in prompt

        Returns:
            None
        NO_DOC: True
        """

        cali            = gcmd.get("FAIL", None)
        dis             = gcmd.get("DISTANCE", None)
        reset_lane      = bool(gcmd.get_int("RESET", 1))
        title           = gcmd.get("TITLE", "AFC Calibration Failed")
        fail_message    = gcmd.get("MSG", "")
        self._afc_cali_fail(cali, dis, reset_lane, title, fail_message, gcmd=gcmd)

    cmd_AFC_RESET_help = 'Opens prompt to select lane to reset.'
    cmd_AFC_RESET_options = {"DISTANCE": {"default": "30", "type": "float"}}
    def cmd_AFC_RESET(self, gcmd):
        """
        This function opens a prompt allowing the user to select a loaded lane for reset. It displays a list of loaded lanes
        and provides a reset button for each lane. If no lanes are loaded, an informative message is displayed indicating
        that a lane must be loaded to proceed with resetting.

        Usage
        -----
        `AFC_RESET DISTANCE=<distance>`

        Example
        -----
        (Shows the prompt for resetting lanes with a distance value of 30mm)
        ```
        AFC_RESET DISTANCE=30
        ```
        (Shows the prompt for resetting lanes without specifying a distance)
        ```
        AFC_RESET
        ```
        """

        prompt = AFCprompt(gcmd, self.logger)
        dis = gcmd.get("DISTANCE", None)
        buttons = []
        title = 'AFC RESET'
        text = 'Select a loaded lane to reset'

        # Create buttons for each loaded lane
        for index, LANE in enumerate(self.afc.lanes.values()):
            if LANE.raw_load_state:
                button_label = "{}".format(LANE.name)
                if dis is not None:
                    button_command = "AFC_LANE_RESET LANE={} DISTANCE={}".format(LANE.name, dis)
                else:
                    button_command = "AFC_LANE_RESET LANE={}".format(LANE.name)

                button_style = "primary" if index % 2 == 0 else "secondary"
                buttons.append((button_label, button_command, button_style))

        total_buttons = sum(len(group) for group in buttons)
        if total_buttons == 0:
            text = 'No lanes are loaded, a lane must be loaded to be reset'

        prompt.create_custom_p(title, text, buttons,
                        True, None)

    cmd_AFC_LANE_RESET_help = 'reset a loaded lane to hub'
    cmd_AFC_LANE_RESET_options = {"DISTANCE": {"default": "50", "type": "float"},
                                  "LANE": {"default": "lane1", "type": "string"}}
    def cmd_AFC_LANE_RESET(self, gcmd):
        """
        This macro resets a specified lane to the hub position in the AFC system. It checks for various error conditions,
        such as whether the toolhead is loaded or whether the hub is already clear. The function moves the lane back to the
        hub based on the specified or default distances, ensuring the lane's correct state before completing the reset.

        Usage
        -----
        `AFC_LANE_RESET LANE=<lane> DISTANCE=<distance>`

        Example
        -----
        (Resets lane1 to the hub with a move of 50mm)
        ```
        AFC_LANE_RESET LANE=lane1 DISTANCE=50
        ```
        (Resets lane2 to the hub using default settings)
        ```
        AFC_LANE_RESET LANE=lane2
        ```
        """

        prompt = AFCprompt(gcmd, self.logger)
        lane = gcmd.get('LANE', None)
        long_dis = gcmd.get('DISTANCE', 50)

        if not lane:
            prompt.p_end()
            self.afc.error.AFC_error("No lane selected to reset, please provide a lane to reset.",
                                     pause=False, gcmd=gcmd)
            return

        if lane not in self.afc.lanes:
            prompt.p_end()
            self.afc.error.AFC_error("'{}' is not a valid lane".format(lane),
                                     pause=False, gcmd=gcmd)
            return

        if long_dis is not None:
            try:
                long_dis = float(long_dis)
                if long_dis <= 0:
                    raise ValueError("DISTANCE must be a positive number.")
            except (ValueError, TypeError):
                prompt.p_end()
                self.afc.error.AFC_error("DISTANCE must be a valid number.", pause=False, gcmd=gcmd)
                return

        cur_lane: Union[AFCLane, AFCExtruderStepper] = self.afc.lanes[lane]
        CUR_HUB: afc_hub = cur_lane.hub_obj
        short_move = cur_lane.short_move_dis * 2

        if not CUR_HUB.state:
            prompt.p_end()
            self.afc.error.AFC_error(f"Hub is already clear while trying to reset '{lane}'",
                                     pause=False, gcmd=gcmd)
            return

        if (tool_load := self.get_current_lane_obj()) is not None:
            prompt.p_end()
            self.afc.error.AFC_error(
                "Toolhead is loaded with '{}', unload or check sensor before resetting lane".format(
                    tool_load.name),
                pause=False, gcmd=gcmd)
            return

        prompt.p_end()

        # Stepperless units can't be retracted by moving a stepper — the
        # filament lives in the unit, and only its serial protocol can pull it
        # back. The move-to-hub loop below would spin without moving filament
        # and always fail "failed to reset to hub". Delegate to the unit's own
        # reset command (get_lane_reset_command) when present.
        if hasattr(cur_lane.unit_obj, 'get_lane_reset_command'):
            reset_cmd = cur_lane.unit_obj.get_lane_reset_command(cur_lane, long_dis)
            if reset_cmd is not None:
                self.afc.run_script(reset_cmd, gcmd=gcmd)
            else:
                self.logger.info(f"{lane} does not support distance-based reset for its unit type")
            return

        self.afc.gcode.respond_info('Resetting {} to hub'.format(lane))
        pos = 0
        fail_state_msg = "'{}' failed to reset to hub, {} switch became false during reset"

        if long_dis is not None:
            cur_lane.unit_obj.move_to_hub(cur_lane, float(long_dis),
                                          MoveDirection.NEG, self.afc.homing_enabled,
                                          AssistActive.YES, gcmd=gcmd)

        while CUR_HUB.state:
            cur_lane.move(short_move * -1, cur_lane.short_moves_speed, cur_lane.short_moves_accel,
                          True, gcmd=gcmd)
            pos -= short_move

            if not cur_lane.raw_load_state:
                self.afc.error.AFC_error(fail_state_msg.format(cur_lane, "load"),
                                         pause=False, gcmd=gcmd)
                return

            if not cur_lane.prep_state:
                self.afc.error.AFC_error(fail_state_msg.format(cur_lane, "prep"),
                                         pause=False, gcmd=gcmd)
                return

            if abs(pos) >= CUR_HUB.afc_bowden_length:
                self.afc.error.AFC_error("'{}' failed to reset to hub".format(cur_lane),
                                         pause=False, gcmd=gcmd)
                return

        cur_lane.move(CUR_HUB.hub_clear_move_dis * -1, cur_lane.short_moves_speed,
                      cur_lane.short_moves_accel, True, gcmd=gcmd)
        cur_lane.loaded_to_hub = True
        cur_lane.do_enable(False)

        self.afc.gcode.respond_info('{} reset to hub, take necessary action'.format(lane))

    cmd_AFC_GET_TD_ONE_DATA_help = "Display's prompt to easily get TD-1 data for lanes"
    def cmd_AFC_GET_TD_ONE_DATA(self, gcmd):
        """
        This macro displays a prompt to select which lane or all lanes to gather TD-1 data from.

        Calibrating TD-1 bowden length with AFC_CALIBRATION should be ran first before calling this macro.

        Usage
        -----
        `AFC_GET_TD_ONE_DATA`

        Example
        -----
        ```
        AFC_GET_TD_ONE_DATA
        ```
        """
        prompt = AFCprompt(gcmd, self.logger)
        buttons = []
        group_buttons = []
        index = 0
        title = 'Capture TD-1 Data'
        text  = ('Select a loaded lane to capture TD-1 data, or select ALL. ')

        # Create buttons for each lane and group every 4 lanes together
        for lane in self.afc.lanes.values():
            if lane.td1_device_id and lane.load_state:
                button_label = "{}".format(lane)
                button_command = "AFC_GET_TD_ONE_LANE_DATA LANE={}".format(lane)
                button_style = "primary" if index % 2 == 0 else "secondary"
                group_buttons.append((button_label, button_command, button_style))

                # Add group to buttons list after every 4 lanes
                if (index + 1) % 2 == 0 or index == len(self.afc.lanes) - 1:
                    buttons.append(list(group_buttons))
                    group_buttons = []
                index += 1

        if group_buttons:
            buttons.append(list(group_buttons))

        total_buttons = sum(len(group) for group in buttons)
        if total_buttons > 1:
            all_lanes = [('All lanes', 'AFC_GET_TD_ONE_LANE_DATA LANE=all', "default")]
        else:
            all_lanes = None
        if total_buttons == 0:
            text = 'No lanes are loaded, please load before calibration'

        prompt.create_custom_p(title, text, all_lanes,
                               True, buttons, None)

    cmd_AFC_GET_TD_ONE_LANE_DATA_help = "Captures TD-1 for specified LANE"
    def cmd_AFC_GET_TD_ONE_LANE_DATA(self, gcmd):
        """
        This macro gets TD-1 data for the specified lane by moving filament the calibrated TD-1 length.
        Calibrating TD-1 bowden length with AFC_CALIBRATION should be ran first before calling this macro.

        Usage
        -----
        `AFC_GET_TD_ONE_LANE_DATA LANE=<lane>`

        Example
        -----
        ```
        AFC_GET_TD_ONE_LANE_DATA LANE=lane1
        ```

        NO_DOC: True
        """
        prompt = AFCprompt(gcmd, self.logger)
        lane = gcmd.get("LANE")
        lanes_captured = []
        prompt.p_end()
        if lane.lower() == "all":
            self.logger.info("Capturing TD-1 data for all lanes")
            for cur_lane in self.afc.lanes.values():
                if (cur_lane.td1_device_id
                    and cur_lane.load_state
                    and cur_lane.prep_state):
                    success, msg = cur_lane.get_td1_data(gcmd=gcmd)
                    if not success:
                        fail_cmd = (f"AFC_CALI_FAIL TITLE='Get TD-1 data Failed' FAIL={cur_lane} "
                                   f"DISTANCE=0 msg='{msg}' RESET=0")
                        self.afc.run_script(fail_cmd, gcmd=gcmd)
                        return

            lanes_captured = "'TD-1 Data captured for all lanes'"
        else:
            if lane in self.afc.lanes:
                self.logger.info(f"Capturing TD-1 data for {lane}")
                cur_lane = self.afc.lanes[lane]
                success, msg = cur_lane.get_td1_data(gcmd=gcmd)
                if not success:
                    msg = msg.replace("\n", " ")
                    fail_cmd = (f"AFC_CALI_FAIL TITLE='Get TD-1 data Failed' FAIL={cur_lane} "
                               f"DISTANCE=0 msg='{msg}' RESET=0")
                    self.afc.run_script(fail_cmd, gcmd=gcmd)
                    return
                lanes_captured = f"'TD-1 Data captured for {cur_lane.name}'"
            else:
                fail_message = f"'{lane} not valid lane, cannot capture TD-1 data'"
                self.afc.error.AFC_error(fail_message, pause=False, gcmd=gcmd)
                fail_cmd = (f"AFC_CALI_FAIL TITLE='Get TD-1 data Completed' FAIL={lane} "
                           f"msg='{fail_message}' RESET=0")
                self.afc.run_script(fail_cmd, gcmd=gcmd)
                return
        self.afc.run_script('AFC_HAPPY_P STEP={}'.format(lanes_captured), gcmd=gcmd)

    cmd_AFC_LOG_help = "Write a message to AFC.log"
    cmd_AFC_LOG_options = {
        "MSG": {"type": "string", "default": ""},
        "LEVEL": {"type": "string", "default": "info"}
    }
    def cmd_AFC_LOG(self, gcmd: GCodeCommand) -> None:
        """
        Writes a message to AFC.log so gcode macros can leave a trail. `info` also shows in the
        console, `debug` only goes to the log.

        `MSG` - message to log

        `LEVEL` - `info` or `debug`, defaults to `info`

        Usage
        -----
        `AFC_LOG MSG=<message> LEVEL=<info or debug>`

        Example
        -----
        ```
        AFC_LOG MSG="Tool docked" LEVEL=debug
        ```
        """
        message = gcmd.get("MSG", "")
        level = gcmd.get("LEVEL", "info").lower()
        if level == "info":
            self.logger.info(message)
        elif level == "debug":
            self.logger.debug(message, only_debug=True)
        else:
            error_str = f"LEVEL must be info or debug, got {level}"
            raise gcmd.error(error_str)

    cmd_AFC_RESET_TD1_help = "Sends reboot command to specified TD-1 device"
    def cmd_AFC_RESET_TD1(self, gcmd):
        """
        This macro calls moonrakers api endpoint to reset specified TD-1 device by supplied serial number.

        Usage
        -----
        `AFC_RESET_TD1 SERIAL=<serial_number>`

        Example
        -----
        ```
        AFC_RESET_TD1 SERIAL=E6625877D318C430
        ```
        """
        serial_number = gcmd.get("SERIAL")
        timeout_count = 0

        self.logger.info(f"Sending reboot command to TD-1 serial: {serial_number}")
        status = self.afc.moonraker.reboot_td1(serial_number)
        if "status" in status:
            if status['status'] == "ok":
                self.logger.info("Waiting up to 30 seconds for device to reboot")
                while True:
                    data = self.afc.moonraker.get_td1_data()
                    if data is not None and serial_number in data:
                        error = data[serial_number].get("error")
                        if error is not None:
                            self.logger.error(f"Error still not fixed\nReported error: {data[serial_number]['error']}")
                            break
                        else:
                            self.logger.info(f"TD-1 serial:{serial_number} rebooted successfully without error")
                            break
                    elif timeout_count > 30:
                        self.logger.error("Timeout occurred when trying to verify TD-1 rebooted successfully")
                        break
                    timeout_count+= 1
                    self.afc.toolhead.dwell(1)
            elif status['status'] == "key_error":
                self.logger.error("An incorrect serial number was provided")
        else:
            self.logger.error("An error occurred when trying to send reboot command")

    cmd_SET_BOWDEN_LENGTH_help = "Helper to dynamically set length of bowden between hub and toolhead. Pass in HUB if using multiple box turtles"
    def cmd_SET_BOWDEN_LENGTH(self, gcmd):
        """
        This function adjusts the length of the Bowden tube between the hub and the toolhead.
        It retrieves the hub specified by the 'HUB' parameter and the length adjustment specified
        by the 'LENGTH' parameter. UNLOAD_LENGTH adjusts unload Bowden length. If the hub is not specified
        and a lane is currently loaded, it uses the hub of the current lane. To reset length back to config
        value, pass in `reset` for each length to reset to value in config file. Adding +/- in front of the
        length will increase/decrease bowden length by that amount.

        Usage
        -----
        `SET_BOWDEN_LENGTH HUB=<hub> LENGTH=<length> UNLOAD_LENGTH=<length>`

        Example
        -----
        ```
        SET_BOWDEN_LENGTH HUB=Turtle_1 LENGTH=+100 UNLOAD_LENGTH=-100
        ```

        Args:
        """
        hub           = gcmd.get("HUB", None )
        length_param  = gcmd.get('LENGTH', None)
        unload_length = gcmd.get('UNLOAD_LENGTH', None)

        # If hub is not passed in try and get hub if a lane is currently loaded
        if hub is None and self.afc.current is not None:
            cur_lane = self.afc.lanes[self.current]
            hub     = cur_lane.hub_obj.name
        elif hub is None and self.current is None:
            self.logger.info("A lane is not loaded please specify hub to adjust bowden length")
            return

        CUR_HUB                 = self.afc.hubs[hub]
        cur_bowden_len          = CUR_HUB.afc_bowden_length
        cur_unload_bowden_len   = CUR_HUB.afc_unload_bowden_length

        if length_param is not None:
            CUR_HUB.afc_bowden_length = self._calc_length(CUR_HUB.config_bowden_length, cur_bowden_len, length_param)

        if unload_length is not None:
            CUR_HUB.afc_unload_bowden_length = self._calc_length(CUR_HUB.config_unload_bowden_length, cur_unload_bowden_len, unload_length)

        msg =  '// Hub : {}\n'.format( hub )
        msg += '// afc_bowden_length:\n'
        msg += '//   Config Bowden Length:   {}\n'.format(CUR_HUB.config_bowden_length)
        msg += '//   Previous Bowden Length: {}\n'.format(cur_bowden_len)
        msg += '//   New Bowden Length:      {}\n'.format(CUR_HUB.afc_bowden_length)
        msg += '// afc_unload_bowden_length:\n'
        msg += '//   Config Bowden Length:   {}\n'.format(CUR_HUB.config_unload_bowden_length)
        msg += '//   Previous Bowden Length: {}\n'.format(cur_unload_bowden_len)
        msg += '//   New Bowden Length:      {}\n'.format(CUR_HUB.afc_unload_bowden_length)
        msg += '\n// TO SAVE BOWDEN LENGTH afc_bowden_length MUST BE UPDATED IN AFC_Turtle_(n).cfg for each AFC_hub if there are multiple'
        self.logger.raw(msg)

    cmd_HUB_CUT_TEST_help = "Test the cutting sequence of the hub cutter, expects LANE=laneN"
    def cmd_HUB_CUT_TEST(self, gcmd):
        """
        This function tests the cutting sequence of the hub cutter for a specified lane.
        It retrieves the lane specified by the 'LANE' parameter, performs the hub cut,
        and responds with the status of the operation.

        Usage
        -----
        `HUB_CUT_TEST LANE=<lane>`

        Example
        -----
        ```
        HUB_CUT_TEST LANE=lane1
        ```
        """
        lane = gcmd.get('LANE', None)
        self.logger.info('Testing Hub Cut on Lane: {}'.format(lane))
        if lane not in self.afc.lanes:
            self.logger.info('{} Unknown'.format(lane))
            return
        cur_lane = self.afc.lanes[lane]
        CUR_HUB = cur_lane.hub_obj
        CUR_HUB.hub_cut(cur_lane, gcmd=gcmd)
        self.logger.info('Hub cut Done!')

    cmd_TEST_help = "Test Assist Motors, spins spoolers like rewinding spool"
    def cmd_TEST(self, gcmd):
        """
        This function tests the assist motors of a specified lane at various speeds.
        Spins the spoolers in reverse like trying to rewind the spool.<br>
        It performs the following steps:<br>
        1. Retrieves the lane specified by the 'LANE' parameter.<br>
        2. Tests the assist motor at full speed, 50%, 30%, and 10% speeds.<br>
        3. Reports the status of each test step.<br>

        Usage
        -----
        `TEST LANE=<lane>`

        Example
        -----
        ```
        TEST LANE=lane1
        ```
        """
        lane = gcmd.get('LANE', None)
        if lane is None:
            self.afc.error.AFC_error('Must select LANE', False, gcmd=gcmd)
            return

        if lane not in self.afc.lanes:
            self.logger.info('{} Unknown'.format(lane))
            return

        cur_lane = self.afc.lanes[lane]
        if cur_lane.espooler.afc_motor_rwd is None:
            message = "afc_motor_rwd is not defined in config for {}, cannot perform test.\n".format(lane)
            message += "If your unit does not have spooler motors then you can ignore this message.\n"
            message += "If your unit has spooler motors please verify your config is setup properly"
            self.logger.info(message)
            return

        self.logger.info('Testing at full speed')
        cur_lane.espooler.assist(-1)
        self.afc.reactor.pause(self.afc.reactor.monotonic() + 1)
        if cur_lane.espooler.afc_motor_rwd.is_pwm:
            self.logger.info('Testing at 50 percent speed')
            cur_lane.espooler.assist(-.5)
            self.afc.reactor.pause(self.afc.reactor.monotonic() + 1)
            self.logger.info('Testing at 30 percent speed')
            cur_lane.espooler.assist(-.3)
            self.afc.reactor.pause(self.afc.reactor.monotonic() + 1)
            self.logger.info('Testing at 10 percent speed')
            cur_lane.espooler.assist(-.1)
            self.afc.reactor.pause(self.afc.reactor.monotonic() + 1)
        self.logger.info('Test routine complete')
        cur_lane.espooler.assist(0)

class afcDeltaTime:
    def __init__(self, afc):
        self.logger = afc.logger
        self.start_time = None
        self.last_time  = None
        self.delta_time = 0

    def set_start_time(self):
        self.major_delta_time = self.last_time = self.start_time = datetime.now()

    def log_with_time(self, msg, debug=True):
        try:
            curr_time = datetime.now()
            self.delta_time = (curr_time - self.last_time ).total_seconds()
            total_time = (curr_time - self.start_time).total_seconds()
            msg = "{} (Δt:{:.3f}s, t:{:.3f})".format( msg, self.delta_time, total_time )
            if debug:
                self.logger.debug( msg )
            else:
                self.logger.info( msg )
            self.last_time = curr_time
        except Exception as e:
            self.logger.debug("Error in log_with_time function {}".format(e))

    def log_major_delta(self, msg, debug=True):
        self.delta_time = 0
        try:
            curr_time = datetime.now()
            self.delta_time = (curr_time - self.major_delta_time ).total_seconds()
            msg = "{} t:{:.3f}".format( msg, self.delta_time )
            self.logger.info( msg )
            self.major_delta_time = curr_time
        except Exception as e:
            self.logger.debug("Error in log_major_delta function {}".format(e))

        return self.delta_time

    def log_total_time(self, msg):
        total_time = 0
        try:
            total_time = (datetime.now() - self.start_time).total_seconds()
            msg = "{} t:{:.3f}".format( msg, total_time )

            self.logger.info( msg )
        except Exception as e:
            self.logger.debug("Error in log_total_time function {}".format(e))

        return total_time
