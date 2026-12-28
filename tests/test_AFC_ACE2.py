"""Unit tests for extras/AFC_ACE2.py."""

from __future__ import annotations

import configparser
import importlib.util
import sys
from typing import Any, Dict, Optional

import pytest

from extras.AFC_ACE2 import ACE2Connection, afcACE2, load_config_prefix
from tests.ace_helpers import (
    ace2_jam_message, AceConfig, AcePrinter, FakeAce2Connection, LaneSpec, make_ace2_unit,
    make_fake_ace_connection,
)


def _exec_afc_ace2_with_blocked_dependency(blocked_module_name: str) -> None:
    """Execute a throw-away copy of extras/AFC_ACE2.py's module-level code with
    `blocked_module_name` forced to fail import, to exercise the file's top-level
    ``try: from X import Y / except: raise error(...)`` guards.

    This never touches the real, already-imported ``extras.AFC_ACE2`` module that
    the rest of this test suite depends on: the copy is loaded under a throwaway
    module name and discarded afterward, whether or not it raises. Blocking an
    import via ``sys.modules[name] = None`` makes any import of that name raise
    ImportError immediately, without touching the module itself.

    :param blocked_module_name: dotted module name to block
    """
    import extras.AFC_ACE2 as real_module
    fresh_name = "extras.AFC_ACE2_import_guard_probe"
    original_blocked_module = sys.modules.get(blocked_module_name)
    sys.modules[blocked_module_name] = None
    try:
        spec = importlib.util.spec_from_file_location(fresh_name, real_module.__file__)
        fresh = importlib.util.module_from_spec(spec)
        sys.modules[fresh_name] = fresh
        try:
            spec.loader.exec_module(fresh)
        finally:
            sys.modules.pop(fresh_name, None)
    finally:
        if original_blocked_module is not None:
            sys.modules[blocked_module_name] = original_blocked_module
        else:
            sys.modules.pop(blocked_module_name, None)


class TestModuleImportGuards:
    """Covers the module-level `try/except: raise error(...)` guards in
    AFC_ACE2.py, one per dependency import."""

    def test_afc_utils_error_str_import_failure_raises_configparser_error(self):
        """The very first guard imports ERROR_STR itself from afc_lib.utils, so it
        can't use ERROR_STR.format(...) in its own except clause."""
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_ace2_with_blocked_dependency("afc_lib.utils")
        assert str(exc_info.value).startswith(
            "Error when trying to import afc_lib.utils.ERROR_STR")

    def test_afc_ace_v2_import_failure_raises_configparser_error(self):
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_ace2_with_blocked_dependency("afc_lib.unit.ace.v2")
        assert str(exc_info.value).startswith(
            "Error trying to import afc_lib.unit.ace.v2, please rerun install-afc.sh")


class TestAfcACE2Init:
    def test_ace_uid_non_integer_raises_config_error(self):
        # "abc" cannot parse as int: the except ValueError branch leaves nums
        # empty, which then also fails the length-3 check below it.
        with pytest.raises(configparser.Error) as excinfo:
            make_ace2_unit(values={"ace_uid": "11,abc,33"})

        assert str(excinfo.value) == (
            "[AFC_ACE2 Ace2_1] ace_uid must be three integers 'uid1,uid2,uid3' "
            "(copy them from the discover line in AFC_ACE_serial.log); "
            "got '11,abc,33'")

    def test_ace_uid_wrong_count_raises_config_error(self):
        # Two valid integers parse fine, but still fail the length-3 check
        # without ever raising ValueError.
        with pytest.raises(configparser.Error) as excinfo:
            make_ace2_unit(values={"ace_uid": "11,22"})

        assert str(excinfo.value) == (
            "[AFC_ACE2 Ace2_1] ace_uid must be three integers 'uid1,uid2,uid3' "
            "(copy them from the discover line in AFC_ACE_serial.log); "
            "got '11,22'")


class TestLoadConfigPrefix:
    def test_returns_configured_afcace2_instance(self):
        # Reuses the first unit's already-registered hub/extruder section
        # names; load_config_prefix only constructs the instance, it does not
        # dereference them (that happens later, on handle_connect).
        unit = make_ace2_unit()
        printer = unit.printer
        cfg = {"serial_port": "/dev/ttyACM9", "hub": f"{unit.name}_hub",
              "extruder": "extruder", "ace_index": 3}
        config = AceConfig("AFC_ACE2 Ace2_2", printer, cfg)

        result = load_config_prefix(config)

        assert isinstance(result, afcACE2)
        assert result.name == "Ace2_2"
        assert result.serial_port == "/dev/ttyACM9"
        assert result.ace_index == 3


class TestAfcACE2ApplyFeedCheck:
    class RefusingLink(FakeAce2Connection):
        """A scripted link whose fire-and-forget sends raise, as a wedged port does."""
        error: Optional[BaseException] = None

        def send_command_async(self, method: str,
                               params: Optional[Dict[str, Any]] = None) -> None:
            """
            Record the send as the scripted link does, then raise .error.

            :param method: method name
            :param params: params dict
            """
            super().send_command_async(method, params)
            if self.error is not None:
                raise self.error

    def test_no_ace_returns_without_send(self):
        unit = make_ace2_unit(connection=None)

        unit._apply_feed_check()

        # Neither the info line of a send nor the warning of a failed one.
        assert unit.printer.logger.messages == []
        assert unit.printer.timeline == []

    def test_success_sends_and_logs_info(self):
        unit = make_ace2_unit(values={"feed_check_length": 150, "feed_error_length": 130})

        unit._apply_feed_check()

        assert unit._ace.async_commands == [
            ("set_feed_check", {"check_length": 150, "error_length": 130})]
        assert unit.printer.logger.messages == [
            ("info", "ACE2 Ace2_1: feed check set check_length=150 error_length=130")]

    def test_send_failure_logs_warning(self):
        printer = AcePrinter()
        link = make_fake_ace_connection(ace2=True, printer=printer, cls=self.RefusingLink)
        link.error = RuntimeError("serial down")
        unit = make_ace2_unit(printer=printer, connection=link)

        unit._apply_feed_check()

        assert link.async_commands == [
            ("set_feed_check", {"check_length": 200, "error_length": 185})]
        assert printer.logger.messages == [
            ("warning", "ACE2 Ace2_1: set_feed_check failed (non-fatal): serial down")]


class TestAfcACE2Staging:
    OFF = [("set_rfid_enable", {"index": s, "enable": False}) for s in range(4)]

    def test_defaults_skip_the_factory_autostage(self):
        unit = make_ace2_unit()
        assert (unit.skip_factory_autostage, unit.stage_initial_dist) == (True, 330.0)
        # Derived default: stage_initial_dist - 25.
        assert unit.eject_buffer == 305.0

    def test_eject_buffer_override_wins_over_the_derived_default(self):
        unit = make_ace2_unit(values={"eject_buffer": 200.0})
        assert (unit.stage_initial_dist, unit.eject_buffer) == (330.0, 200.0)

    def test_short_stage_initial_dist_clamps_eject_buffer_to_zero(self):
        # stage_initial_dist - 25 would be negative; the derived default clamps
        # to 0 instead of handing getfloat's minval=0.0 a rejected default.
        unit = make_ace2_unit(values={"stage_initial_dist": 5.0})
        assert (unit.stage_initial_dist, unit.eject_buffer) == (5.0, 25.0)

    def test_factory_staging_has_no_initial_load(self):
        unit = make_ace2_unit(values={"skip_factory_autostage": False,
                                      "stage_initial_dist": 300.0})
        assert unit.stage_initial_dist == 0.0
        # Factory autostaging (stage_initial_dist 0) keeps afcACE's own eject_buffer
        # default rather than deriving one from stage_initial_dist.
        assert unit.eject_buffer == 475.0

    def test_the_rfid_section_still_sets_them_for_the_unit(self):
        printer = AcePrinter()
        printer.add_section("AFC_ACE2_rfid", object(), {"skip_factory_autostage": False,
                                                        "stage_initial_dist": 300.0})
        unit = make_ace2_unit(printer=printer)
        # Its skip_factory_autostage False leaves staging to the firmware, so no distance.
        assert (unit.skip_factory_autostage, unit.stage_initial_dist) == (False, 0.0)

    def test_the_rfid_sections_distance_when_the_unit_skips(self):
        printer = AcePrinter()
        printer.add_section("AFC_ACE2_rfid", object(), {"stage_initial_dist": 300.0})
        unit = make_ace2_unit(printer=printer)
        assert (unit.skip_factory_autostage, unit.stage_initial_dist) == (True, 300.0)

    def test_the_unit_wins_over_the_rfid_section(self):
        printer = AcePrinter()
        printer.add_section("AFC_ACE2_rfid", object(), {"skip_factory_autostage": False,
                                                        "stage_initial_dist": 300.0})
        unit = make_ace2_unit(printer=printer, values={"skip_factory_autostage": True,
                                                       "stage_initial_dist": 400.0})
        assert (unit.skip_factory_autostage, unit.stage_initial_dist) == (True, 400.0)

    def test_identify_off_on_every_slot(self):
        unit = make_ace2_unit()

        unit._handle_ace_connected(unit, False)

        assert unit._ace.async_commands == self.OFF
        assert unit.printer.logger.messages == [
            ("info", "ACE2 Ace2_1: factory identify off for every slot")]

    def test_factory_staging_turns_identify_on(self):
        unit = make_ace2_unit(values={"skip_factory_autostage": False})

        unit._handle_ace_connected(unit, False)

        assert unit._ace.async_commands == [
            ("set_rfid_enable", {"index": s, "enable": True}) for s in range(4)]
        assert unit.printer.logger.messages == [
            ("info", "ACE2 Ace2_1: factory identify on for every slot")]

    def test_identify_left_alone_while_disconnected(self):
        unit = make_ace2_unit(connection=None)

        unit._handle_ace_connected(unit, False)

        assert unit._ace is None
        assert unit.printer.logger.messages == []

    def test_identify_failure_is_logged(self):
        printer = AcePrinter()
        link = make_fake_ace_connection(ace2=True, printer=printer,
                                        cls=TestAfcACE2ApplyFeedCheck.RefusingLink)
        link.error = RuntimeError("serial down")
        unit = make_ace2_unit(printer=printer, connection=link)

        unit._handle_ace_connected(unit, False)

        # The first send raised, so the rest of the slots were not sent.
        assert link.async_commands == [self.OFF[0]]
        assert printer.logger.messages == [
            ("warning", "ACE2 Ace2_1: factory identify off failed (non-fatal): serial down")]

    def test_another_units_connect_is_left_alone(self):
        unit = make_ace2_unit()

        unit._handle_ace_connected(object(), False)

        assert unit._ace.async_commands == []

    def test_connect_turns_identify_off(self):
        unit = make_ace2_unit(connect=False)

        with unit.printer.connections.routed():
            unit._deferred_ace_connect(unit.printer.reactor.monotonic())

        sent = [cmd for cmd in unit._ace.async_commands if cmd[0] == "set_rfid_enable"]
        assert sent == self.OFF
        assert ("afc_ace:connected", (unit, False)) in unit.printer.events

    @pytest.mark.parametrize("values,initial", [
        ({}, 330.0), ({"stage_initial_dist": 250.0}, 250.0),
        ({"skip_factory_autostage": False}, 0.0)])
    def test_staging_starts_from_the_initial_load(self, values, initial):
        unit = make_ace2_unit(lanes=[LaneSpec("lane0", prep=True)], values=values)
        seen = []

        def begin(lane: Any, ctx: Dict[str, Any]) -> None:
            """
            :param lane: lane being staged
            :param ctx: the stage context
            """
            seen.append(ctx["initial"])
            ctx["removed"] = True                        # stop before any feed

        unit.printer.register_event_handler("afc_ace:stage_probe_begin", begin)

        assert unit._feed_to_hub_probing(unit.lanes["lane0"], 0, dist_hub=200.0) is False
        assert seen == [initial]


class TestAfcACE2CheckStuck:
    STUCK = "stuck spool (encoder saw no movement while feeding)"

    @staticmethod
    def _unit(**kwargs: Any) -> afcACE2:
        """
        :param kwargs: make_ace2_unit keywords over the defaults
        :return afcACE2: printing, lane1 (slot 0) loaded in the tool, lane2 (slot 1) prepped
        """
        options: Dict[str, Any] = {
            "lanes": [LaneSpec("lane1", prep=True, tool_loaded=True),
                      LaneSpec("lane2", prep=True)],
            "in_print": True}
        options.update(kwargs)
        return make_ace2_unit(**options)

    @staticmethod
    def _status(*slot_states: str) -> Dict[str, Any]:
        """
        :param slot_states: each slot's slot_status
        :return dict: a decoded GET_STATUS result
        """
        return {"status": "ready",
                "slots": [{"index": index, "slot_status": state}
                          for index, state in enumerate(slot_states)]}

    def test_jam_on_active_slot_schedules_handler_once(self):
        unit = self._unit(feed_assist_active=[0])
        printer = unit.printer

        unit._check_stuck(self._status("stuck_error", "ready"))
        unit._check_stuck(self._status("stuck_error", "ready"))

        assert unit._stuck_tripped is True
        # Deferred once for both heartbeats, and nothing paused yet.
        assert len(printer.reactor.pending) == 1
        assert printer.afc.error.AFC_error.calls == []
        printer.reactor.run_callbacks()
        assert unit._ace.commands == [("get_status", {}), ("stop_feed_assist", {"index": 0})]
        assert printer.afc.error.AFC_error.calls == [
            ((ace2_jam_message("lane1", self.STUCK),), {"pause": True, "gcmd": "callback"})]
        assert printer.logger.messages == []

    @pytest.mark.parametrize("state,what", [
        ("stuck_error", STUCK),
        ("tangled_error", "tangled spool"),
        ("assist_error", "feed-assist slip (encoder fell behind the motor)"),
        ("motor_error", "motor error"),
    ])
    def test_all_jam_states_trip(self, state, what):
        unit = self._unit()

        unit._check_stuck(self._status(state, "ready"))

        assert unit._stuck_tripped is True
        assert len(unit.printer.reactor.pending) == 1
        # The deferred handler is told the lane and the state that tripped.
        unit.printer.reactor.run_callbacks()
        assert unit.printer.afc.error.AFC_error.calls == [
            ((ace2_jam_message("lane1", what),), {"pause": True, "gcmd": "callback"})]
        assert unit.printer.logger.messages == []

    def test_recovery_rearms_latch(self):
        unit = self._unit()

        unit._check_stuck(self._status("tangled_error"))
        assert unit._stuck_tripped is True
        unit._check_stuck(self._status("ready"))
        assert unit._stuck_tripped is False
        unit._check_stuck(self._status("stuck_error"))

        assert unit._stuck_tripped is True
        assert len(unit.printer.reactor.pending) == 2
        assert unit.printer.logger.messages == []

    @pytest.mark.parametrize("state", [
        "ready", "assisting", "feeding", "feed_error", "rollback_error", "preload_error",
        "unknown"])
    def test_healthy_slot_never_trips(self, state):
        # Feed, rollback and preload errors belong to loading, not to a jam.
        unit = self._unit()
        unit._stuck_tripped = True

        unit._check_stuck(self._status(state))

        # Re-armed for the next jam.
        assert unit._stuck_tripped is False
        assert unit.printer.reactor.pending == []
        assert unit.printer.logger.messages == []

    def test_idle_slot_error_never_trips(self):
        # Only the active lane's slot counts: a stale error on idle lane2
        # cannot pause a healthy print.
        unit = self._unit()
        unit._stuck_tripped = True

        unit._check_stuck(self._status("ready", "stuck_error"))

        assert unit._stuck_tripped is False
        assert unit.printer.reactor.pending == []
        assert unit.printer.logger.messages == []

    def test_detection_disabled_by_config(self):
        # Not printing, so reaching the print-state check would clear the latch.
        unit = self._unit(values={"stuck_spool_detection": False}, in_print=False)
        unit._stuck_tripped = True

        unit._check_stuck(self._status("stuck_error"))

        assert unit._stuck_tripped is True
        assert unit.printer.reactor.pending == []
        assert unit.printer.logger.messages == []

    def test_not_printing_resets_and_skips(self):
        unit = self._unit(in_print=False)
        unit._stuck_tripped = True

        unit._check_stuck(self._status("stuck_error"))

        assert unit._stuck_tripped is False
        assert unit.printer.reactor.pending == []
        assert unit.printer.logger.messages == []

    def test_paused_print_resets_and_skips(self):
        unit = self._unit(paused=True)
        unit._stuck_tripped = True

        unit._check_stuck(self._status("stuck_error"))

        assert unit._stuck_tripped is False
        assert unit.printer.reactor.pending == []
        assert unit.printer.logger.messages == []

    def test_no_active_lane_resets_and_skips(self):
        unit = self._unit(lanes=[LaneSpec("lane1", prep=True), LaneSpec("lane2", prep=True)])
        unit._stuck_tripped = True

        unit._check_stuck(self._status("stuck_error"))

        assert unit._stuck_tripped is False
        assert unit.printer.reactor.pending == []
        assert unit.printer.logger.messages == []

    def test_active_lane_missing_from_slot_map_skips(self):
        unit = self._unit()
        del unit._slot_map["lane1"]
        unit._stuck_tripped = True

        unit._check_stuck(self._status("stuck_error"))

        # Returned without touching the latch: no slot to read.
        assert unit._stuck_tripped is True
        assert unit.printer.reactor.pending == []
        assert unit.printer.logger.messages == []

    def test_malformed_status_is_ignored(self):
        unit = self._unit()
        unit._stuck_tripped = True

        # Each returns without reading a state, so the latch is not re-armed:
        # no slots key, slots not a list (even a tuple of healthy entries), the
        # active slot out of range, and a slot entry that is not a dict.
        for result in ({}, {"slots": "garbage"}, {"slots": ({"slot_status": "ready"},)},
                       {"slots": []}, {"slots": ["not-a-dict"]}):
            unit._check_stuck(result)
            assert unit._stuck_tripped is True

        assert unit.printer.reactor.pending == []
        assert unit.printer.logger.messages == []


class TestAfcACE2HandleEncoderJam:
    class UnreadableLink(FakeAce2Connection):
        """A scripted link whose state cannot be read, as a port torn down mid-call."""

        @property
        def connected(self) -> bool:
            """
            :return bool: never; reading it raises
            """
            error_str = "link state unreadable"
            raise OSError(error_str)

    @staticmethod
    def _unit(**kwargs: Any) -> afcACE2:
        """
        :param kwargs: make_ace2_unit keywords over the defaults
        :return afcACE2: lane1 (slot 0) and lane2 (slot 1), both assisting
        """
        options: Dict[str, Any] = {
            "lanes": [LaneSpec("lane1", prep=True, tool_loaded=True),
                      LaneSpec("lane2", prep=True)],
            "in_print": True, "feed_assist_active": [0, 1]}
        options.update(kwargs)
        return make_ace2_unit(**options)

    def test_stuck_error_stops_assist_and_pauses_via_afc(self):
        unit = self._unit()
        printer = unit.printer
        message = ace2_jam_message(
            "lane1", "stuck spool (encoder saw no movement while feeding)")

        unit._handle_encoder_jam("lane1", 0, "stuck_error")

        # Assist on the jammed slot stops before the pause.
        assert unit._feed_assist_active == {1}
        assert printer.timeline == [("send_command", ("get_status", {})),
                                    ("send_command", ("stop_feed_assist", {"index": 0})),
                                    ("AFC_error", message)]
        assert printer.afc.error.AFC_error.calls == [
            ((message,), {"pause": True, "gcmd": "callback"})]
        assert printer.gcode.run_script_from_command.calls == []
        assert printer.logger.messages == []

    @pytest.mark.parametrize("state,what", [
        ("tangled_error", "tangled spool"),
        ("assist_error", "feed-assist slip (encoder fell behind the motor)"),
        ("motor_error", "motor error"),
        ("weird_error", "weird_error"),
    ])
    def test_pretty_message_per_state(self, state, what):
        # An unknown state is named as the firmware gave it.
        unit = self._unit()

        unit._handle_encoder_jam("lane2", 1, state)

        assert unit._feed_assist_active == {0}
        assert unit.printer.afc.error.AFC_error.calls == [
            ((ace2_jam_message("lane2", what),), {"pause": True, "gcmd": "callback"})]
        assert unit.printer.logger.messages == []

    def test_stop_assist_exception_is_swallowed(self):
        printer = AcePrinter()
        link = make_fake_ace_connection(ace2=True, printer=printer, cls=self.UnreadableLink)
        unit = self._unit(printer=printer, connection=link)

        unit._handle_encoder_jam("lane1", 0, "stuck_error")

        # Stopping assist raised, and the pause still went through AFC.
        assert unit._feed_assist_active == {0, 1}
        assert link.commands == []
        assert printer.afc.error.AFC_error.calls == [
            ((ace2_jam_message("lane1", "stuck spool (encoder saw no movement while "
                                        "feeding)"),), {"pause": True, "gcmd": "callback"})]
        assert printer.gcode.run_script_from_command.calls == []
        assert printer.logger.messages == []

    def test_afc_error_failure_falls_back_to_gcode_pause(self):
        unit = self._unit()
        printer = unit.printer
        printer.afc.error.AFC_error.raises = RuntimeError("afc down")
        message = ace2_jam_message(
            "lane1", "stuck spool (encoder saw no movement while feeding)")

        unit._handle_encoder_jam("lane1", 0, "stuck_error")

        assert printer.afc.error.AFC_error.calls == [
            ((message,), {"pause": True, "gcmd": "callback"})]
        assert printer.logger.messages == [("error", message)]
        assert printer.gcode.run_script_from_command.calls == [(("PAUSE",), {})]
        assert printer.gcode.run_script.calls == []
        assert unit._feed_assist_active == {1}


class TestAfcACE2MakeConnection:
    def test_builds_ace2_connection(self):
        unit = make_ace2_unit(values={"ace_index": 2, "ace_uid": "11, 22, 33"})
        printer = unit.printer

        conn = unit._make_connection(printer.reactor, "/dev/ttyACE2", printer.logger, 230400)

        assert type(conn) is ACE2Connection
        assert conn._serial_port == "/dev/ttyACE2"
        assert conn._baud_rate == 230400
        # The unit's autodetect binding travels with the connection.
        assert conn._ace_index == 2
        assert conn._ace_uid == (11, 22, 33)
        assert conn._reactor is printer.reactor
        assert conn._logger is printer.logger
        assert conn.connected is False
        assert printer.logger.messages == []


class TestAfcACE2ReaderSiblingSlot:
    def test_pairs_within_range(self):
        # Two readers: slots 0 and 1 share one, slots 2 and 3 the other.
        unit = make_ace2_unit()

        assert [unit._reader_sibling_slot(slot) for slot in range(4)] == [1, 0, 3, 2]

    def test_out_of_range_sibling_returns_none(self):
        unit = make_ace2_unit()

        assert unit._reader_sibling_slot(100) is None
        assert unit._reader_sibling_slot(4) is None
        assert unit._reader_sibling_slot(-1) is None


class TestAce2EncoderScale:
    def test_encoder_scale_constant(self):
        # The encoder reads 1.2342 per commanded mm, so at feed_error_length 185
        # it reaches 228.3: a feed_check_length of 228 fits, 229 never could.
        unit = make_ace2_unit(values={"feed_check_length": 228, "feed_error_length": 185})
        assert (unit.feed_check_length, unit.feed_error_length) == (228, 185)

        with pytest.raises(configparser.Error) as excinfo:
            make_ace2_unit(values={"feed_check_length": 229, "feed_error_length": 185})

        assert str(excinfo.value) == (
            "[AFC_ACE2 Ace2_1] feed_check_length (229) must be < feed_error_length * 1.2342 "
            "= 228, otherwise the encoder can never reach it and every feed raises "
            "FEED_ERROR. Lower feed_check_length to widen tolerance (tolerance_mm ~= "
            "feed_error_length - feed_check_length / 1.2342).")


class TestAfcACE2UsesFirmwareRfid:
    def test_v2_uses_firmware_rfid_false(self):
        # The ACE 2 reads tags host-side, so even on a live link with tag data
        # to give, the startup inventory sends no firmware get_filament_info.
        unit = make_ace2_unit(lanes=["lane1", "lane2"])
        unit._ace.set_reply("get_filament_info", {"index": 0, "sku": "PLA-1", "type": "PLA"})

        unit._sync_inventory()

        assert unit._ace.connected is True
        assert unit._ace.commands == []
        assert unit._slot_inventory == [{}, {}, {}, {}]
        assert unit.printer.logger.messages == []
