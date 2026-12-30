"""Unit tests for lib/src/afc_lib/unit/ace/v2/connection.py."""
from __future__ import annotations

from typing import Any, Dict

import pytest

from afc_lib.unit.ace.v1 import ACESerialError, ACETimeoutError
import afc_lib.unit.ace.v2.connection as afc_ace2_connection_module
from tests.ace_helpers import Ace2Wire, ace2_link, ace2_link_answers, AceLogger, FakeSerial


class TestACE2ConnectionInit:
    def test_sets_up_bus_state_on_top_of_the_base_connection(self):
        printer, conn = ace2_link()

        assert (list(conn._bus_queue), list(conn._bus_polls)) == ([], [])
        assert conn._bus_request_id is None
        assert conn._bus_deadline == 0.0
        assert conn._bus_timer is None
        assert conn._bus_write_errors == {}
        # The base ACEConnection.__init__ ran too.
        assert conn._reactor is printer.reactor
        assert conn._pending == {}


class TestACE2ConnectionBusSubmit:
    def test_default_queues_to_the_command_queue(self):
        printer, conn = ace2_link()
        conn._bus_request_id = 1
        conn._bus_deadline = printer.reactor.now + 10

        conn._bus_submit(2, b"cmd")

        assert list(conn._bus_queue) == [(2, b"cmd", None)]
        assert list(conn._bus_polls) == []

    def test_poll_queues_to_the_poll_queue(self):
        printer, conn = ace2_link()
        conn._bus_request_id = 1
        conn._bus_deadline = printer.reactor.now + 10

        conn._bus_submit(2, b"poll", poll=True)

        assert list(conn._bus_polls) == [(2, b"poll", None)]
        assert list(conn._bus_queue) == []

    def test_log_msg_is_kept_with_the_queued_frame(self):
        printer, conn = ace2_link()
        conn._bus_request_id = 1
        conn._bus_deadline = printer.reactor.now + 10

        conn._bus_submit(2, b"cmd", log_msg="hello")

        assert list(conn._bus_queue) == [(2, b"cmd", "hello")]

    def test_pumps_immediately_when_the_bus_is_free(self):
        printer, conn = ace2_link()

        conn._bus_submit(0, b"cmd")

        assert conn._serial.frames == [b"cmd"]
        assert list(conn._bus_queue) == []


class TestACE2ConnectionBusPump:
    def test_not_connected_does_nothing(self):
        printer, conn = ace2_link()
        conn._connected = False
        conn._bus_queue.append((1, b"cmd", None))

        conn._bus_pump()

        assert conn._serial.frames == []

    def test_no_serial_does_nothing(self):
        printer, conn = ace2_link()
        conn._serial = None
        conn._bus_queue.append((1, b"cmd", None))

        conn._bus_pump()
        # Nothing written and no AttributeError on a None serial: both prove
        # the guard returned before reaching self._serial.write.

    def test_busy_before_the_deadline_waits(self):
        printer, conn = ace2_link()
        conn._bus_request_id = 1
        conn._bus_deadline = printer.reactor.now + 10
        conn._bus_queue.append((2, b"cmd", None))

        conn._bus_pump()

        assert conn._serial.frames == []
        assert conn._bus_request_id == 1

    def test_busy_past_the_deadline_gives_up_and_sends_the_next(self):
        printer, conn = ace2_link()
        conn._bus_request_id = 1
        conn._bus_deadline = printer.reactor.now - 0.1
        conn._bus_queue.append((2, b"cmd", None))

        conn._bus_pump()

        assert printer.logger.messages == [("debug", "ACE2 no reply to id=1 within 0.5s")]
        assert conn._serial.frames == [b"cmd"]
        assert conn._bus_request_id == 2

    def test_empty_queues_do_nothing(self):
        printer, conn = ace2_link()

        conn._bus_pump()

        assert conn._serial.frames == []
        assert conn._bus_request_id is None

    def test_command_queue_is_sent_before_polls(self):
        printer, conn = ace2_link()
        conn._bus_queue.append((1, b"cmd", None))
        conn._bus_polls.append((2, b"poll", None))

        conn._bus_pump()

        assert conn._serial.frames == [b"cmd"]
        assert conn._bus_request_id == 1

    def test_polls_are_sent_once_the_command_queue_is_empty(self):
        printer, conn = ace2_link()
        conn._bus_polls.append((2, b"poll", None))

        conn._bus_pump()

        assert conn._serial.frames == [b"poll"]
        assert conn._bus_request_id == 2

    def test_log_msg_is_logged_once_the_frame_is_sent(self):
        printer, conn = ace2_link()
        conn._bus_queue.append((1, b"cmd", "hello"))

        conn._bus_pump()

        assert printer.logger.messages == [("debug", "hello")]

    def test_no_log_msg_logs_nothing(self):
        printer, conn = ace2_link()
        conn._bus_queue.append((1, b"cmd", None))

        conn._bus_pump()

        assert printer.logger.messages == []

    def test_registers_the_timer_on_first_use(self):
        printer, conn = ace2_link()
        conn._bus_queue.append((1, b"cmd", None))

        conn._bus_pump()

        assert [t.waketime for t in printer.reactor.timers] == [conn._bus_deadline]

    def test_reuses_the_timer_on_later_sends(self):
        printer, conn = ace2_link()
        conn._bus_queue.append((1, b"cmd", None))
        conn._bus_pump()
        timer = conn._bus_timer
        first_deadline = timer.waketime
        conn._handle_response({"id": 1, "result": {}})
        # The bus is idle now and the timer is stale, past its old deadline.
        printer.reactor.now = first_deadline + 5.0
        conn._bus_queue.append((2, b"cmd2", None))
        conn._bus_queue.append((3, b"cmd3", None))

        conn._bus_pump()

        # Reused, not re-registered, but rearmed to the new send's deadline
        # and the waiting request actually sent, not just left queued.
        assert conn._bus_timer is timer
        assert len(printer.reactor.timers) == 1
        assert timer.waketime == conn._bus_deadline
        assert timer.waketime > first_deadline
        assert conn._serial.frames == [b"cmd", b"cmd2"]
        assert list(conn._bus_queue) == [(3, b"cmd3", None)]

    def test_write_failure_for_a_pending_command_is_recorded_without_logging(self):
        printer, conn = ace2_link(serial=FakeSerial(write_error=OSError("cable")))
        conn._pending[1] = printer.reactor.completion()
        conn._bus_queue.append((1, b"cmd", None))

        conn._bus_pump()

        assert conn._bus_request_id is None
        assert isinstance(conn._bus_write_errors[1], OSError)
        assert printer.logger.messages == []

    def test_write_failure_for_an_async_request_is_logged(self):
        printer, conn = ace2_link(serial=FakeSerial(write_error=OSError("cable")))
        conn._bus_queue.append((1, b"cmd", None))

        conn._bus_pump()

        assert conn._bus_request_id is None
        assert conn._bus_write_errors == {}
        assert printer.logger.messages == [("debug", "ACE2 async write failed: cable")]

    def test_write_failure_triggers_reconnect(self):
        printer, conn = ace2_link(serial=FakeSerial(write_error=OSError("cable")),
                                  reconnect_enabled=True)
        conn._bus_queue.append((1, b"cmd", None))

        conn._bus_pump()

        assert conn.connected is False

    def test_response_freeing_the_bus_inside_write_skips_the_timer(self):
        """A reply that arrives synchronously while the frame is being written clears
        _bus_request_id before the timer would be armed; the pump must not re-arm it for
        a request that already finished."""
        printer, conn = ace2_link()
        conn._serial.on_write = lambda frame: conn._handle_response({"id": 1, "result": {}})
        conn._bus_queue.append((1, b"cmd", None))

        conn._bus_pump()

        assert conn._bus_request_id is None
        assert conn._bus_timer is None


class TestACE2ConnectionBusTick:
    def test_returns_never_once_the_bus_is_idle(self):
        printer, conn = ace2_link()
        conn._bus_queue.append((1, b"cmd", None))
        conn._bus_pump()
        conn._handle_response({"id": 1, "result": {}})

        assert conn._bus_tick(printer.reactor.now) == printer.reactor.NEVER

    def test_returns_the_deadline_while_busy(self):
        printer, conn = ace2_link()
        conn._bus_request_id = 1
        conn._bus_deadline = printer.reactor.now + 5
        conn._bus_queue.append((2, b"cmd", None))

        assert conn._bus_tick(printer.reactor.now) == conn._bus_deadline
        # Still busy, so the queued frame must not have been sent.
        assert conn._serial.frames == []


class TestACE2ConnectionHandleResponse:
    def test_matching_id_frees_the_bus_and_completes_the_request(self):
        printer, conn = ace2_link()
        completion = printer.reactor.completion()
        conn._pending[5] = completion
        conn._bus_request_id = 5

        conn._handle_response({"id": 5, "result": {"ok": True}})

        assert conn._bus_request_id is None
        assert completion.result == {"id": 5, "result": {"ok": True}}

    def test_matching_id_sends_the_next_queued_frame(self):
        printer, conn = ace2_link()
        conn._bus_request_id = 5
        conn._bus_queue.append((6, b"next", None))

        conn._handle_response({"id": 5, "result": {}})

        assert conn._serial.frames == [b"next"]
        assert conn._bus_request_id == 6

    def test_unrelated_id_leaves_the_bus_busy(self):
        printer, conn = ace2_link()
        conn._bus_request_id = 5
        conn._bus_deadline = printer.reactor.now + 10
        conn._bus_queue.append((6, b"next", None))

        conn._handle_response({"id": 77, "result": {}})

        assert conn._bus_request_id == 5
        assert conn._serial.frames == []

    def test_matching_id_with_mismatched_opcode_leaves_the_bus_busy(self):
        # A stale reply from a reused wire id: the id matches but the opcode
        # doesn't, so the base handler (_response_matches_pending) will drop
        # it. The bus must stay held for the request actually on the wire.
        printer, conn = ace2_link()
        completion = printer.reactor.completion()
        conn._pending[5] = completion
        conn._pending_cmd[5] = 6
        conn._bus_request_id = 5
        conn._bus_deadline = printer.reactor.now + 10
        conn._bus_queue.append((6, b"next", None))

        conn._handle_response({"id": 5, "_cmd": 8, "result": {}})

        assert conn._bus_request_id == 5
        assert conn._serial.frames == []
        assert completion.done is False
        assert printer.logger.messages == [("debug", "ACE dropping mismatched reply for id=5")]


class TestACE2ConnectionDisconnect:
    def test_drops_waiting_requests(self):
        printer, conn = ace2_link()
        conn._bus_submit(1, b"one")
        conn._bus_submit(2, b"two")
        conn._bus_submit(3, b"poll", poll=True)

        conn.disconnect()

        assert (list(conn._bus_queue), list(conn._bus_polls)) == ([], [])
        assert conn._bus_request_id is None

    def test_still_runs_the_base_disconnect(self):
        printer, conn = ace2_link()

        conn.disconnect()

        assert conn.connected is False
        assert conn._serial is None


class TestACE2ConnectionResolveConnectPort:
    def test_not_auto_returns_configured_port(self):
        # ace2_link's default serial_port ("/dev/ttyACM0") is not "auto".
        printer, conn = ace2_link()

        assert conn._resolve_connect_port() == "/dev/ttyACM0"

    def test_auto_no_cached_port_resolves_fresh_with_default_logger(self, monkeypatch):
        printer, conn = ace2_link()
        conn._auto = True
        conn._resolved_port = None
        conn._ace_index = 3
        conn._ace_uid = None
        calls = []

        def fake_resolve(ace_index, baud_rate, ace_uid=None, logger=None):
            """
            :param ace_index: unit index passed through
            :param baud_rate: baud rate passed through
            :param ace_uid: UID pin passed through
            :param logger: logger passed through
            :return str: a fixed resolved port
            """
            calls.append((ace_index, baud_rate, ace_uid, logger))
            return "/dev/ttyACM7"

        monkeypatch.setattr(afc_ace2_connection_module, "resolve_ace2_port", fake_resolve)

        assert conn._resolve_connect_port() == "/dev/ttyACM7"
        # No logger given, so the connection's own logger is passed through.
        assert calls == [(3, conn._baud_rate, None, conn._logger)]

    def test_logger_argument_overrides_connection_logger(self, monkeypatch):
        printer, conn = ace2_link()
        conn._auto = True
        conn._resolved_port = None
        calls = []
        given_logger = AceLogger()

        def fake_resolve(ace_index, baud_rate, ace_uid=None, logger=None):
            """
            :param ace_index: unit index, unused here
            :param baud_rate: baud rate, unused here
            :param ace_uid: UID pin, unused here
            :param logger: logger passed through
            :return str: a fixed resolved port
            """
            calls.append(logger)
            return "/dev/ttyACM7"

        monkeypatch.setattr(afc_ace2_connection_module, "resolve_ace2_port", fake_resolve)

        assert conn._resolve_connect_port(logger=given_logger) == "/dev/ttyACM7"
        assert calls == [given_logger]
        assert given_logger is not conn._logger

    def test_auto_resolve_fails_raises_without_uid_in_message(self, monkeypatch):
        printer, conn = ace2_link()
        conn._auto = True
        conn._resolved_port = None
        conn._ace_index = 2
        conn._ace_uid = None
        monkeypatch.setattr(afc_ace2_connection_module, "resolve_ace2_port", lambda *a, **k: None)

        with pytest.raises(ACESerialError) as excinfo:
            conn._resolve_connect_port()

        assert str(excinfo.value) == (
            "ACE2 autodetect: no unit found for ace_index 2 (serial_port: auto). "
            "Is it plugged in / powered?")

    def test_auto_resolve_fails_with_uid_in_message(self, monkeypatch):
        printer, conn = ace2_link()
        conn._auto = True
        conn._resolved_port = None
        conn._ace_index = 4
        conn._ace_uid = (1, 2, 3)
        monkeypatch.setattr(afc_ace2_connection_module, "resolve_ace2_port", lambda *a, **k: None)

        with pytest.raises(ACESerialError) as excinfo:
            conn._resolve_connect_port()

        assert str(excinfo.value) == (
            "ACE2 autodetect: no unit found for ace_index 4 / ace_uid (1, 2, 3) "
            "(serial_port: auto). Is it plugged in / powered?")

    def test_auto_resolve_succeeds_returns_port(self, monkeypatch):
        printer, conn = ace2_link()
        conn._auto = True
        conn._resolved_port = None
        monkeypatch.setattr(afc_ace2_connection_module, "resolve_ace2_port",
                            lambda *a, **k: "/dev/ttyACM8")

        assert conn._resolve_connect_port() == "/dev/ttyACM8"
        # Binding happens later from the discover_device handshake once
        # connected (see TestACE2ConnectionPreInfoHandshake), not here.
        assert conn._bound_uid is None

    def test_cached_port_probe_exception_falls_through_to_resolve(self, monkeypatch):
        printer, conn = ace2_link()
        conn._auto = True
        conn._resolved_port = "/dev/ttyACM2"
        conn._ace_uid = None

        def boom(port, baud):
            """
            :param port: probed port, unused here
            :param baud: baud rate, unused here
            :return None: never; always raises
            """
            error_str = "probe failed"
            raise OSError(error_str)

        monkeypatch.setattr(afc_ace2_connection_module, "probe_ace2_uid", boom)
        monkeypatch.setattr(afc_ace2_connection_module, "resolve_ace2_port",
                            lambda *a, **k: "/dev/ttyACM9")

        assert conn._resolve_connect_port() == "/dev/ttyACM9"

    def test_cached_port_probe_returns_none_falls_through_to_resolve(self, monkeypatch):
        printer, conn = ace2_link()
        conn._auto = True
        conn._resolved_port = "/dev/ttyACM2"
        conn._ace_uid = None
        monkeypatch.setattr(afc_ace2_connection_module, "probe_ace2_uid", lambda port, baud: None)
        monkeypatch.setattr(afc_ace2_connection_module, "resolve_ace2_port",
                            lambda *a, **k: "/dev/ttyACM9")

        assert conn._resolve_connect_port() == "/dev/ttyACM9"

    def test_cached_port_with_bound_uid_and_no_pin_reuses_cached_port(self, monkeypatch):
        """With no ace_uid configured, the cache hit needs a uid bound from a
        previous successful connect (_bound_uid) to trust against, simulated
        here directly, since it's normally set from the discover_device
        handshake reply once connected (see TestACE2ConnectionPreInfoHandshake)."""
        printer, conn = ace2_link()
        conn._auto = True
        conn._resolved_port = "/dev/ttyACM2"
        conn._ace_uid = None
        conn._bound_uid = (1, 2, 3)
        monkeypatch.setattr(afc_ace2_connection_module, "probe_ace2_uid",
                            lambda port, baud: (1, 2, 3))
        resolve_calls = []
        monkeypatch.setattr(afc_ace2_connection_module, "resolve_ace2_port",
                            lambda *a, **k: resolve_calls.append(1))

        assert conn._resolve_connect_port() == "/dev/ttyACM2"
        # The cheap cache hit short-circuits before the full scan ever runs.
        assert resolve_calls == []
        assert conn._bound_uid == (1, 2, 3)

    def test_cached_port_with_no_pin_and_no_bound_uid_falls_through_to_resolve(self, monkeypatch):
        """Nothing to validate the cached port against yet (no ace_uid, no
        prior bind), so even a successful probe must not short-circuit the
        full scan."""
        printer, conn = ace2_link()
        conn._auto = True
        conn._resolved_port = "/dev/ttyACM2"
        conn._ace_uid = None
        assert conn._bound_uid is None
        monkeypatch.setattr(afc_ace2_connection_module, "probe_ace2_uid",
                            lambda port, baud: (1, 2, 3))
        monkeypatch.setattr(afc_ace2_connection_module, "resolve_ace2_port",
                            lambda *a, **k: "/dev/ttyACM9")

        assert conn._resolve_connect_port() == "/dev/ttyACM9"

    def test_cached_port_uid_matches_pin_reuses_cached_port(self, monkeypatch):
        printer, conn = ace2_link()
        conn._auto = True
        conn._resolved_port = "/dev/ttyACM2"
        conn._ace_uid = (1, 2, 3)
        monkeypatch.setattr(afc_ace2_connection_module, "probe_ace2_uid",
                            lambda port, baud: (1, 2, 3))
        resolve_calls = []
        monkeypatch.setattr(afc_ace2_connection_module, "resolve_ace2_port",
                            lambda *a, **k: resolve_calls.append(1))

        assert conn._resolve_connect_port() == "/dev/ttyACM2"
        assert resolve_calls == []
        assert conn._bound_uid == (1, 2, 3)

    def test_cached_port_uid_mismatch_falls_through_to_resolve(self, monkeypatch):
        printer, conn = ace2_link()
        conn._auto = True
        conn._resolved_port = "/dev/ttyACM2"
        conn._ace_uid = (9, 9, 9)
        monkeypatch.setattr(afc_ace2_connection_module, "probe_ace2_uid",
                            lambda port, baud: (1, 2, 3))
        monkeypatch.setattr(afc_ace2_connection_module, "resolve_ace2_port",
                            lambda *a, **k: "/dev/ttyACM9")

        assert conn._resolve_connect_port() == "/dev/ttyACM9"


class TestACE2ConnectionPreInfoHandshake:
    def test_sends_discover_device(self):
        printer, conn = ace2_link()
        ace2_link_answers(conn, _cmd=0, code=0, msg="success",
                          result={"uid1": 1, "uid2": 2, "uid3": 3})

        conn._pre_info_handshake()

        assert conn._serial.frames == [Ace2Wire.frame(0, Ace2Wire.DISCOVER_DEVICE)]
        assert conn._pending == {}
        assert conn._timeout_timestamps == []
        assert printer.logger.messages == [("debug", "ACE2 TX: id=0 discover_device {}")]
        # The discover reply's uid is bound for later cache-hit checks in
        # _resolve_connect_port, at no extra serial-open cost.
        assert conn._bound_uid == (1, 2, 3)

    def test_exception_is_swallowed_and_logged(self):
        # The unit never answers: the discover times out after its 3s, and
        # that is logged rather than raised.
        printer, conn = ace2_link()

        conn._pre_info_handshake()

        assert printer.reactor.now == 103.0
        assert conn._timeout_timestamps == [103.0]
        assert printer.logger.messages == [
            ("debug", "ACE2 TX: id=0 discover_device {}"),
            ("debug", "ACE2 discover_device failed (non-fatal): ACE2 command "
                      "'discover_device' (id=0) timed out after 3.0s")]
        assert conn._bound_uid is None

    def test_reply_missing_a_uid_field_does_not_bind(self):
        """Covers the all-present guard: a reply with only some of
        uid1/uid2/uid3 must not bind a partial uid."""
        printer, conn = ace2_link()
        ace2_link_answers(conn, _cmd=0, code=0, msg="success",
                          result={"uid1": 1, "uid2": 2})

        conn._pre_info_handshake()

        assert conn._bound_uid is None

    def test_non_dict_reply_does_not_bind(self, monkeypatch):
        """Covers the isinstance guard: some other command's decode shape
        (not a dict) must not be treated as a uid-bearing reply."""
        printer, conn = ace2_link()
        monkeypatch.setattr(conn, "send_command", lambda *a, **k: None)

        conn._pre_info_handshake()

        assert conn._bound_uid is None


class TestACE2ConnectionPollExtras:
    def test_polls_temp_and_sensor_state(self):
        """Both routine polls are sent quiet=True, so they must not spam a
        TX debug line every heartbeat (GH report: ACE continuously logs to
        AFC.log)."""
        printer, conn = ace2_link(next_id=4)

        conn._poll_extras()

        # The second poll waits for the reply to the first.
        assert conn._serial.frames == [Ace2Wire.frame(4, Ace2Wire.GET_TEMP)]
        conn._handle_response({"id": 4, "result": {}})

        assert conn._serial.frames == [Ace2Wire.frame(4, Ace2Wire.GET_TEMP),
                                       Ace2Wire.frame(5, Ace2Wire.GET_SENSOR_STATE)]
        assert list(conn._async_ids) == [5]
        assert conn._quiet_async_ids == {5}
        assert printer.logger.messages == []


class TestACE2ConnectionSendCommand:
    def test_not_connected_flag_raises(self):
        printer, conn = ace2_link()
        conn._connected = False

        with pytest.raises(ACESerialError) as excinfo:
            conn.send_command("get_status")

        assert str(excinfo.value) == "ACE2 not connected"
        # Refused before taking a request id.
        assert conn._next_request_id == 0
        assert conn._serial.frames == []
        assert printer.logger.messages == []

    def test_serial_none_raises(self):
        printer, conn = ace2_link()
        conn._serial = None

        with pytest.raises(ACESerialError) as excinfo:
            conn.send_command("get_status")

        assert str(excinfo.value) == "ACE2 not connected"
        assert conn._next_request_id == 0
        assert conn._pending == {}
        assert printer.logger.messages == []

    def test_encode_failure_raises_serial_error(self):
        printer, conn = ace2_link()

        # A 200-character name overflows the 100-byte frame payload.
        with pytest.raises(ACESerialError) as excinfo:
            conn.send_command("set_material_name", {"index": 0, "name": "x" * 200})

        assert str(excinfo.value) == ("ACE2 encode failed for 'set_material_name': "
                                      "V2 payload exceeds 100 bytes for opcode 18")
        assert conn._next_request_id == 1
        assert conn._serial.frames == []
        assert conn._pending == {}
        assert conn._pending_cmd == {}
        assert printer.logger.messages == []

    def test_write_failure_reconnects_and_raises(self):
        serial = FakeSerial(write_error=OSError("cable"))
        printer, conn = ace2_link(serial=serial, reconnect_enabled=True)

        with pytest.raises(ACESerialError) as excinfo:
            conn.send_command("get_status")

        assert str(excinfo.value) == "ACE2 write failed: cable"
        assert conn._timeout_timestamps == [100.0]
        # Reconnected at once: the port is closed and a retry timer is due in 5s.
        assert conn.connected is False
        assert conn._serial is None
        assert serial.closed is True
        assert conn._reconnect_backoff == 7.5
        assert [timer.waketime for timer in printer.reactor.timers] == [105.0]
        assert printer.logger.messages == [
            ("info", "ACE serial disconnected"),
            ("info", "ACE scheduling reconnect in 5s (next backoff: 8s)")]

    def test_write_failure_pops_only_its_own_pending(self):
        printer, conn = ace2_link(serial=FakeSerial(write_error=OSError("cable")))
        other = printer.reactor.completion()
        conn._pending[9] = other
        conn._pending_cmd[9] = Ace2Wire.GET_TEMP

        with pytest.raises(ACESerialError) as excinfo:
            conn.send_command("get_status")

        assert str(excinfo.value) == "ACE2 write failed: cable"
        # Another request in flight keeps its entries.
        assert conn._pending == {9: other}
        assert conn._pending_cmd == {9: Ace2Wire.GET_TEMP}
        assert conn._timeout_timestamps == [100.0]
        assert conn.connected is True
        assert printer.logger.messages == []

    def test_timeout_raises_and_tracks(self):
        printer, conn = ace2_link(next_id=5)

        with pytest.raises(ACETimeoutError) as excinfo:
            conn.send_command("get_status", timeout=2.5)

        assert str(excinfo.value) == "ACE2 command 'get_status' (id=5) timed out after 2.5s"
        assert printer.reactor.now == 102.5
        assert conn._timeout_timestamps == [102.5]
        assert conn._pending == {}
        assert conn._pending_cmd == {}
        assert conn._serial.frames == [Ace2Wire.frame(5, Ace2Wire.GET_STATUS)]
        assert printer.logger.messages == [("debug", "ACE2 TX: id=5 get_status {}")]

    def test_success_returns_result_and_logs_tx(self):
        printer, conn = ace2_link(next_id=5)
        ace2_link_answers(conn, _cmd=6, code=0, msg="success", result={"status": "ready"})

        assert conn.send_command("get_status") == {"status": "ready"}

        assert conn._next_request_id == 6
        assert conn._pending == {}
        assert conn._pending_cmd == {}
        assert conn._timeout_timestamps == []
        assert printer.reactor.now == 100.0
        assert printer.logger.messages == [("debug", "ACE2 TX: id=5 get_status {}")]

    def test_params_are_encoded_and_logged(self):
        printer, conn = ace2_link()
        ace2_link_answers(conn, _cmd=14, code=0, msg="success", result={})

        assert conn.send_command("set_rfid_enable", {"index": 2, "enable": False}) == {}

        assert conn._serial.frames == [Ace2Wire.frame(0, Ace2Wire.SET_RFID_ENABLE,
                                                      bytes([0x08, 0x02, 0x10, 0x00]))]
        assert printer.logger.messages == [
            ("debug", "ACE2 TX: id=0 set_rfid_enable {'index': 2, 'enable': False}")]

    def test_error_code_raises(self):
        printer, conn = ace2_link(next_id=5)
        ace2_link_answers(conn, _cmd=6, code=2, msg="error_2", result={})

        with pytest.raises(ACESerialError) as excinfo:
            conn.send_command("get_status")

        assert str(excinfo.value) == "ACE2 command 'get_status' failed: code=2, msg=error_2"
        assert conn._pending == {}
        assert conn._pending_cmd == {}
        assert printer.logger.messages == [("debug", "ACE2 TX: id=5 get_status {}")]

    def test_error_code_without_msg_reads_error(self):
        printer, conn = ace2_link()
        ace2_link_answers(conn, _cmd=6, code=5)

        with pytest.raises(ACESerialError) as excinfo:
            conn.send_command("get_status")

        assert str(excinfo.value) == "ACE2 command 'get_status' failed: code=5, msg=error"
        assert printer.logger.messages == [("debug", "ACE2 TX: id=0 get_status {}")]

    def test_dict_without_code_or_result_returned_whole(self):
        printer, conn = ace2_link()
        ace2_link_answers(conn)

        assert conn.send_command("get_status") == {"id": 0}
        assert printer.logger.messages == [("debug", "ACE2 TX: id=0 get_status {}")]

    def test_non_dict_result_returned_verbatim(self):
        printer, conn = ace2_link(next_id=5)

        def complete(frame: bytes) -> None:
            """
            :param frame: the request frame just written
            """
            conn._pending[frame[3] | (frame[4] << 8)].complete(4242)

        conn._serial.on_write = complete

        assert conn.send_command("get_status") == 4242
        assert conn._pending == {}
        assert printer.logger.messages == [("debug", "ACE2 TX: id=5 get_status {}")]

    def test_send_command_completes_after_wrap(self):
        # Past id 65535 the wire id wraps: 86480 goes out, and is echoed, as 20944.
        printer, conn = ace2_link(next_id=86480)
        ace2_link_answers(conn, code=0, result={"ok": 1})

        assert conn.send_command("get_status", timeout=1.0) == {"ok": 1}

        assert conn._serial.frames == [Ace2Wire.frame(20944, Ace2Wire.GET_STATUS)]
        assert conn._next_request_id == 86481
        assert conn._pending == {}
        assert printer.logger.messages == [("debug", "ACE2 TX: id=20944 get_status {}")]

    def test_reply_with_mismatched_opcode_is_dropped(self):
        # A stale reply landing on a reused id, for another opcode (8, a feed),
        # must not complete this get_status (opcode 6); it times out instead.
        printer, conn = ace2_link(next_id=86480)
        ace2_link_answers(conn, _cmd=8, code=0, result={"stale": 1})

        with pytest.raises(ACETimeoutError) as excinfo:
            conn.send_command("get_status", timeout=1.0)

        assert str(excinfo.value) == ("ACE2 command 'get_status' (id=20944) timed out "
                                      "after 1.0s")
        assert conn._pending == {}
        assert conn._pending_cmd == {}
        assert printer.logger.messages == [
            ("debug", "ACE dropping mismatched reply for id=20944"),
            ("debug", "ACE2 TX: id=20944 get_status {}")]

    def test_reply_with_matching_opcode_completes(self):
        printer, conn = ace2_link(next_id=86480)
        ace2_link_answers(conn, _cmd=6, code=0, result={"ok": 1})

        assert conn.send_command("get_status", timeout=1.0) == {"ok": 1}
        assert printer.logger.messages == [("debug", "ACE2 TX: id=20944 get_status {}")]

    def test_send_command_pending_keyed_by_masked_id(self):
        printer, conn = ace2_link(next_id=86480)
        seen: Dict[str, Any] = {}

        def capture(frame: bytes) -> None:
            """
            :param frame: the request frame just written
            """
            seen["pending"] = list(conn._pending)
            seen["pending_cmd"] = dict(conn._pending_cmd)

        conn._serial.on_write = capture

        with pytest.raises(ACETimeoutError) as excinfo:
            conn.send_command("get_status")

        # Keyed by the 16-bit id the unit will echo, with the opcode sent.
        assert seen == {"pending": [20944], "pending_cmd": {20944: 6}}
        assert str(excinfo.value) == ("ACE2 command 'get_status' (id=20944) timed out "
                                      "after 5.0s")
        assert conn._pending == {}
        assert conn._pending_cmd == {}
        assert printer.logger.messages == [("debug", "ACE2 TX: id=20944 get_status {}")]

    def test_timed_out_command_is_never_sent_late(self):
        """A request whose caller already gave up must be dropped from the bus queue in
        the finally block, or it would go out after the fact once the bus frees up."""
        printer, conn = ace2_link()
        conn.send_command_async("get_status", quiet=True)

        with pytest.raises(ACETimeoutError):
            conn.send_command("feed_filament", {"index": 0, "length": 60.0, "speed": 50.0},
                              timeout=0.1)
        conn._handle_response({"id": 0, "result": {}})

        assert conn._serial.frames == [Ace2Wire.frame(0, Ace2Wire.GET_STATUS)]


class TestACE2ConnectionStartRollbackAssist:
    def test_sends_rollback_assist_request_for_the_given_slot(self):
        printer, conn = ace2_link()
        ace2_link_answers(conn, _cmd=8, code=0, msg="success", result={})

        assert conn.start_rollback_assist(1) == {}

        # slot 1, speed 10 (default), length 0, mode 3 (rollback assist).
        assert conn._serial.frames == [Ace2Wire.frame(
            0, Ace2Wire.FEED_OR_ROLLBACK, bytes([0x08, 0x01, 0x10, 0x0A, 0x18, 0x00, 0x20, 0x03]))]
        assert printer.logger.messages == [
            ("debug", "ACE2 TX: id=0 start_rollback_assist {'index': 1}")]

    def test_passes_timeout_through_to_send_command(self):
        """No response is ever sent, so the wait runs out after the exact
        timeout start_rollback_assist was given, proving it reached
        send_command's own timeout parameter rather than its 2.0s default."""
        printer, conn = ace2_link(next_id=7)

        with pytest.raises(ACETimeoutError) as excinfo:
            conn.start_rollback_assist(0, timeout=3.5)

        assert printer.logger.messages == [
            ("debug", "ACE2 TX: id=7 start_rollback_assist {'index': 0}")]

        assert str(excinfo.value) == (
            "ACE2 command 'start_rollback_assist' (id=7) timed out after 3.5s")


class TestACE2ConnectionOneRequestAtATime:
    """The link is half-duplex RS-485: a request must not be sent while the unit
    still answers another one."""

    def test_command_waits_for_the_poll_on_the_wire(self):
        printer, conn = ace2_link()
        conn.send_command_async("get_status", quiet=True)
        conn._poll_extras()

        conn._bus_submit(9, b"feed")

        assert conn._serial.frames == [Ace2Wire.frame(0, Ace2Wire.GET_STATUS)]
        # Its reply frees the bus. The command goes before the waiting polls.
        conn._handle_response({"id": 0, "result": {}})
        assert conn._serial.frames[1:] == [b"feed"]
        conn._handle_response({"id": 9, "result": {}})
        assert conn._serial.frames[2:] == [Ace2Wire.frame(1, Ace2Wire.GET_TEMP)]

    def test_missing_reply_frees_the_bus_after_the_timeout(self):
        """Proves the real reactor timer, not just a manually-expired deadline, actually
        drives _bus_tick -> _bus_pump once BUS_REPLY_TIMEOUT elapses."""
        printer, conn = ace2_link()
        conn._bus_submit(1, b"one")
        conn._bus_submit(2, b"two")

        printer.reactor.advance(afc_ace2_connection_module.BUS_REPLY_TIMEOUT - 0.1)
        assert conn._serial.frames == [b"one"]
        printer.reactor.advance(0.2)

        assert conn._serial.frames == [b"one", b"two"]

    def test_tx_log_is_deferred_until_the_frame_reaches_the_wire(self):
        """The TX log line must describe when a frame actually goes out, not when it is
        queued, or it would mislead debugging of the exact race this bus queue fixes."""
        printer, conn = ace2_link()
        conn.send_command_async("get_status", quiet=True)

        conn._bus_submit(9, b"feed", log_msg="ACE2 TX: id=9 feed_filament {}")

        assert printer.logger.messages == []
        conn._handle_response({"id": 0, "result": {}})
        assert printer.logger.messages == [("debug", "ACE2 TX: id=9 feed_filament {}")]


class TestACE2ConnectionSendCommandAsync:
    def test_not_connected_flag_returns_early(self):
        printer, conn = ace2_link()
        conn._connected = False

        conn.send_command_async("get_status")

        assert conn._next_request_id == 0
        assert list(conn._async_ids) == []
        assert conn._serial.frames == []
        assert printer.logger.messages == []

    def test_serial_none_returns_early(self):
        printer, conn = ace2_link()
        conn._serial = None

        conn.send_command_async("get_status")

        assert conn._next_request_id == 0
        assert list(conn._async_ids) == []
        assert printer.logger.messages == []

    def test_success_writes_frame_and_tracks_id(self):
        printer, conn = ace2_link()

        conn.send_command_async("get_status")

        assert conn._serial.frames == [Ace2Wire.frame(0, Ace2Wire.GET_STATUS)]
        assert list(conn._async_ids) == [0]
        assert conn._next_request_id == 1
        assert printer.logger.messages == [("debug", "ACE2 TX (async): id=0 get_status")]

    def test_encode_failure_logged_and_swallowed(self):
        printer, conn = ace2_link()

        conn.send_command_async("set_material_name", {"index": 0, "name": "x" * 200})

        assert conn._serial.frames == []
        # The id was taken and tracked before the encode failed.
        assert list(conn._async_ids) == [0]
        assert conn._next_request_id == 1
        assert printer.logger.messages == [
            ("debug", "ACE2 async encode failed: V2 payload exceeds 100 bytes for opcode 18")]

    def test_write_failure_reconnects_and_logs(self):
        serial = FakeSerial(write_error=OSError("cable"))
        printer, conn = ace2_link(serial=serial, reconnect_enabled=True)

        conn.send_command_async("get_status")

        assert conn.connected is False
        assert serial.closed is True
        assert list(conn._async_ids) == []
        assert [timer.waketime for timer in printer.reactor.timers] == [105.0]
        # No TX line: it returns after asking for the reconnect.
        assert printer.logger.messages == [
            ("debug", "ACE2 async write failed: cable"),
            ("info", "ACE serial disconnected"),
            ("info", "ACE scheduling reconnect in 5s (next backoff: 8s)")]

    def test_async_id_tracked_masked_and_recognised(self):
        printer, conn = ace2_link(next_id=86480)

        conn.send_command_async("get_status")

        assert list(conn._async_ids) == [20944]
        assert conn._serial.frames == [Ace2Wire.frame(20944, Ace2Wire.GET_STATUS)]
        # The reply with the echoed 16-bit id is recognised as this request's,
        # not counted or logged as an unknown request.
        conn._handle_response({"id": 20944, "_cmd": 6, "code": 0, "msg": "success",
                               "result": {"status": "ready"}})
        assert list(conn._async_ids) == []
        assert conn._unsolicited_timestamps == []
        assert printer.logger.messages == [("debug", "ACE2 TX (async): id=20944 get_status")]

    def test_pre_wrap_ids_unaffected(self):
        printer, conn = ace2_link(next_id=5)

        conn.send_command_async("get_status")

        assert list(conn._async_ids) == [5]
        assert conn._serial.frames == [Ace2Wire.frame(5, Ace2Wire.GET_STATUS)]
        assert conn._next_request_id == 6
        assert printer.logger.messages == [("debug", "ACE2 TX (async): id=5 get_status")]

    def test_quiet_true_skips_tx_log(self):
        """Covers quiet's True branch: the TX debug line must not fire
        (GH report: ACE continuously logs to AFC.log)."""
        printer, conn = ace2_link()

        conn.send_command_async("get_status", quiet=True)

        assert list(conn._async_ids) == [0]
        assert printer.logger.messages == []

    def test_quiet_true_records_quiet_async_id(self):
        printer, conn = ace2_link()

        conn.send_command_async("get_status", quiet=True)

        assert conn._quiet_async_ids == {0}

    def test_quiet_false_does_not_record_quiet_async_id(self):
        """Covers quiet's False branch, independent of the True case above."""
        printer, conn = ace2_link()

        conn.send_command_async("get_status", quiet=False)

        assert conn._quiet_async_ids == set()

    def test_debug_true_logs_tx_even_when_quiet(self):
        """debug=True must override quiet's TX suppression too."""
        printer, conn = ace2_link()
        conn._debug = True

        conn.send_command_async("get_status", quiet=True)

        assert printer.logger.messages == [("debug", "ACE2 TX (async): id=0 get_status")]

    def test_evicts_quiet_metadata_for_id_dropped_by_full_deque(self):
        """When _async_ids is full, the id it drops must leave the quiet maps too."""
        printer, conn = ace2_link()
        for request_id in range(conn._async_ids.maxlen):
            conn._async_ids.append(request_id)
        conn._quiet_async_ids.add(0)
        conn._quiet_request_methods[0] = "get_status"
        conn._next_request_id = conn._async_ids.maxlen

        conn.send_command_async("get_temp", quiet=True)

        assert 0 not in conn._quiet_async_ids
        assert 0 not in conn._quiet_request_methods
        assert conn._quiet_async_ids == {conn._async_ids.maxlen}
        assert conn._quiet_request_methods == {conn._async_ids.maxlen: "get_temp"}

    def test_does_not_evict_quiet_metadata_when_deque_not_full(self):
        """No eviction should happen before _async_ids reaches its maxlen."""
        printer, conn = ace2_link()
        conn._quiet_async_ids.add(0)
        conn._quiet_request_methods[0] = "get_status"
        conn._next_request_id = 1

        conn.send_command_async("get_temp", quiet=True)

        assert conn._quiet_async_ids == {0, 1}
        assert conn._quiet_request_methods == {0: "get_status", 1: "get_temp"}


class TestACE2ConnectionResponseMatchesPending:
    def test_no_recorded_opcode_accepts(self):
        printer, conn = ace2_link()

        assert conn._response_matches_pending(9, {"_cmd": 6}) is True
        assert printer.logger.messages == []

    def test_non_dict_response_accepts(self):
        printer, conn = ace2_link()
        conn._pending_cmd[9] = 6

        assert conn._response_matches_pending(9, "not-a-dict") is True
        assert printer.logger.messages == []

    def test_dict_without_cmd_accepts(self):
        printer, conn = ace2_link()
        conn._pending_cmd[9] = 6

        assert conn._response_matches_pending(9, {"code": 0}) is True
        assert printer.logger.messages == []

    def test_matching_opcode_accepts(self):
        printer, conn = ace2_link()
        conn._pending_cmd[9] = 6

        assert conn._response_matches_pending(9, {"_cmd": 6}) is True
        assert printer.logger.messages == []

    def test_mismatched_opcode_rejected(self):
        printer, conn = ace2_link()
        conn._pending_cmd[9] = 6

        assert conn._response_matches_pending(9, {"_cmd": 8}) is False
        assert printer.logger.messages == []


class TestACE2ConnectionParseFrames:
    def test_complete_frame_routed_and_buffer_consumed(self):
        printer, conn = ace2_link()
        completion = printer.reactor.completion()
        conn._pending[7] = completion
        conn._pending_cmd[7] = Ace2Wire.GET_TEMP
        conn._read_buffer = Ace2Wire.reply(7, Ace2Wire.GET_TEMP, bytes([0x08, 0x15]))

        conn._parse_frames()

        expected = {"id": 7, "_cmd": 64, "code": 0, "msg": "success",
                    "result": {"box1_temp": 21, "box2_temp": 0.0, "ptc1_temp": 0.0,
                               "ptc2_temp": 0.0, "env_temp": 0.0, "env_humidity": 0.0}}
        assert completion.done is True
        assert completion.result == expected
        assert conn._read_buffer == b""
        assert printer.logger.messages == [(
            "debug", "ACE2 RX: {'id': 7, '_cmd': 64, 'code': 0, 'msg': 'success', "
                     "'result': {'box1_temp': 21, 'box2_temp': 0.0, 'ptc1_temp': 0.0, "
                     "'ptc2_temp': 0.0, 'env_temp': 0.0, 'env_humidity': 0.0}}")]

    def test_partial_frame_retained_in_buffer(self):
        printer, conn = ace2_link()
        # The header promises five payload bytes; three have arrived.
        partial = b"\xff\xaa" + bytes([0x80, 0x00, 0x00, 0x40, 0x05]) + b"\x00" * 3
        conn._read_buffer = partial

        conn._parse_frames()

        assert conn._read_buffer == partial
        assert printer.logger.messages == []

    def test_quiet_async_id_first_reply_logs_and_caches(self):
        """The first reply to a quiet=True request has nothing to compare
        against yet, so it must log, and cache its payload for next time."""
        printer, conn = ace2_link()
        conn._async_ids.append(7)
        conn._quiet_async_ids.add(7)
        conn._quiet_request_methods[7] = "get_sensor_state"
        conn._read_buffer = Ace2Wire.reply(7, Ace2Wire.GET_TEMP, bytes([0x08, 0x15]))

        conn._parse_frames()

        expected = {"_cmd": 64, "code": 0, "msg": "success",
                    "result": {"box1_temp": 21, "box2_temp": 0.0, "ptc1_temp": 0.0,
                               "ptc2_temp": 0.0, "env_temp": 0.0, "env_humidity": 0.0}}
        assert printer.logger.messages == [(
            "debug", "ACE2 RX: {'id': 7, '_cmd': 64, 'code': 0, 'msg': 'success', "
                     "'result': {'box1_temp': 21, 'box2_temp': 0.0, 'ptc1_temp': 0.0, "
                     "'ptc2_temp': 0.0, 'env_temp': 0.0, 'env_humidity': 0.0}}")]
        assert conn._quiet_last_payload == {"get_sensor_state": expected}

    def test_quiet_async_id_unchanged_payload_skips_rx_log(self):
        """A reply whose payload matches the last one logged for that method
        must be skipped (GH report: ACE continuously logs to AFC.log)."""
        printer, conn = ace2_link()
        conn._quiet_last_payload["get_sensor_state"] = {
            "_cmd": 64, "code": 0, "msg": "success",
            "result": {"box1_temp": 21, "box2_temp": 0.0, "ptc1_temp": 0.0,
                      "ptc2_temp": 0.0, "env_temp": 0.0, "env_humidity": 0.0}}
        conn._async_ids.append(7)
        conn._quiet_async_ids.add(7)
        conn._quiet_request_methods[7] = "get_sensor_state"
        conn._read_buffer = Ace2Wire.reply(7, Ace2Wire.GET_TEMP, bytes([0x08, 0x15]))

        conn._parse_frames()

        assert printer.logger.messages == []

    def test_quiet_async_id_changed_payload_logs_and_updates_cache(self):
        """A reply whose payload differs from the last one logged for that
        method must log, and the cache must advance to the new value."""
        printer, conn = ace2_link()
        conn._quiet_last_payload["get_sensor_state"] = {"_cmd": 64, "code": 0, "msg": "success",
                                                        "result": {"box1_temp": 99}}
        conn._async_ids.append(7)
        conn._quiet_async_ids.add(7)
        conn._quiet_request_methods[7] = "get_sensor_state"
        conn._read_buffer = Ace2Wire.reply(7, Ace2Wire.GET_TEMP, bytes([0x08, 0x15]))

        conn._parse_frames()

        expected = {"_cmd": 64, "code": 0, "msg": "success",
                    "result": {"box1_temp": 21, "box2_temp": 0.0, "ptc1_temp": 0.0,
                               "ptc2_temp": 0.0, "env_temp": 0.0, "env_humidity": 0.0}}
        assert printer.logger.messages == [(
            "debug", "ACE2 RX: {'id': 7, '_cmd': 64, 'code': 0, 'msg': 'success', "
                     "'result': {'box1_temp': 21, 'box2_temp': 0.0, 'ptc1_temp': 0.0, "
                     "'ptc2_temp': 0.0, 'env_temp': 0.0, 'env_humidity': 0.0}}")]
        assert conn._quiet_last_payload == {"get_sensor_state": expected}

    def test_get_temp_reply_never_logs_even_when_changed(self):
        """get_temp's reading drifts continuously, so even a changed payload
        must stay suppressed, since it's in _NEVER_LOG_QUIET_METHODS."""
        printer, conn = ace2_link()
        conn._quiet_last_payload["get_temp"] = {"_cmd": 64, "code": 0, "msg": "success",
                                                "result": {"box1_temp": 99}}
        conn._async_ids.append(7)
        conn._quiet_async_ids.add(7)
        conn._quiet_request_methods[7] = "get_temp"
        conn._read_buffer = Ace2Wire.reply(7, Ace2Wire.GET_TEMP, bytes([0x08, 0x15]))

        conn._parse_frames()

        assert printer.logger.messages == []
        # The cache is left untouched since the reply was never evaluated against it.
        assert conn._quiet_last_payload == {"get_temp": {"_cmd": 64, "code": 0, "msg": "success",
                                                          "result": {"box1_temp": 99}}}

    def test_debug_true_logs_get_temp_reply(self):
        """debug=True must override every quiet suppression, including
        _NEVER_LOG_QUIET_METHODS."""
        printer, conn = ace2_link()
        conn._debug = True
        conn._quiet_last_payload["get_temp"] = {"_cmd": 64, "code": 0, "msg": "success",
                                                "result": {"box1_temp": 99}}
        conn._async_ids.append(7)
        conn._quiet_async_ids.add(7)
        conn._quiet_request_methods[7] = "get_temp"
        conn._read_buffer = Ace2Wire.reply(7, Ace2Wire.GET_TEMP, bytes([0x08, 0x15]))

        conn._parse_frames()

        assert printer.logger.messages == [(
            "debug", "ACE2 RX: {'id': 7, '_cmd': 64, 'code': 0, 'msg': 'success', "
                     "'result': {'box1_temp': 21, 'box2_temp': 0.0, 'ptc1_temp': 0.0, "
                     "'ptc2_temp': 0.0, 'env_temp': 0.0, 'env_humidity': 0.0}}")]

    def test_non_quiet_id_still_logs_rx(self):
        """Covers the quiet-id check's False branch independently: a reply
        whose id isn't in _quiet_async_ids still logs normally."""
        printer, conn = ace2_link()
        conn._async_ids.append(7)
        conn._quiet_async_ids.add(99)
        conn._read_buffer = Ace2Wire.reply(7, Ace2Wire.GET_TEMP, bytes([0x08, 0x15]))

        conn._parse_frames()

        assert printer.logger.messages == [(
            "debug", "ACE2 RX: {'id': 7, '_cmd': 64, 'code': 0, 'msg': 'success', "
                     "'result': {'box1_temp': 21, 'box2_temp': 0.0, 'ptc1_temp': 0.0, "
                     "'ptc2_temp': 0.0, 'env_temp': 0.0, 'env_humidity': 0.0}}")]


class TestACE2ConnectionEnableRfid:
    def test_sends_nothing(self):
        # The ACE 2 has no firmware tag reader; opcode 14 is set_identify's.
        printer, conn = ace2_link()

        conn.enable_rfid()

        assert conn._serial.frames == []
        assert printer.logger.messages == []


class TestACE2ConnectionSetIdentify:
    def test_on_for_every_slot(self):
        printer, conn = ace2_link()
        ace2_link_answers(conn, result={})

        conn.set_identify(True)

        assert conn._serial.frames == [
            Ace2Wire.frame(slot, Ace2Wire.SET_RFID_ENABLE, bytes([0x08, slot, 0x10, 0x01]))
            for slot in range(4)]
        assert list(conn._async_ids) == []
        assert printer.logger.messages == [
            ("debug", "ACE2 TX (async): id=0 set_rfid_enable"),
            ("debug", "ACE2 TX (async): id=1 set_rfid_enable"),
            ("debug", "ACE2 TX (async): id=2 set_rfid_enable"),
            ("debug", "ACE2 TX (async): id=3 set_rfid_enable")]

    def test_follows_slot_count(self):
        printer, conn = ace2_link()
        ace2_link_answers(conn, result={})
        conn.slot_count = 2

        conn.set_identify(True)

        assert conn._serial.frames == [
            Ace2Wire.frame(0, Ace2Wire.SET_RFID_ENABLE, bytes([0x08, 0x00, 0x10, 0x01])),
            Ace2Wire.frame(1, Ace2Wire.SET_RFID_ENABLE, bytes([0x08, 0x01, 0x10, 0x01]))]
        assert list(conn._async_ids) == []

    def test_off_for_every_slot(self):
        printer, conn = ace2_link()
        ace2_link_answers(conn, result={})

        conn.set_identify(False)

        assert conn._serial.frames == [
            Ace2Wire.frame(slot, Ace2Wire.SET_RFID_ENABLE, bytes([0x08, slot, 0x10, 0x00]))
            for slot in range(4)]
        assert list(conn._async_ids) == []
