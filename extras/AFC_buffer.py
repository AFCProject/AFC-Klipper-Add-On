# AFCProject Automated Filament Changer
#
# Copyright (C) 2024-2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.

from __future__ import annotations

import traceback

from configparser import Error as error

try: from afc_lib.buffer import AFCBuffer, AFCFPSBuffer, FPS_PSF_TYPES
except: raise error("Error when trying to import afc_lib.buffer\n{trace}".format(
                    trace=traceback.format_exc()))

def load_config_prefix(config):
    buffer_type = config.get("type", "switched")
    if buffer_type == "switched":
        return AFCBuffer(config)

    if (buffer_type in FPS_PSF_TYPES):
        return AFCFPSBuffer(config)

    msg = f"{buffer_type} not valid, only switched(turtleneck style), FPS_PSF or COMP are valid options"
    raise error(msg)
