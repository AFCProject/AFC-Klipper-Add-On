# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from __future__ import annotations

from typing import TYPE_CHECKING, Dict, List, Tuple, Union

from afc_lib.utils import natural_sort_key

if TYPE_CHECKING:
    from extras.AFC_lane import AFCLane

# Tool number used to order a lane without an extruder after every tool
NO_TOOL_NUMBER = 9999


def sort_lanes_by_tool(lanes: Dict[str, AFCLane]) -> Dict[str, AFCLane]:
    """
    Orders a toolchanger's lanes by tool number, so `extruder` comes first, then `extruder1`, and
    `extruder10` after `extruder9`. The base unit sorts on the digits in the lane name, which
    puts a name without digits, like `extruder`, last. A lane without an extruder goes last,
    and lanes with the same tool number are ordered naturally by name.

    :param lanes: The unit's lanes, by lane name
    :return Dict[str, AFCLane]: The same lanes in tool number order
    """
    def order(item: Tuple[str, AFCLane]) -> Tuple[int, List[Union[int, str]]]:
        """
        Sort key of a lane, its tool number then its natural name order.

        :param item: lane name and lane object
        :return Tuple[int, List[Union[int, str]]]: Sort key
        """
        extruder = getattr(item[1], "extruder_obj", None)
        number = extruder.tool_number if extruder is not None else NO_TOOL_NUMBER
        return (number, natural_sort_key(item[0]))

    return dict(sorted(lanes.items(), key=order))
