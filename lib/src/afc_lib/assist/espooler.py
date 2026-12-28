# Armored Turtle Automated Filament Changer
#
# Copyright (C) 2024-2026 Armored Turtle
#
# This file may be distributed under the terms of the GNU GPLv3 license.

# ensure compatibility with python 3.8
from __future__ import annotations

import traceback

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from extras.AFC import afc

from configfile import error
try: from afc_lib.utils import ERROR_STR
except: raise error("Error when trying to import afc_lib.utils.ERROR_STR\n{trace}".format(
                    trace=traceback.format_exc()))

try: from afc_lib.assist.motor import AFCassistMotor, PIN_MIN_TIME
except: raise error(
    ERROR_STR.format(import_lib="afc_lib.assist.motor", trace=traceback.format_exc()))

try: from afc_lib.assist.espooler_values import Espooler_values
except: raise error(
    ERROR_STR.format(import_lib="afc_lib.assist.espooler_values", trace=traceback.format_exc()))

try: from afc_lib.stats.espooler_stats import AFCEspoolerStats, EspoolerDir
except: raise error(
    ERROR_STR.format(import_lib="afc_lib.stats.espooler_stats", trace=traceback.format_exc()))

class Espooler:
    """
    This class is used to drive espooler for a lane when loading/unloading and has print forward assist logic.

    Parameters
    ----------------
    name: string
        Lane name of espooler
    config : object
        Configuration object containing settings

    """
    def __init__(self, name, config):
        self.name                   = name
        self.printer                = config.get_printer()
        self.afc: afc               = self.printer.load_object(config, "AFC")
        self.logger                 = self.afc.logger
        self.reactor                = self.printer.get_reactor()
        self.callback_timer         = self.reactor.register_timer( self.timer_callback )    # Defaults to never trigger
        self.stats_timer            = self.reactor.register_timer( self.timer_stats_callback )
        self.lane_obj               = None
        self.mcu                    = self.printer.lookup_object('mcu')

        self.afc_motor_rwd          = config.get("afc_motor_rwd", None)                     # Reverse pin on MCU for spoolers
        self.afc_motor_fwd          = config.get("afc_motor_fwd", None)                     # Forwards pin on MCU for spoolers
        self.afc_motor_enb          = config.get("afc_motor_enb", None)                     # Enable pin on MCU for spoolers

        # Forward multiplier to apply to rpm
        self.rwd_speed_multi        = config.getfloat("rwd_speed_multiplier",   0.5)
        # Reverse multiplier to apply to rpm
        self.fwd_speed_multi        = config.getfloat("fwd_speed_multiplier",   0.5)
        # Time to wait between breaking n20 motors(nSleep/FWD/RWD all 1) and then releasing the break to allow coasting. Setting value here overrides values set in unit(AFC_BoxTurtle/NightOwl/etc) section
        self.n20_break_delay_time   = config.getfloat("n20_break_delay_time",   None)
        # Number of seconds to wait before checking filament movement for espooler assist. Setting value here overrides values set in unit(AFC_BoxTurtle/NightOwl/etc) section
        self.timer_delay            = config.getfloat("timer_delay",            None)
        # Setting to True enables espooler assist while printing. Setting value here overrides values set in unit(AFC_BoxTurtle/NightOwl/etc) section
        self.enable_assist          = config.getboolean("enable_assist",        None)
        # Weight spool has to be below to activate print assist
        self.enable_assist_weight   = config.getfloat("enable_assist_weight",   None)
        # Turns on/off debug messages to console. Setting value here overrides values set in unit(AFC_BoxTurtle/NightOwl/etc) section
        self.debug                  = config.getboolean("debug",                None)
        # Setting to True enables full speed espoolers for kick_start_time amount. Setting value here overrides values set in unit(AFC_BoxTurtle/NightOwl/etc) section
        self.enable_kick_start      = config.getboolean("enable_kick_start",    None)

        self.past_extruder_position = -1

        self.espooler_values: Espooler_values = Espooler_values(config)
        self.stats                  = None

        self.function = self.printer.load_object(config, 'AFC_functions')
        self.show_macros = self.afc.show_macros

        if self.afc_motor_rwd is not None:
            self.afc_motor_rwd = AFCassistMotor(config, "rwd")
        if self.afc_motor_fwd is not None:
            self.afc_motor_fwd = AFCassistMotor(config, "fwd")
            # Only register macros if forward pin is defined
            self.afc.gcode.register_mux_command("SET_ESPOOLER_VALUES"       , "LANE", self.name, self.cmd_SET_ESPOOLER_VALUES,      desc=self.cmd_SET_ESPOOLER_VALUES_help)
            self.afc.gcode.register_mux_command("TEST_ESPOOLER_ASSIST"      , "LANE", self.name, self.cmd_TEST_ESPOOLER_ASSIST,     desc=self.cmd_TEST_ESPOOLER_ASSIST_help)
            self.afc.gcode.register_mux_command("ENABLE_ESPOOLER_ASSIST"    , "LANE", self.name, self.cmd_ENABLE_ESPOOLER_ASSIST,   desc=self.cmd_ENABLE_ESPOOLER_ASSIST_help)
            self.afc.gcode.register_mux_command("DISABLE_ESPOOLER_ASSIST"   , "LANE", self.name, self.cmd_DISABLE_ESPOOLER_ASSIST,  desc=self.cmd_DISABLE_ESPOOLER_ASSIST_help)
        if self.afc_motor_enb is not None:
            self.afc_motor_enb = AFCassistMotor(config, "enb")

        # Only register macro if fwd or rwd pins are defined
        if self.afc_motor_fwd is not None or self.afc_motor_rwd is not None:
            self.function.register_mux_command(self.show_macros, 'AFC_RESET_MOTOR_TIME', 'LANE', self.name,
                                               self.cmd_AFC_RESET_MOTOR_TIME, self.cmd_AFC_RESET_MOTOR_TIME_help,
                                               self.cmd_AFC_RESET_MOTOR_TIME_options)


    def handle_ready(self):
        """
        Ready callback to check and either RWD of FWD pins are defined, if they are starts
        timer_stats_callback timer.
        """
        if self.afc_motor_fwd is not None or self.afc_motor_rwd is not None:
            self.reactor.update_timer( self.stats_timer, self.reactor.monotonic() + 30 )
        else:
            self.logger.debug(f"Not starting timer for {self.name}")

    def handle_connect(self, lane_obj):
        """
        Should only be called during handle_connect callback to update values from unit. If values are not set per
        lane this function will update values from their unit.
        """
        self.espooler_values.handle_connect(lane_obj)
        self.stats      = AFCEspoolerStats(self.name, self)
        self.lane_obj   = lane_obj

        if self.n20_break_delay_time    is None: self.n20_break_delay_time  = lane_obj.unit_obj.n20_break_delay_time
        if self.timer_delay             is None: self.timer_delay           = lane_obj.unit_obj.timer_delay
        if self.enable_assist           is None: self.enable_assist         = lane_obj.unit_obj.enable_assist
        if self.enable_assist_weight    is None: self.enable_assist_weight  = lane_obj.unit_obj.enable_assist_weight
        if self.debug                   is None: self.debug                 = lane_obj.unit_obj.debug
        if self.enable_kick_start       is None: self.enable_kick_start     = lane_obj.unit_obj.enable_kick_start

    def handle_moonraker_connect(self):
        """
        Function that should be called at the beginning of PREP so that moonraker has
        enough time to start before AFC tries to connect. This fixes a race condition that can
        happen between klipper and moonraker when first starting up.
        """
        self.stats.handle_moonraker_stats()

    def timer_stats_callback(self, eventtime):
        """
        Callback function that runs every 30 seconds that checks and see if espooler
        active time values need to be sent to moonraker. This function will not
        send data to moonraker if printer is currently in a print and printing
        """
        if not self.afc.function.is_printing(True):
            self.stats.update_database()

        return self.reactor.monotonic() + 30

    def timer_callback(self, eventtime):
        """
        Callback function that checks to see how far filament moved since last check. If filament has moved more than delta_movement
        espooler is activated.

        :param eventtime: Reactor time when callback was called
        :return float   : Time when to call the callback again
        """
        if self.enable_assist and self.afc.function.in_print() and not self.afc.function.is_paused() and not self.afc.in_toolchange:
            extruder_pos = self.afc.function.get_extruder_pos( eventtime, self.past_extruder_position )
            delta_length = extruder_pos - self.past_extruder_position

            if -1 == self.past_extruder_position:
                self.past_extruder_position = extruder_pos

            elif delta_length > self.espooler_values.delta_movement:
                self.past_extruder_position = extruder_pos
                self.do_assist_move(self._get_print_time(eventtime))

            if self.debug:
                self.logger.info(f"Timer Callback {eventtime:0.03f} e:{extruder_pos:0.03f} d:{delta_length:0.03f} p:{self.past_extruder_position:0.03f}")

        return self.reactor.monotonic() + self.timer_delay

    def _get_print_time(self, systime=None):
        """
        Helper function to convert reactor time into print_time.

        :param systime: System/reactor time. If None, current monotonic time is used.
        :return float: Calculated print_time
        """
        now = self.reactor.monotonic()
        target_time = systime if systime is not None else now

        # Must be at least PIN_MIN_TIME in the future. Otherwise, the command might be scheduled too late,
        # causing Klipper to error out because it missed a deadline.
        return self.mcu.estimated_print_time(max(target_time, now + PIN_MIN_TIME))

    def _kick_start(self, print_time, reverse=False):
        """
        Helper function to perform a kick start to help with spool movement

        :param print_time: the time at which to perform the moves
        :param reverse: When set to True, moves espooler in reverse direction
        :return float: Print time with kick_start_time offset
        """
        if reverse:
            self.move_reverse(print_time, 1)
        else:
            self.move_forwards(print_time, 1)
        print_time += self.espooler_values.kick_start_time

        return print_time

    def set_enable_pin(self, print_time, value):
        """
        Helper function to set enable pin if its defined

        :param print_time: This value should be a float and is a time when to set the pin
        :param value: This value should be either 0 to disable or 1 to enable pin
        """
        if self.afc_motor_enb is not None:
            self.afc_motor_enb._set_pin( print_time, value)
            # Setting start/end time based on enable pin

        if value == 0:
            self.stats.end_time = print_time
        else:
            self.stats.start_time = print_time

    def do_assist_move(self, print_time=None):
        """
        Helper function to perform assist move while printing

        :param print_time: Pre-computed print_time for scheduling assist pins
        """

        if self.afc_motor_fwd is None:
            return

        time = print_time = print_time if print_time is not None else self._get_print_time()
        if self.lane_obj.weight < self.enable_assist_weight:
            print_time = self._kick_start(print_time)

            self.move_forwards( print_time, 1 )
            self.espooler_values.cruise_time=self.espooler_values.calculate_cruise_time(self.lane_obj.weight)
            print_time += self.espooler_values.cruise_time

            self.afc_motor_fwd._set_pin( print_time, 0)
            self.set_enable_pin( print_time, 0)

        if self.debug:
            self.logger.debug( (f"Cruise time: {self.espooler_values.cruise_time:0.03f} "
                                f"{time:0.03f} {print_time:0.03f}, "
                                f"Weight: {self.lane_obj.weight}, Enable weight: {self.enable_assist_weight}") )

    def move_forwards(self, print_time, value):
        """
        Helper function to set PWM value to forward pin

        :param print_time: This value should be a float and is a time when to set the pin
        :param value: This value should be a float between 0.0 and 1.0
        """
        self.stats.direction = EspoolerDir.FWD
        self.set_enable_pin(print_time, 1)
        self.afc_motor_fwd._set_pin(print_time, value)

    def move_reverse(self, print_time, value):
        """
        Helper function to set PWM value to reverse pin

        :param print_time: This value should be a float and is a time when to set the pin
        :param value: This value should be a float between 0.0 and 1.0
        """
        self.stats.direction = EspoolerDir.RWD
        self.set_enable_pin(print_time, 1)
        self.afc_motor_rwd._set_pin(print_time, value)

    def assist(self, value: float):
        """
        This function is for setting espooler FWD/RWD/EN signals. FWD/RWD is dependent on the value that is
        passed in.  < 0 for RWD, > 0 for FWD and 0 for disable

        :param value: Direction and PWM value to set espooler pins. < 0 RWD, > 0 FWD and 0 disable and enable espooler braking
        """
        reverse = False
        print_time = self._get_print_time()
        # Return if both pins are not defined
        if (self.afc_motor_rwd is None
            and self.afc_motor_fwd is None):
            return

        if value < 0:
            if self.afc_motor_rwd is None:
                return
            value *= -1
            assist_motor=self.afc_motor_rwd
            reverse = True
            self.stats.direction = EspoolerDir.RWD
            self.stats.start_time  = print_time
        elif value > 0:
            if self.afc_motor_fwd is None:
                return
            self.stats.direction = EspoolerDir.FWD
            self.stats.start_time = print_time
            assist_motor=self.afc_motor_fwd
        else:
            self.break_espooler()
            self.stats.end_time = print_time
            return

        value /= assist_motor.scale
        if (not assist_motor.is_pwm
            and value not in [0., 1.]):
            if value > 0: value = 1
        if self.afc_motor_enb is not None:
            enable = 1 if value != 0 else 0

            self.afc_motor_enb._set_pin(print_time, enable)

        if self.enable_kick_start:
            print_time = self._kick_start(print_time, reverse)
        assist_motor._set_pin(print_time, value)

    def break_espooler(self):
        """
        Helper function to "brake" n20 motors to hopefully help with keeping down back-feeding into MCU board
        """
        print_time = self._get_print_time()

        if (self.afc_motor_fwd is not None
            and self.afc_motor_rwd is not None
            and self.afc_motor_enb is not None):
            self.afc_motor_rwd._set_pin(print_time, 1)
            self.set_enable_pin(print_time, 1)
            self.afc_motor_fwd._set_pin(print_time, 1)

            # Forward predict delay time instead of adding reactor pause in code
            print_time += self.n20_break_delay_time

            self.set_enable_pin(print_time, 0)
        elif self.afc_motor_enb is not None:
            self.set_enable_pin(print_time, 0)

        if self.afc_motor_rwd is not None:
            self.afc_motor_rwd._set_pin(print_time, 0)
        if self.afc_motor_fwd is not None:
            self.afc_motor_fwd._set_pin(print_time, 0)

    def enable_timer(self):
        """
        Enables espooler timer if enable_assist variable is True. This should be called after loading a lane
        into toolhead.
        """

        # Checking to see if forward pin is defined, return if it's not defined
        if self.afc_motor_fwd is None: return

        self.past_extruder_position = -1
        if self.enable_assist:
            if self.debug: self.logger.info(f"{self.name} espooler timer enabled")
            self.reactor.update_timer( self.callback_timer, self.reactor.monotonic() + self.timer_delay )

    def disable_timer(self):
        """
        Disables callback function for moving espooler. This should be called before unload a lane.
        """

        # Checking to see if forward pin is defined, return if it's not defined
        if self.afc_motor_fwd is None: return

        self.past_extruder_position = -1
        self.reactor.update_timer( self.callback_timer, self.reactor.NEVER)

    def get_spooler_stats(self, short=False):
        """
        Returns N20 active time in a format for printing to console. Only returns
        forwards and reverse if pins are defined.

        :param short: Set to True to return string for printing to console in shorter format
        :return: String for reverse or forwards active time for espoolers
        """
        ret_str = "N20 active time:"

        if self.afc_motor_fwd is None and self.afc_motor_rwd is None:
            ret_str = ""

        if self.afc_motor_fwd is not None:
            if short:
                ret_str += " fwd:"
                ret_str = f"{ret_str:{' '}>32}{self.stats.n20_runtime_fwd:>8}  "
                if self.afc_motor_rwd is not None:
                    ret_str += "|\n"
            else:
                ret_str += f" fwd:{self.stats.n20_runtime_fwd:>8}"

        if self.afc_motor_rwd is not None:
            if short:
                if self.afc_motor_fwd is None:
                    ret_str += " rwd:"
                    ret_str = f"{ret_str:{' '}>32}{self.stats.n20_runtime_rwd:>8}  "
                else:
                    ret_str += "|" + f"{'rwd:':{' '}>32}{self.stats.n20_runtime_rwd:>8}  "
            else:
                if self.afc_motor_fwd is None:
                    # Pad out the " fwd:########" slot that's skipped here so
                    # "rwd:" lands in the same column it would if fwd were
                    # also present.
                    ret_str += f"{'':{' '}>13}"
                ret_str += f" rwd:{self.stats.n20_runtime_rwd:>8}"

        return ret_str

    ### MACROS ###
    cmd_TEST_ESPOOLER_ASSIST_help="Test espooler print assist for a specified lane"
    def cmd_TEST_ESPOOLER_ASSIST(self, gcmd):
        """
        Macro call to test espooler print assist to see how current values work

        USAGE
        -----
        `TEST_ESPOOLER_ASSIST LANE=<lane_name>`

        Example
        -----
        ```
        TEST_ESPOOLER_ASSIST LANE=lane1
        ```
        """
        self.do_assist_move(self._get_print_time())

    cmd_ENABLE_ESPOOLER_ASSIST_help="Enabled espooler print assist for a specified lane, this can be used while printing"
    def cmd_ENABLE_ESPOOLER_ASSIST(self, gcmd):
        """
        Macro call to enable espooler print assist

        USAGE
        -----
        `ENABLE_ESPOOLER_ASSIST LANE=<lane_name>`

        Example
        -----
        ```
        ENABLE_ESPOOLER_ASSIST LANE=lane1
        ```
        """

        self.enable_assist = True
        if self.afc.function.get_current_lane() == self.name:
            self.enable_timer()
            self.logger.info(f"Espooler assist enabled for {self.name}")
        else:
            self.logger.info(f"{self.name} currently not loaded only enabling assist, not enabling timer")

    cmd_DISABLE_ESPOOLER_ASSIST_help="Disables espooler print assist for a specified lane, this can be used while printing"
    def cmd_DISABLE_ESPOOLER_ASSIST(self, gcmd):
        """
        Macro call to disable espooler print assist

        USAGE
        -----
        `DISABLE_ESPOOLER_ASSIST LANE=<lane_name>`

        Example
        -----
        ```
        DISABLE_ESPOOLER_ASSIST LANE=lane1
        ```
        """
        self.disable_timer()
        self.enable_assist = False
        self.logger.info(f"Espooler assist disabled for {self.name}")

    cmd_SET_ESPOOLER_VALUES_help="Macro for setting/updating espooler values without having to restart klipper."
    def cmd_SET_ESPOOLER_VALUES( self, gcmd ):
        """
        Macro to allow updating espooler print assist values. If optional value is not passed, current values will be used.

        Optional Values
        ----
        BREAK_DELAY - Time in seconds to wait between breaking n20 motors(nSleep/FWD/RWD all 1) and then releasing the break to allow coasting.<br>
        KICK_START_TIME - Time in seconds to enable spooler at full speed to help with getting the spool to spin<br>
        SPOOL_OUTER_DIAMETER - Current spools outer diameter<br>
        SPOOL_INNER_DIAMETER - Current spools inner diameter<br>
        FULL_WEIGHT - Weight of filament on new spool<br>
        SPOOL_RATIO - Gear ratio of spooler printed drivetrain<br>
        MAX_MOTOR_RPM - Max RPM of spooler motor<br>
        ESPOOL_ROT_DIST - Rotation distance estimation of espooler wheels<br>
        DELTA_MOVEMENT - Delta amount in mm to move from last assist to trigger another assist move<br>
        SPOOLRATE - Scaling factor for the following variables: kick_start_time, spool_outer_diameter, delta_movement<br>
        TIMER_DELAY - Number of seconds to wait before checking filament movement for espooler assist<br>
        ASSIST_WEIGHT - Weight spool has to be below to activate print assist<br>
        ENABLE_ASSIST - Setting to 1 enables espooler assist while printing<br>
        DEBUG - Turns on/off debug messages to console, set to 1 to enable<br>
        ENABLE_KICK_START - Setting to 1 enables full speed espoolers for kick_start_time amount

        USAGE
        -----
        `SET_ESPOOLER_VALUES LANE=<lane_name> DEBUG=<1/0> ENABLE_ASSIST=<1/0> ...(other optional values)`

        Example
        -----
        ```
        SET_ESPOOLER_VALUES LANE=lane1 DEBUG=1 ENABLE_ASSIST=1
        ```
        """
        self.n20_break_delay_time                   = self.function.gcode_get_value(gcmd, "get_float", self.n20_break_delay_time,
                                                                                    "BREAK_DELAY", self.lane_obj.fullname, "n20_break_delay_time")
        self.espooler_values.kick_start_time        = self.function.gcode_get_value(gcmd, "get_float", self.espooler_values.kick_start_time,
                                                                                    "KICK_START_TIME", self.lane_obj.fullname)
        self.espooler_values.spool_outer_diameter   = self.function.gcode_get_value(gcmd, "get_float", self.espooler_values.spool_outer_diameter,
                                                                                    "SPOOL_OUTER_DIAMETER", self.lane_obj.fullname)
        self.espooler_values.spool_inner_diameter   = self.function.gcode_get_value(gcmd, "get_float", self.espooler_values.spool_inner_diameter,
                                                                                    "SPOOL_INNER_DIAMETER", self.lane_obj.fullname)
        self.espooler_values.full_weight            = self.function.gcode_get_value(gcmd, "get_float", self.espooler_values.full_weight,
                                                                                    "FULL_WEIGHT", self.lane_obj.fullname)
        self.espooler_values.spool_ratio            = self.function.gcode_get_value(gcmd, "get_float", self.espooler_values.spool_ratio,
                                                                                    "SPOOL_RATIO", self.lane_obj.fullname)
        self.espooler_values.max_motor_rpm          = self.function.gcode_get_value(gcmd, "get_float", self.espooler_values.max_motor_rpm,
                                                                                    "MAX_MOTOR_RPM", self.lane_obj.fullname)
        self.espooler_values.espool_rot_dist        = self.function.gcode_get_value(gcmd, "get_float", self.espooler_values.espool_rot_dist,
                                                                                    "ESPOOL_ROT_DIST", self.lane_obj.fullname)
        self.espooler_values.delta_movement         = self.function.gcode_get_value(gcmd, "get_float", self.espooler_values.delta_movement,
                                                                                    "DELTA_MOVEMENT", self.lane_obj.fullname)
        self.espooler_values.scaling                = self.function.gcode_get_value(gcmd, "get_float", self.espooler_values.scaling,
                                                                                    "SPOOLRATE", self.lane_obj.fullname)
        self.timer_delay                            = self.function.gcode_get_value(gcmd, "get_float", self.timer_delay,
                                                                                    "TIMER_DELAY", self.lane_obj.fullname)
        self.enable_assist_weight                   = self.function.gcode_get_value(gcmd, "get_float", self.enable_assist_weight,
                                                                                    "ASSIST_WEIGHT", self.lane_obj.fullname, "enable_assist_weight")
        self.enable_assist                          = self.function.gcode_get_value(gcmd, "get_int", self.enable_assist,
                                                                                    "ENABLE_ASSIST", self.lane_obj.fullname, cast_to_bool=True)
        self.debug                                  = self.function.gcode_get_value(gcmd, "get_int", self.debug,
                                                                                    "DEBUG", self.lane_obj.fullname, cast_to_bool=True)
        self.enable_kick_start                      = self.function.gcode_get_value(gcmd, "get_int", self.enable_kick_start,
                                                                                    "ENABLE_KICK_START", self.lane_obj.fullname, cast_to_bool=True)

        # update cruise time with new values
        self.espooler_values.cruise_time = self.espooler_values.calculate_cruise_time(self.espooler_values.full_weight)

    cmd_AFC_RESET_MOTOR_TIME_help = "Resets N20 active time, useful for resetting time for N20 if one was replaced in a lane"
    cmd_AFC_RESET_MOTOR_TIME_options = {"LANE": {"type": "string", "default": "lane1"}}
    def cmd_AFC_RESET_MOTOR_TIME(self, gcmd):
        """
        This macro handles resetting N20 fwd/rwd active time for specified lane. Useful to reset time if N20
        is replaced with a new motor.

        Usage
        -----
        `AFC_RESET_MOTOR_TIME LANE=<lane_name>`

        Example
        -----
        ```
        AFC_RESET_MOTOR_TIME LANE=lane1
        ```
        """
        self.stats.reset_runtimes()
        self.logger.info(f"N20 active time has been reset for {self.name}")
