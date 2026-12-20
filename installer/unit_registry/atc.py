# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
"""Generate the ATC hardware file."""
from __future__ import annotations

from pathlib import Path
from string import Template
from typing import List

TEMPLATE_DIR = Path(__file__).resolve().parent / "atc_templates"


def _render(name: str, **values: object) -> str:
    """
    Fill in one template file.

    :param name: template file name without the `.tmpl` suffix
    :param values: placeholder values
    :return str: the rendered text
    """
    text = (TEMPLATE_DIR / f"{name}.tmpl").read_text()
    return Template(text).substitute(**values)


def tool_extruder_name(index: int) -> str:
    """
    The klipper extruder section a tool uses: `extruder` for the first, then `extruder1`...

    :param index: 0 based tool number
    :return str: the extruder section name
    """
    return "extruder" if index == 0 else f"extruder{index}"


def render_atc_config(unit_name: str, num_tools: int) -> str:
    """
    The text of `AFC_Hardware.cfg` for an ATC with the given number of tools.

    :param unit_name: name of the `[AFC_Toolchanger]` section the tools belong to
    :param num_tools: number of tools, each one gets an `[AFC_extruder]` section
    :return str: the rendered hardware file
    """
    parts: List[str] = [_render("header"), _render("unit", unit_name=unit_name)]
    for index in range(num_tools):
        parts.append("\n")
        parts.append(
            _render("tool", unit_name=unit_name, extruder_name=tool_extruder_name(index))
        )
    return "".join(parts)
