# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [01-01-2027]
### Fixed
- Issue where installer would crash when adding a unit if printer.cfg had an include with an absolute path

## [12-26-2026]
### Updated
- Moved code/files to new afc_lib structure

### Fixed
- Issue where ViViD or other lanes with selectors motors would still stay active after running PREP and after a lane was unloaded.

## [12-26-2026]
### Fixed
- Issue when user manually paused then did a lane change with T(n) command and then AFC would restore pos. Added check to make sure printer is not paused before trying to restore position during a lane change.

## [12-26-2026]
### Fixed
- Snapmaker U1 pulling filament back out of the toolhead and reporting a runout on resume after a lane was reloaded, or set as loaded with `SET_LANE_LOADED`, while the print was paused.

## [12-24-2026]
### Fixed
- BMCU: the pull of a strand out of a Snapmaker U1 head moved the extruder before the BMCU's
  motor turned, so the BMCU then pulled alone and the unload failed on its buffer. The
  extruder's move is now queued when the BMCU's motor is driven.
- BMCU: a pull-back no longer fails the moment its buffer reaches a stop. The buffer has to
  stay there for two seconds, so a tip that snags briefly in a bend or connector is pulled on.
- BMCU: an unload from a Snapmaker U1 head left the tip pinched in the extruder's gears or
  just past the head sensor. The extruder now retracts `tool_stn_unload` at
  `tool_unload_speed` in one move, as AFC's own unload does, with the BMCU pulling the same
  length beside it; the sensor is checked after the whole length, with
  `tool_max_unload_attempts` further moves. Moves still queued are waited out first, so
  the BMCU does not pull against gears that have not started.
- BMCU: with `rewind_on_unload` off, an unload now pulls the tip `unload_head_retract`
  (100 mm by default, 0 for none) back from the head instead of leaving it at the sensor.
- BMCU: the two seconds a strand may be held run on from one pull-back to the next of the
  same unload.
- BMCU: a load into a Snapmaker U1 head failed on a low coil reading although the filament
  had gone in. The load is now proven as Snapmaker's own is: by the BMCU measuring the
  strand going in, or by the coil, read while the last push runs and against Snapmaker's
  limits (`u1_coil_threshold_hard`, `u1_coil_threshold_soft`, no longer divided).
- BMCU: another try of a load the gears did not take pushed again from where the strand
  stuck. The BMCU now pulls it back and feeds it to the head sensor first.

## [12-24-2026]
### Fixed
- ACE 2 Pro commands and heartbeat polls going out while the unit was still answering a previous one on the half-duplex RS-485 link, corrupting or losing the reply and causing `feed_filament` timeouts and pauses. Requests are now sent one at a time, waiting for each reply before the next goes out.

## [12-20-2026]
### Added
- `SET_SPOOL_ID` accepts a `TAG_UID` to look up and assign the spool linked to an RFID/NFC tag UID in Spoolman, falling back to `SPOOL_ID` if no spool is linked to the tag. Tag lookup requires Spoolman 0.27.0 or newer; on older Spoolman, `SPOOL_ID` is applied directly instead, and an error is logged if `SPOOL_ID` wasn't also given.

## [12-13-2026]
### Fixed
- Updating Snapmaker purge logic to break purge lengths into smaller segements to not exceede extruders max_extrude_only_distance value.

## [12-10-2026]
### Changed
- AFC's logging module now ships as part of a new `afc_lib` package, installed automatically
  into Klipper's venv on install and update. No config or behavior changes.

## [12-09-2026]
### Added
- `finish_tail_on_runout`, `tail_size` and `purge_tail` options, set in `[AFC]` or per unit.
  With `finish_tail_on_runout: True` the print uses up the tail of an empty spool before
  changing to the runout lane or pausing. It pauses right away when there is no usable
  toolhead sensor and the tail length is unknown.

### Fixed
- Issue where homing is successful but sensors are not reading triggered after homing and end of failing after the retries

## [12-06-2026]
### Fixed
- Fixed issue with toolchanger cartesian moves introduced in klipper(f7e0207c4)

## [12-05-2026]
### Fixed
- Fixed breaking change from klipper(f7e0207c4)

## [12-04-2026]
### Added
- Added support for the BMCU running the BMCU-Klipper firmware 1.0.4 as the `AFC_BMCU` unit type. AFC talks to the
  firmware over the BMCU's serial port and needs no Klipper MCU or steppers for it. It includes the installer entry,
  the `templates/AFC_BMCU_1.cfg` template and the `AFC_BMCU_STATUS`, `AFC_BMCU_CALIBRATE_BUFFER`,
  `AFC_BMCU_CALIBRATE_CANCEL`, `AFC_BMCU_CLEAR_LANE`, `AFC_BMCU_SET_LANE_AT_HEAD`, `AFC_BMCU_SET_MERGER_DIST` and
  `AFC_BMCU_STOP` commands. `CALIBRATE_AFC LANE=<lane>` measures a lane's `dist_hub`, the distance from the BMCU to
  the merger.
- On a Snapmaker U1 head (`u1_filament_sensor_name`), BMCU lanes load and unload the way BMCU-Klipper's
  `snapmaker_u1` preset does.

## [12-03-2026]
### Added
- Creality CFS box temperature and humidity: shown in `AFC_CFS_STATUS` and unit status, and
  available as a `[temperature_sensor]` with `sensor_type: aht2x` and `cfs_unit`, so Fluidd and
  Mainsail show both.
## [12-01-2026]
### Fixed
- ACE 2 PREP no longer marks a lane staged at the hub just because its slot reads `ready`. Only a V1 unit
  preloads a fresh spool to the hub itself; on the ACE 2 a spool that was inserted but never staged came up with
  `load` true, and a tool load from it fed only the bowden length.
- An ACE lane whose spool was pulled back out while AFC was still staging it after the insert, or while the unit was busy
  with its own insert cycle, stayed `Loaded` over an empty slot until restart. The next settled poll that reads the
  slot empty now runs the normal removal for that lane.
- An ACE lane left `Loaded` (not staged, not in the toolhead) over a slot that has read empty on every settled poll
  for 30 seconds is now unloaded. The window restarts on any `ready` read and on a reconnect, so the empty reads
  the ACE gives after a power-up or USB reset do not unload anything.
- `LANE_UNLOAD` and `AFC_ACE_LANE_RESET` on an ACE lane that is neither staged nor in the toolhead, over an empty
  slot, now unload the lane without moving. They used to unwind the full eject length against an empty slot, and
  `AFC_ACE_LANE_RESET` left the lane `Loaded`.
### Added
- `variable_part_cooling_only_cool_poop` in `_AFC_POOP_VARS`. When True with `part_cooling_fan`,
  Poop keeps the fan off while extruding and runs it only during `purge_cool_time`.

## [11-28-2026]
### Fixed
- Park and Poop skip the safe-Y approach (`safe_loc_y`) when already at the target XY and
  X and Y are homed. Poop still exits to `safe_loc_y` after purging.
- ACE no longer breaks filament during tip forming and is more reactive to forwards/backwards moves during tip forming and toolhead cutting.

### Added
- Moving back afc bowden length + `hub_clear_move_dis` to make sure hub is really cleared when not using a sensor
- ACE lane calibration for a lane with a hub sensor failed once load_to_hub staged it right after prep. Calibrating that lane (or "All lanes") now ejects the selected lane(s), prompts to fully remove and reinsert filament, then runs calibration once Continue is pressed.
- `AFC_TOOL_STN_CALIBRATION` now starts measuring where the load stops after the `tool_end` sensor triggers when the lane's full load steps to it (standard load path with `pin_tool_end`), matching where that load starts `tool_stn`. It previously started at the `tool_start` sensor, so the saved `tool_stn` was too long by the `tool_end` load steps. (#935)
- `AFC_TOOL_STN_CALIBRATION` now keeps the buffer off from the gear load until calibration ends, as a full load does until its `tool_stn` move is done. With the buffer on, its multiplier changed how far the lane pushed the tip before the extruder gears gripped it, so the measured `tool_stn` depended on the buffer's state (with `pin_tool_end`, the load could stop a step early; with `pin_tool_start` only, the first jog moves would overshoot). (#935)
- A Spoolman spool rejected for its remaining weight no longer erases a `FILAMENT_ID` set with
  `SET_FILAMENT_INFO` while its lookup was pending.
- Clearing or ejecting a lane drops its pending Spoolman lookup, so the lookup cannot put the old
  spool and its `filament_id` back on the lane.

### Added
- Ability to turn on having AFC display a prompt to allow the user to select which lane goes with the correct T(n) macro when more than 4 of its T(n) mappings changed and user started print from printers screen or Snapmaker orca. Enabled with `u1_outside_map_enable: True` in AFC.cfg 

## [11-27-2026]
### Added
- Installer now support EMU-C boards.

### Updated
- `AFC_ACE_FEED_ASSIST` macro now does not require `ENABLE` and instead return the status of if the assist is active or not.

### Fixed
- When `UNSET_LANE_LOADED` is ran, ACE assist is now properly turned off.

## [11-26-2026]
### Added
- Added Creality CFS to the installer. Additional CFS units join the first box's chain: the installer
  writes their config with the shared hub, the next free `box_addr` and lane numbers, and a `box_uid`
  placeholder, and asks for the first box's uid if it has none.

## [11-25-2026]
### Fixed
- Buffers getting enabled when a lane is loaded and toolhead is docked during PREP

### Added
- Resetting steppers rotation distance when performing calibration to make sure correct rotation distance is being used while calibrating.
- Lanes keep a multi-color filament's colors and how they run. `SET_COLOR` takes
  `COLORS=<color>,<color>,...` and `COLOR_MODE=gradient|coaxial`, and a Spoolman spool's
  `multi_color_hexes` and `multi_color_direction` set them. `lane_data` gains `colors` (every
  color as `#RRGGBB`) and `color_mode` (`solid`, `gradient` or `coaxial`), and the lane's
  status gains `color_mode`. Both are saved across restarts. `SET_COLOR COLOR=` alone returns
  the lane to one color.

## [11-24-2026]
### Added
- Lanes carry a slicer `filament_id`, set with `SET_FILAMENT_INFO LANE=<lane> FILAMENT_ID=<id>`, saved
  across restarts, cleared with the spool's other values and published in `lane_data` and the lane's
  status. OrcaSlicer matches a lane's `filament_id` to pick the exact filament preset before falling
  back to the generic preset for its material.

### Changed
- `AFC_ACE_CALIBRATE_HUB` stores the measured lane to hub sensor distance less the hub's
  `hub_clear_move_dis` as `dist_hub`, so a staged ACE lane parks short of a hub sensor that sits
  past the point where the tubes merge. Recalibrate ACE lanes with a hub sensor after updating.

### Fixed
- Fixed a switched buffer and toolhead detection resulting in a bad multiplier when jam detection is enabled; resulting in false clog state. (#928)
- A print whose file Moonraker doesn't have, such as the virtual job Kalico's `PRINT_PA_TOWER`
  runs, no longer reports "Error getting data from moonraker" to the console at print start. The
  404 is logged as a debug message and the print continues with no toolchange count, as before.
  Other Moonraker failures are still reported as errors.
- Fixed ACE loads leaving the filament tip short of the extruder gears when the toolhead sensor
  sits above them: the unit now keeps feeding `load_gear_push` mm (default 20) past the sensor,
  at `tool_load_speed` alongside the extruder's `tool_stn` advance, and starts feed assist
  after that push..
- Fixed ACE feed assist staying off after a `LANE_MOVE` on the loaded lane: the unit ends assist on
  a slot it moves, so AFC now stops it before the move and restarts it after.

## [11-23-2026]
### Fixed
- Anycubic ACE lanes can be loaded with a physical hub sensor (`switch_pin` on the
  `[AFC_hub]`). ACE lanes have no load sensor, so a staged lane now counts as loaded on any
  hub type, not only a virtual one.
- `AFC_ACE_CALIBRATE` stores `afc_bowden_length` as the distance from where a lane parks to
  the toolhead sensor. It no longer adds `dist_hub` to a staged lane's measurement, and it
  subtracts `dist_hub` from an unstaged lane's. Re-run it if you shortened
  `afc_bowden_length` by hand to make loads work.
- ACE lane calibration only offers lanes that are prepped and not staged, and
  `AFC_ACE_CALIBRATE_HUB` refuses a staged lane.
- A restart where the ACE does not answer `get_status` in time no longer re-stages a lane
  that was saved as staged or loaded.

## [11-22-2026]
### Updated
- Updated Park.cfg, Poop.cfg and Brush.cfg macros to support interacting with the Creality K1 CFS Upgrade Kit Poop Chute

### Added
- Added support for loading only to gear when doing tool_stn calibration for units that use the `unit_load_lane` path, fixes issue #876.

### Fixes
- When running tool_stn calibration, now only showing lanes that are loaded instead of all possible lanes for the selected extruder.

## [11-21-2026]
### Added
- Filtering of message that get logged to AFC_ACE_serial.log, before it was very chatty and would constantly log to file. Logging that has been suppressed can be turned back on by adding `debug: True` into your unit config.

### Fixed
- Fixed buffer not getting enabled when `SET_LANE_LOADED` macro is used.
- Fixed Snapmaker U1/Snorca power-loss-resume potentially targeting the wrong toolhead or temperature after the lane mapping was changed from the printer's screen mid-print. AFC now pushes its T(n) mapping into snapmaker's print_task_config `extruder_map_table` during PREP and after a successful `SET_MAP` change, and resyncs AFC's own mapping from that table at the start of every print. (#824)

## [11-15-2026]
### Added
- Added support for Creality CFS (Creality Filament System) units with `[AFC_CFS]`: up to four boxes on one
  RS-485 chain sharing the 4-in-1 buffer as their hub, loads and unloads driven by the box through
  `unit_load_lane`/`unit_unload_lane`, RFID tag reading and an optional cutter switch. Example config in
  `templates/AFC_CFS_1.cfg`.

## [11-14-2026]
### Added
- Added a Compensator buffer, with support in the installer and an `adc_min_val`/`adc_max_val` pair so PSF-type buffers whose ADC values don't span the full 0.0-1.0 range are scaled to the correct FPS value.
- Added the ability to use ADC pins as buttons(multiple buttons on a single ADC pin) for AFC_button configs.
- Added the ability to run button calibration when AFC_button is setup to use ADC buttons.

### Changed
- `QUERY_BUFFER` now reports the raw, prescaled ADC value for PSF-type buffers.

### Fixed
- Fixed filament sensor debounce raising a `TypeError` for Snapmaker's and Kalico's `force`/`immediate` calling conventions.
- Fixed a signature-probing fallback that could invoke a filament sensor callback a second time when it failed for an unrelated reason.

## [11-13-2026]
### Updated
- Updated the way `run_script_by_command` was being called to work correctly with Kalico's PR 1052 changes and also work correctly with older Klipper versions.

### Fixed
- Fixed Cut.cfg's rip-length sync using the AFC_extruder section name instead of the
  real toolhead extruder name for `SYNC_EXTRUDER_MOTION`'s `MOTION_QUEUE`, which broke
  for custom `extruder_name` mappings (e.g. `e1` mapped to `extruder1`). (#784)
- Fixed `sync_to_extruder`'s guard only tracking whether a lane was synced, not which
  extruder it was synced to, so a resync to a different extruder could be silently
  skipped. (#775)
- Fixed a `TypeError` during a toolchange when the newly selected extruder had no lane
  loaded, by guarding TOOL_UNLOAD's unload block against a missing current lane. (#773)
- Fixed an `UnboundLocalError` in CHANGE_TOOL when adjusting extruder temperature on a
  lane that hadn't completed prep. (#781)
- Fixed PREP passing an incorrect selection-direction flag to `select_lane`, which is
  meant for lane loads, not prep. (#778)

### Changed
- `select_lane` now has the same parameters (`sel_dir`, `disable_selector`) across all
  unit types, instead of each unit accepting a different, inconsistent set. (#778)

## [11-09-2026]
### Fixed
- fix Cut.cfg macro to honor the safe_move_first when heading to safe park location

## [11-08-2026]
### Changed
- The `afc-debug.sh` script now runs completely on python and no longer requires any 3rd party dependencies.
- `afc-debug.sh` now saves a zip archive of the logs if the upload to termbin.com fails, instead of discarding them.

### Added
- `afc-debug.sh` now redacts secrets (API keys, passwords, tokens, credentials in URLs) and public IP addresses before uploading or zipping. Private and reserved addresses such as `192.168.x.x` and `10.x.x.x` are kept. Use `--no-redact` to disable.

### Fixed
- Fixed lane homing raising a `TypeError` on Kalico builds past PR #1052, which made `manual_home`'s `gcmd` parameter required.

## [11-07-2026]
### Fixed
- Fixed unload retries getting stuck on OAMS units by stopping the unit's motor via the bay error-LED state and retracting the extruder repeatedly to help free the jam between attempts.
- Fixed a stuck OAMS unit continuing to drive filament after all unload retries were exhausted, by force-aborting and stopping the unit's motor on final give-up.
- Fixed the OAMS unload operation's fixed 40-second timeout always reporting "MCU unresponsive" even when filament was simply jammed, by replacing it with encoder-stall detection plus a separate overall timeout backstop.
- Fixed OpenAMS engagement verification sometimes reporting a false failure (and false jam) by reading the "before" encoder count after the FPS-settle pause instead of before it.
- Fixed OpenAMS clog detection sometimes falsely triggering during tip-forming/cutting by stopping the clog monitor before that step during unload.
- Fixed the OpenAMS follower being left stopped and fighting the extruder before unload begins, by running it in reverse so filament pulled back during cut/park/tip-forming is taken up into the buffer.
- Fixed chattery OpenAMS f1s/hub-HES sensor readings being able to fire spurious runout/insert or load-state events, by debouncing both signals.

### Added
- Added a new `OAMS_SET_LED_ERROR` gcode command to manually set or clear a bay's error LED; setting the error state also stops the unit's motor for that bay, and clearing it does not restart the motor.
- Added `engagement_min_fps_drop` and `engagement_min_clicks` config options so OpenAMS engagement verification can be tuned per setup.
- Added extended `get_status()` fields exposing live OpenAMS state (connection, spool, sensors, action, clog/stuck detection) for macros and dashboards.

## [11-06-2026]
### Fixed
- Fixed unload so that ACE units are no longer fighting toolhead extruder when unloading
- Fixed ACE bowden calibration adding an unneeded 100mm pad to the measured unload distance
- Fixed ACE 2 turning its factory per-slot identify back on after every reset by resetting it
  on every connect and reconnect
### Added
- Added retries to ACE unload for a buffer that won't collapse to trailing and for a toolhead
  sensor that doesn't clear, matching the stepper-based unload's existing retry behavior
- Added ACE 2 rollback assist during the unload cut/tip-form so the unit reels in filament the
  extruder pushes back instead of fighting it
- Added `skip_factory_autostage`, `stage_initial_dist` and `eject_buffer` settings for ACE 2
  staging, migrated from the legacy `AFC_ACE2_rfid` section when present

## [11-04-2026]
### Added
- Added a `SET_FILAMENT_INFO` macro to optionally set filament vendor and name when not using spoolman. 

## [11-02-2026]
### Fixed
- Fixed a bug where a lane without an extruder stepper could error out if the `QUERY_BUFFER` macro was run. 
- An error will be thrown at startup if the led configuration is invalid, instead of erroring during a print.

## [11-01-2026]
### Added
- Added ability to choose extruder when first installing AFC and when adding additional units on a multi-toolhead system

## [10-31-2026]
### Fixed
- Fixed Bowden calibration not detecting an already extended buffer when `pin_tool_start` is set to buffer, which previously surfaced as an unrelated "failed to home filament back to hub" error. Fixes #742
- Fixed TD-1 calibration silently ignoring a failed move to hub/load instead of failing the calibration. Fixes #799
- Fixed CALIBRATE_AFC continuing on to Bowden/TD-1 calibration after an earlier LANE or Bowden step had already failed. Fixes #747
- Fixed Bowden calibration reporting a failure when homing actually succeeded but the move distance was greater than the fault distance.
- Fixed potential aht2x objects getting overridden in klippers heater factory. Now temperature_afc only registers aht2x once and then returns the correct temperature_ace/oams depending on type.

## [10-25-2026]
### Fixed
- Brought in fix from suchmememanyskill which fixes issue 828 where AFC would throw an error during printing if lanes T(n) index was not found in the gcode file metadata.

## [10-24-2026]
### Added
- Added support for ACE Pro(1/2) series filament changes, work originally done by J0eb0l
- Changed FPSEndstopWrapper class to be PollingEndstopWrapper since this is common enough and can now be used for filament_motion_sensor homing like what is on U1's printer as toolhead sensor.

## [10-16-2026]
### Added
- Added support for Isik Techs new OWLFC MCU board for NightOwl units
- Added installer support for the TurtleNeck 2 - Remastered edition. 

### Fixed
- `OAMS_CURRENT_PID_SET` now sends its gains to a dedicated current-loop MCU command instead of the pressure/FPS PID command, so setting the current PID no longer overwrites the pressure PID (closes #772).
- `OAMS_CALIBRATE_PTFE_LENGTH` no longer marks the unit as calibrating before validating that `SPOOL` was provided, so a missing `SPOOL` argument no longer leaves the unit stuck (closes #789).
- OpenAMS gcode commands (`OAMS_CALIBRATE_PTFE_LENGTH`, `OAMS_CALIBRATE_HUB_HES`, etc.) now dispatch using the resolved OAMS controller's configured `oams_idx` instead of a number parsed from the `oams` name, fixing mismatches when the two don't line up (closes #790).
- `AFC_OAMS` MCU command handles are now always initialized (`None` by default) and validated before use, so a failed `klippy:connect` lookup raises a clear error instead of an `AttributeError` later (closes #791).

## [2026-10-05]
### Fixed
- Sensor and endstop pins using Klipper's `~` (pulldown) prefix, e.g. `pin_tool_end: ~PA15`, no longer halt Klipper at startup with `Invalid pin description '~PA15'`.

## [09-27-2026]
### Fixed
- `SET_BUFFER_MULTIPLIER` macro no longer overwrites the active multiplier if it would put the system in an invalid state, instead waiting until the next switch trigger for the value to be applied (closes #870).

## [09-26-2026]
### Fixed
- The factor parameter for the SET_BUFFER_MULTIPLIER now allows setting both the High and Low factors to 1.0 instead of strictly greater than or less than respectively.

## [09-12-2026]
### Fixed
- The `install-afc.sh` script will now properly enumerate additional unit installs.
- The `install-afc.sh` script will now prompt for buffer selection on additional units.
### Added
- New `pin_tool_start: virtual` option for `[AFC_extruder]` sections: creates a virtual toolhead sensor for standalone toolchanger toolheads that have no physical sensor (closes #810).
- Added `standalone_auto_load_unload` variable to AFC and AFC_extruder configs so users can bypass the automated load for standalone lanes for both toolheads that have a sensor and virtual sensors. When this is disabled user will have to still manually load filament into the toolheads gears/hotend.

## [09-10-2026]
### Fixed
- Disabled ooze prevention by default, this was originally meant for toolchangers. But with a recent klipperscreen update, klipperscreen now sends tool number(T) when setting temperature for single toolhead printers and AFC does not set temp because this was defaulted as enabled.

## [09-04-2026]
### Fixed
- Fixed an issue where the `AFC_TEST_LANES` macro would potentially call the wrong PARK macro if a custom macro was
  defined by the user.

## [09-03-2026]
### Fixed
- Setting `remember_spool` to `False` will now actually set it to `False`.

## [08-31-2026]
### Fixed
- `install-afc.sh` / `update-afc.sh` now resolve the add-on directory from the script's own
  location (`SCRIPT_DIR`) instead of assuming `~/AFC-Klipper-Add-On`. 
- The Moonraker `[update_manager afc-software]` block is now written with the actual add-on path
  rather than a hardcoded `~/AFC-Klipper-Add-On`.
- `install-afc.sh` no longer ignores the `-m` (Moonraker config path) flag.

## [2026-08-24]
### Added
- Guided toolhead calibration macros for `tool_stn`, `tool_stn_unload`, and cutter retract length,
  including a gear/sensor-to-nozzle `tool_stn` measurement flow, unload/reload testing, and
  per-tool cutter variables for multi-extruder setups.

## [2026-08-23]
### Added:
- Added thread for writing vars to file so that slow disks don't have a chance to block on writes which could cause timer too close errors.
- Added thread for communicating with moonraker, converted most of the call to moonraker to be asynchronous so that AFC does not block klippers main reactor thread. Left some calls during start up sychronous and the calls for TD-1 when calibrating.

### Fixed
- AFC no longer crashes with `AttributeError: 'GCodeMove' object has no attribute 'absolute_extrude'` during tool changes on current Klipper master builds. Klipper renamed the `absolute_extrude` attribute to `allow_absolute_extrude` (v0.13.0-741 and newer); AFC now reads and restores whichever attribute name the host provides, so it keeps working on older and newer Klipper alike.

## [2026-08-22]
### Added
- Lane and extruder status LEDs can now overlay a `SET_LED_EFFECT` animation on top of the usual
  static color. Define a `led_effect <lane_or_extruder_name>_<state>` object and it's triggered
  automatically when that lane/extruder reaches the matching state. Only that lane/extruder's
  own effect is stopped on the next state change, and re-applying an unchanged state is now a
  no-op. Nothing changes for lanes without a matching effect defined.
- Added `templates/led_effects_examples.cfg` with example configs for the feature above.

### Fixed
- A few status LED updates (toolchanger tool-select, ViViD calibration, lane fault) now go through
  the same lane LED methods as everything else, so they pick up effects/colors consistently too.

## [2026-08-15]
### Breaking Change
- `RESET_AFC_MAPPING` has now been renamed to `AFC_RESET_MAPPING`

### Added
- Ability to map multiple T(n) macros to a single lane. New `AFC_ADD_MAPPING` and
  `AFC_REMOVE_MAPPING` macros add/remove T(n) mappings on a lane, and `AFC_ENABLE_MULTIPLE_MAPPING`
  turns the feature on (existing single-mapping behavior is unchanged until enabled).
- Added `AFC_SWAP_MAPPING` macro to swap T(n) mappings between two lanes. Infinite spool runout now
  uses this to move a lane's mappings to the runout lane automatically.
- `lane_data` records now carry `vendor_name`, `name` and `initial_weight`, and a lane's status reports
  `spool_vendor`. AFC already fetched all three during a Spoolman lookup but never published them, so
  anything reading `lane_data` could see a lane's material but not its brand. A slicer can now match a
  lane to a brand-specific filament preset instead of falling back to the generic preset for that
  material type (#808).

### Fixed
- `AFC_RESET_MAPPING` now renumbers T(n) mappings sequentially instead of reusing old numbers, so
  removing a unit no longer leaves gaps or stale high-numbered mappings behind. Newly assigned
  commands are now also re-registered with Klipper.
- `lane_data` sent to Moonraker is now keyed per T(n) mapping instead of per lane name, fixing
  OrcaSlicer picking up duplicate or incorrect filament data when multiple T(n) macros map to
  one lane.
- Fixed T(n) macro renaming so a command manually assigned in the config is still renamed
  correctly after it's moved to a different lane via a swap or multimapping.

## [2026-08-13]
### Fixed
- `LANE_UNLOAD` now reports its refusals as warnings instead of console-only messages, so they reach
  the message queue and show up in Mainsail/Fluidd and other clients. Previously, ejecting a lane that
  was loaded in the toolhead logged to the console only, and a standalone extruder with no lane loaded
  logged nothing at all - in both cases the command returned normally, so a UI could not tell a refused
  eject from a completed one.

## [2026-08-09]
### Fixed
- Fixed a "Timer too close" MCU shutdown that could occur when the PREP sensor releases while a
  load cycle is still in progress on the same or another lane (Fixing Issue #826).

## [2026-08-07]
### Added
- Ability to adjust HTLF selector after lane selection by adding `selector_cal_distance` variable in each lane.

## [2026-08-06]
### Added
- Added a `_AFC_DISPLAY_STATUS` hook, called around `TOOL_LOAD`/`TOOL_UNLOAD` with `pushing`/`retraction`
  state changes. Lets any display integration (e.g. a KNOMI screen) show a live animation during those
  actions instead of a generic "printing" icon, by defining a `_AFC_DISPLAY_STATUS` gcode_macro. No-ops
  completely if that macro isn't defined.
- Added ability to keep track when errors happen during load/unloading processes.
### Fixed
- Issues with lanes printing out of order when running AFC_STATS, also updated formatting to be more consistent.

## [2026-08-02]
### Updated
- The `BT_LANE_EJECT`, `BT_LANE_MOVE`, and `BT_CHANGE_TOOL` macros will now accept either a lane defined as `lane1` or
  just a numeric indication of the lane such as `1`. 
## [2026-07-26]
### Fixed
- Fixed issue 804 by exposing AFC_VERSION to `afc/status` and AFC object endpoints for moonraker

## [2026-08-23]
### Fixed
- AFC no longer crashes with `AttributeError: 'GCodeMove' object has no attribute 'absolute_extrude'` during tool changes on current Klipper master builds. Klipper renamed the `absolute_extrude` attribute to `allow_absolute_extrude` (v0.13.0-741 and newer); AFC now reads and restores whichever attribute name the host provides, so it keeps working on older and newer Klipper alike.

## [2026-07-24]
### Added
- Adding additional states and status so that fluidd/mainsail UIs can be updated to show what tools are being dropped off/picked up when swapping toolheads for toolchangers.
- Added filament_name and initial_weight status for lanes.
- Now checks and sets extruder temperature during prints using per-tool temperatures from
  the sliced file's metadata (does not fall back to the lane's default material temp while
  printing if no per-tool temperature is available).
- Added `disable_print_temp_check` config option to restore the previous skip-during-print behavior.

## [2026-07-22]
### Added
- Configurable hysteresis for FPS/PSF buffers prevents rotation-distance updates every 0.25s when the computed multiplier changes by 0.003 or less (absolute) from the last applied multiplier (default: 0.003).

## [2026-07-20]
### Added
- Added `AFC_START_OAMS_FOLLOWER` and `AFC_STOP_OAMS_FOLLOWER` macros to manually control an
  OpenAMS unit's follower motor.

### Updated
- Updated OpenAMS hardware support (`AFC_OAMS` / `AFC_OpenAMS`), including hub/FPS sensor
  handling, follower control, and retry-based load/unload.

### Fixed
- Fixed an issue where switching the active lane during an FPS reload could crash instead of
  updating the tool state correctly.

## [2026-07-19]
### Added
- Ability to use Snapmaker U1 side feeders to load filament to toolhead through AFC

## [2026-07-18]
### Fixed
- Issue where assist move would crash klipper if user didn't define `afc_motor_fwd` variable

## [2026-07-12]
### Added
- Added FPS_PSF (Filament Pressure Sensor / Proportional Sync-Feedback) buffer support, including virtual filament sensors for Mainsail/Fluidd integration.

## [2026-07-11]
### Added
- Added `enable_runout_in_bypass` configuration option (defaults to `False`) to allow users to enable toolhead filament sensor runout pausing when printing in bypass/manual mode.

### Fixed
- Fixed unexpected toolhead filament sensor runout pausing when printing in bypass/manual mode by defaulting the behavior to disabled.

## [2026-07-03]
### Added
- Defaulting `tool_max_unload_attempts` to zero in Snapmaker U1 AFC config file.
- Defaulting `restore_extruder_temp_on_load_or_unload` to True in Snapmaker U1 AFC config file.
- Defaulting print_current for EMU lanes to 0.4 since having print current at 0.8 can risk melting PLA filament.
- Ability to disable purging after first toolswap for standalone toolheads. This is enabled by default, to disable add `enable_standalone_purge: False` to AFC.cfg or per toolhead in AFC_extruder config sections.

## [2026-06-27]
### Added
- The ability to purge on next toolchange for standalone toolheads
- When running bowden calibration on Snapmaker printers, the toolhead is now moved to Y120 so filament can reach the gears during calibration. Without this move, filament can catch on the inside lip of the toolhead and produce an inaccurate bowden length.

### Fixed
- Improved extruder stepper enable/disable handling to avoid redundant updates and gracefully handle missing enable lines.
- Fixed extruder sync/unsync so repeated calls don’t re-trigger the same actions.
- Improved TMC current switching to reliably alternate between load and print modes.

## [2026-06-21]
### Added
- Ability to have AFC_extruder config section a custom name thats not `extruder(x)`, if `extruder(x)` is not being used then `extruder_name` variable needs to have the correct toolhead extruder name.
### Fixed
- Issue where adding `enable_tool_runout: False` would cause klipper to crash with message `Internal error during connect: cannot unpack non-iterable SwitchSensor object`

## [2026-06-20]
### Fixed
- Setting toolhead leds correctly during PREP for toolchangers
### Added
- Support for updating Snapmaker U1 print_task_config object with proper filament color, material, name, etc.

## [2026-06-19]
### Added
- Added support for HTLF2-Claymore Unit type.
### Fixed
- Fixed lane and unit ordering so that units and lanes show correctly in Fluidd/Mainsail panels

## [2026-06-07]
### Added
- Added support for toolhead sensor runout for standalone toolheads for toolchangers
### Fixed
- Fixed infinite runout to work correctly with toolchangers and single toolhead printers

## [2026-06-02]
### Added
- Added support for AFC correctly working with Snapmaker U1 pause/resume and power loss resume functionality.

## [2026-05-28]
### Added
- Added support for AFC working on Snapmaker U1
    - Added a signature check for trapq_append_sig c function since Snapmaker klipper add another parameter to this function call. When detected a zero is appended to a tuple before calling and unpacking args for trapq_append function.
    - Updated AFC_logger to detect if FILE_SIZE can be passed into super init method, this is needed to be compatible with Snapmaker U1 as passing in False for file size will cause the log to grow without any rollover.
    - Added `extruder` to filament switch config as its needed for Snapmaker U1, and also works on non Snapmaker klipper versions.
    - Updated install scripts to work correctly on U1 machine
    - Created new U1 install script to aid in installing AFC with `./install-afc.sh` and to have the ability to call this script from paxx12-Extended Firmware
    - Adding U1 specific config files for AFC.cfg, AFC_hardware.cfg and Snapmaker_Macros.cfg
- Added ability to call a park macro pre loading filament
- Added ability to always force override T(n) mappings with force_assign_map variable.
- Moved `tool_max_lane_unload_attempts` variable to reside at lane/unit configs, lane/unit will still inherit from AFC config if this variable is not set.
### Fixed
- Minor tweaks in AFC_vivid and AFC_stats files

## [2026-05-24]
### Fixed
- Toolchanger: unload support for hub:direct lanes
- Toolchanger: tool unload with eject for hub:direct_load lanes

## [2026-05-23]
### Fixed
- Fixed error where tool endstop was not being set correctly for homing when user had buffer set as pin_tool_start and an invalid buffer variable assigned in AFC_extruder config section. AFC now errors out if specified buffer config specified in AFC_extruder is not found.
- Fixed an issue where `SET_LANE_LOADED` could incorrectly report bypass-enabled errors on physical bypass switches when no filament was present. `SET_LANE_LOADED` now correctly detects filament in bypass and only errors when appropriate.
- Fixed calibration issue where 0 was being passed into `AFC_RESET` causing an error to display about invalid distance.
### Added
- Error message now pops up in calibration window when errors occur, no more searching console log to find applicable error.
- Reset to hub button now only shows up when distance is not zero.

## [2026-05-16]
### Added
- Support for EMU unit types
- Supports EMU without hub sensor(virtual) and with hub sensor
- Added new variable to use dist_hub instead of afc_bowden_length, currently only valid for EMU units.

## [2026-04-15]
### Added

## [2026-04-06]
### Fixed
- Toolchanger: Issue where standalone toolheads would try to heat to 0.
### Added
- Added `FORCE` parameter to `LANE_MOVE` to allow lane movement during a toolchange
- Added support for negative `rip_length` in `AFC_CUT` for cutter-above-extruder printers

## [2026-04-05]
### Fixed
- Fixed bug where `SET_BUFFER_MULTIPLIER` would not properly parse lowercase multiplier names.

## [2026-04-04]
### Fixed
- Fixed issue where lane was trying to be looked up by keyname with `self.current` when the property returned `None`. Switched to using `self.lanes.get` since this is a safer operation.

## [2026-04-01]
### Added
- Added support in the `install-afc.sh` script for the HTLF Claymore.

## [2026-03-30]
### Fixed
- Updated the `install-afc.sh` script to implement a `safe_copy` feature to prevent accidental overwriting of existing configuration files in 
  certain circumstances.
- Fixed an issue where using a custom unit name when installing would not properly update the unit name for buffer configurations.

## [2026-03-27]
### Added
- Toolchanger: Restoring previous temperature when asynchronously loading standalone toolheads
### Fixed
- Toolchanger: Issue where standalone toolheads would cause a homing error when trying to load/unload filament
- Fixing indentation issue found in `prep_callback` method in AFC_lane.py

## [2026-03-26]
### Added
- Adds support for a new `AFC_SET_SPOOL_TEMP` in order to manually set extruder/bed temps for a lane when not using Spoolman.
### Fixed
- Fixed issue found where AFC was querying moonraker 4 times a second for TD1 data and could take up to 25% CPU usage from lower end SOCs

## [2026-03-25]
### Fixed
- Issue where spool weight calculation would be wrong in AFC when using multiple toolheads

## [2026-03-23]
### Added
- Adds support for weight based spool runout to help support spools with hooked ends. See documentation for more details.

## [2026-03-21]
### Fixed
- Fixed initial load failure when an extruder is loaded with a different lane than the first in the print.

## [2026-03-20]
### Added
- Adds support for specifying multiple LED objects/RGB ports in a single led_index string (e.g. `AFC_Indicator1:4,RGB1:1-4,RGB2:4-6`)

## [2026-03-17]
### Fix
- Corrected pin for [board_pins Vivid_1] From RFID0_CS=PD14 to RFID0_CS=PB14

## [2026-03-15]
### Added
- Toolchanger: Added `NEW_EXTRUDER_TEMP` parameter to Tn commands to set temperature before the tool change begins.
- Toolchanger: Added `toolchange_temp_drop` config option to automatically lower the old extruder's temperature during toolchange.

## [2026-03-11]
### Update
- Updated the Cut.cfg macro to support cut locations with axes configurations other than XY. New configuration variables were added for individual axis. The behavior of `pin_loc_xy` remains unchanged. New axis-specific variables were added to avoid pin/toolhead collisions. The behavior of `safe_margin_xy` did change slightly and the Y coordinate is now used when calculating the safe coordinate for the move. An option has been added to skip the post-cut safe move for configurations where the next move is known to be safe (such as a move to purge or wipe.)
- Updated the Cut.cfg macro to support cut locations with broader axis configurations:
  - Added per-axis configuration variables (`pin_loc_x`, `pin_loc_y`, `pin_loc_z`) to support axis combinations beyond XY (e.g., XZ, YZ, XYZ). The behavior of `pin_loc_xy` remains unchanged.
  - **Breaking change**: `safe_margin_xy` now calculates the safe Y-coordinate using the Y-axis midpoint (`max_y/2`) instead of the X-axis midpoint, improving collision avoidance for diverse printer geometries.
  - Added `safe_move_first` option to specify which axes to move in first when doing the safe move.
  - Added `post_cut_safe_move` option to skip the post-cut safe move when the next move is already known to be safe (e.g., moves to purge or wipe locations).

## [2026-03-07]
### Fix
- Added error checking when homing during a Tool Load or Unload, if a homing error (like communication timeout or something similar) happens during these calls that AFC displays error and returns early.
- Updating cut/kick/poop macros to help with TTCs when calling these macros

## [2026-03-06]
### Added
- Ability to check if toolhead is loaded when using buffer as toolhead sensor, add `enable_buffer_tool_check: True` to AFC_Boxturtle/AFC_vivid etc config section to enable.

## [2026-03-03]
### Update
- Updated PREP logic for ViViD to check if filament is loaded by moving filament to load sensor. ViViD no longer relies on saved `loaded_to_hub` state.

## [2026-03-01]
### Added
- Added `selector_cal_distance` to AFC_lane for units like ViViD that have selectors. If this value is set AFC will move the selector the supplied distance in mm. This is to help make sure selectors have a good grip on the filament.
### Update
- Added macro AFC_RESET language to message when failing to load filament to toolhead.
- Added raw_load_state, this always returns the current state of the load sensor. Updated some load_states to raw_load_state.
- Rearranged timeout in prep_callback to help stop message popping up that lane cannot load because printer is moving or homing.
- Added logic to ViViD units to try multiple times to load filament to load sensor.
### Fixed
- Fixed issue where lane would not stop retracting back when running PREP and AFC tries to fix lane. Updated moves to be homing if homing is enabled.
- Fixed issue where internal state was not being set correctly when fixing a lane during PREP.

## [2026-02-27]
### Added
- New `lower_extruder_temp_on_change` config option in `AFC.cfg`. When set to `False`, AFC will not lower the extruder temperature during a filament change as long as the current temperature is already sufficient for the target material (within 5°C). Defaults to `True` to preserve existing behaviour.
- Added load‑then‑home support with new load_then_home and load_undershoot config options at AFC, unit, and lane levels.
- Added new DIST_HUB speed mode and updated speed/accel selection logic; BoxTurtle now uses DIST_HUB for hub‑distance moves.
- Adjusted HUB speed‑mode mapping to short‑move parameters and cleaned up related move‑to‑tool logic.
- Added AFC_UNSELECT_LANE macro to move selector to ungrip filament for units that have selectors
- Added AFC_RECOVER_LANE to reset internal lane variables when filament was removed during power off, this should be used as a last resort and it should not be made a habit to remove filament from units when power is not applied and AFC not running.

## [2026-02-25]
### Fixed
- Error where level was removed from AFC_error method, but calling functions were not updated and were still trying to pass in level parameter

## [2026-02-24]
### Fixed
- Issue where trying to load another lane while loading a lane could cause klipper to crash
### Added
- Toolchanger: Added per-toolhead variable overrides for macros via `_AFC_<base>_VARS_<extruder>` companion macros.
## [2026-02-23]
### Fixed
- The update-afc.sh script will now check to ensure the printer is returning any status other than `Printing` when checking
  if it can restart Klipper. This includes the `idle` state, which was not checked before.

## [2026-02-22]
### Fixed
- Stutters in toolhead movement when print assist kicks in are fixed.
- Fixed compatibility issue with Klipper homing changes introduced in git hash 57c2e0c by detecting and using the new probe_pos parameter when available.

## [2026-02-21]
### Added
- Toolchanger: Merged homing changes from DEV and updated homing code to work properly with toolchanger

## [2026-02-20]
### Fixed
- Refactored lane calibration workflow.
- Improved calibration prompts and added warnings for lanes requiring ejection (currently only for ViViD systems).
- Blocked calibration when toolhead is loaded.

## [2026-02-18]
### Fixed
- Toolchanger: Fixed M104/M109 macros to work as expected on tools when a lane is not yet loaded

## [2026-02-17]
### Added
- HTLF homing to home pin now uses homing logic when enabled
### Fixed
- Updated the install-afc.sh script to properly allow renaming of additional units.

## [2026-02-15]
### Added
- ViViD unit support, including new MCU configuration and pin mappings (RFID has yet to be implemented).
### Fixed
- Wrong pin assignment in QuattroBox MCU alias for MMB v2.0

## [2026-02-11]
### Added
- Ability to save current extrude temp when loading/unloading and restore temp if `restore_extruder_temp_on_load_or_unload` is set in AFC.cfg

## [2026-02-09]
### Added
- The `update-afc.sh` and `install-afc.sh` script will now show a warning if it is unable to restart Klipper when either upgrading or installing the software. 

## [2026-02-06]
### Added
- Adds homing-aware filament movement (new config flags homing_enabled, home_to_hub, home_to_tool); replaces many move/move_advanced calls with move_to (endstop-aware moves), updates calibration, load/unload and hub/tool flows, and adds type hints and small error/logging tweaks. Default homing behavior is enabled.

## [2026-02-05]
### Added
- User can now set an AFC_POST_PREP macro which will automatically run immediately after a new spool is loaded into a lane. Macro is also configurable by adding a `post_prep_macro` variable to AFC_stepper/AFC_lane or in AFC Units (AFC_BoxTurtle, AFC_HTLF, etc).

## [2026-02-01]
### Added
- Update Cut Macro to support kalico-bleeding-edge-v2 nonlinear pressure advance

## [2026-02-02]
### Added
- `ignore_spoolman_material_temps` configuration option added to ignore extruder temperature set in spoolman and instead fallback to default material temps when switching filament

## [January 2026]
### Added
- Toolchanger: Ability to supply custom macro name for tool_swaps with `custom_tool_swap` variable.
- Toolchanger: Ability to supply custom macro name for unselecting tool with `custom_unselect` variable.
- Toolchanger: Ability to prevent M104/109 macros from setting extruder temp for ooze prevention when lane (T mapping) belongs to current active extruder but is not the currently loaded lane. This can be disabled by setting `disable_ooze_check` variable.
- Toolchanger: Added `maps` variable to AFC get_status
- Toolchanger: Support for tracking selecting/unselecting toolheads for toolchangers
- Toolchanger: Support for using tool_probe instead of detection pin in Klipper-Toolchanger so AFC can properly detect which tool is loaded
- Toolchanger: Added AFC_SET_TOOLHEAD_LED macro which sets print leds based off passed in mapping
- Toolchanger: Added ability to set toolhead leds directly with AFC_SET_EXTRUDER_LED macro
- Toolchanger: New variables(led_name, status_led_idx) were added to support setting toolhead leds
- Toolchanger: Updating message during PREP to print out if toolhead is detected on shuttle
- The afc-debug.sh script will now upload the AFC statistics from moonraker for easier troubleshooting.
- Updates to help with false clog/feed detections
- Resetting filament position for clog detection when starting a new print
- Added debugging messages when doing unloading filament from toolhead for tool_stn_unload movements
- Check to verify user's macros positions are set correctly and not left as default values. Changed default values to -99,-99 etc, just in case someone does truly have their positions at -1,-1.
- Added ability to remember last ejected spool via new `SET_REMEMBER_SPOOL` macro.
### Changed
- Toolchanger: Updated buffer logic to internally store active lane buffer is enabled for, this better allows multiple buffer to be active for different lanes in IDEX type setups.
- Toolchanger: Updated `on_shuttle` logic for setups like IDEX setups where KTC is not used but AFC_toolchanger is still included
- Toolchanger: The install-afc.sh script will now allow users to install as root if it detects the user is running a SAF K1 environment.
- Toolchanger: Updated multiple functions to set toolhead led status based off current state
- Restructured how extruder load/unload counts are stored in moonraker database to work better for toolchangers.
- Added ability to track cuts per toolhead for toolchangers.
- Changed how average times are calculated. Use `AFC_RESET_STATS EXTRUDER=all` to use new `total_time/count` calculation.
- Merged normal and skinny AFC_STATS printout into one function and changed printout format to work better with toolchangers.
- The install-afc.sh script will now allow users to install as root if it detects the user is running a SAF K1 environment.
- The install-afc.sh script will now properly allow users to install the software from a .zip archive if a Git based installation is not available.
### Fix
- Toolchanger: Implemented some fixes to prevent klipper crashing when calibrating HTLF units
- Toolchanger: Fixed `spoolman_set_active_spool` error during PREP
- Toolchanger: Fixed default poop macro for toolchangers with per-tool fans defined
- Resolved bug where when running `AFC_TEST_LANES` on a single lane, the z axis would not reset correctly, resulting in a constantly increasing z height.

## [December 2025]
### Added
- Updated spool assist cruise time calculations to be more linear with spool weight
- Toolchanger: Ability to use TD-1 device on direct load lanes
### Changed
- Toolchanger: td1_device_id is now required to scan filament
- Updated AFC_CUT macro to move to pin first before doing filament retraction.
- Updated AFC_CUT macro so that is more safe for toolheads with cutters that move in the forwards/backwards movement. 
- Updated AFC_CUT macro to clear pin once cutting is done so that is safer for toolheads with forward/backward cutters.
### Fixed
- Fixing issue where order mattered when creating flat config files, replaced lookup_object with load_object so klipper would not error out and instead load object if it was not already loaded.
- Fixed issue where AFC would crash klipper when trying to find git version when git folder does not exist
- Fixed issue where AFC would cause error if log file variable was not passed into klipper service
- Fix output of `AFC_TOGGLE_MACRO` to correctly report state of WIPE macro
- Fixes issue where klipper would crash for HTLF units when homing and moving lanes during prep
- Fixes bug where print current is not correctly set back to correct value after using LANE_MOVE macro.
- Fixed a bug when installing a HTLF, all MCU definition files would be copied over instead of just the selected board type.

## [November 2025]
### Added
- Added `spool_id` field to `lane_data` namespace for Spoolman integration (#575)
- **Buffer Fault Detection System**: New filament fault detection feature for AFC buffers to detect clogs, and feeding issues.
  - Monitors extruder position and buffer state changes to detect abnormal conditions
  - Configurable sensitivity (0-10 scale, where 0 disables, 1 is least sensitive, 10 is most sensitive)
  - Automatically pauses print and provides diagnostic messages when faults are detected
  - Distinguishes between clog detection (buffer advancing/expanding state) and AFC feeding issues (buffer trailing/compressing state)
  - Timer-based monitoring with configurable CHECK_RUNOUT_TIMEOUT (0.5s default)
- **New Command: `SET_ERROR_SENSITIVITY`**: Allows dynamic adjustment of fault detection sensitivity during runtime without restarting Klipper
  - Supports values 0-10 (0 disables fault detection, 1 least sensitive/100mm, 10 most sensitive/10mm)
  - Automatically enables/disables fault detection timers based on sensitivity changes
  - Usage: `SET_ERROR_SENSITIVITY BUFFER=<buffer_name> SENSITIVITY=<0-10>`
- Enhanced `QUERY_BUFFER` command to report fault detection status and current sensitivity level
- Toolchanger: Adding ability to control/swap toolheads that do not have a unit(BoxTurtle, HTLF, etc) attached to the toolhead.
- Toolchanger: Add support in the `afc-install.sh` script to support OpenAMS units.
### Changed
- Reversed buffer fault detection sensitivity scale: sensitivity value of 1 is now the least sensitive (100mm fault distance) and 10 is now the most sensitive (10mm fault distance). This makes the scale more intuitive where higher numbers mean more sensitive detection
- Buffer callbacks (`advance_callback` and `trailing_callback`) now integrate with fault detection system
  - When fault detection is enabled during printing, buffer automatically adjusts monitoring with extra-low/extra-high multipliers
  - Stops fault timer when buffer is not actively engaged
- Buffer enable/disable now properly manages fault detection timers to prevent false positives
- Updated error message when using the SET_LANE_LOADED command to be more descriptive.
- Consolidated all variables for the `POOP` macro to be in the `AFC_Macro_Vars.cfg` file instead of being split in two places.
- Removed code for Belay.
- Cleanup terminology around compressing/expanding of the buffer to make it easier to understand for users.
### Fixed
- Buffer fault detection now respects the `enable` state and only triggers during active printing with movement
- Fixes an issue where spoolman was not updating a loaded spool in toolhead
- Clarified fix message if during AFC calibration, the filament fails to reach to hub sensor.
### Update
- Changed unload order for infinite spool to prevent excess nozzle oozing when ejecting spool. New unload order is: Unload Tool->Eject Spool->Load rollover lane

## [October 2025]
### Added
- Toolchanger: Adding code from JOeB0l to support OpenAms Units
- Toolchanger: Added `is_direct_hub()` helper method to detect 'direct' and 'direct_load' hub types
- Toolchanger: Updated calibration logic to handle direct hub lanes using bowden calibration for `dist_hub` length
- Toolchanger: Enhanced tool swapping and activation logic with better multi-extruder support
- Created a new folder for community-contributed mods and configurations at ``/community_mods/``
- Added Blurolls AFC-X mcu board with a path of ``/community_mods/mcu/AFC-X.cfg``. [Customer image of board](https://ae-pic-a1.aliexpress-media.com/kf/A030fad34724c426ba8564ca98bb570dfQ.jpg_.webp) Colors do **NOT** match the product description on online retailers.
### Fixed
- Fixed klipper crashing when commanding distance of zero for LANE_MOVE macro.
- Resolved a bug where runout logic could potentially be triggered during a toolchange.
- Resolved a bug where AFC_STATUS would crash klipper when using buffer as toolhead sensor and last lane was loaded into toolhead.
- On startup, or when assigning a spool to a lane, AFC will now check the weight of the spool to check if it is either zero, null,
  or a negative value. If any of these conditions are met, AFC will not assign the spool. This check can be disabled by 
  setting `disable_weight_check: True` in the `[AFC]` section of the `AFC.cfg` file.
- Fixed issue with debounce logic on latest version of Kalico.
- Capitalized AFC_CALIBRATION help text
- Removing returning TD-1 color as color in api endpoint, TD-1 color is still returned in td1_color variable per lane
- Current toolchange will return zero if current toolchange is below zero(starts at -1 when first starting a print)
- Added additional logic when parsing TD-1 scan_time to work with updated format in moonraker

## [September 2025]
### Added
- Allow `tool_stn_unload` to be `0` for toolheads with cutter above extruder.
- Support to move filament to TD-1 device that is inline with PTFE tube to gather TD and color
- Support to push lane information to moonrakers `machine/lane_data` endpoint so that third-parties can pull this information easily(eg. orcaslicer)
- Added ability to auto level when `auto_level_macro` is defined with a valid leveling macro.
- Check to verify that pin_tool_start/end is not set to `Unknown`, throws error if pins are set to `Unknown`.
### Fixed
- Logging the same information multiple times to AFC.log file
- The `AFC_LANE_RESET` macro will properly check for input instead of crashing Klipper.
- Compatibility issue with klipper after version v0.13.0-190-g5eb07966
- Issue with older klipper version before debounce button was added

## [August 2025]
### Added
- Catch for JSON decode error when trying to read and load AFC.var.unit file
- You can now use the `install-afc.sh` script to delete the `AFC.var.unit` file if necessary. This option is located under
  the `Utilities` menu.
- Added a new command to test lane loading and unloading in an automated and random fashion (`AFC_TEST_LANES`). Please
  see the documentation for more information on how to use this command and it's various options.
- Option to delay/debounce switches. Debounce delay is defaulted to zero but can be updated globally by adding `debounce_delay: <delay_value>`
  to AFC config section. Or this value can be added per AFC_extruder, AFC_hub, AFC_stepper/AFC_lane configs. Runout can be also disabled by
  turning off filament switch in gui, if PREP sensor is disabled this will also disable infinite spool rollover. When klipper is restarted
  all switches will be enabled again.
- Servo option to brush macro.
### Fixed
- Issue where TMC section search would error out if not defined. Search is now gated behind user enabling print_current variable. If a user is using a different driver, like a4988 for example, AFC will not error out as long as print_current variable is not defined.
- Issue where HTLF unit would not select lane and sync with extruder when running prep
- A negative `afc_unload_bowden_length` is no longer able to be set by the calibration routine. 
- The `install-afc.sh` script will no longer tell you it removed the `velocity` setting if it didn't exist.

## [July 2025]
### Added
- Software defined physical buttons are now available and supported. See documentation for more information on how to set them up.
- New command `SET_NEXT_SPOOL_ID` to be used with a QR scanner tool or macro that automatically sets the id of the next spool loaded.
- Support setting tool_max_unload_attempts to zero to bypass buffer unloading checks
- Toolchanger: `deadband` variable to `AFCExtruder` (configurable per extruder, default: 2°C). This sets the temperature deadband for extruder heaters, allowing more flexible temperature control during tool changes.
- Toolchanger: New lane status: `INFINITE_RUNOUT` in `AFCLaneState`. This status is used to indicate a lane that has triggered infinite spool/runout logic.
- Toolchanger: Infinite runout handling: When infinite spool is triggered, the target lane's status is set to `INFINITE_RUNOUT` and the toolchange logic now supports heating the next extruder and waiting for it to reach temperature before resuming.
### Changed
- Toolchanger: Tool change logic (`CHANGE_TOOL`) now detects infinite runout state and, if present, heats the next extruder to the correct temperature (using the new `deadband` value) before proceeding.
- Toolchanger: Refactored extruder heating logic into a new `_heat_next_extruder` helper function, which sets the current extruder to 0°C and heats the next extruder as needed.
- Toolchanger: Improved temperature waiting logic with `_wait_for_temp_within_tolerance`, now supporting a default tolerance of 20°C and using the new `deadband` value for more precise control.
### Fixed
- Updated the `SET_MAP` command to correctly handle `MAP` parameters in either upper or lower case text. 
- Error with infinite spool where klipper would crash if runout was set to `None` instead of `"NONE"`
- Added a check when enabling virtual bypass to make sure a lane is not loaded when enabling.
- Issue where localhost and http were hardcoded, allows user to specify custom url. Fixes issue 484.
- Updated code to inform users when trying to assign spoolman ID to a lane and that same spool ID is already assigned to another lane.
- Race condition between klipper and moonraker when trying to get stats from moonraker database
### Updated
- The `install-afc.sh` script will now only copy relevant MCU files when installing a new unit. 

## [June 2025]
### Added
- Toolchanger: `led_tool_loaded_idle` led status color. This is used when a lane is loaded to a tool but that tool is not active. Primary use, toolchangers.
  - This is available to be set globally, per unit or per lane.
- Toolchanger: `custom_load_cmd` to AFC_lane. This offers flexiblilty for set ups that aren't using the standard AFC load sequence.
  - Setting this will override the standard AFC load sequence.
  - This will still check the toolhead presensor state to confirm load *pre extruder toolhead sensor required*
- Toolchanger: `custom_unload_cmd` to AFC_lane. This offers flexibility in how the system unloads
  - This will override and bypass the standard AFC load sequence.
  - There is no check for toolhead sensor after completion so it will assume the unload was successful.
- Toolchanger: `TOOL_SWAP` state and `tool_swap` method: Enables robust tool swapping between extruders.
- Toolchanger: `AFC_M104` and `AFC_M109` commands: Allow setting extruder temperature for a specific tool (e.g., `T0`, `T1`).
  - `AFC_M109` now supports a `D` (deadband) parameter to allow faster tool changes or print starts when exact temperature isn't required.
- Toolchanger: Macro override logic: Safely renames built-in macros (e.g., `M104`, `M109`) with AFC-specific implementations.
- Toolchanger: `current` property: Provides a consistent interface for getting the currently loaded lane.
- Toolchanger: `get_lane_by_map` and `get_current_extruder` helpers: Simplify tool/lane mapping.
- Toolchanger: `_wait_for_temp_within_tolerance` helper: set and wait for temp with in range. to help with the "deadband" functionality
- Toolchanger: `temp_wait_tolerance` config option, this is used for functions that check and set temperatures. Goes under `[afc]` config section
- Runout/break/jam detection for hub and toolhead sensors:
- If the toolhead or hub sensor detects runout but upstream sensors still detect filament, the print is paused and the user is notified of a possible break/jam (no eject or endless spool mode is attempted).
- Runout/pause logic only triggers during normal printing states, preventing false positives during lane load/unload or filament swaps.
- `handle_toolhead_runout` and `handle_hub_runout` methods added to `AFCLane` for special handling of break/jam scenarios at the toolhead and hub.
- Hub sensor callback now calls `handle_hub_runout` on all associated lanes when runout is detected.
- Added an option to disable skew_correction for kinematic moves.
- AFC now errors out when using buffer as toolhead sensor and it fails to decompress when loading/unloading.
- Added support for the AFC-Pro board in the installer to install an 8-Lane Boxturtle.
- The `RESET_AFC_MAPPING` macro will now also reset any runout lane configurations.
- Ability to turn on print assist if spool falls below a certain weight
- Weight defaults to 1kg when first inserting spool
- `AFC_CLEAR_MESSAGE` macro to clear current message that would be displayed in gui's
- When saving variables and key is not found in current AFC files, a new file `AFC_auto_vars.cfg` will be created and variables will be added to that file
- Support for [QuattroBox](https://github.com/Batalhoti/QuattroBox) filament changer. QuattroBox can be chosen in install script for new or additional units to add to your printer
- There is now a configurable option `error_timeout` in the `[AFC]` section of the `AFC.cfg` file. This option allows 
- The `afc-debug.sh` script will now also include the `moonraker.conf` file if it is present.
### Changed
- Toolchanger: The load sequence for the command `TOOL_LOAD` is now pulled out to it's own function for more flexiblility
- Toolchanger: The unload sequence for the command `TOOL_UNLOAD` is now pulled out to it's own function for more flexibility
- Toolchanger: The status of a tool loaded lane that is not the current extruder will now be set to `led_tool_loaded_idle` for a more clear led status.
- Toolchanger: Tool change and load/unload logic: Refined for multi-extruder systems with better tool selection, activation, and sync.
- Toolchanger: Temperature control: Now supports tool selection by name and improved lane-to-extruder mapping.
- Toolchanger: Lane and extruder state logic: Refactored for consistency across tool changes and buffer interactions.
- Toolchanger: Error handling: Clearer messages and logs for lane and tool operations.
- Enhanced runout logic in `AFC_lane.py`, `AFC_extruder.py`, and `AFC_hub.py` to support multi-sensor and break/jam detection.
- The `afc-debug.sh` script will now create a zip file of the logs if the `nc` utility is not available. 
### Fixed
- Issue #476 where turn off led macro didn't turn off LEDs while printing
- TTC's that some users were having that was induced by commit `1201bcc`
- Toolchanger: Inconsistencies in lane/extruder state after tool changes or buffer operations.
- Toolchanger: Errors when buffer or stepper objects were missing.
- Addresses issue [#389](https://github.com/ArmoredTurtle/AFC-Klipper-Add-On/issues/389) and [#387](https://github.com/ArmoredTurtle/AFC-Klipper-Add-On/issues/387)
- Added cutting direction check to _MOVE_TO_CUTTER_PIN. This prevents crashes when using front/back cutting motion.
- Ensure `default_material_temps` name matching in temperature selection logic is case-insensitive.
- Updated `cycles_per_rotation` value to be less aggressive at 800 for print assist
- Updated `enable_assist_weight` value to be 500 so print assist start once weight gets below 500 grams
- Issue where espoolers would move way faster than normal when weight was below empty spool weight.
- `unknown command: Prompt_end` error will no longer show when users try to exit out of Happy Printing popup after AFC_CALIBRATION is done
- Lanes are now marked a loaded_to_hub when bowden calibration happens
- Fixed issue where HTLF might error out when first homing during PREP
- Fixed function that auto assigns T(n) commands to check and verify that other T(n) commands are not already registered outside of AFC
### Removed
- Toolchanger: Direct assignment to `self.current`: Replaced with controlled access via the `current` property.
- Removed the version checking functionality for force updates from the `install-afc.sh` script. 
### Updated
- RESET_AFC_MAPPING function to reset manually set lane mapping in config to correct lane
- The `install-afc.sh` script will now display the version when an update is completed.

## [May 2025]
### Added
- Updated park to allow moving to an absolute z height after the x,y move. This is intended to reduce oozing during unload and load prior to using the poop command.
- Some AFC macros are now exposed in Mainsail/Fluidd. 
- Added `auto_home` support,
- Added statistics tracking for tool load/unload/total change, n20 runtime, number of cuts,
  average load/unload/full toolchange times, and number of load per lane.
- Added ability to track when last blade was changed and how many cuts since last changed
- `AFC_STATS` macro added to print statistics out. Set `SHORT=1` to print out a skinny version
- `AFC_CHANGE_BLADE` macro added for when users change blade as this reset count and updates date changed
- `AFC_RESET_MOTOR_TIME` macro added to allow users to reset N20 active time if motor was replaced in a lane
- Added common class for easily interacting with moonraker api
- Updated to use moonrakers proxy when fetching spoolmans data
- Added getting toolchange count from moonrakers file metadata, `SET_AFC_TOOLCHANGES` will be deprecated
  Moonrakers version needs to be at least v0.9.3-64
- Updated import error message to pull from a common error string in AFC_utils.py file
- Clearing pause in klipper when starting a print
- Warning message is outputted when number of cuts is within 1K of tool_cut_threshold value
- Error message is outputted when number of cuts is over tool_cut_threshold
- new macro `AFC_TOGGLE_MACRO` to enable disable other macros.
- added quiet mode support. `quiet_moves_speed` on `AFC.cfg` dictates the max speed when quiet mode is enabled.
- new macro `AFC_QUIET_MODE ENABLE=1/0 SPEED=<max_speed>` to allow modifying `quiet_moves_speed` and enable/disable quiet mode.
- new variable `tool_homing_distance` in `[AFC]` to make the distance over which toolhead homing is attempted.
- new variable `rev_long_moves_speed_factor` added to `AFC_lane` to allow per lane reverse speed for long moves. i.e. long move speeds will now be `rev_long_moves_speed_factor * long_move_speed`.
- new macro `SET_LONG_MOVE_SPEED LANE=<lane_name> FWD_SPEED=<fwd_speed> RWD_FACTOR=<rwd_multiplier> SAVE=1/0` to allow modifying `rev_long_moves_speed_factor` and `long_move_speed`
- Print assist is now filament usage based and will activate spool after a specified amount of filament is used. This is enabled by default.
### Changed
- The `install-afc.sh` script will remove any `velocity` settings present in the `[AFC_buffer <buffer_name>]` 
  section of the configuration files as they are no longer needed.
### Fixed
- HTLF infinite runout now works correctly
- Exclude object bug where klipper would error out with max extrude error after excluding an object and 
  trying to do a lane swap or doing TOOL_UNLOAD in PRINT_END function. Fixes issue [#364](https://github.com/ArmoredTurtle/AFC-Klipper-Add-On/issues/364)
- Fixing issue [#348](https://github.com/ArmoredTurtle/AFC-Klipper-Add-On/issues/348)
- The calibration routines will now not allow a negative bowden length value to be set. If a negative value is detected, 
- Issue where virtual bypass was being set for newly installed instances of AFC
### Removed
- Removed velocity from AFC_buffer code and install code, please remove `velocity`  variable from AFC_buffer configuration
### Updated
- The `PREP` sequence will now check to ensure the trailing and advance buffer switches are not both triggered. If 
  both switches are triggered, a warning message will be displayed.

## [April 2025]
### Added
- The AFC_CUT macro now supports a servo-activated pin. Set values for ``[servo tool_cut]`` in ``AFC_Hardware.cfg`` and enable ``tool_servo_enable`` in ``AFC_Macro_Vars.cfg``
- The `install-afc.sh` script will now prompt you if you want to update the AFC provided macros when updating the 
  software. **WARNING** This will overwrite any existing macros present. 
- The `afc-debug.sh` script will now also upload `AFC.log` files for assistance during troubleshooting.
- Added check in prep to make sure printer is homed when using direct loading
- Function to check if in absolute mode and set absolute if in relative mode since
  AFC does movement base off being in absolute mode
- Runout/infinite spool support for HTLF unit type
- Support for HTLF
### Changed
- Updated poop to do z lift based off last position so that toolhead does not smash into large poops.
- Updated kick to move xy first and then move z so toolhead does not smash into poop.
- The `Type` parameter in the `AFC_<unit_type>.cfg` file is no longer required.
- The `install-afc.sh` script will now check for updates, and if new updates are present, it will sync and git changes
- All documentation is now available on our website at https://armoredturtle.xyz/docs/.
- Updated wording for when `TOOL_UNLOAD` fails and filament is still in toolhead. Added instruction for user to run `UNSET_LANE_LOADED` before running the correct `T(n)` macro
### Fixed
- For direct loading, fixed logic to use load sensor for unloading and then retract back more
  to make sure filament was fully out of extruder gears
- Fixed error where start time was not correctly getting set for direct loads
- Fixed error where unsyncing lanes for HTLF units was still syncing back
- Fixed error where restore_pos was not calculating base position correctly for extruder,
  matched how RESTORE_STATE does it
- Fixed detection for python version check to appropriately check for both python minor and major version.
- Update kick macro to ensure we are in absolute position mode (G90) before doing moves
- Issue when user tries to run `TEST` macro and `afc_motor_rwd` is not defined in config. Affects configs that don't use spooler motors.
- Error when user calls TOOL_UNLOAD outside a print and it fails to unload. Fixed error where variable was not set when creating message to printout to console
### Removed
- Removed deprecated belay code.
- Remove documentation for Belay support, it is deprecated and will be fully removed in a future release.

## [March 2025]
### Added
- The `install-afc.sh` script now has the ability to rename existing units.
- The `install-afc.sh` script now has the ability to install NightOwl units. Thanks to @thomasfjen for the contribution.
- The `install-afc.sh` script now has the ability to help install multiple units.
- AWD variable to CUT macro so increased current applies to all X motors
- Updated cut variable retract to 20 and pushback to 15
- Added `SET_SPEED_MULTIPLIER` macro to allow user to change fwd/rwd speed multipliers during prints
- Added `SAVE_SPEED_MULTIPLIER` macro to save updated multiplier to config file for specified lane
- Virtual bypass sensor, AFC adds this sensor if hardware bypass is not detected
- Reporting error messages in AFC status so they can be shown in AFC integration panel
- Added variable_z_purge_move to Poop macro. Setting this to False will allow pooping with no z movement
- Added variable_z_move to brush macro. this value will set a positive Z move at the end of the brush to move the nozzle away from the brush
- Added error checking to spool runout, before if a error happened during unload it could keep running the print
- Added lane ejection when runout detected but rollover not setup
- Added AFC_PAUSE function to override users pause macro so that necessary measures could be added to move in Z to avoid
  hitting part if users pause macro moves toolhead
- Added `afc_unload_bowden_length` parameter
- Added moving Z to previous saved position +z hop when resuming to avoid hitting part when moving back
### Fixed
- The `BT_LANE_MOVE` macro now correctly only accepts positive or negative values for the `distance` parameter.
- The `install-afc.sh` script now correctly checked for a Python version >= Python 3.8.
- Resetting `in_toolchange` variable when resuming from failure, fixes problems with returning to correct z hight on the next in_toolchange
- Fixed issued with `AFC_reset` macro when distance was not supplied macro call would crash klipper
- Fixed possible error if hotend current temp is below current temp. 
- Added check to AFC pause/resume functions to make sure printer was not paused/paused before doing any actions
- Fixed issue where macro variables were not passed from AFC_PAUSE/AFC_RESUME to PAUSE/RESUME macros if user passed in variables when calling these macros  
- Issue where z would move back down when calling cut macro after z hop from AFC
- Issue where resuming position could crash into object/purge tower
- Issue where creating filament_switch_sensor in AFC would cause klipper to error out when AFC include is before `[pause_resume]` and user has `recover_velocity` defined
- Issue where passing in `+-<number>` for length when calling `SET_BOWDEN_LENGTH` would crash klipper 
- Fixed error that occurs when all lanes are calibrated
- Fixed error when trying to turn of LEDs
- Fixed saving position as it was not saving correctly
- Reworked rollover logic to restore position after lane has been ejected fully so that nozzle does not sit
  on part while ejecting spool
- Fixed error where user could put wrong lane for rollover and it would not error until runout logic is triggered
- Fixed errors found in calibration routines
- Fixed calibration to error out at excessive distances
    - Calibration uses default config values plus fixed distances to be able to error out distances

## [February 2025]
### Added
- Logging of delta time and total time for how long toolchanges take
- Logging for AFC now logs to AFC.log file
- Ability to turn off/on AFC leds with `TURN_OFF_AFC_LED`/`TURN_ON_AFC_LED`
- `default_material_type` variable to assign to spool when loaded into lane
- `pause_when_bypass_active` variable to pause print if bypass is active, defaults to false
- `unload_on_runout variable` to unload lane when runout happens and another lane is not setup to change to, default to false
- Updated calibration to use buffer as tool_pin_start if only tool_pin_end is defined and buffer is also defined
- Ability to change tool_stn/tool_stn_unload/tool_sensor_after_extruder without restarting
- Checking to make sure lane was not None in cmd_CHANGE_TOOL
- Pauses in TOOL_LOAD/TOOL_UNLOAD/CHANGE_TOOL for early returns if printer is currently in a print
- Users are now able to specify a non default moonraker address when using the `install-afc.sh` script. This value defaults to `http://localhost` but
- Clearing error_state when print starts, before this could be set before printing and would cause AFC to not save/restore position
- Added 1 second time debounce to prep callback
- Added abs function when determining speed for LANE_MOVE macro
- Ability to manually set and unset lanes that are loaded in toolhead
- Braking to n20 when stopping them. This was advised to implement from Isik to hopefully help reduce backfeeding from motors into MCU board when in coast mode
- Default temperature value to default_material_temps list instead of using min_temp_val + 5
- Check for printing for LANE_MOVE, HUB_LOAD and LANE_UNLOAD macros
- Variable for prep done so save_vars function is not called before running prep function which would override the variables file before PREP could run
- More guidance to error messages when errors happen during TOOL_LOAD and TOOL_UNLOAD
- Helper function to get loaded lane for current extruder, help move the code towards working with multiple extruders
- Debounce logic when triggering prep sensor so that it does not run more than once
- Variable speed to LANE_MOVE move, run faster for distance over 200
- Printout when trying to load and load sensor is already triggered
- More printout to let user know when calibration is done
- Printout when trying to unload but no lane is loaded
- Assisted unload  
  When enabled, the retracts out of the toolhead before the long, fast move back throught the bowden tube is assisted.
  This helps with full spools where even a retract of a few centimeters can cause a loop to fall off the spool.
### Changed
- The `install-afc.sh` script will now check for a supported version of python and fail the installation if it is not present.
- Updated error print out messages when loading/unloading
- The way error messages printed out so they are grouped together
- Updated the `install-afc.sh` script to prompt the user to install dependencies if they are not already installed instead of installing them automatically.
- Updated documentation
- The `install-afc.sh` install script will now remove the `AFC.var.tool` file if detected as it is no longer needed.
- Changed default `hub_clear_move_dis` to 25 to avoid too much retraction during filament changes
- Added expanded and compressed to buffer query for easier troubleshooting
### Fixed
- Issue where filament was not unloading correctly when only tool_pin_end is defined
- Issue where prep logic would try to unload forever if only tool_pin_end was defined
- Tip forming was multiplying all speeds with a factor of 60 by mistake. Existing configuration might need to be adapted
  to compensate for this fix.
- Error in cmd_CHANGE_TOOL where change logic was being triggered if change was in a comment on the same line
- Turned runout pause message into error message which also pauses printer
- Error where infinite spool would crash klipper when calling change tool
- Issue where getting spoolman data would error out when server variable in moonraker ended in a slash
- Issue where prep would no longer activate extruder motors when user rapidely triggered prep sensor
- Error in prep when there are multiple extruders
- Error when hub was not defined
- Fixed error out during calibration when not calibrating bowden length
- Fixed issue where AFC could crash klipper in some scenarios when tool unloads fail to clear hub
- Corrected readme to point to the correct files
- Added check for key on bowden length calibration to not crash klipper if the wrong value is provided

## [January 2025]
### Added
- Added ability to specify moonraker port, needed for when user has multiple moonraker/klipper instances on a single machine
- Added ability to break up long bowden moves into shorter moves with `max_move_dis` variable to help with users that are facing timer too close issues when doing long moves. This variable can be set in `AFC.cfg` as a global setting or in the stepper/config sections.
- Added Guided calibration using `AFC_CALIBRATION`
  - With the call of `AFC_CALIBRATION` the user will be guided through calibrating the lanes in their AFC unit.
- Added `UNIT` as an option to the `CALIBRATE_AFC` macro that is leveraged to calibrate lanes in a specific unit.
- Remapping stock `UNLOAD_FILAMENT` to call `TOOL_UNLOAD` function. Stock `UNLOAD_FILAMENT` will be renamed to `_AFC_RENAMED_UNLOAD_FILAMENT_` and can still be called from the command line. If trying to do a `TOOL_UNLOAD` and filament is loaded into bypass, AFC will unload with `_AFC_RENAMED_UNLOAD_FILAMENT_` macro. Remapping `UNLOAD_FILAMENT` macro can be disabled by setting `disable_unload_filament_remapping: True` in AFC_prep config section. 
- Added `docs/CONFIGURATION_OPTIONS.md` file that describes the different config parameters, still a work in progress
- Added clearing spool info and `load_to_hub` when lane retracts too far past Box Turtle extruder, reset once prep goes low
- Added logic so that buffer/extruder/hubs don't need to be entered per stepper as long as they are defined in their Unit(AFC_BoxTurtle/AFC_NightOwl) section 
- Added ability to set and track number of toolchanges when doing multicolor prints
- Added ability to set extruder temperature based off spoolman values or filament materials type if manually entered
- Added ability to show sensors as filament sensors in gui's
- Added ability to use multiple buffers
- Added automatically loading filament to hub for users that have moved their hubs closer to their toolhead
- [AFC_Hub] has a new config option: `assisted_retract`. If set to true, retracts are assisted so
  that filament can't get loose on the spool.
- If using `tool_end` variable(sensor after extruder gears) `tool_stn` distance will now be based off this sensor
- When running `CALIBRATE_AFC` command values will be automatically updated and saved to config file
### Changed
- Added `velocity` default setting back into buffer configuration when using the `install-afc.sh` script. This value was previously set to `0` by default,
- Function `isPrinting` is determined by `print_stats` instead of `idle_timeout`
- Check extruder temp function only sets temperature if hotend can't extrude(temp below min value) and if printer is not printing, so that hotend temperature is not changed while printing
- AFC-Klipper-Add-On now pulls spoolman ip/port from moonracker.conf file, please remove `spoolman_ip` and `spoolman_port` from `AFC/AFC.cfg` file
- Due to a too long retraction, hub cuts had the risk of ejecting filament from the extruder,
  requiring manual intervention. The hub cut sequence was changed to avoid this situation.
  **NOTE**: due to the new way hub cuts are performed, the configuration has to be updated!
        The value `cut_dist` in `[AFC_Hub]` has to be reduced by about 150. Please recalibrate
        this before the next print.
- `http://<ip_address>/printer/objects/query?AFC` has moved to `http://<ip_address>/printer/afc/status`endpoint. If tools have been designed around original endpoint please review results returned as new items have been added
### Fixed
- Added minor documentation changes regarding `velocity` changes in the buffer configuration.
- Fixed issue where software was updated to no long detected movement outside of printing, this fixes crashing klipper when inserting filament while printer is moving
- Fixed issue where remaining weight was not being pulled correctly from spoolman
- Fixed not being able to unload filament with UNLOAD_FILAMENT macro when using bypass
- Fixed infinite spool logic
### Updated
- This update will require the re-installation of an user's configuration  files due to changes in the config file structure.
- Re-designed the `install-afc.sh` script to be more user-friendly, interactive, and more indicative of what is happening 

## [December 2024]
### Added
- **New Command: `GET_TIP_FORMING`**
  Shows the current tip forming configuration. Mostly interesting together with
  SET_TIP_FORMING.
- **New Command: `SET_TIP_FORMING`**
  Allows to update tip forming configuration at runtime.
  See command_reference doc for more info
- Added ability to set lower stepper current when printing to help reduce how hot steppers can get.
  To enable this feature set `global_print_current` in AFC.cfg or `print_current` for each AFC_stepper
  During testing it was found that 0.6 was optimal, going lower than this may result in buffer not working as intended
- Added check to make sure printer is not printing or homing when trying to load a spool. Doing so before would
  result in klipper crashing.
- **New Command: `SET_BUFFER_VELOCITY`**
    Allows users to tweak buffer velocity setting while printing. This setting is not
    saved in configuration.
    See command_reference doc for more info
- **New Command: `TEST_AFC_TIP_FORMING`**
    Gives ability to test AFC tip forming without doing a tool change
- **New Command: `RESET_AFC_MAPPING`**
    Resets all tool lane mapping to the order that is setup in configuration
- More error printouts to aid users
- **New Command: `CALIBRATE_AFC`**  
    Allows calibration of the hub position and Bowden length in the Automated Filament Changer (AFC) system.  
    Supports calibration for a specific lane or all lanes (`LANE` parameter).  
    Provides options for distance and tolerance during calibration:
    - `DISTANCE=<distance>`: Optional distance parameter for lane movement during calibration (default is 25mm).
    - `TOLERANCE=<tolerance>`: Optional tolerance for fine-tuning adjustments during calibration (default is 5mm).  
    - Bowden Calibration: Added functionality to calibrate Bowden length for individual lanes using the `BOWDEN` parameter.
- When updating the AFC software, the `install-afc.sh` script will now remove any instances of `[gcode_macro T#]` found in the `AFC_Macros.cfg`
- Added logic to pause print when filament goes past prep sensor. Verify that PAUSE macro move's toolhead off print when it's called.
- The `install-afc.sh` script will now query the printer upon exit to see if it is actively printing. If it is not
  printing, it will restart the `klipper` service.
- Buffer_Ram_Sensor
  - Enabling the buffer to be used as a ram sensor for loading and unloading filament
  - see Buffer_Ram_Sensor doc for more information
### Changed
- Adjusted load and unload to account for ram sensor
- Adjusted Prep to account for ram sensor
### Fixed
- Fixed error in tip forming when `toolchange_temp` value is not zero
- Misc error fixes
- Fixed places where gcode was not referencing AFC and would cause crashes
- Fixed issue with Turtleneck buffer pins not being assigned correctly when prompted during install
- Fixed issue with LEDs not showing the right color when error happened during PREP
- Changed error message when AFC.vars.unit lane showed loaded but AFC.vars.tool file didn't match
- Added logic so that user could change trsync value. To set value add the following into `[AFC]` section in AFC.cfg file:  
### Updated
- Updated Cut.cfg macro to have the ability to up stepper current when doing filament cutting, 
  see layer shift troubleshooting section on what values need to be set
- When BT_TOOL_UNLOAD is used, spoolman active spool is set to None
- When spool is ejected from Box Turtle spoolman spool is removed from variables
- Activated espooler when user calls LANE_MOVE

## [November 2024]
### Added
- `self.delay` to AFC_Prep to control delay time during Prep
  - Config option under `[AFC Prep]`, `delay_time: 1  # default .1`
  - This can be increased if TTC occurs during prep caused by H-bridge command queue
- `generate_docs.py` utility in the `utilities` folder to auto-generate some basic documentation in the `docs/command_reference.md` file.
- New buffer function `SET_BUFFER_MULTIPLIER` used to live adjust the high and low multipliers for the buffer
    - To change `multiplier_high`: `SET_BUFFER_MULTIPLIER MULTIPLIER=HIGH FACTOR=1.2`
    - To change `multiplier_low`: `SET_BUFFER_MULTIPLIER MULTIPLIER=HIGH FACTOR=0.8`
    - `MULTIPLIER` and `FACTOR` must be defined
    - Buffer config section must be updated for values to be saved
- New variable `cut_servo_name` for AFC_hub configuration to specify which servo to use
- AFC_STATUS macro call, will print out what the current status is for each lane
  ex. 
  ```
  Turtle_1 Status
  LANE | Prep | Load | Hub | Tool |
  LEG1 |  xx  |  xx  |  x  |  xx  |
  LEG2 |  xx  |  xx  |  x  |  xx  |
  LEG3 |  xx  |  xx  |  x  |  xx  |
  LEG4 |  xx  |  xx  |  x  |  xx  |
  Turtle_2 Status
  LANE | Prep | Load | Hub | Tool |
  LEG5 |  xx  |  xx  |  x  |  xx  |
  LEG6 |  xx  |  xx  |  x  |  xx  |
  LEG7 |  xx  |  xx  |  x  |  xx  |
  LEG8 | <--> | <--> | <-> | <--> |
  ```
- Manually add the following section to your `AFC.cfg`
- Manually add the following to your `AFC_macros.cfg`
    {% if not printer.pause_resume.is_paused %}
        RESPOND MSG="Print is not paused. Resume ignored"
    {% else %}
        AFC_RESUME
    {% endif %}
- If you encounter an error use the *BT_RESUME* macro to resume to the proper z height after the error is fixed.
### Changed
- Simplified enabling and disabling of the buffer
- `AFC_extruder.py` now holds the functions and controls of the buffer
  - These common functions all called throughout
- Simplified buffer status to Trailing and Advancing
  - Buffer tube moving from Trailing to Advance it is in the Advancing state
  - Buffer tube moving from Advance to Trialing it is in the Trialing state
*Full update, this needs more details*
- Save/Restore position to use proper gcode location
- It will restore the z position first before making an x,y move
### Fixed
- Fixed erroring out if a buffer in not configured
- Klipper erroring out when renaming `RESUME` macro when a user call's `BT_PREP` within the same reboot of klipper
-Corrected buffer to only trigger when tube comes onto switch/sensor and not off
- Fixed hub_cut function to work with new structure
- Added sleeps back to hub_cut with reactor class

## [October 2024]
### Added
- Added LED buffer_indicator
  - allows for state change indication through color change
- Added AFC_buffer.md to layout the integration of a buffer into the AFC system
- Updated the `install-afc.sh` script to include setup of the buffer configuration.
- Added `part_cooling_fan_speed` to poop macro
- Add `variable_part_cooling_fan_speed   : 1.0         # Speed to run fan when enabled above. 0 - 1.0` to your `_AFC_POOP_VARS` to change the value.
 - Added `loaded_to_hub` parameter to get_status so users can see if filament is loaded to  their hub
 - Added `SET_BOWDEN_LENGTH LENGTH={}` to change `afc_bowden_length`
      - Length can be changed in 3 ways:
          - An exact value can be set. `SET_BOWDEN_LENGTH LENGTH=955` will set the Bowden length to 955mm
          - Current value can be incremented positive or negative.
             - `SET_BOWDEN_LENGTH LENGTH=+100` if the original length was `955` it will be changed to `1055`
             - `SET_BOWDEN_LENGTH LENGTH=-100` if the original length was `955` it will be changed to `855`
       - `SET_BOWDEN_LENGTH` is called without a `LENGTH` specified then the value will be reset back to the configured length
       - Changed distance will have to be manually updated in `AFC.cfg`  
  - Added `Buffer_Name` to `AFC.cfg`
    - this allows the code base to have a name for the buffer to reference.
    - The name must match how buffer is defined in `[AFC_buffer *Buffer_Name*]`
    - ^^^This has to be manually updated and must be uncommented/added to AFC.cfg file^^^
  -  Additions to `AFC.py`
    - establish Buffer name
    - With buffer set up
      - Enable during `PREP`
      - Enable during `tool_load`
      - Disable during `tool_unload`
  - Added `SET_ROTATION_FACTOR` that uses variable `FACTOR`
    - if a turtleneck style buffer is enabled it will change the current rotation distance of the AFC stepper,
    - Values greater than 0
    - Values greater than 1 will cause more filament to be fed
    - Values Less than 1 greater than 0 will cause less filament to be fed
### Changed
- Changed buffer code to reflect buffer functionality and pin names
- Moved stepper commands from AFC_buffer to AFC_stepper
- Abstracted buffer status to be used in IP query and query buffer
- Broke the `install-afc.sh` script out into multiple files that are sourced by the main script for maintainability.
 - Revamped `install-afc.sh` script to be interactive and provide more configuration options for the user.
 - Updated `ruff` GHA to only scan for changed files.
 - Updates to AFC.cfg file. Be sure to back up current file and replace with new version, then update values from backed up file.
 - Manually changes needed to AFC_hardware.cfg
    - `[filament_switch_sensor tool]` update to `[filament_switch_sensor tool_start]`
    - If using sensor after gears `[filament_switch_sensor extruder]` update to `[filament_switch_sensor tool_end]`
  - Full functionality change for Turtleneck/ Turtleneck 2.0 style buffers
  - Changed buffer configuration examples, new configuration is required for full functionality!
    - `multiplier_high` controls the speed-up of filament being fed
    - `multiplier_low` controls the slow-down of filament being fed
  - `QUERY_BUFFER` will output rotation distance if applicable
### Fixed
  - Fixed bug when `part_cooling_fan` was set to False
  - Minor adjustments to the use of single sensor buffers, retaining functionality for Belay

## [August 2024]
### Added
- Addition of two helper macros for the AFC system. 
  - `BT_LANE_EJECT` - This macro will eject a specified box turtle lane.
  - `BT_TOOL_UNLOAD` - This macro will unload a specified box turtle tool.
- Sample configuration files for the most popular boards are located in the `Klipper_cfg_example/AFC` directory.
