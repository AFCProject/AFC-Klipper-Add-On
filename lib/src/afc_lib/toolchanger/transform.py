# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from __future__ import annotations

from typing import TYPE_CHECKING, Any, List, Optional

if TYPE_CHECKING:
    from extras.AFC_extruder import AFCExtruder


class AFCToolGcodeTransform:
    """
    Gcode move transform that adds the active tool's gcode offsets to every move.
    """
    def __init__(self) -> None:
        """
        Starts without an active tool, `next_transform` is set when the transform is installed.
        """
        self.next_transform: Any = None
        self.tool: Optional[AFCExtruder] = None

    def move(self, newpos: List[float], speed: float) -> None:
        """
        Apply the active tool's offsets then pass the move to the next transform.

        :param newpos: Target position, x/y/z followed by extruder
        :param speed: Move speed
        """
        tool = self.tool
        if tool is not None:
            newpos = ([newpos[0] + tool.gcode_x_offset,
                       newpos[1] + tool.gcode_y_offset,
                       newpos[2] + tool.gcode_z_offset] + newpos[3:])
        self.next_transform.move(newpos, speed)

    def get_position(self) -> List[float]:
        """
        Position of the toolhead with the active tool's offsets taken back out.

        :return List[float]: Position, x/y/z followed by extruder
        """
        position: List[float] = self.next_transform.get_position()
        tool = self.tool
        if tool is None:
            return position
        return ([position[0] - tool.gcode_x_offset,
                 position[1] - tool.gcode_y_offset,
                 position[2] - tool.gcode_z_offset] + position[3:])
