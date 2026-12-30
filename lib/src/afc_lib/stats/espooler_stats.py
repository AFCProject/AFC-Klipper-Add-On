# Armored Turtle Automated Filament Changer
#
# Copyright (C) 2024-2026 Armored Turtle
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from __future__ import annotations

import traceback

from configfile import error
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from afc_lib.assist.espooler import Espooler

try: from afc_lib.stats.stats import AFCStats_var
except: raise error("Error when trying to import afc_lib.stats.stats\n{trace}".format(
                    trace=traceback.format_exc()))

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
