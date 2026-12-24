"""Unit tests for lib/src/afc_lib/unit/ace/v1/discovery.py."""

from __future__ import annotations

import json
import struct
import sys
import types
from typing import Any, Dict, Iterator, List, Optional

import pytest

from afc_lib.unit.ace.v1 import (
    crc16_ccitt_reflected, resolve_ace_port_by_index, _ace_extract_get_info_id,
)
import afc_lib.unit.ace.v1.discovery as afc_discovery_module
from tests.ace_helpers import AceLogger, FakeSerial, reset_ace_globals


class TestAceExtractGetInfoId:
    @staticmethod
    def _frame(payload: bytes) -> bytes:
        """
        :param payload: JSON bytes
        :return bytes: the payload framed as the unit sends it
        """
        return (b"\xff\xaa" + struct.pack("<H", len(payload)) + payload
                + struct.pack("<H", crc16_ccitt_reflected(payload)) + b"\xfe")

    def _get_info_frame(self, unit_id: int) -> bytes:
        """
        :param unit_id: id the unit reports
        :return bytes: a real unit's framed get_info reply
        """
        return self._frame(json.dumps(
            {"id": 0, "code": 0, "result": {"id": unit_id, "slots": 4,
                                             "model": "Anycubic Color Engine Pro",
                                             "firmware": "V1.3.856"},
             "msg": "success"}).encode("utf-8"))

    @pytest.mark.parametrize("unit_id", [1, 2, 3, 4])
    def test_extract_id_whole_frame(self, unit_id):
        assert _ace_extract_get_info_id(self._get_info_frame(unit_id)) == unit_id

    def test_extract_id_tolerates_garbage_prefix(self):
        # A partial previous frame or noise ahead of the real header.
        assert _ace_extract_get_info_id(b"\x00\x11ff" + self._get_info_frame(2)) == 2

    def test_extract_id_without_header_returns_none(self):
        assert _ace_extract_get_info_id(b"\x00\x11ff") is None

    def test_extract_id_header_without_length_returns_none(self):
        assert _ace_extract_get_info_id(b"\xff\xaa\x10") is None

    def test_extract_id_truncated_returns_none(self):
        assert _ace_extract_get_info_id(self._get_info_frame(1)[:9]) is None

    def test_extract_id_no_result_returns_none(self):
        assert _ace_extract_get_info_id(self._frame(b"{}")) is None

    def test_extract_id_bad_json_returns_none(self):
        assert _ace_extract_get_info_id(self._frame(b"not json")) is None


class TestAceScanCandidates:
    def test_returns_sorted_realpaths(self, monkeypatch):
        monkeypatch.setattr(afc_discovery_module.glob, "glob", lambda pattern: ["/dev/b", "/dev/a"])
        monkeypatch.setattr(afc_discovery_module.os.path, "realpath", lambda p: p.upper())

        assert afc_discovery_module._ace_scan_candidates() == ["/DEV/A", "/DEV/B"]

    def test_realpath_failure_falls_back_to_the_raw_path(self, monkeypatch):
        monkeypatch.setattr(afc_discovery_module.glob, "glob", lambda pattern: ["/dev/a"])

        def raise_realpath(p: str) -> str:
            """A path the OS can't resolve (e.g. a dangling symlink)."""
            error_str = "boom"
            raise OSError(error_str)
        monkeypatch.setattr(afc_discovery_module.os.path, "realpath", raise_realpath)

        assert afc_discovery_module._ace_scan_candidates() == ["/dev/a"]


class TestProbeAceGetInfoId:
    @staticmethod
    def _frame(obj: Dict[str, Any]) -> bytes:
        """
        :param obj: the JSON-decodable reply body
        :return bytes: the reply framed as a real unit sends it
        """
        payload = json.dumps(obj, separators=(',', ':')).encode('utf-8')
        crc = crc16_ccitt_reflected(payload)
        return (b"\xff\xaa" + struct.pack('<H', len(payload)) + payload
                + struct.pack('<H', crc) + b"\xfe")

    @staticmethod
    def _serial_module(fake_port: FakeSerial) -> Any:
        """
        :param fake_port: the FakeSerial Serial() should hand back
        :return Any: a sys.modules["serial"] stand-in
        """
        module = types.SimpleNamespace()
        module.Serial = (lambda port="", baudrate=0, timeout=0.0, write_timeout=0.0,
                         _fake=fake_port: _fake)
        return module

    def test_import_error_returns_none(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "serial", None)

        assert afc_discovery_module.probe_ace_get_info_id("/dev/ttyACM0") is None

    def test_open_failure_returns_none(self, monkeypatch):
        module = types.SimpleNamespace()

        def raise_open(port: str, baudrate: int, timeout: float,
                       write_timeout: float) -> FakeSerial:
            """The OS refuses to open the device."""
            error_str = "busy"
            raise OSError(error_str)
        module.Serial = raise_open
        monkeypatch.setitem(sys.modules, "serial", module)

        assert afc_discovery_module.probe_ace_get_info_id("/dev/ttyACM0") is None

    def test_returns_the_reported_id(self, monkeypatch):
        port = FakeSerial()
        port.on_write = lambda frame: port.rx.extend(self._frame({"result": {"id": 3}}))
        monkeypatch.setitem(sys.modules, "serial", self._serial_module(port))

        assert afc_discovery_module.probe_ace_get_info_id("/dev/ttyACM0", timeout=1.0) == 3
        assert port.closed is True

    def test_reply_arriving_after_an_empty_read_still_resolves(self, monkeypatch):
        port = FakeSerial()
        frame = self._frame({"result": {"id": 5}})
        real_read = port.read
        state = {"n": 0}

        def flaky_read(size: int = 1) -> bytes:
            """The first poll finds nothing; the reply lands on the second."""
            state["n"] += 1
            if state["n"] == 1:
                return b""
            if state["n"] == 2:
                port.rx.extend(frame)
            return real_read(size)
        port.read = flaky_read
        monkeypatch.setitem(sys.modules, "serial", self._serial_module(port))

        assert afc_discovery_module.probe_ace_get_info_id("/dev/ttyACM0", timeout=1.0) == 5

    def test_reply_split_across_two_chunks_still_resolves(self, monkeypatch):
        port = FakeSerial()
        frame = self._frame({"result": {"id": 7}})
        split = len(frame) // 2
        chunks = [frame[:split], frame[split:]]

        def chunked_read(size: int = 1) -> bytes:
            """The frame arrives in two pieces, neither alone parseable."""
            return chunks.pop(0) if chunks else b""
        port.read = chunked_read
        monkeypatch.setitem(sys.modules, "serial", self._serial_module(port))

        assert afc_discovery_module.probe_ace_get_info_id("/dev/ttyACM0", timeout=1.0) == 7

    def test_timeout_with_no_reply_returns_none(self, monkeypatch):
        port = FakeSerial()
        monkeypatch.setitem(sys.modules, "serial", self._serial_module(port))

        assert afc_discovery_module.probe_ace_get_info_id("/dev/ttyACM0", timeout=0.05) is None
        assert port.closed is True


class TestResolveAcePortByIndex:
    class _Clock:
        """time stand-in: sleep moves the clock instead of waiting."""

        def __init__(self) -> None:
            """
            Start at 1000s.
            """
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

    @pytest.fixture(autouse=True)
    def _isolate(self) -> Iterator[None]:
        """Clear the claimed-port set around each test."""
        reset_ace_globals()
        yield
        reset_ace_globals()

    def _bus(self, monkeypatch: pytest.MonkeyPatch,
             id_by_port: Dict[str, Optional[int]]) -> List[str]:
        """
        Fake the Anycubic devices present, each reporting its id.

        :param monkeypatch: pytest monkeypatch
        :param id_by_port: tty path to the id it reports (None: not an ACE)
        :return list: the ports probed, in order
        """
        probed: List[str] = []

        def probe(port: str, baud: int = 115200, timeout: float = 1.5) -> Optional[int]:
            """Record the probe and answer with the port's id."""
            probed.append(port)
            return id_by_port.get(port)
        monkeypatch.setattr(afc_discovery_module, "_ace_scan_candidates", lambda: list(id_by_port))
        monkeypatch.setattr(afc_discovery_module, "probe_ace_get_info_id", probe)
        monkeypatch.setattr(afc_discovery_module, "time", self._Clock())
        return probed

    def test_resolve_binds_by_reported_id(self, monkeypatch):
        self._bus(monkeypatch, {"/dev/ttyACM5": 1, "/dev/ttyACM2": 2, "/dev/ttyACM9": 3})

        # Each index binds to the device reporting that id, not the nth tty by name.
        assert resolve_ace_port_by_index(2, settle=0.0) == "/dev/ttyACM2"
        assert resolve_ace_port_by_index(1, settle=0.0) == "/dev/ttyACM5"
        assert resolve_ace_port_by_index(3, settle=0.0) == "/dev/ttyACM9"

    def test_logs_each_answering_port(self, monkeypatch):
        self._bus(monkeypatch, {"/dev/ttyACM0": None, "/dev/ttyACM5": 1, "/dev/ttyACM2": 2})
        logger = AceLogger()

        assert resolve_ace_port_by_index(2, settle=0.0, logger=logger) == "/dev/ttyACM2"
        # A port that does not answer is not logged.
        assert logger.messages == [("info", "ACE autodetect: /dev/ttyACM5 reports id 1"),
                                   ("info", "ACE autodetect: /dev/ttyACM2 reports id 2")]

    def test_resolve_missing_index_returns_none(self, monkeypatch):
        probed = self._bus(monkeypatch, {"/dev/ttyACM5": 1})

        assert resolve_ace_port_by_index(2, settle=0.0) is None
        # The 0.5s minimum settle window allows one rescan.
        assert probed == ["/dev/ttyACM5", "/dev/ttyACM5"]
        assert afc_discovery_module.time.sleeps == [0.5]

    def test_resolve_skips_claimed_ports(self, monkeypatch):
        # ttyACM5 reports id 1 but another live unit holds it: never probed.
        probed = self._bus(monkeypatch, {"/dev/ttyACM5": 1, "/dev/ttyACM7": 1})
        afc_discovery_module._ACE_CLAIMED_PORTS.add("/dev/ttyACM5")

        assert resolve_ace_port_by_index(1, settle=0.0) == "/dev/ttyACM7"
        assert probed == ["/dev/ttyACM7"]

    def test_resolve_ignores_non_ace_devices(self, monkeypatch):
        # A device that does not answer get_info (probe None) is skipped.
        self._bus(monkeypatch, {"/dev/ttyACM0": None, "/dev/ttyACM3": 1})

        assert resolve_ace_port_by_index(1, settle=0.0) == "/dev/ttyACM3"
