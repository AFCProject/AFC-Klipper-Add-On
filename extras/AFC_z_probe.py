# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.

# Probes that measure the Z position where a tool's nozzle touches the bed. A toolchanger uses
# the results to set the Z offset of every tool. A probe is picked with the `z_probe` option of
# `[AFC_Toolchanger]`, to add a probe write a class and list it in `Z_PROBES`.

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, Type

if TYPE_CHECKING:
    from extras.AFC import afc
    from extras.AFC_utils import AFCGcmd


class AfcZProbe:
    """
    Base class of the probes, a probe knows how to home Z on the bed and how to measure it.
    """
    name = ""

    def __init__(self, printer: Any, afc_obj: afc) -> None:
        """
        :param printer: klipper printer object
        :param afc_obj: AFC object, used to run gcode
        """
        self.printer = printer
        self.afc = afc_obj

    def home(self, gcmd: AFCGcmd) -> None:
        """
        Homes Z by touching the bed at the current XY position.

        :param gcmd: command context the gcode is run through
        """
        raise NotImplementedError

    def probe(self, gcmd: AFCGcmd) -> float:
        """
        Touches the bed at the current XY position and returns where the toolhead stopped.

        :param gcmd: command context the gcode is run through
        :return float: Toolhead Z position of the contact
        """
        raise NotImplementedError


class CartographerZProbe(AfcZProbe):
    """
    Cartographer touch probe, homes and probes with its touch commands.
    """
    name = "cartographer"

    def home(self, gcmd: AFCGcmd) -> None:
        """
        Homes Z with the cartographer touch home.

        :param gcmd: command context the gcode is run through
        """
        self.afc.run_script("CARTOGRAPHER_TOUCH_HOME", gcmd)

    def probe(self, gcmd: AFCGcmd) -> float:
        """
        Touches the bed with the cartographer and reads the result it keeps.

        :param gcmd: command context the gcode is run through
        :return float: Toolhead Z position of the contact
        """
        self.afc.run_script("CARTOGRAPHER_TOUCH_PROBE", gcmd)
        cartographer = self.printer.lookup_object("cartographer")
        status = cartographer.get_status(self.afc.reactor.monotonic())
        result = status["touch"]["last_z_result"]
        if result is None:
            error_str = "The cartographer touch probe returned no result"
            raise self.printer.command_error(error_str)
        return float(result)


class BeaconZProbe(AfcZProbe):
    """
    Beacon probe in contact mode, homes and probes with its contact method.
    """
    name = "beacon"

    def home(self, gcmd: AFCGcmd) -> None:
        """
        Homes Z with a beacon contact touch and calibrates it.

        :param gcmd: command context the gcode is run through
        """
        self.afc.run_script("G28 Z METHOD=contact CALIBRATE=1", gcmd)

    def probe(self, gcmd: AFCGcmd) -> float:
        """
        Touches the bed with the beacon and reads the result it keeps.

        :param gcmd: command context the gcode is run through
        :return float: Toolhead Z position of the contact
        """
        self.afc.run_script("PROBE PROBE_METHOD=contact", gcmd)
        beacon = self.printer.lookup_object("beacon")
        status = beacon.get_status(self.afc.reactor.monotonic())
        result = status["last_z_result"]
        if result is None:
            error_str = "The beacon contact probe returned no result"
            raise self.printer.command_error(error_str)
        return float(result)


class TapZProbe(AfcZProbe):
    """
    Voron Tap, or any other klipper `[probe]` that touches the bed with the nozzle.
    """
    name = "tap"

    def home(self, gcmd: AFCGcmd) -> None:
        """
        Does nothing. `G28 Z` would move the toolhead to the homing position, away from the
        probe position, and the printer is already homed when the calibration starts.

        :param gcmd: command context the gcode is run through
        """

    def probe(self, gcmd: AFCGcmd) -> float:
        """
        Probes the bed with klipper's `PROBE` and reads the result it keeps.

        :param gcmd: command context the gcode is run through
        :return float: Toolhead Z position of the contact
        """
        self.afc.run_script("PROBE", gcmd)
        probe = self.printer.lookup_object("probe")
        status = probe.get_status(self.afc.reactor.monotonic())
        return float(status["last_z_result"])


Z_PROBES: Dict[str, Type[AfcZProbe]] = {BeaconZProbe.name: BeaconZProbe,
                                        CartographerZProbe.name: CartographerZProbe,
                                        TapZProbe.name: TapZProbe}
