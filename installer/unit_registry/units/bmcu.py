# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
"""BMCU: a BMCU running the BMCU-Klipper firmware, driven over its own serial port."""
from __future__ import annotations

from typing import List

from installer.config_editor.edits import replace_text
from installer.platform_core.console import Console, Prompter
from installer.platform_core.context import Context
from installer.platform_core.fsops import safe_copy
from installer.unit_registry.base import BufferTarget, UnitType
from installer.unit_registry.options import NameOption, UnitOption
from installer.unit_registry.selection import UnitSelection


# Serial access for Klipper's lava user on a Snapmaker U1 (BMCU-Klipper's installer,
# scripts/bmcu_lifecycle.py u1_serial_rule_bytes).
U1_SERIAL_RULE = "/etc/udev/rules.d/99-afc-bmcu.rules"
U1_SERIAL_RULE_LINES = (
    'SUBSYSTEM=="tty", KERNEL=="ttyUSB*", GROUP="lava", MODE="0660"',
    'SUBSYSTEM=="tty", KERNEL=="ttyCH343USB*", GROUP="lava", MODE="0660"',
)


class Bmcu(UnitType):
    """
    BMCU is not an MCU: no board/motor type, no pins or steppers file.

    The BMCU-Klipper firmware moves the filament and follows the extruder with its own
    pressure buffer, so loads always use a toolhead sensor (ramming is not a strategy for
    it) and no mechanical buffer is needed by default.
    """

    display_name = "BMCU"
    key = "BMCU"
    additional_name_prefix = "BMCU"
    additional_buffer_supported = True
    additional_buffer_default = "None"
    ramming_supported = False
    force_additional_buffer_default = True

    def copy_files(
        self, ctx: Context, console: Console, prompter: Prompter, sel: UnitSelection
    ) -> None:
        """
        Copy the hardware file and the fixed-name unit file.

        :param ctx: installer context
        :param console: where messages go
        :param prompter: used when a destination file already exists
        :param sel: the user's unit choices
        """
        templates = ctx.afc_path / "templates"
        cfg = ctx.afc_config_dir
        safe_copy(ctx, console, prompter, templates / "AFC_Hardware-AFC.cfg",
                  cfg / "AFC_Hardware.cfg")
        safe_copy(ctx, console, prompter, templates / "AFC_BMCU_1.cfg", cfg / "AFC_BMCU_1.cfg")

    def install_additional(
        self, ctx: Context, console: Console, prompter: Prompter, sel: UnitSelection
    ) -> None:
        """
        Copy the unit file under its new name and rename the default unit name inside it.

        :param ctx: installer context
        :param console: where messages go
        :param prompter: used when a destination file already exists
        :param sel: the user's unit choices
        """
        name = sel.unit_name
        unit_file = ctx.afc_config_dir / f"AFC_{name}.cfg"
        template = ctx.afc_path / "templates" / "AFC_BMCU_1.cfg"
        safe_copy(ctx, console, prompter, template, unit_file)
        replace_text(unit_file, "BMCU_1", name)

    def buffer_target(self, ctx: Context, sel: UnitSelection) -> BufferTarget:
        """
        The fixed first unit, or the named additional unit.

        :param ctx: installer context
        :param sel: the user's unit choices
        :return BufferTarget: where the buffer goes
        """
        name = sel.unit_name if sel.is_additional_unit else "BMCU_1"
        return BufferTarget(name, "AFC_BMCU", ctx.afc_config_dir / f"AFC_{name}.cfg", name)

    def message(self, ctx: Context, sel: UnitSelection) -> str:
        """
        Point the user at the serial port, the firmware and the buffer calibration, and on
        a Snapmaker U1 at tool_stn and the serial access rule for Klipper's lava user.

        :param ctx: installer context
        :param sel: the user's unit choices
        :return str: the message
        """
        message = (
            f"\n- Set serial_port in the {ctx.afc_config_dir}/AFC_BMCU_1.cfg file to the "
            "BMCU's /dev/serial/by-id/ path.\n\n"
            "- The BMCU must run BMCU-Klipper's firmware 1.0.4, and BMCU-Klipper's own "
            "[bmcu] Klipper module must not be loaded alongside AFC.\n\n"
        )
        if ctx.is_snapmaker:
            message += (
                "- On the Snapmaker U1, set tool_stn: 50, tool_stn_unload: 120 and "
                "tool_unload_speed: 10 in the [AFC_extruder] the BMCU feeds (e2 in the "
                "template).\n\n"
                "- Klipper runs as lava on the U1, which cannot open the BMCU's USB serial "
                "port by default. As root, put these two lines in "
                f"{U1_SERIAL_RULE}:\n"
                f"  {U1_SERIAL_RULE_LINES[0]}\n"
                f"  {U1_SERIAL_RULE_LINES[1]}\n"
                "  then run udevadm control --reload-rules and udevadm trigger, or replug "
                "the BMCU.\n\n"
            )
        message += (
            "- After the first boot, with the BMCU's channels empty, run "
            "AFC_BMCU_CALIBRATE_BUFFER UNIT=BMCU_1 once and follow the steps it prints.\n\n"
            "- Then insert the spools and run CALIBRATE_AFC LANE=<lane> on each lane. It "
            "measures the lane's dist_hub, the distance from the BMCU to the merger. If it "
            "cannot find the merger, measure that distance and run AFC_BMCU_SET_MERGER_DIST "
            "LANE=<lane> DISTANCE=<mm>. Staged filament stops at the merger, dist_hub from "
            "the BMCU.\n\n"
            "- Last, run CALIBRATE_AFC BOWDEN=<lane> on one lane with a spool inserted.\n  "
        )
        return message

    def additional_options(self) -> List[UnitOption]:
        """
        The name option of the additional-unit screen.

        :return List[UnitOption]: the options
        """
        return [NameOption("BMCU Name", additional_prompt=True)]

    def on_select(self, sel: UnitSelection) -> None:
        """
        BMCU always uses a toolhead sensor and needs no mechanical buffer by default.

        :param sel: the user's unit choices, updated in place
        """
        sel.toolhead_sensor = "Sensor"
        sel.buffer_type = "None"
