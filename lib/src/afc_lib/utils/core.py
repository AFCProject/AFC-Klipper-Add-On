# AFCProject Automated Filament Changer Software
#
# Copyright (C) 2024-2026 Armored Turtle
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from __future__ import annotations

from typing import TYPE_CHECKING, Literal, Union

if TYPE_CHECKING:
    from gcode import GCodeCommand

    # Command context a gcode script is run through: a real gcmd, "callback"
    # for a true async context with no held mutex (hardware/sensor
    # callbacks, reactor timers, deferred completion callbacks), "sub_command" for an event handler
    # fired synchronously from inside another command's own gcode context, which can't release the
    # mutex until this call stack returns to it, or "force_acquire" for a true async context (same
    # as "callback") whose script must always go through gcode.run_script() itself rather than any
    # gcmd-aware path, regardless of Kalico's run_script_from_command capability.
    AFCGcmd = Union[GCodeCommand, Literal["callback", "sub_command", "force_acquire"]]

ERROR_STR = "Error trying to import {import_lib}, please rerun install-afc.sh script in your AFC-Klipper-Add-On directory then restart klipper\n\n{trace}"
