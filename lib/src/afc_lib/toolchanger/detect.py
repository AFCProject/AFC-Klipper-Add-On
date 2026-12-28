# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from __future__ import annotations

# Tool detection states, names match klipper-toolchanger so macros port over
DETECT_UNAVAILABLE = "unavailable"
DETECT_ABSENT = "absent"
DETECT_PRESENT = "mounted"
