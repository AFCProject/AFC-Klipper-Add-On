"""Unit tests for lib/src/afc_lib/unit/ace/v1/connection.py."""

from __future__ import annotations

import struct
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Tuple

import pytest

from afc_lib.unit.ace.v1 import (ACEConnection, ACESerialError, ACETimeoutError,
                                 crc16_ccitt_reflected)
import afc_lib.unit.ace.v1.connection as afc_connection_module
from afc_lib.unit.ace.v2 import ACE2Connection
import afc_lib.unit.ace.v2.connection as afc_ace2_connection_module
from tests.ace_helpers import (
    ace_p2_answer,
    ace_p2_connection,
    ace_p2_payloads,
    AceP2SerialPort,
    AceP2ThreadedReactor,
    FakeSerial,
    Recorder,
    reset_ace_globals,
)


class TestACEConnectionConnected:
    def test_default_disconnected(self):
        conn = ace_p2_connection(connected=False)

        assert conn.connected is False
        # __init__'s defaults: an ACE PRO has four slots.
        assert conn.slot_count == 4

    def test_connected_true(self):
        conn = ace_p2_connection()

        assert conn.connected is True
        conn._connected = False
        assert conn.connected is False


class TestACEConnectionPreInfoHandshake:
    def test_base_is_noop(self):
        conn = ace_p2_connection()

        assert conn._pre_info_handshake() is None
        # The V1 unit needs no discover: nothing is sent.
        assert conn._serial.frames == []
        assert conn._next_request_id == 0


class TestACEConnectionResolveConnectPort:
    def test_explicit_port_is_returned_as_is(self):
        conn = ace_p2_connection(serial_port="/dev/ttyACM4", connected=False)

        assert conn._resolve_connect_port() == "/dev/ttyACM4"

    def test_auto_with_no_resolved_port_runs_the_full_scan(self, monkeypatch):
        conn = ace_p2_connection(serial_port="auto", connected=False, ace_index=2)
        monkeypatch.setattr(afc_connection_module, "resolve_ace_port_by_index",
                            Recorder(result="/dev/ttyACM9"))

        assert conn._resolve_connect_port() == "/dev/ttyACM9"
        assert afc_connection_module.resolve_ace_port_by_index.calls == [
            ((2, conn._baud_rate), {"logger": conn._logger})]

    def test_auto_fast_path_reuses_a_still_matching_resolved_port(self, monkeypatch):
        conn = ace_p2_connection(serial_port="auto", connected=False, ace_index=2)
        conn._resolved_port = "/dev/ttyACM9"
        monkeypatch.setattr(afc_connection_module, "probe_ace_get_info_id",
                            Recorder(result=2))
        full_scan = Recorder()
        monkeypatch.setattr(afc_connection_module, "resolve_ace_port_by_index", full_scan)

        assert conn._resolve_connect_port() == "/dev/ttyACM9"
        assert full_scan.calls == []

    def test_auto_fast_path_falls_back_when_the_probe_mismatches(self, monkeypatch):
        conn = ace_p2_connection(serial_port="auto", connected=False, ace_index=2)
        conn._resolved_port = "/dev/ttyACM9"
        monkeypatch.setattr(afc_connection_module, "probe_ace_get_info_id",
                            Recorder(result=1))
        monkeypatch.setattr(afc_connection_module, "resolve_ace_port_by_index",
                            Recorder(result="/dev/ttyACM3"))

        assert conn._resolve_connect_port() == "/dev/ttyACM3"

    def test_auto_fast_path_falls_back_when_the_probe_raises(self, monkeypatch):
        conn = ace_p2_connection(serial_port="auto", connected=False, ace_index=2)
        conn._resolved_port = "/dev/ttyACM9"
        monkeypatch.setattr(afc_connection_module, "probe_ace_get_info_id",
                            Recorder(raises=RuntimeError("boom")))
        monkeypatch.setattr(afc_connection_module, "resolve_ace_port_by_index",
                            Recorder(result="/dev/ttyACM3"))

        assert conn._resolve_connect_port() == "/dev/ttyACM3"

    def test_auto_scan_finding_nothing_raises(self, monkeypatch):
        conn = ace_p2_connection(serial_port="auto", connected=False, ace_index=3)
        monkeypatch.setattr(afc_connection_module, "resolve_ace_port_by_index",
                            Recorder(result=None))

        with pytest.raises(ACESerialError, match=(
                r"^ACE autodetect: no unit reporting id 3 found \(serial_port: auto\)\. "
                r"Is it plugged in / powered\?$")):
            conn._resolve_connect_port()


class TestACEConnectionConnect:
    class _ThreadLog:
        """Logger recording (level, message) and the thread that wrote each line."""

        def __init__(self) -> None:
            """
            Start with no lines.
            """
            self.messages: List[Tuple[str, str]] = []
            self.threads: List[int] = []

        def _record(self, level: str, msg: str) -> None:
            """
            :param level: log level
            :param msg: message
            """
            self.messages.append((level, msg))
            self.threads.append(threading.get_ident())

        def debug(self, msg: str, *args: Any, **kwargs: Any) -> None:
            """
            :param msg: message
            """
            self._record("debug", msg)

        def info(self, msg: str, *args: Any, **kwargs: Any) -> None:
            """
            :param msg: message
            """
            self._record("info", msg)

        def warning(self, msg: str, *args: Any, **kwargs: Any) -> None:
            """
            :param msg: message
            """
            self._record("warning", msg)

        def error(self, msg: str, *args: Any, **kwargs: Any) -> None:
            """
            :param msg: message
            """
            self._record("error", msg)

    @pytest.fixture(autouse=True)
    def _isolate(self) -> Iterator[None]:
        """Clear the claimed-port set around each test."""
        reset_ace_globals()
        yield
        reset_ace_globals()

    def _auto_conn(self, monkeypatch: pytest.MonkeyPatch, cls: type = ACEConnection,
                   *responses: Dict[str, Any]) -> Tuple[Any, AceP2ThreadedReactor, Any,
                                                        AceP2SerialPort]:
        """
        A serial_port: auto connection on a threaded reactor, pyserial faked.

        :param monkeypatch: pytest monkeypatch
        :param cls: connection class
        :param responses: the unit's answers once open
        :return tuple: (connection, reactor, thread log, serial module)
        """
        reactor = AceP2ThreadedReactor()
        log = self._ThreadLog()
        conn = cls(reactor, "auto", logger=log, ace_index=1)
        port = AceP2SerialPort(*responses)
        port.conn = conn
        monkeypatch.setitem(sys.modules, "serial", port)
        return conn, reactor, log, port

    def test_connect_resolves_off_reactor_and_logs_on_it(self, monkeypatch):
        conn, reactor, log, port = self._auto_conn(
            monkeypatch, ACEConnection, {"code": 0, "result": {"model": "x"}})
        main = threading.get_ident()
        probe: Dict[str, int] = {}

        def resolve(ace_index: int, baud: int, settle: float = 6.0,
                    logger: Any = None) -> str:
            """A slow autodetect that logs what it found."""
            probe["thread"] = threading.get_ident()
            logger.info("ACE autodetect: /dev/ttyACM7 reports id 1")
            time.sleep(0.3)
            return "/dev/ttyACM7"
        monkeypatch.setattr(afc_connection_module, "resolve_ace_port_by_index", resolve)

        conn.connect()

        assert conn.connected is True
        assert port.opened == ["/dev/ttyACM7"]
        assert conn.device_info == {"model": "x"}
        assert conn._resolved_port == "/dev/ttyACM7"
        assert afc_connection_module._ACE_CLAIMED_PORTS == {"/dev/ttyACM7"}
        assert probe["thread"] != main
        assert reactor.ticks >= 10
        # The worker's line is held and written afterwards, from the reactor thread.
        assert log.messages == [
            ("info", "ACE autodetect: /dev/ttyACM7 reports id 1"),
            ("info", "ACE serial connected: /dev/ttyACM7 @ 115200 (auto, ace_index 1)"),
            ("debug", "ACE TX: {'id': 0, 'method': 'get_info'}"),
            ("info", "ACE device info: {'model': 'x'}")]
        assert set(log.threads) == {main}
        assert [cb for cb, _ in reactor.timers] == [conn._heartbeat_tick]

    def test_already_connected_after_resolve_returns_early(self, monkeypatch):
        # A concurrent reconnect landed while this connect's port resolve was
        # still running off the reactor; this one must not re-open the port.
        conn, reactor, log, port = self._auto_conn(monkeypatch)

        def resolve(ace_index: int, baud: int, settle: float = 6.0,
                   logger: Any = None) -> str:
            """Another connect finishes while this autodetect "runs"."""
            conn._connected = True
            return "/dev/ttyACM7"
        monkeypatch.setattr(afc_connection_module, "resolve_ace_port_by_index", resolve)

        conn.connect()

        assert port.opened == []
        assert conn.device_info == {}

    def test_second_connect_while_one_waits_is_refused(self, monkeypatch):
        conn, reactor, log, port = self._auto_conn(
            monkeypatch, ACEConnection, {"code": 0, "result": {}})
        refused: List[str] = []

        def resolve(ace_index: int, baud: int, settle: float = 6.0,
                    logger: Any = None) -> str:
            """A slow autodetect."""
            time.sleep(0.3)
            return "/dev/ttyACM7"

        def try_again() -> None:
            """A second connect while the first one waits."""
            if not refused:
                with pytest.raises(ACESerialError) as excinfo:
                    conn.connect()
                refused.append(str(excinfo.value))
        monkeypatch.setattr(afc_connection_module, "resolve_ace_port_by_index", resolve)
        reactor.on_tick = try_again

        conn.connect()

        assert refused == ["ACE connect already in progress"]
        assert port.opened == ["/dev/ttyACM7"]
        assert conn.connected is True
        # The refused call logs nothing: only the one connect is narrated.
        assert log.messages == [
            ("info", "ACE serial connected: /dev/ttyACM7 @ 115200 (auto, ace_index 1)"),
            ("debug", "ACE TX: {'id': 0, 'method': 'get_info'}"),
            ("info", "ACE device info: {}")]

    def test_failed_autodetect_clears_the_flag_and_keeps_its_log(self, monkeypatch):
        conn, reactor, log, port = self._auto_conn(
            monkeypatch, ACEConnection, {"code": 0, "result": {}})

        def resolve(ace_index: int, baud: int, settle: float = 6.0,
                    logger: Any = None) -> None:
            """An autodetect that finds only another unit."""
            logger.info("ACE autodetect: /dev/ttyACM3 reports id 2")
            return None
        monkeypatch.setattr(afc_connection_module, "resolve_ace_port_by_index", resolve)

        with pytest.raises(ACESerialError, match=(
                r"^ACE autodetect: no unit reporting id 1 found \(serial_port: auto\)\. "
                r"Is it plugged in / powered\?$")):
            conn.connect()

        assert conn.connected is False
        assert conn._connecting is False
        assert port.opened == []
        assert log.messages == [("info", "ACE autodetect: /dev/ttyACM3 reports id 2")]
        # The next attempt is not refused as already in progress.
        monkeypatch.setattr(afc_connection_module, "resolve_ace_port_by_index",
                            lambda *args, **kwargs: "/dev/ttyACM3")
        conn.connect()
        assert conn.connected is True
        assert port.opened == ["/dev/ttyACM3"]

    def test_ace2_connect_resolves_off_reactor(self, monkeypatch):
        # ACE2Connection resolves through its own probe but connects the same way.
        conn, reactor, log, port = self._auto_conn(
            monkeypatch, ACE2Connection, {"code": 0, "result": {"model": "ACE 2 Pro"}})
        main = threading.get_ident()
        probe: Dict[str, int] = {}

        def resolve(ace_index: int, baud: int, ace_uid: Any = None, settle: float = 6.0,
                    logger: Any = None) -> str:
            """A slow ACE 2 autodetect that logs what it found."""
            probe["thread"] = threading.get_ident()
            logger.info("ACE2 autodetect: /dev/ttyACM2 -> uid (1, 2, 3)")
            time.sleep(0.3)
            return "/dev/ttyACM2"
        monkeypatch.setattr(afc_ace2_connection_module, "resolve_ace2_port", resolve)

        conn.connect()

        assert conn.connected is True
        assert port.opened == ["/dev/ttyACM2"]
        assert probe["thread"] != main
        assert reactor.ticks >= 10
        assert log.messages == [
            ("info", "ACE2 autodetect: /dev/ttyACM2 -> uid (1, 2, 3)"),
            ("info", "ACE serial connected: /dev/ttyACM2 @ 115200 (auto, ace_index 1)"),
            ("debug", "ACE2 TX: id=0 discover_device {}"),
            ("debug", "ACE2 TX: id=1 get_info {}"),
            ("info", "ACE device info: {'model': 'ACE 2 Pro'}")]
        assert set(log.threads) == {main}

    def test_already_connected_noop(self, monkeypatch):
        conn = ace_p2_connection()
        serial = conn._serial
        # pyserial is not even imported for a link that is up.
        monkeypatch.setitem(sys.modules, "serial", None)

        conn.connect()

        assert conn._serial is serial
        assert conn._logger.messages == []

    def test_missing_pyserial_raises(self, monkeypatch):
        conn = ace_p2_connection(connected=False)
        monkeypatch.setitem(sys.modules, "serial", None)

        with pytest.raises(ACESerialError, match=(
                r"^pyserial not installed\. Install with: pip install pyserial$")):
            conn.connect()

        assert conn.connected is False
        assert conn._connecting is False
        assert conn._logger.messages == []

    def test_success_opens_and_starts_heartbeat(self, monkeypatch):
        conn = ace_p2_connection(connected=False)
        conn._reconnect_backoff = 20.0
        port = AceP2SerialPort({"code": 0, "result": {"fw": "1.0"}})
        port.conn = conn
        monkeypatch.setitem(sys.modules, "serial", port)
        reactor = conn._reactor

        conn.connect()

        assert conn.connected is True
        assert port.opened == ["/dev/ttyACM0"]
        assert conn._serial is port.ports[0]
        assert conn.device_info == {"fw": "1.0"}
        assert conn._reconnect_backoff == 5.0
        assert reactor.fds == [(3, conn._handle_read)]
        assert conn._fd_handle == (3, conn._handle_read)
        assert [(t.callback, t.waketime) for t in reactor.timers] == [
            (conn._heartbeat_tick, 102.0)]
        assert conn._last_rx_time == 100.0
        assert conn._logger.messages == [
            ("info", "ACE serial connected: /dev/ttyACM0 @ 115200"),
            ("debug", "ACE TX: {'id': 0, 'method': 'get_info'}"),
            ("info", "ACE device info: {'fw': '1.0'}")]

    def test_unanswered_get_info_is_not_fatal(self, monkeypatch):
        conn = ace_p2_connection(connected=False)
        port = AceP2SerialPort()
        port.conn = conn
        monkeypatch.setitem(sys.modules, "serial", port)

        conn.connect()

        assert conn.connected is True
        assert conn.device_info == {}
        assert conn._logger.messages == [
            ("info", "ACE serial connected: /dev/ttyACM0 @ 115200"),
            ("debug", "ACE TX: {'id': 0, 'method': 'get_info'}"),
            ("debug", "ACE get_info failed (non-fatal): ACE command 'get_info' (id=0) "
                      "timed out after 3.0s")]

    def test_port_that_will_not_open_raises(self, monkeypatch):
        conn = ace_p2_connection(connected=False)
        monkeypatch.setitem(sys.modules, "serial", AceP2SerialPort(open_error=OSError("busy")))

        with pytest.raises(ACESerialError, match=(
                r"^Failed to open ACE serial port /dev/ttyACM0: busy$")):
            conn.connect()

        assert conn.connected is False
        assert conn._resolved_port is None
        assert conn._logger.messages == []


class TestACEConnectionDisconnect:
    @pytest.fixture(autouse=True)
    def _isolate(self) -> Iterator[None]:
        """Clear the claimed-port set around each test."""
        reset_ace_globals()
        yield
        reset_ace_globals()

    def test_closes_and_fails_pending(self):
        conn = ace_p2_connection()
        reactor = conn._reactor
        serial = conn._serial
        pending = reactor.completion()
        conn._pending[5] = pending
        conn._pending_cmd[5] = 1
        conn._async_ids.append(6)
        conn._quiet_async_ids.add(6)
        conn._quiet_request_methods[6] = "get_status"
        conn._quiet_last_payload["get_status"] = {"result": 1}
        conn._read_buffer = b"\xff\xaa"
        conn._fd_handle = ("fd", 3)
        conn._resolved_port = "/dev/ttyACM0"
        afc_connection_module._ACE_CLAIMED_PORTS.add("/dev/ttyACM0")
        conn._start_heartbeat()
        heartbeat = conn._heartbeat_timer

        conn.disconnect()

        assert conn._connected is False
        assert serial.closed is True
        assert conn._serial is None
        assert conn._fd_handle is None
        assert reactor.unregister_fd.calls == [((("fd", 3),), {})]
        assert conn._heartbeat_timer is None
        assert reactor.unregister_timer.calls == [((heartbeat,), {})]
        # A waiting request wakes with no reply.
        assert (pending.done, pending.result) == (True, None)
        assert (conn._pending, conn._pending_cmd, list(conn._async_ids)) == ({}, {}, [])
        assert (conn._quiet_async_ids, conn._quiet_request_methods,
               conn._quiet_last_payload) == (set(), {}, {})
        assert conn._read_buffer == b""
        assert afc_connection_module._ACE_CLAIMED_PORTS == set()
        assert conn._logger.messages == [("info", "ACE serial disconnected")]

    def test_down_link_logs_nothing(self):
        conn = ace_p2_connection(connected=False)

        conn.disconnect()

        assert conn._connected is False
        assert conn._logger.messages == []

    def test_unregister_fd_exception_is_swallowed(self):
        conn = ace_p2_connection()
        conn._fd_handle = ("fd", 3)
        conn._reactor.unregister_fd.raises = RuntimeError("boom")

        conn.disconnect()

        assert conn._fd_handle is None
        assert conn._connected is False

    def test_serial_close_exception_is_swallowed(self):
        conn = ace_p2_connection()
        conn._serial.close = Recorder(raises=RuntimeError("boom"))

        conn.disconnect()

        assert conn._serial is None
        assert conn._connected is False

    def test_pending_completion_exception_is_swallowed(self):
        conn = ace_p2_connection()
        pending = conn._reactor.completion()
        pending.complete = Recorder(raises=RuntimeError("boom"))
        conn._pending[5] = pending

        conn.disconnect()

        assert conn._pending == {}


class TestACEConnectionReconnect:
    _SCHEDULED = ("info", "ACE scheduling reconnect in 5s (next backoff: 8s)")

    def test_disabled_noop(self):
        conn = ace_p2_connection()

        conn.reconnect()

        assert conn._connected is True
        assert conn._reactor.timers == []
        assert conn._reconnect_backoff == 5.0
        assert conn._logger.messages == []

    def test_schedules_timer_with_backoff(self):
        conn = ace_p2_connection(reconnect_enabled=True)

        conn.reconnect()

        assert conn._connected is False
        assert [t.waketime for t in conn._reactor.timers] == [105.0]
        assert conn._reconnect_timer is conn._reactor.timers[0]
        # 5s now, then 5 * 1.5 next time.
        assert conn._reconnect_backoff == 7.5
        assert conn._logger.messages == [("info", "ACE serial disconnected"), self._SCHEDULED]

    def test_backoff_is_capped(self):
        conn = ace_p2_connection(reconnect_enabled=True)
        conn._reconnect_backoff = 25.0

        conn.reconnect()

        assert conn._reconnect_backoff == 30.0
        assert [t.waketime for t in conn._reactor.timers] == [125.0]
        assert conn._logger.messages == [
            ("info", "ACE serial disconnected"),
            ("info", "ACE scheduling reconnect in 25s (next backoff: 30s)")]

    def test_reconnect_callback_success_fires_hook(self, monkeypatch):
        conn = ace_p2_connection(reconnect_enabled=True)
        hook = Recorder()
        conn.reconnect_callback = hook
        port = AceP2SerialPort({"code": 0, "result": {}})
        port.conn = conn
        monkeypatch.setitem(sys.modules, "serial", port)
        conn.reconnect()
        timer = conn._reconnect_timer

        conn._reactor.advance(5.0)

        assert conn._connected is True
        assert hook.calls == [((), {})]
        # Done: the timer is parked and the backoff is back to its minimum.
        assert timer.waketime == conn._reactor.NEVER
        assert conn._reconnect_backoff == 5.0
        assert conn._logger.messages == [
            ("info", "ACE serial disconnected"), self._SCHEDULED,
            ("info", "ACE serial connected: /dev/ttyACM0 @ 115200"),
            ("debug", "ACE TX: {'id': 0, 'method': 'get_info'}"),
            ("info", "ACE device info: {}"),
            ("info", "ACE reconnected successfully")]

    def test_reconnect_callback_failure_reschedules(self, monkeypatch):
        conn = ace_p2_connection(reconnect_enabled=True)
        monkeypatch.setitem(sys.modules, "serial", None)
        conn.reconnect()
        timer = conn._reconnect_timer

        conn._reactor.advance(5.0)

        assert conn._connected is False
        # Retried 7.5s after the failed attempt, the backoff grown again.
        assert timer.waketime == 112.5
        assert conn._reconnect_backoff == 11.25
        assert conn._logger.messages == [
            ("info", "ACE serial disconnected"), self._SCHEDULED,
            ("warning", "ACE reconnect failed: pyserial not installed. Install with: "
                        "pip install pyserial")]

    def test_reconnect_callback_success_without_hook(self, monkeypatch):
        conn = ace_p2_connection(reconnect_enabled=True)
        port = AceP2SerialPort({"code": 0, "result": {}})
        port.conn = conn
        monkeypatch.setitem(sys.modules, "serial", port)
        conn.reconnect()

        conn._reactor.advance(5.0)

        assert conn.reconnect_callback is None
        assert conn._connected is True
        assert conn._logger.messages == [
            ("info", "ACE serial disconnected"), self._SCHEDULED,
            ("info", "ACE serial connected: /dev/ttyACM0 @ 115200"),
            ("debug", "ACE TX: {'id': 0, 'method': 'get_info'}"),
            ("info", "ACE device info: {}"),
            ("info", "ACE reconnected successfully")]

    def test_reconnect_callback_failure_is_logged(self, monkeypatch):
        conn = ace_p2_connection(reconnect_enabled=True)
        conn.reconnect_callback = Recorder(raises=RuntimeError("hook broke"))
        port = AceP2SerialPort({"code": 0, "result": {}})
        port.conn = conn
        monkeypatch.setitem(sys.modules, "serial", port)
        conn.reconnect()

        conn._reactor.advance(5.0)

        assert conn._connected is True
        assert conn._logger.messages == [
            ("info", "ACE serial disconnected"), self._SCHEDULED,
            ("info", "ACE serial connected: /dev/ttyACM0 @ 115200"),
            ("debug", "ACE TX: {'id': 0, 'method': 'get_info'}"),
            ("info", "ACE device info: {}"),
            ("info", "ACE reconnected successfully"),
            ("warning", "ACE reconnect callback failed: hook broke")]

    def test_disabled_before_the_timer_fires_is_a_noop(self):
        conn = ace_p2_connection(reconnect_enabled=True)
        conn.reconnect()
        conn._reconnect_enabled = False

        conn._reactor.advance(5.0)

        assert conn._connected is False
        assert conn._logger.messages == [
            ("info", "ACE serial disconnected"), self._SCHEDULED]

    def test_replacing_an_existing_timer_swallows_unregister_failure(self):
        conn = ace_p2_connection(reconnect_enabled=True)
        conn.reconnect()
        conn._reactor.unregister_timer.raises = RuntimeError("boom")

        conn.reconnect()

        # The old timer's unregister failed, so it is never removed; a second
        # one is still registered alongside it.
        assert len(conn._reactor.timers) == 2


class TestACEConnectionQuickReconnect:
    def test_quick_reconnect_schedules_fast_timer(self):
        conn = ace_p2_connection(reconnect_enabled=True)

        conn._quick_reconnect()

        assert conn._connected is False
        assert [t.waketime for t in conn._reactor.timers] == [100.5]
        assert conn._reconnect_timer is conn._reactor.timers[0]
        # No backoff for a USB idle drop.
        assert conn._reconnect_backoff == 5.0
        assert conn._logger.messages == [("info", "ACE serial disconnected")]

    def test_quick_reconnect_callback_success(self, monkeypatch):
        conn = ace_p2_connection(reconnect_enabled=True)
        hook = Recorder()
        conn.reconnect_callback = hook
        port = AceP2SerialPort({"code": 0, "result": {}})
        port.conn = conn
        monkeypatch.setitem(sys.modules, "serial", port)
        conn._quick_reconnect()
        timer = conn._reconnect_timer

        conn._reactor.advance(0.5)

        assert conn._connected is True
        assert hook.calls == [((), {})]
        assert timer.waketime == conn._reactor.NEVER
        assert conn._logger.messages == [
            ("info", "ACE serial disconnected"),
            ("info", "ACE serial connected: /dev/ttyACM0 @ 115200"),
            ("debug", "ACE TX: {'id': 0, 'method': 'get_info'}"),
            ("info", "ACE device info: {}"),
            ("debug", "ACE quick reconnect succeeded")]

    def test_quick_reconnect_success_without_hook(self, monkeypatch):
        conn = ace_p2_connection(reconnect_enabled=True)
        port = AceP2SerialPort({"code": 0, "result": {}})
        port.conn = conn
        monkeypatch.setitem(sys.modules, "serial", port)
        conn._quick_reconnect()
        timer = conn._reconnect_timer

        conn._reactor.advance(0.5)

        assert conn.reconnect_callback is None
        assert conn._connected is True
        assert port.opened == ["/dev/ttyACM0"]
        assert timer.waketime == conn._reactor.NEVER
        assert conn._logger.messages == [
            ("info", "ACE serial disconnected"),
            ("info", "ACE serial connected: /dev/ttyACM0 @ 115200"),
            ("debug", "ACE TX: {'id': 0, 'method': 'get_info'}"),
            ("info", "ACE device info: {}"),
            ("debug", "ACE quick reconnect succeeded")]

    def test_hook_failure_is_logged(self, monkeypatch):
        conn = ace_p2_connection(reconnect_enabled=True)
        conn.reconnect_callback = Recorder(raises=RuntimeError("hook broke"))
        port = AceP2SerialPort({"code": 0, "result": {}})
        port.conn = conn
        monkeypatch.setitem(sys.modules, "serial", port)
        conn._quick_reconnect()
        timer = conn._reconnect_timer

        conn._reactor.advance(0.5)

        assert conn._connected is True
        assert timer.waketime == conn._reactor.NEVER
        assert conn._logger.messages == [
            ("info", "ACE serial disconnected"),
            ("info", "ACE serial connected: /dev/ttyACM0 @ 115200"),
            ("debug", "ACE TX: {'id': 0, 'method': 'get_info'}"),
            ("info", "ACE device info: {}"),
            ("debug", "ACE quick reconnect succeeded"),
            ("warning", "ACE reconnect callback failed: hook broke")]

    def test_failure_falls_back_to_backoff_reconnect(self, monkeypatch):
        conn = ace_p2_connection(reconnect_enabled=True)
        monkeypatch.setitem(sys.modules, "serial", None)
        conn._quick_reconnect()
        quick = conn._reconnect_timer
        reactor = conn._reactor

        reactor.advance(0.5)

        assert conn._connected is False
        assert quick.waketime == reactor.NEVER
        # The quick timer is replaced by a backoff one, 5s after the failure.
        assert reactor.unregister_timer.calls == [((quick,), {})]
        assert [t.waketime for t in reactor.timers] == [105.5]
        assert conn._reconnect_timer is reactor.timers[0]
        assert conn._logger.messages == [
            ("info", "ACE serial disconnected"),
            ("warning", "ACE quick reconnect failed: pyserial not installed. Install with: "
                        "pip install pyserial"),
            ("info", "ACE scheduling reconnect in 5s (next backoff: 8s)")]

    def test_disabled_is_a_noop(self):
        conn = ace_p2_connection()

        conn._quick_reconnect()

        assert conn._connected is True
        assert conn._reactor.timers == []

    def test_disabled_before_the_timer_fires_is_a_noop(self):
        conn = ace_p2_connection(reconnect_enabled=True)
        conn._quick_reconnect()
        conn._reconnect_enabled = False

        conn._reactor.advance(0.5)

        assert conn._connected is False
        assert conn._logger.messages == [("info", "ACE serial disconnected")]

    def test_replacing_an_existing_timer_swallows_unregister_failure(self):
        conn = ace_p2_connection(reconnect_enabled=True)
        conn._quick_reconnect()
        conn._reactor.unregister_timer.raises = RuntimeError("boom")

        conn._quick_reconnect()

        assert len(conn._reactor.timers) == 2


class TestACEConnectionSendCommand:
    def test_not_connected_raises(self):
        conn = ace_p2_connection(connected=False)

        with pytest.raises(ACESerialError, match=r"^ACE not connected$"):
            conn.send_command("get_status")

        assert conn._next_request_id == 0
        assert conn._logger.messages == []

    def test_payload_too_large_raises(self):
        conn = ace_p2_connection()

        with pytest.raises(ACESerialError, match=r"^ACE payload too large \(2041 > 1024\)$"):
            conn.send_command("m", params={"big": "x" * 2000})

        assert conn._serial.frames == []
        assert conn._pending == {}
        assert conn._logger.messages == []

    def test_success_returns_result(self):
        conn = ace_p2_connection()
        ace_p2_answer(conn, conn._serial, {"code": 0, "result": {"ok": 1}})

        assert conn.send_command("get_status") == {"ok": 1}
        assert [f[4:-3] for f in conn._serial.frames] == [b'{"id":0,"method":"get_status"}']
        assert conn._pending == {}
        assert conn._next_request_id == 1
        assert conn._logger.messages == [("debug", "ACE TX: {'id': 0, 'method': 'get_status'}")]

    def test_params_are_sent(self):
        conn = ace_p2_connection(next_id=7)
        ace_p2_answer(conn, conn._serial, {"code": 0})

        # A reply with no result returns the whole reply.
        assert conn.send_command("feed_filament", {"index": 1}) == {"code": 0, "id": 7}
        assert [f[4:-3] for f in conn._serial.frames] == [
            b'{"id":7,"method":"feed_filament","params":{"index":1}}']
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 7, 'method': 'feed_filament', 'params': {'index': 1}}")]

    def test_error_code_raises(self):
        conn = ace_p2_connection()
        ace_p2_answer(conn, conn._serial, {"code": 2, "msg": "error_2"})

        with pytest.raises(ACESerialError, match=(
                r"^ACE command 'start_feed_assist' failed: code=2, msg=error_2$")):
            conn.send_command("start_feed_assist")
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'start_feed_assist'}")]

    def test_forbidden_with_code_zero_raises(self):
        conn = ace_p2_connection()
        ace_p2_answer(conn, conn._serial, {"code": 0, "msg": "forbidden"})

        with pytest.raises(ACESerialError, match=(
                r"^ACE command 'feed_filament' failed: code=0, msg=forbidden$")):
            conn.send_command("feed_filament")
        assert conn._logger.messages == [("debug", "ACE TX: {'id': 0, 'method': 'feed_filament'}")]

    def test_error_without_message_says_unknown(self):
        conn = ace_p2_connection()
        ace_p2_answer(conn, conn._serial, {"code": 3})

        with pytest.raises(ACESerialError, match=(
                r"^ACE command 'get_info' failed: code=3, msg=unknown error$")):
            conn.send_command("get_info")
        assert conn._logger.messages == [("debug", "ACE TX: {'id': 0, 'method': 'get_info'}")]

    def test_timeout_raises(self):
        conn = ace_p2_connection()

        with pytest.raises(ACETimeoutError, match=(
                r"^ACE command 'get_status' \(id=0\) timed out after 5\.0s$")):
            conn.send_command("get_status")

        assert conn._timeout_timestamps == [105.0]
        assert conn._pending == {}
        assert conn._logger.messages == [("debug", "ACE TX: {'id': 0, 'method': 'get_status'}")]

    def test_write_failure_reconnects(self):
        conn = ace_p2_connection(serial=FakeSerial(write_error=OSError("cable")),
                                 reconnect_enabled=True)

        with pytest.raises(ACESerialError, match=r"^ACE write failed: cable$"):
            conn.send_command("get_status")

        assert conn._connected is False
        assert conn._pending == {}
        assert conn._timeout_timestamps == [100.0]
        assert conn._logger.messages == [
            ("info", "ACE serial disconnected"),
            ("info", "ACE scheduling reconnect in 5s (next backoff: 8s)")]

    def test_non_dict_result_is_returned_as_is(self):
        # _handle_response only ever completes a pending request with a dict
        # (or disconnect() with None); this exercises the defensive fallback
        # for any other value a completion could carry.
        conn = ace_p2_connection()

        def respond(frame: bytes) -> None:
            """Complete the one pending request with a non-dict result."""
            next(iter(conn._pending.values())).complete("pong")
        conn._serial.on_write = respond

        assert conn.send_command("get_status") == "pong"


class TestACEConnectionSendCommandAsync:
    def test_not_connected_noop(self):
        conn = ace_p2_connection(connected=False)

        conn.send_command_async("get_status")

        assert conn._next_request_id == 0
        assert list(conn._async_ids) == []
        assert conn._logger.messages == []

    def test_success_records_async_id(self):
        conn = ace_p2_connection()

        conn.send_command_async("get_status")

        assert list(conn._async_ids) == [0]
        assert [f[4:-3] for f in conn._serial.frames] == [b'{"id":0,"method":"get_status"}']
        assert conn._logger.messages == [
            ("debug", "ACE TX (async): {'id': 0, 'method': 'get_status'}")]

    def test_params_are_sent(self):
        conn = ace_p2_connection()

        conn.send_command_async("stop_feed_filament", {"index": 2})

        assert [f[4:-3] for f in conn._serial.frames] == [
            b'{"id":0,"method":"stop_feed_filament","params":{"index":2}}']
        assert conn._logger.messages == [
            ("debug", "ACE TX (async): {'id': 0, 'method': 'stop_feed_filament', "
                      "'params': {'index': 2}}")]

    def test_write_failure_reconnects(self):
        conn = ace_p2_connection(serial=FakeSerial(write_error=OSError("x")),
                                 reconnect_enabled=True)

        conn.send_command_async("get_status")

        assert conn._connected is False
        assert conn._logger.messages == [
            ("debug", "ACE async write failed: x"),
            ("info", "ACE serial disconnected"),
            ("info", "ACE scheduling reconnect in 5s (next backoff: 8s)")]

    def test_quiet_true_skips_tx_log(self):
        """Covers quiet's True branch: the TX debug line must not fire."""
        conn = ace_p2_connection()

        conn.send_command_async("get_status", quiet=True)

        assert list(conn._async_ids) == [0]
        assert conn._logger.messages == []

    def test_quiet_true_records_quiet_async_id(self):
        conn = ace_p2_connection()

        conn.send_command_async("get_status", quiet=True)

        assert conn._quiet_async_ids == {0}

    def test_quiet_false_does_not_record_quiet_async_id(self):
        """Covers quiet's False branch, independent of the True case above."""
        conn = ace_p2_connection()

        conn.send_command_async("get_status", quiet=False)

        assert conn._quiet_async_ids == set()

    def test_debug_true_logs_tx_even_when_quiet(self):
        """debug=True must override quiet's TX suppression too."""
        conn = ace_p2_connection()
        conn._debug = True

        conn.send_command_async("get_status", quiet=True)

        assert conn._logger.messages == [
            ("debug", "ACE TX (async): {'id': 0, 'method': 'get_status'}")]

    def test_evicts_quiet_metadata_for_id_dropped_by_full_deque(self):
        """When _async_ids is full, the id it drops must leave the quiet maps too."""
        conn = ace_p2_connection()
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
        conn = ace_p2_connection()
        conn._quiet_async_ids.add(0)
        conn._quiet_request_methods[0] = "get_status"
        conn._next_request_id = 1

        conn.send_command_async("get_temp", quiet=True)

        assert conn._quiet_async_ids == {0, 1}
        assert conn._quiet_request_methods == {0: "get_status", 1: "get_temp"}


class TestACEConnectionStartHeartbeat:
    def test_start_registers_once(self):
        conn = ace_p2_connection()
        reactor = conn._reactor

        conn._start_heartbeat()
        first = conn._heartbeat_timer
        conn._start_heartbeat()

        assert conn._heartbeat_timer is first
        assert [(t.callback, t.waketime) for t in reactor.timers] == [
            (conn._heartbeat_tick, 102.0)]
        assert conn._logger.messages == []


class TestACEConnectionStopHeartbeat:
    def test_stop_unregisters(self):
        conn = ace_p2_connection()
        conn._start_heartbeat()
        timer = conn._heartbeat_timer

        conn._stop_heartbeat()

        assert conn._heartbeat_timer is None
        assert conn._reactor.timers == []
        assert conn._reactor.unregister_timer.calls == [((timer,), {})]
        assert conn._logger.messages == []

    def test_stop_without_heartbeat_is_noop(self):
        conn = ace_p2_connection()

        conn._stop_heartbeat()

        assert conn._reactor.unregister_timer.calls == []
        assert conn._logger.messages == []

    def test_unregister_exception_is_swallowed(self):
        conn = ace_p2_connection()
        conn._start_heartbeat()
        conn._reactor.unregister_timer.raises = RuntimeError("boom")

        conn._stop_heartbeat()

        assert conn._heartbeat_timer is None


class TestACEConnectionHeartbeatTick:
    def test_tick_sends_and_reschedules(self):
        """The routine heartbeat get_status poll is sent quiet=True, so it
        must not spam a TX debug line every HEARTBEAT_INTERVAL (GH report:
        ACE continuously logs to AFC.log)."""
        conn = ace_p2_connection()
        conn._last_rx_time = 95.0

        assert conn._heartbeat_tick(100.0) == 102.0
        assert [f[4:-3] for f in conn._serial.frames] == [b'{"id":0,"method":"get_status"}']
        # The health check ran too.
        assert conn._last_supervision_check == 100.0
        assert conn._logger.messages == []
        assert conn._quiet_async_ids == {0}

    def test_tick_reconnects_on_silence(self):
        conn = ace_p2_connection(reconnect_enabled=True)
        conn._last_rx_time = 0.0

        assert conn._heartbeat_tick(100.0) == conn._reactor.NEVER
        assert conn._connected is False
        assert conn._serial is None
        assert conn._logger.messages == [
            ("warning", "ACE no data received for 100s, reconnecting"),
            ("info", "ACE serial disconnected"),
            ("info", "ACE scheduling reconnect in 5s (next backoff: 8s)")]

    def test_tick_disconnected_returns_never(self):
        conn = ace_p2_connection(connected=False)

        assert conn._heartbeat_tick(0.0) == conn._reactor.NEVER
        assert conn._last_supervision_check == 0.0
        assert conn._logger.messages == []

    def test_async_send_exception_is_swallowed(self):
        conn = ace_p2_connection()
        conn._last_rx_time = 95.0
        conn.send_command_async = Recorder(raises=RuntimeError("boom"))

        assert conn._heartbeat_tick(100.0) == 102.0
        assert conn._last_supervision_check == 100.0

    def test_poll_extras_exception_is_swallowed(self):
        conn = ace_p2_connection()
        conn._last_rx_time = 95.0
        conn._poll_extras = Recorder(raises=RuntimeError("boom"))

        assert conn._heartbeat_tick(100.0) == 102.0
        assert conn._last_supervision_check == 100.0


class TestACEConnectionPollExtras:
    def test_base_is_noop(self):
        # The V1 firmware has no get_temp: nothing is sent.
        conn = ace_p2_connection()

        assert conn._poll_extras() is None
        assert conn._serial.frames == []
        assert conn._next_request_id == 0
        assert list(conn._async_ids) == []
        assert conn._logger.messages == []


class TestACEConnectionTrackTimeout:
    def test_track_timeout_prunes_old(self):
        conn = ace_p2_connection()
        # 30s window: 10.0 has aged out, 75.0 is still inside it.
        conn._timeout_timestamps = [10.0, 75.0]

        conn._track_timeout()

        assert conn._timeout_timestamps == [75.0, 100.0]
        assert conn._logger.messages == []


class TestACEConnectionSupervisionCheck:
    @staticmethod
    def _conn(timeouts: int, unsolicited: int) -> ACEConnection:
        """
        :param timeouts: timeouts seen a second ago
        :param unsolicited: unsolicited replies seen a second ago
        :return ACEConnection: a connection due its health check
        """
        conn = ace_p2_connection(reconnect_enabled=True)
        conn._timeout_timestamps = [99.0] * timeouts
        conn._unsolicited_timestamps = [99.0] * unsolicited
        return conn

    def test_supervision_forces_reconnect_when_unhealthy(self):
        conn = self._conn(15, 15)
        conn._timeout_timestamps.append(60.0)

        conn._supervision_check()

        assert conn._last_supervision_check == 100.0
        assert conn._connected is False
        assert (conn._timeout_timestamps, conn._unsolicited_timestamps) == ([], [])
        assert conn._logger.messages == [
            ("warning", "ACE communication unhealthy: 15 timeouts + 15 unsolicited in "
                        "30.0s, forcing reconnect"),
            ("info", "ACE serial disconnected"),
            ("info", "ACE scheduling reconnect in 5s (next backoff: 8s)")]

    def test_timeouts_alone_do_not_reconnect(self):
        conn = self._conn(15, 14)

        conn._supervision_check()

        assert conn._connected is True
        assert len(conn._timeout_timestamps) == 15
        assert conn._logger.messages == []

    def test_unsolicited_alone_do_not_reconnect(self):
        conn = self._conn(14, 15)

        conn._supervision_check()

        assert conn._connected is True
        assert conn._logger.messages == []

    def test_supervision_skips_when_recent(self):
        conn = self._conn(15, 15)
        conn._last_supervision_check = 95.0

        conn._supervision_check()

        assert conn._last_supervision_check == 95.0
        assert conn._connected is True
        assert len(conn._timeout_timestamps) == 15
        assert conn._logger.messages == []

    def test_down_link_is_not_checked(self):
        conn = self._conn(15, 15)
        conn._connected = False

        conn._supervision_check()

        assert conn._last_supervision_check == 100.0
        assert len(conn._timeout_timestamps) == 15
        assert conn._logger.messages == []


class TestACEConnectionBuildFrame:
    def test_frame_layout(self):
        conn = ace_p2_connection(connected=False)

        # Header, little-endian length, payload, the published check CRC
        # (0x6F91) little-endian, footer.
        assert conn._build_frame(b"123456789") == (
            b"\xff\xaa\x09\x00" + b"123456789" + b"\x91\x6f" + b"\xfe")


class TestACEConnectionHandleRead:
    class _FailingSerial(FakeSerial):
        """A port whose read raises."""

        def __init__(self, error: BaseException) -> None:
            """
            :param error: raised by read()
            """
            super().__init__()
            self.error = error

        def read(self, size: int = 1) -> bytes:
            """
            :param size: unused
            :return bytes: never returns
            """
            raise self.error

    def test_no_serial_returns_before_reading(self):
        conn = ace_p2_connection()
        conn._last_rx_time = 50.0
        conn._serial = None

        conn._handle_read(101.0)

        assert conn._read_buffer == b""
        assert conn._last_rx_time == 50.0
        assert conn._logger.messages == []

    def test_no_data_returns(self):
        conn = ace_p2_connection()
        conn._last_rx_time = 50.0

        conn._handle_read(101.0)

        assert conn._read_buffer == b""
        assert conn._last_rx_time == 50.0
        assert conn._logger.messages == []

    def test_data_buffered(self):
        conn = ace_p2_connection()
        conn._serial.rx.extend(b"\xff\xaa\x02")

        conn._handle_read(101.0)

        assert conn._last_rx_time == 101.0
        # Too short to parse yet, so it waits in the buffer.
        assert conn._read_buffer == b"\xff\xaa\x02"
        assert conn._logger.messages == []

    def test_read_error_reconnects(self):
        conn = ace_p2_connection(serial=self._FailingSerial(OSError("device error")),
                                 reconnect_enabled=True)

        conn._handle_read(101.0)

        assert conn._connected is False
        assert [t.waketime for t in conn._reactor.timers] == [105.0]
        assert conn._logger.messages == [
            ("error", "ACE read error: device error"),
            ("info", "ACE serial disconnected"),
            ("info", "ACE scheduling reconnect in 5s (next backoff: 8s)")]

    def test_usb_autosuspend_quick_reconnects(self):
        conn = ace_p2_connection(serial=self._FailingSerial(OSError(
            "device reports readiness to read but returned no data")), reconnect_enabled=True)
        conn._reconnect_backoff = 20.0

        conn._handle_read(101.0)

        assert conn._connected is False
        # Quick reconnect: backoff reset and a 0.5s timer.
        assert conn._reconnect_backoff == 5.0
        assert [t.waketime for t in conn._reactor.timers] == [100.5]
        assert conn._logger.messages == [
            ("debug", "ACE USB idle disconnect detected, quick reconnect"),
            ("info", "ACE serial disconnected")]

    def test_device_disconnected_quick_reconnects(self):
        conn = ace_p2_connection(serial=self._FailingSerial(OSError("device disconnected")),
                                 reconnect_enabled=True)

        conn._handle_read(101.0)

        assert [t.waketime for t in conn._reactor.timers] == [100.5]
        assert conn._logger.messages == [
            ("debug", "ACE USB idle disconnect detected, quick reconnect"),
            ("info", "ACE serial disconnected")]


class TestACEConnectionParseFrames:
    @staticmethod
    def _frame(payload: bytes) -> bytes:
        """
        Frame a payload as the unit sends it: header, length, payload, CRC, footer.

        :param payload: JSON bytes
        :return bytes: the frame
        """
        return (b"\xff\xaa" + struct.pack("<H", len(payload)) + payload
                + struct.pack("<H", crc16_ccitt_reflected(payload)) + b"\xfe")

    def test_no_header_clears_buffer(self):
        conn = ace_p2_connection()
        conn._read_buffer = b"garbage"

        conn._parse_frames()

        assert conn._read_buffer == b""
        assert conn._logger.messages == []

    def test_partial_frame_waits(self):
        conn = ace_p2_connection()
        conn._read_buffer = b"\xff\xaa\x02"

        conn._parse_frames()

        assert conn._read_buffer == b"\xff\xaa\x02"
        assert conn._logger.messages == []

    def test_frame_shorter_than_its_length_waits(self):
        conn = ace_p2_connection()
        conn._read_buffer = self._frame(b'{"result":1}')[:-1]

        conn._parse_frames()

        assert conn._read_buffer == self._frame(b'{"result":1}')[:-1]
        assert conn._logger.messages == []

    def test_valid_frame_routes_to_callback(self):
        conn = ace_p2_connection()
        received: List[Dict[str, Any]] = []
        conn.status_callback = received.append
        # Noise ahead of the header is dropped.
        conn._read_buffer = b"\x00\x01" + self._frame(b'{"result":1}')

        conn._parse_frames()

        assert received == [{"result": 1}]
        assert conn._read_buffer == b""
        assert conn._logger.messages == [("debug", "ACE RX: {'result': 1}")]

    def test_footer_mismatch_rescans(self):
        conn = ace_p2_connection()
        frame = bytearray(self._frame(b'{"a":1}'))
        frame[-1] = 0x00
        conn._read_buffer = bytes(frame)

        conn._parse_frames()

        # Past the bad header there is no other header to find.
        assert conn._read_buffer == b""
        assert conn._logger.messages == [
            ("debug", "ACE frame: invalid footer byte 0x00, rescanning for next header")]

    def test_crc_mismatch_rescans(self):
        conn = ace_p2_connection()
        received: List[Dict[str, Any]] = []
        conn.status_callback = received.append
        conn._read_buffer = b"\xff\xaa\x02\x00{}\x34\x12\xfe"

        conn._parse_frames()

        assert received == []
        assert conn._read_buffer == b""
        # 0x4cb6 is the CRC-16/MCRF4XX of b"{}".
        assert conn._logger.messages == [
            ("debug", "ACE frame: CRC mismatch (recv=0x1234, calc=0x4cb6), rescanning")]

    def test_oversized_length_skips_false_header(self):
        conn = ace_p2_connection()
        conn._read_buffer = b"\xff\xaa\xff\xff" + b"\x00" * 4

        conn._parse_frames()

        assert conn._read_buffer == b""
        assert conn._logger.messages == [
            ("debug", "ACE frame: payload length 65535 exceeds max, skipping false header")]

    def test_bad_json_warns(self):
        conn = ace_p2_connection()
        received: List[Dict[str, Any]] = []
        conn.status_callback = received.append
        conn._read_buffer = self._frame(b"not json")

        conn._parse_frames()

        assert received == []
        assert conn._read_buffer == b""
        assert conn._logger.messages == [
            ("warning", "ACE frame: JSON parse error: Expecting value: line 1 column 1 "
                        "(char 0)")]

    def test_quiet_async_id_first_reply_logs_and_caches(self):
        """The first reply to a quiet=True request has nothing to compare
        against yet, so it must log (and cache its payload for next time)."""
        conn = ace_p2_connection()
        conn._async_ids.append(1)
        conn._quiet_async_ids.add(1)
        conn._quiet_request_methods[1] = "get_status"
        conn._read_buffer = self._frame(b'{"id":1,"result":1}')

        conn._parse_frames()

        assert conn._logger.messages == [("debug", "ACE RX: {'id': 1, 'result': 1}")]
        assert conn._quiet_last_payload == {"get_status": {"result": 1}}

    def test_quiet_async_id_unchanged_payload_skips_rx_log(self):
        """A reply whose payload matches the last one logged for that method
        must be skipped (GH report: ACE continuously logs to AFC.log)."""
        conn = ace_p2_connection()
        conn._quiet_last_payload["get_status"] = {"result": 1}
        conn._async_ids.append(1)
        conn._quiet_async_ids.add(1)
        conn._quiet_request_methods[1] = "get_status"
        conn._read_buffer = self._frame(b'{"id":1,"result":1}')

        conn._parse_frames()

        assert conn._logger.messages == []

    def test_quiet_async_id_changed_payload_logs_and_updates_cache(self):
        """A reply whose payload differs from the last one logged for that
        method must log, and the cache must advance to the new value."""
        conn = ace_p2_connection()
        conn._quiet_last_payload["get_status"] = {"result": 1}
        conn._async_ids.append(1)
        conn._quiet_async_ids.add(1)
        conn._quiet_request_methods[1] = "get_status"
        conn._read_buffer = self._frame(b'{"id":1,"result":2}')

        conn._parse_frames()

        assert conn._logger.messages == [("debug", "ACE RX: {'id': 1, 'result': 2}")]
        assert conn._quiet_last_payload == {"get_status": {"result": 2}}

    def test_get_temp_reply_never_logs_even_when_changed(self):
        """get_temp's reading drifts continuously, so even a changed payload
        must stay suppressed (it's in _NEVER_LOG_QUIET_METHODS)."""
        conn = ace_p2_connection()
        conn._quiet_last_payload["get_temp"] = {"result": 99}
        conn._async_ids.append(1)
        conn._quiet_async_ids.add(1)
        conn._quiet_request_methods[1] = "get_temp"
        conn._read_buffer = self._frame(b'{"id":1,"result":2}')

        conn._parse_frames()

        assert conn._logger.messages == []
        # The cache is left untouched since the reply was never evaluated against it.
        assert conn._quiet_last_payload == {"get_temp": {"result": 99}}

    def test_debug_true_logs_get_temp_reply(self):
        """debug=True must override every quiet suppression, including
        _NEVER_LOG_QUIET_METHODS."""
        conn = ace_p2_connection()
        conn._debug = True
        conn._quiet_last_payload["get_temp"] = {"result": 99}
        conn._async_ids.append(1)
        conn._quiet_async_ids.add(1)
        conn._quiet_request_methods[1] = "get_temp"
        conn._read_buffer = self._frame(b'{"id":1,"result":2}')

        conn._parse_frames()

        assert conn._logger.messages == [("debug", "ACE RX: {'id': 1, 'result': 2}")]

    def test_get_status_reply_with_only_noisy_fields_changed_skips_rx_log(self):
        """get_status embeds temp/humidity, which drift on their own; a reply
        that only differs in those fields must still be skipped."""
        conn = ace_p2_connection()
        conn._quiet_last_payload["get_status"] = {"result": {"status": "ready"}}
        conn._async_ids.append(1)
        conn._quiet_async_ids.add(1)
        conn._quiet_request_methods[1] = "get_status"
        conn._read_buffer = self._frame(
            b'{"id":1,"result":{"status":"ready","temp":27,"humidity":33}}')

        conn._parse_frames()

        assert conn._logger.messages == []

    def test_get_status_reply_with_real_change_logs_despite_noisy_fields(self):
        """A genuine status change must still log (and update the cache)
        even though temp/humidity also changed in the same reply."""
        conn = ace_p2_connection()
        conn._quiet_last_payload["get_status"] = {"result": {"status": "ready"}}
        conn._async_ids.append(1)
        conn._quiet_async_ids.add(1)
        conn._quiet_request_methods[1] = "get_status"
        conn._read_buffer = self._frame(
            b'{"id":1,"result":{"status":"busy","temp":27,"humidity":33}}')

        conn._parse_frames()

        assert conn._logger.messages == [(
            "debug",
            "ACE RX: {'id': 1, 'result': {'status': 'busy', 'temp': 27, 'humidity': 33}}")]
        # Cached with the noisy fields already stripped, same as the compared value.
        assert conn._quiet_last_payload == {"get_status": {"result": {"status": "busy"}}}

    def test_quiet_reply_with_non_dict_result_is_compared_as_is(self):
        """Covers the isinstance(result, dict) check's False branch: a quiet
        method whose result isn't a dict (nothing to strip) is still
        compared and cached normally."""
        conn = ace_p2_connection()
        conn._quiet_last_payload["get_status"] = {"result": 1}
        conn._async_ids.append(1)
        conn._quiet_async_ids.add(1)
        conn._quiet_request_methods[1] = "get_status"
        conn._read_buffer = self._frame(b'{"id":1,"result":1}')

        conn._parse_frames()

        assert conn._logger.messages == []

    def test_non_quiet_id_still_logs_rx(self):
        """Covers the quiet-id check's False branch independently: a reply
        whose id isn't in _quiet_async_ids still logs normally."""
        conn = ace_p2_connection()
        conn._async_ids.append(1)
        conn._quiet_async_ids.add(99)
        conn._read_buffer = self._frame(b'{"id":1,"result":1}')

        conn._parse_frames()

        assert conn._logger.messages == [("debug", "ACE RX: {'id': 1, 'result': 1}")]


class TestACEConnectionResponseMatchesPending:
    def test_base_always_true(self):
        conn = ace_p2_connection()

        # V1 ids never recycle, so even an id with no pending request matches.
        assert conn._response_matches_pending(1, {"id": 1}) is True
        assert conn._response_matches_pending(2, {"id": 2, "_cmd": 99}) is True


class TestACEConnectionHandleResponse:
    def test_unsolicited_forwarded(self):
        conn = ace_p2_connection()
        callback = Recorder()
        conn.status_callback = callback

        conn._handle_response({"result": 1})

        assert callback.calls == [(({"result": 1},), {})]
        assert conn._unsolicited_timestamps == [100.0]
        assert conn._logger.messages == []

    def test_pending_completed(self):
        conn = ace_p2_connection()
        callback = Recorder()
        conn.status_callback = callback
        completion = conn._reactor.completion()
        conn._pending[7] = completion

        conn._handle_response({"id": 7, "result": 1})

        assert (completion.done, completion.result) == (True, {"id": 7, "result": 1})
        # A reply to a waiting request goes to the waiter only.
        assert callback.calls == []
        assert conn._unsolicited_timestamps == []
        assert conn._logger.messages == []

    def test_completed_request_is_popped_from_pending_immediately(self):
        conn = ace_p2_connection()
        completion = conn._reactor.completion()
        conn._pending[7] = completion

        conn._handle_response({"id": 7, "result": 1})

        # Popped here, not left for the waiter's own cleanup in send_command,
        # so a disconnect before that waiter resumes can't re-complete this id.
        assert 7 not in conn._pending

    def test_disconnect_after_completion_does_not_overwrite_the_result(self):
        conn = ace_p2_connection()
        completion = conn._reactor.completion()
        conn._pending[7] = completion

        conn._handle_response({"id": 7, "result": 1})
        conn.disconnect()

        assert completion.result == {"id": 7, "result": 1}

    def test_async_id_not_counted_unsolicited(self):
        conn = ace_p2_connection()
        conn._async_ids.extend([8, 9])
        callback = Recorder()
        conn.status_callback = callback

        conn._handle_response({"id": 9, "result": 2})

        assert callback.calls == [(({"id": 9, "result": 2},), {})]
        assert conn._unsolicited_timestamps == []
        assert list(conn._async_ids) == [8]
        assert conn._logger.messages == []

    def test_matched_async_id_discards_quiet_id(self):
        """A matched async reply must clear its id from _quiet_async_ids too,
        or a lost reply's id would linger there forever."""
        conn = ace_p2_connection()
        conn._async_ids.extend([9])
        conn._quiet_async_ids.add(9)

        conn._handle_response({"id": 9, "result": 2})

        assert conn._quiet_async_ids == set()

    def test_matched_async_id_discards_quiet_method(self):
        """A matched async reply must also clear its id from
        _quiet_request_methods, or a lost reply's id would linger forever."""
        conn = ace_p2_connection()
        conn._async_ids.extend([9])
        conn._quiet_async_ids.add(9)
        conn._quiet_request_methods[9] = "get_status"

        conn._handle_response({"id": 9, "result": 2})

        assert conn._quiet_request_methods == {}

    def test_unknown_id_counted_and_logged(self):
        conn = ace_p2_connection()

        conn._handle_response({"id": 999})

        assert conn._unsolicited_timestamps == [100.0]
        assert conn._logger.messages == [("debug", "ACE response for unknown request id=999")]

    def test_unsolicited_without_a_callback_is_a_noop(self):
        conn = ace_p2_connection()

        conn._handle_response({"result": 1})

        assert conn._unsolicited_timestamps == [100.0]
        assert conn._logger.messages == []

    def test_unsolicited_callback_exception_is_logged(self):
        conn = ace_p2_connection()
        conn.status_callback = Recorder(raises=RuntimeError("boom"))

        conn._handle_response({"result": 1})

        assert len(conn._logger.messages) == 1
        level, msg = conn._logger.messages[0]
        assert level == "error"
        assert msg.startswith("ACE status_callback error: boom\n")

    def test_mismatched_pending_reply_is_dropped(self):
        conn = ace_p2_connection()
        completion = conn._reactor.completion()
        conn._pending[7] = completion
        conn._response_matches_pending = Recorder(result=False)

        conn._handle_response({"id": 7, "result": 1})

        assert completion.done is False
        assert conn._logger.messages == [("debug", "ACE dropping mismatched reply for id=7")]

    def test_pending_completion_exception_is_swallowed(self):
        conn = ace_p2_connection()
        completion = conn._reactor.completion()
        completion.complete = Recorder(raises=RuntimeError("boom"))
        conn._pending[7] = completion

        conn._handle_response({"id": 7, "result": 1})

        assert conn._logger.messages == []

    def test_async_reply_callback_exception_is_logged(self):
        conn = ace_p2_connection()
        conn._async_ids.append(9)
        conn.status_callback = Recorder(raises=RuntimeError("boom"))

        conn._handle_response({"id": 9, "result": 1})

        assert len(conn._logger.messages) == 1
        level, msg = conn._logger.messages[0]
        assert level == "error"
        assert msg.startswith("ACE status_callback error: boom\n")


class TestACEConnectionGetStatus:
    def test_get_status(self):
        conn = ace_p2_connection(next_id=4)
        ace_p2_answer(conn, conn._serial, {"code": 0, "result": {"status": "ready"}})

        assert conn.get_status() == {"status": "ready"}
        assert ace_p2_payloads(conn) == [b'{"id":4,"method":"get_status"}']
        assert conn._logger.messages == [("debug", "ACE TX: {'id': 4, 'method': 'get_status'}")]

    def test_get_status_waits_the_given_timeout(self):
        conn = ace_p2_connection()

        with pytest.raises(ACETimeoutError, match=(
                r"^ACE command 'get_status' \(id=0\) timed out after 5\.0s$")):
            conn.get_status(timeout=5.0)

        assert conn._timeout_timestamps == [105.0]
        assert conn._logger.messages == [("debug", "ACE TX: {'id': 0, 'method': 'get_status'}")]

    def test_get_status_times_out_after_3s(self):
        conn = ace_p2_connection()

        with pytest.raises(ACETimeoutError, match=(
                r"^ACE command 'get_status' \(id=0\) timed out after 3\.0s$")):
            conn.get_status()

        assert conn._timeout_timestamps == [103.0]
        assert conn._logger.messages == [("debug", "ACE TX: {'id': 0, 'method': 'get_status'}")]


class TestACEConnectionGetTemp:
    def test_get_temp(self):
        conn = ace_p2_connection()
        ace_p2_answer(conn, conn._serial, {"code": 0, "result": {"box": 31.5}})

        assert conn.get_temp() == {"box": 31.5}
        assert ace_p2_payloads(conn) == [b'{"id":0,"method":"get_temp"}']
        assert conn._logger.messages == [("debug", "ACE TX: {'id': 0, 'method': 'get_temp'}")]

    def test_get_temp_times_out_after_3s(self):
        conn = ace_p2_connection()

        with pytest.raises(ACETimeoutError, match=(
                r"^ACE command 'get_temp' \(id=0\) timed out after 3\.0s$")):
            conn.get_temp()

        assert conn._timeout_timestamps == [103.0]
        assert conn._logger.messages == [("debug", "ACE TX: {'id': 0, 'method': 'get_temp'}")]


class TestACEConnectionGetFilamentInfo:
    def test_get_filament_info(self):
        conn = ace_p2_connection()
        ace_p2_answer(conn, conn._serial, {"code": 0, "result": {"sku": "HPL-1"}})

        assert conn.get_filament_info(2) == {"sku": "HPL-1"}
        assert ace_p2_payloads(conn) == [
            b'{"id":0,"method":"get_filament_info","params":{"index":2}}']
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'get_filament_info', "
                      "'params': {'index': 2}}")]

    def test_get_filament_info_times_out_after_3s(self):
        conn = ace_p2_connection()

        with pytest.raises(ACETimeoutError, match=(
                r"^ACE command 'get_filament_info' \(id=0\) timed out after 3\.0s$")):
            conn.get_filament_info(2)

        assert conn._timeout_timestamps == [103.0]
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'get_filament_info', 'params': {'index': 2}}")]


class TestACEConnectionGetMaterialInfo:
    def test_get_material_info(self):
        conn = ace_p2_connection()
        ace_p2_answer(conn, conn._serial,
                      {"code": 0, "result": {"index": 1, "material_name": "PETG"}})

        assert conn.get_material_info(1) == {"index": 1, "material_name": "PETG"}
        assert ace_p2_payloads(conn) == [
            b'{"id":0,"method":"get_material_info","params":{"index":1}}']
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'get_material_info', "
                      "'params': {'index': 1}}")]

    def test_get_material_info_times_out_after_3s(self):
        conn = ace_p2_connection()

        with pytest.raises(ACETimeoutError, match=(
                r"^ACE command 'get_material_info' \(id=0\) timed out after 3\.0s$")):
            conn.get_material_info(1)

        assert conn._timeout_timestamps == [103.0]
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'get_material_info', 'params': {'index': 1}}")]


class TestACEConnectionSetMaterialName:
    def test_set_material_name(self):
        conn = ace_p2_connection()
        ace_p2_answer(conn, conn._serial, {"code": 0, "result": {"stored": True}})

        assert conn.set_material_name(0, "PLA") == {"stored": True}
        assert ace_p2_payloads(conn) == [
            b'{"id":0,"method":"set_material_name","params":{"index":0,"name":"PLA"}}']
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'set_material_name', "
                      "'params': {'index': 0, 'name': 'PLA'}}")]

    def test_set_material_name_times_out_after_3s(self):
        conn = ace_p2_connection()

        with pytest.raises(ACETimeoutError, match=(
                r"^ACE command 'set_material_name' \(id=0\) timed out after 3\.0s$")):
            conn.set_material_name(0, "PLA")

        assert conn._timeout_timestamps == [103.0]
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'set_material_name', "
                      "'params': {'index': 0, 'name': 'PLA'}}")]


class TestACEConnectionGetSensorState:
    def test_get_sensor_state(self):
        conn = ace_p2_connection()
        ace_p2_answer(conn, conn._serial, {"code": 0, "result": {"sensor_bitmask": 5}})

        assert conn.get_sensor_state() == {"sensor_bitmask": 5}
        assert ace_p2_payloads(conn) == [b'{"id":0,"method":"get_sensor_state"}']
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'get_sensor_state'}")]

    def test_get_sensor_state_times_out_after_3s(self):
        conn = ace_p2_connection()

        with pytest.raises(ACETimeoutError, match=(
                r"^ACE command 'get_sensor_state' \(id=0\) timed out after 3\.0s$")):
            conn.get_sensor_state()

        assert conn._timeout_timestamps == [103.0]
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'get_sensor_state'}")]


class TestACEConnectionFeedFilament:
    def test_feed_filament(self):
        conn = ace_p2_connection()
        ace_p2_answer(conn, conn._serial, {"code": 0, "result": {"accepted": 1}})

        assert conn.feed_filament(0, 100.0, 50.0) == {"accepted": 1}
        assert ace_p2_payloads(conn) == [
            b'{"id":0,"method":"feed_filament","params":'
            b'{"index":0,"length":100.0,"speed":50.0}}']
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'feed_filament', "
                      "'params': {'index': 0, 'length': 100.0, 'speed': 50.0}}")]

    def test_feed_waits_the_move_time_plus_10s(self):
        conn = ace_p2_connection()

        # 100mm at 50mm/s is a 2s move, so the request waits 12s.
        with pytest.raises(ACETimeoutError, match=(
                r"^ACE command 'feed_filament' \(id=0\) timed out after 12\.0s$")):
            conn.feed_filament(0, 100.0, 50.0)

        assert conn._timeout_timestamps == [112.0]
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'feed_filament', "
                      "'params': {'index': 0, 'length': 100.0, 'speed': 50.0}}")]

    def test_feed_speed_below_one_counts_as_one(self):
        conn = ace_p2_connection()

        # 30mm at 0.5mm/s is costed at 1mm/s: 30s plus 10s, not 70s.
        with pytest.raises(ACETimeoutError, match=(
                r"^ACE command 'feed_filament' \(id=0\) timed out after 40\.0s$")):
            conn.feed_filament(1, 30.0, 0.5)

        assert conn._timeout_timestamps == [140.0]
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'feed_filament', "
                      "'params': {'index': 1, 'length': 30.0, 'speed': 0.5}}")]


class TestACEConnectionStopFeedFilament:
    def test_stop_feed_filament(self):
        conn = ace_p2_connection()

        assert conn.stop_feed_filament(0) is None
        assert ace_p2_payloads(conn) == [
            b'{"id":0,"method":"stop_feed_filament","params":{"index":0}}']
        # Sent without waiting: its reply goes to the status callback.
        assert list(conn._async_ids) == [0]
        assert conn._pending == {}
        assert conn._logger.messages == [
            ("debug", "ACE TX (async): {'id': 0, 'method': 'stop_feed_filament', "
                      "'params': {'index': 0}}")]


class TestACEConnectionUnwindFilament:
    def test_unwind_filament(self):
        conn = ace_p2_connection()
        ace_p2_answer(conn, conn._serial, {"code": 0, "result": {"accepted": 1}})

        assert conn.unwind_filament(0, 100.0, 50.0) == {"accepted": 1}
        assert ace_p2_payloads(conn) == [
            b'{"id":0,"method":"unwind_filament","params":'
            b'{"index":0,"length":100.0,"speed":50.0,"mode":"normal"}}']
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'unwind_filament', "
                      "'params': {'index': 0, 'length': 100.0, 'speed': 50.0, "
                      "'mode': 'normal'}}")]

    def test_unwind_mode_is_sent(self):
        conn = ace_p2_connection()
        ace_p2_answer(conn, conn._serial, {"code": 0, "result": {}})

        conn.unwind_filament(2, 40.0, 20.0, mode="fast")

        assert ace_p2_payloads(conn) == [
            b'{"id":0,"method":"unwind_filament","params":'
            b'{"index":2,"length":40.0,"speed":20.0,"mode":"fast"}}']
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'unwind_filament', 'params': "
                      "{'index': 2, 'length': 40.0, 'speed': 20.0, 'mode': 'fast'}}")]

    def test_unwind_waits_the_move_time_plus_10s(self):
        conn = ace_p2_connection()

        # 100mm at 25mm/s is a 4s move, so the request waits 14s.
        with pytest.raises(ACETimeoutError, match=(
                r"^ACE command 'unwind_filament' \(id=0\) timed out after 14\.0s$")):
            conn.unwind_filament(0, 100.0, 25.0)

        assert conn._timeout_timestamps == [114.0]
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'unwind_filament', 'params': "
                      "{'index': 0, 'length': 100.0, 'speed': 25.0, 'mode': 'normal'}}")]

    def test_unwind_speed_below_one_counts_as_one(self):
        conn = ace_p2_connection()

        # 20mm at 0.25mm/s is costed at 1mm/s: 20s plus 10s, not 90s.
        with pytest.raises(ACETimeoutError, match=(
                r"^ACE command 'unwind_filament' \(id=0\) timed out after 30\.0s$")):
            conn.unwind_filament(3, 20.0, 0.25)

        assert conn._timeout_timestamps == [130.0]
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'unwind_filament', 'params': "
                      "{'index': 3, 'length': 20.0, 'speed': 0.25, 'mode': 'normal'}}")]


class TestACEConnectionStopUnwindFilament:
    def test_stop_unwind_filament(self):
        conn = ace_p2_connection()

        assert conn.stop_unwind_filament(1) is None
        assert ace_p2_payloads(conn) == [
            b'{"id":0,"method":"stop_unwind_filament","params":{"index":1}}']
        assert list(conn._async_ids) == [0]
        assert conn._logger.messages == [
            ("debug", "ACE TX (async): {'id': 0, 'method': 'stop_unwind_filament', "
                      "'params': {'index': 1}}")]


class TestACEConnectionStartFeedAssist:
    def test_start_feed_assist(self):
        conn = ace_p2_connection()
        ace_p2_answer(conn, conn._serial, {"code": 0, "result": {"assist": 3}})

        assert conn.start_feed_assist(3) == {"assist": 3}
        assert ace_p2_payloads(conn) == [
            b'{"id":0,"method":"start_feed_assist","params":{"index":3}}']
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'start_feed_assist', "
                      "'params': {'index': 3}}")]

    def test_start_feed_assist_times_out_after_2s(self):
        conn = ace_p2_connection()

        with pytest.raises(ACETimeoutError, match=(
                r"^ACE command 'start_feed_assist' \(id=0\) timed out after 2\.0s$")):
            conn.start_feed_assist(3)

        assert conn._timeout_timestamps == [102.0]
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'start_feed_assist', 'params': {'index': 3}}")]


class TestACEConnectionStopFeedAssist:
    def test_stop_feed_assist(self):
        conn = ace_p2_connection()

        assert conn.stop_feed_assist(3) is None
        assert ace_p2_payloads(conn) == [
            b'{"id":0,"method":"stop_feed_assist","params":{"index":3}}']
        assert list(conn._async_ids) == [0]
        assert conn._pending == {}
        assert conn._logger.messages == [
            ("debug", "ACE TX (async): {'id': 0, 'method': 'stop_feed_assist', "
                      "'params': {'index': 3}}")]


class TestACEConnectionStopFeedAssistSync:
    def test_stop_feed_assist_sync(self):
        conn = ace_p2_connection()
        ace_p2_answer(conn, conn._serial, {"code": 0, "result": {"assist": None}})

        assert conn.stop_feed_assist_sync(3) == {"assist": None}
        # The same firmware method as the async stop, waited on.
        assert ace_p2_payloads(conn) == [
            b'{"id":0,"method":"stop_feed_assist","params":{"index":3}}']
        assert list(conn._async_ids) == []
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'stop_feed_assist', "
                      "'params': {'index': 3}}")]

    def test_stop_feed_assist_sync_times_out_after_2s(self):
        conn = ace_p2_connection()

        with pytest.raises(ACETimeoutError, match=(
                r"^ACE command 'stop_feed_assist' \(id=0\) timed out after 2\.0s$")):
            conn.stop_feed_assist_sync(3)

        assert conn._timeout_timestamps == [102.0]
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'stop_feed_assist', 'params': {'index': 3}}")]


class TestACEConnectionUpdateFeedingSpeed:
    def test_update_feeding_speed(self):
        conn = ace_p2_connection()

        assert conn.update_feeding_speed(0, 80.0) is None
        assert ace_p2_payloads(conn) == [
            b'{"id":0,"method":"update_feeding_speed","params":{"index":0,"speed":80.0}}']
        assert list(conn._async_ids) == [0]
        assert conn._logger.messages == [
            ("debug", "ACE TX (async): {'id': 0, 'method': 'update_feeding_speed', "
                      "'params': {'index': 0, 'speed': 80.0}}")]


class TestACEConnectionUpdateUnwindingSpeed:
    def test_update_unwinding_speed(self):
        conn = ace_p2_connection()

        assert conn.update_unwinding_speed(1, 60.0) is None
        # The firmware has one speed-update method; the slot knows its direction.
        assert ace_p2_payloads(conn) == [
            b'{"id":0,"method":"update_feeding_speed","params":{"index":1,"speed":60.0}}']
        assert list(conn._async_ids) == [0]
        assert conn._logger.messages == [
            ("debug", "ACE TX (async): {'id': 0, 'method': 'update_feeding_speed', "
                      "'params': {'index': 1, 'speed': 60.0}}")]


class TestACEConnectionStartDrying:
    def test_start_drying(self):
        conn = ace_p2_connection()
        ace_p2_answer(conn, conn._serial, {"code": 0, "result": {"drying": True}})

        assert conn.start_drying(50.0, 7000, 90.0) == {"drying": True}
        assert ace_p2_payloads(conn) == [
            b'{"id":0,"method":"drying","params":{"temp":50.0,"fan_speed":7000,'
            b'"duration":90.0}}']
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'drying', "
                      "'params': {'temp': 50.0, 'fan_speed': 7000, 'duration': 90.0}}")]


class TestACEConnectionStopDrying:
    def test_stop_drying(self):
        conn = ace_p2_connection()
        ace_p2_answer(conn, conn._serial, {"code": 0, "result": {"drying": False}})

        assert conn.stop_drying() == {"drying": False}
        assert ace_p2_payloads(conn) == [b'{"id":0,"method":"drying_stop"}']
        assert conn._logger.messages == [("debug", "ACE TX: {'id': 0, 'method': 'drying_stop'}")]


class TestACEConnectionEnableRfid:
    def test_enable_rfid(self):
        conn = ace_p2_connection()
        ace_p2_answer(conn, conn._serial, {"code": 0, "result": {"rfid": 1}})

        assert conn.enable_rfid() == {"rfid": 1}
        assert ace_p2_payloads(conn) == [b'{"id":0,"method":"enable_rfid"}']
        assert conn._logger.messages == [("debug", "ACE TX: {'id': 0, 'method': 'enable_rfid'}")]


class TestACEConnectionDisableRfid:
    def test_disable_rfid(self):
        conn = ace_p2_connection()
        ace_p2_answer(conn, conn._serial, {"code": 0, "result": {"rfid": 0}})

        assert conn.disable_rfid() == {"rfid": 0}
        assert ace_p2_payloads(conn) == [b'{"id":0,"method":"disable_rfid"}']
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'disable_rfid'}")]


class TestACEConnectionSetFilamentInfo:
    def test_set_filament_info(self):
        conn = ace_p2_connection()
        ace_p2_answer(conn, conn._serial, {"code": 0, "result": {}})

        # A colour tuple goes out as a list.
        assert conn.set_filament_info(0, "PLA", (1, 2, 3)) == {}
        assert ace_p2_payloads(conn) == [
            b'{"id":0,"method":"set_filament_info","params":'
            b'{"index":0,"type":"PLA","color":[1,2,3]}}']
        assert conn._logger.messages == [
            ("debug", "ACE TX: {'id': 0, 'method': 'set_filament_info', "
                      "'params': {'index': 0, 'type': 'PLA', 'color': [1, 2, 3]}}")]
