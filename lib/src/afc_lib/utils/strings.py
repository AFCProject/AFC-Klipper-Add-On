# AFCProject Automated Filament Changer Software
#
# Copyright (C) 2024-2026 Armored Turtle
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from __future__ import annotations

import re

from typing import Any, Union

_NATURAL_SORT_RE = re.compile(r'(\d+)')

def natural_sort_key(value: str) -> list[Union[int, str]]:
    """
    Splits a string into digit/non-digit chunks so lists of e.g. T(n) macros
    sort numerically (T2 before T10) rather than lexicographically (T10
    before T2).

    :param value: String to build a sort key for, e.g. "T10"
    :return list: Chunks with digit runs converted to int for numeric ordering
    """
    return [int(chunk) if chunk.isdigit() else chunk.lower()
            for chunk in _NATURAL_SORT_RE.split(value)]

def check_and_return( value_str:str, data_values:dict[str, Any] ) -> str:
    """
    Common function to check if value exists in dictionary and returns value if it does.

    :param value_str: Key string to check if value exists in dictionary
    :param data_values: Dictionary of values to check for key

    :return: Returns string of value if found in dictionary
    """
    value = "0"
    if value_str in data_values:
        value = data_values[value_str]

    return value
