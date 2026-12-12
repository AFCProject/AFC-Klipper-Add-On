# Armored Turtle Automated Filament Changer
#
# Copyright (C) 2024-2026 Armored Turtle
#
# This file may be distributed under the terms of the GNU GPLv3 license.

# ensure compatibility with python 3.8
from __future__ import annotations

import math

RPM_TO_RPS = 60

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
