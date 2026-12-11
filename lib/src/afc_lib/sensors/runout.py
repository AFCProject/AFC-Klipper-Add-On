# AFCProject Automated Filament Changer Software
#
# Copyright (C) 2024-2026 Armored Turtle
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from __future__ import annotations

import inspect

from typing import TYPE_CHECKING, Optional, Callable, Any

if TYPE_CHECKING:
    from afc_lib.utils.logger import AFC_logger
    from klippy import Printer
    from reactor import SelectReactor as Reactor
    from gcode import GCodeCommand, GCodeDispatch
    from extras.pause_resume import PauseResume
    from extras.idle_timeout import IdleTimeout

class VirtualRunoutHelper:
    """Minimal runout helper used by FPS_PSF virtual sensors."""

    def __init__(self, printer: Printer, name: str, runout_cb: Optional[Callable[..., Any]] = None,
                 enable_runout: bool = False) -> None:
        """
        Initialize the minimal runout helper.

        :param printer: Klipper printer object.
        :param name: Sensor name.
        :param runout_cb: Optional callable invoked on a runout transition.
        :param enable_runout: Whether runout callbacks are enabled.
        """
        self.printer: Printer = printer
        self.gcode: GCodeDispatch = self.printer.lookup_object('gcode')
        self._reactor: Reactor = printer.get_reactor()
        self.name: str = name
        self.runout_callback: Optional[Callable[..., Any]] = runout_cb
        # Cached here, once, so note_filament_present doesn't re-inspect
        # runout_callback's signature on every filament-present transition.
        self._runout_callback_is_keyword_only: bool = False
        if runout_cb is not None:
            try:
                inspect.signature(runout_cb).bind(0.0)
            except TypeError:
                # Can't take eventtime positionally, e.g. **kwargs or *args, eventtime.
                self._runout_callback_is_keyword_only = True
        self.sensor_enabled: bool = bool(enable_runout)
        self.filament_present: bool = False
        self.insert_gcode: Optional[str] = None
        self.runout_gcode: Optional[str] = None
        self.event_delay: float = 0.0
        self.min_event_systime: float = self._reactor.NEVER

    def note_filament_present(self, eventtime: Optional[float] = None,
                              is_filament_present: bool = False, **_kwargs: Any) -> None:
        """
        Update the tracked filament-present state and fire runout if needed.

        Only acts on a state change; invokes the runout callback when filament
        transitions to absent and runout is enabled.

        :param eventtime: Reactor event time; defaults to now when None.
        :param is_filament_present: New filament-present state.
        :param _kwargs: Ignored extra keyword arguments for API compatibility.
        """
        if eventtime is None:
            eventtime = self._reactor.monotonic()

        new_state: bool = bool(is_filament_present)
        if new_state == self.filament_present:
            return

        self.filament_present = new_state
        idle_timeout: IdleTimeout = self.printer.lookup_object("idle_timeout")
        is_printing = idle_timeout.get_status(eventtime)["state"] == "Printing"

        if (not new_state
            and self.sensor_enabled
            and callable(self.runout_callback)
            and is_printing):
            try:
                if self._runout_callback_is_keyword_only:
                    self.runout_callback(eventtime=eventtime)
                else:
                    self.runout_callback(eventtime)
            # Catching error here since klipper can also throw and error and don't want this
            # to actually crash klipper
            except Exception:
                # Last ditch effort to call klipper pause since something bad happened
                pause_resume: PauseResume = self.printer.lookup_object("pause_resume")
                pause_cmd: GCodeCommand = self.gcode.create_gcode_command("PAUSE", "PAUSE", {})
                # Calling Pause command directly since user/plugins could have overridden this command
                pause_resume.cmd_PAUSE(pause_cmd)

    def get_status(self, _eventtime: Optional[float] = None) -> dict[str, bool]:
        """
        Return the sensor status.

        :param _eventtime: Reactor event time (unused).
        :return: Dict with `filament_detected` and `enabled` booleans.
        """
        return {
            "filament_detected": bool(self.filament_present),
            "enabled": bool(self.sensor_enabled),
        }

class VirtualFilamentSensor:
    """Lightweight filament sensor placeholder for FPS virtual pins."""

    QUERY_HELP = "Query the status of the Filament Sensor"
    SET_HELP = "Sets the filament sensor on/off"

    def __init__(self, printer: Printer, name: str, logger: AFC_logger,
                show_in_gui: bool = True, runout_cb: Optional[Callable[..., Any]] = None,
                enable_runout: bool = False,
                enable_cb: Optional[Callable] = None) -> None:
        """
        Register a lightweight virtual filament sensor.

        Adds the object under the `filament_switch_sensor` namespace (hiding it
        from the GUI by underscore-prefixing when requested) and registers the
        QUERY/SET filament-sensor G-code commands.

        :param printer: Klipper printer object.
        :param name: Sensor name.
        :param show_in_gui: When False, hide the sensor from the GUI.
        :param runout_cb: Optional runout callback passed to the runout helper.
        :param enable_runout: Whether runout callbacks are enabled.
        :param enable_cb: Optional callback invoked with the new ENABLE value whenever
                          SET_FILAMENT_SENSOR toggles this sensor, allowing callers to
                          treat the GUI switch as the filament-presence state.
        """
        self.printer: Printer = printer
        self.name: str = name
        self.logger: AFC_logger = logger
        self.enable_cb: Optional[Callable] = enable_cb
        self._object_name: str = f"filament_switch_sensor {name}"
        self._object_name = self._object_name if show_in_gui else "_" + self._object_name
        self.runout_helper: VirtualRunoutHelper = VirtualRunoutHelper(
            printer, name, runout_cb=runout_cb, enable_runout=enable_runout)

        try:
            printer.add_object(self._object_name, self)
        except Exception:
            # Fallback: direct dict registration
            objects = getattr(printer, "objects", None)
            if isinstance(objects, dict):
                objects.setdefault(self._object_name, self)

        gcode: Optional[GCodeDispatch] = printer.lookup_object("gcode", None)
        if gcode is None:
            return
        try:
            gcode.register_mux_command("QUERY_FILAMENT_SENSOR", "SENSOR", name,
                                       self.cmd_QUERY_FILAMENT_SENSOR, desc=self.QUERY_HELP)
        except Exception:
            pass
        try:
            gcode.register_mux_command("SET_FILAMENT_SENSOR", "SENSOR", name,
                                       self.cmd_SET_FILAMENT_SENSOR, desc=self.SET_HELP)
        except Exception:
            pass

    def get_status(self, eventtime: Optional[float]) -> dict[str, bool]:
        """
        Return the sensor status from the runout helper.

        :param eventtime: Reactor event time passed through to the helper.
        :return: Dict with `filament_detected` and `enabled` booleans.
        """
        return self.runout_helper.get_status(eventtime)

    def cmd_QUERY_FILAMENT_SENSOR(self, gcmd: GCodeCommand) -> None:
        """
        G-code handler that reports whether filament is detected.

        Usage: `QUERY_FILAMENT_SENSOR SENSOR=<name>`

        :param gcmd: The parsed G-code command.
        """
        status = self.runout_helper.get_status(None)
        if status["filament_detected"]:
            msg = f"Filament Sensor {self.name}: filament detected"
        else:
            msg = f"Filament Sensor {self.name}: filament not detected"
        gcmd.respond_info(msg)

    def cmd_SET_FILAMENT_SENSOR(self, gcmd: GCodeCommand) -> None:
        """
        G-code handler that enables or disables the virtual sensor.

        Usage: `SET_FILAMENT_SENSOR SENSOR=<name> ENABLE=<0|1>`

        :param gcmd: The parsed G-code command.
        """
        enable = bool(gcmd.get_int("ENABLE", 1, minval=0, maxval=1))
        self.runout_helper.sensor_enabled = enable
        if self.enable_cb is not None:
            self.enable_cb(enable, gcmd=gcmd)
