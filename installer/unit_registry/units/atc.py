# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
"""ATC."""
from __future__ import annotations

import tempfile
from pathlib import Path
from typing import List

from installer.platform_core.console import Console, Prompter
from installer.platform_core.context import Context
from installer.platform_core.fsops import safe_copy
from installer.unit_registry.base import UnitType
from installer.unit_registry.atc import (
    tool_extruder_name,
    render_atc_config,
)
from installer.unit_registry.options import (
    ATC_TOOL_OPTIONS,
    ChoiceOption,
    NameOption,
    UnitOption,
)
from installer.unit_registry.selection import UnitSelection

DEFAULT_UNIT_NAME = "Tools"


class Atc(UnitType):
    """
    An ATC toolhead that swaps tools, each with its own klipper extruder, on one shared motor.

    The hardware file is generated for the chosen number of tools. The klipper extruder
    sections live in the user's printer config, so the install message lists the missing ones.
    """

    display_name = "ATC"
    key = "ATC"
    additional_name_prefix = "Tools"
    buffer_selectable = False
    ramming_supported = False
    toolhead_setup = False
    additional_supported = False

    @property
    def default_name(self) -> str:
        """
        The toolchanger name an ATC starts with, `Tools`.

        :return str: the default unit name
        """
        return DEFAULT_UNIT_NAME

    def copy_files(
        self, ctx: Context, console: Console, prompter: Prompter, sel: UnitSelection
    ) -> None:
        """
        Generate the hardware file for the chosen number of tools.

        A name still at the generic install default `Turtle_1` becomes `Tools` (this updates
        the selection). An existing hardware file is only replaced if the user agrees.

        :param ctx: installer context
        :param console: where messages go
        :param prompter: used when the hardware file already exists
        :param sel: the user's unit choices, modified in place
        """
        if sel.unit_name == "Turtle_1":
            sel.unit_name = DEFAULT_UNIT_NAME
        text = render_atc_config(sel.unit_name, sel.atc_tools)
        with tempfile.TemporaryDirectory() as workdir:
            generated = Path(workdir) / "AFC_Hardware.cfg"
            generated.write_text(text)
            safe_copy(ctx, console, prompter, generated, ctx.afc_config_dir / "AFC_Hardware.cfg")

    def message(self, ctx: Context, sel: UnitSelection) -> str:
        """
        What is left to configure: the klipper extruders and the dock positions and gcode.

        :param ctx: installer context
        :param sel: the user's unit choices
        :return str: the message
        """
        from installer.unit_registry.extruders import find_printer_extruders

        existing = set(find_printer_extruders(ctx))
        missing = [
            name
            for name in (tool_extruder_name(i) for i in range(sel.atc_tools))
            if name not in existing
        ]
        message = (
            "\n- Set the detection_pin, the dock positions (params_park_x/y/z) and the dock "
            "params (params_safe_y, params_fast_speed, params_path_speed, params_dropoff_path "
            f"and params_pickup_path) in {ctx.afc_config_dir}/AFC_Hardware.cfg\n"
        )
        if missing:
            message += (
                f"\n- Add a klipper section to your printer config for: {', '.join(missing)}. "
                "[extruder] keeps the shared motor, so the others need a heater and sensor "
                "but no step_pin, dir_pin or rotation_distance.\n  "
            )
        return message

    def install_options(self) -> List[UnitOption]:
        """
        The name and number of tools on the install screen.

        :return List[UnitOption]: the options
        """
        return [
            NameOption("Toolchanger Name"),
            ChoiceOption(
                "Tool Count", "atc_tools", ATC_TOOL_OPTIONS, cast=int
            ),
        ]
