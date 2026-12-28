# AFCProject Automated Filament Changer Software
#
# Copyright (C) 2024-2026 Armored Turtle
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from __future__ import annotations

from typing import TYPE_CHECKING

from afc_lib.utils.common import ERROR_STR
from afc_lib.utils.config import get_led_color, section_in_config
from afc_lib.utils.logger import AFC_logger, AFC_QueueListener
from afc_lib.utils.print_metadata import AFC_PrintFileMetaData
from afc_lib.utils.strings import check_and_return, natural_sort_key
from afc_lib.utils.tool_change import (ATC_DEFAULT_TEMPLATES, ATC_DROPOFF_GCODE, ATC_PICKUP_GCODE,
                                       DEFAULT_RESTORE_GCODE, DETECT_ABSENT, DETECT_PRESENT,
                                       DETECT_UNAVAILABLE, RESTORE_AXES, parse_restore_axes)

if TYPE_CHECKING:
    from afc_lib.utils.types import AFCGcmd as AFCGcmd

__all__ = [
    "AFC_PrintFileMetaData",
    "AFC_QueueListener",
    "AFC_logger",
    "ATC_DEFAULT_TEMPLATES",
    "ATC_DROPOFF_GCODE",
    "ATC_PICKUP_GCODE",
    "DEFAULT_RESTORE_GCODE",
    "DETECT_ABSENT",
    "DETECT_PRESENT",
    "DETECT_UNAVAILABLE",
    "ERROR_STR",
    "RESTORE_AXES",
    "check_and_return",
    "get_led_color",
    "natural_sort_key",
    "parse_restore_axes",
    "section_in_config",
]
