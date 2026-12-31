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
| `RESTORE_AXIS` of the select and unselect commands, `t_command_restore_axis` | `RESTORE_AXIS` of `AFC_SELECT_TOOL` and `AFC_UNSELECT_TOOL`, `t_command_restore_axis` on `[AFC_extruder]` or `[AFC_Toolchanger]`, see below |
| `VERIFY_TOOL_DETECTED T=<n>` | `AFC_VERIFY_TOOL_DETECTED EXTRUDER=<name>` |
| `M106 S P`, `M107 P` | same, `P` is the extruder number. A `P` without a tool of that number is ignored with a warning, so slicer `P2` and `P3` for auxiliary and chamber fans do nothing. A tool with that number takes the command as its part fan. |

Not supported: `initialize_on`, `require_tool_present`, `abort_on_tool_missing`, `verify_tool_pickup`,
`transfer_fan_speed`, `uses_axis`, `on_axis_not_homed`, `error_gcode`, `recover_gcode`,
tool probes, `ENTER_DOCKING_MODE`/`EXIT_DOCKING_MODE`,
`TEST_TOOL_DOCKING` and `SET_TOOL_PARAMETER`/`SAVE_TOOL_PARAMETER`. Errors during a swap pause the
print through AFC's own error handling. Pickup and unselect are always verified when every tool has
a `detection_pin`.

## Templates

Templates are run with the same values as in KTC: `tool` (the tool being docked or picked up, with
its `params_*`, `name`, `tool_number`, `gcode_*_offset`, `fan`, `detect_state`), `toolchanger`,
`dropoff_tool`, `pickup_tool`, `start_position` and `restore_position`. As in KTC,
`restore_position` only holds the axes being restored. It is empty when nothing is restored, such
as during `AFC_CALIBRATE_TOOL_Z`, so guard moves with for example
`{% if 'X' in restore_position %}`. Changes needed in ported macros:

- The AFC load and toolchange workflow returns the toolhead to the position it had before the
  toolchange. It first moves to the saved Z plus `z_hop`, then to the saved X and Y, then down to
  the saved Z. Remove the moves to `restore_position` from `pickup_gcode` if you only use that
  workflow, but keep the move to your safe Y and end the `ROUNDED_G0` chain with `D=0`, so the
  toolhead is clear of the docks when AFC takes over. A direct `AFC_UNSELECT_TOOL` restores the
  gcode state with `MOVE=0`, then returns the toolhead with `restore_gcode`. A direct
  `AFC_SELECT_TOOL` returns the toolhead with `restore_gcode` first, then restores the gcode
  state, see below.
- `tool.params_*` values and `tool.detect_state` use the same names and values as KTC.
- Replace `VERIFY_TOOL_DETECTED T={tool.tool_number}` with
  `AFC_VERIFY_TOOL_DETECTED EXTRUDER={tool.extruder}`.
- `dropoff_tool` and `pickup_tool` are `AFC_extruder` names, or `none`.

Gcode offsets are zeroed after `before_change_gcode`, so `dropoff_gcode`, `pickup_gcode` and
`after_change_gcode` move in toolhead coordinates. `before_change_gcode` still runs with the
offsets of the previous tool. The tool's `gcode_*_offset` are applied again once the swap is done.

## Restoring the position

`AFC_SELECT_TOOL` and `AFC_UNSELECT_TOOL` take `RESTORE_AXIS`, the axes to move back to the
starting position once the tool is mounted or docked. `RESTORE_AXIS=` with no value restores
nothing. Without the parameter the `t_command_restore_axis` of the tool is used, the tool being
picked up on select and the mounted tool on unselect. It is set on `[AFC_extruder]`, or for all
tools on `[AFC_Toolchanger]`, and defaults to `XYZ`.

`restore_gcode` is only run when at least one axis is set, and it only gets the axes that are
set. A failed change does not run it. Selecting the mounted tool, or unselecting with no tool
mounted, neither homes nor moves, unless the tool has a `custom_tool_swap` or `custom_unselect`
macro.

`restore_gcode` only runs for AFC's own native swap, not for a `custom_tool_swap` macro. A
`custom_tool_swap` macro is responsible for restoring the toolhead position itself: `RESTORE_AXIS`
and `t_command_restore_axis` are not applied on its behalf. `custom_unselect` is unaffected, its
restore still runs the same way as a native dock.

AFC's own toolchange workflow, such as `T0`, always returns all of XYZ itself through its own
saved position, separately from `restore_gcode`. The native pickup still runs its own
`restore_gcode` right after mounting the tool, using the `t_command_restore_axis` of the tool
being picked up for both the physical move and the `restore_position` of the templates.
`CHANGE_TOOL(restore_pos=False)`, used during infinite spool runout, only skips AFC's own saved
position restore. It does not stop this native restore.

`restore_gcode` is a template on `[AFC_Toolchanger]`. The default lifts Z by `z_hop` when X or Y
and Z are restored, moves X and Y, then lowers Z. It has the values below on top of the usual
`tool` and `toolchanger`. After an unselect `tool` is the tool that was docked, and
`toolchanger.tool` is `none`.

| Value | Meaning |
|---|---|
| `restore_axis` | Axes to restore in X, Y, Z order, for example `XY` |
| `restore_position` | Starting position by axis, only for the axes in `restore_axis`. Limited to the axis range |
| `z_hop` | The `z_hop` of `[AFC]`, reduced when the lift would pass the Z axis maximum |

For `AFC_UNSELECT_TOOL`, `restore_position` is in gcode coordinates, read before the tool
changed. It is not the toolhead position given to the pickup and dropoff templates. The moves
run after the gcode state and the tool's offsets are restored, so the toolhead ends up at the
same gcode position as before the unselect.

For `AFC_SELECT_TOOL`, `restore_position` is in toolhead coordinates for the tool being picked
up: the gcode position plus the homing origin plus that tool's gcode offsets. For example, a
saved gcode X of 50 with a homing origin of 0 and a new tool X offset of 1.2 gives a
`restore_position.X` of 51.2. The moves run before the gcode state and the new tool's offsets
are restored, in the same toolhead coordinates as the pickup and dropoff templates.

A change started at the edge of an axis can be out of range for a tool with other offsets, such as
a `T2` right after homing. `restore_position` is limited to the axis range for that reason, and so
is AFC's own saved position. The nozzle then ends up beside the starting position by the distance
that was out of range, instead of the tool change failing, and the log shows the axis that was
limited. Z is only limited at its maximum, so a restore never raises the nozzle near the bed.

AFC's own toolchange workflow returns the toolhead itself, and `AFC_CALIBRATE_TOOL_Z` and the
Snapmaker bowden calibration call `AFC_SELECT_TOOL`/`AFC_UNSELECT_TOOL` without `RESTORE_AXIS`, so
each select and unselect restores using the tool's own `t_command_restore_axis` default. A macro
that calls the commands inside such a workflow should account for that restore running.

## Extruder activation

`activate_after_pickup` on `[AFC_Toolchanger]` sets when the Klipper extruder of the new tool is
activated during a swap. It defaults to `True`, so the extruder is activated after `pickup_gcode`
and the detection check, and a failed pickup leaves the previous extruder active. Set it to
`False` to activate it before `pickup_gcode`, as klipper-toolchanger does. A ported pickup macro
that heats or extrudes without naming a tool needs that order to act on the new tool.

## Built-in pickup and dropoff for ATC

With `backend: atc` AFC does the dock moves itself. If neither the tool nor the unit sets
`pickup_gcode` or `dropoff_gcode`, a built-in version runs. It uses the same params as the dock
macros of klipper-toolchanger, so an existing config only moves its `params_*` lines over.
Speeds are in mm/min. Shared values go in `[AFC_Toolchanger]`, and each tool can override them.

| Option | Meaning |
| --- | --- |
| `params_park_x/y/z` | Dock position of the tool, set per `[AFC_extruder]`, required |
| `params_safe_y` | Y that is clear of the docks, required |
| `params_close_y` | Y to move to before approaching the dock for a pickup, defaults to `params_safe_y` |
| `params_fast_speed` | Speed of the approach moves, required |
| `params_path_speed` | Speed of the path moves, required |
| `params_dropoff_path` | Moves relative to the park position that park the tool, required |
| `params_pickup_path` | Moves relative to the park position that latch the tool, required |
| `params_round_distance` | Corner rounding in mm of the approach moves with `ROUNDED_G0`, default 0 for plain `G0` moves |

A path is a list of moves. Each move has optional `x`, `y` and `z`, an optional `f` that scales
`params_path_speed`, and an optional `verify`. A `verify` on a pickup move checks with
`AFC_VERIFY_TOOL_DETECTED` that the tool is mounted at that point. A `verify` on a dropoff move
checks that no tool is mounted, so put it where the head has cleared the posts and before it backs
out of the dock. A dropoff also always checks that no tool is mounted after its path. Without
detection pins the checks do nothing.

The fast approach moves go to the park position plus the `x`, `y` and `z` of the first move, so
the first move is where the head enters the dock.

```ini
[AFC_Toolchanger Tools]
backend: atc
params_safe_y: 120
params_close_y: 25
params_fast_speed: 30000
params_path_speed: 1800
params_dropoff_path: [{'z': 3.5, 'y': 4}, {'z': 0, 'y': 0}, {'z': -12, 'y': 0}]
params_pickup_path: [{'z': -12, 'y': 2}, {'z': -12, 'y': 0},
    {'z': 1.5, 'y': 0, 'f': 0.5, 'verify': 1}, {'z': 0.5, 'y': 2.5, 'f': 0.5}, {'z': 6, 'y': 8}]

[AFC_extruder extruder]
toolchanger_unit: Tools
params_park_x: 142.2
params_park_y: -6.0
params_park_z: 308.2
```

A pickup moves back to `params_safe_y` at the end. A dropoff does too when no tool is picked up
after it. The built-in moves log to `AFC.log` with `AFC_LOG`. A move that cannot run because a
param is missing stops the change with an error naming the param.

To use your own moves, set `pickup_gcode` and `dropoff_gcode`. They replace the built-in ones.
`AFC_LOG MSG=<text> LEVEL=<info|debug>` writes a message to `AFC.log` from any gcode.

## Calibrating the docks

Calibrate each tool in two steps, in this order:

1. `AFC_CALIBRATE_DOCK` finds the dock position, `params_park_x/y/z`.
2. `AFC_CALIBRATE_DOCK_PATH` records the pickup and dropoff paths, which are relative to it.

### Finding the dock positions

`AFC_CALIBRATE_DOCK` finds `params_park_x/y/z` with `backend: native` and `backend: atc`. It is also
in the `AFC_CALIBRATION` menu as `Dock Position Calibration`. It is refused while a dock path
calibration is running.

1. Mount the tool on the carriage by hand and home the printer, with no print running.
2. Run `AFC_CALIBRATE_DOCK` and select the tool, or run `AFC_CALIBRATE_DOCK EXTRUDER=extruder1`.
3. Line up X and Z while the toolhead is clear of the dock, then jog in on Y until the tool is in
   its dock, with the toolhead still attached. If the tool slides to lock, stop before the slide.
   This is the `0` point of the paths. The buttons at the top set the step. Jogs run at 10 mm/s and
   log the new position in the console, press `Refresh` to update the dialog. The controls of the
   web interface work too. Keep the motors on, a toolhead moved by hand is not tracked.
4. Press `Save`. The dialog confirms it at the top. The position is used from the next tool change
   on and is written to the `[AFC_extruder]` section of the tool. Options that are
   commented out there are uncommented. Options that are missing are added to `AFC_auto_vars.cfg`.
5. Jog the toolhead clear of the dock, back the way it came in, before you go on to the paths. Tool
   changes and the path calibration start with a small Z lift and a move to `params_safe_y`, which
   can damage the dock while the tool is still in it. The path calibration refuses to start while
   the toolhead is still at the saved position. This only catches the exact position, it does not
   notice a toolhead that was jogged just a little.

The slide that locks the tool goes in the paths. For a dock where the tool moves in on Y, slides
4 mm in X to lock and the toolhead then backs out in Y, the recorded paths look like this:

```
params_dropoff_path: [{'x': 0, 'y': 15}, {'x': 0, 'y': 0}, {'x': 4, 'y': 0, 'f': 0.5},
    {'x': 4, 'y': 15, 'verify': 1}, {'x': 4, 'y': 45}]
params_pickup_path: [{'x': 4, 'y': 15}, {'x': 4, 'y': 0}, {'x': 0, 'y': 0, 'f': 0.5},
    {'x': 0, 'y': 15, 'verify': 1}]
```

The paths and the dock position belong together. If your paths have their `0` point somewhere else,
for example after the slide, save that point instead.

`AFC_CALIBRATE_DOCK REPORT=1` logs the dock position of every tool. The paths, `params_safe_y` and
the speeds depend on the toolhead and are not measured. Custom `pickup_gcode` and `dropoff_gcode`
only follow the saved position if they read `params_park_x/y/z`.

If Z is homed by touching the bed with the nozzle, the dock Z depends on the tool that was mounted
while homing. Home with the same tool when calibrating and printing.

### Recording the pickup and dropoff paths

`AFC_CALIBRATE_DOCK_PATH` records `params_dropoff_path` and `params_pickup_path` while you jog the
toolhead through the dock, with a dialog in Mainsail and Fluidd. First find `params_park_x/y/z` with
`AFC_CALIBRATE_DOCK`, set `params_safe_y`, `params_fast_speed` and `params_path_speed`, and home the
printer. Start with the dropoff, since it needs the tool mounted and leaves it in the dock for the
pickup.

It works with `backend: atc` and `backend: native`. With your own `pickup_gcode` or `dropoff_gcode`
the gcode has to use `params_pickup_path` or `params_dropoff_path`, otherwise the calibration
refuses to start. It approaches the dock and gives its warnings for the moves of the built-in ATC
gcode: safe Y, then X and Z, then along Y to the first point, with all points relative to the park
position. If your gcode moves in another order, check that the approach is clear of your docks
before you start.

1. Mount the tool and tell AFC with `AFC_SET_ACTIVE_TOOL EXTRUDER=extruder`. This is not needed
   when every tool has its own detection pin.
2. Run `AFC_CALIBRATE_DOCK_PATH`, or press `Dock Path Calibration` in the `AFC_CALIBRATION` menu,
   and pick a tool and a path. The toolhead moves to `params_safe_y`, then to the park X, then to
   the park Z. If a path is already set, Z is the height of its first point.
3. Line up with the dock in X and Z first, then jog Y to where the head enters the dock and press
   `Record`. A tool change moves to this point at `params_fast_speed`.
4. Jog on and record a point at every corner. A tool change moves in a straight line between
   points. A warning is shown when that line differs from the way you jogged.
5. Finish with one of the save buttons, or `Try unsaved` to use the path for this tool until the
   next restart. Jogs after the last point have to be recorded or undone first. The toolhead then
   moves out to `params_safe_y`.

| Button | Does |
| --- | --- |
| `X-`, `X+`, `Y-`, `Y+`, `Z-`, `Z+` | Jogs that axis by the selected step |
| `Record slow` | Records the point with `f` 0.5. Tool changes move to it at half of `params_path_speed`, use it where the tool latches or releases. Not offered for the first point, which is reached at `params_fast_speed` |
| `Record + verify` | Records the point with `verify`. Tool changes check there that the tool is mounted for a pickup or released for a dropoff, and stop with an error if not. The pin must already read as expected when you record it |
| `Undo jog` | Moves back the way the toolhead came, up to the last recorded point |
| `Refresh` | Updates the position in the dialog. It is the actual position, the points are relative to the park position |
| `Remove last point` | Drops the last point without moving, `Undo jog` can then go back further |
| `Save for all tools` | Writes the path to `[AFC_Toolchanger]`. Not offered if the tool has its own path |
| `Save for <tool>` | Writes the path to the `[AFC_extruder]` of this tool |
| `Cancel` | Drops the points and leaves the toolhead where it is. With detection the active tool follows the pins |

Jogs run at 10 mm/s and log the new position in the console. The dialog does not refresh on a jog,
only when you press `Refresh`, when the detection pin changes, and when you change the step or the
points. Tool changes and
loading or unloading a lane are refused while a calibration is running, also with
`custom_tool_swap` or `custom_unselect`. If a print is started, only `Cancel` and
`Remove last point` work until it is done. If the dialog was closed, run
`AFC_CALIBRATE_DOCK_PATH` again to get it back. From the console,
`AFC_DOCK_PATH_JOG X=<mm> Y=<mm> Z=<mm>` moves by any distance up to 50 mm, and
`AFC_DOCK_PATH_RECORD F=<factor>` records a point with another speed factor.

After saving, run `AFC_SELECT_TOOL` and `AFC_UNSELECT_TOOL` with a low `params_fast_speed` and
`params_path_speed` before you use the path at full speed.

## Without detection pins

AFC assumes no tool is mounted after a restart. The first `AFC_SELECT_TOOL` then skips the dropoff.
Mount nothing before starting, run `AFC_SET_ACTIVE_TOOL EXTRUDER=<extruder>` for the tool that is
mounted, or give every tool a `detection_pin`. All tools in a unit need a `detection_pin`, or none
of them.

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

The installer has an ATC unit type that writes this config for the number of tools you choose.
It sets `pin_tool_start: virtual` and `standalone_auto_load_unload: False` on every tool, so no
toolhead sensor is needed and filament is loaded and unloaded by hand. A tool that is fed by AFC
lanes can't use `virtual`, set `pin_tool_start` to a sensor pin or `buffer` there.
With a Hydra board it also sets `led_name` and `status_led_idx` of each tool to the LED of its port.

### Measuring the tool Z offsets

`AFC_CALIBRATE_TOOL_Z` touches the bed with every tool and sets `gcode_z_offset` of each tool. The
first tool is the reference and keeps an offset of 0, the others get their result minus the
reference result. Set a probe on `[AFC_Toolchanger]`, `cartographer`, `beacon` or `tap`. A beacon is
used in contact mode. `tap` is a Voron Tap or any klipper `[probe]` and runs `PROBE`, it does not
home Z again. Example:

```
z_probe: cartographer
z_probe_x: 175
z_probe_y: 175
```

`z_probe_temp` is the nozzle temperature to touch at, 150 by default. `z_probe_height` is the Z
where the toolhead starts and ends each touch, 10 by default. `z_probe_speed` and
`z_probe_lift_speed` are in mm/s. The position is in toolhead coordinates, so tool X and Y offsets
do not move it.

If `wipe: True` is set in `[AFC]`, each tool is wiped with `wipe_cmd` once it is hot, before it
travels to the probe. The log shows `waiting for <tool> to reach <temp>C before probing` while
AFC waits for the hotend.

`z_probe_preheat_next: True` starts heating the next tool while the current one touches the bed, so
the next pickup does not wait for it. It is off by default. Only turn it on if the heater of a
docked tool is powered. If it is not, Klipper stops with a heater error because the tool never
warms up. The preheated heaters are turned off again when the command ends or fails.

`z_probe_dock_after` is `True` by default, so the last tool is docked once the offsets are set and
saved. Set it to `False` to leave that tool mounted. A failed touch never docks the tool.

Home the printer first, with both tools docked or one mounted. The command picks up each tool, heats
it, touches the bed and turns the heater off again. `SAVE=0` only applies the offsets, by default
they are also written to `gcode_z_offset` in each `[AFC_extruder]` section. A failed touch changes
no offset.

When a `z_probe` is set, the `AFC_CALIBRATION` menu has a `Tool Z Calibration` button. It asks for
confirmation before anything heats or moves. `AFC_CALIBRATE_TOOL_Z PROMPT=1` opens the same dialog,
without `PROMPT` the command starts right away.

### Mounted tool after a restart

An ATC has one detection pin for all tools, so the pin only shows that a tool is mounted. AFC saves
the mounted tool in `AFC.var.unit` after every successful tool change. On startup it makes that
tool the active one again if the pin still sees a tool, and logs `restored saved tool` in
`AFC.log`. If the pin sees no tool, the saved tool is forgotten.

A tool that was swapped by hand while the printer was off can't be noticed, because the pin sees a
tool either way. Moves made with plain gcode are not tracked either. Tell AFC which tool is mounted
without moving:

```
AFC_SET_ACTIVE_TOOL EXTRUDER=extruder1
```

`EXTRUDER=none` says that no tool is mounted. A tool can only be set while the pin sees one, and
`none` only while it sees none.

