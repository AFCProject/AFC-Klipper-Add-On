# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from __future__ import annotations

from typing import Any, Dict, List, Optional

# Distance to stay inside an axis limit, so rounding a move to 3 decimals can't pass it
AXIS_LIMIT_MARGIN = 0.001


def limit_to_axis_range(position: float, offset: float, axis: int,
                        toolhead_status: Dict[str, Any],
                        reached: Optional[float]=None) -> float:
    """
    Limits a gcode position so the toolhead stays inside the range of the axis. Z is only limited
    at its maximum, since raising a position near the bed would change the layer height.

    :param position: Gcode position to move to
    :param offset: Distance added to the gcode position to get the toolhead position
    :param axis: Index of the axis, 0 to 2 for X to Z
    :param toolhead_status: Status of the toolhead, has `axis_minimum` and `axis_maximum`
    :param reached: Toolhead position that is known to be in range. The reported range is only
        that of the first carriage on an IDEX printer
    :return float: Gcode position, unchanged when the toolhead stays in range
    """
    target = position + offset
    lowest: float = toolhead_status['axis_minimum'][axis]
    highest: float = toolhead_status['axis_maximum'][axis]
    if reached is not None:
        # Adding the offset is not exact, so compare with a tolerance
        if abs(target - reached) < 1e-6:
            return position
        lowest = min(lowest, reached)
        highest = max(highest, reached)
    if target > highest - AXIS_LIMIT_MARGIN:
        return highest - AXIS_LIMIT_MARGIN - offset
    if (axis != 2
        and target < lowest + AXIS_LIMIT_MARGIN):
        return lowest + AXIS_LIMIT_MARGIN - offset
    return position


def mounted_tool_offsets(move_transform: Any) -> List[float]:
    """
    Gcode offsets of the mounted tool. AFC and klipper-toolchanger both apply them with a move
    transform that has the mounted tool as `tool`.

    :param move_transform: First move transform of `gcode_move`, None when there is none
    :return List[float]: X, Y and Z offset, zero without a mounted tool
    """
    offsets = [0.0, 0.0, 0.0]
    while move_transform is not None:
        tool = getattr(move_transform, "tool", None)
        if tool is not None:
            offsets = [offsets[0] + tool.gcode_x_offset,
                       offsets[1] + tool.gcode_y_offset,
                       offsets[2] + tool.gcode_z_offset]
        move_transform = getattr(move_transform, "next_transform", None)
    return offsets
