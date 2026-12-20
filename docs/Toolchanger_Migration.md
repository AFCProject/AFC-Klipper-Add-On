# Toolchanger backends

`[AFC_Toolchanger]` has a `backend` option that selects what changes the tools:

| `backend` | Changes tools | Needs klipper-toolchanger (KTC) |
| --- | --- | --- |
| `ktc` (default) | KTC's `SELECT_TOOL`/`UNSELECT_TOOL`, or the `custom_tool_swap`/`custom_unselect` macros of an `[AFC_extruder]` | yes |
| `native` | AFC, with the `pickup_gcode` and `dropoff_gcode` of the tools | no |
| `atc` | AFC like `native`, for tools that share one motor and one detection pin, see [ATC](#atc) | no |

Existing configs need no changes. Without a `backend` line AFC works with KTC exactly as before,
including the `tool` option of `[AFC_extruder]`.

# Moving from klipper-toolchanger (KTC) to native AFC toolchanging

Set `backend: native` on `[AFC_Toolchanger]` to let AFC dock and pick up tools itself.
`[toolchanger]`, `[tool]`, `[rounded_path]` and the other klipper-toolchanger sections must then
be removed. AFC refuses to start with `[toolchanger]` loaded, and a leftover `[rounded_path]`
fails to load because both register `ROUNDED_G0`. A tool with a `tool` option is also refused,
the option only works with `backend: ktc`. Re-run `install-afc.sh` after updating so the new
`AFC_rounded_path.py` is linked into Klipper.

Per-tool settings now live in `[AFC_extruder]`. Anything that was a default in `[toolchanger]` goes
in `[AFC_Toolchanger <name>]` and each extruder can override it.

```ini
[AFC_Toolchanger Tools]
backend: native
params_safe_y: 120              # default for every tool
pickup_gcode:                   # default for every tool, see the templates section below
    ...
dropoff_gcode:
    ...

[AFC_extruder extruder]
toolchanger_unit: Tools
detection_pin: nh36_0:gpio10
fan: T0_partfan                 # a [fan_generic T0_partfan] section
gcode_x_offset: 0
gcode_y_offset: 0
gcode_z_offset: 0
params_park_x: -1.0
params_park_y: 2.1
params_park_z: 318
```

## Option mapping

| KTC | AFC |
| --- | --- |
| `[tool T0]` | `[AFC_extruder <name>]` with `toolchanger_unit: <unit>` |
| `tool:` on `[AFC_extruder]` | removed, AFC raises an error naming the option |
| `tool_number` | taken from the extruder name: `extruder` is 0, `extruder3` is 3 |
| `extruder` | `extruder_name`, defaults to the section name |
| `detection_pin`, `fan`, `gcode_*_offset`, `params_*` | same names, on `[AFC_extruder]` |
| `pickup_gcode`, `dropoff_gcode`, `before_change_gcode`, `after_change_gcode` | same names, on `[AFC_extruder]` or as defaults on `[AFC_Toolchanger]` |
| `[rounded_path] resolution` | optional `[AFC_rounded_path]` section, `resolution` (default 1.0) |
| `T0`, `T1` commands | not registered, `Tn` stays AFC's lane map |
| `SELECT_TOOL T=<n>` / `TOOL=` | `AFC_SELECT_TOOL TOOL=<extruder name or AFC_extruder name>` |
| `UNSELECT_TOOL` | `AFC_UNSELECT_TOOL` |
| `VERIFY_TOOL_DETECTED T=<n>` | `AFC_VERIFY_TOOL_DETECTED EXTRUDER=<name>` |
| `M106 S P`, `M107 P` | same, `P` is the extruder number. A `P` without a tool of that number is ignored with a warning, so slicer `P2` and `P3` for auxiliary and chamber fans do nothing. A tool with that number takes the command as its part fan. |

Not supported: `initialize_on`, `require_tool_present`, `abort_on_tool_missing`, `verify_tool_pickup`,
`transfer_fan_speed`, `uses_axis`, `on_axis_not_homed`, `error_gcode`, `recover_gcode`,
`t_command_restore_axis`, tool probes, `ENTER_DOCKING_MODE`/`EXIT_DOCKING_MODE`,
`TEST_TOOL_DOCKING` and `SET_TOOL_PARAMETER`/`SAVE_TOOL_PARAMETER`. Errors during a swap pause the
print through AFC's own error handling. Pickup and unselect are always verified when every tool has
a `detection_pin`.

## Templates

Templates are run with the same values as in KTC: `tool` (the tool being docked or picked up, with
its `params_*`, `name`, `tool_number`, `gcode_*_offset`, `fan`, `detect_state`), `toolchanger`,
`dropoff_tool`, `pickup_tool` and `start_position`. Changes needed in ported macros:

- The AFC load and toolchange workflow returns the toolhead to the position it had before the
  toolchange. It first moves to the saved Z plus `z_hop`, then to the saved X and Y, then down to
  the saved Z. Remove the moves to `restore_position` from `pickup_gcode` if you only use that
  workflow, but keep the move to your safe Y and end the `ROUNDED_G0` chain with `D=0`, so the
  toolhead is clear of the docks when AFC takes over. A direct `AFC_SELECT_TOOL` or
  `AFC_UNSELECT_TOOL` does not return the toolhead, it restores the gcode state with `MOVE=0`.
  A macro that calls them directly has to move back itself, or keep its own moves to
  `restore_position`.
- `tool.params_*` values and `tool.detect_state` use the same names and values as KTC.
- Replace `VERIFY_TOOL_DETECTED T={tool.tool_number}` with
  `AFC_VERIFY_TOOL_DETECTED EXTRUDER={tool.extruder}`.
- `dropoff_tool` and `pickup_tool` are `AFC_extruder` names, or `none`.

Gcode offsets are zeroed after `before_change_gcode`, so `dropoff_gcode`, `pickup_gcode` and
`after_change_gcode` move in toolhead coordinates. `before_change_gcode` still runs with the
offsets of the previous tool. The tool's `gcode_*_offset` are applied again once the swap is done.

## Extruder activation

`activate_after_pickup` on `[AFC_Toolchanger]` sets when the Klipper extruder of the new tool is
activated during a swap. It defaults to `True`, so the extruder is activated after `pickup_gcode`
and the detection check, and a failed pickup leaves the previous extruder active. Set it to
`False` to activate it before `pickup_gcode`, as klipper-toolchanger does. A ported pickup macro
that heats or extrudes without naming a tool needs that order to act on the new tool.

## Without detection pins

AFC assumes no tool is mounted after a restart. The first `AFC_SELECT_TOOL` then skips the dropoff.
Mount nothing before starting, or give every tool a `detection_pin`. All tools in a unit need a
`detection_pin`, or none of them.

With detection pins the mounted tool is found a moment after startup, when the pins first report.
Outside a swap the active tool follows the pins, so a tool that is detected as removed loses its
gcode offsets at once, and a bouncing pin during a print can change them.

## ATC

`backend: atc` is for a toolhead where every tool has its own heater and sensor but one motor
pushes the filament for all of them, like a hotend changer. It needs no KTC and takes the same
`[AFC_extruder]` options as `native`, plus these on `[AFC_Toolchanger]`:

- `extruder_motor`: the Klipper extruder section that owns the motor, `extruder` by default.
  Whenever the mounted tool changes, AFC moves the motor onto that tool's extruder.
- `detection_pin`: one pin for every tool that sees whether a tool is mounted. A triggered pin
  means no tool is mounted. AFC can verify that a tool is on the toolhead but not which one, so
  `AFC_VERIFY_TOOL_DETECTED` only checks presence. Tools must not set their own `detection_pin`.
  The pin is also a filament sensor named `<unit name>_tool_detect` in Mainsail and Fluidd that
  reads detected while a tool is mounted. `enable_sensors_in_gui` on `[AFC_Toolchanger]` shows or
  hides it, and defaults to the value in `AFC.cfg`. Each time the tool is removed or mounted AFC
  logs it.

Each tool is an `[AFC_extruder]` named after its Klipper extruder: `extruder`, `extruder1` and so
on. The first `[extruder]` has the motor pins. The others need a heater and a sensor but no
`step_pin`, `dir_pin` or `rotation_distance`, so Klipper gives them no stepper.

