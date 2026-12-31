"""
Unit tests for extras/AFC.py

Covers:
  - State: string constants
  - AFC_VERSION: version string format
  - afc._remove_after_last: string helper
  - afc._get_message: message queue peek and pop
  - afc.get_status: returns required keys
  - afc._cooldown_last_extruder: old-extruder temp-drop logic
  - afc._heat_next_extruder: explicit next_temp path
  - afc.CHANGE_TOOL: adjusting_temperature with new_extruder_temp
  - afc.CHANGE_TOOL: early-exit paths (bypass active, _heat_next_extruder failure)
  - afc.CHANGE_TOOL: same-lane branch (handle_activate_extruder, current_toolchange)
  - afc.CHANGE_TOOL: unload path (current=None, prep_done=False, unknown lane, TOOL_UNLOAD failure)
  - afc.CHANGE_TOOL: load path (restore_pos flag, in_toolchange, stats callbacks, error_state guard)
  - afc.CHANGE_TOOL: state management (next_lane_load lifecycle, in_toolchange flag, toolchange counter)
  - afc.CHANGE_TOOL: infinite runout (adjusting_temperature flag, status reset, heat with next_temp=None)
  - afc.CHANGE_TOOL: exception handling (bare except, error.AFC_error, finally guarantees)
  - afc.TOOL_LOAD: unload when destination extruder already has a different lane loaded
  - afc.cmd_CHANGE_TOOL: NEW_EXTRUDER_TEMP parameter parsing
"""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch
import pytest

from extras.AFC import afc, State, AFC_VERSION
from extras.AFC_lane import AFCLaneState, AFCMoveWarning
from gcode import CommandError
from klippy import Printer

from tests.test_AFC_lane import _make_afc_lane


def _build_gcmd(params=None, commandline=""):
    """Build a gcmd mock backed by MockGCodeCommand, matching real Klipper's
    sentinel-based .get()/.get_int()/.get_float() semantics -- a parameter
    with no value in params and no default supplied by the caller raises,
    rather than silently returning None."""
    from tests.conftest import MockGCodeCommand
    return MockGCodeCommand(params=params or {}, commandline=commandline)


# ── State constants ───────────────────────────────────────────────────────────

class TestStateConstants:
    def test_init_value(self):
        assert State.INIT == "Initialized"

    def test_idle_value(self):
        assert State.IDLE == "Idle"

    def test_error_value(self):
        assert State.ERROR == "Error"

    def test_loading_value(self):
        assert State.LOADING == "Loading"

    def test_unloading_value(self):
        assert State.UNLOADING == "Unloading"

    def test_ejecting_lane_value(self):
        assert State.EJECTING_LANE == "Ejecting"

    def test_moving_lane_value(self):
        assert State.MOVING_LANE == "Moving"

    def test_restoring_pos_value(self):
        assert State.RESTORING_POS == "Restoring"
    
    def test_tool_swap_value(self):
        assert State.TOOL_SWAP == "ToolSwap"

    def test_tool_dock_value(self):
        assert State.TOOL_DOCK == "ToolDock"

    def test_tool_pickup_value(self):
        assert State.TOOL_PICKUP == "ToolPickup"

    def test_all_constants_are_strings(self):
        # Iterate actual enum members rather than dir(State), which also picks up
        # inherited str methods (capitalize, format, ...) now that State is a str/Enum mixin.
        for member in State:
            assert isinstance(member.value, str)

    def test_all_constants_unique(self):
        values = [member.value for member in State]
        assert len(values) == len(set(values))

    def test_str_returns_plain_value_not_enum_repr(self):
        """str()/f-string formatting must return the plain value (e.g. "Idle"),
        not the default Enum repr ("State.IDLE"), since callers log/serialize
        State values as plain strings."""
        assert str(State.IDLE) == "Idle"
        assert f"{State.TOOL_DOCK}" == "ToolDock"


# ── AFC_VERSION ───────────────────────────────────────────────────────────────

class TestAfcVersion:
    def test_version_is_string(self):
        assert isinstance(AFC_VERSION, str)

    def test_version_has_dots(self):
        assert "." in AFC_VERSION

    def test_version_parts_are_numeric(self):
        parts = AFC_VERSION.split(".")
        for part in parts:
            assert part.isdigit(), f"Non-numeric version part: {part!r}"


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_afc():
    """Build an afc instance bypassing __init__."""
    obj = afc.__new__(afc)

    from tests.conftest import MockAFC, MockLogger, MockPrinter

    inner = MockAFC()
    printer = MockPrinter(afc=inner)
    obj.printer = printer
    obj.logger = MockLogger()
    obj.reactor = inner.reactor
    obj.moonraker = None
    obj._var_write_thread_wait = True
    obj._var_write_thread = MagicMock()
    obj.function = MagicMock()
    obj.gcode = MagicMock()
    obj._rsfc_accepts_gcmd = False
    obj.message_queue = []
    obj.current_loading = None
    obj.next_lane_load = None
    obj.current_state = State.IDLE
    obj.error_state = False
    obj.position_saved = False
    obj.spoolman = None
    obj._td1_present = False
    obj._last_td1_query = 0.0
    obj.lane_data_enabled = False
    obj.units = {}
    obj.lanes = {}
    obj.tools = {}
    obj.hubs = {}
    obj.buffers = {}
    obj.tool_cmds = {}
    obj.led_state = True
    obj.current_toolchange = 0
    obj.number_of_toolchanges = 0
    obj.temp_wait_tolerance = 5
    obj.in_toolchange = False
    obj.get_bypass_state = MagicMock(return_value=False)
    obj._get_quiet_mode = MagicMock(return_value=False)
    obj.poop = False
    obj.poop_cmd = None
    obj.park = False
    obj.park_cmd = None
    obj.wipe = False
    obj.wipe_cmd = None
    obj.park_pre_load = False
    obj.park_pre_load_cmd = None
    obj.kick = False
    obj.kick_cmd = None
    obj.post_load_macro = None
    obj.afcDeltaTime = MagicMock()
    obj.toolhead = MagicMock()
    obj.error = MagicMock()
    obj.print_tool_temperatures = []
    obj.print_data_metadata = None
    obj.disable_print_temp_check = False
    obj.enable_multiple_mapping = False
    obj.active_led_effects = []
    obj.manual_home_has_probe_pos_param = False
    obj.manual_home_requires_gcmd = False
    return obj


# ── _detect_manual_home_signature ───────────────────────────────────────────────

class TestDetectManualHomeSignature:
    def test_legacy_signature_sets_both_flags_false(self):
        """Neither probe_pos nor gcmd exist: both flags stay False."""
        class FakePhoming:
            def manual_home(self, toolhead, endstops, pos, speed, triggered, check_triggered):
                pass

        obj = _make_afc()
        obj._detect_manual_home_signature(FakePhoming())
        assert obj.manual_home_has_probe_pos_param is False
        assert obj.manual_home_requires_gcmd is False

    def test_probe_pos_param_sets_only_that_flag(self):
        """Upstream Klipper's probe_pos addition, without Kalico's gcmd."""
        class FakePhoming:
            def manual_home(self, toolhead, endstops, pos, speed, triggered,
                            check_triggered, probe_pos=False):
                pass

        obj = _make_afc()
        obj._detect_manual_home_signature(FakePhoming())
        assert obj.manual_home_has_probe_pos_param is True
        assert obj.manual_home_requires_gcmd is False

    def test_required_gcmd_param_sets_only_that_flag(self):
        """Kalico PR #1052: gcmd is required (no default), probe_pos absent."""
        class FakePhoming:
            def manual_home(self, toolhead, endstops, pos, speed, triggered,
                            check_triggered, gcmd):
                pass

        obj = _make_afc()
        obj._detect_manual_home_signature(FakePhoming())
        assert obj.manual_home_has_probe_pos_param is False
        assert obj.manual_home_requires_gcmd is True

    def test_gcmd_param_with_default_does_not_set_requires_flag(self):
        """A gcmd parameter with a default is optional, not required."""
        class FakePhoming:
            def manual_home(self, toolhead, endstops, pos, speed, triggered,
                            check_triggered, gcmd=None):
                pass

        obj = _make_afc()
        obj._detect_manual_home_signature(FakePhoming())
        assert obj.manual_home_requires_gcmd is False

    def test_both_probe_pos_and_required_gcmd_set_both_flags(self):
        """Both flags are independent: both can be True at once."""
        class FakePhoming:
            def manual_home(self, toolhead, endstops, pos, speed, triggered,
                            check_triggered, probe_pos, gcmd):
                pass

        obj = _make_afc()
        obj._detect_manual_home_signature(FakePhoming())
        assert obj.manual_home_has_probe_pos_param is True
        assert obj.manual_home_requires_gcmd is True

    def test_uninspectable_manual_home_leaves_flags_unset(self):
        """If manual_home isn't inspectable, both flags keep their defaults."""
        class FakePhoming:
            manual_home = object()

        obj = _make_afc()
        obj._detect_manual_home_signature(FakePhoming())
        assert obj.manual_home_has_probe_pos_param is False
        assert obj.manual_home_requires_gcmd is False


# ── _remove_after_last ────────────────────────────────────────────────────────

class TestRemoveAfterLast:
    def test_removes_after_last_slash(self):
        obj = _make_afc()
        result = obj._remove_after_last("/home/user/file.txt", "/")
        assert result == "/home/user/"

    def test_no_char_returns_original(self):
        obj = _make_afc()
        result = obj._remove_after_last("nodots", ".")
        assert result == "nodots"

    def test_char_at_end(self):
        obj = _make_afc()
        result = obj._remove_after_last("trailing/", "/")
        assert result == "trailing/"

    def test_single_char_string(self):
        obj = _make_afc()
        result = obj._remove_after_last("/", "/")
        assert result == "/"

    def test_multiple_occurrences_uses_last(self):
        obj = _make_afc()
        result = obj._remove_after_last("a/b/c/d", "/")
        assert result == "a/b/c/"


# ── _get_message ──────────────────────────────────────────────────────────────

class TestGetMessage:
    def test_empty_queue_returns_empty_strings(self):
        obj = _make_afc()
        msg = obj._get_message()
        assert msg["message"] == ""
        assert msg["type"] == ""

    def test_peek_does_not_remove(self):
        obj = _make_afc()
        obj.message_queue = [("hello", "info")]
        obj._get_message(clear=False)
        assert len(obj.message_queue) == 1

    def test_peek_returns_message(self):
        obj = _make_afc()
        obj.message_queue = [("hello", "info")]
        msg = obj._get_message(clear=False)
        assert msg["message"] == "hello"
        assert msg["type"] == "info"

    def test_clear_removes_first_item(self):
        obj = _make_afc()
        obj.message_queue = [("first", "error"), ("second", "warning")]
        obj._get_message(clear=True)
        assert len(obj.message_queue) == 1
        assert obj.message_queue[0][0] == "second"

    def test_clear_returns_popped_message(self):
        obj = _make_afc()
        obj.message_queue = [("popped", "error")]
        msg = obj._get_message(clear=True)
        assert msg["message"] == "popped"
        assert msg["type"] == "error"

    def test_clear_on_empty_returns_empty(self):
        obj = _make_afc()
        msg = obj._get_message(clear=True)
        assert msg["message"] == ""
        assert msg["type"] == ""


# ── get_status ────────────────────────────────────────────────────────────────

class TestGetStatus:
    def test_returns_required_keys(self):
        obj = _make_afc()
        status = obj.get_status()
        required = {
            "current_load", "current_state", "error_state",
            "lanes", "extruders", "hubs", "buffers", "units",
            "message", "position_saved", "multiple_tool_mapping",
        }
        for key in required:
            assert key in status, f"Missing key: {key}"

    def test_lanes_is_list(self):
        obj = _make_afc()
        assert isinstance(obj.get_status()["lanes"], list)

    def test_extruders_is_list(self):
        obj = _make_afc()
        assert isinstance(obj.get_status()["extruders"], list)

    def test_hubs_is_list(self):
        obj = _make_afc()
        assert isinstance(obj.get_status()["hubs"], list)

    def test_units_is_list(self):
        obj = _make_afc()
        assert isinstance(obj.get_status()["units"], list)

    def test_error_state_reflects_attribute(self):
        obj = _make_afc()
        obj.error_state = True
        assert obj.get_status()["error_state"] is True

    def test_current_load_none_when_nothing_loaded(self):
        obj = _make_afc()
        obj.function.get_current_lane.return_value = None
        assert obj.get_status()["current_load"] is None

    def test_message_from_queue(self):
        obj = _make_afc()
        obj.message_queue = [("test msg", "warning")]
        msg = obj.get_status()["message"]
        assert msg["message"] == "test msg"

    def test_version_matches_afc_version(self):
        obj = _make_afc()
        assert obj.get_status()["version"] == AFC_VERSION

    def test_multiple_tool_mapping_disabled(self):
        obj = _make_afc()
        assert obj.get_status()["multiple_tool_mapping"] == obj.enable_multiple_mapping
    
    def test_multiple_tool_mapping_enabled(self):
        obj = _make_afc()
        obj.enable_multiple_mapping = True
        assert obj.get_status()["multiple_tool_mapping"] == obj.enable_multiple_mapping
        

# ── _webhooks_status ─────────────────────────────────────────────────────────

class TestWebhooksStatus:
    def test_system_version_matches_afc_version(self):
        obj = _make_afc()
        web_request = MagicMock()
        obj._webhooks_status(web_request)
        payload = web_request.send.call_args[0][0]
        assert payload["status:"]["AFC"]["system"]["version"] == AFC_VERSION

    def test_sends_expected_top_level_shape(self):
        obj = _make_afc()
        web_request = MagicMock()
        obj._webhooks_status(web_request)
        payload = web_request.send.call_args[0][0]
        system = payload["status:"]["AFC"]["system"]
        assert system["num_units"] == 0
        assert system["num_lanes"] == 0
        assert system["num_extruders"] == 0


# ── _check_extruder_temp ──────────────────────────────────────────────────────

def _make_afc_for_check_extruder_temp(
    heater_target_temp,
    actual_temp,
    target_material_temp,
    lower_extruder_temp_on_change=True,
    using_min_value=False,
    disable_print_temp_check=False,
):
    from tests.test_AFC_lane import _make_afc_lane
    """Build an afc instance wired up for _check_extruder_temp tests."""
    obj = _make_afc()
    obj.lower_extruder_temp_on_change = lower_extruder_temp_on_change
    obj.disable_print_temp_check = disable_print_temp_check
    obj._wait_for_temp_within_tolerance = MagicMock()

    heater = MagicMock()
    heater.target_temp = heater_target_temp
    heater.can_extrude = False
    heater.get_temp = MagicMock(return_value=(actual_temp, 0.0))

    extruder = MagicMock()
    extruder.get_heater.return_value = heater

    lane = _make_afc_lane()
    lane.extruder_obj.toolhead_extruder = MagicMock()
    lane.extruder_obj.toolhead_extruder = extruder

    obj.toolhead = MagicMock()
    obj.toolhead.get_extruder.return_value = extruder

    pheaters = MagicMock()
    obj.printer._objects["heaters"] = pheaters

    obj.function.is_printing.return_value = False
    obj._get_default_material_temps = MagicMock(
        return_value=(float(target_material_temp), using_min_value)
    )

    return obj, heater, extruder, pheaters, lane


class TestRunScript:
    """Covers afc.run_script's dispatch.

    On newer Kalico (`_rsfc_accepts_gcmd`), a real `gcmd` (anything other
    than the literals `"callback"`/`"force_acquire"`) uses `gcmd.run_script`
    directly; either of those two literals uses `self.gcode.run_script`
    directly instead of `run_script_from_command`, since the latter with no
    gcmd would create a legacy g-code context on new Kalico that can't later
    re-acquire the mutex. On everything else (`_rsfc_accepts_gcmd` is
    False), a real `gcmd` or the literal `"callback"` is always run through
    `self.gcode.run_script_from_command`, regardless of the gcode mutex's
    state; the literal `"force_acquire"` still goes through
    `self.gcode.run_script` directly even here, since its whole point is to
    never depend on Kalico's run_script_from_command capability. The literal
    `"sub_command"` always borrows via `run_script_from_command` instead,
    unconditionally, since the caller guarantees the mutex is already held by
    its own enclosing synchronous gcode context.
    """

    def test_sub_command_always_borrows_regardless_of_mutex_state(self):
        """Uses _rsfc_accepts_gcmd=True, not the class's False default: with it
        False, removing the sub_command check would fall through to the same
        run_script_from_command call via the final else, so the assertions
        below wouldn't actually distinguish the branch. With it True, removing
        the check would instead route "sub_command" into the elif as if it
        were a real gcmd and crash calling .run_script on a plain string,
        so this call pattern can only come from the sub_command branch itself.
        Checked at both mutex states to prove sub_command's dispatch never
        consults the mutex at all, unlike every other gcmd value."""
        obj = _make_afc()
        obj._rsfc_accepts_gcmd = True

        obj.gcode.get_mutex.return_value.test.return_value = False
        obj.run_script("CANCEL_PRINT", gcmd="sub_command")
        obj.gcode.run_script_from_command.assert_called_once_with("CANCEL_PRINT")
        obj.gcode.run_script.assert_not_called()

        obj.gcode.run_script_from_command.reset_mock()
        obj.gcode.get_mutex.return_value.test.return_value = True
        obj.run_script("CANCEL_PRINT", gcmd="sub_command")
        obj.gcode.run_script_from_command.assert_called_once_with("CANCEL_PRINT")
        obj.gcode.run_script.assert_not_called()

    def test_real_gcmd_and_new_kalico_uses_gcmd_run_script(self):
        obj = _make_afc()
        obj._rsfc_accepts_gcmd = True
        gcmd = MagicMock(spec=["run_script"])

        obj.run_script("G28", gcmd)

        gcmd.run_script.assert_called_once_with("G28")
        obj.gcode.run_script_from_command.assert_not_called()
        obj.gcode.run_script.assert_not_called()

    def test_callback_and_new_kalico_uses_gcode_run_script_directly(self):
        obj = _make_afc()
        obj._rsfc_accepts_gcmd = True

        obj.run_script("PAUSE", "callback")

        obj.gcode.run_script.assert_called_once_with("PAUSE")
        obj.gcode.run_script_from_command.assert_not_called()

    def test_callback_and_new_kalico_ignores_mutex_state(self):
        obj = _make_afc()
        obj._rsfc_accepts_gcmd = True
        obj.gcode.get_mutex.return_value.test.return_value = True

        obj.run_script("PAUSE", "callback")

        obj.gcode.run_script.assert_called_once_with("PAUSE")
        obj.gcode.run_script_from_command.assert_not_called()

    def test_force_acquire_and_new_kalico_uses_gcode_run_script_directly(self):
        obj = _make_afc()
        obj._rsfc_accepts_gcmd = True

        obj.run_script("PAUSE", "force_acquire")

        obj.gcode.run_script.assert_called_once_with("PAUSE")
        obj.gcode.run_script_from_command.assert_not_called()

    def test_force_acquire_and_new_kalico_ignores_mutex_state(self):
        obj = _make_afc()
        obj._rsfc_accepts_gcmd = True
        obj.gcode.get_mutex.return_value.test.return_value = True

        obj.run_script("PAUSE", "force_acquire")

        obj.gcode.run_script.assert_called_once_with("PAUSE")
        obj.gcode.run_script_from_command.assert_not_called()

    def test_real_gcmd_exception_is_not_swallowed(self):
        obj = _make_afc()
        obj._rsfc_accepts_gcmd = True
        gcmd = MagicMock(spec=["run_script"])
        gcmd.run_script.side_effect = CommandError(
            "A legacy G-code context cannot acquire the mutex")

        with pytest.raises(CommandError, match="legacy G-code context"):
            obj.run_script("PAUSE", gcmd)

        obj.gcode.run_script.assert_not_called()

    def test_real_gcmd_without_new_kalico_uses_run_script_from_command(self):
        obj = _make_afc()
        gcmd = MagicMock(spec=["run_script"])

        obj.run_script("G28", gcmd)

        gcmd.run_script.assert_not_called()
        obj.gcode.run_script_from_command.assert_called_once_with("G28")
        obj.gcode.run_script.assert_not_called()

    def test_callback_without_new_kalico_uses_run_script_from_command(self):
        obj = _make_afc()

        obj.run_script("PAUSE", "callback")

        obj.gcode.run_script_from_command.assert_called_once_with("PAUSE")
        obj.gcode.run_script.assert_not_called()

    def test_force_acquire_without_new_kalico_uses_gcode_run_script_directly(self):
        obj = _make_afc()

        obj.run_script("PAUSE", "force_acquire")

        obj.gcode.run_script.assert_called_once_with("PAUSE")
        obj.gcode.run_script_from_command.assert_not_called()

    def test_force_acquire_without_new_kalico_ignores_mutex_state(self):
        obj = _make_afc()
        obj.gcode.get_mutex.return_value.test.return_value = True

        obj.run_script("PAUSE", "force_acquire")

        obj.gcode.run_script.assert_called_once_with("PAUSE")
        obj.gcode.run_script_from_command.assert_not_called()

    def test_without_new_kalico_mutex_held_still_uses_run_script_from_command(self):
        obj = _make_afc()
        obj.gcode.get_mutex.return_value.test.return_value = True
        gcmd = MagicMock(spec=["run_script"])

        obj.run_script("PAUSE", gcmd)

        obj.gcode.run_script_from_command.assert_called_once_with("PAUSE")
        obj.gcode.run_script.assert_not_called()

    def test_without_new_kalico_mutex_not_held_still_uses_run_script_from_command(self):
        obj = _make_afc()
        obj.gcode.get_mutex.return_value.test.return_value = False
        gcmd = MagicMock(spec=["run_script"])

        obj.run_script("PAUSE", gcmd)

        obj.gcode.run_script_from_command.assert_called_once_with("PAUSE")
        obj.gcode.run_script.assert_not_called()


class TestCheckExtruderTemp:
    """Tests for afc._check_extruder_temp().

    Covers the two-action logic:
      need_lower: set temp > target+5 → lower without waiting
      need_heat:  set temp < target-5 → heat and wait
      skip_lower: need_lower AND lower_extruder_temp_on_change=False
                  AND actual temp already sufficient → skip the lower call
    """

    # ── Default behaviour (lower_extruder_temp_on_change=True) ───────────────

    def test_lowers_to_target_when_above(self):
        
        """Set temp more than 5° above target → lower to target, no wait."""
        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=250, actual_temp=248, target_material_temp=210
        )
        result = obj._check_extruder_temp(lane)
        pheaters.set_temperature.assert_called_once_with(heater, 210.0)
        obj._wait_for_temp_within_tolerance.assert_not_called()
        assert result is False

    def test_heats_to_target_when_below(self):
        """Set temp more than 5° below target → heat to target and wait."""
        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=150, actual_temp=148, target_material_temp=210
        )
        result = obj._check_extruder_temp(lane)
        pheaters.set_temperature.assert_called_once_with(heater, 210.0)
        obj._wait_for_temp_within_tolerance.assert_called_once_with(obj.heater, 210,
                                                                    obj.temp_wait_tolerance*2)
        assert result is True

    def test_no_change_when_within_range(self):
        """Set temp within ±5° of target → no set_temperature call."""
        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=212, actual_temp=210, target_material_temp=210
        )
        result = obj._check_extruder_temp(lane)
        pheaters.set_temperature.assert_not_called()
        obj._wait_for_temp_within_tolerance.assert_not_called()
        assert result is False

    def test_no_lower_when_using_min_extrude_temp(self):
        """When using min_extrude_temp fallback, do not lower even if above target+5."""
        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=250, actual_temp=248, target_material_temp=210,
            using_min_value=True,
        )
        result = obj._check_extruder_temp(lane)
        pheaters.set_temperature.assert_not_called()
        obj._wait_for_temp_within_tolerance.assert_not_called()
        assert result is False

    # ── lower_extruder_temp_on_change=False ──────────────────────────────────

    def test_skip_lower_when_disabled_and_actual_sufficient(self):
        """lower=False, actual ≥ target-5 → lowering is skipped entirely."""
        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=250, actual_temp=248, target_material_temp=210,
            lower_extruder_temp_on_change=False,
        )
        result = obj._check_extruder_temp(lane)
        pheaters.set_temperature.assert_not_called()
        obj._wait_for_temp_within_tolerance.assert_not_called()
        assert result is False

    def test_lower_not_skipped_when_actual_insufficient(self):
        """lower=False but actual < target-5 → skip_lower stays False, lower fires."""
        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=250, actual_temp=200, target_material_temp=210,
            lower_extruder_temp_on_change=False,
        )
        result = obj._check_extruder_temp(lane)
        pheaters.set_temperature.assert_any_call(heater, 210.0)
        obj._wait_for_temp_within_tolerance.assert_not_called()
        assert result is False

    def test_heating_unaffected_by_lower_flag(self):
        """lower=False does not suppress heating up to a higher target."""
        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=150, actual_temp=148, target_material_temp=210,
            lower_extruder_temp_on_change=False,
        )
        result = obj._check_extruder_temp(lane)
        pheaters.set_temperature.assert_called_once_with(heater, 210.0)
        obj._wait_for_temp_within_tolerance.assert_called_once_with(obj.heater, 210,
                                                                    obj.temp_wait_tolerance*2)
        assert result is True

    # ── Early-return guard ────────────────────────────────────────────────────

    def test_no_change_when_printing_and_disable_print_temp_check_set(self):
        """can_extrude=True + is_printing=True + disable_print_temp_check=True and
        no per-tool data → early return, no temp change (legacy skip-during-print
        behavior, restored via the disable flag)."""
        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=150, actual_temp=148, target_material_temp=210,
            disable_print_temp_check=True,
        )
        heater.can_extrude = True
        obj.function.is_printing.return_value = True
        result = obj._check_extruder_temp(lane)
        pheaters.set_temperature.assert_not_called()
        obj._wait_for_temp_within_tolerance.assert_not_called()
        assert result is None
    # TODO: add passing in a no_wait variable

    # ── print_tool_temperatures (per-tool temps from print metadata) ─────────

    def test_no_early_return_when_printing_and_print_tool_temperatures_set(self):
        """can_extrude=True + is_printing=True but print_tool_temperatures is set →
        early-return guard is bypassed and the per-tool target temp is used."""
        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=150, actual_temp=148, target_material_temp=210
        )
        heater.can_extrude = True
        obj.function.is_printing.return_value = True
        obj.print_tool_temperatures = [230]
        lane.current_map = "T0"
        result = obj._check_extruder_temp(lane)
        pheaters.set_temperature.assert_called_once_with(heater, 230.0)
        obj._wait_for_temp_within_tolerance.assert_called_once_with(obj.heater, 230,
                                                                    obj.temp_wait_tolerance*2)
        assert result is True

    def test_print_tool_temperatures_uses_lane_map_index(self):
        """Target temp is looked up in print_tool_temperatures using the lane's
        map index (e.g. "T1" → index 1), not _get_default_material_temps."""
        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=150, actual_temp=148, target_material_temp=999
        )
        obj.function.is_printing.return_value = True
        obj.print_tool_temperatures = [180, 220, 260]
        lane.current_map = "T1"
        result = obj._check_extruder_temp(lane)
        obj._get_default_material_temps.assert_not_called()
        pheaters.set_temperature.assert_called_once_with(heater, 220.0)
        assert result is True

    def test_print_tool_temperatures_not_using_min_value_so_lower_applies(self):
        """using_min_value is always False for print_tool_temperatures, so a
        heater set above target+tolerance is lowered even though it wouldn't
        be for a min_extrude_temp fallback."""
        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=250, actual_temp=248, target_material_temp=210,
        )
        obj.function.is_printing.return_value = True
        obj.print_tool_temperatures = [210]
        lane.current_map = "T0"
        result = obj._check_extruder_temp(lane)
        pheaters.set_temperature.assert_called_once_with(heater, 210.0)
        obj._wait_for_temp_within_tolerance.assert_not_called()
        assert result is False

    def test_falls_back_to_default_material_temps_when_not_printing(self):
        """print_tool_temperatures set but not printing → still uses
        _get_default_material_temps, not the per-tool list."""
        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=150, actual_temp=148, target_material_temp=210
        )
        obj.function.is_printing.return_value = False
        obj.print_tool_temperatures = [999]
        lane.current_map = "T0"
        result = obj._check_extruder_temp(lane)
        obj._get_default_material_temps.assert_called_once_with(lane)
        pheaters.set_temperature.assert_called_once_with(heater, 210.0)
        assert result is True

    def test_falls_back_to_default_material_temps_when_print_tool_temperatures_empty(self):
        """Covers the `print_tool_temperatures` half of the printing-branch condition
        being falsy on its own (can_extrude=False so the early-return guard never
        applies here regardless of disable_print_temp_check)."""
        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=150, actual_temp=148, target_material_temp=210
        )
        obj.function.is_printing.return_value = True
        obj.print_tool_temperatures = []
        lane.current_map = "T0"
        result = obj._check_extruder_temp(lane)
        obj._get_default_material_temps.assert_called_once_with(lane)
        pheaters.set_temperature.assert_called_once_with(heater, 210.0)
        assert result is True

    # ── disable_print_temp_check ──────────────────────────────────────────────
    # The early-return guard fires whenever can_extrude AND is_printing are both
    # true AND EITHER disable_print_temp_check is set OR print_tool_temperatures
    # is invalid/empty -- the two are independent triggers, not a combined
    # requirement. disable_print_temp_check=True always wins, even with valid
    # per-tool data; conversely, invalid per-tool data always returns early,
    # even with disable_print_temp_check=False.

    def test_disable_print_temp_check_true_triggers_early_return_guard(self):
        """Covers the `disable_print_temp_check` condition of the early-return
        guard being true, with can_extrude/is_printing True and
        print_tool_temperatures empty (the other three conditions also true)."""
        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=150, actual_temp=148, target_material_temp=210,
            disable_print_temp_check=True,
        )
        heater.can_extrude = True
        obj.function.is_printing.return_value = True
        obj.print_tool_temperatures = []
        lane.current_map = "T0"
        result = obj._check_extruder_temp(lane)
        obj._get_default_material_temps.assert_not_called()
        pheaters.set_temperature.assert_not_called()
        assert result is None

    def test_disable_print_temp_check_false_with_invalid_tool_temp_still_triggers_guard(self):
        """disable_print_temp_check=False does NOT suppress the guard on its own:
        while printing with invalid/empty print_tool_temperatures, the guard
        still fires regardless of the disable flag's value."""
        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=150, actual_temp=148, target_material_temp=210,
            disable_print_temp_check=False,
        )
        heater.can_extrude = True
        obj.function.is_printing.return_value = True
        obj.print_tool_temperatures = []
        lane.current_map = "T0"
        result = obj._check_extruder_temp(lane)
        obj._get_default_material_temps.assert_not_called()
        pheaters.set_temperature.assert_not_called()
        assert result is None

    def test_disable_print_temp_check_true_triggers_guard_even_with_valid_tool_temp(self):
        """disable_print_temp_check=True always triggers the early-return guard
        while printing, even when print_tool_temperatures holds a valid entry
        for the lane -- it is not limited to the invalid/empty-data case."""
        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=150, actual_temp=148, target_material_temp=999,
            disable_print_temp_check=True,
        )
        heater.can_extrude = True
        obj.function.is_printing.return_value = True
        obj.print_tool_temperatures = [230]
        lane.current_map = "T0"
        result = obj._check_extruder_temp(lane)
        obj._get_default_material_temps.assert_not_called()
        pheaters.set_temperature.assert_not_called()
        assert result is None

    # ── lane.current_map parsing failures ─────────────────────────────────────

    def test_non_numeric_lane_map_returns_without_setting_temp(self):
        """lane.current_map that doesn't parse to an int after stripping "T" (ValueError)
        logs and returns without touching the heater."""
        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=150, actual_temp=148, target_material_temp=210
        )
        obj.function.is_printing.return_value = True
        obj.print_tool_temperatures = [230]
        lane.current_map = "custom_lane"
        result = obj._check_extruder_temp(lane)
        pheaters.set_temperature.assert_not_called()
        obj._wait_for_temp_within_tolerance.assert_not_called()
        obj._get_default_material_temps.assert_not_called()
        assert result is None
        infos = [m for lvl, m in obj.logger.messages if lvl == "info"]
        assert any("custom_lane" in m for m in infos)

    def test_lane_map_index_out_of_range_uses_afc_temperature(self):
        """An outgoing T2 lane uses its AFC temperature when metadata only has T0/T1."""
        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=150, actual_temp=148, target_material_temp=235
        )
        obj.function.is_printing.return_value = True
        obj.print_tool_temperatures = [245, 245]
        lane.current_map = "T2"
        result = obj._check_extruder_temp(lane)
        obj._get_default_material_temps.assert_called_once_with(lane)
        pheaters.set_temperature.assert_called_once_with(heater, 235.0)
        obj._wait_for_temp_within_tolerance.assert_called_once_with(
            heater, 235.0, obj.temp_wait_tolerance * 2
        )
        assert obj.heater is heater
        assert result is True
        assert obj.logger.messages == [
            (
                "info",
                "Could not resolve print_tool_temperatures index for lane lane1: list index "
                "out of range. Falling back to AFC lane temperature",
            ),
            (
                "info",
                "Setting extruder temperature to 235.0 and waiting for extruder to reach "
                "temperature",
            ),
        ]

    def test_negative_lane_map_index_returns_without_setting_temp(self):
        """lane.current_map that parses to a negative index (e.g. "T-1") is explicitly
        rejected rather than silently wrapping around to the last entry in
        print_tool_temperatures via Python's negative-index semantics."""
        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=150, actual_temp=148, target_material_temp=210
        )
        obj.function.is_printing.return_value = True
        obj.print_tool_temperatures = [230, 999]
        lane.current_map = "T-1"
        result = obj._check_extruder_temp(lane)
        pheaters.set_temperature.assert_not_called()
        obj._wait_for_temp_within_tolerance.assert_not_called()
        obj._get_default_material_temps.assert_not_called()
        assert result is None
        infos = [m for lvl, m in obj.logger.messages if lvl == "info"]
        assert any(lane.name in m and "Negative tool index" in m for m in infos)

    def test_non_subscriptable_print_tool_temperatures_returns_without_setting_temp(self):
        """A TypeError raised by indexing print_tool_temperatures (e.g. it holds
        a non-subscriptable type) is caught and returns without touching the
        heater rather than propagating."""
        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=150, actual_temp=148, target_material_temp=210
        )
        obj.function.is_printing.return_value = True
        obj.print_tool_temperatures = {230}  # set: truthy but not subscriptable
        lane.current_map = "T0"
        result = obj._check_extruder_temp(lane)
        pheaters.set_temperature.assert_not_called()
        obj._wait_for_temp_within_tolerance.assert_not_called()
        obj._get_default_material_temps.assert_not_called()
        assert result is None
        infos = [m for lvl, m in obj.logger.messages if lvl == "info"]
        assert any(lane.name in m and "not subscriptable" in m for m in infos)

    def test_lane_map_attribute_error_returns_without_setting_temp(self):
        """An AttributeError raised while resolving lane.current_map (e.g. a custom
        object whose __str__ blows up) is caught and returns without touching
        the heater rather than propagating. The except handler must log via
        lane.name/the caught exception rather than cur_lane.current_map -- referencing
        cur_lane.current_map again here would re-raise the same AttributeError and
        escape the try/except entirely."""

        class _RaisesAttributeError:
            def __str__(self):
                raise AttributeError("boom")

        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=150, actual_temp=148, target_material_temp=210
        )
        obj.function.is_printing.return_value = True
        obj.print_tool_temperatures = [230]
        lane.current_map = _RaisesAttributeError()
        result = obj._check_extruder_temp(lane)
        pheaters.set_temperature.assert_not_called()
        obj._wait_for_temp_within_tolerance.assert_not_called()
        obj._get_default_material_temps.assert_not_called()
        assert result is None
        infos = [m for lvl, m in obj.logger.messages if lvl == "info"]
        assert any(lane.name in m and "boom" in m for m in infos)

    def test_none_value_in_print_tool_temperatures_returns_without_setting_temp(self):
        """A None entry in print_tool_temperatures (e.g. slicer had no data for
        that tool) still resolves via the index lookup, but the None result is
        not used and does NOT fall back to _get_default_material_temps while
        printing -- it returns without touching the heater instead."""
        obj, heater, extruder, pheaters, lane = _make_afc_for_check_extruder_temp(
            heater_target_temp=150, actual_temp=148, target_material_temp=210
        )
        obj.function.is_printing.return_value = True
        obj.print_tool_temperatures = [None, 220]
        lane.current_map = "T0"
        result = obj._check_extruder_temp(lane)
        obj._get_default_material_temps.assert_not_called()
        pheaters.set_temperature.assert_not_called()
        obj._wait_for_temp_within_tolerance.assert_not_called()
        assert result is None
        infos = [m for lvl, m in obj.logger.messages if lvl == "info"]
        assert any(lane.name in m for m in infos)


# ── _cooldown_last_extruder ───────────────────────────────────────────────────

def _make_afc_for_cooldown(target_temp=220.0, toolchange_temp_drop=0.0, is_infinite_runout=False):
    """Build an afc instance wired up for _cooldown_last_extruder tests."""
    obj = _make_afc()

    last_heater = MagicMock()
    last_heater.target_temp = target_temp

    last_extruder = MagicMock()
    last_extruder.name = "extruder"
    last_extruder.get_heater.return_value = last_heater
    last_extruder.toolchange_temp_drop = toolchange_temp_drop

    pheaters = MagicMock()
    obj.printer._objects["heaters"] = pheaters

    return obj, last_extruder, last_heater, pheaters


class TestCooldownLastExtruder:
    """Tests for afc._cooldown_last_extruder()."""

    def test_infinite_runout_always_sets_zero(self):
        """When is_infinite_runout=True, target is always 0 regardless of drop setting."""
        obj, ext, heater, pheaters = _make_afc_for_cooldown(
            target_temp=220.0, toolchange_temp_drop=30.0, is_infinite_runout=True
        )
        obj._cooldown_last_extruder(ext, is_infinite_runout=True)
        pheaters.set_temperature.assert_called_once_with(heater, 0, False)

    def test_no_drop_configured_keeps_current_target(self):
        """When toolchange_temp_drop=0, temperature is unchanged (drop of 0)."""
        obj, ext, heater, pheaters = _make_afc_for_cooldown(
            target_temp=220.0, toolchange_temp_drop=0.0
        )
        obj._cooldown_last_extruder(ext, is_infinite_runout=False)
        pheaters.set_temperature.assert_called_once_with(heater, 220.0, False)

    def test_drop_reduces_temperature_by_configured_amount(self):
        """Normal drop: target_temp - toolchange_temp_drop."""
        obj, ext, heater, pheaters = _make_afc_for_cooldown(
            target_temp=220.0, toolchange_temp_drop=40.0
        )
        obj._cooldown_last_extruder(ext, is_infinite_runout=False)
        pheaters.set_temperature.assert_called_once_with(heater, 180.0, False)

    def test_drop_larger_than_target_clamps_to_zero(self):
        """Drop larger than current target is clamped to 0 (no negative temps)."""
        obj, ext, heater, pheaters = _make_afc_for_cooldown(
            target_temp=30.0, toolchange_temp_drop=50.0
        )
        obj._cooldown_last_extruder(ext, is_infinite_runout=False)
        pheaters.set_temperature.assert_called_once_with(heater, 0, False)

    def test_drop_equal_to_target_sets_zero(self):
        """Drop exactly equal to target → 0."""
        obj, ext, heater, pheaters = _make_afc_for_cooldown(
            target_temp=50.0, toolchange_temp_drop=50.0
        )
        obj._cooldown_last_extruder(ext, is_infinite_runout=False)
        pheaters.set_temperature.assert_called_once_with(heater, 0, False)

    def test_logs_cooldown_message(self):
        """A log message is emitted describing the cooldown action."""
        obj, ext, heater, pheaters = _make_afc_for_cooldown(
            target_temp=220.0, toolchange_temp_drop=20.0
        )
        obj._cooldown_last_extruder(ext, is_infinite_runout=False)
        logged = [msg for level, msg in obj.logger.messages if "Cooling down" in msg]
        assert len(logged) == 1
        assert "extruder" in logged[0]


# ── _heat_next_extruder with explicit next_temp ───────────────────────────────

def _make_afc_for_heat_next(current_target=220.0, next_extruder_name="extruder1"):
    """Build an afc instance wired up for _heat_next_extruder tests."""
    from tests.test_AFC_lane import _make_afc_lane

    obj = _make_afc()

    # Current toolhead extruder (the one that ran out)
    current_heater = MagicMock()
    current_heater.target_temp = current_target
    current_heater.get_temp = MagicMock(return_value=(current_target - 2, current_target))
    current_extruder_mock = MagicMock()
    current_extruder_mock.get_heater.return_value = current_heater
    obj.toolhead = MagicMock()
    obj.toolhead.get_extruder.return_value = current_extruder_mock

    # Next extruder
    next_heater = MagicMock()
    next_extruder_obj = MagicMock()
    next_extruder_obj.name = next_extruder_name
    next_extruder_obj.get_heater.return_value = next_heater
    next_extruder_obj.deadband = 3.0

    # Lane pointing at next extruder
    lane = _make_afc_lane("AFC_stepper lane2")
    lane.extruder_obj = next_extruder_obj

    obj.next_lane_load = "lane2"
    obj.lanes["lane2"] = lane

    pheaters = MagicMock()
    obj.printer._objects["heaters"] = pheaters

    # get_current_extruder returns a different name to trigger heating path
    obj.function.get_current_extruder.return_value = "extruder0"

    obj._wait_for_temp_within_tolerance = MagicMock()

    return obj, next_extruder_obj, next_heater, current_heater, pheaters


class TestHeatNextExtruderWithExplicitTemp:
    """Tests for the new next_temp parameter of _heat_next_extruder."""

    def test_explicit_temp_used_instead_of_current_heater(self):
        """When next_temp is given, the next heater is set to that value, not the current target."""
        gcmd = MagicMock()
        obj, next_ext, next_heater, current_heater, pheaters = _make_afc_for_heat_next(
            current_target=220.0
        )
        result = obj._heat_next_extruder(wait=False, next_temp=190.0, gcmd=gcmd)
        pheaters.set_temperature.assert_called_once_with(next_heater, 190.0, False)

    def test_explicit_temp_returns_extruder_and_temp(self):
        """Return value is (AFCExtruder object, set_temp) — not the heater."""
        gcmd = MagicMock()
        obj, next_ext, next_heater, current_heater, pheaters = _make_afc_for_heat_next()
        result = obj._heat_next_extruder(wait=False, next_temp=200.0, gcmd=gcmd)
        assert result[0] is next_ext
        assert result[1] == 200.0

    def test_none_next_temp_reads_current_heater_target(self):
        """When next_temp=None (infinite runout path), target is read from current heater."""
        gcmd = MagicMock()
        obj, next_ext, next_heater, current_heater, pheaters = _make_afc_for_heat_next(
            current_target=215.0
        )
        result = obj._heat_next_extruder(wait=False, next_temp=None, gcmd=gcmd)
        pheaters.set_temperature.assert_called_once_with(next_heater, 215.0, False)
        assert result[1] == 215.0

    def test_current_heater_not_touched_when_next_temp_given(self):
        """Providing next_temp must NOT set or reset the current heater temperature."""
        gcmd = MagicMock()
        obj, next_ext, next_heater, current_heater, pheaters = _make_afc_for_heat_next(
            current_target=220.0
        )
        obj._heat_next_extruder(wait=False, next_temp=200.0, gcmd=gcmd)
        # set_temperature must only be called for the next heater, never the current one
        for call in pheaters.set_temperature.call_args_list:
            assert call.args[0] is next_heater, "set_temperature was called on unexpected heater"

    def test_wait_skipped_when_next_extruder_is_already_current(self):
        """
        When the next extruder is the same as the current one, wait should be skipped.
        """
        gcmd = MagicMock()
        obj, next_ext, next_heater, current_heater, pheaters = _make_afc_for_heat_next(
            next_extruder_name="extruder0",  # same as current (get_current_extruder returns "extruder0")
        )
        obj._heat_next_extruder(wait=True, next_temp=200.0, gcmd=gcmd)
        obj._wait_for_temp_within_tolerance.assert_not_called()

    def test_wait_triggered_when_next_extruder_differs_from_current(self):
        """
        When the next extruder differs from the current one, _wait_for_temp_within_tolerance
        must be called with the next heater and the target temp.
        """
        gcmd = MagicMock()
        obj, next_ext, next_heater, current_heater, pheaters = _make_afc_for_heat_next(
            next_extruder_name="extruder1",  # different from current ("extruder0")
        )
        obj._heat_next_extruder(wait=True, next_temp=200.0, gcmd=gcmd)
        obj._wait_for_temp_within_tolerance.assert_called_once_with(next_heater, 200.0, 3.0)


# ── CHANGE_TOOL: new_extruder_temp integration ────────────────────────────────

def _make_afc_for_change_tool(lane_name="lane2", next_extruder_name="extruder1",
                               current_lane_name="lane1", current_extruder_name="extruder0"):
    """Build a minimal afc suitable for driving CHANGE_TOOL with new_extruder_temp."""
    from tests.test_AFC_lane import _make_afc_lane

    obj = _make_afc()
    obj.afcDeltaTime = MagicMock()
    obj.afc_stats = MagicMock()
    obj.afc_stats.average_toolchange_time = MagicMock()
    obj.testing = False
    obj.save_pos = MagicMock()
    obj.restore_pos = MagicMock()
    obj.TOOL_LOAD = MagicMock(return_value=True)
    obj.TOOL_UNLOAD = MagicMock(return_value=True)
    obj.LANE_UNLOAD = MagicMock(return_value=True)
    obj._check_bypass = MagicMock(return_value=False)
    obj._heat_next_extruder = MagicMock()
    obj._cooldown_last_extruder = MagicMock()
    obj._wait_for_temp_within_tolerance = MagicMock()
    obj.error = MagicMock()
    obj.printer = Printer

    # Current (old) lane/extruder
    current_extruder = MagicMock()
    current_extruder.th_extruder_name = current_extruder.name = current_extruder_name
    current_extruder.get_heater = MagicMock(return_value=MagicMock())
    current_extruder.deadband = 2.0
    current_extruder.estats = MagicMock()
    current_lane = _make_afc_lane(f"AFC_stepper {current_lane_name}")
    current_lane.extruder_obj = current_extruder
    current_lane._afc_prep_done = True
    obj.lanes[current_lane_name] = current_lane
    obj.function.get_current_lane.return_value = current_lane_name

    # Next (new) lane/extruder
    next_extruder = MagicMock()
    next_extruder.th_extruder_name = next_extruder.name = next_extruder_name
    next_extruder.get_heater = MagicMock(return_value=MagicMock())
    next_extruder.deadband = 2.0
    next_extruder.estats = MagicMock()
    cur_lane = _make_afc_lane(f"AFC_stepper {lane_name}")
    cur_lane.extruder_obj = next_extruder
    cur_lane._afc_prep_done = True
    cur_lane.status = AFCLaneState.LOADED
    obj.lanes[lane_name] = cur_lane

    obj.function.get_current_extruder.return_value = current_extruder_name
    obj.function.in_print.return_value = False
    obj.function.is_paused.return_value = False
    obj.function.log_toolhead_pos = MagicMock()
    obj.function.handle_activate_extruder = MagicMock()

    # _heat_next_extruder stub: return (next_extruder_obj, set_temp)
    obj._heat_next_extruder.return_value = (next_extruder, 200.0)

    return obj, cur_lane, current_lane


class TestChangeTool_NewExtruderTemp:
    """Tests for CHANGE_TOOL with new_extruder_temp (non-infinite-runout path)."""

    def test_heat_next_called_with_explicit_temp(self):
        """Providing new_extruder_temp causes _heat_next_extruder to receive that value."""
        gcmd = MagicMock()
        obj, cur_lane, current_lane = _make_afc_for_change_tool()
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        obj._heat_next_extruder.assert_called_once_with(wait=False, next_temp=200.0, gcmd=gcmd)

    def test_heat_next_called_with_explicit_temp_current_lane_None(self):
        """Providing new_extruder_temp causes _heat_next_extruder to receive that value."""
        gcmd = MagicMock()
        obj, cur_lane, current_lane = _make_afc_for_change_tool()
        obj.function.get_current_lane.return_value = None
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        obj._heat_next_extruder.assert_called_once_with(wait=False, next_temp=200.0, gcmd=gcmd)
        obj._cooldown_last_extruder.assert_not_called()

    def test_cooldown_called_for_old_extruder(self):
        """Old extruder is cooled down when new_extruder_temp is provided."""
        gcmd = MagicMock()
        obj, cur_lane, current_lane = _make_afc_for_change_tool()
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        obj._cooldown_last_extruder.assert_called_once()
        called_extruder = obj._cooldown_last_extruder.call_args.args[0]
        assert called_extruder is current_lane.extruder_obj

    def test_heat_called_before_cooldown(self):
        """
        _heat_next_extruder must be called before _cooldown_last_extruder.

        Note that if this ordering behavior changes in the future, ensure that the infinite runout
        case is properly setting the new extruder temperature, because currently this order is
        required to read the current target temp before adjustment.
        """
        gcmd = MagicMock()
        call_order = []
        obj, cur_lane, current_lane = _make_afc_for_change_tool()
        obj._heat_next_extruder.side_effect = lambda **kw: (
            call_order.append("heat"),
            obj._heat_next_extruder.return_value
        )[1]
        obj.TOOL_UNLOAD.side_effect = lambda *a, **kw: (
            call_order.append("unload"),
            obj.TOOL_UNLOAD.return_value
        )[1]
        obj._cooldown_last_extruder.side_effect = lambda *a, **kw: call_order.append("cool")
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        assert call_order == ["heat", "cool", "unload"], f"Wrong call order: {call_order}"

    def test_wait_for_temp_called_after_unload(self):
        """_wait_for_temp_within_tolerance is called (after unload) when adjusting temps."""
        gcmd = MagicMock()
        obj, cur_lane, current_lane = _make_afc_for_change_tool()
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        obj._wait_for_temp_within_tolerance.assert_called_once()

    def test_no_adjusting_temperature_without_param(self):
        """Without new_extruder_temp, _heat_next_extruder and _cooldown are not called."""
        gcmd = MagicMock()
        obj, cur_lane, current_lane = _make_afc_for_change_tool()
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)  # no new_extruder_temp
        obj._heat_next_extruder.assert_not_called()
        obj._cooldown_last_extruder.assert_not_called()

    def test_lane_status_not_set_to_loaded_for_normal_toolchange(self):
        """For a normal toolchange (not infinite runout), cur_lane.status is NOT forced to LOADED."""
        gcmd = MagicMock()
        obj, cur_lane, current_lane = _make_afc_for_change_tool()
        cur_lane.status = AFCLaneState.LOADED  # already loaded
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        # status should not have been touched by the infinite_runout branch
        assert cur_lane.status == AFCLaneState.LOADED

    def test_no_cooldown_when_same_extruder(self):
        """If cur_lane uses the same extruder as current, cooldown is not called."""
        gcmd = MagicMock()
        obj, cur_lane, current_lane = _make_afc_for_change_tool(
            next_extruder_name="extruder0",   # same as current
            current_extruder_name="extruder0",
        )
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        obj._cooldown_last_extruder.assert_not_called()

class TestChangeTool_NewExtruderTemp_Park_Wipe: 
    def test_no_park_called(self):
        gcmd = MagicMock()
        obj, cur_lane, current_lane = _make_afc_for_change_tool()
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        obj.gcode.run_script_from_command.assert_not_called()
        info_msgs = [m for lvl, m in obj.logger.messages if lvl == "info"]
        assert not any("Parking while waiting for extruder to heat." in m for m in info_msgs)
    
    def test_park_called_infinite_runout(self):
        gcmd = MagicMock()
        obj, cur_lane, current_lane = _make_afc_for_change_tool()
        obj.park = True
        obj.park_cmd = "AFC_PARK"
        cur_lane.status = AFCLaneState.INFINITE_RUNOUT
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        obj.gcode.run_script_from_command.assert_called_once()
        info_msgs = [m for lvl, m in obj.logger.messages if lvl == "info"]
        assert any("Parking while waiting for extruder to heat." in m for m in info_msgs)
        assert obj.gcode.run_script_from_command.call_args.args[0] == \
            f"{obj.park_cmd} EXTRUDER={current_lane.extruder_obj.name}"
    
    def test_park_set_not_infinite_runout(self):
        gcmd = MagicMock()
        obj, cur_lane, current_lane = _make_afc_for_change_tool()
        obj.park = True
        obj.park_cmd = "AFC_PARK"
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        obj.gcode.run_script_from_command.assert_not_called()
    
    def test_park_bool_set_cmd_not_set(self):
        gcmd = MagicMock()
        obj, cur_lane, current_lane = _make_afc_for_change_tool()
        obj.park = True
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        obj.gcode.run_script_from_command.assert_not_called()
        info_msgs = [m for lvl, m in obj.logger.messages if lvl == "info"]
        assert not any("Parking while waiting for extruder to heat." in m for m in info_msgs)
    
    def test_park_bool_not_set_cmd_set(self):
        gcmd = MagicMock()
        obj, cur_lane, current_lane = _make_afc_for_change_tool()
        obj.park_cmd = "AFC_PARK"
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        obj.gcode.run_script_from_command.assert_not_called()
        info_msgs = [m for lvl, m in obj.logger.messages if lvl == "info"]
        assert not any("Parking while waiting for extruder to heat." in m for m in info_msgs)

    def test_no_wipe_called(self):
        gcmd = MagicMock()
        obj, cur_lane, current_lane = _make_afc_for_change_tool()
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        obj.gcode.run_script_from_command.assert_not_called()
        info_msgs = [m for lvl, m in obj.logger.messages if lvl == "info"]
        assert not any("Wiping ooze..." in m for m in info_msgs)
    
    def test_wipe_called_infinite_runout(self):
        gcmd = MagicMock()
        obj, cur_lane, current_lane = _make_afc_for_change_tool()
        obj.wipe = True
        obj.wipe_cmd = "AFC_WIPE"
        cur_lane.status = AFCLaneState.INFINITE_RUNOUT
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        obj.gcode.run_script_from_command.assert_called_once()
        info_msgs = [m for lvl, m in obj.logger.messages if lvl == "info"]
        assert any("Wiping ooze..." in m for m in info_msgs)
        assert obj.gcode.run_script_from_command.call_args.args[0] == \
            f"{obj.wipe_cmd} EXTRUDER={current_lane.extruder_obj.name}"
    
    def test_wipe_set_not_infinite_runout(self):
        gcmd = MagicMock()
        obj, cur_lane, current_lane = _make_afc_for_change_tool()
        obj.wipe = True
        obj.wipe_cmd = "AFC_WIPE"
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        obj.gcode.run_script_from_command.assert_not_called()
    
    def test_wipe_bool_set_cmd_not_set(self):
        gcmd = MagicMock()
        obj, cur_lane, current_lane = _make_afc_for_change_tool()
        obj.wipe = True
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        obj.gcode.run_script_from_command.assert_not_called()
        info_msgs = [m for lvl, m in obj.logger.messages if lvl == "info"]
        assert not any("Wiping ooze..." in m for m in info_msgs)
    
    def test_wipe_bool_not_set_cmd_set(self):
        gcmd = MagicMock()
        obj, cur_lane, current_lane = _make_afc_for_change_tool()
        obj.wipe_cmd = "AFC_WIPE"
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        obj.gcode.run_script_from_command.assert_not_called()
        info_msgs = [m for lvl, m in obj.logger.messages if lvl == "info"]
        assert not any("Wiping ooze..." in m for m in info_msgs)


# ── CHANGE_TOOL: early-exit paths ─────────────────────────────────────────────

class TestChangeTool_EarlyExits:
    """
    CHANGE_TOOL returns before doing any real work in two situations:
      1. The bypass sensor is active (_check_bypass returns True).
      2. _heat_next_extruder returns a falsy result.

    NOTE: MockLogger (from conftest.py) is a real class whose methods append
    (level, msg) tuples to self.messages.  Logger assertions throughout all
    CHANGE_TOOL tests use obj.logger.messages, NOT MagicMock-style assertions.
    """

    def test_bypass_active_does_not_call_save_pos(self):
        """When _check_bypass returns True the method returns without calling save_pos."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj._check_bypass.return_value = True
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.save_pos.assert_not_called()

    def test_bypass_active_does_not_call_tool_load(self):
        """When bypass is active TOOL_LOAD is never reached."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj._check_bypass.return_value = True
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.TOOL_LOAD.assert_not_called()

    def test_bypass_active_does_not_call_tool_unload(self):
        """When bypass is active TOOL_UNLOAD is never reached."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj._check_bypass.return_value = True
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.TOOL_UNLOAD.assert_not_called()

    def test_bypass_active_still_resets_next_lane_load(self):
        """next_lane_load is reset to None in the finally block even after bypass return."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj._check_bypass.return_value = True
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert obj.next_lane_load is None

    def test_heat_next_extruder_failure_calls_error_fix(self):
        """When _heat_next_extruder returns falsy, error.fix is called and execution stops."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj._heat_next_extruder.return_value = None
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        obj.error.fix.assert_called_once()

    def test_heat_next_extruder_failure_does_not_call_tool_load(self):
        """When _heat_next_extruder returns falsy, TOOL_LOAD is never reached."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj._heat_next_extruder.return_value = None
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        obj.TOOL_LOAD.assert_not_called()

    def test_heat_next_extruder_failure_passes_next_lane_name_to_error(self):
        """error.fix second arg is the requested lane name (self.next_lane_load)."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj._heat_next_extruder.return_value = None
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        assert obj.error.fix.call_args.args[1] == cur_lane.name

    def test_heat_next_extruder_failure_still_resets_next_lane_load(self):
        """next_lane_load is reset to None in finally even after heat failure return."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj._heat_next_extruder.return_value = None
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        assert obj.next_lane_load is None


# ── CHANGE_TOOL: same-lane-already-loaded branch ──────────────────────────────

class TestChangeTool_SameLane:
    """
    When cur_lane.name == self.current the else-branch runs:
    it re-syncs the extruder and conditionally bumps current_toolchange.
    """

    def _make(self, error_state=False, current_toolchange=0):
        obj, cur_lane, _ = _make_afc_for_change_tool()
        # self.current is a property wrapping get_current_lane().
        # Point it at the requested lane so the else-branch fires.
        obj.function.get_current_lane.return_value = cur_lane.name
        obj.error_state = error_state
        obj.current_toolchange = current_toolchange
        return obj, cur_lane

    def test_handle_activate_extruder_called_with_zero(self):
        """handle_activate_extruder(0) is called to re-sync the lane."""
        gcmd = MagicMock()
        obj, cur_lane = self._make()
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.function.handle_activate_extruder.assert_called_once_with(0, gcmd=gcmd)

    def test_save_pos_not_called(self):
        """save_pos is NOT called when the lane is already loaded."""
        gcmd = MagicMock()
        obj, cur_lane = self._make()
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.save_pos.assert_not_called()

    def test_tool_unload_not_called(self):
        """TOOL_UNLOAD is NOT called when the lane is already loaded."""
        gcmd = MagicMock()
        obj, cur_lane = self._make()
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.TOOL_UNLOAD.assert_not_called()

    def test_tool_load_not_called(self):
        """TOOL_LOAD is NOT called when the lane is already loaded."""
        gcmd = MagicMock()
        obj, cur_lane = self._make()
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.TOOL_LOAD.assert_not_called()

    def test_logs_already_loaded(self):
        """An 'already loaded' message is appended to logger.messages at info level."""
        gcmd = MagicMock()
        obj, cur_lane = self._make()
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        msgs = [m for lvl, m in obj.logger.messages if lvl == "info"]
        assert any("already loaded" in m for m in msgs)

    def test_current_toolchange_incremented_from_minus_one(self):
        """current_toolchange increments from -1 to 0 when not in error_state."""
        gcmd = MagicMock()
        obj, cur_lane = self._make(error_state=False, current_toolchange=-1)
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert obj.current_toolchange == 0

    def test_current_toolchange_not_incremented_when_not_minus_one(self):
        """current_toolchange is left unchanged when it is already 0."""
        gcmd = MagicMock()
        obj, cur_lane = self._make(error_state=False, current_toolchange=0)
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert obj.current_toolchange == 0

    def test_current_toolchange_not_incremented_in_error_state(self):
        """current_toolchange is NOT incremented when error_state is True, even from -1."""
        gcmd = MagicMock()
        obj, cur_lane = self._make(error_state=True, current_toolchange=-1)
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert obj.current_toolchange == -1

    def test_next_lane_load_reset_to_none(self):
        """next_lane_load is reset to None by the finally block on the same-lane path."""
        gcmd = MagicMock()
        obj, cur_lane = self._make()
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert obj.next_lane_load is None


# ── CHANGE_TOOL: unload path ──────────────────────────────────────────────────

class TestChangeTool_UnloadPath:
    """Tests for every variation of the unload decision inside CHANGE_TOOL."""

    def test_tool_unload_skipped_when_nothing_loaded(self):
        """When self.current is None (nothing loaded) TOOL_UNLOAD is not called."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.function.get_current_lane.return_value = None
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.TOOL_UNLOAD.assert_not_called()

    def test_tool_load_still_called_when_nothing_loaded(self):
        """When self.current is None the toolchange still proceeds to TOOL_LOAD."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.function.get_current_lane.return_value = None
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.TOOL_LOAD.assert_called_once()

    def test_tool_unload_skipped_when_prep_not_done(self):
        """When cur_lane._afc_prep_done is False the whole unload block is skipped."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        cur_lane._afc_prep_done = False
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.TOOL_UNLOAD.assert_not_called()

    def test_tool_load_still_called_when_prep_not_done(self):
        """Even with _afc_prep_done=False, TOOL_LOAD is still attempted."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        cur_lane._afc_prep_done = False
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.TOOL_LOAD.assert_called_once()

    def test_afc_error_called_when_current_lane_not_in_lanes_dict(self):
        """AFC_error is called when lanes.get(self.current) returns None."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        del obj.lanes["lane1"]
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.error.AFC_error.assert_called_once()

    def test_afc_error_message_contains_missing_lane_name(self):
        """The AFC_error message contains the name of the unresolvable current lane."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        del obj.lanes["lane1"]
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        error_msg = obj.error.AFC_error.call_args.args[0]
        assert "lane1" in error_msg

    def test_tool_load_not_called_when_current_lane_unknown(self):
        """TOOL_LOAD is never reached when the current lane cannot be resolved."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        del obj.lanes["lane1"]
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.TOOL_LOAD.assert_not_called()

    def test_tool_unload_called_with_correct_lane_object(self):
        """TOOL_UNLOAD receives the lane object for the snapshot of self.current.
        Because current_lane_name = self.current is captured before TOOL_UNLOAD
        is invoked, the reference is stable even if get_current_lane() changes later."""
        gcmd = MagicMock()
        obj, cur_lane, current_lane = _make_afc_for_change_tool()
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert obj.TOOL_UNLOAD.call_args.args[0] is current_lane

    def test_tool_unload_called_with_set_start_time_false(self):
        """TOOL_UNLOAD is always called with set_start_time=False during a toolchange."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert obj.TOOL_UNLOAD.call_args.kwargs["set_start_time"] is False

    def test_error_fix_called_when_tool_unload_returns_false(self):
        """When TOOL_UNLOAD returns False, error.fix is called to signal the
        failure, and increase_unload_error_count() is called to record it
        (whether that actually counts the error depends on afc.testing,
        which is AFCStats's responsibility -- see tests/test_AFC_stats.py)."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.TOOL_UNLOAD.return_value = False
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.error.fix.assert_called_once()
        obj.afc_stats.increase_unload_error_count.assert_called_once()

    def test_error_fix_receives_unload_lane_object(self):
        """error.fix second arg is the pre-resolved unload_lane, not None or cur_lane."""
        gcmd = MagicMock()
        obj, cur_lane, current_lane = _make_afc_for_change_tool()
        obj.TOOL_UNLOAD.return_value = False
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert obj.error.fix.call_args.args[1] is current_lane

    def test_tool_load_not_called_when_tool_unload_fails(self):
        """Execution aborts after failed TOOL_UNLOAD; TOOL_LOAD is never called."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.TOOL_UNLOAD.return_value = False
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.TOOL_LOAD.assert_not_called()

    def test_next_lane_load_reset_after_unload_failure(self):
        """The finally block resets next_lane_load to None even after TOOL_UNLOAD failure."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.TOOL_UNLOAD.return_value = False
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert obj.next_lane_load is None

    def test_increase_unload_error_count_called_with_afc_instance(self):
        """increase_unload_error_count() now takes the afc instance itself
        (it, not the call site, decides whether to skip based on
        afc.testing -- see tests/test_AFC_stats.py), so this verifies the
        call is made with the correct argument regardless of obj.testing."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.TOOL_UNLOAD.return_value = False
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.afc_stats.increase_unload_error_count.assert_called_once_with(obj)


# ── CHANGE_TOOL: load path outcomes ───────────────────────────────────────────

class TestChangeTool_LoadPath:
    """Tests for the TOOL_LOAD call and its success/failure outcomes."""

    def test_tool_load_called_with_correct_lane(self):
        """TOOL_LOAD receives cur_lane as its first positional argument."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert obj.TOOL_LOAD.call_args.args[0] is cur_lane

    def test_tool_load_called_with_purge_length(self):
        """TOOL_LOAD receives the purge_length value passed to CHANGE_TOOL."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.CHANGE_TOOL(cur_lane, purge_length=50.0, gcmd=gcmd)
        assert obj.TOOL_LOAD.call_args.args[1] == 50.0

    def test_tool_load_called_with_set_start_time_false(self):
        """TOOL_LOAD is called with set_start_time=False during a toolchange."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert obj.TOOL_LOAD.call_args.kwargs["set_start_time"] is False

    def test_restore_pos_called_on_success_with_default_restore_pos(self):
        """restore_pos() is called when TOOL_LOAD succeeds and restore_pos=True (default)."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.restore_pos.assert_called_once()

    def test_restore_pos_not_called_with_restore_pos_false(self):
        """restore_pos() is NOT called when restore_pos=False even on a successful load."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.CHANGE_TOOL(cur_lane, restore_pos=False, gcmd=gcmd)
        obj.restore_pos.assert_not_called()

    def test_restore_pos_suppressed_when_error_state_set_during_load(self):
        """If TOOL_LOAD sets error_state=True, restore_pos is not called."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        def _load_sets_error(*args, **kwargs):
            obj.error_state = True
            return True
        obj.TOOL_LOAD.side_effect = _load_sets_error
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.restore_pos.assert_not_called()

    def test_restore_pos_suppressed_when_still_paused_after_load(self):
        """restore_pos is skipped while still paused, so AFC_RESUME can still restore it.
        increase_toolcount_change still fires, proving the toolchange itself succeeded."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.function.is_paused.return_value = True
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.restore_pos.assert_not_called()
        cur_lane.extruder_obj.estats.increase_toolcount_change.assert_called_once()

    def test_restore_pos_called_on_success_when_not_paused(self):
        """Confirms the is_paused() check alone can't account for a successful, non-paused
        restore: restore_pos still runs when every other condition for it holds."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.function.is_paused.return_value = False
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.restore_pos.assert_called_once()

    def test_in_toolchange_cleared_after_successful_load(self):
        """in_toolchange is False after a successful TOOL_LOAD."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert obj.in_toolchange is False

    def test_increase_toolcount_change_called_on_success(self):
        """cur_lane.extruder_obj.estats.increase_toolcount_change() fires on success.
        increase_toolcount_change lives on AFCExtruderStats (confirmed from AFC_extruder.py)."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        cur_lane.extruder_obj.estats.increase_toolcount_change.assert_called_once()

    def test_average_toolchange_time_recorded_on_success(self):
        """afc_stats.average_toolchange_time.average_time() is called with the elapsed time."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.afcDeltaTime.log_total_time.return_value = 7.5
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.afc_stats.average_toolchange_time.average_time.assert_called_once_with(7.5)

    def test_increase_load_error_count_called_with_afc_instance(self):
        """increase_load_error_count() now takes the afc instance itself (it,
        not the call site, decides whether to skip based on afc.testing --
        see tests/test_AFC_stats.py), so this verifies the call is made with
        the correct argument regardless of obj.testing."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.TOOL_LOAD.return_value = False
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.afc_stats.increase_load_error_count.assert_called_once_with(obj)

    def test_wait_for_temp_called_with_heater_target_and_deadband(self):
        """_wait_for_temp_within_tolerance(heater, target_temp, deadband) is called.
        deadband defaults to 2.0 on AFCExtruder (confirmed from AFC_extruder.py)."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        next_extruder_obj, target_temp = obj._heat_next_extruder.return_value
        next_extruder_obj.deadband = 2.0
        expected_heater = next_extruder_obj.get_heater()
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        obj._wait_for_temp_within_tolerance.assert_called_once_with(
            expected_heater, target_temp, 2.0
        )


# ── CHANGE_TOOL: state management ────────────────────────────────────────────

class TestChangeTool_StateManagement:
    """Tests for flags and counters managed across a full CHANGE_TOOL call."""

    def test_next_lane_load_set_to_cur_lane_name_before_save_pos(self):
        """next_lane_load is set to cur_lane.name before save_pos is called."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        captured = {}
        original_save = obj.save_pos
        def _capture(*a, **kw):
            captured["next_lane_load"] = obj.next_lane_load
            return original_save(*a, **kw)
        obj.save_pos = _capture
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert captured["next_lane_load"] == cur_lane.name

    def test_next_lane_load_reset_to_none_after_successful_change(self):
        """next_lane_load is None at the end of a successful toolchange (finally block)."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert obj.next_lane_load is None

    def test_next_lane_load_reset_to_none_after_unload_failure(self):
        """next_lane_load is None in the finally block even when TOOL_UNLOAD fails."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.TOOL_UNLOAD.return_value = False
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert obj.next_lane_load is None

    def test_in_toolchange_true_when_tool_unload_is_called(self):
        """in_toolchange is True by the time TOOL_UNLOAD fires (set before the prep block)."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        captured = {}
        original_unload = obj.TOOL_UNLOAD
        def _capture(*args, **kwargs):
            captured["in_toolchange"] = obj.in_toolchange
            return original_unload(*args, **kwargs)
        obj.TOOL_UNLOAD = _capture
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert captured["in_toolchange"] is True

    def test_save_pos_called_when_switching_lanes(self):
        """save_pos() is called when the requested lane differs from self.current."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.save_pos.assert_called_once()

    def test_save_pos_not_called_for_same_lane(self):
        """save_pos() is NOT called when the requested lane is already current."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.function.get_current_lane.return_value = cur_lane.name
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.save_pos.assert_not_called()

    def test_current_toolchange_incremented_when_within_total(self):
        """current_toolchange increments when error_state=False, number_of_toolchanges != 0,
        and current_toolchange < number_of_toolchanges."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.error_state = False
        obj.number_of_toolchanges = 5
        obj.current_toolchange = 2
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert obj.current_toolchange == 3

    def test_current_toolchange_not_incremented_in_error_state(self):
        """current_toolchange is NOT incremented when error_state is True."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.error_state = True
        obj.number_of_toolchanges = 5
        obj.current_toolchange = 2
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert obj.current_toolchange == 2

    def test_current_toolchange_not_incremented_when_number_of_toolchanges_zero(self):
        """current_toolchange is NOT incremented when number_of_toolchanges == 0."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.error_state = False
        obj.number_of_toolchanges = 0
        obj.current_toolchange = 0
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert obj.current_toolchange == 0

    def test_current_toolchange_not_incremented_when_already_at_max(self):
        """current_toolchange is NOT incremented when it already equals number_of_toolchanges."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.error_state = False
        obj.number_of_toolchanges = 3
        obj.current_toolchange = 3
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert obj.current_toolchange == 3


# ── CHANGE_TOOL: infinite runout ──────────────────────────────────────────────

class TestChangeTool_InfiniteRunout:
    """
    Tests for the infinite_runout sub-path.

    AFCLaneState is a plain class with string constants (NOT an Enum) —
    confirmed from AFC_lane.py.  AFCLaneState.INFINITE_RUNOUT == "Infinite Runout".
    """

    def _make_infinite_runout(self, same_extruder=False):
        """
        Fixture where cur_lane is in INFINITE_RUNOUT state.
        same_extruder=True: next and current extruders share a name so that
        adjusting_temperature evaluates to False even though infinite_runout is True.
        """
        next_ext = "extruder0" if same_extruder else "extruder1"
        obj, cur_lane, current_lane = _make_afc_for_change_tool(
            next_extruder_name=next_ext,
            current_extruder_name="extruder0",
        )
        cur_lane.status = AFCLaneState.INFINITE_RUNOUT
        return obj, cur_lane, current_lane

    def test_adjusting_temperature_true_when_extruder_changes(self):
        """adjusting_temperature is True (heat path entered) when the extruder differs."""
        gcmd = MagicMock()
        call_order = []
        obj, cur_lane, _ = self._make_infinite_runout(same_extruder=False)
        obj._heat_next_extruder.side_effect = lambda **kw: (
            call_order.append("heat"),
            obj._heat_next_extruder.return_value
        )[1]
        obj.TOOL_UNLOAD.side_effect = lambda *a, **kw: (
            call_order.append("unload"),
            obj.TOOL_UNLOAD.return_value
        )[1]
        obj._cooldown_last_extruder.side_effect = lambda *a, **kw: call_order.append("cool")
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj._heat_next_extruder.assert_called_once()
        assert call_order == ["heat", "unload", "cool"], f"Wrong call order: {call_order}"

    def test_adjusting_temperature_false_when_same_extruder(self):
        """adjusting_temperature is False when infinite_runout but the extruder is unchanged."""
        gcmd = MagicMock()
        obj, cur_lane, _ = self._make_infinite_runout(same_extruder=True)
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj._heat_next_extruder.assert_not_called()

    def test_heat_next_extruder_called_with_next_temp_none(self):
        """_heat_next_extruder is called with next_temp=None for infinite_runout
        so that it reads the current target temp rather than forcing a new value."""
        gcmd = MagicMock()
        obj, cur_lane, _ = self._make_infinite_runout(same_extruder=False)
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj._heat_next_extruder.assert_called_once_with(wait=False, next_temp=None, gcmd=gcmd)

    def test_cur_lane_status_set_to_loaded(self):
        """cur_lane.status is forced to AFCLaneState.LOADED during infinite_runout."""
        gcmd = MagicMock()
        obj, cur_lane, _ = self._make_infinite_runout(same_extruder=False)
        assert cur_lane.status == AFCLaneState.INFINITE_RUNOUT
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert cur_lane.status == AFCLaneState.LOADED

    def test_normal_toolchange_does_not_alter_cur_lane_status(self):
        """A normal toolchange (not infinite_runout) leaves cur_lane.status untouched."""
        gcmd = MagicMock()
        obj, cur_lane, _ = _make_afc_for_change_tool()
        cur_lane.status = AFCLaneState.LOADED
        obj.CHANGE_TOOL(cur_lane, new_extruder_temp=200.0, gcmd=gcmd)
        assert cur_lane.status == AFCLaneState.LOADED
    
    def test_force_unload_not_standalone_lane(self):
        gcmd = MagicMock()
        obj, cur_lane, current_lane = self._make_infinite_runout(same_extruder=False)
        current_lane.extruder_obj.is_standalone.return_value = False
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.LANE_UNLOAD.assert_called_once()
    
    def test_force_unload_standalone_lane(self):
        gcmd = MagicMock()
        obj, cur_lane, current_lane = self._make_infinite_runout(same_extruder=False)
        current_lane.extruder_obj.is_standalone.return_value = True
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.LANE_UNLOAD.assert_not_called()
    
    def test_force_unload_direct_lane(self):
        gcmd = MagicMock()
        obj, cur_lane, current_lane = self._make_infinite_runout(same_extruder=False)
        current_lane.is_direct_hub = MagicMock(return_value = True)
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.LANE_UNLOAD.assert_not_called()


class TestChangeTool_PrepNotDoneAdjustingTemperature:
    """Regression test for GH #781: current_lane_name/unload_lane must be
    defined even when cur_lane._afc_prep_done is False, since the sibling
    adjusting_temperature block references them unconditionally and would
    otherwise raise UnboundLocalError."""

    def test_no_unbound_local_error_and_park_wipe_skipped(self):
        """infinite_runout (with differing extruders) makes adjusting_temperature
        True without needing TOOL_UNLOAD to run, so prep_done=False alone
        exercises the gap between the two sibling blocks."""
        obj, cur_lane, current_lane = _make_afc_for_change_tool(
            next_extruder_name="extruder1", current_extruder_name="extruder0",
        )
        cur_lane.status = AFCLaneState.INFINITE_RUNOUT
        cur_lane._afc_prep_done = False
        obj.park = True
        obj.park_cmd = "PARK_MACRO"
        obj.wipe = True
        obj.wipe_cmd = "WIPE_MACRO"

        obj.CHANGE_TOOL(cur_lane, gcmd=MagicMock())

        # CHANGE_TOOL catches all exceptions broadly, so an UnboundLocalError
        # on current_lane_name/unload_lane would surface here as this generic
        # error.AFC_error call, not as a raised exception in this test.
        obj.error.AFC_error.assert_not_called()
        obj.TOOL_UNLOAD.assert_not_called()
        obj.gcode.run_script_from_command.assert_not_called()


# ── CHANGE_TOOL: exception handling ──────────────────────────────────────────

class TestChangeTool_ExceptionHandling:
    """
    Tests for the try/except/finally wrapper added around CHANGE_TOOL.

    The bare 'except Exception' block:
      - swallows the exception (does not re-raise)
      - appends an ("error", ...) entry to logger.messages via MockLogger
      - calls self.error.AFC_error(...)

    The 'finally' block:
      - always resets self.next_lane_load = None
      - always calls self.function.log_toolhead_pos(...)
    """

    def _make_raising_fixture(self, exc=RuntimeError("simulated failure")):
        """Return a fixture where TOOL_LOAD raises an unexpected exception."""
        obj, cur_lane, _ = _make_afc_for_change_tool()
        obj.TOOL_LOAD.side_effect = exc
        return obj, cur_lane

    def test_unexpected_exception_is_swallowed(self):
        """An unexpected exception from TOOL_LOAD must not propagate to the caller."""
        gcmd = MagicMock()
        obj, cur_lane = self._make_raising_fixture()
        try:
            obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)   # must not raise
        except Exception as exc:
            pytest.fail(f"CHANGE_TOOL propagated an unexpected exception: {exc}")

    def test_unexpected_exception_calls_afc_error(self):
        """error.AFC_error is called when an unexpected exception is caught."""
        gcmd = MagicMock()
        obj, cur_lane = self._make_raising_fixture()
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        obj.error.AFC_error.assert_called_once()

    def test_unexpected_exception_logs_error_message(self):
        """An error-level entry is appended to logger.messages on unexpected exception."""
        gcmd = MagicMock()
        obj, cur_lane = self._make_raising_fixture()
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        error_msgs = [m for lvl, m in obj.logger.messages if lvl == "error"]
        assert any("CHANGE_TOOL" in m for m in error_msgs)

    def test_next_lane_load_always_reset_on_exception(self):
        """The finally block resets next_lane_load to None even when an exception fires."""
        gcmd = MagicMock()
        obj, cur_lane = self._make_raising_fixture()
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        assert obj.next_lane_load is None

    def test_afc_error_pause_arg_reflects_in_print(self):
        """error.AFC_error is called with pause= matching function.in_print()."""
        gcmd = MagicMock()
        obj, cur_lane = self._make_raising_fixture()
        obj.function.in_print.return_value = True
        obj.CHANGE_TOOL(cur_lane, gcmd=gcmd)
        call_kwargs = obj.error.AFC_error.call_args.kwargs
        assert call_kwargs.get("pause") is True


# ── cmd_CHANGE_TOOL: NEW_EXTRUDER_TEMP parameter parsing ─────────────────────

class TestCmdChangeTool_NewExtruderTempParsing:
    """Tests for NEW_EXTRUDER_TEMP parameter parsing in cmd_CHANGE_TOOL."""

    def _make_gcmd(self, new_extruder_temp_str, lane="lane1", purge_length=None):
        # Use a T0 command line so cmd_CHANGE_TOOL takes the simple else-branch
        # (no "CHANGE" in command) and Tcmd = "T0" directly.
        return _build_gcmd({
            "PURGE_LENGTH": purge_length,
            "NEW_EXTRUDER_TEMP": new_extruder_temp_str,
        }, commandline="T0")

    def _make_afc_for_cmd(self):
        obj = _make_afc()
        obj.CHANGE_TOOL = MagicMock()
        obj.error = MagicMock()
        obj.function.check_homed.return_value = True
        obj._check_bypass = MagicMock(return_value=False)
        lane = MagicMock()
        obj.lanes["lane1"] = lane
        obj.tool_cmds["T0"] = "lane1"
        return obj

    def test_plain_numeric_string_parsed_to_float(self):
        """'220' → 220.0"""
        obj = self._make_afc_for_cmd()
        gcmd = self._make_gcmd("220")
        obj.cmd_CHANGE_TOOL(gcmd)
        _, kwargs = obj.CHANGE_TOOL.call_args
        assert kwargs["new_extruder_temp"] == 220.0

    def test_equals_prefixed_string_stripped_and_parsed(self):
        """'=220' → 220.0 (Klipper T0 macro compat)"""
        obj = self._make_afc_for_cmd()
        gcmd = self._make_gcmd("=220")
        obj.cmd_CHANGE_TOOL(gcmd)
        _, kwargs = obj.CHANGE_TOOL.call_args
        assert kwargs["new_extruder_temp"] == 220.0

    def test_none_new_extruder_temp_passes_none(self):
        """When the parameter is absent (None), None is forwarded to CHANGE_TOOL."""
        obj = self._make_afc_for_cmd()
        gcmd = self._make_gcmd(None)
        obj.cmd_CHANGE_TOOL(gcmd)
        _, kwargs = obj.CHANGE_TOOL.call_args
        assert kwargs["new_extruder_temp"] is None

    def test_float_string_parsed_correctly(self):
        """'215.5' parses to 215.5"""
        obj = self._make_afc_for_cmd()
        gcmd = self._make_gcmd("215.5")
        obj.cmd_CHANGE_TOOL(gcmd)
        _, kwargs = obj.CHANGE_TOOL.call_args
        assert kwargs["new_extruder_temp"] == 215.5

    def test_invalid_new_extruder_temp_reports_error_and_does_not_call_change_tool(self):
        """A non-numeric NEW_EXTRUDER_TEMP triggers AFC_error and aborts without calling CHANGE_TOOL."""
        obj = self._make_afc_for_cmd()
        gcmd = self._make_gcmd("notanumber")
        obj.cmd_CHANGE_TOOL(gcmd)
        obj.error.AFC_error.assert_called_once()
        error_msg = obj.error.AFC_error.call_args.args[0]
        assert "NEW_EXTRUDER_TEMP" in error_msg
        obj.CHANGE_TOOL.assert_not_called()

    def test_invalid_purge_length_reports_error_and_does_not_call_change_tool(self):
        """A non-numeric PURGE_LENGTH triggers AFC_error and aborts without calling CHANGE_TOOL."""
        obj = self._make_afc_for_cmd()
        gcmd = _build_gcmd({
            "PURGE_LENGTH": "notanumber",
            "NEW_EXTRUDER_TEMP": None,
        }, commandline="T0")
        obj.cmd_CHANGE_TOOL(gcmd)
        obj.error.AFC_error.assert_called_once()
        error_msg = obj.error.AFC_error.call_args.args[0]
        assert "PURGE_LENGTH" in error_msg
        obj.CHANGE_TOOL.assert_not_called()

def _calibrating_unit(running=True):
    """Unit that refuses while its dock path calibration is running."""
    unit = MagicMock()
    unit.refuse_during_calibration.return_value = running
    return unit


class TestRefuseDuringCalibration:
    def test_without_units_nothing_is_refused(self):
        assert _make_afc()._refuse_during_calibration(MagicMock()) is False

    @pytest.mark.parametrize("running, expected", [
        ((False, False), False), ((True, False), True), ((False, True), True)])
    def test_any_unit_with_a_calibration_refuses(self, running, expected):
        obj = _make_afc()
        obj.units = {str(i): _calibrating_unit(state) for i, state in enumerate(running)}
        gcmd = MagicMock()
        assert obj._refuse_during_calibration(gcmd) is expected
        obj.units["0"].refuse_during_calibration.assert_called_once_with(gcmd)


class TestMovesDuringCalibration:
    """Homing or a lift would move the toolhead inside the dock, so nothing may run before the
    calibration check."""
    def _make(self):
        obj, _, _ = _make_afc_for_change_tool()
        obj.units = {"Tools": _calibrating_unit()}
        obj.CHANGE_TOOL = MagicMock()
        obj.move_z_pos = MagicMock()
        return obj

    def _assert_nothing_ran(self, obj):
        obj._check_bypass.assert_not_called()
        obj.function.check_homed.assert_not_called()
        obj.move_z_pos.assert_not_called()

    def test_change_tool_is_refused(self):
        obj = self._make()
        obj.cmd_CHANGE_TOOL(_build_gcmd(commandline="T0"))
        self._assert_nothing_ran(obj)
        obj.CHANGE_TOOL.assert_not_called()

    def test_tool_load_is_refused(self):
        obj = self._make()
        # The helper replaces these with mocks on the instance
        assert afc.TOOL_LOAD(obj, MagicMock(), gcmd=MagicMock()) is False
        self._assert_nothing_ran(obj)

    def test_tool_unload_is_refused(self):
        obj = self._make()
        assert afc.TOOL_UNLOAD(obj, MagicMock(), gcmd=MagicMock()) is False
        self._assert_nothing_ran(obj)


class TestCmdChange_ToolCheckBypass_CheckHomed():
    def _make_gcmd(self):
        # Use a T0 command line so cmd_CHANGE_TOOL takes the simple else-branch
        # (no "CHANGE" in command) and Tcmd = "T0" directly.
        return _build_gcmd(commandline="T0")

    def test_check_bypass_True(self):
        obj, _, _ = _make_afc_for_change_tool()
        gcmd = self._make_gcmd()
        obj._check_bypass.return_value = True

        ret = obj.cmd_CHANGE_TOOL(gcmd)
        assert not ret

    def test_check_homed_False(self):
        obj, _, _ = _make_afc_for_change_tool()
        gcmd = self._make_gcmd()
        obj.function.check_homed.return_value = False

        ret = obj.cmd_CHANGE_TOOL(gcmd)
        assert not ret

class TestCmdChangeTool_SnapmakerPath:
    def _make_gcmd(self, tcmd="T0"):
        # Use a T0 command line so cmd_CHANGE_TOOL takes the simple else-branch
        # (no "CHANGE" in command) and Tcmd = "T0" directly.
        return _build_gcmd({"A": "0"}, commandline=f"{tcmd} A0")
    def get_snapmaker_config_dir():
            pass

    def test_setting_A_param(self, monkeypatch):
        obj, _, _ = _make_afc_for_change_tool()
        monkeypatch.setattr(Printer, "get_snapmaker_config_dir", True, raising=False)
        gcmd = self._make_gcmd()
        obj.gcode = MagicMock()
        obj.gcode.ready_gcode_handlers = {"_T0": MagicMock()}
        ret = obj.cmd_CHANGE_TOOL(gcmd)
        obj.gcode.run_script_from_command.assert_called_once()
    
    def test_setting_A_param_snapmaker_false(self):
        obj, _, _ = _make_afc_for_change_tool()
        obj.function.check_homed.return_value = False
        gcmd = self._make_gcmd()
        obj.gcode = MagicMock()
        obj.gcode.ready_gcode_handlers = {"_T0": MagicMock()}
        ret = obj.cmd_CHANGE_TOOL(gcmd)
        obj.gcode.run_script_from_command.assert_not_called()
        assert not ret

    def test_setting_A_param_not_in_ready_gcode_handlers(self, monkeypatch):
        obj, _, _ = _make_afc_for_change_tool()
        obj.function.check_homed.return_value = False
        monkeypatch.setattr(Printer, "get_snapmaker_config_dir", True, raising=False)
        obj.function.check_homed.return_value = False
        gcmd = self._make_gcmd("T5")
        obj.gcode = MagicMock()
        obj.gcode.ready_gcode_handlers = {"_T0": MagicMock()}
        ret = obj.cmd_CHANGE_TOOL(gcmd)
        obj.gcode.run_script_from_command.assert_not_called()
        assert not ret

# ── TOOL_LOAD: destination extruder already has a different lane loaded ───────

def _make_afc_for_dest_extruder_loaded():
    """
    Build an afc instance simulating a post-restart state where:
      - The active extruder is 'extruder1' (already current, no swap needed)
      - 'extruder1' still has lane4 marked as loaded
      - The print wants to load lane2 (also on extruder1)

    afc.current is a property backed by get_current_lane(); stubbing
    get_current_lane() to return 'lane2' makes self.current equal the
    target so that after the pre-load unload check TOOL_LOAD
    short-circuits without needing to mock the full load sequence.
    """
    from tests.test_AFC_lane import _make_afc_lane

    obj = _make_afc()
    obj.afcDeltaTime = MagicMock()
    obj.afc_stats = MagicMock()
    obj.testing = True
    obj.TOOL_UNLOAD = MagicMock(return_value=True)
    obj._check_bypass = MagicMock(return_value=False)
    obj.error = MagicMock()
    obj.verify_macro_positions = MagicMock(return_value="")

    # Destination extruder — has lane4 already loaded
    dest_extruder = MagicMock()
    dest_extruder.name = "extruder1"
    dest_extruder.lane_loaded = "lane4"
    dest_extruder.estats = MagicMock()

    # The lane that is already loaded on the extruder
    loaded_lane = _make_afc_lane("AFC_stepper lane4")
    loaded_lane.extruder_obj = dest_extruder
    obj.lanes["lane4"] = loaded_lane

    # The target lane on the same extruder
    target_lane = _make_afc_lane("AFC_stepper lane2")
    target_lane.extruder_obj = dest_extruder
    obj.lanes["lane2"] = target_lane

    # Current extruder is already extruder1 — no tool swap
    obj.function.get_current_extruder.return_value = "extruder1"
    # self.current == target lane so the full load body is skipped
    obj.function.get_current_lane.return_value = "lane2"
    obj.function.check_homed.return_value = True
    obj.function.in_print.return_value = False
    obj.function.is_paused.return_value = False
    obj.function.log_toolhead_pos = MagicMock()

    return obj, target_lane, loaded_lane, dest_extruder


class TestToolLoad_DestExtruderAlreadyLoaded:
    """
    Tests for the pre-load unload check in TOOL_LOAD.

    Reproduces the post-restart scenario where the destination extruder still
    has a lane marked as loaded while a different lane is being requested.
    """

    def test_aborts_with_clear_error_when_stale_lane_not_in_lanes(self):
        """If the stale loaded lane name is not in self.lanes, report an explicit error and abort."""
        gcmd = MagicMock()
        obj, target_lane, loaded_lane, dest_extruder = _make_afc_for_dest_extruder_loaded()
        # Remove lane4 from lanes so it is unmapped
        del obj.lanes["lane4"]
        result = obj.TOOL_LOAD(target_lane, gcmd=gcmd)
        assert result is False
        obj.error.AFC_error.assert_called_once()
        error_msg = obj.error.AFC_error.call_args.args[0]
        assert "extruder1" in error_msg
        assert "lane4" in error_msg
        obj.TOOL_UNLOAD.assert_not_called()

    def test_unloads_when_extruder_already_has_different_lane_loaded(self):
        """TOOL_UNLOAD is called for the already-loaded lane before proceeding,
        and since it succeeds, no unload error is recorded."""
        gcmd = MagicMock()
        obj, target_lane, loaded_lane, dest_extruder = _make_afc_for_dest_extruder_loaded()
        obj.TOOL_LOAD(target_lane, gcmd=gcmd)
        obj.TOOL_UNLOAD.assert_called_once_with(loaded_lane, set_start_time=False, gcmd=gcmd)
        obj.afc_stats.increase_unload_error_count.assert_not_called()

    def test_aborts_if_unload_fails(self):
        """If TOOL_UNLOAD returns False, TOOL_LOAD returns False immediately
        and records the failure via increase_unload_error_count(self)."""
        gcmd = MagicMock()
        obj, target_lane, loaded_lane, dest_extruder = _make_afc_for_dest_extruder_loaded()
        obj.TOOL_UNLOAD.return_value = False
        result = obj.TOOL_LOAD(target_lane, gcmd=gcmd)
        assert result is False
        obj.afc_stats.increase_unload_error_count.assert_called_once_with(obj)

    def test_no_unload_when_extruder_already_has_target_lane_loaded(self):
        """If the extruder already has the target lane loaded, no unload is triggered."""
        gcmd = MagicMock()
        obj, target_lane, loaded_lane, dest_extruder = _make_afc_for_dest_extruder_loaded()
        dest_extruder.lane_loaded = "lane2"   # already the target
        obj.TOOL_LOAD(target_lane, gcmd=gcmd)
        obj.TOOL_UNLOAD.assert_not_called()

    def test_no_unload_when_extruder_has_nothing_loaded(self):
        """If the extruder has lane_loaded=None, no unload is triggered."""
        gcmd = MagicMock()
        obj, target_lane, loaded_lane, dest_extruder = _make_afc_for_dest_extruder_loaded()
        dest_extruder.lane_loaded = None
        obj.TOOL_LOAD(target_lane, gcmd=gcmd)
        obj.TOOL_UNLOAD.assert_not_called()

    def test_unloads_stale_lane_after_tool_swap(self):
        """
        The realistic restart scenario: active extruder is different from the
        destination, so tool_swap() fires first, and only THEN the stale-lane
        check runs.

        Specifically:
          - The printer restarts with extruder1 having lane4 still saved as loaded.
          - The active toolhead comes up as 'extruder' (primary, nothing loaded).
          - TOOL_LOAD is called for lane2 (on extruder1).
          - get_current_extruder() != extruder1 → tool_swap() fires.
          - extruder1.lane_loaded = 'lane4' != 'lane2' → stale unload triggers.

        This path is distinct from the other stale-lane tests which start with
        the active extruder already being extruder1 (no swap needed).
        """
        gcmd = MagicMock()
        obj, target_lane, loaded_lane, dest_extruder = _make_afc_for_dest_extruder_loaded()

        # Override: active extruder is 'extruder', not 'extruder1' — swap needed
        obj.function.get_current_extruder.return_value = "extruder"
        target_lane.tool_swap = MagicMock()

        call_order = []
        target_lane.tool_swap.side_effect = lambda gcmd=None: call_order.append("swap") or True
        obj.TOOL_UNLOAD.side_effect = lambda *a, **kw: (call_order.append("unload"), True)[1]

        obj.TOOL_LOAD(target_lane, gcmd=gcmd)

        assert "swap" in call_order, "tool_swap was not called"
        assert "unload" in call_order, "TOOL_UNLOAD was not called for the stale lane"
        assert call_order.index("swap") < call_order.index("unload"), (
            f"tool_swap must precede TOOL_UNLOAD; order was {call_order}"
        )
        obj.TOOL_UNLOAD.assert_called_once_with(loaded_lane, set_start_time=False, gcmd=gcmd)

    def test_failed_tool_swap_stops_the_load(self):
        """tool_swap reports its own error, TOOL_LOAD must not go on to unload or load."""
        gcmd = MagicMock()
        obj, target_lane, loaded_lane, dest_extruder = _make_afc_for_dest_extruder_loaded()
        dest_extruder.th_extruder_name = "extruder1"
        obj.function.get_current_extruder.return_value = "extruder"
        target_lane.tool_swap = MagicMock(return_value=False)

        result = obj.TOOL_LOAD(target_lane, gcmd=gcmd)

        assert result is False
        target_lane.tool_swap.assert_called_once_with(gcmd=gcmd)
        obj.TOOL_UNLOAD.assert_not_called()

    def test_no_tool_swap_when_extruder_already_active(self):
        gcmd = MagicMock()
        obj, target_lane, loaded_lane, dest_extruder = _make_afc_for_dest_extruder_loaded()
        dest_extruder.th_extruder_name = "extruder1"
        obj.function.get_current_extruder.return_value = "extruder1"
        target_lane.tool_swap = MagicMock(return_value=False)

        result = obj.TOOL_LOAD(target_lane, gcmd=gcmd)

        target_lane.tool_swap.assert_not_called()
        assert result is True
        obj.TOOL_UNLOAD.assert_called_once_with(loaded_lane, set_start_time=False, gcmd=gcmd)


# ── TOOL_LOAD: custom_load_cmd rejects gear-only loading before any movement ────
# Unlike load_sequence's own copy of this check, this one must run before
# tool_swap/TOOL_UNLOAD of another lane, since custom_load_cmd can never honor
# load_to_gears and there is no reason to move filament first.

class TestToolLoadCustomCmdGearOnlyRejectedBeforeUnload:
    def test_rejected_before_unloading_the_other_lane(self):
        obj, target_lane, loaded_lane, dest_extruder = _make_afc_for_dest_extruder_loaded()
        target_lane.custom_load_cmd = "MY_CUSTOM_LOAD"
        gcmd = MagicMock()

        result = obj.TOOL_LOAD(target_lane, load_to_gears=True, gcmd=gcmd)

        assert result is False
        obj.TOOL_UNLOAD.assert_not_called()
        obj.error.AFC_error.assert_called_once_with(
            f"Lane {target_lane.name}: custom load command does not support gear-only loading.",
            pause=False, gcmd=gcmd)

    def test_pause_follows_in_print(self):
        obj, target_lane, loaded_lane, dest_extruder = _make_afc_for_dest_extruder_loaded()
        target_lane.custom_load_cmd = "MY_CUSTOM_LOAD"
        obj.function.in_print.return_value = True
        gcmd = MagicMock()

        obj.TOOL_LOAD(target_lane, load_to_gears=True, gcmd=gcmd)

        assert obj.error.AFC_error.call_args.kwargs["pause"] is True

    def test_load_to_gears_false_does_not_reject_and_unloads_normally(self):
        obj, target_lane, loaded_lane, dest_extruder = _make_afc_for_dest_extruder_loaded()
        target_lane.custom_load_cmd = "MY_CUSTOM_LOAD"
        gcmd = MagicMock()

        obj.TOOL_LOAD(target_lane, load_to_gears=False, gcmd=gcmd)

        obj.TOOL_UNLOAD.assert_called_once_with(loaded_lane, set_start_time=False, gcmd=gcmd)
        obj.error.AFC_error.assert_not_called()

    def test_no_custom_load_cmd_does_not_reject_and_unloads_normally(self):
        obj, target_lane, loaded_lane, dest_extruder = _make_afc_for_dest_extruder_loaded()
        target_lane.custom_load_cmd = None
        gcmd = MagicMock()

        obj.TOOL_LOAD(target_lane, load_to_gears=True, gcmd=gcmd)

        obj.TOOL_UNLOAD.assert_called_once_with(loaded_lane, set_start_time=False, gcmd=gcmd)
        obj.error.AFC_error.assert_not_called()


# ── td1_present property ─────────────────────────────────────────────────────

def _make_afc_for_td1(*, td1_present=False, last_td1_query=0.0,
                       current_time=100.0, printer_ready=True,
                       moonraker=True, is_printing=False,
                       moonraker_td1_result=True):
    """
    Build an afc instance pre-configured for td1_present property tests.

    Parameters
    ----------
    td1_present        : initial value of _td1_present
    last_td1_query     : initial value of _last_td1_query (seconds, monotonic)
    current_time       : value reactor.monotonic() will return
    printer_ready      : if True, printer.state_message == 'Printer is ready'
    moonraker          : if True, attach a MagicMock moonraker; if False leave None
    is_printing        : return value of function.is_printing(check_movement=True)
    moonraker_td1_result : value moonraker.check_for_td1() returns as [1] index
    """
    obj = _make_afc()
    obj._td1_present = td1_present
    obj._last_td1_query = last_td1_query
    obj.reactor.monotonic = MagicMock(return_value=current_time)
    obj.printer.state_message = 'Printer is ready' if printer_ready else 'Startup'
    obj.function.is_printing = MagicMock(return_value=is_printing)

    if moonraker:
        obj.moonraker = MagicMock()
        obj.moonraker.check_for_td1.return_value = (None, moonraker_td1_result)
    else:
        obj.moonraker = None

    return obj


class TestTd1Present:
    """Tests for the afc.td1_present property."""

    # ── cached-value paths (no moonraker call) ────────────────────────────────

    def test_returns_cached_when_printer_not_ready(self):
        """Returns _td1_present without querying moonraker when printer is not ready."""
        obj = _make_afc_for_td1(td1_present=True, printer_ready=False)
        assert obj.td1_present is True

    def test_returns_cached_when_moonraker_is_none(self):
        """Returns _td1_present without error when moonraker is None."""
        obj = _make_afc_for_td1(td1_present=False, moonraker=False)
        assert obj.td1_present is False

    def test_returns_cached_when_query_interval_too_short(self):
        """Returns _td1_present when less than 30 s have elapsed since last query."""
        # current_time - last_td1_query == 10 s (< 30 s threshold)
        obj = _make_afc_for_td1(td1_present=True, current_time=100.0, last_td1_query=90.0)
        assert obj.td1_present is True
    
    def test_returns_cached_when_query_interval_too_short_td1_false(self):
        """Does not refresh when printer is ready and interval has not passed."""
        obj = _make_afc_for_td1(
            td1_present=False,
            current_time=100.0,
            last_td1_query=90.0,
            is_printing=False,
            moonraker_td1_result=True,
        )
        assert obj.td1_present is False

    def test_returns_cached_when_exactly_30s_elapsed(self):
        """Interval must be *greater than* 30 s; exactly 30 s still returns cached value."""
        obj = _make_afc_for_td1(td1_present=True, current_time=100.0, last_td1_query=70.0)
        assert obj.td1_present is True

    def test_returns_cached_when_is_printing(self):
        """Does not refresh when printer is ready and interval has passed but a print is active."""
        obj = _make_afc_for_td1(
            td1_present=False,
            current_time=100.0,
            last_td1_query=0.0,
            is_printing=True,
            moonraker_td1_result=True,
        )
        assert obj.td1_present is False

    # ── moonraker not called paths ────────────────────────────────────────────

    def test_moonraker_not_called_when_printer_not_ready(self):
        """moonraker.check_for_td1 is never invoked when the printer is not ready."""
        obj = _make_afc_for_td1(printer_ready=False)
        _ = obj.td1_present
        obj.moonraker.check_for_td1.assert_not_called()

    def test_moonraker_not_called_when_interval_too_short(self):
        """moonraker.check_for_td1 is never invoked when the cooldown has not expired."""
        obj = _make_afc_for_td1(current_time=100.0, last_td1_query=90.0)
        _ = obj.td1_present
        obj.moonraker.check_for_td1.assert_not_called()

    def test_moonraker_not_called_when_is_printing(self):
        """moonraker.check_for_td1 is never invoked during an active print."""
        obj = _make_afc_for_td1(current_time=100.0, last_td1_query=0.0, is_printing=True)
        _ = obj.td1_present
        obj.moonraker.check_for_td1.assert_not_called()

    # ── refresh paths ─────────────────────────────────────────────────────────

    def test_returns_moonraker_value_when_all_conditions_met(self):
        """Returns the fresh value from moonraker when printer is ready, interval > 30 s, not printing."""
        obj = _make_afc_for_td1(
            td1_present=False,
            current_time=100.0,
            last_td1_query=0.0,
            is_printing=False,
            moonraker_td1_result=True,
        )
        assert obj.td1_present is True

    def test_updates_internal_td1_present_after_refresh(self):
        """_td1_present is updated to the moonraker result after a successful refresh."""
        obj = _make_afc_for_td1(
            td1_present=False,
            current_time=100.0,
            last_td1_query=0.0,
            moonraker_td1_result=True,
        )
        _ = obj.td1_present
        assert obj._td1_present is True

    def test_updates_last_query_time_after_refresh(self):
        """_last_td1_query is updated to current_time after a successful refresh."""
        obj = _make_afc_for_td1(current_time=100.0, last_td1_query=0.0)
        _ = obj.td1_present
        assert obj._last_td1_query == 100.0

    def test_last_query_time_unchanged_when_not_refreshed(self):
        """_last_td1_query is not modified when the refresh is skipped (interval too short)."""
        obj = _make_afc_for_td1(current_time=100.0, last_td1_query=90.0)
        _ = obj.td1_present
        assert obj._last_td1_query == 90.0

    def test_moonraker_called_once_per_refresh(self):
        """moonraker.check_for_td1 is called exactly once when a refresh is due."""
        obj = _make_afc_for_td1(current_time=100.0, last_td1_query=0.0)
        _ = obj.td1_present
        obj.moonraker.check_for_td1.assert_called_once()

    def test_is_printing_called_with_check_movement(self):
        """is_printing is invoked with check_movement=True when the refresh gate is reached."""
        obj = _make_afc_for_td1(current_time=100.0, last_td1_query=0.0)
        _ = obj.td1_present
        obj.function.is_printing.assert_called_once_with(check_movement=True)

    def test_refresh_stores_false_from_moonraker(self):
        """A False result from moonraker is correctly stored and returned."""
        obj = _make_afc_for_td1(
            td1_present=True,
            current_time=100.0,
            last_td1_query=0.0,
            moonraker_td1_result=False,
        )
        assert obj.td1_present is False
        assert obj._td1_present is False


# ── cmd_TOOL_LOAD: lane_loaded guard ─────────────────────────────────────────

class TestCmdToolLoad_LaneLoadedGuard:
    """
    Tests for the cmd_TOOL_LOAD GCode handler guard.

    The guard should only block when the extruder already has the *target* lane
    loaded (already done). If a *different* lane is loaded, cmd_TOOL_LOAD should
    pass through to TOOL_LOAD which handles the auto-unload.
    """

    def _make_cmd_afc(self):
        from tests.test_AFC_lane import _make_afc_lane
        obj = _make_afc()
        obj.TOOL_LOAD = MagicMock(return_value=True)
        obj.error = MagicMock()
        obj.function.in_print.return_value = False
        obj.afc_stats = MagicMock()
        obj.testing = True

        extruder = MagicMock()
        extruder.name = "extruder"

        lane = _make_afc_lane("AFC_stepper lane1")
        lane.extruder_obj = extruder
        obj.lanes["lane1"] = lane
        return obj, lane, extruder

    def test_blocks_when_same_lane_already_loaded(self):
        """If the target lane is already loaded, report an error and do not call TOOL_LOAD."""
        obj, lane, extruder = self._make_cmd_afc()
        extruder.lane_loaded = "lane1"  # same as target

        gcmd = _build_gcmd({"LANE": "lane1", "PURGE_LENGTH": None})

        obj.cmd_TOOL_LOAD(gcmd)

        obj.error.AFC_error.assert_called_once()
        obj.TOOL_LOAD.assert_not_called()

    def test_passes_through_when_different_lane_loaded(self):
        """If a different lane is already loaded, cmd_TOOL_LOAD should call TOOL_LOAD (not error)."""
        obj, lane, extruder = self._make_cmd_afc()
        extruder.lane_loaded = "lane2"  # different lane — stale, let TOOL_LOAD handle it

        gcmd = _build_gcmd({"LANE": "lane1", "PURGE_LENGTH": None})

        obj.cmd_TOOL_LOAD(gcmd)

        obj.error.AFC_error.assert_not_called()
        obj.TOOL_LOAD.assert_called_once_with(lane, None, gcmd=gcmd)

    def test_increase_load_error_count_called_with_afc_instance(self):
        """increase_load_error_count() now takes the afc instance itself (it,
        not the call site, decides whether to skip based on afc.testing --
        see tests/test_AFC_stats.py), so this verifies the call is made with
        the correct argument regardless of obj.testing."""
        obj, lane, extruder = self._make_cmd_afc()
        extruder.lane_loaded = None
        obj.TOOL_LOAD.return_value = False

        gcmd = _build_gcmd({"LANE": "lane1", "PURGE_LENGTH": None})

        obj.cmd_TOOL_LOAD(gcmd)

        obj.afc_stats.increase_load_error_count.assert_called_once_with(obj)

    def test_passes_through_when_nothing_loaded(self):
        """Normal case: nothing loaded, cmd_TOOL_LOAD proceeds."""
        obj, lane, extruder = self._make_cmd_afc()
        extruder.lane_loaded = None

        gcmd = _build_gcmd({"LANE": "lane1", "PURGE_LENGTH": None})

        obj.cmd_TOOL_LOAD(gcmd)

        obj.error.AFC_error.assert_not_called()
        obj.TOOL_LOAD.assert_called_once_with(lane, None, gcmd=gcmd)


class TestCmdToolLoad_UnknownLane:
    """Tests for the cmd_TOOL_LOAD GCode handler's unknown-lane guard."""

    def test_logs_info_with_lane_name_and_returns(self):
        """When LANE doesn't resolve to a known lane, cmd_TOOL_LOAD logs the
        exact info message and returns without touching TOOL_LOAD."""
        obj = _make_afc()
        obj.TOOL_LOAD = MagicMock(return_value=True)
        obj.error = MagicMock()

        gcmd = _build_gcmd({"LANE": "lane_missing", "PURGE_LENGTH": None})

        obj.cmd_TOOL_LOAD(gcmd)

        assert obj.logger.messages == [("info", "lane_missing Unknown")]
        obj.TOOL_LOAD.assert_not_called()
        obj.error.AFC_error.assert_not_called()


# ── cmd_TOOL_UNLOAD: error counting ──────────────────────────────────────────

class TestCmdToolUnload_ErrorCounting:
    """Tests for the increase_unload_error_count() call added to
    cmd_TOOL_UNLOAD's TOOL_UNLOAD failure path."""

    def _make_cmd_afc(self):
        from tests.test_AFC_lane import _make_afc_lane
        obj = _make_afc()
        obj.TOOL_UNLOAD = MagicMock(return_value=True)
        obj._check_bypass = MagicMock(return_value=False)
        obj.spool = MagicMock()
        obj.afc_stats = MagicMock()
        obj.testing = True

        lane = _make_afc_lane("AFC_stepper lane1")
        obj.lanes["lane1"] = lane
        return obj, lane

    def _make_gcmd(self):
        return _build_gcmd({"LANE": "lane1"})

    def test_increase_unload_error_count_called_with_afc_instance(self):
        """increase_unload_error_count() now takes the afc instance itself
        (it, not the call site, decides whether to skip based on
        afc.testing -- see tests/test_AFC_stats.py), so this verifies the
        call is made with the correct argument regardless of obj.testing."""
        obj, _ = self._make_cmd_afc()
        obj.TOOL_UNLOAD.return_value = False
        obj.cmd_TOOL_UNLOAD(self._make_gcmd())
        obj.afc_stats.increase_unload_error_count.assert_called_once_with(obj)

    def test_active_spool_is_kept_when_the_unload_fails(self):
        """A failed unload leaves filament in the toolhead, so the spool stays active."""
        obj, _ = self._make_cmd_afc()
        obj.TOOL_UNLOAD.return_value = False
        obj.cmd_TOOL_UNLOAD(self._make_gcmd())
        obj.spool.set_active_spool.assert_not_called()

    def test_active_spool_is_cleared_when_the_unload_succeeds(self):
        obj, _ = self._make_cmd_afc()
        obj.TOOL_UNLOAD.return_value = True
        obj.cmd_TOOL_UNLOAD(self._make_gcmd())
        obj.spool.set_active_spool.assert_called_once_with(None)

    def test_increase_unload_error_count_not_called_on_unload_success(self):
        """Distinguishes the failure branch from the success branch: no error
        counting happens when TOOL_UNLOAD succeeds."""
        obj, _ = self._make_cmd_afc()
        obj.TOOL_UNLOAD.return_value = True
        obj.cmd_TOOL_UNLOAD(self._make_gcmd())
        obj.afc_stats.increase_unload_error_count.assert_not_called()


class TestCmdToolUnload_Guards:
    """Tests for cmd_TOOL_UNLOAD's early-exit guards: bypass detection, no
    lane resolvable, and an unknown lane name."""

    def _make_cmd_afc(self):
        from tests.test_AFC_lane import _make_afc_lane
        obj = _make_afc()
        obj.TOOL_UNLOAD = MagicMock(return_value=True)
        obj._check_bypass = MagicMock(return_value=False)
        obj.spool = MagicMock()
        obj.afc_stats = MagicMock()
        obj.testing = True

        lane = _make_afc_lane("AFC_stepper lane1")
        obj.lanes["lane1"] = lane
        return obj, lane

    @staticmethod
    def _make_gcmd(params=None):
        return _build_gcmd(params)

    def test_bypass_detected_returns_without_calling_tool_unload(self):
        """When _check_bypass(unload=True) is truthy, cmd_TOOL_UNLOAD returns
        immediately without resolving a lane or calling TOOL_UNLOAD."""
        obj, _ = self._make_cmd_afc()
        obj._check_bypass.return_value = True

        obj.cmd_TOOL_UNLOAD(self._make_gcmd({"LANE": "lane1"}))

        obj.TOOL_UNLOAD.assert_not_called()
        obj.spool.set_active_spool.assert_not_called()

    def test_no_lane_resolvable_returns_without_calling_tool_unload(self):
        """When LANE isn't supplied and self.current (function.get_current_lane())
        is None, lane resolves to None and cmd_TOOL_UNLOAD returns early."""
        obj, _ = self._make_cmd_afc()
        obj.function.get_current_lane.return_value = None

        obj.cmd_TOOL_UNLOAD(self._make_gcmd())

        obj.TOOL_UNLOAD.assert_not_called()
        obj.spool.set_active_spool.assert_not_called()

    def test_unknown_lane_logs_info_and_returns(self):
        """When LANE resolves to a name not in self.lanes, cmd_TOOL_UNLOAD logs
        the exact info message and returns without calling TOOL_UNLOAD."""
        obj, _ = self._make_cmd_afc()

        obj.cmd_TOOL_UNLOAD(self._make_gcmd({"LANE": "lane_missing"}))

        assert obj.logger.messages == [("info", "lane_missing Unknown")]
        obj.TOOL_UNLOAD.assert_not_called()
        obj.spool.set_active_spool.assert_not_called()


# ── capture_toolhead_temp ─────────────────────────────────────────────────────

def _make_afc_for_capture_restore(
    *,
    restore_enabled: bool = True,
    is_printing: bool = False,
    target_temp: float = 200.0,
):
    """
    Build an afc instance pre-configured for capture_toolhead_temp /
    restore_toolhead_temp tests.

    Parameters
    ----------
    restore_enabled : value of restore_extruder_temp_on_load_or_unload
    is_printing     : return value of function.is_printing()
    target_temp     : heater.target_temp on the mock extruder
    """
    obj = _make_afc()
    obj.restore_extruder_temp_on_load_or_unload = restore_enabled
    obj.function.is_printing = MagicMock(return_value=is_printing)
    obj.logger = MagicMock()

    # Build a mock extruder with a heater whose target_temp is controllable
    mock_heater = MagicMock()
    mock_heater.target_temp = target_temp

    mock_extruder = MagicMock()
    mock_extruder.name = "extruder"
    mock_extruder.get_heater.return_value = mock_heater

    # toolhead.get_extruder() returns the same mock extruder by default
    mock_toolhead = MagicMock()
    mock_toolhead.get_extruder.return_value = mock_extruder
    obj.toolhead = mock_toolhead

    # printer.lookup_object('heaters') returns a mock pheaters
    mock_pheaters = MagicMock()
    obj.printer.lookup_object = MagicMock(return_value=mock_pheaters)

    return obj, mock_extruder, mock_heater, mock_pheaters


class TestCaptureToolheadTemp:
    """Tests for afc.capture_toolhead_temp."""

    # ── early-return paths ────────────────────────────────────────────────────

    def test_returns_none_when_restore_disabled(self):
        """Returns None immediately when restore_extruder_temp_on_load_or_unload is False."""
        obj, extruder, heater, _ = _make_afc_for_capture_restore(restore_enabled=False)
        assert obj.capture_toolhead_temp() is None

    def test_returns_none_when_printing_and_not_async(self):
        """Returns None when is_printing() is True and async_capture is False (default)."""
        obj, extruder, heater, _ = _make_afc_for_capture_restore(is_printing=True)
        assert obj.capture_toolhead_temp() is None

    def test_returns_none_when_printing_explicit_async_false(self):
        """Returns None when printing and async_capture is explicitly False."""
        obj, extruder, heater, _ = _make_afc_for_capture_restore(is_printing=True)
        assert obj.capture_toolhead_temp(async_capture=False) is None

    # ── successful capture paths ──────────────────────────────────────────────

    def test_returns_dict_when_not_printing(self):
        """Returns a dict (not None) when the printer is idle."""
        obj, extruder, heater, _ = _make_afc_for_capture_restore(is_printing=False)
        result = obj.capture_toolhead_temp()
        assert result is not None

    def test_returns_dict_when_printing_and_async_capture(self):
        """Returns a dict when printing but async_capture=True bypasses the guard."""
        obj, extruder, heater, _ = _make_afc_for_capture_restore(is_printing=True)
        result = obj.capture_toolhead_temp(async_capture=True)
        assert result is not None

    def test_returned_dict_has_extruder_key(self):
        """The returned dict contains the 'extruder' key."""
        obj, extruder, heater, _ = _make_afc_for_capture_restore()
        result = obj.capture_toolhead_temp()
        assert "extruder" in result

    def test_returned_dict_has_target_temp_key(self):
        """The returned dict contains the 'target_temp' key."""
        obj, extruder, heater, _ = _make_afc_for_capture_restore()
        result = obj.capture_toolhead_temp()
        assert "target_temp" in result

    def test_target_temp_matches_heater(self):
        """target_temp in the returned dict equals heater.target_temp."""
        obj, extruder, heater, _ = _make_afc_for_capture_restore(target_temp=215.0)
        result = obj.capture_toolhead_temp()
        assert result["target_temp"] == 215.0

    def test_uses_toolhead_extruder_when_none_passed(self):
        """When no extruder is passed, uses toolhead.get_extruder()."""
        obj, extruder, heater, _ = _make_afc_for_capture_restore()
        result = obj.capture_toolhead_temp()
        obj.toolhead.get_extruder.assert_called_once()
        assert result["extruder"] is extruder

    def test_uses_passed_extruder_over_toolhead(self):
        """When an extruder is passed explicitly, it is used instead of toolhead.get_extruder()."""
        obj, _, _, _ = _make_afc_for_capture_restore()

        custom_heater = MagicMock()
        custom_heater.target_temp = 240.0
        custom_extruder = MagicMock()
        custom_extruder.get_heater.return_value = custom_heater

        result = obj.capture_toolhead_temp(extruder=custom_extruder)

        obj.toolhead.get_extruder.assert_not_called()
        assert result["extruder"] is custom_extruder
        assert result["target_temp"] == 240.0

    def test_restore_disabled_skips_is_printing_check(self):
        """When restore is disabled, is_printing is never consulted."""
        obj, _, _, _ = _make_afc_for_capture_restore(restore_enabled=False)
        obj.capture_toolhead_temp()
        obj.function.is_printing.assert_not_called()


# ── restore_toolhead_temp ─────────────────────────────────────────────────────

class TestRestoreToolheadTemp:
    """Tests for afc.restore_toolhead_temp."""

    def _make_valid_temp_state(self, target_temp: float = 200.0):
        """Return a minimal temp_state dict with a mock extruder."""
        mock_heater = MagicMock()
        mock_extruder = MagicMock()
        mock_extruder.name = "extruder"
        mock_extruder.get_heater.return_value = mock_heater
        return {"extruder": mock_extruder, "target_temp": target_temp}

    # ── early-return paths ────────────────────────────────────────────────────

    def test_returns_early_when_restore_disabled(self):
        """Does nothing when restore_extruder_temp_on_load_or_unload is False."""
        obj, _, _, pheaters = _make_afc_for_capture_restore(restore_enabled=False)
        temp_state = self._make_valid_temp_state()
        obj.restore_toolhead_temp(temp_state)
        pheaters.set_temperature.assert_not_called()

    def test_returns_early_when_temp_state_is_none(self):
        """Does nothing when temp_state is None."""
        obj, _, _, pheaters = _make_afc_for_capture_restore()
        obj.restore_toolhead_temp(None)
        pheaters.set_temperature.assert_not_called()

    def test_returns_early_when_temp_state_is_empty_dict(self):
        """Does nothing when temp_state is an empty dict (falsy)."""
        obj, _, _, pheaters = _make_afc_for_capture_restore()
        obj.restore_toolhead_temp({})
        pheaters.set_temperature.assert_not_called()

    def test_returns_early_when_printing_and_not_async(self):
        """Does nothing when is_printing() is True and async_restore is False (default)."""
        obj, _, _, pheaters = _make_afc_for_capture_restore(is_printing=True)
        temp_state = self._make_valid_temp_state()
        obj.restore_toolhead_temp(temp_state)
        pheaters.set_temperature.assert_not_called()

    def test_returns_early_when_printing_explicit_async_false(self):
        """Does nothing when printing and async_restore is explicitly False."""
        obj, _, _, pheaters = _make_afc_for_capture_restore(is_printing=True)
        temp_state = self._make_valid_temp_state()
        obj.restore_toolhead_temp(temp_state, async_restore=False)
        pheaters.set_temperature.assert_not_called()

    # ── successful restore paths ──────────────────────────────────────────────

    def test_calls_set_temperature_when_not_printing(self):
        """Calls pheaters.set_temperature when all conditions allow a restore."""
        obj, _, _, pheaters = _make_afc_for_capture_restore(is_printing=False)
        temp_state = self._make_valid_temp_state(target_temp=210.0)
        obj.restore_toolhead_temp(temp_state)
        pheaters.set_temperature.assert_called_once()

    def test_restores_correct_temperature(self):
        """set_temperature is called with the target_temp from temp_state."""
        obj, _, _, pheaters = _make_afc_for_capture_restore()
        temp_state = self._make_valid_temp_state(target_temp=225.0)
        obj.restore_toolhead_temp(temp_state)
        _, call_kwargs = pheaters.set_temperature.call_args
        assert call_kwargs.get("wait") is False
        positional = pheaters.set_temperature.call_args.args
        assert positional[1] == 225.0

    def test_restores_using_extruder_heater(self):
        """set_temperature receives the heater obtained from temp_state['extruder']."""
        obj, _, _, pheaters = _make_afc_for_capture_restore()
        temp_state = self._make_valid_temp_state()
        mock_heater = temp_state["extruder"].get_heater()
        obj.restore_toolhead_temp(temp_state)
        positional = pheaters.set_temperature.call_args.args
        assert positional[0] is mock_heater

    def test_restores_when_printing_and_async_restore(self):
        """Restores temperature when printing but async_restore=True bypasses the guard."""
        obj, _, _, pheaters = _make_afc_for_capture_restore(is_printing=True)
        temp_state = self._make_valid_temp_state()
        obj.restore_toolhead_temp(temp_state, async_restore=True)
        pheaters.set_temperature.assert_called_once()

    def test_logs_info_after_restore(self):
        """logger.info is called with extruder name and target temp after a successful restore."""
        obj, _, _, _ = _make_afc_for_capture_restore()
        temp_state = self._make_valid_temp_state(target_temp=200.0)
        obj.restore_toolhead_temp(temp_state)
        obj.logger.info.assert_called_once()
        log_msg = obj.logger.info.call_args.args[0]
        assert "extruder" in log_msg
        assert "200" in log_msg

    def test_restore_disabled_skips_is_printing_check(self):
        """When restore is disabled, is_printing is never consulted."""
        obj, _, _, _ = _make_afc_for_capture_restore(restore_enabled=False)
        temp_state = self._make_valid_temp_state()
        obj.restore_toolhead_temp(temp_state)
        obj.function.is_printing.assert_not_called()

    # ── exception handling ────────────────────────────────────────────────────

    def test_logs_debug_on_exception(self):
        """If set_temperature raises, logger.debug is called and no exception propagates."""
        obj, _, _, pheaters = _make_afc_for_capture_restore()
        pheaters.set_temperature.side_effect = RuntimeError("heater fault")
        temp_state = self._make_valid_temp_state()
        obj.restore_toolhead_temp(temp_state)   # must not raise
        obj.logger.debug.assert_called_once()

    def test_no_exception_propagated_on_lookup_failure(self):
        """If printer.lookup_object raises, the exception is swallowed."""
        obj, _, _, _ = _make_afc_for_capture_restore()
        obj.printer.lookup_object.side_effect = KeyError("heaters")
        temp_state = self._make_valid_temp_state()
        obj.restore_toolhead_temp(temp_state)   # must not raise
        obj.logger.debug.assert_called_once()


# ── _get_default_material_temps ───────────────────────────────────────────────

def _make_lane_for_material_temps(
    extruder_temp=None,
    material=None,
):
    """Build a minimal lane mock for _get_default_material_temps tests."""
    lane = MagicMock()
    lane.extruder_temp = extruder_temp
    lane.material = material
    return lane


def _make_afc_for_material_temps(
    default_material_temps=None,
    min_extrude_temp=170.0,
):
    """Build an afc instance wired up for _get_default_material_temps tests."""
    obj = _make_afc()

    if default_material_temps is None:
        default_material_temps = ["default: 235", "PLA:210", "PETG:235", "ABS:240", "ASA:245"]
    obj.default_material_temps = default_material_temps

    heater = MagicMock()
    heater.min_extrude_temp = min_extrude_temp
    obj.heater = heater

    return obj


class TestGetDefaultMaterialTemps:
    """Tests for afc._get_default_material_temps."""

    # ── return type ──────────────────────────────────────────────────────────

    def test_returns_tuple(self):
        """Return value is a 2-tuple."""
        obj = _make_afc_for_material_temps()
        lane = _make_lane_for_material_temps()
        result = obj._get_default_material_temps(lane)
        assert isinstance(result, tuple) and len(result) == 2

    def test_first_element_is_float(self):
        """First tuple element (temperature) is always a float."""
        obj = _make_afc_for_material_temps()
        lane = _make_lane_for_material_temps()
        temp, _ = obj._get_default_material_temps(lane)
        assert isinstance(temp, float)

    def test_second_element_is_bool(self):
        """Second tuple element (using_min_value flag) is always a bool."""
        obj = _make_afc_for_material_temps()
        lane = _make_lane_for_material_temps()
        _, using_min = obj._get_default_material_temps(lane)
        assert isinstance(using_min, bool)

    # ── default entry in list ────────────────────────────────────────────────

    def test_no_lane_data_returns_default_list_temp(self):
        """With no extruder_temp and no material, falls back to the 'default:' entry."""
        obj = _make_afc_for_material_temps(default_material_temps=["default: 235", "PLA:210"])
        lane = _make_lane_for_material_temps(extruder_temp=None, material=None)
        temp, using_min = obj._get_default_material_temps(lane)
        assert temp == 235.0

    def test_no_lane_data_sets_using_min_value_true(self):
        """using_min_value is True when falling back to the 'default:' list entry."""
        obj = _make_afc_for_material_temps(default_material_temps=["default: 235", "PLA:210"])
        lane = _make_lane_for_material_temps(extruder_temp=None, material=None)
        _, using_min = obj._get_default_material_temps(lane)
        assert using_min is True

    def test_default_entry_with_spaces_is_parsed_correctly(self):
        """Spaces around the colon in 'default: 200' are handled correctly."""
        obj = _make_afc_for_material_temps(default_material_temps=["default: 200"])
        lane = _make_lane_for_material_temps()
        temp, _ = obj._get_default_material_temps(lane)
        assert temp == 200.0

    # ── fallback to min_extrude_temp + 5 ────────────────────────────────────

    def test_missing_default_entry_falls_back_to_min_extrude_temp(self):
        """When no 'default:' entry exists in the list, heater.min_extrude_temp + 5 is used."""
        obj = _make_afc_for_material_temps(
            default_material_temps=["PLA:210", "PETG:235"],
            min_extrude_temp=170.0,
        )
        lane = _make_lane_for_material_temps(extruder_temp=None, material=None)
        temp, _ = obj._get_default_material_temps(lane)
        assert temp == 175.0  # 170 + 5

    def test_missing_default_entry_using_min_value_true(self):
        """using_min_value is True when the min_extrude_temp fallback is used."""
        obj = _make_afc_for_material_temps(
            default_material_temps=["PLA:210"],
            min_extrude_temp=170.0,
        )
        lane = _make_lane_for_material_temps(extruder_temp=None, material=None)
        _, using_min = obj._get_default_material_temps(lane)
        assert using_min is True

    def test_none_default_material_temps_falls_back_to_min_extrude_temp(self):
        """When default_material_temps is None the heater fallback is used."""
        obj = _make_afc_for_material_temps(min_extrude_temp=165.0)
        obj.default_material_temps = None  # Force None so except branch fires
        lane = _make_lane_for_material_temps(extruder_temp=None, material=None)
        temp, using_min = obj._get_default_material_temps(lane)
        assert temp == 170.0  # 165 + 5
        assert using_min is True

    def test_empty_default_material_temps_list_falls_back_to_min_extrude_temp(self):
        """An empty list also triggers the min_extrude_temp + 5 fallback."""
        obj = _make_afc_for_material_temps(default_material_temps=[], min_extrude_temp=180.0)
        lane = _make_lane_for_material_temps(extruder_temp=None, material=None)
        temp, _ = obj._get_default_material_temps(lane)
        assert temp == 185.0  # 180 + 5

    # ── extruder_temp set (non-None, non-zero) ───────────────────────────────

    def test_extruder_temp_overrides_default(self):
        """A valid extruder_temp above heater.min_extrude_temp is used directly and overrides everything else"""
        obj = _make_afc_for_material_temps(default_material_temps=["default: 235", "PLA:210"])
        lane = _make_lane_for_material_temps(extruder_temp=220.0, material=None)
        temp, _ = obj._get_default_material_temps(lane)
        assert temp == 220.0

    def test_extruder_temp_sets_using_min_value_false(self):
        """using_min_value is False when extruder_temp is provided."""
        obj = _make_afc_for_material_temps()
        lane = _make_lane_for_material_temps(extruder_temp=220.0, material=None)
        _, using_min = obj._get_default_material_temps(lane)
        assert using_min is False

    def test_extruder_temp_overrides_material_match(self):
        """extruder_temp takes priority over a matching material entry."""
        obj = _make_afc_for_material_temps(default_material_temps=["default: 235", "PLA:210"])
        lane = _make_lane_for_material_temps(extruder_temp=250.0, material="PLA")
        temp, _ = obj._get_default_material_temps(lane)
        assert temp == 250.0

    # ── extruder_temp set to zero (critical edge case) ───────────────────────

    def test_extruder_temp_zero_returns_default(self):
        """Return default temp since extruder_temp=0 is not a valid temperature."""
        obj = _make_afc_for_material_temps(default_material_temps=["default: 235", "PLA:210"])
        lane = _make_lane_for_material_temps(extruder_temp=0, material=None)
        temp, _ = obj._get_default_material_temps(lane)
        assert temp == 235.0

    def test_extruder_temp_zero_sets_using_min_value_true(self):
        """using_min_value is True when extruder_temp is exactly zero."""
        obj = _make_afc_for_material_temps()
        lane = _make_lane_for_material_temps(extruder_temp=0, material=None)
        _, using_min = obj._get_default_material_temps(lane)
        assert using_min is True

    def test_extruder_temp_zero_ignores_low_heater_minimum(self):
        """Zero remains unset even when the heater minimum is below zero."""
        obj = _make_afc_for_material_temps(
            default_material_temps=["default: 235", "PLA:210"],
            min_extrude_temp=-1.0,
        )
        lane = _make_lane_for_material_temps(extruder_temp=0, material=None)
        temp, using_min = obj._get_default_material_temps(lane)
        assert temp == 235.0
        assert using_min is True

    # ── material matching ────────────────────────────────────────────────────

    def test_exact_material_match_returns_material_temp(self):
        """Exact material name match returns the configured material temperature."""
        obj = _make_afc_for_material_temps(default_material_temps=["default: 235", "PLA:210"])
        lane = _make_lane_for_material_temps(extruder_temp=None, material="PLA")
        temp, _ = obj._get_default_material_temps(lane)
        assert temp == 210.0

    def test_material_match_sets_using_min_value_false(self):
        """using_min_value is False when a matching material entry is found."""
        obj = _make_afc_for_material_temps(default_material_temps=["default: 235", "PLA:210"])
        lane = _make_lane_for_material_temps(extruder_temp=None, material="PLA")
        _, using_min = obj._get_default_material_temps(lane)
        assert using_min is False

    def test_material_match_is_case_insensitive(self):
        """Material matching ignores case ('pla' matches 'PLA:210')."""
        obj = _make_afc_for_material_temps(default_material_temps=["default: 235", "PLA:210"])
        lane = _make_lane_for_material_temps(extruder_temp=None, material="pla")
        temp, using_min = obj._get_default_material_temps(lane)
        assert temp == 210.0
        assert using_min is False

    def test_material_substring_match(self):
        """A material key is matched as a substring (e.g. 'PLA' key matches 'PLA+' material)."""
        obj = _make_afc_for_material_temps(default_material_temps=["default: 235", "PLA:215"])
        lane = _make_lane_for_material_temps(extruder_temp=None, material="PLA+")
        temp, using_min = obj._get_default_material_temps(lane)
        assert temp == 215.0
        assert using_min is False

    def test_unmatched_material_falls_back_to_default_entry(self):
        """An unrecognised material name falls back to the 'default:' list entry."""
        obj = _make_afc_for_material_temps(default_material_temps=["default: 235", "PLA:210"])
        lane = _make_lane_for_material_temps(extruder_temp=None, material="TPU")
        temp, using_min = obj._get_default_material_temps(lane)
        assert temp == 235.0
        assert using_min is True

    def test_material_none_skips_material_lookup(self):
        """When material is None the material-matching loop is skipped."""
        obj = _make_afc_for_material_temps(default_material_temps=["default: 235", "PLA:210"])
        lane = _make_lane_for_material_temps(extruder_temp=None, material=None)
        temp, using_min = obj._get_default_material_temps(lane)
        assert temp == 235.0
        assert using_min is True

    def test_first_matching_material_wins(self):
        """When multiple entries could match the first one in the list wins."""
        obj = _make_afc_for_material_temps(
            default_material_temps=["default: 235", "PLA:210", "PLA:999"]
        )
        lane = _make_lane_for_material_temps(extruder_temp=None, material="PLA")
        temp, _ = obj._get_default_material_temps(lane)
        assert temp == 210.0

    def test_multiple_materials_each_return_correct_temp(self):
        """Each material in the list returns its own configured temperature."""
        temps_cfg = ["default: 235", "PLA:210", "PETG:230", "ABS:240"]
        obj = _make_afc_for_material_temps(default_material_temps=temps_cfg)
        for material, expected in [("PLA", 210.0), ("PETG", 230.0), ("ABS", 240.0)]:
            lane = _make_lane_for_material_temps(extruder_temp=None, material=material)
            temp, using_min = obj._get_default_material_temps(lane)
            assert temp == expected, f"Expected {expected} for {material}, got {temp}"
            assert using_min is False


# save_pos

def _tool_transform(x=0.0, y=0.0, z=0.0):
    """Move transform with a mounted tool that has the given gcode offsets."""
    tool = SimpleNamespace(gcode_x_offset=x, gcode_y_offset=y, gcode_z_offset=z)
    return SimpleNamespace(tool=tool, next_transform=None)


def _make_afc_for_save_pos():
    """Build an afc instance wired up for save_pos tests."""
    obj = _make_afc()
    obj.gcode_move = MagicMock()
    obj.gcode_move.move_transform = None
    obj.gcode_move.base_position = [-0.075907456, 0.072678123, 0.0, 2847.634679999981]
    obj.gcode_move.last_position = [165.174093123, 256.300678987, 2.94, 2882.80021999998]
    obj.gcode_move.homing_position = [0.0, 0.0, 0.0, 0.0]
    obj.gcode_move.speed = 350.0
    obj.gcode_move.speed_factor = 0.016666666666666666
    obj.gcode_move.absolute_coord = True
    obj.gcode_move.absolute_extrude = False
    obj.gcode_move.allow_absolute_extrude = False
    obj.gcode_move.get_status.return_value = {"absolute_extrude": False}
    obj.gcode_move.extrude_factor = 1.0
    obj.toolhead.get_position.return_value = [
        165.174093123, 256.300678987, 3.0715305953986847, 2882.80021999998,
    ]
    return obj


class TestSavePos:
    def test_saves_position_with_full_precision_when_not_in_toolchange_error_or_paused(self):
        """Happy path: not in a toolchange, no error, not paused, position not already
        saved -> attributes are stored at full precision, position_saved flips True."""
        obj = _make_afc_for_save_pos()
        obj.in_toolchange = False
        obj.error_state = False
        obj.function.is_paused.return_value = False
        obj.position_saved = False

        obj.save_pos()

        assert obj.position_saved is True
        assert obj.last_toolhead_position == [
            165.174093123, 256.300678987, 3.0715305953986847, 2882.80021999998,
        ]
        assert obj.base_position == [-0.075907456, 0.072678123, 0.0, 2847.634679999981]
        assert obj.last_gcode_position == [165.174093123, 256.300678987, 2.94, 2882.80021999998]
        assert obj.homing_position == [0.0, 0.0, 0.0, 0.0]
        assert obj.speed == 350.0
        assert obj.speed_factor == 0.016666666666666666
        assert obj.absolute_coord is True
        assert obj.absolute_extrude is False
        assert obj.extrude_factor == 1.0
        # 3.0715305953986847 - 2.94
        assert obj.saved_correction == pytest.approx([0.0, 0.0, 0.1315305953986847])

    def test_saved_correction_leaves_out_the_tool_offsets(self):
        obj = _make_afc_for_save_pos()
        obj.function.is_paused.return_value = False
        obj.gcode_move.move_transform = _tool_transform(0.5, -0.25, 0.1)
        obj.toolhead.get_position.return_value = [165.674093123, 256.050678987, 3.24, 0.0]

        obj.save_pos()

        # 3.24 - 2.94 - 0.1, the X and Y difference is only the tool offset
        assert obj.saved_correction == pytest.approx([0.0, 0.0, 0.2])

    def test_logged_message_has_rounded_values_not_full_precision(self):
        """The debug log message rounds the position data for readability, while the
        stored attributes (checked above) keep full precision."""
        obj = _make_afc_for_save_pos()
        obj.in_toolchange = False
        obj.error_state = False
        obj.function.is_paused.return_value = False
        obj.position_saved = False

        obj.save_pos()

        expected = (
            "Saving position [165.174093, 256.300679, 3.071531, 2882.80022]"
            " Base position: [-0.075907, 0.072678, 0.0, 2847.63468]"
            " last_gcode_position: [165.174093, 256.300679, 2.94, 2882.80022]"
            " homing_position: [0.0, 0.0, 0.0, 0.0]"
            " speed: 350.0"
            " speed_factor: 0.016667"
            " absolute_coord: True"
            " absolute_extrude: False"
            " extrude_factor: 1.0\n"
        )
        assert obj.logger.messages == [("debug", expected)]

    def test_does_not_save_when_error_state_true(self):
        """Covers the `error_state` half of the not-error/not-paused/not-saved
        condition being falsy on its own, with the other two still passing."""
        obj = _make_afc_for_save_pos()
        obj.in_toolchange = False
        obj.error_state = True
        obj.function.is_paused.return_value = False
        obj.position_saved = False

        obj.save_pos()

        assert obj.position_saved is False
        assert not hasattr(obj, "last_toolhead_position")
        obj.function.log_toolhead_pos.assert_called_once()

    def test_does_not_save_when_paused(self):
        """Covers the `is_paused()` half of the condition being falsy on its own,
        with error_state and position_saved still passing."""
        obj = _make_afc_for_save_pos()
        obj.in_toolchange = False
        obj.error_state = False
        obj.function.is_paused.return_value = True
        obj.position_saved = False

        obj.save_pos()

        assert obj.position_saved is False
        assert not hasattr(obj, "last_toolhead_position")
        obj.function.log_toolhead_pos.assert_called_once()

    def test_discards_stale_position_and_saves_current_when_pause_abandoned(self):
        """A pause cleared without going through AFC_RESUME leaves position_saved stuck
        True. The next save_pos() call must discard that stale snapshot and save the
        current position instead of leaving the abandoned one in place."""
        obj = _make_afc_for_save_pos()
        obj.in_toolchange = False
        obj.error_state = False
        obj.function.is_paused.return_value = False
        obj.position_saved = True
        obj.position_saved_for_pause = True

        obj.save_pos()

        assert obj.position_saved is True
        assert obj.position_saved_for_pause is False
        assert obj.last_toolhead_position == [
            165.174093123, 256.300678987, 3.0715305953986847, 2882.80021999998,
        ]
        expected_save_msg = (
            "Saving position [165.174093, 256.300679, 3.071531, 2882.80022]"
            " Base position: [-0.075907, 0.072678, 0.0, 2847.63468]"
            " last_gcode_position: [165.174093, 256.300679, 2.94, 2882.80022]"
            " homing_position: [0.0, 0.0, 0.0, 0.0]"
            " speed: 350.0"
            " speed_factor: 0.016667"
            " absolute_coord: True"
            " absolute_extrude: False"
            " extrude_factor: 1.0\n"
        )
        assert obj.logger.messages == [
            ("debug", "Discarding stale saved position from an abandoned pause"),
            ("debug", expected_save_msg),
        ]

    def test_keeps_position_when_not_saved_for_a_pause(self):
        """A snapshot not owned by a pause, e.g. a calibration test's pre-unload save,
        must never be discarded as abandoned; covers position_saved_for_pause
        independently of is_paused()."""
        obj = _make_afc_for_save_pos()
        obj.in_toolchange = False
        obj.error_state = False
        obj.function.is_paused.return_value = False
        obj.position_saved = True
        obj.position_saved_for_pause = False

        obj.save_pos()

        assert obj.position_saved is True
        assert not hasattr(obj, "last_toolhead_position")
        obj.function.log_toolhead_pos.assert_called_once()

    def test_keeps_stale_position_when_still_paused(self):
        """A pause snapshot is not treated as abandoned while still paused; covers
        is_paused() independently of position_saved_for_pause."""
        obj = _make_afc_for_save_pos()
        obj.in_toolchange = False
        obj.error_state = False
        obj.function.is_paused.return_value = True
        obj.position_saved = True
        obj.position_saved_for_pause = True

        obj.save_pos()

        assert obj.position_saved is True
        assert not hasattr(obj, "last_toolhead_position")
        obj.function.log_toolhead_pos.assert_called_once()

    def test_logs_not_saving_message_when_error_paused_or_already_saved(self):
        """Verifies the exact log_toolhead_pos() call made on the not-saving branch."""
        obj = _make_afc_for_save_pos()
        obj.in_toolchange = False
        obj.error_state = True
        obj.function.is_paused.return_value = False
        obj.position_saved = False

        obj.save_pos()

        expected = (
            f"Not Saving, Error State: {obj.error_state}, "
            f"Is Paused {obj.function.is_paused()}, "
            f"Position_saved {obj.position_saved}, POS: "
        )
        obj.function.log_toolhead_pos.assert_called_once_with(expected)

    def test_does_not_save_when_not_homed(self):
        """When function.is_homed(for_move=True) returns False, save_pos returns
        immediately without inspecting in_toolchange/error_state/is_paused/position_saved."""
        obj = _make_afc_for_save_pos()
        obj.in_toolchange = False
        obj.error_state = False
        obj.function.is_paused.return_value = False
        obj.function.is_homed.return_value = False
        obj.position_saved = False

        obj.save_pos()

        assert obj.position_saved is False
        assert not hasattr(obj, "last_toolhead_position")
        obj.function.is_homed.assert_called_once_with(for_move=True)
        obj.function.log_toolhead_pos.assert_called_once()

    def test_logs_not_saving_unhomed_message(self):
        """Verifies the exact log_toolhead_pos() call made on the not-homed branch."""
        obj = _make_afc_for_save_pos()
        obj.in_toolchange = False
        obj.error_state = False
        obj.function.is_paused.return_value = False
        obj.function.is_homed.return_value = False
        obj.position_saved = False

        obj.save_pos()

        expected = (
            f"Not Saving unhomed position, Error State: {obj.error_state}, "
            f"Is Paused {obj.function.is_paused()}, Position_saved {obj.position_saved}, "
            f"in toolchange: {obj.in_toolchange}, POS: "
        )
        obj.function.log_toolhead_pos.assert_called_once_with(expected)

    def test_does_not_save_when_in_toolchange(self):
        """When in_toolchange is True, the outer branch is taken regardless of
        error_state/is_paused/position_saved."""
        obj = _make_afc_for_save_pos()
        obj.in_toolchange = True
        obj.error_state = False
        obj.function.is_paused.return_value = False
        obj.position_saved = False

        obj.save_pos()

        assert obj.position_saved is False
        assert not hasattr(obj, "last_toolhead_position")
        obj.function.log_toolhead_pos.assert_called_once()

    def test_logs_not_saving_in_toolchange_message(self):
        """Verifies the exact log_toolhead_pos() call made on the in_toolchange branch."""
        obj = _make_afc_for_save_pos()
        obj.in_toolchange = True
        obj.error_state = False
        obj.function.is_paused.return_value = False
        obj.position_saved = False

        obj.save_pos()

        expected = (
            f"Not Saving In a toolchange, Error State: {obj.error_state}, "
            f"Is Paused {obj.function.is_paused()}, "
            f"Position_saved {obj.position_saved}, "
            f"in toolchange: {obj.in_toolchange}, POS: "
        )
        obj.function.log_toolhead_pos.assert_called_once_with(expected)


# restore_pos

def _with_z_offset(obj, z_offset):
    """The toolhead sits z_offset above the gcode position, as the mounted tool's offset and the
    bed mesh put it. Follows the gcode position while a test changes it."""
    obj.toolhead.get_position.side_effect = lambda: [
        10.0, 20.0, obj.gcode_move.last_position[2] + z_offset, 100.0]
    return obj


def _make_afc_for_restore_pos():
    """Build an afc instance wired up for restore_pos tests, with the "saved"
    position attributes (as save_pos would have populated them) at full precision."""
    obj = _make_afc()
    obj.gcode_move = MagicMock()
    obj.gcode_move.last_position = [10.0, 20.0, 5.0, 100.0]
    obj.gcode_move.base_position = [0.0, 0.0, 0.0, 0.0]
    obj.gcode_move.move_transform = None
    obj.toolhead.get_status.return_value = {"axis_minimum": [-5.0, -5.0, -2.0, 0.0],
                                            "axis_maximum": [350.0, 355.0, 310.0, 0.0]}
    obj.resume_speed = 0
    obj.resume_z_speed = 0
    obj.z_hop = 0.4
    obj.last_toolhead_position = [
        165.174093123, 256.300678987, 3.0715305953986847, 2882.80021999998,
    ]
    obj.base_position = [-0.075907456, 0.072678123, 0.0, 2847.634679999981]
    obj.last_gcode_position = [165.174093123, 256.300678987, 2.94, 2882.80021999998]
    obj.saved_correction = [0.0, 0.0, 0.1315305953986847]
    obj.homing_position = [0.0, 0.0, 0.0, 0.0]
    obj.speed = 350.0
    obj.speed_factor = 0.016666666666666666
    obj.absolute_coord = True
    obj.absolute_extrude = False
    obj.extrude_factor = 1.0
    obj.position_saved = True
    obj.current_state = State.IDLE
    obj.move_z_pos = MagicMock(return_value=3.34)
    return _with_z_offset(obj, 0.0)


class TestRestorePos:
    def test_logged_message_has_rounded_values_not_full_precision(self):
        """The debug log message rounds the position data for readability, while the
        gcode_move state restored below (checked separately) keeps full precision."""
        obj = _make_afc_for_restore_pos()

        obj.restore_pos(move_z_first=False)

        expected = (
            "Restoring Position [165.174093, 256.300679, 3.071531, 2882.80022]"
            " Base position: [-0.075907, 0.072678, 0.0, 2847.63468]"
            " last_gcode_position: [165.174093, 256.300679, 2.94, 2882.80022]"
            " homing_position: [0.0, 0.0, 0.0, 0.0]"
            " speed: 350.0"
            " speed_factor: 0.016667"
            " absolute_coord: True"
            " absolute_extrude: False"
            " extrude_factor: 1.0\n"
        )
        debug_msgs = [m for lvl, m in obj.logger.messages if lvl == "debug"]
        assert debug_msgs == [expected]

    def test_restores_gcode_state_at_full_precision(self):
        """Verifies gcode_move fields are restored from the saved attributes
        unrounded, proving the rounding is scoped to the log message only."""
        obj = _make_afc_for_restore_pos()

        obj.restore_pos(move_z_first=False)

        assert obj.gcode_move.base_position[:3] == [-0.075907456, 0.072678123, 0.0]
        assert obj.gcode_move.homing_position == [0.0, 0.0, 0.0, 0.0]
        assert obj.gcode_move.absolute_coord is True
        assert obj.gcode_move.absolute_extrude is False
        assert obj.gcode_move.allow_absolute_extrude is False
        assert obj.gcode_move.extrude_factor == 1.0
        assert obj.gcode_move.speed == 350.0
        assert obj.gcode_move.speed_factor == 0.016666666666666666

    def test_restores_relative_e_position_and_xyz(self):
        """Covers the e_diff/base_position[3] bookkeeping and final xyz restore,
        computed independently of restore_pos's own formula."""
        obj = _make_afc_for_restore_pos()

        obj.restore_pos(move_z_first=False)

        # e_diff = new gcode last_position[3] (100.0, untouched by xy-only restore)
        # minus saved last_gcode_position[3] (2882.80021999998)
        assert obj.gcode_move.base_position[3] == pytest.approx(64.83446000000095)
        assert obj.gcode_move.last_position[:3] == [165.174093123, 256.300678987, 2.94]

    def test_move_z_first_true_calls_move_z_pos(self):
        """Covers the move_z_first=True branch: z is moved via move_z_pos before xy."""
        obj = _make_afc_for_restore_pos()

        obj.restore_pos(move_z_first=True)

        obj.move_z_pos.assert_called_once_with(
            obj.last_gcode_position[2] + obj.z_hop, "restore_pos",
            lowest_z=obj.last_gcode_position[2]
        )
        assert obj.gcode_move.last_position[2] == 2.94

    def test_move_z_first_false_skips_move_z_pos(self):
        """Covers the move_z_first=False branch: move_z_pos is never called."""
        obj = _make_afc_for_restore_pos()

        obj.restore_pos(move_z_first=False)

        obj.move_z_pos.assert_not_called()

    def test_current_state_and_position_saved_reset_on_completion(self):
        obj = _make_afc_for_restore_pos()
        obj.current_state = State.RESTORING_POS
        obj.position_saved = True
        obj.position_saved_for_pause = True

        obj.restore_pos(move_z_first=False)

        assert obj.current_state == State.IDLE
        assert obj.position_saved is False
        assert obj.position_saved_for_pause is False

    def test_logs_resume_checkpoints_via_log_toolhead_pos(self):
        """restore_pos logs three checkpoints via function.log_toolhead_pos as it
        progresses: initial pos, after xy move, and after final z move."""
        obj = _make_afc_for_restore_pos()
        # Captured before the call since restore_pos resets position_saved at the end,
        # but the final log message is built with the value as it was at log time.
        error_state_before = obj.error_state
        is_paused_before = obj.function.is_paused()
        position_saved_before = obj.position_saved
        in_toolchange_before = obj.in_toolchange

        obj.restore_pos(move_z_first=False)

        calls = obj.function.log_toolhead_pos.call_args_list
        assert calls[0].args[0] == "Resume initial pos: "
        assert calls[1].args[0] == "Resume prev xy: "
        expected_final = (
            f"Resume final z, Error State: {error_state_before}, "
            f"Is Paused {is_paused_before}, "
            f"Position_saved {position_saved_before}, "
            f"in toolchange: {in_toolchange_before}, POS: "
        )
        assert calls[2].args[0] == expected_final

    def test_does_not_restore_when_position_not_saved(self):
        """When position_saved is False, restore_pos returns immediately without
        touching gcode_move state, moving the toolhead, or changing current_state."""
        obj = _make_afc_for_restore_pos()
        obj.position_saved = False
        obj.current_state = State.IDLE
        obj.function.is_paused.return_value = False
        last_position_before = list(obj.gcode_move.last_position)
        base_position_before = list(obj.gcode_move.base_position)

        obj.restore_pos(move_z_first=False)

        assert obj.position_saved is False
        assert obj.current_state == State.IDLE
        assert obj.gcode_move.last_position == last_position_before
        assert obj.gcode_move.base_position == base_position_before
        obj.move_z_pos.assert_not_called()
        obj.gcode_move.move_with_transform.assert_not_called()

        expected = (
            f"Not restoring position, Error State: {obj.error_state}, "
            f"Is Paused {obj.function.is_paused.return_value}, "
            f"Position_saved {obj.position_saved}, "
            f"in toolchange: {obj.in_toolchange}, POS: "
        )
        obj.function.log_toolhead_pos.assert_called_once_with(expected)
        debug_msgs = [m for lvl, m in obj.logger.messages if lvl == "debug"]
        assert debug_msgs == []

    def test_does_not_restore_when_position_not_saved_move_z_first_true(self):
        """The position_saved guard applies before the move_z_first branch is
        ever reached, regardless of which value is passed."""
        obj = _make_afc_for_restore_pos()
        obj.position_saved = False

        obj.restore_pos(move_z_first=True)

        obj.move_z_pos.assert_not_called()
        obj.gcode_move.move_with_transform.assert_not_called()

    def test_logs_not_restoring_message_when_position_not_saved(self):
        """Verifies the exact log_toolhead_pos() call made on the not-saved branch."""
        obj = _make_afc_for_restore_pos()
        obj.position_saved = False
        obj.in_toolchange = False
        obj.error_state = False
        obj.function.is_paused.return_value = False

        obj.restore_pos(move_z_first=False)

        expected = (
            f"Not restoring position, Error State: {obj.error_state}, "
            f"Is Paused {obj.function.is_paused()}, Position_saved {obj.position_saved}, "
            f"in toolchange: {obj.in_toolchange}, POS: "
        )
        obj.function.log_toolhead_pos.assert_called_once_with(expected)

    def _moves(self, obj, **kwargs):
        """Runs restore_pos and returns the X, Y and Z of each move."""
        moves = []
        obj.gcode_move.move_with_transform.side_effect = (
            lambda pos, speed: moves.append(list(pos[:3])))
        obj.restore_pos(**kwargs)
        return moves

    def test_moves_use_the_limited_position(self):
        """The z hop, the XY move and the final move all use it, the saved position is kept."""
        obj = _make_afc_for_restore_pos()
        saved = list(obj.last_gcode_position)
        obj._limited_restore_position = MagicMock(return_value=[1.0, 2.0, 3.0])

        moves = self._moves(obj, move_z_first=True)

        obj.move_z_pos.assert_called_once_with(3.0 + 0.4, "restore_pos", lowest_z=3.0)
        assert moves == [[1.0, 2.0, 3.34], [1.0, 2.0, 3.0]]
        assert obj.gcode_move.last_position[:3] == [1.0, 2.0, 3.0]
        assert obj.last_gcode_position == saved

    def test_too_high_to_travel_comes_down_without_move_z_first(self):
        obj = _make_afc_for_restore_pos()
        obj.gcode_move.last_position[2] = 308.6
        obj._limited_restore_position = MagicMock(return_value=[1.0, 2.0, 3.0])
        obj.limit_z_height = MagicMock(return_value=308.4)
        obj.move_z_pos.return_value = 308.4

        moves = self._moves(obj, move_z_first=False)

        obj.move_z_pos.assert_called_once_with(308.6, "restore_pos", lowest_z=3.0)
        assert moves == [[1.0, 2.0, 308.4], [1.0, 2.0, 3.0]]
        assert obj.gcode_move.last_position[:3] == [1.0, 2.0, 3.0]


# limit_z_height

class TestLimitZHeight:
    @pytest.mark.parametrize("z_offset, z_pos, expected", [
        (0.0, 50.0, 50.0),
        (0.0, 400.0, 309.0),        # 310 - 1
        (0.5, 400.0, 309.0),
        (1.5, 50.0, 50.0),
        (1.5, 400.0, 308.499),      # 310 - 0.001 - 1.5
        (1.9, 400.0, 308.099),      # tool +1.5 and mesh +0.4: 310 - 0.001 - 1.9
        (0.9, 400.0, 309.0),        # tool +1.5 and mesh -0.6: the 1mm margin applies
    ])
    def test_limits_to_the_z_maximum(self, z_offset, z_pos, expected):
        obj = _with_z_offset(_make_afc_for_restore_pos(), z_offset)
        assert obj.limit_z_height(z_pos) == pytest.approx(expected)
        obj.gcode_move.move_with_transform.assert_not_called()

    def test_offset_is_measured_from_the_toolhead(self):
        """Tool offsets and bed mesh both count, without reading the move transforms."""
        obj = _make_afc_for_restore_pos()
        obj.gcode_move.move_transform = _tool_transform(z=1.5)
        obj.gcode_move.last_position[2] = 308.0
        obj.toolhead.get_position.side_effect = None
        obj.toolhead.get_position.return_value = [10.0, 20.0, 309.9, 100.0]
        # 310 - 0.001 - (309.9 - 308.0)
        assert obj.limit_z_height(400.0) == pytest.approx(308.099)

    @pytest.mark.parametrize("z_offset, mesh_range, expected", [
        (1.35, (-0.15, 0.3), 308.199),  # mesh is highest elsewhere: 310 - 0.001 - (1.5 + 0.3)
        (1.8, (-0.15, 0.1), 308.199),   # more is added here than the mesh does at most
        (1.35, None, 308.649),          # no mesh loaded: 310 - 0.001 - 1.35
    ])
    def test_highest_mesh_point_counts(self, z_offset, mesh_range, expected):
        obj = _with_z_offset(_make_afc_for_restore_pos(), z_offset)
        obj.gcode_move.move_transform = _tool_transform(z=1.5)
        mesh = None
        if mesh_range is not None:
            mesh = MagicMock()
            mesh.get_z_range.return_value = mesh_range
        obj.printer._objects["bed_mesh"] = MagicMock(get_mesh=MagicMock(return_value=mesh))
        assert obj.limit_z_height(400.0) == pytest.approx(expected)


# move_z_pos

class TestMoveZPos:
    def _afc(self, z_offset=0.0):
        obj = _with_z_offset(_make_afc_for_restore_pos(), z_offset)
        del obj.move_z_pos
        obj.resume_z_speed = 30
        return obj

    def _assert_moved(self, obj, z):
        obj.gcode_move.move_with_transform.assert_called_once_with(
            [10.0, 20.0, pytest.approx(z), 100.0], 30)
        assert obj.gcode_move.last_position[2] == pytest.approx(z)
        obj.function.log_toolhead_pos.assert_called_once_with("move_z_pos(lift): ")

    def test_position_in_range_is_unchanged(self):
        obj = self._afc(1.5)
        assert obj.move_z_pos(50.0, "lift") == 50.0
        self._assert_moved(obj, 50.0)
        obj.toolhead.wait_moves.assert_not_called()

    def test_stays_1mm_below_the_maximum_without_a_tool(self):
        obj = self._afc()
        assert obj.move_z_pos(400.0, "lift") == 309.0
        self._assert_moved(obj, 309.0)

    def test_small_tool_offset_does_not_lower_the_lift(self):
        obj = self._afc(0.5)
        assert obj.move_z_pos(400.0, "lift") == 309.0
        self._assert_moved(obj, 309.0)

    def test_tool_offset_above_1mm_lowers_the_lift(self):
        obj = self._afc(1.5)
        # 310 - 0.001 - 1.5
        assert obj.move_z_pos(313.2, "lift") == pytest.approx(308.499)
        self._assert_moved(obj, 308.499)

    def test_positive_mesh_keeps_the_lift_in_range(self):
        """Tool +1.5 and mesh +0.4 near the top. Limiting with the tool offset alone would put
        the toolhead at 310.399, past the 310 maximum."""
        obj = self._afc(1.9)
        obj.gcode_move.last_position[2] = 308.0
        assert obj.move_z_pos(308.4, "lift") == pytest.approx(308.099)
        self._assert_moved(obj, 308.099)
        assert 308.099 + 1.9 <= 310.0

    def test_wait_moves(self):
        obj = self._afc()
        obj.move_z_pos(50.0, "lift", wait_moves=True)
        self._assert_moved(obj, 50.0)
        obj.toolhead.wait_moves.assert_called_once_with()

    def test_limited_lift_never_lowers_the_toolhead(self):
        """At the z maximum the limit is below the current height, so the toolhead stays."""
        obj = self._afc(1.0)
        obj.gcode_move.last_position[2] = 309.0
        # Toolhead at 310, limited to 310 - 0.001 - 1.0 = 308.999, below the current 309.0
        assert obj.move_z_pos(309.0 + 0.4, "lift") == pytest.approx(309.0)
        self._assert_moved(obj, 309.0)

    def test_lift_target_below_the_toolhead_keeps_the_height(self):
        """A target below the current height is not limited, and still does not lower Z."""
        obj = self._afc()
        assert obj.move_z_pos(3.0, "lift") == 5.0
        self._assert_moved(obj, 5.0)

    def test_lowest_z_allows_lowering(self):
        obj = self._afc()
        assert obj.move_z_pos(3.0, "lift", lowest_z=2.0) == 3.0
        self._assert_moved(obj, 3.0)

    def test_limited_height_stays_above_lowest_z(self):
        obj = self._afc(1.5)
        # Limited to 310 - 0.001 - 1.5 = 308.499, below lowest_z
        assert obj.move_z_pos(309.0, "lift", lowest_z=308.6) == 308.6
        self._assert_moved(obj, 308.6)


# _limited_restore_position

class TestLimitedRestorePosition:
    def _afc(self, gcode, toolhead, correction=(0.0, 0.0, 0.0), transform=None):
        obj = _make_afc_for_restore_pos()
        obj.last_gcode_position = [*gcode, 0.0]
        obj.last_toolhead_position = [*toolhead, 0.0]
        obj.saved_correction = list(correction)
        obj.gcode_move.move_transform = transform
        return obj

    def test_position_out_of_range_for_the_new_tool_is_limited(self):
        """Saved at the Y maximum of 355 with a tool offset of -0.53, restored with a tool whose
        offset is -0.07, which would put the toolhead at 355.46."""
        obj = self._afc((340.31875, 355.53, 282.0), (340.01875, 355.0, 282.1125),
                        transform=_tool_transform(0.02, -0.07, 0.0838))
        assert obj._limited_restore_position() == [340.31875, pytest.approx(355.069), 282.0]
        assert obj.logger.messages == [
            ("info", "Restoring Y to 355.069 instead of 355.530, which is out of range for the "
                     "mounted tool")]

    def test_z_above_the_maximum_for_the_new_tool_is_limited(self):
        obj = self._afc((100.0, 100.0, 309.9), (100.0, 100.0, 309.9),
                        transform=_tool_transform(z=0.5))
        # 310 - 0.001 - 0.5
        assert obj._limited_restore_position() == [100.0, 100.0, pytest.approx(309.499)]
        assert obj.logger.messages == [
            ("info", "Restoring Z to 309.499 instead of 309.900, which is out of range for the "
                     "mounted tool")]

    def test_bed_mesh_where_the_toolhead_is_now_does_not_count(self):
        """Saved on a first layer where the mesh adds nothing, the toolhead is now at a spot
        where it lowers Z by 0.15."""
        obj = self._afc((100.0, 100.0, 0.1), (100.0, 100.0, 0.1))
        obj.toolhead.get_status.return_value["axis_minimum"] = [0.0, 0.0, 0.0, 0.0]
        obj.toolhead.get_position.return_value = [10.0, 20.0, 4.85, 0.0]
        assert obj._limited_restore_position() == [100.0, 100.0, 0.1]
        assert obj.logger.messages == []

    def test_bed_mesh_where_the_position_was_saved_counts(self):
        obj = self._afc((100.0, 100.0, 309.5), (100.0, 100.0, 309.9), (0.0, 0.0, 0.4),
                        _tool_transform(z=0.2))
        # 310 - 0.001 - 0.4 - 0.2
        assert obj._limited_restore_position()[2] == pytest.approx(309.399)

    def test_position_of_a_second_carriage_is_unchanged(self):
        """The reported X maximum of 350 is the one of the first carriage."""
        obj = self._afc((380.0, 100.0, 5.0), (380.0, 100.0, 5.0))
        assert obj._limited_restore_position() == [380.0, 100.0, 5.0]
        assert obj.logger.messages == []

    def test_unchanged_tool_at_the_edge_restores_the_exact_position(self):
        obj = self._afc((340.31875, 355.53, 309.8875), (340.01875, 355.0, 310.0),
                        transform=_tool_transform(-0.3, -0.53, 0.1125))
        assert obj._limited_restore_position() == [340.31875, 355.53, 309.8875]
        assert obj.logger.messages == []


# _reset_file_callback

class TestResetFileCallback:
    def _make(self):
        obj = _make_afc()
        obj.error = MagicMock()
        obj.run_script = MagicMock()
        obj.print_data_metadata = None
        obj.save_vars = MagicMock()
        obj.in_print_timer = None
        obj.reactor = MagicMock()
        return obj

    def test_registers_a_new_timer(self):
        obj = self._make()
        new_timer = MagicMock()
        obj.reactor.register_timer.return_value = new_timer
        obj._reset_file_callback()
        obj.reactor.unregister_timer.assert_not_called()
        assert obj.in_print_timer is new_timer

    def test_clears_the_tail_of_every_lane(self):
        obj = self._make()
        obj.lanes = {"lane1": MagicMock(), "lane2": MagicMock()}
        obj._reset_file_callback()
        for lane in obj.lanes.values():
            lane.reset_tail_for_print.assert_called_once_with()

    def test_resets_error_and_pause_state(self):
        obj = self._make()
        obj._reset_file_callback()
        obj.error.reset_failure.assert_called_once()
        obj.run_script.assert_called_once_with('CLEAR_PAUSE', gcmd="sub_command")

    def test_resets_toolchange_counters(self):
        obj = self._make()
        obj.number_of_toolchanges = 5
        obj.current_toolchange = 3
        obj.print_tool_temperatures = [200]
        obj._reset_file_callback()
        assert obj.number_of_toolchanges == 0
        assert obj.current_toolchange == -1
        assert obj.print_tool_temperatures == []

    def test_resets_print_data_metadata_when_present(self):
        obj = self._make()
        obj.print_data_metadata = MagicMock()
        obj._reset_file_callback()
        obj.print_data_metadata.reset.assert_called_once()

    def test_skips_print_data_metadata_reset_when_none(self):
        obj = self._make()
        obj.print_data_metadata = None
        obj._reset_file_callback()

    def test_saves_vars(self):
        obj = self._make()
        obj._reset_file_callback()
        obj.save_vars.assert_called_once()


# in_print_reactor_timer: moonraker None guard

class TestInPrintReactorTimer:
    """
    Tests for in_print_reactor_timer guarding against an uninitialized
    moonraker object. If PREP has not been run, self.moonraker is None and
    calling methods on it would raise AttributeError and crash klipper.
    """

    def _make(self):
        obj = _make_afc()
        obj.in_print_timer = MagicMock()
        obj.spool = MagicMock()
        return obj

    def _make_real(self):
        """Built through the real `afc.__init__` with mocked dependencies, for the
        resync tests, which also assert state and log output and so need a logger
        that tracks messages instead of a bare mock."""
        from tests.conftest import MockConfig, MockLogger, MockPrinter
        config = MockConfig(name="AFC", printer=MockPrinter())
        obj = afc(config)
        obj.logger = MockLogger()
        obj.in_print_timer = MagicMock()
        obj.spool = MagicMock()
        return obj

    def test_skips_moonraker_call_when_moonraker_is_none(self):
        """When in_print is True but moonraker is None, do not deref moonraker."""
        obj = self._make()
        obj.moonraker = None
        obj.function.in_print.return_value = (True, "test.gcode")
        # Must not raise AttributeError on NoneType.
        result = obj.in_print_reactor_timer(0.0)
        assert result == obj.reactor.NEVER

    def test_calls_moonraker_when_in_print_and_moonraker_set(self):
        """Happy path: print_data_metadata is queried (async) when both
        in_print and moonraker are set; applying the result is deferred to
        the on_fetched callback, simulated here firing immediately."""
        obj = self._make()
        obj.moonraker = MagicMock()
        obj.print_data_metadata = MagicMock()
        obj.print_data_metadata.tool_change_count = 7
        obj.print_data_metadata.tool_temperatures = [210]
        obj.print_data_metadata.query_filename.side_effect = (
            lambda value, on_fetched=None: on_fetched() if on_fetched else None
        )
        obj.function.in_print.return_value = (True, "test.gcode")
        obj.function.get_current_lane_obj.return_value = None
        obj.in_print_reactor_timer(0.0)
        obj.print_data_metadata.query_filename.assert_called_once_with(
            "test.gcode", on_fetched=obj._finish_print_start)
        assert obj.number_of_toolchanges == 7
        assert obj.print_tool_temperatures == [210]
        assert obj.current_toolchange == -1

    def test_toolchange_count_not_applied_until_on_fetched_fires(self):
        """The metadata fetch is async: number_of_toolchanges must stay at
        its reset-to-0 value until the on_fetched callback actually runs, not
        just because query_filename() was called."""
        obj = self._make()
        obj.moonraker = MagicMock()
        obj.print_data_metadata = MagicMock()
        obj.print_data_metadata.tool_change_count = 7
        captured = {}
        obj.print_data_metadata.query_filename.side_effect = (
            lambda value, on_fetched=None: captured.setdefault("on_fetched", on_fetched)
        )
        obj.function.in_print.return_value = (True, "test.gcode")
        obj.function.get_current_lane_obj.return_value = None

        obj.in_print_reactor_timer(0.0)
        assert obj.number_of_toolchanges == 0
        assert obj.current_toolchange != -1

        captured["on_fetched"]()
        assert obj.number_of_toolchanges == 7
        assert obj.current_toolchange == -1

    def test_does_not_call_moonraker_when_not_in_print(self):
        """When not in a print, print_data_metadata should not be queried."""
        obj = self._make()
        obj.moonraker = MagicMock()
        obj.print_data_metadata = MagicMock()
        obj.function.in_print.return_value = (False, None)
        obj.in_print_reactor_timer(0.0)
        assert not obj.print_data_metadata.method_calls
        assert obj.number_of_toolchanges == 0

    def test_resyncs_extruder_map_table_when_in_print(self):
        """GH #824: once the printer reports it's actually printing, AFC's mapping must be
        resynced from snapmaker's print_task_config. This runs here, after the timer's delay,
        rather than off a print-start event, so the printer has had time to finish updating its
        own state first."""
        obj = self._make_real()
        obj.moonraker = None
        obj.function.in_print.return_value = (True, "test.gcode")
        obj.function.get_current_lane_obj.return_value = None
        obj.in_print_reactor_timer(0.0)
        obj.spool.resync_afc_mapping_from_extruder_map_table.assert_called_once_with(
            gcmd="force_acquire")
        assert obj.number_of_toolchanges == 0
        assert obj.current_toolchange == -1
        assert obj.logger.messages == [
            ("debug", "In print: True, Filename: test.gcode"),
            ("info", "Total number of toolchanges set to 0"),
        ]

    def test_does_not_resync_extruder_map_table_when_not_in_print(self):
        obj = self._make_real()
        obj.moonraker = None
        obj.function.in_print.return_value = (False, None)
        obj.in_print_reactor_timer(0.0)
        obj.spool.resync_afc_mapping_from_extruder_map_table.assert_not_called()
        assert obj.logger.messages == [("debug", "In print: False, Filename: None")]

    def test_finish_print_start_skips_buffer_update_when_lane_has_no_buffer(self):
        """Covers current_lane truthy but buffer_obj falsy in _finish_print_start."""
        obj = self._make()
        obj.moonraker = None
        current_lane = MagicMock()
        current_lane.buffer_obj = None
        obj.function.get_current_lane_obj.return_value = current_lane
        obj.function.in_print.return_value = (True, "test.gcode")

        # Would raise AttributeError from None.update_filament_error_pos() if
        # the buffer_obj-is-None guard were missing
        obj.in_print_reactor_timer(0.0)
        assert obj.current_toolchange == -1

    def test_skips_metadata_lookup_when_print_data_metadata_is_none(self):
        """Covers the `self.print_data_metadata` half of
        `if self.moonraker is not None and self.print_data_metadata` being
        falsy while `self.moonraker` alone is truthy."""
        obj = self._make()
        obj.moonraker = MagicMock()
        obj.print_data_metadata = None
        obj.function.in_print.return_value = (True, "test.gcode")
        obj.function.get_current_lane_obj.return_value = None
        result = obj.in_print_reactor_timer(0.0)
        assert obj.number_of_toolchanges == 0
        assert obj.current_toolchange == -1
        assert result == obj.reactor.NEVER


# cmd_LANE_MOVE

def _make_afc_for_lane_move(is_printing=False):
    """Build an afc instance wired up for cmd_LANE_MOVE tests."""

    obj = _make_afc()
    obj.function.is_printing.return_value = is_printing
    obj.error = MagicMock()

    lane = MagicMock()
    lane.unit_obj = MagicMock()
    obj.lanes["lane1"] = lane

    return obj, lane


def _make_gcmd(lane="lane1", distance=10.0, force=0):
    return _build_gcmd({"LANE": lane, "DISTANCE": distance, "FORCE": force})


class TestCmdLaneMove:
    # ── printing guard ────────────────────────────────────────────────────────

    def test_blocks_when_printing_and_no_force(self):
        """Move is rejected while printing when FORCE is not 1."""
        obj, lane = _make_afc_for_lane_move(is_printing=True)
        gcmd = _make_gcmd(force=0)
        obj.cmd_LANE_MOVE(gcmd)
        obj.error.AFC_error.assert_called_once()
        lane.move_advanced.assert_not_called()

    def test_allows_when_printing_and_force_is_1(self):
        """FORCE=1 bypasses the is_printing guard."""
        obj, lane = _make_afc_for_lane_move(is_printing=True)
        gcmd = _make_gcmd(force=1)
        obj.cmd_LANE_MOVE(gcmd)
        obj.error.AFC_error.assert_not_called()
        lane.move_advanced.assert_called_once()

    def test_force_2_does_not_bypass_guard(self):
        """FORCE=2 is not equal to 1, so the guard still fires."""
        obj, lane = _make_afc_for_lane_move(is_printing=True)
        gcmd = _make_gcmd(force=2)
        obj.cmd_LANE_MOVE(gcmd)
        obj.error.AFC_error.assert_called_once()
        lane.move_advanced.assert_not_called()

    def test_force_0_does_not_bypass_guard(self):
        """FORCE=0 (default) does not bypass the guard."""
        obj, lane = _make_afc_for_lane_move(is_printing=True)
        gcmd = _make_gcmd(force=0)
        obj.cmd_LANE_MOVE(gcmd)
        obj.error.AFC_error.assert_called_once()
        lane.move_advanced.assert_not_called()

    def test_no_guard_when_not_printing(self):
        """Guard is not triggered when the printer is idle, regardless of FORCE."""
        obj, lane = _make_afc_for_lane_move(is_printing=False)
        gcmd = _make_gcmd(force=0)
        obj.cmd_LANE_MOVE(gcmd)
        obj.error.AFC_error.assert_not_called()
        lane.move_advanced.assert_called_once()

    # ── zero distance guard ───────────────────────────────────────────────────

    def test_blocks_zero_distance(self):
        """A distance of zero is always rejected."""
        obj, lane = _make_afc_for_lane_move(is_printing=False)
        gcmd = _make_gcmd(distance=0.0)
        obj.cmd_LANE_MOVE(gcmd)
        obj.error.AFC_error.assert_called_once()
        lane.move_advanced.assert_not_called()

    # ── unknown lane guard ────────────────────────────────────────────────────

    def test_blocks_unknown_lane(self):
        """An unknown lane name is logged and the move is skipped."""
        obj, lane = _make_afc_for_lane_move(is_printing=False)
        gcmd = _make_gcmd(lane="unknown_lane")
        obj.cmd_LANE_MOVE(gcmd)
        lane.move_advanced.assert_not_called()

    # ── normal move ───────────────────────────────────────────────────────────

    def test_move_advanced_called_with_distance(self):
        """move_advanced is called with the requested distance."""
        from extras.AFC_lane import SpeedMode, AssistActive
        obj, lane = _make_afc_for_lane_move(is_printing=False)
        gcmd = _make_gcmd(distance=50.0)
        obj.cmd_LANE_MOVE(gcmd)
        args = lane.move_advanced.call_args.args
        assert args[0] == 50.0

    def test_short_speed_mode_for_small_distance(self):
        """Distances under 200 use SHORT speed mode."""
        from extras.AFC_lane import SpeedMode, AssistActive
        obj, lane = _make_afc_for_lane_move(is_printing=False)
        gcmd = _make_gcmd(distance=100.0)
        obj.cmd_LANE_MOVE(gcmd)
        args = lane.move_advanced.call_args.args
        assert args[1] == SpeedMode.SHORT

    def test_long_speed_mode_for_large_distance(self):
        """Distances of 200 or more use LONG speed mode."""
        from extras.AFC_lane import SpeedMode, AssistActive
        obj, lane = _make_afc_for_lane_move(is_printing=False)
        gcmd = _make_gcmd(distance=200.0)
        obj.cmd_LANE_MOVE(gcmd)
        args = lane.move_advanced.call_args.args
        assert args[1] == SpeedMode.LONG

class TestCheckForSnapmakerSignature:
    def test_check_snapmaker_printer_property_false(self):
        obj = _make_afc()
        obj.printer = Printer
        assert not obj.snapmaker_printer
    
    def test_check_snapmaker_printer_property_true(self, monkeypatch):
        obj = _make_afc()
        obj.printer = Printer
        monkeypatch.setattr(Printer, "get_snapmaker_config_dir", True, raising=False)
        assert obj.snapmaker_printer

class TestUnitOrdering:
    def _make_unit(self, name, afc):
        unit = MagicMock()
        unit.name = name
        unit.lanes = {}


        afc.units.update({name: unit})
        return unit
        
    def add_lane_to_unit(self, unit, lane_name, extruder_name="extruder"):
        lane = MagicMock()
        lane.name = lane_name
        lane.extruder_obj.th_extruder_name = lane.extruder_obj.name = extruder_name
        unit.lanes.update({lane_name: lane})
        
    def test_unit_lane_ordering(self):
        obj = _make_afc()
        claymore_unit = self._make_unit("HTLF_Claymore_1", obj)
        self.add_lane_to_unit(claymore_unit, "lane11", "extruder")
        self.add_lane_to_unit(claymore_unit, "lane12", "extruder")
        self.add_lane_to_unit(claymore_unit, "lane13", "extruder")
        self.add_lane_to_unit(claymore_unit, "lane14", "extruder")

        emu_unit = self._make_unit("EMU_1", obj)
        self.add_lane_to_unit(emu_unit, "lane9", "extruder3")
        self.add_lane_to_unit(emu_unit, "lane10", "extruder3")
        
        tools_unit = self._make_unit("Tools", obj)
        self.add_lane_to_unit(tools_unit, "extruder1", "extruder1")
        self.add_lane_to_unit(tools_unit, "extruder2", "extruder2")

        bt_unit = self._make_unit("Turtle_1", obj)
        self.add_lane_to_unit(bt_unit, "lane4", "extruder")
        self.add_lane_to_unit(bt_unit, "lane2", "extruder")
        self.add_lane_to_unit(bt_unit, "lane1", "extruder")
        self.add_lane_to_unit(bt_unit, "lane3", "extruder")

        vivid_unit = self._make_unit("Vivid_1", obj)
        self.add_lane_to_unit(vivid_unit, "lane8", "extruder3")
        self.add_lane_to_unit(vivid_unit, "lane5", "extruder3")
        self.add_lane_to_unit(vivid_unit, "lane7", "extruder3")
        self.add_lane_to_unit(vivid_unit, "lane6", "extruder3")


        obj.handle_ready()

        key_order = list(obj.units.keys())

        assert key_order == ["Turtle_1", "Vivid_1", "EMU_1", "HTLF_Claymore_1", "Tools"], key_order

    def test_inf_unit_lane_ordering(self):
        obj = _make_afc()
        claymore_unit = self._make_unit("HTLF_Claymore_1", obj)
        self.add_lane_to_unit(claymore_unit, "lane11", "extruder")
        self.add_lane_to_unit(claymore_unit, "lane12", "extruder")
        self.add_lane_to_unit(claymore_unit, "lane13", "extruder")
        self.add_lane_to_unit(claymore_unit, "lane14", "extruder")

        emu_unit = self._make_unit("EMU_1", obj)
        
        tools_unit = self._make_unit("Tools", obj)
        self.add_lane_to_unit(tools_unit, "extruder1", "extruder1")
        self.add_lane_to_unit(tools_unit, "extruder2", "extruder2")

        bt_unit = self._make_unit("Turtle_1", obj)
        self.add_lane_to_unit(bt_unit, "lane4", "extruder")
        self.add_lane_to_unit(bt_unit, "lane2", "extruder")
        self.add_lane_to_unit(bt_unit, "lane1", "extruder")
        self.add_lane_to_unit(bt_unit, "lane3", "extruder")

        vivid_unit = self._make_unit("Vivid_1", obj)
        self.add_lane_to_unit(vivid_unit, "lane8", "extruder3")
        self.add_lane_to_unit(vivid_unit, "lane5", "extruder3")
        self.add_lane_to_unit(vivid_unit, "lane7", "extruder3")
        self.add_lane_to_unit(vivid_unit, "lane6", "extruder3")

        obj.handle_ready()

        key_order = list(obj.units.keys())

        assert key_order == ["Turtle_1", "Vivid_1", "HTLF_Claymore_1", "Tools", "EMU_1"], key_order

class TestDoPoopKickWipe:
    def test_poop_no_purge(self):
        gcmd = MagicMock()
        afc = _make_afc()
        lane = _make_afc_lane()
        lane.extruder_obj.name = "e0"
        lane.need_purge = True

        afc.poop = True
        afc.poop_cmd = "AFC_POOP"

        afc.do_poop_kick_wipe( lane, lane.extruder_obj, gcmd=gcmd)

        afc.gcode.run_script_from_command.assert_called_once_with("AFC_POOP EXTRUDER=e0")
        afc.afcDeltaTime.log_with_time.assert_called_once_with("TOOL_LOAD: After poop")
        afc.function.log_toolhead_pos.assert_called_once()

        afc.toolhead.wait_moves.assert_called_once()
        assert not lane.need_purge
    
    def test_poop_purge_length(self):
        gcmd = MagicMock()
        afc = _make_afc()
        lane = _make_afc_lane()
        lane.extruder_obj.name = "e0"
        lane.need_purge = True

        afc.poop = True
        afc.poop_cmd = "AFC_POOP"

        afc.do_poop_kick_wipe( lane, lane.extruder_obj, purge_length=100, gcmd=gcmd)

        afc.gcode.run_script_from_command.assert_called_once_with("AFC_POOP PURGE_LENGTH=100 EXTRUDER=e0")
        afc.afcDeltaTime.log_with_time.assert_called_once_with("TOOL_LOAD: After poop")
        afc.function.log_toolhead_pos.assert_called_once()

        afc.toolhead.wait_moves.assert_called_once()

        assert not lane.need_purge
    
    def test_poop_wipe(self):
        gcmd = MagicMock()
        afc = _make_afc()
        lane = _make_afc_lane()
        lane.extruder_obj.name = "e0"
        lane.need_purge = True

        afc.poop = True
        afc.poop_cmd = "AFC_POOP"

        afc.wipe = True
        afc.wipe_cmd = "AFC_BRUSH"

        afc.do_poop_kick_wipe( lane, lane.extruder_obj, purge_length=100, gcmd=gcmd)

        gcode_calls = [
            call("AFC_POOP PURGE_LENGTH=100 EXTRUDER=e0"),
            call("AFC_BRUSH EXTRUDER=e0"),
            call("AFC_BRUSH EXTRUDER=e0")
        ]

        log_with_time_calls = [
            call("TOOL_LOAD: After poop"),
            call("TOOL_LOAD: After first wipe"),
            call("TOOL_LOAD: After second wipe")
        ]
        assert afc.gcode.run_script_from_command.call_args_list == gcode_calls
        assert afc.afcDeltaTime.log_with_time.call_args_list == log_with_time_calls
        assert afc.function.log_toolhead_pos.call_count == 3

    def test_poop_kick_wipe(self):
        gcmd = MagicMock()
        afc = _make_afc()
        lane = _make_afc_lane()
        lane.extruder_obj.name = "e0"
        lane.need_purge = True

        afc.poop = True
        afc.poop_cmd = "AFC_POOP"

        afc.wipe = True
        afc.wipe_cmd = "AFC_BRUSH"

        afc.kick = True
        afc.kick_cmd = "AFC_KICK"

        afc.do_poop_kick_wipe( lane, lane.extruder_obj, purge_length=100, gcmd=gcmd)

        gcode_calls = [
            call("AFC_POOP PURGE_LENGTH=100 EXTRUDER=e0"),
            call("AFC_BRUSH EXTRUDER=e0"),
            call("AFC_KICK EXTRUDER=e0"),
            call("AFC_BRUSH EXTRUDER=e0")
        ]

        log_with_time_calls = [
            call("TOOL_LOAD: After poop"),
            call("TOOL_LOAD: After first wipe"),
            call("TOOL_LOAD: After kick"),
            call("TOOL_LOAD: After second wipe")
        ]
        assert afc.gcode.run_script_from_command.call_args_list == gcode_calls
        assert afc.afcDeltaTime.log_with_time.call_args_list == log_with_time_calls
        
        assert afc.function.log_toolhead_pos.call_count == 4

    def test_kick_wipe(self):
        gcmd = MagicMock()
        afc = _make_afc()
        lane = _make_afc_lane()
        lane.extruder_obj.name = "e0"
        lane.need_purge = True

        afc.wipe = True
        afc.wipe_cmd = "AFC_BRUSH"

        afc.kick = True
        afc.kick_cmd = "AFC_KICK"

        afc.do_poop_kick_wipe( lane, lane.extruder_obj, purge_length=100, gcmd=gcmd)

        gcode_calls = [
            call("AFC_KICK EXTRUDER=e0"),
            call("AFC_BRUSH EXTRUDER=e0")
        ]

        log_with_time_calls = [
            call("TOOL_LOAD: After kick"),
            call("TOOL_LOAD: After second wipe")
        ]
        assert afc.gcode.run_script_from_command.call_args_list == gcode_calls
        assert afc.afcDeltaTime.log_with_time.call_args_list == log_with_time_calls
        
        assert afc.function.log_toolhead_pos.call_count == 2
        assert not lane.need_purge



class TestLoadSequenceDefaultPathSuccess:
    """Covers the default (no unit_load_lane hook) hub/toolhead move path in
    load_sequence all the way to its finalize step, distinct from
    test_no_unit_load_lane_hook_falls_through_to_default_path which returns
    early via a homing-error branch and never reaches finalization."""

    def _make(self):
        afc = _make_afc()
        afc._check_extruder_temp = MagicMock(return_value=False)
        afc.save_vars = MagicMock()
        afc.homing_enabled = True
        afc.gcode_move = MagicMock()
        afc.gcode_move.last_position = [0.0, 0.0, 0.0, 0.0]
        lane = _make_afc_lane()
        lane.custom_load_cmd = None
        lane.unit_obj = MagicMock(spec=["load_then_home", "lane_tool_loaded_gears", "lane_tool_loaded"])
        lane.hub_obj = None
        lane.loaded_to_hub = False
        lane.is_direct_hub = MagicMock(return_value=True)
        lane.unit_obj.load_then_home.return_value = (None, None, AFCMoveWarning.NONE)
        lane.get_toolhead_pre_sensor_state = MagicMock(return_value=True)
        lane.sync_to_extruder = MagicMock()
        lane.spool_id = None
        lane.enable_buffer = MagicMock()
        hub = MagicMock()
        extruder = MagicMock()
        extruder.tool_end = False  # skip the post-load tool_end-sensor retry loop
        return afc, lane, hub, extruder

    def test_sync_to_extruder_called(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        afc.load_sequence(lane, hub, extruder, gcmd=gcmd)
        lane.sync_to_extruder.assert_called_once_with(gcmd=gcmd)

    def test_status_set_to_tool_loaded(self):
        """status passes through TOOL_LOADED right after sync_to_extruder,
        then set_tool_loaded() (called later in the same sequence) advances
        it to TOOLED -- asserting the final state here."""
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        afc.load_sequence(lane, hub, extruder, gcmd=gcmd)
        assert lane.status == AFCLaneState.TOOLED

    def test_lane_tool_loaded_gears_called(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        afc.load_sequence(lane, hub, extruder, gcmd=gcmd)
        assert not hasattr(lane.unit_obj, "unit_load_lane")
        lane.unit_obj.lane_tool_loaded_gears.assert_called_once_with(lane, gcmd=gcmd)

    def test_tool_end_configured_delegates_to_load_to_tool_end(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        extruder.tool_end = "PA2"
        afc.move_e_pos = MagicMock()
        afc.load_to_tool_end = MagicMock(return_value=True)

        result = afc.load_sequence(lane, hub, extruder, gcmd=gcmd)

        assert result is True
        afc.load_to_tool_end.assert_called_once_with(lane, extruder, 0, gcmd=gcmd)
        afc.move_e_pos.assert_called_once_with(extruder.tool_stn, extruder.tool_load_speed,
                                               "tool stn")

    def test_tool_end_failure_stops_before_tool_stn_move(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        extruder.tool_end = "PA2"
        afc.move_e_pos = MagicMock()
        afc.load_to_tool_end = MagicMock(return_value=False)

        result = afc.load_sequence(lane, hub, extruder, gcmd=gcmd)

        assert result is False
        afc.move_e_pos.assert_not_called()
        # set_tool_loaded() would advance this to TOOLED
        assert lane.status == AFCLaneState.TOOL_LOADED

    def test_load_to_gears_skips_load_to_tool_end(self):
        # Calibration loads to the gears and runs the tool_end stage itself
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        extruder.tool_end = "PA2"
        afc.move_e_pos = MagicMock()
        afc.load_to_tool_end = MagicMock(return_value=True)

        result = afc.load_sequence(lane, hub, extruder, load_to_gears=True, gcmd=gcmd)

        assert result is True
        afc.load_to_tool_end.assert_not_called()
        afc.move_e_pos.assert_not_called()

    def test_tool_end_not_configured_skips_load_to_tool_end(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        afc.move_e_pos = MagicMock()
        afc.load_to_tool_end = MagicMock(return_value=True)

        afc.load_sequence(lane, hub, extruder, gcmd=gcmd)

        afc.load_to_tool_end.assert_not_called()
        afc.move_e_pos.assert_called_once_with(extruder.tool_stn, extruder.tool_load_speed,
                                               "tool stn")


class TestAFCRunoutTailConfig:
    """`[AFC]` runout tail options, the global defaults that each unit can override."""

    @staticmethod
    def _make(values):
        from tests.conftest import MockConfig, MockPrinter
        return afc(MockConfig(name="AFC", printer=MockPrinter(), values=values))

    def test_finish_tail_on_runout_defaults_to_false(self):
        assert self._make({}).finish_tail_on_runout is False

    def test_finish_tail_on_runout_can_be_enabled(self):
        assert self._make({"finish_tail_on_runout": "True"}).finish_tail_on_runout is True

    def test_tail_size_defaults_to_zero(self):
        assert self._make({}).tail_size == 0.0

    def test_tail_size_is_read_in_mm(self):
        assert self._make({"tail_size": "350"}).tail_size == 350.0

    def test_purge_tail_defaults_to_true(self):
        assert self._make({}).purge_tail is True

    def test_purge_tail_can_be_turned_off(self):
        assert self._make({"purge_tail": "False"}).purge_tail is False


class TestLoadToToolEnd:
    """Short extruder moves until the post extruder gear sensor (`tool_end`) triggers."""

    def _make(self, triggers_after=None):
        """
        Build an afc with a lane and extruder whose `tool_end` triggers after N moves.

        :param triggers_after: number of moves before `tool_end` triggers, None for never
        :return tuple: afc, lane and extruder
        """
        from tests.conftest import MockConfig, MockLogger, MockPrinter
        afc_obj = afc(MockConfig(name="AFC", printer=MockPrinter()))
        afc_obj.logger = MockLogger()
        afc_obj.afcDeltaTime = MagicMock()
        lane = MagicMock()
        lane.name = "lane1"
        lane.short_move_dis = 10.0
        extruder = MagicMock()
        extruder.tool_load_speed = 25.0
        extruder.tool_end_state = triggers_after == 0
        moves = []

        def _move(*args, **kwargs):
            moves.append((args, kwargs))
            if (triggers_after is not None
                and len(moves) >= triggers_after):
                extruder.tool_end_state = True

        afc_obj.move_e_pos = MagicMock(side_effect=_move)
        afc_obj.function.in_print.return_value = False
        return afc_obj, lane, extruder

    @staticmethod
    def _failure_message(lane_name, in_print):
        msg = ("filament failed to trigger post extruder gear toolhead sensor, CHECK FILAMENT PATH"
               "\n||=====||====||==>--||\nTRG   LOAD   HUB   TOOL")
        msg += (f"\nTo resolve set lane loaded with `SET_LANE_LOADED LANE={lane_name}` macro.")
        msg += ("\nAlso might be a good idea to verify that post extruder gear toolhead sensor "
                "is working.")
        if in_print:
            msg += "\nOnce issue is resolved click resume to continue printing"
        return msg

    def test_already_triggered_moves_nothing(self):
        gcmd = MagicMock()
        afc, lane, extruder = self._make(triggers_after=0)

        result = afc.load_to_tool_end(lane, extruder, gcmd=gcmd)

        assert result is True
        afc.move_e_pos.assert_not_called()
        afc.afcDeltaTime.log_with_time.assert_called_once_with("Filament loaded to post-sensor")
        afc.error.handle_lane_failure.assert_not_called()
        assert afc.logger.messages == []

    def test_steps_short_moves_until_triggered(self):
        gcmd = MagicMock()
        afc, lane, extruder = self._make(triggers_after=3)

        result = afc.load_to_tool_end(lane, extruder, gcmd=gcmd)

        assert result is True
        assert afc.move_e_pos.call_args_list == [call(10.0, 25.0, "Tool end", wait_tool=True)] * 3
        assert extruder.tool_end_state is True
        afc.afcDeltaTime.log_with_time.assert_called_once_with("Filament loaded to post-sensor")
        afc.error.handle_lane_failure.assert_not_called()
        assert afc.logger.messages == []

    def test_fails_after_twenty_one_moves(self):
        gcmd = MagicMock()
        afc, lane, extruder = self._make(triggers_after=None)

        result = afc.load_to_tool_end(lane, extruder, gcmd=gcmd)

        assert result is False
        assert afc.move_e_pos.call_count == 21
        afc.error.handle_lane_failure.assert_called_once_with(
            lane, self._failure_message("lane1", in_print=False), gcmd=gcmd)
        afc.afcDeltaTime.log_with_time.assert_not_called()
        assert afc.logger.messages == []

    def test_prior_attempts_count_toward_the_limit(self):
        gcmd = MagicMock()
        afc, lane, extruder = self._make(triggers_after=None)

        result = afc.load_to_tool_end(lane, extruder, 5, gcmd=gcmd)

        assert result is False
        assert afc.move_e_pos.call_count == 16
        afc.error.handle_lane_failure.assert_called_once_with(
            lane, self._failure_message("lane1", in_print=False), gcmd=gcmd)
        assert afc.logger.messages == []

    def test_failure_in_print_adds_resume_hint(self):
        gcmd = MagicMock()
        afc, lane, extruder = self._make(triggers_after=None)
        afc.function.in_print.return_value = True

        result = afc.load_to_tool_end(lane, extruder, gcmd=gcmd)

        assert result is False
        afc.error.handle_lane_failure.assert_called_once_with(
            lane, self._failure_message("lane1", in_print=True), gcmd=gcmd)
        assert afc.logger.messages == []


class TestLoadSequenceToolStartVirtualSkip:
    """Covers the `cur_extruder.tool_start != "virtual"` guard on the pre-extruder
    sensor retry loop, distinct from TestLoadSequenceDefaultPathSuccess where the
    sensor already reports True and never exercises the loop either way."""

    def _make(self, tool_start):
        afc, lane, hub, extruder = TestLoadSequenceDefaultPathSuccess()._make()
        extruder.tool_start = tool_start
        # extruder is a MagicMock, not a real AFCExtruder, so its
        # has_toolhead_sensor property isn't live -- mirror it by hand.
        extruder.has_toolhead_sensor = tool_start not in (None, "virtual")
        afc.home_to_tool = False
        afc.tool_homing_distance = 200
        lane.short_move_dis = 10
        # Sensor never confirms filament, so the retry loop -- if entered at
        # all -- would keep calling move_to until the guard above skips it.
        # home_to_tool is False here, so the leading confirm-check short-circuits
        # without querying the sensor, leaving 3 real queries per iteration:
        # the "should we still move" guard, then the loop's own top-of-iteration
        # recheck.
        lane.get_toolhead_pre_sensor_state = MagicMock(side_effect=[False, False, True])
        lane.move_to = MagicMock(return_value=(True, 10, AFCMoveWarning.NONE))
        return afc, lane, hub, extruder

    def test_virtual_tool_start_skips_retry_loop(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make("virtual")
        result = afc.load_sequence(lane, hub, extruder, gcmd=gcmd)
        assert result is not False
        lane.move_to.assert_not_called()

    def test_no_tool_start_pin_skips_retry_loop(self):
        """Covers the `cur_extruder.tool_start` guard's falsy branch (no
        tool_start pin configured at all, e.g. a buffer-only setup)."""
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make(None)
        result = afc.load_sequence(lane, hub, extruder, gcmd=gcmd)
        assert result is not False
        lane.move_to.assert_not_called()

    def test_real_tool_start_pin_runs_retry_loop(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make("^PD3")
        result = afc.load_sequence(lane, hub, extruder, gcmd=gcmd)
        assert result is not False
        lane.move_to.assert_called_once()

    def test_u1_sensor_runs_retry_loop(self):
        """A U1-style motion sensor (u1_filament_sensor_name) leaves tool_start
        None, so has_toolhead_sensor -- not a raw tool_start truthy check --
        must be what gates this loop."""
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make(None)
        extruder.has_toolhead_sensor = True
        result = afc.load_sequence(lane, hub, extruder, gcmd=gcmd)
        assert result is not False
        lane.move_to.assert_called_once()


# ── _confirm_pre_sensor_after_homed_move ─────────────────────────────────────────

class TestConfirmPreSensorAfterHomedMove:
    """Covers afc._confirm_pre_sensor_after_homed_move(), which checks a lane's pre
    extruder gear toolhead sensor, giving a just-successful homing move's async
    buffer sensor state time to catch up and nudging the lane forward if needed,
    only when the move that was passed in actually homed and homing to the
    toolhead is enabled."""

    def _make(self, pre_sensor_side_effect, nudge_attempts=3, homing_enabled=True,
             home_to_tool=True):
        afc = _make_afc()
        afc.reactor = MagicMock()
        afc.reactor.monotonic.return_value = 100.0
        afc.homing_enabled = homing_enabled
        afc.home_to_tool = home_to_tool
        afc.pre_sensor_settle_dwell = 0.25
        afc.pre_sensor_nudge_dist = 5
        afc.pre_sensor_nudge_attempts = nudge_attempts
        lane = _make_afc_lane()
        lane.get_toolhead_pre_sensor_state = MagicMock(side_effect=list(pre_sensor_side_effect))
        lane.move_to = MagicMock(return_value=(True, 5, AFCMoveWarning.NONE))
        return afc, lane

    def test_already_confirmed_returns_true_without_dwell_or_move(self):
        gcmd = MagicMock()
        afc, lane = self._make(pre_sensor_side_effect=[True])

        result = afc._confirm_pre_sensor_after_homed_move(lane, True, gcmd=gcmd)

        assert result is True
        afc.reactor.pause.assert_not_called()
        lane.move_to.assert_not_called()
        assert afc.logger.messages == []

    def test_homed_false_returns_false_without_dwell_or_move(self):
        gcmd = MagicMock()
        afc, lane = self._make(pre_sensor_side_effect=[False])

        result = afc._confirm_pre_sensor_after_homed_move(lane, False, gcmd=gcmd)

        assert result is False
        afc.reactor.pause.assert_not_called()
        lane.move_to.assert_not_called()

    def test_homing_disabled_returns_false_without_dwell_or_move(self):
        gcmd = MagicMock()
        afc, lane = self._make(pre_sensor_side_effect=[False], homing_enabled=False)

        result = afc._confirm_pre_sensor_after_homed_move(lane, True, gcmd=gcmd)

        assert result is False
        afc.reactor.pause.assert_not_called()
        lane.move_to.assert_not_called()

    def test_home_to_tool_disabled_returns_false_without_dwell_or_move(self):
        gcmd = MagicMock()
        afc, lane = self._make(pre_sensor_side_effect=[False], home_to_tool=False)

        result = afc._confirm_pre_sensor_after_homed_move(lane, True, gcmd=gcmd)

        assert result is False
        afc.reactor.pause.assert_not_called()
        lane.move_to.assert_not_called()

    def test_confirmed_after_settle_dwell_skips_nudge(self):
        gcmd = MagicMock()
        afc, lane = self._make(pre_sensor_side_effect=[False, True])

        result = afc._confirm_pre_sensor_after_homed_move(lane, True, gcmd=gcmd)

        assert result is True
        lane.move_to.assert_not_called()
        afc.reactor.pause.assert_called_once_with(100.25)
        assert afc.logger.messages == [
            ("debug", f"Lane {lane.name}: pre extruder gear toolhead sensor confirmed "
                      "after settle dwell.")
        ]

    def test_confirmed_after_one_nudge(self):
        from extras.AFC_lane import SpeedMode
        gcmd = MagicMock()
        afc, lane = self._make(pre_sensor_side_effect=[False, False, True])

        result = afc._confirm_pre_sensor_after_homed_move(lane, True, gcmd=gcmd)

        assert result is True
        lane.move_to.assert_called_once_with(5, SpeedMode.SHORT, use_homing=False, gcmd=gcmd)
        assert afc.reactor.pause.call_count == 2
        assert afc.logger.messages == [
            ("debug", f"Lane {lane.name}: pre extruder gear toolhead sensor triggered "
                     "after nudging filament forward 1 time(s), endstop trigger "
                     "alone was not enough.")
        ]

    def test_confirmed_after_two_nudges(self):
        gcmd = MagicMock()
        afc, lane = self._make(pre_sensor_side_effect=[False, False, False, True])

        result = afc._confirm_pre_sensor_after_homed_move(lane, True, gcmd=gcmd)

        assert result is True
        assert lane.move_to.call_count == 2
        assert afc.reactor.pause.call_count == 3
        assert afc.logger.messages == [
            ("debug", f"Lane {lane.name}: pre extruder gear toolhead sensor triggered "
                     "after nudging filament forward 2 time(s), endstop trigger "
                     "alone was not enough.")
        ]

    def test_never_confirmed_exhausts_nudge_attempts(self):
        gcmd = MagicMock()
        afc, lane = self._make(pre_sensor_side_effect=[False, False, False, False, False],
                               nudge_attempts=3)

        result = afc._confirm_pre_sensor_after_homed_move(lane, True, gcmd=gcmd)

        assert result is False
        assert lane.move_to.call_count == 3
        assert afc.reactor.pause.call_count == 4
        assert afc.logger.messages == [
            ("debug", f"Lane {lane.name}: pre extruder gear toolhead sensor still not "
                      "triggered after settle dwell and 3 nudge attempt(s).")
        ]

    def test_zero_nudge_attempts_skips_nudge_loop_entirely(self):
        gcmd = MagicMock()
        afc, lane = self._make(pre_sensor_side_effect=[False, False], nudge_attempts=0)

        result = afc._confirm_pre_sensor_after_homed_move(lane, True, gcmd=gcmd)

        assert result is False
        lane.move_to.assert_not_called()
        assert afc.reactor.pause.call_count == 1


# ── load_sequence: _confirm_pre_sensor_after_homed_move gating ─────────────────

class TestLoadSequenceConfirmPreSensorBreak:
    """Covers load_sequence's use of _confirm_pre_sensor_after_homed_move()'s return
    value to break out of the toolhead-sensor retry loop early, at both call sites
    (before the backup-and-rehome block, and after it)."""

    def _make(self, confirm_side_effect, pre_sensor_sequence, initial_warn=AFCMoveWarning.NONE,
             initial_homed=True, move_to_side_effect=None, use_real_confirm=False):
        afc, lane, hub, extruder = TestLoadSequenceDefaultPathSuccess()._make()
        extruder.tool_start = "^PD3"
        extruder.has_toolhead_sensor = True
        afc.homing_enabled = True
        afc.home_to_tool = True
        afc.tool_homing_distance = 200
        lane.short_move_dis = 10
        lane.unit_obj.load_then_home.return_value = (initial_homed, None, initial_warn)
        lane.get_toolhead_pre_sensor_state = MagicMock(side_effect=list(pre_sensor_sequence))
        if move_to_side_effect is not None:
            lane.move_to = MagicMock(side_effect=list(move_to_side_effect))
        else:
            lane.move_to = MagicMock(return_value=(True, 10, AFCMoveWarning.NONE))
        if not use_real_confirm:
            afc._confirm_pre_sensor_after_homed_move = MagicMock(
                side_effect=list(confirm_side_effect))
        return afc, lane, hub, extruder

    def test_confirm_true_on_first_check_breaks_before_any_move(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make(
            confirm_side_effect=[True],
            pre_sensor_sequence=[False],
            initial_homed=False,
        )

        result = afc.load_sequence(lane, hub, extruder, gcmd=gcmd)

        assert result is not False
        lane.move_to.assert_not_called()
        afc._confirm_pre_sensor_after_homed_move.assert_called_once_with(
            lane, False, gcmd=gcmd)

    def test_confirm_false_on_first_check_runs_backup_and_rehome_then_breaks(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make(
            confirm_side_effect=[False, True],
            pre_sensor_sequence=[False],
            initial_homed=False,
            move_to_side_effect=[
                (True, 10, AFCMoveWarning.NONE),   # backup move
                (True, 10, AFCMoveWarning.NONE),   # rehome, now homed=True
            ],
        )

        result = afc.load_sequence(lane, hub, extruder, gcmd=gcmd)

        assert result is not False
        # The 100mm NEG backup move, then the rehome itself.
        assert lane.move_to.call_count == 2
        # The first check sees the pre-loop's homed=False; the rehome's own
        # homed=True result feeds the second check, not a value hardcoded
        # regardless of what the rehome actually reported.
        assert afc._confirm_pre_sensor_after_homed_move.call_args_list == [
            call(lane, False, gcmd=gcmd),
            call(lane, True, gcmd=gcmd),
        ]

    def test_confirm_false_on_both_checks_continues_to_next_iteration(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make(
            confirm_side_effect=[False, False, True],
            pre_sensor_sequence=[False, False],
        )

        result = afc.load_sequence(lane, hub, extruder, gcmd=gcmd)

        assert result is not False
        # Only one backup-and-rehome pair -- the second iteration's first check
        # breaks before reaching it.
        assert lane.move_to.call_count == 2
        assert afc._confirm_pre_sensor_after_homed_move.call_count == 3

    def test_real_confirm_helper_nudges_and_breaks_on_first_check(self):
        """Wires the real _confirm_pre_sensor_after_homed_move() into load_sequence
        instead of mocking it, proving the loop's first check correctly drives the
        real settle-dwell-and-nudge method through to a break, not just a mocked
        stand-in that always returns what the test tells it to."""
        from extras.AFC_lane import SpeedMode
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make(
            confirm_side_effect=[],
            pre_sensor_sequence=[False, False, False, True],
            use_real_confirm=True,
        )
        afc.pre_sensor_settle_dwell = 0.25
        afc.pre_sensor_nudge_dist = 5
        afc.pre_sensor_nudge_attempts = 3

        result = afc.load_sequence(lane, hub, extruder, gcmd=gcmd)

        assert result is not False
        # Only the one nudge move the real helper makes; no backup-and-rehome,
        # since the real helper's own break fires on the loop's first check.
        lane.move_to.assert_called_once_with(afc.pre_sensor_nudge_dist, SpeedMode.SHORT,
                                             use_homing=False, gcmd=gcmd)

    def test_warn_on_first_check_prevents_break_even_though_confirm_would_succeed(self):
        """A WARN result means the homing move stopped suspiciously short of the
        commanded distance, so the loop must still run the backup-and-rehome
        recovery even if the confirm helper would otherwise report success.
        Only one confirm_side_effect value is supplied, consumed solely at the
        second check: if the first check wrongly called confirm instead of
        short-circuiting on `warn`, it would break immediately and move_to would
        never run, failing the call_count assertions below."""
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make(
            confirm_side_effect=[True],
            pre_sensor_sequence=[False],
            initial_warn=AFCMoveWarning.WARN,
        )

        result = afc.load_sequence(lane, hub, extruder, gcmd=gcmd)

        assert result is not False
        # The 100mm NEG backup move, then the rehome itself -- proves the first
        # check's confirm call was skipped rather than breaking immediately.
        assert lane.move_to.call_count == 2
        assert afc._confirm_pre_sensor_after_homed_move.call_count == 1

    def test_warn_on_second_check_prevents_break_even_though_confirm_would_succeed(self):
        """Same guard, but at the second call site: a rehome move that itself
        reports WARN must still send the lane through another backup-and-rehome
        pass instead of breaking, even if the confirm helper would otherwise
        report success. The first iteration's first check reports False to let
        the backup-and-rehome block run; that rehome reports WARN, so the
        second check is skipped and `warn` carries into the second iteration,
        skipping its first check too. The second iteration's rehome clears
        WARN, letting its second check's confirm call finally succeed."""
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make(
            confirm_side_effect=[False, True],
            pre_sensor_sequence=[False, False],
            move_to_side_effect=[
                (True, 10, AFCMoveWarning.NONE),   # iteration 1 backup move
                (True, 10, AFCMoveWarning.WARN),   # iteration 1 rehome, short and WARN
                (True, 10, AFCMoveWarning.NONE),   # iteration 2 backup move
                (True, 10, AFCMoveWarning.NONE),   # iteration 2 rehome, clears WARN
            ],
        )

        result = afc.load_sequence(lane, hub, extruder, gcmd=gcmd)

        assert result is not False
        # Both iterations run their full backup-and-rehome pair -- proves
        # neither iteration broke on a skipped check.
        assert lane.move_to.call_count == 4
        assert afc._confirm_pre_sensor_after_homed_move.call_count == 2


class TestToolLoadNeedPurge:
    def _make_afc_lane_for_need_purge(self, need_purge=True, check_extruder_temp_return=True,
                                      printing=False):
        afc = _make_afc()
        afc.capture_toolhead_temp = MagicMock(return_value=100)
        afc._check_extruder_temp = MagicMock(return_value=check_extruder_temp_return)
        afc.afcDeltaTime = MagicMock()
        afc.do_poop_kick_wipe = MagicMock()
        afc.save_vars = MagicMock()
        afc.restore_toolhead_temp = MagicMock()
        afc.verify_macro_positions = MagicMock(return_value=False)
        afc.function.in_print = MagicMock(return_value=printing)
        lane = _make_afc_lane()
        afc.function.get_current_lane.return_value = lane.name

        afc.lanes[lane.name] = lane
        lane.extruder_obj.name = "extruder"
        lane.extruder_obj.lane_loaded = lane.name

        lane.need_purge = need_purge
        return afc,lane

    def test_no_purge_needed(self):
        gcmd = MagicMock()
        afc, lane = self._make_afc_lane_for_need_purge(need_purge=False)
        purge_length = None

        assert afc.TOOL_LOAD(lane, gcmd=gcmd)

        afc.capture_toolhead_temp.assert_not_called()
        afc.restore_toolhead_temp.assert_not_called()
        afc.save_vars.assert_not_called()

    def test_need_purge_no_purge_length(self):
        gcmd = MagicMock()
        afc, lane = self._make_afc_lane_for_need_purge()
        purge_length = None

        assert afc.TOOL_LOAD(lane, gcmd=gcmd)

        afc.capture_toolhead_temp.assert_called_once()
        afc._check_extruder_temp.assert_called_once_with(lane)
        afc.afcDeltaTime.log_with_time.assert_called_once_with("Done heating toolhead")
        afc.do_poop_kick_wipe.assert_called_once_with(cur_lane=lane, cur_extruder=lane.extruder_obj,
                                                      purge_length=purge_length, gcmd=gcmd)
        afc.restore_toolhead_temp.assert_called_once_with(100)
        afc.save_vars.assert_called_once_with()
        afc.gcode.run_script_from_command.assert_not_called()

        info_msgs = [m for lvl, m in afc.logger.messages if lvl == "info"]
        assert any(f"Flag set to purge for {lane.extruder_obj.name}:{lane.current_map}" in m for m in info_msgs)

    def test_need_purge_with_purge_length(self):
        gcmd = MagicMock()
        afc, lane = self._make_afc_lane_for_need_purge()
        purge_length = 100

        assert afc.TOOL_LOAD(lane, purge_length=purge_length, gcmd=gcmd)

        afc.capture_toolhead_temp.assert_called_once()
        afc._check_extruder_temp.assert_called_once_with(lane)
        afc.afcDeltaTime.log_with_time.assert_called_once_with("Done heating toolhead")
        afc.do_poop_kick_wipe.assert_called_once_with(cur_lane=lane, cur_extruder=lane.extruder_obj,
                                                      purge_length=purge_length, gcmd=gcmd)
        afc.restore_toolhead_temp.assert_called_once_with(100)
        afc.save_vars.assert_called_once_with()
        afc.gcode.run_script_from_command.assert_not_called()
    
    def test_need_purge_with_purge_length_no_heating(self):
        gcmd = MagicMock()
        afc, lane = self._make_afc_lane_for_need_purge(check_extruder_temp_return=False)
        purge_length = 100

        assert afc.TOOL_LOAD(lane, purge_length=purge_length, gcmd=gcmd)

        afc.capture_toolhead_temp.assert_called_once()
        afc._check_extruder_temp.assert_called_once_with(lane)
        afc.afcDeltaTime.log_with_time.assert_not_called()
        afc.do_poop_kick_wipe.assert_called_once_with(cur_lane=lane, cur_extruder=lane.extruder_obj,
                                                      purge_length=purge_length, gcmd=gcmd)
        afc.restore_toolhead_temp.assert_called_once_with(100)
        afc.save_vars.assert_called_once_with()
        afc.gcode.run_script_from_command.assert_not_called()

    def test_need_purge_with_purge_length_post_load_macro(self):
        gcmd = MagicMock()
        afc, lane = self._make_afc_lane_for_need_purge()
        afc.post_load_macro = "AFC_TEST"
        purge_length = 100

        assert afc.TOOL_LOAD(lane, purge_length=purge_length, gcmd=gcmd)

        afc.capture_toolhead_temp.assert_called_once()
        afc._check_extruder_temp.assert_called_once_with(lane)
        afc.afcDeltaTime.log_with_time.assert_called_once_with("Done heating toolhead")
        afc.do_poop_kick_wipe.assert_called_once_with(cur_lane=lane, cur_extruder=lane.extruder_obj,
                                                      purge_length=purge_length, gcmd=gcmd)
        afc.restore_toolhead_temp.assert_called_once_with(100)
        afc.save_vars.assert_called_once_with()
        afc.gcode.run_script_from_command.assert_called_once_with(afc.post_load_macro)

    def test_partial_load_skips_purge_processing(self):
        gcmd = MagicMock()
        afc, lane = self._make_afc_lane_for_need_purge()
        afc.post_load_macro = "AFC_TEST"

        assert afc.TOOL_LOAD(lane, purge_length=100, load_to_gears=True, gcmd=gcmd)

        afc.capture_toolhead_temp.assert_not_called()
        afc.do_poop_kick_wipe.assert_not_called()
        afc.gcode.run_script_from_command.assert_not_called()

    def test_need_purge_raise_error_no_printing(self):
        gcmd = MagicMock()
        afc, lane = self._make_afc_lane_for_need_purge(check_extruder_temp_return=False)
        purge_length = 100

        afc._check_extruder_temp = MagicMock(side_effect = Exception("Error Occurred"))

        assert not afc.TOOL_LOAD(lane, purge_length=purge_length, gcmd=gcmd)

        afc.capture_toolhead_temp.assert_called_once()
        afc._check_extruder_temp.assert_called_once_with(lane)
        afc.afcDeltaTime.log_with_time.assert_not_called()
        afc.do_poop_kick_wipe.assert_not_called()
        afc.restore_toolhead_temp.assert_called_once_with(100)
        afc.save_vars.assert_called_once_with()
        afc.gcode.run_script_from_command.assert_not_called()
        afc.error.AFC_error.assert_called_once_with(
            (f"Error occurred when trying to purge {lane.extruder_obj.name}."
             " See AFC.log for error trace."),
            pause=False
        , gcmd=gcmd)

        debug_msgs = [m for lvl, m in afc.logger.messages if lvl == "debug"]
        assert any(f"Exception: Error Occurred" in m for m in debug_msgs)

    def test_need_purge_raise_error_printing(self):
        gcmd = MagicMock()
        afc, lane = self._make_afc_lane_for_need_purge(check_extruder_temp_return=False, printing=True)
        purge_length = 100

        afc._check_extruder_temp = MagicMock(side_effect = Exception("Error Occurred"))

        assert not afc.TOOL_LOAD(lane, purge_length=purge_length, gcmd=gcmd)

        afc.capture_toolhead_temp.assert_called_once()
        afc._check_extruder_temp.assert_called_once_with(lane)
        afc.afcDeltaTime.log_with_time.assert_not_called()
        afc.do_poop_kick_wipe.assert_not_called()
        afc.restore_toolhead_temp.assert_called_once_with(100)
        afc.save_vars.assert_called_once_with()
        afc.gcode.run_script_from_command.assert_not_called()
        afc.error.AFC_error.assert_called_once_with(
            (f"Error occurred when trying to purge {lane.extruder_obj.name}."
             " See AFC.log for error trace."),
            pause=True
        , gcmd=gcmd)

        debug_msgs = [m for lvl, m in afc.logger.messages if lvl == "debug"]
        assert any("Exception: Error Occurred" in m for m in debug_msgs)


# ── do_tool_cut_tip_form ────────────────────────────────────────────────────────
# Extracted out of unload_sequence; behavior/log-message content is unchanged so
# these tests exercise it directly through its new standalone entry point.

class TestDoToolCutTipForm:
    def _make(self):
        afc = _make_afc()
        afc.tool_cut = False
        afc.tool_cut_cmd = None
        afc.park = False
        afc.park_cmd = None
        afc.form_tip = False
        afc.form_tip_cmd = None
        lane = _make_afc_lane()
        lane.extruder_obj.name = "e0"
        return afc, lane

    def test_tool_cut_true_park_true_cuts_and_parks(self):
        gcmd = MagicMock()
        afc, lane = self._make()
        afc.tool_cut = True
        afc.tool_cut_cmd = "AFC_CUT"
        afc.park = True
        afc.park_cmd = "AFC_PARK"

        afc.do_tool_cut_tip_form(lane, lane.extruder_obj, gcmd=gcmd)

        lane.extruder_obj.estats.increase_cut_total.assert_called_once_with()
        gcode_calls = [
            call("AFC_CUT EXTRUDER=e0"),
            call("AFC_PARK EXTRUDER=e0"),
        ]
        log_calls = [
            call("TOOL_UNLOAD: After cut"),
            call("TOOL_UNLOAD: After park"),
        ]
        assert afc.gcode.run_script_from_command.call_args_list == gcode_calls
        assert afc.afcDeltaTime.log_with_time.call_args_list == log_calls
        assert afc.function.log_toolhead_pos.call_count == 2

    def test_tool_cut_true_park_false_cuts_without_parking(self):
        gcmd = MagicMock()
        afc, lane = self._make()
        afc.tool_cut = True
        afc.tool_cut_cmd = "AFC_CUT"
        afc.park = False

        afc.do_tool_cut_tip_form(lane, lane.extruder_obj, gcmd=gcmd)

        lane.extruder_obj.estats.increase_cut_total.assert_called_once_with()
        assert afc.gcode.run_script_from_command.call_args_list == [call("AFC_CUT EXTRUDER=e0")]
        assert afc.afcDeltaTime.log_with_time.call_args_list == [call("TOOL_UNLOAD: After cut")]
        assert afc.function.log_toolhead_pos.call_count == 1

    def test_tool_cut_false_skips_cut_entirely(self):
        gcmd = MagicMock()
        afc, lane = self._make()
        afc.tool_cut = False
        afc.park = True
        afc.park_cmd = "AFC_PARK"

        afc.do_tool_cut_tip_form(lane, lane.extruder_obj, gcmd=gcmd)

        lane.extruder_obj.estats.increase_cut_total.assert_not_called()
        afc.gcode.run_script_from_command.assert_not_called()
        afc.afcDeltaTime.log_with_time.assert_not_called()

    def test_form_tip_true_park_true_afc_cmd_uses_afc_form_tip(self):
        gcmd = MagicMock()
        afc, lane = self._make()
        afc.form_tip = True
        afc.form_tip_cmd = "AFC"
        afc.park = True
        afc.park_cmd = "AFC_PARK"
        tip_obj = MagicMock()
        afc.printer._objects["AFC_form_tip"] = tip_obj

        afc.do_tool_cut_tip_form(lane, lane.extruder_obj, gcmd=gcmd)

        tip_obj.tip_form.assert_called_once_with()
        assert afc.tip is tip_obj
        gcode_calls = [call("AFC_PARK EXTRUDER=e0")]
        log_calls = [
            call("TOOL_UNLOAD: After form tip park"),
            call("TOOL_UNLOAD: After afc form tip"),
        ]
        assert afc.gcode.run_script_from_command.call_args_list == gcode_calls
        assert afc.afcDeltaTime.log_with_time.call_args_list == log_calls
        assert afc.function.log_toolhead_pos.call_count == 2

    def test_form_tip_true_park_false_afc_cmd_skips_park(self):
        gcmd = MagicMock()
        afc, lane = self._make()
        afc.form_tip = True
        afc.form_tip_cmd = "AFC"
        afc.park = False
        tip_obj = MagicMock()
        afc.printer._objects["AFC_form_tip"] = tip_obj

        afc.do_tool_cut_tip_form(lane, lane.extruder_obj, gcmd=gcmd)

        tip_obj.tip_form.assert_called_once_with()
        assert afc.gcode.run_script_from_command.call_args_list == []
        assert afc.afcDeltaTime.log_with_time.call_args_list == [call("TOOL_UNLOAD: After afc form tip")]
        assert afc.function.log_toolhead_pos.call_count == 1

    def test_form_tip_true_custom_cmd_runs_custom_gcode(self):
        gcmd = MagicMock()
        afc, lane = self._make()
        afc.form_tip = True
        afc.form_tip_cmd = "MY_CUSTOM_TIP"
        afc.park = False

        afc.do_tool_cut_tip_form(lane, lane.extruder_obj, gcmd=gcmd)

        assert afc.gcode.run_script_from_command.call_args_list == [call("MY_CUSTOM_TIP")]
        assert afc.afcDeltaTime.log_with_time.call_args_list == [
            call("TOOL_UNLOAD: After custom form tip")
        ]
        assert afc.function.log_toolhead_pos.call_count == 1

    def test_form_tip_false_skips_tip_forming_entirely(self):
        gcmd = MagicMock()
        afc, lane = self._make()
        afc.form_tip = False
        afc.park = True
        afc.park_cmd = "AFC_PARK"
        afc.form_tip_cmd = "AFC"

        afc.do_tool_cut_tip_form(lane, lane.extruder_obj, gcmd=gcmd)

        afc.gcode.run_script_from_command.assert_not_called()
        afc.afcDeltaTime.log_with_time.assert_not_called()
        afc.function.log_toolhead_pos.assert_not_called()


# ── load_sequence: unit_load_lane delegation ────────────────────────────────────
# New branch: when a lane has no custom_load_cmd and its unit_obj exposes
# unit_load_lane, load_sequence delegates loading to the unit instead of the
# default hub/toolhead move sequence.

class TestLoadSequenceUnitLoadLane:
    def _make(self):
        afc = _make_afc()
        afc._check_extruder_temp = MagicMock(return_value=False)
        afc.save_vars = MagicMock()
        lane = _make_afc_lane()
        lane.custom_load_cmd = None
        lane.unit_obj = MagicMock(spec=["unit_load_lane"])
        lane.set_tool_loaded = MagicMock()
        lane.enable_buffer = MagicMock()
        hub = MagicMock()
        extruder = MagicMock()
        return afc, lane, hub, extruder

    def test_unit_load_lane_success_returns_true_and_finalizes(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        lane.unit_obj.unit_load_lane.return_value = True

        result = afc.load_sequence(lane, hub, extruder, gcmd=gcmd)

        assert result is True
        lane.unit_obj.unit_load_lane.assert_called_once_with(
            lane, extruder, load_to_gears=False, gcmd=gcmd)
        lane.set_tool_loaded.assert_called_once_with(normal_toolchange=True, gcmd=gcmd)
        lane.enable_buffer.assert_called_once_with(disable_fault=True)
        afc.save_vars.assert_called_once_with()

    def test_unit_load_lane_failure_returns_false_without_finalizing(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        lane.unit_obj.unit_load_lane.return_value = False

        result = afc.load_sequence(lane, hub, extruder, gcmd=gcmd)

        assert result is False
        lane.unit_obj.unit_load_lane.assert_called_once_with(
            lane, extruder, load_to_gears=False, gcmd=gcmd)
        lane.set_tool_loaded.assert_not_called()
        afc.save_vars.assert_not_called()

    def test_load_to_gears_true_passed_through_to_unit_load_lane(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        lane.unit_obj.unit_load_lane.return_value = True

        afc.load_sequence(lane, hub, extruder, load_to_gears=True, gcmd=gcmd)

        lane.unit_obj.unit_load_lane.assert_called_once_with(
            lane, extruder, load_to_gears=True, gcmd=gcmd)

    def test_no_unit_load_lane_hook_falls_through_to_default_path(self):
        # Without the unit_load_lane hook, load_sequence must take the
        # default hub/toolhead move path instead, which calls load_then_home
        # and returns early via the pre-existing homing-error branch.
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        afc.homing_enabled = True
        lane.unit_obj = MagicMock(spec=["move_to_hub", "load_then_home"])
        lane.hub_obj = None
        lane.loaded_to_hub = False
        lane.is_direct_hub = MagicMock(return_value=True)
        lane.unit_obj.load_then_home.return_value = (None, None, AFCMoveWarning.ERROR)

        result = afc.load_sequence(lane, hub, extruder, gcmd=gcmd)

        assert not hasattr(lane.unit_obj, "unit_load_lane")
        assert result is False
        lane.unit_obj.load_then_home.assert_called_once()

    def test_check_extruder_temp_runs_before_branch_selection(self):
        # _check_extruder_temp moved to the top of load_sequence so it now
        # runs for every path, including the unit_load_lane delegation path.
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        lane.unit_obj.unit_load_lane.return_value = True

        afc.load_sequence(lane, hub, extruder, gcmd=gcmd)

        afc._check_extruder_temp.assert_called_once_with(lane)
        afc.afcDeltaTime.log_with_time.assert_not_called()

    def test_check_extruder_temp_true_logs_done_heating(self):
        # When _check_extruder_temp reports it heated the toolhead, the new
        # top-of-function log call must fire before any branch is selected.
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        afc._check_extruder_temp = MagicMock(return_value=True)
        lane.unit_obj.unit_load_lane.return_value = True

        afc.load_sequence(lane, hub, extruder, gcmd=gcmd)

        afc.afcDeltaTime.log_with_time.assert_called_once_with("Done heating toolhead")

    def test_load_to_gears_stops_before_tool_stn_move(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        afc.homing_enabled = True
        afc.home_to_tool = True
        afc.move_e_pos = MagicMock()
        lane.unit_obj = MagicMock(spec=["load_then_home", "lane_tool_loaded_gears"])
        lane.unit_obj.load_then_home.return_value = (None, None, AFCMoveWarning.NONE)
        lane.loaded_to_hub = False
        lane.hub_obj = hub
        lane.is_direct_hub = MagicMock(return_value=True)
        lane.get_toolhead_endstop = MagicMock(return_value="tool_start")
        lane.sync_to_extruder = MagicMock()
        extruder.tool_start = None

        result = afc.load_sequence(lane, hub, extruder, load_to_gears=True, gcmd=gcmd)

        assert result is True
        lane.sync_to_extruder.assert_called_once_with(gcmd=gcmd)
        afc.move_e_pos.assert_not_called()
        lane.set_tool_loaded.assert_called_once_with(normal_toolchange=True, gcmd=gcmd)
        lane.enable_buffer.assert_called_once_with(disable_fault=True)
        assert afc.save_vars.call_count == 2


# ── load_sequence: custom_load_cmd rejects gear-only loading ───────────────────
# New branch: custom_load_cmd is opaque user gcode, so load_sequence cannot
# honor load_to_gears there and rejects it up front without running anything.

class TestLoadSequenceCustomLoadCmdGearOnlyRejection:
    def _make(self):
        afc = _make_afc()
        afc._check_extruder_temp = MagicMock(return_value=False)
        afc.save_vars = MagicMock()
        afc.run_script = MagicMock()
        afc.park_pre_load = True
        afc.park_pre_load_cmd = "PARK_PRE_LOAD_CMD"
        lane = _make_afc_lane()
        lane.custom_load_cmd = "MY_CUSTOM_LOAD"
        lane.unit_obj = MagicMock(spec=[])
        hub = MagicMock()
        extruder = MagicMock()
        return afc, lane, hub, extruder

    def test_load_to_gears_true_returns_false_without_running_custom_cmd(self):
        afc, lane, hub, extruder = self._make()
        gcmd = MagicMock()

        result = afc.load_sequence(lane, hub, extruder, load_to_gears=True, gcmd=gcmd)

        assert result is False
        # The rejection must happen before the pre-load macro and temperature
        # prep run, since park_pre_load_cmd can itself extrude filament.
        afc.run_script.assert_not_called()
        afc._check_extruder_temp.assert_not_called()
        afc.save_vars.assert_not_called()

    def test_load_to_gears_true_reports_gear_only_error(self):
        afc, lane, hub, extruder = self._make()
        afc.function.in_print.return_value = True
        gcmd = MagicMock()

        afc.load_sequence(lane, hub, extruder, load_to_gears=True, gcmd=gcmd)

        afc.error.AFC_error.assert_called_once_with(
            f"Lane {lane.name}: custom load command does not support gear-only loading.",
            pause=True, gcmd=gcmd)

    def test_load_to_gears_true_pause_follows_in_print_false(self):
        afc, lane, hub, extruder = self._make()
        afc.function.in_print.return_value = False
        gcmd = MagicMock()

        afc.load_sequence(lane, hub, extruder, load_to_gears=True, gcmd=gcmd)

        assert afc.error.AFC_error.call_args.kwargs["pause"] is False

    def test_load_to_gears_false_runs_custom_cmd_normally(self):
        afc, lane, hub, extruder = self._make()
        lane.get_toolhead_pre_sensor_state.return_value = True
        lane.set_tool_loaded = MagicMock()
        lane.enable_buffer = MagicMock()
        gcmd = MagicMock()

        result = afc.load_sequence(lane, hub, extruder, load_to_gears=False, gcmd=gcmd)

        assert result is not False
        afc.run_script.assert_any_call("MY_CUSTOM_LOAD", gcmd=gcmd)
        afc.run_script.assert_any_call("PARK_PRE_LOAD_CMD", gcmd=gcmd)
        assert afc.run_script.call_count == 2
        afc.error.AFC_error.assert_not_called()
        assert lane.status == AFCLaneState.TOOL_LOADED
        assert afc.save_vars.call_count == 2


# ── unload_sequence: unit_unload_lane delegation ────────────────────────────────

class TestUnloadSequenceUnitUnloadLane:
    def _make(self):
        afc = _make_afc()
        afc._check_extruder_temp = MagicMock(return_value=False)
        afc.save_vars = MagicMock()
        afc.post_unload_macro = None
        lane = _make_afc_lane()
        lane.custom_unload_cmd = None
        lane.unit_obj = MagicMock(spec=["lane_unloading", "unit_unload_lane"])
        hub = MagicMock()
        extruder = MagicMock()
        return afc, lane, hub, extruder

    def test_unit_unload_lane_failure_returns_false(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        lane.unit_obj.unit_unload_lane.return_value = False

        result = afc.unload_sequence(lane, hub, extruder, gcmd=gcmd)

        assert result is False
        lane.unit_obj.unit_unload_lane.assert_called_once_with(lane, extruder, gcmd=gcmd)

    def test_unit_unload_lane_success_does_not_return_false(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        lane.unit_obj.unit_unload_lane.return_value = True
        lane.disable_buffer = MagicMock()
        lane.do_enable = MagicMock()

        result = afc.unload_sequence(lane, hub, extruder, gcmd=gcmd)

        lane.unit_obj.unit_unload_lane.assert_called_once_with(lane, extruder, gcmd=gcmd)
        assert result is True
        lane.disable_buffer.assert_called_once_with()

    def test_lane_unloading_led_activated_before_branch_selection(self):
        # lane_unloading() call was moved to the top of unload_sequence, so
        # it now fires regardless of which unload path is subsequently taken.
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        lane.unit_obj.unit_unload_lane.return_value = False

        afc.unload_sequence(lane, hub, extruder, gcmd=gcmd)

        lane.unit_obj.lane_unloading.assert_called_once_with(lane, gcmd=gcmd)

    def test_check_extruder_temp_runs_before_branch_selection(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        lane.unit_obj.unit_unload_lane.return_value = False

        afc.unload_sequence(lane, hub, extruder, gcmd=gcmd)

        afc._check_extruder_temp.assert_called_once_with(lane)
        afc.afcDeltaTime.log_with_time.assert_not_called()

    def test_check_extruder_temp_true_logs_done_heating(self):
        # When _check_extruder_temp reports it heated the toolhead, the new
        # top-of-function log call must fire before any branch is selected.
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        afc._check_extruder_temp = MagicMock(return_value=True)
        lane.unit_obj.unit_unload_lane.return_value = False

        afc.unload_sequence(lane, hub, extruder, gcmd=gcmd)

        afc.afcDeltaTime.log_with_time.assert_called_once_with("Done heating toolhead")

    def test_no_unit_unload_lane_hook_falls_through_to_default_path(self):
        # Without the unit_unload_lane hook, unload_sequence must take the
        # default toolhead-retract path instead, which returns early via the
        # pre-existing "filament stuck in toolhead" branch.
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        lane.unit_obj = MagicMock(spec=["lane_unloading"])
        afc.tool_cut = False
        afc.form_tip = False
        afc.move_e_pos = MagicMock()
        lane.disable_buffer = MagicMock()
        lane.sync_to_extruder = MagicMock()
        lane.select_lane = MagicMock()
        lane.tool_max_unload_attempts = 0
        lane.get_toolhead_pre_sensor_state.return_value = True
        extruder.tool_start = ""
        extruder.tool_stn_unload = 5
        extruder.tool_end_state = False

        result = afc.unload_sequence(lane, hub, extruder, gcmd=gcmd)

        assert not hasattr(lane.unit_obj, "unit_unload_lane")
        assert result is False
        lane.select_lane.assert_called_once_with(gcmd=gcmd)
        afc.error.handle_lane_failure.assert_called_once()

    def test_default_path_success_calls_lane_loaded_not_lane_tool_unloaded(self):
        """Covers the default toolhead-retract path all the way through to
        finalization, distinct from the early-failure variant above. Also
        locks in that this now calls lane_loaded (not the old lane_tool_unloaded)
        once the lane is safely back at the hub."""
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        lane.unit_obj = MagicMock(
            spec=["lane_unloading", "move_to_hub", "lane_loaded", "return_to_home"])
        afc.tool_cut = False
        afc.form_tip = False
        afc.move_e_pos = MagicMock()
        afc.homing_enabled = False
        lane.disable_buffer = MagicMock()
        lane.sync_to_extruder = MagicMock()
        lane.unsync_to_extruder = MagicMock()
        lane.select_lane = MagicMock()
        lane.move_advanced = MagicMock()
        lane.set_tool_unloaded = MagicMock()
        lane.tool_max_unload_attempts = 5
        lane.get_toolhead_pre_sensor_state.return_value = False
        lane.is_direct_hub = MagicMock(return_value=False)
        lane.unit_obj.move_to_hub.return_value = (None, None, AFCMoveWarning.NONE)
        extruder.tool_start = ""
        extruder.tool_stn_unload = 0
        extruder.tool_end_state = False
        extruder.tool_sensor_after_extruder = 0
        hub.state = False
        hub.cut = False

        result = afc.unload_sequence(lane, hub, extruder, gcmd=gcmd)

        assert result is not False
        lane.unit_obj.lane_loaded.assert_called_once_with(lane, gcmd=gcmd)
        assert lane.status == AFCLaneState.NONE
        assert lane.loaded_to_hub is True


# ── unload_sequence: custom_unload_cmd path runs post_unload_macro ─────────────
# New branch inside the (pre-existing) custom_unload_cmd path: a configured
# post_unload_macro is now run after the custom unload command.

class TestUnloadSequenceCustomCmdPostUnloadMacro:
    def _make(self):
        afc = _make_afc()
        afc._check_extruder_temp = MagicMock(return_value=False)
        afc.save_vars = MagicMock()
        lane = _make_afc_lane()
        lane.custom_unload_cmd = "MY_CUSTOM_UNLOAD"
        lane.unit_obj = MagicMock(spec=["lane_unloading"])
        lane.set_tool_unloaded = MagicMock()
        lane.disable_buffer = MagicMock()
        lane.do_enable = MagicMock()
        hub = MagicMock()
        extruder = MagicMock()
        return afc, lane, hub, extruder

    def test_post_unload_macro_set_runs_macro(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        afc.post_unload_macro = "MY_POST_MACRO"

        afc.unload_sequence(lane, hub, extruder, gcmd=gcmd)

        gcode_calls = [call("MY_CUSTOM_UNLOAD"), call("MY_POST_MACRO")]
        assert afc.gcode.run_script_from_command.call_args_list == gcode_calls
        lane.set_tool_unloaded.assert_called_once_with(normal_toolchange=True, gcmd=gcmd)

    def test_post_unload_macro_none_skips_macro(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        afc.post_unload_macro = None

        afc.unload_sequence(lane, hub, extruder, gcmd=gcmd)

        assert afc.gcode.run_script_from_command.call_args_list == [call("MY_CUSTOM_UNLOAD")]
        lane.set_tool_unloaded.assert_called_once_with(normal_toolchange=True, gcmd=gcmd)


# unload_sequence: a printed tail skips the unload

class TestUnloadSequenceSkipUnload:
    def _make(self):
        afc = _make_afc()
        afc._check_extruder_temp = MagicMock(return_value=False)
        afc.save_vars = MagicMock()
        afc.run_script = MagicMock()
        afc.post_unload_macro = "MY_POST_MACRO"
        lane = _make_afc_lane()
        lane.skip_unload = True
        lane.status = AFCLaneState.TOOL_UNLOADING
        lane.custom_unload_cmd = "MY_CUSTOM_UNLOAD"
        lane.unit_obj = MagicMock(spec=["lane_unloading", "unit_unload_lane"])
        lane.set_tool_unloaded = MagicMock()
        lane.unsync_to_extruder = MagicMock()
        lane.disable_buffer = MagicMock()
        lane.do_enable = MagicMock()
        return afc, lane, MagicMock(), MagicMock()

    def test_detaches_the_lane_from_the_extruder(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()

        afc.unload_sequence(lane, hub, extruder, gcmd=gcmd)

        lane.unsync_to_extruder.assert_called_once_with(gcmd=gcmd)

    def test_marks_the_tool_unloaded_and_succeeds(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()

        result = afc.unload_sequence(lane, hub, extruder, gcmd=gcmd)

        assert result is True
        lane.set_tool_unloaded.assert_called_once_with(normal_toolchange=True, gcmd=gcmd)
        assert lane.status == AFCLaneState.NONE
        assert afc.save_vars.call_count == 2

    def test_runs_only_the_post_unload_macro(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()

        afc.unload_sequence(lane, hub, extruder, gcmd=gcmd)

        afc.run_script.assert_called_once_with("MY_POST_MACRO", gcmd=gcmd)
        lane.unit_obj.unit_unload_lane.assert_not_called()

    def test_runs_nothing_without_a_post_unload_macro(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        afc.post_unload_macro = None

        afc.unload_sequence(lane, hub, extruder, gcmd=gcmd)

        afc.run_script.assert_not_called()

    def test_still_lights_the_led_and_shuts_the_lane_down(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()

        afc.unload_sequence(lane, hub, extruder, gcmd=gcmd)

        lane.unit_obj.lane_unloading.assert_called_once_with(lane, gcmd=gcmd)
        lane.disable_buffer.assert_called_once_with()
        lane.do_enable.assert_called_once_with(False)


# unload_sequence: a change that comes while the tail is still in the path

class TestUnloadSequenceMidTail:
    def _make(self, purged=True):
        afc = _make_afc()
        afc._check_extruder_temp = MagicMock(return_value=False)
        afc.save_vars = MagicMock()
        afc.run_script = MagicMock()
        afc.post_unload_macro = "MY_POST_MACRO"
        lane = _make_afc_lane()
        lane.tail_pending = True
        lane.skip_unload = False
        lane.custom_unload_cmd = "MY_CUSTOM_UNLOAD"
        lane.unit_obj = MagicMock(spec=["lane_unloading", "unit_unload_lane"])
        lane.purge_tail = MagicMock(return_value=purged)
        lane.set_tool_unloaded = MagicMock()
        lane.unsync_to_extruder = MagicMock()
        lane.disable_buffer = MagicMock()
        lane.do_enable = MagicMock()
        return afc, lane, MagicMock(), MagicMock()

    def test_purges_the_tail_then_skips_the_unload(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()

        result = afc.unload_sequence(lane, hub, extruder, gcmd=gcmd)

        assert result is True
        lane.purge_tail.assert_called_once_with(gcmd=gcmd)
        lane.set_tool_unloaded.assert_called_once_with(normal_toolchange=True, gcmd=gcmd)
        lane.unsync_to_extruder.assert_called_once_with(gcmd=gcmd)
        afc.run_script.assert_called_once_with("MY_POST_MACRO", gcmd=gcmd)
        lane.unit_obj.unit_unload_lane.assert_not_called()

    def test_a_failed_purge_stops_the_unload(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make(purged=False)

        result = afc.unload_sequence(lane, hub, extruder, gcmd=gcmd)

        assert result is False
        lane.set_tool_unloaded.assert_not_called()
        lane.disable_buffer.assert_not_called()
        afc.run_script.assert_not_called()

    def test_a_tail_already_printed_is_not_purged_again(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        lane.skip_unload = True

        result = afc.unload_sequence(lane, hub, extruder, gcmd=gcmd)

        assert result is True
        lane.purge_tail.assert_not_called()
        lane.set_tool_unloaded.assert_called_once_with(normal_toolchange=True, gcmd=gcmd)

    def test_no_tail_pending_unloads_as_usual(self):
        gcmd = MagicMock()
        afc, lane, hub, extruder = self._make()
        lane.tail_pending = False

        afc.unload_sequence(lane, hub, extruder, gcmd=gcmd)

        lane.purge_tail.assert_not_called()
        afc.run_script.assert_any_call("MY_CUSTOM_UNLOAD", gcmd=gcmd)

# ── _set_display_status ──────────────────────────────────────────────────────

class TestSetDisplayStatus:
    def test_noop_when_display_hook_not_configured(self):
        gcmd = MagicMock()
        afc_obj = _make_afc()
        afc_obj._set_display_status('pushing', True, gcmd=gcmd)
        afc_obj.gcode.run_script_from_command.assert_not_called()

    def test_calls_display_status_macro_when_configured(self):
        gcmd = MagicMock()
        afc_obj = _make_afc()
        afc_obj.printer.objects['gcode_macro _AFC_DISPLAY_STATUS'] = MagicMock()

        afc_obj._set_display_status('pushing', True, gcmd=gcmd)

        afc_obj.gcode.run_script_from_command.assert_called_once_with(
            "_AFC_DISPLAY_STATUS VARIABLE=pushing VALUE=True")

    def test_sends_false_value(self):
        gcmd = MagicMock()
        afc_obj = _make_afc()
        afc_obj.printer.objects['gcode_macro _AFC_DISPLAY_STATUS'] = MagicMock()

        afc_obj._set_display_status('retraction', False, gcmd=gcmd)

        afc_obj.gcode.run_script_from_command.assert_called_once_with(
            "_AFC_DISPLAY_STATUS VARIABLE=retraction VALUE=False")

    def test_exception_from_macro_does_not_propagate(self):
        """A broken user _AFC_DISPLAY_STATUS macro must not abort the tool change."""
        gcmd = MagicMock()
        afc_obj = _make_afc()
        afc_obj.printer.objects['gcode_macro _AFC_DISPLAY_STATUS'] = MagicMock()
        afc_obj.gcode.run_script_from_command.side_effect = Exception("macro exploded")

        afc_obj._set_display_status('pushing', True, gcmd=gcmd)  # must not raise

        debug_msgs = [m for lvl, m in afc_obj.logger.messages if lvl == "debug"]
        assert any("_AFC_DISPLAY_STATUS" in m for m in debug_msgs)


# ── TOOL_LOAD / TOOL_UNLOAD: display status lifecycle (real callers) ────────────
# TestSetDisplayStatus above only covers _set_display_status in isolation. These
# exercise it through the actual TOOL_LOAD/TOOL_UNLOAD entry points, across
# success, failure, and exception paths in the wrapped load_sequence/unload_sequence.

def _recorder(events, label, return_value=None, exc=None):
    """Returns a side_effect callable that appends `label` to the shared
    `events` list, then returns return_value or raises exc - lets a test
    assert the real operation actually ran *between* the display-status
    True/False calls, not just that True preceded False."""
    def _side_effect(*args, **kwargs):
        events.append(label)
        if exc is not None:
            raise exc
        return return_value
    return _side_effect


class TestToolLoadDisplayStatusLifecycle:
    def _make(self):
        afc = _make_afc()
        afc.verify_macro_positions = MagicMock(return_value=False)
        afc.save_vars = MagicMock()
        afc.spool = MagicMock()
        afc.afc_stats = MagicMock()
        afc.do_poop_kick_wipe = MagicMock()
        afc.capture_toolhead_temp = MagicMock(return_value=100)
        afc.restore_toolhead_temp = MagicMock()
        afc.function.get_current_lane.return_value = None
        lane = _make_afc_lane()
        lane.extruder_obj.lane_loaded = lane.name
        lane.spool_id = None
        lane.get_td1_data_load = MagicMock()
        lane.lane_load_count = MagicMock()
        lane.hub_obj = MagicMock()
        lane.hub_obj.state = False
        lane.hub_obj.is_virtual_pin.return_value = False
        lane._load_state = True
        lane.need_purge = False
        afc.lanes[lane.name] = lane

        events = []
        afc._set_display_status = MagicMock(
            side_effect=lambda var, val, gcmd=None: events.append(('display', var, val)))
        return afc, lane, events

    def test_pushing_true_then_false_around_successful_load(self):
        gcmd = MagicMock()
        afc, lane, events = self._make()
        afc.load_sequence = MagicMock(side_effect=_recorder(events, 'load_sequence', return_value=True))

        assert afc.TOOL_LOAD(lane, gcmd=gcmd)

        assert events == [
            ('display', 'pushing', True), 'load_sequence', ('display', 'pushing', False)]

    def test_pushing_false_still_called_when_load_fails(self):
        gcmd = MagicMock()
        afc, lane, events = self._make()
        afc.load_sequence = MagicMock(side_effect=_recorder(events, 'load_sequence', return_value=False))

        assert not afc.TOOL_LOAD(lane, gcmd=gcmd)

        assert events == [
            ('display', 'pushing', True), 'load_sequence', ('display', 'pushing', False)]

    def test_pushing_false_still_called_when_load_raises(self):
        gcmd = MagicMock()
        afc, lane, events = self._make()
        afc.load_sequence = MagicMock(side_effect=_recorder(events, 'load_sequence', exc=Exception("boom")))

        with pytest.raises(Exception):
            afc.TOOL_LOAD(lane, gcmd=gcmd)

        assert events == [
            ('display', 'pushing', True), 'load_sequence', ('display', 'pushing', False)]

    def test_retract_reset_after_purge(self):
        gcmd = MagicMock()
        afc, lane, events = self._make()
        afc.load_sequence = MagicMock(return_value=True)
        afc.do_poop_kick_wipe.side_effect = _recorder(events, 'purge')
        afc.function.reset_snapmaker_retract.side_effect = _recorder(events, 'reset')

        assert afc.TOOL_LOAD(lane, gcmd=gcmd)

        afc.function.reset_snapmaker_retract.assert_called_once_with(lane)
        assert events[-2:] == ['purge', 'reset']

    def test_retract_not_reset_when_load_fails(self):
        afc, lane, _ = self._make()
        afc.load_sequence = MagicMock(return_value=False)

        assert not afc.TOOL_LOAD(lane, gcmd=MagicMock())

        afc.function.reset_snapmaker_retract.assert_not_called()

    def test_load_to_gears_does_not_reset_retract(self):
        afc, lane, _ = self._make()
        afc.load_sequence = MagicMock(return_value=True)

        assert afc.TOOL_LOAD(lane, load_to_gears=True, gcmd=MagicMock())

        afc.function.reset_snapmaker_retract.assert_not_called()

    def test_load_to_gears_skips_purge_post_load_and_statistics(self):
        gcmd = MagicMock()
        afc, lane, events = self._make()
        afc.post_load_macro = "POST_LOAD"
        afc.load_sequence = MagicMock(return_value=True)

        assert afc.TOOL_LOAD(lane, load_to_gears=True, gcmd=gcmd)

        afc.load_sequence.assert_called_once_with(
            lane, lane.hub_obj, lane.extruder_obj, True, gcmd=gcmd)
        lane.espooler.do_assist_move.assert_not_called()
        afc.do_poop_kick_wipe.assert_not_called()
        lane.get_td1_data_load.assert_not_called()
        lane.extruder_obj.estats.tc_tool_load.increase_count.assert_not_called()
        lane.lane_load_count.increase_count.assert_not_called()
        lane.espooler.stats.update_database.assert_not_called()
        afc.gcode.run_script_from_command.assert_not_called()

    def test_normal_load_keeps_purge_post_load_and_statistics(self):
        gcmd = MagicMock()
        afc, lane, events = self._make()
        afc.post_load_macro = "POST_LOAD"
        afc.load_sequence = MagicMock(return_value=True)

        assert afc.TOOL_LOAD(lane, gcmd=gcmd)

        afc.load_sequence.assert_called_once_with(
            lane, lane.hub_obj, lane.extruder_obj, False, gcmd=gcmd)
        lane.espooler.do_assist_move.assert_called_once_with()
        afc.do_poop_kick_wipe.assert_called_once_with(
            cur_lane=lane, cur_extruder=lane.extruder_obj, purge_length=None, gcmd=gcmd)
        lane.get_td1_data_load.assert_called_once_with()
        lane.extruder_obj.estats.tc_tool_load.increase_count.assert_called_once_with()
        lane.lane_load_count.increase_count.assert_called_once_with()
        lane.espooler.stats.update_database.assert_called_once_with()
        afc.gcode.run_script_from_command.assert_called_once_with("POST_LOAD")

    def test_restore_temp_default_restores_toolhead_temp(self) -> None:
        """Independent coverage of the `if restore_temp:` True side (the
        default) of the finally block wrapping load_sequence."""
        gcmd = MagicMock()
        afc, lane, events = self._make()
        afc.load_sequence = MagicMock(return_value=True)

        assert afc.TOOL_LOAD(lane, gcmd=gcmd)

        afc.restore_toolhead_temp.assert_called_once_with(100)

    def test_restore_temp_false_skips_restoring_toolhead_temp(self) -> None:
        """Independent coverage of the `if restore_temp:` False side: the
        calibration macros pass restore_temp=False since they (or the
        caller doing the restore) manage temperature separately."""
        gcmd = MagicMock()
        afc, lane, events = self._make()
        afc.load_sequence = MagicMock(return_value=True)

        assert afc.TOOL_LOAD(lane, restore_temp=False, gcmd=gcmd)

        afc.restore_toolhead_temp.assert_not_called()


class TestToolUnloadDisplayStatusLifecycle:
    def _make(self):
        afc = _make_afc()
        afc.verify_macro_positions = MagicMock(return_value=False)
        afc.save_vars = MagicMock()
        afc.afc_stats = MagicMock()
        afc.capture_toolhead_temp = MagicMock(return_value=100)
        afc.restore_toolhead_temp = MagicMock()
        afc.gcode_move = MagicMock()
        afc.gcode_move.last_position = [0.0, 0.0, 0.0, 0.0]
        afc.z_hop = 5
        afc.move_z_pos = MagicMock()
        lane = _make_afc_lane()
        lane.hub = "PB1"
        afc.function.get_current_lane.return_value = lane.name
        afc.lanes[lane.name] = lane

        events = []
        afc._set_display_status = MagicMock(
            side_effect=lambda var, val, gcmd=None: events.append(('display', var, val)))
        return afc, lane, events

    def test_retraction_true_then_false_around_successful_unload(self):
        gcmd = MagicMock()
        afc, lane, events = self._make()
        afc.unload_sequence = MagicMock(side_effect=_recorder(events, 'unload_sequence', return_value=True))

        assert afc.TOOL_UNLOAD(lane, force_unload=True, gcmd=gcmd)

        assert events == [
            ('display', 'retraction', True), 'unload_sequence', ('display', 'retraction', False)]

    def test_retraction_false_still_called_when_unload_fails(self):
        gcmd = MagicMock()
        afc, lane, events = self._make()
        afc.unload_sequence = MagicMock(side_effect=_recorder(events, 'unload_sequence', return_value=False))

        assert not afc.TOOL_UNLOAD(lane, force_unload=True, gcmd=gcmd)

        assert events == [
            ('display', 'retraction', True), 'unload_sequence', ('display', 'retraction', False)]

    def test_retraction_false_still_called_when_unload_raises(self):
        gcmd = MagicMock()
        afc, lane, events = self._make()
        afc.unload_sequence = MagicMock(side_effect=_recorder(events, 'unload_sequence', exc=Exception("boom")))

        with pytest.raises(Exception):
            afc.TOOL_UNLOAD(lane, force_unload=True, gcmd=gcmd)

        assert events == [
            ('display', 'retraction', True), 'unload_sequence', ('display', 'retraction', False)]

    def test_restore_temp_default_restores_toolhead_temp(self) -> None:
        """Independent coverage of the `if restore_temp:` True side (the
        default) of the finally block wrapping unload_sequence."""
        gcmd = MagicMock()
        afc, lane, events = self._make()
        afc.unload_sequence = MagicMock(return_value=True)

        assert afc.TOOL_UNLOAD(lane, force_unload=True, gcmd=gcmd)

        afc.restore_toolhead_temp.assert_called_once_with(100)

    def test_restore_temp_false_skips_restoring_toolhead_temp(self) -> None:
        """Independent coverage of the `if restore_temp:` False side: the
        calibration macros pass restore_temp=False."""
        gcmd = MagicMock()
        afc, lane, events = self._make()
        afc.unload_sequence = MagicMock(return_value=True)

        assert afc.TOOL_UNLOAD(lane, force_unload=True, restore_temp=False, gcmd=gcmd)

        afc.restore_toolhead_temp.assert_not_called()

    def test_z_hop_is_passed_without_changing_the_gcode_position(self) -> None:
        """move_z_pos compares the lift with the current height, so TOOL_UNLOAD must not raise
        gcode_move.last_position itself before the call."""
        gcmd = MagicMock()
        afc, lane, events = self._make()
        afc.gcode_move.last_position = [10.0, 20.0, 3.0, 0.0]
        z_at_call = []
        afc.move_z_pos.side_effect = (
            lambda *args, **kwargs: z_at_call.append(afc.gcode_move.last_position[2]))
        afc.unload_sequence = MagicMock(return_value=True)

        assert afc.TOOL_UNLOAD(lane, force_unload=True, gcmd=gcmd)

        afc.move_z_pos.assert_called_once_with(3.0 + 5, "Tool_Unload quick pull",
                                               wait_moves=True)
        assert z_at_call == [3.0]


class TestToolUnload_CurLaneNoneAfterToolSwap:
    """Regression test for GH #773: a tool_swap triggered inside TOOL_UNLOAD (because
    the active extruder differs from the lane's extruder) can leave cur_lane as None
    when the newly active extruder reports nothing loaded. The unload block must not
    dereference cur_lane in that case."""

    def _make(self):
        afc, lane, _ = TestToolUnloadDisplayStatusLifecycle()._make()
        lane.extruder_obj.th_extruder_name = "extruder1"
        lane.tool_swap = MagicMock()
        afc.function.get_current_extruder.return_value = "extruder0"
        empty_extruder = MagicMock()
        empty_extruder.lane_loaded = None
        afc.function.get_current_extruder_obj.return_value = empty_extruder
        afc.unload_sequence = MagicMock(return_value=True)
        return afc, lane

    def test_no_attribute_error_and_unload_sequence_skipped(self):
        afc, lane = self._make()

        result = afc.TOOL_UNLOAD(lane, force_unload=False, gcmd=MagicMock())

        assert result is True
        lane.tool_swap.assert_called_once()
        afc.unload_sequence.assert_not_called()

    def test_failed_swap_returns_false_without_unloading(self):
        afc, lane = self._make()
        lane.tool_swap.return_value = False

        result = afc.TOOL_UNLOAD(lane, force_unload=False, gcmd=MagicMock())

        assert result is False
        afc.unload_sequence.assert_not_called()

    def test_state_is_idle_after_no_lane_path(self):
        afc, lane = self._make()
        afc.TOOL_UNLOAD(lane, force_unload=False, gcmd=MagicMock())
        assert afc.current_state == State.IDLE

    def test_unload_sequence_still_runs_when_cur_lane_survives_swap(self):
        """Control: when the post-swap extruder DOES still have a lane loaded,
        cur_lane is resolved (not None) and the unload block runs as before."""
        afc, lane = self._make()
        survivor_lane = _make_afc_lane("AFC_stepper lane_survivor")
        survivor_extruder = MagicMock()
        survivor_extruder.lane_loaded = survivor_lane.name
        afc.function.get_current_extruder_obj.return_value = survivor_extruder
        afc.function.get_current_lane_obj.return_value = survivor_lane

        result = afc.TOOL_UNLOAD(lane, force_unload=False, gcmd=MagicMock())

        assert result is True
        afc.unload_sequence.assert_called_once()


class TestToolLoadFailureState:
    """TOOL_LOAD leaves LOADING when load_sequence fails without pausing."""

    def _make(self):
        return TestToolLoadDisplayStatusLifecycle()._make()

    def test_unpaused_failure_returns_state_to_idle(self):
        gcmd = MagicMock()
        afc, lane, _ = self._make()
        afc.load_sequence = MagicMock(return_value=False)

        assert not afc.TOOL_LOAD(lane, gcmd=gcmd)

        assert afc.current_state == State.IDLE

    def test_paused_failure_keeps_error_state(self):
        gcmd = MagicMock()
        afc, lane, _ = self._make()

        def fail_with_pause(*args, **kwargs):
            afc.current_state = State.ERROR
            return False
        afc.load_sequence = MagicMock(side_effect=fail_with_pause)

        assert not afc.TOOL_LOAD(lane, gcmd=gcmd)

        assert afc.current_state == State.ERROR

    def test_state_is_loading_while_load_sequence_runs(self):
        gcmd = MagicMock()
        afc, lane, _ = self._make()
        seen = []
        afc.load_sequence = MagicMock(
            side_effect=lambda *args, **kwargs: seen.append(afc.current_state) or False)

        assert not afc.TOOL_LOAD(lane, gcmd=gcmd)

        assert seen == [State.LOADING]
        assert afc.current_state == State.IDLE


class TestToolUnloadFailureState:
    """TOOL_UNLOAD leaves UNLOADING when unload_sequence fails without pausing."""

    def _make(self):
        return TestToolUnloadDisplayStatusLifecycle()._make()

    def test_unpaused_failure_returns_state_to_idle(self):
        gcmd = MagicMock()
        afc, lane, _ = self._make()
        afc.unload_sequence = MagicMock(return_value=False)

        assert not afc.TOOL_UNLOAD(lane, force_unload=True, gcmd=gcmd)

        assert afc.current_state == State.IDLE

    def test_paused_failure_keeps_error_state(self):
        gcmd = MagicMock()
        afc, lane, _ = self._make()

        def fail_with_pause(*args, **kwargs):
            afc.current_state = State.ERROR
            return False
        afc.unload_sequence = MagicMock(side_effect=fail_with_pause)

        assert not afc.TOOL_UNLOAD(lane, force_unload=True, gcmd=gcmd)

        assert afc.current_state == State.ERROR

    def test_state_is_unloading_while_unload_sequence_runs(self):
        gcmd = MagicMock()
        afc, lane, _ = self._make()
        seen = []
        afc.unload_sequence = MagicMock(
            side_effect=lambda *args, **kwargs: seen.append(afc.current_state) or False)

        assert not afc.TOOL_UNLOAD(lane, force_unload=True, gcmd=gcmd)

        assert seen == [State.UNLOADING]
        assert afc.current_state == State.IDLE


class TestBypassUnloadDisplayStatus:
    """The manual bypass-unload path (_check_bypass) doesn't go through
    TOOL_UNLOAD's normal unload_sequence wrapping, so it needs its own
    retraction True/False pair around RENAMED_UNLOAD_FILAMENT."""

    def _make(self):
        afc = _make_afc()
        afc.RENAMED_UNLOAD_FILAMENT = "_AFC_RENAMED_UNLOAD_FILAMENT_"
        afc.get_bypass_state = MagicMock(return_value=True)

        events = []
        afc._set_display_status = MagicMock(
            side_effect=lambda var, val, gcmd=None: events.append(('display', var, val)))
        return afc, events

    def test_retraction_true_then_false_around_bypass_unload(self):
        gcmd = MagicMock()
        afc, events = self._make()
        afc.gcode.run_script_from_command = MagicMock(
            side_effect=_recorder(events, 'run_script'))

        result = afc._check_bypass(unload=True, gcmd=gcmd)

        assert result is True
        assert events == [
            ('display', 'retraction', True), 'run_script', ('display', 'retraction', False)]
        afc.gcode.run_script_from_command.assert_called_once_with(afc.RENAMED_UNLOAD_FILAMENT)

    def test_retraction_false_still_called_when_bypass_unload_raises(self):
        # _check_bypass has an outer bare except that swallows exceptions and
        # returns False - the inner finally must still fire before that happens.
        gcmd = MagicMock()
        afc, events = self._make()
        afc.gcode.run_script_from_command = MagicMock(
            side_effect=_recorder(events, 'run_script', exc=Exception("boom")))

        result = afc._check_bypass(unload=True, gcmd=gcmd)

        assert result is False
        assert events == [
            ('display', 'retraction', True), 'run_script', ('display', 'retraction', False)]


# ── LANE_UNLOAD: eject paths and refusal reporting ────────────────────────────

def _make_afc_for_lane_unload(lane_name="lane1", lane_loaded=None, standalone=False):
    """
    Build an afc plus a lane wired for LANE_UNLOAD.

    :param lane_name: name of the lane being ejected
    :param lane_loaded: value of extruder_obj.lane_loaded
    :param standalone: return value of extruder_obj.is_standalone()
    :return type: tuple of (afc, AFCLane)
    """
    obj = _make_afc()
    obj.save_vars = MagicMock()
    obj.spool = MagicMock()

    cur_lane = _make_afc_lane(f"AFC_stepper {lane_name}")
    cur_lane.extruder_obj.lane_loaded = lane_loaded
    cur_lane.extruder_obj.is_standalone = MagicMock(return_value=standalone)
    cur_lane.extruder_obj.tool_stn_unload = 25.0
    cur_lane.status = AFCLaneState.LOADED
    obj.lanes[lane_name] = cur_lane
    return obj, cur_lane


class TestLaneUnload:
    # ── arm 1: lane is not in the toolhead and the extruder is not standalone ──

    def test_ejects_when_lane_not_loaded_and_not_standalone(self):
        gcmd = MagicMock()
        obj, cur_lane = _make_afc_for_lane_unload(lane_loaded="lane2", standalone=False)
        obj.LANE_UNLOAD(cur_lane, gcmd=gcmd)
        cur_lane.unit_obj.eject_lane.assert_called_once_with(cur_lane, gcmd=gcmd)
        assert cur_lane.status == AFCLaneState.NONE
        assert cur_lane.loaded_to_hub is False

    def test_eject_clears_spool_and_returns_home(self):
        gcmd = MagicMock()
        obj, cur_lane = _make_afc_for_lane_unload(lane_loaded="lane2", standalone=False)
        obj.LANE_UNLOAD(cur_lane, gcmd=gcmd)
        obj.spool.set_spoolID.assert_called_once_with(cur_lane, None, gcmd=gcmd)
        cur_lane.unit_obj.return_to_home.assert_called_once()
        cur_lane.unit_obj.lane_unloading.assert_called_once_with(cur_lane, gcmd=gcmd)
        cur_lane.unit_obj.lane_unloaded.assert_called_once_with(cur_lane, gcmd=gcmd)

    def test_eject_logs_completion_only(self):
        gcmd = MagicMock()
        obj, cur_lane = _make_afc_for_lane_unload(lane_loaded="lane2", standalone=False)
        obj.LANE_UNLOAD(cur_lane, gcmd=gcmd)
        assert obj.logger.messages == [("info", "LANE lane1 eject done")]

    # ── arm 2: standalone extruder with a lane loaded ──────────────────────────

    def test_standalone_with_lane_loaded_runs_unload_sequence(self):
        gcmd = MagicMock()
        obj, cur_lane = _make_afc_for_lane_unload(lane_loaded="lane2", standalone=True)
        obj.LANE_UNLOAD(cur_lane, gcmd=gcmd)
        cur_lane.extruder_obj.load_unload_sequence.assert_called_once_with(-25.0, gcmd=gcmd)
        assert cur_lane.status == AFCLaneState.EJECTING
        cur_lane.unit_obj.eject_lane.assert_not_called()

    def test_standalone_with_lane_loaded_logs_nothing(self):
        gcmd = MagicMock()
        obj, cur_lane = _make_afc_for_lane_unload(lane_loaded="lane2", standalone=True)
        obj.LANE_UNLOAD(cur_lane, gcmd=gcmd)
        assert obj.logger.messages == []

    # ── arm 3: the lane is the one loaded in the toolhead ──────────────────────

    def test_lane_in_toolhead_refuses_and_warns(self):
        gcmd = MagicMock()
        obj, cur_lane = _make_afc_for_lane_unload(lane_loaded="lane1", standalone=False)
        obj.LANE_UNLOAD(cur_lane, gcmd=gcmd)
        assert obj.logger.messages == [
            ("warning", "LANE lane1 is loaded in toolhead, can't unload. Run TOOL_UNLOAD first.")]

    def test_lane_in_toolhead_does_not_eject(self):
        gcmd = MagicMock()
        obj, cur_lane = _make_afc_for_lane_unload(lane_loaded="lane1", standalone=False)
        obj.LANE_UNLOAD(cur_lane, gcmd=gcmd)
        cur_lane.unit_obj.eject_lane.assert_not_called()
        cur_lane.extruder_obj.load_unload_sequence.assert_not_called()
        assert cur_lane.status == AFCLaneState.LOADED

    # ── arm 4: standalone extruder with nothing loaded (previously silent) ─────

    def test_standalone_without_lane_loaded_warns(self):
        gcmd = MagicMock()
        obj, cur_lane = _make_afc_for_lane_unload(lane_loaded=None, standalone=True)
        obj.LANE_UNLOAD(cur_lane, gcmd=gcmd)
        assert obj.logger.messages == [
            ("warning", "LANE lane1 not ejected: standalone extruder reports no lane loaded.")]

    def test_standalone_without_lane_loaded_does_not_eject(self):
        gcmd = MagicMock()
        obj, cur_lane = _make_afc_for_lane_unload(lane_loaded=None, standalone=True)
        obj.LANE_UNLOAD(cur_lane, gcmd=gcmd)
        cur_lane.unit_obj.eject_lane.assert_not_called()
        cur_lane.extruder_obj.load_unload_sequence.assert_not_called()
        assert cur_lane.status == AFCLaneState.LOADED

    # ── first condition: each variable independently gates arm 1 ──────────────

    def test_name_differs_alone_does_not_eject_when_standalone(self):
        """name != lane_loaded is not enough: standalone must also be false."""
        gcmd = MagicMock()
        obj, cur_lane = _make_afc_for_lane_unload(lane_loaded="lane2", standalone=True)
        obj.LANE_UNLOAD(cur_lane, gcmd=gcmd)
        cur_lane.unit_obj.eject_lane.assert_not_called()

    def test_not_standalone_alone_does_not_eject_when_name_matches(self):
        """not standalone is not enough: the name must also differ from lane_loaded."""
        gcmd = MagicMock()
        obj, cur_lane = _make_afc_for_lane_unload(lane_loaded="lane1", standalone=False)
        obj.LANE_UNLOAD(cur_lane, gcmd=gcmd)
        cur_lane.unit_obj.eject_lane.assert_not_called()

    # ── second condition: each variable independently gates arm 2 ─────────────

    def test_standalone_alone_does_not_run_unload_sequence(self):
        """is_standalone() is not enough: lane_loaded must also be truthy."""
        gcmd = MagicMock()
        obj, cur_lane = _make_afc_for_lane_unload(lane_loaded=None, standalone=True)
        obj.LANE_UNLOAD(cur_lane, gcmd=gcmd)
        cur_lane.extruder_obj.load_unload_sequence.assert_not_called()

    def test_lane_loaded_alone_does_not_run_unload_sequence(self):
        """A truthy lane_loaded is not enough: the extruder must also be standalone."""
        gcmd = MagicMock()
        obj, cur_lane = _make_afc_for_lane_unload(lane_loaded="lane2", standalone=False)
        obj.LANE_UNLOAD(cur_lane, gcmd=gcmd)
        cur_lane.extruder_obj.load_unload_sequence.assert_not_called()

    # ── state transitions ─────────────────────────────────────────────────────

    @pytest.mark.parametrize("lane_loaded,standalone", [
        ("lane2", False),   # arm 1
        ("lane2", True),    # arm 2
        ("lane1", False),   # arm 3
        (None, True),       # arm 4
    ])
    def test_state_returns_to_idle_on_every_arm(self, lane_loaded, standalone):
        gcmd = MagicMock()
        obj, cur_lane = _make_afc_for_lane_unload(
            lane_loaded=lane_loaded, standalone=standalone)
        obj.current_state = State.INIT
        obj.LANE_UNLOAD(cur_lane, gcmd=gcmd)
        assert obj.current_state == State.IDLE

    def test_state_is_ejecting_while_unit_eject_runs(self):
        """current_state is EJECTING_LANE for the duration, not just at the end."""
        gcmd = MagicMock()
        obj, cur_lane = _make_afc_for_lane_unload(lane_loaded="lane2", standalone=False)
        seen = []
        cur_lane.unit_obj.eject_lane = MagicMock(
            side_effect=lambda _lane, gcmd=None: seen.append(obj.current_state))
        obj.LANE_UNLOAD(cur_lane, gcmd=gcmd)
        assert seen == [State.EJECTING_LANE]


# ── save_vars / background var-file writer ─────────────────────────────────────

def _make_afc_for_save_vars(prep_done=True):
    """Build an afc instance wired up for save_vars(), with the write queue
    mocked so tests can inspect what gets enqueued without touching disk."""
    obj = _make_afc()
    obj.VarFile = "/tmp/AFC_test_var"
    obj.prep_done = prep_done
    obj.function.get_current_lane = MagicMock(return_value="lane1")
    obj._var_write_queue = MagicMock()

    lane = MagicMock()
    lane.name = "lane1"
    lane.get_status.return_value = {"map": ["T0"]}
    unit = MagicMock()
    unit.name = "Turtle_1"
    unit.persist_active_tool = False
    unit.lanes = {"lane1": lane}
    obj.units = {"Turtle_1": unit}
    obj.lanes = {"lane1": lane}

    extruder = MagicMock()
    extruder.name = "extruder"
    extruder.lane_loaded = "lane1"
    obj.tools = {"extruder": extruder}
    obj.get_bypass_state = MagicMock(return_value=False)
    return obj


class TestSaveVars:
    def test_returns_early_when_prep_not_done(self):
        obj = _make_afc_for_save_vars(prep_done=False)
        obj.save_vars()
        obj._var_write_queue.put_nowait.assert_not_called()

    def test_enqueues_snapshot_when_prep_done(self):
        obj = _make_afc_for_save_vars(prep_done=True)
        obj.save_vars()
        obj._var_write_queue.put_nowait.assert_called_once()

    def test_enqueued_snapshot_has_expected_lane_and_system_data(self):
        obj = _make_afc_for_save_vars(prep_done=True)
        obj.save_vars()
        data = obj._var_write_queue.put_nowait.call_args[0][0]
        assert data["Turtle_1"]["lane1"] == {"map": ["T0"]}
        assert data["system"]["current_load"] == "lane1"
        assert data["system"]["num_units"] == 1
        assert data["system"]["num_lanes"] == 1
        assert data["system"]["num_extruders"] == 1
        assert data["system"]["bypass"] == {"enabled": False}
        assert data["system"]["extruders"]["extruder"]["lane_loaded"] == "lane1"

    def test_does_not_touch_disk_directly(self):
        """The actual write must happen on the background thread, not inline."""
        obj = _make_afc_for_save_vars(prep_done=True)
        with patch("builtins.open") as mock_open:
            obj.save_vars()
        mock_open.assert_not_called()


class TestSaveVarsMountedTool:
    def _add_toolchanger(self, obj, active_tool):
        unit = MagicMock()
        unit.name = "ATC"
        unit.persist_active_tool = True
        unit.lanes = {}
        unit.mounted_tool_name.return_value = active_tool
        obj.units["ATC"] = unit
        return unit

    def test_the_mounted_tool_is_saved_under_system(self):
        obj = _make_afc_for_save_vars(prep_done=True)
        self._add_toolchanger(obj, "extruder1")
        obj.save_vars()
        data = obj._var_write_queue.put_nowait.call_args[0][0]
        assert data["system"]["toolchangers"] == {"ATC": {"mounted_tool": "extruder1"}}

    def test_no_active_tool_is_saved_as_none(self):
        obj = _make_afc_for_save_vars(prep_done=True)
        self._add_toolchanger(obj, None)
        obj.save_vars()
        data = obj._var_write_queue.put_nowait.call_args[0][0]
        assert data["system"]["toolchangers"] == {"ATC": {"mounted_tool": None}}

    def test_units_that_do_not_persist_the_tool_add_no_key(self):
        obj = _make_afc_for_save_vars(prep_done=True)
        obj.save_vars()
        data = obj._var_write_queue.put_nowait.call_args[0][0]
        assert "toolchangers" not in data["system"]

    def test_only_persisting_units_are_listed(self):
        obj = _make_afc_for_save_vars(prep_done=True)
        self._add_toolchanger(obj, "e0")
        obj.save_vars()
        data = obj._var_write_queue.put_nowait.call_args[0][0]
        assert list(data["system"]["toolchangers"]) == ["ATC"]

    def test_the_tool_is_not_saved_before_prep_is_done(self):
        obj = _make_afc_for_save_vars(prep_done=False)
        self._add_toolchanger(obj, None)
        obj.save_vars()
        obj._var_write_queue.put_nowait.assert_not_called()


class TestSaveVarsVirtualToolStart:
    """Covers the `getattr(cur_extruder, "tool_start", None) == "virtual"` branch
    that adds a `virtual_tool_start` entry to the persisted extruder snapshot."""

    def test_virtual_sensor_adds_virtual_tool_start_key(self):
        obj = _make_afc_for_save_vars(prep_done=True)
        obj.tools["extruder"].tool_start = "virtual"
        obj.tools["extruder"].tool_start_state = True

        obj.save_vars()

        data = obj._var_write_queue.put_nowait.call_args[0][0]
        assert data["system"]["extruders"]["extruder"]["virtual_tool_start"] is True

    def test_virtual_sensor_state_false(self):
        """Covers `bool(cur_extruder.tool_start_state)` with a falsy state."""
        obj = _make_afc_for_save_vars(prep_done=True)
        obj.tools["extruder"].tool_start = "virtual"
        obj.tools["extruder"].tool_start_state = False

        obj.save_vars()

        data = obj._var_write_queue.put_nowait.call_args[0][0]
        assert data["system"]["extruders"]["extruder"]["virtual_tool_start"] is False

    def test_non_virtual_sensor_omits_key(self):
        """Covers the `== "virtual"` guard's False branch for a real hardware pin."""
        obj = _make_afc_for_save_vars(prep_done=True)
        obj.tools["extruder"].tool_start = "^PD3"

        obj.save_vars()

        data = obj._var_write_queue.put_nowait.call_args[0][0]
        assert "virtual_tool_start" not in data["system"]["extruders"]["extruder"]

    def test_missing_tool_start_attribute_omits_key(self):
        """Covers the `getattr(..., None)` default for extruders with no
        tool_start attribute at all."""
        obj = _make_afc_for_save_vars(prep_done=True)
        del obj.tools["extruder"].tool_start

        obj.save_vars()

        data = obj._var_write_queue.put_nowait.call_args[0][0]
        assert "virtual_tool_start" not in data["system"]["extruders"]["extruder"]


class TestWriteVarsSnapshot:
    def test_writes_json_to_var_file(self, tmp_path):
        obj = _make_afc()
        obj.VarFile = str(tmp_path / "AFC")
        obj._write_vars_snapshot({"system": {"current_load": "lane1"}})
        written = (tmp_path / "AFC.unit").read_text()
        assert json.loads(written) == {"system": {"current_load": "lane1"}}

    def test_write_failure_schedules_error_log_on_reactor(self):
        obj = _make_afc()
        obj.VarFile = "/nonexistent_dir_for_afc_tests/does/not/exist/AFC"
        obj.reactor.register_async_callback = MagicMock()

        obj._write_vars_snapshot({"a": 1})

        obj.reactor.register_async_callback.assert_called_once()

    def test_scheduled_callback_logs_via_log_save_vars_error(self):
        """The callable handed to register_async_callback, once invoked with
        an eventtime (as the reactor would), must call _log_save_vars_error
        with a formatted error string."""
        obj = _make_afc()
        obj.VarFile = "/nonexistent_dir_for_afc_tests/does/not/exist/AFC"
        obj.reactor.register_async_callback = MagicMock()
        obj._log_save_vars_error = MagicMock()

        obj._write_vars_snapshot({"a": 1})

        scheduled_cb = obj.reactor.register_async_callback.call_args[0][0]
        scheduled_cb(0.0)
        obj._log_save_vars_error.assert_called_once()
        err_arg = obj._log_save_vars_error.call_args[0][0]
        assert err_arg.startswith("Error:")

    def test_success_does_not_schedule_error_log(self, tmp_path):
        obj = _make_afc()
        obj.VarFile = str(tmp_path / "AFC")
        obj.reactor.register_async_callback = MagicMock()
        obj._write_vars_snapshot({"a": 1})
        obj.reactor.register_async_callback.assert_not_called()


class TestLogSaveVarsError:
    def test_logs_expected_error_and_debug_messages(self):
        obj = _make_afc()
        obj._log_save_vars_error("Error:boom\ntraceback here")
        assert obj.logger.messages == [
            ("error", "Error happened when trying to save variables, check AFC.log for error"),
            ("debug", "Error:boom\ntraceback here"),
        ]


class TestVarWriteWorker:
    def test_processes_queued_snapshot_then_loops(self):
        """Drives exactly one loop iteration: the second queue.get() raises
        to break out of the otherwise-infinite loop deterministically."""
        obj = _make_afc()
        obj._var_write_queue = MagicMock()
        obj._var_write_queue.get.side_effect = [{"a": 1}, RuntimeError("stop test loop")]
        obj._write_vars_snapshot = MagicMock()

        with pytest.raises(RuntimeError, match="stop test loop"):
            obj._var_write_worker()

        obj._write_vars_snapshot.assert_called_once_with({"a": 1})

    def test_sets_os_thread_name(self):
        obj = _make_afc()
        obj._var_write_queue = MagicMock()
        obj._var_write_queue.get.side_effect = [RuntimeError("stop test loop")]
        fake_ffi_lib = MagicMock()

        with patch("chelper.get_ffi", return_value=(MagicMock(), fake_ffi_lib)):
            with pytest.raises(RuntimeError, match="stop test loop"):
                obj._var_write_worker()

        fake_ffi_lib.set_thread_name.assert_called_once_with(
            threading.current_thread().name.encode("utf-8"))

    def test_survives_exception_setting_thread_name(self):
        """A failure naming the OS thread (e.g. chelper unavailable) must not
        stop the worker from processing queued snapshots."""
        obj = _make_afc()
        obj._var_write_queue = MagicMock()
        obj._var_write_queue.get.side_effect = [{"a": 1}, RuntimeError("stop test loop")]
        obj._write_vars_snapshot = MagicMock()

        with patch("chelper.get_ffi", side_effect=Exception("boom")):
            with pytest.raises(RuntimeError, match="stop test loop"):
                obj._var_write_worker()

        obj._write_vars_snapshot.assert_called_once_with({"a": 1})

    def test_returns_on_sentinel_without_processing_it(self):
        """join_threads queues the sentinel to stop the loop; the worker must
        return instead of treating it as a snapshot to write."""
        obj = _make_afc()
        obj._var_write_queue = MagicMock()
        obj._var_write_queue.get.side_effect = [obj.sentinel]
        obj._write_vars_snapshot = MagicMock()

        result = obj._var_write_worker()

        assert result is None
        obj._write_vars_snapshot.assert_not_called()

    def test_stops_looping_once_join_threads_clears_wait_flag(self):
        """Simulates a real klippy:disconnect: join_threads flips the wait
        flag and queues the sentinel, and the worker must exit its loop."""
        obj = _make_afc()
        obj._var_write_queue = MagicMock()
        obj._var_write_queue.get.side_effect = [{"a": 1}]
        obj._write_vars_snapshot = MagicMock()
        obj.moonraker = None

        def stop_after_snapshot(data):
            obj.join_threads()

        obj._write_vars_snapshot.side_effect = stop_after_snapshot

        obj._var_write_worker()

        obj._write_vars_snapshot.assert_called_once_with({"a": 1})
        assert obj._var_write_thread_wait is False


class TestJoinThreads:
    """join_threads runs on klippy:disconnect to stop the background var
    writer thread and, if moonraker was set up, its writer thread too."""

    def _make_afc_for_join_threads(self):
        obj = _make_afc()
        obj._var_write_thread_wait = True
        obj._var_write_queue = MagicMock()
        return obj

    def test_clears_var_write_thread_wait_flag(self):
        obj = self._make_afc_for_join_threads()
        obj.join_threads()
        assert obj._var_write_thread_wait is False

    def test_puts_sentinel_on_var_write_queue(self):
        obj = self._make_afc_for_join_threads()
        obj.join_threads()
        obj._var_write_queue.put_nowait.assert_called_once_with(obj.sentinel)

    def test_calls_moonraker_join_thread_when_moonraker_present(self):
        obj = self._make_afc_for_join_threads()
        obj.moonraker = MagicMock()
        obj.join_threads()
        obj.moonraker.join_thread.assert_called_once()

    def test_does_not_error_when_moonraker_is_none(self):
        obj = self._make_afc_for_join_threads()
        obj.moonraker = None
        obj.join_threads()  # must not raise

    def test_joins_var_write_thread(self):
        obj = self._make_afc_for_join_threads()
        obj.join_threads()
        obj._var_write_thread.join.assert_called_once()

    def test_joins_var_write_thread_after_queuing_sentinel(self):
        """The worker only breaks out of its loop once it dequeues the
        sentinel, so the sentinel must be queued before join() is called or
        this would deadlock against a real thread."""
        obj = self._make_afc_for_join_threads()
        order = []
        obj._var_write_queue.put_nowait.side_effect = lambda *a: order.append("put_nowait")
        obj._var_write_thread.join.side_effect = lambda *a, **kw: order.append("join")
        obj.join_threads()
        assert order == ["put_nowait", "join"]


class TestAFCLedColorValidation:
    OPTIONS = {
        "led_fault": "led_fault",
        "led_ready": "led_ready",
        "led_not_ready": "led_not_ready",
        "led_loading": "led_loading",
        "led_unloading": "led_unloading",
        "led_tool_loaded": "led_tool_loaded",
        "led_tool_loaded_idle": "led_tool_loaded_idle",
        "led_tool_unloaded": "led_tool_unloaded",
        "led_buffer_advancing": "led_buffer_advancing",
        "led_buffer_trailing": "led_buffer_trailing",
        "led_buffer_neutral": "led_buffer_neutral",
        "led_buffer_disable": "led_buffer_disabled",
        "led_spool_illuminate": "led_spool_illum",
    }

    @staticmethod
    def _build(values):
        from tests.conftest import MockConfig, MockPrinter
        config = MockConfig(name="AFC", printer=MockPrinter(), values=values)
        return afc(config)

    @pytest.mark.parametrize("option", list(OPTIONS))
    def test_invalid_color_raises_at_init(self, option):
        from configfile import error
        with pytest.raises(error) as exc:
            self._build({option: "0.1.0,0,0"})
        assert str(exc.value) == (
            f"[AFC] option '{option}' has invalid LED color '0.1.0,0,0', "
            f"expected 3 or 4 comma separated numbers from 0 to 1 (R,G,B[,W])")

    @pytest.mark.parametrize("option", list(OPTIONS))
    def test_valid_color_stored_on_attribute(self, option):
        obj = self._build({option: "0.2,0.4,0.6,0.8"})
        assert getattr(obj, self.OPTIONS[option]) == "0.2,0.4,0.6,0.8"


class TestCmdAfcM109:
    """`M109` must not heat a docked extruder after a failed tool change."""

    ERROR = ("M109: not heating extruder, it is not mounted after an error. "
             "Use the T parameter to heat a docked tool.")

    @staticmethod
    def _make(error_state=True, mounted=False, known_tool=True, tool_change_failed=False,
              current_state=State.ERROR):
        """
        Build an afc whose active klipper extruder is `extruder`.

        :param error_state: AFC error state
        :param mounted: value the tool returns from `on_shuttle`
        :param known_tool: False when the extruder has no `[AFC_extruder]` section
        :param tool_change_failed: True when the last tool change failed
        :param current_state: what AFC is doing
        :return tuple: afc, its heaters object and the heater of the active extruder
        """
        from tests.conftest import MockConfig, MockLogger, MockPrinter
        obj = afc(MockConfig(name="AFC", printer=MockPrinter()))
        obj.logger = MockLogger()
        obj.function = MagicMock()
        heaters = MagicMock()
        obj.printer._objects["heaters"] = heaters
        heater = MagicMock()
        heater.get_temp.return_value = (25.0, 0.0)
        obj.toolhead = MagicMock()
        obj.toolhead.get_extruder.return_value = SimpleNamespace(
            name="extruder", get_heater=lambda: heater)
        tool = MagicMock()
        tool.on_shuttle.return_value = mounted
        obj.tools = {"extruder": tool} if known_tool else {}
        obj.error_state = error_state
        obj.error = MagicMock(tool_change_failed=tool_change_failed)
        obj.current_state = current_state
        return obj, heaters, heater

    @pytest.mark.parametrize("setup", [
        {},
        {"error_state": False, "tool_change_failed": True, "current_state": State.IDLE},
    ], ids=["error_state", "tool_change_failed_outside_a_print"])
    def test_docked_extruder_after_an_error_raises_without_heating(self, setup):
        obj, heaters, _ = self._make(**setup)

        with pytest.raises(CommandError) as exc:
            obj.cmd_AFC_M109(_build_gcmd({"S": 265.0}, "M109 S265"))

        assert str(exc.value) == self.ERROR
        heaters.set_temperature.assert_not_called()
        assert obj.logger.messages == [("debug", "AFC_M104/M109 raw cmd: M109 S265")]

    @pytest.mark.parametrize("setup", [
        {"error_state": False},
        {"mounted": True},
        {"known_tool": False},
        {"tool_change_failed": True, "current_state": State.TOOL_SWAP},
    ], ids=["no_error", "tool_mounted", "extruder_not_in_afc", "tool_change_running"])
    def test_heats_when_one_condition_is_not_met(self, setup):
        obj, heaters, heater = self._make(**setup)

        obj.cmd_AFC_M109(_build_gcmd({"S": 265.0}, "M109 S265"))

        assert heaters.set_temperature.call_args_list == [call(heater, 265.0, False),
                                                          call(heater, 265.0, True)]
        assert obj.logger.messages == [("debug", "AFC_M104/M109 raw cmd: M109 S265"),
                                       ("debug", "Done setting temp")]

    def test_heater_can_be_turned_off_while_docked(self):
        obj, heaters, heater = self._make()

        obj.cmd_AFC_M109(_build_gcmd({"S": 0.0}, "M109 S0"))

        assert heaters.set_temperature.call_args_list == [call(heater, 0.0, False),
                                                          call(heater, 0.0, True)]
        assert obj.logger.messages == [("debug", "AFC_M104/M109 raw cmd: M109 S0"),
                                       ("debug", "Done setting temp")]

    def test_without_wait_is_not_refused(self):
        obj, heaters, heater = self._make()

        obj.cmd_AFC_M109(_build_gcmd({"S": 265.0}, "M104 S265"), wait=False)

        assert heaters.set_temperature.call_args_list == [call(heater, 265.0, False),
                                                          call(heater, 265.0, False)]
        assert obj.logger.messages == [("debug", "AFC_M104/M109 raw cmd: M104 S265"),
                                       ("debug", "Done setting temp")]

    def test_docked_tool_can_be_heated_with_the_t_parameter(self):
        obj, heaters, _ = self._make()
        docked = MagicMock()
        docked.on_shuttle.return_value = False
        docked.__str__.return_value = "extruder"
        docked.get_heater.return_value.get_temp.return_value = (25.0, 0.0)
        obj.function.get_lane_by_map.return_value = SimpleNamespace(extruder_obj=docked)

        obj.cmd_AFC_M109(_build_gcmd({"T": 0, "S": 265.0}, "M109 T0 S265"))

        obj.function.get_lane_by_map.assert_called_once_with("T0")
        heater = docked.get_heater.return_value
        assert heaters.set_temperature.call_args_list == [call(heater, 265.0, False),
                                                          call(heater, 265.0, True)]
        assert obj.logger.messages == [
            ("debug", "AFC_M104/M109 raw cmd: M109 T0 S265"),
            ("debug", "Setting temperature for extruder to 265.0"),
            ("debug", "Done setting temp")]
