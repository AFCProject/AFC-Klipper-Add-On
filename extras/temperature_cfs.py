# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# Creality CFS box temperature and humidity as a temperature_sensor. Place it after the
# [AFC_CFS ...] section:
#
#   [temperature_sensor CFS_1]
#   sensor_type: aht2x
#   cfs_unit: CFS_1

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Dict, Optional, Tuple

if TYPE_CHECKING:
    from configfile import ConfigWrapper
    from extras.AFC_CFS import afcCFS

CFS_REPORT_TIME = 1.0


class TemperatureCFS:
    """
    Reads a CFS box's temperature and humidity from its AFC_CFS unit. Registered as
    `aht10 <name>` so Fluidd and Mainsail show the humidity.
    """

    def __init__(self, config: ConfigWrapper) -> None:
        """
        Read the sensor section and register its status object.

        :param config: [temperature_sensor] config section
        """
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.name = config.get_name().split()[-1]
        self.cfs_unit_name = config.get("cfs_unit", "CFS_1")
        # afc_type is unused here; read so Klipper doesn't flag it as unused.
        config.get("afc_type", None)
        self.temp = 0.0
        self.humidity: Optional[float] = None
        self.min_temp = 0.0
        self.max_temp = 0.0
        self._cfs_unit: Optional[afcCFS] = None
        self._callback: Optional[Callable[[float, float], None]] = None
        self.printer.add_object(f"aht10 {self.name}", self)
        if self.printer.get_start_args().get("debugoutput") is not None:
            return
        self.sample_timer = self.reactor.register_timer(self._sample_cfs)
        self.printer.register_event_handler("klippy:ready", self.handle_ready)

    def handle_ready(self) -> None:
        """
        Find the AFC_CFS unit named by cfs_unit and start sampling.
        """
        self._cfs_unit = self.printer.lookup_object(f"AFC_CFS {self.cfs_unit_name}", None)
        logger = self.printer.lookup_object("AFC").logger
        if self._cfs_unit is None:
            logger.warning(f"temperature_cfs: AFC_CFS unit '{self.cfs_unit_name}' not found; "
                           f"reporting 0C")
        else:
            logger.info(f"temperature_cfs: linked to AFC_CFS unit '{self.cfs_unit_name}'")
        self.reactor.update_timer(self.sample_timer, self.reactor.NOW)

    def setup_minmax(self, min_temp: float, max_temp: float) -> None:
        """
        Store the section's temperature limits.

        :param min_temp: minimum temperature
        :param max_temp: maximum temperature
        """
        self.min_temp = min_temp
        self.max_temp = max_temp

    def setup_callback(self, cb: Callable[[float, float], None]) -> None:
        """
        Store the callback that receives each temperature reading.

        :param cb: callback taking print time and temperature
        """
        self._callback = cb

    def get_report_time_delta(self) -> float:
        """
        Time between readings.

        :return float: seconds
        """
        return CFS_REPORT_TIME

    def _sample_cfs(self, eventtime: float) -> float:
        """
        Copy the box's temperature/humidity and report the temperature, shutting down on a
        reading outside the limits. Without a reading from the box, the temperature is 0 and
        there is no humidity.

        :param eventtime: reactor time
        :return float: next wake time
        """
        if self._cfs_unit is not None:
            temperature = self._cfs_unit.temperature
            humidity = self._cfs_unit.humidity
            self.temp = float(temperature) if temperature is not None else 0.0
            self.humidity = float(humidity) if humidity is not None else None
            if temperature is not None:
                if self.temp < self.min_temp:
                    shutdown_msg = (f"CFS temperature {self.temp:.1f} below minimum of "
                                    f"{self.min_temp:.1f}")
                    self.printer.invoke_shutdown(shutdown_msg)
                if self.temp > self.max_temp:
                    shutdown_msg = (f"CFS temperature {self.temp:.1f} above maximum of "
                                    f"{self.max_temp:.1f}")
                    self.printer.invoke_shutdown(shutdown_msg)
        if self._callback is not None:
            mcu = self.printer.lookup_object("mcu")
            self._callback(mcu.estimated_print_time(eventtime), self.temp)
        return eventtime + CFS_REPORT_TIME

    def get_temp(self, eventtime: float) -> Tuple[float, float]:
        """
        The current temperature.

        :param eventtime: reactor time
        :return tuple: temperature and a target of 0
        """
        return self.temp, 0.0

    def stats(self, eventtime: float) -> Tuple[bool, str]:
        """
        A stats line for the log.

        :param eventtime: reactor time
        :return tuple: False and the stats text
        """
        return False, f"temperature_cfs {self.name}: temp={self.temp:.1f}"

    def get_status(self, eventtime: float) -> Dict[str, Any]:
        """
        The box's temperature, and its humidity once read.

        :param eventtime: reactor time
        :return Dict[str, Any]: status
        """
        status: Dict[str, Any] = {"temperature": round(self.temp, 2)}
        if self.humidity is not None:
            status["humidity"] = round(self.humidity, 2)
        return status
