"""
Unit tests for extras/AFC_stepper.py

Covers:
  - AFCExtruderStepper: pure helper methods that don't need hardware
  - dwell: increments next_cmd_time by max(0, delay)
  - set_position: always sets _manual_axis_pos to 0.0
  - get_position: delegates to stepper get_commanded_position
  - _set_current: calls gcode script when tmc_print_current is set
  - set_load_current / set_print_current: call _set_current with correct value
  - update_rotation_distance: calls set_rotation_distance with base/multiplier
"""

from __future__ import annotations

from unittest.mock import MagicMock
import pytest

from extras.AFC_stepper import AFCExtruderStepper, TrapqAppendWrapper, _alloc_x_stepper_kinematics


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_stepper(name="lane1", extruder_name="extruder"):
    """Build an AFCExtruderStepper bypassing the complex __init__."""
    stepper = AFCExtruderStepper.__new__(AFCExtruderStepper)

    from tests.conftest import MockAFC, MockPrinter, MockLogger, MockGcode

    afc = MockAFC()
    afc.logger = MockLogger()
    printer = MockPrinter(afc=afc)

    stepper.printer = printer
    stepper.afc = afc
    stepper.logger = afc.logger
    stepper.name = name
    stepper.fullname = name
    stepper.next_cmd_time = 0.0
    stepper._manual_axis_pos = 0.0
    stepper.extruder_obj = MagicMock()
    stepper.extruder_obj.th_extruder_name = stepper.extruder_obj.name = extruder_name
    stepper.afc_extruder_name = extruder_name
    stepper._synced_to_extruder = None
    stepper._print_current_set = False

    # Extruder stepper mock
    stepper.extruder_stepper = MagicMock()
    stepper.extruder_stepper.stepper.get_commanded_position.return_value = 42.0
    stepper.extruder_stepper.stepper.get_rotation_distance.return_value = (8.0, 200)

    stepper.base_rotation_dist = 8.0

    # TMC / current settings
    stepper.tmc_print_current = None
    stepper.tmc_load_current = None

    # Gcode mock
    stepper.gcode = MockGcode()
    stepper.gcode.run_script_from_command = MagicMock()

    return stepper


# ── dwell ─────────────────────────────────────────────────────────────────────

class TestDwell:
    def test_dwell_increments_next_cmd_time(self):
        s = _make_stepper()
        s.next_cmd_time = 10.0
        s.dwell(0.5)
        assert s.next_cmd_time == 10.5

    def test_dwell_zero_delay_no_change(self):
        s = _make_stepper()
        s.next_cmd_time = 5.0
        s.dwell(0.0)
        assert s.next_cmd_time == 5.0

    def test_dwell_negative_delay_no_change(self):
        """Negative delay is clamped to 0 via max(0., delay)."""
        s = _make_stepper()
        s.next_cmd_time = 5.0
        s.dwell(-1.0)
        assert s.next_cmd_time == 5.0

    def test_dwell_accumulates(self):
        s = _make_stepper()
        s.next_cmd_time = 0.0
        s.dwell(1.0)
        s.dwell(2.0)
        assert s.next_cmd_time == 3.0


# ── set_position ──────────────────────────────────────────────────────────────

class TestSetPosition:
    def test_set_position_always_zeros_manual_axis_pos(self):
        s = _make_stepper()
        s._manual_axis_pos = 99.0
        s.set_position([10.0, 0., 0., 0.], "x")
        assert s._manual_axis_pos == 0.0

    def test_set_position_ignores_newpos(self):
        """Regardless of newpos, _manual_axis_pos is reset to 0."""
        s = _make_stepper()
        s.set_position([500.0], "")
        assert s._manual_axis_pos == 0.0

# ── get_position ──────────────────────────────────────────────────────────────

class TestGetPosition:
    def test_returns_list_of_four_floats(self):
        s = _make_stepper()
        pos = s.get_position()
        assert isinstance(pos, list)
        assert len(pos) == 4

    def test_first_element_is_stepper_position(self):
        s = _make_stepper()
        s.extruder_stepper.stepper.get_commanded_position.return_value = 123.0
        pos = s.get_position()
        assert pos[0] == 123.0

    def test_other_elements_are_zero(self):
        s = _make_stepper()
        pos = s.get_position()
        assert pos[1] == 0.0
        assert pos[2] == 0.0
        assert pos[3] == 0.0


# ── _set_current ──────────────────────────────────────────────────────────────

class TestSetCurrent:
    def test_no_script_when_tmc_print_current_is_none(self):
        s = _make_stepper()
        s.tmc_print_current = None
        s._set_current(1.0, gcmd=MagicMock())
        s.afc.gcode.run_script_from_command.assert_not_called()

    def test_no_script_when_current_arg_is_none(self):
        s = _make_stepper()
        s.tmc_print_current = 0.8
        s._set_current(None, gcmd=MagicMock())
        s.afc.gcode.run_script_from_command.assert_not_called()

    def test_runs_script_when_both_set(self):
        s = _make_stepper()
        s.tmc_print_current = 0.8
        s._set_current(0.6, gcmd=MagicMock())
        s.afc.gcode.run_script_from_command.assert_called_once()

    def test_script_contains_stepper_name(self):
        s = _make_stepper(name="lane1")
        s.tmc_print_current = 0.8
        s._set_current(0.6, gcmd=MagicMock())
        script = s.afc.gcode.run_script_from_command.call_args[0][0]
        assert "lane1" in script

    def test_script_contains_current_value(self):
        s = _make_stepper()
        s.tmc_print_current = 0.8
        s._set_current(0.6, gcmd=MagicMock())
        script = s.afc.gcode.run_script_from_command.call_args[0][0]
        assert "0.6" in script


# ── set_load_current / set_print_current ─────────────────────────────────────

class TestCurrentHelpers:
    def test_set_load_current_calls_set_current_with_load_value(self):
        s = _make_stepper()
        s.tmc_print_current = 0.8
        s.tmc_load_current = 1.2
        s._print_current_set = True
        s._set_current = MagicMock()
        gcmd = MagicMock()
        s.set_load_current(gcmd=gcmd)
        s._set_current.assert_called_once_with(1.2, gcmd=gcmd)
        assert not s._print_current_set

    def test_set_load_current_print_current_not_set(self):
        s = _make_stepper()
        s.tmc_print_current = 0.8
        s.tmc_load_current = 1.2
        s._print_current_set = False
        s._set_current = MagicMock()
        s.set_load_current(gcmd=MagicMock())
        s._set_current.assert_not_called()

    def test_set_load_current_print_current_not_set_called_twice(self):
        s = _make_stepper()
        s.tmc_print_current = 0.8
        s.tmc_load_current = 1.2
        s._print_current_set = True
        s._set_current = MagicMock()
        gcmd = MagicMock()
        s.set_load_current(gcmd=gcmd)
        s.set_load_current(gcmd=gcmd)
        s._set_current.assert_called_once_with(1.2, gcmd=gcmd)
        assert not s._print_current_set

    def test_set_print_current_calls_set_current_with_print_value(self):
        s = _make_stepper()
        s.tmc_print_current = 0.5
        s.tmc_load_current = 1.0
        s._set_current = MagicMock()
        gcmd = MagicMock()
        s.set_print_current(gcmd=gcmd)
        s._set_current.assert_called_once_with(0.5, gcmd=gcmd)
        assert s._print_current_set

    def test_set_print_current_calls_set_current_with_print_value_called_twice(self):
        s = _make_stepper()
        s.tmc_print_current = 0.5
        s.tmc_load_current = 1.0
        s._set_current = MagicMock()
        gcmd = MagicMock()
        s.set_print_current(gcmd=gcmd)
        s.set_print_current(gcmd=gcmd)
        s._set_current.assert_called_once_with(0.5, gcmd=gcmd)
        assert s._print_current_set

    def test_set_print_current_call_already_enabled(self):
        s = _make_stepper()
        s._print_current_set = True
        s.tmc_print_current = 0.5
        s.tmc_load_current = 1.0
        s._set_current = MagicMock()
        s.set_print_current(gcmd=MagicMock())
        s._set_current.assert_not_called()


# ── update_rotation_distance ──────────────────────────────────────────────────

class TestUpdateRotationDistance:
    def test_sets_rotation_distance_to_base_divided_by_multiplier(self):
        s = _make_stepper()
        s.base_rotation_dist = 8.0
        s.update_rotation_distance(2.0)
        s.extruder_stepper.stepper.set_rotation_distance.assert_called_once_with(4.0)

    def test_multiplier_of_one_restores_base(self):
        s = _make_stepper()
        s.base_rotation_dist = 8.0
        s.update_rotation_distance(1.0)
        s.extruder_stepper.stepper.set_rotation_distance.assert_called_once_with(8.0)

    def test_multiplier_of_four_quarters_distance(self):
        s = _make_stepper()
        s.base_rotation_dist = 8.0
        s.update_rotation_distance(4.0)
        s.extruder_stepper.stepper.set_rotation_distance.assert_called_once_with(2.0)


# ── get_current_rotation_distance ────────────────────────────────────────────

class TestGetCurrentRotationDistance:
    def test_returns_steppers_currently_set_rotation_distance(self):
        s = _make_stepper()
        s.extruder_stepper.stepper.get_rotation_distance.return_value = (3.21, 16)
        assert s.get_current_rotation_distance() == 3.21


# ── set_current_rotation_distance ────────────────────────────────────────────

class TestSetCurrentRotationDistance:
    def test_sets_rotation_distance_directly_without_base_multiplier_math(self):
        s = _make_stepper()
        s.base_rotation_dist = 8.0
        s.set_current_rotation_distance(5.55)
        s.extruder_stepper.stepper.set_rotation_distance.assert_called_once_with(5.55)


# ── get_kinematics / get_steppers / calc_position ────────────────────────────

class TestKinematicsShims:
    def test_get_kinematics_returns_self(self):
        s = _make_stepper()
        assert s.get_kinematics() is s

    def test_get_steppers_returns_list_with_stepper(self):
        s = _make_stepper()
        steppers = s.get_steppers()
        assert isinstance(steppers, list)
        assert len(steppers) == 1
        assert steppers[0] is s.extruder_stepper.stepper


# ── sync_print_time ───────────────────────────────────────────────────────────

def _make_stepper_with_toolhead(next_cmd_time=0.0, last_move_time=0.0):
    """Build a stepper with a mocked toolhead for sync_print_time tests."""
    s = _make_stepper()
    s.next_cmd_time = next_cmd_time

    toolhead = MagicMock()
    toolhead.get_last_move_time.return_value = last_move_time
    s.printer._objects["toolhead"] = toolhead
    s.printer.lookup_object = lambda name, default=None: (
        toolhead if name == "toolhead" else (s.afc if name == "AFC" else MagicMock())
    )
    s._toolhead = toolhead
    return s


class TestSyncPrintTime:
    def test_no_dwell_when_next_cmd_time_is_behind(self):
        """When next_cmd_time < print_time, update next_cmd_time to print_time."""
        s = _make_stepper_with_toolhead(next_cmd_time=0.0, last_move_time=5.0)
        s.sync_print_time()
        assert s.next_cmd_time == 5.0

    def test_dwell_called_when_next_cmd_time_is_ahead(self):
        """When next_cmd_time > print_time, toolhead.dwell is called."""
        s = _make_stepper_with_toolhead(next_cmd_time=10.0, last_move_time=5.0)
        s.sync_print_time()
        s._toolhead.dwell.assert_called_once_with(5.0)

    def test_no_dwell_when_times_equal(self):
        """When next_cmd_time == print_time, no dwell and no update needed."""
        s = _make_stepper_with_toolhead(next_cmd_time=5.0, last_move_time=5.0)
        s.sync_print_time()
        s._toolhead.dwell.assert_not_called()
        assert s.next_cmd_time == 5.0


# ── flush_step_generation ─────────────────────────────────────────────────────

class TestFlushStepGeneration:
    def test_delegates_to_sync_print_time(self):
        s = _make_stepper_with_toolhead(next_cmd_time=0.0, last_move_time=7.0)
        s.flush_step_generation()
        # After sync, next_cmd_time should be updated to print_time
        assert s.next_cmd_time == 7.0


# ── get_last_move_time ────────────────────────────────────────────────────────

class TestGetLastMoveTime:
    def test_returns_next_cmd_time_after_sync(self):
        s = _make_stepper_with_toolhead(next_cmd_time=0.0, last_move_time=3.5)
        result = s.get_last_move_time()
        assert result == 3.5

    def test_returns_next_cmd_time_when_ahead(self):
        s = _make_stepper_with_toolhead(next_cmd_time=8.0, last_move_time=3.0)
        result = s.get_last_move_time()
        assert result == 8.0


# ── sync_to_extruder / unsync_to_extruder ────────────────────────────────────

class TestSyncUnsync:
    def test_sync_calls_extruder_stepper_sync(self):
        s = _make_stepper(extruder_name="extruder")
        s._set_current = MagicMock()
        s.set_print_current = MagicMock()
        s.sync_to_extruder(update_current=False, gcmd=MagicMock())
        s.extruder_stepper.sync_to_extruder.assert_called_once_with("extruder")

    def test_sync_calls_extruder_stepper_sync_already_synced(self):
        s = _make_stepper(extruder_name="extruder")
        s._synced_to_extruder = "extruder"
        s._set_current = MagicMock()
        s.set_print_current = MagicMock()
        s.sync_to_extruder(update_current=True, gcmd=MagicMock())
        s.extruder_stepper.sync_to_extruder.assert_not_called()
        s.set_print_current.assert_called_once()

    def test_sync_resyncs_when_already_synced_to_a_different_extruder(self):
        """GH #775: the guard must track which extruder it's synced to, not
        just whether it's synced -- a stale sync to a different extruder
        must trigger a real resync, not be skipped like the already-correct
        case above."""
        s = _make_stepper(extruder_name="extruder")
        s._synced_to_extruder = "extruder1"
        s._set_current = MagicMock()
        s.set_print_current = MagicMock()
        s.sync_to_extruder(update_current=True, gcmd=MagicMock())
        s.extruder_stepper.sync_to_extruder.assert_called_once_with("extruder")
        assert s._synced_to_extruder == "extruder"

    def test_sync_calls_extruder_stepper_sync_called_twice(self):
        s = _make_stepper(extruder_name="extruder")
        s._set_current = MagicMock()
        s.set_print_current = MagicMock()
        s.sync_to_extruder(update_current=False, gcmd=MagicMock())
        s.sync_to_extruder(update_current=False, gcmd=MagicMock())
        s.extruder_stepper.sync_to_extruder.assert_called_once_with("extruder")
        assert s._synced_to_extruder

    def test_sync_calls_set_print_current_when_update_current(self):
        s = _make_stepper(extruder_name="extruder")
        s.set_print_current = MagicMock()
        s.sync_to_extruder(update_current=True, gcmd=MagicMock())
        s.set_print_current.assert_called_once()

    def test_sync_calls_set_print_current_when_update_current_called_twice(self):
        s = _make_stepper(extruder_name="extruder")
        s.set_print_current = MagicMock()
        s.sync_to_extruder(update_current=True, gcmd=MagicMock())
        s.sync_to_extruder(update_current=True, gcmd=MagicMock())
        s.extruder_stepper.sync_to_extruder.assert_called_once_with("extruder")

    def test_sync_calls_set_print_current_when_update_current_synced_set(self):
        s = _make_stepper(extruder_name="extruder")
        s._synced_to_extruder = "extruder"
        s.set_print_current = MagicMock()
        s.sync_to_extruder(update_current=True, gcmd=MagicMock())
        s.extruder_stepper.sync_to_extruder.assert_not_called()
        s.set_print_current.assert_called_once()

    def test_sync_skips_set_print_current_when_update_current_false(self):
        s = _make_stepper(extruder_name="extruder")
        s.set_print_current = MagicMock()
        s.sync_to_extruder(update_current=False, gcmd=MagicMock())
        s.set_print_current.assert_not_called()

    def test_sync_uses_override_extruder_name(self):
        s = _make_stepper(extruder_name="extruder")
        s.set_print_current = MagicMock()
        s.sync_to_extruder(update_current=False, th_extruder_name="extruder2", gcmd=MagicMock())
        s.extruder_stepper.sync_to_extruder.assert_called_once_with("extruder2")
        assert s._synced_to_extruder == "extruder2"

    def test_sync_override_resyncs_when_already_synced_to_a_different_name(self):
        """Same resync requirement as the default-name case, but through the
        explicit th_extruder_name override path."""
        s = _make_stepper(extruder_name="extruder")
        s._synced_to_extruder = "extruder1"
        s.set_print_current = MagicMock()
        s.sync_to_extruder(update_current=False, th_extruder_name="extruder2", gcmd=MagicMock())
        s.extruder_stepper.sync_to_extruder.assert_called_once_with("extruder2")
        assert s._synced_to_extruder == "extruder2"

    def test_unsync_calls_sync_with_none(self):
        s = _make_stepper()
        s.set_load_current = MagicMock()
        s._synced_to_extruder = "extruder"
        s.unsync_to_extruder(update_current=False, gcmd=MagicMock())
        s.extruder_stepper.sync_to_extruder.assert_called_once_with(None)
        assert s._synced_to_extruder is None

    def test_unsync_calls_set_load_current_when_update_current(self):
        s = _make_stepper()
        s.set_load_current = MagicMock()
        s.unsync_to_extruder(update_current=True, gcmd=MagicMock())
        s.set_load_current.assert_called_once()

    def test_unsync_skips_set_load_current_when_update_current_false(self):
        s = _make_stepper()
        s.set_load_current = MagicMock()
        s.unsync_to_extruder(update_current=False, gcmd=MagicMock())
        s.set_load_current.assert_not_called()

    def test_unsync_synced_twice(self):
        s = _make_stepper()
        s._synced_to_extruder = "extruder"
        s.set_load_current = MagicMock()
        s.unsync_to_extruder(update_current=False, gcmd=MagicMock())
        s.unsync_to_extruder(update_current=False, gcmd=MagicMock())
        s.extruder_stepper.sync_to_extruder.assert_called_once_with(None)
        assert s._synced_to_extruder is None

    def test_unsync_unsynced_twice(self):
        s = _make_stepper()
        s._synced_to_extruder = None
        s.set_load_current = MagicMock()
        s.unsync_to_extruder(update_current=False, gcmd=MagicMock())
        s.unsync_to_extruder(update_current=False, gcmd=MagicMock())
        s.extruder_stepper.sync_to_extruder.assert_not_called()
        assert not s._synced_to_extruder

    def test_sync_passes_gcmd_to_set_print_current(self):
        s = _make_stepper(extruder_name="extruder")
        s.set_print_current = MagicMock()
        gcmd = MagicMock()
        s.sync_to_extruder(update_current=True, gcmd=gcmd)
        s.set_print_current.assert_called_once_with(gcmd=gcmd)

    def test_unsync_passes_gcmd_to_set_load_current(self):
        s = _make_stepper()
        s.set_load_current = MagicMock()
        gcmd = MagicMock()
        s.unsync_to_extruder(update_current=True, gcmd=gcmd)
        s.set_load_current.assert_called_once_with(gcmd=gcmd)

# ── TrapqAppendWrapper  ───────────────────────────────────────────────────
 
import sys
from types import ModuleType
from unittest.mock import MagicMock, patch

# chelper is imported at the top level of AFC_stepper.py, so it must exist
# in sys.modules before we import the module, otherwise the import fails.
_chelper_stub = ModuleType("chelper")
_chelper_stub.get_ffi = MagicMock()
sys.modules.setdefault("chelper", _chelper_stub)

def _make_chelper_mock(num_args: int):
    sig_mock = MagicMock()
    sig_mock.args = [MagicMock()] * num_args

    ffi_main = MagicMock()
    ffi_main.typeof.return_value = sig_mock

    ffi_lib = MagicMock()

    chelper_mod = ModuleType("chelper")
    chelper_mod.get_ffi = MagicMock(return_value=(ffi_main, ffi_lib))

    return chelper_mod, ffi_main, ffi_lib


def _make_wrapper(num_args: int):
    chelper_mock, ffi_main, ffi_lib = _make_chelper_mock(num_args)
    with patch("extras.AFC_stepper.chelper", chelper_mock):
        obj = TrapqAppendWrapper()
    return obj, chelper_mock, ffi_main, ffi_lib


class TestSnapmakerTrapqAppendSig:

    def test_get_ffi_is_called(self):
        """chelper.get_ffi() must be called exactly once during construction."""
        _, chelper_mod, _, _ = _make_wrapper(num_args=10)
        chelper_mod.get_ffi.assert_called_once()

    def test_typeof_called_with_trapq_append(self):
        """ffi_main.typeof() must receive ffi_lib.trapq_append as its argument."""
        _, _, ffi_main, ffi_lib = _make_wrapper(num_args=10)
        ffi_main.typeof.assert_called_once_with(ffi_lib.trapq_append)

    def test_false_when_args_less_than_snapmaker(self):
        """14 args (one fewer than Snapmaker) must yield False."""
        obj, *_ = _make_wrapper(num_args=14)
        assert obj.snapmaker_trapq_append_sig is False

    def test_false_when_args_greater_than_snapmaker(self):
        """16 args (one more than Snapmaker) must yield False."""
        obj, *_ = _make_wrapper(num_args=16)
        assert obj.snapmaker_trapq_append_sig is False

    def test_false_when_zero_args(self):
        """Edge case: zero args must yield False."""
        obj, *_ = _make_wrapper(num_args=0)
        assert obj.snapmaker_trapq_append_sig is False

    def test_true_when_exactly_snapmaker_len(self):
        """Exactly 15 args must yield True."""
        obj, *_ = _make_wrapper(num_args=15)
        assert obj.snapmaker_trapq_append_sig is True


class TestTrapqAppend:

    def test_no_padding_on_standard_signature(self):
        """Standard signature: args tuple must be passed through unchanged."""
        obj, *_ = _make_wrapper(num_args=14)
        fn = MagicMock()
        obj.trapq_append(fn, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14)
        fn.assert_called_once_with(1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14)

    def test_padding_added_on_snapmaker_signature(self):
        """Snapmaker signature: a trailing 0 must be appended to args."""
        obj, *_ = _make_wrapper(num_args=15)
        fn = MagicMock()
        obj.trapq_append(fn, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14)
        fn.assert_called_once_with(1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 0)

    def test_fn_called_exactly_once(self):
        """trapq_append_fn must be called exactly once per invocation."""
        obj, *_ = _make_wrapper(num_args=14)
        fn = MagicMock()
        obj.trapq_append(fn, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14)
        assert fn.call_count == 1


# ── _alloc_x_stepper_kinematics ───────────────────────────────────────────────

class TestAllocXStepperKinematics:
    def test_calls_coefficient_signature_when_three_args(self):
        """Current Klipper's 3-arg cartesian_stepper_alloc(double, double, double)
        must be called with the x-axis coefficients, not the old axis char."""
        _, ffi_main, ffi_lib = _make_chelper_mock(num_args=3)
        _alloc_x_stepper_kinematics(ffi_main, ffi_lib)
        ffi_lib.cartesian_stepper_alloc.assert_called_once_with(1., 0., 0.)

    def test_calls_char_signature_when_not_three_args(self):
        """Kalico/older Klipper's 1-arg cartesian_stepper_alloc(char) must be
        called with the old axis char, not coefficients."""
        _, ffi_main, ffi_lib = _make_chelper_mock(num_args=1)
        _alloc_x_stepper_kinematics(ffi_main, ffi_lib)
        ffi_lib.cartesian_stepper_alloc.assert_called_once_with(b'x')

    def test_typeof_called_with_cartesian_stepper_alloc(self):
        """ffi_main.typeof() must receive ffi_lib.cartesian_stepper_alloc as its
        argument, so the detection inspects the right function."""
        _, ffi_main, ffi_lib = _make_chelper_mock(num_args=3)
        _alloc_x_stepper_kinematics(ffi_main, ffi_lib)
        ffi_main.typeof.assert_called_once_with(ffi_lib.cartesian_stepper_alloc)

    def test_returns_ffi_main_gc_result(self):
        """The allocated pointer must be wrapped with ffi_main.gc(ptr, ffi_lib.free)
        so Python's garbage collector frees the C allocation."""
        _, ffi_main, ffi_lib = _make_chelper_mock(num_args=3)
        result = _alloc_x_stepper_kinematics(ffi_main, ffi_lib)
        ffi_main.gc.assert_called_once_with(
            ffi_lib.cartesian_stepper_alloc.return_value, ffi_lib.free)
        assert result is ffi_main.gc.return_value


class TestDoEnable:
    def test_do_enable_enable_lines_is_none(self):
        s = _make_stepper()
        stepper_name = f"AFC_stepper {s.name}"
        extruder_stepper = MagicMock()
        s.stepper_enable = MagicMock()
        s.stepper_enable.set_motors_enable = MagicMock()
        s.stepper_enable.enable_lines = {}
        s.do_enable(True)

        s.stepper_enable.set_motors_enable.assert_not_called()
        s.stepper_enable.motor_debug_enable.assert_not_called()

    def test_do_enable_motor_is_enabled_noop_klipper(self):
        s = _make_stepper()
        stepper_name = f"AFC_stepper {s.name}"
        extruder_stepper = MagicMock()
        s.stepper_enable = MagicMock()
        s.stepper_enable.set_motors_enable = MagicMock()
        s.stepper_enable.enable_lines = {stepper_name: extruder_stepper}
        extruder_stepper.is_motor_enabled = MagicMock(return_value=True)
        s.do_enable(True)

        s.stepper_enable.set_motors_enable.assert_not_called()
        s.stepper_enable.motor_debug_enable.assert_not_called()
    
    def test_do_enable_motor_is_disabled_noop_klipper(self):
        s = _make_stepper()
        stepper_name = f"AFC_stepper {s.name}"
        extruder_stepper = MagicMock()
        s.stepper_enable = MagicMock()
        s.stepper_enable.set_motors_enable = MagicMock()
        s.stepper_enable.enable_lines = {stepper_name: extruder_stepper}
        extruder_stepper.is_motor_enabled = MagicMock(return_value=False)
        s.do_enable(False)

        s.stepper_enable.set_motors_enable.assert_not_called()
        s.stepper_enable.motor_debug_enable.assert_not_called()

    def test_do_enable_motor_is_enabled_old_klipper(self):
        s = _make_stepper()
        stepper_name = f"AFC_stepper {s.name}"
        extruder_stepper = MagicMock()
        s.stepper_enable = MagicMock()
        s.stepper_enable.motor_debug_enable = MagicMock()
        s.stepper_enable.enable_lines = {stepper_name: extruder_stepper}
        extruder_stepper.is_motor_enabled = MagicMock(return_value=True)

        # Need to make sure hasattr always returns False for this test
        with patch('builtins.hasattr', return_value=False):
            s.do_enable(True)

        s.stepper_enable.set_motors_enable.assert_not_called()
        s.stepper_enable.motor_debug_enable.assert_not_called()

    def test_do_enable_motor_is_enabled_disable_klipper(self):
        s = _make_stepper()
        stepper_name = f"AFC_stepper {s.name}"
        extruder_stepper = MagicMock()
        s.stepper_enable = MagicMock()
        s.stepper_enable.set_motors_enable = MagicMock()
        s.stepper_enable.enable_lines = {stepper_name: extruder_stepper}
        extruder_stepper.is_motor_enabled = MagicMock(return_value=True)
        s.do_enable(False)

        s.stepper_enable.set_motors_enable.assert_called_once_with([stepper_name], False)
        s.stepper_enable.motor_debug_enable.assert_not_called()

    def test_do_enable_motor_is_enabled_disable_old_klipper(self):
        s = _make_stepper()
        stepper_name = f"AFC_stepper {s.name}"
        extruder_stepper = MagicMock()
        s.stepper_enable = MagicMock(autospec=True)
        s.stepper_enable.motor_debug_enable = MagicMock()
        s.stepper_enable.enable_lines = {stepper_name: extruder_stepper}
        extruder_stepper.is_motor_enabled = MagicMock(return_value=True)

        # Need to make sure hasattr always returns False for this test
        with patch('builtins.hasattr', return_value=False):
            s.do_enable(False)

        s.stepper_enable.set_motors_enable.assert_not_called()
        s.stepper_enable.motor_debug_enable.assert_called_once_with(stepper_name, False)

    def test_do_enable_motor_is_disabled_enable_klipper(self):
        s = _make_stepper()
        stepper_name = f"AFC_stepper {s.name}"
        extruder_stepper = MagicMock()
        s.stepper_enable = MagicMock()
        s.stepper_enable.set_motors_enable = MagicMock()
        s.stepper_enable.enable_lines = {stepper_name: extruder_stepper}
        extruder_stepper.is_motor_enabled = MagicMock(return_value=False)
        s.do_enable(True)

        s.stepper_enable.set_motors_enable.assert_called_once_with([stepper_name], True)
        s.stepper_enable.motor_debug_enable.assert_not_called()

    def test_do_enable_motor_is_disabled_enable_old_klipper(self):
        s = _make_stepper()
        stepper_name = f"AFC_stepper {s.name}"
        extruder_stepper = MagicMock()
        s.stepper_enable = MagicMock(autospec=True)
        s.stepper_enable.motor_debug_enable = MagicMock()
        s.stepper_enable.enable_lines = {stepper_name: extruder_stepper}
        extruder_stepper.is_motor_enabled = MagicMock(return_value=False)

        # Need to make sure hasattr always returns False for this test
        with patch('builtins.hasattr', return_value=False):
            s.do_enable(True)

        s.stepper_enable.set_motors_enable.assert_not_called()
        s.stepper_enable.motor_debug_enable.assert_called_once_with(stepper_name, True)

# ── FPS_PSF endstop wiring ──────────────────────────────────────────────────
#
# Covers the FPS_PSF-specific additions in AFC_stepper.py:
#   - _handle_ready(): registers tool_start/buffer_advance/buffer_trailing
#     against the buffer's software FPS endstops when buffer_obj.type == "FPS_PSF"
#   - _init_endstops(): the is_fps_psf_buffer branch that lets tool_start
#     resolution succeed (skip, no error) when a FPS_PSF buffer has no
#     advance_pin, since the FPS endstop is wired up later in _handle_ready
#   - _add_endstop(): the mcu_endstop parameter path that registers a
#     pre-built MCU endstop (e.g. FPSEndstopWrapper) instead of building one
#     from a pin

from extras.AFC_lane import AFCLane


class TestHandleReadyFpsEndstops:
    def test_registers_fps_tool_start_when_extruder_uses_buffer(self):
        s = _make_stepper()
        s._add_endstop = MagicMock()
        s.extruder_obj.tool_start = "buffer"
        s.buffer_obj = MagicMock()
        s.buffer_obj.type = "FPS_PSF"
        s.buffer_obj.fps_endstop = "SENTINEL_ADVANCE_ENDSTOP"
        s.buffer_obj.fps_trailing_endstop = "SENTINEL_TRAILING_ENDSTOP"

        with patch.object(AFCLane, "_handle_ready", return_value=None) as super_ready:
            s._handle_ready()
        super_ready.assert_called_once()

        registered = {call.args[0]: (call.args[2], call.kwargs.get("mcu_endstop"))
                     for call in s._add_endstop.call_args_list}
        assert registered["tool_start"] == ("lane1_tool_start", "SENTINEL_ADVANCE_ENDSTOP")
        assert registered["buffer_advance"] == ("lane1_buffer_adv", "SENTINEL_ADVANCE_ENDSTOP")
        assert registered["buffer_trailing"] == ("lane1_buffer_trailing", "SENTINEL_TRAILING_ENDSTOP")
        assert s._add_endstop.call_count == 3
        # pin (args[1]) should always be None -- the FPS endstop is pre-built,
        # not created from a pin
        assert all(call.args[1] is None for call in s._add_endstop.call_args_list)

    def test_preserves_hardware_tool_start_when_extruder_uses_a_pin(self):
        s = _make_stepper()
        s._add_endstop = MagicMock()
        s.extruder_obj.tool_start = "^ME36CAN:PB12"
        s.buffer_obj = MagicMock()
        s.buffer_obj.type = "FPS_PSF"
        s.buffer_obj.fps_endstop = "SENTINEL_ADVANCE_ENDSTOP"
        s.buffer_obj.fps_trailing_endstop = "SENTINEL_TRAILING_ENDSTOP"

        with patch.object(AFCLane, "_handle_ready", return_value=None):
            s._handle_ready()

        registered = {call.args[0]: (call.args[2], call.kwargs["mcu_endstop"])
                      for call in s._add_endstop.call_args_list}
        assert "tool_start" not in registered
        assert registered == {
            "buffer_advance": ("lane1_buffer_adv", "SENTINEL_ADVANCE_ENDSTOP"),
            "buffer_trailing": ("lane1_buffer_trailing", "SENTINEL_TRAILING_ENDSTOP"),
        }

    def test_skips_fps_endstops_when_buffer_is_switched(self):
        s = _make_stepper()
        s._add_endstop = MagicMock()
        s.buffer_obj = MagicMock()
        s.buffer_obj.type = "switched"

        with patch.object(AFCLane, "_handle_ready", return_value=None):
            s._handle_ready()

        s._add_endstop.assert_not_called()

    def test_registers_fps_endstops_when_buffer_is_comp(self):
        """type=COMP builds the same AFCFPSBuffer class as FPS_PSF (see
        AFC_buffer.py's load_config_prefix) and is treated the same way here
        via FPS_PSF_TYPES, so it must register these endstops too."""
        s = _make_stepper()
        s._add_endstop = MagicMock()
        s.buffer_obj = MagicMock()
        s.buffer_obj.type = "COMP"
        s.buffer_obj.fps_endstop = "SENTINEL_ADVANCE_ENDSTOP"
        s.buffer_obj.fps_trailing_endstop = "SENTINEL_TRAILING_ENDSTOP"

        with patch.object(AFCLane, "_handle_ready", return_value=None):
            s._handle_ready()

        registered = {call.args[0]: (call.args[2], call.kwargs.get("mcu_endstop"))
                     for call in s._add_endstop.call_args_list}
        assert "tool_start" not in registered
        assert registered == {
            "buffer_advance": ("lane1_buffer_adv", "SENTINEL_ADVANCE_ENDSTOP"),
            "buffer_trailing": ("lane1_buffer_trailing", "SENTINEL_TRAILING_ENDSTOP"),
        }

    def test_skips_fps_endstops_when_no_buffer_obj(self):
        s = _make_stepper()
        s._add_endstop = MagicMock()
        s.buffer_obj = None

        with patch.object(AFCLane, "_handle_ready", return_value=None):
            s._handle_ready()  # should not raise

        s._add_endstop.assert_not_called()

    def test_always_calls_super_handle_ready(self):
        s = _make_stepper()
        s._add_endstop = MagicMock()
        s.buffer_obj = None

        with patch.object(AFCLane, "_handle_ready", return_value=None) as super_ready:
            s._handle_ready()

        super_ready.assert_called_once()


class TestInitEndstopsFpsPfsBuffer:
    """Exercises the is_fps_psf_buffer branch inside _init_endstops(), where
    tool_start is configured as 'buffer' but the FPS_PSF buffer section has
    no advance_pin (it uses adc_pin instead)."""

    def _make_endstop_stepper(self, section_values, name="lane1"):
        """
        Build a stepper bypassing __init__, wired up just enough to drive
        _init_endstops(). `section_values` maps
        (section_prefix, name, key) -> value, mirroring _get_section_value.
        """
        s = AFCExtruderStepper.__new__(AFCExtruderStepper)
        from tests.conftest import MockAFC, MockPrinter, MockLogger, MockConfig

        afc = MockAFC()
        afc.logger = MockLogger()
        printer = MockPrinter(afc=afc)

        s.printer = printer
        s.afc = afc
        s.logger = afc.logger
        s.name = name
        s._config = MockConfig(printer=printer)

        s.load = None
        s._extra_homing_pins = []
        s.hub_endstop = None
        s.hub = None
        s.afc_extruder_name = "extruder"
        s.buffer_name = "FPS_buffer1"
        s.unit = None

        s._add_endstop = MagicMock()

        def _get_section_value(section_prefix, name, key, default=None):
            return section_values.get((section_prefix, name, key), default)
        s._get_section_value = MagicMock(side_effect=_get_section_value)

        return s

    def test_fps_psf_buffer_missing_advance_pin_skips_without_error(self):
        s = self._make_endstop_stepper({
            ("AFC_extruder", "extruder", "pin_tool_start"): "buffer",
            ("AFC_extruder", "extruder", "buffer"): "FPS_buffer1",
            ("AFC_buffer", "FPS_buffer1", "advance_pin"): None,
            ("AFC_buffer", "FPS_buffer1", "trailing_pin"): None,
            ("AFC_buffer", "FPS_buffer1", "type"): "FPS_PSF",
        })

        s._init_endstops()  # should not raise

        tool_start_calls = [c for c in s._add_endstop.call_args_list
                            if c.args[0] == "tool_start"]
        assert tool_start_calls == []
        # _init_endstops always wires these up regardless of buffer type
        assert s._ppins is s.printer.lookup_object('pins')
        assert s._qes is not None

    def test_switched_buffer_missing_advance_pin_still_raises(self):
        """Regression check: a non-FPS_PSF buffer with tool_start=buffer and
        no advance_pin should still raise, same as before this branch."""
        s = self._make_endstop_stepper({
            ("AFC_extruder", "extruder", "pin_tool_start"): "buffer",
            ("AFC_extruder", "extruder", "buffer"): "missing_buffer",
            ("AFC_buffer", "missing_buffer", "advance_pin"): None,
            ("AFC_buffer", "missing_buffer", "trailing_pin"): None,
            ("AFC_buffer", "missing_buffer", "type"): None,
        })
        s.buffer_name = "missing_buffer"

        with pytest.raises(Exception):
            s._init_endstops()

    def test_non_fps_psf_type_value_missing_advance_pin_still_raises(self):
        """Proves is_fps_psf_buffer requires the *equality* check against
        "FPS_PSF", not just a not-None check -- a buffer with a real but
        different `type` value (e.g. "switched") and no advance_pin must
        still raise, not silently skip like a true FPS_PSF buffer would."""
        s = self._make_endstop_stepper({
            ("AFC_extruder", "extruder", "pin_tool_start"): "buffer",
            ("AFC_extruder", "extruder", "buffer"): "Turtle_1",
            ("AFC_buffer", "Turtle_1", "advance_pin"): None,
            ("AFC_buffer", "Turtle_1", "trailing_pin"): None,
            ("AFC_buffer", "Turtle_1", "type"): "switched",
        })
        s.buffer_name = "Turtle_1"

        with pytest.raises(Exception):
            s._init_endstops()

    def test_comp_type_missing_advance_pin_skips_without_error(self):
        """COMP shares AFCFPSBuffer with FPS_PSF (see AFC_buffer.py's
        load_config_prefix) and is now in FPS_PSF_TYPES, so it must skip
        the missing-advance_pin error the same way a true FPS_PSF buffer
        does, rather than raising like "switched" does."""
        s = self._make_endstop_stepper({
            ("AFC_extruder", "extruder", "pin_tool_start"): "buffer",
            ("AFC_extruder", "extruder", "buffer"): "Comp_1",
            ("AFC_buffer", "Comp_1", "advance_pin"): None,
            ("AFC_buffer", "Comp_1", "trailing_pin"): None,
            ("AFC_buffer", "Comp_1", "type"): "COMP",
        })
        s.buffer_name = "Comp_1"

        s._init_endstops()  # should not raise

        tool_start_calls = [c for c in s._add_endstop.call_args_list
                            if c.args[0] == "tool_start"]
        assert tool_start_calls == []

    def test_switched_buffer_with_advance_pin_registers_tool_start(self):
        """Regression check: normal switched-buffer path is unaffected by the
        is_fps_psf_buffer addition."""
        s = self._make_endstop_stepper({
            ("AFC_extruder", "extruder", "pin_tool_start"): "buffer",
            ("AFC_extruder", "extruder", "buffer"): "Turtle_1",
            ("AFC_buffer", "Turtle_1", "advance_pin"): "PC6",
            ("AFC_buffer", "Turtle_1", "trailing_pin"): "PC7",
            ("AFC_buffer", "Turtle_1", "type"): "switched",
        })
        s.buffer_name = "Turtle_1"

        s._init_endstops()

        tool_start_calls = [c for c in s._add_endstop.call_args_list
                            if c.args[0] == "tool_start"]
        assert len(tool_start_calls) == 1
        assert tool_start_calls[0].args[1] == "PC6"


class TestInitEndstopsVirtualToolStart:
    """Exercises the `tool_start_pin.lower() == "virtual"` branch inside
    _init_endstops(): a virtual tool_start sensor has no hardware pin, so no
    tool_start endstop should be registered for it."""

    def _make_endstop_stepper(self, section_values, name="lane1"):
        return TestInitEndstopsFpsPfsBuffer()._make_endstop_stepper(section_values, name)

    def test_virtual_tool_start_skips_endstop_registration(self):
        s = self._make_endstop_stepper({
            ("AFC_extruder", "extruder", "pin_tool_start"): "virtual",
        })

        s._init_endstops()  # should not raise

        tool_start_calls = [c for c in s._add_endstop.call_args_list
                            if c.args[0] == "tool_start"]
        assert tool_start_calls == []

    def test_virtual_tool_start_case_insensitive(self):
        """Covers `.lower()` -- config value casing shouldn't matter."""
        s = self._make_endstop_stepper({
            ("AFC_extruder", "extruder", "pin_tool_start"): "VIRTUAL",
        })

        s._init_endstops()

        tool_start_calls = [c for c in s._add_endstop.call_args_list
                            if c.args[0] == "tool_start"]
        assert tool_start_calls == []

    def test_none_tool_start_pin_does_not_match_virtual_branch(self):
        """Covers the `tool_start_pin is not None` guard's False branch: a
        missing pin_tool_start must not raise from the virtual-check itself
        (AttributeError on NoneType.lower) and instead fall through to the
        `elif tool_start_pin != 'buffer'` branch."""
        s = self._make_endstop_stepper({
            ("AFC_extruder", "extruder", "pin_tool_start"): None,
        })

        s._init_endstops()  # should not raise on None.lower()

        tool_start_calls = [c for c in s._add_endstop.call_args_list
                            if c.args[0] == "tool_start"]
        assert len(tool_start_calls) == 1
        assert tool_start_calls[0].args[1] is None

    def test_real_pin_still_registers_tool_start_endstop(self):
        """Regression check: a normal hardware pin is unaffected by the
        virtual-sensor addition."""
        s = self._make_endstop_stepper({
            ("AFC_extruder", "extruder", "pin_tool_start"): "^PD3",
        })

        s._init_endstops()

        tool_start_calls = [c for c in s._add_endstop.call_args_list
                            if c.args[0] == "tool_start"]
        assert len(tool_start_calls) == 1
        assert tool_start_calls[0].args[1] == "^PD3"


class TestInitEndstopsU1ToolStart:
    """Exercises the U1-style motion sensor branch inside _init_endstops():
    pin_tool_start is unset (u1_filament_sensor_name used instead), so the
    extruder's software PollingEndstopWrapper is homed against instead of a
    pin-based endstop."""

    def _make_endstop_stepper(self, section_values, tool_start_endstop=None, name="lane1"):
        s = TestInitEndstopsFpsPfsBuffer()._make_endstop_stepper(section_values, name)
        s.extruder_obj = MagicMock()
        s.extruder_obj.tool_start_endstop = tool_start_endstop
        s.extruder_obj.get_tool_start_endstop_for_lane = MagicMock(
            return_value=tool_start_endstop)
        return s

    def test_u1_sensor_registers_the_polling_endstop(self):
        """Covers that _init_endstops asks for a per-lane clone (keyed on
        this stepper's own name) instead of homing against the extruder's
        shared tool_start_endstop directly."""
        per_lane_endstop = MagicMock()
        s = self._make_endstop_stepper({
            ("AFC_extruder", "extruder", "pin_tool_start"): None,
        }, tool_start_endstop=MagicMock())
        s.extruder_obj.get_tool_start_endstop_for_lane = MagicMock(
            return_value=per_lane_endstop)

        s._init_endstops()

        s.extruder_obj.get_tool_start_endstop_for_lane.assert_called_once_with("lane1")
        tool_start_calls = [c for c in s._add_endstop.call_args_list
                            if c.args[0] == "tool_start"]
        assert len(tool_start_calls) == 1
        assert tool_start_calls[0].args[1] is None
        assert tool_start_calls[0].kwargs.get("mcu_endstop") is per_lane_endstop

    def test_no_extruder_obj_falls_back_to_generic_none_pin_branch(self):
        """Covers the double-getattr guard: when extruder_obj isn't set yet
        (e.g. a stepper built outside normal lifecycle ordering), this must
        not raise and should fall through like any other None pin."""
        s = TestInitEndstopsFpsPfsBuffer()._make_endstop_stepper({
            ("AFC_extruder", "extruder", "pin_tool_start"): None,
        })
        assert not hasattr(s, "extruder_obj")

        s._init_endstops()  # should not raise

        tool_start_calls = [c for c in s._add_endstop.call_args_list
                            if c.args[0] == "tool_start"]
        assert len(tool_start_calls) == 1
        assert tool_start_calls[0].kwargs.get("mcu_endstop") is None

    def test_real_pin_takes_priority_over_u1_endstop(self):
        """A lane with both a real pin_tool_start AND a leftover
        tool_start_endstop (shouldn't normally happen -- AFCExtruder only
        builds one or the other) uses the pin, matching _init_endstops'
        branch order."""
        endstop = MagicMock()
        s = self._make_endstop_stepper({
            ("AFC_extruder", "extruder", "pin_tool_start"): "^PD3",
        }, tool_start_endstop=endstop)

        s._init_endstops()

        tool_start_calls = [c for c in s._add_endstop.call_args_list
                            if c.args[0] == "tool_start"]
        assert len(tool_start_calls) == 1
        assert tool_start_calls[0].args[1] == "^PD3"
        assert tool_start_calls[0].kwargs.get("mcu_endstop") is None
        s.extruder_obj.get_tool_start_endstop_for_lane.assert_not_called()


class TestAddEndstopMcuEndstopParam:
    """Exercises _add_endstop's mcu_endstop parameter, which lets a
    pre-built MCU endstop (e.g. an FPS software endstop) be registered
    directly, bypassing pin-based endstop creation.

    Also asserts every self.logger call the method makes (info/debug on the
    success paths, plus the three exception-handling log calls), since those
    are all real, user-visible log lines and not just incidental behavior.
    """

    def _make_add_endstop_stepper(self, name="lane1"):
        s = AFCExtruderStepper.__new__(AFCExtruderStepper)
        from tests.conftest import MockAFC, MockPrinter, MockLogger

        afc = MockAFC()
        afc.logger = MockLogger()
        printer = MockPrinter(afc=afc)

        s.printer = printer
        s.afc = afc
        s.logger = afc.logger
        s.name = name
        s.lane = name
        s._endstops = {}
        s._ppins = MagicMock()
        s._qes = MagicMock()
        s.extruder_stepper = MagicMock()

        return s

    def test_mcu_endstop_provided_skips_pin_based_setup(self):
        s = self._make_add_endstop_stepper()
        sentinel_endstop = MagicMock(name="fps_endstop")

        s._add_endstop("buffer_advance", None, "buffer_adv", mcu_endstop=sentinel_endstop)

        s._ppins.setup_pin.assert_not_called()
        s._ppins.allow_multi_use_pin.assert_not_called()
        s._qes.register_endstop.assert_called_once_with(sentinel_endstop, "buffer_adv")
        sentinel_endstop.add_stepper.assert_called_once_with(
            s.extruder_stepper.stepper)
        assert s._endstops["buffer_advance"] == (sentinel_endstop, "buffer_adv")
        assert s.logger.messages == [
            ("debug", "lane1 adding endstop buffer_advance:buffer_adv:None"),
        ]

    def test_mcu_endstop_uses_fullname_when_provided(self):
        s = self._make_add_endstop_stepper()
        sentinel_endstop = MagicMock(name="fps_endstop")

        s._add_endstop("tool_start", None, "tool_start", fullname="lane1_tool_start",
                       mcu_endstop=sentinel_endstop)

        s._qes.register_endstop.assert_called_once_with(sentinel_endstop, "lane1_tool_start")
        assert s._endstops["tool_start"] == (sentinel_endstop, "lane1_tool_start")
        assert s.logger.messages == [
            ("debug", "lane1 adding endstop tool_start:lane1_tool_start:None"),
        ]

    def test_no_pin_and_no_mcu_endstop_logs_and_returns(self):
        """Regression check: existing behavior when neither pin nor
        mcu_endstop is supplied should be unchanged."""
        s = self._make_add_endstop_stepper()

        s._add_endstop("buffer_advance", None, "buffer_adv")

        s._qes.register_endstop.assert_not_called()
        assert "buffer_advance" not in s._endstops
        assert s.logger.messages == [
            ("info", "Pin for buffer_advance is none for lane1"),
        ]

    def test_pin_provided_uses_normal_pin_based_setup(self):
        """Regression check: normal pin-based endstop creation still works
        after the mcu_endstop parameter was added."""
        s = self._make_add_endstop_stepper()
        pin_based_endstop = MagicMock(name="pin_based_endstop")
        s._ppins.setup_pin.return_value = pin_based_endstop

        s._add_endstop("hub", "PC5", "hub")

        s._ppins.allow_multi_use_pin.assert_called_once_with("PC5")
        s._ppins.setup_pin.assert_called_once_with("endstop", "PC5")
        s._qes.register_endstop.assert_called_once_with(pin_based_endstop, "hub")
        pin_based_endstop.add_stepper.assert_called_once_with(
            s.extruder_stepper.stepper)
        assert s._endstops["hub"] == (pin_based_endstop, "hub")
        assert s.logger.messages == [
            ("debug", "lane1 adding endstop hub:hub:PC5"),
        ]

    def test_pulldown_pin_strips_prefix_for_allow_multi_use_pin(self):
        s = self._make_add_endstop_stepper()
        pin_based_endstop = MagicMock(name="pin_based_endstop")
        s._ppins.setup_pin.return_value = pin_based_endstop

        s._add_endstop("hub", "~PC5", "hub")

        s._ppins.allow_multi_use_pin.assert_called_once_with("PC5")
        s._ppins.parse_pin.assert_called_once_with("~PC5", True, True)
        s._ppins.setup_pin.assert_called_once_with("endstop", "~PC5")
        s._qes.register_endstop.assert_called_once_with(pin_based_endstop, "hub")
        assert s._endstops["hub"] == (pin_based_endstop, "hub")
        assert s.logger.messages == [
            ("debug", "lane1 adding endstop hub:hub:~PC5"),
        ]

    def test_tool_end_pulldown_and_invert_pin_registers_endstop(self):
        s = self._make_add_endstop_stepper()
        pin_based_endstop = MagicMock(name="pin_based_endstop")
        s._ppins.setup_pin.return_value = pin_based_endstop

        s._add_endstop("tool_end", "!~PA15", "tool_end")

        s._ppins.allow_multi_use_pin.assert_called_once_with("PA15")
        s._ppins.parse_pin.assert_called_once_with("!~PA15", True, True)
        s._ppins.setup_pin.assert_called_once_with("endstop", "!~PA15")
        s._qes.register_endstop.assert_called_once_with(pin_based_endstop, "tool_end")
        pin_based_endstop.add_stepper.assert_called_once_with(s.extruder_stepper.stepper)
        assert s._endstops["tool_end"] == (pin_based_endstop, "tool_end")
        assert s.logger.messages == [
            ("debug", "lane1 adding endstop tool_end:tool_end:!~PA15"),
        ]

    def test_pin_and_mcu_endstop_both_provided_pin_wins(self):
        """Proves `pin is None` is required for the mcu_endstop bypass, not
        just `mcu_endstop is not None` alone: when both are supplied, the
        pin-based path is used and the passed-in mcu_endstop is discarded in
        favor of the one built from the pin."""
        s = self._make_add_endstop_stepper()
        pin_based_endstop = MagicMock(name="pin_based_endstop")
        s._ppins.setup_pin.return_value = pin_based_endstop
        ignored_endstop = MagicMock(name="should_be_ignored")

        s._add_endstop("hub", "PC5", "hub", mcu_endstop=ignored_endstop)

        s._ppins.allow_multi_use_pin.assert_called_once_with("PC5")
        s._ppins.setup_pin.assert_called_once_with("endstop", "PC5")
        s._qes.register_endstop.assert_called_once_with(pin_based_endstop, "hub")
        pin_based_endstop.add_stepper.assert_called_once_with(
            s.extruder_stepper.stepper)
        ignored_endstop.add_stepper.assert_not_called()
        assert s._endstops["hub"] == (pin_based_endstop, "hub")
        assert s.logger.messages == [
            ("debug", "lane1 adding endstop hub:hub:PC5"),
        ]

    def test_pin_parsing_exception_logs_and_returns(self):
        """Covers the pin-parsing except branch: allow_multi_use_pin/parse_pin/
        setup_pin raising should log twice and return without registering."""
        s = self._make_add_endstop_stepper()
        s._ppins.allow_multi_use_pin.side_effect = ValueError("bad pin token")

        s._add_endstop("hub", "PC5", "hub")

        s._qes.register_endstop.assert_not_called()
        assert "hub" not in s._endstops
        assert s.logger.messages == [
            ("info", "Error parsing pin for hub is none for lane1"),
            ("info", "bad pin token"),
        ]

    def test_register_endstop_exception_is_logged_but_does_not_raise(self):
        """register_endstop raising should be caught, logged, and execution
        should continue on to still record the endstop and debug log."""
        s = self._make_add_endstop_stepper()
        sentinel_endstop = MagicMock(name="fps_endstop")
        s._qes.register_endstop.side_effect = Exception("already registered")

        s._add_endstop("buffer_advance", None, "buffer_adv", mcu_endstop=sentinel_endstop)

        sentinel_endstop.add_stepper.assert_called_once_with(
            s.extruder_stepper.stepper)
        assert s._endstops["buffer_advance"] == (sentinel_endstop, "buffer_adv")
        assert s.logger.messages == [
            ("info", "Error when registering buffer_adv as endstop for lane1"),
            ("debug", "lane1 adding endstop buffer_advance:buffer_adv:None"),
        ]

    def test_add_stepper_exception_is_logged_but_does_not_raise(self):
        """add_stepper raising should be caught, logged, and execution should
        still continue on to record the endstop and debug log."""
        s = self._make_add_endstop_stepper()
        sentinel_endstop = MagicMock(name="fps_endstop")
        sentinel_endstop.add_stepper.side_effect = Exception("stepper mismatch")

        s._add_endstop("buffer_advance", None, "buffer_adv", mcu_endstop=sentinel_endstop)

        s._qes.register_endstop.assert_called_once_with(sentinel_endstop, "buffer_adv")
        assert s._endstops["buffer_advance"] == (sentinel_endstop, "buffer_adv")
        assert s.logger.messages == [
            ("info", "Error when registering stepper lane1"),
            ("debug", "lane1 adding endstop buffer_advance:buffer_adv:None"),
        ]


class TestDoHomingMove:
    """Covers do_homing_move's manual_home kwargs construction: the
    probe_pos/gcmd feature-detection flags set on self.afc by
    AFC._detect_manual_home_signature are independent of each other, so
    each is exercised true/false on its own and together. gcmd support was
    added to make AFC work with Kalico PR #1052, which made manual_home's
    gcmd parameter required.
    """

    def _make_homing_stepper(self, movepos=10.0, endstop_name="load"):
        s = _make_stepper()
        endstop_mock = MagicMock(name="endstop")
        s._endstops = {endstop_name: (endstop_mock, endstop_name)}
        s.extruder_stepper.stepper.get_mcu_position = MagicMock(return_value=1000)
        s.extruder_stepper.stepper.get_step_dist = MagicMock(return_value=0.01)
        phoming = MagicMock(name="phoming")
        s.printer._objects["homing"] = phoming
        s.gcode.create_gcode_command = MagicMock(return_value=MagicMock(name="gcmd"))
        return s, endstop_mock, phoming

    def _expected_log_messages(self, name="lane1", endstop_spec="load",
                               movepos=10.0, speed=5.0, accel=100.0):
        return [
            ("debug", f"[AFC_stepper:{name}] Homing start endstop={endstop_spec} "
                      f"movepos={movepos} speed={speed} accel={accel}"),
            ("debug", f"Homed lane {name} to ENDSTOP={endstop_spec} trigger after "
                      f"0.000mm (steps=0 dt=0.000s)"),
        ]

    def test_neither_flag_passes_no_extra_kwargs(self):
        s, endstop_mock, phoming = self._make_homing_stepper()
        s.afc.manual_home_has_probe_pos_param = False
        s.afc.manual_home_requires_gcmd = False

        homed, dist = s.do_homing_move(10.0, 5.0, 100.0, "load", assist_active=False)

        assert homed is True
        assert dist == 0.0
        phoming.manual_home.assert_called_once_with(
            toolhead=s, endstops=[(endstop_mock, "load")], pos=[10.0, 0., 0., 0.], speed=5.0,
            triggered=True, check_triggered=True)
        s.gcode.create_gcode_command.assert_not_called()
        assert s.logger.messages == self._expected_log_messages()

    def test_probe_pos_flag_alone_adds_only_probe_pos(self):
        s, endstop_mock, phoming = self._make_homing_stepper()
        s.afc.manual_home_has_probe_pos_param = True
        s.afc.manual_home_requires_gcmd = False

        homed, dist = s.do_homing_move(10.0, 5.0, 100.0, "load", assist_active=False)

        assert homed is True
        phoming.manual_home.assert_called_once_with(
            toolhead=s, endstops=[(endstop_mock, "load")], pos=[10.0, 0., 0., 0.], speed=5.0,
            triggered=True, check_triggered=True, probe_pos=False)
        s.gcode.create_gcode_command.assert_not_called()

    def test_gcmd_flag_alone_adds_only_synthesized_gcmd(self):
        s, endstop_mock, phoming = self._make_homing_stepper()
        s.afc.manual_home_has_probe_pos_param = False
        s.afc.manual_home_requires_gcmd = True
        sentinel_gcmd = MagicMock(name="sentinel_gcmd")
        s.gcode.create_gcode_command = MagicMock(return_value=sentinel_gcmd)

        homed, dist = s.do_homing_move(10.0, 5.0, 100.0, "load", assist_active=False)

        assert homed is True
        phoming.manual_home.assert_called_once_with(
            toolhead=s, endstops=[(endstop_mock, "load")], pos=[10.0, 0., 0., 0.], speed=5.0,
            triggered=True, check_triggered=True, gcmd=sentinel_gcmd)
        s.gcode.create_gcode_command.assert_called_once_with("", "", {})

    def test_both_flags_add_both_probe_pos_and_gcmd(self):
        s, endstop_mock, phoming = self._make_homing_stepper()
        s.afc.manual_home_has_probe_pos_param = True
        s.afc.manual_home_requires_gcmd = True
        sentinel_gcmd = MagicMock(name="sentinel_gcmd")
        s.gcode.create_gcode_command = MagicMock(return_value=sentinel_gcmd)

        homed, dist = s.do_homing_move(10.0, 5.0, 100.0, "load", assist_active=False)

        assert homed is True
        phoming.manual_home.assert_called_once_with(
            toolhead=s, endstops=[(endstop_mock, "load")], pos=[10.0, 0., 0., 0.], speed=5.0,
            triggered=True, check_triggered=True, probe_pos=False, gcmd=sentinel_gcmd)
