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

# Built-in pickup and dropoff gcode of an ATC unit, used when neither the tool nor the unit sets
# its own. They read the params of klipper-toolchanger dock macros, speeds are in mm/min. Paths
# are lists of moves relative to the park position, with an optional speed factor `f` and a
# `verify` flag that checks the sensor at that point. A pickup expects the tool mounted and a
# dropoff expects no tool.
ATC_DROPOFF_GCODE = r"""
{% set needed = ['params_park_x', 'params_park_y', 'params_park_z', 'params_safe_y',
                 'params_fast_speed', 'params_path_speed', 'params_dropoff_path'] %}
{% for opt in needed %}
  {% if tool.get(opt) is none %}
    {action_raise_error("Dropoff of " ~ tool.name ~ ": " ~ opt ~ " is not set")}
  {% endif %}
{% endfor %}
{% set x = tool.params_park_x | float %}
{% set y = tool.params_park_y | float %}
{% set z = tool.params_park_z | float %}
{% set safe_y = tool.params_safe_y | float %}
{% set fast = tool.params_fast_speed | float %}
{% set path_speed = tool.params_path_speed | float %}
{% set path = tool.params_dropoff_path %}
{% set rnd = tool.get('params_round_distance') | default(0, true) | float %}
{% set max_z = printer.toolhead.axis_maximum.z | float %}
{% set cur_z = printer.toolhead.position[2] | float %}
{% set steps = [{'y': safe_y}, {'x': x + path[0].get('x', 0) | float},
                {'z': z + path[0].get('z', 0) | float},
                {'y': y + path[0].get('y', 0) | float}] %}
AFC_LOG MSG="Dropoff {tool.name}: start"
G90
G0 Z{[cur_z + 1.0, max_z] | min} F{fast}
{% for st in steps %}
  {% if rnd > 0 %}
    ROUNDED_G0{% for axis in ['x', 'y', 'z'] if axis in st %} {axis | upper}={st[axis]}{% endfor %} F={fast} D={0 if loop.last else rnd}
  {% else %}
    G0{% for axis in ['x', 'y', 'z'] if axis in st %} {axis | upper}{st[axis]}{% endfor %} F{fast}
  {% endif %}
{% endfor %}
{% for pos in path %}
  G0{% if 'x' in pos %} X{x + pos['x'] | float}{% endif %}{% if 'y' in pos %} Y{y + pos['y'] | float}{% endif %}{% if 'z' in pos %} Z{z + pos['z'] | float}{% endif %} F{path_speed * pos.get('f', 1.0) | float}
  {% if pos.get('verify') %}
    AFC_VERIFY_TOOL_DETECTED EXTRUDER=none
  {% endif %}
{% endfor %}
AFC_VERIFY_TOOL_DETECTED EXTRUDER=none
AFC_LOG MSG="Dropoff {tool.name}: done"
{% if pickup_tool is none %}
  G0 Y{safe_y} F{fast}
{% endif %}
"""

ATC_PICKUP_GCODE = r"""
{% set needed = ['params_park_x', 'params_park_y', 'params_park_z', 'params_safe_y',
                 'params_fast_speed', 'params_path_speed', 'params_pickup_path'] %}
{% for opt in needed %}
  {% if tool.get(opt) is none %}
    {action_raise_error("Pickup of " ~ tool.name ~ ": " ~ opt ~ " is not set")}
  {% endif %}
{% endfor %}
{% set x = tool.params_park_x | float %}
{% set y = tool.params_park_y | float %}
{% set z = tool.params_park_z | float %}
{% set safe_y = tool.params_safe_y | float %}
{% set close_y = tool.get('params_close_y') %}
{% set close_y = (safe_y if close_y is none else close_y) | float %}
{% set fast = tool.params_fast_speed | float %}
{% set path_speed = tool.params_path_speed | float %}
{% set path = tool.params_pickup_path %}
{% set rnd = tool.get('params_round_distance') | default(0, true) | float %}
{% set steps = [{'y': close_y},
                {'x': x + path[0].get('x', 0) | float, 'z': z + path[0].get('z', 0) | float},
                {'y': y + path[0].get('y', 0) | float}] %}
AFC_LOG MSG="Pickup {tool.name}: start"
G90
{% for st in steps %}
  {% if rnd > 0 %}
    ROUNDED_G0{% for axis in ['x', 'y', 'z'] if axis in st %} {axis | upper}={st[axis]}{% endfor %} F={fast} D={0 if loop.last else rnd}
  {% else %}
    G0{% for axis in ['x', 'y', 'z'] if axis in st %} {axis | upper}{st[axis]}{% endfor %} F{fast}
  {% endif %}
{% endfor %}
{% for pos in path %}
  G0{% if 'x' in pos %} X{x + pos['x'] | float}{% endif %}{% if 'y' in pos %} Y{y + pos['y'] | float}{% endif %}{% if 'z' in pos %} Z{z + pos['z'] | float}{% endif %} F{path_speed * pos.get('f', 1.0) | float}
  {% if pos.get('verify') %}
    AFC_VERIFY_TOOL_DETECTED EXTRUDER={tool.extruder}
  {% endif %}
{% endfor %}
G0 Y{safe_y} F{fast}
AFC_LOG MSG="Pickup {tool.name}: done"
"""

# Built-in template text of an ATC unit by option name
ATC_DEFAULT_TEMPLATES = {"pickup_gcode": ATC_PICKUP_GCODE, "dropoff_gcode": ATC_DROPOFF_GCODE}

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
