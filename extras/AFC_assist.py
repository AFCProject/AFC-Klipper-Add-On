# Armored Turtle Automated Filament Changer
#
# Copyright (C) 2024-2026 Armored Turtle
#
# This file may be distributed under the terms of the GNU GPLv3 license.

# ensure compatibility with python 3.8
from __future__ import annotations

import math
import traceback

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from extras.AFC import afc

from configfile import error
try: from afc_lib.utils import ERROR_STR
except: raise error("Error when trying to import afc_lib.utils.ERROR_STR\n{trace}".format(
                    trace=traceback.format_exc()))

try: from afc_lib.stats import AFCStats_var
except: raise error(ERROR_STR.format(import_lib="afc_lib.stats", trace=traceback.format_exc()))

#respooler
PIN_MIN_TIME = 0.100
RESEND_HOST_TIME = 0.300 + PIN_MIN_TIME
MAX_SCHEDULE_TIME = 5.0
RPM_TO_RPS = 60

class AFCassistMotor:
    def __init__(self, config, type):
        self.printer = config.get_printer()
        ppins = self.printer.load_object(config, "pins")
        # Determine pin type
        self.is_pwm = config.getboolean("pwm", False)
        if self.is_pwm and type != "enb":
            self.mcu_pin = ppins.setup_pin("pwm", config.get("afc_motor_{}".format(type)))
            cycle_time = config.getfloat("cycle_time", 0.100, above=0.,
                                         maxval=MAX_SCHEDULE_TIME)
            hardware_pwm = config.getboolean("hardware_pwm", False)
            self.mcu_pin.setup_cycle_time(cycle_time, hardware_pwm)
            self.scale = config.getfloat("scale", 1., above=0.)
        else:
            self.mcu_pin = ppins.setup_pin("digital_out", config.get("afc_motor_{}".format(type)))
            self.scale = 1.
            self.is_pwm = False

        self.last_print_time = 0.
        # Support mcu checking for maximum duration
        self.reactor = self.printer.get_reactor()
        self.resend_timer = None
        self.resend_interval = 0.
        max_mcu_duration = config.getfloat("maximum_mcu_duration", 0.,
                                           minval=0.500,
                                           maxval=MAX_SCHEDULE_TIME)
        self.mcu_pin.setup_max_duration(max_mcu_duration)
        if max_mcu_duration:
            config.deprecate("maximum_mcu_duration")
            self.resend_interval = max_mcu_duration - RESEND_HOST_TIME
        # Determine start and shutdown values
        static_value = config.getfloat("static_value", None,
                                       minval=0., maxval=self.scale)
        if static_value is not None:
            config.deprecate("static_value")
            self.last_value = self.shutdown_value = static_value / self.scale
        else:
            self.last_value = config.getfloat(
                "value", 0., minval=0., maxval=self.scale) / self.scale
            self.shutdown_value = config.getfloat(
                "shutdown_value", 0., minval=0., maxval=self.scale) / self.scale
        self.mcu_pin.setup_start_value(self.last_value, self.shutdown_value)

    def get_status(self, eventtime):
        return {"value": self.last_value}

    def _set_pin(self, print_time, value, is_resend=False):
        if value == self.last_value and not is_resend:
            return
        print_time = max(print_time, self.last_print_time + PIN_MIN_TIME)
        if self.is_pwm:
            self.mcu_pin.set_pwm(print_time, value)
        else:
            self.mcu_pin.set_digital(print_time, value)
        self.last_value = value
        self.last_print_time = print_time
        if self.resend_interval and self.resend_timer is None:
            self.resend_timer = self.reactor.register_timer(
                self._resend_current_val, self.reactor.NOW)

    def _resend_current_val(self, eventtime):
        if self.last_value == self.shutdown_value:
            self.reactor.unregister_timer(self.resend_timer)
            self.resend_timer = None
            return self.reactor.NEVER
        systime = self.reactor.monotonic()
        print_time = self.mcu_pin.get_mcu().estimated_print_time(systime)
        time_diff = (self.last_print_time + self.resend_interval) - print_time
        if time_diff > 0.:
            # Reschedule for resend time
            return systime + time_diff
        self._set_pin(print_time + PIN_MIN_TIME, self.last_value, True)
        return systime + self.resend_interval

class EspoolerDir:
    FWD = "Forwards"
    RWD = "Reverse"

class AFCEspoolerStats:
    """
    Holds stats for Espooler forward/reverse runtime. Has functions for calculating runtime
    for when spoolers are started and then stopped.

    Parameters
    ----------------
    espooler_name:
        espooler lane name to insert into database
    espooler_obj:
        Espooler object to easily get access to logger and moonraker objects
    """
    def __init__(self, espooler_name: str, espooler_obj: Espooler):
        self.espooler_name = espooler_name
        self.espooler_obj = espooler_obj
        self._n20_runtime_fwd   = 0
        self._n20_runtime_rwd   = 0
        self._fwd_updated       = False
        self._rwd_updated       = False
        self._direction         = None
        self._direction_start   = None
        self._direction_end     = None
        self._delta             = None
        self.logger = espooler_obj.logger

    def handle_moonraker_stats(self):
        """
        Function that should be called at the beginning of PREP so that moonraker has
        enough time to start before AFC tries to connect. This fixes a race condition that can
        happen between klipper and moonraker when first starting up.
        """
        values = self.espooler_obj.afc.moonraker.get_afc_stats()

        self._n20_runtime_fwd   = AFCStats_var(self.espooler_name, "n20_runtime_fwd", values, self.espooler_obj.afc.moonraker)
        self._n20_runtime_rwd   = AFCStats_var(self.espooler_name, "n20_runtime_rwd", values, self.espooler_obj.afc.moonraker)


    def _convert_value(self, value:int) -> tuple[int, str]:
        """
        Helper function for turning seconds into minutes and hours for printing
        runtime to console

        :param value
        :return: Returns tuple of value, unit of converted value
        """
        unit = 's'
        if value > 9999:
            value /=60
            unit = 'm'

        if value > 9999:
            value /= 60
            unit = 'h'
        return value, unit

    @property
    def n20_runtime_fwd(self):
        val, unit = self._convert_value(self._n20_runtime_fwd.value)
        return f"{val:.2f}{unit}"
    @property
    def n20_runtime_rwd(self):
        val, unit = self._convert_value(self._n20_runtime_rwd.value)
        return f"{val:.2f}{unit}"

    @property
    def direction(self):
        return self._direction
    @direction.setter
    def direction(self, value):
        """
        Sets direction if direction has not already been set
        """
        if self._direction is None:
            self._direction = value

    @property
    def start_time(self):
        return self._direction_start
    @start_time.setter
    def start_time(self, eventtime):
        """
        Sets start time if time has not already been set
        """
        if self._direction_start is None:
            self._direction_start = eventtime

    @property
    def end_time(self):
        return self._direction_end
    @end_time.setter
    def end_time(self, eventtime):
        """
        End time setter for runtime, once this is called a delta of end_time - start-time
        is calculated and applied to direction that espoolers were running. A flag is then
        set to signify that respective direction has been updated. This does not automatically
        push to moonrakers database.

        Once calculation is done, direction start, end and direction is set back to None

        :param eventtime: Current time to apply to end_time
        """

        # Checking to make sure all 3 variables are set
        if self._direction is None and self._direction_end is None and \
           self._direction_start is None:
            return

        self._direction_end = eventtime

        # Only calculate if end time is greater than start time
        if self._direction_end > self._direction_start:
            self._delta = self._direction_end - self._direction_start

            if self._direction == EspoolerDir.FWD:
                self._n20_runtime_fwd.value += self._delta
                self._fwd_updated      = True
            else:
                self._n20_runtime_rwd.value += self._delta
                self._rwd_updated      = True

        self._direction = self._direction_start = self._direction_end = None

    def reset_runtimes(self):
        """
        Helper function for resetting FWD/RWD active runtime
        """
        self._n20_runtime_fwd.reset_count()
        self._n20_runtime_rwd.reset_count()

    def update_database(self):
        """
        Updates database for both forward and reverse directions if updated flag
        is set
        """
        if self._fwd_updated:
            self._n20_runtime_fwd.update_database()
            self._fwd_updated = False

        if self._rwd_updated:
            self._n20_runtime_rwd.update_database()
            self._rwd_updated = False

class Espooler_values:
    """
    This class holds the common values for espooler assist, it consists of setters and getters for the values so that
    some values can easily hold a raw value and also return the value scaled.

    Parameters
    ----------------
    config : object
        Configuration object containing settings

    """
    def __init__(self, config):
        self.printer = None
        # Time in seconds to enable spooler at full speed to help with getting the spool to spin. Setting value here overrides values set in unit(AFC_BoxTurtle/NightOwl/etc) section
        self._kick_start_time        = config.getfloat("kick_start_time",       None)
        # Current spools outer diameter
        self._spool_outer_diameter   = config.getfloat("spool_outer_diameter",  None, minval=100)
        # Current spools outer diameter
        self._spool_inner_diameter   = config.getfloat("spool_inner_diameter",  None, minval=1)
        # Max RPM of spooler motor
        self._max_motor_rpm          = config.getfloat("max_motor_rpm",         None)
        # Delta amount in mm from last move to trigger assist. Setting value here overrides values set in unit(AFC_BoxTurtle/NightOwl/etc) section
        self._delta_movement         = config.getfloat("delta_movement",        None)
        # Scaling factor for the following variables: kick_start_time, spool_outer_diameter, delta_movement. Setting value here overrides values set in unit(AFC_BoxTurtle/NightOwl/etc) section
        self._scaling                = config.getfloat("spoolrate",             None)
        # Gear ratio of spooler printed drivetrain
        self._spool_ratio            = config.getfloat("spool_ratio",           None)
        # Weight of filament on new spool
        self._full_weight            = config.getfloat("full_weight",           None, minval=1)
        # rotation distance estimation of espooler wheels
        self._espool_rot_dist        = config.getfloat("espool_rot_dist",       None)

    def calculate_cruise_time(self, weight: int) -> float:
        """
        This function calculates cruise time which is the amount of time to enable
        motors to rotate spool

        :param weight: Current spool weight
        :return float: Amount of time to be enabled
        """
        rps = self.max_motor_rpm / RPM_TO_RPS
        spool_rot_s = (self.espool_rot_dist * (rps / self.spool_ratio)) / self.outer_circ
        w_r = ((weight / self.full_weight) + 1) * self.delta_circ
        self.cruise_time = self.delta_movement / w_r / spool_rot_s
        return self.cruise_time

    def handle_connect(self, lane_obj):
        """
        Should only be called during handle_connect callback to update values from unit. If values are not set per
        lane this function will update values from their unit.
        """
        if self._kick_start_time      is None: self.kick_start_time      = lane_obj.unit_obj.kick_start_time
        if self._spool_outer_diameter is None: self.spool_outer_diameter = lane_obj.outer_diameter
        if self._spool_inner_diameter is None: self.spool_inner_diameter = lane_obj.inner_diameter
        if self._max_motor_rpm        is None: self.max_motor_rpm        = lane_obj.max_motor_rpm
        if self._espool_rot_dist      is None: self.espool_rot_dist      = lane_obj.unit_obj.espool_rot_dist
        if self._delta_movement       is None: self.delta_movement       = lane_obj.unit_obj.delta_movement
        if self._scaling              is None: self.scaling              = lane_obj.unit_obj.scaling
        if self._spool_ratio          is None: self.spool_ratio          = lane_obj.unit_obj.spool_ratio
        if self._full_weight          is None: self.full_weight          = lane_obj.unit_obj.full_weight

        self._cruise_time   = self.calculate_cruise_time(self.full_weight)
        self.printer = lane_obj.printer

    @property
    def cruise_time(self) -> float:
        """
        Returns calculated cruise time
        """
        return self._cruise_time
    @cruise_time.setter
    def cruise_time(self, value: float):
        self._cruise_time = value

    @property
    def kick_start_time(self) -> float:
        """
        Returns software kick start time, this value is scaled by scaling factor
        """
        return self._kick_start_time * self._scaling
    @kick_start_time.setter
    def kick_start_time(self, value: float):
        self._kick_start_time = value

    @property
    def delta_movement(self) -> float:
        """
        Returns delta movement, this value is scaled by scaling factor
        """
        return self._delta_movement * self._scaling
    @delta_movement.setter
    def delta_movement(self, value: float):
        self._delta_movement = value

    @property
    def outer_circ(self) -> float:
        """
        Returns circumference for outer diameter
        """
        return self.spool_outer_diameter * math.pi
    @property
    def delta_circ(self) -> float:
        """
        Returns circumference for outer spool diameter - inner spool diameter
        """
        return (self.spool_outer_diameter - self.spool_inner_diameter)*math.pi

    @property
    def scaling(self) -> float:
        """
        Return scaling factor
        """
        return self._scaling
    @scaling.setter
    def scaling(self, value: float):
        self._scaling = value

    @property
    def full_weight(self) -> float:
        return self._full_weight
    @full_weight.setter
    def full_weight(self, value: float):
        self._full_weight = value

    @property
    def spool_ratio(self) -> float:
        return self._spool_ratio
    @spool_ratio.setter
    def spool_ratio(self, value: float):
        self._spool_ratio = value

    @property
    def max_motor_rpm(self) -> float:
        return self._max_motor_rpm
    @max_motor_rpm.setter
    def max_motor_rpm(self, value: float):
        self._max_motor_rpm = value

    @property
    def espool_rot_dist(self) -> float:
        return self._espool_rot_dist
    @espool_rot_dist.setter
    def espool_rot_dist(self, value: float):
        self._espool_rot_dist = value

    @property
    def spool_outer_diameter(self) -> float:
        return self._spool_outer_diameter
    @spool_outer_diameter.setter
    def spool_outer_diameter(self, value: float):
        self._spool_outer_diameter = value

    @property
    def spool_inner_diameter(self) -> float:
        return self._spool_inner_diameter
    @spool_inner_diameter.setter
    def spool_inner_diameter(self, value: float):
        self._spool_inner_diameter = value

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