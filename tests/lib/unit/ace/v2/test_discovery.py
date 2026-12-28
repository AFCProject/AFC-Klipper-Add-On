"""Unit tests for lib/src/afc_lib/unit/ace/v2/discovery.py."""
from __future__ import annotations

import sys
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest

from afc_lib.unit.ace.v2 import (
    probe_ace2_uid, resolve_ace2_port, _ace2_extract_uid, _ace2_scan_candidates,
    _ace2_topology_key,
)
import afc_lib.unit.ace.v2.discovery as afc_v2_discovery_module
from tests.ace_helpers import Ace2Wire, AceLogger, FakeSerial, reset_ace_globals


class TestAce2ScanCandidates:
    def test_resolves_real_paths_in_sorted_glob_order(self, monkeypatch):
        # glob order is deliberately not sorted, to prove the sorted() wrapper
        # (not glob's own order) decides the result order.
        monkeypatch.setattr(afc_v2_discovery_module.glob, "glob",
                            lambda pattern: ["/dev/by-id/2", "/dev/by-id/1"])
        monkeypatch.setattr(afc_v2_discovery_module.os.path, "realpath",
                            lambda p: p.replace("by-id", "real"))

        assert _ace2_scan_candidates() == ["/dev/real/1", "/dev/real/2"]

    def test_realpath_failure_falls_back_to_raw_path(self, monkeypatch):
        monkeypatch.setattr(afc_v2_discovery_module.glob, "glob", lambda pattern: ["/dev/by-id/0"])

        def boom(path: str) -> str:
            """
            :param path: the candidate path
            :return str: never; always raises
            """
            error_str = "no such path"
            raise OSError(error_str)

        monkeypatch.setattr(afc_v2_discovery_module.os.path, "realpath", boom)

        assert _ace2_scan_candidates() == ["/dev/by-id/0"]

    def test_no_devices_returns_empty_list(self, monkeypatch):
        monkeypatch.setattr(afc_v2_discovery_module.glob, "glob", lambda pattern: [])

        assert _ace2_scan_candidates() == []


class TestAce2TopologyKey:
    def test_matching_bypath_zero_pads_digit_runs(self, monkeypatch):
        monkeypatch.setattr(
            afc_v2_discovery_module.glob, "glob",
            lambda pattern: ["/dev/serial/by-path/a1b22c333"])
        monkeypatch.setattr(afc_v2_discovery_module.os.path, "realpath",
                            lambda p: "/dev/ttyACM5")

        # "1", "22" and "333" each zero-pad out to 6 digits.
        assert _ace2_topology_key("/dev/ttyACM5") == "a000001b000022c000333"

    def test_no_match_falls_back_to_zero_padded_real_tty(self, monkeypatch):
        monkeypatch.setattr(
            afc_v2_discovery_module.glob, "glob",
            lambda pattern: ["/dev/serial/by-path/other"])
        monkeypatch.setattr(afc_v2_discovery_module.os.path, "realpath", lambda p: "/dev/ttyACM9")

        # No by-path entry resolves to the real tty, so bypath stays empty and
        # the ternary falls back to the (zero-padded) real_tty argument.
        assert _ace2_topology_key("/dev/ttyACM7") == "/dev/ttyACM000007"

    def test_glob_exception_falls_back_to_zero_padded_real_tty(self, monkeypatch):
        def boom(pattern: str) -> List[str]:
            """
            :param pattern: the glob pattern
            :return list: never; always raises
            """
            error_str = "no /dev/serial/by-path"
            raise OSError(error_str)

        monkeypatch.setattr(afc_v2_discovery_module.glob, "glob", boom)

        assert _ace2_topology_key("/dev/ttyACM7") == "/dev/ttyACM000007"

    def test_realpath_exception_on_one_entry_is_suppressed(self, monkeypatch):
        # The first by-path entry's realpath blows up; contextlib.suppress
        # swallows it and the loop still finds the second, matching entry.
        monkeypatch.setattr(
            afc_v2_discovery_module.glob, "glob",
            lambda pattern: ["/dev/serial/by-path/bad", "/dev/serial/by-path/a1b22c333"])

        def realpath(path: str) -> str:
            """
            :param path: the by-path entry
            :return str: the resolved tty, or raises for the first entry
            """
            if path.endswith("bad"):
                error_str = "unreadable symlink"
                raise OSError(error_str)
            return "/dev/ttyACM5"

        monkeypatch.setattr(afc_v2_discovery_module.os.path, "realpath", realpath)

        assert _ace2_topology_key("/dev/ttyACM5") == "a000001b000022c000333"


class TestAce2ExtractUid:
    UID = (2403054933, 129011976, 892745291)

    @classmethod
    def _discover_reply(cls, uid: Tuple[int, int, int] = UID) -> bytes:
        """
        :param uid: the unit's STM32 UID words
        :return bytes: the discover_device response frame carrying it
        """
        return Ace2Wire.reply(0, 0, Ace2Wire.message((1, uid[0]), (2, uid[1]), (3, uid[2])))

    def test_extract_uid_whole_frame(self):
        assert _ace2_extract_uid(bytearray(self._discover_reply())) == self.UID

    def test_extract_uid_tolerates_garbage_prefix(self):
        buf = bytearray(b"\x00\x11" + self._discover_reply((1, 2, 3)))

        assert _ace2_extract_uid(buf) == (1, 2, 3)

    def test_extract_uid_truncated_none(self):
        # No preamble yet, then a header cut short.
        assert _ace2_extract_uid(bytearray(b"\x00\x01")) is None
        assert _ace2_extract_uid(bytearray(self._discover_reply()[:6])) is None

    def test_extract_uid_incomplete_frame_none(self):
        # Header complete, end marker not yet arrived.
        assert _ace2_extract_uid(bytearray(self._discover_reply()[:-1])) is None

    def test_extract_uid_ignores_request_frame(self):
        frame = Ace2Wire.frame(0, 0, Ace2Wire.message((1, 9), (2, 9), (3, 9)))

        assert _ace2_extract_uid(bytearray(frame)) is None

    def test_extract_uid_ignores_other_opcode_reply(self):
        # A get_info reply is a response, but not the discover answer.
        frame = Ace2Wire.reply(0, 7, Ace2Wire.message((1, 9), (2, 9), (3, 9)))

        assert _ace2_extract_uid(bytearray(frame)) is None

    def test_extract_uid_missing_words_read_zero(self):
        frame = Ace2Wire.reply(0, 0, Ace2Wire.message((1, 5)))

        assert _ace2_extract_uid(bytearray(frame)) == (5, 0, 0)

    def test_extract_uid_unreadable_word_none(self):
        # A first word that is not a number cannot be a UID.
        frame = Ace2Wire.reply(0, 0, Ace2Wire.message((1, b"ab")))

        assert _ace2_extract_uid(bytearray(frame)) is None

    def test_extract_uid_field1_none_returns_none(self, monkeypatch):
        # _fval's own default (0) keeps field 1 from ever decoding to None in
        # practice; this proves the defensive "u1 is None" guard still returns
        # None on its own if that ever changed.
        monkeypatch.setattr(
            afc_v2_discovery_module, "_fval",
            lambda fields, num, default=0: None if num == 1 else default)

        assert _ace2_extract_uid(bytearray(self._discover_reply())) is None


class TestProbeAce2Uid:
    class FakeSerialModule:
        """pyserial module stand-in for sys.modules['serial']: Serial(...)
        returns the given port, or raises open_error instead."""

        def __init__(self, serial: Optional[FakeSerial] = None,
                    open_error: Optional[BaseException] = None) -> None:
            """
            :param serial: the port object Serial() returns
            :param open_error: raised by Serial() instead, when set
            """
            self.serial = serial if serial is not None else FakeSerial()
            self.open_error = open_error
            self.opened: List[Tuple[str, int]] = []

        def Serial(self, port: str, baudrate: int, timeout: float,
                  write_timeout: float) -> FakeSerial:
            """
            :param port: tty path
            :param baudrate: baud rate
            :param timeout: read timeout
            :param write_timeout: write timeout
            :return FakeSerial: the opened port
            """
            self.opened.append((port, baudrate))
            if self.open_error is not None:
                raise self.open_error
            return self.serial

    class ChunkedSerial(FakeSerial):
        """A FakeSerial whose read() hands out one scripted chunk per call."""

        def __init__(self, chunks: List[bytes]) -> None:
            """
            :param chunks: bytes returned by successive read() calls
            """
            super().__init__()
            self._chunks = list(chunks)

        def read(self, size: int = 1) -> bytes:
            """
            :param size: unused; scripted chunks ignore it
            :return bytes: the next scripted chunk, b"" once exhausted
            """
            return self._chunks.pop(0) if self._chunks else b""

    class PreloadedSerial(FakeSerial):
        """A FakeSerial whose reset_input_buffer() leaves a pre-loaded .rx
        alone, as a real port's would if the reply already arrived."""

        def reset_input_buffer(self) -> None:
            """No-op: keeps .rx intact instead of clearing it."""

    class FlakySerial(FakeSerial):
        """A FakeSerial whose reset_input_buffer() and close() both raise."""

        def reset_input_buffer(self) -> None:
            """Never succeeds."""
            error_str = "reset failed"
            raise OSError(error_str)

        def close(self) -> None:
            """Never succeeds."""
            error_str = "close failed"
            raise OSError(error_str)

    class Clock:
        """Stands in for the module's time: time() reads .now, sleep() moves it."""

        def __init__(self, start: float = 1000.0) -> None:
            """
            :param start: initial clock value
            """
            self.now = start
            self.sleeps: List[float] = []

        def time(self) -> float:
            """
            :return float: the clock
            """
            return self.now

        def sleep(self, seconds: float) -> None:
            """
            :param seconds: how far to move the clock
            """
            self.sleeps.append(seconds)
            self.now += seconds

    @staticmethod
    def _discover_reply(uid: Tuple[int, int, int] = (11, 22, 33)) -> bytes:
        """
        :param uid: the unit's STM32 UID words
        :return bytes: the discover_device response frame carrying it
        """
        return Ace2Wire.reply(0, Ace2Wire.DISCOVER_DEVICE,
                              Ace2Wire.message((1, uid[0]), (2, uid[1]), (3, uid[2])))

    def test_pyserial_not_installed_returns_none(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "serial", None)

        assert probe_ace2_uid("/dev/ttyACM0", 230400) is None

    def test_open_failure_returns_none(self, monkeypatch):
        module = self.FakeSerialModule(open_error=OSError("port busy"))
        monkeypatch.setitem(sys.modules, "serial", module)

        assert probe_ace2_uid("/dev/ttyACM0", 230400) is None

        # Serial() was reached, and raised, before any ser.close() could run.
        assert module.opened == [("/dev/ttyACM0", 230400)]

    def test_success_on_first_chunk_writes_discover_and_closes(self, monkeypatch):
        # PreloadedSerial: probe_ace2_uid resets the input buffer right after
        # opening, which would wipe a plain FakeSerial's pre-loaded .rx.
        serial = self.PreloadedSerial()
        serial.rx += self._discover_reply()
        module = self.FakeSerialModule(serial=serial)
        monkeypatch.setitem(sys.modules, "serial", module)

        assert probe_ace2_uid("/dev/ttyACM0", 230400) == (11, 22, 33)

        assert serial.frames == [Ace2Wire.frame(0, Ace2Wire.DISCOVER_DEVICE)]
        assert serial.closed is True

    def test_partial_frame_then_completion_returns_uid(self, monkeypatch):
        reply = self._discover_reply((5, 6, 7))
        serial = self.ChunkedSerial([reply[:6], reply[6:]])
        module = self.FakeSerialModule(serial=serial)
        monkeypatch.setitem(sys.modules, "serial", module)

        assert probe_ace2_uid("/dev/ttyACM0", 230400) == (5, 6, 7)

    def test_no_data_times_out_and_returns_none(self, monkeypatch):
        clock = self.Clock()
        monkeypatch.setattr(afc_v2_discovery_module, "time", clock)
        serial = FakeSerial()
        module = self.FakeSerialModule(serial=serial)
        monkeypatch.setitem(sys.modules, "serial", module)

        assert probe_ace2_uid("/dev/ttyACM0", 230400, timeout=0.05) is None

        # Three empty reads sleep 0.02s each before the clock passes deadline.
        assert clock.sleeps == [0.02, 0.02, 0.02]
        assert serial.closed is True

    def test_reset_and_close_exceptions_are_suppressed(self, monkeypatch):
        serial = self.FlakySerial()
        serial.rx += self._discover_reply((9, 8, 7))
        module = self.FakeSerialModule(serial=serial)
        monkeypatch.setitem(sys.modules, "serial", module)

        assert probe_ace2_uid("/dev/ttyACM0", 230400) == (9, 8, 7)


class TestResolveAce2Port:
    class Clock:
        """Stands in for the module's time: time() reads .now, sleep() moves it."""

        def __init__(self) -> None:
            """Start at 1000s with no sleeps."""
            self.now = 1000.0
            self.sleeps: List[float] = []

        def time(self) -> float:
            """
            :return float: the clock
            """
            return self.now

        def sleep(self, seconds: float) -> None:
            """
            :param seconds: how far to move the clock
            """
            self.sleeps.append(seconds)
            self.now += seconds

    class Bus:
        """The CH34x devices on USB: which ports exist when, and their UIDs."""

        def __init__(self, clock: "TestResolveAce2Port.Clock",
                     uid_by_port: Dict[str, Optional[Tuple[int, int, int]]],
                     topology: Optional[Dict[str, str]] = None,
                     appear_at: Optional[Dict[str, float]] = None) -> None:
            """
            :param clock: the patched clock
            :param uid_by_port: each port's discover UID, None for a non-ACE 2 device
            :param topology: each port's USB-topology sort key, the port name if absent
            :param appear_at: clock time a port enumerates at, present from the start if absent
            """
            self.clock = clock
            self.uid_by_port = uid_by_port
            self.topology = topology or {}
            self.appear_at = appear_at or {}
            self.probes: List[Tuple[str, int]] = []

        def scan(self) -> List[str]:
            """
            :return list: the ports enumerated now
            """
            return [port for port in self.uid_by_port
                    if self.appear_at.get(port, 0.0) <= self.clock.now]

        def probe(self, port: str, baud: int,
                  timeout: float = 1.5) -> Optional[Tuple[int, int, int]]:
            """
            :param port: port probed
            :param baud: baud rate
            :param timeout: probe timeout
            :return Optional[tuple]: the port's UID
            """
            self.probes.append((port, baud))
            return self.uid_by_port[port]

        def key(self, port: str) -> str:
            """
            :param port: port path
            :return str: its topology sort key
            """
            return self.topology.get(port, port)

    @pytest.fixture(autouse=True)
    def _isolated(self) -> Iterator[None]:
        """
        Start and end each test with no port claimed by another unit.

        :return Iterator[None]: the test's run
        """
        reset_ace_globals()
        yield
        reset_ace_globals()

    def _bus(self, monkeypatch: pytest.MonkeyPatch,
             uid_by_port: Dict[str, Optional[Tuple[int, int, int]]],
             **kwargs: Any) -> "TestResolveAce2Port.Bus":
        """
        Patch the CH34x scan, the discover probe, the topology key and the clock.

        :param monkeypatch: pytest's monkeypatch
        :param uid_by_port: each port's UID, None for a device that is not an ACE 2
        :param kwargs: Bus keywords (topology, appear_at)
        :return Bus: the bus, recording each probe
        """
        bus = self.Bus(self.Clock(), uid_by_port, **kwargs)
        monkeypatch.setattr(afc_v2_discovery_module, "_ace2_scan_candidates", bus.scan)
        monkeypatch.setattr(afc_v2_discovery_module, "probe_ace2_uid", bus.probe)
        monkeypatch.setattr(afc_v2_discovery_module, "_ace2_topology_key", bus.key)
        monkeypatch.setattr(afc_v2_discovery_module, "time", bus.clock)
        return bus

    def test_resolve_by_topology_cable_order(self, monkeypatch):
        bus = self._bus(monkeypatch, {"/dev/ttyACM9": (11, 0, 0), "/dev/ttyACM2": (22, 0, 0)},
                        topology={"/dev/ttyACM2": "usb-0:2.2", "/dev/ttyACM9": "usb-0:2.4"})

        # ace_index counts in cable (topology) order, not by tty number.
        assert resolve_ace2_port(1, 230400, settle=0.0) == "/dev/ttyACM2"
        assert resolve_ace2_port(2, 230400, settle=0.0) == "/dev/ttyACM9"
        assert resolve_ace2_port(3, 230400, settle=0.0) is None
        assert resolve_ace2_port(0, 230400, settle=0.0) is None
        # Each call probes each unit once and waits out the 0.5s minimum window.
        assert bus.probes == [("/dev/ttyACM9", 230400), ("/dev/ttyACM2", 230400)] * 4
        assert bus.clock.sleeps == [0.5] * 4

    def test_resolve_by_ace_uid_pin(self, monkeypatch):
        bus = self._bus(monkeypatch, {"/dev/ttyACM2": (11, 0, 0), "/dev/ttyACM9": (22, 33, 44)})

        # The pinned UID binds as soon as it answers, whatever its order.
        assert resolve_ace2_port(1, 230400, ace_uid=(22, 33, 44), settle=0.0) == "/dev/ttyACM9"
        assert bus.clock.sleeps == []
        assert resolve_ace2_port(1, 230400, ace_uid=(1, 2, 3), settle=0.0) is None
        assert bus.clock.sleeps == [0.5]

    def test_resolve_skips_claimed_but_keeps_its_topology_slot(self, monkeypatch):
        bus = self._bus(monkeypatch, {"/dev/ttyACM2": (11, 0, 0), "/dev/ttyACM9": (22, 0, 0)},
                        topology={"/dev/ttyACM2": "a", "/dev/ttyACM9": "b"})
        afc_v2_discovery_module._ACE_CLAIMED_PORTS.add("/dev/ttyACM2")

        # The claimed port is never re-probed, but it still holds position 1
        # by topology, so the free unit stays at its real index 2, not
        # reassigned to index 1 just because the other unit is unavailable.
        assert resolve_ace2_port(2, 230400, settle=0.0) == "/dev/ttyACM9"
        assert bus.probes == [("/dev/ttyACM9", 230400)]

    def test_resolve_to_a_claimed_slot_returns_none(self, monkeypatch):
        """Asking for the index that maps to an already-claimed port must not
        hand back a port another unit's connection already has open."""
        bus = self._bus(monkeypatch, {"/dev/ttyACM2": (11, 0, 0), "/dev/ttyACM9": (22, 0, 0)},
                        topology={"/dev/ttyACM2": "a", "/dev/ttyACM9": "b"})
        afc_v2_discovery_module._ACE_CLAIMED_PORTS.add("/dev/ttyACM2")

        assert resolve_ace2_port(1, 230400, settle=0.0) is None
        assert bus.probes == [("/dev/ttyACM9", 230400)]

    def test_resolve_ignores_non_ace2(self, monkeypatch):
        bus = self._bus(monkeypatch, {"/dev/ttyACM0": None, "/dev/ttyACM3": (7, 0, 0)},
                        topology={"/dev/ttyACM3": "a"})

        assert resolve_ace2_port(1, 230400, settle=0.0) == "/dev/ttyACM3"
        # A port that did not answer is probed again on the next pass.
        assert bus.probes == [("/dev/ttyACM0", 230400), ("/dev/ttyACM3", 230400),
                              ("/dev/ttyACM0", 230400)]

    def test_no_unit_found_returns_none(self, monkeypatch):
        self._bus(monkeypatch, {"/dev/ttyACM0": None})

        assert resolve_ace2_port(1, 230400, settle=0.0) is None

    def test_settle_window_rescans_for_late_units(self, monkeypatch):
        # The second unit enumerates 2s in, as after a watchdog reset.
        bus = self._bus(monkeypatch, {"/dev/ttyACM0": (1, 0, 0), "/dev/ttyACM1": (2, 0, 0)},
                        appear_at={"/dev/ttyACM1": 1002.0})

        assert resolve_ace2_port(2, 115200, settle=6.0) == "/dev/ttyACM1"
        # Passes every 0.5s until the window ends at 1006s; each unit probed once.
        assert bus.clock.sleeps == [0.5] * 12
        assert bus.probes == [("/dev/ttyACM0", 115200), ("/dev/ttyACM1", 115200)]

    def test_logs_each_discovered_unit(self, monkeypatch):
        self._bus(monkeypatch, {"/dev/ttyACM2": (11, 0, 0), "/dev/ttyACM0": None,
                                "/dev/ttyACM9": (22, 33, 44)})
        logger = AceLogger()

        assert resolve_ace2_port(1, 230400, settle=0.0, logger=logger) == "/dev/ttyACM2"
        assert logger.messages == [
            ("info", "ACE2 autodetect: /dev/ttyACM2 -> uid (11, 0, 0)"),
            ("info", "ACE2 autodetect: /dev/ttyACM9 -> uid (22, 33, 44)")]
