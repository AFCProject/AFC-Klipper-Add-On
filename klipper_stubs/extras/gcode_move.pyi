# Minimal stub for Klipper's klippy/extras/gcode_move.py -- only the
# members actually used by this project's extras/AFC.py and
# extras/AFC_functions.py.
from typing import Any, Callable, Dict, List, Optional

class GCodeMove:
    absolute_coord: bool
    absolute_extrude: bool
    # Only present on newer (post-PR-7349) Klipper; accessed via hasattr()
    # guards in extras/AFC_functions.py, so declared optional here too.
    allow_absolute_extrude: bool
    base_position: List[float]
    last_position: List[float]
    homing_position: List[float]
    speed: float
    speed_factor: float
    extrude_factor: float
    move_transform: Any
    move_with_transform: Callable[..., None] # Not setting as optional since this will be set during ready phase
    def get_status(self, eventtime: Optional[float] = None) -> Dict[str, Any]: ...
    def reset_last_position(self) -> None: ...
    def set_move_transform(self, transform: Any, force: bool = False) -> Any: ...
    def cmd_G1(self, gcmd: Any) -> None: ...
