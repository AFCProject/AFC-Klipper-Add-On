# AFCProject Automated Filament Changer Software
#
# Copyright (C) 2024-2026 Armored Turtle
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from __future__ import annotations

from typing import Optional, Union, Any, Callable, TYPE_CHECKING
import copy
import json
import traceback
import re

from configfile import error

try: from extras.AFC_utils import natural_sort_key
except: raise error("Error when trying to import AFC_utils.natural_sort_key\n{trace}".format(trace=traceback.format_exc()))

try: from extras.AFC_respond import AFCprompt
except: raise error("Error when trying to import AFC_respond.AFCprompt\n{trace}".format(trace=traceback.format_exc()))

if TYPE_CHECKING:
    from gcode import GCodeCommand
    from extras.AFC_utils import AFCGcmd
    from configfile import ConfigWrapper
    from extras.AFC import afc
    from extras.AFC_lane import AFCLane
    from extras.AFC_extruder import AFCExtruder

    # One resolved T(n) remap: (map_cmd, cur_lane, new_lane, extruder_index,
    # target_extruder, expected_color). cur_lane is None when map_cmd had no AFC
    # owner before this resync.
    ResolvedMapChange = tuple[str, Optional[AFCLane], AFCLane, int, AFCExtruder, Optional[str]]

# Above this many lanes remapped from the printer's screen at once, the mapping is more likely
# stale or unrelated to a different print_task_config than a deliberate remap, so AFC cancels
# the print instead of adopting it.
MAX_UNATTENDED_MAPPING_CHANGES = 4

def _format_color_hex(value: str) -> str:
    """
    Normalize a stored RRGGBB or RRGGBBAA hex string to display form `#RRGGBB`.

    :param value: hex string, with or without a leading `#`
    :return type: str
    """
    return f"#{value.lstrip('#')[:6].upper()}"

# Above this many lanes remapped from the printer's screen at once, the mapping is more likely
# stale or unrelated to a different print_task_config than a deliberate remap, so AFC cancels
# the print instead of adopting it.
MAX_UNATTENDED_MAPPING_CHANGES = 4

class AFCSpool:
    def __init__(self, config: ConfigWrapper) -> None:
        """
        Basic setup, actual initialization happens in handle_connect/register_commands
        once the AFC object is available.

        :param config: Klipper config wrapper for this section
        """
        self.printer = config.get_printer()
        self.printer.register_event_handler("klippy:connect", self.handle_connect)
        self.SPOOLMAN_REMOTE_METHOD = 'spoolman_set_active_spool'
        self.print_task_config_obj = None

        # Maps each T(n) still waiting on a user pick from _show_next_lane_mapping_prompt
        # to the lane currently holding it, or None when it was never mapped before.
        self._pending_lane_mapping_prompts: dict[str, Optional[AFCLane]] = {}
        self._pending_lane_mapping_colors: dict[str, Optional[str]] = {}
        # Lanes already picked for a T(n) earlier in the current batch, so single
        # mapping mode doesn't offer the same lane for two different T(n) macros.
        self._confirmed_single_mapping_destinations: set[str] = set()

        # Resolved changes queued for apply once the user chooses to switch to
        # multiple mapping after a single-mapping lane collision, instead of
        # discarding them by cancelling outright.
        self._pending_collision_changes: list[ResolvedMapChange] = []

        # Temporary status variables
        self.next_spool_id: Optional[int] = None
        # Per lane count of SET_FILAMENT_INFO FILAMENT_ID= edits, so a pending Spoolman
        # lookup can tell the id was set after it was sent
        self._filament_id_edits: dict[str, int] = {}
        # (lane, material) pairs already warned about in set_snapmaker_filament_params,
        # so a repeated sync/tool load doesn't log the same warning every time.
        self._unrecognized_material_warned: set[tuple[str, str]] = set()
        # Per lane count of spool data resets, so a lookup sent before one is dropped
        self._lane_resets: dict[str, int] = {}
        self._spool_lookup_generation: dict[str, int] = {}

    def register_commands(self, afc: afc) -> None:
        """
        Method to register macros, this should be called after class has been initialized during the
        initialization phase.

        :param afc: AFC object to use
        """
        self.afc = afc
        self.function = afc.function
        self.enable_multiple_mapping = self.afc.enable_multiple_mapping
        self.function.register_commands(self.afc.show_macros, "AFC_ADD_MAPPING",
                                        self.cmd_AFC_ADD_MAPPING, self.cmd_AFC_ADD_MAPPING_help,
                                        self.cmd_AFC_ADD_MAPPING_options)
        self.function.register_commands(self.afc.show_macros, "AFC_REMOVE_MAPPING",
                                        self.cmd_AFC_REMOVE_MAPPING, self.cmd_AFC_REMOVE_MAPPING_help,
                                        self.cmd_AFC_REMOVE_MAPPING_options)
        self.function.register_commands(self.afc.show_macros, "AFC_ENABLE_MULTIPLE_MAPPING",
                                        self.cmd_AFC_ENABLE_MULTIPLE_MAPPING,
                                        self.cmd_AFC_ENABLE_MULTIPLE_MAPPING_help,
                                        self.cmd_AFC_ENABLE_MULTIPLE_MAPPING_options)
        self.function.register_commands(False, "AFC_SWAP_MAPPING",
                                        self.cmd_AFC_SWAP_MAPPING, self.cmd_AFC_SWAP_MAPPING_help)

    def handle_connect(self) -> None:
        """
        Handle the connection event.
        This function is called when the printer connects. It looks up the AFC object
        and assigns it to the instance variable `self.AFC`.
        """
        self.error      = self.afc.error
        self.reactor    = self.afc.reactor
        self.gcode      = self.afc.gcode
        self.logger     = self.afc.logger
        self.print_task_config_obj = self.printer.lookup_object('print_task_config', None)

        self.disable_weight_check = self.afc.disable_weight_check
        self.u1_outside_map_enable = self.afc.u1_outside_map_enable

        # Registering stepper callback so that mux macro can be set properly with valid lane names
        self.printer.register_event_handler("afc_stepper:register_macros",self.register_lane_macros)

        # snapmaker's print_stats fires this once for complete, error, and cancelled alike, right
        # after it resets extruder_map_table to the identity default; push AFC's own mapping back in
        # to replace that reset value.
        self.printer.register_event_handler("print_stats:stop", self.snapmaker_sync_cb)

        self.gcode.register_command("AFC_RESET_MAPPING", self.cmd_AFC_RESET_MAPPING, desc=self.cmd_AFC_RESET_MAPPING_help)
        self.gcode.register_command("SET_NEXT_SPOOL_ID", self.cmd_SET_NEXT_SPOOL_ID, desc=self.cmd_SET_NEXT_SPOOL_ID_help)
        if self.afc.snapmaker_printer:
            self.gcode.register_command("AFC_SNAPMAKER_SELECT_LANE_MAP",
                                        self.cmd_AFC_SNAPMAKER_SELECT_LANE_MAP,
                                        desc=self.cmd_AFC_SNAPMAKER_SELECT_LANE_MAP_help)
            self.gcode.register_command("AFC_SNAPMAKER_SWITCH_TO_MULTIPLE_MAPPING",
                                        self.cmd_AFC_SNAPMAKER_SWITCH_TO_MULTIPLE_MAPPING,
                                        desc=self.cmd_AFC_SNAPMAKER_SWITCH_TO_MULTIPLE_MAPPING_help)

    def register_lane_macros(self, lane_obj: AFCLane) -> None:
        """
        Callback function to register macros with proper lane names so that klipper errors out correctly when users supply lanes that
        are not valid

        :param lane_obj: object for lane to register
        """
        self.gcode.register_mux_command('SET_COLOR',            "LANE", lane_obj.name, self.cmd_SET_COLOR,              desc=self.cmd_SET_COLOR_help)
        self.gcode.register_mux_command('SET_WEIGHT',           "LANE", lane_obj.name, self.cmd_SET_WEIGHT,             desc=self.cmd_SET_WEIGHT_help)
        self.gcode.register_mux_command('SET_MATERIAL',         "LANE", lane_obj.name, self.cmd_SET_MATERIAL,           desc=self.cmd_SET_MATERIAL_help)
        self.gcode.register_mux_command('SET_FILAMENT_INFO', "LANE", lane_obj.name,
                                        self.cmd_SET_FILAMENT_INFO,
                                        desc=self.cmd_SET_FILAMENT_INFO_help)
        self.gcode.register_mux_command('SET_SPOOL_ID',         "LANE", lane_obj.name, self.cmd_SET_SPOOL_ID,           desc=self.cmd_SET_SPOOL_ID_help)
        self.gcode.register_mux_command('SET_SPOOL_UID',        "LANE", lane_obj.name, self.cmd_SET_SPOOL_UID,          desc=self.cmd_SET_SPOOL_UID_help)
        self.gcode.register_mux_command('SET_RUNOUT',           "LANE", lane_obj.name, self.cmd_SET_RUNOUT,             desc=self.cmd_SET_RUNOUT_help)
        self.gcode.register_mux_command('SET_MAP',              "LANE", lane_obj.name, self.cmd_SET_MAP,                desc=self.cmd_SET_MAP_help)
        self.gcode.register_mux_command('AFC_SET_SPOOL_TEMP',   "LANE", lane_obj.name, self.cmd_AFC_SET_SPOOL_TEMP,     desc=self.cmd_AFC_SET_SPOOL_TEMP_help)

    def set_snapmaker_filament_params(self, lane: AFCLane) -> None:
        """
        This method is only for snapmaker printers, this method updates filament color, material,
        vendor into snapmakers print_task_config object. This is needed so that the proper filament
        reflects correctly per toolhead on the screen UI and its needed to be able to properly resume
        a print. Without updating these values into print_task_config object snapmakers internal
        python logic will not resume once paused.

        Logic is based off this file in u1-klipper repo:
            https://github.com/Snapmaker/u1-klipper/blob/main/klippy/extras/print_task_config.py

        A standalone lane also updates this while only prepped or loaded with feeders, not fully
        loaded into the toolhead. Unlike a unit-attached lane, there's no ambiguity about which
        lane this toolhead will use once the print starts.

        :param lane: AFC lane to update correct toolhead with color, material, vendor, etc information.
        """
        if (not self.afc.snapmaker_printer
            or self.print_task_config_obj is None):
            return
        is_toolhead_loaded: bool = (lane.tool_loaded
                                   and lane.name == lane.extruder_obj.lane_loaded)
        is_standalone_ready: bool = (lane.extruder_obj.is_standalone()
                                     and (lane.prep_state or lane.load_state))
        if (is_toolhead_loaded
            or is_standalone_ready):
            try:
                # Below could also be done with the following macro for multi color spools
                # SET_PRINT_FILAMENT_CONFIG CONFIG_EXTRUDER=3 COLORS=123456,654321 COLOR_NUMS=2 MULTI_MODE=1
                from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG
                from extras.filament_protocol import FILAMENT_PROTO_MAIN_TYPE_MAPPING
                extruder_num = lane.lane_extruder_index

                tmp_config = copy.deepcopy(self.print_task_config_obj.print_task_config)

                tmp_config['filament_vendor'][extruder_num] = (lane.spool_vendor or "Generic")
                material = (
                    lane.material
                    or getattr(self.afc, "default_material_type", None)
                    or "NONE"
                )
                # Match case-insensitively; FILAMENT_PROTO_MAIN_TYPE_MAPPING's own keys
                # (e.g. "PLA") are the canonical casing snapmaker expects.
                material_by_upper = {k.upper(): k for k in FILAMENT_PROTO_MAIN_TYPE_MAPPING}
                material_key = material.upper()
                if material_key not in material_by_upper:
                    # A slicer preset can append a trailing "+<n>" extruder/variant suffix, like
                    # "PETG-CF+1" or "PA6-CF+2". Strip only that suffix first, so a type whose own
                    # name carries a digit, such as "PA6-CF", isn't collapsed by the broader strip
                    # below into a different, also recognized type like "PA-CF".
                    without_suffix = re.sub(r'\+\d+$', '', material_key)
                    if without_suffix in material_by_upper:
                        material_key = without_suffix
                    else:
                        material_key = re.sub(r'[^A-Za-z-]', '', material_key) or "NONE"
                # Only set a type snapmaker actually recognizes; warn (once per lane and
                # material) and fall back to NONE otherwise, rather than sending an
                # unrecognized value.
                if (material_key == "NONE"
                    or material_key in material_by_upper):
                    tmp_config['filament_type'][extruder_num] = material_by_upper.get(
                        material_key, "NONE")
                else:
                    warn_key = (lane.name, material)
                    if warn_key not in self._unrecognized_material_warned:
                        self._unrecognized_material_warned.add(warn_key)
                        warn_str = (
                            f"Lane {lane.name}: filament type '{material_key}' is not a "
                            "snapmaker filament type, setting filament_type to NONE "
                            "for this toolhead."
                        )
                        self.logger.warning(warn_str)
                    tmp_config['filament_type'][extruder_num] = "NONE"
                tmp_config['filament_sub_type'][extruder_num] = "NONE"

                tmp_config['filament_color'][extruder_num] = int("FFFFFFFF", 16)
                tmp_config['filament_color_rgba'][extruder_num] = "FFFFFFFF"
                tmp_config['filament_color_multi'][extruder_num]["colors"] = ["FFFFFF"]
                tmp_config['filament_color_multi'][extruder_num]["mode"] = 0
                tmp_config['filament_color_multi'][extruder_num]["nums"] = 1

                if lane.color:
                    tmp_config['filament_color'][extruder_num] = int(lane.color.replace('#', ''), 16) | 0xFF000000
                    tmp_config['filament_color_rgba'][extruder_num] = lane.color.replace('#', '') + "FF"
                    tmp_config['filament_color_multi'][extruder_num]["colors"] = [f"{lane.color.replace('#', '')}"]

                if lane.multi_color:
                    tmp_config['filament_color_multi'][extruder_num]["nums"] = len(lane.multi_color)
                    tmp_config['filament_color_multi'][extruder_num]["colors"] = lane.multi_color
                    tmp_config['filament_color_multi'][extruder_num]["mode"] = 1

                self.print_task_config_obj.print_task_config = tmp_config
                self.printer.update_snapmaker_config_file(self.print_task_config_obj.config_path,
                                                          self.print_task_config_obj.print_task_config,
                                                          DEFAULT_PRINT_TASK_CONFIG)
            except Exception:
                self.logger.error("Error when trying to update colors for snapmaker print_task_config")
                self.logger.debug(traceback.format_exc())

    def snapmaker_sync_cb(self) -> None:
        """
        Pushes mapping and loaded filament info back into snapmaker's print_task_config. Needed
        any time print_task_config may have reset to its identity default, which happens at the
        end of every print whether it completed, errored, or was cancelled.

        Also clears any lane-mapping prompt batch still pending from that print and closes its
        dialog without resuming, so a stopped print doesn't block the next print's resync.
        """
        if (self._pending_lane_mapping_prompts
            or self._pending_collision_changes):
            self._clear_pending_lane_mapping_prompts()
            self._clear_pending_collision_changes()
            AFCprompt(None, self.logger).p_end()

        self.sync_extruder_map_table()

        self.sync_toolhead_filament()

    def sync_toolhead_filament(self) -> None:
        """
        Pushes the currently loaded lane's filament info into print_task_config for every
        toolhead. For a standalone extruder, the prepped lane is used instead.
        """
        for extruder in self.afc.tools.values():
            lane: AFCLane = extruder.lanes.get(extruder.lane_loaded, None)
            if (lane is None
                and extruder.is_standalone()):
                lane = extruder.tc_lane
            if lane is not None:
                self.set_snapmaker_filament_params(lane)

    def sync_extruder_map_table(self) -> None:
        """
        This method is only for snapmaker printers, pushes AFC's current T(n) -> lane -> physical
        extruder mapping into snapmaker's print_task_config extruder_map_table. Needed so the
        printer's own power-loss-resume logic targets the same toolhead AFC would use for each
        T(n), instead of a stale mapping left over from before a SET_MAP change or a fresh PREP.

        Logic is based off this file in u1-klipper repo:
            https://github.com/Snapmaker/u1-klipper/blob/main/klippy/extras/print_task_config.py
        """
        if (not self.afc.snapmaker_printer
            or self.print_task_config_obj is None):
            return
        try:
            from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG
            tmp_config = copy.deepcopy(self.print_task_config_obj.print_task_config)
            extruder_map_table = tmp_config['extruder_map_table']

            for map_cmd, lane_name in self.afc.tool_cmds.items():
                try:
                    logical_index = int(map_cmd.lstrip("T"))
                except ValueError:
                    continue
                if logical_index >= len(extruder_map_table):
                    continue
                lane_obj = self.afc.lanes.get(lane_name)
                if lane_obj is None:
                    continue
                extruder_map_table[logical_index] = lane_obj.lane_extruder_index

            tmp_config['extruder_map_table'] = extruder_map_table
            self.print_task_config_obj.print_task_config = tmp_config
            self.printer.update_snapmaker_config_file(self.print_task_config_obj.config_path,
                                                      self.print_task_config_obj.print_task_config,
                                                      DEFAULT_PRINT_TASK_CONFIG)
        except Exception:
            self.logger.error(
                "Error when trying to update extruder_map_table for snapmaker print_task_config")
            self.logger.debug(traceback.format_exc())

    def _resolve_new_lane_for_remap(self, cur_lane: Optional[AFCLane], screen_extruder_index: int,
                                    map_cmd: str, unresolved: list[str]
                                    ) -> Optional[tuple[AFCLane, AFCExtruder]]:
        """
        Resolve which lane `map_cmd` should point at for `screen_extruder_index`, or
        append `map_cmd` to `unresolved` and return None when that can't be determined.
        The returned lane may be the same lane `map_cmd` already points at.

        :param cur_lane: lane `map_cmd` currently points at, or None when it was never
            mapped to a lane before this resync
        :param screen_extruder_index: physical extruder index the screen/slicer has for map_cmd
        :param map_cmd: T(n) command being resolved
        :param unresolved: list to append `map_cmd` to when no lane can be determined
        :return type: (new_lane, target_extruder) once resolved, otherwise None
        """
        # Only proves cur_lane's extruder is right, not that it's the specific lane in
        # use, since multiple lanes can share an extruder. There's nothing to match
        # when map_cmd was never mapped before, so this is always False then.
        index_already_matches = (cur_lane is not None
                                 and cur_lane.lane_extruder_index == screen_extruder_index)

        th_extruder_name = ("extruder" if screen_extruder_index == 0
                            else f"extruder{screen_extruder_index}")
        target_extruder = self.afc.tools.get(th_extruder_name)
        if target_extruder is None:
            if not index_already_matches:
                unresolved.append(map_cmd)
            return None

        if target_extruder.is_standalone():
            # Exactly one lane is hardwired to it, so an index match suffices.
            if (index_already_matches
                and cur_lane is not None):
                new_lane = cur_lane
            else:
                new_lane = target_extruder.tc_lane
                if (new_lane is None
                    or not (new_lane.prep_state or new_lane.load_state)):
                    unresolved.append(map_cmd)
                    return None
        else:
            # Multiple lanes can feed it, so always resolve via whichever
            # lane is currently loaded instead of trusting the index match.
            if target_extruder.lane_loaded is None:
                if index_already_matches and cur_lane is not None:
                    # Nothing is currently loaded to disambiguate with, but cur_lane
                    # already sits on the right extruder: keep it as the resolved
                    # lane so it's still counted in used_commands below, without
                    # treating this as a change needing a pick of its own.
                    return cur_lane, target_extruder
                unresolved.append(map_cmd)
                return None
            new_lane = self.afc.lanes.get(target_extruder.lane_loaded)
            if new_lane is None:
                unresolved.append(map_cmd)
                return None

        return new_lane, target_extruder

    def resync_afc_mapping_from_extruder_map_table(self, gcmd: AFCGcmd) -> None:
        """
        Snapmaker-only: at print start, adopts any T(n) remap made from the screen by
        comparing extruder_map_table against AFC's mapping. An index match alone isn't
        trusted for a shared extruder: resolves via whichever lane is currently loaded
        instead. Cancels the print on an unresolvable change.

        Pauses and asks the user to pick a lane per T(n), instead of applying the
        remap outright, when `u1_outside_map_enable` is set and any of the following
        is true, otherwise cancels the print instead:

        - More than `MAX_UNATTENDED_MAPPING_CHANGES` T(n) changed.
        - Single-mapping mode doesn't have enough loaded lanes for every used T(n).
        - Two or more changed T(n) merge onto the same lane while multiple mapping is
          enabled and the print uses more than `MAX_UNATTENDED_MAPPING_CHANGES` T(n).

        Also offers a switch to multiple mapping, instead of cancelling outright, when
        two or more used T(n) resolve to the same lane in single-mapping mode and
        `u1_outside_map_enable` is set.

        :param gcmd: `AFCGcmd` context this was called from, passed through to `run_script`
        """
        if (not self.afc.snapmaker_printer
            or self.print_task_config_obj is None
            or self._pending_lane_mapping_prompts
            or self._pending_collision_changes):
            return
        try:
            # Snapshot: _set_map below replaces this table via sync_extruder_map_table.
            live_table = self.print_task_config_obj.print_task_config['extruder_map_table']
            extruder_map_table = list(live_table)
            print_task_config_2 = getattr(self.print_task_config_obj, 'print_task_config_2', {})
            filament_used_g = print_task_config_2.get('filament_used_g', [])
            filament_used_mm = print_task_config_2.get('filament_used_mm', [])
            filament_color_rgba = self.print_task_config_obj.print_task_config.get(
                'filament_color_rgba', [])

            changes: list[ResolvedMapChange] = []
            # Every used command, changed or not, so once the lane-mapping prompt
            # triggers it can force the user to confirm or remap all of them, not
            # just the ones that already changed from the screen.
            used_commands: list[ResolvedMapChange] = []
            unresolved: list[str] = []
            # Every used command's resolved target lane, including ones already matching, so
            # two commands wanting the same lane in single-mapping mode can be caught below
            # instead of one swap silently displacing the other onto an unrequested lane.
            resolved_targets: dict[AFCLane, list[str]] = {}
            # Walking every index the screen's table covers, rather than only the T(n)
            # commands AFC already has a mapping for, so a T(n) the slicer used for the
            # first time this print still gets resolved and checked for collisions too.
            for logical_index in range(len(extruder_map_table)):
                map_cmd = f"T{logical_index}"

                used_g = (logical_index < len(filament_used_g)
                         and filament_used_g[logical_index] > 0.0001)
                used_mm = (logical_index < len(filament_used_mm)
                          and filament_used_mm[logical_index] > 0.0001)
                if not (used_g or used_mm):
                    continue

                lane_name = self.afc.tool_cmds.get(map_cmd)
                cur_lane: Optional[AFCLane] = None
                if lane_name is not None:
                    cur_lane = self.afc.lanes.get(lane_name)
                    if cur_lane is None:
                        continue

                screen_extruder_index = extruder_map_table[logical_index]
                resolved = self._resolve_new_lane_for_remap(
                    cur_lane, screen_extruder_index, map_cmd, unresolved)
                if resolved is None:
                    continue
                new_lane, target_extruder = resolved

                if not self.enable_multiple_mapping:
                    resolved_targets.setdefault(new_lane, []).append(map_cmd)

                expected_color = (_format_color_hex(filament_color_rgba[screen_extruder_index])
                                  if screen_extruder_index < len(filament_color_rgba) else None)
                used_commands.append((map_cmd, cur_lane, new_lane, screen_extruder_index,
                                      target_extruder, expected_color))

                if new_lane is cur_lane:
                    continue

                changes.append((map_cmd, cur_lane, new_lane, screen_extruder_index,
                                target_extruder, expected_color))

            if unresolved:
                warn_str = (
                    f"{', '.join(unresolved)} mapping was changed from the printer's screen "
                    "or slicer to an extruder with no lane currently loaded, so AFC can't tell "
                    "which lane to use. Cancelling this print, please load the correct filament "
                    "into that extruder, then restart the print from the printer's UI."
                )
                self.logger.error(warn_str)
                self.afc.run_script("CANCEL_PRINT", gcmd=gcmd)
                return

            # Only worth checking when something actually needs a fresh pick: an
            # already-stable setup with no changes shouldn't get cancelled just because
            # a lane that resolved fine on its own doesn't meet the picker's stricter
            # prepped-and-loaded bar.
            not_enough_lanes = False
            # Passed to _prompt_for_lane_mapping below so it can reuse this scan
            # instead of repeating it, when it was already computed here.
            eligible_count: Optional[int] = None
            if (not self.enable_multiple_mapping
                and changes):
                eligible_count = sum(1 for lane in self.afc.lanes.values()
                                     if self._lane_eligible_for_mapping_prompt(lane))
                not_enough_lanes = eligible_count < len(used_commands)

            # A merge onto one lane is legal in multiple-mapping mode, but still worth
            # confirming via the remap prompt. Built from changes only, so a merge set
            # up deliberately in an earlier print doesn't re-trigger this every time.
            newly_merged_cmds: list[str] = []
            if (self.enable_multiple_mapping
                and len(used_commands) > MAX_UNATTENDED_MAPPING_CHANGES):
                merge_targets: dict[AFCLane, list[str]] = {}
                for map_cmd, _cur_lane, new_lane, _index, _target_extruder, _color in changes:
                    merge_targets.setdefault(new_lane, []).append(map_cmd)
                newly_merged_cmds = sorted(
                    (cmd for cmds in merge_targets.values() if len(cmds) > 1 for cmd in cmds),
                    key=natural_sort_key)

            if (len(changes) > MAX_UNATTENDED_MAPPING_CHANGES
                or not_enough_lanes
                or newly_merged_cmds):
                warn_reasons = []
                if len(changes) > MAX_UNATTENDED_MAPPING_CHANGES:
                    warn_reasons.append(
                        f"{len(changes)} T(n) mappings were changed from the printer's screen "
                        f"or slicer, more than the {MAX_UNATTENDED_MAPPING_CHANGES} AFC will "
                        "adopt automatically.")
                if not_enough_lanes:
                    warn_reasons.append(
                        f"{len(used_commands)} T(n) macros are used by this print, but only "
                        f"{eligible_count} loaded lanes are available: single-mapping mode "
                        "doesn't have enough lanes to cover all of them.")
                if newly_merged_cmds:
                    warn_reasons.append(
                        f"{', '.join(newly_merged_cmds)} mappings were changed from the "
                        "printer's screen or slicer onto the same lane.")
                warn_prefix = " ".join(warn_reasons)
                if self.u1_outside_map_enable:
                    self.logger.warning(
                        f"{warn_prefix} Pausing so every used T(n) macro can be confirmed "
                        "or reassigned via a popup prompt.")
                    self._prompt_for_lane_mapping(used_commands, gcmd, eligible_count)
                else:
                    self.logger.error(
                        f"{warn_prefix} Cancelling this print, please restart it from the "
                        "printer's web UI so the new mapping is picked up correctly, or "
                        "uncomment u1_outside_map_enable line in AFC.cfg and restart Klipper to "
                        "get a popup for picking each mapping instead.")
                    self.afc.run_script("CANCEL_PRINT", gcmd=gcmd)
                return

            if not self.enable_multiple_mapping:
                # Only first-time commands pre-seed a destination's unused occupant as
                # a collision: they have no lane of their own to swap it onto, unlike
                # an already-owned command, which hands it off via _set_map instead.
                first_time_targets: dict[AFCLane, list[str]] = {}
                # A used command that's itself moving off its own lane in this batch
                # isn't a real occupant of it either, even though it's still sitting
                # in that lane's .map until _apply_resolved_changes actually moves it.
                vacating_cmds: dict[AFCLane, set[str]] = {}
                for map_cmd, cur_lane, new_lane, _index, _target_extruder, _color \
                    in used_commands:
                    if cur_lane is None:
                        first_time_targets.setdefault(new_lane, []).append(map_cmd)
                    elif cur_lane is not new_lane:
                        vacating_cmds.setdefault(cur_lane, set()).add(map_cmd)
                for lane, first_time_cmds in first_time_targets.items():
                    lane_vacating_cmds = vacating_cmds.get(lane, set())
                    for m in lane.map:
                        if (m == "NONE"
                            or m in first_time_cmds
                            or m in lane_vacating_cmds):
                            continue
                        resolved_targets.setdefault(lane, []).append(m)

                # A swap hands its destination's pre-batch content back onto the lane
                # it's vacating, so count that displaced content as a claim on the
                # vacated lane too, or a first-time command targeting it could silently
                # discard it. Skip anything already used this print: it has its own
                # resolution tracked above, so counting it here would double it.
                used_cmd_names = {entry[0] for entry in used_commands}
                for map_cmd, cur_lane, new_lane, _index, _target_extruder, _color \
                    in used_commands:
                    if (cur_lane is None
                        or cur_lane is new_lane):
                        continue
                    for m in new_lane.map:
                        if (m == "NONE"
                            or m == map_cmd
                            or m in used_cmd_names):
                            continue
                        resolved_targets.setdefault(cur_lane, []).append(m)

                colliding_cmds = sorted(
                    (cmd for cmds in resolved_targets.values() if len(cmds) > 1 for cmd in cmds),
                    key=natural_sort_key)
                if colliding_cmds:
                    warn_str = (
                        f"{', '.join(colliding_cmds)} mappings were changed from the printer's "
                        "screen or slicer to the same lane, which single-mapping mode can't "
                        "represent."
                    )
                    if self.u1_outside_map_enable:
                        self.logger.warning(
                            f"{warn_str} Pausing to offer a switch to multiple mapping.")
                        self._prompt_for_single_mapping_collision(changes, colliding_cmds, gcmd)
                    else:
                        self.logger.error(
                            f"{warn_str} Cancelling this print, please restart it from the "
                            "printer's UI so the new mapping is picked up correctly, or run "
                            "AFC_ENABLE_MULTIPLE_MAPPING ENABLE=1 to allow multiple T(n) "
                            "commands on one lane.")
                        self.afc.run_script("CANCEL_PRINT", gcmd=gcmd)
                    return

            self._apply_resolved_changes(changes)
        except Exception:
            self.logger.error(
                "Error when trying to resync AFC mapping from snapmaker print_task_config")
            self.logger.debug(traceback.format_exc())

    def _apply_resolved_changes(self, changes: list[ResolvedMapChange]) -> None:
        """
        Applies every resolved T(n) remap via `_set_map`, re-reading each command's live
        owner first since an earlier swap in the same batch may have already moved it
        off the lane captured when resolution ran. A `cur_lane` of None means map_cmd
        had no lane assigned before this resync, so it's applied with no lane to pull
        it off of.

        Already-owned commands are applied before first-time ones, regardless of
        `changes`' own order, since a first-time command has no lane of its own to
        swap its destination's existing content onto: applying it before that content
        is moved elsewhere by its own owner's change would silently discard it instead.

        :param changes: resolved (map_cmd, cur_lane, new_lane, extruder_index,
            target_extruder, expected_color) changes to apply
        """
        warning_msg = ""
        ordered_changes = sorted(changes, key=lambda change: change[1] is None)
        try:
            for (map_cmd, cur_lane, new_lane, screen_extruder_index,
                _target_extruder, _color) in ordered_changes:
                if cur_lane is None:
                    live_owner = None
                    old_label = "no lane"
                else:
                    # An earlier swap may have already moved map_cmd off cur_lane, so
                    # re-read its current owner instead of trusting the pre-batch snapshot.
                    live_owner = self._live_owner_for_cmd(map_cmd)
                    if (live_owner is None
                        or live_owner is new_lane):
                        continue
                    old_label = f"{cur_lane.name} (extruder {cur_lane.lane_extruder_index})"
                if live_owner is None:
                    # map_cmd never had an AFC owner, so it was never registered as a
                    # real gcode command either, the same way AFC_ADD_MAPPING does it.
                    self.function.register_tool_macro(new_lane.name, map_cmd)
                self._set_map(new_lane, live_owner, map_cmd, sync=False)
                # Only reported as applied once _set_map actually returns, so a
                # later entry raising can't make this one look like it succeeded.
                warning_msg += (
                    f"{map_cmd} was {old_label}, now {new_lane.name} (extruder "
                    f"{screen_extruder_index}).\n"
                )
        finally:
            # Save whatever completed even if a later entry in this batch raised,
            # so an earlier successful swap isn't left unpersisted in memory only.
            if warning_msg:
                self.afc.save_vars()
                self.sync_extruder_map_table()
                warning_msg = ("The following mappings were changed from the printer's screen "
                               "or slicer:\n" + warning_msg)
                warning_msg += "AFC's mapping has been updated to match."
                self.logger.warning(warning_msg)

    def _prompt_for_single_mapping_collision(self, changes: list[ResolvedMapChange],
                                             colliding_cmds: list[str], gcmd: AFCGcmd) -> None:
        """
        Pause the print and offer to switch to multiple mapping instead of cancelling
        outright, when two or more used T(n) commands resolved to the same lane in
        single-mapping mode.

        :param changes: resolved changes to apply once the user switches to multiple
            mapping, held until then instead of being discarded
        :param colliding_cmds: T(n) commands that collided on the same lane
        :param gcmd: `AFCGcmd` context this was called from, passed through to `run_script`
        """
        self._pending_collision_changes = changes
        if not self._pause_or_cancel(gcmd, self._clear_pending_collision_changes,
                                     "single-mapping collision"):
            return
        text = (
            f"{', '.join(colliding_cmds)} mappings were changed from the printer's screen "
            "or slicer to the same lane, which single-mapping mode can't represent. Switch "
            "to multiple mapping to continue, or cancel this print."
        )
        footer_buttons = self._switch_to_multiple_mapping_footer()
        AFCprompt(None, self.logger).create_custom_p(
            "Lanes collide in single mapping", text, None, False, None, footer_buttons)

    def _prompt_for_lane_mapping(self, changes: list[ResolvedMapChange], gcmd: AFCGcmd,
                                 eligible_count: Optional[int] = None) -> None:
        """
        Pause the print and queue a lane-pick dialog per every used T(n), forcing the
        user to confirm or remap each one rather than adopting an oversized change set
        automatically. Offers to switch to multiple mapping up front instead, before
        any lane is picked, if single-mapping mode doesn't have enough loaded lanes to
        give every T(n) in this batch its own.

        :param changes: every used T(n)'s (map_cmd, cur_lane, default_lane,
            extruder_index, target_extruder, expected_color) resolution from
            resync_afc_mapping_from_extruder_map_table, changed or not
        :param gcmd: `AFCGcmd` context this was called from, passed through to `run_script`
        :param eligible_count: Loaded-lane count the caller already scanned for, reused
            here instead of repeating the scan. None when the caller didn't need it.
        """
        # Dialogs are shown in dict insertion order, so sort by T(n) first to walk
        # them T0, T1, ..., T10 instead of tool_cmds' arbitrary iteration order.
        changes = sorted(changes, key=lambda change: natural_sort_key(change[0]))
        self._clear_pending_lane_mapping_prompts()
        for map_cmd, cur_lane, _new_lane, _index, _target_extruder, color in changes:
            self._pending_lane_mapping_prompts[map_cmd] = cur_lane
            self._pending_lane_mapping_colors[map_cmd] = color
        if not self._pause_or_cancel(gcmd, self._clear_pending_lane_mapping_prompts,
                                     "lane-mapping"):
            return

        if eligible_count is None:
            eligible_count = sum(1 for lane in self.afc.lanes.values()
                                 if self._lane_eligible_for_mapping_prompt(lane))
        if (not self.enable_multiple_mapping
            and eligible_count < len(changes)):
            self.logger.warning(
                f"{len(changes)} T(n) mappings need a lane assigned, but only "
                f"{eligible_count} loaded lanes are available: single-mapping mode "
                "doesn't have enough lanes to cover all of them.")
            text = (
                f"{len(changes)} T(n) mappings need a lane assigned, but only "
                f"{eligible_count} loaded lanes are available. Single-mapping mode "
                "doesn't have enough lanes to cover all of them. Switch to multiple "
                "mapping to continue, or cancel this print."
            )
            footer_buttons = self._switch_to_multiple_mapping_footer()
            AFCprompt(None, self.logger).create_custom_p(
                "Not enough lanes for single mapping", text, None, False, None, footer_buttons)
            return

        self._show_next_lane_mapping_prompt(gcmd)

    def _clear_pending_lane_mapping_prompts(self) -> None:
        """
        Resets the per-T(n) lane-mapping-prompt batch state: the pending picks, their
        colors, and which destinations this batch already confirmed. Does not touch
        `_pending_collision_changes`, which is a separate batch.
        """
        self._pending_lane_mapping_prompts = {}
        self._pending_lane_mapping_colors = {}
        self._confirmed_single_mapping_destinations = set()

    def _switch_to_multiple_mapping_footer(self) -> list[tuple[str, str, str]]:
        """
        Footer buttons offering to cancel or switch to multiple mapping, shared by
        every single-mapping dead-end prompt.

        :return type: list of (label, command, style) footer button tuples
        """
        return [
            ("Cancel", "CANCEL_PRINT", "warning"),
            ("Switch to Multiple Mapping", "AFC_SNAPMAKER_SWITCH_TO_MULTIPLE_MAPPING",
             "primary"),
        ]

    def _clear_pending_collision_changes(self) -> None:
        """Resets the single-mapping collision batch held for a possible switch to
        multiple mapping."""
        self._pending_collision_changes = []

    def _pause_or_cancel(self, gcmd: AFCGcmd, cleanup: Callable[[], None],
                         prompt_name: str) -> bool:
        """
        Pauses for a prompt, or runs `cleanup` and cancels the print instead if the
        pause itself fails, so a failed pause can't leave a stale batch silently
        blocking every future resync.

        :param gcmd: `AFCGcmd` context this was called from, passed through to `run_script`
        :param cleanup: Clears whichever pending batch this prompt was about to show
        :param prompt_name: Name of the prompt, used only in the cancellation log message
        :return bool: True once paused successfully, False when cancelled instead
        """
        try:
            self.afc.run_script("PAUSE", gcmd=gcmd)
        except Exception:
            cleanup()
            self.logger.error(
                f"Error when trying to pause for the {prompt_name} prompt, cancelling "
                "this print instead.")
            self.afc.run_script("CANCEL_PRINT", gcmd=gcmd)
            return False
        return True

    def _lane_eligible_for_mapping_prompt(self, lane: AFCLane) -> bool:
        """
        Whether a lane has filament ready to use for a lane-mapping prompt choice.

        :param lane: Lane to check
        :return bool: True when the lane is both prepped and loaded
        """
        return lane.prep_state and lane.load_state

    def _live_owner_for_cmd(self, map_cmd: str) -> Optional[AFCLane]:
        """
        Look up `map_cmd`'s current AFC owner, re-read fresh rather than from a
        pre-batch snapshot, since an earlier swap in the same resync batch may have
        already moved it off the lane it pointed to when that batch started.

        :param map_cmd: T(n) command to look up
        :return type: `AFCLane` currently mapped to `map_cmd`, or None when it has no
            AFC owner
        """
        lane_name = self.afc.tool_cmds.get(map_cmd)
        if lane_name is None:
            return None
        return self.afc.lanes.get(lane_name)

    def _lane_available_for_mapping_pick(self, lane: AFCLane, map_cmd: str,
                                         has_owner: bool) -> bool:
        """
        Whether `lane` may be offered or picked for `map_cmd` in a lane-mapping prompt.

        Excludes a lane not currently prepped and loaded, one already confirmed for a
        different T(n) earlier in this batch while in single-mapping mode, and one
        `map_cmd` has no owner of its own to swap out in exchange for in single-mapping
        mode, since claiming it outright would silently orphan whatever it already maps.

        :param lane: Candidate lane to check
        :param map_cmd: T(n) command being resolved
        :param has_owner: Whether `map_cmd` currently has an AFC owner to swap with
        :return bool: True when `lane` may be offered or picked for `map_cmd`
        """
        if not self._lane_eligible_for_mapping_prompt(lane):
            return False
        if self.enable_multiple_mapping:
            return True
        if lane.name in self._confirmed_single_mapping_destinations:
            return False
        # "NONE" is AFC's own placeholder for an empty map, not a real occupant,
        # so a lane holding only that is unoccupied as far as this check cares.
        real_map = [m for m in lane.map if m != "NONE"]
        if (not has_owner
            and real_map
            and real_map != [map_cmd]):
            return False
        return True

    def _show_next_lane_mapping_prompt(self, gcmd: AFCGcmd) -> None:
        """
        Show the dialog for one remaining T(n), or close the prompt and resume once
        all are resolved. Offers to switch to multiple mapping instead if
        single-mapping mode has run out of lanes to offer for this T(n).

        :param gcmd: `AFCGcmd` context this was called from, passed through to `run_script`
        """
        if not self._pending_lane_mapping_prompts:
            AFCprompt(gcmd, self.logger).p_end()
            self.afc.run_script("AFC_RESUME", gcmd=gcmd)
            return

        map_cmd, cur_lane = next(iter(self._pending_lane_mapping_prompts.items()))
        expected_color = self._pending_lane_mapping_colors.get(map_cmd)
        # An earlier confirmed selection in this batch may have already swapped
        # map_cmd onto a different lane than the one captured when the batch started.
        live_owner = self._live_owner_for_cmd(map_cmd)
        loaded_candidates = [
            lane for lane in self.afc.lanes.values()
            if self._lane_available_for_mapping_pick(lane, map_cmd, live_owner is not None)]

        if (not loaded_candidates
            and not self.enable_multiple_mapping):
            self.logger.warning(
                f"No loaded lane is left to offer for {map_cmd}: single-mapping mode "
                "doesn't have enough lanes loaded to cover every changed T(n).")
            text = (f"{map_cmd} has no loaded lane left to choose from in single-mapping "
                   "mode. Switch to multiple mapping to continue, or cancel this print.")
            footer_buttons = self._switch_to_multiple_mapping_footer()
            AFCprompt(gcmd, self.logger).create_custom_p(
                f"No lane left for {map_cmd}", text, None, False, None, footer_buttons)
            return

        prompt = AFCprompt(gcmd, self.logger)
        text = f"{map_cmd} was changed from the printer's screen or slicer. "
        if expected_color is not None:
            text += f"The extruder currently has {expected_color} filament loaded. "
        text += "Select which loaded lane should be used for it."

        buttons = []
        for index, lane in enumerate(loaded_candidates):
            label = lane.name
            if lane.color:
                label += f" ({_format_color_hex(lane.color)})"
            command = f"AFC_SNAPMAKER_SELECT_LANE_MAP TOOL={map_cmd} LANE={lane.name}"
            style = "primary" if index % 2 == 0 else "secondary"
            buttons.append((label, command, style))

        # A bare cancel=True button would only hide the dialog and leave the print
        # paused with this batch still pending; cancelling the print instead lets
        # snapmaker_sync_cb's print_stats:stop handler clear the batch for real.
        footer_buttons = [("Cancel", "CANCEL_PRINT", "warning")]
        prompt.create_custom_p(f"Select lane for {map_cmd}", text, buttons, False, None,
                               footer_buttons)

    cmd_AFC_SNAPMAKER_SELECT_LANE_MAP_help = "Resolve a lane-mapping prompt from print start"
    def cmd_AFC_SNAPMAKER_SELECT_LANE_MAP(self, gcmd: GCodeCommand) -> None:
        """
        Resolve a pending lane-mapping prompt for one T(n), then show the next pending
        prompt or resume the print once none remain. Re-shows the same prompt instead
        of advancing if the chosen lane no longer exists, isn't eligible, was already
        confirmed for a different T(n) earlier in this batch while in single-mapping
        mode, or is already occupied by another command map_cmd has no owner of its
        own to swap it out with.

        Usage
        -----
        `AFC_SNAPMAKER_SELECT_LANE_MAP TOOL=<T(n) command> LANE=<chosen lane name>`

        Example
        -----
        ```
        AFC_SNAPMAKER_SELECT_LANE_MAP TOOL=T1 LANE=lane1
        ```
        """
        map_cmd: str = gcmd.get("TOOL")
        lane_name = gcmd.get("LANE")
        if map_cmd not in self._pending_lane_mapping_prompts:
            return
        new_lane = self.afc.lanes.get(lane_name)
        # An earlier confirmed selection in this batch may have already swapped
        # map_cmd onto a different lane than the one captured when the batch started.
        live_owner = self._live_owner_for_cmd(map_cmd)
        if (new_lane is None
            or not self._lane_available_for_mapping_pick(
                new_lane, map_cmd, live_owner is not None)):
            gcmd.respond_info(f"{lane_name} is not a valid lane for {map_cmd}, pick another.")
            self._show_next_lane_mapping_prompt(gcmd)
            return
        cur_lane = self._pending_lane_mapping_prompts.pop(map_cmd)
        self._pending_lane_mapping_colors.pop(map_cmd, None)
        cur_lane = live_owner or cur_lane
        if cur_lane is None:
            # map_cmd never had an AFC owner, so it was never registered as a
            # real gcode command either, the same way AFC_ADD_MAPPING does it.
            self.function.register_tool_macro(new_lane.name, map_cmd)
        self._set_map(new_lane, cur_lane, map_cmd)
        self._confirmed_single_mapping_destinations.add(new_lane.name)
        self._show_next_lane_mapping_prompt(gcmd)

    cmd_AFC_SNAPMAKER_SWITCH_TO_MULTIPLE_MAPPING_help = (
        "Switch to multiple mapping and resume a stuck lane-mapping prompt")
    def cmd_AFC_SNAPMAKER_SWITCH_TO_MULTIPLE_MAPPING(self, gcmd: GCodeCommand) -> None:
        """
        Enable multiple mapping, then resume whichever single-mapping dead end
        triggered this button: a lane-mapping prompt that ran out of lanes, or a
        batch of resolved changes held back by a lane collision. For a collision,
        rechecks each held-back destination's readiness first, since the print sat
        paused since they were resolved, then hands the batch to the same per-T(n)
        picker the other dead end uses, instead of auto-applying the single
        pre-collision resolution without letting the user confirm or reassign it.
        Kept separate from AFC_ENABLE_MULTIPLE_MAPPING itself, so that macro's own
        behavior doesn't gain a side effect only this prompt button needs.

        Usage
        -----
        `AFC_SNAPMAKER_SWITCH_TO_MULTIPLE_MAPPING`
        """
        self.afc.run_script("AFC_ENABLE_MULTIPLE_MAPPING ENABLE=1", gcmd=gcmd)
        if self._pending_lane_mapping_prompts:
            self._show_next_lane_mapping_prompt(gcmd)
        elif self._pending_collision_changes:
            # The print sat paused since these were resolved, so a destination lane
            # could have been emptied in the meantime; recheck before trusting them.
            not_ready = sorted(
                {new_lane.name for (_map_cmd, _cur_lane, new_lane, _index,
                                    _target_extruder, _color) in self._pending_collision_changes
                 if not self._lane_eligible_for_mapping_prompt(new_lane)})
            AFCprompt(gcmd, self.logger).p_end()
            if not_ready:
                self._clear_pending_collision_changes()
                self.logger.error(
                    f"{', '.join(not_ready)} no longer has filament loaded. Cancelling "
                    "this print, please restart it once the correct filament is loaded.")
                self.afc.run_script("CANCEL_PRINT", gcmd=gcmd)
                return
            # Dialogs are shown in dict insertion order, so sort by T(n) first to
            # walk them T0, T1, ..., T10 instead of the batch's own order.
            collision_changes = sorted(self._pending_collision_changes,
                                       key=lambda change: natural_sort_key(change[0]))
            self._clear_pending_collision_changes()
            self._clear_pending_lane_mapping_prompts()
            for map_cmd, cur_lane, _new_lane, _index, _target_extruder, color \
                in collision_changes:
                self._pending_lane_mapping_prompts[map_cmd] = cur_lane
                self._pending_lane_mapping_colors[map_cmd] = color
            self._show_next_lane_mapping_prompt(gcmd)

    cmd_AFC_SET_SPOOL_TEMP_help = "Set spool temperatures for a lane"
    def cmd_AFC_SET_SPOOL_TEMP(self, gcmd: GCodeCommand) -> None:
        """
        This function handles setting the bed and extruder temperatures for a specified lane's spool.

        Usage
        -----
        `AFC_SET_SPOOL_TEMP LANE=<lane> BED_TEMP=<temp> EXTRUDER_TEMP=<temp>`

        Example
        -----
        ```
        AFC_SET_SPOOL_TEMP LANE=lane1 BED_TEMP=60 EXTRUDER_TEMP=210
        ```
        """
        lane = gcmd.get('LANE', None)
        if lane is None:
            self.logger.info("No LANE parameter provided, please specify a valid LANE parameter.")
            return
        cur_lane = self.afc.lanes.get(lane)
        if cur_lane is None:
            self.logger.info(f"{lane} Unknown")
            return
        cur_lane.bed_temp = gcmd.get_int('BED_TEMP', cur_lane.bed_temp, minval=0)
        cur_lane.extruder_temp = gcmd.get_int('EXTRUDER_TEMP', cur_lane.extruder_temp, minval=0)
        cur_lane.send_lane_data()
        self.afc.save_vars()

    cmd_SET_MAP_help = "Changes T(n) mapping for a lane"
    def cmd_SET_MAP(self, gcmd: GCodeCommand) -> None:
        """
        This function handles changing the GCODE tool change command for a Lane.

        Usage
        -----
        `SET_MAP LANE=<lane> MAP=<cmd>`

        Example
        -----
        ```
        SET_MAP LANE=lane1 MAP=T1
        ```
        """
        lane = gcmd.get('LANE')
        map_cmd = gcmd.get('MAP')
        map_cmd = map_cmd.upper()

        if map_cmd not in self.afc.tool_cmds:
            self.logger.error(f"Invalid map command: {map_cmd}")
            return

        lane_switch = self.afc.tool_cmds[map_cmd]
        self.logger.debug(f"lane to switch is {lane_switch}")

        cur_lane = self.afc.lanes.get(lane, None)
        if cur_lane is None:
            self.logger.info(f"{lane} Unknown")
            return

        sw_lane = self.afc.lanes.get(lane_switch, None)
        if sw_lane is None:
            self.logger.info(f"{lane_switch} is not found when swapping mapping.")
            return

        if sw_lane is cur_lane:
            self.logger.info(f"{map_cmd} is already mapped to {lane}")
            return

        self._set_map(cur_lane, sw_lane, map_cmd)

    def _set_map(self, cur_lane: AFCLane, sw_lane: Optional[AFCLane], map_cmd: str, *,
                sync: bool = True) -> None:
        """
        Core logic swapping `map_cmd`'s mapping from `sw_lane` to `cur_lane`. `sw_lane`
        is None when `map_cmd` had no lane assigned before, so there's nothing to pull
        it off of or hand `cur_lane`'s previous mapping back to.

        :param cur_lane: Lane to assign `map_cmd` to
        :param sw_lane: Lane that currently holds `map_cmd`, which receives
                        `cur_lane`'s previous mapping in exchange, or None
        :param map_cmd: T(n) command being reassigned
        :param sync: Save AFC's vars and push the new mapping into snapmaker's
            print_task_config immediately. False lets a caller batch several calls
            and do both once afterward instead of writing to disk every time.
        """
        if self.enable_multiple_mapping:
            if sw_lane is not None:
                sw_lane.map = [c for c in sw_lane.map if c != map_cmd]
                if sw_lane.current_map == map_cmd:
                    sw_lane.current_map = ""
            # Reassigning (not appending/removing in place) so Klipper's status
            # diff sees a new list and pushes the update
            cur_lane.map = cur_lane.map + [map_cmd]
            cur_lane.map = [m for m in cur_lane.map if m != "NONE"]
        else:
            if sw_lane is not None:
                sw_lane.map = list(cur_lane.map)
                sw_lane.current_map = sw_lane.map[0] if sw_lane.map else ""
            else:
                # No sw_lane to hand cur_lane's previous mapping to, so it's being
                # discarded outright: purge its old tool_cmds entries too, or they'd
                # keep pointing here after cur_lane no longer answers to them.
                for m in cur_lane.map:
                    if m != map_cmd:
                        self.afc.tool_cmds.pop(m, None)

            cur_lane.map = [map_cmd]
            cur_lane.current_map = map_cmd

        if sw_lane is not None:
            for m in sw_lane.map:
                if m == "NONE": continue
                self.afc.tool_cmds[m] = sw_lane.name
        # cur_lane.map can't contain "NONE" here: the enable_multiple_mapping
        # branch filters it explicitly, and the else branch sets it to
        # [map_cmd], which is always a real mapping (already validated
        # against tool_cmds above), so no guard is needed for this loop.
        for m in cur_lane.map:
            self.afc.tool_cmds[m] = cur_lane.name
        if sw_lane is not None:
            sw_lane.send_lane_data()

        cur_lane.send_lane_data()

        if sync:
            self.afc.save_vars()
            self.sync_extruder_map_table()

    cmd_AFC_SWAP_MAPPING_help = "Swaps mapping between two lanes as provided with the FROM/TO variables"
    def cmd_AFC_SWAP_MAPPING(self, gcmd: GCodeCommand) -> None:
        """
        This macro allows a way to easily swap mappings between two lanes, this macro is used during
        infinite spool runout so that a lanes current mappings correctly moves to the runout lane mapping.

        Usage
        -----
        `AFC_SWAP_MAPPING FROM=<lane name> TO=<lane name>`

        Example
        -----
        ```
        AFC_SWAP_MAPPING FROM=lane1 TO=lane2
        ```
        """
        lane_from = gcmd.get("FROM")
        lane_to   = gcmd.get("TO")

        if lane_from.lower() == lane_to.lower():
            raise gcmd.error(f"FROM({lane_from}) TO({lane_to}) values are the same, not swapping.")

        lane_from_obj = self.afc.lanes.get(lane_from)
        lane_to_obj   = self.afc.lanes.get(lane_to)

        if not lane_from_obj:
            raise gcmd.error(f"Swapping from {lane_from} not found")
        if not lane_to_obj:
            raise gcmd.error(f"Swapping to {lane_to} not found")

        lane_from_mapping = lane_from_obj.map
        lane_to_mapping = lane_to_obj.map
        lane_from_current = lane_from_obj.current_map

        lane_from_obj.current_map = lane_to_obj.current_map
        lane_from_obj.map = lane_to_mapping

        lane_to_obj.current_map = lane_from_current
        lane_to_obj.map = lane_from_mapping

        for map_str in lane_from_obj.map:
            if map_str == "NONE": continue
            self.afc.tool_cmds.update({map_str: lane_from_obj.name})
        for map_str in lane_to_obj.map:
            if map_str == "NONE": continue
            self.afc.tool_cmds.update({map_str: lane_to_obj.name})

        lane_from_obj.send_lane_data()
        lane_to_obj.send_lane_data()
        self.afc.save_vars()
        self.sync_extruder_map_table()
        self.logger.info(f"Swapping mapping from({lane_from}) to({lane_to}) successful.")

    cmd_AFC_ADD_MAPPING_help = (
        "Adds a new T(n) macro that currently does not exist to a lane. Mapping can be passed in "
        "a comma separated list to add multiple to a single lane"
    )
    cmd_AFC_ADD_MAPPING_options = {"LANE": {"type": "string", "default": "lane1"},
                                   "MAPPING": {"type": "string", "default": "T0"}}
    def cmd_AFC_ADD_MAPPING(self, gcmd: GCodeCommand) -> None:
        """
        This macro adds passed in mapping to specified lane, allows the ability to create "virtual tools".
        The new maps will be registered into klipper so that they can be called correctly. Mappings
        can be passed in as a comma separated list to add multiple to a single lane.

        Multiple lane mappings need to be enabled first with `AFC_ENABLE_MULTIPLE_MAPPING ENABLE=1
        before running this command.

        Usage
        -----
        `AFC_ADD_MAPPING MAPPING=<mappings to be add>`

        Example
        -----
        ```
        AFC_ADD_MAPPING LANE=lane1 MAPPING=T5,T6
        ```
        """
        if not self.enable_multiple_mapping:
            raise gcmd.error("Enable multiple mapping needs to be enabled to add mappings,"
                                " enable by running AFC_ENABLE_MULTIPLE_MAPPING ENABLE=1")
        lane = gcmd.get("LANE")
        mapping: str = gcmd.get("MAPPING")
        mapping_list: list = mapping.upper().split(",")

        lane_obj = self.afc.lanes.get(lane, None)
        if not lane_obj:
            raise gcmd.error(f"{lane} is not a valid lane")

        for m in mapping_list:
            if not re.fullmatch(r"T\d+", m):
                self.afc.error.AFC_error(f"'{m}' is not a valid mapping, expect T(n) format.",
                                         False, gcmd=gcmd)
                continue

            if m in self.afc.tool_cmds:
                self.afc.error.AFC_error(
                    f"Cannot map {m} to {lane}, as mapping already exists.", False, gcmd=gcmd)
                continue
            self.logger.info(f"Adding {m} to {lane}")
            self.afc.tool_cmds.update({m: lane})
            lane_obj.map = lane_obj.map + [m]
            self.function.register_tool_macro(lane, m)
        lane_obj.send_lane_data()
        self.afc.save_vars()
        self.sync_extruder_map_table()

    cmd_AFC_REMOVE_MAPPING_help = (
        "Removes T(n) macro from specified lane, mapping can be passed in as comma separated list "
        "to remove multiple mappings from a lane"
    )
    cmd_AFC_REMOVE_MAPPING_options = {"MAPPING": {"type": "string", "default": "T0"}}
    def cmd_AFC_REMOVE_MAPPING(self, gcmd: GCodeCommand) -> None:
        """
        This macro removes specified mapping from a lanes and deregisters it in klipper so it cannot
        be called. Comma separated list can be passed in for mappings to be removed.

        Multiple lane mappings need to be enabled first with `AFC_ENABLE_MULTIPLE_MAPPING ENABLE=1
        before running this command.

        Usage
        -----
        `AFC_REMOVE_MAPPING MAPPING=<mappings to be removed>`

        Example
        -----
        ```
        AFC_REMOVE_MAPPING MAPPING=T5,T6
        ```
        """
        if not self.enable_multiple_mapping:
            raise gcmd.error("Enable multiple mapping needs to be enabled to remove mappings,"
                             " enable by running AFC_ENABLE_MULTIPLE_MAPPING ENABLE=1")
        mapping: str = gcmd.get("MAPPING")
        mapping_list: list = mapping.upper().split(",")

        for m in mapping_list:
            if m not in self.afc.tool_cmds:
                self.afc.error.AFC_error(f"Mapping {m} does not exist", False, gcmd=gcmd)
                continue
            lane = self.afc.tool_cmds.pop(m)
            lane_obj = self.afc.lanes.get(lane)
            if lane_obj:
                self.logger.info(f"Removing {m} macro from {lane}")
                lane_obj.map = [ c for c in lane_obj.map if c != m]
                if lane_obj.current_map == m:
                    lane_obj.current_map = lane_obj.map[0] if lane_obj.map else ""
                lane_obj.send_lane_data()
            self.gcode.register_command(m, None)
        self.afc.save_vars()
        self.sync_extruder_map_table()

    cmd_AFC_ENABLE_MULTIPLE_MAPPING_help = (
        "Enable ability to have multiple T(n) macros mapped to a single lane and enables use"
        " of virtual tools"
    )
    cmd_AFC_ENABLE_MULTIPLE_MAPPING_options ={"ENABLE":{"type": "int", "default": 0}}
    def cmd_AFC_ENABLE_MULTIPLE_MAPPING(self, gcmd: GCodeCommand) -> None:
        """
        This macro enables the ability to have T(n) macros mapped to multiple lanes. Enabling
        multiple mapping also adds the ability to add virtual tools with AFC_ADD_MAPPING and
        AFC_REMOVE_MAPPING macros.

        When disabling multiple mapping, lanes mappings are also reset via AFC_RESET_MAPPING command.

        Usage
        -----
        `AFC_ENABLE_MULTIPLE_MAPPING ENABLE=<0/1>`

        Example
        -----
        ```
        AFC_ENABLE_MULTIPLE_MAPPING ENABLE=1
        ```
        """
        enable = bool(gcmd.get_int("ENABLE", 0))
        if enable:
            self.enable_multiple_mapping = True
            self.logger.info("Multiple T(n) mapping per lane has been enabled along with ability to "
                             "add virtual tools with AFC_ADD_MAPPING macro")
        else:
            self.enable_multiple_mapping = False
            self.logger.info("Multiple T(n) mapping per lane and virtual tools has been disabled")
            self._reset_mapping()

        self.afc.enable_multiple_mapping = self.enable_multiple_mapping
        self.function.ConfigRewrite("AFC", "enable_multiple_mapping", self.enable_multiple_mapping)

    cmd_SET_COLOR_help = "Set filaments color for a lane"
    def cmd_SET_COLOR(self, gcmd: GCodeCommand) -> None:
        """
        This function handles changing the color of a specified lane. It retrieves the lane
        specified by the 'LANE' parameter and sets its color to the value provided by the 'COLOR' parameter.
        The 'COLOR' parameter should be a hex color code.

        A multi-color filament takes 'COLORS', a comma-separated list of two or more hex colors,
        and 'COLOR_MODE': `gradient` when the color changes along the filament's length, or
        `coaxial` when the colors run side by side, as in dual-color silk (default `gradient`).
        The lane's color is 'COLOR', or the first entry of 'COLORS' when 'COLOR' is omitted.
        Sending 'COLOR' alone returns the lane to one color.

        Usage
        -----
        `SET_COLOR LANE=<lane> COLOR=<color> [COLORS=<color>,<color>,...] [COLOR_MODE=<gradient|coaxial>]`

        Example
        -----
        ```
        SET_COLOR LANE=lane1 COLOR=FF0000
        SET_COLOR LANE=lane1 COLORS=FFD700,C0C0C0 COLOR_MODE=coaxial
        ```
        """
        lane = gcmd.get('LANE', None)
        if lane is None:
            self.logger.info("No LANE Defined")
            return
        colors = [c.strip().replace('#', '') for c in gcmd.get('COLORS', '').split(',') if c.strip()]
        color = gcmd.get('COLOR', colors[0] if colors else '#000000')
        if lane not in self.afc.lanes:
            self.logger.info(f"{lane} Unknown")
            return
        cur_lane = self.afc.lanes[lane]
        if len(colors) > 1:
            color_mode = gcmd.get('COLOR_MODE', 'gradient').lower()
            if color_mode not in ('gradient', 'coaxial'):
                self.logger.info(f"Unknown COLOR_MODE {color_mode}, using gradient")
                color_mode = 'gradient'
            cur_lane.color = f"#{color.replace('#', '')}"
            cur_lane.multi_color = colors
            cur_lane.color_mode = color_mode
        else:
            cur_lane.color = f"#{color.replace('#', '')}"
            cur_lane.multi_color = []
            cur_lane.color_mode = ""
        cur_lane.send_lane_data()
        # Refresh LED only if filament is loaded — empty lanes keep their state color
        if (cur_lane.load_state
            and cur_lane.unit in self.afc.units):
            cur_lane.unit_obj.lane_loaded(cur_lane, force=True, gcmd=gcmd)
        self.afc.save_vars()
        self.set_snapmaker_filament_params(cur_lane)

    cmd_SET_WEIGHT_help = "Sets filaments weight for a lane"
    def cmd_SET_WEIGHT(self, gcmd: GCodeCommand) -> None:
        """
        This function handles changing the weight remaining of a spool loaded in a specified lane. It retrieves the lane
        specified by the 'LANE' parameter and sets its weight to the value provided by the 'WEIGHT' parameter.

        Usage
        -----
        `SET_WEIGHT LANE=<lane> WEIGHT=<weight>`

        Example
        -----
        ```
        SET_WEIGHT LANE=lane1 WEIGHT=850
        ```
        """
        lane = gcmd.get('LANE', None)
        if lane is None:
            self.logger.info("No LANE Defined")
            return
        weight = gcmd.get_float('WEIGHT', 1000.0)
        if lane not in self.afc.lanes:
            self.logger.info(f"{lane} Unknown")
            return
        cur_lane = self.afc.lanes[lane]
        cur_lane.weight = weight
        cur_lane.send_lane_data()
        self.afc.save_vars()

    cmd_SET_MATERIAL_help = "Sets filaments material for a lane"
    def cmd_SET_MATERIAL(self, gcmd: GCodeCommand) -> None:
        """
        This function handles changing the material of a specified lane. It retrieves the lane
        specified by the 'LANE' parameter and sets its material to the value provided by the 'MATERIAL' parameter.

        Values
        ----
        MATERIAL - Material type to set to lane. eg. PLA, ASA, ABS, PETG etc.

        Optional Values
        ----
        DENSITY - Density value to assign to lane. If this is not provided then a default value will be selected based
                   of material. Current default values: PLA: 1.24, PETG:1.23, ABS:1.04, ASA:1.07<br>
        DIAMETER - Diameter of filament, defaults to 1.75<br>
        EMPTY_SPOOL_WEIGHT - Weight of spool once its empty. Defaults to 190.

        Usage
        -----
        `SET_MATERIAL LANE=<lane> MATERIAL=<material>`

        Example
        -----
        ```
        SET_MATERIAL LANE=lane1 MATERIAL=ABS
        ```
        """
        lane = gcmd.get('LANE', None)
        if lane is None:
            self.logger.info("No LANE Defined")
            return
        if lane not in self.afc.lanes:
            self.logger.info(f"{lane} Unknown")
            return
        cur_lane = self.afc.lanes[lane]
        density = gcmd.get_float('DENSITY', None)

        cur_lane.material = gcmd.get('MATERIAL')
        cur_lane.filament_diameter = gcmd.get_float('DIAMETER', cur_lane.filament_diameter)
        cur_lane.empty_spool_weight = gcmd.get_float('EMPTY_SPOOL_WEIGHT', cur_lane.empty_spool_weight)

        # Setting density if its not none, doing this after setting material as material setter
        # automatically sets density based on material name
        if density is not None:
            cur_lane.filament_density = density

        cur_lane.send_lane_data()
        self.afc.save_vars()
        self.set_snapmaker_filament_params(cur_lane)

    cmd_SET_FILAMENT_INFO_help = "Sets filament vendor, name and slicer filament id for a lane"
    def cmd_SET_FILAMENT_INFO(self, gcmd: GCodeCommand) -> None:
        """
        Set the filament vendor, filament name and/or slicer filament id for a lane without
        needing Spoolman.

        Values are published in lane_data and saved across restarts. They are cleared when
        the spool is replaced. A value that is not supplied is left unchanged, and an empty
        value clears that field.

        Optional Values
        ----
        VENDOR - Filament vendor/brand name. eg. Polymaker, Elegoo<br>
        NAME - Filament name. eg. PolyTerra PLA<br>
        FILAMENT_ID - Slicer filament preset id, which OrcaSlicer matches to a compatible
                      root filament preset for this lane. eg. OFDSrzZ8 (Generic PLA)

        Usage
        -----
        `SET_FILAMENT_INFO LANE=<lane> VENDOR=<vendor> NAME=<filament name> FILAMENT_ID=<id>`

        Example
        -----
        ```
        SET_FILAMENT_INFO LANE=lane1 VENDOR="Generic" NAME="Generic PLA" FILAMENT_ID=OFDSrzZ8
        ```
        """
        lane = gcmd.get('LANE')
        if lane not in self.afc.lanes:
            self.logger.info(f"{lane} Unknown")
            return
        cur_lane = self.afc.lanes[lane]
        cur_lane.spool_vendor = gcmd.get('VENDOR', cur_lane.spool_vendor)
        cur_lane.filament_name = gcmd.get('NAME', cur_lane.filament_name)
        cur_lane.filament_id = gcmd.get('FILAMENT_ID', cur_lane.filament_id)
        if gcmd.get('FILAMENT_ID', None) is not None:
            edits = self._filament_id_edits.get(cur_lane.name, 0)
            self._filament_id_edits[cur_lane.name] = edits + 1

        cur_lane.send_lane_data()
        self.afc.save_vars()
        self.set_snapmaker_filament_params(cur_lane)

    def set_active_spool(self, ID: Optional[Union[int, str]]) -> None:
        """
        Notifies Spoolman of the spool that is now active on the toolhead.

        :param ID: Spool ID to set as active, pass None to clear the active spool
        """
        webhooks = self.printer.lookup_object('webhooks')
        if self.afc.spoolman is not None:
            if (ID
                and ID is not None):
                id = int(ID)
            else:
                id = None

            args = {'spool_id' : id }
            try:
                webhooks.call_remote_method(self.SPOOLMAN_REMOTE_METHOD, **args)
            except self.printer.command_error as e:
                self.logger.error(f"Error trying to set active spool \n{e}")

    cmd_SET_SPOOL_ID_help = "Set lanes spoolman ID"
    def cmd_SET_SPOOL_ID(self, gcmd: GCodeCommand) -> None:
        """
        This function handles setting the spool ID for a specified lane. It retrieves the lane
        specified by the 'LANE' parameter and updates its spool ID, material, color, and weight
        based on the information retrieved from the Spoolman API.

        A different spool clears the lane's slicer filament id, which described the old
        one: send `SET_FILAMENT_INFO FILAMENT_ID=` after this command, not before it.

        Usage
        -----
        `SET_SPOOL_ID LANE=<lane> SPOOL_ID=<spool_id>`

        Example
        -----
        ```
        SET_SPOOL_ID LANE=lane1 SPOOL_ID=12345
        ```
        """
        if self.afc.spoolman is not None:
            lane = gcmd.get('LANE', None)
            if lane is None:
                self.logger.info("No LANE Defined")
                return
            SpoolID: Union[int, str] = gcmd.get('SPOOL_ID', '')
            if lane not in self.afc.lanes:
                self.logger.info(f"{lane} Unknown")
                return

            cur_lane = self.afc.lanes[lane]
            # Check if spool id is already assigned to a different lane, don't assign to current lane if id
            # is already assigned
            if SpoolID != '':
                try:
                    SpoolID = int(SpoolID)
                except ValueError:
                    self.logger.error(f"Invalid spool ID: {SpoolID}")
                    return

                if (cur_lane.spool_id != SpoolID
                    and any(SpoolID == lane.spool_id for lane in self.afc.lanes.values())):
                    self.logger.error(f"SpoolId {SpoolID} already assigned to a lane, cannot assign to {lane}.")
                    return

            # Updating the active spool in Spoolman needs to wait for set_spoolID's
            # async fetch to actually apply the new spool_id to the lane first
            self.set_spoolID(cur_lane, SpoolID, gcmd=gcmd,
                             on_done=lambda: self._update_active_spool_if_current(cur_lane))

    cmd_SET_SPOOL_UID_help = "Set lane spool by Spoolman Native Tag UID, falling back to spool ID"
    def cmd_SET_SPOOL_UID(self, gcmd: GCodeCommand) -> None:
        """
        Assigns a spool to a lane by its Spoolman Native Tag UID. If the UID is
        not found, the optional spool ID is used as a fallback.

        A successful UID match applies the returned spool data directly.
        Ambiguous matches and lookup errors stop the operation.

        Usage
        -----
        `SET_SPOOL_UID LANE=<lane> UID=<tag_uid> [SPOOL_ID=<spool_id>]`

        Example
        -------
        ```
        SET_SPOOL_UID LANE=lane1 UID=04CA8F13D92A81 SPOOL_ID=12345
        ```
        """
        if self.afc.spoolman is None or self.afc.moonraker is None:
            return

        lane_name = gcmd.get('LANE', None)
        if lane_name is None:
            self.logger.info("No LANE Defined")
            return
        if lane_name not in self.afc.lanes:
            self.logger.info(f"{lane_name} Unknown")
            return

        cur_lane = self.afc.lanes[lane_name]
        generation = self._spool_lookup_generation.get(cur_lane.name, 0) + 1
        self._spool_lookup_generation[cur_lane.name] = generation
        uid = gcmd.get('UID', '')
        spool_id = gcmd.get('SPOOL_ID', '')
        edits = self._filament_id_edits.get(cur_lane.name, 0)
        resets = self._lane_resets.get(cur_lane.name, 0)
        if not uid:
            self._set_spool_uid_fallback(cur_lane, spool_id, gcmd, edits, resets, generation)
            return

        self.afc.moonraker.get_spool_by_tag(
            str(uid),
            lambda response: self._handle_spool_uid_result(
                cur_lane, str(uid), spool_id, response, edits, resets, gcmd, generation))

    def _set_spool_uid_fallback(self, cur_lane: AFCLane, spool_id: Any,
                                gcmd: AFCGcmd, filament_id_edits: int,
                                lane_resets: int, lookup_generation: int) -> None:
        """
        Use AFC's existing spool-ID path after UID is absent or not found.

        :param cur_lane: AFC lane to assign the spool to
        :param spool_id: Spoolman spool ID to use as fallback
        :param gcmd: Command context for the assignment
        :param filament_id_edits: Lane filament ID edit count when lookup started
        :param lane_resets: Lane reset count when lookup started
        :param lookup_generation: Generation of the active UID lookup
        """
        if spool_id in (None, ''):
            # No valid identifier: leave the RFID values already applied by the
            # caller untouched. Calling set_spoolID with an empty value would
            # clear those values on lanes that do not remember their spool.
            return
        try:
            spool_id = int(spool_id)
        except (TypeError, ValueError):
            self.logger.error(f"Invalid spool ID: {spool_id}")
            return
        if self._spool_lookup_generation.get(cur_lane.name, 0) != lookup_generation:
            self.logger.debug(f"Ignoring stale Native Tag fallback for {cur_lane.name}")
            return
        if spool_id <= 0:
            self.logger.error(f"Invalid spool ID: {spool_id}")
            return
        if (cur_lane.spool_id not in (None, '')
            and str(cur_lane.spool_id) == str(spool_id)):
            pass
        elif any(
            lane is not cur_lane
            and lane.spool_id not in (None, '')
            and str(lane.spool_id) == str(spool_id)
            for lane in self.afc.lanes.values()
        ):
            self.logger.error(
                f"SpoolId {spool_id} already assigned to a lane, cannot assign to {cur_lane.name}.")
            return

        self.set_spoolID(
            cur_lane, spool_id, gcmd=gcmd,
            on_done=lambda: self._update_active_spool_if_current(cur_lane),
            filament_id_edits=filament_id_edits, lane_resets=lane_resets,
            lookup_generation=lookup_generation)

    def _handle_spool_uid_result(self, cur_lane: AFCLane, uid: str, spool_id: Any,
                                 response: Any, filament_id_edits: int,
                                 lane_resets: int, gcmd: AFCGcmd,
                                 lookup_generation: int) -> None:
        """
        Apply a UID match, or fall back only when Spoolman says not found.

        :param cur_lane: AFC lane associated with the physical tag
        :param uid: Physical tag UID queried in Spoolman
        :param spool_id: Spoolman spool ID to use when the UID is not found
        :param response: Result returned by the Native Tags lookup
        :param filament_id_edits: Lane filament ID edit count when lookup started
        :param lane_resets: Lane reset count when lookup started
        :param gcmd: Command context for the assignment
        :param lookup_generation: Generation of the active UID lookup
        """
        if self._spool_lookup_generation.get(cur_lane.name, 0) != lookup_generation:
            self.logger.debug(f"Ignoring stale Native Tag result for {cur_lane.name}")
            return

        if not isinstance(response, dict):
            self.afc.error.AFC_error(
                f"Spoolman Native Tag lookup failed for UID {uid}; no ID fallback was attempted.",
                False, gcmd="callback")
            return

        status = response.get('status')
        if status == 'not_found':
            self._set_spool_uid_fallback(
                cur_lane, spool_id, gcmd, filament_id_edits, lane_resets,
                lookup_generation)
            return
        if status != 'found':
            detail = (response.get('message') or response.get('error')
                  or status or 'invalid response')
            self.afc.error.AFC_error(
                f"Spoolman Native Tag lookup for UID {uid} failed: {detail}; no ID fallback was attempted.",
                False, gcmd="callback")
            return

        result = response.get('spool')
        if (not isinstance(result, dict)
            or isinstance(result.get('id'), bool)
            or not isinstance(result.get('id'), int)
            or result['id'] <= 0):
            self.afc.error.AFC_error(
                f"Spoolman returned invalid spool data for Native Tag UID {uid}; no ID fallback was attempted.",
                False, gcmd="callback")
            return

        resolved_id = result['id']
        self._apply_spool_data(
            cur_lane, resolved_id, result, True,
            lambda: self._update_active_spool_if_current(cur_lane),
            filament_id_edits, lane_resets, lookup_generation)

    def _update_active_spool_if_current(self, cur_lane: AFCLane) -> None:
        """
        Pushes a lane's spool ID to Spoolman as the active spool if this lane
        is currently loaded to the toolhead. Runs as set_spoolID()'s on_done
        callback, once the spool data has been fetched and assignment has finished.

        :param cur_lane: Lane that was just assigned/cleared a spool ID
        """
        if cur_lane.name == self.afc.current:
            self.set_active_spool(cur_lane.spool_id)

    def _get_filament_values( self, filament: dict, field: str, default: Any=None) -> Any:
        """
        Helper function for checking if field is set and returns value if it exists,
        otherwise returns None

        :param filament: Dictionary for filament values
        :param field:    Field name to check for in dictionary
        :return:         Returns value if field exists or None if field does not exist
        """
        value = default
        if field in filament:
            value = filament[field]
        return value

    def _get_spoolman_extra(self, record: dict, field: str) -> str:
        """
        Helper function for reading a text extra field from a Spoolman spool or filament
        record. Spoolman stores each extra field's value JSON encoded.

        :param record: Spoolman spool or filament dictionary
        :param field:  Extra field name
        :return:       The field's text, or an empty string when it is not set
        """
        raw = (record.get("extra") or {}).get(field)
        if not raw:
            return ""
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            value = raw
        return value if isinstance(value, str) else ""

    def _set_values(self, cur_lane: AFCLane, on_done: Optional[Callable[[], None]] = None, *,
                    gcmd: AFCGcmd) -> None:
        """
        Helper function for setting lane spool values

        :param on_done: Called once this lane's spool values have actually settled, called
                        immediately if there's no next_spool_id to apply, or once set_spoolID's
                        async fetch resolves
        :param gcmd: command context the int-conversion-error pause would be run through, if any
        """
        # Always reset debounce on spool change
        cur_lane.auto_switch_triggered = False
        # Only apply defaults (material type, 1000g weight) when no spool data has been
        # assigned to this lane. If SET_SPOOL_ID or SET_COLOR was called before loading
        # (e.g. from an NFC tag scan), the spool_id and/or color will already be set with
        # real values — don't overwrite them with defaults during the load sequence.
        if (not cur_lane.remember_spool
            and cur_lane.spool_id is None
            and not cur_lane.color):
            cur_lane.material = self.afc.default_material_type
            cur_lane.weight = 1000 # Defaulting weight to 1000 upon load

        if (self.afc.spoolman is not None
            and self.next_spool_id is not None):
            spool_id = self.next_spool_id
            self.next_spool_id = None
            self.set_spoolID(cur_lane, spool_id, on_done=on_done, gcmd=gcmd)
        elif on_done is not None:
            on_done()

    def clear_values(self, cur_lane: AFCLane, *, cancel_lookups: bool = True) -> None:
        """
        Helper function for clearing out lane spool values

        :param cur_lane:       AFC lane to clear
        :param cancel_lookups: Whether a Spoolman lookup still pending for the lane is dropped
        """
        cur_lane.spool_id = None
        cur_lane.material = ''
        cur_lane.color = ''
        cur_lane.multi_color = []
        cur_lane.color_mode = ""
        cur_lane.weight = 0
        cur_lane.auto_switch_triggered = False
        cur_lane.extruder_temp = None
        cur_lane.bed_temp = None
        cur_lane.clear_lane_data()
        cur_lane.spool_vendor = ""
        cur_lane.filament_name = ""
        cur_lane.filament_id = ""
        if self.afc.snapmaker_printer:
            # The lane's previous spool identity is gone, so a future spool with
            # the same unrecognized material string is a new warning, not a repeat.
            self._unrecognized_material_warned = {
                key for key in self._unrecognized_material_warned if key[0] != cur_lane.name}
        if cancel_lookups:
            self.cancel_spool_lookups(cur_lane)

    def cancel_spool_lookups(self, cur_lane: AFCLane) -> None:
        """
        Drops every Spoolman lookup still pending for a lane, so a lookup sent before the
        lane's spool data was reset cannot put the old spool back.

        :param cur_lane: AFC lane whose pending lookups are dropped
        """
        self._lane_resets[cur_lane.name] = self._lane_resets.get(cur_lane.name, 0) + 1
        self._spool_lookup_generation[cur_lane.name] = (
            self._spool_lookup_generation.get(cur_lane.name, 0) + 1)

    def set_spoolID(self, cur_lane: AFCLane, SpoolID: Optional[Union[int, str]],
                    save_vars: bool = True, on_done: Optional[Callable[[], None]] = None, *,
                    gcmd: AFCGcmd, filament_id_edits: Optional[int] = None,
                    lane_resets: Optional[int] = None,
                    lookup_generation: Optional[int] = None) -> None:
        """
        Assigns a spool from Spoolman to a lane, pulling material, color, weight,
        and temperature values from Spoolman and updating the lane accordingly.
        Clears the lane's values instead when SpoolID is empty/None and the lane
        isn't set to remember its spool. Fetching Spoolman data is async (see
        _apply_spool_data) since this can be called from a load sequence and
        shouldn't block on the HTTP round trip.

        :param cur_lane:  AFC lane to assign the spool to
        :param SpoolID:   Spoolman spool ID to assign, or None/'' to clear
        :param save_vars: Whether to save AFC vars after assigning
        :param on_done:   Called once this lane's spool data has actually been
                          applied (immediately for the synchronous branches
                          below, or once the async Spoolman fetch resolves)
        :param gcmd: Command context for any int-conversion error pause
        :param lookup_generation: Generation used to reject stale lookups
        """
        if lookup_generation is None:
            valid_new_lookup = True
            if (self.afc.spoolman is not None
                and self.afc.moonraker is not None
                and SpoolID not in (None, '')):
                try:
                    int(SpoolID)
                except Exception:
                    valid_new_lookup = False

            if valid_new_lookup:
                lookup_generation = self._spool_lookup_generation.get(cur_lane.name, 0) + 1
                self._spool_lookup_generation[cur_lane.name] = lookup_generation
            else:
                lookup_generation = self._spool_lookup_generation.get(cur_lane.name, 0)
        elif self._spool_lookup_generation.get(cur_lane.name, 0) != lookup_generation:
            return
        if (self.afc.spoolman is not None
            and self.afc.moonraker is not None):
            if (SpoolID is not None
                and SpoolID != ''):
                spool_id_value: Union[int, str] = SpoolID
                try:
                    spool_id_int = int(SpoolID)
                except Exception as e:
                    self.afc.error.AFC_error(
                        f"Error when trying to get Spoolman data for ID:{SpoolID}, Error: {e}",
                        False, gcmd=gcmd)
                else:
                    edits = (self._filament_id_edits.get(cur_lane.name, 0)
                             if filament_id_edits is None else filament_id_edits)
                    resets = (self._lane_resets.get(cur_lane.name, 0)
                              if lane_resets is None else lane_resets)
                    self.afc.moonraker.get_spool(
                        spool_id_int,
                        lambda result: self._apply_spool_data(cur_lane, spool_id_value, result,
                                                              save_vars, on_done, edits,
                                                              resets, lookup_generation))
                    return
            elif not cur_lane.remember_spool:
                self.clear_values(cur_lane)
        elif not cur_lane.remember_spool:
            # Clears out values if users are not using spoolman and lane isn't set to remember spool,
            # this is to cover this function being called from LANE UNLOAD and clearing out
            # Manually entered information
            self.clear_values(cur_lane)

        self.set_snapmaker_filament_params(cur_lane)

        if save_vars: self.afc.save_vars()
        if on_done is not None:
            on_done()

    def _apply_spool_data(self, cur_lane: AFCLane, SpoolID: Union[int, str],
                          result: Optional[dict], save_vars: bool,
                          on_done: Optional[Callable[[], None]] = None,
                          filament_id_edits: int = 0, lane_resets: int = 0,
                          lookup_generation: Optional[int] = None) -> None:
        """
        Applies a Spoolman spool lookup result to a lane: material, color,
        weight, temperatures, etc. Runs as the completion callback for
        set_spoolID()'s async fetch, once moonraker's response arrives.

        A different spool clears the lane's slicer filament id, which named the old
        spool's filament, unless `SET_FILAMENT_INFO FILAMENT_ID=` set one after the lookup
        was sent. A lookup sent before the lane's spool data was reset applies nothing.

        :param cur_lane:  AFC lane to assign the spool to
        :param SpoolID:   Spoolman spool ID that was queried
        :param result:    Spool data dict returned by moonraker, None on failure
        :param save_vars: Whether to save AFC vars after assigning
        :param on_done:   Called once this attempt to apply spool data is finished,
                          on every exit path (success, invalid weight, or error)
        :param filament_id_edits: The lane's filament id edit count when the lookup was sent
        :param lane_resets: The lane's spool data reset count when the lookup was sent
        :param lookup_generation: Generation used to reject stale lookup results
        """
        lane_was_reset = False
        lane_snapshot = None
        full_weight_snapshot = None
        try:
            try:
                if result is None:
                    raise ValueError(f"No spool data returned for SpoolID {SpoolID}")

                if self._lane_resets.get(cur_lane.name, 0) != lane_resets:
                    self.afc.logger.debug(f"Ignoring Spoolman data for SpoolID {SpoolID}, "
                                          f"{cur_lane.name} was reset after the lookup was sent")
                    lane_was_reset = True
                    return

                if (lookup_generation is not None
                    and self._spool_lookup_generation.get(cur_lane.name, 0) != lookup_generation):
                    self.afc.logger.debug(
                        f"Ignoring stale Spoolman data for SpoolID {SpoolID}, "
                        f"{cur_lane.name} has a newer spool lookup"
                    )
                    lane_was_reset = True
                    return

                # Validate and extract every value before changing the lane.
                try:
                    if not isinstance(result, dict):
                        raise ValueError("Spoolman response is not a dictionary")

                    filament = result.get("filament")
                    if not isinstance(filament, dict):
                        raise ValueError("Spoolman response has no valid filament dictionary")

                    vendor_result = filament.get("vendor")
                    if vendor_result is not None and not isinstance(vendor_result, dict):
                        raise ValueError("Spoolman filament vendor is not a dictionary")

                    material = self._get_filament_values(filament, "material")
                    extruder_temp = self._get_filament_values(filament, "settings_extruder_temp")
                    bed_temp = self._get_filament_values(filament, "settings_bed_temp")
                    filament_density = self._get_filament_values(filament, "density")
                    filament_diameter = self._get_filament_values(filament, "diameter")
                    empty_spool_weight = self._get_filament_values(
                        result, "spool_weight", default=190
                    )
                    remaining_weight = self._get_filament_values(result, "remaining_weight")
                    full_weight = self._get_filament_values(result, "initial_weight", default=1000)
                    filament_name = self._get_filament_values(filament, "name", default="")
                    spool_vendor = (
                        self._get_filament_values(vendor_result, "name", None)
                        if vendor_result else ""
                    )
                    filament_id = self._get_spoolman_extra(filament, "orca_filament_id")

                    multi_color_hex = self._get_filament_values(filament, "multi_color_hexes")
                    if multi_color_hex and not isinstance(multi_color_hex, str):
                        raise ValueError("Spoolman multi_color_hexes is not a string")
                    multi_color = multi_color_hex.split(",") if multi_color_hex else []
                    multi_color_direction = self._get_filament_values(
                        filament, "multi_color_direction"
                    )
                    color_hex = self._get_filament_values(filament, "color_hex")

                    if (
                        remaining_weight is not None
                        and not isinstance(remaining_weight, (int, float))
                    ):
                        raise ValueError("Spoolman remaining_weight is not numeric")
                except Exception:
                    # Do not save or otherwise process a partially understood response.
                    lane_was_reset = True
                    raise

                # The final ownership check must happen immediately before mutation.
                if (
                    cur_lane.spool_id not in (None, "")
                    and str(cur_lane.spool_id) == str(SpoolID)
                ):
                    pass
                elif any(
                    lane is not cur_lane
                    and lane.spool_id not in (None, "")
                    and str(lane.spool_id) == str(SpoolID)
                    for lane in self.afc.lanes.values()
                ):
                    self.afc.logger.error(
                        f"SpoolID {SpoolID} is already assigned to another lane; "
                        f"rejecting assignment to {cur_lane.name}"
                    )
                    lane_was_reset = True
                    return

                lane_snapshot = {
                    field: getattr(cur_lane, field)
                    for field in (
                        "filament_id",
                        "spool_id",
                        "auto_switch_triggered",
                        "material",
                        "extruder_temp",
                        "bed_temp",
                        "filament_density",
                        "filament_diameter",
                        "empty_spool_weight",
                        "weight",
                        "filament_name",
                        "spool_vendor",
                        "multi_color",
                        "color",
                        "color_mode",
                    )
                }
                full_weight_snapshot = (
                    cur_lane.espooler.espooler_values.full_weight
                )

                id_edited = self._filament_id_edits.get(cur_lane.name, 0) != filament_id_edits
                if (not id_edited
                    and cur_lane.spool_id not in (None, '')
                    and str(cur_lane.spool_id) != str(SpoolID)):
                    cur_lane.filament_id = ""

                cur_lane.spool_id = SpoolID
                cur_lane.auto_switch_triggered = False

                cur_lane.material           = material
                if not self.afc.ignore_spoolman_material_temps:
                    cur_lane.extruder_temp      = extruder_temp
                cur_lane.bed_temp           = bed_temp
                cur_lane.filament_density   = filament_density
                cur_lane.filament_diameter  = filament_diameter
                cur_lane.empty_spool_weight = empty_spool_weight
                cur_lane.weight             = remaining_weight
                cur_lane.espooler.espooler_values.full_weight = full_weight
                cur_lane.filament_name      = filament_name

                cur_lane.spool_vendor       = spool_vendor

                # The slicer filament id, when Spoolman stores one on the filament:
                # it names a product, so it lives on the filament, not the spool
                if (filament_id
                    and not id_edited):
                    cur_lane.filament_id = filament_id

                weight_check = self.disable_weight_check

                self.afc.logger.debug(f"Weight remaining for SpoolID {SpoolID}: {cur_lane.weight}")

                if not weight_check:
                    if (cur_lane.weight is None
                        or cur_lane.weight <= 0):
                        error_str = (f"Invalid weight for spoolID: {SpoolID}. "
                                    "Please check remaining weight before assigning.")
                        self.afc.error.AFC_error(error_str, False, gcmd="callback")
                        edited_filament_id = cur_lane.filament_id
                        # A newer lookup for the lane may still be pending and should apply
                        self.clear_values(cur_lane, cancel_lookups=False)
                        # A FILAMENT_ID set after the lookup was sent outlives the bad spool
                        if id_edited:
                            cur_lane.filament_id = edited_filament_id
                            cur_lane.send_lane_data()
                        return

                # A multi-color filament keeps every color; the lane's color is the first one.
                # Spoolman's multi_color_direction is 'longitudinal' (gradient) or 'coaxial'
                if multi_color_hex:
                    cur_lane.multi_color = multi_color
                    cur_lane.color = f"#{cur_lane.multi_color[0]}"
                    cur_lane.color_mode = (
                        "coaxial" if multi_color_direction == "coaxial" else "gradient"
                    )
                else:
                    # A filament without a color in Spoolman leaves the lane without one
                    cur_lane.color = f"#{color_hex}" if color_hex else ""
                    cur_lane.multi_color = []
                    cur_lane.color_mode = ""

                # Refresh LED only if filament is loaded — empty lanes keep their state color
                if (cur_lane.load_state
                    and cur_lane.unit in self.afc.units):
                        cur_lane.unit_obj.lane_loaded(cur_lane, force=True, gcmd="callback")

                cur_lane.send_lane_data()

            except Exception as e:
                if lane_snapshot is not None:
                    for field, value in lane_snapshot.items():
                        setattr(cur_lane, field, value)
                    cur_lane.espooler.espooler_values.full_weight = (
                        full_weight_snapshot
                    )
                    lane_was_reset = True

                self.afc.error.AFC_error(
                    f"Error when trying to get Spoolman data for ID:{SpoolID}, Error: {e}",
                    False, gcmd="callback")
        finally:
            if not lane_was_reset:
                self.set_snapmaker_filament_params(cur_lane)
                if save_vars:
                    self.afc.save_vars()
            # The completion callback still runs when a stale lookup is discarded.
            if on_done is not None:
                on_done()

    cmd_SET_RUNOUT_help = "Set runout lane"
    def cmd_SET_RUNOUT(self, gcmd: GCodeCommand) -> None:
        """
        This function handles setting the runout lane (infinite spool) for a specified lane. It retrieves the lane
        specified by the 'LANE' parameter and updates it's the lane to use if filament runs out by un-triggering prep sensor.

        Usage
        -----
        `SET_RUNOUT LANE=<lane> RUNOUT=<lane>`

        Example
        -----
        ```
        SET_RUNOUT LANE=lane1 RUNOUT=lane4
        ```
        """
        lane = gcmd.get('LANE', None)
        if lane is None:
            self.logger.info("No LANE Defined")
            return

        runout = gcmd.get('RUNOUT', 'NONE')
        is_none = runout.upper() == 'NONE'
        # Check to make sure runout does not equal lane
        if lane == runout:
            self.logger.error(f"Lane({lane}) and runout({runout}) cannot be the same")
            return
        # Check to make sure specified lane exists
        if lane not in self.afc.lanes:
            self.logger.error(f"Unknown lane: {lane}")
            return
        # Check to make sure specified runout lane exists as long as runout is not set as 'NONE'
        if (not is_none
            and runout not in self.afc.lanes):
            self.logger.error(f"Unknown runout lane: {runout}")
            return

        cur_lane = self.afc.lanes[lane]
        cur_lane.runout_lane = None if is_none else runout
        self.afc.save_vars()

    cmd_AFC_RESET_MAPPING_help = "Resets all lane mapping in AFC"
    def cmd_AFC_RESET_MAPPING(self, gcmd: GCodeCommand) -> None:
        """
        Resets all tool lane mapping to the order set up in the configuration. If multiple tool
        mapping is enabled, when reset is called and virtual tools have been added, the virtual
        tools will be removed since reset will always revert back to a 1 to 1 mapping.

        Optionally resets runout lanes unless RUNOUT=no is specified.

        Useful to put in your PRINT_END macro to reset mapping

        Usage
        -----
        `AFC_RESET_MAPPING [RUNOUT=yes|no]`

        Example
        -----
        ```
        AFC_RESET_MAPPING RUNOUT=no
        ```
        """
        # Resetting runout lanes to None
        runout_opt = gcmd.get('RUNOUT', 'yes').lower()
        self._reset_mapping(runout_opt)

    def _reset_mapping(self, runout_opt: str = 'no') -> None:
        """
        Resets all lane mapping back to a 1:1 T(n) assignment, renumbering lanes
        sequentially so adding or removing a unit doesn't leave gaps or stale
        high numbers behind.

        :param runout_opt: "no" leaves runout lanes untouched, anything else clears them
        """
        # Commands in use before the reset, used further down to spot leftovers
        previously_used_cmds = {
            cmd for lane in self.afc.lanes.values() for cmd in lane.map if cmd != "NONE"
        }
        # Gather manually assigned mappings and add to list
        manually_assigned = {cmd for lane in self.afc.lanes.values() for cmd in lane._map}
        # Fresh T0..T(n-1) sequence for auto lanes, skipping manually assigned numbers
        total_lanes = sum(len(unit.lanes) for unit in self.afc.units.values())
        # Generate enough candidates that reserved manual numbers cannot starve
        # the auto lanes
        auto_cmds = [f"T{i}" for i in range(total_lanes + len(manually_assigned))
                     if f"T{i}" not in manually_assigned][:total_lanes]
        for unit in self.afc.units.values():
            for lane in unit.lanes.values():
                lane.map = []
                # Reassigning manually assigned mapping to lane
                if lane._map:
                    map_cmd = lane._map[0]
                else:
                    map_cmd = auto_cmds.pop(0)

                # New commands not already registered need to be registered in klipper
                if map_cmd not in previously_used_cmds:
                    self.function.register_tool_macro(lane.name, map_cmd)

                self.afc.tool_cmds[map_cmd] = lane.name
                lane.current_map = map_cmd
                lane.map = [map_cmd]

        # Remove commands no longer assigned to a lane (virtual-tool extras, or
        # leftovers from a removed unit), popped before send_lane_data() below
        # so it sees them as gone rather than still owned by this lane.
        new_cmds = {lane.map[0] for unit in self.afc.units.values() for lane in unit.lanes.values()}
        stale_cmds = sorted(previously_used_cmds - new_cmds, key=natural_sort_key)
        if stale_cmds:
            self.logger.info(f"{', '.join(stale_cmds)} remain, removing these mappings")
            for cmd in stale_cmds:
                self.afc.tool_cmds.pop(cmd, None)
                self.gcode.register_command(cmd, None)

        # Run after every lane is reassigned so send_lane_data() sees the final mapping
        for unit in self.afc.units.values():
            for lane in unit.lanes.values():
                lane.send_lane_data()

        if runout_opt != 'no':
            for lane in self.afc.lanes.values():
                lane.runout_lane = None

        self.afc.save_vars()
        self.sync_extruder_map_table()
        self.logger.info("Tool mappings reset" + ("" if runout_opt == "no" else " and runout lanes reset"))

    cmd_SET_NEXT_SPOOL_ID_help = "Set the spool id to be loaded next into AFC"
    def cmd_SET_NEXT_SPOOL_ID(self, gcmd: GCodeCommand) -> None:
        """
        Sets the spool ID to be loaded next into the AFC.

        This can be used in a scanning macro to prepare the AFC for the next spool to be loaded.

        Omit the SPOOL_ID parameter to clear the next spool ID.

        Usage
        -----
        `SET_NEXT_SPOOL_ID SPOOL_ID=<spool_id>`

        Example
        -----
        ```
        SET_NEXT_SPOOL_ID SPOOL_ID=12345
        ```
        """
        SpoolID = gcmd.get('SPOOL_ID', '')
        previous_id = self.next_spool_id
        if SpoolID != '':
            try:
                self.next_spool_id = int(SpoolID)
            except ValueError:
                self.logger.error(f"Invalid spool ID: {SpoolID}")
                self.next_spool_id = None
        else:
            self.next_spool_id = None
        if previous_id:
            self.logger.info(f"Spool ID '{previous_id}' being overwritten for next load: '{self.next_spool_id}'")
        else:
            self.logger.info(f"Spool ID set for next load: '{self.next_spool_id}'")

def load_config(config: ConfigWrapper) -> AFCSpool:
    """
    Klipper config entry point for this module.

    :param config: Klipper config wrapper for this section
    """
    return AFCSpool(config)
