# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
"""Generate the ATC config file and fit the Hydra board file to the tools."""
from __future__ import annotations

from pathlib import Path
from string import Template
from typing import List, Mapping, Optional

from installer.config_editor.blocks import remove_section_block, set_key_in_section
from installer.config_editor.sections import delete_section

TEMPLATE_DIR = Path(__file__).resolve().parent / "atc_templates"
HYDRA_HOTENDS = 8
_OWN_SENSOR_OPTIONS = """\
# No toolhead filament sensor, and filament is loaded and unloaded by hand. Klipper won't start
# with virtual if AFC lanes feed this tool, set pin_tool_start to a sensor pin or buffer instead.
pin_tool_start: virtual
standalone_auto_load_unload: False"""
_SHARED_SENSOR_OPTIONS = """\
# Klipper merges this with the section of the same name that is already in your config. Its
# pin_tool_start and tool_stn values stay there, don't repeat them here."""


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


def tool_led_options(index: int, hydra: bool) -> str:
    """
    The status LED options of a tool, commented out if the Hydra board has no LED for it.

    :param index: 0 based tool number
    :param hydra: True if the tools are connected to a Hydra board
    :return str: the option lines, without a newline at the end
    """
    if hydra and index < HYDRA_HOTENDS:
        return f"led_name: neopixel tool_{index}\nstatus_led_idx: 1"
    return "#led_name: neopixel <name>\n#status_led_idx: 1"


def tool_sensor_options(shared: bool) -> str:
    """
    The filament sensor options of a tool, only a note if its section already exists elsewhere.

    :param shared: True if another file already defines the `[AFC_extruder]` section
    :return str: the option lines, without a newline at the end
    """
    return _SHARED_SENSOR_OPTIONS if shared else _OWN_SENSOR_OPTIONS


def _tool_section_name(extruder: str, sections: Mapping[str, str]) -> str:
    """
    The `[AFC_extruder]` section of a tool: the one that already targets its extruder, otherwise
    a new one named after the extruder.

    :param extruder: klipper extruder the tool uses
    :param sections: existing section names by the klipper extruder they target
    :return str: the section name, prefixed with `atc_` if another extruder's section has it
    """
    if extruder in sections:
        return sections[extruder]
    name = extruder
    while name in sections.values():
        name = f"atc_{name}"
    return name


def render_atc_config(unit_name: str, num_tools: int, hydra: bool = False,
                      existing: Optional[Mapping[str, str]] = None) -> str:
    """
    The text of the config file for an ATC with the given number of tools.

    :param unit_name: name of the `[AFC_Toolchanger]` section the tools belong to
    :param num_tools: number of tools, each one gets an `[AFC_extruder]` section
    :param hydra: True to use the LEDs of `AFC_Hydra.cfg` as the status LEDs of the tools
    :param existing: `[AFC_extruder]` sections already in the config by the klipper extruder they
        target. A tool on one of these adds to that section instead of defining its own.
    :return str: the rendered config file
    """
    sections = existing or {}
    parts: List[str] = [_render("header"), _render("unit", unit_name=unit_name)]
    for index in range(num_tools):
        extruder = tool_extruder_name(index)
        shared = extruder in sections
        section_name = _tool_section_name(extruder, sections)
        sensor_options = tool_sensor_options(shared)
        if (not shared
            and section_name != extruder):
            sensor_options = f"extruder_name: {extruder}\n{sensor_options}"
        parts.append("\n")
        parts.append(
            _render("tool", unit_name=unit_name, section_name=section_name,
                    sensor_options=sensor_options,
                    led_options=tool_led_options(index, hydra))
        )
    return "".join(parts)


def hydra_extruder_names(num_tools: int) -> List[str]:
    """
    The klipper extruder sections a Hydra board provides, at most one per heater output.

    :param num_tools: number of tools
    :return List[str]: the extruder section names
    """
    return [tool_extruder_name(index) for index in range(min(num_tools, HYDRA_HOTENDS))]


def trim_hydra_config(path: Path, num_tools: int) -> None:
    """
    Remove the hotends without a tool, since Klipper stops at an unconnected thermistor.

    :param path: copy of `AFC_Hydra.cfg`, edited in place
    :param num_tools: number of tools
    """
    names = hydra_extruder_names(num_tools)
    for index in range(len(names), HYDRA_HOTENDS):
        delete_section(path, tool_extruder_name(index))
        # delete_section would leave the commented out tachometer options behind
        remove_section_block(path, f"[heater_fan he{index}_fan]")
        delete_section(path, f"neopixel tool_{index}")
    set_key_in_section(path, "[controller_fan hydra_fan]", "heater", ", ".join(names))
