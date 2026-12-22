"""
Unit tests for extras/AFC_spool.py

Covers:
  - AFCSpool: initialization
  - cmd_SET_MAP: validates lane mapping
  - cmd_SET_COLOR / cmd_SET_MATERIAL / cmd_SET_WEIGHT: attribute updates
  - cmd_SET_SPOOL_ID: spoolman interaction
  - cmd_SET_RUNOUT: runout lane assignment
  - cmd_AFC_RESET_MAPPING: clears mappings
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch
import pytest

from extras.AFC_spool import (AFCSpool, MAX_UNATTENDED_MAPPING_CHANGES, load_config,
                              _format_color_hex)


# ── Module-level import guard ────────────────────────────────────────────────

class TestNaturalSortKeyImportGuard:
    def test_raises_configfile_error_when_import_fails(self):
        """Covers the module-level try/except around importing natural_sort_key
        from extras.AFC_utils: if that import fails, the module must re-raise
        as configfile.error rather than a raw ImportError.

        Loads a throwaway copy of the module under a separate name instead of
        reloading extras.AFC_spool in place: reload() mutates the canonical
        module's namespace, which would leave every `from extras.AFC_spool
        import AFCSpool` reference already captured elsewhere in this test
        suite pointing at a stale, pre-reload class.
        """
        import sys
        import importlib.util
        from configfile import error as ConfigFileError

        afc_utils = sys.modules["extras.AFC_utils"]
        real_natural_sort_key = afc_utils.natural_sort_key
        del afc_utils.natural_sort_key
        try:
            spec = importlib.util.spec_from_file_location(
                "extras.AFC_spool_import_guard_test",
                sys.modules["extras.AFC_spool"].__file__,
            )
            fresh_module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = fresh_module
            try:
                with pytest.raises(ConfigFileError):
                    spec.loader.exec_module(fresh_module)
            finally:
                del sys.modules[spec.name]
        finally:
            afc_utils.natural_sort_key = real_natural_sort_key


class TestAfcpromptImportGuard:
    def test_raises_configfile_error_when_import_fails(self):
        """Covers the module-level try/except around importing AFCprompt from
        extras.AFC_respond, mirroring TestNaturalSortKeyImportGuard above."""
        import sys
        import importlib.util
        from configfile import error as ConfigFileError

        afc_respond = sys.modules["extras.AFC_respond"]
        real_afc_prompt = afc_respond.AFCprompt
        del afc_respond.AFCprompt
        try:
            spec = importlib.util.spec_from_file_location(
                "extras.AFC_spool_import_guard_test_2",
                sys.modules["extras.AFC_spool"].__file__,
            )
            fresh_module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = fresh_module
            try:
                with pytest.raises(ConfigFileError):
                    spec.loader.exec_module(fresh_module)
            finally:
                del sys.modules[spec.name]
        finally:
            afc_respond.AFCprompt = real_afc_prompt


# ── _format_color_hex ─────────────────────────────────────────────────────────

class TestFormatColorHex:
    def test_strips_leading_hash(self):
        assert _format_color_hex("#ff0000") == "#FF0000"

    def test_adds_hash_when_missing(self):
        assert _format_color_hex("ff0000") == "#FF0000"

    def test_truncates_trailing_alpha_byte(self):
        assert _format_color_hex("ff0000ab") == "#FF0000"

    def test_uppercases_lowercase_hex(self):
        assert _format_color_hex("abcdef") == "#ABCDEF"


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_spool():
    """Build an AFCSpool instance through the real __init__."""
    from tests.conftest import MockAFC, MockConfig, MockPrinter, MockLogger, MockGcode

    afc = MockAFC()
    printer = MockPrinter(afc=afc)
    afc.logger = MockLogger()
    afc.gcode = MockGcode()
    afc.reactor = MagicMock()
    afc.spoolman = None
    afc.tool_cmds = {}
    afc.lanes = {}
    afc.units = {}

    config = MockConfig(name="AFC_Spool", printer=printer)
    spool = AFCSpool(config)

    spool.afc = afc
    spool.error = afc.error
    spool.reactor = afc.reactor
    spool.gcode = afc.gcode
    spool.logger = afc.logger
    spool.disable_weight_check = False
    spool.u1_outside_map_enable = False
    spool.enable_multiple_mapping = afc.enable_multiple_mapping
    spool.function = afc.function

    return spool


def _make_lane(name="lane1", extruder_name="extruder", extruder_index=0):
    lane = MagicMock()
    lane.name = name
    lane.map = []
    lane._map = []
    lane.current_map = None
    lane.color = ""
    lane.material = ""
    lane.weight = 0
    lane.spool_id = None
    lane.runout_lane = None
    lane.spool_vendor = ""
    lane.unit_obj = MagicMock()
    lane.hub_obj = MagicMock()
    lane.extruder_obj = MagicMock()
    lane.extruder_obj.name = extruder_name
    lane.lane_extruder_index = extruder_index
    return lane


def _make_gcmd(**kwargs):
    """Build a gcmd mock that returns values from kwargs.

    Backed by MockGCodeCommand, so a key with no default supplied by the
    caller under test (e.g. gcmd.get('LANE') with no second argument) raises
    gcmd.error(...) exactly like real Klipper -- it does not silently
    return None the way a lambda-based mock would.
    """
    from tests.conftest import MockGCodeCommand
    return MockGCodeCommand(params=kwargs)


# ── __init__ ─────────────────────────────────────────────────────────────────

class TestAFCSpoolInit:
    def _make_config(self):
        from tests.conftest import MockAFC, MockConfig, MockPrinter

        afc = MockAFC()
        printer = MockPrinter(afc=afc)
        config = MockConfig(name="AFC_Spool", printer=printer)
        return config, printer

    def test_stores_printer_from_config(self):
        config, printer = self._make_config()
        spool = AFCSpool(config)
        assert spool.printer is printer

    def test_sets_spoolman_remote_method(self):
        config, _ = self._make_config()
        spool = AFCSpool(config)
        assert spool.SPOOLMAN_REMOTE_METHOD == "spoolman_set_active_spool"

    def test_print_task_config_obj_starts_none(self):
        config, _ = self._make_config()
        spool = AFCSpool(config)
        assert spool.print_task_config_obj is None

    def test_next_spool_id_starts_none(self):
        config, _ = self._make_config()
        spool = AFCSpool(config)
        assert spool.next_spool_id is None

    def test_filament_id_edits_start_empty(self):
        config, _ = self._make_config()
        spool = AFCSpool(config)
        assert spool._filament_id_edits == {}

    def test_lane_resets_start_empty(self):
        config, _ = self._make_config()
        spool = AFCSpool(config)
        assert spool._lane_resets == {}

    def test_registers_klippy_connect_handler_to_handle_connect(self):
        config, printer = self._make_config()
        spool = AFCSpool(config)
        assert printer._event_handlers["klippy:connect"] == [spool.handle_connect]


# ── cmd_SET_MAP ────────────────────────────────────────────────────────────────

class TestSetMap:
    def test_set_map_assigns_lane_mapping(self):
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        lane1.map = ["T1"]
        lane1.current_map = "T1"
        lane2 = _make_lane("lane2")
        lane2.map = ["T0"]
        lane2.current_map = "T0"
        # T0 is currently mapped to lane2; we want to remap it to lane1
        spool.afc.tool_cmds = {"T0": "lane2"}
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
        gcmd = _make_gcmd(LANE="lane1", MAP="T0")
        spool.cmd_SET_MAP(gcmd)
        assert lane1.current_map == "T0"
        assert spool.afc.tool_cmds.get("T0") == "lane1"
        assert lane2.map == ["T1"]
        assert spool.afc.tool_cmds.get("T1") == "lane2"

    def test_set_map_invalid_lane_logs_error(self):
        spool = _make_spool()
        spool.afc.lanes = {}
        gcmd = _make_gcmd(LANE="nonexistent", MAP="T1")
        spool.cmd_SET_MAP(gcmd)
        assert spool.logger.messages == [("error", "Invalid map command: T1")]

    def test_no_lane_param_raises(self):
        """No default is passed to gcmd.get('LANE'), so a missing LANE
        parameter is expected to raise via Klipper's own required-parameter
        handling, not a hand-rolled None check."""
        spool = _make_spool()
        gcmd = _make_gcmd(MAP="T0")  # no LANE key
        with pytest.raises(Exception, match="missing LANE"):
            spool.cmd_SET_MAP(gcmd)

    def test_no_map_param_raises(self):
        """Same as above, for the MAP parameter."""
        spool = _make_spool()
        gcmd = _make_gcmd(LANE="lane1")  # no MAP key
        with pytest.raises(Exception, match="missing MAP"):
            spool.cmd_SET_MAP(gcmd)

    def test_map_already_assigned_to_lane_logs_info_and_returns(self):
        """MAP already resolves to the requested lane (sw_lane is cur_lane)
        -> logs info and returns without touching any state."""
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        lane1.map = ["T0"]
        lane1.current_map = "T0"
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tool_cmds = {"T0": "lane1"}
        gcmd = _make_gcmd(LANE="lane1", MAP="T0")
        spool.cmd_SET_MAP(gcmd)
        assert spool.logger.messages == [
            ("debug", "lane to switch is lane1"),
            ("info", "T0 is already mapped to lane1"),
        ]
        assert lane1.map == ["T0"]

    def test_single_mapping_swap_leaves_sw_lane_current_map_empty_when_map_empty(self):
        """sw_lane.map[0] if sw_lane.map else "" -- covers the falsy branch:
        cur_lane.map is empty, so after the swap sw_lane.map is also empty
        and current_map must fall back to ""."""
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        lane1.map = []
        lane1.current_map = ""
        lane2 = _make_lane("lane2")
        lane2.map = ["T0"]
        lane2.current_map = "T0"
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
        spool.afc.tool_cmds = {"T0": "lane2"}
        gcmd = _make_gcmd(LANE="lane1", MAP="T0")
        spool.cmd_SET_MAP(gcmd)
        assert lane2.map == []
        assert lane2.current_map == ""

    def test_single_mapping_swap_skips_none_placeholder_in_tool_cmds(self):
        """Covers the "NONE" continue branch in both tool_cmds rebuild loops
        for the enable_multiple_mapping=False path."""
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        lane1.map = ["NONE"]
        lane1.current_map = None
        lane2 = _make_lane("lane2")
        lane2.map = ["T0"]
        lane2.current_map = "T0"
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
        spool.afc.tool_cmds = {"T0": "lane2"}
        gcmd = _make_gcmd(LANE="lane1", MAP="T0")
        spool.cmd_SET_MAP(gcmd)
        assert "NONE" not in spool.afc.tool_cmds
        assert spool.afc.tool_cmds["T0"] == "lane1"

    def test_lane_not_in_lanes_with_valid_tool_cmd_logs_info(self):
        """MAP in tool_cmds, lane not in lanes → log info + return."""
        spool = _make_spool()
        spool.afc.tool_cmds = {"T0": "lane2"}
        spool.afc.lanes = {}  # lane1 not present
        gcmd = _make_gcmd(LANE="lane1", MAP="T0")
        spool.cmd_SET_MAP(gcmd)
        assert spool.logger.messages == [
            ("debug", "lane to switch is lane2"),
            ("info", "lane1 Unknown"),
        ]

    def test_switch_lane_missing_logs_info_and_returns(self):
        """tool_cmds points MAP at a lane name that isn't in afc.lanes (e.g.
        stale save data) -> logs info and returns without touching state."""
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        spool.afc.tool_cmds = {"T0": "ghost_lane"}
        spool.afc.lanes = {"lane1": lane1}
        gcmd = _make_gcmd(LANE="lane1", MAP="T0")
        spool.cmd_SET_MAP(gcmd)
        assert spool.logger.messages == [
            ("debug", "lane to switch is ghost_lane"),
            ("info", "ghost_lane is not found when swapping mapping."),
        ]
        # Nothing was mutated -- tool_cmds still points at the stale lane
        assert spool.afc.tool_cmds["T0"] == "ghost_lane"
        assert lane1.map == []

    def test_multiple_mapping_moves_single_map_cmd_between_lanes(self):
        """enable_multiple_mapping=True: MAP is popped out of sw_lane's list
        and appended to cur_lane's list, rather than swapping the full list
        (the enable_multiple_mapping=False behavior covered above)."""
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        lane1 = _make_lane("lane1")
        lane1.map = ["T2"]
        lane2 = _make_lane("lane2")
        lane2.map = ["T0", "T1"]
        lane2.current_map = "T1"
        spool.afc.tool_cmds = {"T0": "lane2", "T1": "lane2"}
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
        gcmd = _make_gcmd(LANE="lane1", MAP="T0")
        spool.cmd_SET_MAP(gcmd)
        # Only T0 moved -- T1 (sw_lane's other mapping) is untouched
        assert lane2.map == ["T1"]
        assert lane1.map == ["T2", "T0"]
        assert spool.afc.tool_cmds["T0"] == "lane1"

    def test_multiple_mapping_clears_sw_lane_current_map_when_it_matches(self):
        """sw_lane.current_map == map_cmd -> cleared, since the tool that was
        actively loaded on sw_lane is the one being moved away."""
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        lane1 = _make_lane("lane1")
        lane1.map = []
        lane2 = _make_lane("lane2")
        lane2.map = ["T0"]
        lane2.current_map = "T0"
        spool.afc.tool_cmds = {"T0": "lane2"}
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
        gcmd = _make_gcmd(LANE="lane1", MAP="T0")
        spool.cmd_SET_MAP(gcmd)
        assert lane2.current_map == ""

    def test_multiple_mapping_leaves_sw_lane_current_map_when_it_differs(self):
        """sw_lane.current_map != map_cmd -> left untouched (the tool being
        moved away wasn't the one actively loaded on sw_lane)."""
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        lane1 = _make_lane("lane1")
        lane1.map = []
        lane2 = _make_lane("lane2")
        lane2.map = ["T0", "T1"]
        lane2.current_map = "T1"
        spool.afc.tool_cmds = {"T0": "lane2", "T1": "lane2"}
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
        gcmd = _make_gcmd(LANE="lane1", MAP="T0")
        spool.cmd_SET_MAP(gcmd)
        assert lane2.current_map == "T1"

    def test_multiple_mapping_filters_none_placeholder_from_cur_lane(self):
        """cur_lane starting with the "NONE" placeholder must lose it once a
        real mapping is added, rather than keeping ["NONE", "T0"]."""
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        lane1 = _make_lane("lane1")
        lane1.map = ["NONE"]
        lane2 = _make_lane("lane2")
        lane2.map = ["T0"]
        lane2.current_map = "T0"
        spool.afc.tool_cmds = {"T0": "lane2"}
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
        gcmd = _make_gcmd(LANE="lane1", MAP="T0")
        spool.cmd_SET_MAP(gcmd)
        assert lane1.map == ["T0"]


# ── _set_map ──────────────────────────────────────────────────────────────────

class TestSetMapCore:
    """Direct coverage of _set_map, independent of the cmd_SET_MAP entry point, which is
    fully exercised above, and the extruder_map_table resync call site below."""

    def test_swaps_mapping_between_lanes(self):
        spool = _make_spool()
        spool.afc.snapmaker_printer = False
        lane1 = _make_lane("lane1")
        lane1.map = ["T1"]
        lane2 = _make_lane("lane2")
        lane2.map = ["T0"]
        lane2.current_map = "T0"
        spool.afc.tool_cmds = {"T0": "lane2"}
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
        spool._set_map(lane1, lane2, "T0")
        assert lane1.current_map == "T0"
        assert spool.afc.tool_cmds["T0"] == "lane1"
        assert lane2.map == ["T1"]

    def test_calls_sync_extruder_map_table(self):
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        lane1.map = ["T1"]
        lane2 = _make_lane("lane2")
        lane2.map = ["T0"]
        spool.afc.tool_cmds = {"T0": "lane2"}
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
        spool.sync_extruder_map_table = MagicMock()
        spool._set_map(lane1, lane2, "T0")
        spool.sync_extruder_map_table.assert_called_once()
        spool.afc.save_vars.assert_called_once_with()

    def test_sync_false_skips_save_vars_and_sync_extruder_map_table(self):
        """Independent coverage of the `sync` operand being False: a caller
        batching several calls (sync=False) must not pay for either write on
        every single call, only once when it syncs itself afterward."""
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        lane1.map = ["T1"]
        lane2 = _make_lane("lane2")
        lane2.map = ["T0"]
        spool.afc.tool_cmds = {"T0": "lane2"}
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
        spool.sync_extruder_map_table = MagicMock()
        spool._set_map(lane1, lane2, "T0", sync=False)
        spool.sync_extruder_map_table.assert_not_called()
        spool.afc.save_vars.assert_not_called()
        # The mapping itself still applies regardless of sync.
        assert spool.afc.tool_cmds["T0"] == "lane1"

    def test_sw_lane_none_in_multiple_mapping_mode_just_appends_to_cur_lane(self):
        """map_cmd had no previous owner (sw_lane=None): in multiple-mapping
        mode cur_lane simply gains it, with no lane to pull it off of."""
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        lane1 = _make_lane("lane1")
        lane1.map = ["T1"]
        spool.afc.tool_cmds = {}
        spool.afc.lanes = {"lane1": lane1}
        spool._set_map(lane1, None, "T0")
        assert lane1.map == ["T1", "T0"]
        assert spool.afc.tool_cmds == {"T1": "lane1", "T0": "lane1"}

    def test_sw_lane_none_in_single_mapping_mode_just_assigns_cur_lane(self):
        """Same as above for single-mapping mode: cur_lane is assigned
        map_cmd outright, with no sw_lane to hand its previous mapping to."""
        spool = _make_spool()
        spool.enable_multiple_mapping = False
        lane1 = _make_lane("lane1")
        lane1.map = ["T1"]
        lane1.current_map = "T1"
        spool.afc.tool_cmds = {}
        spool.afc.lanes = {"lane1": lane1}
        spool._set_map(lane1, None, "T0")
        assert lane1.map == ["T0"]
        assert lane1.current_map == "T0"
        assert spool.afc.tool_cmds == {"T0": "lane1"}

    def test_sw_lane_none_in_single_mapping_mode_purges_the_lane_old_stale_tool_cmd(self):
        """Same call as above, but cur_lane already had a real, consistent
        reverse mapping (tool_cmds["T1"] == "lane1") before being overwritten
        with no sw_lane to hand it to. T1's stale tool_cmds entry must be
        purged along with lane1.map losing it, or T1 would still resolve to
        lane1 even though lane1 no longer claims it."""
        spool = _make_spool()
        spool.enable_multiple_mapping = False
        lane1 = _make_lane("lane1")
        lane1.map = ["T1"]
        lane1.current_map = "T1"
        spool.afc.tool_cmds = {"T1": "lane1"}
        spool.afc.lanes = {"lane1": lane1}
        spool._set_map(lane1, None, "T0")
        assert lane1.map == ["T0"]
        assert lane1.current_map == "T0"
        assert spool.afc.tool_cmds == {"T0": "lane1"}

    def test_sw_lane_none_in_single_mapping_mode_does_not_purge_map_cmd_itself(self):
        """Independent coverage of the `m != map_cmd` operand: when cur_lane's old
        map already is map_cmd (a redundant re-assign), the purge loop must skip
        it rather than popping it. The final state is identical either way (the
        very next line re-adds it), so a tracking dict is used to prove the pop
        itself was actually skipped, not just that the end result happens to
        still be correct."""
        class _TrackingDict(dict):
            def __init__(self, *args):
                super().__init__(*args)
                self.popped = []

            def pop(self, key, default=None):
                self.popped.append(key)
                return super().pop(key, default)

        spool = _make_spool()
        spool.enable_multiple_mapping = False
        lane1 = _make_lane("lane1")
        lane1.map = ["T0"]
        lane1.current_map = "T0"
        tracking_tool_cmds = _TrackingDict({"T0": "lane1"})
        spool.afc.tool_cmds = tracking_tool_cmds
        spool.afc.lanes = {"lane1": lane1}
        spool._set_map(lane1, None, "T0")
        assert tracking_tool_cmds.popped == []
        assert lane1.map == ["T0"]
        assert spool.afc.tool_cmds == {"T0": "lane1"}

    def test_sw_lane_none_does_not_call_send_lane_data_on_a_nonexistent_lane(self):
        """Proves the sw_lane-is-None guard actually distinguishes the branch:
        if it were skipped, this would crash calling .send_lane_data() on
        None rather than simply not calling it."""
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        lane1 = _make_lane("lane1")
        lane1.map = []
        spool.afc.tool_cmds = {}
        spool.afc.lanes = {"lane1": lane1}
        spool._set_map(lane1, None, "T0")
        lane1.send_lane_data.assert_called_once()


# ── snapmaker_sync_cb ─────────────────────────────────────────────────────────

class TestSnapmakerSyncCb:
    def test_calls_sync_extruder_map_table_and_sync_toolhead_filament(self):
        spool = _make_spool()
        spool.sync_extruder_map_table = MagicMock()
        spool.sync_toolhead_filament = MagicMock()
        spool.snapmaker_sync_cb()
        spool.sync_extruder_map_table.assert_called_once_with()
        spool.sync_toolhead_filament.assert_called_once_with()

    def test_calls_sync_extruder_map_table_before_sync_toolhead_filament(self):
        spool = _make_spool()
        call_order: list = []
        spool.sync_extruder_map_table = MagicMock(
            side_effect=lambda: call_order.append("extruder_map_table"))
        spool.sync_toolhead_filament = MagicMock(
            side_effect=lambda: call_order.append("toolhead_filament"))
        spool.snapmaker_sync_cb()
        assert call_order == ["extruder_map_table", "toolhead_filament"]

    def test_pending_batch_is_cleared_and_dialog_closed(self):
        """A print stopping while a lane-mapping prompt batch is still pending
        must clear that state and close the dialog, or the next print's own
        resync stays blocked by resync_afc_mapping_from_extruder_map_table's
        own pending-batch guard forever."""
        spool = _make_spool()
        spool.sync_extruder_map_table = MagicMock()
        spool.sync_toolhead_filament = MagicMock()
        spool._pending_lane_mapping_prompts = {"T0": _make_lane("lane1")}
        spool._pending_lane_mapping_colors = {"T0": "#AABBCC"}
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            mock_prompt = mock_prompt_cls.return_value
            spool.snapmaker_sync_cb()
        mock_prompt_cls.assert_called_once_with(None, spool.logger)
        mock_prompt.p_end.assert_called_once()
        assert spool._pending_lane_mapping_prompts == {}
        assert spool._pending_lane_mapping_colors == {}
        spool.sync_extruder_map_table.assert_called_once_with()
        spool.sync_toolhead_filament.assert_called_once_with()

    def test_empty_pending_batch_does_not_touch_the_prompt(self):
        """Proves the guard actually distinguishes the branch: the normal,
        no-pending-batch case must not construct or close any dialog."""
        spool = _make_spool()
        spool.sync_extruder_map_table = MagicMock()
        spool.sync_toolhead_filament = MagicMock()
        spool._pending_lane_mapping_prompts = {}
        spool._pending_lane_mapping_colors = {}
        spool._pending_collision_changes = []
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            spool.snapmaker_sync_cb()
        mock_prompt_cls.assert_not_called()

    def test_pending_collision_changes_alone_is_cleared_and_dialog_closed(self):
        """Independent coverage of the `self._pending_collision_changes`
        operand: a single-mapping collision batch pending on its own, with no
        lane-mapping prompt batch, must also be cleared and its dialog
        closed."""
        spool = _make_spool()
        spool.sync_extruder_map_table = MagicMock()
        spool.sync_toolhead_filament = MagicMock()
        spool._pending_lane_mapping_prompts = {}
        changes = [("T0", _make_lane("lane1"), _make_lane("lane2"), 0, MagicMock(), None)]
        spool._pending_collision_changes = changes
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            mock_prompt = mock_prompt_cls.return_value
            spool.snapmaker_sync_cb()
        mock_prompt_cls.assert_called_once_with(None, spool.logger)
        mock_prompt.p_end.assert_called_once()
        assert spool._pending_collision_changes == []


# ── sync_toolhead_filament ────────────────────────────────────────────────────

class TestSyncToolheadFilament:
    def _make_extruder(self, lanes=None, lane_loaded=None, is_standalone=False, tc_lane=None):
        extruder = MagicMock()
        extruder.lanes = lanes if lanes is not None else {}
        extruder.lane_loaded = lane_loaded
        extruder.is_standalone.return_value = is_standalone
        extruder.tc_lane = tc_lane
        return extruder

    def test_loaded_lane_found_is_passed_directly(self):
        """Independent coverage of the `lane is None` operand: once a lane is
        found via extruder.lanes, is_standalone() must not even be consulted."""
        spool = _make_spool()
        spool.set_snapmaker_filament_params = MagicMock()
        lane1 = _make_lane("lane1")
        extruder = self._make_extruder(
            lanes={"lane1": lane1}, lane_loaded="lane1", is_standalone=True)
        spool.afc.tools = {"extruder": extruder}
        spool.sync_toolhead_filament()
        extruder.is_standalone.assert_not_called()
        spool.set_snapmaker_filament_params.assert_called_once_with(lane1)

    def test_lane_not_found_and_standalone_uses_tc_lane(self):
        """Independent coverage of the `extruder.is_standalone()` operand of
        `lane is None and extruder.is_standalone()`: with no lane resolved via
        extruder.lanes, a standalone extruder falls back to tc_lane."""
        spool = _make_spool()
        spool.set_snapmaker_filament_params = MagicMock()
        tc_lane = _make_lane("tc_lane1")
        extruder = self._make_extruder(
            lanes={}, lane_loaded="ghost", is_standalone=True, tc_lane=tc_lane)
        spool.afc.tools = {"extruder": extruder}
        spool.sync_toolhead_filament()
        spool.set_snapmaker_filament_params.assert_called_once_with(tc_lane)

    def test_lane_not_found_and_not_standalone_skips_extruder(self):
        """Independent coverage of the `extruder.is_standalone()` operand's
        falsy side: a non-standalone extruder with nothing resolved must not
        fall back to tc_lane, and with no lane resolved at all must not call
        set_snapmaker_filament_params."""
        spool = _make_spool()
        spool.set_snapmaker_filament_params = MagicMock()
        extruder = self._make_extruder(lanes={}, lane_loaded="ghost", is_standalone=False)
        spool.afc.tools = {"extruder": extruder}
        spool.sync_toolhead_filament()
        spool.set_snapmaker_filament_params.assert_not_called()

    def test_calls_once_per_extruder(self):
        spool = _make_spool()
        spool.set_snapmaker_filament_params = MagicMock()
        lane1 = _make_lane("lane1")
        lane2 = _make_lane("lane2")
        extruder0 = self._make_extruder(lanes={"lane1": lane1}, lane_loaded="lane1")
        extruder1 = self._make_extruder(lanes={"lane2": lane2}, lane_loaded="lane2")
        spool.afc.tools = {"extruder": extruder0, "extruder1": extruder1}
        spool.sync_toolhead_filament()
        assert spool.set_snapmaker_filament_params.call_count == 2
        spool.set_snapmaker_filament_params.assert_any_call(lane1)
        spool.set_snapmaker_filament_params.assert_any_call(lane2)

    def test_no_extruders_does_not_call_set_snapmaker_filament_params(self):
        spool = _make_spool()
        spool.set_snapmaker_filament_params = MagicMock()
        spool.afc.tools = {}
        spool.sync_toolhead_filament()
        spool.set_snapmaker_filament_params.assert_not_called()


# ── sync_extruder_map_table ──────────────────────────────────────────────────

class TestSyncExtruderMapTable:
    def _make(self):
        from tests.conftest import _make_print_task_config
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())

        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = {"extruder_map_table": [0, 0, 0, 0]}
        spool.print_task_config_obj.config_path = "fake_path"
        spool.printer = MagicMock()
        return spool

    def test_not_snapmaker_printer_does_nothing(self):
        spool = self._make()
        spool.afc.snapmaker_printer = False
        spool.sync_extruder_map_table()
        spool.printer.update_snapmaker_config_file.assert_not_called()

    def test_print_task_config_obj_none_does_nothing(self):
        spool = self._make()
        spool.print_task_config_obj = None
        spool.sync_extruder_map_table()
        spool.printer.update_snapmaker_config_file.assert_not_called()

    def test_updates_table_from_tool_cmds(self):
        spool = self._make()
        lane = _make_lane("lane1", extruder_index=2)
        spool.afc.lanes = {"lane1": lane}
        spool.afc.tool_cmds = {"T1": "lane1"}
        spool.sync_extruder_map_table()
        assert spool.print_task_config_obj.print_task_config["extruder_map_table"][1] == 2
        spool.printer.update_snapmaker_config_file.assert_called_once()

    def test_skips_non_integer_t_suffix(self):
        spool = self._make()
        lane = _make_lane("lane1", extruder_index=3)
        spool.afc.lanes = {"lane1": lane}
        spool.afc.tool_cmds = {"TX": "lane1"}
        spool.sync_extruder_map_table()
        assert spool.print_task_config_obj.print_task_config["extruder_map_table"] == [0, 0, 0, 0]

    def test_skips_logical_index_out_of_bounds(self):
        spool = self._make()
        lane = _make_lane("lane1", extruder_index=3)
        spool.afc.lanes = {"lane1": lane}
        spool.afc.tool_cmds = {"T99": "lane1"}
        spool.sync_extruder_map_table()
        assert spool.print_task_config_obj.print_task_config["extruder_map_table"] == [0, 0, 0, 0]

    def test_skips_lane_not_in_lanes(self):
        spool = self._make()
        spool.afc.lanes = {}
        spool.afc.tool_cmds = {"T0": "ghost"}
        spool.sync_extruder_map_table()
        assert spool.print_task_config_obj.print_task_config["extruder_map_table"] == [0, 0, 0, 0]

    def test_exception_logs_error_and_debug(self):
        spool = self._make()
        spool.afc.lanes = {"lane1": _make_lane("lane1")}
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.printer.update_snapmaker_config_file.side_effect = RuntimeError("boom")
        with patch("extras.AFC_spool.traceback.format_exc", return_value="fake traceback"):
            spool.sync_extruder_map_table()
        assert spool.logger.messages == [
            ("error",
             "Error when trying to update extruder_map_table for snapmaker print_task_config"),
            ("debug", "fake traceback"),
        ]


# ── _resolve_new_lane_for_remap ──────────────────────────────────────────────

class TestResolveNewLaneForRemap:
    def _make(self):
        spool = _make_spool()
        spool.afc.tools = {}
        return spool

    def test_no_target_extruder_index_already_matches_returns_none(self):
        spool = self._make()
        cur_lane = _make_lane("lane1", extruder_index=0)
        unresolved: list = []
        result = spool._resolve_new_lane_for_remap(cur_lane, 0, "T0", unresolved)
        assert result is None
        assert unresolved == []

    def test_no_target_extruder_index_mismatch_appends_unresolved(self):
        spool = self._make()
        cur_lane = _make_lane("lane1", extruder_index=1)
        unresolved: list = []
        result = spool._resolve_new_lane_for_remap(cur_lane, 0, "T0", unresolved)
        assert result is None
        assert unresolved == ["T0"]

    def test_standalone_index_already_matches_resolves_to_cur_lane_without_checking_tc_lane(self):
        """Even though nothing needs to change, cur_lane must still come back (not
        None) so the caller can register it for same-lane collision detection;
        tc_lane (None here) is never consulted for this already-correct case."""
        spool = self._make()
        cur_lane = _make_lane("lane1", extruder_index=0)
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = True
        target_extruder.tc_lane = None
        spool.afc.tools = {"extruder": target_extruder}
        unresolved: list = []
        result = spool._resolve_new_lane_for_remap(cur_lane, 0, "T0", unresolved)
        assert result == (cur_lane, target_extruder)
        assert unresolved == []

    def test_standalone_no_tc_lane_appends_unresolved(self):
        spool = self._make()
        cur_lane = _make_lane("lane1", extruder_index=1)
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = True
        target_extruder.tc_lane = None
        spool.afc.tools = {"extruder": target_extruder}
        unresolved: list = []
        result = spool._resolve_new_lane_for_remap(cur_lane, 0, "T0", unresolved)
        assert result is None
        assert unresolved == ["T0"]

    def test_standalone_tc_lane_not_prepped_or_loaded_appends_unresolved(self):
        spool = self._make()
        cur_lane = _make_lane("lane1", extruder_index=1)
        tc_lane = _make_lane("tc_lane", extruder_index=0)
        tc_lane.prep_state = False
        tc_lane.load_state = False
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = True
        target_extruder.tc_lane = tc_lane
        spool.afc.tools = {"extruder": target_extruder}
        unresolved: list = []
        result = spool._resolve_new_lane_for_remap(cur_lane, 0, "T0", unresolved)
        assert result is None
        assert unresolved == ["T0"]

    def test_standalone_tc_lane_prepped_resolves(self):
        spool = self._make()
        cur_lane = _make_lane("lane1", extruder_index=1)
        tc_lane = _make_lane("tc_lane", extruder_index=0)
        tc_lane.prep_state = True
        tc_lane.load_state = False
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = True
        target_extruder.tc_lane = tc_lane
        spool.afc.tools = {"extruder": target_extruder}
        unresolved: list = []
        result = spool._resolve_new_lane_for_remap(cur_lane, 0, "T0", unresolved)
        assert result == (tc_lane, target_extruder)
        assert unresolved == []

    def test_standalone_tc_lane_loaded_resolves(self):
        spool = self._make()
        cur_lane = _make_lane("lane1", extruder_index=1)
        tc_lane = _make_lane("tc_lane", extruder_index=0)
        tc_lane.prep_state = False
        tc_lane.load_state = True
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = True
        target_extruder.tc_lane = tc_lane
        spool.afc.tools = {"extruder": target_extruder}
        unresolved: list = []
        result = spool._resolve_new_lane_for_remap(cur_lane, 0, "T0", unresolved)
        assert result == (tc_lane, target_extruder)
        assert unresolved == []

    def test_shared_extruder_nothing_loaded_index_matches_resolves_to_cur_lane(self):
        """Nothing is currently loaded to disambiguate with, but cur_lane already
        sits on the right extruder: this is a normal, unchanged state at print
        start before anything is physically loaded, so it must resolve back to
        cur_lane -- not dropped out of used_commands entirely, and not treated
        as a change or a forced manual pick, since the caller's `new_lane is
        cur_lane` check skips it from `changes` either way."""
        spool = self._make()
        cur_lane = _make_lane("lane1", extruder_index=0)
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = False
        target_extruder.lane_loaded = None
        spool.afc.tools = {"extruder": target_extruder}
        unresolved: list = []
        result = spool._resolve_new_lane_for_remap(cur_lane, 0, "T0", unresolved)
        assert result == (cur_lane, target_extruder)
        assert unresolved == []

    def test_shared_extruder_nothing_loaded_index_mismatch_appends_unresolved(self):
        spool = self._make()
        cur_lane = _make_lane("lane1", extruder_index=1)
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = False
        target_extruder.lane_loaded = None
        spool.afc.tools = {"extruder": target_extruder}
        unresolved: list = []
        result = spool._resolve_new_lane_for_remap(cur_lane, 0, "T0", unresolved)
        assert result is None
        assert unresolved == ["T0"]

    def test_shared_extruder_loaded_lane_not_found_appends_unresolved(self):
        spool = self._make()
        cur_lane = _make_lane("lane1", extruder_index=1)
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = False
        target_extruder.lane_loaded = "ghost"
        spool.afc.lanes = {}
        spool.afc.tools = {"extruder": target_extruder}
        unresolved: list = []
        result = spool._resolve_new_lane_for_remap(cur_lane, 0, "T0", unresolved)
        assert result is None
        assert unresolved == ["T0"]

    def test_shared_extruder_resolves_via_currently_loaded_lane(self):
        spool = self._make()
        cur_lane = _make_lane("lane1", extruder_index=1)
        new_lane = _make_lane("lane2", extruder_index=0)
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = False
        target_extruder.lane_loaded = "lane2"
        spool.afc.lanes = {"lane2": new_lane}
        spool.afc.tools = {"extruder": target_extruder}
        unresolved: list = []
        result = spool._resolve_new_lane_for_remap(cur_lane, 0, "T0", unresolved)
        assert result == (new_lane, target_extruder)
        assert unresolved == []

    def test_resolved_new_lane_same_as_cur_lane_is_still_returned(self):
        """The caller, not this helper, decides whether a resolved lane matching
        cur_lane means no change is needed: resync_afc_mapping_from_extruder_map_table
        still needs this result to record it for single-mapping collision detection
        before skipping it."""
        spool = self._make()
        cur_lane = _make_lane("lane1", extruder_index=1)
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = False
        target_extruder.lane_loaded = "lane1"
        spool.afc.lanes = {"lane1": cur_lane}
        spool.afc.tools = {"extruder": target_extruder}
        unresolved: list = []
        result = spool._resolve_new_lane_for_remap(cur_lane, 0, "T0", unresolved)
        assert result == (cur_lane, target_extruder)
        assert unresolved == []

    def test_cur_lane_none_no_target_extruder_is_unresolved(self):
        """A never-before-mapped T(n) has nothing to match on, so
        index_already_matches is always False: unlike the real-cur_lane
        case, this must always land in unresolved when no target exists."""
        spool = self._make()
        unresolved: list = []
        result = spool._resolve_new_lane_for_remap(None, 0, "T0", unresolved)
        assert result is None
        assert unresolved == ["T0"]

    def test_cur_lane_none_standalone_resolves_via_tc_lane(self):
        """index_already_matches can't be True with no cur_lane to compare
        against, so this always falls through to the tc_lane path."""
        spool = self._make()
        tc_lane = _make_lane("tc_lane", extruder_index=0)
        tc_lane.prep_state = True
        tc_lane.load_state = False
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = True
        target_extruder.tc_lane = tc_lane
        spool.afc.tools = {"extruder": target_extruder}
        unresolved: list = []
        result = spool._resolve_new_lane_for_remap(None, 0, "T0", unresolved)
        assert result == (tc_lane, target_extruder)
        assert unresolved == []

    def test_cur_lane_none_shared_extruder_resolves_via_loaded_lane(self):
        """The shared-extruder path never looks at cur_lane at all, so None
        resolves the same way a real cur_lane would."""
        spool = self._make()
        new_lane = _make_lane("lane2", extruder_index=0)
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = False
        target_extruder.lane_loaded = "lane2"
        spool.afc.lanes = {"lane2": new_lane}
        spool.afc.tools = {"extruder": target_extruder}
        unresolved: list = []
        result = spool._resolve_new_lane_for_remap(None, 0, "T0", unresolved)
        assert result == (new_lane, target_extruder)
        assert unresolved == []


# ── resync_afc_mapping_from_extruder_map_table ───────────────────────────────

class TestResyncAfcMappingFromExtruderMapTable:
    def _make(self):
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.afc.run_script = MagicMock()
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = {"extruder_map_table": [0, 0, 0, 0]}
        # Nothing marked "used" by default: the main loop now walks every table slot
        # regardless of tool_cmds, so a test must opt a specific slot in itself rather
        # than relying on a blanket default that would sweep in unrelated slots too.
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [], "filament_used_mm": []}
        spool._set_map = MagicMock()
        spool.sync_extruder_map_table = MagicMock()
        return spool

    def test_not_snapmaker_printer_does_nothing(self):
        spool = self._make()
        spool.afc.snapmaker_printer = False
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        assert spool.logger.messages == []

    def test_print_task_config_obj_none_does_nothing(self):
        spool = self._make()
        spool.print_task_config_obj = None
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        assert spool.logger.messages == []

    def test_pending_lane_mapping_prompts_blocks_resync(self):
        """Independent coverage of the `self._pending_lane_mapping_prompts` guard
        operand: while a lane-pick dialog batch is still pending resolution, a
        second resync pass must be a no-op rather than racing it. Uses a real
        resolvable mismatch (the same fixture test_mismatch_without_pending_
        entry_calls_set_map uses without the pending entry) so this test would
        fail if the guard were removed, not just because nothing else in the
        fixture would have called _set_map anyway."""
        spool = self._make()
        self._make_mismatch(spool)
        spool._pending_lane_mapping_prompts = {"T0": spool.afc.lanes["lane1"]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_not_called()
        assert spool.logger.messages == []

    def test_mismatch_without_pending_entry_calls_set_map(self):
        """The other half of the proof above: the identical mismatch fixture,
        with no pending batch, must actually call _set_map."""
        spool = self._make()
        self._make_mismatch(spool)
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_called_once_with(
            spool.afc.lanes["lane_new"], spool.afc.lanes["lane1"], "T0", sync=False)

    def test_stale_tool_cmds_entry_beyond_table_is_never_visited(self):
        """A tool_cmds entry for a T(n) past the screen's own table length (e.g.
        a leftover virtual tool mapping) is never iterated at all now that the
        main loop walks the table's own indices instead of tool_cmds' keys."""
        spool = self._make()
        spool.afc.tool_cmds = {"T99": "lane1"}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_not_called()
        assert spool.logger.messages == []

    def test_skips_lane_not_in_lanes(self):
        spool = self._make()
        spool.afc.lanes = {}
        spool.afc.tool_cmds = {"T0": "ghost"}
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": [0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_not_called()
        assert spool.logger.messages == []

    def test_skips_when_index_matches_and_no_tool_object_exists(self):
        """No AFC tool object exists for this extruder at all (afc.tools is
        empty), so there's nothing to resolve a specific lane through. Since
        cur_lane's index already matches, this is treated as already correct
        rather than unresolved."""
        spool = self._make()
        lane1 = _make_lane("lane1", extruder_index=0)
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.print_task_config_obj.print_task_config["extruder_map_table"][0] = 0
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": [0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_not_called()
        assert spool.logger.messages == []

    def test_no_tool_object_and_index_mismatch_is_unresolved(self):
        """Independent coverage of the `index_already_matches` operand for the
        target_extruder-is-None branch: here the index does NOT already match,
        so with no tool object to resolve through, this must be unresolved."""
        spool = self._make()
        lane1 = _make_lane("lane1", extruder_index=0)
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tools = {}
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.print_task_config_obj.print_task_config["extruder_map_table"][0] = 1
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": [0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_called_once_with("CANCEL_PRINT", gcmd="callback")
        assert spool.logger.messages == [self._unresolved_t0_message()]

    def test_unit_attached_extruder_with_nothing_loaded_and_index_matches_is_skipped(self):
        """T0 on lane1, whose index already matches extruder1, but nothing is
        currently loaded there to disambiguate with: this is the normal state
        at print start before anything is physically loaded, so it must be
        left alone silently -- no warning, no cancel, no prompt."""
        spool = self._make()
        lane1 = _make_lane("lane1", extruder_index=1)
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = False
        target_extruder.lane_loaded = None
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tools = {"extruder1": target_extruder}
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.print_task_config_obj.print_task_config["extruder_map_table"][0] = 1
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": [0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_not_called()
        assert spool.logger.messages == []

    def test_multiple_lanes_on_same_extruder_resolves_via_currently_loaded_lane(self):
        """Regression test: lane2 and lane3 both feed extruder0. T2 already
        points at lane2, whose index matches the screen's target extruder, but
        lane3 is the one actually loaded there. An index match alone must not
        be trusted to skip for a unit-attached extruder: the currently loaded
        lane must still be resolved and compared."""
        spool = self._make()
        lane2 = _make_lane("lane2", extruder_index=0)
        lane3 = _make_lane("lane3", extruder_index=0)
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = False
        target_extruder.lane_loaded = "lane3"
        spool.afc.lanes = {"lane2": lane2, "lane3": lane3}
        spool.afc.tools = {"extruder": target_extruder}
        spool.afc.tool_cmds = {"T2": "lane2"}
        spool.print_task_config_obj.print_task_config["extruder_map_table"][2] = 0
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [0.0, 0.0, 1.0], "filament_used_mm": [0.0, 0.0, 0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_called_once_with(lane3, lane2, "T2", sync=False)
        assert spool.logger.messages == [(
            "warning",
            "The following mappings were changed from the printer's screen or slicer:\n"
            "T2 was lane2 (extruder 0), now lane3 (extruder 0).\n"
            "AFC's mapping has been updated to match."
        )]

    def _make_mismatch(self, spool):
        """Sets up T0 as a mismatch (lane1 -> extruder1 in AFC, but screen's table
        says extruder 0) that would resolve to a real new_lane if not filtered out."""
        lane1 = _make_lane("lane1", extruder_index=1)
        lane_new = _make_lane("lane_new", extruder_index=0)
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = False
        target_extruder.lane_loaded = "lane_new"
        spool.afc.lanes = {"lane1": lane1, "lane_new": lane_new}
        spool.afc.tools = {"extruder": target_extruder}
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.print_task_config_obj.print_task_config["extruder_map_table"][0] = 0
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": [0.0]}

    def test_skips_slot_not_marked_used_by_filament_used_g_or_mm(self):
        """SET_PRINT_TASK_PARAMETERS resets unused slots to the identity default;
        a slot this print doesn't use must not be treated as a real remap."""
        spool = self._make()
        self._make_mismatch(spool)
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [0.0], "filament_used_mm": [0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        assert spool.logger.messages == []

    def _mismatch_applied_message(self):
        """Expected warning for _make_mismatch's T0 lane1->lane_new change,
        shared by every used_g/used_mm variant that applies it."""
        return ("warning",
               "The following mappings were changed from the printer's screen or slicer:\n"
               "T0 was lane1 (extruder 1), now lane_new (extruder 0).\n"
               "AFC's mapping has been updated to match.")

    def test_applies_slot_marked_used_via_filament_used_g_alone(self):
        """Independent coverage of the `used_g` operand of `used_g or used_mm`:
        filament_used_mm is zero here, so only filament_used_g being above the
        threshold can mark this slot as used."""
        spool = self._make()
        self._make_mismatch(spool)
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": [0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_called_once()
        assert spool.logger.messages == [self._mismatch_applied_message()]

    def test_applies_slot_marked_used_via_filament_used_mm_alone(self):
        """Independent coverage of the `used_mm` operand: filament_used_g is zero
        here, so only filament_used_mm being above the threshold can mark this
        slot as used."""
        spool = self._make()
        self._make_mismatch(spool)
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [0.0], "filament_used_mm": [1.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_called_once()
        assert spool.logger.messages == [self._mismatch_applied_message()]

    def test_index_out_of_range_for_filament_used_g_still_applies_via_mm(self):
        """Independent coverage of the `logical_index < len(...)` bounds-check operand for
        filament_used_g: an empty filament_used_g list means the bounds check alone, not the
        threshold check, makes used_g False, but filament_used_mm still covers this index and
        marks the slot used."""
        spool = self._make()
        self._make_mismatch(spool)
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [], "filament_used_mm": [1.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_called_once()
        assert spool.logger.messages == [self._mismatch_applied_message()]

    def test_index_out_of_range_for_filament_used_mm_still_applies_via_g(self):
        """Independent coverage of the `logical_index < len(...)` bounds-check
        operand for filament_used_mm: an empty filament_used_mm list means the
        bounds check alone makes used_mm False, but filament_used_g still covers
        this index and marks the slot used."""
        spool = self._make()
        self._make_mismatch(spool)
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": []}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_called_once()
        assert spool.logger.messages == [self._mismatch_applied_message()]

    def test_index_out_of_range_for_both_is_skipped(self):
        spool = self._make()
        self._make_mismatch(spool)
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [], "filament_used_mm": []}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        # A regressed bounds check would index the empty lists directly, raise
        # IndexError, and get swallowed by the method's own except Exception --
        # still leaving _set_map uncalled above, so that alone can't tell a
        # clean skip apart from a crash. The valid skip logs nothing and
        # never cancels the print.
        spool.afc.run_script.assert_not_called()
        assert spool.logger.messages == []

    def test_missing_print_task_config_2_attribute_is_treated_as_unused(self):
        """getattr's default {} applies when print_task_config_obj doesn't expose
        print_task_config_2 at all, not just when the dict's keys are missing."""
        spool = self._make()
        self._make_mismatch(spool)

        class _NoConfig2:
            print_task_config = spool.print_task_config_obj.print_task_config

        spool.print_task_config_obj = _NoConfig2()
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_not_called()
        assert spool.logger.messages == []

    def test_target_extruder_not_found_cancels_print(self):
        """AFC has no lane-level signal besides what's currently loaded into the
        target extruder, so an unresolvable target (no AFC tool object at all for
        it) can't be guessed at: cancel rather than silently keep the stale map."""
        spool = self._make()
        lane1 = _make_lane("lane1", extruder_index=0)
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tools = {}
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.print_task_config_obj.print_task_config["extruder_map_table"][0] = 1
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": [0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_called_once_with("CANCEL_PRINT", gcmd="callback")
        assert spool.logger.messages == [(
            "error",
            "T0 mapping was changed from the printer's screen or slicer to an extruder with no "
            "lane currently loaded, so AFC can't tell which lane to use. Cancelling "
            "this print, please load the correct filament into that extruder, then "
            "restart the print from the printer's UI."
        )]

    def test_target_extruder_has_no_lane_loaded_cancels_print(self):
        """Independent coverage of the `target_extruder.lane_loaded is None` operand: the target
        extruder exists here, unlike the test above, but nothing is currently loaded into it,
        so AFC still can't tell which lane to use."""
        spool = self._make()
        lane1 = _make_lane("lane1", extruder_index=0)
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = False
        target_extruder.lane_loaded = None
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tools = {"extruder1": target_extruder}
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.print_task_config_obj.print_task_config["extruder_map_table"][0] = 1
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": [0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_called_once_with("CANCEL_PRINT", gcmd="callback")
        assert spool.logger.messages == [self._unresolved_t0_message()]

    def _unresolved_t0_message(self):
        """Expected error for a single unresolved T0 mapping, shared by every
        resolution path that leaves T0 unresolved."""
        return ("error",
               "T0 mapping was changed from the printer's screen or slicer to an extruder with no "
               "lane currently loaded, so AFC can't tell which lane to use. Cancelling "
               "this print, please load the correct filament into that extruder, then "
               "restart the print from the printer's UI.")

    def test_loaded_lane_not_found_cancels_print(self):
        spool = self._make()
        lane1 = _make_lane("lane1", extruder_index=0)
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = False
        target_extruder.lane_loaded = "ghost"
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tools = {"extruder1": target_extruder}
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.print_task_config_obj.print_task_config["extruder_map_table"][0] = 1
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": [0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_called_once_with("CANCEL_PRINT", gcmd="callback")
        assert spool.logger.messages == [self._unresolved_t0_message()]

    def test_standalone_extruder_with_no_tc_lane_cancels_print(self):
        """Standalone extruders have exactly one lane hardwired to them (no
        ambiguity), but that lane object itself must still exist."""
        spool = self._make()
        lane1 = _make_lane("lane1", extruder_index=0)
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = True
        target_extruder.tc_lane = None
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tools = {"extruder1": target_extruder}
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.print_task_config_obj.print_task_config["extruder_map_table"][0] = 1
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": [0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_called_once_with("CANCEL_PRINT", gcmd="callback")
        assert spool.logger.messages == [self._unresolved_t0_message()]

    def test_standalone_extruder_not_prepped_or_loaded_cancels_print(self):
        """Independent coverage of the `not (prep_state or load_state)` operand:
        the tc_lane exists here, but neither prep_state nor load_state is set, so
        AFC still can't trust it as the intended lane."""
        spool = self._make()
        lane1 = _make_lane("lane1", extruder_index=0)
        tc_lane = _make_lane("tc_lane1", extruder_index=1)
        tc_lane.prep_state = False
        tc_lane.load_state = False
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = True
        target_extruder.tc_lane = tc_lane
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tools = {"extruder1": target_extruder}
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.print_task_config_obj.print_task_config["extruder_map_table"][0] = 1
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": [0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_called_once_with("CANCEL_PRINT", gcmd="callback")
        assert spool.logger.messages == [self._unresolved_t0_message()]

    def test_standalone_extruder_already_on_right_extruder_is_skipped(self):
        """Index already matches for a standalone extruder, so it's trusted
        outright: this must not even look at tc_lane's prep_state/load_state."""
        spool = self._make()
        lane1 = _make_lane("lane1", extruder_index=1)
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = True
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tools = {"extruder1": target_extruder}
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.print_task_config_obj.print_task_config["extruder_map_table"][0] = 1
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": [0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_not_called()
        assert spool.logger.messages == []

    def test_standalone_extruder_prepped_applies_remap(self):
        """Independent coverage of the `prep_state` operand of
        `prep_state or load_state`: load_state is False here, so prep_state alone
        must be what lets this resolve and apply."""
        spool = self._make()
        lane1 = _make_lane("lane1", extruder_index=0)
        tc_lane = _make_lane("tc_lane1", extruder_index=1)
        tc_lane.prep_state = True
        tc_lane.load_state = False
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = True
        target_extruder.tc_lane = tc_lane
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tools = {"extruder1": target_extruder}
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.print_task_config_obj.print_task_config["extruder_map_table"][0] = 1
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": [0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool.afc.run_script.assert_not_called()
        spool._set_map.assert_called_once_with(tc_lane, lane1, "T0", sync=False)
        assert spool.logger.messages == [(
            "warning",
            "The following mappings were changed from the printer's screen or slicer:\n"
            "T0 was lane1 (extruder 0), now tc_lane1 (extruder 1).\n"
            "AFC's mapping has been updated to match."
        )]

    def test_standalone_extruder_loaded_applies_remap(self):
        """Independent coverage of the `load_state` operand: prep_state is False
        here, so load_state alone must be what lets this resolve and apply."""
        spool = self._make()
        lane1 = _make_lane("lane1", extruder_index=0)
        tc_lane = _make_lane("tc_lane1", extruder_index=1)
        tc_lane.prep_state = False
        tc_lane.load_state = True
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = True
        target_extruder.tc_lane = tc_lane
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tools = {"extruder1": target_extruder}
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.print_task_config_obj.print_task_config["extruder_map_table"][0] = 1
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": [0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool.afc.run_script.assert_not_called()
        spool._set_map.assert_called_once_with(tc_lane, lane1, "T0", sync=False)
        assert spool.logger.messages == [(
            "warning",
            "The following mappings were changed from the printer's screen or slicer:\n"
            "T0 was lane1 (extruder 0), now tc_lane1 (extruder 1).\n"
            "AFC's mapping has been updated to match."
        )]

    def test_standalone_extruder_resolving_to_same_lane_is_skipped(self):
        spool = self._make()
        lane1 = _make_lane("lane1", extruder_index=0)
        lane1.prep_state = True
        lane1.load_state = False
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = True
        target_extruder.tc_lane = lane1
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tools = {"extruder1": target_extruder}
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.print_task_config_obj.print_task_config["extruder_map_table"][0] = 1
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": [0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_not_called()
        assert spool.logger.messages == []

    def test_multiple_unresolved_mappings_are_all_named_in_the_warning(self):
        spool = self._make()
        lane0 = _make_lane("lane0", extruder_index=0)
        lane1 = _make_lane("lane1", extruder_index=1)
        target_extruder0 = MagicMock()
        target_extruder0.is_standalone.return_value = False
        target_extruder0.lane_loaded = None
        target_extruder1 = MagicMock()
        target_extruder1.is_standalone.return_value = False
        target_extruder1.lane_loaded = None
        spool.afc.lanes = {"lane0": lane0, "lane1": lane1}
        spool.afc.tools = {"extruder2": target_extruder0, "extruder3": target_extruder1}
        spool.afc.tool_cmds = {"T0": "lane0", "T1": "lane1"}
        spool.print_task_config_obj.print_task_config["extruder_map_table"] = [2, 3, 0, 0]
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0, 1.0], "filament_used_mm": [0.0, 0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        assert spool.logger.messages == [(
            "error",
            "T0, T1 mapping was changed from the printer's screen or slicer to an extruder with "
            "no lane currently loaded, so AFC can't tell which lane to use. Cancelling "
            "this print, please load the correct filament into that extruder, then "
            "restart the print from the printer's UI."
        )]

    def test_unresolved_mapping_takes_priority_over_max_changes_check(self):
        """When both an unresolved mapping and more than MAX_UNATTENDED_MAPPING_CHANGES
        resolved changes are present, the unresolved one is reported: it's the one
        that can never be safely adopted, unlike the resolved changes."""
        spool = self._make()
        count = MAX_UNATTENDED_MAPPING_CHANGES + 1
        self._make_many_changes(spool, count)
        unresolved_lane = _make_lane("unresolved_lane", extruder_index=99)
        spool.afc.lanes["unresolved_lane"] = unresolved_lane
        spool.afc.tool_cmds[f"T{count}"] = "unresolved_lane"
        spool.print_task_config_obj.print_task_config["extruder_map_table"].append(50)
        spool.print_task_config_obj.print_task_config_2["filament_used_g"].append(1.0)
        spool.print_task_config_obj.print_task_config_2["filament_used_mm"].append(0.0)
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        assert spool.logger.messages == [(
            "error",
            f"T{count} mapping was changed from the printer's screen or slicer to an extruder "
            "with no lane currently loaded, so AFC can't tell which lane to use. "
            "Cancelling this print, please load the correct filament into that "
            "extruder, then restart the print from the printer's UI."
        )]

    def test_skips_when_new_lane_is_cur_lane(self):
        """Defensive guard: if the resolved new_lane is the same object as
        cur_lane despite the index mismatch, no swap is attempted."""
        spool = self._make()
        lane1 = _make_lane("lane1", extruder_index=0)
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = False
        target_extruder.lane_loaded = "lane1"
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tools = {"extruder1": target_extruder}
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.print_task_config_obj.print_task_config["extruder_map_table"][0] = 1
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        assert spool.logger.messages == []

    def test_calls_set_map_with_new_lane_when_extruder_0(self):
        spool = self._make()
        lane1 = _make_lane("lane1", extruder_index=1)
        lane_new = _make_lane("lane_new", extruder_index=0)
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = False
        target_extruder.lane_loaded = "lane_new"
        spool.afc.lanes = {"lane1": lane1, "lane_new": lane_new}
        spool.afc.tools = {"extruder": target_extruder}
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.print_task_config_obj.print_task_config["extruder_map_table"][0] = 0
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": [0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_called_once_with(lane_new, lane1, "T0", sync=False)
        assert spool.logger.messages == [(
            "warning",
            "The following mappings were changed from the printer's screen or slicer:\n"
            "T0 was lane1 (extruder 1), now lane_new (extruder 0).\n"
            "AFC's mapping has been updated to match."
        )]

    def test_calls_set_map_with_new_lane_when_extruder_nonzero(self):
        spool = self._make()
        lane1 = _make_lane("lane1", extruder_index=0)
        lane_new = _make_lane("lane_new", extruder_index=2)
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = False
        target_extruder.lane_loaded = "lane_new"
        spool.afc.lanes = {"lane1": lane1, "lane_new": lane_new}
        spool.afc.tools = {"extruder2": target_extruder}
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.print_task_config_obj.print_task_config["extruder_map_table"][0] = 2
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": [0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_called_once_with(lane_new, lane1, "T0", sync=False)
        assert spool.logger.messages == [(
            "warning",
            "The following mappings were changed from the printer's screen or slicer:\n"
            "T0 was lane1 (extruder 0), now lane_new (extruder 2).\n"
            "AFC's mapping has been updated to match."
        )]

    def test_logs_warning_message_describing_the_change(self):
        spool = self._make()
        lane1 = _make_lane("lane1", extruder_index=0)
        lane_new = _make_lane("lane_new", extruder_index=2)
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = False
        target_extruder.lane_loaded = "lane_new"
        spool.afc.lanes = {"lane1": lane1, "lane_new": lane_new}
        spool.afc.tools = {"extruder2": target_extruder}
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.print_task_config_obj.print_task_config["extruder_map_table"][0] = 2
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": [0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        assert spool.logger.messages == [(
            "warning",
            "The following mappings were changed from the printer's screen or slicer:\n"
            "T0 was lane1 (extruder 0), now lane_new (extruder 2).\n"
            "AFC's mapping has been updated to match."
        )]
        spool.sync_extruder_map_table.assert_called_once_with()

    def test_logs_one_warning_listing_all_changes_when_multiple_apply(self):
        spool = self._make()
        self._make_many_changes(spool, 2)
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        assert spool.logger.messages == [(
            "warning",
            "The following mappings were changed from the printer's screen or slicer:\n"
            "T0 was lane0 (extruder 1), now lane_new0 (extruder 0).\n"
            "T1 was lane1 (extruder 2), now lane_new1 (extruder 1).\n"
            "AFC's mapping has been updated to match."
        )]
        # One config write for both adopted changes, not one per _set_map call.
        spool.sync_extruder_map_table.assert_called_once_with()

    def test_no_warning_logged_when_there_are_no_changes_to_apply(self):
        spool = self._make()
        spool.afc.tool_cmds = {}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        spool.sync_extruder_map_table.assert_not_called()
        assert spool.logger.messages == []

    def test_exception_logs_error_and_debug(self):
        spool = self._make()
        spool.afc.lanes = MagicMock()
        spool.afc.lanes.get.side_effect = RuntimeError("boom")
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": [0.0]}
        with patch("extras.AFC_spool.traceback.format_exc", return_value="fake traceback"):
            spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        assert spool.logger.messages == [
            ("error",
             "Error when trying to resync AFC mapping from snapmaker print_task_config"),
            ("debug", "fake traceback"),
        ]

    def _make_many_changes(self, spool, count):
        """Build `count` independent T(n) mismatches, each resolving to a distinct
        new_lane, so every one of them lands in `changes`."""
        extruder_map_table = [0] * count
        lanes = {}
        tools = {}
        tool_cmds = {}
        for i in range(count):
            cur_lane = _make_lane(f"lane{i}", extruder_index=i + 1)
            new_lane = _make_lane(f"lane_new{i}", extruder_index=0)
            lanes[cur_lane.name] = cur_lane
            lanes[new_lane.name] = new_lane
            th_name = "extruder" if i == 0 else f"extruder{i}"
            target_extruder = MagicMock()
            target_extruder.is_standalone.return_value = False
            target_extruder.lane_loaded = new_lane.name
            tools[th_name] = target_extruder
            tool_cmds[f"T{i}"] = cur_lane.name
            extruder_map_table[i] = i
        spool.print_task_config_obj.print_task_config = {"extruder_map_table": extruder_map_table}
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0] * count, "filament_used_mm": [0.0] * count}
        spool.afc.lanes = lanes
        spool.afc.tools = tools
        spool.afc.tool_cmds = tool_cmds

    def test_more_than_max_changes_warns_and_cancels_print_without_applying(self):
        """count is a literal, independent of MAX_UNATTENDED_MAPPING_CHANGES, so a mistaken
        change to that constant can't silently move this test's boundary along with it."""
        spool = self._make()
        count = 5
        self._make_many_changes(spool, count)
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_called_once_with("CANCEL_PRINT", gcmd="callback")
        assert spool.logger.messages == [(
            "error",
            f"{count} T(n) mappings were changed from the printer's screen or slicer, more than "
            f"the {MAX_UNATTENDED_MAPPING_CHANGES} AFC will adopt automatically. "
            "Cancelling this print, please restart it from the printer's web UI so the "
            "new mapping is picked up correctly, or uncomment u1_outside_map_enable line in "
            "AFC.cfg and restart Klipper to get a popup for picking each mapping instead."
        )]

    def test_expected_color_set_when_screen_extruder_index_in_range(self):
        """Independent coverage of the inline `... if screen_extruder_index <
        len(filament_color_rgba) else None` ternary's truthy side."""
        spool = self._make()
        spool.u1_outside_map_enable = True
        spool._prompt_for_lane_mapping = MagicMock()
        count = MAX_UNATTENDED_MAPPING_CHANGES + 1
        self._make_many_changes(spool, count)
        spool.print_task_config_obj.print_task_config["filament_color_rgba"] = (
            ["aabbccdd"] * count)
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        changes = spool._prompt_for_lane_mapping.call_args.args[0]
        assert all(change[5] == "#AABBCC" for change in changes)

    def test_expected_color_reads_by_physical_slot_not_logical_index(self):
        """T4 (logical index 4) is mapped to physical extruder 1, with each
        physical slot given a distinct color. T4 must get slot 1's color, not
        slot 0's (the default-ish first entry) and not None (what a buggy
        logical-index-4 lookup would get, since filament_color_rgba only has
        4 entries)."""
        spool = self._make()
        spool.u1_outside_map_enable = True
        spool._prompt_for_lane_mapping = MagicMock()
        count = MAX_UNATTENDED_MAPPING_CHANGES + 1
        self._make_many_changes(spool, count)
        spool.print_task_config_obj.print_task_config["extruder_map_table"][4] = 1
        spool.print_task_config_obj.print_task_config["filament_color_rgba"] = (
            ["aabbcc00", "11223300", "44556600", "77889900"])
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        changes = spool._prompt_for_lane_mapping.call_args.args[0]
        t4_change = next(change for change in changes if change[0] == "T4")
        assert t4_change[4].lane_loaded == "lane_new1"
        assert t4_change[5] == "#112233"
        assert spool.logger.messages == [(
            "warning",
            f"{count} T(n) mappings were changed from the printer's screen or slicer, more than "
            f"the {MAX_UNATTENDED_MAPPING_CHANGES} AFC will adopt automatically. Pausing so "
            "every used T(n) macro can be confirmed or reassigned via a popup prompt."
        )]

    def test_expected_color_none_when_screen_extruder_index_out_of_range(self):
        """Independent coverage of the ternary's falsy side: no filament_color_rgba
        entry exists for this screen_extruder_index."""
        spool = self._make()
        spool.u1_outside_map_enable = True
        spool._prompt_for_lane_mapping = MagicMock()
        count = MAX_UNATTENDED_MAPPING_CHANGES + 1
        self._make_many_changes(spool, count)
        spool.print_task_config_obj.print_task_config["filament_color_rgba"] = []
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        changes = spool._prompt_for_lane_mapping.call_args.args[0]
        assert all(change[5] is None for change in changes)

    def test_more_than_max_changes_with_prompt_enabled_pauses_and_prompts(self):
        """Independent coverage of the `u1_outside_map_enable` branch: with it
        set, an oversized change set pauses for a per-T(n) lane pick instead of
        cancelling the print."""
        spool = self._make()
        spool.u1_outside_map_enable = True
        spool._prompt_for_lane_mapping = MagicMock()
        count = MAX_UNATTENDED_MAPPING_CHANGES + 1
        self._make_many_changes(spool, count)
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_not_called()
        changes = spool._prompt_for_lane_mapping.call_args.args[0]
        spool._prompt_for_lane_mapping.assert_called_once_with(changes, "callback", 10)
        assert len(changes) == count
        assert spool.logger.messages == [(
            "warning",
            f"{count} T(n) mappings were changed from the printer's screen or slicer, more than "
            f"the {MAX_UNATTENDED_MAPPING_CHANGES} AFC will adopt automatically. Pausing so "
            "every used T(n) macro can be confirmed or reassigned via a popup prompt."
        )]

    def test_not_enough_lanes_fires_with_a_real_change_present(self):
        """Independent coverage of the `not_enough_lanes` operand on its own,
        separate from the `len(changes) > MAX_UNATTENDED_MAPPING_CHANGES`
        operand: only 1 change here, well under the max, but single-mapping
        mode has zero AND-eligible (prepped and loaded) lanes for 2 used
        T(n), so this must still pause and prompt rather than silently
        applying the one real change."""
        spool = self._make()
        spool.u1_outside_map_enable = True
        spool._prompt_for_lane_mapping = MagicMock()

        lane0 = _make_lane("lane0", extruder_index=0)
        lane0.load_state = False
        standalone_extruder = MagicMock()
        standalone_extruder.is_standalone.return_value = True
        standalone_extruder.tc_lane = lane0

        lane1_old = _make_lane("lane1_old", extruder_index=5)
        lane1_old.load_state = False
        lane1_new = _make_lane("lane1_new", extruder_index=1)
        lane1_new.load_state = False
        shared_extruder = MagicMock()
        shared_extruder.is_standalone.return_value = False
        shared_extruder.lane_loaded = "lane1_new"

        spool.afc.lanes = {"lane0": lane0, "lane1_old": lane1_old, "lane1_new": lane1_new}
        spool.afc.tools = {"extruder": standalone_extruder, "extruder1": shared_extruder}
        spool.afc.tool_cmds = {"T0": "lane0", "T1": "lane1_old"}
        spool.print_task_config_obj.print_task_config["extruder_map_table"][0] = 0
        spool.print_task_config_obj.print_task_config["extruder_map_table"][1] = 1
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0, 1.0], "filament_used_mm": [0.0, 0.0]}

        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")

        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_not_called()
        used_commands = spool._prompt_for_lane_mapping.call_args.args[0]
        assert {entry[0] for entry in used_commands} == {"T0", "T1"}
        spool._prompt_for_lane_mapping.assert_called_once_with(used_commands, "callback", 0)
        assert spool.logger.messages == [(
            "warning",
            "2 T(n) macros are used by this print, but only 0 loaded lanes are available: "
            "single-mapping mode doesn't have enough lanes to cover all of them. Pausing so "
            "every used T(n) macro can be confirmed or reassigned via a popup prompt."
        )]

    def test_oversized_prompt_batch_includes_unchanged_used_tools_too(self):
        """Regression test: once the oversized-batch prompt triggers, every
        used T(n) must be forced through it, not just the ones that already
        changed from the screen. T{count}'s screen index already matches its
        own lane's extruder (a standalone match, so it resolves to itself,
        unchanged) but must still appear in what's passed to
        _prompt_for_lane_mapping."""
        spool = self._make()
        spool.u1_outside_map_enable = True
        spool._prompt_for_lane_mapping = MagicMock()
        count = MAX_UNATTENDED_MAPPING_CHANGES + 1
        self._make_many_changes(spool, count)

        unchanged_lane = _make_lane("lane_unchanged", extruder_index=5)
        unchanged_extruder = MagicMock()
        unchanged_extruder.is_standalone.return_value = True
        spool.afc.lanes["lane_unchanged"] = unchanged_lane
        spool.afc.tools["extruder5"] = unchanged_extruder
        spool.afc.tool_cmds[f"T{count}"] = "lane_unchanged"
        spool.print_task_config_obj.print_task_config["extruder_map_table"].append(5)
        spool.print_task_config_obj.print_task_config_2["filament_used_g"].append(1.0)
        spool.print_task_config_obj.print_task_config_2["filament_used_mm"].append(0.0)

        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")

        used_commands = spool._prompt_for_lane_mapping.call_args.args[0]
        assert {cmd[0] for cmd in used_commands} == (
            {f"T{i}" for i in range(count)} | {f"T{count}"})
        unchanged_entry = next(cmd for cmd in used_commands if cmd[0] == f"T{count}")
        assert unchanged_entry[1] is unchanged_lane
        assert unchanged_entry[2] is unchanged_lane
        assert spool.logger.messages == [(
            "warning",
            f"{count} T(n) mappings were changed from the printer's screen or slicer, more "
            f"than the {MAX_UNATTENDED_MAPPING_CHANGES} AFC will adopt automatically. Pausing "
            "so every used T(n) macro can be confirmed or reassigned via a popup prompt."
        )]

    def test_oversized_prompt_batch_includes_an_empty_shared_extruder_match_too(self):
        """Regression test: T{count} is on a shared extruder whose index already
        matches its lane, but nothing is currently loaded there to disambiguate
        with -- the normal state at print start. _resolve_new_lane_for_remap
        resolves this back to its own cur_lane rather than dropping it, so once
        the oversized-batch prompt triggers from the other tools, T{count} must
        still be forced through it rather than silently skipped."""
        spool = self._make()
        spool.u1_outside_map_enable = True
        spool._prompt_for_lane_mapping = MagicMock()
        count = MAX_UNATTENDED_MAPPING_CHANGES + 1
        self._make_many_changes(spool, count)

        empty_shared_lane = _make_lane("lane_empty_shared", extruder_index=5)
        empty_shared_extruder = MagicMock()
        empty_shared_extruder.is_standalone.return_value = False
        empty_shared_extruder.lane_loaded = None
        spool.afc.lanes["lane_empty_shared"] = empty_shared_lane
        spool.afc.tools["extruder5"] = empty_shared_extruder
        spool.afc.tool_cmds[f"T{count}"] = "lane_empty_shared"
        spool.print_task_config_obj.print_task_config["extruder_map_table"].append(5)
        spool.print_task_config_obj.print_task_config_2["filament_used_g"].append(1.0)
        spool.print_task_config_obj.print_task_config_2["filament_used_mm"].append(0.0)

        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")

        used_commands = spool._prompt_for_lane_mapping.call_args.args[0]
        assert {cmd[0] for cmd in used_commands} == (
            {f"T{i}" for i in range(count)} | {f"T{count}"})
        unchanged_entry = next(cmd for cmd in used_commands if cmd[0] == f"T{count}")
        assert unchanged_entry[1] is empty_shared_lane
        assert unchanged_entry[2] is empty_shared_lane
        assert spool.logger.messages == [(
            "warning",
            f"{count} T(n) mappings were changed from the printer's screen or slicer, more "
            f"than the {MAX_UNATTENDED_MAPPING_CHANGES} AFC will adopt automatically. Pausing "
            "so every used T(n) macro can be confirmed or reassigned via a popup prompt."
        )]

    def test_oversized_batch_reaches_prompt_before_single_mapping_collision_check(self):
        """Regression test: single-mapping mode, u1_outside_map_enable on, five
        changed tools targeting the U1's four physical extruders as [0, 1, 2, 3, 0]
        so T0 and T4 share a physical target. The oversized-batch prompt must be
        reached before the single-mapping collision check would otherwise cancel
        the print for that shared target."""
        spool = self._make()
        spool.enable_multiple_mapping = False
        spool.u1_outside_map_enable = True
        spool._prompt_for_lane_mapping = MagicMock()

        targets = [0, 1, 2, 3, 0]
        lanes = {}
        tools = {}
        tool_cmds = {}
        for i in range(5):
            cur_lane = _make_lane(f"lane{i}", extruder_index=99)
            lanes[cur_lane.name] = cur_lane
            tool_cmds[f"T{i}"] = cur_lane.name
        for physical_index in range(4):
            new_lane = _make_lane(f"lane_new{physical_index}", extruder_index=0)
            lanes[new_lane.name] = new_lane
            target_extruder = MagicMock()
            target_extruder.is_standalone.return_value = False
            target_extruder.lane_loaded = new_lane.name
            th_name = "extruder" if physical_index == 0 else f"extruder{physical_index}"
            tools[th_name] = target_extruder
        spool.print_task_config_obj.print_task_config = {"extruder_map_table": targets}
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0] * 5, "filament_used_mm": [0.0] * 5}
        spool.afc.lanes = lanes
        spool.afc.tools = tools
        spool.afc.tool_cmds = tool_cmds

        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")

        spool.afc.run_script.assert_not_called()
        spool._prompt_for_lane_mapping.assert_called_once()
        changes = spool._prompt_for_lane_mapping.call_args.args[0]
        assert len(changes) == 5
        assert {change[0] for change in changes} == {"T0", "T1", "T2", "T3", "T4"}
        assert spool.logger.messages == [(
            "warning",
            f"5 T(n) mappings were changed from the printer's screen or slicer, more than "
            f"the {MAX_UNATTENDED_MAPPING_CHANGES} AFC will adopt automatically. Pausing so "
            "every used T(n) macro can be confirmed or reassigned via a popup prompt."
        )]

    def test_exactly_max_changes_applies_them_instead_of_cancelling(self):
        """count is a literal, independent of MAX_UNATTENDED_MAPPING_CHANGES: the current
        limit is still within the adopt-automatically range, only strictly more than that
        cancels."""
        spool = self._make()
        count = 4
        self._make_many_changes(spool, count)
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool.afc.run_script.assert_not_called()
        assert spool._set_map.call_count == count
        for i in range(count):
            spool._set_map.assert_any_call(
                spool.afc.lanes[f"lane_new{i}"], spool.afc.lanes[f"lane{i}"], f"T{i}", sync=False)
        assert spool.logger.messages == [(
            "warning",
            "The following mappings were changed from the printer's screen or slicer:\n"
            "T0 was lane0 (extruder 1), now lane_new0 (extruder 0).\n"
            "T1 was lane1 (extruder 2), now lane_new1 (extruder 1).\n"
            "T2 was lane2 (extruder 3), now lane_new2 (extruder 2).\n"
            "T3 was lane3 (extruder 4), now lane_new3 (extruder 3).\n"
            "AFC's mapping has been updated to match."
        )]

    def test_two_tool_swap_uses_the_real_set_map_without_corrupting_either_lane(self):
        """Regression test: screen swaps T0 and T1 between lane_a and lane_b in single-mapping
        mode. The first real `_set_map` call already completes the full swap, so the second
        entry's stale pre-batch owner must be re-read and skipped, not reapplied."""
        spool = self._make()
        del spool._set_map
        spool.enable_multiple_mapping = False

        lane_a = _make_lane("lane_a", extruder_name="extruder", extruder_index=0)
        lane_a.map = ["T0"]
        lane_a.current_map = "T0"
        lane_b = _make_lane("lane_b", extruder_name="extruder1", extruder_index=1)
        lane_b.map = ["T1"]
        lane_b.current_map = "T1"
        spool.afc.lanes = {"lane_a": lane_a, "lane_b": lane_b}
        spool.afc.tool_cmds = {"T0": "lane_a", "T1": "lane_b"}

        extruder_a = MagicMock()
        extruder_a.is_standalone.return_value = False
        extruder_a.lane_loaded = "lane_a"
        extruder_b = MagicMock()
        extruder_b.is_standalone.return_value = False
        extruder_b.lane_loaded = "lane_b"
        spool.afc.tools = {"extruder": extruder_a, "extruder1": extruder_b}

        # The screen swapped both: T0 now targets extruder1 (lane_b's extruder), T1 now
        # targets extruder (lane_a's extruder).
        spool.print_task_config_obj.print_task_config = {"extruder_map_table": [1, 0]}
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0, 1.0], "filament_used_mm": [0.0, 0.0]}

        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")

        assert lane_a.map == ["T1"]
        assert lane_a.current_map == "T1"
        assert lane_b.map == ["T0"]
        assert lane_b.current_map == "T0"
        assert spool.afc.tool_cmds == {"T0": "lane_b", "T1": "lane_a"}
        # T1's live_owner is re-read after T0's real _set_map call already moved it
        # to lane_a, matching T1's own resolved target, so only T0 logs a change.
        assert spool.logger.messages == [(
            "warning",
            "The following mappings were changed from the printer's screen or slicer:\n"
            "T0 was lane_a (extruder 0), now lane_b (extruder 1).\n"
            "AFC's mapping has been updated to match."
        )]

    def test_two_used_commands_targeting_the_same_lane_cancels_in_single_mapping_mode(self):
        """Regression test: T0 and T1 both used, screen table requests extruder 1 for both.
        Single-mapping mode can't give the same lane to two commands at once, so applying
        the one real change would displace T1 onto a lane the screen never requested."""
        spool = self._make()
        spool.enable_multiple_mapping = False

        lane_a = _make_lane("lane_a", extruder_name="extruder", extruder_index=0)
        lane_b = _make_lane("lane_b", extruder_name="extruder1", extruder_index=1)
        spool.afc.lanes = {"lane_a": lane_a, "lane_b": lane_b}
        spool.afc.tool_cmds = {"T0": "lane_a", "T1": "lane_b"}

        extruder_b = MagicMock()
        extruder_b.is_standalone.return_value = False
        extruder_b.lane_loaded = "lane_b"
        spool.afc.tools = {"extruder1": extruder_b}

        spool.print_task_config_obj.print_task_config = {"extruder_map_table": [1, 1]}
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0, 1.0], "filament_used_mm": [0.0, 0.0]}

        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")

        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_called_once_with("CANCEL_PRINT", gcmd="callback")
        assert spool.logger.messages == [(
            "error",
            "T0, T1 mappings were changed from the printer's screen or slicer to the same lane, "
            "which single-mapping mode can't represent. Cancelling this print, please restart "
            "it from the printer's UI so the new mapping is picked up correctly, or run "
            "AFC_ENABLE_MULTIPLE_MAPPING ENABLE=1 to allow multiple T(n) commands on one lane."
        )]

    def test_two_used_commands_targeting_the_same_lane_is_allowed_in_multiple_mapping_mode(self):
        spool = self._make()
        spool.enable_multiple_mapping = True

        lane_a = _make_lane("lane_a", extruder_name="extruder", extruder_index=0)
        lane_b = _make_lane("lane_b", extruder_name="extruder1", extruder_index=1)
        spool.afc.lanes = {"lane_a": lane_a, "lane_b": lane_b}
        spool.afc.tool_cmds = {"T0": "lane_a", "T1": "lane_b"}

        extruder_b = MagicMock()
        extruder_b.is_standalone.return_value = False
        extruder_b.lane_loaded = "lane_b"
        spool.afc.tools = {"extruder1": extruder_b}

        spool.print_task_config_obj.print_task_config = {"extruder_map_table": [1, 1]}
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0, 1.0], "filament_used_mm": [0.0, 0.0]}

        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")

        spool.afc.run_script.assert_not_called()
        spool._set_map.assert_called_once_with(lane_b, lane_a, "T0", sync=False)
        assert spool.logger.messages == [(
            "warning",
            "The following mappings were changed from the printer's screen or slicer:\n"
            "T0 was lane_a (extruder 0), now lane_b (extruder 1).\n"
            "AFC's mapping has been updated to match."
        )]

    def test_two_used_commands_targeting_the_same_standalone_lane_cancels(self):
        """Regression test: same collision as test_two_used_commands_targeting_the_
        same_lane_cancels_in_single_mapping_mode, but through two standalone-extruder
        resolutions instead of one shared-extruder resolution. T1's index already
        matches its standalone extruder (hits `continue` before this fix recorded
        anything), so the T0/T1 collision onto lane_b must still be caught."""
        spool = self._make()
        spool.enable_multiple_mapping = False

        lane_a = _make_lane("lane_a", extruder_name="extruder0", extruder_index=0)
        lane_b = _make_lane("lane_b", extruder_name="extruder1", extruder_index=1)
        spool.afc.lanes = {"lane_a": lane_a, "lane_b": lane_b}
        spool.afc.tool_cmds = {"T0": "lane_a", "T1": "lane_b"}

        extruder1 = MagicMock()
        extruder1.is_standalone.return_value = True
        extruder1.tc_lane = lane_b
        spool.afc.tools = {"extruder1": extruder1}

        # T0 was on lane_a; T1 already sits on lane_b, which the screen now also
        # wants for T0.
        spool.print_task_config_obj.print_task_config = {"extruder_map_table": [1, 1]}
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0, 1.0], "filament_used_mm": [0.0, 0.0]}

        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")

        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_called_once_with("CANCEL_PRINT", gcmd="callback")
        assert spool.logger.messages == [(
            "error",
            "T0, T1 mappings were changed from the printer's screen or slicer to the same lane, "
            "which single-mapping mode can't represent. Cancelling this print, please restart "
            "it from the printer's UI so the new mapping is picked up correctly, or run "
            "AFC_ENABLE_MULTIPLE_MAPPING ENABLE=1 to allow multiple T(n) commands on one lane."
        )]

    def test_single_mapping_collision_with_prompt_enabled_offers_switch_to_multiple(self):
        """Independent coverage of the `u1_outside_map_enable` branch for the
        single-mapping collision check: with it set, this must pause and offer
        a switch to multiple mapping instead of cancelling the print."""
        spool = self._make()
        spool.enable_multiple_mapping = False
        spool.u1_outside_map_enable = True
        spool._prompt_for_single_mapping_collision = MagicMock()

        lane_a = _make_lane("lane_a", extruder_name="extruder", extruder_index=0)
        lane_b = _make_lane("lane_b", extruder_name="extruder1", extruder_index=1)
        spool.afc.lanes = {"lane_a": lane_a, "lane_b": lane_b}
        spool.afc.tool_cmds = {"T0": "lane_a", "T1": "lane_b"}

        extruder_b = MagicMock()
        extruder_b.is_standalone.return_value = False
        extruder_b.lane_loaded = "lane_b"
        spool.afc.tools = {"extruder1": extruder_b}

        spool.print_task_config_obj.print_task_config = {"extruder_map_table": [1, 1]}
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0, 1.0], "filament_used_mm": [0.0, 0.0]}

        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")

        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_not_called()
        spool._prompt_for_single_mapping_collision.assert_called_once()
        changes, colliding_cmds, gcmd = spool._prompt_for_single_mapping_collision.call_args.args
        assert colliding_cmds == ["T0", "T1"]
        assert gcmd == "callback"
        assert {c[0] for c in changes} == {"T0"}
        assert spool.logger.messages == [(
            "warning",
            "T0, T1 mappings were changed from the printer's screen or slicer to the same lane, "
            "which single-mapping mode can't represent. Pausing to offer a switch to "
            "multiple mapping."
        )]

    def test_new_command_colliding_with_an_unused_occupant_is_caught(self):
        """Regression test: lane_b privately holds T1, which this print never
        uses at all (filament_used_g/mm both 0 for its index), so the main
        loop never visits it. A brand-new T4 (never mapped before) also
        resolving to lane_b must still be caught as a collision instead of
        silently overwriting lane_b.map and orphaning T1 in tool_cmds."""
        spool = self._make()
        spool.enable_multiple_mapping = False

        lane_b = _make_lane("lane_b", extruder_name="extruder1", extruder_index=1)
        lane_b.map = ["T1"]
        lane_b.current_map = "T1"
        lane_b.prep_state = True
        lane_b.load_state = True
        spool.afc.lanes = {"lane_b": lane_b}
        spool.afc.tool_cmds = {"T1": "lane_b"}

        extruder_b = MagicMock()
        extruder_b.is_standalone.return_value = False
        extruder_b.lane_loaded = "lane_b"
        spool.afc.tools = {"extruder1": extruder_b}

        table = [0] * 5
        table[4] = 1
        spool.print_task_config_obj.print_task_config = {"extruder_map_table": table}
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [0.0, 0.0, 0.0, 0.0, 1.0], "filament_used_mm": [0.0] * 5}

        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")

        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_called_once_with("CANCEL_PRINT", gcmd="callback")
        assert spool.logger.messages == [(
            "error",
            "T1, T4 mappings were changed from the printer's screen or slicer to the same "
            "lane, which single-mapping mode can't represent. Cancelling this print, please "
            "restart it from the printer's UI so the new mapping is picked up correctly, or "
            "run AFC_ENABLE_MULTIPLE_MAPPING ENABLE=1 to allow multiple T(n) commands on one "
            "lane."
        )]
        # lane_b itself was never touched: the collision was caught before any
        # swap, so its pre-existing T1 mapping is still intact either way.
        assert lane_b.map == ["T1"]

    def test_first_time_command_matching_its_own_stale_map_entry_is_not_double_counted(self):
        """Independent coverage of the pre-seeding loop's `m in first_time_cmds`
        operand: lane_b's own stale map already lists T4 even though T4 has no
        tool_cmds entry (first-time). Without this guard, T4 would be counted
        twice for the same lane and falsely trigger a collision."""
        spool = self._make()
        spool.enable_multiple_mapping = False

        lane_b = _make_lane("lane_b", extruder_name="extruder1", extruder_index=1)
        lane_b.map = ["T4"]
        lane_b.current_map = "T4"
        lane_b.prep_state = True
        lane_b.load_state = True
        spool.afc.lanes = {"lane_b": lane_b}
        spool.afc.tool_cmds = {}

        extruder_b = MagicMock()
        extruder_b.is_standalone.return_value = False
        extruder_b.lane_loaded = "lane_b"
        spool.afc.tools = {"extruder1": extruder_b}

        table = [0] * 5
        table[4] = 1
        spool.print_task_config_obj.print_task_config = {"extruder_map_table": table}
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [0.0, 0.0, 0.0, 0.0, 1.0], "filament_used_mm": [0.0] * 5}

        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")

        spool._set_map.assert_called_once_with(lane_b, None, "T4", sync=False)
        spool.afc.run_script.assert_not_called()
        assert spool.logger.messages == [(
            "warning",
            "The following mappings were changed from the printer's screen or slicer:\n"
            "T4 was no lane, now lane_b (extruder 1).\n"
            "AFC's mapping has been updated to match."
        )]

    def test_reciprocal_swap_with_an_unused_occupant_is_not_flagged_as_collision(self):
        """Regression test: lane_b privately holds unused T1 (this print never
        uses it), and T0 -- an already-owned command -- legitimately swaps
        onto lane_b from lane_a. Unlike a first-time command, T0 has a lane of
        its own to hand T1 in exchange via a real swap, so this must not be
        flagged as a collision, and the swap must complete correctly end to
        end. Uses the real _set_map (not mocked) so the final tool_cmds/
        lane.map state actually proves the swap, not just that it was called."""
        spool = self._make()
        spool.enable_multiple_mapping = False
        del spool._set_map

        lane_a = _make_lane("lane_a", extruder_index=1)
        lane_a.map = ["T0"]
        lane_a.current_map = "T0"
        lane_a.prep_state = True
        lane_a.load_state = True
        lane_b = _make_lane("lane_b", extruder_index=0)
        lane_b.map = ["T1"]
        lane_b.current_map = "T1"
        lane_b.prep_state = True
        lane_b.load_state = True
        spool.afc.lanes = {"lane_a": lane_a, "lane_b": lane_b}
        spool.afc.tool_cmds = {"T0": "lane_a", "T1": "lane_b"}

        extruder = MagicMock()
        extruder.is_standalone.return_value = False
        extruder.lane_loaded = "lane_b"
        spool.afc.tools = {"extruder": extruder}

        spool.print_task_config_obj.print_task_config = {"extruder_map_table": [0, 0]}
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0, 0.0], "filament_used_mm": [0.0, 0.0]}

        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")

        spool.afc.run_script.assert_not_called()
        assert spool.afc.tool_cmds == {"T0": "lane_b", "T1": "lane_a"}
        assert lane_a.map == ["T1"]
        assert lane_b.map == ["T0"]
        assert spool.logger.messages == [(
            "warning",
            "The following mappings were changed from the printer's screen or slicer:\n"
            "T0 was lane_a (extruder 1), now lane_b (extruder 0).\n"
            "AFC's mapping has been updated to match."
        )]

    def test_first_time_command_taking_a_lane_its_owner_is_vacating_is_not_a_collision(self):
        """Regression test through the full resync path (not _apply_resolved_changes
        directly): T0 is a first-time command resolving onto lane_x, the same lane
        T1 -- an already-owned command -- is vacating to lane_y in this same batch.
        lane_x.map still literally contains "T1" at resolution time, but T1 isn't a
        real occupant of it once vacating_cmds is accounted for, so this must not be
        flagged as a single-mapping collision or cancel the print. Uses the real
        _set_map so the final tool_cmds/lane.map state proves the handoff, not just
        that no cancellation happened."""
        spool = self._make()
        spool.enable_multiple_mapping = False
        del spool._set_map

        lane_x = _make_lane("lane_x", extruder_index=0)
        lane_x.map = ["T1"]
        lane_x.current_map = "T1"
        lane_x.prep_state = True
        lane_x.load_state = True
        lane_y = _make_lane("lane_y", extruder_index=1)
        lane_y.map = []
        lane_y.current_map = ""
        lane_y.prep_state = True
        lane_y.load_state = True
        spool.afc.lanes = {"lane_x": lane_x, "lane_y": lane_y}
        spool.afc.tool_cmds = {"T1": "lane_x"}

        extruder0 = MagicMock()
        extruder0.is_standalone.return_value = False
        extruder0.lane_loaded = "lane_x"
        extruder1 = MagicMock()
        extruder1.is_standalone.return_value = False
        extruder1.lane_loaded = "lane_y"
        spool.afc.tools = {"extruder": extruder0, "extruder1": extruder1}

        # T0 (never mapped before) resolves onto extruder0/lane_x. T1 (currently on
        # lane_x) now screens to extruder1, so it resolves onto lane_y instead.
        spool.print_task_config_obj.print_task_config = {"extruder_map_table": [0, 1]}
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0, 1.0], "filament_used_mm": [0.0, 0.0]}

        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")

        spool.afc.run_script.assert_not_called()
        assert spool.afc.tool_cmds == {"T0": "lane_x", "T1": "lane_y"}
        assert lane_x.map == ["T0"]
        assert lane_x.current_map == "T0"
        assert lane_y.map == ["T1"]
        assert lane_y.current_map == "T1"
        assert spool.logger.messages == [(
            "warning",
            "The following mappings were changed from the printer's screen or slicer:\n"
            "T1 was lane_x (extruder 0), now lane_y (extruder 1).\n"
            "T0 was no lane, now lane_x (extruder 0).\n"
            "AFC's mapping has been updated to match."
        )]

    def test_first_time_command_colliding_with_a_swap_displaced_bystander_is_caught(self):
        """Regression test: lane_x holds T1, lane_y holds T2 (unused this print).
        T0 is first-time, targeting lane_x. T1 (already-owned) swaps from lane_x
        onto lane_y. _set_map's reciprocal swap would hand lane_y's old content
        (T2) back to lane_x -- the exact lane T0 is also claiming. The collision
        preflight must count T2 as a claimant of lane_x via that displacement, or
        T0's first-time adoption would silently discard T2 from tool_cmds entirely
        with no warning and no cancellation."""
        spool = self._make()
        spool.enable_multiple_mapping = False

        lane_x = _make_lane("lane_x", extruder_index=0)
        lane_x.map = ["T1"]
        lane_x.current_map = "T1"
        lane_x.prep_state = True
        lane_x.load_state = True
        lane_y = _make_lane("lane_y", extruder_index=1)
        lane_y.map = ["T2"]
        lane_y.current_map = "T2"
        lane_y.prep_state = True
        lane_y.load_state = True
        spool.afc.lanes = {"lane_x": lane_x, "lane_y": lane_y}
        spool.afc.tool_cmds = {"T1": "lane_x", "T2": "lane_y"}

        extruder0 = MagicMock()
        extruder0.is_standalone.return_value = False
        extruder0.lane_loaded = "lane_x"
        extruder1 = MagicMock()
        extruder1.is_standalone.return_value = False
        extruder1.lane_loaded = "lane_y"
        spool.afc.tools = {"extruder": extruder0, "extruder1": extruder1}

        # T0 (never mapped) resolves onto extruder0/lane_x. T1 (currently lane_x)
        # now screens to extruder1, resolving onto lane_y -- a swap that would
        # displace lane_y's T2 back onto lane_x, the same lane T0 wants.
        spool.print_task_config_obj.print_task_config = {"extruder_map_table": [0, 1]}
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0, 1.0], "filament_used_mm": [0.0, 0.0]}

        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")

        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_called_once_with("CANCEL_PRINT", gcmd="callback")
        # Nothing was corrupted: both pre-existing mappings are untouched.
        assert spool.afc.tool_cmds == {"T1": "lane_x", "T2": "lane_y"}
        assert spool.logger.messages == [(
            "error",
            "T0, T2 mappings were changed from the printer's screen or slicer to the same "
            "lane, which single-mapping mode can't represent. Cancelling this print, please "
            "restart it from the printer's UI so the new mapping is picked up correctly, or "
            "run AFC_ENABLE_MULTIPLE_MAPPING ENABLE=1 to allow multiple T(n) commands on one "
            "lane."
        )]

    def test_two_way_swap_between_two_used_commands_is_not_double_counted(self):
        """Regression test for the displaced-bystander fix above: a plain mutual
        swap (T0 lane_a->lane_b, T1 lane_b->lane_a) must not be flagged as a
        collision merely because each one's destination's pre-batch content is
        the other used command itself, not a bystander. Without excluding used
        commands from the displaced-content check, this would double-count T1 as
        colliding with itself on lane_a (and T0 on lane_b)."""
        spool = self._make()
        spool.enable_multiple_mapping = False

        lane_a = _make_lane("lane_a", extruder_index=0)
        lane_a.map = ["T0"]
        lane_a.current_map = "T0"
        lane_a.prep_state = True
        lane_a.load_state = True
        lane_b = _make_lane("lane_b", extruder_index=1)
        lane_b.map = ["T1"]
        lane_b.current_map = "T1"
        lane_b.prep_state = True
        lane_b.load_state = True
        spool.afc.lanes = {"lane_a": lane_a, "lane_b": lane_b}
        spool.afc.tool_cmds = {"T0": "lane_a", "T1": "lane_b"}

        extruder_a = MagicMock()
        extruder_a.is_standalone.return_value = False
        extruder_a.lane_loaded = "lane_a"
        extruder_b = MagicMock()
        extruder_b.is_standalone.return_value = False
        extruder_b.lane_loaded = "lane_b"
        spool.afc.tools = {"extruder": extruder_a, "extruder1": extruder_b}

        # The screen swapped both: T0 now targets lane_b's extruder, T1 now
        # targets lane_a's extruder.
        spool.print_task_config_obj.print_task_config = {"extruder_map_table": [1, 0]}
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0, 1.0], "filament_used_mm": [0.0, 0.0]}

        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")

        spool.afc.run_script.assert_not_called()
        assert spool._set_map.call_count == 2
        assert spool.logger.messages == [(
            "warning",
            "The following mappings were changed from the printer's screen or slicer:\n"
            "T0 was lane_a (extruder 0), now lane_b (extruder 1).\n"
            "T1 was lane_b (extruder 1), now lane_a (extruder 0).\n"
            "AFC's mapping has been updated to match."
        )]

    def _add_unchanged_standalone_commands(self, lanes, tools, tool_cmds, indices):
        """Adds filler T(n)s already correctly resolved to their own standalone
        lane (index already matches), so a test can push the total used count
        above MAX_UNATTENDED_MAPPING_CHANGES without those commands
        contributing any changes or collisions of their own."""
        for i in indices:
            lane = _make_lane(f"lane{i}", extruder_index=i)
            lanes[lane.name] = lane
            extruder = MagicMock()
            extruder.is_standalone.return_value = True
            tools[f"extruder{i}"] = extruder
            tool_cmds[f"T{i}"] = lane.name

    def test_newly_merged_cmds_triggers_prompt_over_four_total_used(self):
        """Two changed commands merging onto the same lane in multiple-mapping
        mode, with more than MAX_UNATTENDED_MAPPING_CHANGES total used T(n),
        must pause for the remap prompt rather than silently adopting the
        merge. Only 2 of the 5 total used commands actually change, keeping
        this independent of the separate `len(changes) > MAX` trigger."""
        spool = self._make()
        spool.enable_multiple_mapping = True
        spool.u1_outside_map_enable = True
        spool._prompt_for_lane_mapping = MagicMock()

        lanes = {}
        tools = {}
        tool_cmds = {}
        self._add_unchanged_standalone_commands(lanes, tools, tool_cmds, (3, 4, 5))

        shared_lane = _make_lane("shared", extruder_index=0)
        lanes["shared"] = shared_lane
        shared_extruder = MagicMock()
        shared_extruder.is_standalone.return_value = False
        shared_extruder.lane_loaded = "shared"
        tools["extruder"] = shared_extruder
        for i in (1, 2):
            old_lane = _make_lane(f"lane{i}", extruder_index=99)
            lanes[old_lane.name] = old_lane
            tool_cmds[f"T{i}"] = old_lane.name

        spool.afc.lanes = lanes
        spool.afc.tools = tools
        spool.afc.tool_cmds = tool_cmds

        table = [0] * 6
        table[3], table[4], table[5] = 3, 4, 5
        table[1] = table[2] = 0
        spool.print_task_config_obj.print_task_config = {"extruder_map_table": table}
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [0.0] + [1.0] * 5, "filament_used_mm": [0.0] * 6}

        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")

        spool._prompt_for_lane_mapping.assert_called_once()
        spool._set_map.assert_not_called()
        used_commands = spool._prompt_for_lane_mapping.call_args.args[0]
        assert len(used_commands) == 5
        assert spool.logger.messages == [(
            "warning",
            "T1, T2 mappings were changed from the printer's screen or slicer onto the "
            "same lane. Pausing so every used T(n) macro can be confirmed or reassigned "
            "via a popup prompt."
        )]

    def test_merge_onto_one_lane_at_four_or_fewer_total_used_applies_silently(self):
        """Independent coverage of the `len(used_commands) > MAX_UNATTENDED_
        MAPPING_CHANGES` operand: the same two-command merge as above, but
        with only 4 total used commands, must just be adopted like any other
        small change set."""
        spool = self._make()
        spool.enable_multiple_mapping = True

        lanes = {}
        tools = {}
        tool_cmds = {}
        self._add_unchanged_standalone_commands(lanes, tools, tool_cmds, (3, 4))

        shared_lane = _make_lane("shared", extruder_index=0)
        lanes["shared"] = shared_lane
        shared_extruder = MagicMock()
        shared_extruder.is_standalone.return_value = False
        shared_extruder.lane_loaded = "shared"
        tools["extruder"] = shared_extruder
        for i in (1, 2):
            old_lane = _make_lane(f"lane{i}", extruder_index=99)
            lanes[old_lane.name] = old_lane
            tool_cmds[f"T{i}"] = old_lane.name

        spool.afc.lanes = lanes
        spool.afc.tools = tools
        spool.afc.tool_cmds = tool_cmds

        table = [0] * 5
        table[3], table[4] = 3, 4
        table[1] = table[2] = 0
        spool.print_task_config_obj.print_task_config = {"extruder_map_table": table}
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [0.0] + [1.0] * 4, "filament_used_mm": [0.0] * 5}

        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")

        assert spool._set_map.call_count == 2
        spool._set_map.assert_any_call(shared_lane, lanes["lane1"], "T1", sync=False)
        spool._set_map.assert_any_call(shared_lane, lanes["lane2"], "T2", sync=False)
        spool.afc.run_script.assert_not_called()
        assert spool.logger.messages == [(
            "warning",
            "The following mappings were changed from the printer's screen or slicer:\n"
            "T1 was lane1 (extruder 99), now shared (extruder 0).\n"
            "T2 was lane2 (extruder 99), now shared (extruder 0).\n"
            "AFC's mapping has been updated to match."
        )]

    def test_preexisting_merge_left_unchanged_does_not_retrigger_the_prompt(self):
        """Independent coverage of the `changes`-only scope: T1 and T2 already
        both sit on the shared lane from an earlier print (unchanged), with
        enough other used T(n) to exceed MAX_UNATTENDED_MAPPING_CHANGES. Since
        neither T1 nor T2 actually changed this pass, this must not re-trigger
        the merge prompt every single print."""
        spool = self._make()
        spool.enable_multiple_mapping = True

        lanes = {}
        tools = {}
        tool_cmds = {}
        self._add_unchanged_standalone_commands(lanes, tools, tool_cmds, (3, 4, 5))

        shared_lane = _make_lane("shared", extruder_index=0)
        lanes["shared"] = shared_lane
        shared_extruder = MagicMock()
        shared_extruder.is_standalone.return_value = False
        shared_extruder.lane_loaded = "shared"
        tools["extruder"] = shared_extruder
        tool_cmds["T1"] = "shared"
        tool_cmds["T2"] = "shared"

        spool.afc.lanes = lanes
        spool.afc.tools = tools
        spool.afc.tool_cmds = tool_cmds

        table = [0] * 6
        table[3], table[4], table[5] = 3, 4, 5
        table[1] = table[2] = 0
        spool.print_task_config_obj.print_task_config = {"extruder_map_table": table}
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [0.0] + [1.0] * 5, "filament_used_mm": [0.0] * 6}

        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")

        spool._set_map.assert_not_called()
        spool.afc.run_script.assert_not_called()
        assert spool.logger.messages == []

    def test_never_mapped_command_in_multiple_mapping_mode_applies_silently(self):
        """A T(n) the slicer used for the first time this print, with no prior
        AFC mapping at all, must still resolve and get silently applied in
        multiple-mapping mode, logged as having had "no lane" before."""
        spool = self._make()
        spool.enable_multiple_mapping = True
        new_lane = _make_lane("lane1", extruder_index=0)
        new_lane.prep_state = True
        new_lane.load_state = True
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = True
        target_extruder.tc_lane = new_lane
        spool.afc.lanes = {"lane1": new_lane}
        spool.afc.tools = {"extruder": target_extruder}
        spool.afc.tool_cmds = {}
        spool.print_task_config_obj.print_task_config["extruder_map_table"][0] = 0
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": [0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_called_once_with(new_lane, None, "T0", sync=False)
        spool.function.register_tool_macro.assert_called_once_with("lane1", "T0")
        spool.afc.run_script.assert_not_called()
        assert spool.logger.messages == [(
            "warning",
            "The following mappings were changed from the printer's screen or slicer:\n"
            "T0 was no lane, now lane1 (extruder 0).\n"
            "AFC's mapping has been updated to match."
        )]

    def test_never_mapped_command_in_single_mapping_mode_applies_when_no_collision(self):
        """Same as above for single-mapping mode, when the resolved lane isn't
        also claimed by anything else: no collision, so it's just adopted."""
        spool = self._make()
        spool.enable_multiple_mapping = False
        new_lane = _make_lane("lane1", extruder_index=0)
        new_lane.prep_state = True
        new_lane.load_state = True
        target_extruder = MagicMock()
        target_extruder.is_standalone.return_value = True
        target_extruder.tc_lane = new_lane
        spool.afc.lanes = {"lane1": new_lane}
        spool.afc.tools = {"extruder": target_extruder}
        spool.afc.tool_cmds = {}
        spool.print_task_config_obj.print_task_config["extruder_map_table"][0] = 0
        spool.print_task_config_obj.print_task_config_2 = {
            "filament_used_g": [1.0], "filament_used_mm": [0.0]}
        spool.resync_afc_mapping_from_extruder_map_table(gcmd="callback")
        spool._set_map.assert_called_once_with(new_lane, None, "T0", sync=False)
        spool.function.register_tool_macro.assert_called_once_with("lane1", "T0")
        spool.afc.run_script.assert_not_called()
        assert spool.logger.messages == [(
            "warning",
            "The following mappings were changed from the printer's screen or slicer:\n"
            "T0 was no lane, now lane1 (extruder 0).\n"
            "AFC's mapping has been updated to match."
        )]


# ── _apply_resolved_changes ───────────────────────────────────────────────────

class TestApplyResolvedChanges:
    def _make(self):
        spool = _make_spool()
        spool._set_map = MagicMock()
        spool.sync_extruder_map_table = MagicMock()
        return spool

    def _change(self, map_cmd, cur_lane, new_lane, extruder_index=0):
        target_extruder = MagicMock()
        return (map_cmd, cur_lane, new_lane, extruder_index, target_extruder, None)

    def test_real_change_calls_set_map_and_logs_warning(self):
        """Also proves register_tool_macro is NOT called: map_cmd already had a
        real owner here (live_owner is not None), so it was already registered
        and must not be registered again. This is the positive control for the
        register_tool_macro assertion in
        test_cur_lane_none_applies_with_no_lane_label_and_no_sw_lane below,
        which covers the opposite, live_owner-is-None branch."""
        spool = self._make()
        cur_lane = _make_lane("lane1", extruder_index=1)
        new_lane = _make_lane("lane2", extruder_index=0)
        spool.afc.lanes = {"lane1": cur_lane, "lane2": new_lane}
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool._apply_resolved_changes([self._change("T0", cur_lane, new_lane, 0)])
        spool._set_map.assert_called_once_with(new_lane, cur_lane, "T0", sync=False)
        spool.sync_extruder_map_table.assert_called_once_with()
        spool.afc.save_vars.assert_called_once_with()
        spool.function.register_tool_macro.assert_not_called()
        assert spool.logger.messages == [(
            "warning",
            "The following mappings were changed from the printer's screen or slicer:\n"
            "T0 was lane1 (extruder 1), now lane2 (extruder 0).\n"
            "AFC's mapping has been updated to match."
        )]

    def test_cur_lane_none_applies_with_no_lane_label_and_no_sw_lane(self):
        """A never-before-mapped T(n) has no cur_lane, and tool_cmds has no
        live owner for it either: _set_map must be called with sw_lane=None,
        and the warning must say "no lane" rather than crash on cur_lane.name."""
        spool = self._make()
        new_lane = _make_lane("lane2", extruder_index=0)
        spool.afc.lanes = {"lane2": new_lane}
        spool.afc.tool_cmds = {}
        spool._apply_resolved_changes([self._change("T0", None, new_lane, 0)])
        spool._set_map.assert_called_once_with(new_lane, None, "T0", sync=False)
        spool.function.register_tool_macro.assert_called_once_with("lane2", "T0")
        assert spool.logger.messages == [(
            "warning",
            "The following mappings were changed from the printer's screen or slicer:\n"
            "T0 was no lane, now lane2 (extruder 0).\n"
            "AFC's mapping has been updated to match."
        )]

    def test_live_owner_none_skips_without_calling_set_map(self):
        """Independent coverage of the `live_owner is None` operand: tool_cmds
        points map_cmd at a lane name that no longer resolves, so this entry
        must be skipped rather than passing None where a real lane is needed."""
        spool = self._make()
        cur_lane = _make_lane("lane1", extruder_index=1)
        new_lane = _make_lane("lane2", extruder_index=0)
        spool.afc.lanes = {"lane2": new_lane}
        spool.afc.tool_cmds = {"T0": "ghost"}
        spool._apply_resolved_changes([self._change("T0", cur_lane, new_lane, 0)])
        spool._set_map.assert_not_called()
        spool.sync_extruder_map_table.assert_not_called()
        spool.afc.save_vars.assert_not_called()
        assert spool.logger.messages == []

    def test_live_owner_already_new_lane_skips_without_calling_set_map(self):
        """Independent coverage of the `live_owner is new_lane` operand: an
        earlier _set_map call in the same batch already moved map_cmd onto
        new_lane, so this entry is already satisfied."""
        spool = self._make()
        cur_lane = _make_lane("lane1", extruder_index=1)
        new_lane = _make_lane("lane2", extruder_index=0)
        spool.afc.lanes = {"lane1": cur_lane, "lane2": new_lane}
        spool.afc.tool_cmds = {"T0": "lane2"}
        spool._apply_resolved_changes([self._change("T0", cur_lane, new_lane, 0)])
        spool._set_map.assert_not_called()
        spool.sync_extruder_map_table.assert_not_called()
        spool.afc.save_vars.assert_not_called()
        assert spool.logger.messages == []

    def test_empty_changes_logs_nothing(self):
        spool = self._make()
        spool._apply_resolved_changes([])
        spool._set_map.assert_not_called()
        spool.sync_extruder_map_table.assert_not_called()
        spool.afc.save_vars.assert_not_called()
        assert spool.logger.messages == []

    def test_multiple_changes_produce_one_combined_warning(self):
        spool = self._make()
        cur_lane0 = _make_lane("lane0", extruder_index=1)
        new_lane0 = _make_lane("lane_new0", extruder_index=0)
        cur_lane1 = _make_lane("lane1", extruder_index=2)
        new_lane1 = _make_lane("lane_new1", extruder_index=1)
        spool.afc.lanes = {
            "lane0": cur_lane0, "lane_new0": new_lane0,
            "lane1": cur_lane1, "lane_new1": new_lane1}
        spool.afc.tool_cmds = {"T0": "lane0", "T1": "lane1"}
        spool._apply_resolved_changes([
            self._change("T0", cur_lane0, new_lane0, 0),
            self._change("T1", cur_lane1, new_lane1, 1),
        ])
        assert spool._set_map.call_count == 2
        spool.sync_extruder_map_table.assert_called_once_with()
        spool.afc.save_vars.assert_called_once_with()
        assert spool.logger.messages == [(
            "warning",
            "The following mappings were changed from the printer's screen or slicer:\n"
            "T0 was lane0 (extruder 1), now lane_new0 (extruder 0).\n"
            "T1 was lane1 (extruder 2), now lane_new1 (extruder 1).\n"
            "AFC's mapping has been updated to match."
        )]

    def test_first_time_command_is_applied_after_an_owner_vacating_its_target_lane(self):
        """Regression test for the apply-order fix: T0 is a first-time command
        (cur_lane is None) targeting lane_x, which T1 -- an already-owned
        command -- is also moving off of in the same batch. Fed in T(n)-index
        order (T0 before T1), naive in-order processing would let T0 overwrite
        lane_x.map before T1's own move evacuates it via a real swap, leaving
        tool_cmds["T0"] pointing at a lane whose map no longer contains T0.
        Uses the real _set_map (not mocked) so the final tool_cmds/lane.map
        state actually proves the ordering fix, not just that _set_map ran."""
        spool = self._make()
        spool.enable_multiple_mapping = False
        lane_x = _make_lane("lane_x", extruder_index=1)
        lane_x.map = ["T1"]
        lane_x.current_map = "T1"
        lane_y = _make_lane("lane_y", extruder_index=2)
        lane_y.map = []
        lane_y.current_map = ""
        spool.afc.lanes = {"lane_x": lane_x, "lane_y": lane_y}
        spool.afc.tool_cmds = {"T1": "lane_x"}
        del spool._set_map  # use the real method instead of the class-level mock

        spool._apply_resolved_changes([
            self._change("T0", None, lane_x, 0),
            self._change("T1", lane_x, lane_y, 1),
        ])

        assert spool.afc.tool_cmds == {"T0": "lane_x", "T1": "lane_y"}
        assert lane_x.map == ["T0"]
        assert lane_y.map == ["T1"]

    def test_save_happens_for_completed_swaps_even_if_a_later_one_raises(self):
        """Regression test: _set_map succeeding for T0 then raising for T1 must
        not leave T0's completed swap unsaved. save_vars/sync_extruder_map_table
        must still run, via the finally block, before the exception propagates
        to resync's own try/except. T1 must NOT be reported as applied in the
        warning, since its _set_map call never returned: the message is only
        built after a successful call, not before it."""
        spool = self._make()
        cur_lane0 = _make_lane("lane0", extruder_index=1)
        new_lane0 = _make_lane("lane_new0", extruder_index=0)
        cur_lane1 = _make_lane("lane1", extruder_index=2)
        new_lane1 = _make_lane("lane_new1", extruder_index=1)
        spool.afc.lanes = {
            "lane0": cur_lane0, "lane_new0": new_lane0,
            "lane1": cur_lane1, "lane_new1": new_lane1}
        spool.afc.tool_cmds = {"T0": "lane0", "T1": "lane1"}

        call_count = [0]
        def _set_map_side_effect(new_lane, live_owner, map_cmd, sync=False):
            call_count[0] += 1
            if call_count[0] > 1:
                raise RuntimeError("boom")
            # Models what the real _set_map would have already done by the
            # time it returns, so the test proves a genuinely completed swap.
            spool.afc.tool_cmds[map_cmd] = new_lane.name
        spool._set_map = MagicMock(side_effect=_set_map_side_effect)
        with pytest.raises(RuntimeError, match="boom"):
            spool._apply_resolved_changes([
                self._change("T0", cur_lane0, new_lane0, 0),
                self._change("T1", cur_lane1, new_lane1, 1),
            ])
        assert spool.afc.tool_cmds == {"T0": "lane_new0", "T1": "lane1"}
        spool.sync_extruder_map_table.assert_called_once_with()
        spool.afc.save_vars.assert_called_once_with()
        assert spool.logger.messages == [(
            "warning",
            "The following mappings were changed from the printer's screen or slicer:\n"
            "T0 was lane0 (extruder 1), now lane_new0 (extruder 0).\n"
            "AFC's mapping has been updated to match."
        )]


# ── _prompt_for_single_mapping_collision ──────────────────────────────────────

class TestPromptForSingleMappingCollision:
    def _make(self):
        spool = _make_spool()
        spool.afc.run_script = MagicMock()
        return spool

    def test_pauses_and_stores_pending_collision_changes(self):
        spool = self._make()
        changes = [("T0", _make_lane("lane1"), _make_lane("lane2"), 0, MagicMock(), None)]
        with patch("extras.AFC_spool.AFCprompt"):
            spool._prompt_for_single_mapping_collision(changes, ["T0", "T1"], "callback")
        spool.afc.run_script.assert_called_once_with("PAUSE", gcmd="callback")
        assert spool._pending_collision_changes is changes

    def test_dialog_text_and_buttons(self):
        spool = self._make()
        changes = [("T0", _make_lane("lane1"), _make_lane("lane2"), 0, MagicMock(), None)]
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            mock_prompt = mock_prompt_cls.return_value
            spool._prompt_for_single_mapping_collision(changes, ["T0", "T1"], "callback")
        mock_prompt_cls.assert_called_once_with(None, spool.logger)
        title, text, buttons, cancel, groups, footer_buttons = (
            mock_prompt.create_custom_p.call_args.args)
        assert title == "Lanes collide in single mapping"
        assert text == (
            "T0, T1 mappings were changed from the printer's screen or slicer to the same "
            "lane, which single-mapping mode can't represent. Switch to multiple mapping "
            "to continue, or cancel this print."
        )
        assert buttons is None
        assert cancel is False
        assert groups is None
        assert footer_buttons == [
            ("Cancel", "CANCEL_PRINT", "warning"),
            ("Switch to Multiple Mapping", "AFC_SNAPMAKER_SWITCH_TO_MULTIPLE_MAPPING", "primary"),
        ]

    def test_failed_pause_clears_pending_changes_and_cancels(self):
        """Independent coverage of a failing PAUSE: the batch must not be left
        set with no prompt ever shown, which would silently block every later
        resync for this print."""
        spool = self._make()
        spool.afc.run_script = MagicMock(side_effect=[Exception("mutex busy"), None])
        changes = [("T0", _make_lane("lane1"), _make_lane("lane2"), 0, MagicMock(), None)]
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            spool._prompt_for_single_mapping_collision(changes, ["T0", "T1"], "callback")
        mock_prompt_cls.assert_not_called()
        assert spool._pending_collision_changes == []
        assert spool.afc.run_script.call_args_list == [
            (("PAUSE",), {"gcmd": "callback"}),
            (("CANCEL_PRINT",), {"gcmd": "callback"}),
        ]
        assert spool.logger.messages == [(
            "error",
            "Error when trying to pause for the single-mapping collision prompt, "
            "cancelling this print instead."
        )]


# ── _prompt_for_lane_mapping ──────────────────────────────────────────────────

class TestPromptForLaneMapping:
    def _make_change(self, map_cmd, cur_lane, color=None):
        target_extruder = MagicMock()
        return (map_cmd, cur_lane, cur_lane, 0, target_extruder, color)

    def _make(self):
        spool = _make_spool()
        spool.afc.run_script = MagicMock()
        spool._show_next_lane_mapping_prompt = MagicMock()
        return spool

    def test_sorts_changes_into_natural_t_n_order(self):
        spool = self._make()
        changes = [
            self._make_change("T10", _make_lane("lane10")),
            self._make_change("T2", _make_lane("lane2")),
            self._make_change("T1", _make_lane("lane1")),
        ]
        spool._prompt_for_lane_mapping(changes, gcmd="callback")
        assert list(spool._pending_lane_mapping_prompts.keys()) == ["T1", "T2", "T10"]

    def test_populates_pending_prompts_with_cur_lane(self):
        spool = self._make()
        lane1 = _make_lane("lane1")
        spool._prompt_for_lane_mapping([self._make_change("T0", lane1)], gcmd="callback")
        assert spool._pending_lane_mapping_prompts == {"T0": lane1}

    def test_populates_pending_colors_with_expected_color(self):
        spool = self._make()
        lane1 = _make_lane("lane1")
        spool._prompt_for_lane_mapping(
            [self._make_change("T0", lane1, color="#AABBCC")], gcmd="callback")
        assert spool._pending_lane_mapping_colors == {"T0": "#AABBCC"}

    def test_pauses_print_via_the_passed_gcmd(self):
        spool = self._make()
        spool._prompt_for_lane_mapping(
            [self._make_change("T0", _make_lane("lane1"))], gcmd="force_acquire")
        spool.afc.run_script.assert_called_once_with("PAUSE", gcmd="force_acquire")

    def test_failed_pause_clears_pending_state_and_cancels(self):
        """Independent coverage of a failing PAUSE: the batch must not be left
        set with no prompt ever shown, which would silently block every later
        resync for this print."""
        spool = self._make()
        spool.afc.run_script = MagicMock(side_effect=[Exception("mutex busy"), None])
        lane1 = _make_lane("lane1")
        spool._prompt_for_lane_mapping([self._make_change("T0", lane1)], gcmd="callback")
        assert spool._pending_lane_mapping_prompts == {}
        assert spool._pending_lane_mapping_colors == {}
        assert spool._confirmed_single_mapping_destinations == set()
        spool._show_next_lane_mapping_prompt.assert_not_called()
        assert spool.afc.run_script.call_args_list == [
            (("PAUSE",), {"gcmd": "callback"}),
            (("CANCEL_PRINT",), {"gcmd": "callback"}),
        ]
        assert spool.logger.messages == [(
            "error",
            "Error when trying to pause for the lane-mapping prompt, cancelling "
            "this print instead."
        )]

    def test_shows_first_prompt_threading_its_own_gcmd_through(self):
        """The real gcmd this method was called with must be threaded down to
        _show_next_lane_mapping_prompt, not dropped in favor of None."""
        spool = self._make()
        # One loaded lane so eligible_count covers the one change below,
        # keeping this test on the normal path rather than the separate
        # "not enough lanes" prompt.
        lane2 = _make_lane("lane2")
        lane2.prep_state = True
        lane2.load_state = True
        spool.afc.lanes = {"lane2": lane2}
        spool._prompt_for_lane_mapping([self._make_change("T0", _make_lane("lane1"))],
                                       gcmd="callback")
        spool._show_next_lane_mapping_prompt.assert_called_once_with("callback")

    def test_given_eligible_count_skips_the_lane_scan_even_when_it_disagrees(self):
        """Independent coverage of the `eligible_count is None` operand being
        False: when the caller already scanned, that value must be trusted
        instead of rescanning self.afc.lanes, even when a rescan would give a
        different answer -- proving the scan was actually skipped, not just
        that the passed-in value happened to match."""
        spool = self._make()
        spool.enable_multiple_mapping = False
        lane2 = _make_lane("lane2")
        lane2.prep_state = True
        lane2.load_state = True
        spool.afc.lanes = {"lane2": lane2}
        changes = [self._make_change("T0", _make_lane("lane1"))]
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            spool._prompt_for_lane_mapping(changes, gcmd="callback", eligible_count=0)
        mock_prompt_cls.assert_called_once_with(None, spool.logger)
        spool._show_next_lane_mapping_prompt.assert_not_called()
        assert spool.logger.messages == [(
            "warning",
            "1 T(n) mappings need a lane assigned, but only 0 loaded lanes are "
            "available: single-mapping mode doesn't have enough lanes to cover all "
            "of them."
        )]

    def test_not_enough_lanes_in_single_mapping_mode_offers_switch_upfront(self):
        """Independent coverage of the `eligible_count < len(changes)` operand:
        two changed T(n) but only one loaded lane in single-mapping mode must
        show the not-enough-lanes choice before any per-tool prompt, rather
        than letting the user pick lanes one at a time until it runs out."""
        spool = self._make()
        spool.enable_multiple_mapping = False
        lane2 = _make_lane("lane2")
        lane2.prep_state = True
        lane2.load_state = True
        spool.afc.lanes = {"lane2": lane2}
        changes = [
            self._make_change("T0", _make_lane("lane0")),
            self._make_change("T1", _make_lane("lane1")),
        ]
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            mock_prompt = mock_prompt_cls.return_value
            spool._prompt_for_lane_mapping(changes, gcmd="callback")
        mock_prompt_cls.assert_called_once_with(None, spool.logger)
        spool._show_next_lane_mapping_prompt.assert_not_called()
        title, text, buttons, cancel, groups, footer_buttons = (
            mock_prompt.create_custom_p.call_args.args)
        assert title == "Not enough lanes for single mapping"
        assert text == (
            "2 T(n) mappings need a lane assigned, but only 1 loaded lanes are "
            "available. Single-mapping mode doesn't have enough lanes to cover all "
            "of them. Switch to multiple mapping to continue, or cancel this print.")
        assert buttons is None
        assert cancel is False
        assert groups is None
        assert footer_buttons == [
            ("Cancel", "CANCEL_PRINT", "warning"),
            ("Switch to Multiple Mapping", "AFC_SNAPMAKER_SWITCH_TO_MULTIPLE_MAPPING", "primary"),
        ]
        assert spool.logger.messages == [(
            "warning",
            "2 T(n) mappings need a lane assigned, but only 1 loaded lanes are "
            "available: single-mapping mode doesn't have enough lanes to cover all "
            "of them."
        )]

    def test_enough_lanes_in_single_mapping_mode_shows_the_first_prompt(self):
        """Proves the `eligible_count < len(changes)` operand isn't always
        true: exactly enough lanes in single-mapping mode must proceed
        normally instead of showing the not-enough-lanes prompt."""
        spool = self._make()
        spool.enable_multiple_mapping = False
        lane_a = _make_lane("lane_a")
        lane_a.prep_state = True
        lane_a.load_state = True
        lane_b = _make_lane("lane_b")
        lane_b.prep_state = True
        lane_b.load_state = True
        spool.afc.lanes = {"lane_a": lane_a, "lane_b": lane_b}
        changes = [
            self._make_change("T0", _make_lane("lane0")),
            self._make_change("T1", _make_lane("lane1")),
        ]
        spool._prompt_for_lane_mapping(changes, gcmd="callback")
        spool._show_next_lane_mapping_prompt.assert_called_once_with("callback")

    def test_not_enough_lanes_in_multiple_mapping_mode_shows_the_first_prompt(self):
        """Independent coverage of the `not self.enable_multiple_mapping`
        operand: multiple-mapping mode can share lanes across T(n)s, so a
        shortfall doesn't apply and the per-tool prompt proceeds normally."""
        spool = self._make()
        spool.enable_multiple_mapping = True
        lane2 = _make_lane("lane2")
        lane2.prep_state = True
        lane2.load_state = True
        spool.afc.lanes = {"lane2": lane2}
        changes = [
            self._make_change("T0", _make_lane("lane0")),
            self._make_change("T1", _make_lane("lane1")),
        ]
        spool._prompt_for_lane_mapping(changes, gcmd="callback")
        spool._show_next_lane_mapping_prompt.assert_called_once_with("callback")


# ── _lane_eligible_for_mapping_prompt ────────────────────────────────────────

class TestLaneEligibleForMappingPrompt:
    def test_ineligible_when_only_prepped(self):
        """Independent coverage of the `load_state` operand of `prep_state and
        load_state`: prep_state alone must not be enough."""
        spool = _make_spool()
        lane = _make_lane("lane1")
        lane.prep_state = True
        lane.load_state = False
        assert spool._lane_eligible_for_mapping_prompt(lane) is False

    def test_ineligible_when_only_loaded(self):
        """Independent coverage of the `prep_state` operand: load_state alone
        must not be enough."""
        spool = _make_spool()
        lane = _make_lane("lane1")
        lane.prep_state = False
        lane.load_state = True
        assert spool._lane_eligible_for_mapping_prompt(lane) is False

    def test_ineligible_when_neither(self):
        """Proves the `and` doesn't just always pass."""
        spool = _make_spool()
        lane = _make_lane("lane1")
        lane.prep_state = False
        lane.load_state = False
        assert spool._lane_eligible_for_mapping_prompt(lane) is False

    def test_eligible_when_both(self):
        """Both operands true is the only way to pass."""
        spool = _make_spool()
        lane = _make_lane("lane1")
        lane.prep_state = True
        lane.load_state = True
        assert spool._lane_eligible_for_mapping_prompt(lane) is True


# ── _live_owner_for_cmd ───────────────────────────────────────────────────────

class TestLiveOwnerForCmd:
    def test_no_tool_cmds_entry_returns_none(self):
        """Independent coverage of the `lane_name is None` branch: map_cmd has
        no tool_cmds entry at all."""
        spool = _make_spool()
        spool.afc.tool_cmds = {}
        spool.afc.lanes = {}
        assert spool._live_owner_for_cmd("T0") is None

    def test_tool_cmds_entry_resolves_to_real_lane(self):
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        spool.afc.tool_cmds = {"T0": "lane1"}
        spool.afc.lanes = {"lane1": lane1}
        assert spool._live_owner_for_cmd("T0") is lane1

    def test_tool_cmds_entry_pointing_at_missing_lane_returns_none(self):
        """tool_cmds has a stale entry pointing at a lane name that no longer
        resolves, e.g. after a lane was removed from config."""
        spool = _make_spool()
        spool.afc.tool_cmds = {"T0": "ghost"}
        spool.afc.lanes = {}
        assert spool._live_owner_for_cmd("T0") is None


# ── _lane_available_for_mapping_pick ─────────────────────────────────────────

class TestLaneAvailableForMappingPick:
    def test_not_eligible_returns_false(self):
        """Independent coverage of the eligibility check: an unprepped/unloaded
        lane is excluded before anything else is even considered."""
        spool = _make_spool()
        lane = _make_lane("lane1")
        lane.prep_state = False
        lane.load_state = False
        assert spool._lane_available_for_mapping_pick(lane, "T0", True) is False

    def test_multiple_mapping_enabled_returns_true_even_when_occupied(self):
        """Independent coverage of the `enable_multiple_mapping` short-circuit:
        true bypasses the confirmed-destination and occupancy checks entirely,
        even for an occupied lane with no owner to swap with."""
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        lane = _make_lane("lane1")
        lane.prep_state = True
        lane.load_state = True
        lane.map = ["T9"]
        spool._confirmed_single_mapping_destinations = {"lane1"}
        assert spool._lane_available_for_mapping_pick(lane, "T0", False) is True

    def test_already_confirmed_destination_returns_false(self):
        """Independent coverage of the confirmed-destinations check in
        single-mapping mode."""
        spool = _make_spool()
        spool.enable_multiple_mapping = False
        lane = _make_lane("lane1")
        lane.prep_state = True
        lane.load_state = True
        lane.map = []
        spool._confirmed_single_mapping_destinations = {"lane1"}
        assert spool._lane_available_for_mapping_pick(lane, "T0", True) is False

    def test_has_owner_allows_occupied_lane_via_reciprocal_swap(self):
        """Independent coverage of the `has_owner` operand: with an owner to
        swap with, an occupied lane is still available, proving occupancy
        alone doesn't block the pick."""
        spool = _make_spool()
        spool.enable_multiple_mapping = False
        lane = _make_lane("lane1")
        lane.prep_state = True
        lane.load_state = True
        lane.map = ["T9"]
        spool._confirmed_single_mapping_destinations = set()
        assert spool._lane_available_for_mapping_pick(lane, "T0", True) is True

    def test_no_owner_and_occupied_by_other_command_returns_false(self):
        """The other half of the proof above: the identical occupied lane,
        with no owner to swap with, must be rejected."""
        spool = _make_spool()
        spool.enable_multiple_mapping = False
        lane = _make_lane("lane1")
        lane.prep_state = True
        lane.load_state = True
        lane.map = ["T9"]
        spool._confirmed_single_mapping_destinations = set()
        assert spool._lane_available_for_mapping_pick(lane, "T0", False) is False

    def test_no_owner_and_empty_lane_returns_true(self):
        """Independent coverage of the `lane.map` truthiness operand: with no
        owner, an empty (unoccupied) lane must still be available."""
        spool = _make_spool()
        spool.enable_multiple_mapping = False
        lane = _make_lane("lane1")
        lane.prep_state = True
        lane.load_state = True
        lane.map = []
        spool._confirmed_single_mapping_destinations = set()
        assert spool._lane_available_for_mapping_pick(lane, "T0", False) is True

    def test_no_owner_and_lane_holds_only_the_none_placeholder_returns_true(self):
        """Regression test: lane.map == ["NONE"] is AFC's own empty-map
        placeholder, not a real occupant. A first-time command with no owner
        must still be able to claim it, the same as a truly empty lane."""
        spool = _make_spool()
        spool.enable_multiple_mapping = False
        lane = _make_lane("lane1")
        lane.prep_state = True
        lane.load_state = True
        lane.map = ["NONE"]
        spool._confirmed_single_mapping_destinations = set()
        assert spool._lane_available_for_mapping_pick(lane, "T0", False) is True

    def test_no_owner_and_lane_already_maps_this_command_returns_true(self):
        """Independent coverage of the `lane.map != [map_cmd]` operand: a lane
        whose only mapping is already map_cmd itself isn't "occupied" by
        anything else, so it must still be available."""
        spool = _make_spool()
        spool.enable_multiple_mapping = False
        lane = _make_lane("lane1")
        lane.prep_state = True
        lane.load_state = True
        lane.map = ["T0"]
        spool._confirmed_single_mapping_destinations = set()
        assert spool._lane_available_for_mapping_pick(lane, "T0", False) is True


# ── _show_next_lane_mapping_prompt ───────────────────────────────────────────

class TestShowNextLaneMappingPrompt:
    def _make(self):
        spool = _make_spool()
        spool.afc.run_script = MagicMock()
        spool.afc.lanes = {}
        return spool

    def test_no_pending_prompts_ends_prompt_and_resumes_with_given_gcmd(self):
        spool = self._make()
        gcmd = _make_gcmd()
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            mock_prompt = mock_prompt_cls.return_value
            spool._show_next_lane_mapping_prompt(gcmd)
        mock_prompt_cls.assert_called_once_with(gcmd, spool.logger)
        mock_prompt.p_end.assert_called_once()
        spool.afc.run_script.assert_called_once_with("AFC_RESUME", gcmd=gcmd)

    def test_no_pending_prompts_resumes_with_the_literal_gcmd_it_was_given(self):
        """A literal AFCGcmd (e.g. from a reactor-timer-driven resync) must be
        threaded straight through to AFC_RESUME, not coerced to anything else."""
        spool = self._make()
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            spool._show_next_lane_mapping_prompt("callback")
        mock_prompt_cls.assert_called_once_with("callback", spool.logger)
        spool.afc.run_script.assert_called_once_with("AFC_RESUME", gcmd="callback")

    def test_no_candidates_in_single_mapping_mode_offers_switch_or_cancel(self):
        """Independent coverage of the `not loaded_candidates` operand: with no
        eligible lane left and single-mapping mode active, this must offer a
        choice between switching to multiple mapping and cancelling, rather
        than cancelling outright or showing a dialog with no buttons."""
        spool = self._make()
        spool.enable_multiple_mapping = False
        spool._pending_lane_mapping_prompts = {"T0": _make_lane("lane1")}
        spool._pending_lane_mapping_colors = {"T0": None}
        gcmd = _make_gcmd()
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            mock_prompt = mock_prompt_cls.return_value
            spool._show_next_lane_mapping_prompt(gcmd)
        mock_prompt_cls.assert_called_once_with(gcmd, spool.logger)
        mock_prompt.p_end.assert_not_called()
        spool.afc.run_script.assert_not_called()
        title, text, buttons, cancel, groups, footer_buttons = (
            mock_prompt.create_custom_p.call_args.args)
        assert title == "No lane left for T0"
        assert text == (
            "T0 has no loaded lane left to choose from in single-mapping mode. "
            "Switch to multiple mapping to continue, or cancel this print.")
        assert buttons is None
        assert cancel is False
        assert groups is None
        assert footer_buttons == [
            ("Cancel", "CANCEL_PRINT", "warning"),
            ("Switch to Multiple Mapping", "AFC_SNAPMAKER_SWITCH_TO_MULTIPLE_MAPPING", "primary"),
        ]
        assert spool.logger.messages == [(
            "warning",
            "No loaded lane is left to offer for T0: single-mapping mode doesn't have "
            "enough lanes loaded to cover every changed T(n)."
        )]

    def test_both_eligible_lanes_occupied_without_owner_offers_switch_instead_of_listing(self):
        """Regression test for the shared-helper fix: both ready lanes are
        already occupied by other commands, and pending T0 has no owner of
        its own to swap with. Before the fix, both would have been listed as
        candidates and only rejected on pick, leaving no escape route besides
        Cancel. The candidate list itself must now exclude them, triggering
        the switch-to-multiple-mapping offer instead."""
        spool = self._make()
        spool.enable_multiple_mapping = False
        lane_a = _make_lane("lane_a")
        lane_a.prep_state = True
        lane_a.load_state = True
        lane_a.map = ["T5"]
        lane_b = _make_lane("lane_b")
        lane_b.prep_state = True
        lane_b.load_state = True
        lane_b.map = ["T6"]
        spool.afc.lanes = {"lane_a": lane_a, "lane_b": lane_b}
        spool.afc.tool_cmds = {}
        spool._pending_lane_mapping_prompts = {"T0": _make_lane("lane1")}
        spool._pending_lane_mapping_colors = {"T0": None}
        gcmd = _make_gcmd()
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            mock_prompt = mock_prompt_cls.return_value
            spool._show_next_lane_mapping_prompt(gcmd)
        title, _text, buttons, _cancel, _groups, footer_buttons = (
            mock_prompt.create_custom_p.call_args.args)
        assert title == "No lane left for T0"
        assert buttons is None
        assert footer_buttons == [
            ("Cancel", "CANCEL_PRINT", "warning"),
            ("Switch to Multiple Mapping", "AFC_SNAPMAKER_SWITCH_TO_MULTIPLE_MAPPING", "primary"),
        ]
        assert spool.logger.messages == [(
            "warning",
            "No loaded lane is left to offer for T0: single-mapping mode doesn't have "
            "enough lanes loaded to cover every changed T(n)."
        )]

    def test_candidate_with_an_owner_is_listed_even_when_occupied(self):
        """The other half of the proof above: the identical occupied lane_a is
        still listed when T0 does have an owner of its own (a real swap is
        possible), proving occupancy alone isn't what excludes a lane."""
        spool = self._make()
        spool.enable_multiple_mapping = False
        lane_a = _make_lane("lane_a")
        lane_a.prep_state = True
        lane_a.load_state = True
        lane_a.map = ["T5"]
        lane_owner = _make_lane("lane_owner")
        lane_owner.prep_state = False
        lane_owner.load_state = False
        spool.afc.lanes = {"lane_a": lane_a, "lane_owner": lane_owner}
        spool.afc.tool_cmds = {"T0": "lane_owner"}
        spool._pending_lane_mapping_prompts = {"T0": _make_lane("lane1")}
        spool._pending_lane_mapping_colors = {"T0": None}
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            mock_prompt = mock_prompt_cls.return_value
            spool._show_next_lane_mapping_prompt(None)
        buttons = mock_prompt.create_custom_p.call_args.args[2]
        assert buttons == [
            ("lane_a", "AFC_SNAPMAKER_SELECT_LANE_MAP TOOL=T0 LANE=lane_a", "primary")]

    def test_no_candidates_in_multiple_mapping_mode_shows_an_empty_dialog(self):
        """Independent coverage of the `not self.enable_multiple_mapping`
        operand: with no eligible lane left but multiple-mapping mode active,
        this must still show the dialog (with no buttons) rather than
        cancelling, since the "out of lanes" scenario only applies to
        single-mapping mode."""
        spool = self._make()
        spool.enable_multiple_mapping = True
        spool._pending_lane_mapping_prompts = {"T0": _make_lane("lane1")}
        spool._pending_lane_mapping_colors = {"T0": None}
        gcmd = _make_gcmd()
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            mock_prompt = mock_prompt_cls.return_value
            spool._show_next_lane_mapping_prompt(gcmd)
        mock_prompt.create_custom_p.assert_called_once()
        buttons = mock_prompt.create_custom_p.call_args.args[2]
        assert buttons == []
        spool.afc.run_script.assert_not_called()
        assert spool.logger.messages == []

    def test_with_candidates_in_single_mapping_mode_shows_the_dialog(self):
        """Proves the `not loaded_candidates` operand isn't always true:
        single-mapping mode with a real candidate must still show the
        dialog rather than cancelling."""
        spool = self._make()
        spool.enable_multiple_mapping = False
        candidate = _make_lane("lane2")
        candidate.prep_state = True
        candidate.load_state = True
        spool.afc.lanes = {"lane2": candidate}
        spool._pending_lane_mapping_prompts = {"T0": _make_lane("lane1")}
        spool._pending_lane_mapping_colors = {"T0": None}
        gcmd = _make_gcmd()
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            mock_prompt = mock_prompt_cls.return_value
            spool._show_next_lane_mapping_prompt(gcmd)
        mock_prompt.create_custom_p.assert_called_once()
        buttons = mock_prompt.create_custom_p.call_args.args[2]
        assert buttons == [
            ("lane2", "AFC_SNAPMAKER_SELECT_LANE_MAP TOOL=T0 LANE=lane2", "primary")]
        spool.afc.run_script.assert_not_called()
        assert spool.logger.messages == []

    def test_title_and_text_for_first_pending_map_cmd(self):
        spool = self._make()
        # Multiple-mapping mode so an empty candidate list (no lane in afc.lanes
        # here) doesn't trip the single-mapping "out of lanes" cancel path this
        # test isn't about.
        spool.enable_multiple_mapping = True
        spool._pending_lane_mapping_prompts = {"T0": _make_lane("lane1")}
        spool._pending_lane_mapping_colors = {"T0": None}
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            mock_prompt = mock_prompt_cls.return_value
            spool._show_next_lane_mapping_prompt(None)
        title, text, _buttons, cancel, groups, footer_buttons = (
            mock_prompt.create_custom_p.call_args.args)
        assert title == "Select lane for T0"
        assert text == (
            "T0 was changed from the printer's screen or slicer. "
            "Select which loaded lane should be used for it.")
        assert cancel is False
        assert groups is None
        assert footer_buttons == [("Cancel", "CANCEL_PRINT", "warning")]

    def test_text_includes_expected_color_when_set(self):
        spool = self._make()
        spool.enable_multiple_mapping = True
        spool._pending_lane_mapping_prompts = {"T0": _make_lane("lane1")}
        spool._pending_lane_mapping_colors = {"T0": "#AABBCC"}
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            mock_prompt = mock_prompt_cls.return_value
            spool._show_next_lane_mapping_prompt(None)
        text = mock_prompt.create_custom_p.call_args.args[1]
        assert text == (
            "T0 was changed from the printer's screen or slicer. "
            "The extruder currently has #AABBCC filament loaded. "
            "Select which loaded lane should be used for it.")

    def _show_with_candidate(self, spool, prep_state, load_state):
        # Multiple-mapping mode so the "neither prepped nor loaded" case (an
        # empty candidate list) doesn't trip the single-mapping "out of
        # lanes" cancel path; this helper is about eligibility, not mode.
        spool.enable_multiple_mapping = True
        candidate = _make_lane("lane2")
        candidate.prep_state = prep_state
        candidate.load_state = load_state
        spool.afc.lanes = {"lane2": candidate}
        spool._pending_lane_mapping_prompts = {"T0": _make_lane("lane1")}
        spool._pending_lane_mapping_colors = {"T0": None}
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            mock_prompt = mock_prompt_cls.return_value
            spool._show_next_lane_mapping_prompt(None)
        return mock_prompt.create_custom_p.call_args.args[2]

    def test_candidate_excluded_when_only_prepped(self):
        """Independent coverage of the `load_state` operand of `prep_state and
        load_state`: prep alone must not be enough to offer a lane."""
        buttons = self._show_with_candidate(self._make(), prep_state=True, load_state=False)
        assert buttons == []

    def test_candidate_excluded_when_only_loaded(self):
        """Independent coverage of the `prep_state` operand: load alone must
        not be enough to offer a lane."""
        buttons = self._show_with_candidate(self._make(), prep_state=False, load_state=True)
        assert buttons == []

    def test_candidate_excluded_when_neither_prepped_nor_loaded(self):
        """Proves the `or` doesn't just always pass: neither operand true
        must exclude the lane."""
        buttons = self._show_with_candidate(self._make(), prep_state=False, load_state=False)
        assert buttons == []

    def test_candidate_included_when_prepped_and_loaded(self):
        buttons = self._show_with_candidate(self._make(), prep_state=True, load_state=True)
        assert buttons == [
            ("lane2", "AFC_SNAPMAKER_SELECT_LANE_MAP TOOL=T0 LANE=lane2", "primary")]

    def test_candidates_are_system_wide_not_scoped_to_a_toolhead(self):
        """All fully-loaded lanes are offered regardless of which extruder
        they currently feed, since the T(n) being resolved isn't tied to one
        specific toolhead."""
        spool = self._make()
        lane_a = _make_lane("lane_a", extruder_name="extruder", extruder_index=0)
        lane_a.prep_state = True
        lane_a.load_state = True
        lane_b = _make_lane("lane_b", extruder_name="extruder1", extruder_index=1)
        lane_b.prep_state = True
        lane_b.load_state = True
        spool.afc.lanes = {"lane_a": lane_a, "lane_b": lane_b}
        spool._pending_lane_mapping_prompts = {"T0": _make_lane("lane1")}
        spool._pending_lane_mapping_colors = {"T0": None}
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            mock_prompt = mock_prompt_cls.return_value
            spool._show_next_lane_mapping_prompt(None)
        buttons = mock_prompt.create_custom_p.call_args.args[2]
        assert [button[0] for button in buttons] == ["lane_a", "lane_b"]

    def test_button_label_includes_lane_color_when_set(self):
        spool = self._make()
        candidate = _make_lane("lane2")
        candidate.prep_state = True
        candidate.load_state = True
        candidate.color = "#ff0000"
        spool.afc.lanes = {"lane2": candidate}
        spool._pending_lane_mapping_prompts = {"T0": _make_lane("lane1")}
        spool._pending_lane_mapping_colors = {"T0": None}
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            mock_prompt = mock_prompt_cls.return_value
            spool._show_next_lane_mapping_prompt(None)
        buttons = mock_prompt.create_custom_p.call_args.args[2]
        assert buttons[0][0] == "lane2 (#FF0000)"

    def test_button_label_omits_color_when_lane_has_none(self):
        spool = self._make()
        candidate = _make_lane("lane2")
        candidate.prep_state = True
        candidate.load_state = True
        candidate.color = ""
        spool.afc.lanes = {"lane2": candidate}
        spool._pending_lane_mapping_prompts = {"T0": _make_lane("lane1")}
        spool._pending_lane_mapping_colors = {"T0": None}
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            mock_prompt = mock_prompt_cls.return_value
            spool._show_next_lane_mapping_prompt(None)
        buttons = mock_prompt.create_custom_p.call_args.args[2]
        assert buttons[0][0] == "lane2"

    def test_buttons_alternate_primary_and_secondary_style(self):
        spool = self._make()
        lanes = {}
        for i in range(3):
            lane = _make_lane(f"lane{i}")
            lane.prep_state = True
            lane.load_state = True
            lane.color = ""
            lanes[lane.name] = lane
        spool.afc.lanes = lanes
        spool._pending_lane_mapping_prompts = {"T0": _make_lane("lane1")}
        spool._pending_lane_mapping_colors = {"T0": None}
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            mock_prompt = mock_prompt_cls.return_value
            spool._show_next_lane_mapping_prompt(None)
        buttons = mock_prompt.create_custom_p.call_args.args[2]
        assert [button[2] for button in buttons] == ["primary", "secondary", "primary"]

    def test_button_command_targets_select_lane_map_with_tool_and_lane(self):
        spool = self._make()
        candidate = _make_lane("lane2")
        candidate.prep_state = True
        candidate.load_state = True
        candidate.color = ""
        spool.afc.lanes = {"lane2": candidate}
        spool._pending_lane_mapping_prompts = {"T3": _make_lane("lane1")}
        spool._pending_lane_mapping_colors = {"T3": None}
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            mock_prompt = mock_prompt_cls.return_value
            spool._show_next_lane_mapping_prompt(None)
        buttons = mock_prompt.create_custom_p.call_args.args[2]
        assert buttons[0][1] == "AFC_SNAPMAKER_SELECT_LANE_MAP TOOL=T3 LANE=lane2"


# ── cmd_AFC_SNAPMAKER_SELECT_LANE_MAP ────────────────────────────────────────

class TestCmdAfcSnapmakerSelectLaneMap:
    def _make(self):
        spool = _make_spool()
        spool._set_map = MagicMock()
        spool._show_next_lane_mapping_prompt = MagicMock()
        return spool

    def test_valid_pick_applies_map_and_advances_queue(self):
        spool = self._make()
        cur_lane = _make_lane("lane1")
        new_lane = _make_lane("lane2")
        new_lane.prep_state = True
        new_lane.load_state = True
        spool.afc.lanes = {"lane2": new_lane}
        spool._pending_lane_mapping_prompts = {"T0": cur_lane}
        spool._pending_lane_mapping_colors = {"T0": "#AABBCC"}
        gcmd = _make_gcmd(TOOL="T0", LANE="lane2")
        spool.cmd_AFC_SNAPMAKER_SELECT_LANE_MAP(gcmd)
        spool._set_map.assert_called_once_with(new_lane, cur_lane, "T0")
        spool.function.register_tool_macro.assert_not_called()
        spool._show_next_lane_mapping_prompt.assert_called_once_with(gcmd)
        assert spool._pending_lane_mapping_prompts == {}
        assert spool._pending_lane_mapping_colors == {}
        assert spool._confirmed_single_mapping_destinations == {"lane2"}

    def test_never_mapped_command_registers_a_tool_macro(self):
        """Independent coverage of the `cur_lane is None` operand for the
        register_tool_macro call: T0 has no owner of its own and tool_cmds
        has no live owner for it either, so it was never registered as a
        real gcode command and must be now. Also proves the pick actually
        advances the batch rather than just calling _set_map and stalling:
        T0 must leave the pending queue, lane2 must be confirmed, and the
        next prompt must be requested."""
        spool = self._make()
        new_lane = _make_lane("lane2")
        new_lane.prep_state = True
        new_lane.load_state = True
        spool.afc.lanes = {"lane2": new_lane}
        spool.afc.tool_cmds = {}
        spool._pending_lane_mapping_prompts = {"T0": None}
        spool._pending_lane_mapping_colors = {"T0": None}
        gcmd = _make_gcmd(TOOL="T0", LANE="lane2")
        spool.cmd_AFC_SNAPMAKER_SELECT_LANE_MAP(gcmd)
        spool._set_map.assert_called_once_with(new_lane, None, "T0")
        spool.function.register_tool_macro.assert_called_once_with("lane2", "T0")
        spool._show_next_lane_mapping_prompt.assert_called_once_with(gcmd)
        assert spool._pending_lane_mapping_prompts == {}
        assert spool._pending_lane_mapping_colors == {}
        assert spool._confirmed_single_mapping_destinations == {"lane2"}

    def test_destination_occupied_rejects_pick_when_no_reciprocal_owner(self):
        """T0 has no owner of its own, and the chosen lane is already occupied
        by T5 (its real current owner, per tool_cmds): picking it would
        silently orphan T5, so this must be rejected like any other invalid
        pick rather than overwriting lane2.map."""
        spool = self._make()
        occupied = _make_lane("lane2")
        occupied.prep_state = True
        occupied.load_state = True
        occupied.map = ["T5"]
        spool.afc.lanes = {"lane2": occupied}
        spool.afc.tool_cmds = {"T5": "lane2"}
        spool._pending_lane_mapping_prompts = {"T0": None}
        spool._pending_lane_mapping_colors = {"T0": None}
        gcmd = _make_gcmd(TOOL="T0", LANE="lane2")
        spool.cmd_AFC_SNAPMAKER_SELECT_LANE_MAP(gcmd)
        spool._set_map.assert_not_called()
        spool.function.register_tool_macro.assert_not_called()
        gcmd.respond_info.assert_called_once_with(
            "lane2 is not a valid lane for T0, pick another.")
        spool._show_next_lane_mapping_prompt.assert_called_once_with(gcmd)
        assert spool._pending_lane_mapping_prompts == {"T0": None}
        assert occupied.map == ["T5"]

    def test_reciprocal_swap_succeeds_even_when_destination_occupied(self):
        """Independent coverage of the `live_owner is None` operand within
        destination_occupied: T0 already has its own owner here, so picking
        an occupied lane is a normal swap, not a silent overwrite, and must
        still be allowed."""
        spool = self._make()
        own_owner = _make_lane("lane_own")
        occupied = _make_lane("lane2")
        occupied.prep_state = True
        occupied.load_state = True
        occupied.map = ["T5"]
        spool.afc.lanes = {"lane2": occupied, "lane_own": own_owner}
        spool.afc.tool_cmds = {"T0": "lane_own"}
        spool._pending_lane_mapping_prompts = {"T0": own_owner}
        spool._pending_lane_mapping_colors = {"T0": None}
        gcmd = _make_gcmd(TOOL="T0", LANE="lane2")
        spool.cmd_AFC_SNAPMAKER_SELECT_LANE_MAP(gcmd)
        spool._set_map.assert_called_once_with(occupied, own_owner, "T0")
        spool.function.register_tool_macro.assert_not_called()
        spool._show_next_lane_mapping_prompt.assert_called_once_with(gcmd)
        assert spool._pending_lane_mapping_prompts == {}
        assert spool._pending_lane_mapping_colors == {}
        assert spool._confirmed_single_mapping_destinations == {"lane2"}

    def test_unknown_map_cmd_returns_without_advancing_queue(self):
        """If the pending entry for TOOL has already been resolved/removed, this
        must not touch _set_map or re-show the queue."""
        spool = self._make()
        spool._pending_lane_mapping_prompts = {}
        spool._pending_lane_mapping_colors = {}
        gcmd = _make_gcmd(TOOL="T5", LANE="lane2")
        spool.cmd_AFC_SNAPMAKER_SELECT_LANE_MAP(gcmd)
        spool._set_map.assert_not_called()
        spool._show_next_lane_mapping_prompt.assert_not_called()

    def test_unknown_lane_keeps_tool_pending_and_re_shows_prompt(self):
        """An invalid LANE must not consume the pending entry: it stays
        queued so the same T(n) is re-offered for a retry."""
        spool = self._make()
        cur_lane = _make_lane("lane1")
        spool.afc.lanes = {}
        spool._pending_lane_mapping_prompts = {"T0": cur_lane}
        spool._pending_lane_mapping_colors = {"T0": "#AABBCC"}
        gcmd = _make_gcmd(TOOL="T0", LANE="ghost")
        spool.cmd_AFC_SNAPMAKER_SELECT_LANE_MAP(gcmd)
        spool._set_map.assert_not_called()
        gcmd.respond_info.assert_called_once_with(
            "ghost is not a valid lane for T0, pick another.")
        spool._show_next_lane_mapping_prompt.assert_called_once_with(gcmd)
        assert spool._pending_lane_mapping_prompts == {"T0": cur_lane}
        assert spool._pending_lane_mapping_colors == {"T0": "#AABBCC"}

    def test_ineligible_lane_keeps_tool_pending_and_re_shows_prompt(self):
        """A lane that exists but lost its filament after the dialog rendered
        (neither prepped nor loaded) must be rejected the same way as a
        nonexistent one."""
        spool = self._make()
        cur_lane = _make_lane("lane1")
        chosen = _make_lane("lane2")
        chosen.prep_state = False
        chosen.load_state = False
        spool.afc.lanes = {"lane2": chosen}
        spool._pending_lane_mapping_prompts = {"T0": cur_lane}
        spool._pending_lane_mapping_colors = {"T0": "#AABBCC"}
        gcmd = _make_gcmd(TOOL="T0", LANE="lane2")
        spool.cmd_AFC_SNAPMAKER_SELECT_LANE_MAP(gcmd)
        spool._set_map.assert_not_called()
        gcmd.respond_info.assert_called_once_with(
            "lane2 is not a valid lane for T0, pick another.")
        spool._show_next_lane_mapping_prompt.assert_called_once_with(gcmd)
        assert spool._pending_lane_mapping_prompts == {"T0": cur_lane}
        assert spool._pending_lane_mapping_colors == {"T0": "#AABBCC"}

    def test_reresolves_live_owner_when_an_earlier_pick_already_moved_it(self):
        """Independent coverage of the live-owner re-resolution: the captured
        cur_lane from batch start is stale once an earlier selection swapped
        this tool onto a different lane; the live owner from tool_cmds must
        be used instead."""
        spool = self._make()
        spool.enable_multiple_mapping = False
        stale_captured = _make_lane("lane_stale")
        live_owner = _make_lane("lane_live")
        new_lane = _make_lane("lane2")
        new_lane.prep_state = True
        new_lane.load_state = True
        spool.afc.lanes = {"lane2": new_lane, "lane_live": live_owner}
        spool.afc.tool_cmds = {"T0": "lane_live"}
        spool._pending_lane_mapping_prompts = {"T0": stale_captured}
        spool._pending_lane_mapping_colors = {"T0": None}
        gcmd = _make_gcmd(TOOL="T0", LANE="lane2")
        spool.cmd_AFC_SNAPMAKER_SELECT_LANE_MAP(gcmd)
        spool._set_map.assert_called_once_with(new_lane, live_owner, "T0")
        spool._show_next_lane_mapping_prompt.assert_called_once_with(gcmd)
        assert spool._pending_lane_mapping_prompts == {}
        assert spool._confirmed_single_mapping_destinations == {"lane2"}

    def test_falls_back_to_captured_owner_when_no_live_owner_is_found(self):
        """Independent coverage of the fallback: if tool_cmds doesn't resolve
        to a real lane at all, the originally captured owner is used."""
        spool = self._make()
        spool.enable_multiple_mapping = False
        captured = _make_lane("lane1")
        new_lane = _make_lane("lane2")
        new_lane.prep_state = True
        new_lane.load_state = True
        spool.afc.lanes = {"lane2": new_lane}
        spool.afc.tool_cmds = {}
        spool._pending_lane_mapping_prompts = {"T0": captured}
        spool._pending_lane_mapping_colors = {"T0": None}
        gcmd = _make_gcmd(TOOL="T0", LANE="lane2")
        spool.cmd_AFC_SNAPMAKER_SELECT_LANE_MAP(gcmd)
        spool._set_map.assert_called_once_with(new_lane, captured, "T0")
        spool._show_next_lane_mapping_prompt.assert_called_once_with(gcmd)
        assert spool._pending_lane_mapping_prompts == {}
        assert spool._confirmed_single_mapping_destinations == {"lane2"}

    def test_sequential_single_mapping_swaps_use_the_real_set_map_correctly(self):
        """Regression test for the reopened bug: T0 on lane_a, T1 on lane_b,
        T2 on lane_c, single-mapping mode. Selecting lane_b for T0 swaps T1
        onto lane_a; an attempt to also pick lane_b for T1 right after must be
        rejected by the confirmed-destination guard, proving it still applies
        once a real swap -- not just a first-time pick -- confirmed that lane.
        Selecting lane_c for T1 must then re-read T1's live owner (lane_a, not
        the stale captured lane_b) before swapping again. Hand-traced expected
        end state: T0->lane_b, T1->lane_c, T2->lane_a,
        with every lane's .map agreeing with afc.tool_cmds."""
        spool = _make_spool()
        spool._show_next_lane_mapping_prompt = MagicMock()
        spool.enable_multiple_mapping = False

        lane_a = _make_lane("lane_a")
        lane_a.map = ["T0"]
        lane_a.current_map = "T0"
        lane_a.prep_state = True
        lane_a.load_state = True
        lane_b = _make_lane("lane_b")
        lane_b.map = ["T1"]
        lane_b.current_map = "T1"
        lane_b.prep_state = True
        lane_b.load_state = True
        lane_c = _make_lane("lane_c")
        lane_c.map = ["T2"]
        lane_c.current_map = "T2"
        lane_c.prep_state = True
        lane_c.load_state = True
        spool.afc.lanes = {"lane_a": lane_a, "lane_b": lane_b, "lane_c": lane_c}
        spool.afc.tool_cmds = {"T0": "lane_a", "T1": "lane_b", "T2": "lane_c"}
        spool._pending_lane_mapping_prompts = {
            "T0": lane_a, "T1": lane_b, "T2": lane_c}
        spool._pending_lane_mapping_colors = {"T0": None, "T1": None, "T2": None}

        spool.cmd_AFC_SNAPMAKER_SELECT_LANE_MAP(_make_gcmd(TOOL="T0", LANE="lane_b"))
        # After step 1: T0->lane_b, T1->lane_a (swapped), T2 untouched.
        assert spool.afc.tool_cmds == {"T0": "lane_b", "T1": "lane_a", "T2": "lane_c"}
        assert lane_a.map == ["T1"]
        assert lane_b.map == ["T0"]
        assert lane_c.map == ["T2"]

        # lane_b was just confirmed for T0: picking it again for T1 must be rejected
        # by the confirmed-destination guard, not silently re-accepted.
        reject_gcmd = _make_gcmd(TOOL="T1", LANE="lane_b")
        spool.cmd_AFC_SNAPMAKER_SELECT_LANE_MAP(reject_gcmd)
        reject_gcmd.respond_info.assert_called_once_with(
            "lane_b is not a valid lane for T1, pick another.")
        assert "T1" in spool._pending_lane_mapping_prompts
        assert spool.afc.tool_cmds == {"T0": "lane_b", "T1": "lane_a", "T2": "lane_c"}
        assert lane_b.map == ["T0"]

        spool.cmd_AFC_SNAPMAKER_SELECT_LANE_MAP(_make_gcmd(TOOL="T1", LANE="lane_c"))

        assert spool.afc.tool_cmds == {"T0": "lane_b", "T1": "lane_c", "T2": "lane_a"}
        assert lane_a.map == ["T2"]
        assert lane_a.current_map == "T2"
        assert lane_b.map == ["T0"]
        assert lane_b.current_map == "T0"
        assert lane_c.map == ["T1"]
        assert lane_c.current_map == "T1"
        # Every lane's map agrees with tool_cmds: no lane claims a T(n) that
        # tool_cmds says belongs to a different lane.
        for lane in (lane_a, lane_b, lane_c):
            for map_cmd in lane.map:
                assert spool.afc.tool_cmds[map_cmd] == lane.name


# ── cmd_AFC_SNAPMAKER_SWITCH_TO_MULTIPLE_MAPPING ─────────────────────────────

class TestCmdAfcSnapmakerSwitchToMultipleMapping:
    def _make(self):
        spool = _make_spool()
        spool.afc.run_script = MagicMock()
        spool._show_next_lane_mapping_prompt = MagicMock()
        return spool

    def test_enables_multiple_mapping_via_the_real_macro(self):
        """Dispatches through AFC_ENABLE_MULTIPLE_MAPPING itself (not a
        duplicated flag flip), so that macro's own persistence/logging stays
        the single source of truth for what "enabled" means."""
        spool = self._make()
        spool._pending_lane_mapping_prompts = {}
        gcmd = _make_gcmd()
        spool.cmd_AFC_SNAPMAKER_SWITCH_TO_MULTIPLE_MAPPING(gcmd)
        spool.afc.run_script.assert_called_once_with(
            "AFC_ENABLE_MULTIPLE_MAPPING ENABLE=1", gcmd=gcmd)

    def test_resumes_the_prompt_when_a_batch_is_pending(self):
        """Independent coverage of the `self._pending_lane_mapping_prompts`
        operand: a stuck batch must be resumed after switching."""
        spool = self._make()
        spool._pending_lane_mapping_prompts = {"T0": _make_lane("lane1")}
        gcmd = _make_gcmd()
        spool.cmd_AFC_SNAPMAKER_SWITCH_TO_MULTIPLE_MAPPING(gcmd)
        spool._show_next_lane_mapping_prompt.assert_called_once_with(gcmd)

    def test_does_not_resume_the_prompt_when_no_batch_is_pending(self):
        """Proves the resume isn't unconditional: nothing to resume when
        neither a lane-mapping batch nor a collision batch is pending."""
        spool = self._make()
        spool._pending_lane_mapping_prompts = {}
        spool._pending_collision_changes = []
        gcmd = _make_gcmd()
        spool.cmd_AFC_SNAPMAKER_SWITCH_TO_MULTIPLE_MAPPING(gcmd)
        spool._show_next_lane_mapping_prompt.assert_not_called()
        spool.afc.run_script.assert_called_once_with(
            "AFC_ENABLE_MULTIPLE_MAPPING ENABLE=1", gcmd=gcmd)

    def test_queues_a_lane_mapping_picker_when_collision_changes_are_pending(self):
        """Independent coverage of the `self._pending_collision_changes`
        operand: a single-mapping collision held back for this button must
        hand off to the same per-T(n) picker the lane-mapping-prompt dead end
        uses, rather than auto-applying the single pre-collision resolution
        with no chance to confirm or reassign it. The destination lanes are
        explicitly still ready, independent coverage of the staleness
        recheck's `not_ready` operand being empty. Changes are given out of
        T(n) order to prove they're sorted before being queued."""
        spool = self._make()
        destination1 = _make_lane("lane2")
        destination1.prep_state = True
        destination1.load_state = True
        destination2 = _make_lane("lane3")
        destination2.prep_state = True
        destination2.load_state = True
        cur_lane1 = _make_lane("lane1")
        changes = [
            ("T10", cur_lane1, destination1, 0, MagicMock(), "color10"),
            ("T2", None, destination2, 1, MagicMock(), "color2"),
        ]
        spool._pending_lane_mapping_prompts = {}
        spool._pending_collision_changes = changes
        spool._confirmed_single_mapping_destinations = {"stale"}
        gcmd = _make_gcmd()
        call_order = []
        spool.afc.run_script = MagicMock(
            side_effect=lambda script, gcmd: call_order.append(("run_script", script)))
        spool._show_next_lane_mapping_prompt = MagicMock(
            side_effect=lambda gcmd: call_order.append(("show_next_lane_mapping_prompt",)))
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            mock_prompt = mock_prompt_cls.return_value
            spool.cmd_AFC_SNAPMAKER_SWITCH_TO_MULTIPLE_MAPPING(gcmd)
        mock_prompt_cls.assert_called_once_with(gcmd, spool.logger)
        mock_prompt.p_end.assert_called_once()
        assert spool._pending_collision_changes == []
        assert spool._pending_lane_mapping_prompts == {"T2": None, "T10": cur_lane1}
        assert list(spool._pending_lane_mapping_prompts.keys()) == ["T2", "T10"]
        assert spool._pending_lane_mapping_colors == {"T2": "color2", "T10": "color10"}
        assert spool._confirmed_single_mapping_destinations == set()
        # Recorded on one timeline so this actually fails if multiple mapping were
        # enabled only after the picker redrew, when the real picker would still
        # have filtered its choices as single-mapping mode.
        assert call_order == [
            ("run_script", "AFC_ENABLE_MULTIPLE_MAPPING ENABLE=1"),
            ("show_next_lane_mapping_prompt",),
        ]
        assert spool.logger.messages == []

    def test_cancels_instead_of_applying_when_a_destination_is_no_longer_ready(self):
        """Independent coverage of the `not_ready` operand being non-empty: a
        destination lane that lost its filament while the print sat paused
        must cancel the print instead of resuming toward an empty lane, and
        must not call _apply_resolved_changes or AFC_RESUME at all."""
        spool = self._make()
        spool._apply_resolved_changes = MagicMock()
        stale_destination = _make_lane("lane2")
        stale_destination.prep_state = False
        stale_destination.load_state = False
        changes = [("T0", _make_lane("lane1"), stale_destination, 0, MagicMock(), None)]
        spool._pending_lane_mapping_prompts = {}
        spool._pending_collision_changes = changes
        gcmd = _make_gcmd()
        with patch("extras.AFC_spool.AFCprompt") as mock_prompt_cls:
            mock_prompt = mock_prompt_cls.return_value
            spool.cmd_AFC_SNAPMAKER_SWITCH_TO_MULTIPLE_MAPPING(gcmd)
        mock_prompt.p_end.assert_called_once()
        spool._apply_resolved_changes.assert_not_called()
        assert spool._pending_collision_changes == []
        assert spool.afc.run_script.call_args_list == [
            (("AFC_ENABLE_MULTIPLE_MAPPING ENABLE=1",), {"gcmd": gcmd}),
            (("CANCEL_PRINT",), {"gcmd": gcmd}),
        ]
        assert spool.logger.messages == [(
            "error",
            "lane2 no longer has filament loaded. Cancelling this print, please "
            "restart it once the correct filament is loaded."
        )]

    def test_lane_mapping_prompt_takes_priority_over_collision_changes(self):
        """If somehow both ended up set, the lane-mapping prompt resume path
        is checked first and must be the one taken."""
        spool = self._make()
        spool._apply_resolved_changes = MagicMock()
        spool._pending_lane_mapping_prompts = {"T0": _make_lane("lane1")}
        spool._pending_collision_changes = [
            ("T1", _make_lane("lane3"), _make_lane("lane4"), 0, MagicMock(), None)]
        gcmd = _make_gcmd()
        spool.cmd_AFC_SNAPMAKER_SWITCH_TO_MULTIPLE_MAPPING(gcmd)
        spool._show_next_lane_mapping_prompt.assert_called_once_with(gcmd)
        spool._apply_resolved_changes.assert_not_called()


# ── cmd_AFC_SWAP_MAPPING ────────────────────────────────────────────────────────

class TestAfcSwapMapping:
    def test_from_equals_to_raises_and_does_not_swap(self):
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        lane1.map = ["T0"]
        lane1.current_map = "T0"
        spool.afc.lanes = {"lane1": lane1}
        gcmd = _make_gcmd(FROM="lane1", TO="lane1")
        with pytest.raises(Exception, match=r"FROM\(lane1\) TO\(lane1\) values are the same, not swapping\."):
            spool.cmd_AFC_SWAP_MAPPING(gcmd)
        assert lane1.map == ["T0"]
        assert lane1.current_map == "T0"

    def test_from_equals_to_case_insensitive_raises(self):
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        spool.afc.lanes = {"lane1": lane1}
        gcmd = _make_gcmd(FROM="Lane1", TO="lane1")
        with pytest.raises(Exception, match=r"FROM\(Lane1\) TO\(lane1\) values are the same, not swapping\."):
            spool.cmd_AFC_SWAP_MAPPING(gcmd)

    def test_from_lane_not_found_raises(self):
        spool = _make_spool()
        spool.afc.lanes = {"lane2": _make_lane("lane2")}
        gcmd = _make_gcmd(FROM="lane1", TO="lane2")
        with pytest.raises(Exception, match="Swapping from lane1 not found"):
            spool.cmd_AFC_SWAP_MAPPING(gcmd)

    def test_to_lane_not_found_raises(self):
        spool = _make_spool()
        spool.afc.lanes = {"lane1": _make_lane("lane1")}
        gcmd = _make_gcmd(FROM="lane1", TO="lane2")
        with pytest.raises(Exception, match="Swapping to lane2 not found"):
            spool.cmd_AFC_SWAP_MAPPING(gcmd)

    def test_swap_exchanges_map_and_current_map(self):
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        lane1.map = ["T0"]
        lane1.current_map = "T0"
        lane2 = _make_lane("lane2")
        lane2.map = ["T1", "T2"]
        lane2.current_map = "T1"
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
        gcmd = _make_gcmd(FROM="lane1", TO="lane2")
        spool.cmd_AFC_SWAP_MAPPING(gcmd)
        assert lane1.map == ["T1", "T2"]
        assert lane1.current_map == "T1"
        assert lane2.map == ["T0"]
        assert lane2.current_map == "T0"

    def test_swap_updates_tool_cmds_to_lane_names(self):
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        lane1.map = ["T0"]
        lane1.current_map = "T0"
        lane2 = _make_lane("lane2")
        lane2.map = ["T1", "T2"]
        lane2.current_map = "T1"
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
        spool.afc.tool_cmds = {"T0": "lane1", "T1": "lane2", "T2": "lane2"}
        gcmd = _make_gcmd(FROM="lane1", TO="lane2")
        spool.cmd_AFC_SWAP_MAPPING(gcmd)
        assert spool.afc.tool_cmds["T1"] == "lane1"
        assert spool.afc.tool_cmds["T2"] == "lane1"
        assert spool.afc.tool_cmds["T0"] == "lane2"

    def test_swap_skips_none_placeholder_in_tool_cmds(self):
        """A lane with no real mapping carries map=["NONE"]; that
        placeholder must not be written into tool_cmds."""
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        lane1.map = ["NONE"]
        lane1.current_map = None
        lane2 = _make_lane("lane2")
        lane2.map = ["T1"]
        lane2.current_map = "T1"
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
        spool.afc.tool_cmds = {"T1": "lane2"}
        gcmd = _make_gcmd(FROM="lane1", TO="lane2")
        spool.cmd_AFC_SWAP_MAPPING(gcmd)
        assert "NONE" not in spool.afc.tool_cmds

    def test_swap_skips_none_placeholder_landing_on_from_lane(self):
        """Same guard as above, but exercised for the FROM lane's post-swap
        list (i.e. the "NONE" placeholder originated from the TO lane)."""
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        lane1.map = ["T1"]
        lane1.current_map = "T1"
        lane2 = _make_lane("lane2")
        lane2.map = ["NONE"]
        lane2.current_map = None
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
        spool.afc.tool_cmds = {"T1": "lane1"}
        gcmd = _make_gcmd(FROM="lane1", TO="lane2")
        spool.cmd_AFC_SWAP_MAPPING(gcmd)
        assert "NONE" not in spool.afc.tool_cmds
        assert spool.afc.tool_cmds["T1"] == "lane2"

    def test_swap_calls_sync_extruder_map_table(self):
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        lane1.map = ["T0"]
        lane2 = _make_lane("lane2")
        lane2.map = ["T1"]
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
        spool.sync_extruder_map_table = MagicMock()
        gcmd = _make_gcmd(FROM="lane1", TO="lane2")
        spool.cmd_AFC_SWAP_MAPPING(gcmd)
        spool.sync_extruder_map_table.assert_called_once_with()

    def test_swap_sends_lane_data_for_both_lanes_and_saves(self):
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        lane1.map = ["T0"]
        lane2 = _make_lane("lane2")
        lane2.map = ["T1"]
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
        gcmd = _make_gcmd(FROM="lane1", TO="lane2")
        spool.cmd_AFC_SWAP_MAPPING(gcmd)
        lane1.send_lane_data.assert_called_once()
        lane2.send_lane_data.assert_called_once()
        spool.afc.save_vars.assert_called_once()


# ── cmd_AFC_ADD_MAPPING ─────────────────────────────────────────────────────────

class TestAfcAddMapping:
    def test_raises_when_multiple_mapping_disabled(self):
        spool = _make_spool()
        spool.enable_multiple_mapping = False
        gcmd = _make_gcmd(LANE="lane1", MAPPING="T1")
        with pytest.raises(Exception, match="Enable multiple mapping needs to be enabled"):
            spool.cmd_AFC_ADD_MAPPING(gcmd)

    def test_raises_when_lane_not_found(self):
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        spool.afc.lanes = {}
        gcmd = _make_gcmd(LANE="lane1", MAPPING="T1")
        with pytest.raises(Exception, match="lane1 is not a valid lane"):
            spool.cmd_AFC_ADD_MAPPING(gcmd)

    def test_adds_single_mapping(self):
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        spool.sync_extruder_map_table = MagicMock()
        lane1 = _make_lane("lane1")
        lane1.map = ["T0"]
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tool_cmds = {"T0": "lane1"}
        gcmd = _make_gcmd(LANE="lane1", MAPPING="T1")
        spool.cmd_AFC_ADD_MAPPING(gcmd)
        assert spool.afc.tool_cmds["T1"] == "lane1"
        assert lane1.map == ["T0", "T1"]
        spool.function.register_tool_macro.assert_called_once_with("lane1", "T1")
        lane1.send_lane_data.assert_called_once()
        spool.afc.save_vars.assert_called_once()
        # So snapmaker's print_task_config stops pointing the new T(n) at its
        # old extruder target until some other sync happens to run.
        spool.sync_extruder_map_table.assert_called_once_with()

    def test_adds_comma_separated_multiple_mappings(self):
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        lane1 = _make_lane("lane1")
        lane1.map = ["T0"]
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tool_cmds = {"T0": "lane1"}
        gcmd = _make_gcmd(LANE="lane1", MAPPING="T1,T2")
        spool.cmd_AFC_ADD_MAPPING(gcmd)
        assert spool.afc.tool_cmds["T1"] == "lane1"
        assert spool.afc.tool_cmds["T2"] == "lane1"
        assert lane1.map == ["T0", "T1", "T2"]

    def test_mapping_is_uppercased(self):
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        lane1 = _make_lane("lane1")
        lane1.map = []
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tool_cmds = {}
        gcmd = _make_gcmd(LANE="lane1", MAPPING="t1")
        spool.cmd_AFC_ADD_MAPPING(gcmd)
        assert "T1" in spool.afc.tool_cmds
        assert "t1" not in spool.afc.tool_cmds

    def test_skips_and_logs_error_when_mapping_already_exists(self):
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        lane1 = _make_lane("lane1")
        lane1.map = ["T0"]
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tool_cmds = {"T0": "lane1", "T1": "lane2"}
        gcmd = _make_gcmd(LANE="lane1", MAPPING="T1")
        spool.cmd_AFC_ADD_MAPPING(gcmd)
        # Existing mapping is untouched, not stolen from lane2
        assert spool.afc.tool_cmds["T1"] == "lane2"
        assert lane1.map == ["T0"]
        spool.afc.error.AFC_error.assert_called_once_with(
            "Cannot map T1 to lane1, as mapping already exists.", False
        , gcmd=gcmd)

    def test_skips_and_logs_error_when_mapping_is_not_t_number_format(self):
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        lane1 = _make_lane("lane1")
        lane1.map = ["T0"]
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tool_cmds = {"T0": "lane1"}
        gcmd = _make_gcmd(LANE="lane1", MAPPING="CUSTOM_LANE")
        spool.cmd_AFC_ADD_MAPPING(gcmd)
        assert "CUSTOM_LANE" not in spool.afc.tool_cmds
        assert lane1.map == ["T0"]
        spool.afc.error.AFC_error.assert_called_once_with(
            "'CUSTOM_LANE' is not a valid mapping, expect T(n) format.", False
        , gcmd=gcmd)


# ── cmd_AFC_REMOVE_MAPPING ───────────────────────────────────────────────────────

class TestAfcRemoveMapping:
    def test_raises_when_multiple_mapping_disabled(self):
        spool = _make_spool()
        spool.enable_multiple_mapping = False
        gcmd = _make_gcmd(MAPPING="T1")
        with pytest.raises(Exception, match="Enable multiple mapping needs to be enabled"):
            spool.cmd_AFC_REMOVE_MAPPING(gcmd)

    def test_removes_existing_mapping(self):
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        spool.sync_extruder_map_table = MagicMock()
        lane1 = _make_lane("lane1")
        lane1.map = ["T0", "T1"]
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tool_cmds = {"T0": "lane1", "T1": "lane1"}
        gcmd = _make_gcmd(MAPPING="T1")
        spool.cmd_AFC_REMOVE_MAPPING(gcmd)
        assert "T1" not in spool.afc.tool_cmds
        assert lane1.map == ["T0"]
        lane1.send_lane_data.assert_called_once()
        # MockGcode.register_command records into _commands rather than being a Mock
        assert spool.gcode._commands.get("T1") is None
        assert "T1" in spool.gcode._commands
        spool.afc.save_vars.assert_called_once()
        # So snapmaker's print_task_config stops pointing the removed T(n) at
        # its old extruder target until some other sync happens to run.
        spool.sync_extruder_map_table.assert_called_once_with()

    def test_removing_active_mapping_falls_back_to_next_remaining_entry(self):
        """lane_obj.current_map == m -> current_map is refreshed to the
        lane's next remaining mapping."""
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        lane1 = _make_lane("lane1")
        lane1.map = ["T0", "T1"]
        lane1.current_map = "T1"
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tool_cmds = {"T0": "lane1", "T1": "lane1"}
        gcmd = _make_gcmd(MAPPING="T1")
        spool.cmd_AFC_REMOVE_MAPPING(gcmd)
        assert lane1.current_map == "T0"

    def test_removing_active_mapping_falls_back_to_empty_when_no_mappings_remain(self):
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        lane1 = _make_lane("lane1")
        lane1.map = ["T0"]
        lane1.current_map = "T0"
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tool_cmds = {"T0": "lane1"}
        gcmd = _make_gcmd(MAPPING="T0")
        spool.cmd_AFC_REMOVE_MAPPING(gcmd)
        assert lane1.current_map == ""

    def test_removing_inactive_mapping_leaves_current_map_unchanged(self):
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        lane1 = _make_lane("lane1")
        lane1.map = ["T0", "T1"]
        lane1.current_map = "T0"
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tool_cmds = {"T0": "lane1", "T1": "lane1"}
        gcmd = _make_gcmd(MAPPING="T1")
        spool.cmd_AFC_REMOVE_MAPPING(gcmd)
        assert lane1.current_map == "T0"

    def test_removes_multiple_comma_separated_mappings(self):
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        lane1 = _make_lane("lane1")
        lane1.map = ["T0", "T1", "T2"]
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.tool_cmds = {"T0": "lane1", "T1": "lane1", "T2": "lane1"}
        gcmd = _make_gcmd(MAPPING="T1,T2")
        spool.cmd_AFC_REMOVE_MAPPING(gcmd)
        assert "T1" not in spool.afc.tool_cmds
        assert "T2" not in spool.afc.tool_cmds
        assert lane1.map == ["T0"]

    def test_logs_error_and_skips_unregister_for_nonexistent_mapping(self):
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        spool.afc.tool_cmds = {}
        gcmd = _make_gcmd(MAPPING="T9")
        spool.cmd_AFC_REMOVE_MAPPING(gcmd)
        spool.afc.error.AFC_error.assert_called_once_with(
            "Mapping T9 does not exist", False, gcmd=gcmd)
        assert "T9" not in spool.gcode._commands

    def test_missing_lane_object_still_unregisters_command(self):
        """tool_cmds can reference a lane name that's no longer in afc.lanes;
        the gcode command should still be torn down."""
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        spool.afc.lanes = {}
        spool.afc.tool_cmds = {"T1": "missing_lane"}
        gcmd = _make_gcmd(MAPPING="T1")
        spool.cmd_AFC_REMOVE_MAPPING(gcmd)
        assert "T1" not in spool.afc.tool_cmds
        assert spool.gcode._commands.get("T1") is None
        assert "T1" in spool.gcode._commands


# ── cmd_AFC_ENABLE_MULTIPLE_MAPPING ─────────────────────────────────────────────

class TestAfcEnableMultipleMapping:
    def test_enable_sets_flag_true(self):
        spool = _make_spool()
        spool.enable_multiple_mapping = False
        gcmd = _make_gcmd(ENABLE=1)
        spool.cmd_AFC_ENABLE_MULTIPLE_MAPPING(gcmd)
        assert spool.enable_multiple_mapping is True
        spool.function.ConfigRewrite.assert_called_once_with(
            "AFC", "enable_multiple_mapping", True
        )

    def test_disable_sets_flag_false(self):
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        gcmd = _make_gcmd(ENABLE=0)
        spool.cmd_AFC_ENABLE_MULTIPLE_MAPPING(gcmd)
        assert spool.enable_multiple_mapping is False
        spool.function.ConfigRewrite.assert_called_once_with(
            "AFC", "enable_multiple_mapping", False
        )

    def test_default_enable_value_is_disable(self):
        """Covers ENABLE defaulting to 0 when the param is omitted."""
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        gcmd = _make_gcmd()
        spool.cmd_AFC_ENABLE_MULTIPLE_MAPPING(gcmd)
        assert spool.enable_multiple_mapping is False

    def test_disable_resets_mapping(self):
        spool = _make_spool()
        spool.enable_multiple_mapping = True
        spool._reset_mapping = MagicMock()
        gcmd = _make_gcmd(ENABLE=0)
        spool.cmd_AFC_ENABLE_MULTIPLE_MAPPING(gcmd)
        spool._reset_mapping.assert_called_once_with()

    def test_enable_does_not_reset_mapping(self):
        spool = _make_spool()
        spool.enable_multiple_mapping = False
        spool._reset_mapping = MagicMock()
        gcmd = _make_gcmd(ENABLE=1)
        spool.cmd_AFC_ENABLE_MULTIPLE_MAPPING(gcmd)
        spool._reset_mapping.assert_not_called()



# ── register_commands ─────────────────────────────────────────────────────────

def _make_spool_for_register_commands(show_macros=True):
    """Build an AFCSpool through the real __init__, ready for register_commands()."""
    from tests.conftest import MockAFC, MockConfig, MockPrinter

    afc = MockAFC()
    afc.show_macros = show_macros
    printer = MockPrinter(afc=afc)
    config = MockConfig(name="AFC_Spool", printer=printer)
    spool = AFCSpool(config)
    return spool, afc


class TestRegisterCommands:
    def test_stores_afc_function_and_enable_multiple_mapping(self):
        spool, afc = _make_spool_for_register_commands()
        afc.enable_multiple_mapping = True
        spool.register_commands(afc)
        assert spool.afc is afc
        assert spool.function is afc.function
        assert spool.enable_multiple_mapping is True

    def test_afc_swap_mapping_registered_without_show_macros(self):
        """AFC_SWAP_MAPPING is an internal command invoked by
        _perform_infinite_runout, not a user-facing macro, so it must always
        register with show_macros=False regardless of afc.show_macros."""
        spool, afc = _make_spool_for_register_commands(show_macros=True)
        spool.register_commands(afc)
        calls = afc.function.register_commands.call_args_list
        swap_call = next(c for c in calls if c.args[1] == "AFC_SWAP_MAPPING")
        assert swap_call.args[0] is False

    def test_add_and_remove_mapping_use_show_macros_true(self):
        spool, afc = _make_spool_for_register_commands(show_macros=True)
        spool.register_commands(afc)
        calls = afc.function.register_commands.call_args_list
        names = {c.args[1]: c.args[0] for c in calls}
        assert names["AFC_ADD_MAPPING"] is True
        assert names["AFC_REMOVE_MAPPING"] is True
        assert names["AFC_ENABLE_MULTIPLE_MAPPING"] is True

    def test_add_and_remove_mapping_use_show_macros_false(self):
        """Proves afc.show_macros is actually threaded through rather than
        hardcoded, by driving it to the opposite value from the true case."""
        spool, afc = _make_spool_for_register_commands(show_macros=False)
        spool.register_commands(afc)
        calls = afc.function.register_commands.call_args_list
        names = {c.args[1]: c.args[0] for c in calls}
        assert names["AFC_ADD_MAPPING"] is False
        assert names["AFC_REMOVE_MAPPING"] is False
        assert names["AFC_ENABLE_MULTIPLE_MAPPING"] is False


# ── cmd_SET_COLOR ──────────────────────────────────────────────────────────────

class TestSetColor:
    def _run(self, **params):
        spool = _make_spool()
        lane = _make_lane("lane1")
        spool.afc.lanes = {"lane1": lane}
        spool.set_snapmaker_filament_params = MagicMock()
        spool.cmd_SET_COLOR(_make_gcmd(LANE="lane1", **params))
        self.spool = spool
        return lane

    def test_colors_set_multi_color(self):
        lane = self._run(COLOR="#FFD700", COLORS="#FFD700,#C0C0C0", COLOR_MODE="COAXIAL")
        assert lane.color == "#FFD700"
        assert lane.multi_color == ["FFD700", "C0C0C0"]
        assert lane.color_mode == "coaxial"

    def test_colors_without_color_use_first_entry(self):
        lane = self._run(COLORS="AABBCC, 001122")
        assert lane.color == "#AABBCC"
        assert lane.multi_color == ["AABBCC", "001122"]
        assert lane.color_mode == "gradient"

    def test_explicit_color_kept_with_colors(self):
        lane = self._run(COLOR="112233", COLORS="AABBCC,001122")
        assert lane.color == "#112233"
        assert lane.multi_color == ["AABBCC", "001122"]
        assert lane.color_mode == "gradient"

    def test_unknown_color_mode_falls_back_to_gradient(self):
        lane = self._run(COLORS="AABBCC,001122", COLOR_MODE="striped")
        assert lane.color_mode == "gradient"
        assert self.spool.logger.messages == [("info", "Unknown COLOR_MODE striped, using gradient")]

    def test_single_entry_colors_is_one_color(self):
        lane = self._run(COLORS="AABBCC")
        assert lane.color == "#AABBCC"
        assert lane.multi_color == []
        assert lane.color_mode == ""

    def test_color_alone_returns_to_one_color(self):
        spool = _make_spool()
        lane = _make_lane("lane1")
        lane.multi_color = ["AABBCC", "001122"]
        lane.color_mode = "coaxial"
        spool.afc.lanes = {"lane1": lane}
        spool.set_snapmaker_filament_params = MagicMock()
        spool.cmd_SET_COLOR(_make_gcmd(LANE="lane1", COLOR="00FF00"))
        assert lane.color == "#00FF00"
        assert lane.multi_color == []
        assert lane.color_mode == ""

    def test_set_color_updates_lane_color(self):
        spool = _make_spool()
        lane = _make_lane("lane1")
        spool.afc.lanes = {"lane1": lane}
        spool.set_snapmaker_filament_params = MagicMock()
        gcmd = _make_gcmd(LANE="lane1", COLOR="#FF0000")
        spool.cmd_SET_COLOR(gcmd)
        assert lane.color == "#FF0000"
        spool.set_snapmaker_filament_params.assert_called_once()
    
    def test_set_led(self):
        spool = _make_spool()
        spool.set_snapmaker_filament_params = MagicMock()
        lane = _make_lane("lane1")
        lane.unit = "test"
        spool.afc.units[lane.unit] = lane.unit_obj
        lane.load_state = True
        spool.afc.lanes = {"lane1": lane}
        gcmd = _make_gcmd(LANE="lane1", COLOR="#FF0000")
        spool.cmd_SET_COLOR(gcmd)
        lane.unit_obj.lane_loaded.assert_called_once_with(lane, force=True, gcmd=gcmd)
        

    def test_not_set_led_lane_loaded_not_lane_in_unit(self):
        spool = _make_spool()
        spool.set_snapmaker_filament_params = MagicMock()
        lane = _make_lane("lane1")
        spool.afc.lanes = {"lane1": lane}
        lane.unit = "test"
        lane.load_state = True
        gcmd = _make_gcmd(LANE="lane1", COLOR="#FF0000")
        spool.cmd_SET_COLOR(gcmd)
        spool.afc.function.afc_led.assert_not_called()

    def test_not_set_led_not_lane_loaded_lane_in_unit(self):
        spool = _make_spool()
        spool.set_snapmaker_filament_params = MagicMock()
        lane = _make_lane("lane1")
        spool.afc.lanes = {"lane1": lane}
        lane.unit = "test"
        spool.afc.units[lane.unit] = lane.unit_obj
        lane.load_state = False
        gcmd = _make_gcmd(LANE="lane1", COLOR="#FF0000")
        spool.cmd_SET_COLOR(gcmd)
        spool.afc.function.afc_led.assert_not_called()

    def test_set_color_saves_vars(self):
        spool = _make_spool()
        lane = _make_lane("lane1")
        spool.afc.lanes = {"lane1": lane}
        spool.afc.save_vars = MagicMock()
        gcmd = _make_gcmd(LANE="lane1", COLOR="red")
        spool.cmd_SET_COLOR(gcmd)
        spool.afc.save_vars.assert_called()

    def test_no_lane_param_logs_info(self):
        """lane is None → log info + return."""
        spool = _make_spool()
        gcmd = _make_gcmd()  # no LANE key
        spool.cmd_SET_COLOR(gcmd)
        assert spool.logger.messages == [("info", "No LANE Defined")]

    def test_lane_not_in_lanes_logs_info(self):
        """lane not in lanes dict → log info + return."""
        spool = _make_spool()
        spool.afc.lanes = {}
        gcmd = _make_gcmd(LANE="ghost", COLOR="FF0000")
        spool.cmd_SET_COLOR(gcmd)
        assert spool.logger.messages == [("info", "ghost Unknown")]


# ── cmd_SET_MATERIAL ───────────────────────────────────────────────────────────

class TestSetMaterial:
    def test_set_material_updates_lane_material(self):
        spool = _make_spool()
        lane = _make_lane("lane1")
        spool.afc.lanes = {"lane1": lane}
        spool.set_snapmaker_filament_params = MagicMock()
        gcmd = _make_gcmd(LANE="lane1", MATERIAL="PLA")
        spool.cmd_SET_MATERIAL(gcmd)
        assert lane.material == "PLA"
        spool.set_snapmaker_filament_params.assert_called_once()

    def test_set_material_saves_vars(self):
        spool = _make_spool()
        lane = _make_lane("lane1")
        spool.afc.lanes = {"lane1": lane}
        spool.afc.save_vars = MagicMock()
        gcmd = _make_gcmd(LANE="lane1", MATERIAL="ABS")
        spool.cmd_SET_MATERIAL(gcmd)
        spool.afc.save_vars.assert_called()

    def test_no_lane_param_logs_info(self):
        """lane is None → log info + return."""
        spool = _make_spool()
        gcmd = _make_gcmd()  # no LANE key
        spool.cmd_SET_MATERIAL(gcmd)
        assert spool.logger.messages == [("info", "No LANE Defined")]

    def test_lane_not_in_lanes_logs_info(self):
        """lane not in lanes → log info + return."""
        spool = _make_spool()
        spool.afc.lanes = {}
        gcmd = _make_gcmd(LANE="ghost", MATERIAL="PLA")
        spool.cmd_SET_MATERIAL(gcmd)
        assert spool.logger.messages == [("info", "ghost Unknown")]

    def test_with_density_sets_filament_density(self):
        """density is not None → sets cur_lane.filament_density."""
        spool = _make_spool()
        lane = _make_lane("lane1")
        spool.afc.lanes = {"lane1": lane}
        gcmd = _make_gcmd(LANE="lane1", MATERIAL="PLA", DENSITY=1.24)
        spool.cmd_SET_MATERIAL(gcmd)
        assert lane.filament_density == 1.24


# ── cmd_SET_FILAMENT_INFO ──────────────────────────────────────────────────────

class TestSetFilamentInfo:
    def _setup(self, vendor="", name=""):
        spool = _make_spool()
        lane = _make_lane("lane1")
        lane.spool_vendor = vendor
        lane.filament_name = name
        spool.afc.lanes = {"lane1": lane}
        spool.afc.save_vars = MagicMock()
        spool.set_snapmaker_filament_params = MagicMock()
        return spool, lane

    def test_sets_vendor_and_name(self):
        spool, lane = self._setup()
        gcmd = _make_gcmd(LANE="lane1", VENDOR="Polymaker", NAME="PolyTerra PLA")
        spool.cmd_SET_FILAMENT_INFO(gcmd)
        assert lane.spool_vendor == "Polymaker"
        assert lane.filament_name == "PolyTerra PLA"
        assert spool.logger.messages == []

    def test_sends_lane_data_saves_vars_and_updates_snapmaker(self):
        spool, lane = self._setup()
        gcmd = _make_gcmd(LANE="lane1", VENDOR="Elegoo", NAME="PLA")
        spool.cmd_SET_FILAMENT_INFO(gcmd)
        lane.send_lane_data.assert_called_once_with()
        spool.afc.save_vars.assert_called_once_with()
        spool.set_snapmaker_filament_params.assert_called_once_with(lane)

    def test_vendor_only_keeps_existing_name(self):
        spool, lane = self._setup(vendor="Old", name="Keep Me")
        gcmd = _make_gcmd(LANE="lane1", VENDOR="Elegoo")
        spool.cmd_SET_FILAMENT_INFO(gcmd)
        assert lane.spool_vendor == "Elegoo"
        assert lane.filament_name == "Keep Me"

    def test_name_only_keeps_existing_vendor(self):
        spool, lane = self._setup(vendor="Keep Me", name="Old")
        gcmd = _make_gcmd(LANE="lane1", NAME="PLA+")
        spool.cmd_SET_FILAMENT_INFO(gcmd)
        assert lane.spool_vendor == "Keep Me"
        assert lane.filament_name == "PLA+"

    def test_empty_values_clear_fields(self):
        spool, lane = self._setup(vendor="Old", name="Old Name")
        gcmd = _make_gcmd(LANE="lane1", VENDOR="", NAME="")
        spool.cmd_SET_FILAMENT_INFO(gcmd)
        assert lane.spool_vendor == ""
        assert lane.filament_name == ""

    def test_sets_filament_id(self):
        spool, lane = self._setup()
        lane.filament_id = ""
        gcmd = _make_gcmd(LANE="lane1", FILAMENT_ID="OFDSrzZ8")
        spool.cmd_SET_FILAMENT_INFO(gcmd)
        assert lane.filament_id == "OFDSrzZ8"
        assert spool.logger.messages == []

    def test_vendor_and_name_keep_existing_filament_id(self):
        spool, lane = self._setup()
        lane.filament_id = "OFDSrzZ8"
        gcmd = _make_gcmd(LANE="lane1", VENDOR="Elegoo", NAME="PLA")
        spool.cmd_SET_FILAMENT_INFO(gcmd)
        assert lane.filament_id == "OFDSrzZ8"

    def test_filament_id_only_keeps_existing_vendor_and_name(self):
        spool, lane = self._setup(vendor="Keep Me", name="Keep Me Too")
        lane.filament_id = "Old"
        gcmd = _make_gcmd(LANE="lane1", FILAMENT_ID="OFDSrzZ8")
        spool.cmd_SET_FILAMENT_INFO(gcmd)
        assert lane.spool_vendor == "Keep Me"
        assert lane.filament_name == "Keep Me Too"
        assert lane.filament_id == "OFDSrzZ8"

    def test_empty_filament_id_clears_it(self):
        spool, lane = self._setup()
        lane.filament_id = "OFDSrzZ8"
        gcmd = _make_gcmd(LANE="lane1", FILAMENT_ID="")
        spool.cmd_SET_FILAMENT_INFO(gcmd)
        assert lane.filament_id == ""

    def test_filament_id_counts_an_edit(self):
        spool, lane = self._setup()
        spool.cmd_SET_FILAMENT_INFO(_make_gcmd(LANE="lane1", FILAMENT_ID="OFDSrzZ8"))
        spool.cmd_SET_FILAMENT_INFO(_make_gcmd(LANE="lane1", FILAMENT_ID=""))
        assert spool._filament_id_edits == {"lane1": 2}

    def test_vendor_and_name_count_no_filament_id_edit(self):
        spool, lane = self._setup()
        spool.cmd_SET_FILAMENT_INFO(_make_gcmd(LANE="lane1", VENDOR="Elegoo", NAME="PLA"))
        assert spool._filament_id_edits == {}

    def test_no_lane_param_raises_gcmd_error(self):
        spool, lane = self._setup(vendor="Old", name="Old Name")
        gcmd = _make_gcmd(VENDOR="Elegoo")
        with pytest.raises(Exception):
            spool.cmd_SET_FILAMENT_INFO(gcmd)
        assert lane.spool_vendor == "Old"
        assert lane.filament_name == "Old Name"
        spool.afc.save_vars.assert_not_called()
        assert spool.logger.messages == []

    def test_lane_not_in_lanes_logs_info(self):
        spool = _make_spool()
        spool.afc.lanes = {}
        spool.afc.save_vars = MagicMock()
        gcmd = _make_gcmd(LANE="ghost", VENDOR="Elegoo", NAME="PLA")
        spool.cmd_SET_FILAMENT_INFO(gcmd)
        assert spool.logger.messages == [("info", "ghost Unknown")]
        spool.afc.save_vars.assert_not_called()


# ── cmd_SET_WEIGHT ─────────────────────────────────────────────────────────────

class TestSetWeight:
    def test_set_weight_updates_lane_weight(self):
        spool = _make_spool()
        lane = _make_lane("lane1")
        spool.afc.lanes = {"lane1": lane}
        gcmd = _make_gcmd(LANE="lane1", WEIGHT=250)
        spool.cmd_SET_WEIGHT(gcmd)
        assert lane.weight == 250

    def test_calls_send_lane_data(self):
        spool = _make_spool()
        lane = _make_lane("lane1")
        spool.afc.lanes = {"lane1": lane}
        gcmd = _make_gcmd(LANE="lane1", WEIGHT=250)
        spool.cmd_SET_WEIGHT(gcmd)
        lane.send_lane_data.assert_called()

    def test_set_weight_invalid_lane_logs_info(self):
        spool = _make_spool()
        spool.afc.lanes = {}
        gcmd = _make_gcmd(LANE="missing", WEIGHT=100)
        spool.cmd_SET_WEIGHT(gcmd)
        assert spool.logger.messages == [("info", "missing Unknown")]

    def test_no_lane_param_logs_info(self):
        """lane is None → log info + return."""
        spool = _make_spool()
        gcmd = _make_gcmd()  # no LANE key
        spool.cmd_SET_WEIGHT(gcmd)
        assert spool.logger.messages == [("info", "No LANE Defined")]


# ── cmd_AFC_SET_SPOOL_TEMP ─────────────────────────────────────────────────────

class TestAFCSetSpoolTemp:
    def test_sets_bed_and_extruder_temp(self):
        spool = _make_spool()
        lane = _make_lane("lane1")
        spool.afc.lanes = {"lane1": lane}
        gcmd = _make_gcmd(LANE="lane1", BED_TEMP=70, EXTRUDER_TEMP=230)
        spool.cmd_AFC_SET_SPOOL_TEMP(gcmd)
        assert lane.bed_temp == 70
        assert lane.extruder_temp == 230

    def test_keeps_existing_temps_when_not_provided(self):
        spool = _make_spool()
        lane = _make_lane("lane1")
        lane.bed_temp = 60
        lane.extruder_temp = 210
        spool.afc.lanes = {"lane1": lane}
        gcmd = _make_gcmd(LANE="lane1")
        spool.cmd_AFC_SET_SPOOL_TEMP(gcmd)
        assert lane.bed_temp == 60
        assert lane.extruder_temp == 210

    def test_saves_vars(self):
        spool = _make_spool()
        lane = _make_lane("lane1")
        spool.afc.lanes = {"lane1": lane}
        spool.afc.save_vars = MagicMock()
        gcmd = _make_gcmd(LANE="lane1", BED_TEMP=60, EXTRUDER_TEMP=210)
        spool.cmd_AFC_SET_SPOOL_TEMP(gcmd)
        spool.afc.save_vars.assert_called()

    def test_calls_send_lane_data(self):
        spool = _make_spool()
        lane = _make_lane("lane1")
        spool.afc.lanes = {"lane1": lane}
        gcmd = _make_gcmd(LANE="lane1", BED_TEMP=60, EXTRUDER_TEMP=210)
        spool.cmd_AFC_SET_SPOOL_TEMP(gcmd)
        lane.send_lane_data.assert_called()

    def test_no_lane_param_logs_info(self):
        spool = _make_spool()
        gcmd = _make_gcmd()
        spool.cmd_AFC_SET_SPOOL_TEMP(gcmd)
        assert spool.logger.messages == [
            ("info", "No LANE parameter provided, please specify a valid LANE parameter.")
        ]

    def test_unknown_lane_logs_info(self):
        spool = _make_spool()
        spool.afc.lanes = {}
        gcmd = _make_gcmd(LANE="ghost", BED_TEMP=60, EXTRUDER_TEMP=210)
        spool.cmd_AFC_SET_SPOOL_TEMP(gcmd)
        assert spool.logger.messages == [("info", "ghost Unknown")]


# ── cmd_SET_RUNOUT ─────────────────────────────────────────────────────────────

class TestSetRunout:
    def test_set_runout_assigns_runout_lane(self):
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        lane2 = _make_lane("lane2")
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
        gcmd = _make_gcmd(LANE="lane1", RUNOUT="lane2")
        spool.cmd_SET_RUNOUT(gcmd)
        assert lane1.runout_lane == "lane2"

    def test_set_runout_saves_vars(self):
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        lane2 = _make_lane("lane2")
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
        spool.afc.save_vars = MagicMock()
        gcmd = _make_gcmd(LANE="lane1", RUNOUT="lane2")
        spool.cmd_SET_RUNOUT(gcmd)
        spool.afc.save_vars.assert_called()

    def test_no_lane_param_logs_info(self):
        """lane is None → log info + return."""
        spool = _make_spool()
        gcmd = _make_gcmd()  # no LANE key
        spool.cmd_SET_RUNOUT(gcmd)
        assert spool.logger.messages == [("info", "No LANE Defined")]

    def test_lane_equals_runout_logs_error(self):
        """lane == runout → log error + return."""
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        spool.afc.lanes = {"lane1": lane1}
        gcmd = _make_gcmd(LANE="lane1", RUNOUT="lane1")
        spool.cmd_SET_RUNOUT(gcmd)
        assert spool.logger.messages == [
            ("error", "Lane(lane1) and runout(lane1) cannot be the same")
        ]

    def test_lane_not_in_lanes_logs_error(self):
        """lane not in lanes → log error + return."""
        spool = _make_spool()
        spool.afc.lanes = {}
        gcmd = _make_gcmd(LANE="ghost", RUNOUT="lane2")
        spool.cmd_SET_RUNOUT(gcmd)
        assert spool.logger.messages == [("error", "Unknown lane: ghost")]

    def test_set_runout_none_clears_runout_lane(self):
        """RUNOUT='NONE' (uppercase) → runout_lane set to None."""
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        lane1.runout_lane = "lane2"
        spool.afc.lanes = {"lane1": lane1}
        gcmd = _make_gcmd(LANE="lane1", RUNOUT="NONE")
        spool.cmd_SET_RUNOUT(gcmd)
        assert lane1.runout_lane is None

    def test_set_runout_lowercase_none_clears_runout_lane(self):
        """RUNOUT='none' (lowercase) → runout_lane set to None."""
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        lane1.runout_lane = "lane2"
        spool.afc.lanes = {"lane1": lane1}
        gcmd = _make_gcmd(LANE="lane1", RUNOUT="none")
        spool.cmd_SET_RUNOUT(gcmd)
        assert lane1.runout_lane is None

    def test_set_runout_mixedcase_none_clears_runout_lane(self):
        """RUNOUT='None' (mixed case) → runout_lane set to None."""
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        lane1.runout_lane = "lane2"
        spool.afc.lanes = {"lane1": lane1}
        gcmd = _make_gcmd(LANE="lane1", RUNOUT="None")
        spool.cmd_SET_RUNOUT(gcmd)
        assert lane1.runout_lane is None

    def test_runout_not_in_lanes_logs_error(self):
        """runout != 'NONE' but not in lanes → log error + return."""
        spool = _make_spool()
        lane1 = _make_lane("lane1")
        spool.afc.lanes = {"lane1": lane1}
        gcmd = _make_gcmd(LANE="lane1", RUNOUT="no_such_lane")
        spool.cmd_SET_RUNOUT(gcmd)
        assert spool.logger.messages == [("error", "Unknown runout lane: no_such_lane")]


# ── cmd_AFC_RESET_MAPPING ─────────────────────────────────────────────────────

class TestResetAFCMapping:
    def _make_reset_gcmd(self, runout="yes"):
        return _make_gcmd(RUNOUT=runout)

    def _make_lane_for_reset(self, name, map_cmd="T0"):
        """Lane mock with explicit _map=[] (not manually assigned) and map=[map_cmd]."""
        lane = _make_lane(name)
        lane.map = [map_cmd]
        lane._map = []  # not manually assigned
        lane.runout_lane = None
        return lane

    def test_reset_saves_vars(self):
        spool = _make_spool()
        lane1 = self._make_lane_for_reset("lane1", "T0")
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.units = {}  # no units, loop skips mapping reassignment
        gcmd = self._make_reset_gcmd()
        spool.cmd_AFC_RESET_MAPPING(gcmd)
        spool.afc.save_vars.assert_called()

    def test_reset_clears_runout_lanes(self):
        spool = _make_spool()
        lane1 = self._make_lane_for_reset("lane1", "T0")
        lane1.runout_lane = "lane2"
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.units = {}
        gcmd = self._make_reset_gcmd(runout="yes")
        spool.cmd_AFC_RESET_MAPPING(gcmd)
        assert lane1.runout_lane is None

    def test_reset_skips_runout_when_no(self):
        spool = _make_spool()
        lane1 = self._make_lane_for_reset("lane1", "T0")
        lane1.runout_lane = "lane2"
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.units = {}
        gcmd = self._make_reset_gcmd(runout="no")
        spool.cmd_AFC_RESET_MAPPING(gcmd)
        assert lane1.runout_lane == "lane2"  # not cleared

    def test_reset_reassigns_map_without_manual_mapping(self):
        """lane._map=[] → pops from existing_cmds."""
        spool = _make_spool()
        # Set up a lane in afc.lanes used to build existing_cmds
        lane1 = self._make_lane_for_reset("lane1", "T0")
        spool.afc.lanes = {"lane1": lane1}
        # Unit whose lane also has _map=[] (else branch)
        unit_lane = MagicMock()
        unit_lane.name = "lane1"
        unit_lane._map = []
        unit = MagicMock()
        unit.lanes = {"lane1": unit_lane}
        spool.afc.units = {"unit_1": unit}
        gcmd = self._make_reset_gcmd()
        spool.cmd_AFC_RESET_MAPPING(gcmd)
        # tool_cmds and the unit's lane.current_map must have been updated
        assert spool.afc.tool_cmds.get("T0") == "lane1"
        assert unit_lane.current_map == "T0"

    def test_reset_excludes_none_placeholder_from_existing_cmds(self):
        """"NONE" entries in lane.map must be filtered out by value, not
        object identity -- lane.map values loaded from config/saved vars are
        never the same string object as a "NONE" literal in the source, so
        an identity check silently fails to filter them. Left unfiltered,
        "NONE" also has no digit chars, so the numeric sort right after would
        raise ValueError -- this call must complete without raising."""
        spool = _make_spool()
        lane1 = self._make_lane_for_reset("lane1", "T0")
        none_placeholder = "".join(["N", "O", "N", "E"])
        lane2 = self._make_lane_for_reset("lane2", none_placeholder)
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
        spool.afc.units = {}  # isolates existing_cmds construction/sort from the reassignment loop
        gcmd = self._make_reset_gcmd()
        spool.cmd_AFC_RESET_MAPPING(gcmd)
        info_msgs = [m for lvl, m in spool.logger.messages if lvl == "info"]
        # "T0" is never consumed since afc.units is empty, so it also shows
        # up in the leftover-mappings cleanup message, which now logs before
        # the final "reset" message since it must run before the
        # send_lane_data() pass for tool_cmds to be fully consistent.
        assert info_msgs == [
            "T0 remain, removing these mappings",
            "Tool mappings reset and runout lanes reset",
        ]

    def test_reset_uses_manual_map_when_set(self):
        """lane._map is not empty → uses it directly."""
        spool = _make_spool()
        lane1 = self._make_lane_for_reset("lane1", "T0")
        lane1._map = ["T0"]  # manually assigned
        spool.afc.lanes = {"lane1": lane1}
        unit_lane = MagicMock()
        unit_lane.name = "lane1"
        unit_lane._map = ["T0"]  # manual assignment
        unit = MagicMock()
        unit.lanes = {"lane1": unit_lane}
        spool.afc.units = {"unit_1": unit}
        gcmd = self._make_reset_gcmd()
        spool.cmd_AFC_RESET_MAPPING(gcmd)
        # The manually assigned T0 should be applied
        assert spool.afc.tool_cmds.get("T0") == "lane1"

    def test_reset_renumbers_sequentially_after_unit_removed(self):
        """Simulates a unit having been removed: the 2 remaining lanes still
        carry their old (now-gapped) T4/T5 numbers from when more lanes
        existed. Reset must renumber them down to a clean T0/T1 sequence
        instead of recycling the old high numbers, and unregister the old
        numbers since no lane claims them anymore."""
        spool = _make_spool()
        lane3 = self._make_lane_for_reset("lane3", "T4")
        lane4 = self._make_lane_for_reset("lane4", "T5")
        spool.afc.lanes = {"lane3": lane3, "lane4": lane4}
        unit = MagicMock()
        unit.lanes = {"lane3": lane3, "lane4": lane4}
        spool.afc.units = {"unit2": unit}
        gcmd = self._make_reset_gcmd()
        spool.cmd_AFC_RESET_MAPPING(gcmd)
        assert spool.afc.tool_cmds.get("T0") == "lane3"
        assert spool.afc.tool_cmds.get("T1") == "lane4"
        assert lane3.current_map == "T0"
        assert lane4.current_map == "T1"
        assert spool.gcode._commands.get("T4") is None and "T4" in spool.gcode._commands
        assert spool.gcode._commands.get("T5") is None and "T5" in spool.gcode._commands
        assert "T4" not in spool.afc.tool_cmds
        assert "T5" not in spool.afc.tool_cmds

    def test_reset_registers_newly_assigned_auto_command(self):
        """A unit was added, so this lane's auto-assigned number (T1) was
        never in use before and has no gcode handler registered yet."""
        spool = _make_spool()
        lane1 = self._make_lane_for_reset("lane1", "T0")
        lane2 = self._make_lane_for_reset("lane2", "NONE")
        lane2.map = []
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
        unit = MagicMock()
        unit.lanes = {"lane1": lane1, "lane2": lane2}
        spool.afc.units = {"unit1": unit}
        gcmd = self._make_reset_gcmd()
        spool.cmd_AFC_RESET_MAPPING(gcmd)
        assert spool.afc.tool_cmds.get("T1") == "lane2"
        spool.function.register_tool_macro.assert_called_once_with("lane2", "T1")

    def test_reset_does_not_reregister_command_already_in_use(self):
        """Covers the `map_cmd not in previously_used_cmds` condition being
        falsy on its own: a command that already existed before the reset
        (recycled onto the same or a different lane) must not be
        re-registered -- proven independently of the newly-added case above."""
        spool = _make_spool()
        lane1 = self._make_lane_for_reset("lane1", "T0")
        spool.afc.lanes = {"lane1": lane1}
        unit = MagicMock()
        unit.lanes = {"lane1": lane1}
        spool.afc.units = {"unit1": unit}
        gcmd = self._make_reset_gcmd()
        spool.cmd_AFC_RESET_MAPPING(gcmd)
        spool.function.register_tool_macro.assert_not_called()

    def test_reset_registers_newly_manually_assigned_command(self):
        """A manual mapping (config `map:` value) that's never been used
        before also needs registering, not just auto-assigned ones."""
        spool = _make_spool()
        lane1 = self._make_lane_for_reset("lane1", "NONE")
        lane1.map = []
        lane1._map = ["T7"]
        spool.afc.lanes = {"lane1": lane1}
        unit = MagicMock()
        unit.lanes = {"lane1": lane1}
        spool.afc.units = {"unit1": unit}
        gcmd = self._make_reset_gcmd()
        spool.cmd_AFC_RESET_MAPPING(gcmd)
        assert spool.afc.tool_cmds.get("T7") == "lane1"
        spool.function.register_tool_macro.assert_called_once_with("lane1", "T7")

    def test_reset_skips_manually_assigned_number_for_auto_lanes(self):
        """A manual mapping in the middle of the sequence (T1) must not be
        reused by an auto-assigned lane -- the auto lanes get T0 and T2."""
        spool = _make_spool()
        lane1 = self._make_lane_for_reset("lane1", "T0")
        lane2 = self._make_lane_for_reset("lane2", "T1")
        lane2._map = ["T1"]  # manually assigned
        lane3 = self._make_lane_for_reset("lane3", "T2")
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2, "lane3": lane3}
        unit = MagicMock()
        unit.lanes = {"lane1": lane1, "lane2": lane2, "lane3": lane3}
        spool.afc.units = {"unit1": unit}
        gcmd = self._make_reset_gcmd()
        spool.cmd_AFC_RESET_MAPPING(gcmd)
        assert spool.afc.tool_cmds.get("T0") == "lane1"
        assert spool.afc.tool_cmds.get("T1") == "lane2"
        assert spool.afc.tool_cmds.get("T2") == "lane3"

    def test_reset_removes_multimapping_virtual_tool_extras(self):
        """A lane with 2 T(n)'s mapped (multimapping) collapses back to 1 on
        reset; the extra T(n) no longer assigned to any lane is removed."""
        spool = _make_spool()
        lane1 = self._make_lane_for_reset("lane1", "T0")
        lane1.map = ["T0", "T5"]  # T5 is a virtual-tool extra
        spool.afc.lanes = {"lane1": lane1}
        unit = MagicMock()
        unit.lanes = {"lane1": lane1}
        spool.afc.units = {"unit1": unit}
        gcmd = self._make_reset_gcmd()
        spool.cmd_AFC_RESET_MAPPING(gcmd)
        assert lane1.map == ["T0"]
        assert spool.gcode._commands.get("T5") is None and "T5" in spool.gcode._commands
        assert "T5" not in spool.afc.tool_cmds


# ── cmd_SET_NEXT_SPOOL_ID ─────────────────────────────────────────────────────

class TestSetNextSpoolId:
    def test_stores_next_spool_id(self):
        spool = _make_spool()
        gcmd = _make_gcmd(SPOOL_ID=42)
        spool.cmd_SET_NEXT_SPOOL_ID(gcmd)
        assert spool.next_spool_id == 42

    def test_invalid_spool_id_logs_error_and_clears(self):
        """ValueError → log error, next_spool_id stays None."""
        spool = _make_spool()
        gcmd = _make_gcmd(SPOOL_ID="not_a_number")
        spool.cmd_SET_NEXT_SPOOL_ID(gcmd)
        assert spool.logger.messages == [
            ("error", "Invalid spool ID: not_a_number"),
            ("info", "Spool ID set for next load: 'None'"),
        ]
        assert spool.next_spool_id is None

    def test_empty_spool_id_clears_next(self):
        """SpoolID='' → next_spool_id set to None."""
        spool = _make_spool()
        spool.next_spool_id = 99
        gcmd = _make_gcmd()  # no SPOOL_ID key → default ''
        spool.cmd_SET_NEXT_SPOOL_ID(gcmd)
        assert spool.next_spool_id is None

    def test_overwrites_existing_spool_id_logs_overwrite(self):
        """previous_id is set → log overwrite info message."""
        spool = _make_spool()
        spool.next_spool_id = 10  # existing
        gcmd = _make_gcmd(SPOOL_ID=20)
        spool.cmd_SET_NEXT_SPOOL_ID(gcmd)
        assert spool.next_spool_id == 20
        assert spool.logger.messages == [
            ("info", "Spool ID '10' being overwritten for next load: '20'")
        ]


# ── handle_connect / register_lane_macros ─────────────────────────────────────

class TestHandleConnect:
    def test_handle_connect_stores_afc_references(self):
        from tests.conftest import MockAFC, MockConfig, MockPrinter
        afc = MockAFC()
        printer = MockPrinter(afc=afc)
        config = MockConfig(name="AFC_Spool", printer=printer)
        spool = AFCSpool(config)
        # register_commands() is what normally sets self.afc, ahead of the
        # klippy:connect event that triggers handle_connect()
        spool.register_commands(afc)
        spool.handle_connect()
        assert spool.afc is afc
        assert spool.gcode is afc.gcode
        assert spool.logger is afc.logger

    def test_handle_connect_registers_commands(self):
        from tests.conftest import MockAFC, MockConfig, MockPrinter
        afc = MockAFC()
        printer = MockPrinter(afc=afc)
        config = MockConfig(name="AFC_Spool", printer=printer)
        spool = AFCSpool(config)
        spool.register_commands(afc)
        spool.handle_connect()
        assert "AFC_RESET_MAPPING" in afc.gcode._commands
        assert "SET_NEXT_SPOOL_ID" in afc.gcode._commands

    def test_handle_connect_registers_print_stats_stop_handler(self):
        from tests.conftest import MockAFC, MockConfig, MockPrinter
        afc = MockAFC()
        printer = MockPrinter(afc=afc)
        config = MockConfig(name="AFC_Spool", printer=printer)
        spool = AFCSpool(config)
        spool.register_commands(afc)
        spool.handle_connect()
        assert printer._event_handlers["print_stats:stop"] == [
            spool.snapmaker_sync_cb]

    def test_pulls_u1_outside_map_enable_true_from_afc(self):
        from tests.conftest import MockAFC, MockConfig, MockPrinter
        afc = MockAFC()
        afc.u1_outside_map_enable = True
        printer = MockPrinter(afc=afc)
        config = MockConfig(name="AFC_Spool", printer=printer)
        spool = AFCSpool(config)
        spool.register_commands(afc)
        spool.handle_connect()
        assert spool.u1_outside_map_enable is True

    def test_pulls_u1_outside_map_enable_false_from_afc(self):
        from tests.conftest import MockAFC, MockConfig, MockPrinter
        afc = MockAFC()
        afc.u1_outside_map_enable = False
        printer = MockPrinter(afc=afc)
        config = MockConfig(name="AFC_Spool", printer=printer)
        spool = AFCSpool(config)
        spool.register_commands(afc)
        spool.handle_connect()
        assert spool.u1_outside_map_enable is False

    def test_registers_snapmaker_select_lane_map_when_snapmaker_printer(self):
        from tests.conftest import MockAFC, MockConfig, MockPrinter
        afc = MockAFC()
        afc.snapmaker_printer = True
        printer = MockPrinter(afc=afc)
        config = MockConfig(name="AFC_Spool", printer=printer)
        spool = AFCSpool(config)
        spool.register_commands(afc)
        spool.handle_connect()
        assert "AFC_SNAPMAKER_SELECT_LANE_MAP" in afc.gcode._commands

    def test_does_not_register_snapmaker_select_lane_map_when_not_snapmaker_printer(self):
        from tests.conftest import MockAFC, MockConfig, MockPrinter
        afc = MockAFC()
        afc.snapmaker_printer = False
        printer = MockPrinter(afc=afc)
        config = MockConfig(name="AFC_Spool", printer=printer)
        spool = AFCSpool(config)
        spool.register_commands(afc)
        spool.handle_connect()
        assert "AFC_SNAPMAKER_SELECT_LANE_MAP" not in afc.gcode._commands

    def test_registers_switch_to_multiple_mapping_when_snapmaker_printer(self):
        from tests.conftest import MockAFC, MockConfig, MockPrinter
        afc = MockAFC()
        afc.snapmaker_printer = True
        printer = MockPrinter(afc=afc)
        config = MockConfig(name="AFC_Spool", printer=printer)
        spool = AFCSpool(config)
        spool.register_commands(afc)
        spool.handle_connect()
        assert "AFC_SNAPMAKER_SWITCH_TO_MULTIPLE_MAPPING" in afc.gcode._commands

    def test_does_not_register_switch_to_multiple_mapping_when_not_snapmaker_printer(self):
        from tests.conftest import MockAFC, MockConfig, MockPrinter
        afc = MockAFC()
        afc.snapmaker_printer = False
        printer = MockPrinter(afc=afc)
        config = MockConfig(name="AFC_Spool", printer=printer)
        spool = AFCSpool(config)
        spool.register_commands(afc)
        spool.handle_connect()
        assert "AFC_SNAPMAKER_SWITCH_TO_MULTIPLE_MAPPING" not in afc.gcode._commands


class TestRegisterLaneMacros:
    def test_registers_eight_mux_commands(self):
        spool = _make_spool()
        spool.gcode.register_mux_command = MagicMock()
        lane = _make_lane("lane1")
        spool.register_lane_macros(lane)
        assert spool.gcode.register_mux_command.call_count == 8

    def test_all_commands_use_correct_lane_name(self):
        spool = _make_spool()
        calls_received = []
        spool.gcode.register_mux_command = MagicMock(
            side_effect=lambda cmd, key, val, *a, **kw: calls_received.append((cmd, val))
        )
        lane = _make_lane("lane_x")
        spool.register_lane_macros(lane)
        for _cmd, val in calls_received:
            assert val == "lane_x"


# ── set_active_spool ──────────────────────────────────────────────────────────

class TestSetActiveSpool:
    def test_no_op_when_spoolman_is_none(self):
        spool = _make_spool()
        spool.afc.spoolman = None
        webhooks = MagicMock()
        spool.printer._objects["webhooks"] = webhooks
        spool.set_active_spool(42)
        webhooks.call_remote_method.assert_not_called()

    def test_calls_webhook_with_spool_id(self):
        spool = _make_spool()
        spool.afc.spoolman = MagicMock()
        webhooks = MagicMock()
        spool.printer.lookup_object = MagicMock(return_value=webhooks)
        spool.set_active_spool(7)
        webhooks.call_remote_method.assert_called_once_with(
            spool.SPOOLMAN_REMOTE_METHOD, spool_id=7
        )

    def test_calls_webhook_with_none_when_id_is_none(self):
        spool = _make_spool()
        spool.afc.spoolman = MagicMock()
        webhooks = MagicMock()
        spool.printer.lookup_object = MagicMock(return_value=webhooks)
        spool.set_active_spool(None)
        webhooks.call_remote_method.assert_called_once_with(
            spool.SPOOLMAN_REMOTE_METHOD, spool_id=None
        )

    def test_calls_webhook_catch_exception(self):
        spool = _make_spool()
        spool.afc.spoolman = MagicMock()
        spool.printer.lookup_object = MagicMock(return_value=None)
        spool.set_active_spool(7)
        assert spool.logger.messages == [
            (
                "error",
                "Error trying to set active spool \n"
                "'NoneType' object has no attribute 'call_remote_method'",
            )
        ]


# ── _get_filament_values ──────────────────────────────────────────────────────

class TestGetFilamentValues:
    def test_returns_value_when_field_present(self):
        spool = _make_spool()
        filament = {"material": "PLA", "density": 1.24}
        assert spool._get_filament_values(filament, "material") == "PLA"

    def test_returns_default_when_field_missing(self):
        spool = _make_spool()
        assert spool._get_filament_values({}, "density", default=1.0) == 1.0

    def test_returns_none_as_default_when_not_specified(self):
        spool = _make_spool()
        assert spool._get_filament_values({}, "missing_field") is None


# ── clear_values ──────────────────────────────────────────────────────────────

class TestClearValues:
    def test_clears_all_spool_fields(self):
        spool = _make_spool()
        lane = _make_lane()
        lane.spool_id = 42
        lane.material = "PLA"
        lane.color = "#FF0000"
        lane.weight = 500
        lane.extruder_temp = 210
        lane.bed_temp = 60
        lane.clear_lane_data = MagicMock()
        spool.clear_values(lane)
        assert lane.spool_id is None
        assert lane.material == ""
        assert lane.color == ""
        assert lane.weight == 0
        assert lane.extruder_temp is None
        assert lane.bed_temp is None
        lane.clear_lane_data.assert_called_once()

    def test_clears_filament_id(self):
        spool = _make_spool()
        lane = _make_lane()
        lane.filament_id = "OFDSrzZ8"
        lane.clear_lane_data = MagicMock()
        spool.clear_values(lane)
        assert lane.filament_id == ""

    def test_drops_this_lane_from_unrecognized_material_warned_on_snapmaker(self):
        """The ejected/unloaded spool's identity is gone, so a future spool
        with the same unrecognized material on this lane must warn again."""
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        lane = _make_lane("lane1")
        other_lane = _make_lane("lane2")
        spool._unrecognized_material_warned = {("lane1", "XYZ"), ("lane2", "XYZ")}
        lane.clear_lane_data = MagicMock()
        spool.clear_values(lane)
        assert spool._unrecognized_material_warned == {("lane2", "XYZ")}

    def test_no_warned_entries_for_this_lane_is_a_no_op_on_snapmaker(self):
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        lane = _make_lane("lane1")
        spool._unrecognized_material_warned = {("lane2", "XYZ")}
        lane.clear_lane_data = MagicMock()
        spool.clear_values(lane)
        assert spool._unrecognized_material_warned == {("lane2", "XYZ")}

    def test_not_snapmaker_printer_leaves_unrecognized_material_warned_untouched(self):
        """_unrecognized_material_warned only ever gets populated on a snapmaker
        printer, so skip the purge work entirely on any other printer."""
        spool = _make_spool()
        spool.afc.snapmaker_printer = False
        lane = _make_lane("lane1")
        spool._unrecognized_material_warned = {("lane1", "XYZ")}
        lane.clear_lane_data = MagicMock()
        spool.clear_values(lane)
        assert spool._unrecognized_material_warned == {("lane1", "XYZ")}

    def test_cancels_pending_lookups(self):
        spool = _make_spool()
        lane = _make_lane()
        spool.clear_values(lane)
        assert spool._lane_resets == {"lane1": 1}

    def test_cancel_lookups_false_keeps_pending_lookups(self):
        spool = _make_spool()
        lane = _make_lane()
        lane.filament_id = "OFDSrzZ8"
        spool.clear_values(lane, cancel_lookups=False)
        assert lane.filament_id == ""
        assert spool._lane_resets == {}


class TestCancelSpoolLookups:
    def test_first_cancel_counts_one(self):
        spool = _make_spool()
        spool.cancel_spool_lookups(_make_lane("lane2"))
        assert spool._lane_resets == {"lane2": 1}

    def test_counts_each_cancel_per_lane(self):
        spool = _make_spool()
        lane1, lane2 = _make_lane("lane1"), _make_lane("lane2")
        spool.cancel_spool_lookups(lane1)
        spool.cancel_spool_lookups(lane1)
        spool.cancel_spool_lookups(lane2)
        assert spool._lane_resets == {"lane1": 2, "lane2": 1}


class TestGetSpoolmanExtra:
    def test_json_string_is_decoded(self):
        spool = _make_spool()
        record = {"extra": {"orca_filament_id": '"OFDSrzZ8"'}}
        assert spool._get_spoolman_extra(record, "orca_filament_id") == "OFDSrzZ8"

    def test_text_that_is_not_json_is_returned_as_is(self):
        spool = _make_spool()
        record = {"extra": {"orca_filament_id": "OFDSrzZ8"}}
        assert spool._get_spoolman_extra(record, "orca_filament_id") == "OFDSrzZ8"

    def test_json_non_string_is_empty(self):
        spool = _make_spool()
        record = {"extra": {"orca_filament_id": "42"}}
        assert spool._get_spoolman_extra(record, "orca_filament_id") == ""

    @pytest.mark.parametrize("record", [{}, {"extra": None}, {"extra": {"orca_filament_id": ""}}])
    def test_unset_field_is_empty(self, record):
        spool = _make_spool()
        assert spool._get_spoolman_extra(record, "orca_filament_id") == ""


# ── _set_values ───────────────────────────────────────────────────────────────

class TestSetValues:
    def test_sets_defaults_when_not_remember_spool(self):
        gcmd = _make_gcmd()
        spool = _make_spool()
        lane = _make_lane()
        lane.remember_spool = False
        spool.afc.default_material_type = "PLA"
        spool.set_spoolID = MagicMock()
        spool._set_values(lane, gcmd=gcmd)
        assert lane.material == "PLA"
        assert lane.weight == 1000
        spool.set_spoolID.assert_not_called()

    def test_calls_set_spool_id_when_next_spool_id_set(self):
        gcmd = _make_gcmd()
        spool = _make_spool()
        lane = _make_lane()
        lane.remember_spool = False
        spool.afc.default_material_type = "PLA"
        spool.afc.spoolman = MagicMock()
        spool.next_spool_id = 42
        spool.set_spoolID = MagicMock()
        spool._set_values(lane, gcmd=gcmd)
        spool.set_spoolID.assert_called_once_with(lane, 42, on_done=None, gcmd=gcmd)
        assert spool.next_spool_id is None  # consumed after use

    def test_set_value_material_not_set_remember_spool(self):
        gcmd = _make_gcmd()
        spool = _make_spool()
        lane = _make_lane()
        lane.remember_spool = True
        lane.spool_id = 42
        lane.color = "123456"
        spool.afc.default_material_type = "PLA"
        spool.afc.spoolman = MagicMock()
        spool.next_spool_id = 42
        spool.set_spoolID = MagicMock()
        spool._set_values(lane, gcmd=gcmd)
        assert lane.material == ""
        assert lane.weight == 0

    def test_set_value_material_not_set_no_spool_id(self):
        gcmd = _make_gcmd()
        spool = _make_spool()
        lane = _make_lane()
        lane.remember_spool = False
        lane.color = "123456"
        spool.afc.default_material_type = "PLA"
        spool.afc.spoolman = MagicMock()
        spool.set_spoolID = MagicMock()
        spool._set_values(lane, gcmd=gcmd)
        assert lane.material == ""
        assert lane.weight == 0
    
    def test_set_value_material_not_set_no_color(self):
        gcmd = _make_gcmd()
        spool = _make_spool()
        lane = _make_lane()
        lane.remember_spool = False
        lane.spool_id = 42
        lane.color = ""
        spool.afc.default_material_type = "PLA"
        spool.afc.spoolman = MagicMock()
        spool.next_spool_id = 42
        spool.set_spoolID = MagicMock()
        spool._set_values(lane, gcmd=gcmd)
        assert lane.material == ""
        assert lane.weight == 0

    def test_on_done_forwarded_to_set_spool_id_when_next_spool_id_set(self):
        gcmd = _make_gcmd()
        spool = _make_spool()
        lane = _make_lane()
        lane.remember_spool = False
        spool.afc.spoolman = MagicMock()
        spool.next_spool_id = 42
        spool.set_spoolID = MagicMock()
        on_done = MagicMock()
        spool._set_values(lane, on_done=on_done, gcmd=gcmd)
        spool.set_spoolID.assert_called_once_with(lane, 42, on_done=on_done, gcmd=gcmd)
        on_done.assert_not_called()  # only set_spoolID's async fetch may call it

    def test_on_done_called_immediately_when_no_pending_spool_id(self):
        gcmd = _make_gcmd()
        spool = _make_spool()
        lane = _make_lane()
        lane.remember_spool = False
        spool.afc.spoolman = MagicMock()
        spool.next_spool_id = None
        spool.set_spoolID = MagicMock()
        on_done = MagicMock()
        spool._set_values(lane, on_done=on_done, gcmd=gcmd)
        spool.set_spoolID.assert_not_called()
        on_done.assert_called_once()

    def test_on_done_not_required(self):
        """Existing callers that don't pass on_done keep working unchanged."""
        gcmd = _make_gcmd()
        spool = _make_spool()
        lane = _make_lane()
        lane.remember_spool = False
        spool.afc.spoolman = MagicMock()
        spool.next_spool_id = None
        spool.set_spoolID = MagicMock()
        spool._set_values(lane, gcmd=gcmd)  # must not raise


# ── set_spoolID ───────────────────────────────────────────────────────────────

def _make_spool_result(material="PLA", color_hex="FF0000", weight=800.0):
    return {
        "filament": {
            "material": material,
            "settings_extruder_temp": 210,
            "settings_bed_temp": 60,
            "density": 1.24,
            "diameter": 1.75,
            "color_hex": color_hex,
        },
        "spool_weight": 190,
        "remaining_weight": weight,
        "initial_weight": 1000.0,
    }


def _stub_get_spool(spool, result):
    """Makes afc.moonraker.get_spool(id, callback) invoke callback
    immediately (as if the async fetch completed inline) with `result`."""
    spool.afc.moonraker.get_spool = MagicMock(
        side_effect=lambda id, callback: callback(result))


class TestSetSpoolID:
    def _make_spool_with_spoolman(self):
        spool = _make_spool()
        spool.afc.spoolman = MagicMock()
        return spool

    def test_no_spoolman_not_remember_spool_clears_values(self):
        """Covers the `spoolman is not None` half of the combined condition
        being falsy on its own -- _make_spool()'s afc.moonraker defaults to
        set, so this proves moonraker alone isn't enough either."""
        gcmd = _make_gcmd()
        spool = _make_spool()
        lane = _make_lane()
        lane.remember_spool = False
        spool.clear_values = MagicMock()
        spool.set_spoolID(lane, "", gcmd=gcmd)
        spool.clear_values.assert_called_once_with(lane)
    
    def test_no_spool_remember_spool_clear_spoolid(self):
        gcmd = _make_gcmd()
        spool = _make_spool()
        lane = _make_lane()
        lane.remember_spool = True
        spool.clear_values = MagicMock()
        spool.set_spoolID(lane, "", gcmd=gcmd)
        spool.clear_values.assert_not_called()

    def test_spoolman_set_but_no_moonraker_clears_values(self):
        """Covers the `moonraker is not None` half of the combined condition
        being falsy on its own, with spoolman still set -- proves spoolman
        alone isn't enough to enter the lookup branch."""
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        spool.afc.moonraker = None
        lane = _make_lane()
        lane.remember_spool = False
        spool.clear_values = MagicMock()
        spool.set_spoolID(lane, "42", gcmd=gcmd)
        spool.clear_values.assert_called_once_with(lane)

    def test_valid_spool_id_sets_lane_attributes(self):
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        spool.set_snapmaker_filament_params = MagicMock()
        lane = _make_lane()
        lane.remember_spool = False
        lane.espooler = MagicMock()
        result = _make_spool_result()
        _stub_get_spool(spool, result)
        spool.set_spoolID(lane, 42, gcmd=gcmd)
        assert lane.spool_id == 42
        assert lane.material == "PLA"
        assert lane.color == "#FF0000"
        assert lane.spool_vendor == ""
        spool.set_snapmaker_filament_params.assert_called_once()
        spool.afc.function.afc_led.assert_not_called()

    def test_valid_spool_id_sets_vendor(self):
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        spool.set_snapmaker_filament_params = MagicMock()
        lane = _make_lane()
        lane.remember_spool = False
        lane.espooler = MagicMock()
        result = _make_spool_result()
        result["filament"]["vendor"] = {}
        result["filament"]["vendor"]["name"] = "Polymaker"
        _stub_get_spool(spool, result)
        spool.set_spoolID(lane, 42, gcmd=gcmd)
        assert lane.spool_id == 42
        assert lane.material == "PLA"
        assert lane.color == "#FF0000"
        assert lane.spool_vendor == "Polymaker"
        spool.set_snapmaker_filament_params.assert_called_once()
        spool.afc.function.afc_led.assert_not_called()

    def test_spool_extra_field_does_not_set_filament_id(self):
        spool = self._make_spool_with_spoolman()
        spool.set_snapmaker_filament_params = MagicMock()
        lane = _make_lane()
        lane.remember_spool = False
        lane.espooler = MagicMock()
        result = _make_spool_result()
        result["extra"] = {"orca_filament_id": '"OFHmPYRy"'}
        result["filament"]["extra"] = {"orca_filament_id": '"OFDSrzZ8"'}
        _stub_get_spool(spool, result)
        spool.set_spoolID(lane, 42, gcmd=_make_gcmd())
        assert lane.filament_id == "OFDSrzZ8"

    def test_filament_extra_field_sets_filament_id(self):
        spool = self._make_spool_with_spoolman()
        spool.set_snapmaker_filament_params = MagicMock()
        lane = _make_lane()
        lane.remember_spool = False
        lane.espooler = MagicMock()
        result = _make_spool_result()
        result["filament"]["extra"] = {"orca_filament_id": '"OFDSrzZ8"'}
        _stub_get_spool(spool, result)
        spool.set_spoolID(lane, 42, gcmd=_make_gcmd())
        assert lane.filament_id == "OFDSrzZ8"

    def test_spool_without_extra_field_keeps_filament_id(self):
        spool = self._make_spool_with_spoolman()
        spool.set_snapmaker_filament_params = MagicMock()
        lane = _make_lane()
        lane.remember_spool = False
        lane.espooler = MagicMock()
        lane.filament_id = "GFL03"
        _stub_get_spool(spool, _make_spool_result())
        spool.set_spoolID(lane, 42, gcmd=_make_gcmd())
        assert lane.filament_id == "GFL03"

    def _filament_id_lane(self, spool_id, filament_id="OFDSrzZ8"):
        spool = self._make_spool_with_spoolman()
        spool.set_snapmaker_filament_params = MagicMock()
        lane = _make_lane()
        lane.remember_spool = False
        lane.espooler = MagicMock()
        lane.spool_id = spool_id
        lane.filament_id = filament_id
        return spool, lane

    def test_unquoted_filament_extra_sets_filament_id(self):
        spool, lane = self._filament_id_lane(None, filament_id="GFL03")
        result = _make_spool_result()
        result["filament"]["extra"] = {"orca_filament_id": "OFDSrzZ8"}
        _stub_get_spool(spool, result)
        spool.set_spoolID(lane, 42, gcmd=_make_gcmd())
        assert lane.filament_id == "OFDSrzZ8"

    def test_non_string_filament_extra_keeps_filament_id(self):
        spool, lane = self._filament_id_lane(None, filament_id="GFL03")
        result = _make_spool_result()
        result["filament"]["extra"] = {"orca_filament_id": "42"}
        _stub_get_spool(spool, result)
        spool.set_spoolID(lane, 42, gcmd=_make_gcmd())
        assert lane.filament_id == "GFL03"

    def test_different_spool_clears_filament_id(self):
        spool, lane = self._filament_id_lane(4)
        _stub_get_spool(spool, _make_spool_result())
        spool.set_spoolID(lane, 5, gcmd=_make_gcmd())
        assert lane.spool_id == 5
        assert lane.filament_id == ""

    def test_different_spool_takes_its_filament_extra(self):
        spool, lane = self._filament_id_lane(4)
        result = _make_spool_result()
        result["filament"]["extra"] = {"orca_filament_id": '"OFHmPYRy"'}
        _stub_get_spool(spool, result)
        spool.set_spoolID(lane, 5, gcmd=_make_gcmd())
        assert lane.filament_id == "OFHmPYRy"

    def test_same_spool_of_another_type_keeps_filament_id(self):
        spool, lane = self._filament_id_lane(5)
        _stub_get_spool(spool, _make_spool_result())
        spool.set_spoolID(lane, "5", gcmd=_make_gcmd())
        assert lane.filament_id == "OFDSrzZ8"

    @pytest.mark.parametrize("empty_id", [None, ""])
    def test_first_spool_keeps_filament_id(self, empty_id):
        spool, lane = self._filament_id_lane(empty_id)
        _stub_get_spool(spool, _make_spool_result())
        spool.set_spoolID(lane, 5, gcmd=_make_gcmd())
        assert lane.filament_id == "OFDSrzZ8"

    def test_failed_lookup_keeps_spool_and_filament_id(self):
        spool, lane = self._filament_id_lane(4)
        _stub_get_spool(spool, None)
        spool.set_spoolID(lane, 5, gcmd=_make_gcmd())
        assert lane.spool_id == 4
        assert lane.filament_id == "OFDSrzZ8"

    def test_staged_spool_clears_filament_id(self):
        """A spool staged with next_spool_id goes through the same lookup."""
        spool, lane = self._filament_id_lane(4)
        lane.remember_spool = True
        spool.next_spool_id = 5
        _stub_get_spool(spool, _make_spool_result())
        spool._set_values(lane, gcmd=_make_gcmd())
        assert lane.spool_id == 5
        assert lane.filament_id == ""

    def _pending_lookup(self, spool):
        callbacks = []
        spool.afc.moonraker.get_spool = MagicMock(
            side_effect=lambda id, callback: callbacks.append(callback))
        return callbacks

    def test_filament_id_set_while_lookup_pending_survives_the_clear(self):
        spool, lane = self._filament_id_lane(4)
        spool.afc.lanes = {"lane1": lane}
        spool.afc.save_vars = MagicMock()
        callbacks = self._pending_lookup(spool)
        spool.set_spoolID(lane, 5, gcmd=_make_gcmd())
        spool.cmd_SET_FILAMENT_INFO(_make_gcmd(LANE="lane1", FILAMENT_ID="custom-preset"))
        callbacks[0](_make_spool_result())
        assert lane.spool_id == 5
        assert lane.filament_id == "custom-preset"

    def test_filament_id_set_while_lookup_pending_beats_the_extra(self):
        spool, lane = self._filament_id_lane(None, filament_id="")
        spool.afc.lanes = {"lane1": lane}
        spool.afc.save_vars = MagicMock()
        callbacks = self._pending_lookup(spool)
        spool.set_spoolID(lane, 5, gcmd=_make_gcmd())
        spool.cmd_SET_FILAMENT_INFO(_make_gcmd(LANE="lane1", FILAMENT_ID="custom-preset"))
        result = _make_spool_result()
        result["filament"]["extra"] = {"orca_filament_id": '"OFDSrzZ8"'}
        callbacks[0](result)
        assert lane.filament_id == "custom-preset"

    def test_filament_id_set_before_lookup_is_sent_still_clears(self):
        spool, lane = self._filament_id_lane(4)
        spool.afc.lanes = {"lane1": lane}
        spool.afc.save_vars = MagicMock()
        spool.cmd_SET_FILAMENT_INFO(_make_gcmd(LANE="lane1", FILAMENT_ID="custom-preset"))
        callbacks = self._pending_lookup(spool)
        spool.set_spoolID(lane, 5, gcmd=_make_gcmd())
        callbacks[0](_make_spool_result())
        assert lane.filament_id == ""

    def test_filament_id_set_while_lookup_pending_survives_an_invalid_weight(self):
        spool, lane = self._filament_id_lane(4)
        spool.afc.lanes = {"lane1": lane}
        spool.afc.save_vars = MagicMock()
        callbacks = self._pending_lookup(spool)
        spool.set_spoolID(lane, 5, gcmd=_make_gcmd())
        spool.cmd_SET_FILAMENT_INFO(_make_gcmd(LANE="lane1", FILAMENT_ID="custom-preset"))
        lane.send_lane_data.reset_mock()
        callbacks[0](_make_spool_result(weight=0.0))
        assert lane.spool_id is None
        assert lane.material == ""
        assert lane.filament_id == "custom-preset"
        lane.clear_lane_data.assert_called_once_with()
        lane.send_lane_data.assert_called_once_with()
        spool.afc.error.AFC_error.assert_called_once_with(
            "Invalid weight for spoolID: 5. Please check remaining weight before assigning.",
            False, gcmd="callback")
        assert spool.logger.messages == [("debug", "Weight remaining for SpoolID 5: 0.0")]

    def test_invalid_weight_without_an_edit_clears_filament_id(self):
        spool, lane = self._filament_id_lane(4)
        spool.afc.save_vars = MagicMock()
        callbacks = self._pending_lookup(spool)
        spool.set_spoolID(lane, 5, gcmd=_make_gcmd())
        callbacks[0](_make_spool_result(weight=0.0))
        assert lane.spool_id is None
        assert lane.filament_id == ""
        lane.clear_lane_data.assert_called_once_with()
        lane.send_lane_data.assert_not_called()
        assert spool.logger.messages == [("debug", "Weight remaining for SpoolID 5: 0.0")]

    def test_invalid_weight_leaves_a_newer_lookup_pending(self):
        spool, lane = self._filament_id_lane(None, filament_id="")
        spool.afc.save_vars = MagicMock()
        callbacks = self._pending_lookup(spool)
        spool.set_spoolID(lane, 5, gcmd=_make_gcmd())
        spool.set_spoolID(lane, 6, gcmd=_make_gcmd())
        callbacks[0](_make_spool_result(weight=0.0))
        result = _make_spool_result(material="PETG")
        result["filament"]["extra"] = {"orca_filament_id": '"OFHmPYRy"'}
        callbacks[1](result)
        assert lane.spool_id == 6
        assert lane.material == "PETG"
        assert lane.filament_id == "OFHmPYRy"
        assert spool.logger.messages == [("debug", "Weight remaining for SpoolID 5: 0.0"),
                                         ("debug", "Weight remaining for SpoolID 6: 800.0")]

    def _reset_while_pending(self, reset):
        spool, lane = self._filament_id_lane(4)
        lane.material = "ABS"
        spool.afc.save_vars = MagicMock()
        on_done = MagicMock()
        callbacks = self._pending_lookup(spool)
        spool.set_spoolID(lane, 5, on_done=on_done, gcmd=_make_gcmd())
        reset(spool, lane)
        result = _make_spool_result()
        result["filament"]["extra"] = {"orca_filament_id": '"OFHmPYRy"'}
        callbacks[0](result)
        return spool, lane, on_done

    def test_clear_values_while_pending_drops_the_lookup(self):
        spool, lane, on_done = self._reset_while_pending(
            lambda spool, lane: spool.clear_values(lane))
        assert lane.spool_id is None
        assert lane.material == ""
        assert lane.filament_id == ""
        lane.send_lane_data.assert_not_called()
        spool.afc.save_vars.assert_called_once_with()
        on_done.assert_called_once_with()
        assert spool.logger.messages == [
            ("debug", "Ignoring Spoolman data for SpoolID 5, lane1 was reset after the lookup "
                      "was sent")]

    def test_cancel_while_pending_drops_the_lookup(self):
        spool, lane, on_done = self._reset_while_pending(
            lambda spool, lane: spool.cancel_spool_lookups(lane))
        assert lane.spool_id == 4
        assert lane.material == "ABS"
        assert lane.filament_id == "OFDSrzZ8"
        on_done.assert_called_once_with()
        assert spool.logger.messages == [
            ("debug", "Ignoring Spoolman data for SpoolID 5, lane1 was reset after the lookup "
                      "was sent")]

    def test_clear_values_keeping_lookups_lets_the_lookup_apply(self):
        spool, lane, on_done = self._reset_while_pending(
            lambda spool, lane: spool.clear_values(lane, cancel_lookups=False))
        assert lane.spool_id == 5
        assert lane.material == "PLA"
        assert lane.filament_id == "OFHmPYRy"
        lane.send_lane_data.assert_called_once_with()
        on_done.assert_called_once_with()
        assert spool.logger.messages == [("debug", "Weight remaining for SpoolID 5: 800.0")]

    def test_reset_of_another_lane_does_not_drop_the_lookup(self):
        spool, lane, on_done = self._reset_while_pending(
            lambda spool, lane: spool.cancel_spool_lookups(_make_lane("lane2")))
        assert lane.spool_id == 5
        assert lane.filament_id == "OFHmPYRy"
        assert spool.logger.messages == [("debug", "Weight remaining for SpoolID 5: 800.0")]

    def test_reset_before_the_lookup_is_sent_still_applies(self):
        spool, lane = self._filament_id_lane(None, filament_id="")
        spool.afc.save_vars = MagicMock()
        spool.cancel_spool_lookups(lane)
        callbacks = self._pending_lookup(spool)
        spool.set_spoolID(lane, 5, gcmd=_make_gcmd())
        callbacks[0](_make_spool_result())
        assert lane.spool_id == 5
        assert spool.logger.messages == [("debug", "Weight remaining for SpoolID 5: 800.0")]

    def test_valid_spool_id_lane_not_loaded_lane_in_unit(self):
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        lane = _make_lane()
        lane.remember_spool = False
        lane.espooler = MagicMock()
        lane.load_state = False
        lane.unit = "test"
        spool.afc.units[lane.unit] = lane.unit_obj
        result = _make_spool_result()
        _stub_get_spool(spool, result)
        spool.set_spoolID(lane, 42, gcmd=gcmd)
        spool.afc.function.afc_led.assert_not_called()

    def test_valid_spool_id_lane_loaded_lane_in_unit(self):
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        lane = _make_lane()
        lane.load_state = True
        lane.unit = "test"
        spool.afc.units[lane.unit] = lane.unit_obj
        lane.remember_spool = False
        lane.espooler = MagicMock()
        result = _make_spool_result()
        _stub_get_spool(spool, result)
        spool.set_spoolID(lane, 42, gcmd=gcmd)
        lane.unit_obj.lane_loaded.assert_called_once_with(lane, force=True, gcmd="callback")

    def test_valid_spool_id_lane_loaded_lane_not_in_unit(self):
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        lane = _make_lane()
        lane.load_state = True
        lane.unit = "test"
        lane.remember_spool = False
        lane.espooler = MagicMock()
        result = _make_spool_result()
        _stub_get_spool(spool, result)
        spool.set_spoolID(lane, 42, gcmd=gcmd)
        spool.afc.function.afc_led.assert_not_called()

    def test_zero_weight_triggers_error_when_check_enabled(self):
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        lane = _make_lane()
        lane.remember_spool = False
        lane.espooler = MagicMock()
        result = _make_spool_result(weight=0.0)
        _stub_get_spool(spool, result)
        spool.disable_weight_check = False
        spool.clear_values = MagicMock()
        spool.set_spoolID(lane, 42, gcmd=gcmd)
        spool.afc.error.AFC_error.assert_called()
        spool.clear_values.assert_called()

    def test_zero_weight_still_calls_snapmaker_params_save_vars_and_on_done(self):
        """The invalid-weight early return is inside _apply_spool_data's
        finally block, so it must not skip these -- same guarantee as the
        exception and success paths."""
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        spool.set_snapmaker_filament_params = MagicMock()
        lane = _make_lane()
        lane.remember_spool = False
        lane.espooler = MagicMock()
        result = _make_spool_result(weight=0.0)
        _stub_get_spool(spool, result)
        spool.disable_weight_check = False
        on_done = MagicMock()

        spool.set_spoolID(lane, 42, on_done=on_done, gcmd=gcmd)

        spool.set_snapmaker_filament_params.assert_called_once_with(lane)
        spool.afc.save_vars.assert_called_once_with()
        on_done.assert_called_once_with()

    def test_disable_weight_check_skips_validation(self):
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        lane = _make_lane()
        lane.remember_spool = False
        lane.espooler = MagicMock()
        result = _make_spool_result(weight=0.0)
        _stub_get_spool(spool, result)
        spool.disable_weight_check = True
        spool.set_spoolID(lane, 42, gcmd=gcmd)
        spool.afc.error.AFC_error.assert_not_called()

    def test_multi_color_takes_first_color(self):
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        lane = _make_lane()
        lane.remember_spool = False
        lane.espooler = MagicMock()
        result = _make_spool_result()
        result["filament"]["multi_color_hexes"] = "AABBCC,001122,334455"
        _stub_get_spool(spool, result)
        spool.set_spoolID(lane, 42, gcmd=gcmd)
        assert lane.color == "#AABBCC"
        assert lane.multi_color == result["filament"]["multi_color_hexes"].split(",")

    def test_multi_color_direction_coaxial(self):
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        lane = _make_lane()
        lane.remember_spool = False
        lane.espooler = MagicMock()
        result = _make_spool_result()
        result["filament"]["multi_color_hexes"] = "FFD700,C0C0C0"
        result["filament"]["multi_color_direction"] = "coaxial"
        _stub_get_spool(spool, result)
        spool.set_spoolID(lane, 42, gcmd=gcmd)
        assert lane.color_mode == "coaxial"
        assert spool.afc.logger.messages == [
            ("debug", "Weight remaining for SpoolID 42: 800.0")]

    def test_multi_color_direction_longitudinal_is_gradient(self):
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        lane = _make_lane()
        lane.remember_spool = False
        lane.espooler = MagicMock()
        result = _make_spool_result()
        result["filament"]["multi_color_hexes"] = "FFD700,C0C0C0"
        result["filament"]["multi_color_direction"] = "longitudinal"
        _stub_get_spool(spool, result)
        spool.set_spoolID(lane, 42, gcmd=gcmd)
        assert lane.color_mode == "gradient"
        assert spool.afc.logger.messages == [
            ("debug", "Weight remaining for SpoolID 42: 800.0")]

    def test_colorless_filament_publishes_no_colors(self):
        from tests.test_AFC_lane import _make_real_lane_for_colors
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        lane = _make_real_lane_for_colors()
        lane.afc.common_density_values = ["PLA:1.24"]
        lane.remember_spool = False
        lane.multi_color = ["AABBCC", "001122"]
        lane.color_mode = "coaxial"
        result = _make_spool_result(color_hex=None)
        _stub_get_spool(spool, result)
        spool.set_spoolID(lane, 42, gcmd=gcmd)
        payload = lane.afc.moonraker.send_lane_data.call_args[0][0]
        assert payload["value"]["color"] == ""
        assert payload["value"]["colors"] == []
        assert payload["value"]["color_mode"] == ""
        assert spool.afc.logger.messages == [
            ("debug", "Weight remaining for SpoolID 42: 800.0")]

    def test_colorless_filament_leaves_lane_without_color(self):
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        lane = _make_lane()
        lane.remember_spool = False
        lane.espooler = MagicMock()
        lane.multi_color = ["AABBCC", "001122"]
        lane.color_mode = "coaxial"
        result = _make_spool_result(color_hex=None)
        _stub_get_spool(spool, result)
        spool.set_spoolID(lane, 42, gcmd=gcmd)
        assert lane.color == ""
        assert lane.multi_color == []
        assert lane.color_mode == ""
        assert spool.afc.logger.messages == [
            ("debug", "Weight remaining for SpoolID 42: 800.0")]

    def test_multi_color_is_none(self):
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        lane = _make_lane()
        lane.remember_spool = False
        lane.espooler = MagicMock()
        result = _make_spool_result(color_hex="AABBCC")
        result["filament"]["multi_color_hexes"] = None
        _stub_get_spool(spool, result)
        spool.set_spoolID(lane, 42, gcmd=gcmd)
        assert lane.color == "#AABBCC"
        assert lane.multi_color == []

    def test_ignore_spoolman_material_temps_skips_extruder_temp(self):
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        spool.afc.ignore_spoolman_material_temps = True
        lane = _make_lane()
        lane.remember_spool = False
        lane.extruder_temp = None  # explicitly set before call
        lane.espooler = MagicMock()
        result = _make_spool_result()
        _stub_get_spool(spool, result)
        spool.set_spoolID(lane, 42, gcmd=gcmd)
        # extruder_temp should NOT be overwritten when the flag is True
        assert lane.extruder_temp is None

    def test_none_result_from_get_spool_calls_afc_error(self):
        """A failed/not-found lookup delivers None to the callback (get_spool
        already logs its own "not found" message); _apply_spool_data must
        still report it via AFC_error rather than crashing."""
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        lane = _make_lane()
        lane.remember_spool = False
        _stub_get_spool(spool, None)
        spool.set_spoolID(lane, 42, gcmd=gcmd)
        spool.afc.error.AFC_error.assert_called_once()
        assert "42" in spool.afc.error.AFC_error.call_args[0][0]

    def test_exception_while_applying_spool_data_calls_afc_error(self):
        """An exception raised while processing a successful response (e.g.
        malformed data) must still be caught and reported, not crash."""
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        lane = _make_lane()
        lane.remember_spool = False
        _stub_get_spool(spool, {"filament": None})  # .get() on None -> AttributeError
        spool.set_spoolID(lane, 42, gcmd=gcmd)
        spool.afc.error.AFC_error.assert_called_once()

    def test_get_spool_int_conversion_failure_calls_afc_error(self):
        """SpoolID that can't convert to int (defensive edge case; normal
        callers already validate) must be reported, not crash, and must not
        dispatch a lookup at all."""
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        lane = _make_lane()
        lane.remember_spool = False
        spool.afc.moonraker.get_spool = MagicMock()
        spool.set_spoolID(lane, "not-a-number", gcmd=gcmd)
        spool.afc.error.AFC_error.assert_called_once()
        spool.afc.moonraker.get_spool.assert_not_called()

    def test_valid_spool_id_dispatches_async_lookup_without_blocking(self):
        """set_spoolID must not block on the lookup: with a callback that
        never fires, the lane must remain unmodified when set_spoolID returns."""
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        lane = _make_lane()
        lane.remember_spool = False
        original_spool_id = lane.spool_id
        spool.afc.moonraker.get_spool = MagicMock()  # never invokes its callback

        spool.set_spoolID(lane, 42, gcmd=gcmd)

        spool.afc.moonraker.get_spool.assert_called_once()
        assert spool.afc.moonraker.get_spool.call_args[0][0] == 42
        assert lane.spool_id == original_spool_id
        spool.afc.save_vars.assert_not_called()

    def test_sync_clear_path_calls_on_done(self):
        """Covers the synchronous branch of set_spoolID (no moonraker lookup
        needed) still invoking on_done."""
        gcmd = _make_gcmd()
        spool = _make_spool()
        lane = _make_lane()
        lane.remember_spool = False
        on_done = MagicMock()
        spool.set_spoolID(lane, "", on_done=on_done, gcmd=gcmd)
        on_done.assert_called_once_with()

    def test_async_path_calls_on_done_via_apply_spool_data(self):
        """Covers _apply_spool_data's finally block invoking on_done once
        the async lookup resolves through the real set_spoolID/get_spool wiring."""
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        lane = _make_lane()
        lane.remember_spool = False
        lane.espooler = MagicMock()
        _stub_get_spool(spool, _make_spool_result())
        on_done = MagicMock()
        spool.set_spoolID(lane, 42, on_done=on_done, gcmd=gcmd)
        on_done.assert_called_once_with()

    def test_empty_spool_id_with_spoolman_not_remember_spool_clears_values(self):
        """spoolman not None + SpoolID='' + not remember_spool → clear_values."""
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        lane = _make_lane()
        lane.remember_spool = False
        spool.clear_values = MagicMock()
        spool.set_spoolID(lane, "", gcmd=gcmd)
        spool.clear_values.assert_called_once_with(lane)
    
    def test_remember_spool_clear_spoolid(self):
        gcmd = _make_gcmd()
        spool = self._make_spool_with_spoolman()
        lane = _make_lane()
        lane.remember_spool = True
        spool.clear_values = MagicMock()
        spool.set_spoolID(lane, "", gcmd=gcmd)
        spool.clear_values.assert_not_called()

# ── cmd_SET_SPOOL_ID ──────────────────────────────────────────────────────────

class TestCmdSetSpoolID:

    def test_uid_found_assigns_matching_spool_id(self):
        spool = _make_spool()
        spool.afc.spoolman = MagicMock()
        spool.afc.moonraker = MagicMock()
        spool.afc.moonraker.spoolman_version = (0, 27, 0)
        lane = _make_lane("lane1")
        lane.spool_id = None
        spool.afc.lanes = {"lane1": lane}
        spool.afc.current = None
        spool._apply_spool_data = MagicMock()

        tag_uid = "04CA8F13D92A81"
        spool.cmd_SET_SPOOL_ID(
            _make_gcmd(LANE="lane1", TAG_UID=tag_uid, SPOOL_ID="5")
        )
        callback = spool.afc.moonraker.get_spool_by_tag.call_args.args[1]
        match = {"id": 17, "tags": [{"uid": tag_uid}]}
        callback([match])

        spool._apply_spool_data.assert_called_once()
        assert spool._apply_spool_data.call_args.args[:4] == (lane, 17, match, True)
        spool.afc.moonraker.get_spool.assert_not_called()

    def test_uid_not_found_falls_back_to_spool_id(self):
        spool = _make_spool()
        spool.afc.spoolman = MagicMock()
        spool.afc.moonraker = MagicMock()
        spool.afc.moonraker.spoolman_version = (0, 27, 0)
        lane = _make_lane("lane1")
        lane.spool_id = None
        spool.afc.lanes = {"lane1": lane}
        spool.afc.current = None
        spool._apply_spool_data = MagicMock()

        spool.cmd_SET_SPOOL_ID(
            _make_gcmd(LANE="lane1", TAG_UID="04CA8F13D92A81", SPOOL_ID="5")
        )
        callback = spool.afc.moonraker.get_spool_by_tag.call_args.args[1]
        callback([])

        assert spool.afc.moonraker.get_spool.call_args.args[0] == 5
        data = _make_spool_result()
        spool.afc.moonraker.get_spool.call_args.args[1](data)
        spool._apply_spool_data.assert_called_once()
        assert spool._apply_spool_data.call_args.args[:4] == (lane, 5, data, True)

    def test_no_op_when_spoolman_is_none(self):
        spool = _make_spool()
        spool.afc.spoolman = None
        lane = _make_lane("lane1")
        spool.afc.lanes = {"lane1": lane}
        gcmd = _make_gcmd(LANE="lane1", SPOOL_ID="42")
        spool.set_spoolID = MagicMock()
        spool.cmd_SET_SPOOL_ID(gcmd)
        spool.set_spoolID.assert_not_called()

    def test_invalid_spool_id_string_logs_error(self):
        spool = _make_spool()
        spool.afc.spoolman = MagicMock()
        lane = _make_lane("lane1")
        spool.afc.lanes = {"lane1": lane}
        gcmd = _make_gcmd(LANE="lane1", SPOOL_ID="not_a_number")
        spool.set_spoolID = MagicMock()
        spool.cmd_SET_SPOOL_ID(gcmd)
        errors = [m for lvl, m in spool.logger.messages if lvl == "error"]
        assert len(errors) > 0
        spool.set_spoolID.assert_not_called()

    def test_spool_already_assigned_to_other_lane_logs_error(self):
        spool = _make_spool()
        spool.afc.spoolman = MagicMock()
        lane1 = _make_lane("lane1")
        lane1.spool_id = None
        lane2 = _make_lane("lane2")
        lane2.spool_id = 42
        spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
        gcmd = _make_gcmd(LANE="lane1", SPOOL_ID="42")
        spool.set_spoolID = MagicMock()
        spool.cmd_SET_SPOOL_ID(gcmd)
        errors = [m for lvl, m in spool.logger.messages if lvl == "error"]
        assert len(errors) > 0
        spool.set_spoolID.assert_not_called()

    def test_valid_assignment_calls_set_spool_id(self):
        spool = _make_spool()
        spool.afc.spoolman = MagicMock()
        lane1 = _make_lane("lane1")
        lane1.spool_id = None
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.current = None
        gcmd = _make_gcmd(LANE="lane1", SPOOL_ID="5")
        spool.set_spoolID = MagicMock()
        spool.cmd_SET_SPOOL_ID(gcmd)
        spool.set_spoolID.assert_called_once()
        call = spool.set_spoolID.call_args
        assert call.args == (lane1, 5)
        assert callable(call.kwargs["on_done"])

    def test_does_not_touch_filament_id_before_the_lookup(self):
        spool = _make_spool()
        spool.afc.spoolman = MagicMock()
        lane1 = _make_lane("lane1")
        lane1.spool_id = 4
        lane1.filament_id = "OFDSrzZ8"
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.current = None
        spool.set_spoolID = MagicMock()
        spool.cmd_SET_SPOOL_ID(_make_gcmd(LANE="lane1", SPOOL_ID="5"))
        assert lane1.filament_id == "OFDSrzZ8"

    def test_no_spoolid_provided_set_spool_id(self):
        spool = _make_spool()
        spool.afc.spoolman = MagicMock()
        lane1 = _make_lane("lane1")
        lane1.spool_id = None
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.current = None
        gcmd = _make_gcmd(LANE="lane1")
        spool.set_spoolID = MagicMock()
        spool.cmd_SET_SPOOL_ID(gcmd)
        spool.set_spoolID.assert_called_once()
        call = spool.set_spoolID.call_args
        assert call.args == (lane1, '')
        assert callable(call.kwargs["on_done"])

    def test_no_lane_param_logs_info(self):
        """spoolman not None + lane=None → log info + return."""
        spool = _make_spool()
        spool.afc.spoolman = MagicMock()
        gcmd = _make_gcmd()  # no LANE key
        spool.cmd_SET_SPOOL_ID(gcmd)
        assert spool.logger.messages == [("info", "No LANE Defined")]

    def test_lane_not_in_lanes_logs_info(self):
        """spoolman not None + lane not in lanes → log info + return."""
        spool = _make_spool()
        spool.afc.spoolman = MagicMock()
        spool.afc.lanes = {}
        gcmd = _make_gcmd(LANE="ghost", SPOOL_ID="7")
        spool.cmd_SET_SPOOL_ID(gcmd)
        assert spool.logger.messages == [("info", "ghost Unknown")]

    def test_calls_set_active_spool_when_lane_is_current(self):
        """cur_lane.name == afc.current → set_active_spool called once
        set_spoolID's on_done callback fires (deferred, since set_spoolID's
        actual assignment can be async)."""
        spool = _make_spool()
        spool.afc.spoolman = MagicMock()
        lane1 = _make_lane("lane1")
        lane1.spool_id = None
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.current = "lane1"  # lane1 is the active lane
        gcmd = _make_gcmd(LANE="lane1", SPOOL_ID="9")
        spool.set_spoolID = MagicMock()
        spool.set_active_spool = MagicMock()

        spool.cmd_SET_SPOOL_ID(gcmd)

        spool.set_active_spool.assert_not_called()
        on_done = spool.set_spoolID.call_args.kwargs["on_done"]
        lane1.spool_id = 9  # simulate set_spoolID having applied the new id
        on_done()
        spool.set_active_spool.assert_called_once_with(9)

    def test_does_not_call_set_active_spool_when_lane_not_current(self):
        spool = _make_spool()
        spool.afc.spoolman = MagicMock()
        lane1 = _make_lane("lane1")
        lane1.spool_id = None
        spool.afc.lanes = {"lane1": lane1}
        spool.afc.current = "lane2"  # a different lane is active
        gcmd = _make_gcmd(LANE="lane1", SPOOL_ID="9")
        spool.set_spoolID = MagicMock()
        spool.set_active_spool = MagicMock()

        spool.cmd_SET_SPOOL_ID(gcmd)
        on_done = spool.set_spoolID.call_args.kwargs["on_done"]
        on_done()

        spool.set_active_spool.assert_not_called()


# ── Auto switch debounce flag reset ──────────────────────────────────────────

class TestAutoSwitchFlagReset:
    def test_set_values_resets_auto_switch_flag(self):
        gcmd = _make_gcmd()
        spool = _make_spool()
        lane = _make_lane("lane1")
        lane.auto_switch_triggered = True
        lane.remember_spool = False
        spool._set_values(lane, gcmd=gcmd)
        assert lane.auto_switch_triggered is False

    def test_clear_values_resets_auto_switch_flag(self):
        gcmd = _make_gcmd()
        spool = _make_spool()
        lane = _make_lane("lane1")
        lane.auto_switch_triggered = True
        lane.clear_lane_data = MagicMock()
        spool.clear_values(lane)
        assert lane.auto_switch_triggered is False

    def test_set_spoolID_resets_auto_switch_flag(self):
        gcmd = _make_gcmd()
        spool = _make_spool()
        spool.afc.spoolman = "http://spoolman:7912"
        spool.afc.moonraker = MagicMock()
        result = {
            'filament': {
                'material': 'PLA',
                'settings_extruder_temp': 210,
                'settings_bed_temp': 60,
                'density': 1.24,
                'diameter': 1.75,
                'color_hex': 'FF0000',
            },
            'remaining_weight': 800,
            'spool_weight': 190,
            'initial_weight': 1000,
        }
        spool.afc.moonraker.get_spool.side_effect = lambda id, callback: callback(result)
        lane = _make_lane("lane1")
        lane.auto_switch_triggered = True
        lane.espooler = MagicMock()
        lane.espooler.espooler_values = MagicMock()
        spool.set_spoolID(lane, "123", gcmd=gcmd)
        assert lane.auto_switch_triggered is False

class TestSetSnapmakerFilamentParams:
    def create_print_task_config(self):
        config = {
            "filament_vendor": ["NONE"]*4,
            "filament_type": ["NONE"]*4,
            "filament_sub_type": ["NONE"]*4,
            "filament_color": ["NONE"]*4,
            "filament_color_rgba": ["NONE"]*4,
            "filament_color_multi": ["NONE"]*4,
        }
        return config

    def test_no_snapmaker_printer(self):
        spool = _make_spool()
        spool.afc.snapmaker_printer = False  # explicit: default is False
        lane = _make_lane("lane1")
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)
        spool.printer.update_snapmaker_config_file.assert_not_called()
    
    def test_snapmaker_printer_print_task_none(self):
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        lane = _make_lane("lane1")
        spool.printer = MagicMock()
        spool.print_task_config_obj = None
        spool.set_snapmaker_filament_params(lane)
        spool.printer.update_snapmaker_config_file.assert_not_called()
    
    def test_snapmaker_printer_tool_not_loaded(self):
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        lane = _make_lane("lane1")
        lane.tool_loaded = False
        lane.extruder_obj.lane_loaded = lane.name
        lane.extruder_obj.is_standalone.return_value = False
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)
        spool.printer.update_snapmaker_config_file.assert_not_called()

    def test_standalone_lane_not_prepped_or_loaded_does_not_update(self):
        """A standalone lane sitting idle, never prepped or loaded to the buffer, must not update
        print_task_config: only prep_state/load_state being True opts a standalone lane in
        without a full toolhead load."""
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        # A valid config here, rather than an unconfigured mock, means a regressed
        # eligibility guard would actually update it instead of crashing on the mock
        # and landing on assert_not_called() for the wrong reason.
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        lane = _make_lane("lane1")
        lane.tool_loaded = False
        lane.extruder_obj.is_standalone.return_value = True
        lane.prep_state = False
        lane.load_state = False
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)
        spool.printer.update_snapmaker_config_file.assert_not_called()
        assert spool.logger.messages == []

    def test_standalone_lane_prepped_updates_without_toolhead_load(self):
        """Independent coverage of the `prep_state` operand of
        `prep_state or load_state`: load_state is False here, so prep_state alone
        must be what lets a standalone lane with no toolhead load through."""
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG, config_path
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        spool.print_task_config_obj.config_path = config_path
        lane = _make_lane("lane1")
        lane.tool_loaded = False
        lane.extruder_obj.is_standalone.return_value = True
        lane.prep_state = True
        lane.load_state = False
        lane.material = "PLA"
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)
        payload = spool.printer.update_snapmaker_config_file.call_args[0][1]
        assert payload["filament_type"][0] == "PLA"
        assert spool.print_task_config_obj.print_task_config["filament_type"][0] == "PLA"
        spool.printer.update_snapmaker_config_file.assert_called_with(
            config_path,
            spool.print_task_config_obj.print_task_config,
            DEFAULT_PRINT_TASK_CONFIG
        )

    def test_standalone_lane_loaded_to_buffer_updates_without_toolhead_load(self):
        """Independent coverage of the `load_state` operand: prep_state is False
        here, so load_state alone must be what lets a standalone lane with no
        toolhead load through."""
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG, config_path
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        spool.print_task_config_obj.config_path = config_path
        lane = _make_lane("lane1")
        lane.tool_loaded = False
        lane.extruder_obj.is_standalone.return_value = True
        lane.prep_state = False
        lane.load_state = True
        lane.material = "PETG"
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)
        payload = spool.printer.update_snapmaker_config_file.call_args[0][1]
        assert payload["filament_type"][0] == "PETG"
        assert spool.print_task_config_obj.print_task_config["filament_type"][0] == "PETG"
        spool.printer.update_snapmaker_config_file.assert_called_with(
            config_path,
            spool.print_task_config_obj.print_task_config,
            DEFAULT_PRINT_TASK_CONFIG
        )

    def test_unit_attached_lane_prepped_but_not_loaded_does_not_update(self):
        """Independent coverage of the `is_standalone()` operand: prep_state is
        True here, but is_standalone() is False, so a unit-attached lane still
        needs the full toolhead-load path. Prep/load alone isn't enough for it."""
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        lane = _make_lane("lane1")
        lane.tool_loaded = False
        lane.extruder_obj.is_standalone.return_value = False
        lane.prep_state = True
        lane.load_state = True
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)
        spool.printer.update_snapmaker_config_file.assert_not_called()

    def test_snapmaker_printer_lane_name_not_match(self):
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        lane = _make_lane("lane1")
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = "lane2"
        lane.extruder_obj.is_standalone.return_value = False
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)
        spool.printer.update_snapmaker_config_file.assert_not_called()
    
    def test_snapmaker_printer_exception(self):
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG, config_path
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        spool.print_task_config_obj.config_path = config_path
        lane = _make_lane("lane1")
        lane.color = "#123456"
        lane.material = "PLA"
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = lane.name
        spool.printer = MagicMock()
        spool.printer.update_snapmaker_config_file.side_effect = RuntimeError("Creating error")
        spool.set_snapmaker_filament_params(lane)
        levels = [lvl for lvl, _ in spool.logger.messages]
        # The debug entry is traceback.format_exc(), whose exact text is
        # environment-dependent (file paths/line numbers) so only its
        # presence is checked; the error message is asserted verbatim.
        assert levels == ["error", "debug"]
        assert spool.logger.messages[0] == (
            "error", "Error when trying to update colors for snapmaker print_task_config"
        )
    
    def test_snapmaker_printer_extruder_update_called(self):
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG, config_path
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        spool.print_task_config_obj.config_path = config_path
        lane = _make_lane("lane1")
        lane.color = "#123456"
        lane.material = "PLA"
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = lane.name
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)
        spool.printer.update_snapmaker_config_file.assert_called_with(
            config_path,
            spool.print_task_config_obj.print_task_config,
            DEFAULT_PRINT_TASK_CONFIG
        )

    def test_snapmaker_printer_extruder_check_material(self):
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        lane = _make_lane("lane1")
        lane.color = "#123456"
        lane.material = "PLA"
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = lane.name
        lane.multi_color = []
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)

        print_task_config = spool.print_task_config_obj.print_task_config

        assert print_task_config["filament_vendor"][0] == "Generic"
        assert print_task_config["filament_type"][0] == lane.material
        assert print_task_config["filament_sub_type"][0] == "NONE"
    
    def test_snapmaker_printer_extruder_check_vendor(self):
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        lane = _make_lane("lane1")
        lane.color = "#123456"
        lane.material = "PLA"
        lane.tool_loaded = True
        lane.spool_vendor = "Polymaker"
        lane.extruder_obj.lane_loaded = lane.name
        lane.multi_color = []
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)

        print_task_config = spool.print_task_config_obj.print_task_config

        assert print_task_config["filament_vendor"][0] == lane.spool_vendor
        assert print_task_config["filament_type"][0] == lane.material
        assert print_task_config["filament_sub_type"][0] == "NONE"

    def test_snapmaker_printer_extruder_check_material_NONE(self):
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.afc.default_material_type = None
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        lane = _make_lane("lane1")
        lane.color = "#123456"
        lane.material = ""
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = lane.name
        lane.multi_color = []
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)

        print_task_config = spool.print_task_config_obj.print_task_config

        assert print_task_config["filament_vendor"][0] == "Generic"
        assert print_task_config["filament_type"][0] == "NONE"
        assert print_task_config["filament_sub_type"][0] == "NONE"

    def test_snapmaker_printer_extruder_check_material_default(self):
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.afc.default_material_type = "ABS"
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG

        lane = _make_lane("lane1")
        lane.color = "#123456"
        lane.material = ""
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = lane.name
        lane.multi_color = []
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)

        print_task_config = spool.print_task_config_obj.print_task_config

        assert print_task_config["filament_vendor"][0] == "Generic"
        assert print_task_config["filament_type"][0] == "ABS"
        assert print_task_config["filament_sub_type"][0] == "NONE"

    def test_snapmaker_printer_extruder_recognized_type_with_dash_is_kept_as_is(self):
        """A type that matches FILAMENT_PROTO_MAIN_TYPE_MAPPING, dash included,
        is stored exactly as given: the dash must not be stripped."""
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        lane = _make_lane("lane1")
        lane.color = "#123456"
        lane.material = "PETG-CF"
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = lane.name
        lane.multi_color = []
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)

        print_task_config = spool.print_task_config_obj.print_task_config

        assert print_task_config["filament_type"][0] == "PETG-CF"
        assert spool.logger.messages == []

    def test_snapmaker_printer_extruder_special_characters_and_digits_are_stripped_first(self):
        """Special characters and digits, but not "-", are stripped before the mapping check,
        so "PETG-CF+1" resolves to the recognized "PETG-CF" rather than warning."""
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        lane = _make_lane("lane1")
        lane.color = "#123456"
        lane.material = "PETG-CF+1"
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = lane.name
        lane.multi_color = []
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)

        print_task_config = spool.print_task_config_obj.print_task_config

        assert print_task_config["filament_type"][0] == "PETG-CF"
        assert spool.logger.messages == []

    def test_snapmaker_printer_extruder_recognized_type_with_a_digit_is_kept_as_is(self):
        """"PA6-CF" and "PA-CF" are distinct, recognized types. Normalizing an already
        recognized value would strip the "6" and silently store the wrong one."""
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        lane = _make_lane("lane1")
        lane.color = "#123456"
        lane.material = "PA6-CF"
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = lane.name
        lane.multi_color = []
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)

        print_task_config = spool.print_task_config_obj.print_task_config

        assert print_task_config["filament_type"][0] == "PA6-CF"
        assert spool.logger.messages == []

    def test_snapmaker_printer_extruder_recognized_type_with_suffix_keeps_its_digit(self):
        """"PA6-CF+1" carries an extruder-variant suffix on a recognized type whose own
        name has a digit. Stripping the suffix must not also strip the "6", or this
        silently resolves to the different, also-recognized "PA-CF"."""
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        lane = _make_lane("lane1")
        lane.color = "#123456"
        lane.material = "PA6-CF+1"
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = lane.name
        lane.multi_color = []
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)

        print_task_config = spool.print_task_config_obj.print_task_config

        assert print_task_config["filament_type"][0] == "PA6-CF"
        assert spool.logger.messages == []

    def test_snapmaker_printer_extruder_digits_alone_are_stripped(self):
        """Independent coverage of the digit-stripping, separate from the
        dash-preserving/special-character cases above: "PLA2" has no special
        characters, only a trailing digit, which must still be stripped."""
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        lane = _make_lane("lane1")
        lane.color = "#123456"
        lane.material = "PLA2"
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = lane.name
        lane.multi_color = []
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)

        print_task_config = spool.print_task_config_obj.print_task_config

        assert print_task_config["filament_type"][0] == "PLA"
        assert spool.logger.messages == []

    def test_snapmaker_printer_extruder_all_digit_material_falls_back_to_none(self):
        """A material that's nothing but digits strips down to an empty string,
        which must still fall back to NONE silently (NONE is the expected
        sentinel, not an unrecognized type, so it must not warn)."""
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        lane = _make_lane("lane1")
        lane.color = "#123456"
        lane.material = "123"
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = lane.name
        lane.multi_color = []
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)

        print_task_config = spool.print_task_config_obj.print_task_config

        assert print_task_config["filament_type"][0] == "NONE"
        assert spool.logger.messages == []

    def test_snapmaker_printer_extruder_unrecognized_type_warns_and_falls_back_to_none(self):
        """A material that doesn't match any key in FILAMENT_PROTO_MAIN_TYPE_MAPPING,
        even after stripping, must warn the user and fall back to NONE rather than
        sending an unrecognized value to snapmaker."""
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        lane = _make_lane("lane1")
        lane.color = "#123456"
        lane.material = "XYZ123"
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = lane.name
        lane.multi_color = []
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)

        print_task_config = spool.print_task_config_obj.print_task_config

        assert print_task_config["filament_type"][0] == "NONE"
        assert spool.logger.messages == [(
            "warning",
            "Lane lane1: filament type 'XYZ' is not a snapmaker filament "
            "type, setting filament_type to NONE for this toolhead."
        )]

    def test_unrecognized_type_warning_is_not_repeated_for_the_same_lane_and_material(self):
        """A repeated sync or tool load with the same unrecognized material on the
        same lane must not log the warning again, to avoid spamming it every time."""
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        lane = _make_lane("lane1")
        lane.color = "#123456"
        lane.material = "XYZ123"
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = lane.name
        lane.multi_color = []
        spool.printer = MagicMock()

        spool.set_snapmaker_filament_params(lane)
        spool.set_snapmaker_filament_params(lane)

        print_task_config = spool.print_task_config_obj.print_task_config
        assert print_task_config["filament_type"][0] == "NONE"
        assert spool.logger.messages == [(
            "warning",
            "Lane lane1: filament type 'XYZ' is not a snapmaker filament "
            "type, setting filament_type to NONE for this toolhead."
        )]

    def test_warning_fires_again_after_the_lane_is_cleared_eg_ejected(self):
        """clear_values (run on eject/unload) drops this lane from the
        dedup set, so a new spool with the same bad material still warns."""
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        lane = _make_lane("lane1")
        lane.color = "#123456"
        lane.material = "XYZ123"
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = lane.name
        lane.multi_color = []
        lane.clear_lane_data = MagicMock()
        spool.printer = MagicMock()

        spool.set_snapmaker_filament_params(lane)
        spool.clear_values(lane)
        lane.material = "XYZ123"
        spool.set_snapmaker_filament_params(lane)

        assert spool.logger.messages == [
            ("warning",
             "Lane lane1: filament type 'XYZ' is not a snapmaker filament "
             "type, setting filament_type to NONE for this toolhead."),
            ("warning",
             "Lane lane1: filament type 'XYZ' is not a snapmaker filament "
             "type, setting filament_type to NONE for this toolhead."),
        ]

    def test_snapmaker_printer_extruder_no_material_defaults_to_none_without_warning(self):
        """An empty material, with no lane.material and no default_material_type, falls back to
        NONE silently. NONE is the expected sentinel, not an unrecognized type, so it must not
        warn."""
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.afc.default_material_type = None
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        lane = _make_lane("lane1")
        lane.color = "#123456"
        lane.material = ""
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = lane.name
        lane.multi_color = []
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)

        print_task_config = spool.print_task_config_obj.print_task_config

        assert print_task_config["filament_type"][0] == "NONE"
        assert spool.logger.messages == []

    def test_snapmaker_printer_extruder_check_single_color(self):
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        lane = _make_lane("lane1")
        lane.color = "#123456"
        lane.material = "PLA"
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = lane.name
        lane.multi_color = []
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)

        print_task_config = spool.print_task_config_obj.print_task_config

        assert print_task_config["filament_color"][0] == int("FF123456", 16) 
        assert print_task_config["filament_color_rgba"][0] == "123456FF"
        assert print_task_config["filament_color_multi"][0]["mode"] == 0
        assert print_task_config["filament_color_multi"][0]["nums"] == 1
        assert print_task_config["filament_color_multi"][0]["colors"] == ["123456"]
    
    def test_snapmaker_printer_extruder_check_no_color(self):
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        lane = _make_lane("lane1")
        lane.color = ""
        lane.material = "PLA"
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = lane.name
        lane.multi_color = []
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)

        print_task_config = spool.print_task_config_obj.print_task_config

        assert print_task_config["filament_color"][0] == int("FFFFFFFF", 16) 
        assert print_task_config["filament_color_rgba"][0] == "FFFFFFFF"
        assert print_task_config["filament_color_multi"][0]["mode"] == 0
        assert print_task_config["filament_color_multi"][0]["nums"] == 1
        assert print_task_config["filament_color_multi"][0]["colors"] == ["FFFFFF"]

    def test_snapmaker_printer_extruder_check_multi_color(self):
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        lane = _make_lane("lane1")
        lane.multi_color = ["123456", "589465", "725893"]
        lane.color = "#123456"
        lane.material = "PLA"
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = lane.name
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)

        print_task_config = spool.print_task_config_obj.print_task_config
        
        assert print_task_config["filament_color"][0] == int("FF123456", 16) 
        assert print_task_config["filament_color_rgba"][0] == "123456FF"
        assert print_task_config["filament_color_multi"][0]["mode"] == 1
        assert print_task_config["filament_color_multi"][0]["nums"] == 3
        assert print_task_config["filament_color_multi"][0]["colors"] == ["123456", "589465", "725893"]

    def test_snapmaker_printer_extruder3_check_multi_color(self):
        from tests.conftest import _make_print_task_config, _make_filament_protocol_mock
        import sys
        sys.modules.setdefault("extras.print_task_config", _make_print_task_config())
        sys.modules.setdefault("extras.filament_protocol", _make_filament_protocol_mock())
        from extras.print_task_config import DEFAULT_PRINT_TASK_CONFIG
        spool = _make_spool()
        spool.afc.snapmaker_printer = True
        spool.print_task_config_obj = MagicMock()
        spool.print_task_config_obj.print_task_config = DEFAULT_PRINT_TASK_CONFIG
        extruder_num = 3
        lane = _make_lane("lane1", f"extruder{extruder_num}", extruder_num)
        lane.multi_color = ["123456", "589465", "725893"]
        lane.color = "#123456"
        lane.material = "PLA"
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = lane.name
        spool.printer = MagicMock()
        spool.set_snapmaker_filament_params(lane)

        print_task_config = spool.print_task_config_obj.print_task_config
        
        assert print_task_config["filament_color"][extruder_num] == int("FF123456", 16), print_task_config 
        assert print_task_config["filament_color_rgba"][extruder_num] == "123456FF"
        assert print_task_config["filament_color_multi"][extruder_num]["mode"] == 1
        assert print_task_config["filament_color_multi"][extruder_num]["nums"] == 3
        assert print_task_config["filament_color_multi"][extruder_num]["colors"] == ["123456", "589465", "725893"]


# ── load_config ──────────────────────────────────────────────────────────────

class TestLoadConfig:
    def test_returns_afc_spool_instance(self):
        from tests.conftest import MockAFC, MockConfig, MockPrinter

        afc = MockAFC()
        printer = MockPrinter(afc=afc)
        config = MockConfig(name="AFC_Spool", printer=printer)
        result = load_config(config)
        assert isinstance(result, AFCSpool)

    def test_registers_klippy_connect_handler(self):
        """Proves load_config actually wires the real constructor through,
        not just that some AFCSpool-shaped object comes back."""
        from tests.conftest import MockAFC, MockConfig, MockPrinter

        afc = MockAFC()
        printer = MockPrinter(afc=afc)
        config = MockConfig(name="AFC_Spool", printer=printer)
        load_config(config)
        assert printer._event_handlers.get("klippy:connect")


# ── SET_SPOOL_ID with UID (Spoolman native tags) ─────────────────────────────

def _make_tag_spool(spool_id=17, tag_uids=("04A2B3C4",)):
    """A Spoolman spool object linked to the given tag UIDs."""
    result = _make_spool_result()
    result["id"] = spool_id
    result["tags"] = [{"uid": tag_uid, "format": "ntag"} for tag_uid in tag_uids]
    return result


def _make_spool_for_tags():
    spool = _make_spool()
    spool.afc.spoolman = MagicMock()
    spool.afc.moonraker = MagicMock()
    spool.afc.moonraker.spoolman_version = (0, 27, 0)
    lane1 = _make_lane("lane1")
    lane2 = _make_lane("lane2")
    spool.afc.lanes = {"lane1": lane1, "lane2": lane2}
    spool.afc.current = None
    return spool, lane1, lane2


class TestCmdSetSpoolIDWithUID:
    def test_uid_starts_tag_lookup_with_int_fallback(self):
        spool, lane1, _ = _make_spool_for_tags()
        spool._set_spool_by_tag = MagicMock()
        spool.set_spoolID = MagicMock()
        spool.cmd_SET_SPOOL_ID(_make_gcmd(LANE="lane1", TAG_UID="04:a2:b3:c4", SPOOL_ID="5"))
        spool._set_spool_by_tag.assert_called_once_with(lane1, "04:a2:b3:c4", 5)
        spool.set_spoolID.assert_not_called()

    def test_uid_without_spool_id_passes_empty_fallback(self):
        spool, lane1, _ = _make_spool_for_tags()
        spool._set_spool_by_tag = MagicMock()
        spool.cmd_SET_SPOOL_ID(_make_gcmd(LANE="lane1", TAG_UID="04A2B3C4"))
        spool._set_spool_by_tag.assert_called_once_with(lane1, "04A2B3C4", '')

    def test_uid_with_invalid_spool_id_logs_error_and_skips_lookup(self):
        spool, _, _ = _make_spool_for_tags()
        spool._set_spool_by_tag = MagicMock()
        spool.cmd_SET_SPOOL_ID(_make_gcmd(LANE="lane1", TAG_UID="04A2B3C4", SPOOL_ID="abc"))
        assert spool.logger.messages == [("error", "Invalid spool ID: abc")]
        spool._set_spool_by_tag.assert_not_called()

    def test_uid_skips_up_front_duplicate_check(self):
        """The duplicate check for a UID runs once the lookup returns, not here."""
        spool, _, lane2 = _make_spool_for_tags()
        lane2.spool_id = 5
        spool._set_spool_by_tag = MagicMock()
        spool._spool_on_other_lane = MagicMock()
        spool.cmd_SET_SPOOL_ID(_make_gcmd(LANE="lane1", TAG_UID="04A2B3C4", SPOOL_ID="5"))
        spool._spool_on_other_lane.assert_not_called()
        spool._set_spool_by_tag.assert_called_once()

    def test_no_uid_empty_spool_id_skips_duplicate_check(self):
        spool, lane1, _ = _make_spool_for_tags()
        spool._spool_on_other_lane = MagicMock()
        spool.set_spoolID = MagicMock()
        spool.cmd_SET_SPOOL_ID(_make_gcmd(LANE="lane1"))
        spool._spool_on_other_lane.assert_not_called()
        assert spool.set_spoolID.call_args.args == (lane1, '')

    def test_no_uid_with_spool_id_runs_duplicate_check(self):
        spool, lane1, _ = _make_spool_for_tags()
        spool._spool_on_other_lane = MagicMock(return_value=False)
        spool.set_spoolID = MagicMock()
        spool.cmd_SET_SPOOL_ID(_make_gcmd(LANE="lane1", SPOOL_ID="5"))
        spool._spool_on_other_lane.assert_called_once_with(lane1, 5)
        assert spool.set_spoolID.call_args.args == (lane1, 5)


class TestSpoolOnOtherLane:
    def test_other_lane_has_spool_logs_error(self):
        spool, lane1, lane2 = _make_spool_for_tags()
        lane2.spool_id = 5
        assert spool._spool_on_other_lane(lane1, 5) is True
        assert spool.logger.messages == [
            ("error", "SpoolId 5 already assigned to a lane, cannot assign to lane1.")]

    def test_same_lane_already_has_spool_is_allowed(self):
        """cur_lane.spool_id == spool_id makes the first condition false on its own."""
        spool, lane1, _ = _make_spool_for_tags()
        lane1.spool_id = 5
        assert spool._spool_on_other_lane(lane1, 5) is False
        assert spool.logger.messages == []

    def test_no_lane_has_spool_is_allowed(self):
        """Differs from cur_lane, but no lane has it: second condition false on its own."""
        spool, lane1, lane2 = _make_spool_for_tags()
        lane1.spool_id = 4
        lane2.spool_id = 6
        assert spool._spool_on_other_lane(lane1, 5) is False
        assert spool.logger.messages == []


class TestNormalizeTagUid:
    @pytest.mark.parametrize("raw", [
        "04:a2:b3:c4",
        "04-A2-B3-C4",
        "04 a2 b3 c4",
        "04.a2_b3.c4",
        "04a2b3c4",
        "0x04A2B3C4",
    ])
    def test_matches_spoolman_normalization(self, raw):
        assert AFCSpool._normalize_tag_uid(raw) == "04A2B3C4"

    def test_only_separators_raises(self):
        with pytest.raises(ValueError, match="^Invalid tag UID: ::$"):
            AFCSpool._normalize_tag_uid("::")

    def test_non_hex_raises(self):
        with pytest.raises(ValueError, match="^Invalid tag UID: 04:ZZ$"):
            AFCSpool._normalize_tag_uid("04:ZZ")


class TestSetSpoolByTag:
    def test_no_moonraker_logs_error(self):
        spool, lane1, _ = _make_spool_for_tags()
        spool.afc.moonraker = None
        spool._set_spool_by_tag(lane1, "04A2B3C4", '')
        assert spool.logger.messages == [
            ("error", "Moonraker is not available, cannot look up tag UID 04A2B3C4")]

    def test_no_spoolman_version_logs_error_and_skips_lookup(self):
        """Covers the `version is None` operand on its own: no cached/parsed
        Spoolman version at all, e.g. the version query failed or hasn't run yet."""
        spool, lane1, _ = _make_spool_for_tags()
        spool.afc.moonraker.spoolman_version = None
        spool._set_spool_by_tag(lane1, "04A2B3C4", '')
        assert spool.logger.messages == [
            ("error", "Tag UID lookup requires Spoolman 0.27.0 or newer, "
                      "please update Spoolman to use this feature")]
        spool.afc.moonraker.get_spool_by_tag.assert_not_called()

    def test_old_spoolman_version_logs_error_and_skips_lookup(self):
        """Covers the `version < MIN_SPOOLMAN_VERSION_FOR_TAG_LOOKUP` operand on its
        own: a real parsed version that's simply too old."""
        spool, lane1, _ = _make_spool_for_tags()
        spool.afc.moonraker.spoolman_version = (0, 26, 9)
        spool._set_spool_by_tag(lane1, "04A2B3C4", '')
        assert spool.logger.messages == [
            ("error", "Tag UID lookup requires Spoolman 0.27.0 or newer, "
                      "please update Spoolman to use this feature")]
        spool.afc.moonraker.get_spool_by_tag.assert_not_called()

    def test_old_spoolman_version_with_fallback_id_applies_fallback(self):
        """A SPOOL_ID fallback still works on Spoolman too old for tag lookups."""
        spool, lane1, _ = _make_spool_for_tags()
        spool.afc.moonraker.spoolman_version = (0, 26, 9)
        spool._filament_id_edits["lane1"] = 2
        spool._lane_resets["lane1"] = 3
        spool._apply_fallback_spool_id = MagicMock()
        spool._set_spool_by_tag(lane1, "04A2B3C4", 5)
        assert spool.logger.messages == [
            ("info", "Spoolman is older than 0.27.0, cannot look up tag UID 04A2B3C4, "
                     "applying SPOOL_ID 5 to lane1")]
        spool.afc.moonraker.get_spool_by_tag.assert_not_called()
        args = spool._apply_fallback_spool_id.call_args.args
        assert args[:2] == (lane1, 5)
        assert args[3:5] == (2, 3)

        on_done = args[2]
        spool._update_active_spool_if_current = MagicMock()
        on_done()
        spool._update_active_spool_if_current.assert_called_once_with(lane1)

    def test_no_spoolman_version_with_fallback_id_applies_fallback(self):
        """Covers the `version is None` operand on its own, same as
        test_no_spoolman_version_logs_error_and_skips_lookup, but with a fallback."""
        spool, lane1, _ = _make_spool_for_tags()
        spool.afc.moonraker.spoolman_version = None
        spool._apply_fallback_spool_id = MagicMock()
        spool._set_spool_by_tag(lane1, "04A2B3C4", 5)
        spool.afc.moonraker.get_spool_by_tag.assert_not_called()
        spool._apply_fallback_spool_id.assert_called_once()

    def test_min_spoolman_version_allows_lookup(self):
        spool, lane1, _ = _make_spool_for_tags()
        spool.afc.moonraker.spoolman_version = (0, 27, 0)
        spool._set_spool_by_tag(lane1, "04A2B3C4", '')
        assert spool.logger.messages == []
        spool.afc.moonraker.get_spool_by_tag.assert_called_once()

    def test_newer_spoolman_version_allows_lookup(self):
        spool, lane1, _ = _make_spool_for_tags()
        spool.afc.moonraker.spoolman_version = (0, 28, 1)
        spool._set_spool_by_tag(lane1, "04A2B3C4", '')
        assert spool.logger.messages == []
        spool.afc.moonraker.get_spool_by_tag.assert_called_once()

    def test_invalid_uid_logs_error_and_skips_lookup(self):
        spool, lane1, _ = _make_spool_for_tags()
        spool._set_spool_by_tag(lane1, "nope", '')
        assert spool.logger.messages == [("error", "Invalid tag UID: nope")]
        spool.afc.moonraker.get_spool_by_tag.assert_not_called()

    def test_looks_up_normalized_uid(self):
        spool, lane1, _ = _make_spool_for_tags()
        spool._set_spool_by_tag(lane1, "04:a2:b3:c4", 5)
        assert spool.afc.moonraker.get_spool_by_tag.call_args.args[0] == "04A2B3C4"

    def test_calls_handle_tag_lookup_with_lookup_result(self):
        spool, lane1, _ = _make_spool_for_tags()
        spool._filament_id_edits["lane1"] = 2
        spool._lane_resets["lane1"] = 3
        spool._handle_tag_lookup = MagicMock()
        spool._set_spool_by_tag(lane1, "04A2B3C4", 5)

        callback = spool.afc.moonraker.get_spool_by_tag.call_args.args[1]
        callback(["spools"])

        spool._handle_tag_lookup.assert_called_once_with(lane1, "04A2B3C4", 5, ["spools"], 2, 3)


class TestHandleTagLookup:
    def test_failed_lookup_reports_error_and_applies_nothing(self):
        spool, lane1, _ = _make_spool_for_tags()
        spool._apply_spool_data = MagicMock()
        spool._handle_tag_lookup(lane1, "04A2B3C4", 5, None, 0, 0)
        spool.afc.error.AFC_error.assert_called_once_with(
            "Spoolman lookup failed for tag UID 04A2B3C4", False, gcmd="callback")
        spool._apply_spool_data.assert_not_called()
        spool.afc.moonraker.get_spool.assert_not_called()

    def test_match_applies_returned_spool_without_second_fetch(self):
        spool, lane1, _ = _make_spool_for_tags()
        spool._apply_spool_data = MagicMock()
        match = _make_tag_spool(17)
        spool._handle_tag_lookup(lane1, "04A2B3C4", 5, [match], 2, 3)
        args = spool._apply_spool_data.call_args.args
        assert args[:4] == (lane1, 17, match, True)
        assert args[5:7] == (2, 3)
        spool.afc.moonraker.get_spool.assert_not_called()

    def test_match_on_done_updates_active_spool(self):
        spool, lane1, _ = _make_spool_for_tags()
        spool._apply_spool_data = MagicMock()
        spool._update_active_spool_if_current = MagicMock()
        spool._handle_tag_lookup(lane1, "04A2B3C4", '', [_make_tag_spool(17)], 0, 0)
        on_done = spool._apply_spool_data.call_args.args[4]
        on_done()
        spool._update_active_spool_if_current.assert_called_once_with(lane1)

    def test_match_uses_first_returned_spool_without_requiring_tags(self):
        """Spoolman >=0.27.0 already filters by tag server side, so a spool with no
        `tags` key is still applied rather than treated as a non-match."""
        spool, lane1, _ = _make_spool_for_tags()
        untagged = _make_spool_result()
        untagged["id"] = 17
        spool._apply_spool_data = MagicMock()
        spool._handle_tag_lookup(lane1, "04A2B3C4", '', [untagged], 0, 0)
        assert spool._apply_spool_data.call_args.args[:4] == (lane1, 17, untagged, True)

    def test_match_on_other_lane_logs_error_and_applies_nothing(self):
        spool, lane1, lane2 = _make_spool_for_tags()
        lane2.spool_id = 17
        spool._apply_spool_data = MagicMock()
        spool._handle_tag_lookup(lane1, "04A2B3C4", 5, [_make_tag_spool(17)], 0, 0)
        assert spool.logger.messages == [
            ("error", "SpoolId 17 already assigned to a lane, cannot assign to lane1.")]
        spool._apply_spool_data.assert_not_called()
        spool.afc.moonraker.get_spool.assert_not_called()

    def test_not_found_uses_fallback_id(self):
        spool, lane1, _ = _make_spool_for_tags()
        spool._apply_spool_data = MagicMock()
        spool._handle_tag_lookup(lane1, "04A2B3C4", 5, [], 2, 3)
        assert spool.afc.moonraker.get_spool.call_args.args[0] == 5
        assert spool.logger.messages == [
            ("info", "Tag UID 04A2B3C4 not found, applying SPOOL_ID 5 to lane1")]

        data = _make_spool_result()
        spool.afc.moonraker.get_spool.call_args.args[1](data)
        args = spool._apply_spool_data.call_args.args
        assert args[:4] == (lane1, 5, data, True)
        assert args[5:7] == (2, 3)

    def test_fallback_on_other_lane_logs_error_and_skips_fetch(self):
        spool, lane1, lane2 = _make_spool_for_tags()
        lane2.spool_id = 5
        spool._handle_tag_lookup(lane1, "04A2B3C4", 5, [], 0, 0)
        assert spool.logger.messages == [
            ("info", "Tag UID 04A2B3C4 not found, applying SPOOL_ID 5 to lane1"),
            ("error", "SpoolId 5 already assigned to a lane, cannot assign to lane1.")]
        spool.afc.moonraker.get_spool.assert_not_called()

    def test_not_found_without_fallback_leaves_lane_unchanged(self):
        spool, lane1, _ = _make_spool_for_tags()
        lane1.spool_id = 8
        lane1.material = "PETG"
        spool._apply_spool_data = MagicMock()
        spool.clear_values = MagicMock()
        spool._handle_tag_lookup(lane1, "04A2B3C4", '', [], 0, 0)
        assert spool.logger.messages == [
            ("info", "No spool linked to tag UID 04A2B3C4, lane1 unchanged")]
        assert lane1.spool_id == 8
        assert lane1.material == "PETG"
        spool.clear_values.assert_not_called()
        spool._apply_spool_data.assert_not_called()
        spool.afc.moonraker.get_spool.assert_not_called()

    def test_lane_reset_during_lookup_discards_stale_match(self):
        """Regression test for a real `_apply_spool_data` call: a lane reset sent
        after the tag lookup request but before its response must still discard the
        result, proving the reset counter captured in `_set_spool_by_tag` is forwarded
        through `_handle_tag_lookup` instead of defaulting to 0."""
        spool, lane1, _ = _make_spool_for_tags()
        lane1.spool_id = None
        resets_at_request = spool._lane_resets.get("lane1", 0)
        spool.cancel_spool_lookups(lane1)
        match = _make_tag_spool(17)
        spool._handle_tag_lookup(lane1, "04A2B3C4", '', [match], 0, resets_at_request)
        assert lane1.spool_id is None

    def test_filament_id_edit_during_lookup_is_preserved(self):
        """Regression test for a real `_apply_spool_data` call: a FILAMENT_ID edit sent
        after the tag lookup request but before its response must not be clobbered by
        the old-spool-clearing logic, proving the edit counter captured in
        `_set_spool_by_tag` is forwarded through `_handle_tag_lookup` instead of
        defaulting to 0."""
        spool, lane1, _ = _make_spool_for_tags()
        lane1.spool_id = 99
        lane1.filament_id = "new_filament"
        edits_at_request = spool._filament_id_edits.get("lane1", 0)
        spool._filament_id_edits["lane1"] = edits_at_request + 1
        match = _make_tag_spool(17)
        spool._handle_tag_lookup(lane1, "04A2B3C4", '', [match], edits_at_request, 0)
        assert lane1.spool_id == 17
        assert lane1.filament_id == "new_filament"


class TestApplyFallbackSpoolId:
    def test_other_lane_has_fallback_logs_error_and_skips_fetch(self):
        spool, lane1, lane2 = _make_spool_for_tags()
        lane2.spool_id = 5
        on_done = MagicMock()
        spool._apply_fallback_spool_id(lane1, 5, on_done, 0, 0)
        assert spool.logger.messages == [
            ("error", "SpoolId 5 already assigned to a lane, cannot assign to lane1.")]
        spool.afc.moonraker.get_spool.assert_not_called()

    def test_fetches_and_applies_fallback_spool(self):
        spool, lane1, _ = _make_spool_for_tags()
        spool._apply_spool_data = MagicMock()
        on_done = MagicMock()
        spool._apply_fallback_spool_id(lane1, 5, on_done, 2, 3)
        assert spool.afc.moonraker.get_spool.call_args.args[0] == 5

        data = _make_spool_result()
        spool.afc.moonraker.get_spool.call_args.args[1](data)
        args = spool._apply_spool_data.call_args.args
        assert args[:5] == (lane1, 5, data, True, on_done)
        assert args[5:7] == (2, 3)

    def test_lane_reset_during_fetch_discards_stale_fallback(self):
        """Regression test for a real `_apply_spool_data` call: a lane reset sent
        after the fallback SPOOL_ID fetch started but before it returns must still
        discard the result, proving the reset counter passed in is forwarded through
        to `_apply_spool_data` instead of defaulting to 0."""
        spool, lane1, _ = _make_spool_for_tags()
        lane1.spool_id = None
        resets_at_request = spool._lane_resets.get("lane1", 0)
        on_done = MagicMock()
        spool._apply_fallback_spool_id(lane1, 5, on_done, 0, resets_at_request)

        spool.cancel_spool_lookups(lane1)
        data = _make_spool_result()
        spool.afc.moonraker.get_spool.call_args.args[1](data)

        assert lane1.spool_id is None
