# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from __future__ import annotations

# Axes that RESTORE_AXIS can restore, in the order they are passed to restore_gcode
RESTORE_AXES = "XYZ"


def parse_restore_axes(value: str) -> str:
    """
    Normalizes a list of axes to restore after a tool change.

    :param value: Axes in any case and order, empty to restore nothing
    :return str: Upper case axes in X, Y, Z order without repeats
    """
    axes = value.upper()
    invalid = sorted(set(axes) - set(RESTORE_AXES))
    if invalid:
        error_str = (f"'{axes}' is invalid, use any of {RESTORE_AXES} and not "
                     f"{''.join(invalid)}")
        raise ValueError(error_str)
    return "".join(axis for axis in RESTORE_AXES if axis in axes)


# Default restore_gcode, moves back to the saved position on the axes in `restore_axis`. Z lifts
# by `z_hop` for the XY travel when XY and Z are both restored.
DEFAULT_RESTORE_GCODE = r"""
{% set pos = restore_position %}
{% set has_xy = 'X' in restore_axis or 'Y' in restore_axis %}
SAVE_GCODE_STATE NAME=_afc_restore
G90
{% if has_xy and 'Z' in restore_axis and z_hop %}
  G0 Z{"%.3f" | format(pos['Z'] + z_hop)}
{% endif %}
{% if has_xy %}
  G0{% for a in ['X', 'Y'] if a in restore_axis %} {a}{"%.3f" | format(pos[a])}{% endfor %}

{% endif %}
{% if 'Z' in restore_axis %}
  G0 Z{"%.3f" | format(pos['Z'])}
{% endif %}
RESTORE_GCODE_STATE NAME=_afc_restore MOVE=0
"""
