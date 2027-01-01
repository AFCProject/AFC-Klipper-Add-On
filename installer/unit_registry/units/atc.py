# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
"""ATC."""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import List, Mapping, Optional

from installer.platform_core.console import Console, Prompter
from installer.platform_core.context import Context
from installer.platform_core.fsops import safe_copy
from installer.unit_registry.base import UnitType
from installer.unit_registry.atc import (
    hydra_extruder_names,
    render_atc_config,
    tool_extruder_name,
    trim_hydra_config,
)
from installer.unit_registry.options import (
    ATC_BOARD_TYPES,
    ATC_MAX_TOOLS,
    ChoiceOption,
    NameOption,
    NumberOption,
    UnitOption,
)
from installer.unit_registry.selection import UnitSelection

DEFAULT_UNIT_NAME = "Tools"


class Atc(UnitType):
    """
    An ATC toolhead that swaps tools, each with its own klipper extruder, on one shared motor.

    The config file is generated for the chosen number of tools. The klipper extruder
    sections live in the user's printer config, so the install message lists the missing ones.
    """

    display_name = "ATC"
    key = "ATC"
    additional_name_prefix = "Tools"
    buffer_selectable = False
    ramming_supported = False
    toolhead_setup = False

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
        Generate the hardware file for the chosen number of tools, and copy the board files.

        A name still at the generic install default `Turtle_1` becomes `Tools` (this updates
        the selection). An existing file is only replaced if the user agrees.

        :param ctx: installer context
        :param console: where messages go
        :param prompter: used when a destination file already exists
        :param sel: the user's unit choices, modified in place
        """
        if sel.unit_name == "Turtle_1":
            sel.unit_name = DEFAULT_UNIT_NAME
        self._write_config(ctx, console, prompter, sel, "AFC_Hardware.cfg")

    def install_additional(
        self, ctx: Context, console: Console, prompter: Prompter, sel: UnitSelection
    ) -> None:
        """
        Generate `AFC_<name>.cfg`, and copy the board files.

        `AFC_Hardware.cfg` is not touched. Its `[AFC_extruder]` sections that are also tools
        get their toolchanger options from the new file.

        :param ctx: installer context
        :param console: where messages go
        :param prompter: used when a destination file already exists
        :param sel: the user's unit choices
        """
        from installer.unit_registry.extruders import find_afc_extruder_sections

        existing = {target: name for name, target in find_afc_extruder_sections(ctx).items()}
        self._write_config(ctx, console, prompter, sel, f"AFC_{sel.unit_name}.cfg", existing)

    def _write_config(
        self, ctx: Context, console: Console, prompter: Prompter, sel: UnitSelection,
        file_name: str, existing: Optional[Mapping[str, str]] = None,
    ) -> None:
        """
        Write the generated config file, and the board files if a board is selected.

        :param ctx: installer context
        :param console: where messages go
        :param prompter: used when a destination file already exists
        :param sel: the user's unit choices
        :param file_name: name of the generated file in the AFC config directory
        :param existing: `[AFC_extruder]` sections to add to, by the klipper extruder they target
        """
        hydra = sel.atc_board_type == "Hydra"
        text = render_atc_config(sel.unit_name, sel.atc_tools, hydra, existing)
        with tempfile.TemporaryDirectory() as workdir:
            generated = Path(workdir) / file_name
            generated.write_text(text)
            safe_copy(ctx, console, prompter, generated, ctx.afc_config_dir / file_name)
        if hydra:
            self._copy_hydra(ctx, console, prompter, sel)

    def additional_refusal(self, ctx: Context, sel: UnitSelection) -> Optional[str]:
        """
        Refuse an ATC next to another toolchanger, since both would use the same extruders, and
        a name that would give its config file the name of an existing or the Hydra board file.

        :param ctx: installer context
        :param sel: the user's unit choices
        :return Optional[str]: the reason, or None if the ATC can be added
        """
        from installer.unit_registry.extruders import find_toolchanger

        toolchanger = find_toolchanger(ctx)
        if toolchanger is not None:
            return f"Toolchanger {toolchanger} is already installed, only one is supported."
        file_name = f"AFC_{sel.unit_name}.cfg"
        if (ctx.afc_config_dir / file_name).exists():
            return f"{file_name} already exists, please choose another name."
        if (sel.atc_board_type == "Hydra"
            and sel.unit_name == "Hydra"):
            return "The name Hydra is used by the Hydra board file, please choose another name."
        return None

    def _copy_hydra(
        self, ctx: Context, console: Console, prompter: Prompter, sel: UnitSelection
    ) -> None:
        """
        Copy the Hydra mcu file, and its board file with only the hotends that have a tool.

        :param ctx: installer context
        :param console: where messages go
        :param prompter: used when a destination file already exists
        :param sel: the user's unit choices
        """
        cfg = ctx.afc_config_dir
        safe_copy(ctx, console, prompter, ctx.afc_path / "config" / "mcu" / "Hydra.cfg",
                  cfg / "mcu" / "Hydra.cfg")
        with tempfile.TemporaryDirectory() as workdir:
            board = Path(workdir) / "AFC_Hydra.cfg"
            shutil.copy(ctx.afc_path / "templates" / "AFC_Hydra.cfg", board)
            trim_hydra_config(board, sel.atc_tools)
            safe_copy(ctx, console, prompter, board, cfg / "AFC_Hydra.cfg")

    def message(self, ctx: Context, sel: UnitSelection) -> str:
        """
        What is left to configure: the klipper extruders and the dock positions and gcode.

        :param ctx: installer context
        :param sel: the user's unit choices
        :return str: the message
        """
        return self._setup_steps(ctx, sel, "AFC_Hardware.cfg")

    def additional_message(self, ctx: Context, sel: UnitSelection) -> str:
        """
        What is left to configure, and how the tools relate to the lanes of the other units.

        :param ctx: installer context
        :param sel: the user's unit choices
        :return str: the message
        """
        file_name = f"AFC_{sel.unit_name}.cfg"
        return (
            f"{sel.unit_name} created successfully.\n"
            f"{self._setup_steps(ctx, sel, file_name)}"
            "\n- Your lanes still feed the same extruder as before. To feed another tool, set "
            "extruder in the lane or its unit to that tool, and change its pin_tool_start in "
            f"{ctx.afc_config_dir}/{file_name} from virtual to a sensor pin or buffer.\n"
        )

    def _setup_steps(self, ctx: Context, sel: UnitSelection, file_name: str) -> str:
        """
        The klipper extruders, dock options and board settings that are left to configure.

        :param ctx: installer context
        :param sel: the user's unit choices
        :param file_name: name of the generated file in the AFC config directory
        :return str: the steps
        """
        from installer.unit_registry.extruders import find_printer_extruders

        existing = set(find_printer_extruders(ctx))
        hydra = sel.atc_board_type == "Hydra"
        if hydra:
            existing.update(hydra_extruder_names(sel.atc_tools))
        missing = [
            name
            for name in (tool_extruder_name(i) for i in range(sel.atc_tools))
            if name not in existing
        ]
        message = (
            "\n- Set the detection_pin, the dock positions (params_park_x/y/z) and the dock "
            "params (params_safe_y, params_fast_speed, params_path_speed, params_dropoff_path "
            f"and params_pickup_path) in {ctx.afc_config_dir}/{file_name}\n"
        )
        if hydra:
            message += (
                "\n- Set the serial or CAN bus id and the sensor_type of every hotend in "
                f"{ctx.afc_config_dir}/AFC_Hydra.cfg\n"
                "\n- Keep only the motor options of [extruder] in your printer config, the Hydra "
                "file has its heater and sensor. Remove any [extruder1] and up that it also has.\n"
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
        The name, number of tools and heater board on the install screen.

        :return List[UnitOption]: the options
        """
        return [NameOption("Toolchanger Name"), *self._hardware_options()]

    def additional_options(self) -> List[UnitOption]:
        """
        The name, number of tools and heater board on the additional-unit screen.

        :return List[UnitOption]: the options
        """
        return [NameOption("Toolchanger Name", additional_prompt=True), *self._hardware_options()]

    def _hardware_options(self) -> List[UnitOption]:
        """
        The tool count and board choices shared by both install screens.

        :return List[UnitOption]: the hardware options
        """
        return [
            NumberOption("Tool Count", "atc_tools", 1, ATC_MAX_TOOLS, flag="tools"),
            ChoiceOption("Heater Board", "atc_board_type", ATC_BOARD_TYPES, flag="board"),
        ]
