# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
"""Installing a unit from the long command line flags, without showing the menus."""
from __future__ import annotations

from typing import NoReturn, Set

from installer.cli import SCOPE_ADDITIONAL, SCOPE_FIRST, TOGGLE_FLAGS, flag_names, flag_values
from installer.platform_core.console import ask_until
from installer.platform_core.errors import InstallerExit
from installer.ui_menus.additional_options_menu import AdditionalOptionsMenu
from installer.ui_menus.navigation import MenuDeps
from installer.ui_menus.state import MenuState
from installer.ui_menus.unit_type_menu import ADDITIONAL, INSTALL, UnitTypeMenu
from installer.unit_registry.base import UnitType
from installer.unit_registry.buffers import list_existing_buffers
from installer.unit_registry.extruders import find_printer_extruders
from installer.unit_registry.naming import check_existing_unit_installed, valid_unit_name
from installer.unit_registry.options import NameOption
from installer.unit_registry.registry import UNIT_TYPES

_FIRST_ONLY = flag_names(SCOPE_FIRST)
_ADDITIONAL_ONLY = flag_names(SCOPE_ADDITIONAL)
_TOOLHEAD = {value: value.capitalize() for value in flag_values("toolhead")}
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


def _unit_flags() -> Set[str]:
    """
    The flags some unit declares on one of its options, such as `--board`.

    :return Set[str]: the flag names
    """
    return {flag for unit in UNIT_TYPES for flag in unit.flag_options()}


def _apply_unit_flags(state: MenuState, deps: MenuDeps, unit: UnitType) -> None:
    """
    Store the flags the unit declares on its options, such as the board or the lane count.

    :param state: menu state
    :param deps: menu collaborators
    :param unit: the unit being installed
    """
    answers = state.ctx.answers
    sel = state.selection
    options = unit.flag_options()
    declared = _unit_flags()
    for flag in answers:
        if (flag in declared
            and flag not in options):
            _fail(deps, f"--{flag} does not apply to {unit.key}.")
    given = [(flag, option) for flag, option in options.items() if flag in answers]
    # set them all before checking, so a lane count meets the board whatever order they came in
    for flag, option in given:
        if answers[flag] in option.choices:
            setattr(sel, option.attr, option.cast(answers[flag]))
    for flag, option in given:
        allowed = option.choices_for(sel)
        if answers[flag] not in allowed:
            _fail(deps, f"--{flag} for {unit.key} must be one of: {', '.join(allowed)}")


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


def _apply_sensor_and_buffer(state: MenuState, deps: MenuDeps, unit: UnitType) -> None:
    """
    Store the toolhead sensor or ramming choice and the buffer for a first install, and stop
    on a flag the unit or the other flags rule out.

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


def _ask_sensor_and_buffer(state: MenuState, deps: MenuDeps, unit: UnitType) -> None:
    """
    Ask for the buffer ramming needs and the toolhead sensor pin, when the flags left
    them unknown.

    :param state: menu state
    :param deps: menu collaborators
    :param unit: the unit being installed
    """
    sel = state.selection
    if (unit.buffer_selectable
        and sel.toolhead_sensor == "Ramming"
        and sel.buffer_type in ("Unknown", "None")):
        choices = [option for option in unit.additional_buffer_options if option != "None"]
        sel.buffer_type = ask_until(
            deps.prompter, f"Ramming requires a buffer type ({', '.join(choices)}): ",
            lambda answer: answer in choices)
    if sel.toolhead_sensor == "Sensor":
        sel.toolhead_sensor_pin = (state.ctx.answers.get("sensor-pin")
                                   or ask_until(deps.prompter, _PIN_PROMPT, bool))


def _install_first(state: MenuState, deps: MenuDeps, unit: UnitType) -> None:
    """
    Install the first unit from the flags.

    :param state: menu state, `message` is set
    :param deps: menu collaborators
    :param unit: the unit being installed
    """
    answers = state.ctx.answers
    needs_additional = [flag for flag in _ADDITIONAL_ONLY if flag in answers]
    if needs_additional:
        _fail(deps, f"--{needs_additional[0]} needs --additional.")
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
    _ask_sensor_and_buffer(state, deps, unit)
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
    refusal = unit.additional_refusal(state.ctx)
    if refusal is not None:
        _fail(deps, refusal)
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
