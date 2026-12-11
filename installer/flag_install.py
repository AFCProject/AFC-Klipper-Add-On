# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
"""Installing a unit from the long command line flags, without showing the menus."""
from __future__ import annotations

from typing import Dict, NoReturn, Tuple

from installer.cli import TOGGLE_FLAGS
from installer.platform_core.errors import InstallerExit
from installer.ui_menus.additional_options_menu import AdditionalOptionsMenu
from installer.ui_menus.navigation import MenuDeps
from installer.ui_menus.state import MenuState
from installer.ui_menus.unit_type_menu import ADDITIONAL, INSTALL, UnitTypeMenu
from installer.unit_registry.base import UnitType
from installer.unit_registry.buffers import list_existing_buffers
from installer.unit_registry.extruders import find_printer_extruders
from installer.unit_registry.naming import check_existing_unit_installed, valid_unit_name
from installer.unit_registry.options import (
    ACE_UNIT_TYPES,
    CLAYMORE_BOARD_TYPES,
    EMU_BOARD_TYPES,
    EMU_EMB_C_LANE_OPTIONS,
    EMU_LANE_OPTIONS,
    HTLF_BOARD_TYPES,
    NIGHTOWL_BOARD_TYPES,
    QB_BOARD_TYPES,
    QB_MOTOR_TYPES,
    NameOption,
)
from installer.unit_registry.registry import UNIT_TYPES

# unit key -> flag -> the selection attribute it sets and its allowed values
_UNIT_FLAGS: Dict[str, Dict[str, Tuple[str, Tuple[str, ...]]]] = {
    "HTLF": {"board": ("htlf_board_type", HTLF_BOARD_TYPES)},
    "NightOwl": {"board": ("nightowl_board_type", NIGHTOWL_BOARD_TYPES)},
    "Claymore": {"board": ("claymore_board_type", CLAYMORE_BOARD_TYPES)},
    "QuattroBox": {"board": ("qb_board_type", QB_BOARD_TYPES),
                   "motor": ("qb_motor_type", QB_MOTOR_TYPES)},
    "EMU": {"board": ("emu_board_type", EMU_BOARD_TYPES),
            "lanes": ("emu_num_lanes", EMU_LANE_OPTIONS)},
    "ACE": {"ace-type": ("ace_unit_type", ACE_UNIT_TYPES)},
}
_UNIT_FLAG_NAMES = ("board", "motor", "lanes", "ace-type")
_FIRST_ONLY = ("toolhead", "sensor-pin", *TOGGLE_FLAGS)
_TOOLHEAD = {"sensor": "Sensor", "ramming": "Ramming"}
_PIN_PROMPT = "Enter toolhead sensor pin (Example: nhk:gpio13): "


def _fail(deps: MenuDeps, message: str) -> NoReturn:
    """
    Print an error and stop the installer.

    :param deps: menu collaborators
    :param message: what is wrong
    :raises InstallerExit: always, with code 1
    """
    deps.console.print_msg("ERROR", message)
    raise InstallerExit(1)


def _find_unit(deps: MenuDeps, key: str) -> UnitType:
    """
    The unit type named by `--unit`.

    :param deps: menu collaborators
    :param key: unit key
    :return UnitType: the unit type
    """
    for unit in UNIT_TYPES:
        if unit.key == key:
            return unit
    keys = ", ".join(unit.key for unit in UNIT_TYPES)
    _fail(deps, f"Unknown unit '{key}'. Choose one of: {keys}")


def _apply_unit_flags(state: MenuState, deps: MenuDeps, unit: UnitType) -> None:
    """
    Store the board, motor, lane count and ACE version flags on the selection.

    :param state: menu state
    :param deps: menu collaborators
    :param unit: the unit being installed
    """
    answers = state.ctx.answers
    sel = state.selection
    allowed_flags = _UNIT_FLAGS.get(unit.key, {})
    for flag in _UNIT_FLAG_NAMES:
        if flag not in answers:
            continue
        if flag not in allowed_flags:
            _fail(deps, f"--{flag} does not apply to {unit.key}.")
        attr, choices = allowed_flags[flag]
        value = answers[flag]
        if value not in choices:
            _fail(deps, f"--{flag} for {unit.key} must be one of: {', '.join(choices)}")
        setattr(sel, attr, int(value) if flag == "lanes" else value)
    if (unit.key == "EMU"
        and sel.emu_board_type == "EMB_C"
        and "lanes" in answers
        and answers["lanes"] not in EMU_EMB_C_LANE_OPTIONS):
        _fail(deps, f"--lanes on EMB_C must be one of: {', '.join(EMU_EMB_C_LANE_OPTIONS)}")


def _apply_extruder(state: MenuState, deps: MenuDeps) -> None:
    """
    Store the `--extruder` flag on the selection.

    :param state: menu state
    :param deps: menu collaborators
    """
    value = state.ctx.answers.get("extruder")
    if value is None:
        return
    extruders = find_printer_extruders(state.ctx)
    if value not in extruders:
        _fail(deps, f"--extruder must be one of: {', '.join(extruders)}")
    state.selection.extruder = value


def _apply_name(state: MenuState, deps: MenuDeps) -> None:
    """
    Store the `--name` flag on the selection.

    :param state: menu state
    :param deps: menu collaborators
    """
    name = state.ctx.answers.get("name")
    if name is None:
        return
    if not valid_unit_name(name):
        _fail(deps, f"'{name}' is not a valid unit name: use up to 24 of a-z, A-Z, 0-9, - and _")
    state.selection.unit_name = name
    state.selection.turtle_renamed = True


def _check_buffer(deps: MenuDeps, unit: UnitType, value: str) -> None:
    """
    Stop if the unit does not offer this buffer type.

    :param deps: menu collaborators
    :param unit: the unit being installed
    :param value: buffer type
    """
    if value not in unit.additional_buffer_options:
        options = ", ".join(unit.additional_buffer_options)
        _fail(deps, f"--buffer for {unit.key} must be one of: {options}")


def _ask_buffer(deps: MenuDeps, unit: UnitType) -> str:
    """
    Ask until a buffer type is given, for ramming without one.

    :param deps: menu collaborators
    :param unit: the unit being installed
    :return str: the buffer type
    """
    choices = [option for option in unit.additional_buffer_options if option != "None"]
    while True:
        answer = deps.prompter.ask(f"Ramming requires a buffer type ({', '.join(choices)}): ")
        if answer is None:
            raise InstallerExit(1)
        if answer.strip() in choices:
            return answer.strip()


def _ask_sensor_pin(deps: MenuDeps) -> str:
    """
    Ask until a toolhead sensor pin is given.

    :param deps: menu collaborators
    :return str: the pin
    """
    while True:
        answer = deps.prompter.ask(_PIN_PROMPT)
        if answer is None:
            raise InstallerExit(1)
        if answer.strip():
            return answer.strip()


def _apply_sensor_and_buffer(state: MenuState, deps: MenuDeps, unit: UnitType) -> None:
    """
    Settle the toolhead sensor or ramming choice, the buffer and the sensor pin for a first
    install, asking for whatever is still unknown.

    :param state: menu state
    :param deps: menu collaborators
    :param unit: the unit being installed
    """
    answers = state.ctx.answers
    sel = state.selection
    if "toolhead" in answers:
        wanted = _TOOLHEAD[answers["toolhead"]]
        if (wanted == "Ramming"
            and not unit.ramming_supported):
            _fail(deps, f"{unit.key} always uses a toolhead sensor.")
        if wanted != sel.toolhead_sensor:
            sel.toolhead_sensor = wanted
            unit.after_sensor_change(sel)
    buffer = answers.get("buffer")
    if buffer is not None:
        if not unit.buffer_selectable:
            _fail(deps, f"{unit.key} has no buffer choice.")
        _check_buffer(deps, unit, buffer)
        if (buffer == "None"
            and sel.toolhead_sensor == "Ramming"):
            _fail(deps, "Ramming requires a buffer.")
        sel.buffer_type = buffer
    if ("sensor-pin" in answers
        and sel.toolhead_sensor != "Sensor"):
        _fail(deps, "--sensor-pin needs --toolhead sensor.")
    if (unit.buffer_selectable
        and sel.toolhead_sensor == "Ramming"
        and sel.buffer_type in ("Unknown", "None")):
        sel.buffer_type = _ask_buffer(deps, unit)
    if sel.toolhead_sensor == "Sensor":
        sel.toolhead_sensor_pin = answers.get("sensor-pin") or _ask_sensor_pin(deps)


def _install_first(state: MenuState, deps: MenuDeps, unit: UnitType) -> None:
    """
    Install the first unit from the flags.

    :param state: menu state, `message` is set
    :param deps: menu collaborators
    :param unit: the unit being installed
    """
    answers = state.ctx.answers
    if ("share-buffer" in answers
        or "box-uid" in answers):
        _fail(deps, "--share-buffer and --box-uid need --additional.")
    if ("name" in answers
        and not any(isinstance(option, NameOption) for option in unit.install_options())):
        _fail(deps, f"--name does not apply to a first install of {unit.key}.")
    _apply_unit_flags(state, deps, unit)
    UnitTypeMenu(state, deps, INSTALL).choose(UNIT_TYPES.index(unit) + 1)
    _apply_name(state, deps)
    _apply_extruder(state, deps)
    for flag, toggle in TOGGLE_FLAGS.items():
        if flag in answers:
            state.toggles[toggle] = answers[flag] == "on"
    _apply_sensor_and_buffer(state, deps, unit)
    deps.actions.install(state)


def _apply_additional_buffer(state: MenuState, deps: MenuDeps, unit: UnitType) -> None:
    """
    Store the buffer flags for an additional unit.

    :param state: menu state
    :param deps: menu collaborators
    :param unit: the unit being added
    """
    buffer = state.ctx.answers.get("buffer")
    shared = state.ctx.answers.get("share-buffer")
    if (buffer is None
        and shared is None):
        return
    if not unit.additional_buffer_supported:
        _fail(deps, f"{unit.key} has no buffer choice.")
    if buffer is not None:
        _check_buffer(deps, unit, buffer)
        state.selection.additional_buffer_type = buffer
    if shared is None:
        return
    if buffer not in (None, "None"):
        _fail(deps, "--share-buffer cannot be used with a unit's own --buffer.")
    existing = list_existing_buffers(state.ctx)
    if shared not in existing:
        _fail(deps, f"--share-buffer must be one of: {', '.join(existing)}")
    state.selection.additional_buffer_type = "None"


def _install_additional(state: MenuState, deps: MenuDeps, unit: UnitType) -> None:
    """
    Add another unit from the flags.

    :param state: menu state, `message` is set
    :param deps: menu collaborators
    :param unit: the unit being added
    """
    answers = state.ctx.answers
    refused = [flag for flag in _FIRST_ONLY if flag in answers]
    if refused:
        _fail(deps, f"--{refused[0]} only applies to a first install.")
    if ("box-uid" in answers
        and unit.key != "CFS"):
        _fail(deps, "--box-uid only applies to CFS.")
    if not check_existing_unit_installed(state.ctx):
        _fail(deps, f"No existing unit installation found in {state.ctx.afc_config_dir}.")
    _apply_unit_flags(state, deps, unit)
    UnitTypeMenu(state, deps, ADDITIONAL).choose(UNIT_TYPES.index(unit) + 1)
    menu = AdditionalOptionsMenu(state, deps)
    _apply_name(state, deps)
    _apply_extruder(state, deps)
    _apply_additional_buffer(state, deps, unit)
    if menu.install() == "additional_options":
        _fail(deps, state.message)


def run_flag_install(state: MenuState, deps: MenuDeps) -> None:
    """
    Install the unit the flags describe, show the result and exit the way the menu does.

    :param state: menu state with the flags on its context
    :param deps: menu collaborators
    """
    unit = _find_unit(deps, state.ctx.answers["unit"])
    if "additional" in state.ctx.answers:
        _install_additional(state, deps, unit)
    else:
        _install_first(state, deps, unit)
    deps.console.write(f"{state.message}\n")
    deps.actions.exit(state)
