# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.

# Toolchanger unit for an ATC, used for `[AFC_Toolchanger]` with `backend: atc`. Every tool has
# its own heater and sensor, so each one is a separate klipper `[extruder]`. One motor on the
# toolhead pushes the filament for all of them. That motor lives in one extruder section, and
# this unit moves it onto the motion queue of whichever tool is mounted. One detection pin on
# the unit sees whether a tool is mounted, it can't tell which one.

from __future__ import annotations

from configparser import Error as error
from typing import TYPE_CHECKING, Optional

from extras.AFC_Toolchanger import AfcToolchanger
from extras.AFC_utils import DETECT_UNAVAILABLE, VirtualFilamentSensor

if TYPE_CHECKING:
    from configfile import ConfigWrapper
    from extras.AFC_extruder import AFCExtruder
    from extras.AFC_lane import AFCLane
    from extras.AFC_utils import AFCGcmd
    from extras.extruder import ExtruderStepper

# Klipper extruder section that owns the shared motor
DEFAULT_MOTOR_EXTRUDER = "extruder"


class AfcAtc(AfcToolchanger):
    """
    Toolchanger unit where all tools share the motor of one extruder and one detection pin.
    """
    backend_name = "atc"
    # The extruder is activated once the tool is on the toolhead
    activate_after_pickup = True
    # Stepper of the shared motor, set in handle_ready
    motor_stepper: ExtruderStepper

    def __init__(self, config: ConfigWrapper) -> None:
        """
        :param config: AFC_Toolchanger config section
        """
        super().__init__(config)
        # Klipper extruder that has the stepper pins for the shared motor
        self.motor_extruder_name: str = config.get("extruder_motor", DEFAULT_MOTOR_EXTRUDER)
        # A triggered pin means no tool is mounted
        self.detection_pin: Optional[str] = config.get("detection_pin", None)
        # Buttons only report changes and start untriggered, so a tool that is already mounted
        # at startup never produces a report. Start as mounted for that reason.
        self.tool_mounted: bool = True
        # Shows the detection pin as a filament sensor in the web gui, overrides the AFC value
        self.enable_sensors_in_gui: bool = config.getboolean("enable_sensors_in_gui",
                                                             self.afc.enable_sensors_in_gui)
        self.detect_sensor: Optional[VirtualFilamentSensor] = None
        if self.detection_pin:
            buttons = self.printer.load_object(config, "buttons")
            buttons.register_buttons([self.detection_pin], self._handle_detect)
            # A second button on the pin is read with the polarity of the first one, which is
            # the wrong way round for a sensor. A virtual sensor mirrors the tool state instead.
            self.detect_sensor = VirtualFilamentSensor(self.printer, f"{self.name}_tool_detect",
                                                       self.logger,
                                                       show_in_gui=self.enable_sensors_in_gui)
            self.detect_sensor.runout_helper.filament_present = self.tool_mounted

    def _handle_detect(self, eventtime: float, is_triggered: bool) -> None:
        """
        Button callback for the detection pin.

        :param eventtime: Time of the pin change
        :param is_triggered: True when the pin is triggered, meaning no tool is mounted
        """
        self.tool_mounted = not is_triggered
        if self.tool_mounted:
            self.logger.info(f"{self.name} tool mounted")
        else:
            self.logger.info(f"{self.name} tool removed")
        if self.detect_sensor is not None:
            self.detect_sensor.runout_helper.note_filament_present(eventtime, self.tool_mounted)
        self.note_detect_change(eventtime)

    def handle_ready(self) -> None:
        """
        Finds the shared motor before the base class adopts a tool detected at startup, since
        adopting a tool moves the motor onto it. Tools must not have a detection_pin of their
        own, the unit has one for all of them.
        """
        motor_extruder = self.printer.lookup_object(self.motor_extruder_name, None)
        if motor_extruder is None:
            error_str = (f"[AFC_Toolchanger {self.name}] extruder_motor "
                         f"'{self.motor_extruder_name}' is not a configured extruder.")
            raise error(error_str)

        stepper = getattr(motor_extruder, "extruder_stepper", None)
        if stepper is None:
            error_str = (f"[AFC_Toolchanger {self.name}] extruder_motor "
                         f"'{self.motor_extruder_name}' has no stepper. Set step_pin, dir_pin "
                         "and rotation_distance in that extruder section.")
            raise error(error_str)

        for tool in self._unit_tools():
            if tool.detect_state != DETECT_UNAVAILABLE:
                error_str = (f"[AFC_extruder {tool.name}] has its own detection_pin. With "
                             f"backend: atc the detection_pin belongs in "
                             f"[AFC_Toolchanger {self.name}], one for all tools.")
                raise error(error_str)

        self.motor_stepper = stepper
        super().handle_ready()
        self.has_detection = self.detection_pin is not None

    def _update_detected_tool(self) -> None:
        """
        Sets `detected_tool` from the unit's detection pin. The pin only sees that a tool is
        mounted, so that is the active tool, or the only tool when none is active. With several
        tools and none active the mounted one is unknown.
        """
        self.detected_tool = None
        if (self.detection_pin is None
            or not self.tool_mounted):
            return
        tools = self._unit_tools()
        if self.active_tool is not None:
            self.detected_tool = self.active_tool
        elif len(tools) == 1:
            self.detected_tool = tools[0]

    def _native_swap(self, lane: Optional[AFCLane], gcmd: AFCGcmd) -> bool:
        """
        Refuses a pickup while the pin sees a tool that AFC does not know, since the pin can't
        tell which tool it is and the dropoff would be skipped.

        :param lane: Lane whose tool to pick up, None to only dock the active tool
        :param gcmd: command context the templates are run through
        :return bool: True if the swap finished, False if an error was reported
        """
        if (lane is not None
            and self.active_tool is None
            and self.detection_pin is not None
            and self.tool_mounted):
            error_str = (f"{self.name}: a tool is mounted but AFC does not know which one. "
                         "Dock it by hand before changing tools.")
            self.afc.error.AFC_error(error_str, pause=self.function.in_print(), gcmd=gcmd)
            return False
        return super()._native_swap(lane, gcmd)

    def _verify_detected(self, expected: Optional[AFCExtruder]) -> None:
        """
        Waits for moves to finish and checks that the detection pin agrees that a tool is
        mounted, or that none is. The pin can't tell which tool is mounted.

        :param expected: Tool that should be mounted, None if no tool should be
        """
        self.afc.toolhead.wait_moves()
        # Wait some more to allow the pin to update
        self.reactor.pause(self.reactor.monotonic() + 0.2)
        if self.tool_mounted is (expected is not None):
            return
        if expected is None:
            expected_str = "no tool mounted"
            detected_str = "a tool mounted"
        else:
            expected_str = f"tool {expected.name} mounted"
            detected_str = "no tool mounted"
        error_str = f"Expected {expected_str} but the detection pin sees {detected_str}"
        raise self.printer.command_error(error_str)

    def _set_active_tool(self, tool: Optional[AFCExtruder]) -> None:
        """
        Records the mounted tool and moves the shared motor onto its extruder. The motor is
        left where it is when no tool is mounted. The detected tool follows the active one.

        :param tool: Tool now mounted, None if no tool is mounted
        """
        super()._set_active_tool(tool)
        if tool is not None:
            self.motor_stepper.sync_to_extruder(tool.th_extruder_name)
        self._update_detected_tool()
