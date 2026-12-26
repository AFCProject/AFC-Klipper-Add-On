# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
"""Declarative unit options: what a unit type lets the user choose, with no menu code."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Callable, Tuple

from installer.platform_core.console import Console, Prompter, ask_until
from installer.platform_core.context import Context
from installer.unit_registry.selection import UnitSelection

HTLF_BOARD_TYPES: Tuple[str, ...] = ("ERB", "MMB_1.1", "MMB_1.0")
NIGHTOWL_BOARD_TYPES: Tuple[str, ...] = ("ERB_2.0", "OWLFC_Mini")
CLAYMORE_BOARD_TYPES: Tuple[str, ...] = ("AFC_Lite",)
QB_BOARD_TYPES: Tuple[str, ...] = ("MMB_1.0", "MMB_1.1", "MMB_2.0")
QB_MOTOR_TYPES: Tuple[str, ...] = ("NEMA_17", "NEMA_14")
EMU_LANE_OPTIONS: Tuple[str, ...] = ("1", "2", "3", "4", "5", "6", "7", "8")
EMU_EMB_C_LANE_OPTIONS: Tuple[str, ...] = ("2", "3", "4", "5")
EMU_BOARD_TYPES: Tuple[str, ...] = ("EBB", "SLB", "EMB_C")
ACE_UNIT_TYPES: Tuple[str, ...] = ("V1", "V2_Pro")
# Klipper only loads the sections extruder to extruder98
ATC_MAX_TOOLS = 99
ATC_BOARD_TYPES: Tuple[str, ...] = ("Hydra", "None")


class UnitOption(ABC):
    """One row on a unit's options screen."""

    label: str

    @abstractmethod
    def value(self, sel: UnitSelection) -> str:
        """
        The text shown after the label.

        :param sel: the user's unit choices
        :return str: the current value
        """

    @abstractmethod
    def activate(
        self, ctx: Context, console: Console, prompter: Prompter, sel: UnitSelection
    ) -> str:
        """
        Act on the user choosing this row (cycle a value or ask for one).

        :param ctx: installer context
        :param console: where prompts print
        :param prompter: where answers come from
        :param sel: the user's unit choices, updated in place
        :return str: the status message to show
        """


class ValueOption(UnitOption):
    """An option stored in one `UnitSelection` attribute, which a command line flag can set."""

    attr: str
    flag: str = ""

    def value(self, sel: UnitSelection) -> str:
        """
        The current value.

        :param sel: the user's unit choices
        :return str: the value as text
        """
        return str(getattr(sel, self.attr))

    @abstractmethod
    def store(self, sel: UnitSelection, answer: str) -> None:
        """
        Store a flag's value, or leave the selection alone when no selection allows it.

        :param sel: the user's unit choices, updated in place
        :param answer: the value given on the command line
        """

    @abstractmethod
    def allows(self, sel: UnitSelection, answer: str) -> bool:
        """
        Is this value allowed with the choices already made?

        :param sel: the user's unit choices
        :param answer: the value given on the command line
        :return bool: True if allowed
        """

    @abstractmethod
    def allowed_text(self, sel: UnitSelection) -> str:
        """
        The allowed values as an error message shows them.

        :param sel: the user's unit choices
        :return str: for example `one of: ERB, MMB_1.0`
        """


class ChoiceOption(ValueOption):
    """A value that steps through a fixed list each time it is chosen."""

    def __init__(
        self,
        label: str,
        attr: str,
        choices: Tuple[str, ...],
        cast: Callable[[str], object] = str,
        flag: str = "",
    ) -> None:
        """
        Create the option.

        :param label: row label, also used in the status message
        :param attr: the `UnitSelection` attribute that holds the value
        :param choices: the values to step through
        :param cast: converts a choice before it is stored, for example `int`
        :param flag: the long command line flag that sets this option, empty for none
        """
        self.label = label
        self.attr = attr
        self.choices = choices
        self.cast = cast
        self.flag = flag

    def choices_for(self, sel: UnitSelection) -> Tuple[str, ...]:
        """
        The values allowed with the choices already made.

        :param sel: the user's unit choices
        :return Tuple[str, ...]: the allowed values
        """
        return self.choices

    def activate(
        self, ctx: Context, console: Console, prompter: Prompter, sel: UnitSelection
    ) -> str:
        """
        Step to the choice after the current one, wrapping, or to the first if unknown.

        :param ctx: installer context
        :param console: unused
        :param prompter: unused
        :param sel: the user's unit choices, updated in place
        :return str: `<label>: <new value>`
        """
        current = self.value(sel)
        if current in self.choices:
            following = self.choices[(self.choices.index(current) + 1) % len(self.choices)]
        else:
            following = self.choices[0]
        setattr(sel, self.attr, self.cast(following))
        return f"{self.label}: {following}"


    def store(self, sel: UnitSelection, answer: str) -> None:
        """
        Store a flag's value if it is one of the choices.

        :param sel: the user's unit choices, updated in place
        :param answer: the value given on the command line
        """
        if answer in self.choices:
            setattr(sel, self.attr, self.cast(answer))

    def allows(self, sel: UnitSelection, answer: str) -> bool:
        """
        Is this one of the values allowed with the choices already made?

        :param sel: the user's unit choices
        :param answer: the value given on the command line
        :return bool: True if allowed
        """
        return answer in self.choices_for(sel)

    def allowed_text(self, sel: UnitSelection) -> str:
        """
        The allowed values as an error message shows them.

        :param sel: the user's unit choices
        :return str: `one of: <values>`
        """
        return f"one of: {', '.join(self.choices_for(sel))}"


class EmuLaneOption(ChoiceOption):
    """An EMU lane count limited by the selected board."""

    def choices_for(self, sel: UnitSelection) -> Tuple[str, ...]:
        """
        The lane counts supported by the selected board.

        :param sel: the user's unit choices
        :return Tuple[str, ...]: the allowed lane counts
        """
        if sel.emu_board_type == "EMB_C":
            return EMU_EMB_C_LANE_OPTIONS
        return EMU_LANE_OPTIONS

    def activate(self, ctx: Context, console: Console, prompter: Prompter,
                 sel: UnitSelection) -> str:
        """
        Cycle through the lane counts supported by the selected board.

        :param ctx: installer context
        :param console: where messages go
        :param prompter: unused
        :param sel: the user's unit choices, lane count is updated
        :return str: the selected lane count message
        """
        self.choices = self.choices_for(sel)
        return super().activate(ctx, console, prompter, sel)


class EmuBoardOption(ChoiceOption):
    """An EMU board choice that enforces the EMB-C lane limits."""

    def activate(self, ctx: Context, console: Console, prompter: Prompter,
                 sel: UnitSelection) -> str:
        """
        Cycle the board and limit EMB-C to two to five lanes.

        :param ctx: installer context
        :param console: where messages go
        :param prompter: unused
        :param sel: the user's unit choices, board and lane count are updated
        :return str: the selected board message
        """
        message = super().activate(ctx, console, prompter, sel)
        if sel.emu_board_type == "EMB_C":
            sel.emu_num_lanes = max(2, min(5, sel.emu_num_lanes))
        return message


class NumberOption(ValueOption):
    """A whole number the user types in."""

    def __init__(
        self, label: str, attr: str, minimum: int, maximum: int, flag: str = ""
    ) -> None:
        """
        Create the option.

        :param label: row label, also used in the prompt and the status message
        :param attr: the `UnitSelection` attribute that holds the number
        :param minimum: the lowest number allowed
        :param maximum: the highest number allowed
        :param flag: the long command line flag that sets this option, empty for none
        """
        self.label = label
        self.attr = attr
        self.minimum = minimum
        self.maximum = maximum
        self.flag = flag

    def store(self, sel: UnitSelection, answer: str) -> None:
        """
        Store a flag's value if it is a whole number in range.

        :param sel: the user's unit choices, updated in place
        :param answer: the value given on the command line
        """
        if self.allows(sel, answer):
            setattr(sel, self.attr, int(answer))

    def allowed_text(self, sel: UnitSelection) -> str:
        """
        The allowed range as an error message shows it.

        :param sel: unused
        :return str: `a whole number from <minimum> to <maximum>`
        """
        return f"a whole number from {self.minimum} to {self.maximum}"

    def allows(self, sel: UnitSelection, answer: str) -> bool:
        """
        Is this a whole number in range?

        :param sel: unused
        :param answer: the trimmed answer
        :return bool: True if allowed
        """
        return (answer.isascii()
                and answer.isdigit()
                and self.minimum <= int(answer) <= self.maximum)

    def activate(
        self, ctx: Context, console: Console, prompter: Prompter, sel: UnitSelection
    ) -> str:
        """
        Ask for a number until it is in range and store it. An empty answer keeps the current one.

        :param ctx: installer context
        :param console: where a rejected answer is explained
        :param prompter: where answers come from
        :param sel: the user's unit choices, updated in place
        :return str: `<label>: <number>`
        """
        def reject(answer: str) -> None:
            console.print_msg(
                "WARNING",
                f"Invalid input. Enter {self.allowed_text(sel)}.",
            )

        prompt = (f"Enter {self.label} ({self.minimum}-{self.maximum}, "
                  f"press enter to keep {self.value(sel)}): ")
        answer = ask_until(prompter, prompt,
                           lambda text: not text or self.allows(sel, text), reject)
        if answer:
            setattr(sel, self.attr, int(answer))
        return f"{self.label}: {self.value(sel)}"


class NameOption(UnitOption):
    """The unit's name, asked for with the standard name prompt."""

    def __init__(self, label: str, additional_prompt: bool = False) -> None:
        """
        Create the option.

        :param label: row label
        :param additional_prompt: use the additional-unit prompt (offers the lowest free name)
        """
        self.label = label
        self.additional_prompt = additional_prompt

    def value(self, sel: UnitSelection) -> str:
        """
        The current name.

        :param sel: the user's unit choices
        :return str: the unit name
        """
        return sel.unit_name

    def activate(
        self, ctx: Context, console: Console, prompter: Prompter, sel: UnitSelection
    ) -> str:
        """
        Ask for a name and store it. The empty answer is the unit type's default name.

        :param ctx: installer context
        :param console: where prompts print
        :param prompter: where answers come from
        :param sel: the user's unit choices, updated in place
        :return str: `Naming unit <name>`
        """
        from installer.unit_registry.naming import name_unit
        from installer.unit_registry.registry import name_additional_unit, unit_for

        if self.additional_prompt:
            return name_additional_unit(ctx, console, prompter, sel)
        unit = unit_for(sel.installation_type)
        if unit is None:
            return name_unit(console, prompter, sel)
        return name_unit(console, prompter, sel, unit.default_name)
