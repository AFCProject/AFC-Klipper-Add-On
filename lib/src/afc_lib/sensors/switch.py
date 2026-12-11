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
    from configfile import ConfigWrapper
    from extras.filament_switch_sensor import SwitchSensor
    from klippy import Printer
    from gcode import GCodeCommand, GCodeDispatch
    from extras.pause_resume import PauseResume
    from pins import PrinterPins

def add_filament_switch(switch_name: str, switch_pin: str, printer: Printer,
                        show_sensor: bool=True, runout_callback: Optional[Callable[..., Any]] = None,
                        enable_runout: bool=False, debounce_delay: float=0.
                        ) -> tuple[SwitchSensor, DebounceButton]:
    """
    Helper function to register pins as filament switch sensor so it will show up in web guis

    :param switch_name: Name of switch to register, should be in the following format: `filament_switch_sensor <name>`
    :param switch_pin: Pin to add to config for switch
    :param printer: printer object
    :param show_sensor: Controls weather or not this sensor will show up in Fluidd/Mainsail UI,
                        True to show sensor, False to hide sensor from showing up.
    :param runout_callback: Pass in method to replace existing _runout_event_handler in klippers
                            runout_helper class.
    :param enable_runout: If True automatically turns off runout, user can always reenable from UI
                          if sensor is showing or from klipper macro.
    :param debounce_delay: A period of time in seconds to debounce switches prior to detecting
                           runouts

    :return tuple: filament_switch_sensor object and DebounceButton object
    """
    import configparser
    import configfile
    new_switch_name = f"filament_switch_sensor {switch_name}"
    ppins: PrinterPins = printer.lookup_object('pins')
    ppins.allow_multi_use_pin(switch_pin.strip("!^~"))
    filament_switch_config = configparser.RawConfigParser()
    filament_switch_config.add_section( new_switch_name )
    filament_switch_config.set( new_switch_name, 'switch_pin', switch_pin)
    filament_switch_config.set( new_switch_name, 'pause_on_runout', 'False')
    filament_switch_config.set( new_switch_name, 'debounce_delay', str(0.0))

    # Following needs to be added for Snapmaker U1 klipper version, does not hurt to always
    # have here for non U1 klipper versions.
    filament_switch_config.set( new_switch_name, "extruder")

    cfg_wrap = configfile.ConfigWrapper( printer, filament_switch_config, {}, new_switch_name)

    fila: SwitchSensor = printer.load_object(cfg_wrap, new_switch_name)

    # Commence the hacky stuff for delayed runout
    if not show_sensor:
        # Removing normal switch name from object and adding name with underscore if user does not want
        # sensor showing up in gui. Doing this suppressed the sensor from showing up in gui  since the
        # name is not exactly "filament_switch_sensor"
        printer.objects["_" + new_switch_name] = printer.objects.pop(new_switch_name)

    fila.runout_helper.sensor_enabled = enable_runout
    fila.runout_helper.runout_pause = False                 # AFC will deal with pause

    filament_switch_config.set( new_switch_name, 'debounce_delay', str(debounce_delay))
    # Using our own DebounceButton so that callback functions can be overridden to work correctly
    debounce_button = DebounceButton(cfg_wrap, fila)

    if runout_callback:
        #fila.runout_helper.event_delay = 0.0                # Setting event delay to zero or total delay will be event_delay + debounce_delay
        fila.runout_helper.insert_gcode = None
        fila.runout_helper.runout_gcode = 1
        fila.runout_helper._runout_event_handler = runout_callback # Overriding filament event handler with AFC handler

    return fila, debounce_button


# Copied from klipper for kalico and older klipper support
class DebounceButton:
    def __init__(self, config: ConfigWrapper, filament_sensor: SwitchSensor) -> None:
        """
        Overrides a filament switch sensor's note_filament_present with a
        debounced handler, picking the override signature that matches the
        sensor's own klipper/kalico/older-klipper note_filament_present
        signature so the override is called correctly.

        :param config: Klipper config wrapper for this filament switch sensor
        :param filament_sensor: filament switch sensor object to debounce
        """
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode: GCodeDispatch = self.printer.lookup_object('gcode')
        sig = inspect.signature(filament_sensor.runout_helper.note_filament_present)
        # Saving reference to normal function
        self._old_note_filament_present: Callable[..., Any] = filament_sensor.runout_helper.note_filament_present
        # Setting action callback to normal filament sensor not filament present
        self.button_action: Callable[..., Any] = self._old_note_filament_present
        # Overriding filament sensor filament present to button handler in this class
        # Checking parameter length since kalico's note_filament_present function is different
        # and also checking for older klipper versions before hash 272e8155
        expected_params = ['eventtime', 'is_filament_present', 'force', 'immediate']
        snapmaker_expected = ['is_filament_present', 'force']
        param_keys = list(sig.parameters.keys())
        if param_keys == expected_params:
            # Exact match for the expected signature
            filament_sensor.runout_helper.note_filament_present = self._button_handler  # type: ignore[method-assign,assignment]
        elif param_keys == snapmaker_expected:
            filament_sensor.runout_helper.note_filament_present = self.button_handler  # type: ignore[method-assign,assignment]
        elif (len(sig.parameters) > 2
              or len(sig.parameters) == 1):
            filament_sensor.runout_helper.note_filament_present = self.button_handler  # type: ignore[method-assign,assignment]
        else:
            filament_sensor.runout_helper.note_filament_present = self._button_handler  # type: ignore[method-assign,assignment]
        self.debounce_delay = config.getfloat('debounce_delay', 0., minval=0.)
        self.logical_state: Optional[bool] = None
        self.physical_state: Optional[bool] = None
        self.latest_eventtime: float = 0.0

    def button_handler(self, state: bool, force: bool = False, immediate: bool = False) -> None:
        """
        Kalico/snapmaker-style entry point: no eventtime is passed in, so the
        current reactor time is used instead. `force`/`immediate` are
        accepted since some Kalico/Snapmaker note_filament_present calls
        pass them, but are otherwise unused here.

        :param state: New filament-present state
        :param force: Accepted for Kalico's/Snapmaker's calling convention, unused
        :param immediate: Accepted for Kalico's calling convention, unused
        """
        self._button_handler(self.reactor.monotonic(), state)

    def _button_handler(self, eventtime: float, state: bool, force: bool = False,
                        immediate: bool = False) -> None:
        """
        Records a raw (not yet debounced) filament-present state change and
        schedules the debounced event to run after debounce_delay. `force`/
        `immediate` are accepted for the same Kalico calling conventions as
        `button_handler`, but are otherwise unused here.

        :param eventtime: Reactor time the state change was observed at
        :param state: New filament-present state
        :param force: Accepted for Kalico's calling convention, unused
        :param immediate: Accepted for Kalico's calling convention, unused
        """
        self.physical_state = state
        self.latest_eventtime = eventtime
        # if there would be no state transition, ignore the event:
        if self.logical_state == self.physical_state:
            return
        trigger_time = eventtime + self.debounce_delay
        self.reactor.register_callback(self._debounce_event, trigger_time)

    def _debounce_event(self, eventtime: float) -> None:
        """
        Applies a debounced state transition once debounce_delay has
        elapsed with no more recent event superseding it, then calls
        button_action with the new state.

        :param eventtime: Reactor time this debounce callback was fired at
        """
        # if there would be no state transition, ignore the event:
        if self.logical_state == self.physical_state:
            return
        # if there were more recent events, they supersede this one:
        # (latest_eventtime is always set by _button_handler before this callback is scheduled)
        if (eventtime - self.debounce_delay) < self.latest_eventtime:
            return
        # enact state transition and trigger action
        self.logical_state = self.physical_state
        # bind() checks the call would succeed without invoking button_action.
        try:
            inspect.signature(self.button_action).bind(is_filament_present=self.logical_state)
            takes_is_filament_present_alone = True
        except TypeError:
            takes_is_filament_present_alone = False

        try:
            if takes_is_filament_present_alone:
                self.button_action(is_filament_present=self.logical_state)
            else:
                self.button_action(eventtime, self.logical_state)
        # Catching error here since klipper can also throw and error and don't want this
        # to actually crash klipper
        except Exception:
            # Last ditch effort to call klipper pause since something bad happened
            pause_resume: PauseResume = self.printer.lookup_object("pause_resume")
            pause_cmd: GCodeCommand = self.gcode.create_gcode_command("PAUSE", "PAUSE", {})
            # Calling Pause command directly since user/plugins could have overridden this command
            pause_resume.cmd_PAUSE(pause_cmd)
