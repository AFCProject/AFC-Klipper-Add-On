# Armored Turtle Automated Filament Control
#
# Copyright (C) 2025 Armored Turtle
#
# This file may be distributed under the terms of the GNU GPLv3 license.

# Toolchanging code is inspired and based off klipper-toolchanger project https://github.com/viesturz/klipper-toolchanger
# Originally authored by Viesturs Zariņš and licensed under the GNU General Public License v3.0.
#
# Full license text available at: https://www.gnu.org/licenses/gpl-3.0.html

from __future__ import annotations

import traceback
from configparser import Error as error

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from configfile import ConfigWrapper

try: from extras.AFC_utils import ERROR_STR
except: raise error(f"Error when trying to import AFC_utils.ERROR_STR\n{traceback.format_exc()}")

try: from extras.AFC_ktc import AfcKtc
except: raise error(ERROR_STR.format(import_lib="AFC_ktc", trace=traceback.format_exc()))


def load_config_prefix(config: ConfigWrapper) -> AfcKtc:
    """
    Builds the toolchanger unit for an `[AFC_Toolchanger]` section.

    :param config: AFC_Toolchanger config section
    :return AfcKtc: Toolchanger unit that works with klipper-toolchanger
    """
    return AfcKtc(config)


def load_config(config: ConfigWrapper) -> AfcKtc:
    """
    Builds the toolchanger unit for an `[AFC_Toolchanger]` section.

    :param config: AFC_Toolchanger config section
    :return AfcKtc: Toolchanger unit that works with klipper-toolchanger
    """
    return load_config_prefix(config)
