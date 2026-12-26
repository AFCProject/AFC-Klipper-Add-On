"""
Unit tests for extras/AFC_BMCU.py

Covers the BMCU-Klipper protocol codec (COBS, CRC, packet framing, the payload parsers
and packers), the BMCUConnection serial link (handshake, request matching, heartbeat,
reconnect, operations) and the afcBMCU unit (connect lifecycle, lane sync, load,
unload, eject, calibration, status and gcode commands).

The BMCU firmware is the scripted BmcuWire stand-in from tests/bmcu_helpers.py, not
hardware: these tests prove the driver speaks the protocol as the BMCU-Klipper sources
define it, not that a physical unit behaves that way.
"""

from __future__ import annotations

import configparser
import importlib.util
import json
import os
import re
import struct
import sys
import types
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

import extras.AFC_BMCU as bmcu_module
import tests.conftest as conftest_module
from extras.AFC_BMCU import (
    afcBMCU, _bmcu_logo, _bmcu_logo_error, BMCUConnection, BMCUError, BMCUStoppedError,
    BMCUTimeoutError, CalibrationRun, cobs_decode, cobs_encode, crc32, decode_packet,
    encode_packet, GATE_POLL_S, HOST_MOTION_SETTLE_S, load_config_prefix, merger_bump,
    merger_step, MOTION_BEFORE_ON_USE, MOTION_BEFORE_PULL_BACK, MOTION_IDLE, MOTION_ON_USE,
    MOTION_PULL_BACK, MOTION_STOP_ON_USE, MotionGateWatch, MSG_ABORT_OP, MSG_ACK,
    MSG_CAL_AUTO_START,
    MSG_CALIBRATION, MSG_CAPS, MSG_CHANNEL_RETRACT, MSG_CONFIG_VAL, MSG_ERROR,
    MSG_FEED_DISTANCE, MSG_FEED_TO_CONTACT, MSG_GET_OP_RESULT, MSG_GET_SNAPSHOT,
    MSG_GET_STATUS, MSG_HELLO, MSG_HELLO_ACK, MSG_JAM, MSG_MARK_LOADED, MSG_MARK_UNLOADED,
    MSG_MOTION_DONE, MSG_NVM_DATA, MSG_OP_RESULT, MSG_PING, MSG_PONG, MSG_RESET_ERROR,
    MSG_RUNTIME_SYNC, MSG_SESSION_CONFIRM, MSG_SET_MOTION, MSG_SET_SLOT_INFO, MSG_SLOT_INFO,
    MSG_SNAPSHOT, MSG_STATE_CHANGED, MSG_STATUS, MSG_STOP_ALL, OP_BUFFER_CALIBRATION,
    OP_CHANNEL_RETRACT, OP_FEED_DISTANCE, OP_FEED_TO_CONTACT, OP_STATE_ABORTED, OP_STATE_DONE,
    OP_STATE_FAILED, OP_STATE_IDLE, OP_STATE_RUNNING, pack_feed, pack_runtime_sync, pack_slot,
    parse_ack, parse_calibration, parse_error, parse_hello, parse_op_result, parse_rgb,
    parse_slot, parse_snapshot, parse_status, _PendingRequest, HELD_BUFFER_PCT,
    PREP_PULL_MIN_MM, ROUTE_EMPTY, ROUTE_LOADED, ROUTE_UNCERTAIN, StreamDecoder,
)
from extras.AFC_hub import afc_hub
from extras.AFC_lane import AFCLane, AFCLaneState
from extras.AFC_unit import afcUnit
from tests.bmcu_helpers import (
    ack_payload, BmcuCompletion, BmcuLogger, BmcuReactor, BmcuWire, calibration_payload,
    connection_of, default_runtime_payload, error_payload, FakeBuffer, FakeExtruder, FakeGcmd,
    FakeHub, FakeLane, FakeSerial, FakeSerialModule, frame, GCMD, hello_payload, install_serial,
    make_connection, make_unit, op_result_payload, push_status, Recorder, SESSION,
    snapshot_payload, status_payload, stop_at, StopScript, UID, UnitRig, UNSET,
)
from tests.conftest import MockAFC, MockConfig, MockPrinter


@pytest.fixture(autouse=True)
def _isolated_var_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """
    Point every MockAFC's VarFile into the test's own directory, so the unit's default
    state file (next to the var file) never leaks between tests or onto the machine.
    """
    original = MockAFC.__init__
    # AFC's variables folder exists on a printer; the units' state file is written into it.
    (tmp_path / "vars").mkdir(exist_ok=True)

    def init(self: Any, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        self.VarFile = str(tmp_path / "vars" / "AFC.var")
    monkeypatch.setattr(MockAFC, "__init__", init)


@pytest.fixture(autouse=True)
def _afc_attributes_of_the_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    The fakes in tests/bmcu_helpers.py predate the attributes AFC's real hub and lane carry
    that the unit now reads: the hub's hub_clear_move_dis (AFC_hub.py, default 65; the BMCU
    template sets 30), the lane's fullname and its need_purge flag (False, AFC_lane.py).
    """
    monkeypatch.setattr(FakeLane, "need_purge", False, raising=False)
    monkeypatch.setattr(MockAFC, "current_loading", None, raising=False)
    monkeypatch.setattr(FakeHub, "hub_clear_move_dis", 30.0, raising=False)
    monkeypatch.setattr(FakeLane, "fullname",
                        property(lambda lane: f"AFC_lane {lane.name}"), raising=False)


_REAL_SETTLE = BMCUConnection._settle


class _FakeTermios:
    """The termios calls the unit makes on an open port, recorded."""

    HUPCL = 0o2000
    TCSANOW = 0

    def __init__(self) -> None:
        self.calls: List[Any] = []
        self.error: Optional[Exception] = None

    def tcgetattr(self, fd: int) -> List[Any]:
        """
        :return list: the attribute list, c_cflag with HUPCL and CS8 set
        """
        self.calls.append(("tcgetattr", fd))
        if self.error is not None:
            raise self.error
        return [0, 0, self.HUPCL | 0o60, 0, 0, 0, []]

    def tcsetattr(self, fd: int, when: int, attrs: List[Any]) -> None:
        """
        :param fd: the descriptor
        :param when: TCSANOW
        :param attrs: the attribute list written
        """
        self.calls.append(("tcsetattr", fd, when, list(attrs)))


_PORT_SETTINGS = ("port", "baudrate", "timeout", "write_timeout", "rtscts", "dsrdtr",
                  "exclusive", "dtr", "rts")


@pytest.fixture(autouse=True)
def _pyserial_open_sequence(monkeypatch: pytest.MonkeyPatch) -> _FakeTermios:
    """
    Give the helpers' FakeSerial the open sequence the unit now follows: every port setting
    is recorded in order in `events`, then open(), setDTR() and setRTS(). termios is a
    recording fake so no test touches a real descriptor.
    """
    fake = _FakeTermios()
    monkeypatch.setattr(bmcu_module, "termios", fake)

    def set_attribute(self: Any, name: str, value: Any) -> None:
        if name in _PORT_SETTINGS:
            self.__dict__.setdefault("events", []).append(("set", name, value))
        object.__setattr__(self, name, value)

    def record(name: str) -> Any:
        def call(self: Any, *args: Any) -> None:
            self.__dict__.setdefault("events", []).append((name,) + args)
        return call

    # The settle moves the fake reactor's clock; the tests of the settle itself use
    # _REAL_SETTLE, every other test connects at once.
    monkeypatch.setattr(BMCUConnection, "_settle", lambda self: None)
    monkeypatch.setattr(FakeSerial, "__setattr__", set_attribute, raising=False)
    monkeypatch.setattr(FakeSerial, "open", record("open"), raising=False)
    monkeypatch.setattr(FakeSerial, "setDTR", record("setDTR"), raising=False)
    monkeypatch.setattr(FakeSerial, "setRTS", record("setRTS"), raising=False)
    return fake


MSG_PONG_ID = bmcu_module.MSG_PONG
IDLE_STOP = [MSG_GET_STATUS, MSG_SET_MOTION, MSG_GET_STATUS]


# Module import guards

def _exec_afc_bmcu_with_blocked_dependency(blocked_module_name: str) -> None:
    """
    Execute a throw-away copy of extras/AFC_BMCU.py with one dependency forced to fail
    import, restoring the exact module object afterwards so other tests keep their
    references.

    :param blocked_module_name: module made to raise ImportError
    """
    fresh_name = "extras.AFC_BMCU_import_guard_probe"
    original = sys.modules.get(blocked_module_name)
    sys.modules[blocked_module_name] = None  # type: ignore[assignment]
    try:
        spec = importlib.util.spec_from_file_location(fresh_name, bmcu_module.__file__)
        assert spec is not None and spec.loader is not None
        fresh = importlib.util.module_from_spec(spec)
        sys.modules[fresh_name] = fresh
        try:
            spec.loader.exec_module(fresh)
        finally:
            sys.modules.pop(fresh_name, None)
    finally:
        if original is not None:
            sys.modules[blocked_module_name] = original
        else:
            sys.modules.pop(blocked_module_name, None)


class TestModuleImportGuards:
    def test_afc_utils_import_failure_raises_configparser_error(self) -> None:
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_bmcu_with_blocked_dependency("extras.AFC_utils")
        assert str(exc_info.value).startswith("Error when trying to import AFC_utils.ERROR_STR")

    def test_afc_lane_import_failure_raises_configparser_error(self) -> None:
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_bmcu_with_blocked_dependency("extras.AFC_lane")
        assert str(exc_info.value).startswith(
            "Error trying to import AFC_lane, please rerun install-afc.sh")

    def test_afc_unit_import_failure_raises_configparser_error(self) -> None:
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_bmcu_with_blocked_dependency("extras.AFC_unit")
        assert str(exc_info.value).startswith(
            "Error trying to import AFC_unit, please rerun install-afc.sh")

    def test_afc_respond_import_failure_raises_configparser_error(self) -> None:
        with pytest.raises(configparser.Error) as exc_info:
            _exec_afc_bmcu_with_blocked_dependency("extras.AFC_respond")
        assert str(exc_info.value).startswith(
            "Error trying to import AFC_respond, please rerun install-afc.sh")

    def test_unblocked_copy_loads(self) -> None:
        # The probe itself works: with an unrelated module blocked the copy loads cleanly.
        _exec_afc_bmcu_with_blocked_dependency("extras.AFC_bmcu_no_such_module")


# Codec

class TestCrc32:

    def test_known_values_with_the_high_bit_set_are_unsigned(self) -> None:
        assert crc32(b"a") == 0xE8B7BE43
        assert crc32(b"The quick brown fox jumps over the lazy dog") == 0x414FA339
        assert crc32(b"\xff" * 8) == 0x2144DF1C


class TestCobsEncode:
    def test_empty_input(self) -> None:
        assert cobs_encode(b"") == b"\x01"

    def test_zero_bytes_are_replaced_by_block_lengths(self) -> None:
        assert cobs_encode(b"\x11\x00\x22") == b"\x02\x11\x02\x22"

    def test_leading_zero(self) -> None:
        assert cobs_encode(b"\x00") == b"\x01\x01"

    def test_a_253_byte_run_fits_one_block(self) -> None:
        data = bytes(range(1, 254))
        assert cobs_encode(data) == b"\xfe" + data

    def test_a_254_byte_run_starts_a_new_block(self) -> None:
        data = bytes(range(1, 255))
        encoded = cobs_encode(data)
        assert encoded == b"\xff" + data + b"\x01"
        assert 0 not in encoded

    def test_a_254_byte_run_then_a_zero(self) -> None:
        data = bytes(range(1, 255))
        assert cobs_encode(data + b"\x00") == b"\xff" + data + b"\x01\x01"

    def test_round_trip_with_zeros_and_long_runs(self) -> None:
        data = b"\x00" + bytes(range(1, 256)) * 2 + b"\x00\x00"
        assert cobs_decode(cobs_encode(data)) == data


class TestCobsDecode:
    def test_empty_input(self) -> None:
        assert cobs_decode(b"") == b""

    def test_simple_block(self) -> None:
        assert cobs_decode(b"\x02\x11\x02\x22") == b"\x11\x00\x22"

    def test_a_final_block_adds_no_trailing_zero(self) -> None:
        assert cobs_decode(b"\x02\x11") == b"\x11"

    def test_a_full_block_at_the_end_adds_no_zero(self) -> None:
        data = bytes(range(1, 255))
        assert cobs_decode(b"\xff" + data) == data

    def test_a_full_block_before_more_data_adds_no_zero(self) -> None:
        data = bytes(range(1, 255))
        assert cobs_decode(b"\xff" + data + b"\x02\xaa") == data + b"\xaa"

    def test_zero_inside_frame_raises(self) -> None:
        with pytest.raises(ValueError, match="^zero byte in COBS frame$"):
            cobs_decode(b"\x02\x11\x00")

    def test_truncated_block_raises(self) -> None:
        with pytest.raises(ValueError, match="^truncated COBS frame$"):
            cobs_decode(b"\x05\x11")


class TestEncodePacket:
    def test_layout(self) -> None:
        data = encode_packet(MSG_PING, 7, 9, b"ab")
        assert data[0] == 0 and data[-1] == 0
        body = cobs_decode(data[1:-1])
        header = struct.pack("<BBHII", 1, MSG_PING, 2, 7, 9) + b"ab"
        assert body == header + struct.pack("<I", crc32(header))

    def test_golden_frame(self) -> None:
        # version 1, PING 0x02, length 2, seq 7, cmd 9, "ab", CRC32 0xDA5AA346, stuffed.
        assert encode_packet(MSG_PING, 7, 9, b"ab") == bytes.fromhex(
            "00" "040102020207010102090101" "07" "6162" "46a35ada" "00")


class TestDecodePacket:
    def _body(self, version: int = 1, length: int = 2, payload: bytes = b"ab") -> bytes:
        header = struct.pack("<BBHII", version, MSG_PONG, length, 5, 6) + payload
        return header + struct.pack("<I", crc32(header))

    def test_valid(self) -> None:
        result = decode_packet(self._body())
        assert result == (MSG_PONG, 5, 6, b"ab")
        assert type(result[3]) is bytes

    def test_short_packet(self) -> None:
        with pytest.raises(ValueError, match="^short packet$"):
            decode_packet(self._body(length=0, payload=b"")[:15])

    def test_crc_mismatch(self) -> None:
        body = bytearray(self._body())
        body[-1] ^= 0xFF
        with pytest.raises(ValueError, match="^CRC mismatch$"):
            decode_packet(bytes(body))

    def test_foreign_version(self) -> None:
        with pytest.raises(ValueError, match="^unsupported protocol version 2$"):
            decode_packet(self._body(version=2))

    def test_declared_length_longer_than_the_payload(self) -> None:
        with pytest.raises(ValueError, match="^payload length mismatch$"):
            decode_packet(self._body(length=3))


class TestStreamDecoderInit:
    def test_defaults(self) -> None:
        decoder = StreamDecoder()
        assert decoder.max_frame == 320
        assert decoder.errors == 0
        assert decoder._buffer == bytearray()
        assert decoder._discarding is False


class TestStreamDecoderFeed:

    def test_empty_feed(self) -> None:
        decoder = StreamDecoder()
        assert decoder.feed(b"") == []
        assert decoder.errors == 0

    def test_delimiters_alone_make_nothing(self) -> None:
        decoder = StreamDecoder()
        assert decoder.feed(b"\x00\x00\x00") == []
        assert decoder.errors == 0

    def test_frame_split_across_reads(self) -> None:
        decoder = StreamDecoder()
        data = encode_packet(MSG_PING, 1, 2, b"xy")
        assert decoder.feed(data[:5]) == []
        assert decoder._buffer == bytearray(data[1:5])
        assert decoder.feed(data[5:]) == [(MSG_PING, 1, 2, b"xy")]
        assert decoder._buffer == bytearray()

    def test_corrupt_frame_counts_an_error_and_continues(self) -> None:
        decoder = StreamDecoder()
        good = encode_packet(MSG_PING, 1, 2)
        assert decoder.feed(b"\x00\x03\x01\x00" + good) == [(MSG_PING, 1, 2, b"")]
        assert decoder.errors == 1

    def test_bad_cobs_counts_an_error(self) -> None:
        decoder = StreamDecoder()
        assert decoder.feed(b"\x05\x01\x00") == []
        assert decoder.errors == 1
        assert decoder._buffer == bytearray()

    def test_bad_crc_counts_an_error(self) -> None:
        decoder = StreamDecoder()
        data = bytearray(encode_packet(MSG_PING, 1, 2, b"x"))
        data[-2] ^= 0x55
        assert decoder.feed(bytes(data)) == []
        assert decoder.errors == 1

    def test_oversize_frame_is_discarded_up_to_the_next_delimiter(self) -> None:
        # A valid empty-payload frame is 17 bytes stuffed, so 30 keeps it and drops 40.
        decoder = StreamDecoder(max_frame=30)
        good = encode_packet(MSG_PING, 1, 2)
        packets = decoder.feed(b"\x01" * 40 + b"\x00" + good)
        assert packets == [(MSG_PING, 1, 2, b"")]
        assert decoder.errors == 1
        assert decoder._discarding is False
        assert decoder._buffer == bytearray()

    def test_discarding_state_lasts_until_the_delimiter(self) -> None:
        decoder = StreamDecoder(max_frame=30)
        assert decoder.feed(b"\x01" * 31) == []
        assert decoder._discarding is True
        assert decoder._buffer == bytearray()
        assert decoder.errors == 1
        assert decoder.feed(b"\x01" * 5) == []
        assert decoder._discarding is True
        assert decoder.errors == 1
        assert decoder.feed(b"\x00") == []
        assert decoder._discarding is False

    def test_a_frame_one_byte_over_max_frame_is_dropped(self) -> None:
        decoder = StreamDecoder(max_frame=16)
        good = encode_packet(MSG_PING, 1, 2)
        assert decoder.feed(good) == []
        assert decoder.errors == 1


class TestParseHello:
    def test_valid(self) -> None:
        hello = parse_hello(hello_payload(firmware=(1, 0, 2), caps=5, load_pressure_pct=90))
        assert hello == {
            "uid": UID.hex().upper(), "firmware": "1.0.2", "firmware_tuple": (1, 0, 2),
            "protocol": 1, "capabilities": 5, "session_id": SESSION, "channels": 4,
            "load_pressure_pct": 90,
        }

    def test_bad_length(self) -> None:
        with pytest.raises(ValueError, match="^invalid hello length$"):
            parse_hello(b"\x00" * 3)

    @pytest.mark.parametrize("uid", [b"\x00" * 12, b"\xff" * 12])
    def test_blank_uid(self, uid: bytes) -> None:
        with pytest.raises(ValueError, match="^invalid hardware UID$"):
            parse_hello(hello_payload(uid=uid))

    def test_zero_session(self) -> None:
        with pytest.raises(ValueError, match="^invalid zero session id$"):
            parse_hello(hello_payload(session=0))


class TestParseStatus:
    def test_valid(self) -> None:
        payload = status_payload(
            now_channel=1, route=[1, 0, 2, 0], motion=[3, 0, 0, 5], present=[1, 1, 0, 0],
            buffer_pct=[55, 50, 0, 100], cal_mask=0x0B, capture_mask=[1, 2, 3, 4],
            encoder_mask=0x0F, connected_mask=0x07, error_flags=0x10,
            meters=[1.5, 0.0, 0.0, 2.0], buffer_raw=[0.1, 0.2, 0.3, 0.4], pwm=[-5, 0, 0, 9],
            session=SESSION, event_counter=42, op_id=17, op_type=3, op_channel=1,
            op_state=1, op_reason=10, auto=[1, 2, 3, 4, 5, 99])
        status = parse_status(payload)
        assert status["now_channel"] == 1
        assert status["route_state"] == [1, 0, 2, 0]
        assert status["motion"] == [3, 0, 0, 5]
        assert status["present"] == [1, 1, 0, 0]
        assert status["buffer_pct"] == [55, 50, 0, 100]
        assert status["calibration_valid_mask"] == 0x0B
        assert status["calibration_capture_mask"] == [1, 2, 3, 4]
        assert status["encoder_io_mask"] == 0x0F
        assert status["connected_mask"] == 0x07
        assert status["error_flags"] == 0x10
        assert status["meters"] == [1.5, 0.0, 0.0, 2.0]
        assert status["buffer_raw"] == pytest.approx([0.1, 0.2, 0.3, 0.4])
        assert status["motor_pwm"] == [-5, 0, 0, 9]
        assert (status["session_id"], status["event_counter"], status["active_op_id"]) == (
            SESSION, 42, 17)
        assert (status["active_op_type"], status["active_op_channel"],
                status["active_op_state"], status["active_op_reason"]) == (3, 1, 1, "contact")
        assert status["auto_calibration"] == {
            "active": False, "stage": 1, "progress": 2, "selected_mask": 3, "done_mask": 4,
            "state": 5, "reason": "99", "channel": 0xFF}

    def test_bad_length(self) -> None:
        with pytest.raises(ValueError, match="^invalid status payload length 3$"):
            parse_status(b"abc")

    @pytest.mark.parametrize("index", [0, 1, 2, 3])
    def test_bad_route(self, index: int) -> None:
        route = [0, 0, 0, 0]
        route[index] = 3
        with pytest.raises(ValueError, match="^status contains an invalid route state$"):
            parse_status(status_payload(route=route))

    @pytest.mark.parametrize("index", [0, 1, 2, 3])
    def test_bad_motion(self, index: int) -> None:
        motion = [0, 0, 0, 0]
        motion[index] = 7
        with pytest.raises(ValueError, match="^status contains an invalid motion state$"):
            parse_status(status_payload(motion=motion))

    @pytest.mark.parametrize("index", [0, 1, 2, 3])
    def test_bad_present_flag(self, index: int) -> None:
        present = [0, 0, 0, 0]
        present[index] = 2
        with pytest.raises(ValueError,
                           match="^status contains an invalid filament-present flag$"):
            parse_status(status_payload(present=present))

    @pytest.mark.parametrize("index", [0, 1, 2, 3])
    def test_bad_buffer_pct(self, index: int) -> None:
        buffer_pct = [100, 100, 100, 100]
        buffer_pct[index] = 101
        with pytest.raises(ValueError, match="^status contains an invalid buffer percentage$"):
            parse_status(status_payload(buffer_pct=buffer_pct))

    def test_bad_op_type_alone(self) -> None:
        with pytest.raises(ValueError, match="^status contains an invalid operation field$"):
            parse_status(status_payload(op_type=7, op_state=OP_STATE_IDLE))

    def test_bad_op_state_alone(self) -> None:
        with pytest.raises(ValueError, match="^status contains an invalid operation field$"):
            parse_status(status_payload(op_type=0, op_state=5))


class TestParseCalibration:
    def test_valid(self) -> None:
        assert parse_calibration(calibration_payload(2, valid=False, mask=3, polarity=-1)) == {
            "channel": 2, "capture_mask": 3, "valid": False, "polarity": -1,
            "current_raw": 0.5, "offset": 0.0, "minimum": pytest.approx(0.1),
            "neutral": 0.5, "maximum": pytest.approx(0.9)}

    def test_bad_length(self) -> None:
        with pytest.raises(ValueError, match="^invalid calibration length$"):
            parse_calibration(b"\x00")

    def test_bad_channel(self) -> None:
        with pytest.raises(ValueError, match="^invalid calibration channel$"):
            parse_calibration(calibration_payload(4))


class TestParseSnapshot:

    def test_status_and_calibrations_are_the_parsed_parts(self) -> None:
        status = status_payload(now_channel=2, event_counter=9)
        snapshot = parse_snapshot(snapshot_payload(status))
        assert snapshot["status"] == parse_status(status)
        assert snapshot["calibration"] == [
            parse_calibration(calibration_payload(channel)) for channel in range(4)]

    def test_bad_length(self) -> None:
        with pytest.raises(ValueError, match="^invalid snapshot payload length 88$"):
            parse_snapshot(status_payload())

    def test_channel_order(self) -> None:
        with pytest.raises(ValueError,
                           match="^snapshot calibration channel order mismatch$"):
            parse_snapshot(snapshot_payload(channels=[0, 2, 1, 3]))

    def test_first_calibration_out_of_order(self) -> None:
        with pytest.raises(ValueError,
                           match="^snapshot calibration channel order mismatch$"):
            parse_snapshot(snapshot_payload(channels=[1, 0, 2, 3]))

    def test_bad_status_part(self) -> None:
        with pytest.raises(ValueError, match="^status contains an invalid route state$"):
            parse_snapshot(snapshot_payload(status_payload(route=[3, 0, 0, 0])))

    def test_bad_calibration_channel(self) -> None:
        with pytest.raises(ValueError, match="^invalid calibration channel$"):
            parse_snapshot(snapshot_payload(channels=[0, 1, 2, 4]))


class TestParseOpResult:
    def test_done(self) -> None:
        result = parse_op_result(op_result_payload(5, OP_FEED_DISTANCE, 1, OP_STATE_DONE, 1,
                                                   100.0, 99.5, 1234))
        assert result == {"op_id": 5, "type": OP_FEED_DISTANCE, "channel": 1,
                          "state": OP_STATE_DONE, "reason_code": 1, "reason": "target",
                          "target_mm": 100.0, "measured_mm": 99.5, "duration_ms": 1234,
                          "ok": True}

    def test_bad_length(self) -> None:
        with pytest.raises(ValueError, match="^invalid operation result length$"):
            parse_op_result(b"")

    def test_bad_type(self) -> None:
        with pytest.raises(ValueError, match="^invalid operation result field$"):
            parse_op_result(op_result_payload(5, op_type=7))

    def test_bad_state(self) -> None:
        with pytest.raises(ValueError, match="^invalid operation result field$"):
            parse_op_result(op_result_payload(5, state=5))


class TestParseSlot:
    def test_round_trip(self) -> None:
        payload = pack_slot(2, "#0a0B0c", "lane3", 190, 230, "PETG")
        assert parse_slot(payload) == {"channel": 2, "color": "0A0B0C", "temperature_min": 190,
                                       "temperature_max": 230, "name": "lane3",
                                       "material": "PETG"}

    def test_full_width_name_and_material_without_padding(self) -> None:
        payload = struct.pack("<BBBBBHH20s8s", 3, 1, 2, 3, 255, 10, 20, b"n" * 20, b"m" * 8)
        slot = parse_slot(payload)
        assert slot["channel"] == 3
        assert slot["name"] == "n" * 20
        assert slot["material"] == "m" * 8

    def test_bad_length(self) -> None:
        with pytest.raises(ValueError, match="^invalid slot length$"):
            parse_slot(b"\x00")

    def test_one_byte_too_long(self) -> None:
        with pytest.raises(ValueError, match="^invalid slot length$"):
            parse_slot(pack_slot(0, "FFFFFF", "a", 0, 0, "") + b"\x00")

    def test_bad_channel(self) -> None:
        payload = bytearray(pack_slot(0, "FFFFFF", "a", 0, 0, ""))
        payload[0] = 4
        with pytest.raises(ValueError, match="^invalid slot channel$"):
            parse_slot(bytes(payload))


class TestParseAck:
    def test_valid(self) -> None:
        assert parse_ack(ack_payload(9, False, 35)) == (9, False, 35)

    def test_bad_length(self) -> None:
        with pytest.raises(ValueError, match="^invalid ACK length$"):
            parse_ack(b"\x00")


class TestParseError:
    def test_valid(self) -> None:
        assert parse_error(error_payload(2, 96, 7)) == (2, 96, 7)

    def test_bad_length(self) -> None:
        with pytest.raises(ValueError, match="^invalid ERROR length$"):
            parse_error(b"\x00")


class TestParseRgb:
    def test_with_and_without_hash(self) -> None:
        assert parse_rgb("#FF8000") == (255, 128, 0)
        assert parse_rgb(" 00ff10 ") == (0, 255, 16)

    def test_wrong_length(self) -> None:
        with pytest.raises(ValueError, match="^color must be RRGGBB, got 'FFF'$"):
            parse_rgb("FFF")

    def test_not_hex(self) -> None:
        with pytest.raises(ValueError, match="^color must be RRGGBB, got 'GGGGGG'$"):
            parse_rgb("GGGGGG")

    def test_one_bad_digit(self) -> None:
        with pytest.raises(ValueError, match="^color must be RRGGBB, got '12345G'$"):
            parse_rgb("12345G")


class TestPackFeed:

    def test_exact_bytes(self) -> None:
        # channel 1, 100.0 mm (float 0x42C80000), 82 %, 2000 ms (0x7D0), little endian.
        assert pack_feed(1, 100.0, 82, 2000) == bytes.fromhex("01" "0000c842" "52" "d0070000")

    @pytest.mark.parametrize("channel", [-1, 4])
    def test_channel_range(self, channel: int) -> None:
        with pytest.raises(ValueError, match=r"^channel must be within 0\.\.3$"):
            pack_feed(channel, 100.0, 82, 1000)

    @pytest.mark.parametrize("mm", [4.9, 5000.1])
    def test_distance_range(self, mm: float) -> None:
        with pytest.raises(ValueError, match=r"^feed distance must be within 5\.\.5000 mm$"):
            pack_feed(0, mm, 82, 1000)

    @pytest.mark.parametrize("pct", [54, 99])
    def test_contact_range(self, pct: int) -> None:
        with pytest.raises(ValueError, match=r"^contact percentage must be within 55\.\.98$"):
            pack_feed(0, 100.0, pct, 1000)

    @pytest.mark.parametrize("timeout", [249, 300001])
    def test_timeout_range(self, timeout: int) -> None:
        with pytest.raises(ValueError,
                           match=r"^operation timeout must be within 250\.\.300000 ms$"):
            pack_feed(0, 100.0, 82, timeout)


class TestPackSlot:
    def test_layout(self) -> None:
        payload = pack_slot(2, "#102030", "lane3", 190, 230, "PETG")
        assert payload == (bytes([2, 0x10, 0x20, 0x30, 0xff]) + struct.pack("<HH", 190, 230)
                           + b"lane3" + b"\0" * 15 + b"PETG" + b"\0" * 4)
        assert len(payload) == 37

    def test_name_is_cut_on_a_utf8_boundary_and_material_to_eight(self) -> None:
        payload = pack_slot(0, "FFFFFF", "é" * 11, 0, 0, "PLA-CF-HIGH")
        fields = struct.unpack("<BBBBBHH20s8s", payload)
        assert fields[7] == ("é" * 10).encode("utf-8")
        assert fields[8] == b"PLA-CF-H"
        assert fields[4] == 0xff

    @pytest.mark.parametrize("channel", [-1, 4])
    def test_channel_range(self, channel: int) -> None:
        with pytest.raises(ValueError, match=r"^channel must be within 0\.\.3$"):
            pack_slot(channel, "FFFFFF", "", 0, 0, "")

    @pytest.mark.parametrize("tmin, tmax", [(-1, 0), (65536, 65536), (200, 190), (0, 65536)])
    def test_temperature_range(self, tmin: int, tmax: int) -> None:
        with pytest.raises(ValueError, match=(
                r"^slot temperatures must be within 0\.\.65535 with minimum <= maximum$")):
            pack_slot(0, "FFFFFF", "", tmin, tmax, "")

    def test_temperature_bounds_are_inclusive(self) -> None:
        payload = pack_slot(0, "FFFFFF", "", 0, 65535, "")
        assert struct.unpack("<BBBBBHH20s8s", payload)[5:7] == (0, 65535)
        payload = pack_slot(0, "FFFFFF", "", 65535, 65535, "")
        assert struct.unpack("<BBBBBHH20s8s", payload)[5:7] == (65535, 65535)

    def test_bad_color(self) -> None:
        with pytest.raises(ValueError, match="^color must be RRGGBB, got 'red'$"):
            pack_slot(0, "red", "", 0, 0, "")


class TestPackRuntimeSync:
    def _args(self, **overrides: Any) -> Dict[str, Any]:
        args: Dict[str, Any] = dict(load_pressure_pct=82, load_speed=80.0, pull_speed=80.0,
                                    pull_speed_end=12.0, jam_timeout_ms=20000.0,
                                    before_pullback_target_pct=40, retract_mm=[200.0] * 4,
                                    autoload_mm=[120.0] * 4, rgb=(1, 2, 3))
        args.update(overrides)
        return args

    def test_layout(self) -> None:
        payload = pack_runtime_sync(**self._args(retract_mm=[100.0, 200.0, 300.0, 400.0]))
        values = struct.unpack("<14f3B4B", payload)
        assert len(payload) == 63
        assert values[:6] == (82.0, 80.0, 80.0, 12.0, 20000.0, 40.0)
        assert values[6:10] == pytest.approx((0.1, 0.2, 0.3, 0.4))
        assert values[10:14] == pytest.approx((0.12,) * 4)
        # rgb, then standalone, autonomous assist, autonomous unload off, policy version 1
        assert values[14:] == (1, 2, 3, 0, 0, 0, 1)

    @pytest.mark.parametrize("pct", [74, 96])
    def test_load_pressure_range(self, pct: int) -> None:
        with pytest.raises(ValueError, match=r"^load_pressure_pct must be within 75\.\.95$"):
            pack_runtime_sync(**self._args(load_pressure_pct=pct))

    @pytest.mark.parametrize("field, value", [("load_speed", 9.0), ("load_speed", 121.0),
                                              ("pull_speed", 9.0), ("pull_speed", 121.0)])
    def test_speed_range(self, field: str, value: float) -> None:
        with pytest.raises(ValueError, match=(
                r"^load_speed and pull_speed must be within 10\.\.120 mm/s$")):
            pack_runtime_sync(**self._args(**{field: value}))

    @pytest.mark.parametrize("value", [3.9, 40.1])
    def test_pull_speed_end_range(self, value: float) -> None:
        with pytest.raises(ValueError, match=r"^pull_speed_end must be within 4\.\.40 mm/s$"):
            pack_runtime_sync(**self._args(pull_speed_end=value))

    @pytest.mark.parametrize("value", [999.0, 120001.0])
    def test_jam_timeout_range(self, value: float) -> None:
        with pytest.raises(ValueError, match=r"^jam_timeout must be within 1\.\.120 s$"):
            pack_runtime_sync(**self._args(jam_timeout_ms=value))

    @pytest.mark.parametrize("value", [19, 61])
    def test_before_pullback_range(self, value: int) -> None:
        with pytest.raises(ValueError,
                           match=r"^before_pullback_target_pct must be within 20\.\.60$"):
            pack_runtime_sync(**self._args(before_pullback_target_pct=value))

    @pytest.mark.parametrize("retract", [[200.0] * 3, [200.0] * 5])
    def test_retract_needs_four_values(self, retract: List[float]) -> None:
        with pytest.raises(ValueError, match=(
                r"^four pull-back lengths of 10\.\.2000 mm are required$")):
            pack_runtime_sync(**self._args(retract_mm=retract))

    @pytest.mark.parametrize("retract", [[9.0, 200.0, 200.0, 200.0],
                                         [200.0, 200.0, 200.0, 2001.0], [2001.0] * 4])
    def test_retract_value_range(self, retract: List[float]) -> None:
        with pytest.raises(ValueError, match=(
                r"^four pull-back lengths of 10\.\.2000 mm are required$")):
            pack_runtime_sync(**self._args(retract_mm=retract))

    @pytest.mark.parametrize("autoload", [[120.0] * 3, [120.0] * 5])
    def test_autoload_needs_four_values(self, autoload: List[float]) -> None:
        with pytest.raises(ValueError, match=(
                r"^four autoload lengths of 10\.\.1000 mm are required$")):
            pack_runtime_sync(**self._args(autoload_mm=autoload))

    @pytest.mark.parametrize("autoload", [[9.0] * 4, [120.0, 120.0, 120.0, 1001.0]])
    def test_autoload_value_range(self, autoload: List[float]) -> None:
        with pytest.raises(ValueError, match=(
                r"^four autoload lengths of 10\.\.1000 mm are required$")):
            pack_runtime_sync(**self._args(autoload_mm=autoload))


class _StuckMotionWire(BmcuWire):
    """A firmware model whose channels ignore SET_MOTION (they never come to rest)."""

    def reply(self, msg_type: int, seq: int, cmd_id: int, payload: bytes) -> List[bytes]:
        """
        :return list: the normal answer, except SET_MOTION is acknowledged and ignored
        """
        if msg_type == MSG_SET_MOTION:
            self.received.append((msg_type, seq, cmd_id, payload))
            return [self._frame(MSG_ACK, cmd_id, ack_payload(cmd_id))]
        return super().reply(msg_type, seq, cmd_id, payload)


# Serial link

class _Completion:
    """A reactor completion that records the values it is completed with."""

    def __init__(self) -> None:
        self.values: List[Any] = []

    def complete(self, value: Any) -> None:
        self.values.append(value)


class TestPendingRequestInit:
    def test_keeps_its_arguments_and_has_no_result(self) -> None:
        completion = _Completion()
        pending = _PendingRequest(7, (MSG_ACK, MSG_STATUS), completion)
        assert pending.cmd_id == 7
        assert pending.expected == (MSG_ACK, MSG_STATUS)
        assert pending.completion is completion
        assert pending.result is None
        assert completion.values == []


class TestPendingRequestComplete:
    def test_first_value_is_kept_and_the_waiter_woken(self) -> None:
        completion = _Completion()
        pending = _PendingRequest(7, (MSG_ACK,), completion)
        pending.complete({"a": 1})
        assert pending.result == ("ok", {"a": 1})
        assert completion.values == [True]

    def test_a_second_complete_changes_nothing(self) -> None:
        completion = _Completion()
        pending = _PendingRequest(7, (MSG_ACK,), completion)
        pending.complete("first")
        pending.complete("second")
        assert pending.result == ("ok", "first")
        assert completion.values == [True]

    def test_complete_after_fail_changes_nothing(self) -> None:
        completion = _Completion()
        pending = _PendingRequest(7, (MSG_ACK,), completion)
        pending.fail("broken")
        pending.complete("late")
        assert pending.result == ("error", "broken")
        assert completion.values == [True]


class TestPendingRequestFail:
    def test_first_message_is_kept_and_the_waiter_woken(self) -> None:
        completion = _Completion()
        pending = _PendingRequest(7, (MSG_ACK,), completion)
        pending.fail("link lost")
        assert pending.result == ("error", "link lost")
        assert completion.values == [True]

    def test_a_second_fail_changes_nothing(self) -> None:
        completion = _Completion()
        pending = _PendingRequest(7, (MSG_ACK,), completion)
        pending.fail("first")
        pending.fail("second")
        assert pending.result == ("error", "first")
        assert completion.values == [True]

    def test_fail_after_complete_changes_nothing(self) -> None:
        completion = _Completion()
        pending = _PendingRequest(7, (MSG_ACK,), completion)
        pending.complete("good")
        pending.fail("late")
        assert pending.result == ("ok", "good")
        assert completion.values == [True]


class _GateConn:
    """The two BMCUConnection calls MotionGateWatch makes, recorded."""

    def __init__(self, pwm: Optional[List[int]] = None) -> None:
        self.pwm = pwm if pwm is not None else [0, 0, 0, 0]
        self.pwm_channels: List[int] = []
        self.sends: List[int] = []
        self.send_error: Optional[BMCUError] = None

    def channel_pwm(self, channel: int) -> int:
        self.pwm_channels.append(channel)
        return self.pwm[channel]

    def send(self, msg_type: int) -> int:
        self.sends.append(msg_type)
        if self.send_error is not None:
            raise self.send_error
        return 1


def _gate(pwm: Optional[List[int]] = None, channel: int = 1) -> Tuple[
        MotionGateWatch, _GateConn, BmcuReactor]:
    reactor = BmcuReactor()
    conn = _GateConn(pwm)
    watch = MotionGateWatch(conn, channel, reactor)  # type: ignore[arg-type]
    return watch, conn, reactor


class TestMotionGateWatchInit:
    def test_starts_open_nothing_and_stamps_the_clock(self) -> None:
        reactor = BmcuReactor(monotonic=250.5)
        conn = _GateConn()
        watch = MotionGateWatch(conn, 2, reactor)  # type: ignore[arg-type]
        assert watch._conn is conn
        assert watch._channel == 2
        assert watch._reactor is reactor
        assert watch._started == 250.5
        assert watch._next_poll == 0.0
        assert watch.opened is False
        assert watch.closed is False
        assert conn.pwm_channels == []
        assert conn.sends == []


class TestMotionGateWatchCheck:
    def test_nonzero_pwm_latches_opened(self) -> None:
        watch, conn, reactor = _gate([0, 12, 0, 0], channel=1)
        assert watch.check() is False
        assert watch.opened is True
        assert watch.closed is False
        assert conn.pwm_channels == [1]
        assert conn.sends == []

    def test_opened_gate_stays_open_when_pwm_returns_to_zero(self) -> None:
        watch, conn, reactor = _gate([0, 12, 0, 0])
        watch.check()
        conn.pwm[1] = 0
        reactor.advance(HOST_MOTION_SETTLE_S + 1.0)
        assert watch.check() is False
        assert watch.opened is True
        assert watch.closed is False
        assert conn.pwm_channels == [1]
        assert conn.sends == []

    def test_opened_alone_does_not_report_closed(self) -> None:
        watch, conn, reactor = _gate()
        watch.opened = True
        assert watch.check() is False
        assert watch.closed is False
        assert conn.pwm_channels == []

    def test_closed_alone_reports_closed_without_reading_anything(self) -> None:
        watch, conn, reactor = _gate([0, 12, 0, 0])
        watch.closed = True
        assert watch.check() is True
        assert watch.opened is False
        assert conn.pwm_channels == []
        assert conn.sends == []

    def test_zero_pwm_polls_a_fresh_status(self) -> None:
        watch, conn, reactor = _gate()
        assert watch.check() is False
        assert conn.sends == [MSG_GET_STATUS]
        assert watch._next_poll == pytest.approx(100.0 + GATE_POLL_S)
        assert watch.opened is False
        assert watch.closed is False

    def test_closed_after_the_settle_time(self) -> None:
        watch, conn, reactor = _gate()
        reactor.advance(HOST_MOTION_SETTLE_S + 0.01)
        assert watch.check() is True
        assert watch.closed is True
        assert watch.opened is False
        assert conn.sends == []

    def test_closed_stays_closed_when_pwm_appears_later(self) -> None:
        watch, conn, reactor = _gate()
        reactor.advance(3.0)
        watch.check()
        conn.pwm[1] = 40
        assert watch.check() is True
        assert watch.opened is False

    def test_send_failure_is_suppressed_and_the_poll_is_rescheduled(self) -> None:
        watch, conn, reactor = _gate()
        conn.send_error = BMCUError("BMCU BMCU_1 not connected")
        assert watch.check() is False
        assert conn.sends == [MSG_GET_STATUS]
        assert watch._next_poll == pytest.approx(100.0 + GATE_POLL_S)
        assert watch.check() is False
        assert conn.sends == [MSG_GET_STATUS]

    def test_a_failing_send_still_lets_the_gate_close(self) -> None:
        watch, conn, reactor = _gate()
        conn.send_error = BMCUError("down")
        watch.check()
        reactor.advance(HOST_MOTION_SETTLE_S + 0.5)
        assert watch.check() is True
        assert watch.closed is True

    def test_other_send_errors_are_not_suppressed(self) -> None:
        watch, conn, reactor = _gate()
        conn.send_error = RuntimeError("boom")  # type: ignore[assignment]
        with pytest.raises(RuntimeError, match="^boom$"):
            watch.check()

    def test_real_connection_gate_opens_once_the_wire_reports_pwm(self, monkeypatch) -> None:
        conn, reactor, logger, module = make_connection(monkeypatch)
        module.wire.pwm[2] = 31
        module.wire.received.clear()
        watch = MotionGateWatch(conn, 2, reactor)
        assert conn.channel_pwm(2) == 0
        assert watch.check() is False
        assert watch.opened is False
        assert [item[0] for item in module.wire.received] == [MSG_GET_STATUS]
        reactor.advance(0.2)
        reactor.idle()
        assert conn.channel_pwm(2) == 31
        assert watch.check() is False
        assert watch.opened is True
        assert watch.closed is False
        assert logger.messages == []

    def test_real_connection_gate_closes_when_the_wire_stays_at_zero(self, monkeypatch) -> None:
        conn, reactor, logger, module = make_connection(monkeypatch)
        watch = MotionGateWatch(conn, 0, reactor)
        results = []
        for _ in range(20):
            reactor.advance(0.15)
            reactor.idle()
            results.append(watch.check())
        assert results[:12] == [False] * 12
        assert results[13:] == [True] * 7
        assert watch.closed is True
        assert watch.opened is False
        assert logger.messages == []

    def test_real_connection_send_failure_is_suppressed(self, monkeypatch) -> None:
        conn, reactor, logger, module = make_connection(monkeypatch)
        conn.reconnect_enabled = False
        module.port.write_error = OSError("unplugged")
        watch = MotionGateWatch(conn, 0, reactor)
        assert watch.check() is False
        assert conn.connected is False
        assert watch.opened is False
        assert watch.closed is False


# Unit helpers

class TestBmcuLogo:
    def test_banner(self) -> None:
        assert _bmcu_logo("BMCU_1") == (
            "<span class=success--text>"
            "R  +-----------------+\n"
            "E  |      B M C U    |\n"
            "A  +---+---+---+---+-+\n"
            "D  | O | O | O | O | |\n"
            "Y  +---+---+---+---+-+"
            "</span>\n   BMCU_1\n")


class TestBmcuLogoError:
    def test_banner(self) -> None:
        assert _bmcu_logo_error("BMCU_1") == (
            "<span class=error--text>"
            "E  +-----------------+\n"
            "R  |      B M C U    |\n"
            "R  +-----------------+\n"
            "O  |     X ERROR     |\n"
            "R  +-----------------+"
            "</span>\n   BMCU_1\n")


class TestLoadConfigPrefix:
    def test_builds_the_unit_from_the_section(self) -> None:
        reactor = BmcuReactor()
        afc = MockAFC()
        afc.reactor = reactor
        afc.logger = BmcuLogger()
        printer = MockPrinter(afc=afc)
        printer._reactor = reactor
        printer.reactor = reactor
        config = MockConfig(name="AFC_BMCU BMCU_9", printer=printer, values={
            "serial_port": "/dev/ttyACM9", "hub": "BMCU_9_hub", "extruder": "extruder"})
        unit = load_config_prefix(config)  # type: ignore[arg-type]
        assert type(unit) is afcBMCU
        assert unit.name == "BMCU_9"
        assert unit.serial_port == "/dev/ttyACM9"
        assert unit.baud_rate == 115200
        assert unit.type == "BMCU"
        assert unit.stepperless_drive is True


# Helpers

def _link(monkeypatch: pytest.MonkeyPatch, wire: Any = None, **kwargs: Any) -> Any:
    """
    :return tuple: (connection, reactor, logger, serial module) of a connected link
    """
    return make_connection(monkeypatch, wire=wire, **kwargs)


def _idle_link(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> Any:
    """
    :return tuple: a link that was never connected
    """
    return make_connection(monkeypatch, connect=False, **kwargs)


def _status(**kwargs: Any) -> Any:
    """
    :return dict: parse_status of a status_payload built from kwargs
    """
    return parse_status(status_payload(**kwargs))


def _lost(name: str, reason: str, backoff: str = "5") -> List[Any]:
    """
    :return list: the log a dropped link leaves with reconnecting enabled
    """
    return [("warning", f"BMCU {name}: {reason}, reconnecting"),
            ("info", f"BMCU {name}: disconnected"),
            ("info", f"BMCU {name}: reconnect in {backoff}s")]


# Construction and properties

class TestBMCUConnectionInit:

    def test_link_state_starts_closed(self) -> None:
        conn = BMCUConnection(BmcuReactor(), "/dev/ttyACM9", BmcuLogger())  # type: ignore
        assert conn._serial is None
        assert conn._fd_handle is None
        assert isinstance(conn._decoder, StreamDecoder)
        assert conn._port_open is False
        assert conn._ready is False
        assert conn._seq == 0
        assert conn._cmd_id == 1
        assert conn._last_rx_seq is None
        assert conn._last_rx_time == 0.0
        assert conn._session_id == 0
        assert conn._pending == {}


class TestBMCUConnectionConnected:
    def test_false_before_connect(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        assert conn.connected is False

    def test_false_after_disconnect(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _link(monkeypatch)
        conn.disconnect()
        assert conn.connected is False

    def test_false_while_the_handshake_runs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _idle_link(monkeypatch)
        seen: List[Any] = []
        reactor.idle_hooks.append(lambda: seen.append(conn.connected))
        conn.connect()
        assert seen
        assert set(seen) == {False}
        assert conn.connected is True


class TestBMCUConnectionPortOpen:
    def test_false_before_connect(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        assert conn.port_open is False

    def test_true_while_the_handshake_runs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _idle_link(monkeypatch)
        seen: List[Any] = []
        reactor.idle_hooks.append(lambda: seen.append(conn.port_open))
        conn.connect()
        assert seen
        assert set(seen) == {True}

    def test_false_after_disconnect(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _link(monkeypatch)
        conn.disconnect()
        assert conn.port_open is False


class TestBMCUConnectionNextCmdId:
    def test_first_id_is_one_then_counts_up(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        assert conn._next_cmd_id() == 1
        assert conn._next_cmd_id() == 2
        assert conn._cmd_id == 3

    def test_wrap_skips_zero(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        conn._cmd_id = 0xFFFFFFFF
        assert conn._next_cmd_id() == 0xFFFFFFFF
        assert conn._cmd_id == 1
        assert conn._next_cmd_id() == 1


class TestBMCUConnectionNextSeq:
    def test_counts_up_from_zero(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        assert conn._next_seq() == 0
        assert conn._next_seq() == 1
        assert conn._seq == 2


class TestBMCUConnectionAcceptRxSeq:
    def test_first_frame_is_accepted_and_remembered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        assert conn._accept_rx_seq(500) is True
        assert conn._last_rx_seq == 500

    def test_next_frame_is_accepted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        conn._last_rx_seq = 10
        assert conn._accept_rx_seq(11) is True
        assert conn._last_rx_seq == 11

    def test_repeat_is_dropped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        conn._last_rx_seq = 10
        assert conn._accept_rx_seq(10) is False
        assert conn._last_rx_seq == 10

    def test_older_frame_is_dropped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        conn._last_rx_seq = 10
        assert conn._accept_rx_seq(9) is False
        assert conn._last_rx_seq == 10


# Cached status helpers

class TestBMCUConnectionChannelPresent:
    def test_reads_each_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        conn.status = _status(present=[1, 0, 1, 0])
        assert [conn.channel_present(ch) for ch in range(4)] == [True, False, True, False]
        assert conn.channel_present(0) is True
        assert conn.channel_present(1) is False

    def test_false_without_a_status(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        assert conn.channel_present(0) is False


class TestBMCUConnectionChannelRoute:
    def test_reads_each_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        conn.status = _status(route=[ROUTE_LOADED, ROUTE_EMPTY, ROUTE_UNCERTAIN, ROUTE_LOADED])
        assert [conn.channel_route(ch) for ch in range(4)] == [1, 0, 2, 1]

    def test_empty_without_a_status(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        assert conn.channel_route(2) == 0


class TestBMCUConnectionChannelMotion:
    def test_reads_each_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        conn.status = _status(motion=[3, 0, 5, 1])
        assert [conn.channel_motion(ch) for ch in range(4)] == [3, 0, 5, 1]

    def test_idle_without_a_status(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        assert conn.channel_motion(3) == 0


class TestBMCUConnectionChannelBufferPct:
    def test_reads_each_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        conn.status = _status(buffer_pct=[10, 20, 77, 100])
        assert [conn.channel_buffer_pct(ch) for ch in range(4)] == [10, 20, 77, 100]

    def test_zero_without_a_status(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        assert conn.channel_buffer_pct(1) == 0


class TestBMCUConnectionChannelMeters:
    def test_reads_each_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        conn.status = _status(meters=[1.5, 2.25, 0.0, 8.0])
        assert [conn.channel_meters(ch) for ch in range(4)] == [1.5, 2.25, 0.0, 8.0]

    def test_zero_without_a_status(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        meters = conn.channel_meters(0)
        assert meters == 0.0
        assert isinstance(meters, float)


class TestBMCUConnectionChannelCalibrated:
    def test_reads_each_mask_bit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        conn.status = _status(cal_mask=0b0101)
        assert [conn.channel_calibrated(ch) for ch in range(4)] == [True, False, True, False]

    def test_false_without_a_status(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        assert conn.channel_calibrated(0) is False


class TestBMCUConnectionChannelPwm:
    def test_reads_each_channel_signed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        conn.status = _status(pwm=[-1200, 0, 900, 5])
        assert [conn.channel_pwm(ch) for ch in range(4)] == [-1200, 0, 900, 5]

    def test_zero_without_a_status(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        assert conn.channel_pwm(2) == 0


class TestBMCUConnectionMotionGateBlockers:
    def _blockers(self, monkeypatch: pytest.MonkeyPatch, present: int = 1, cal: int = 1,
                  pct: int = 50) -> List[int]:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        conn.status = _status(present=[present, 0, 0, 0], cal_mask=cal,
                              buffer_pct=[pct, 50, 50, 50])
        return conn.motion_gate_blockers()

    def test_no_status_has_no_blockers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        assert conn.motion_gate_blockers() == []

    def test_buffer_inside_the_band_is_clear(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._blockers(monkeypatch, pct=50) == []

    def test_low_edge_is_clear_and_below_it_blocks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._blockers(monkeypatch, pct=5) == []
        assert self._blockers(monkeypatch, pct=4) == [0]

    def test_high_edge_is_clear_and_above_it_blocks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._blockers(monkeypatch, pct=65) == []
        assert self._blockers(monkeypatch, pct=66) == [0]

    def test_zero_and_full_buffers_block(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._blockers(monkeypatch, pct=0) == [0]
        assert self._blockers(monkeypatch, pct=100) == [0]

    def test_an_absent_channel_never_blocks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._blockers(monkeypatch, present=0, pct=2) == []
        assert self._blockers(monkeypatch, present=0, pct=90) == []

    def test_an_uncalibrated_channel_never_blocks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._blockers(monkeypatch, cal=0, pct=2) == []
        assert self._blockers(monkeypatch, cal=0, pct=90) == []

    def test_blockers_come_back_in_channel_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        conn.status = _status(present=[1, 1, 1, 1], cal_mask=0b1111,
                              buffer_pct=[90, 50, 3, 66])
        assert conn.motion_gate_blockers() == [0, 2, 3]

    def test_each_channel_uses_its_own_flags(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        conn.status = _status(present=[1, 0, 1, 1], cal_mask=0b0111, buffer_pct=[90, 90, 90, 90])
        assert conn.motion_gate_blockers() == [0, 2]


# Connect and disconnect

def _open_port(conn: BMCUConnection, reactor: BmcuReactor, module: Any) -> Any:
    """
    Open a fake port by hand the way connect() does, without the handshake.

    :return FakeSerial: the open port
    """
    port = module.Serial()
    conn._serial = port
    conn._fd_handle = reactor.register_fd(port.fileno(), conn._handle_read)
    conn._port_open = True
    return port


class TestBMCUConnectionSettle:
    def test_waits_one_and_a_half_seconds_on_the_reactor(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, _module = _idle_link(monkeypatch)
        _REAL_SETTLE(conn)
        assert reactor.pauses == [101.5]
        assert reactor.monotonic() == 101.5
        assert logger.messages == []


class TestBMCUConnectionConnect:
    def test_connect_opens_the_port_and_finishes_the_handshake(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, module = _idle_link(monkeypatch)
        conn._reconnect_backoff = 20.0
        conn._last_rx_seq = 999
        conn._session_id = 77
        old_decoder = conn._decoder
        conn.connect()
        port = module.port
        assert port.kwargs == {}
        assert port.resets == 2
        assert conn._serial is port
        assert reactor.fd_callbacks == {7: conn._handle_read}
        assert conn._fd_handle == {"fd": 7}
        assert conn._port_open is True
        assert conn._ready is True
        assert conn._decoder is not old_decoder
        # The wire model numbers an ACK for every frame, used or not: the snapshot is sixth.
        assert conn._last_rx_seq == 6
        assert conn._session_id == SESSION
        assert conn._reconnect_backoff == 5.0
        assert conn._last_rx_time == 100.0
        assert conn._heartbeat_timer == (conn._heartbeat_tick, 105.0)
        assert [item[0] for item in module.wire.received] == [
            MSG_HELLO, MSG_SESSION_CONFIRM, MSG_RUNTIME_SYNC, MSG_GET_SNAPSHOT]
        assert logger.messages == [
            ("info", "BMCU BMCU_1: connected on /dev/ttyACM0, firmware 1.0.4, "
                     "session 305441741")]

    def test_already_connected_does_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, module = _link(monkeypatch)
        conn.connect()
        assert len(module.ports) == 1
        assert len(module.wire.received) == 4
        assert logger.messages == []

    def test_missing_runtime_settings_refuse(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, module = _idle_link(monkeypatch, runtime_payload=None)
        with pytest.raises(BMCUError) as exc_info:
            conn.connect()
        assert str(exc_info.value) == "BMCU BMCU_1: runtime settings were not set before connect"
        assert module.ports == []
        assert conn.port_open is False
        assert logger.messages == []

    def test_missing_pyserial(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, _module = _idle_link(monkeypatch)
        monkeypatch.setitem(sys.modules, "serial", None)
        with pytest.raises(BMCUError) as exc_info:
            conn.connect()
        assert str(exc_info.value) == "pyserial not installed. Install with: pip install pyserial"
        assert conn.port_open is False
        assert logger.messages == []

    def test_a_failure_holding_the_lines_is_only_logged(
            self, monkeypatch: pytest.MonkeyPatch, _pyserial_open_sequence: _FakeTermios
            ) -> None:
        _pyserial_open_sequence.error = OSError(25, "Inappropriate ioctl for device")
        conn, _reactor, logger, _module = _idle_link(monkeypatch)
        conn.connect()
        assert conn.connected is True
        assert logger.messages == [
            ("debug", "BMCU BMCU_1: could not hold DTR/RTS or clear HUPCL: "
                      "[Errno 25] Inappropriate ioctl for device"),
            ("info", "BMCU BMCU_1: connected on /dev/ttyACM0, firmware 1.0.4, "
                     "session 305441741")]

    def test_the_settle_runs_after_the_port_is_open_and_before_the_handshake(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, module = _idle_link(monkeypatch)
        seen: List[Any] = []

        def settle(self: Any) -> None:
            seen.append((list(module.port.events)[-3:], list(module.wire.received),
                         dict(reactor.fd_callbacks)))
        monkeypatch.setattr(BMCUConnection, "_settle", settle)
        conn.connect()
        assert seen == [([("open",), ("setDTR", True), ("setRTS", False)], [], {})]
        assert conn.connected is True

    def test_the_real_settle_holds_the_handshake_back_on_the_reactor(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, module = _idle_link(monkeypatch)
        monkeypatch.setattr(BMCUConnection, "_settle", _REAL_SETTLE)
        conn.connect()
        assert reactor.pauses[0] == 101.5
        assert conn._last_rx_time == 101.5
        assert [item[0] for item in module.wire.received][:1] == [MSG_HELLO]

    def test_a_port_that_cannot_be_closed_still_reports_the_open_error(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)

        def fail(self: Any) -> None:
            raise OSError("reset failed")

        def no_close(self: Any) -> None:
            raise OSError("close failed")
        monkeypatch.setattr(FakeSerial, "reset_input_buffer", fail)
        monkeypatch.setattr(FakeSerial, "close", no_close)
        with pytest.raises(BMCUError) as exc_info:
            conn.connect()
        assert str(exc_info.value) == "Failed to open BMCU serial port /dev/ttyACM0: reset failed"

    def test_port_that_will_not_open(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, _module = _idle_link(monkeypatch, open_error=OSError("busy"))
        with pytest.raises(BMCUError) as exc_info:
            conn.connect()
        assert str(exc_info.value) == "Failed to open BMCU serial port /dev/ttyACM0: busy"
        assert conn._serial is None
        assert conn.port_open is False
        assert reactor.fd_callbacks == {}
        assert logger.messages == []

    def test_failed_handshake_closes_the_port_again(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        wire = BmcuWire()
        wire.refuse = {MSG_RUNTIME_SYNC: 5}
        conn, reactor, logger, module = _idle_link(monkeypatch, wire=wire)
        conn._reconnect_backoff = 20.0
        with pytest.raises(BMCUError) as exc_info:
            conn.connect()
        assert str(exc_info.value) == "BMCU BMCU_1: command rejected, error 5"
        assert module.port.closed is True
        assert conn._serial is None
        assert conn._fd_handle is None
        assert reactor.fd_callbacks == {}
        assert conn.port_open is False
        assert conn.connected is False
        assert conn._heartbeat_timer is None
        assert reactor.timers == []
        assert conn._reconnect_backoff == 20.0
        assert logger.messages == []

    def test_unsupported_firmware_closes_the_port_again(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, module = _idle_link(monkeypatch, wire=BmcuWire(firmware=(1, 0, 2)))
        with pytest.raises(BMCUError):
            conn.connect()
        assert module.port.closed is True
        assert conn.connected is False
        assert conn.hello == {}
        assert logger.messages == []


class TestBMCUConnectionHandshake:
    def _open(self, monkeypatch: pytest.MonkeyPatch, wire: Any = None) -> Any:
        conn, reactor, logger, module = _idle_link(monkeypatch, wire=wire)
        port = _open_port(conn, reactor, module)
        return conn, reactor, logger, module, port

    def test_runs_the_four_steps_and_keeps_their_results(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, module, _port = self._open(monkeypatch)
        conn._handshake()
        received = module.wire.received
        assert [item[0] for item in received] == [
            MSG_HELLO, MSG_SESSION_CONFIRM, MSG_RUNTIME_SYNC, MSG_GET_SNAPSHOT]
        assert [item[2] for item in received] == [1, 2, 3, 4]
        assert len(received[0][3]) == 4
        assert received[1][3] == SESSION.to_bytes(4, "little")
        assert received[2][3] == conn.runtime_payload
        assert received[3][3] == b""
        assert conn.hello["firmware"] == "1.0.4"
        assert conn.hello["session_id"] == SESSION
        assert conn._session_id == SESSION
        assert conn.status["present"] == [1, 1, 0, 0]
        assert [item["channel"] for item in conn.calibration] == [0, 1, 2, 3]
        assert conn.connected is False
        assert logger.messages == []

    def test_the_nonce_changes_between_handshakes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module, _port = self._open(monkeypatch)
        conn._handshake()
        conn._handshake()
        hellos = module.wire.sent(MSG_HELLO)
        assert len(hellos) == 2
        assert hellos[0][3] != hellos[1][3]

    def test_unsupported_firmware_stops_before_the_session_is_confirmed(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module, _port = self._open(
            monkeypatch, wire=BmcuWire(firmware=(1, 0, 2)))
        with pytest.raises(BMCUError) as exc_info:
            conn._handshake()
        assert str(exc_info.value) == (
            "BMCU BMCU_1: BMCU firmware 1.0.2 is not supported for operation; firmware "
            "1.0.4 is required. Flash BMCU-Klipper's firmware 1.0.4.")
        assert [item[0] for item in module.wire.received] == [MSG_HELLO]
        assert conn.hello == {}
        assert conn._session_id == 0

    def test_hello_is_given_three_seconds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        wire = BmcuWire()
        wire.silent = [MSG_HELLO]
        conn, reactor, _logger, _module, _port = self._open(monkeypatch, wire=wire)
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn._handshake()
        assert str(exc_info.value) == "BMCU BMCU_1: no reply to command 0x01 (id 1) within 3.0s"
        assert 103.0 <= reactor.monotonic() < 103.1

    def test_session_confirm_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        wire = BmcuWire()
        wire.refuse = {MSG_SESSION_CONFIRM: 3}
        conn, _reactor, _logger, module, _port = self._open(monkeypatch, wire=wire)
        with pytest.raises(BMCUError) as exc_info:
            conn._handshake()
        assert str(exc_info.value) == "BMCU BMCU_1: command rejected, error 3"
        assert [item[0] for item in module.wire.received] == [MSG_HELLO, MSG_SESSION_CONFIRM]
        assert conn.hello["session_id"] == SESSION

    def test_runtime_sync_is_given_fifteen_seconds(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        wire = BmcuWire()
        wire.silent = [MSG_RUNTIME_SYNC]
        conn, reactor, _logger, _module, _port = self._open(monkeypatch, wire=wire)
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn._handshake()
        assert str(exc_info.value) == "BMCU BMCU_1: no reply to command 0x34 (id 3) within 15.0s"
        assert 115.0 <= reactor.monotonic() < 115.1
        assert conn.status == {}

    def test_snapshot_is_given_three_seconds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        wire = BmcuWire()
        wire.silent = [MSG_GET_SNAPSHOT]
        conn, reactor, _logger, _module, _port = self._open(monkeypatch, wire=wire)
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn._handshake()
        assert str(exc_info.value) == "BMCU BMCU_1: no reply to command 0x07 (id 4) within 3.0s"
        assert 103.0 <= reactor.monotonic() < 103.1
        assert conn.status == {}
        assert conn.calibration == []


class TestBMCUConnectionCheckFirmware:
    NO = ("is not supported for operation; firmware 1.0.4 is required. Flash BMCU-Klipper's "
          "firmware 1.0.4.")

    def _check(self, monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> Any:
        conn, _reactor, logger, _module = _idle_link(monkeypatch)
        conn._check_firmware(parse_hello(hello_payload(**kwargs)))
        return logger

    def _refused(self, monkeypatch: pytest.MonkeyPatch, hello: Any) -> str:
        conn, _reactor, logger, _module = _idle_link(monkeypatch)
        with pytest.raises(BMCUError) as exc_info:
            conn._check_firmware(hello)
        assert logger.messages == []
        return str(exc_info.value)

    def test_the_required_firmware_passes_silently(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        logger = self._check(monkeypatch, firmware=(1, 0, 4))
        assert logger.messages == []

    def test_channel_count_is_checked_before_protocol_and_firmware(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        hello = parse_hello(hello_payload(channels=2, proto=2, firmware=(1, 0, 2)))
        assert self._refused(monkeypatch, hello) == (
            "BMCU BMCU_1: unsupported BMCU channel count 2; expected 4")

    def test_wrong_protocol_with_the_right_firmware_is_refused(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        hello = parse_hello(hello_payload(proto=2, firmware=(1, 0, 4)))
        assert self._refused(monkeypatch, hello) == (
            f"BMCU BMCU_1: BMCU protocol 2 / firmware 1.0.4 {self.NO}")

    def test_right_protocol_with_the_wrong_firmware_is_refused(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        hello = parse_hello(hello_payload(proto=1, firmware=(1, 0, 2)))
        assert self._refused(monkeypatch, hello) == (
            f"BMCU BMCU_1: BMCU firmware 1.0.2 {self.NO}")

    def test_blank_firmware_text_is_reported_as_unknown(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        hello = {"channels": 4, "protocol": 1, "firmware": "", "firmware_tuple": (0, 0, 0)}
        assert self._refused(monkeypatch, hello) == f"BMCU BMCU_1: BMCU firmware unknown {self.NO}"

    def test_blank_firmware_text_with_the_wrong_protocol(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        hello = {"channels": 4, "protocol": 3, "firmware": "", "firmware_tuple": (0, 0, 0)}
        assert self._refused(monkeypatch, hello) == (
            f"BMCU BMCU_1: BMCU protocol 3 / firmware unknown {self.NO}")


class TestBMCUConnectionDisconnect:
    def test_closes_everything_of_a_live_link(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, module = _link(monkeypatch)
        port = module.port
        timer = conn._heartbeat_timer
        calls: List[str] = []
        conn.disconnect_callback = lambda: calls.append("called")
        conn.disconnect()
        assert conn._ready is False
        assert conn._port_open is False
        assert conn._heartbeat_timer is None
        assert reactor.unregistered_timers == [timer]
        assert reactor.unregistered_fds == [{"fd": 7}]
        assert conn._fd_handle is None
        assert port.closed is True
        assert conn._serial is None
        assert calls == ["called"]
        assert logger.messages == [("info", "BMCU BMCU_1: disconnected")]

    def test_waiting_requests_fail_and_are_forgotten(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _link(monkeypatch)
        first = bmcu_module._PendingRequest(7, (MSG_ACK,), reactor.completion())
        second = bmcu_module._PendingRequest(8, (MSG_ACK,), reactor.completion())
        conn._pending = {7: first, 8: second}
        conn.disconnect()
        assert first.result == ("error", "BMCU BMCU_1: link closed")
        assert second.result == ("error", "BMCU BMCU_1: link closed")
        assert first.completion.completed is True
        assert conn._pending == {}

    def test_a_failing_callback_is_logged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, _module = _link(monkeypatch)

        def boom() -> None:
            raise RuntimeError("boom")
        conn.disconnect_callback = boom
        conn.disconnect()
        assert conn.connected is False
        assert logger.messages == [
            ("info", "BMCU BMCU_1: disconnected"),
            ("warning", "BMCU BMCU_1: disconnect callback failed: boom")]

    def test_a_link_that_never_finished_is_closed_silently(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, module = _idle_link(monkeypatch)
        port = _open_port(conn, reactor, module)
        calls: List[str] = []
        conn.disconnect_callback = lambda: calls.append("called")
        conn.disconnect()
        assert conn.port_open is False
        assert port.closed is True
        assert reactor.unregistered_fds == [{"fd": 7}]
        assert calls == []
        assert logger.messages == []

    def test_a_link_that_was_never_opened(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, _module = _idle_link(monkeypatch)
        conn.disconnect()
        assert reactor.unregistered_fds == []
        assert reactor.unregistered_timers == []
        assert conn._serial is None
        assert logger.messages == []

    def test_a_failing_fd_unregister_is_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, module = _link(monkeypatch)

        def boom(handle: Any) -> None:
            raise RuntimeError("gone")
        monkeypatch.setattr(reactor, "unregister_fd", boom)
        conn.disconnect()
        assert conn._fd_handle is None
        assert module.port.closed is True

    def test_a_failing_close_is_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, module = _link(monkeypatch)

        def boom() -> None:
            raise OSError("stuck")
        monkeypatch.setattr(module.port, "close", boom)
        conn.disconnect()
        assert conn._serial is None
        assert conn.connected is False
        assert logger.messages == [("info", "BMCU BMCU_1: disconnected")]


class TestBMCUConnectionLinkLost:
    def test_drops_the_link_and_schedules_a_reconnect(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, _module = _link(monkeypatch)
        conn._link_lost("read error: gone")
        assert logger.messages == _lost("BMCU_1", "read error: gone")
        assert conn.connected is False
        assert conn.port_open is False
        assert conn._reconnect_backoff == 7.5
        assert reactor.timers == [(conn._reconnect_tick, 105.0)]

    def test_without_reconnect_it_only_disconnects(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, _module = _link(monkeypatch)
        conn.reconnect_enabled = False
        conn._link_lost("read error: gone")
        assert logger.messages == _lost("BMCU_1", "read error: gone")[:2]
        assert conn.connected is False
        assert reactor.timers == []
        assert conn._reconnect_backoff == 5.0


class TestBMCUConnectionScheduleReconnect:
    def test_disabled_does_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, _module = _idle_link(monkeypatch)
        conn.reconnect_enabled = False
        conn.schedule_reconnect()
        assert reactor.timers == []
        assert conn._reconnect_timer is None
        assert conn._reconnect_backoff == 5.0
        assert logger.messages == []

    def test_first_attempt_waits_the_minimum(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, _module = _idle_link(monkeypatch)
        conn.schedule_reconnect()
        assert conn._reconnect_timer == (conn._reconnect_tick, 105.0)
        assert reactor.timers == [(conn._reconnect_tick, 105.0)]
        assert reactor.unregistered_timers == []
        assert conn._reconnect_backoff == 7.5
        assert logger.messages == [("info", "BMCU BMCU_1: reconnect in 5s")]

    def test_a_pending_timer_is_replaced_and_the_wait_grows(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, _module = _idle_link(monkeypatch)
        conn.schedule_reconnect()
        first = conn._reconnect_timer
        logger.messages.clear()
        conn.schedule_reconnect()
        assert reactor.unregistered_timers == [first]
        assert reactor.timers == [(conn._reconnect_tick, 107.5)]
        assert conn._reconnect_backoff == 11.25
        assert logger.messages == [("info", "BMCU BMCU_1: reconnect in 8s")]


class TestBMCUConnectionReconnectTick:
    def test_disabled_does_not_try(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, module = _idle_link(monkeypatch)
        conn.reconnect_enabled = False
        assert conn._reconnect_tick(200.0) == reactor.NEVER
        assert module.ports == []
        assert logger.messages == []

    def test_already_connected_does_not_try(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, module = _link(monkeypatch)
        calls: List[str] = []
        conn.reconnect_callback = lambda: calls.append("called")
        assert conn._reconnect_tick(200.0) == reactor.NEVER
        assert len(module.ports) == 1
        assert calls == []
        assert logger.messages == []

    def test_success_connects_and_calls_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, _module = _idle_link(monkeypatch)
        calls: List[str] = []
        conn.reconnect_callback = lambda: calls.append("called")
        assert conn._reconnect_tick(200.0) == reactor.NEVER
        assert conn.connected is True
        assert calls == ["called"]
        assert logger.messages == [
            ("info", "BMCU BMCU_1: connected on /dev/ttyACM0, firmware 1.0.4, "
                     "session 305441741")]

    def test_success_without_a_callback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _idle_link(monkeypatch)
        assert conn._reconnect_tick(200.0) == reactor.NEVER
        assert conn.connected is True

    def test_a_failing_callback_is_logged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, _module = _idle_link(monkeypatch)

        def boom() -> None:
            raise RuntimeError("boom")
        conn.reconnect_callback = boom
        assert conn._reconnect_tick(200.0) == reactor.NEVER
        assert conn.connected is True
        assert logger.messages == [
            ("info", "BMCU BMCU_1: connected on /dev/ttyACM0, firmware 1.0.4, session "
                     f"{SESSION}"),
            ("warning", "BMCU BMCU_1: reconnect callback failed: boom")]

    def test_failure_retries_later_with_a_growing_wait(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, _module = _idle_link(monkeypatch, open_error=OSError("nope"))
        calls: List[str] = []
        conn.reconnect_callback = lambda: calls.append("called")
        assert conn._reconnect_tick(200.0) == 205.0
        assert conn._reconnect_backoff == 7.5
        assert conn._reconnect_tick(300.0) == 307.5
        assert conn._reconnect_backoff == 11.25
        assert conn.connected is False
        assert calls == []
        message = ("warning", "BMCU BMCU_1: reconnect failed: Failed to open BMCU serial "
                              "port /dev/ttyACM0: nope")
        assert logger.messages == [message, message]

    def test_failure_wait_is_capped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch, open_error=OSError("nope"))
        conn._reconnect_backoff = 25.0
        assert conn._reconnect_tick(200.0) == 225.0
        assert conn._reconnect_backoff == 30.0
        assert conn._reconnect_tick(300.0) == 330.0
        assert conn._reconnect_backoff == 30.0


class TestBMCUConnectionStartHeartbeat:
    def test_registers_the_ping_timer(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _idle_link(monkeypatch)
        conn._start_heartbeat()
        assert conn._heartbeat_timer == (conn._heartbeat_tick, 105.0)
        assert reactor.timers == [(conn._heartbeat_tick, 105.0)]

    def test_a_running_timer_is_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _idle_link(monkeypatch)
        conn._start_heartbeat()
        first = conn._heartbeat_timer
        reactor.advance(3.0)
        conn._start_heartbeat()
        assert conn._heartbeat_timer is first
        assert reactor.timers == [(conn._heartbeat_tick, 105.0)]


class TestBMCUConnectionStopHeartbeat:

    def test_without_a_timer_nothing_happens(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _idle_link(monkeypatch)
        conn._stop_heartbeat()
        assert conn._heartbeat_timer is None
        assert reactor.unregistered_timers == []

    def test_a_failing_unregister_is_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _idle_link(monkeypatch)
        conn._start_heartbeat()

        def boom(timer: Any) -> None:
            raise RuntimeError("gone")
        monkeypatch.setattr(reactor, "unregister_timer", boom)
        conn._stop_heartbeat()
        assert conn._heartbeat_timer is None


class TestBMCUConnectionHeartbeatTick:
    def test_not_ready_stops_the_timer(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, module = _idle_link(monkeypatch)
        assert conn._heartbeat_tick(200.0) == reactor.NEVER
        assert module.ports == []
        assert logger.messages == []

    def test_pings_and_asks_again_in_five_seconds(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, module = _link(monkeypatch)
        cmd_id = conn._cmd_id
        assert conn._heartbeat_tick(103.0) == 108.0
        pings = module.wire.sent(MSG_PING)
        assert len(pings) == 1
        assert pings[0][2] == cmd_id
        assert conn.connected is True
        assert reactor.timers == [(conn._heartbeat_tick, 105.0)]
        assert logger.messages == []

    def test_longer_silence_drops_the_link(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, module = _link(monkeypatch)
        conn._last_rx_time = 100.0
        assert conn._heartbeat_tick(120.0) == reactor.NEVER
        assert module.wire.sent(MSG_PING) == []
        assert conn.connected is False
        assert logger.messages == _lost("BMCU_1", "no data for 20s")

    def test_a_ping_that_cannot_be_sent_stops_the_timer(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, module = _link(monkeypatch)
        conn._port_open = False
        assert conn._heartbeat_tick(103.0) == reactor.NEVER
        assert module.wire.sent(MSG_PING) == []
        assert logger.messages == []


# Sending and receiving

def _written(port: Any, index: int = -1) -> Any:
    """
    :return tuple: (msg_type, seq, cmd_id, payload) of a frame the driver wrote
    """
    return decode_packet(cobs_decode(port.written[index][1:-1]))


class TestAfcBMCUHooksAsAfcCallsThem:
    """AFC passes the running command to these hooks by keyword (AFC.py load_sequence and
    unload_sequence, AFC_functions.py calibrate_afc), so each must take it."""

    @pytest.mark.parametrize("hook, args", [
        ("unit_load_lane", ("cur_lane", "cur_extruder")),
        ("unit_unload_lane", ("cur_lane", "cur_extruder")),
        ("calibrate_lane", ("cur_lane", "tol")),
        ("calibrate_bowden", ("cur_lane", "dis", "tol")),
    ])
    def test_the_hook_binds_the_call_afc_makes(self, hook: str, args: Tuple[str, ...]) -> None:
        import inspect
        signature = inspect.signature(getattr(afcBMCU, hook))
        bound = signature.bind(object(), *args, gcmd="gcmd")
        assert bound.arguments["gcmd"] == "gcmd"

    def test_the_load_hook_binds_load_to_gears(self) -> None:
        import inspect
        signature = inspect.signature(afcBMCU.unit_load_lane)
        bound = signature.bind(object(), "cur_lane", "cur_extruder", load_to_gears=True,
                               gcmd="gcmd")
        assert bound.arguments["load_to_gears"] is True

    @pytest.mark.parametrize("hook", ["unit_load_lane", "unit_unload_lane", "calibrate_lane",
                                      "calibrate_bowden"])
    def test_the_hook_takes_what_the_base_unit_takes(self, hook: str) -> None:
        import inspect
        from extras.AFC_unit import afcUnit
        base = getattr(afcUnit, hook, None)
        if base is None:
            pytest.skip(f"afcUnit has no {hook}")
        ours = inspect.signature(getattr(afcBMCU, hook)).parameters
        for name in inspect.signature(base).parameters:
            assert name in ours, f"{hook} is missing AFC's parameter {name}"


class TestBMCUConnectionSend:
    def test_closed_port_refuses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, _module = _idle_link(monkeypatch)
        with pytest.raises(BMCUError) as exc_info:
            conn.send(MSG_PING)
        assert str(exc_info.value) == "BMCU BMCU_1 not connected"
        assert logger.messages == []

    def test_open_flag_without_a_port_refuses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        conn._port_open = True
        with pytest.raises(BMCUError) as exc_info:
            conn.send(MSG_PING)
        assert str(exc_info.value) == "BMCU BMCU_1 not connected"

    def test_a_port_with_the_open_flag_cleared_refuses(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        conn._port_open = False
        writes = len(module.port.written)
        with pytest.raises(BMCUError) as exc_info:
            conn.send(MSG_PING)
        assert str(exc_info.value) == "BMCU BMCU_1 not connected"
        assert len(module.port.written) == writes

    def test_allocates_the_command_id_and_the_sequence_number(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        flushes = module.port.flushes
        assert conn.send(MSG_PING, b"xy") == 5
        assert _written(module.port) == (MSG_PING, 4, 5, b"xy")
        assert conn._cmd_id == 6
        assert conn._seq == 5
        # Nothing waits for the port to drain.
        assert module.port.flushes == flushes
        assert conn._tx == b""
        assert conn._tx_timer is None

    def test_a_failed_write_drops_the_link(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, module = _link(monkeypatch)
        module.port.write_error = OSError("gone")
        with pytest.raises(BMCUError) as exc_info:
            conn.send(MSG_PING)
        assert str(exc_info.value) == "BMCU BMCU_1: write failed: gone"
        assert logger.messages == _lost("BMCU_1", "write failed: gone")
        assert conn.connected is False
        assert reactor.timers == [(conn._reconnect_tick, 105.0)]

    def test_a_full_port_keeps_the_frame_and_does_not_wait(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, module = _link(monkeypatch)
        writes = len(module.port.written)
        module.port.write_limit = 0
        conn.send(MSG_PING, b"xy")
        assert len(module.port.written) == writes
        assert conn._tx_timer == (conn._tx_tick, pytest.approx(100.005))
        assert conn._tx_timer in reactor.timers
        assert reactor.pauses == []
        assert logger.messages == []

    def test_frames_queued_behind_a_full_port_go_out_in_order_on_one_timer(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, module = _link(monkeypatch)
        writes = len(module.port.written)
        module.port.write_limit = 0
        conn.send(MSG_PING, b"a")
        timer = conn._tx_timer
        conn.send(MSG_PING, b"b")
        assert conn._tx_timer is timer
        assert conn._tx_tick(100.005) == pytest.approx(100.010)
        module.port.write_limit = None
        assert conn._tx_tick(100.010) == reactor.NEVER
        assert module.port.written[writes:] == [
            encode_packet(MSG_PING, 4, 5, b"a") + encode_packet(MSG_PING, 5, 6, b"b")]
        assert conn._tx == b""
        assert conn._tx_timer is None
        assert timer in reactor.unregistered_timers

    def test_a_port_that_reads_writable_but_takes_nothing_is_retried(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        monkeypatch.setattr(module.port, "write", lambda data: 0)
        conn.send(MSG_PING)
        assert conn._tx == encode_packet(MSG_PING, 4, 5, b"")
        assert conn._tx_timer is not None

    def test_a_port_that_takes_nothing_for_too_long_drops_the_link(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, module = _link(monkeypatch)
        module.port.write_limit = 0
        conn.send(MSG_PING)
        assert conn._tx_tick(100.5) == pytest.approx(100.505)
        assert conn._tx_tick(100.51) == reactor.NEVER
        assert logger.messages == _lost("BMCU_1", "port took no data for 0.5s")
        assert conn.connected is False
        assert conn._tx == b""
        assert conn._tx_timer is None

    def test_progress_restarts_the_stall_clock(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, module = _link(monkeypatch)
        module.port.write_limit = 0
        conn.send(MSG_PING)
        reactor.advance(0.4)
        monkeypatch.setattr(module.port, "write", lambda data: 1)
        monkeypatch.setattr(conn, "_port_writable",
                            iter([True, False, False]).__next__)
        assert conn._tx_tick(100.4) == pytest.approx(100.405)
        assert conn._tx_tick(100.8) == pytest.approx(100.805)
        assert logger.messages == []

    def test_a_failed_retry_drops_the_link(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, module = _link(monkeypatch)
        module.port.write_limit = 0
        conn.send(MSG_PING)
        module.port.write_limit = None
        module.port.write_error = OSError("gone")
        assert conn._tx_tick(100.005) == reactor.NEVER
        assert logger.messages == _lost("BMCU_1", "write failed: gone")
        assert conn._tx_timer is None

    def test_a_retry_after_the_port_closed_stops(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, module = _link(monkeypatch)
        module.port.write_limit = 0
        conn.send(MSG_PING)
        timer = conn._tx_timer
        conn._port_open = False
        assert conn._tx_tick(100.005) == reactor.NEVER
        assert conn._tx_timer is None
        conn._port_open = True
        conn._serial = None
        conn._tx_timer = timer
        assert conn._tx_tick(100.005) == reactor.NEVER
        assert conn._tx_timer is None

    def test_a_disconnect_drops_what_was_queued(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, module = _link(monkeypatch)
        module.port.write_limit = 0
        conn.send(MSG_PING)
        timer = conn._tx_timer
        conn.disconnect()
        assert conn._tx == b""
        assert conn._tx_timer is None
        assert timer in reactor.unregistered_timers

    def test_the_port_is_asked_without_waiting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        asked: List[Any] = []

        class Select:
            def select(self, *args: Any) -> Any:
                asked.append(args)
                return [], [], []
        monkeypatch.setattr(bmcu_module, "select", Select())
        assert conn._port_writable() is False
        assert asked == [([], [module.port.fileno()], [], 0)]


class TestBMCUConnectionRequest:
    def test_closed_port_refuses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        with pytest.raises(BMCUError) as exc_info:
            conn.request(MSG_PING)
        assert str(exc_info.value) == "BMCU BMCU_1 not connected"
        assert conn._pending == {}

    def test_returns_the_ack_and_forgets_the_request(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, module = _link(monkeypatch)
        result = conn.request(MSG_RESET_ERROR, b"")
        assert result == {"ok": True, "error": 0}
        assert _written(module.port) == (MSG_RESET_ERROR, 4, 5, b"")
        assert conn._pending == {}
        assert conn._cmd_id == 6
        assert logger.messages == []

    def test_returns_the_reply_type_that_was_expected(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _link(monkeypatch)
        result = conn.request(MSG_GET_STATUS, b"", (MSG_STATUS,))
        assert result["present"] == [1, 1, 0, 0]
        assert result is conn.status

    def test_a_reply_of_another_type_does_not_answer_it(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _link(monkeypatch)
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn.request(MSG_GET_STATUS, b"", (MSG_SNAPSHOT,), 0.5)
        assert str(exc_info.value) == "BMCU BMCU_1: no reply to command 0x03 (id 5) within 0.5s"

    def test_silence_times_out_after_the_default_two_seconds(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, module = _link(monkeypatch)
        module.wire.silent = [MSG_PING]
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn.request(MSG_PING)
        assert str(exc_info.value) == "BMCU BMCU_1: no reply to command 0x02 (id 5) within 2.0s"
        assert 102.0 <= reactor.monotonic() < 102.1
        assert conn._pending == {}

    def test_a_refused_command_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.refuse = {MSG_RESET_ERROR: 9}
        with pytest.raises(BMCUError) as exc_info:
            conn.request(MSG_RESET_ERROR)
        assert type(exc_info.value) is BMCUError
        assert str(exc_info.value) == "BMCU BMCU_1: command rejected, error 9"
        assert conn._pending == {}

    def test_an_error_frame_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.raise_error = {MSG_RESET_ERROR: 35}
        with pytest.raises(BMCUError) as exc_info:
            conn.request(MSG_RESET_ERROR)
        assert str(exc_info.value) == "BMCU BMCU_1: error 35 on channel 0 (details 0)"

    def test_a_failed_write_raises_and_forgets_the_request(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, module = _link(monkeypatch)
        module.port.write_error = OSError("gone")
        with pytest.raises(BMCUError) as exc_info:
            conn.request(MSG_PING)
        assert str(exc_info.value) == "BMCU BMCU_1: write failed: gone"
        assert conn._pending == {}
        assert logger.messages == _lost("BMCU_1", "write failed: gone")

    def test_a_dropped_link_fails_the_waiting_request(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, module = _link(monkeypatch)
        module.wire.silent = [MSG_PING]
        reactor.idle_hooks.append(conn.disconnect)
        with pytest.raises(BMCUError) as exc_info:
            conn.request(MSG_PING)
        assert str(exc_info.value) == "BMCU BMCU_1: link closed"
        assert conn._pending == {}


def _feed(module: Any, *frames: bytes) -> None:
    """
    Queue unsolicited frames on the open port.
    """
    module.port.unsolicited.extend(frames)


class TestBMCUConnectionHandleRead:
    def test_without_a_port_nothing_happens(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, _module = _idle_link(monkeypatch)
        conn._handle_read(150.0)
        assert conn._last_rx_time == 0.0
        assert logger.messages == []

    def test_a_read_error_drops_the_link(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, module = _link(monkeypatch)
        module.port.read_error = OSError("bad")
        conn._handle_read(150.0)
        assert conn.connected is False
        assert conn._last_rx_time == 100.0
        assert logger.messages == _lost("BMCU_1", "read error: bad")

    def test_data_stamps_the_time_and_updates_the_status(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, module = _link(monkeypatch)
        _feed(module, frame(MSG_STATUS, 10, 0, status_payload(buffer_pct=[11, 22, 33, 44])))
        conn._handle_read(150.0)
        assert conn._last_rx_time == 150.0
        assert conn.status["buffer_pct"] == [11, 22, 33, 44]
        assert logger.messages == []

    def test_every_frame_of_one_read_is_handled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        seen: List[Any] = []
        conn.status_callback = lambda status: seen.append(status["buffer_pct"][0])
        _feed(module, frame(MSG_STATUS, 10, 0, status_payload(buffer_pct=[11, 0, 0, 0])),
              frame(MSG_STATUS, 11, 0, status_payload(buffer_pct=[22, 0, 0, 0])))
        conn._handle_read(150.0)
        assert seen == [11, 22]
        assert conn._last_rx_seq == 11

    def test_a_rejected_frame_is_logged_and_the_next_still_runs(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, module = _link(monkeypatch)
        _feed(module, frame(MSG_STATUS, 10, 0, b"abc"),
              frame(MSG_STATUS, 11, 0, status_payload(buffer_pct=[33, 0, 0, 0])))
        conn._handle_read(150.0)
        assert conn.status["buffer_pct"] == [33, 0, 0, 0]
        assert conn.connected is True
        assert logger.messages == [
            ("warning", "BMCU BMCU_1: rejected packet 0x90: invalid status payload length 3")]

    def test_reads_in_chunks_of_up_to_4096_bytes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        sizes: List[int] = []
        original = module.port.read

        def read(size: int = 1) -> bytes:
            sizes.append(size)
            return original(size)
        monkeypatch.setattr(module.port, "read", read)
        conn._handle_read(150.0)
        assert sizes == [4096]


class TestBMCUConnectionComplete:
    def _pending(self, conn: BMCUConnection, reactor: BmcuReactor, cmd_id: int = 9) -> Any:
        pending = bmcu_module._PendingRequest(cmd_id, (MSG_STATUS, MSG_PONG),
                                              reactor.completion())
        conn._pending[cmd_id] = pending
        return pending

    def test_an_expected_reply_completes_the_request(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _link(monkeypatch)
        pending = self._pending(conn, reactor)
        conn._complete(9, MSG_PONG, b"pong")
        assert pending.result == ("ok", b"pong")
        assert pending.completion.completed is True

    def test_another_reply_type_leaves_it_waiting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _link(monkeypatch)
        pending = self._pending(conn, reactor)
        conn._complete(9, MSG_ACK, {"ok": True})
        assert pending.result is None
        assert pending.completion.completed is False

    def test_another_command_id_leaves_it_waiting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _link(monkeypatch)
        pending = self._pending(conn, reactor)
        conn._complete(10, MSG_PONG, b"pong")
        assert pending.result is None


class TestBMCUConnectionNotifyStatus:
    def test_without_a_callback_nothing_happens(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, _module = _link(monkeypatch)
        conn._notify_status(_status())
        assert logger.messages == []

    def test_calls_the_callback_with_the_status(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, _module = _link(monkeypatch)
        seen: List[Any] = []
        conn.status_callback = seen.append
        status = _status()
        conn._notify_status(status)
        assert seen == [status]
        assert seen[0] is status
        assert logger.messages == []

    def test_a_failing_callback_is_logged_with_its_traceback(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, _module = _link(monkeypatch)

        def boom(status: Any) -> None:
            raise RuntimeError("boom")
        conn.status_callback = boom
        monkeypatch.setattr(bmcu_module.traceback, "format_exc", lambda: "TRACE")
        conn._notify_status(_status())
        assert logger.messages == [("error", "BMCU BMCU_1: status callback error: boom\nTRACE")]


class TestBMCUConnectionHandlePacket:
    def _pending(self, conn: BMCUConnection, reactor: BmcuReactor, expected: Any,
                 cmd_id: int = 9) -> Any:
        pending = bmcu_module._PendingRequest(cmd_id, expected, reactor.completion())
        conn._pending[cmd_id] = pending
        return pending

    def test_hello_ack_completes_the_request_whatever_the_sequence(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _link(monkeypatch)
        pending = self._pending(conn, reactor, (MSG_HELLO_ACK,))
        conn._last_rx_seq = 100
        conn._handle_packet(MSG_HELLO_ACK, 3, 9, hello_payload())
        assert conn._last_rx_seq == 3
        assert pending.result is not None
        assert pending.result[0] == "ok"
        assert pending.result[1]["firmware"] == "1.0.4"
        assert pending.result[1]["session_id"] == SESSION

    def test_bad_hello_ack_is_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _link(monkeypatch)
        conn._last_rx_seq = 100
        with pytest.raises(ValueError, match="^invalid hello length$"):
            conn._handle_packet(MSG_HELLO_ACK, 3, 9, b"short")
        assert conn._last_rx_seq == 100

    def test_a_replayed_frame_is_dropped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _link(monkeypatch)
        pending = self._pending(conn, reactor, (MSG_ACK,))
        conn._last_rx_seq = 50
        conn._handle_packet(MSG_ACK, 50, 9, ack_payload(9))
        assert pending.result is None
        conn._handle_packet(MSG_STATUS, 49, 0, status_payload(buffer_pct=[1, 1, 1, 1]))
        assert conn.status["buffer_pct"] == [50, 50, 50, 50]
        assert conn._last_rx_seq == 50

    def test_a_status_counts_the_status_revision(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _link(monkeypatch)
        revision = conn.status_revision
        conn._handle_packet(MSG_STATUS, 60, 0, status_payload())
        assert conn.status_revision == revision + 1

    def test_a_snapshot_counts_the_status_revision(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _link(monkeypatch)
        revision = conn.status_revision
        conn._handle_packet(MSG_SNAPSHOT, 60, 0, snapshot_payload())
        assert conn.status_revision == revision + 1

    def test_a_refused_status_leaves_the_revision(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _link(monkeypatch)
        revision = conn.status_revision
        conn._last_rx_seq = 50
        conn._handle_packet(MSG_STATUS, 49, 0, status_payload())
        assert conn.status_revision == revision

    def test_ack_refused_fails_the_request(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _link(monkeypatch)
        pending = self._pending(conn, reactor, (MSG_ACK,))
        conn._handle_packet(MSG_ACK, 10, 9, ack_payload(9, False, 7))
        assert pending.result == ("error", "BMCU BMCU_1: command rejected, error 7")

    def test_ack_with_another_id_is_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _link(monkeypatch)
        pending = self._pending(conn, reactor, (MSG_ACK,))
        with pytest.raises(ValueError, match="^ACK command id mismatch$"):
            conn._handle_packet(MSG_ACK, 10, 9, ack_payload(8))
        assert pending.result is None

    def test_ack_nobody_waits_for_is_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, _module = _link(monkeypatch)
        conn._handle_packet(MSG_ACK, 10, 9, ack_payload(9))
        assert conn._pending == {}
        assert logger.messages == []

    def test_error_fails_the_waiting_request(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, _module = _link(monkeypatch)
        pending = self._pending(conn, reactor, (MSG_ACK,))
        conn._handle_packet(MSG_ERROR, 10, 9, error_payload(2, 35, 1234))
        assert pending.result == ("error", "BMCU BMCU_1: error 35 on channel 2 (details 1234)")
        assert logger.messages == []

    def test_error_nobody_waits_for_is_logged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, _module = _link(monkeypatch)
        conn._handle_packet(MSG_ERROR, 10, 0, error_payload(1, 36, 5))
        assert logger.messages == [
            ("debug", "BMCU BMCU_1: error 36 on channel 1 (details 5)")]

    def test_status_is_kept_completed_and_announced(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _link(monkeypatch)
        pending = self._pending(conn, reactor, (MSG_STATUS,))
        seen: List[Any] = []
        conn.status_callback = seen.append
        conn._handle_packet(MSG_STATUS, 10, 9, status_payload(buffer_pct=[7, 8, 9, 10]))
        assert conn.status["buffer_pct"] == [7, 8, 9, 10]
        assert pending.result == ("ok", conn.status)
        assert seen == [conn.status]

    def test_status_of_another_session_drops_the_link(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, _module = _link(monkeypatch)
        seen: List[Any] = []
        conn.status_callback = seen.append
        conn._handle_packet(MSG_STATUS, 10, 0, status_payload(session=SESSION + 1,
                                                              buffer_pct=[7, 8, 9, 10]))
        assert conn.status["buffer_pct"] == [50, 50, 50, 50]
        assert seen == []
        assert conn.connected is False
        assert logger.messages == _lost("BMCU_1", "session changed without a new HELLO")

    def test_status_is_accepted_when_no_session_is_known(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, _module = _idle_link(monkeypatch)
        assert conn._session_id == 0
        conn._handle_packet(MSG_STATUS, 10, 0, status_payload(session=SESSION + 1,
                                                              buffer_pct=[7, 8, 9, 10]))
        assert conn.status["buffer_pct"] == [7, 8, 9, 10]
        assert logger.messages == []

    def test_status_of_the_same_session_is_accepted(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _link(monkeypatch)
        conn._handle_packet(MSG_STATUS, 10, 0, status_payload(buffer_pct=[7, 8, 9, 10]))
        assert conn.status["buffer_pct"] == [7, 8, 9, 10]
        assert conn.connected is True

    def test_op_result_is_kept_and_completes_the_request(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _link(monkeypatch)
        pending = self._pending(conn, reactor, (MSG_ACK, MSG_OP_RESULT))
        payload = op_result_payload(9, OP_FEED_DISTANCE, 2, OP_STATE_FAILED, 5, 100.0, 40.0)
        conn._handle_packet(MSG_OP_RESULT, 10, 9, payload)
        assert conn.last_op == parse_op_result(payload)
        assert conn.last_op["reason"] == "buffer_limit"
        assert pending.result == ("ok", conn.last_op)

    def test_calibration_replaces_that_channels_record(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _link(monkeypatch)
        pending = self._pending(conn, reactor, (MSG_CALIBRATION,))
        payload = calibration_payload(2, valid=False)
        conn._handle_packet(MSG_CALIBRATION, 10, 9, payload)
        record = parse_calibration(payload)
        assert len(conn.calibration) == 4
        assert conn.calibration[2] == record
        assert conn.calibration[2]["valid"] is False
        assert [item["valid"] for item in conn.calibration] == [True, True, False, True]
        assert pending.result == ("ok", record)

    def test_calibration_is_not_stored_without_a_full_snapshot(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _idle_link(monkeypatch)
        pending = self._pending(conn, reactor, (MSG_CALIBRATION,))
        payload = calibration_payload(2)
        conn._handle_packet(MSG_CALIBRATION, 10, 9, payload)
        assert conn.calibration == []
        assert pending.result == ("ok", parse_calibration(payload))

    def test_slot_info_completes_the_request(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _link(monkeypatch)
        pending = self._pending(conn, reactor, (MSG_SLOT_INFO,))
        conn._handle_packet(MSG_SLOT_INFO, 10, 9, pack_slot(1, "FF8000", "Sun", 190, 230, "PLA"))
        assert pending.result == ("ok", {
            "channel": 1, "color": "FF8000", "temperature_min": 190, "temperature_max": 230,
            "name": "Sun", "material": "PLA"})

    @pytest.mark.parametrize("msg_type", [MSG_PONG, MSG_CAPS, MSG_CONFIG_VAL, MSG_NVM_DATA])
    def test_raw_replies_hand_over_the_payload(
            self, monkeypatch: pytest.MonkeyPatch, msg_type: int) -> None:
        conn, reactor, logger, _module = _link(monkeypatch)
        pending = self._pending(conn, reactor, (msg_type,))
        conn._handle_packet(msg_type, 10, 9, b"\x01\x02")
        assert pending.result == ("ok", b"\x01\x02")
        assert logger.messages == []

    def test_a_jam_is_a_warning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, _module = _link(monkeypatch)
        conn._handle_packet(MSG_JAM, 10, 0, b"\x01\xab")
        assert logger.messages == [("warning", "BMCU BMCU_1: jam reported (01ab)")]

    @pytest.mark.parametrize("msg_type, text", [(MSG_STATE_CHANGED, "0xA0"),
                                                (MSG_MOTION_DONE, "0xA1")])
    def test_state_events_are_debug_lines(
            self, monkeypatch: pytest.MonkeyPatch, msg_type: int, text: str) -> None:
        conn, _reactor, logger, _module = _link(monkeypatch)
        conn._handle_packet(msg_type, 10, 0, b"\x0a\x0b")
        assert logger.messages == [("debug", f"BMCU BMCU_1: event {text} 0a0b")]

    def test_an_unknown_message_is_a_debug_line(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, _module = _link(monkeypatch)
        conn._handle_packet(0x77, 10, 0, b"")
        assert logger.messages == [("debug", "BMCU BMCU_1: unknown message 0x77")]


# Commands

def _sent_last(module: Any) -> Any:
    """
    :return tuple: the last frame the firmware model received
    """
    return module.wire.received[-1]


class TestBMCUConnectionRefresh:
    def test_returns_and_keeps_the_fresh_status(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.buffer_pct = [10, 20, 30, 40]
        status = conn.refresh()
        assert status["buffer_pct"] == [10, 20, 30, 40]
        assert conn.status is status
        assert _sent_last(module)[0] == MSG_GET_STATUS
        assert _sent_last(module)[3] == b""

    def test_announces_the_status(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _link(monkeypatch)
        seen: List[Any] = []
        conn.status_callback = seen.append
        status = conn.refresh()
        assert seen == [status]

    def test_waits_one_second(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, module = _link(monkeypatch)
        module.wire.silent = [MSG_GET_STATUS]
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn.refresh()
        assert str(exc_info.value) == "BMCU BMCU_1: no reply to command 0x03 (id 5) within 1.0s"
        assert 101.0 <= reactor.monotonic() < 101.1


class TestBMCUConnectionSetMotion:
    def test_sends_channel_and_motion(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        assert conn.set_motion(2, MOTION_ON_USE) is None
        assert _sent_last(module)[0] == MSG_SET_MOTION
        assert _sent_last(module)[3] == bytes([2, 3])
        assert module.wire.motion == [0, 0, 3, 0]

    def test_waits_one_second(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, module = _link(monkeypatch)
        module.wire.silent = [MSG_SET_MOTION]
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn.set_motion(0, MOTION_IDLE)
        assert str(exc_info.value) == "BMCU BMCU_1: no reply to command 0x10 (id 5) within 1.0s"
        assert 101.0 <= reactor.monotonic() < 101.1

    def test_a_refusal_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.refuse = {MSG_SET_MOTION: 4}
        with pytest.raises(BMCUError) as exc_info:
            conn.set_motion(0, MOTION_ON_USE)
        assert str(exc_info.value) == "BMCU BMCU_1: command rejected, error 4"


class TestBMCUConnectionMarkLoaded:
    def test_sends_the_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.motion[1] = MOTION_ON_USE
        assert conn.mark_loaded(1) is None
        assert _sent_last(module)[0] == MSG_MARK_LOADED
        assert _sent_last(module)[3] == bytes([1])
        assert module.wire.route == [0, 1, 0, 0]
        assert module.wire.motion == [0, 0, 0, 0]

    def test_waits_one_second(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, module = _link(monkeypatch)
        module.wire.silent = [MSG_MARK_LOADED]
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn.mark_loaded(1)
        assert str(exc_info.value) == "BMCU BMCU_1: no reply to command 0x1B (id 5) within 1.0s"
        assert 101.0 <= reactor.monotonic() < 101.1

    def test_a_refusal_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.refuse = {MSG_MARK_LOADED: 2}
        with pytest.raises(BMCUError) as exc_info:
            conn.mark_loaded(1)
        assert str(exc_info.value) == "BMCU BMCU_1: command rejected, error 2"


class TestBMCUConnectionMarkUnloaded:
    def test_sends_the_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.route[3] = ROUTE_LOADED
        module.wire.motion[3] = MOTION_ON_USE
        assert conn.mark_unloaded(3) is None
        assert _sent_last(module)[0] == MSG_MARK_UNLOADED
        assert _sent_last(module)[3] == bytes([3])
        assert module.wire.route == [0, 0, 0, 0]
        assert module.wire.motion == [0, 0, 0, 0]

    def test_waits_one_second(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, module = _link(monkeypatch)
        module.wire.silent = [MSG_MARK_UNLOADED]
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn.mark_unloaded(3)
        assert str(exc_info.value) == "BMCU BMCU_1: no reply to command 0x1A (id 5) within 1.0s"
        assert 101.0 <= reactor.monotonic() < 101.1

    def test_a_refusal_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.refuse = {MSG_MARK_UNLOADED: 2}
        with pytest.raises(BMCUError) as exc_info:
            conn.mark_unloaded(3)
        assert str(exc_info.value) == "BMCU BMCU_1: command rejected, error 2"


class TestBMCUConnectionStopAll:
    def test_sends_an_empty_stop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.motion = [3, 0, 5, 1]
        assert conn.stop_all() is None
        assert _sent_last(module)[0] == MSG_STOP_ALL
        assert _sent_last(module)[3] == b""
        assert module.wire.motion == [0, 0, 0, 0]

    def test_waits_one_second(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, module = _link(monkeypatch)
        module.wire.silent = [MSG_STOP_ALL]
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn.stop_all()
        assert str(exc_info.value) == "BMCU BMCU_1: no reply to command 0x50 (id 5) within 1.0s"
        assert 101.0 <= reactor.monotonic() < 101.1

    def test_a_refusal_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.refuse = {MSG_STOP_ALL: 1}
        with pytest.raises(BMCUError) as exc_info:
            conn.stop_all()
        assert str(exc_info.value) == "BMCU BMCU_1: command rejected, error 1"


class TestBMCUConnectionResetError:
    def test_sends_an_empty_reset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        assert conn.reset_error() is None
        assert _sent_last(module)[0] == MSG_RESET_ERROR
        assert _sent_last(module)[3] == b""

    def test_waits_one_second(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, module = _link(monkeypatch)
        module.wire.silent = [MSG_RESET_ERROR]
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn.reset_error()
        assert str(exc_info.value) == "BMCU BMCU_1: no reply to command 0x51 (id 5) within 1.0s"
        assert 101.0 <= reactor.monotonic() < 101.1

    def test_a_refusal_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.refuse = {MSG_RESET_ERROR: 1}
        with pytest.raises(BMCUError) as exc_info:
            conn.reset_error()
        assert str(exc_info.value) == "BMCU BMCU_1: command rejected, error 1"


class TestBMCUConnectionAbortOperation:
    def test_sends_an_empty_abort(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        assert conn.abort_operation() is None
        assert _sent_last(module)[0] == MSG_ABORT_OP
        assert _sent_last(module)[3] == b""

    def test_aborts_a_running_operation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        op_id = conn.start_feed(MSG_FEED_DISTANCE, 0, 100.0, 90, 20000)
        assert module.wire.running_op is not None
        conn.abort_operation()
        assert module.wire.running_op is None
        assert conn.last_op["op_id"] == op_id
        assert conn.last_op["state"] == OP_STATE_ABORTED

    def test_waits_one_second(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, module = _link(monkeypatch)
        module.wire.silent = [MSG_ABORT_OP]
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn.abort_operation()
        assert str(exc_info.value) == "BMCU BMCU_1: no reply to command 0x16 (id 5) within 1.0s"
        assert 101.0 <= reactor.monotonic() < 101.1

    def test_a_refusal_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.refuse = {MSG_ABORT_OP: 1}
        with pytest.raises(BMCUError) as exc_info:
            conn.abort_operation()
        assert str(exc_info.value) == "BMCU BMCU_1: command rejected, error 1"


class TestBMCUConnectionQueryOperation:
    def _finished(self, conn: BMCUConnection, module: Any) -> int:
        op_id = conn.start_feed(MSG_FEED_DISTANCE, 1, 100.0, 90, 20000)
        module.wire.finish_op(OP_STATE_DONE, 1, 99.0)
        return op_id

    def test_returns_the_result_record(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        op_id = self._finished(conn, module)
        result = conn.query_operation(op_id)
        assert result["op_id"] == op_id
        assert result["state"] == OP_STATE_DONE
        assert result["measured_mm"] == 99.0
        assert result["reason"] == "target"
        assert _sent_last(module)[0] == MSG_GET_OP_RESULT
        assert _sent_last(module)[3] == op_id.to_bytes(4, "little")
        assert conn.last_op == result

    def test_default_wait_is_one_second(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _link(monkeypatch)
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn.query_operation(999)
        assert str(exc_info.value) == "BMCU BMCU_1: no reply to command 0x06 (id 5) within 1.0s"
        assert 101.0 <= reactor.monotonic() < 101.1


class TestBMCUConnectionRuntimeSync:
    def test_sends_the_stored_settings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        stored = conn.runtime_payload
        assert conn.runtime_sync() is None
        assert _sent_last(module)[0] == MSG_RUNTIME_SYNC
        assert _sent_last(module)[3] == stored
        assert module.wire.runtime_payloads[-1] == stored

    def test_sends_given_settings_and_keeps_the_stored_ones(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        stored = conn.runtime_payload
        other = bmcu_module.pack_runtime_sync(90, 60.0, 60.0, 10.0, 30000.0, 40, [150.0] * 4,
                                              [100.0] * 4, (1, 2, 3))
        assert other != stored
        conn.runtime_sync(other)
        assert _sent_last(module)[3] == other
        assert conn.runtime_payload == stored

    def test_no_settings_at_all_refuses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        conn.runtime_payload = None
        sent = len(module.wire.received)
        with pytest.raises(BMCUError) as exc_info:
            conn.runtime_sync()
        assert str(exc_info.value) == "BMCU BMCU_1: runtime settings were not set"
        assert len(module.wire.received) == sent

    def test_waits_fifteen_seconds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, module = _link(monkeypatch)
        module.wire.silent = [MSG_RUNTIME_SYNC]
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn.runtime_sync()
        assert str(exc_info.value) == "BMCU BMCU_1: no reply to command 0x34 (id 5) within 15.0s"
        assert 115.0 <= reactor.monotonic() < 115.1

    def test_a_refusal_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.refuse = {MSG_RUNTIME_SYNC: 6}
        with pytest.raises(BMCUError) as exc_info:
            conn.runtime_sync()
        assert str(exc_info.value) == "BMCU BMCU_1: command rejected, error 6"


# Operations

class TestBMCUConnectionStartOperation:
    def test_closed_port_refuses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        with pytest.raises(BMCUError) as exc_info:
            conn.start_operation(MSG_CHANNEL_RETRACT, bytes([0]), "channel retract")
        assert str(exc_info.value) == "BMCU BMCU_1 not connected"
        assert conn._pending == {}

    def test_returns_the_command_id_as_the_operation_id(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, module = _link(monkeypatch)
        op_id = conn.start_operation(MSG_CHANNEL_RETRACT, bytes([2]), "channel retract")
        assert op_id == 5
        assert _sent_last(module) == (MSG_CHANNEL_RETRACT, 4, 5, bytes([2]))
        assert module.wire.running_op is not None
        assert module.wire.running_op["op_id"] == 5
        assert conn._pending == {}
        assert conn._cmd_id == 6
        assert logger.messages == []

    def test_a_result_that_arrives_at_once_is_kept(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.op_script = [{"state": OP_STATE_FAILED, "reason": 7}]
        op_id = conn.start_operation(MSG_CHANNEL_RETRACT, bytes([2]), "channel retract")
        assert conn.last_op["op_id"] == op_id
        assert conn.last_op["state"] == OP_STATE_FAILED
        assert conn.last_op["reason"] == "busy"

    def test_an_op_result_alone_also_answers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.silent = [MSG_CHANNEL_RETRACT]
        payload = op_result_payload(5, 6, 2, OP_STATE_FAILED, 7, 0.0, 0.0)
        _feed(module, frame(MSG_OP_RESULT, 50, 5, payload))
        assert conn.start_operation(MSG_CHANNEL_RETRACT, bytes([2]), "channel retract") == 5
        assert conn.last_op["reason"] == "busy"
        assert conn._pending == {}

    def test_no_answer_times_out_after_two_seconds(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, module = _link(monkeypatch)
        module.wire.silent = [MSG_CHANNEL_RETRACT]
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn.start_operation(MSG_CHANNEL_RETRACT, bytes([2]), "channel retract")
        assert str(exc_info.value) == "BMCU BMCU_1: channel retract start was not acknowledged"
        assert 102.0 <= reactor.monotonic() < 102.1
        assert conn._pending == {}

    def test_a_refusal_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.refuse = {MSG_CHANNEL_RETRACT: 6}
        with pytest.raises(BMCUError) as exc_info:
            conn.start_operation(MSG_CHANNEL_RETRACT, bytes([2]), "channel retract")
        assert type(exc_info.value) is BMCUError
        assert str(exc_info.value) == "BMCU BMCU_1: command rejected, error 6"
        assert conn._pending == {}

    def test_an_error_frame_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.raise_error = {MSG_CHANNEL_RETRACT: 35}
        with pytest.raises(BMCUError) as exc_info:
            conn.start_operation(MSG_CHANNEL_RETRACT, bytes([2]), "channel retract")
        assert str(exc_info.value) == "BMCU BMCU_1: error 35 on channel 0 (details 0)"

    def test_a_failed_write_raises_and_forgets_the_request(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, module = _link(monkeypatch)
        module.port.write_error = OSError("gone")
        with pytest.raises(BMCUError) as exc_info:
            conn.start_operation(MSG_CHANNEL_RETRACT, bytes([2]), "channel retract")
        assert str(exc_info.value) == "BMCU BMCU_1: write failed: gone"
        assert conn._pending == {}
        assert logger.messages == _lost("BMCU_1", "write failed: gone")


class TestBMCUConnectionStartFeed:
    def test_feed_to_contact_packs_the_payload(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        op_id = conn.start_feed(MSG_FEED_TO_CONTACT, 2, 500.0, 90, 20000)
        assert op_id == 5
        assert _sent_last(module) == (MSG_FEED_TO_CONTACT, 4, 5,
                                      struct.pack("<BfBI", 2, 500.0, 90, 20000))
        assert module.wire.running_op["op_type"] == OP_FEED_TO_CONTACT
        assert module.wire.running_op["channel"] == 2

    def test_feed_to_contact_label(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.silent = [MSG_FEED_TO_CONTACT]
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn.start_feed(MSG_FEED_TO_CONTACT, 0, 100.0, 90, 20000)
        assert str(exc_info.value) == "BMCU BMCU_1: feed to contact start was not acknowledged"

    def test_an_out_of_range_value_sends_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        sent = len(module.wire.received)
        with pytest.raises(ValueError, match="^feed distance must be within 5..5000 mm$"):
            conn.start_feed(MSG_FEED_DISTANCE, 0, 1.0, 90, 20000)
        assert len(module.wire.received) == sent
        assert conn._pending == {}


class TestBMCUConnectionStartChannelRetract:
    def test_starts_the_retract_of_that_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        op_id = conn.start_channel_retract(3)
        assert op_id == 5
        assert _sent_last(module) == (MSG_CHANNEL_RETRACT, 4, 5, bytes([3]))
        assert module.wire.running_op["op_type"] == OP_CHANNEL_RETRACT
        assert module.wire.running_op["channel"] == 3

    def test_label(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.silent = [MSG_CHANNEL_RETRACT]
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn.start_channel_retract(0)
        assert str(exc_info.value) == "BMCU BMCU_1: channel retract start was not acknowledged"


class TestBMCUConnectionStartAutoCalibration:
    def test_lowest_mask(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        assert conn.start_auto_calibration(1) == 5
        assert _sent_last(module) == (MSG_CAL_AUTO_START, 4, 5, bytes([1]))

    def test_zero_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        sent = len(module.wire.received)
        with pytest.raises(ValueError, match="^calibration channel mask must be within 1..15$"):
            conn.start_auto_calibration(0)
        assert len(module.wire.received) == sent
        assert conn._cmd_id == 5

    def test_label(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.silent = [MSG_CAL_AUTO_START]
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn.start_auto_calibration(3)
        assert str(exc_info.value) == "BMCU BMCU_1: buffer calibration start was not acknowledged"


class TestBMCUConnectionSetSlot:
    def test_sends_the_packed_slot_and_returns_the_stored_one(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        result = conn.set_slot(1, "FF8000", "Sun", 190, 230, "PLA")
        expected = (bytes([1, 0xFF, 0x80, 0x00, 0xFF]) + struct.pack("<HH", 190, 230)
                    + b"Sun".ljust(20, b"\0") + b"PLA".ljust(8, b"\0"))
        assert _sent_last(module)[0] == MSG_SET_SLOT_INFO
        assert _sent_last(module)[3] == expected
        assert module.wire.slots == [expected]
        assert result == {"channel": 1, "color": "FF8000", "temperature_min": 190,
                          "temperature_max": 230, "name": "Sun", "material": "PLA"}

    def test_a_bad_slot_sends_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        sent = len(module.wire.received)
        with pytest.raises(ValueError, match="^channel must be within 0..3$"):
            conn.set_slot(4, "FF8000", "Sun", 190, 230, "PLA")
        assert len(module.wire.received) == sent

    def test_waits_fifteen_seconds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, module = _link(monkeypatch)
        module.wire.silent = [MSG_SET_SLOT_INFO]
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn.set_slot(0, "FF8000", "Sun", 190, 230, "PLA")
        assert str(exc_info.value) == "BMCU BMCU_1: no reply to command 0x20 (id 5) within 15.0s"
        assert 115.0 <= reactor.monotonic() < 115.1

    def test_a_refusal_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.refuse = {MSG_SET_SLOT_INFO: 8}
        with pytest.raises(BMCUError) as exc_info:
            conn.set_slot(0, "FF8000", "Sun", 190, 230, "PLA")
        assert str(exc_info.value) == "BMCU BMCU_1: command rejected, error 8"


class TestBMCUConnectionWaitForOp:
    def _running(self, conn: BMCUConnection) -> int:
        return conn.start_feed(MSG_FEED_DISTANCE, 1, 100.0, 90, 20000)

    def test_closed_port_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _idle_link(monkeypatch)
        with pytest.raises(BMCUError) as exc_info:
            conn.wait_for_op(5, 1.0)
        assert str(exc_info.value) == "BMCU BMCU_1: link dropped while waiting for an operation"

    def test_a_result_already_there_is_returned_at_once(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, module = _link(monkeypatch)
        conn.last_op = parse_op_result(op_result_payload(42, OP_FEED_DISTANCE, 1))
        result = conn.wait_for_op(42, 5.0)
        assert result == {**conn.last_op, "interrupted": False}
        assert result is not conn.last_op
        assert "interrupted" not in conn.last_op
        assert reactor.pauses == []
        assert module.wire.sent(MSG_ABORT_OP) == []

    def test_no_result_ever_times_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _link(monkeypatch)
        assert conn.last_op is None
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn.wait_for_op(999, 0.3)
        assert str(exc_info.value) == "BMCU BMCU_1: operation 999 did not finish in 0s"
        assert reactor.monotonic() >= 100.3

    def test_a_result_of_another_operation_is_not_an_answer(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, _module = _link(monkeypatch)
        conn.last_op = parse_op_result(op_result_payload(41, OP_FEED_DISTANCE, 1))
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn.wait_for_op(42, 0.3)
        assert str(exc_info.value) == "BMCU BMCU_1: operation 42 did not finish in 0s"

    def test_a_result_that_lands_while_waiting_is_returned(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, module = _link(monkeypatch)
        op_id = self._running(conn)
        frames = [module.wire.finish_op(OP_STATE_DONE, 1, 99.0)]
        reactor.on_pause = lambda now: _feed(module, *frames.copy()) or frames.clear()
        result = conn.wait_for_op(op_id, 5.0)
        assert result["op_id"] == op_id
        assert result["state"] == OP_STATE_DONE
        assert result["interrupted"] is False
        assert module.wire.sent(MSG_GET_OP_RESULT) == []

    def test_a_lost_result_is_asked_for_after_a_second(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, module = _link(monkeypatch)
        op_id = self._running(conn)
        module.wire.finish_op(OP_STATE_DONE, 1, 99.0)
        result = conn.wait_for_op(op_id, 5.0)
        assert result["op_id"] == op_id
        assert result["state"] == OP_STATE_DONE
        assert result["measured_mm"] == 99.0
        assert result["interrupted"] is False
        queries = module.wire.sent(MSG_GET_OP_RESULT)
        assert len(queries) == 1
        assert queries[0][3] == op_id.to_bytes(4, "little")
        assert 101.0 <= reactor.monotonic() < 101.3

    def test_an_answer_for_another_operation_keeps_waiting(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        op_id = self._running(conn)
        module.wire.finished_ops[op_id] = op_result_payload(op_id + 50, OP_FEED_DISTANCE, 1)
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn.wait_for_op(op_id, 3.0)
        assert str(exc_info.value) == f"BMCU BMCU_1: operation {op_id} did not finish in 3s"
        assert len(module.wire.sent(MSG_GET_OP_RESULT)) >= 1

    def test_unanswered_queries_are_retried_each_second(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, logger, module = _link(monkeypatch)
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn.wait_for_op(999, 3.0)
        assert str(exc_info.value) == "BMCU BMCU_1: operation 999 did not finish in 3s"
        assert len(module.wire.sent(MSG_GET_OP_RESULT)) == 2
        assert reactor.monotonic() >= 103.0
        assert logger.messages == []

    def test_an_interrupt_aborts_once_and_returns_the_abort_result(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, module = _link(monkeypatch)
        op_id = self._running(conn)
        polled: List[int] = []
        result = conn.wait_for_op(op_id, 5.0, lambda: polled.append(1) or True)
        assert result["op_id"] == op_id
        assert result["state"] == OP_STATE_ABORTED
        assert result["reason"] == "aborted"
        assert result["interrupted"] is True
        assert len(module.wire.sent(MSG_ABORT_OP)) == 1
        assert polled == [1]
        assert logger.messages == []

    def test_a_refused_abort_is_logged_once_and_the_wait_goes_on(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, logger, module = _link(monkeypatch)
        module.wire.refuse = {MSG_ABORT_OP: 2}
        op_id = self._running(conn)
        polled: List[int] = []
        with pytest.raises(BMCUTimeoutError) as exc_info:
            conn.wait_for_op(op_id, 1.0, lambda: polled.append(1) or True)
        assert str(exc_info.value) == f"BMCU BMCU_1: operation {op_id} did not finish in 1s"
        assert len(module.wire.sent(MSG_ABORT_OP)) == 1
        assert polled == [1]
        assert logger.messages == [
            ("debug", "BMCU BMCU_1: abort failed: BMCU BMCU_1: command rejected, error 2")]

    def test_an_interrupt_that_stays_false_never_aborts(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        op_id = self._running(conn)
        polled: List[int] = []
        with pytest.raises(BMCUTimeoutError):
            conn.wait_for_op(op_id, 0.5, lambda: polled.append(1) and False)
        assert len(polled) > 1
        assert module.wire.sent(MSG_ABORT_OP) == []

    def test_without_an_interrupt_it_never_aborts(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        op_id = self._running(conn)
        with pytest.raises(BMCUTimeoutError):
            conn.wait_for_op(op_id, 0.5)
        assert module.wire.sent(MSG_ABORT_OP) == []

    def test_a_dropped_link_ends_the_wait(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, reactor, _logger, _module = _link(monkeypatch)
        op_id = self._running(conn)
        reactor.on_pause = lambda now: conn.disconnect()
        with pytest.raises(BMCUError) as exc_info:
            conn.wait_for_op(op_id, 5.0)
        assert type(exc_info.value) is BMCUError
        assert str(exc_info.value) == "BMCU BMCU_1: link dropped while waiting for an operation"


class _StuckWire(BmcuWire):
    """A firmware model that acknowledges SET_MOTION without ever changing the motion."""

    def reply(self, msg_type: int, seq: int, cmd_id: int, payload: bytes) -> List[bytes]:
        if msg_type == MSG_SET_MOTION:
            self.received.append((msg_type, seq, cmd_id, payload))
            return [self._frame(MSG_ACK, cmd_id, ack_payload(cmd_id))]
        return super().reply(msg_type, seq, cmd_id, payload)


class TestBMCUConnectionStopChannel:
    def _order(self, module: Any) -> List[int]:
        return [item[0] for item in module.wire.received[4:]]

    def test_an_idle_channel_is_set_idle_and_checked(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        module.wire.motion[2] = MOTION_ON_USE
        assert conn.stop_channel(2) is None
        assert self._order(module) == [MSG_GET_STATUS, MSG_SET_MOTION, MSG_GET_STATUS]
        assert module.wire.received[5][3] == bytes([2, 0])
        assert module.wire.motion == [0, 0, 0, 0]
        assert conn.status["motion"] == [0, 0, 0, 0]

    def test_a_running_operation_on_the_channel_is_aborted_first(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        conn.start_feed(MSG_FEED_DISTANCE, 1, 100.0, 90, 20000)
        del module.wire.received[4:]
        conn.stop_channel(1)
        assert self._order(module) == [MSG_GET_STATUS, MSG_ABORT_OP, MSG_GET_STATUS,
                                       MSG_SET_MOTION, MSG_GET_STATUS]
        assert module.wire.running_op is None

    def test_an_operation_on_another_channel_is_left_alone(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch)
        conn.start_feed(MSG_FEED_DISTANCE, 0, 100.0, 90, 20000)
        del module.wire.received[4:]
        conn.stop_channel(1)
        assert self._order(module) == [MSG_GET_STATUS, MSG_SET_MOTION, MSG_GET_STATUS]
        assert module.wire.running_op is not None

    def test_a_channel_that_stays_in_motion_raises(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn, _reactor, _logger, module = _link(monkeypatch, wire=_StuckWire())
        module.wire.motion[2] = MOTION_ON_USE
        with pytest.raises(BMCUError) as exc_info:
            conn.stop_channel(2)
        assert str(exc_info.value) == "BMCU BMCU_1: channel 3 did not stop"


UNIT = "BMCU_1"
PORT = "/dev/ttyACM0"


# Helpers

def _slots(rig: Any) -> List[Dict[str, Any]]:
    """
    :return list: the SET_SLOT_INFO payloads the wire received, decoded
    """
    return [parse_slot(payload) for payload in rig.wire.slots]


def _give_temps(rig: Any, temps: Optional[List[Optional[int]]] = None) -> None:
    """
    FakeLane declares no extruder_temp, so the tests that push slots set it explicitly.

    :param rig: the unit rig
    :param temps: temperature per lane, None for every lane when omitted
    """
    temps = temps if temps is not None else [None] * len(rig.lanes)
    for lane, temperature in zip(rig.lanes, temps):
        lane.extruder_temp = temperature  # type: ignore[attr-defined]


def _set_buffers(rig: Any, pcts: List[int]) -> None:
    """
    Make the connection's last status report these buffer positions, with filament in
    every channel so each calibrated buffer counts for the motion gate.

    :param rig: the unit rig
    :param pcts: four buffer percentages
    """
    connection_of(rig).status["buffer_pct"] = list(pcts)
    connection_of(rig).status["present"] = [1, 1, 1, 1]


def _plug_in(rig: Any, monkeypatch: pytest.MonkeyPatch, module: FakeSerialModule) -> None:
    """
    Install the fake serial module and let the reactor deliver its frames, as make_unit
    does for a connected unit.

    :param rig: the unit rig built with connected=False
    :param monkeypatch: pytest monkeypatch
    :param module: the fake serial module
    """
    install_serial(monkeypatch, module)

    def hook() -> None:
        for opened in module.ports:
            callback = rig.reactor.fd_callbacks.get(opened.fileno())
            if callback is not None and (opened.inbox or opened.unsolicited):
                callback(rig.reactor.monotonic())

    rig.reactor.idle_hooks.append(hook)


def _set_routes(rig: Any, routes: List[int]) -> None:
    """
    Make the connection's last status report these route states.

    :param rig: the unit rig
    :param routes: four ROUTE_* values
    """
    connection_of(rig).status["route_state"] = list(routes)


def _loaded_in_head(rig: Any, name: str) -> FakeLane:
    """
    Put a lane in its toolhead the way AFC records it.

    :param rig: the unit rig
    :param name: lane name
    :return FakeLane: the lane
    """
    lane = rig.lane(name)
    lane.tool_loaded = True
    lane.extruder_obj.lane_loaded = name
    return lane


def _cleared(rig: Any) -> None:
    """
    Drop the records the build left so a test sees only its own.

    :param rig: the unit rig
    """
    rig.logger.messages.clear()
    rig.reactor.callbacks.clear()
    rig.reactor.pauses.clear()
    rig.afc.error.reset_mock()


def _callback_names(rig: Any) -> List[str]:
    """
    :return list: the names of the reactor callbacks registered, in order
    """
    return [callback.__name__ for callback, _waketime in rig.reactor.callbacks]


class _DeltaTime:
    """AFC's delta-time logger stand-in with the attributes the unit touches."""

    def __init__(self, start_time: Optional[float], raises: Optional[Exception] = None) -> None:
        """
        :param start_time: the clock's start (None until a toolchange starts it)
        :param raises: raised by log_with_time when set
        """
        self.start_time = start_time
        self.raises = raises
        self.started = 0
        self.logged: List[str] = []

    def set_start_time(self) -> None:
        """Start the clock."""
        self.started += 1
        self.start_time = 1.0

    def log_with_time(self, msg: str) -> None:
        """
        :param msg: message to log
        """
        if self.raises is not None:
            raise self.raises
        self.logged.append(msg)


# Construction

class TestAfcBMCUInit:
    def test_defaults(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False, connect_handler=False)
        unit = rig.unit
        assert unit.type == "BMCU"
        assert unit.name == UNIT
        assert unit.stepperless_drive is True
        assert unit.serial_port == PORT
        assert unit.baud_rate == 115200
        assert not hasattr(unit, "firmware_check")
        assert unit.load_speed == 80.0
        assert unit.pull_speed == 80.0
        assert unit.pull_speed_end == 12.0
        assert unit.load_pressure_pct == 82
        assert unit.jam_timeout == 20.0
        assert unit.before_pullback_target_pct == 40
        assert unit.unload_retract == 200.0
        assert unit.autoload_length == 120.0
        assert unit.system_led_color == "FFFFFF"
        assert unit._system_led_rgb == (255, 255, 255)
        assert unit.load_contact_pct == 82
        assert unit.arrival_contact_pct == 98
        assert unit.feed_timeout == 100.0
        assert unit.unload_timeout == 60.0
        assert unit.rewind_on_unload is False
        assert unit.unload_head_retract == 100.0
        assert unit.lane_change_retract == "ask"
        assert unit._unit_load_to_hub is None
        assert unit.bite_mm == 8.0
        assert unit.bite_feed == 180
        assert unit.bite_retries == 2
        assert unit.capture_mm == 28.0
        assert unit.capture_feed == 300
        assert unit.u1_coil_threshold_hard == 1500.0
        assert unit.u1_coil_threshold_soft == 800.0
        assert unit.u1_prestage_park_timeout == 20.0
        assert unit._feeder_saved == set()
        assert unit._conn is None
        assert unit._slot_map == {}
        assert unit._slot_warned == set()
        assert unit._operation_active is False
        assert unit._prev_states_stale is False
        assert unit._prev_present == {}
        assert unit._first_connect_pending is False
        assert rig.logger.messages == []

    def test_a_configured_unload_head_retract_is_used(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False, connect_handler=False,
                        values={"unload_head_retract": 60.0})
        assert rig.unit.unload_head_retract == 60.0

    def test_an_unload_head_retract_of_zero_turns_it_off(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False, connect_handler=False,
                        values={"unload_head_retract": 0})
        assert rig.unit.unload_head_retract == 0.0

    def test_an_unload_head_retract_of_the_firmwares_shortest_pull_is_taken(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False, connect_handler=False,
                        values={"unload_head_retract": 10.0})
        assert rig.unit.unload_head_retract == 10.0

    @pytest.mark.parametrize("value", [0.5, 9.9])
    def test_an_unload_head_retract_under_the_firmwares_shortest_pull_is_a_config_error(
            self, monkeypatch: pytest.MonkeyPatch, value: float) -> None:
        with pytest.raises(configparser.Error) as exc_info:
            make_unit(monkeypatch, connected=False, connect_handler=False,
                      values={"unload_head_retract": value})
        assert str(exc_info.value) == ("[AFC_BMCU BMCU_1] unload_head_retract must be 0 or at "
                                       f"least 10, got {value}")

    def test_a_bad_lane_change_retract_is_a_config_error(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        with pytest.raises(configparser.Error) as exc_info:
            make_unit(monkeypatch, connected=False, connect_handler=False,
                      values={"lane_change_retract": "Maybe"})
        assert str(exc_info.value) == ("[AFC_BMCU BMCU_1] lane_change_retract must be one of "
                                       "ask, unit, got 'maybe'")

    def test_bad_system_led_color_is_a_config_error(self, monkeypatch: pytest.MonkeyPatch
                                                    ) -> None:
        with pytest.raises(configparser.Error) as exc_info:
            make_unit(monkeypatch, connected=False, connect_handler=False,
                      values={"system_led_color": "12345"})
        assert str(exc_info.value) == ("[AFC_BMCU BMCU_1] system_led_color: "
                                       "color must be RRGGBB, got '12345'")


    def test_arrival_contact_pct_is_load_contact_pct_when_unset(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False, connect_handler=False,
                        values={"arrival_contact_pct": UNSET, "load_contact_pct": 77})
        assert rig.unit.arrival_contact_pct == 77

    def test_arrival_contact_pct_leaves_load_contact_pct_alone(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False, connect_handler=False,
                        values={"arrival_contact_pct": 90})
        assert (rig.unit.arrival_contact_pct, rig.unit.load_contact_pct) == (90, 82)

class TestAfcBMCUHandleConnect:
    def test_restores_the_unretracted_lanes_before_the_lanes_are_prepped(
            self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        _file_of(tmp_path / "vars").write_text(
            '{"BMCU_1": {"version": 1, "unretracted": ["lane2"]}}')
        rig = make_unit(monkeypatch, connected=False, connect_handler=False)
        assert rig.unit._unretracted == set()
        rig.unit.handle_connect()
        assert rig.unit._unretracted == {"lane2"}
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: restored unretracted lanes: lane2")]

    def test_maps_lanes_to_channels_and_clears_the_load_state(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False, connect_handler=False,
                        lanes=[("lane3", 3), ("lane1", 1), ("lane4", 4)])
        for lane in rig.lanes:
            lane._load_state = True
        rig.unit.handle_connect()
        assert rig.unit._slot_map == {"lane3": 2, "lane1": 0, "lane4": 3}
        assert [lane._load_state for lane in rig.lanes] == [False, False, False]
        assert rig.afc.units[UNIT] is rig.unit
        assert rig.unit.hub_obj is rig.hub
        assert rig.unit.extruder_obj is rig.extruder

    def test_a_bad_lane_index_stops_the_connect(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False, connect_handler=False,
                        lanes=[("lane1", 1), ("lane9", 9)])
        with pytest.raises(configparser.Error):
            rig.unit.handle_connect()
        assert rig.unit._slot_map == {}


class TestAfcBMCUHandleReady:
    def test_sorts_lanes_seeds_the_hub_and_defers_the_connect(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False,
                        lanes=[("lane3", 3), ("lane1", 1), ("lane2", 2)])
        rig.lane("lane1").tool_loaded = True
        assert [lane.name for lane in rig.lanes] == ["lane3", "lane1", "lane2"]
        rig.unit.handle_ready()
        assert [lane.name for lane in rig.lanes] == ["lane1", "lane2", "lane3"]
        assert [lane._load_state for lane in rig.lanes] == [True, False, False]
        assert rig.unit._first_connect_pending is True
        assert rig.reactor.callbacks == [(rig.unit._deferred_connect, None)]
        assert rig.unit._conn is None
        assert rig.logger.messages == []


class TestAfcBMCUHandleKlippyDisconnect:
    def test_closes_the_link_and_forgets_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        conn = connection_of(rig)
        assert conn.connected
        rig.unit._handle_klippy_disconnect()
        assert conn.reconnect_enabled is False
        assert conn.connected is False
        assert conn.port_open is False
        assert rig.module.port.closed is True  # type: ignore[union-attr]
        assert rig.unit._conn is None
        assert rig.logger.messages == [("info", "BMCU BMCU_1: disconnected")]

    def test_a_failing_disconnect_is_swallowed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        conn = connection_of(rig)
        conn.disconnect = Recorder(raises=RuntimeError("port gone"))  # type: ignore[method-assign]
        rig.unit._handle_klippy_disconnect()
        assert conn.reconnect_enabled is False
        assert conn.disconnect.call_count == 1  # type: ignore[attr-defined]
        assert rig.unit._conn is None
        assert rig.logger.messages == []

    def test_without_a_link_nothing_happens(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._handle_klippy_disconnect()
        assert rig.unit._conn is None
        assert rig.logger.messages == []


class TestAfcBMCURuntimePayload:

    def test_configured_settings_are_sent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False, values={
            "load_pressure_pct": 90, "load_speed": 60.0, "pull_speed": 70.0,
            "pull_speed_end": 15.0, "jam_timeout": 30.0, "before_pullback_target_pct": 50,
            "unload_retract": 250.0, "autoload_length": 150.0, "system_led_color": "102030"})
        values = struct.unpack("<14f3B4B", rig.unit._runtime_payload())
        assert values[:6] == (90.0, 60.0, 70.0, 15.0, 30000.0, 50.0)
        assert values[6:10] == pytest.approx((0.25,) * 4)
        assert values[10:14] == pytest.approx((0.15,) * 4)
        assert values[14:17] == (16, 32, 48)

    def test_the_override_changes_one_channel_only(self, monkeypatch: pytest.MonkeyPatch
                                                   ) -> None:
        rig = make_unit(monkeypatch, connected=False)
        values = struct.unpack("<14f3B4B", rig.unit._runtime_payload((2, 333.0)))
        assert values[6:10] == pytest.approx((0.2, 0.2, 0.333, 0.2))
        assert rig.unit.unload_retract == 200.0


class TestAfcBMCUMakeConnection:
    def test_builds_an_unopened_link_with_the_unit_settings(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False,
                        values={"baud_rate": 57600})
        conn = rig.unit._make_connection()
        assert isinstance(conn, BMCUConnection)
        assert conn._serial_port == PORT
        assert conn._baud_rate == 57600
        assert conn._name == UNIT
        assert conn._reactor is rig.reactor
        assert conn._logger is rig.logger
        assert conn.runtime_payload == default_runtime_payload()
        assert conn.port_open is False
        assert conn.connected is False
        assert rig.unit._conn is None


class TestAfcBMCUDeferredConnect:
    def test_connects_on_the_first_attempt(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        _plug_in(rig, monkeypatch, FakeSerialModule())
        rig.unit._first_connect_pending = True
        rig.unit._deferred_connect(0.0)
        assert rig.unit._conn is not None and rig.unit._conn.connected
        assert rig.unit._first_connect_pending is False
        assert rig.logger.messages == [
            ("info", f"BMCU {UNIT}: connected on {PORT}, firmware 1.0.4, session {SESSION}")]
        assert rig.reactor.pauses == []
        assert rig.unit._conn.status_callback == rig.unit._on_status
        assert _callback_names(rig) == ["_push_all_slots", "_resume_follow"]

    def test_retries_after_a_missing_port(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        module = FakeSerialModule(open_error=OSError("no such device"))
        _plug_in(rig, monkeypatch, module)

        def plug_in(_now: float) -> None:
            module.open_error = None

        rig.reactor.on_pause = plug_in
        rig.unit._first_connect_pending = True
        rig.unit._deferred_connect(0.0)
        assert rig.unit._conn is not None and rig.unit._conn.connected
        assert rig.unit._first_connect_pending is False
        assert rig.reactor.pauses == [105.0]
        assert rig.logger.messages == [
            ("info", f"BMCU {UNIT}: serial port not available (Failed to open BMCU serial port "
                     f"{PORT}: no such device), retrying in 5s (attempt 1/3)"),
            ("info", f"BMCU {UNIT}: connected on {PORT}, firmware 1.0.4, session {SESSION}"),
            ("info", f"BMCU {UNIT}: connected on attempt 2"),
        ]
        assert _callback_names(rig) == ["_push_all_slots", "_resume_follow"]

    def test_gives_up_after_three_attempts_and_keeps_watching(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        install_serial(monkeypatch, FakeSerialModule(open_error=OSError("no such device")))
        rig.unit._first_connect_pending = True
        rig.unit._deferred_connect(0.0)
        assert rig.unit._conn is None
        assert rig.unit._first_connect_pending is False
        assert rig.reactor.pauses == [105.0, 115.0]
        assert rig.logger.messages == [
            ("info", f"BMCU {UNIT}: serial port not available (Failed to open BMCU serial port "
                     f"{PORT}: no such device), retrying in 5s (attempt 1/3)"),
            ("info", f"BMCU {UNIT}: serial port not available (Failed to open BMCU serial port "
                     f"{PORT}: no such device), retrying in 10s (attempt 2/3)"),
            ("error", f"BMCU {UNIT}: failed to connect at {PORT} after 3 attempts: "
                      f"Failed to open BMCU serial port {PORT}: no such device"),
            ("info", f"BMCU {UNIT}: will keep looking for it every 30s"),
        ]
        assert rig.reactor.callbacks == [(rig.unit._watch_for_unit, 145.0)]


class TestAfcBMCUWatchForUnit:
    def test_a_connected_link_is_left_alone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        conn = connection_of(rig)
        _cleared(rig)
        rig.unit._watch_for_unit(0.0)
        assert rig.unit._conn is conn
        assert rig.logger.messages == []
        assert rig.reactor.callbacks == []

    def test_a_dropped_link_is_replaced(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        old = connection_of(rig)
        old.disconnect()
        _cleared(rig)
        rig.unit._watch_for_unit(0.0)
        assert rig.unit._conn is not old
        assert rig.unit._conn is not None and rig.unit._conn.connected
        assert rig.logger.messages == [
            ("info", f"BMCU {UNIT}: connected on {PORT}, firmware 1.0.4, session {SESSION}"),
            ("info", f"BMCU {UNIT}: found it, connecting late"),
        ]
        assert _callback_names(rig) == ["_push_all_slots", "_resume_follow"]

    def test_finds_a_unit_that_was_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        _plug_in(rig, monkeypatch, FakeSerialModule())
        rig.unit._watch_for_unit(0.0)
        assert rig.unit._conn is not None and rig.unit._conn.connected
        assert rig.logger.messages == [
            ("info", f"BMCU {UNIT}: connected on {PORT}, firmware 1.0.4, session {SESSION}"),
            ("info", f"BMCU {UNIT}: found it, connecting late"),
        ]
        assert _callback_names(rig) == ["_push_all_slots", "_resume_follow"]

    def test_looks_again_later_while_it_stays_missing(self, monkeypatch: pytest.MonkeyPatch
                                                      ) -> None:
        rig = make_unit(monkeypatch, connected=False)
        install_serial(monkeypatch, FakeSerialModule(open_error=OSError("nope")))
        rig.unit._watch_for_unit(0.0)
        assert rig.unit._conn is None
        assert rig.logger.messages == [
            ("debug", f"BMCU {UNIT}: still not found: "
                      f"Failed to open BMCU serial port {PORT}: nope")]
        assert rig.reactor.callbacks == [(rig.unit._watch_for_unit, 130.0)]


class TestAfcBMCUFinishConnect:
    def test_without_a_link_nothing_happens(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._finish_connect(gcmd=GCMD)
        assert rig.unit._prev_states_stale is False
        assert rig.logger.messages == []
        assert rig.reactor.callbacks == []

    def test_wires_the_link_and_baselines_the_lane_states(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        conn = connection_of(rig)
        conn.status["present"] = [0, 1, 1, 0]
        conn.status_callback = None
        conn.reconnect_callback = None
        rig.unit._prev_present = {"lane1": False, "lane2": False}
        rig.unit._prev_states_stale = False
        _cleared(rig)
        rig.unit._finish_connect(gcmd=GCMD)
        # The old states were stale, so lane1's change was a re-baseline, not an insert.
        assert [lane.prep_state for lane in rig.lanes] == [False, True, True, False]
        assert rig.unit._prev_present == {"lane1": False, "lane2": True, "lane3": True,
                                          "lane4": False}
        assert rig.lane("lane2").handle_load_runout.calls == []
        assert rig.unit._prev_states_stale is False
        assert conn.status_callback == rig.unit._on_status
        assert conn.reconnect_callback == rig.unit._on_reconnect
        assert rig.logger.messages == []
        assert rig.reactor.callbacks == [(rig.unit._push_all_slots, None),
                                         (rig.unit._resume_follow, None)]

    def test_reports_a_closed_motion_gate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _set_buffers(rig, [88, 50, 50, 50])
        _cleared(rig)
        rig.unit._finish_connect(gcmd=GCMD)
        assert rig.logger.messages == [
            ("warning", f"BMCU {UNIT}: the motion gate stays closed until the buffer of "
                        "channel 1 (88%) sits within 5-65%")]
        assert _callback_names(rig) == ["_push_all_slots", "_resume_follow"]


class TestAfcBMCUOnReconnect:
    def test_rebaselines_resumes_and_registers_the_pushes(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._prev_states_stale = False
        _cleared(rig)
        rig.unit._on_reconnect()
        assert rig.unit._prev_states_stale is True
        assert rig.logger.messages == [("info", f"BMCU {UNIT}: reconnected")]
        assert rig.reactor.callbacks == [(rig.unit._push_all_slots, None),
                                         (rig.unit._resume_follow, None)]

    def test_reports_a_closed_motion_gate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _set_buffers(rig, [50, 50, 90, 50])
        _cleared(rig)
        rig.unit._on_reconnect()
        assert rig.logger.messages == [
            ("info", f"BMCU {UNIT}: reconnected"),
            ("warning", f"BMCU {UNIT}: the motion gate stays closed until the buffer of "
                        "channel 3 (90%) sits within 5-65%")]
        assert _callback_names(rig) == ["_push_all_slots", "_resume_follow"]

    def test_without_a_link_the_gate_is_not_reported(self, monkeypatch: pytest.MonkeyPatch
                                                     ) -> None:
        rig = make_unit(monkeypatch)
        _set_buffers(rig, [90, 50, 50, 50])
        rig.unit._conn = None
        _cleared(rig)
        rig.unit._on_reconnect()
        assert rig.unit._prev_states_stale is True
        assert rig.logger.messages == [("info", f"BMCU {UNIT}: reconnected")]
        assert _callback_names(rig) == ["_push_all_slots", "_resume_follow"]


class TestAfcBMCUReportMotionGate:
    def test_open_gate_says_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._report_motion_gate(connection_of(rig))
        assert rig.logger.messages == []

    def test_one_blocker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _set_buffers(rig, [50, 88, 50, 50])
        rig.unit._report_motion_gate(connection_of(rig))
        assert rig.logger.messages == [
            ("warning", f"BMCU {UNIT}: the motion gate stays closed until the buffer of "
                        "channel 2 (88%) sits within 5-65%")]

    def test_two_blockers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _set_buffers(rig, [4, 88, 50, 50])
        rig.unit._report_motion_gate(connection_of(rig))
        assert rig.logger.messages == [
            ("warning", f"BMCU {UNIT}: the motion gate stays closed until the buffers of "
                        "channels 1 (4%), 2 (88%) sit within 5-65%")]


class TestAfcBMCUBufferList:
    def test_one_channel_is_singular(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _set_buffers(rig, [10, 88, 20, 30])
        assert (rig.unit._buffer_list(connection_of(rig), [1])
                == "the buffer of channel 2 (88%) sits")

    def test_several_channels_are_plural(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _set_buffers(rig, [10, 88, 20, 1])
        assert (rig.unit._buffer_list(connection_of(rig), [1, 3])
                == "the buffers of channels 2 (88%), 4 (1%) sit")


class TestAfcBMCUGateMessage:
    def test_one_blocker_uses_stays(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _set_buffers(rig, [50, 88, 50, 50])
        assert rig.unit._gate_message(connection_of(rig), 0, "feed") == (
            "BMCU BMCU_1: the motion gate is closed, channel 1 stayed at motor PWM 0 during "
            "the feed; it opens once the buffer of channel 2 (88%) sits within 5-65% and "
            "stays still for 2s")

    def test_several_blockers_use_stay(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _set_buffers(rig, [50, 88, 50, 1])
        assert rig.unit._gate_message(connection_of(rig), 2, "pull-back") == (
            "BMCU BMCU_1: the motion gate is closed, channel 3 stayed at motor PWM 0 during "
            "the pull-back; it opens once the buffers of channels 2 (88%), 4 (1%) sit within "
            "5-65% and stay still for 2s")

    def test_no_blocker_waits_for_the_buffers_to_settle(self, monkeypatch: pytest.MonkeyPatch
                                                        ) -> None:
        rig = make_unit(monkeypatch)
        assert rig.unit._gate_message(connection_of(rig), 3, "feed") == (
            "BMCU BMCU_1: the motion gate is closed, channel 4 stayed at motor PWM 0 during "
            "the feed; it opens once every buffer stays still for 2s")


class TestAfcBMCUResumeFollow:
    def _ready(self, monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> Any:
        rig = make_unit(monkeypatch, **kwargs)
        rig.afc.function.in_print.return_value = True
        rig.afc.prep_done = True
        _set_routes(rig, [ROUTE_LOADED] * 4)
        _loaded_in_head(rig, "lane1").sensor = True
        _cleared(rig)
        return rig

    def test_puts_a_loaded_lane_back_on_the_extruder(self, monkeypatch: pytest.MonkeyPatch
                                                     ) -> None:
        rig = self._ready(monkeypatch)
        rig.unit._resume_follow(0.0)
        assert rig.wire.sent(MSG_SET_MOTION)[0][3] == bytes([0, MOTION_ON_USE])
        assert len(rig.wire.sent(MSG_SET_MOTION)) == 1
        assert rig.wire.motion[0] == MOTION_ON_USE
        assert rig.logger.messages == [
            ("info", f"BMCU {UNIT}: lane1 follows the extruder again after the reconnect")]
        assert rig.afc.error.AFC_error.call_count == 0

    def test_a_u1_head_takes_its_feeder_over_before_following(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._ready(monkeypatch)
        rig.extruder.filament_sensor_name = "e2_filament"
        takeover = Recorder(result=None)
        rig.unit._take_over_feeder = takeover  # type: ignore[method-assign]
        rig.unit._resume_follow(0.0)
        assert takeover.calls == [((rig.lane("lane1"), rig.extruder), {"gcmd": "callback"})]
        assert rig.wire.motion[0] == MOTION_ON_USE
        assert rig.logger.messages == [
            ("info", f"BMCU {UNIT}: lane1 follows the extruder again after the reconnect")]
        assert rig.afc.error.AFC_error.call_count == 0

    def test_a_refused_feeder_takeover_pauses_without_following(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._ready(monkeypatch)
        rig.extruder.filament_sensor_name = "e2_filament"
        rig.unit._take_over_feeder = Recorder(  # type: ignore[method-assign]
            result="the U1 feeder path of head 2 is occupied")
        rig.unit._resume_follow(0.0)
        assert rig.afc.error.AFC_error.call_args_list == [
            (("the U1 feeder path of head 2 is occupied",),
             {"pause": True, "gcmd": "callback"})]
        assert rig.wire.sent(MSG_SET_MOTION) == []
        assert rig.logger.messages == []

    def test_without_a_link_nothing_happens(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._ready(monkeypatch)
        rig.unit._conn = None
        rig.unit._resume_follow(0.0)
        assert rig.wire.sent(MSG_SET_MOTION) == []
        assert rig.logger.messages == []
        assert rig.afc.error.AFC_error.call_count == 0

    def test_during_an_operation_nothing_happens(self, monkeypatch: pytest.MonkeyPatch
                                                 ) -> None:
        rig = self._ready(monkeypatch)
        rig.unit._operation_active = True
        rig.unit._resume_follow(0.0)
        assert rig.wire.sent(MSG_SET_MOTION) == []
        assert rig.logger.messages == []
        assert rig.afc.error.AFC_error.call_count == 0

    def test_before_prep_a_loaded_lane_is_not_put_back_on_the_extruder(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._ready(monkeypatch)
        rig.afc.prep_done = False
        rig.unit._resume_follow(0.0)
        assert rig.wire.sent(MSG_SET_MOTION) == []
        assert rig.wire.motion[0] != MOTION_ON_USE
        assert rig.logger.messages == []
        assert rig.afc.error.AFC_error.call_count == 0

    def test_outside_a_print_nothing_happens(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._ready(monkeypatch)
        rig.afc.function.in_print.return_value = False
        rig.unit._resume_follow(0.0)
        assert rig.wire.sent(MSG_SET_MOTION) == []
        assert rig.logger.messages == []
        assert rig.afc.error.AFC_error.call_count == 0

    def test_a_lane_that_is_not_in_the_toolhead_is_skipped(self, monkeypatch: pytest.MonkeyPatch
                                                           ) -> None:
        rig = self._ready(monkeypatch)
        rig.lane("lane1").tool_loaded = False
        rig.unit._resume_follow(0.0)
        assert rig.wire.sent(MSG_SET_MOTION) == []
        assert rig.logger.messages == []
        assert rig.afc.error.AFC_error.call_count == 0

    def test_a_lane_the_extruder_does_not_hold_is_skipped(self, monkeypatch: pytest.MonkeyPatch
                                                          ) -> None:
        rig = self._ready(monkeypatch)
        rig.extruder.lane_loaded = "lane2"
        rig.unit._resume_follow(0.0)
        assert rig.wire.sent(MSG_SET_MOTION) == []
        assert rig.logger.messages == []
        assert rig.afc.error.AFC_error.call_count == 0

    @pytest.mark.parametrize("route, name", [(ROUTE_EMPTY, "EMPTY"),
                                             (ROUTE_UNCERTAIN, "UNCERTAIN")])
    def test_a_route_that_is_not_loaded_pauses_the_print(
            self, monkeypatch: pytest.MonkeyPatch, route: int, name: str) -> None:
        rig = self._ready(monkeypatch)
        _set_routes(rig, [route, ROUTE_LOADED, ROUTE_LOADED, ROUTE_LOADED])
        rig.unit._resume_follow(0.0)
        message = (f"BMCU {UNIT}: lane1 is loaded in its toolhead but channel 1 reads {name} "
                   "after the reconnect, so the BMCU does not follow the extruder. Check the "
                   "filament path before resuming.")
        assert rig.afc.error.AFC_error.call_args_list == [
            ((message,), {"pause": True, "gcmd": "callback"})]
        assert rig.wire.sent(MSG_SET_MOTION) == []
        assert rig.logger.messages == []

    def test_a_refused_motion_pauses_the_print(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._ready(monkeypatch)
        connection_of(rig).set_motion = Recorder(  # type: ignore[method-assign]
            raises=BMCUError("refused"))
        rig.unit._resume_follow(0.0)
        message = (f"BMCU {UNIT}: could not resume following the extruder for lane1 after the "
                   "reconnect: refused")
        assert rig.afc.error.AFC_error.call_args_list == [
            ((message,), {"pause": True, "gcmd": "callback"})]
        assert rig.logger.messages == []

    def test_a_failed_lane_does_not_stop_the_next_one(self, monkeypatch: pytest.MonkeyPatch
                                                      ) -> None:
        rig = self._ready(monkeypatch)
        rig.lane("lane2").extruder_obj = FakeExtruder(name="extruder1", lane_loaded="lane2")
        rig.lane("lane2").tool_loaded = True
        rig.lane("lane2").sensor = True
        _set_routes(rig, [ROUTE_EMPTY, ROUTE_LOADED, ROUTE_LOADED, ROUTE_LOADED])
        rig.unit._resume_follow(0.0)
        assert rig.afc.error.AFC_error.call_count == 1
        assert [item[3] for item in rig.wire.sent(MSG_SET_MOTION)] == [
            bytes([1, MOTION_ON_USE])]
        assert rig.logger.messages == [
            ("info", f"BMCU {UNIT}: lane2 follows the extruder again after the reconnect")]

    def test_a_refused_lane_does_not_stop_the_next_one(self, monkeypatch: pytest.MonkeyPatch
                                                       ) -> None:
        rig = self._ready(monkeypatch)
        rig.lane("lane2").extruder_obj = FakeExtruder(name="extruder1", lane_loaded="lane2")
        rig.lane("lane2").tool_loaded = True
        rig.lane("lane2").sensor = True
        conn = connection_of(rig)
        real = conn.set_motion

        def set_motion(channel: int, motion: int) -> None:
            if channel == 0:
                raise BMCUError("refused")
            real(channel, motion)

        conn.set_motion = set_motion  # type: ignore[method-assign]
        rig.unit._resume_follow(0.0)
        assert rig.afc.error.AFC_error.call_count == 1
        assert rig.logger.messages == [
            ("info", f"BMCU {UNIT}: lane2 follows the extruder again after the reconnect")]


class TestAfcBMCUWaitFirstConnect:
    def test_nothing_pending_returns_at_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._first_connect_pending = False
        rig.unit._wait_first_connect()
        assert rig.reactor.pauses == []
        assert rig.logger.messages == []

    def test_waits_until_the_connect_finishes_and_says_so_once(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._first_connect_pending = True

        def finish(_now: float) -> None:
            if len(rig.reactor.pauses) == 3:
                rig.unit._first_connect_pending = False

        rig.reactor.on_pause = finish
        rig.unit._wait_first_connect()
        assert rig.reactor.pauses == pytest.approx([100.1, 100.2, 100.3])
        assert rig.logger.messages == [
            ("debug", f"BMCU {UNIT}: PREP waiting for the serial connect")]
        assert rig.unit._first_connect_pending is False

    def test_gives_up_at_the_deadline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        monkeypatch.setattr(rig.unit, "_PREP_CONNECT_WAIT", 0.25)
        rig.unit._first_connect_pending = True
        rig.unit._wait_first_connect()
        assert rig.reactor.pauses == pytest.approx([100.1, 100.2, 100.3])
        assert rig.logger.messages == [
            ("debug", f"BMCU {UNIT}: PREP waiting for the serial connect")]
        assert rig.unit._first_connect_pending is True

    def test_an_expired_deadline_does_not_wait(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        monkeypatch.setattr(rig.unit, "_PREP_CONNECT_WAIT", 0.0)
        rig.unit._first_connect_pending = True
        rig.unit._wait_first_connect()
        assert rig.reactor.pauses == []
        assert rig.logger.messages == []
        assert rig.unit._first_connect_pending is True


class TestAfcBMCUConnected:
    def test_returns_the_live_link(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        assert rig.unit._connected() is connection_of(rig)

    def test_no_link_is_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        assert rig.unit._connected() is None

    def test_a_dropped_link_is_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        connection_of(rig).disconnect()
        assert rig.unit._conn is not None
        assert rig.unit._connected() is None


class TestAfcBMCUBuildSlotMap:
    def test_maps_the_one_based_index_to_the_channel(self, monkeypatch: pytest.MonkeyPatch
                                                     ) -> None:
        rig = make_unit(monkeypatch, connected=False, connect_handler=False,
                        lanes=[("a", 4), ("b", 1), ("c", 3)])
        assert rig.unit._build_slot_map() == {"a": 3, "b": 0, "c": 2}

    @pytest.mark.parametrize("index", [0, 5, -1])
    def test_an_index_outside_the_channels_is_an_error(
            self, monkeypatch: pytest.MonkeyPatch, index: int) -> None:
        rig = make_unit(monkeypatch, connected=False, connect_handler=False,
                        lanes=[("lane1", 1), ("odd", index)])
        with pytest.raises(configparser.Error) as exc_info:
            rig.unit._build_slot_map()
        assert str(exc_info.value) == (
            f"BMCU BMCU_1: lane 'odd' has index {index}, outside this unit's channels 1..4, "
            "fix the lane's unit: value.")

    def test_a_duplicate_index_is_an_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False, connect_handler=False,
                        lanes=[("lane1", 2), ("lane2", 2)])
        with pytest.raises(configparser.Error) as exc_info:
            rig.unit._build_slot_map()
        assert str(exc_info.value) == ("BMCU BMCU_1: lanes 'lane1' and 'lane2' both map to "
                                       "channel 2, each lane needs a unique index.")


class TestAfcBMCUChannel:
    def test_a_known_lane_gives_its_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        assert [rig.unit._channel(lane) for lane in rig.lanes] == [0, 1, 2, 3]
        assert rig.unit._slot_warned == set()
        assert rig.logger.messages == []

    def test_an_unknown_lane_falls_back_to_channel_0_and_warns_once(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        ghost = FakeLane("ghost", 9)
        assert rig.unit._channel(ghost) == 0  # type: ignore[arg-type]
        assert rig.unit._channel(ghost) == 0  # type: ignore[arg-type]
        assert rig.unit._slot_warned == {"ghost"}
        assert rig.logger.messages == [
            ("warning", "BMCU BMCU_1: lane 'ghost' is not in this unit's channel map "
                        "['lane1', 'lane2', 'lane3', 'lane4'], defaulting to channel 1; check "
                        "the unit/lane configuration")]

    def test_each_unknown_lane_warns_for_itself(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._channel(FakeLane("ghost", 9))  # type: ignore[arg-type]
        rig.unit._channel(FakeLane("shade", 9))  # type: ignore[arg-type]
        assert rig.unit._slot_warned == {"ghost", "shade"}
        assert rig.logger.messages == [
            ("warning", f"BMCU BMCU_1: lane '{name}' is not in this unit's channel map "
                        "['lane1', 'lane2', 'lane3', 'lane4'], defaulting to channel 1; check "
                        "the unit/lane configuration")
            for name in ("ghost", "shade")]


class TestAfcBMCUIsVirtualHub:
    def test_a_virtual_hub(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        assert rig.unit._is_virtual_hub(rig.lane("lane1")) is True

    def test_a_lane_without_a_hub(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.lane("lane1").hub_obj = None
        assert rig.unit._is_virtual_hub(rig.lane("lane1")) is False

    def test_a_hub_without_is_virtual_pin(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.lane("lane1").hub_obj = types.SimpleNamespace(name="plain")  # type: ignore
        assert rig.unit._is_virtual_hub(rig.lane("lane1")) is False


class TestAfcBMCUSetHubState:
    def test_a_virtual_hub_follows_the_toolhead(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        lane = rig.lane("lane1")
        lane._load_state = False
        lane.tool_loaded = True
        rig.unit._set_hub_state(lane)
        assert lane._load_state is True
        lane.tool_loaded = False
        rig.unit._set_hub_state(lane)
        assert lane._load_state is False

    def test_a_real_hub_keeps_its_own_state(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False, hub_virtual=False)
        lane = rig.lane("lane1")
        lane._load_state = False
        lane.tool_loaded = True
        rig.unit._set_hub_state(lane)
        assert lane._load_state is False

    def test_a_lane_without_a_hub_keeps_its_state(self, monkeypatch: pytest.MonkeyPatch
                                                  ) -> None:
        rig = make_unit(monkeypatch, connected=False)
        lane = rig.lane("lane1")
        lane.hub_obj = None
        lane._load_state = True
        lane.tool_loaded = False
        rig.unit._set_hub_state(lane)
        assert lane._load_state is True


class TestAfcBMCUSetNotReady:
    def test_clears_the_records(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        lane = rig.lane("lane2")
        lane.loaded_to_hub = True
        rig.unit._set_strand(lane, "at_head")
        rig.unit._set_not_ready(lane)
        assert (lane.loaded_to_hub, rig.unit._strand_of(lane)) == (False, None)


class TestAfcBMCUOperation:

    def test_marks_the_operation_and_rebaselines_afterwards(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is False
        with rig.unit._operation():
            assert rig.unit._operation_active is True
            assert rig.unit._prev_states_stale is False
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True

    def test_a_nested_operation_leaves_the_outer_pause_in_place(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        with rig.unit._operation():
            with rig.unit._operation():
                assert rig.unit._operation_active is True
            assert rig.unit._operation_active is True
        assert rig.unit._operation_active is False


class TestAfcBMCUHoldStatusSync:
    def test_counts_the_holds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._hold_status_sync()
        assert (rig.unit._operation_active, rig.unit._operation_holds) == (True, 1)
        rig.unit._hold_status_sync()
        assert (rig.unit._operation_active, rig.unit._operation_holds) == (True, 2)
        assert rig.unit._prev_states_stale is False


class TestAfcBMCUReleaseStatusSync:
    def test_the_last_hold_resumes_the_sync(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._hold_status_sync()
        rig.unit._hold_status_sync()
        rig.unit._release_status_sync()
        assert (rig.unit._operation_active, rig.unit._operation_holds,
                rig.unit._prev_states_stale) == (True, 1, True)
        rig.unit._release_status_sync()
        assert (rig.unit._operation_active, rig.unit._operation_holds) == (False, 0)

    def test_a_release_without_a_hold_stays_at_zero(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._release_status_sync()
        assert (rig.unit._operation_active, rig.unit._operation_holds,
                rig.unit._prev_states_stale) == (False, 0, True)
        rig.unit._hold_status_sync()
        assert (rig.unit._operation_active, rig.unit._operation_holds) == (True, 1)

    def test_an_operation_inside_another_hold_keeps_the_sync_held(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._hold_status_sync()
        with rig.unit._operation():
            assert rig.unit._operation_holds == 2
        assert (rig.unit._operation_active, rig.unit._operation_holds) == (True, 1)


class TestAfcBMCUOnStatus:
    def test_idle_status_updates_the_lanes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._on_status({"present": [1, 0, 1, 0]})
        assert [lane.prep_state for lane in rig.lanes] == [True, False, True, False]

    def test_status_during_an_operation_is_ignored(self, monkeypatch: pytest.MonkeyPatch
                                                   ) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._prev_states_stale = True
        rig.unit._operation_active = True
        rig.unit._on_status({"present": [1, 0, 1, 0]})
        assert [lane.prep_state for lane in rig.lanes] == [False, False, False, False]
        assert rig.unit._prev_states_stale is True
        assert rig.unit._prev_present == {}


class TestAfcBMCUSyncChannelStates:
    @pytest.mark.parametrize("status", [{}, {"present": []}, {"present": None}])
    def test_a_status_without_presence_changes_nothing(
            self, monkeypatch: pytest.MonkeyPatch, status: Dict[str, Any]) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._prev_states_stale = True
        rig.unit._sync_channel_states(status, gcmd=GCMD)
        assert rig.unit._prev_states_stale is True
        assert rig.unit._prev_present == {}
        assert [lane.prep_state for lane in rig.lanes] == [False] * 4

    def test_the_first_frame_only_baselines(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._prev_states_stale = True
        rig.unit._prev_present = {"lane1": False, "lane2": True}
        rig.unit._sync_channel_states({"present": [1, 0, 0, 1]}, gcmd=GCMD)
        assert [lane.prep_state for lane in rig.lanes] == [True, False, False, True]
        assert rig.unit._prev_present == {"lane1": True, "lane2": False, "lane3": False,
                                          "lane4": True}
        assert rig.unit._prev_states_stale is False
        assert all(lane.handle_load_runout.calls == [] for lane in rig.lanes)
        assert rig.logger.messages == []

    def test_a_new_lane_with_no_previous_state_only_baselines(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._sync_channel_states({"present": [1, 0, 0, 0]}, gcmd=GCMD)
        assert rig.unit._prev_present == {"lane1": True, "lane2": False, "lane3": False,
                                          "lane4": False}
        assert all(lane.handle_load_runout.calls == [] for lane in rig.lanes)

    def test_an_insert_goes_to_the_load_handler(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._prev_present = {"lane1": False, "lane2": False, "lane3": False,
                                  "lane4": False}
        rig.unit._sync_channel_states({"present": [0, 0, 1, 0]}, gcmd=GCMD)
        assert rig.lane("lane3").handle_load_runout.calls == [((100.0, True), {})]
        assert rig.lane("lane1").handle_load_runout.calls == []
        assert rig.lane("lane3").prep_state is True
        assert rig.unit._prev_present["lane3"] is True

    def test_a_removal_goes_to_the_runout_handler(self, monkeypatch: pytest.MonkeyPatch
                                                  ) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._prev_present = {"lane1": True, "lane2": True, "lane3": False, "lane4": False}
        rig.unit._sync_channel_states({"present": [1, 0, 0, 0]}, gcmd=GCMD)
        assert rig.lane("lane2").handle_load_runout.calls == [((100.0, False), {})]
        assert rig.lane("lane1").handle_load_runout.calls == []
        assert rig.lane("lane2").prep_state is False
        assert rig.unit._prev_present["lane2"] is False

    def test_an_unchanged_lane_is_not_dispatched(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._prev_present = {"lane1": True, "lane2": False, "lane3": False, "lane4": False}
        rig.unit._sync_channel_states({"present": [1, 0, 0, 0]}, gcmd=GCMD)
        assert all(lane.handle_load_runout.calls == [] for lane in rig.lanes)

    def test_an_insert_while_the_sync_was_held_is_dispatched(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._prev_present = {"lane1": True, "lane2": False, "lane3": False,
                                  "lane4": False}
        with rig.unit._operation():
            rig.unit._on_status({"present": [1, 1, 0, 0]})
        assert rig.lane("lane2").handle_load_runout.calls == []
        rig.unit._on_status({"present": [1, 1, 0, 0]})
        assert rig.lane("lane2").handle_load_runout.calls == [((100.0, True), {})]
        assert rig.lane("lane1").handle_load_runout.calls == []
        assert (rig.unit._prev_states_stale, rig.unit._inserts_after_hold) == (False, False)

    def test_a_removal_while_the_sync_was_held_only_baselines(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._prev_present = {"lane1": True, "lane2": False, "lane3": False,
                                  "lane4": False}
        with rig.unit._operation():
            pass
        rig.unit._on_status({"present": [0, 0, 0, 0]})
        assert all(lane.handle_load_runout.calls == [] for lane in rig.lanes)
        assert rig.unit._prev_present["lane1"] is False

    def test_an_insert_across_a_reconnect_only_baselines(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._prev_present = {"lane1": False, "lane2": False, "lane3": False,
                                  "lane4": False}
        rig.unit._prev_states_stale = True
        rig.unit._sync_channel_states({"present": [1, 0, 0, 0]}, gcmd=GCMD)
        assert all(lane.handle_load_runout.calls == [] for lane in rig.lanes)


@pytest.fixture(autouse=True)
def _no_prep_pull(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """PREP's pull has its own tests; the rest of system_Test runs without it."""
    if request.node.cls not in (TestAfcBMCUMoveLane, TestAfcBMCUPrinterSequences):
        monkeypatch.setattr(afcBMCU, "_move_lane", lambda *_args, **kwargs: None)


class TestAfcBMCUMoveLane:
    @staticmethod
    def _rig(monkeypatch: pytest.MonkeyPatch, end: int = 50, moved: float = 60.0,
             pull_error: Optional[Exception] = None) -> Any:
        rig = make_unit(monkeypatch)
        conn = rig.unit._connected()
        lane = rig.lane("lane1")
        lane.dist_hub = 500.0
        lane.set_tool_loaded = Recorder()  # type: ignore[method-assign]
        rig.feeds = []
        rig.pulled = None
        buffers = iter([50, end])
        meters = iter([1.0, 1.0 + moved / 1000.0])
        monkeypatch.setattr(conn, "channel_buffer_pct", lambda _channel: next(buffers))
        monkeypatch.setattr(conn, "channel_meters", lambda _channel: next(meters))
        monkeypatch.setattr(conn, "channel_route", lambda _channel: ROUTE_EMPTY)
        monkeypatch.setattr(conn, "channel_calibrated", lambda _channel: True)

        def pull(_conn: Any, _channel: int, millimeters: float) -> Dict[str, Any]:
            rig.pulled = millimeters
            if pull_error is not None:
                raise pull_error
            return {}

        def feed(_conn: Any, _channel: int, millimeters: float) -> Dict[str, Any]:
            rig.feeds.append(millimeters)
            return {"ok": True}

        monkeypatch.setattr(rig.unit, "_retract_distance", pull)
        monkeypatch.setattr(rig.unit, "_feed_distance", feed)
        monkeypatch.setattr(rig.unit, "_is_printing", lambda: False)
        rig.logger.messages.clear()
        rig.conn = conn
        return rig

    def test_prep_runs_it_for_a_present_lane(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        calls: List[Any] = []
        monkeypatch.setattr(rig.unit, "_move_lane",
                            lambda lane, _delay, enabled, **kwargs:
                            calls.append((lane.name, enabled)))
        monkeypatch.setattr(rig.unit._connected(), "channel_present", lambda _channel: True)
        rig.unit.system_Test(rig.lane("lane1"), 0.0, False, True, gcmd=GCMD)
        assert calls == [("lane1", True)]

    def test_prep_skips_it_for_an_empty_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        calls: List[Any] = []
        monkeypatch.setattr(rig.unit, "_move_lane",
                            lambda lane, _delay, enabled, **kwargs:
                            calls.append((lane.name, enabled)))
        monkeypatch.setattr(rig.unit._connected(), "channel_present", lambda _channel: False)
        rig.unit.system_Test(rig.lane("lane1"), 0.0, False, False, gcmd=GCMD)
        assert calls == []

    def _lost(self, monkeypatch: pytest.MonkeyPatch, end: int, route: int = ROUTE_LOADED
              ) -> Any:
        """
        The rig with lane1's head sensor reading filament and no lane loaded in the head,
        its channel on `route`.
        """
        rig = self._rig(monkeypatch, end=end)
        _on_head(rig, "lane1")
        monkeypatch.setattr(rig.conn, "channel_route", lambda _channel: route)
        monkeypatch.setattr(rig.conn, "channel_present", lambda _channel: True)
        rig.logger.messages.clear()
        return rig

    def test_a_head_that_lost_its_lane_gets_the_lane_the_gears_hold(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._lost(monkeypatch, end=3)
        lane = rig.lane("lane1")
        rig.unit._unretracted.add("lane1")
        saves = rig.afc.save_vars.call_count
        rig.unit._move_lane(lane, 0.0, True, gcmd=GCMD)
        # pulled although its route is not EMPTY and a record names it
        assert rig.pulled == 100.0
        assert lane.set_tool_loaded.calls == [((), {"gcmd": GCMD})]
        assert rig.unit._unretracted == set()
        assert rig.afc.save_vars.call_count > saves
        assert ("raw", "lane1 is held by the gears of extruder; marking it loaded"
                ) in rig.logger.messages

    def test_a_lane_the_gears_do_not_hold_keeps_its_route_and_records(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._lost(monkeypatch, end=50)
        lane = rig.lane("lane1")
        rig.unit._unretracted.add("lane1")
        rig.unit._move_lane(lane, 0.0, True, gcmd=GCMD)
        assert rig.pulled == 100.0
        assert rig.feeds == pytest.approx([60.0])
        assert lane.set_tool_loaded.calls == []
        assert rig.unit._unretracted == {"lane1"}
        # the route was LOADED before the pull and is committed LOADED again
        assert [item[3] for item in rig.wire.sent(MSG_MARK_LOADED)] == [b"\x00"]
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []

    def test_a_head_afc_has_a_lane_for_is_not_probed(self, monkeypatch: pytest.MonkeyPatch
                                                     ) -> None:
        rig = self._lost(monkeypatch, end=3)
        rig.extruder.lane_loaded = "lane2"
        rig.unit._move_lane(rig.lane("lane1"), 0.0, True, gcmd=GCMD)
        assert rig.pulled is None

    def test_a_head_whose_sensor_reads_clear_is_not_probed(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._lost(monkeypatch, end=3)
        rig.lane("lane1").sensor_readings = [False]
        rig.unit._move_lane(rig.lane("lane1"), 0.0, True, gcmd=GCMD)
        assert rig.pulled is None

    def test_a_head_without_a_sensor_or_a_lane_without_filament_did_not_lose_it(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._lost(monkeypatch, end=3)
        lane = rig.lane("lane1")
        assert rig.unit._head_lost_its_lane(lane, rig.conn) is True
        monkeypatch.setattr(rig.conn, "channel_present", lambda _channel: False)
        assert rig.unit._head_lost_its_lane(lane, rig.conn) is False
        monkeypatch.setattr(rig.conn, "channel_present", lambda _channel: True)
        rig.extruder.tool_start = "virtual"
        assert rig.unit._head_lost_its_lane(lane, rig.conn) is False

    def test_a_held_strand_is_pushed_back_and_marked_loaded(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch, end=3)
        lane = rig.lane("lane1")
        rig.unit._move_lane(lane, 0.0, True, gcmd=GCMD)
        assert rig.pulled == 100.0
        assert rig.feeds == pytest.approx([60.0])
        assert lane.set_tool_loaded.calls == [((), {"gcmd": GCMD})]
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: lane1 PREP pull: buffer 50->3%, moved 60.0mm of 100.0mm"),
            ("raw", "lane1 is held by the gears of extruder; marking it loaded")]

    def test_a_free_strand_is_pushed_back_and_left_alone(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch, end=48, moved=100.0)
        lane = rig.lane("lane1")
        rig.unit._move_lane(lane, 0.0, True, gcmd=GCMD)
        assert rig.feeds == pytest.approx([100.0])
        assert lane.set_tool_loaded.calls == []
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: lane1 PREP pull: buffer 50->48%, moved 100.0mm of 100.0mm")]

    def test_a_jam_at_the_limit_counts_as_held_and_is_still_pushed_back(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch, end=2, moved=40.0, pull_error=BMCUError("jammed"))
        lane = rig.lane("lane1")
        rig.unit._move_lane(lane, 0.0, True, gcmd=GCMD)
        assert lane.set_tool_loaded.calls == [((), {"gcmd": GCMD})]
        assert rig.feeds == pytest.approx([40.0])
        assert rig.logger.messages[0] == ("info", "BMCU BMCU_1: lane1 PREP pull ended: jammed")

    def test_a_cap_below_the_firmware_minimum_skips_the_pull(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        lane = rig.lane("lane1")
        lane.dist_hub = PREP_PULL_MIN_MM - 1.0
        rig.unit._move_lane(lane, 0.0, True, gcmd=GCMD)
        assert rig.pulled is None

    def test_a_pull_that_moved_nothing_feeds_nothing(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch, end=50, moved=0.0, pull_error=BMCUError("link"))
        rig.unit._move_lane(rig.lane("lane1"), 0.0, True, gcmd=GCMD)
        assert rig.feeds == []
        assert rig.lane("lane1").set_tool_loaded.calls == []

    def test_a_failed_push_back_is_a_warning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch, end=50)

        def feed(_conn: Any, _channel: int, _millimeters: float) -> Dict[str, Any]:
            raise BMCUError("gate")
        monkeypatch.setattr(rig.unit, "_feed_distance", feed)
        rig.unit._move_lane(rig.lane("lane1"), 0.0, True, gcmd=GCMD)
        assert rig.logger.messages[-1] == (
            "warning", "BMCU BMCU_1: lane1 not fed back after its PREP pull: gate")

    def test_afcs_prep_setting_off_leaves_the_lane_still(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        lane = rig.lane("lane1")
        lane.prep_state = True
        assert rig.unit._move_lane(lane, 0.0, False, gcmd=GCMD) is True
        assert rig.pulled is None

    def test_no_link_leaves_the_lane_still(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        lane = rig.lane("lane1")
        lane.prep_state = False
        monkeypatch.setattr(rig.unit, "_connected", lambda: None)
        assert rig.unit._move_lane(lane, 0.0, True, gcmd=GCMD) is False
        assert rig.pulled is None

    def test_printing_skips_the_pull(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        monkeypatch.setattr(rig.unit, "_is_printing", lambda: True)
        rig.unit._move_lane(rig.lane("lane1"), 0.0, True, gcmd=GCMD)
        assert rig.pulled is None

    def test_a_lane_already_loaded_skips_the_pull(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        lane = rig.lane("lane1")
        lane.tool_loaded = True
        rig.unit._move_lane(lane, 0.0, True, gcmd=GCMD)
        assert rig.pulled is None

    def test_another_lane_in_the_head_skips_the_pull(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        monkeypatch.setattr(rig.unit, "_head_holders", lambda _lane, _conn: ["lane2"])
        rig.unit._move_lane(rig.lane("lane1"), 0.0, True, gcmd=GCMD)
        assert rig.pulled is None

    def test_an_uncalibrated_channel_skips_the_pull(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        monkeypatch.setattr(rig.conn, "channel_calibrated", lambda _channel: False)
        rig.unit._move_lane(rig.lane("lane1"), 0.0, True, gcmd=GCMD)
        assert rig.pulled is None


class TestAfcBMCUDispatchLoadRunout:
    def test_a_channel_emptying_under_a_held_lane_leaves_the_lane_loaded(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        lane = rig.lane("lane1")
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = "lane1"
        monkeypatch.setattr(rig.unit, "check_runout", lambda _lane: False)
        rig.logger.messages.clear()
        rig.unit._dispatch_load_runout(lane, 1.0, False, gcmd=GCMD)
        assert lane.handle_load_runout.calls == []
        assert lane.tool_loaded is True
        assert lane.extruder_obj.lane_loaded == "lane1"
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: lane1 left its channel while extruder holds it; it stays "
                     "loaded")]

    def test_a_runout_during_a_print_still_reaches_afc(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        lane = rig.lane("lane1")
        lane.extruder_obj.lane_loaded = "lane1"
        monkeypatch.setattr(rig.unit, "check_runout", lambda _lane: True)
        rig.unit._dispatch_load_runout(lane, 1.0, False, gcmd=GCMD)
        assert lane.handle_load_runout.calls == [((1.0, False), {})]

    def test_a_channel_emptying_for_a_lane_no_head_holds_reaches_afc(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        lane = rig.lane("lane1")
        lane.extruder_obj.lane_loaded = "lane2"
        monkeypatch.setattr(rig.unit, "check_runout", lambda _lane: False)
        rig.unit._dispatch_load_runout(lane, 1.0, False, gcmd=GCMD)
        assert lane.handle_load_runout.calls == [((1.0, False), {})]

    def test_an_insert_reaches_afc_with_a_head_holding_the_lane(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        lane = rig.lane("lane1")
        lane.extruder_obj.lane_loaded = "lane1"
        rig.unit._dispatch_load_runout(lane, 1.0, True, gcmd=GCMD)
        assert lane.handle_load_runout.calls == [((1.0, True), {})]

    def test_a_failing_load_is_logged_and_raised_as_an_afc_error(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.afc.function.in_print.return_value = True
        lane = rig.lane("lane1")
        lane.handle_load_runout = Recorder(raises=RuntimeError("boom"))  # type: ignore
        rig.unit._dispatch_load_runout(lane, 1.0, True, gcmd=GCMD)
        assert rig.logger.messages == [("error", "lane1: load handling failed: boom")]
        assert rig.afc.error.AFC_error.call_args_list == [(
            ("Lane lane1 load handling failed: boom\nFilament may still be loaded in the "
             "toolhead, check the toolhead before resuming.",), {"pause": True, "gcmd": GCMD})]

    def test_a_failing_runout_outside_a_print_does_not_pause(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.afc.function.in_print.return_value = False
        lane = rig.lane("lane2")
        lane.handle_load_runout = Recorder(raises=RuntimeError("stuck"))  # type: ignore
        rig.unit._dispatch_load_runout(lane, 1.0, False, gcmd=GCMD)
        assert rig.logger.messages == [("error", "lane2: runout handling failed: stuck")]
        assert rig.afc.error.AFC_error.call_args_list == [(
            ("Lane lane2 runout handling failed: stuck\nFilament may still be loaded in the "
             "toolhead, check the toolhead before resuming.",), {"pause": False, "gcmd": GCMD})]

    def test_a_failing_error_report_is_logged_at_debug(self, monkeypatch: pytest.MonkeyPatch
                                                       ) -> None:
        rig = make_unit(monkeypatch, connected=False)
        lane = rig.lane("lane1")
        lane.handle_load_runout = Recorder(raises=RuntimeError("boom"))  # type: ignore
        rig.afc.error.AFC_error.side_effect = RuntimeError("no pause")
        rig.unit._dispatch_load_runout(lane, 1.0, False, gcmd=GCMD)
        assert rig.logger.messages == [
            ("error", "lane1: runout handling failed: boom"),
            ("debug", "Unable to raise AFC error for the failed runout handler")]


class TestAfcBMCUPushAllSlots:
    def test_sends_every_lane_to_its_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _give_temps(rig, [210, 230, None, 250])
        for lane, color, material in zip(rig.lanes, ["FF0000", "00FF00", "0000FF", "ABCDEF"],
                                         ["PLA", "PETG", "ABS", "TPU"]):
            lane.color = color
            lane.material = material
        rig.unit._push_all_slots(0.0)
        assert _slots(rig) == [
            {"channel": 0, "color": "FF0000", "temperature_min": 210, "temperature_max": 210,
             "name": "lane1", "material": "PLA"},
            {"channel": 1, "color": "00FF00", "temperature_min": 230, "temperature_max": 230,
             "name": "lane2", "material": "PETG"},
            {"channel": 2, "color": "0000FF", "temperature_min": 0, "temperature_max": 0,
             "name": "lane3", "material": "ABS"},
            {"channel": 3, "color": "ABCDEF", "temperature_min": 250, "temperature_max": 250,
             "name": "lane4", "material": "TPU"},
        ]
        assert rig.logger.messages == []

    def test_without_a_link_nothing_is_sent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._conn = None
        rig.unit._push_all_slots(0.0)
        assert _slots(rig) == []


class TestAfcBMCUPushSlot:
    def test_sends_the_temperature_as_minimum_and_maximum(self, monkeypatch: pytest.MonkeyPatch
                                                          ) -> None:
        rig = make_unit(monkeypatch)
        _give_temps(rig, [215])
        lane = rig.lane("lane1")
        lane.color = "12AB34"
        lane.material = "PETG"
        rig.unit._push_slot(lane)
        assert _slots(rig) == [
            {"channel": 0, "color": "12AB34", "temperature_min": 215, "temperature_max": 215,
             "name": "lane1", "material": "PETG"}]
        assert rig.logger.messages == []

    def test_without_a_link_nothing_is_sent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _give_temps(rig, [200])
        rig.unit._conn = None
        rig.unit._push_slot(rig.lane("lane1"))
        assert _slots(rig) == []
        assert rig.logger.messages == []

    def test_during_an_operation_nothing_is_sent(self, monkeypatch: pytest.MonkeyPatch
                                                 ) -> None:
        rig = make_unit(monkeypatch)
        _give_temps(rig, [200])
        rig.unit._operation_active = True
        rig.unit._push_slot(rig.lane("lane1"))
        assert _slots(rig) == []
        assert rig.logger.messages == []

    def test_a_refused_slot_is_only_a_debug_line(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _give_temps(rig, [200])
        connection_of(rig).set_slot = Recorder(  # type: ignore[method-assign]
            raises=BMCUError("refused"))
        rig.unit._push_slot(rig.lane("lane1"))
        assert rig.logger.messages == [
            ("debug", f"BMCU {UNIT}: slot info for lane1 not set: refused")]

    def test_a_bad_value_is_only_a_debug_line(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _give_temps(rig, [70000])
        rig.unit._push_slot(rig.lane("lane1"))
        assert _slots(rig) == []
        assert rig.wire.sent(MSG_SET_SLOT_INFO) == []
        assert rig.logger.messages == [
            ("debug", f"BMCU {UNIT}: slot info for lane1 not set: slot temperatures must be "
                      "within 0..65535 with minimum <= maximum")]


class TestAfcBMCULogDelta:
    def test_without_a_delta_logger_nothing_happens(self, monkeypatch: pytest.MonkeyPatch
                                                    ) -> None:
        rig = make_unit(monkeypatch, connected=False)
        assert not hasattr(rig.afc, "afcDeltaTime")
        rig.unit._log_delta("moved")
        assert rig.logger.messages == []

    def test_logs_with_the_running_clock(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        delta = _DeltaTime(start_time=5.0)
        rig.afc.afcDeltaTime = delta  # type: ignore[attr-defined]
        rig.unit._log_delta("moved")
        assert delta.started == 0
        assert delta.logged == ["moved"]

    def test_starts_the_clock_first_when_it_was_not_started(self, monkeypatch: pytest.MonkeyPatch
                                                            ) -> None:
        rig = make_unit(monkeypatch, connected=False)
        delta = _DeltaTime(start_time=None)
        rig.afc.afcDeltaTime = delta  # type: ignore[attr-defined]
        rig.unit._log_delta("moved")
        assert delta.started == 1
        assert delta.start_time == 1.0
        assert delta.logged == ["moved"]

    def test_a_failing_logger_never_breaks_the_move(self, monkeypatch: pytest.MonkeyPatch
                                                    ) -> None:
        rig = make_unit(monkeypatch, connected=False)
        delta = _DeltaTime(start_time=5.0, raises=RuntimeError("clock not started"))
        rig.afc.afcDeltaTime = delta  # type: ignore[attr-defined]
        rig.unit._log_delta("moved")
        assert delta.logged == []
        assert rig.logger.messages == []


class TestAfcBMCULaneLoaded:
    def test_sets_the_led_and_pushes_the_slot_off_the_callers_path(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _give_temps(rig, [220])
        lane = rig.lane("lane1")
        lane.color = "336699"
        rig.unit.lane_loaded(lane, gcmd=GCMD)  # type: ignore[arg-type]
        assert lane.current_led_state == "loaded"
        rig.afc.function.afc_led.assert_called_once_with("0,1,0,0", "AFC_Indicator:1")
        assert len(rig.reactor.callbacks) == 1
        assert rig.reactor.callbacks[0][1] is None
        assert _slots(rig) == []
        rig.reactor.run_callbacks()
        assert _slots(rig) == [
            {"channel": 0, "color": "336699", "temperature_min": 220, "temperature_max": 220,
             "name": "lane1", "material": "PLA"}]
        assert rig.logger.messages == []

    def test_an_unchanged_led_state_is_not_applied_again(self, monkeypatch: pytest.MonkeyPatch
                                                         ) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        lane.current_led_state = "loaded"
        rig.unit.lane_loaded(lane, gcmd=GCMD)  # type: ignore[arg-type]
        rig.afc.function.afc_led.assert_not_called()
        assert len(rig.reactor.callbacks) == 1


NO_FILAMENT = 3
BUFFER_LIMIT = 5
TIMEOUT = 2
CALIBRATION_RANGE = 12
DISTANCE_LIMIT = 11
CONTACT = 10
TARGET = 1


def _script(rig: UnitRig, state: int = OP_STATE_DONE, reason: int = TARGET,
            measured_mm: float = 0.0) -> None:
    rig.wire.op_script.append({"state": state, "reason": reason, "measured_mm": measured_mm})


STAGE_TEXT = {
    0: "Preparing",
    1: "Release all buffers - reading neutral position",
    2: "BLUE light: press the lit buffer fully DOWN to the lower end, then release it",
    3: "Release the lit buffer",
    4: "RED light: pull the lit buffer fully UP to the upper end, then release it",
    5: "Release the lit buffer",
    6: "Testing motor and magnetic encoder, then saving",
}
PROCEDURE = (
    "Keep the channels empty: no filament in the BMCU channels or the route.\n"
    "Do not touch the buffers while the neutral position is read.\n"
    "Then for each lit lane: BLUE light means press the buffer fully DOWN and let go, RED "
    "light means pull it fully UP and let go.\n"
    "Then the motor and magnetic encoder are tested and the calibration is saved.\n"
    "Each step waits about 30 s.")
NO_FILAMENT_TEXT = "calibration needs an empty route and no filament detected (BMCU-Klipper)"
FOUR_LANES = (("B1", 1), ("B2", 2), ("B3", 3), ("B4", 4))
LANE1_TO_4 = (("lane1", 1), ("lane2", 2), ("lane3", 3), ("lane4", 4))


def _started(*lanes: str) -> str:
    """
    :return str: the start line and the procedure, as the console shows them
    """
    return f"BMCU_1 automatic calibration started for {', '.join(lanes)}\n{PROCEDURE}"


def _cal_rig(monkeypatch: pytest.MonkeyPatch,
             lanes: Tuple[Tuple[str, int], ...] = LANE1_TO_4, **kwargs: Any) -> UnitRig:
    """
    A connected unit whose four channels are empty, as a calibration needs them.

    :param monkeypatch: pytest monkeypatch
    :param lanes: (name, index) pairs
    :param kwargs: make_unit arguments
    :return UnitRig: the rig
    """
    rig = make_unit(monkeypatch, lanes=lanes, **kwargs)
    rig.wire.present = [0, 0, 0, 0]
    return rig


def _status_fields(rig: UnitRig) -> Dict[str, Any]:
    """
    Make the scripted firmware answer STATUS with fields BmcuWire does not model
    (connected_mask, the operation fields, auto), or any it does model, overridden.

    :param rig: the rig
    :return dict: status_payload keyword overrides; edit it between frames
    """
    wire = rig.wire
    extra: Dict[str, Any] = {}

    def payload(op: Optional[Dict[str, Any]] = None) -> bytes:
        fields: Dict[str, Any] = {
            "route": list(wire.route), "motion": list(wire.motion),
            "present": list(wire.present), "buffer_pct": list(wire.buffer_pct),
            "cal_mask": wire.cal_mask, "error_flags": wire.error_flags,
            "meters": list(wire.meters), "pwm": list(wire.pwm), "session": wire.session,
            "event_counter": wire.event_counter,
            "op_id": op["op_id"] if op else 0, "op_type": op["op_type"] if op else 0,
            "op_channel": op["channel"] if op else 0,
            "op_state": OP_STATE_RUNNING if op else OP_STATE_IDLE}
        fields.update(extra)
        return status_payload(**fields)
    wire.status_payload = payload  # type: ignore[method-assign]
    return extra


def _calibrating(rig: UnitRig, extra: Dict[str, Any], stage: int, channel: int,
                 progress: int = 0) -> None:
    """
    Make the firmware report its automatic calibration at a stage, and deliver the status.

    :param rig: the rig
    :param extra: the _status_fields dict
    :param stage: the auto calibration stage
    :param channel: the channel being calibrated, 0xFF for none
    :param progress: the progress percentage
    """
    extra.update({"op_type": OP_BUFFER_CALIBRATION, "op_channel": channel,
                  "op_state": OP_STATE_RUNNING,
                  "auto": [stage, progress, 0x0F, 0, OP_STATE_RUNNING, 0]})
    push_status(rig)


def _calibration_finished(rig: UnitRig, extra: Dict[str, Any], state: int = OP_STATE_DONE,
                          reason: int = TARGET) -> None:
    """
    The firmware ends the calibration: its status leaves RUNNING and the OP_RESULT is sent.

    :param rig: the rig
    :param extra: the _status_fields dict
    :param state: final state
    :param reason: the reason code
    """
    extra.update({"op_type": OP_BUFFER_CALIBRATION, "op_state": state, "op_reason": reason,
                  "auto": [0, 0, 0x0F, 0x0F if state == OP_STATE_DONE else 0, state, reason]})
    rig.module.port.unsolicited.append(  # type: ignore[union-attr]
        rig.wire.finish_op(state, reason))
    push_status(rig)


def _hang(rig: UnitRig) -> None:
    """
    Let the next started operation run until the test finishes it.

    :param rig: the rig
    """
    rig.wire.op_script.append({"hang": True})


def _stage(rig: UnitRig, name: str = "lane1", dist_hub: float = 60.0, load_to_hub: bool = True,
           loaded_to_hub: bool = False, prep_state: bool = True) -> Any:
    lane = rig.lane(name)
    lane.dist_hub = dist_hub
    lane.load_to_hub = load_to_hub
    lane.loaded_to_hub = loaded_to_hub
    lane.prep_state = prep_state
    return lane


class TestAfcBMCUPrepLoad:
    def test_does_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig)
        assert rig.unit.prep_load(lane, gcmd=GCMD) is None
        assert rig.wire.received == []
        assert rig.logger.messages == []
        assert lane.loaded_to_hub is False
        assert rig.afc.save_vars.call_count == 0


class TestAfcBMCUPrepPostLoad:
    def test_feeds_dist_hub_and_marks_the_lane_staged(self, monkeypatch: pytest.MonkeyPatch
                                                      ) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig)
        lane._load_state = True
        _script(rig, reason=TARGET, measured_mm=60.0)
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        feeds = rig.wire.sent(MSG_FEED_DISTANCE)
        assert len(feeds) == 1
        assert struct.unpack("<BfBI", feeds[0][3]) == (0, 60.0, 82, 100000)
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: lane1 staged at the merger (dist_hub=60mm)")]
        assert lane.loaded_to_hub is True
        assert lane._load_state is False
        assert rig.unit._staged == {"lane1"}
        assert rig.wire.sent(MSG_MARK_UNLOADED)[0][3] == b"\x00"
        assert rig.wire.route[0] == ROUTE_EMPTY
        assert rig.afc.save_vars.call_count == 1
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True

    def test_unit_load_to_hub_true_overrides_the_lane_option(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"load_to_hub": True})
        lane = _stage(rig, load_to_hub=False)
        _script(rig, reason=TARGET, measured_mm=60.0)
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        assert len(rig.wire.sent(MSG_FEED_DISTANCE)) == 1
        assert lane.loaded_to_hub is True

    def test_unit_load_to_hub_false_overrides_the_lane_option(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"load_to_hub": False})
        lane = _stage(rig, load_to_hub=True)
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert lane.loaded_to_hub is False
        assert rig.logger.messages == []
        assert rig.afc.save_vars.call_count == 0

    def test_lane_load_to_hub_false_does_not_feed(self, monkeypatch: pytest.MonkeyPatch
                                                  ) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, load_to_hub=False)
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert lane.loaded_to_hub is False
        assert rig.logger.messages == []

    def test_an_unretracted_lane_is_never_fed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, load_to_hub=True, loaded_to_hub=False, prep_state=True)
        rig.unit._unretracted.add("lane1")
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        rig.unit.on_filament_insert(lane, gcmd=GCMD)
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert lane.loaded_to_hub is False
        assert rig.unit._unretracted == {"lane1"}
        assert rig.afc.save_vars.call_count == 0

    @pytest.mark.parametrize("record", ["_at_head", "_in_tool"])
    def test_a_lane_at_the_head_or_in_the_nozzle_is_never_fed(
            self, monkeypatch: pytest.MonkeyPatch, record: str) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig)
        getattr(rig.unit, record).add("lane1")
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert rig.afc.save_vars.call_count == 0

    def test_a_lane_in_the_toolhead_is_never_fed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig)
        lane.tool_loaded = True
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert rig.afc.save_vars.call_count == 0

    def test_lane_without_filament_does_not_feed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, prep_state=False)
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert lane.loaded_to_hub is False
        assert rig.logger.messages == []

    def test_disconnected_unit_does_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        lane = _stage(rig)
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        assert lane.loaded_to_hub is False
        assert rig.logger.messages == []
        assert rig.afc.save_vars.call_count == 0
        assert rig.unit._prev_states_stale is False

    def test_a_refused_feed_logs_the_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig)
        rig.wire.refuse[MSG_FEED_DISTANCE] = 5
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        assert rig.logger.messages == [
            ("error", "BMCU BMCU_1: staging lane1 at the hub failed: "
                      "BMCU BMCU_1: command rejected, error 5")]
        assert lane.loaded_to_hub is False
        assert rig.afc.save_vars.call_count == 0
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True

    def test_a_value_error_logs_the_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig)
        rig.unit._feed_distance = Recorder(raises=ValueError("bad distance"))  # type: ignore
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        assert rig.logger.messages == [
            ("error", "BMCU BMCU_1: staging lane1 at the hub failed: bad distance")]
        assert lane.loaded_to_hub is False
        assert rig.afc.save_vars.call_count == 0

    def test_buffer_limit_counts_as_staged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig)
        _script(rig, state=OP_STATE_FAILED, reason=BUFFER_LIMIT, measured_mm=33.4)
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: lane1 met resistance after 33mm of 60mm, treating it as "
                     "staged at the merger")]
        assert lane.loaded_to_hub is True
        assert rig.afc.save_vars.call_count == 1

    def test_any_other_stop_is_an_error_and_not_staged(self, monkeypatch: pytest.MonkeyPatch
                                                       ) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig)
        lane._load_state = True
        _script(rig, state=OP_STATE_FAILED, reason=TIMEOUT, measured_mm=12.0)
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        assert rig.logger.messages == [
            ("error", "BMCU BMCU_1: staging lane1 at the hub stopped: timeout after 12mm")]
        assert lane.loaded_to_hub is False
        assert lane._load_state is True
        assert rig.afc.save_vars.call_count == 0


class TestAfcBMCUEjectLane:
    def test_disconnected_unit_logs_and_leaves_the_lane(self, monkeypatch: pytest.MonkeyPatch
                                                        ) -> None:
        rig = make_unit(monkeypatch, connected=False)
        lane = _stage(rig, loaded_to_hub=True)
        rig.unit.eject_lane(lane, gcmd=GCMD)
        assert rig.logger.messages == [
            ("error", "BMCU BMCU_1: not connected, cannot eject lane1")]
        assert lane.loaded_to_hub is True

    def test_lane_in_the_toolhead_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, loaded_to_hub=True)
        lane.tool_loaded = True
        rig.unit.eject_lane(lane, gcmd=GCMD)
        assert rig.logger.messages == [
            ("error", "BMCU BMCU_1: lane1 is loaded in the toolhead, run TOOL_UNLOAD first")]
        assert rig.wire.received == []
        assert lane.loaded_to_hub is True

    def test_a_loaded_route_is_marked_unloaded_then_retracted(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, loaded_to_hub=True)
        lane._load_state = True
        rig.wire.route[0] = ROUTE_LOADED
        push_status(rig)
        rig.wire.received.clear()
        _script(rig, reason=CONTACT)
        rig.unit.eject_lane(lane, gcmd=GCMD)
        assert [item[0] for item in rig.wire.received] == [MSG_MARK_UNLOADED,
                                                          MSG_CHANNEL_RETRACT]
        assert rig.wire.sent(MSG_MARK_UNLOADED)[0][3] == b"\x00"
        assert rig.wire.sent(MSG_CHANNEL_RETRACT)[0][3] == b"\x00"
        assert rig.wire.route[0] == ROUTE_EMPTY
        assert rig.logger.messages == []
        assert lane.loaded_to_hub is False
        assert lane._load_state is False
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True

    def test_the_retract_is_waited_for_the_unload_timeout(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, loaded_to_hub=True)
        conn = connection_of(rig)
        waits: List[float] = []
        original = conn.wait_for_op

        def wait_for_op(op_id: int, timeout: float, *args: Any, **kwargs: Any) -> Any:
            waits.append(timeout)
            return original(op_id, timeout, *args, **kwargs)
        conn.wait_for_op = wait_for_op  # type: ignore[method-assign]
        _script(rig, reason=CONTACT)
        rig.unit.eject_lane(lane, gcmd=GCMD)
        assert rig.unit.unload_timeout == 60.0
        assert waits == [60.0]

    def test_a_retract_that_times_out_is_aborted_with_the_wait(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, loaded_to_hub=True)
        rig.unit._unretracted.add("lane1")
        monkeypatch.setattr(rig.unit, "_retract_lane", Recorder(result=None))
        conn = connection_of(rig)
        conn.wait_for_op = Recorder(  # type: ignore[method-assign]
            raises=BMCUTimeoutError("operation 1 did not finish in 60s"))
        rig.wire.received.clear()
        rig.unit.eject_lane(lane, gcmd=GCMD)
        assert [item[0] for item in rig.wire.received] == [MSG_CHANNEL_RETRACT, MSG_ABORT_OP]
        assert rig.logger.messages == [(
            "error", "BMCU BMCU_1: eject failed for lane1: operation 1 did not finish in 60s")]
        assert lane.loaded_to_hub is True
        assert rig.unit._unretracted == {"lane1"}

    def test_a_refused_abort_after_a_timeout_is_ignored(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, loaded_to_hub=True)
        conn = connection_of(rig)
        conn.wait_for_op = Recorder(  # type: ignore[method-assign]
            raises=BMCUTimeoutError("operation 1 did not finish in 60s"))
        rig.wire.refuse[MSG_ABORT_OP] = 2
        rig.unit.eject_lane(lane, gcmd=GCMD)
        assert len(rig.wire.sent(MSG_ABORT_OP)) == 1
        assert rig.logger.messages == [(
            "error", "BMCU BMCU_1: eject failed for lane1: operation 1 did not finish in 60s")]
        assert lane.loaded_to_hub is True

    def test_another_failure_is_not_aborted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, loaded_to_hub=True)
        rig.unit._unretracted.add("lane1")
        monkeypatch.setattr(rig.unit, "_retract_lane", Recorder(result=None))
        connection_of(rig).wait_for_op = Recorder(  # type: ignore[method-assign]
            raises=BMCUError("link dropped"))
        rig.unit.eject_lane(lane, gcmd=GCMD)
        assert rig.wire.sent(MSG_ABORT_OP) == []
        assert rig.logger.messages == [
            ("error", "BMCU BMCU_1: eject failed for lane1: link dropped")]
        assert lane.loaded_to_hub is True
        assert rig.unit._unretracted == {"lane1"}

    def test_a_finished_eject_clears_both_records(self, monkeypatch: pytest.MonkeyPatch
                                                  ) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, name="lane2", loaded_to_hub=True)
        rig.unit._unretracted.update({"lane2", "lane3"})
        monkeypatch.setattr(rig.unit, "_retract_lane", Recorder(result=None))
        _script(rig, reason=CONTACT)
        rig.unit.eject_lane(lane, gcmd=GCMD)
        assert rig.unit._unretracted == {"lane3"}
        assert lane.loaded_to_hub is False
        assert rig.logger.messages == []

    def test_an_eject_with_no_filament_clears_both_records(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, name="lane3", loaded_to_hub=True)
        rig.unit._unretracted.update({"lane3", "lane4"})
        monkeypatch.setattr(rig.unit, "_retract_lane", Recorder(result=None))
        assert connection_of(rig).channel_present(2) is False
        rig.unit.eject_lane(lane, gcmd=GCMD)
        assert rig.unit._unretracted == {"lane4"}
        assert lane.loaded_to_hub is False
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: no filament in channel 3 to eject for lane3")]

    def test_a_channel_without_filament_is_not_retracted(self, monkeypatch: pytest.MonkeyPatch
                                                         ) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, name="lane3", loaded_to_hub=True)
        rig.unit.eject_lane(lane, gcmd=GCMD)
        assert rig.wire.sent(MSG_CHANNEL_RETRACT) == []
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: no filament in channel 3 to eject for lane3")]
        assert lane.loaded_to_hub is False

    def test_a_retract_that_stops_early_logs_the_reason(self, monkeypatch: pytest.MonkeyPatch
                                                        ) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, loaded_to_hub=True)
        rig.unit._unretracted.add("lane1")
        monkeypatch.setattr(rig.unit, "_retract_lane", Recorder(result=None))
        _script(rig, state=OP_STATE_FAILED, reason=NO_FILAMENT, measured_mm=41.2)
        rig.unit.eject_lane(lane, gcmd=GCMD)
        assert rig.logger.messages == [
            ("error", "BMCU BMCU_1: eject of lane1 stopped: no_filament after 41mm")]
        assert lane.loaded_to_hub is True
        assert rig.unit._unretracted == {"lane1"}

    def test_a_refused_retract_logs_and_keeps_the_records(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, loaded_to_hub=True)
        rig.unit._unretracted.add("lane1")
        monkeypatch.setattr(rig.unit, "_retract_lane", Recorder(result=None))
        rig.wire.refuse[MSG_CHANNEL_RETRACT] = 9
        rig.unit.eject_lane(lane, gcmd=GCMD)
        assert rig.logger.messages == [
            ("error", "BMCU BMCU_1: eject failed for lane1: "
                      "BMCU BMCU_1: command rejected, error 9")]
        assert lane.loaded_to_hub is True
        assert rig.unit._unretracted == {"lane1"}
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True


class TestAfcBMCULaneMove:
    def test_disconnected_unit_logs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit.lane_move(rig.lane("lane1"), 100.0, "mode")
        assert rig.logger.messages == [("error", "BMCU BMCU_1: not connected for lane_move")]

    def test_positive_distance_feeds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _script(rig, reason=TARGET, measured_mm=150.0)
        rig.unit.lane_move(rig.lane("lane2"), 150.0, "mode")
        feeds = rig.wire.sent(MSG_FEED_DISTANCE)
        assert len(feeds) == 1
        assert struct.unpack("<BfBI", feeds[0][3]) == (1, 150.0, 82, 100000)
        assert rig.wire.sent(MSG_RUNTIME_SYNC) == []
        assert rig.logger.messages == []
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True

    def test_a_feed_that_stops_early_warns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _script(rig, state=OP_STATE_FAILED, reason=BUFFER_LIMIT, measured_mm=42.4)
        rig.unit.lane_move(rig.lane("lane1"), 150.0, "mode")
        assert rig.logger.messages == [
            ("warning", "BMCU BMCU_1: lane1 move stopped: buffer_limit after 42mm")]

    def test_negative_distance_retracts_the_absolute_distance(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        retract = Recorder()
        rig.unit._retract_distance = retract  # type: ignore[method-assign]
        rig.unit.lane_move(rig.lane("lane3"), -30.0, "mode")
        assert retract.calls == [((connection_of(rig), 2, 30.0), {})]
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert rig.logger.messages == []
        assert rig.unit._operation_active is False

    def test_negative_distance_runs_a_pull_back_with_the_temporary_length(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit.lane_move(rig.lane("lane1"), -30.0, "mode")
        syncs = [item[3] for item in rig.wire.sent(MSG_RUNTIME_SYNC)]
        assert syncs == [
            pack_runtime_sync(82, 80.0, 80.0, 12.0, 20000.0, 40, [30.0, 200.0, 200.0, 200.0],
                              [120.0] * 4, (255, 255, 255)),
            pack_runtime_sync(82, 80.0, 80.0, 12.0, 20000.0, 40, [200.0] * 4, [120.0] * 4,
                              (255, 255, 255))]
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert rig.logger.messages == []

    def test_zero_distance_does_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        retract = Recorder()
        rig.unit._retract_distance = retract  # type: ignore[method-assign]
        rig.unit.lane_move(rig.lane("lane1"), 0.0, "mode")
        assert retract.calls == []
        assert rig.wire.received == []
        assert rig.logger.messages == []

    def test_a_refused_feed_logs_the_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.refuse[MSG_FEED_DISTANCE] = 5
        rig.unit.lane_move(rig.lane("lane1"), 100.0, "mode")
        assert rig.logger.messages == [
            ("error", "BMCU BMCU_1: lane_move failed for lane1: "
                      "BMCU BMCU_1: command rejected, error 5")]
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True

    def test_a_value_error_from_the_retract_logs_the_error(self, monkeypatch: pytest.MonkeyPatch
                                                           ) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._retract_distance = Recorder(raises=ValueError("bad length"))  # type: ignore
        rig.unit.lane_move(rig.lane("lane1"), -50.0, "mode")
        assert rig.logger.messages == [
            ("error", "BMCU BMCU_1: lane_move failed for lane1: bad length")]


class TestAfcBMCUIsPrinting:
    def test_printing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.afc.function.is_printing.return_value = 1
        assert rig.unit._is_printing() is True

    def test_a_failing_query_is_not_printing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.afc.function.is_printing.side_effect = RuntimeError("no toolhead")
        assert rig.unit._is_printing() is False


class TestAfcBMCUCheckRunout:
    def test_printing_is_a_runout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.afc.function.is_printing.return_value = 1
        assert rig.unit.check_runout(rig.lane("lane1")) is True

    def test_a_failing_query_is_no_runout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.afc.function.is_printing.side_effect = RuntimeError("no toolhead")
        assert rig.unit.check_runout(rig.lane("lane1")) is False
        assert rig.logger.messages == []


class TestAfcBMCUOnFilamentInsert:
    def test_stages_the_lane_then_sends_the_insert_event(self, monkeypatch: pytest.MonkeyPatch
                                                         ) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        order: List[str] = []
        stage = Recorder()

        def prep(arg: Any, gcmd: Any) -> None:
            order.append("prep")
            stage(arg, gcmd=gcmd)

        rig.unit.prep_post_load = prep  # type: ignore[method-assign]
        rig.printer.register_event_handler("afc:lane_inserted",
                                           lambda arg: order.append(f"event {arg.name}"))
        rig.unit.on_filament_insert(lane, gcmd=GCMD)
        assert stage.calls == [((lane,), {"gcmd": GCMD})]
        assert order == ["prep", "event lane1"]
        assert rig.logger.messages == []

    def test_a_staging_failure_is_logged_and_the_event_still_goes_out(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane2")
        events: List[str] = []
        rig.unit.prep_post_load = Recorder(raises=RuntimeError("boom"))  # type: ignore
        rig.printer.register_event_handler("afc:lane_inserted",
                                           lambda arg: events.append(arg.name))
        rig.unit.on_filament_insert(lane, gcmd=GCMD)
        assert rig.logger.messages == [
            ("error", "BMCU BMCU_1: prep_post_load error for lane2: boom")]
        assert events == ["lane2"]

    def test_real_staging_feeds_the_lane_to_the_hub(self, monkeypatch: pytest.MonkeyPatch
                                                    ) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig)
        events: List[str] = []
        rig.printer.register_event_handler("afc:lane_inserted",
                                           lambda arg: events.append(arg.name))
        _script(rig, reason=TARGET, measured_mm=60.0)
        rig.unit.on_filament_insert(lane, gcmd=GCMD)
        assert len(rig.wire.sent(MSG_FEED_DISTANCE)) == 1
        assert lane.loaded_to_hub is True
        assert events == ["lane1"]


class TestAfcBMCUOnFilamentRemove:
    def test_clears_the_hub_flag_and_the_virtual_hub_signal(self, monkeypatch: pytest.MonkeyPatch
                                                            ) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, loaded_to_hub=True)
        lane._load_state = True
        rig.unit.on_filament_remove(lane, gcmd=GCMD)
        assert lane.loaded_to_hub is False
        assert lane._load_state is False
        assert rig.logger.messages == []

    def test_clears_the_unretracted_state_of_that_lane_only(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._unretracted.update({"lane1", "lane2"})
        rig.unit.on_filament_remove(rig.lane("lane1"), gcmd=GCMD)
        assert rig.unit._unretracted == {"lane2"}


NOT_CONNECTED = "<span class=error--text>BMCU NOT CONNECTED</span>"
NOT_CALIBRATED = ("<span class=warning--text>BUFFER NOT CALIBRATED, run "
                  "AFC_BMCU_CALIBRATE_BUFFER UNIT=BMCU_1 LANE=lane1</span> ")
EMPTY = "<span class=success--text>EMPTY READY FOR SPOOL</span>"
LOCKED = ("<span class=success--text>LOCKED</span>"
          "<span class=success--text> AND LOADED</span>")


def _log(msg: str) -> list:
    # "T0" is padded to three characters by the lane line's format spec.
    return [("info", f"lane1 tool cmd: T0  {msg}")]


def _in_tool(rig: UnitRig, name: str = "lane1") -> Any:
    lane = rig.lane(name)
    lane.tool_loaded = True
    lane.extruder_obj.lane_loaded = name
    return lane


class TestAfcBMCUSystemTest:
    def test_disconnected_unit_fails_the_prep(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        lane = rig.lane("lane1")
        assert rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD) is False
        assert rig.logger.messages == _log(NOT_CONNECTED)
        assert lane.unsync_to_extruder.calls == [((False,), {"gcmd": GCMD})]
        assert lane.send_lane_data.call_count == 1
        assert lane.do_enable.calls == [((False,), {})]
        assert lane.set_afc_prep_done.call_count == 1
        assert lane.current_led_state == ""
        assert lane.status is None

    def test_empty_channel_is_ready_for_a_spool(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane3")
        lane.prep_state = True
        lane.loaded_to_hub = True
        rig.unit._unretracted.add("lane3")
        lane._load_state = True
        assert rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD) is True
        assert rig.logger.messages == [
            ("info", "lane3 tool cmd: T0  " + EMPTY)]
        assert lane.prep_state is False
        assert lane.loaded_to_hub is False
        assert rig.unit._unretracted == set()
        assert lane._load_state is False
        assert lane.current_led_state == "not_ready"
        assert lane.set_afc_prep_done.call_count == 1

    def test_a_present_channel_is_loaded_and_locked(self, monkeypatch: pytest.MonkeyPatch
                                                    ) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        illuminate = Recorder()
        rig.unit.lane_illuminate_spool = illuminate  # type: ignore[method-assign]
        assert rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD) is True
        assert lane.status == AFCLaneState.LOADED
        assert lane.current_led_state == "loaded"
        assert illuminate.calls == [((lane,), {})]
        assert len(rig.reactor.callbacks) == 1
        assert rig.logger.messages == _log(LOCKED)
        assert lane.enable_buffer.call_count == 0
        assert lane.sync_to_extruder.call_count == 0
        assert rig.wire.sent(MSG_SET_MOTION) == []

    def test_a_failed_status_refresh_is_logged_and_prep_goes_on(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        connection_of(rig).refresh = Recorder(  # type: ignore[method-assign]
            raises=BMCUError("link busy"))
        assert rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD) is True
        assert rig.logger.messages == [
            ("debug", "BMCU BMCU_1: status refresh failed during PREP: link busy")] + _log(LOCKED)

    def test_the_refresh_picks_up_a_removed_spool(self, monkeypatch: pytest.MonkeyPatch
                                                  ) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        rig.wire.present[0] = 0
        assert rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD) is True
        assert len(rig.wire.sent(MSG_GET_STATUS)) == 1
        assert lane.prep_state is False
        assert rig.logger.messages == _log(EMPTY)

    def test_an_uncalibrated_buffer_adds_the_warning(self, monkeypatch: pytest.MonkeyPatch
                                                     ) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        rig.wire.cal_mask = 0x0E
        assert rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD) is True
        assert rig.logger.messages == _log(NOT_CALIBRATED + LOCKED)

    def test_absent_filament_with_the_hub_signal_set_is_a_fault(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, hub_virtual=False)
        lane = rig.lane("lane3")
        lane._load_state = True
        assert rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD) is False
        assert lane.current_led_state == "fault"
        assert lane.status is None
        assert lane._load_state is True
        assert rig.logger.messages == [
            ("info", "lane3 tool cmd: T0  <span class=error--text>CHECK FILAMENT Prep: False - "
                     "Load: True</span>")]
        assert lane.set_afc_prep_done.call_count == 1

    def test_absent_filament_on_a_real_hub_with_no_signal_is_empty(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, hub_virtual=False)
        lane = rig.lane("lane3")
        lane._load_state = False
        assert rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD) is True
        assert lane.current_led_state == "not_ready"
        assert rig.logger.messages == [("info", "lane3 tool cmd: T0  " + EMPTY)]

    def test_a_lane_found_in_the_active_tool_is_tooled_and_followed_again(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._toolhead_active = True
        lane = _in_tool(rig)
        lane.sensor = True
        lane.extruder_obj.prep_on_shuttle_check = Recorder(result=" SHUTTLE")
        rig.afc.current = "lane1"
        lane._load_state = False
        lane.loaded_to_hub = False
        events: List[Any] = []
        rig.printer.register_event_handler("afc:tool_loaded", events.append)
        assert rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD) is True
        assert lane.loaded_to_hub is True
        assert lane._load_state is True
        assert lane.sync_to_extruder.call_count == 1
        assert lane.extruder_obj.prep_on_shuttle_check.calls == [((lane,), {"gcmd": GCMD})]
        assert rig.afc.spool.set_active_spool.call_args_list == [((7,), {})]
        assert lane.current_led_state == "tool_loaded"
        assert lane.status == AFCLaneState.TOOLED
        assert events == [lane]
        assert lane.enable_buffer.call_count == 1
        motions = rig.wire.sent(MSG_SET_MOTION)
        assert [item[3] for item in motions] == [bytes([0, MOTION_ON_USE])]
        assert rig.wire.motion[0] == MOTION_ON_USE
        assert rig.logger.messages == _log(LOCKED + " SHUTTLE")

    def test_a_lane_found_in_an_idle_tool_is_tooled_idle(self, monkeypatch: pytest.MonkeyPatch
                                                         ) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._toolhead_active = True
        lane = _in_tool(rig, "lane2")
        lane.sensor = True
        rig.afc.current = "lane1"
        events: List[Any] = []
        rig.printer.register_event_handler("afc:tool_loaded", events.append)
        lane.unit_obj = rig.unit
        assert rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD) is True
        assert lane.current_led_state == "tool_loaded_idle"
        assert lane.status == AFCLaneState.LOADED
        assert rig.afc.spool.set_active_spool.call_count == 0
        assert events == []
        assert lane.enable_buffer.call_count == 1
        assert rig.wire.sent(MSG_SET_MOTION)[0][3] == bytes([1, MOTION_ON_USE])
        assert lane.loaded_to_hub is True

    def test_a_refused_resume_warns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._toolhead_active = True
        lane = _in_tool(rig)
        lane.sensor = True
        rig.afc.current = "lane1"
        rig.wire.refuse[MSG_SET_MOTION] = 3
        assert rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD) is True
        assert rig.logger.messages == [
            ("warning", "BMCU BMCU_1: could not resume following for lane1: "
                        "BMCU BMCU_1: command rejected, error 3")] + _log(LOCKED + "")
        assert lane.enable_buffer.call_count == 1

    def test_tool_loaded_alone_does_not_count_as_in_the_tool(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        lane.tool_loaded = True
        lane.extruder_obj.lane_loaded = "lane2"
        rig.afc.current = "lane1"
        rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD)
        assert lane.sync_to_extruder.call_count == 0
        assert lane.status == AFCLaneState.LOADED
        assert lane.loaded_to_hub is True
        assert rig.wire.sent(MSG_SET_MOTION) == []
        assert rig.logger.messages == _log(LOCKED)

    def test_assign_tcmd_assigns_the_tool_command(self, monkeypatch: pytest.MonkeyPatch
                                                  ) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        rig.unit.system_Test(lane, 0.0, True, False, gcmd=GCMD)
        assert rig.afc.function.TcmdAssign.call_args_list == [((lane,), {})]

    def test_prep_waits_for_the_first_connect(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        waited = Recorder()
        rig.unit._wait_first_connect = waited  # type: ignore[method-assign]
        rig.unit.system_Test(rig.lane("lane1"), 0.0, False, False, gcmd=GCMD)
        assert waited.calls == [((), {})]


# dist_hub measure: the merger detectors, the verdict and CALIBRATE_AFC LANE=

# Real learn feeds of the rig, as the insert's record keeps them: [seconds since the feed
# began, mm from the unit, buffer %]. B1, B2, B3 and B4_6NOV_THIRD arrived at the head sensor
# on 6 Nov 2026 (the route is the last odometer reading); B4_5NOV, 5 Nov 2026, stalled at the
# merger's joint (1662.7 mm) and stood there.
B1_6NOV: List[List[float]] = [
    [0.0, 134.7, 50], [0.5, 136.8, 50], [1.0, 163.0, 50], [1.5, 200.0, 50],
    [2.0, 239.2, 50], [2.5, 279.0, 50], [3.0, 319.0, 50], [3.5, 358.8, 50],
    [4.0, 398.8, 50], [4.5, 438.8, 50], [5.0, 479.0, 50], [5.5, 519.0, 50],
    [6.0, 559.1, 50], [6.5, 599.2, 50], [7.0, 639.4, 50], [7.5, 679.3, 50],
    [8.0, 719.1, 50], [8.5, 758.9, 50], [9.0, 798.7, 52], [9.5, 838.8, 51],
    [10.0, 879.2, 51], [10.5, 919.0, 53], [11.0, 958.3, 54], [11.5, 998.1, 55],
    [12.0, 1037.7, 55], [12.5, 1077.7, 55], [13.0, 1117.9, 55], [13.5, 1157.8, 55],
    [14.0, 1197.8, 55], [14.5, 1237.8, 55], [15.0, 1277.8, 55], [15.5, 1317.9, 55],
    [16.0, 1357.9, 55], [16.4, 1398.1, 55], [16.9, 1438.1, 55], [17.4, 1478.7, 55],
    [17.9, 1518.6, 55], [18.4, 1558.0, 55], [18.9, 1597.7, 55], [19.4, 1637.5, 55],
    [19.9, 1677.7, 55], [20.4, 1717.8, 55], [20.9, 1756.5, 80], [21.4, 1761.4, 93],
]
B1_6NOV_ROUTE = 1761.35

B2_6NOV: List[List[float]] = [
    [0.03, 135.5, 50], [0.04, 135.5, 50], [0.52, 137.5, 50], [1.02, 161.7, 51],
    [1.52, 195.3, 50], [2.02, 230.8, 50], [2.51, 267.0, 51], [3.01, 304.2, 51],
    [3.51, 343.7, 51], [4.01, 381.9, 51], [4.51, 419.6, 51], [5.0, 461.1, 51],
    [5.5, 501.1, 51], [6.0, 542.1, 51], [6.5, 582.2, 51], [7.0, 622.3, 51],
    [7.49, 662.3, 51], [7.99, 702.2, 52], [8.49, 742.0, 52], [8.99, 781.8, 53],
    [9.48, 821.7, 53], [9.98, 861.9, 52], [10.48, 902.1, 52], [10.98, 942.2, 52],
    [11.48, 982.3, 52], [11.97, 1021.3, 57], [12.47, 1060.3, 62], [12.97, 1098.3, 66],
    [13.47, 1136.4, 69], [13.97, 1174.7, 66], [14.46, 1212.6, 66], [14.96, 1251.2, 64],
    [15.46, 1289.2, 64], [15.96, 1328.0, 62], [16.45, 1366.8, 61], [16.95, 1405.6, 60],
    [17.45, 1444.9, 60], [17.95, 1483.7, 60], [18.45, 1522.7, 58], [18.94, 1562.1, 58],
    [19.44, 1600.8, 59], [19.94, 1639.4, 61], [20.44, 1678.2, 62], [20.94, 1717.0, 61],
    [21.43, 1755.4, 62], [21.93, 1794.3, 60], [22.43, 1833.0, 61], [22.72, 1855.3, 93],
]
B2_6NOV_ROUTE = 1855.34

B3_6NOV: List[List[float]] = [
    [0.03, 134.7, 50], [0.04, 134.7, 50], [0.52, 136.7, 50], [1.02, 162.1, 50],
    [1.52, 198.4, 50], [2.02, 237.6, 51], [2.52, 277.3, 50], [3.02, 316.8, 50],
    [3.51, 357.1, 50], [4.01, 394.7, 51], [4.51, 432.7, 51], [5.01, 470.6, 51],
    [5.51, 508.9, 51], [6.01, 547.7, 51], [6.5, 587.3, 51], [7.0, 627.2, 51],
    [7.5, 666.9, 51], [8.0, 707.0, 51], [8.5, 746.6, 51], [8.99, 786.4, 51],
    [9.49, 826.0, 52], [9.99, 865.4, 52], [10.49, 904.7, 52], [10.99, 943.8, 52],
    [11.49, 982.5, 54], [11.98, 1021.5, 53], [12.48, 1059.9, 54], [12.98, 1098.2, 54],
    [13.48, 1136.8, 56], [13.98, 1175.0, 54], [14.47, 1213.3, 54], [14.97, 1251.8, 54],
    [15.47, 1290.1, 55], [15.97, 1328.4, 54], [16.47, 1366.6, 54], [16.97, 1404.8, 54],
    [17.46, 1442.8, 54], [17.96, 1480.5, 54], [18.46, 1518.7, 55], [18.96, 1556.8, 55],
    [19.45, 1594.1, 54], [19.95, 1631.9, 55], [20.45, 1670.2, 54], [20.95, 1707.1, 98],
    [20.96, 1707.1, 98], [21.01, 1706.0, 82],
]
B3_6NOV_ROUTE = 1705.96

B4_6NOV_THIRD: List[List[float]] = [
    [0.03, 134.2, 50], [0.04, 134.2, 50], [0.52, 136.4, 50], [1.02, 162.8, 50],
    [1.52, 199.9, 50], [2.02, 238.9, 50], [2.52, 279.0, 50], [3.01, 318.7, 50],
    [3.51, 358.7, 50], [4.01, 398.7, 50], [4.51, 438.5, 50], [5.01, 478.6, 50],
    [5.5, 518.4, 51], [6.0, 558.6, 51], [6.5, 598.7, 51], [6.99, 638.7, 51],
    [7.49, 679.0, 51], [7.99, 718.6, 51], [8.49, 758.4, 52], [8.99, 798.1, 53],
    [9.48, 837.3, 55], [9.98, 877.6, 54], [10.48, 917.6, 54], [10.98, 957.5, 54],
    [11.47, 997.4, 54], [11.97, 1037.4, 54], [12.47, 1077.5, 54], [12.97, 1117.2, 54],
    [13.46, 1157.3, 54], [13.96, 1197.2, 54], [14.46, 1237.3, 54], [14.96, 1277.3, 54],
    [15.45, 1316.9, 55], [15.95, 1356.1, 56], [16.45, 1395.6, 56], [16.95, 1434.8, 57],
    [17.44, 1474.2, 56], [17.94, 1513.3, 57], [18.44, 1552.5, 57], [18.94, 1592.1, 57],
    [19.09, 1603.0, 98], [19.1, 1603.0, 98], [19.18, 1600.1, 66],
]
B4_6NOV_THIRD_ROUTE = 1600.14

B4_5NOV: List[List[float]] = [
    [0.03, 0.0, 50], [0.04, 0.0, 50], [0.52, 1.8, 50], [1.02, 27.2, 50],
    [1.52, 63.7, 50], [2.02, 102.8, 50], [2.52, 142.8, 51], [3.02, 182.4, 51],
    [3.51, 222.7, 51], [4.01, 262.9, 51], [4.51, 303.0, 51], [5.01, 343.1, 50],
    [5.51, 383.0, 50], [6.01, 423.3, 50], [6.5, 463.1, 51], [7.0, 503.1, 51],
    [7.5, 543.3, 51], [8.0, 583.2, 51], [8.5, 623.5, 51], [9.0, 663.3, 51],
    [9.5, 703.2, 50], [9.99, 743.1, 51], [10.49, 783.0, 52], [10.99, 823.2, 52],
    [11.49, 863.2, 52], [11.99, 903.5, 52], [12.49, 943.6, 52], [12.98, 983.4, 51],
    [13.48, 1023.5, 51], [13.98, 1063.5, 51], [14.48, 1103.7, 51], [14.98, 1143.5, 52],
    [15.48, 1183.6, 52], [15.97, 1223.8, 52], [16.47, 1263.4, 52], [16.97, 1303.5, 52],
    [17.47, 1343.5, 52], [17.97, 1383.6, 52], [18.47, 1423.7, 52], [18.97, 1463.7, 52],
    [19.46, 1504.1, 52], [19.96, 1543.8, 52], [20.46, 1584.1, 52], [20.96, 1624.0, 52],
    [21.45, 1662.7, 66], [21.95, 1688.5, 91], [22.45, 1710.3, 94], [22.95, 1710.3, 94],
    [23.45, 1710.3, 94], [23.95, 1710.3, 94], [24.44, 1710.3, 94], [24.94, 1710.3, 94],
    [25.44, 1710.3, 94], [25.94, 1710.3, 94], [26.44, 1710.3, 94], [26.94, 1710.3, 94],
    [27.43, 1710.3, 94], [27.93, 1710.3, 94], [28.43, 1710.3, 94], [28.93, 1710.3, 94],
    [29.43, 1710.3, 94], [29.92, 1710.3, 94], [30.42, 1710.3, 94], [30.92, 1710.3, 94],
    [31.42, 1710.3, 94], [31.92, 1710.3, 94], [32.41, 1710.3, 94], [32.91, 1710.3, 94],
    [33.41, 1710.3, 94], [33.65, 1710.3, 94],
]
B4_5NOV_STOP = 1710.3


ROUTE_NOT_ARRIVED = "the feed never reached the head sensor"
ASK_TAIL = ("the merger could not be identified: measure from the BMCU to the merger and run "
            "AFC_BMCU_SET_MERGER_DIST LANE={lane} DISTANCE=<mm>")
PULLED_HOME = ("info", "BMCU BMCU_1: pulled lane1 back 1510mm to its switch")
STILL_IN_TUBE = ("BMCU BMCU_1: pulled lane1 back 2000mm of 2000mm; the tip is still in the "
                 "tube")


def _profile(*parts: Tuple[int, int]) -> List[List[float]]:
    """
    A trace of rows 40 mm apart from the unit, half a second apart.

    :param parts: (buffer percent, number of rows) pairs, one after the other
    :return list: [seconds, mm, buffer percent] rows
    """
    rows: List[List[float]] = []
    for pct, count in parts:
        for _ in range(count):
            rows.append([0.5 * len(rows), 40.0 * len(rows), pct])
    return rows


def _samples(rows: List[List[float]], start_m: float = 0.0) -> List[Tuple[float, float, int]]:
    """
    :param rows: [seconds, mm, buffer percent] rows
    :param start_m: odometer in metres the rows count from
    :return list: the (seconds, odometer in metres, buffer percent) form merger_bump reads
    """
    return [(seconds, start_m + mm / 1000.0, int(pct)) for seconds, mm, pct in rows]


def _step_rows(step_mm: float, end_mm: float, held: int = 5) -> List[List[float]]:
    """
    :param step_mm: where the buffer steps up, a multiple of 40
    :param end_mm: where the trace ends, a multiple of 40
    :param held: points the buffer holds above its 50 % level from the step on
    :return list: rows 40 mm apart, a flat 50 % up to step_mm and 50 + held from there
    """
    return [[0.5 * index, 40.0 * index, 50 if 40.0 * index < step_mm else 50 + held]
            for index in range(int(end_mm // 40.0) + 1)]


class TestMedian:
    def test_an_odd_count_is_the_middle_one(self) -> None:
        assert bmcu_module._median([3, 1, 2]) == 2.0

    def test_an_even_count_is_the_mean_of_the_middle_two(self) -> None:
        assert bmcu_module._median([4, 1, 3, 2]) == 2.5


class TestMergerBump:
    @staticmethod
    def _bump(mm: float, level: float, peak: int, samples: int, stall: bool = False
              ) -> Dict[str, Any]:
        return {"mm": mm, "level_pct": level, "peak_pct": peak, "samples": samples,
                "stall": stall}

    def test_no_samples_is_no_bump(self) -> None:
        assert merger_bump([], 0.0) is None

    @pytest.mark.parametrize("rows, is_bump", [(3, True), (4, False)])
    def test_a_rise_lasting_more_than_max_samples_is_not_a_bump(
            self, rows: int, is_bump: bool) -> None:
        found = merger_bump(_samples(_profile((50, 25), (62, rows), (50, 5))), 0.0)
        assert (found is not None) is is_bump

    def test_the_odometer_is_counted_from_start_m(self) -> None:
        rows = _profile((50, 25), (62, 2), (50, 5))
        found = merger_bump(_samples(rows, 0.5), 0.5)
        assert found is not None
        assert found["mm"] == 1000.0

    def test_nothing_in_the_first_ignore_mm_counts(self) -> None:
        samples = _samples(_profile((50, 5), (62, 2), (50, 5)))
        assert merger_bump(samples, 0.0) is None
        found = merger_bump(samples, 0.0, ignore_mm=100.0)
        assert found is not None
        assert found["mm"] == 200.0

    def test_a_rise_without_two_statuses_before_it_has_no_level(self) -> None:
        samples = [(0.0, 0.0, 50), (1.0, 0.4, 70), (2.0, 0.8, 50), (3.0, 1.2, 50)]
        assert merger_bump(samples, 0.0) is None

    def test_the_head_sensor_ends_the_statuses_that_count(self) -> None:
        samples = _samples(_profile((50, 25), (62, 2), (50, 5)))
        assert merger_bump(samples, 0.0, seen_m=0.99) is None
        found = merger_bump(samples, 0.0, seen_m=1.2)
        assert found is not None
        assert found["mm"] == 1000.0

    @pytest.mark.parametrize("gap_mm, samples", [(0.4, 2), (0.6, 1)])
    def test_a_status_the_odometer_did_not_move_for_does_not_count(
            self, gap_mm: float, samples: int) -> None:
        rows = _profile((50, 25)) + [[13.0, 1000.0, 62], [13.5, 1000.0 + gap_mm, 50],
                                     [14.0, 1040.0, 62], [14.5, 1080.0, 50],
                                     [15.0, 1120.0, 50]]
        found = merger_bump(_samples(rows), 0.0)
        assert found is not None
        assert found["samples"] == samples

    def test_of_several_bumps_the_highest_above_its_level_is_the_point(self) -> None:
        rows = _profile((50, 25), (60, 1), (50, 5), (66, 1), (50, 5))
        found = merger_bump(_samples(rows), 0.0)
        low = self._bump(1000.0, 50.0, 60, 1)
        high = self._bump(1240.0, 50.0, 66, 1)
        assert found == {**high, "candidates": [low, high]}

    def test_a_rise_still_high_at_the_last_status_is_the_head_not_a_bend(self) -> None:
        assert merger_bump(_samples(_profile((50, 25), (62, 5))), 0.0) is None

    def test_stalled_the_rise_still_high_at_the_last_status_is_the_joint(self) -> None:
        found = merger_bump(_samples(B4_5NOV), 0.0, stalled=True)
        bump = self._bump(1662.7, 52.0, 94, 3, True)
        assert found == {**bump, "candidates": [bump]}
        assert merger_bump(_samples(B4_5NOV), 0.0) is None

    def test_stalled_the_joint_wins_over_a_bigger_earlier_bump(self) -> None:
        rows = _profile((50, 25), (70, 1), (50, 5), (60, 5))
        samples = _samples(rows)
        found = merger_bump(samples, 0.0, stalled=True)
        assert found is not None
        assert (found["mm"], found["stall"]) == (1240.0, True)
        assert [bump["mm"] for bump in found["candidates"]] == [1000.0, 1240.0]
        found = merger_bump(samples, 0.0)
        assert found is not None
        assert (found["mm"], found["stall"]) == (1000.0, False)

    @pytest.mark.parametrize("rows, route", [
        (B1_6NOV, B1_6NOV_ROUTE), (B2_6NOV, B2_6NOV_ROUTE), (B3_6NOV, B3_6NOV_ROUTE),
        (B4_6NOV_THIRD, B4_6NOV_THIRD_ROUTE)])
    def test_the_real_arrived_feeds_hold_no_bump(self, rows: List[List[float]], route: float
                                                 ) -> None:
        assert merger_bump(_samples(rows), 0.0, seen_m=route / 1000.0) is None


class TestMergerStep:
    @pytest.mark.parametrize("rows, route, mm, level, peak, samples, noise, held, behind", [
        (B1_6NOV, B1_6NOV_ROUTE, 919.0, 50.0, 55, 1, 2.0, 5.0, 842.3),
        (B2_6NOV, B2_6NOV_ROUTE, 1021.3, 51.0, 69, 1, 2.0, 15.0, 834.0),
        (B3_6NOV, B3_6NOV_ROUTE, 982.5, 51.0, 56, 1, 1.0, 3.0, 723.5),
        (B4_6NOV_THIRD, B4_6NOV_THIRD_ROUTE, 758.4, 50.0, 57, 2, 1.0, 4.0, 841.7)])
    def test_the_real_arrived_feeds(self, rows: List[List[float]], route: float, mm: float,
                                    level: float, peak: int, samples: int, noise: float,
                                    held: float, behind: float) -> None:
        found = merger_step(rows, route)
        assert found == {"mm": mm, "level_pct": level, "peak_pct": peak, "samples": samples,
                         "stall": False, "step": True, "noise_pct": noise, "source": "step",
                         "held_pct": held}
        assert round(route - found["mm"], 1) == behind

    def test_the_last_ignore_tail_before_the_head_is_not_read(self) -> None:
        assert merger_step(B4_5NOV, B4_5NOV_STOP) is None

    def test_a_flat_buffer_has_no_step(self) -> None:
        assert merger_step(_profile((50, 40))) is None

    def test_a_level_needs_history_min_statuses_before_the_departure(self) -> None:
        assert merger_step(_profile((50, 3), (70, 1)), ignore_mm=0.0) is None
        found = merger_step(_profile((50, 4), (70, 1)), ignore_mm=0.0)
        assert found is not None
        assert found["mm"] == 160.0

    def test_a_departure_in_the_first_ignore_mm_does_not_count(self) -> None:
        rows = _profile((50, 5), (56, 3))
        assert merger_step(rows) is None
        found = merger_step(rows, ignore_mm=0.0)
        assert found is not None
        assert found["mm"] == 200.0

    def test_a_blip_that_falls_back_is_no_departure(self) -> None:
        assert merger_step(_profile((50, 20), (52, 1), (51, 2), (50, 10))) is None

    def test_a_rise_that_does_not_reach_step_pct_is_no_step(self) -> None:
        assert merger_step(_profile((50, 20), (52, 8))) is None
        assert merger_step(B1_6NOV, B1_6NOV_ROUTE, step_pct=6.0) is None

    def test_a_rise_that_falls_back_after_the_window_is_no_step(self) -> None:
        assert merger_step(_profile((50, 20), (54, 6), (50, 4))) is None

    def test_a_rise_at_the_end_is_a_step_unless_it_lies_in_the_tail(self) -> None:
        rows = _profile((50, 40), (80, 2))
        found = merger_step(rows)
        assert found is not None
        assert found["mm"] == 1600.0
        assert merger_step(rows, 1650.0) is None

    def test_a_status_the_odometer_did_not_move_for_does_not_count(self) -> None:
        rows = _profile((50, 25)) + [[13.0, 960.2, 50]] + [[14.0 + index, 1000.0 + 40.0 * index,
                                                          56] for index in range(8)]
        found = merger_step(rows)
        assert found is not None
        assert found["mm"] == 1000.0


def _play_feed(rig: UnitRig, monkeypatch: pytest.MonkeyPatch, rows: List[List[float]],
               arrive: bool = True, route: Optional[float] = None, lane_name: str = "lane1"
               ) -> List[Any]:
    """
    Replace the unit's feed with one that plays a recorded trace through its interrupt: the
    clock, the lane's odometer and its buffer follow each row, and the head sensor reads
    filament at the last one when the feed arrives. A feed with no interrupt (the staging
    feed) still goes to the scripted wire.

    :param rig: the unit rig
    :param monkeypatch: pytest monkeypatch
    :param rows: [seconds, mm, buffer percent] rows to play
    :param arrive: whether the head sensor ends up reading filament
    :param route: the distance the firmware reports the feed moved, the last row's when None
    :param lane_name: the lane whose sensor is read
    :return list: the (channel, millimeters, contact_pct) of each feed that had an interrupt
    """
    unit = rig.unit
    wire_feed = unit._feed_distance
    feeds: List[Any] = []

    def feed(conn: Any, channel: int, millimeters: float, interrupt: Any = None,
             contact_pct: Optional[int] = None) -> Dict[str, Any]:
        if interrupt is None:
            return wire_feed(conn, channel, millimeters, interrupt, contact_pct)
        feeds.append((channel, millimeters, contact_pct))
        lane = rig.lane(lane_name)
        began = rig.reactor.monotonic()
        start = conn.channel_meters(channel)
        for index, (seconds, mm, pct) in enumerate(rows):
            rig.reactor.advance(began + seconds - rig.reactor.monotonic())
            conn.status["meters"][channel] = start + mm / 1000.0
            conn.status["buffer_pct"][channel] = pct
            if (arrive
                and index == len(rows) - 1):
                lane.sensor = True
            if interrupt():
                break
        return {"ok": arrive, "reason": "contact" if arrive else "distance_limit",
                "measured_mm": rows[-1][1] if route is None else route}
    monkeypatch.setattr(unit, "_feed_distance", feed)
    return feeds


def _pull_at_switch(rig: UnitRig, monkeypatch: pytest.MonkeyPatch, encoder_mm: float = 1510.4
                    ) -> Any:
    """
    Make every pull-back end as the given distance says: short of the longest pull is the
    channel switch.

    :param rig: the unit rig
    :param monkeypatch: pytest monkeypatch
    :param encoder_mm: mm the pull-back reports
    :return Recorder: the stand-in for _pull_back
    """
    pulls = Recorder(result={"buffer_pct": 50, "encoder_mm": encoder_mm,
                             "held_s": 0.0})
    monkeypatch.setattr(rig.unit, "_pull_back", pulls)
    return pulls


class _FloatGcmd(FakeGcmd):
    """FakeGcmd that also answers get_float."""

    def get_float(self, name: str, default: Any = None) -> Any:
        """
        :return Any: the parameter as float, KeyError when absent and without a default
        """
        value = self._params.get(name, default)
        if value is None:
            raise KeyError(name)
        return float(value)


class TestAfcBMCUPeerSpans:
    def test_the_peers_of_the_same_hub_and_extruder_with_a_measure(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._merger_measures = {
            "lane2": {"route_mm": 1800.0, "merger_mm": 900.0},
            "lane3": {"route_mm": 1700.0, "merger_mm": 800.0},
            "lane4": {"route_mm": 1600.0, "merger_mm": 700.0},
            "lane1": {"route_mm": 1500.0, "merger_mm": 600.0}}
        rig.lane("lane3").hub_obj = FakeHub(name="other_hub")
        rig.lane("lane4").extruder_obj = FakeExtruder(name="other_extruder")
        assert rig.unit._peer_spans(rig.lane("lane1")) == [900.0]

    def test_no_measures_no_peers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        assert rig.unit._peer_spans(rig.lane("lane1")) == []


class TestAfcBMCUMergerVerdict:
    @staticmethod
    def _verdict(rig: UnitRig, rows: List[List[float]], route: float, arrived: bool = True
                 ) -> Dict[str, Any]:
        return rig.unit._merger_verdict(rig.lane("lane1"), rows, route, arrived)

    @pytest.mark.parametrize("rows, route, point", [
        (B1_6NOV, B1_6NOV_ROUTE, 919.0), (B2_6NOV, B2_6NOV_ROUTE, 1021.3),
        (B4_6NOV_THIRD, B4_6NOV_THIRD_ROUTE, 758.4)])
    def test_the_real_feeds_with_a_held_step_are_accepted(
            self, monkeypatch: pytest.MonkeyPatch, rows: List[List[float]], route: float,
            point: float) -> None:
        rig = make_unit(monkeypatch)
        assert self._verdict(rig, rows, route) == {
            "accept": True, "point": point, "source": "step", "reason": ""}

    def test_the_faint_real_feed_is_asked_with_its_candidate(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        assert self._verdict(rig, B3_6NOV, B3_6NOV_ROUTE) == {
            "accept": False, "point": 982.5, "source": "step",
            "reason": "faint rise of 3 points"}

    def test_a_bump_without_a_step_is_accepted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rows = _profile((50, 25), (62, 2), (50, 14))
        assert self._verdict(rig, rows, 1600.0) == {
            "accept": True, "point": 1000.0, "source": "bump", "reason": ""}

    def test_no_step_and_no_bump_is_asked_without_a_candidate(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        assert self._verdict(rig, _profile((50, 41)), 1600.0) == {
            "accept": False, "point": None, "source": "none",
            "reason": "no rise in the buffer found"}

    def test_a_feed_that_never_arrived_is_asked_with_the_stalled_bump(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        assert self._verdict(rig, B4_5NOV, B4_5NOV_STOP, arrived=False) == {
            "accept": False, "point": 1662.7, "source": "stall", "reason": ROUTE_NOT_ARRIVED}

    def test_a_feed_that_never_arrived_and_shows_no_joint_has_no_candidate(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        assert self._verdict(rig, _profile((50, 41)), 1600.0, arrived=False) == {
            "accept": False, "point": None, "source": "stall", "reason": ROUTE_NOT_ARRIVED}

    def test_a_feed_that_arrived_is_not_read_as_stalled(self, monkeypatch: pytest.MonkeyPatch
                                                        ) -> None:
        rig = make_unit(monkeypatch)
        found = self._verdict(rig, B4_5NOV, B4_5NOV_STOP, arrived=True)
        assert found["source"] != "stall"

    @pytest.mark.parametrize("peer_span, accepted, reason", [
        (860.0, True, ""), (740.0, True, ""),
        (861.0, False, "disagrees with the other lanes by 61 mm"),
        (739.0, False, "disagrees with the other lanes by 61 mm")])
    def test_the_peer_check_allows_sixty_mm(self, monkeypatch: pytest.MonkeyPatch,
                                            peer_span: float, accepted: bool, reason: str
                                            ) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._merger_measures = {
            "lane2": {"route_mm": 1000.0 + peer_span, "merger_mm": 1000.0}}
        found = self._verdict(rig, _step_rows(800.0, 1600.0), 1600.0)
        assert found == {"accept": accepted, "point": 800.0, "source": "step",
                         "reason": reason}

    def test_the_peers_are_compared_by_their_median(self, monkeypatch: pytest.MonkeyPatch
                                                    ) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._merger_measures = {
            "lane2": {"route_mm": 1800.0, "merger_mm": 1000.0},
            "lane3": {"route_mm": 1800.0, "merger_mm": 1000.0},
            "lane4": {"route_mm": 1400.0, "merger_mm": 1000.0}}
        found = self._verdict(rig, _step_rows(800.0, 1600.0), 1600.0)
        assert found["accept"] is True

    def test_a_faint_step_is_asked_before_the_peers_are_compared(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._merger_measures = {"lane2": {"route_mm": 3000.0, "merger_mm": 1000.0}}
        found = self._verdict(rig, _step_rows(800.0, 1600.0, held=3), 1600.0)
        assert found["reason"] == "faint rise of 3 points"

    def test_a_bump_is_compared_with_the_peers_too(self, monkeypatch: pytest.MonkeyPatch
                                                   ) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._merger_measures = {"lane2": {"route_mm": 3000.0, "merger_mm": 1000.0}}
        found = self._verdict(rig, _profile((50, 25), (62, 2), (50, 14)), 1600.0)
        assert found == {"accept": False, "point": 1000.0, "source": "bump",
                         "reason": "disagrees with the other lanes by 1400 mm"}

    def test_a_held_step_at_the_threshold_is_accepted(self, monkeypatch: pytest.MonkeyPatch
                                                      ) -> None:
        rig = make_unit(monkeypatch)
        assert self._verdict(rig, _step_rows(800.0, 1600.0, held=4), 1600.0)["accept"] is True
        assert self._verdict(rig, _step_rows(800.0, 1600.0, held=3), 1600.0)["accept"] is False


class TestAfcBMCUAskText:
    def test_a_candidate(self) -> None:
        assert afcBMCU._ask_text("lane1", {"candidate": 982.54, "reason": "faint rise of 3 "
                                           "points"}) == (
            "lane1: candidate 982.5 mm (faint rise of 3 points)")


class TestAfcBMCUCalibrationLaneMessage:
    def test_it_asks_for_the_distance(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        assert rig.unit.calibration_lane_message().format(lanes="lane1, lane2") == (
            "\nThe merger could not be identified on lane1, lane2; the console shows what was "
            "found on each.\nMeasure from the BMCU to the merger and run AFC_BMCU_SET_MERGER_DIST "
            "LANE=<lane> DISTANCE=<mm> for each lane (mm from the BMCU to the merger).\n")
        assert rig.logger.messages == []


class TestAfcBMCUAskMerger:
    def test_it_remembers_the_ask_and_the_route_and_tells_the_console(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        result = rig.unit._ask_merger(rig.lane("lane1"), 982.5, "faint rise of 3 points",
                                      1705.96)
        assert result == (True, "calibration_lane", 0)
        assert rig.unit._measured_routes == {"lane1": 1705.96}
        assert rig.logger.messages == [("raw", (
            "lane1: candidate 982.5 mm (faint rise of 3 points); "
            + ASK_TAIL.format(lane="lane1")))]

    def test_without_a_route_the_old_route_is_forgotten(self, monkeypatch: pytest.MonkeyPatch
                                                        ) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._measured_routes = {"lane1": 1500.0, "lane2": 1600.0}
        rig.unit._ask_merger(rig.lane("lane1"), None, "no head sensor to measure against",
                             None)
        assert rig.unit._measured_routes == {"lane2": 1600.0}
        assert rig.logger.messages == [("raw", (
            "lane1: no candidate (no head sensor to measure against); "
            + ASK_TAIL.format(lane="lane1")))]


class TestAfcBMCUSaveDistHub:
    def test_it_saves_the_distance_the_way_boxturtle_does(self, monkeypatch: pytest.MonkeyPatch
                                                          ) -> None:
        rig = make_unit(monkeypatch, connected=False)
        lane = rig.lane("lane1")
        assert rig.unit._save_dist_hub(lane, 919.004, None) == 919.0
        assert lane.dist_hub == 919.0
        assert rig.afc.function.ConfigRewrite.call_args_list == [
            (("AFC_lane lane1", "dist_hub", 919.0,
              "\nlane1 dist_hub: New: 919.0 Old: 60.0"), {})]
        assert rig.unit._merger_measures == {}
        assert _saved_nothing(rig)
        assert rig.logger.messages == []

    def test_a_measured_route_is_kept_with_it_in_the_state_file(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        assert rig.unit._save_dist_hub(rig.lane("lane2"), 1021.3, 1855.3449) == 1021.3
        assert rig.unit._merger_measures == {
            "lane2": {"route_mm": 1855.34, "merger_mm": 1021.3}}
        assert _saved(rig)["merger_measures"] == {
            "lane2": {"route_mm": 1855.34, "merger_mm": 1021.3}}

    def test_a_second_measure_of_the_lane_replaces_the_first(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._save_dist_hub(rig.lane("lane2"), 1000.0, 1800.0)
        rig.unit._save_dist_hub(rig.lane("lane2"), 900.0, 1700.0)
        assert rig.unit._merger_measures == {"lane2": {"route_mm": 1700.0, "merger_mm": 900.0}}
        assert rig.afc.function.ConfigRewrite.call_args_list[1][0][3] == (
            "\nlane2 dist_hub: New: 900.0 Old: 1000.0")


class TestAfcBMCUPullLaneToSwitch:
    def test_a_pull_that_reached_the_switch_commits_empty_and_leaves_the_records(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _pull_at_switch(rig, monkeypatch)
        lane = rig.lane("lane2")
        rig.unit._unretracted.add("lane2")
        rig.wire.route[1] = ROUTE_LOADED
        assert rig.unit._pull_lane_to_switch(connection_of(rig), lane) is None
        assert rig.wire.route[1] == ROUTE_EMPTY
        assert [item[3] for item in rig.wire.sent(MSG_MARK_UNLOADED)] == [b"\x01"]
        assert rig.unit._unretracted == {"lane2"}
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: pulled lane2 back 1510mm to its switch")]

    def test_a_pull_that_did_not_reach_it_records_the_strand_unretracted(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        pulls = _pull_at_switch(rig, monkeypatch, 2000.0)
        lane = rig.lane("lane2")
        lane.loaded_to_hub = False
        rig.unit._at_head.add("lane2")
        assert rig.unit._pull_lane_to_switch(connection_of(rig), lane) == (
            "BMCU BMCU_1: pulled lane2 back 2000mm of 2000mm; the tip is still in the tube")
        assert pulls.calls == [((connection_of(rig), 1, 60.0), {})]
        assert rig.unit._unretracted == {"lane2"}
        assert rig.unit._at_head == set()
        assert lane.loaded_to_hub is True
        assert rig.wire.route[1] == ROUTE_LOADED
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []
        assert rig.logger.messages == []

    def test_a_buffer_at_a_stop_raises_before_the_pull(self, monkeypatch: pytest.MonkeyPatch
                                                       ) -> None:
        rig = make_unit(monkeypatch)
        pulls = _pull_at_switch(rig, monkeypatch)
        rig.wire.buffer_pct = [2] * 4
        connection_of(rig).refresh()
        with pytest.raises(BMCUError) as raised:
            rig.unit._pull_lane_to_switch(connection_of(rig), rig.lane("lane2"))
        assert str(raised.value) == "BMCU BMCU_1: buffer stayed at 2% before the pull-back"
        assert pulls.called is False

    def test_a_failed_pull_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        monkeypatch.setattr(rig.unit, "_pull_back", Recorder(raises=BMCUError("jammed")))
        with pytest.raises(BMCUError):
            rig.unit._pull_lane_to_switch(connection_of(rig), rig.lane("lane2"))


class TestAfcBMCUPullHome:
    def test_it_passes_the_helpers_answer_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _pull_at_switch(rig, monkeypatch)
        assert rig.unit._pull_home(connection_of(rig), rig.lane("lane1")) is None
        _pull_at_switch(rig, monkeypatch, 2000.0)
        assert rig.unit._pull_home(connection_of(rig), rig.lane("lane1")) == STILL_IN_TUBE

    def test_a_failed_pull_is_its_text(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        monkeypatch.setattr(rig.unit, "_pull_back", Recorder(raises=BMCUError("jammed")))
        assert rig.unit._pull_home(connection_of(rig), rig.lane("lane1")) == (
            "BMCU BMCU_1: could not pull lane1 back to its switch: jammed")


class TestAfcBMCUCalibrateLaneRefusals:
    @staticmethod
    def _refused(rig: UnitRig, name: str, text: str) -> None:
        assert rig.unit.calibrate_lane(rig.lane(name), 0.0, gcmd=GCMD) == (False, text, 0)
        assert rig.wire.received == []
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is False
        assert rig.logger.messages == []

    def test_no_link(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        assert rig.unit.calibrate_lane(rig.lane("lane1"), 0.0, gcmd=GCMD) == (
            False, "BMCU not connected", 0)

    def test_a_buffer_not_calibrated(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.cal_mask = 0b1110
        push_status(rig)
        rig.wire.received.clear()
        self._refused(rig, "lane1", "BMCU channel 1 buffer is not calibrated, run "
                                    "AFC_BMCU_CALIBRATE_BUFFER UNIT=BMCU_1 LANE=lane1 first")

    def test_no_filament_in_the_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        self._refused(rig, "lane3", "No filament in BMCU channel 3")

    def test_a_lane_in_the_toolhead(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.lane("lane1").tool_loaded = True
        self._refused(rig, "lane1", "lane1 is in the toolhead or the nozzle, unload it first")

    def test_a_lane_in_the_nozzle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._in_tool.add("lane1")
        self._refused(rig, "lane1", "lane1 is in the toolhead or the nozzle, unload it first")

    def test_a_head_sensor_already_reading(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        lane.sensor = True
        self._refused(rig, "lane1", "Toolhead sensor already triggered, unload first")
        assert lane.extruder_obj.clear_stale_sensor_state.calls == [((lane,), {})]

    @pytest.mark.parametrize("record", ["_unretracted", "_at_head"])
    def test_other_lanes_in_the_way_are_named(self, monkeypatch: pytest.MonkeyPatch,
                                              record: str) -> None:
        rig = make_unit(monkeypatch)
        getattr(rig.unit, record).update({"lane2", "lane3"})
        self._refused(rig, "lane1", "BMCU BMCU_1: tip past the merger of lane2, lane3, run "
                                    "AFC_BMCU_CLEAR_LANE UNIT=BMCU_1 LANE=lane2,lane3 first")

    def test_the_lanes_own_strand_is_not_a_refusal(self, monkeypatch: pytest.MonkeyPatch
                                                   ) -> None:
        rig = make_unit(monkeypatch, tool_start=None)
        rig.unit._unretracted.add("lane1")
        assert rig.unit.calibrate_lane(rig.lane("lane1"), 0.0, gcmd=GCMD) == (
            True, "calibration_lane", 0)


class TestAfcBMCUCalibrateLaneNoSensor:
    def test_nothing_moves_and_the_user_is_asked(self, monkeypatch: pytest.MonkeyPatch
                                                 ) -> None:
        rig = make_unit(monkeypatch, tool_start=None)
        lane = rig.lane("lane1")
        assert rig.unit.calibrate_lane(lane, 0.0, gcmd=GCMD) == (True, "calibration_lane", 0)
        assert rig.wire.received == []
        assert lane.extruder_obj.clear_stale_sensor_state.called is False
        assert lane.dist_hub == 60.0
        assert rig.unit._prev_states_stale is False
        assert rig.logger.messages == [("raw", (
            "lane1: no candidate (no head sensor to measure against); "
            + ASK_TAIL.format(lane="lane1")))]


class TestAfcBMCUCalibrateLaneTool:
    @staticmethod
    def _rig(monkeypatch: pytest.MonkeyPatch, snapmaker: bool = True, park: bool = True,
             park_cmd: Optional[str] = "PARK_HEAD") -> Tuple[UnitRig, Any, Any]:
        rig = make_unit(monkeypatch)
        rig.afc.snapmaker_printer = snapmaker
        rig.afc.park_pre_load = park  # type: ignore[attr-defined]
        rig.afc.park_pre_load_cmd = park_cmd  # type: ignore[attr-defined]
        rig.afc.function.check_homed.return_value = True
        rig.afc.function.get_current_extruder_obj.return_value = rig.extruder
        measure = Recorder(result=(True, "measured", 0))
        monkeypatch.setattr(rig.unit, "_measure_dist_hub", measure)
        scripts = [call.args[0] for call in rig.afc.gcode.run_script_from_command.call_args_list]
        assert scripts == []
        return rig, measure, rig.afc.gcode.run_script_from_command

    @staticmethod
    def _scripts(runner: Any) -> List[str]:
        return [call.args[0] for call in runner.call_args_list]

    def test_the_tool_is_selected_parked_and_unselected(self, monkeypatch: pytest.MonkeyPatch
                                                        ) -> None:
        rig, measure, runner = self._rig(monkeypatch)
        lane = rig.lane("lane1")
        assert rig.unit.calibrate_lane(lane, 0.0, gcmd=GCMD) == (True, "measured", 0)
        assert self._scripts(runner) == [
            "AFC_SELECT_TOOL TOOL=extruder", "PARK_HEAD", "AFC_UNSELECT_TOOL"]
        assert rig.afc.function.check_homed.call_args_list == [
            (("Printer needs to be homed before calibrating dist_hub to the merger",),
             {"gcmd": GCMD})]
        assert measure.calls == [((connection_of(rig), lane, 0), {"gcmd": GCMD})]
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True

    def test_without_a_park_command_none_runs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _measure, runner = self._rig(monkeypatch, park_cmd=None)
        rig.unit.calibrate_lane(rig.lane("lane1"), 0.0, gcmd=GCMD)
        assert self._scripts(runner) == ["AFC_SELECT_TOOL TOOL=extruder", "AFC_UNSELECT_TOOL"]

    @pytest.mark.parametrize("snapmaker, park", [(True, False), (False, True), (False, False)])
    def test_both_the_snapmaker_printer_and_park_pre_load_are_needed(
            self, monkeypatch: pytest.MonkeyPatch, snapmaker: bool, park: bool) -> None:
        rig, measure, runner = self._rig(monkeypatch, snapmaker=snapmaker, park=park)
        assert rig.unit.calibrate_lane(rig.lane("lane1"), 0.0, gcmd=GCMD) == (True, "measured", 0)
        assert self._scripts(runner) == []
        assert rig.afc.function.check_homed.called is False
        assert measure.called is True

    def test_a_printer_that_is_not_homed_is_refused_without_moving(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, measure, runner = self._rig(monkeypatch)
        rig.afc.function.check_homed.return_value = False
        assert rig.unit.calibrate_lane(rig.lane("lane1"), 0.0, gcmd=GCMD) == (
            False, "Printer needs to be homed before calibrating dist_hub to the merger", 0)
        assert self._scripts(runner) == []
        assert measure.called is False

    @pytest.mark.parametrize("selected", [None, types.SimpleNamespace(name="extruder1")])
    def test_a_tool_that_did_not_get_selected_is_refused_and_still_unselected(
            self, monkeypatch: pytest.MonkeyPatch, selected: Any) -> None:
        rig, measure, runner = self._rig(monkeypatch)
        rig.afc.function.get_current_extruder_obj.return_value = selected
        assert rig.unit.calibrate_lane(rig.lane("lane1"), 0.0, gcmd=GCMD) == (
            False, "Failed to select tool 'extruder' before dist_hub calibration", 0)
        assert self._scripts(runner) == ["AFC_SELECT_TOOL TOOL=extruder", "AFC_UNSELECT_TOOL"]
        assert measure.called is False

    def test_a_measure_that_raises_still_unselects_the_tool(self, monkeypatch: pytest.MonkeyPatch
                                                            ) -> None:
        rig, _measure, runner = self._rig(monkeypatch)
        monkeypatch.setattr(rig.unit, "_measure_dist_hub", Recorder(raises=RuntimeError("x")))
        with pytest.raises(RuntimeError):
            rig.unit.calibrate_lane(rig.lane("lane1"), 0.0, gcmd=GCMD)
        assert self._scripts(runner)[-1] == "AFC_UNSELECT_TOOL"
        assert rig.unit._operation_active is False


class TestAfcBMCUCalibrateLaneU1:
    @staticmethod
    def _rig(monkeypatch: pytest.MonkeyPatch, refusal: Optional[str]) -> Tuple[UnitRig, Any, Any]:
        rig = make_unit(monkeypatch)
        rig.extruder.filament_sensor_name = "e2_filament"
        prepare = Recorder(result=refusal)
        monkeypatch.setattr(rig.unit, "_u1_prepare_head", prepare)
        measure = Recorder(result=(True, "measured", 0))
        monkeypatch.setattr(rig.unit, "_measure_dist_hub", measure)
        return rig, prepare, measure

    def test_a_u1_head_is_prepared_before_the_measure(self, monkeypatch: pytest.MonkeyPatch
                                                      ) -> None:
        rig, prepare, measure = self._rig(monkeypatch, None)
        lane = rig.lane("lane1")
        assert rig.unit.calibrate_lane(lane, 0.0, gcmd=GCMD) == (True, "measured", 0)
        assert prepare.calls == [((lane, rig.extruder), {"gcmd": GCMD})]
        assert measure.called is True

    def test_a_head_that_cannot_be_prepared_is_refused(self, monkeypatch: pytest.MonkeyPatch
                                                       ) -> None:
        rig, _prepare, measure = self._rig(monkeypatch, "the head is not selected")
        assert rig.unit.calibrate_lane(rig.lane("lane1"), 0.0, gcmd=GCMD) == (
            False, "the head is not selected", 0)
        assert measure.called is False

    def test_another_head_is_not_prepared(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, prepare, measure = self._rig(monkeypatch, "x")
        rig.extruder.filament_sensor_name = None
        assert rig.unit.calibrate_lane(rig.lane("lane1"), 0.0, gcmd=GCMD) == (True, "measured", 0)
        assert prepare.called is False

    def test_a_refusal_after_the_tool_was_selected_unselects_it(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _prepare, _measure = self._rig(monkeypatch, "the head is not selected")
        rig.afc.snapmaker_printer = True
        rig.afc.park_pre_load = True  # type: ignore[attr-defined]
        rig.afc.park_pre_load_cmd = None  # type: ignore[attr-defined]
        rig.afc.function.check_homed.return_value = True
        rig.afc.function.get_current_extruder_obj.return_value = rig.extruder
        rig.unit.calibrate_lane(rig.lane("lane1"), 0.0, gcmd=GCMD)
        scripts = [call.args[0] for call in rig.afc.gcode.run_script_from_command.call_args_list]
        assert scripts == ["AFC_SELECT_TOOL TOOL=extruder", "AFC_UNSELECT_TOOL"]


class TestAfcBMCUMeasureDistHub:
    @staticmethod
    def _rig(monkeypatch: pytest.MonkeyPatch, rows: List[List[float]], arrive: bool = True,
             route: Optional[float] = None, **kwargs: Any) -> Tuple[UnitRig, List[Any], Any]:
        rig = make_unit(monkeypatch, **kwargs)
        pulls = _pull_at_switch(rig, monkeypatch)
        feeds = _play_feed(rig, monkeypatch, rows, arrive, route)
        return rig, feeds, pulls

    @pytest.mark.parametrize("rows, route, point", [
        (B1_6NOV, B1_6NOV_ROUTE, 919.0), (B2_6NOV, B2_6NOV_ROUTE, 1021.3),
        (B4_6NOV_THIRD, B4_6NOV_THIRD_ROUTE, 758.4)])
    def test_a_clear_step_is_saved_as_dist_hub(self, monkeypatch: pytest.MonkeyPatch,
                                               rows: List[List[float]], route: float,
                                               point: float) -> None:
        rig, feeds, pulls = self._rig(monkeypatch, rows, route=route)
        lane = rig.lane("lane1")
        result = rig.unit.calibrate_lane(lane, 0.0, gcmd=GCMD)
        assert result == (True, f"lane1 dist_hub {point} mm", 0)
        assert lane.dist_hub == point
        assert rig.afc.function.ConfigRewrite.call_args_list == [
            (("AFC_lane lane1", "dist_hub", point,
              f"\nlane1 dist_hub: New: {point} Old: 60.0"), {})]
        assert rig.unit._merger_measures == {
            "lane1": {"route_mm": round(route, 2), "merger_mm": point}}
        assert _saved(rig)["merger_measures"] == {
            "lane1": {"route_mm": round(route, 2), "merger_mm": point}}
        assert feeds == [(0, 1980.0, 98)]
        assert len(pulls.calls) == 2
        assert rig.wire.sent(MSG_CAL_AUTO_START) == []
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True
        assert rig.logger.messages == [
            PULLED_HOME, PULLED_HOME,
            ("raw", f"lane1 dist_hub: {point} mm (merger found by the buffer: step)")]

    def test_the_feed_records_its_statuses_as_seconds_mm_and_buffer(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeds, _pulls = self._rig(monkeypatch, B1_6NOV, route=B1_6NOV_ROUTE)
        seen: List[Any] = []
        real = rig.unit._merger_verdict

        def spy(lane: Any, trace: Any, route: float, arrived: bool) -> Dict[str, Any]:
            seen.append((trace, route, arrived))
            return real(lane, trace, route, arrived)
        monkeypatch.setattr(rig.unit, "_merger_verdict", spy)
        rig.wire.meters[0] = 2.5
        connection_of(rig).refresh()
        rig.unit.calibrate_lane(rig.lane("lane1"), 0.0, gcmd=GCMD)
        assert seen == [(B1_6NOV, B1_6NOV_ROUTE, True)]

    def test_a_bump_is_saved_with_its_source(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeds, _pulls = self._rig(monkeypatch, _profile((50, 25), (62, 2), (50, 14)))
        assert rig.unit.calibrate_lane(rig.lane("lane1"), 0.0, gcmd=GCMD) == (
            True, "lane1 dist_hub 1000.0 mm", 0)
        assert rig.logger.messages[-1] == (
            "raw", "lane1 dist_hub: 1000.0 mm (merger found by the buffer: bump)")

    def test_a_faint_step_is_asked_and_nothing_is_saved(self, monkeypatch: pytest.MonkeyPatch
                                                        ) -> None:
        rig, _feeds, _pulls = self._rig(monkeypatch, B3_6NOV, route=B3_6NOV_ROUTE)
        lane = rig.lane("lane1")
        assert rig.unit.calibrate_lane(lane, 0.0, gcmd=GCMD) == (True, "calibration_lane", 0)
        assert lane.dist_hub == 60.0
        assert rig.afc.function.ConfigRewrite.called is False
        assert rig.unit._merger_measures == {}
        assert rig.unit._measured_routes == {"lane1": B3_6NOV_ROUTE}
        assert rig.logger.messages == [
            PULLED_HOME, PULLED_HOME,
            ("raw", "lane1: candidate 982.5 mm (faint rise of 3 points); "
                    + ASK_TAIL.format(lane="lane1"))]

    def test_a_disagreeing_lane_is_asked_with_its_candidate(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeds, _pulls = self._rig(monkeypatch, B1_6NOV, route=B1_6NOV_ROUTE)
        rig.unit._merger_measures = {"lane2": {"route_mm": 1700.0, "merger_mm": 1000.0}}
        assert rig.unit.calibrate_lane(rig.lane("lane1"), 0.0,
                                       gcmd=GCMD) == (True, "calibration_lane", 0)
        assert rig.unit._measured_routes == {"lane1": B1_6NOV_ROUTE}
        assert rig.lane("lane1").dist_hub == 60.0

    def test_a_feed_that_never_arrived_is_asked_with_the_stalled_candidate_and_no_route(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeds, _pulls = self._rig(monkeypatch, B4_5NOV, arrive=False)
        rig.unit._measured_routes = {"lane1": 1500.0}
        lane = rig.lane("lane1")
        assert rig.unit.calibrate_lane(lane, 0.0, gcmd=GCMD) == (True, "calibration_lane", 0)
        assert rig.unit._measured_routes == {}
        assert lane.dist_hub == 60.0
        assert rig.afc.function.ConfigRewrite.called is False

    def test_a_saved_measure_forgets_the_earlier_ask_and_route(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeds, _pulls = self._rig(monkeypatch, B1_6NOV)
        rig.unit._measured_routes = {"lane1": 1.0, "lane2": 2.0}
        rig.unit.calibrate_lane(rig.lane("lane1"), 0.0, gcmd=GCMD)
        assert rig.unit._measured_routes == {"lane2": 2.0}

    def test_the_saved_lane_is_staged_at_the_merger(self, monkeypatch: pytest.MonkeyPatch
                                                        ) -> None:
        rig, _feeds, _pulls = self._rig(monkeypatch, B1_6NOV)
        lane = rig.lane("lane1")
        lane.load_to_hub = True
        _script(rig, reason=TARGET, measured_mm=919.0)
        assert rig.unit.calibrate_lane(lane, 0.0, gcmd=GCMD) == (True, "lane1 dist_hub 919.0 mm", 0)
        assert _feed_payload(rig, MSG_FEED_DISTANCE) == (0, 919.0, 82, 100000)
        assert rig.unit._staged == {"lane1"}
        assert rig.logger.messages == [
            PULLED_HOME, PULLED_HOME,
            ("info", "BMCU BMCU_1: lane1 staged at the merger (dist_hub=919mm)"),
            ("raw", "lane1 dist_hub: 919.0 mm (merger found by the buffer: step)")]

    def test_the_lanes_records_are_cleared_before_the_feed(self, monkeypatch: pytest.MonkeyPatch
                                                           ) -> None:
        rig, _feeds, _pulls = self._rig(monkeypatch, B1_6NOV)
        rig.unit._staged.add("lane1")
        rig.unit.calibrate_lane(rig.lane("lane1"), 0.0, gcmd=GCMD)
        assert rig.unit._strand_of(rig.lane("lane1")) is None

    def test_a_pull_to_the_switch_that_fails_stops_before_the_feed(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, feeds, _pulls = self._rig(monkeypatch, B1_6NOV)
        monkeypatch.setattr(rig.unit, "_pull_back", Recorder(raises=BMCUError("jammed")))
        assert rig.unit.calibrate_lane(rig.lane("lane1"), 0.0, gcmd=GCMD) == (
            False, "BMCU BMCU_1: could not pull lane1 back to its switch: jammed", 0)
        assert feeds == []

    def test_a_tip_still_in_the_tube_stops_before_the_feed(self, monkeypatch: pytest.MonkeyPatch
                                                           ) -> None:
        rig, feeds, _pulls = self._rig(monkeypatch, B1_6NOV)
        _pull_at_switch(rig, monkeypatch, 2000.0)
        assert rig.unit.calibrate_lane(rig.lane("lane1"), 0.0,
                                       gcmd=GCMD) == (False, STILL_IN_TUBE, 0)
        assert feeds == []
        assert rig.unit._unretracted == {"lane1"}

    @pytest.mark.parametrize("failure, text", [
        (BMCUError("no reply"), "no reply"), (ValueError("bad distance"), "bad distance")])
    def test_a_failed_feed_pulls_the_tip_home_and_fails(
            self, monkeypatch: pytest.MonkeyPatch, failure: Exception, text: str) -> None:
        rig, _feeds, pulls = self._rig(monkeypatch, B1_6NOV)
        monkeypatch.setattr(rig.unit, "_feed_distance", Recorder(raises=failure))
        assert rig.unit.calibrate_lane(rig.lane("lane1"), 0.0, gcmd=GCMD) == (
            False, f"BMCU feed failed for lane1: {text}", 0)
        assert len(pulls.calls) == 2
        assert rig.afc.function.ConfigRewrite.called is False

    def test_a_failed_feed_and_a_failed_pull_home_say_both(self, monkeypatch: pytest.MonkeyPatch
                                                           ) -> None:
        rig, _feeds, _pulls = self._rig(monkeypatch, B1_6NOV)
        monkeypatch.setattr(rig.unit, "_feed_distance", Recorder(raises=BMCUError("no reply")))
        outcomes = [{"buffer_pct": 50, "encoder_mm": 1510.4}, BMCUError("jammed")]

        def pull(conn: Any, channel: int, timeout: float) -> Dict[str, Any]:
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        monkeypatch.setattr(rig.unit, "_pull_back", pull)
        assert rig.unit.calibrate_lane(rig.lane("lane1"), 0.0, gcmd=GCMD) == (
            False, "BMCU feed failed for lane1: no reply; BMCU BMCU_1: could not pull lane1 "
                   "back to its switch: jammed", 0)

    def test_a_tip_that_cannot_be_pulled_home_afterwards_saves_nothing(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeds, _pulls = self._rig(monkeypatch, B1_6NOV)
        outcomes = [1510.4, 2000.0]
        monkeypatch.setattr(rig.unit, "_pull_back", lambda conn, channel, timeout: {
            "buffer_pct": 50, "encoder_mm": outcomes.pop(0)})
        lane = rig.lane("lane1")
        assert rig.unit.calibrate_lane(lane, 0.0, gcmd=GCMD) == (False, STILL_IN_TUBE, 0)
        assert lane.dist_hub == 60.0
        assert rig.afc.function.ConfigRewrite.called is False
        assert rig.unit._merger_measures == {}
        assert rig.unit._unretracted == {"lane1"}

    def test_the_feed_on_the_wire_is_the_pullable_length_at_the_arrival_contact(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _pull_at_switch(rig, monkeypatch)
        _script(rig, state=OP_STATE_FAILED, reason=DISTANCE_LIMIT, measured_mm=1980.0)
        assert rig.unit.calibrate_lane(rig.lane("lane1"), 0.0,
                                       gcmd=GCMD) == (True, "calibration_lane", 0)
        assert _feed_payload(rig, MSG_FEED_DISTANCE) == (0, 1980.0, 98, 100000)

    def test_the_feed_runs_at_the_configured_arrival_contact(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"arrival_contact_pct": 90})
        _pull_at_switch(rig, monkeypatch)
        _script(rig, state=OP_STATE_FAILED, reason=DISTANCE_LIMIT, measured_mm=1980.0)
        rig.unit.calibrate_lane(rig.lane("lane1"), 0.0, gcmd=GCMD)
        assert _feed_payload(rig, MSG_FEED_DISTANCE) == (0, 1980.0, 90, 100000)


class TestAfcBMCUPrepPostLoadPark:
    def test_dist_hub_is_fed_to_the_merger(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, dist_hub=919.0)
        rig.hub.hub_clear_move_dis = 65.0
        _script(rig, reason=TARGET, measured_mm=919.0)
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        assert _feed_payload(rig, MSG_FEED_DISTANCE) == (0, 919.0, 82, 100000)
        assert rig.unit._staged == {"lane1"}
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: lane1 staged at the merger (dist_hub=919mm)")]

    @pytest.mark.parametrize("dist_hub", [0.0, 4.9])
    def test_a_dist_hub_under_the_least_feed_is_not_calibrated(
            self, monkeypatch: pytest.MonkeyPatch, dist_hub: float) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, dist_hub=dist_hub)
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        assert rig.wire.received == []
        assert rig.unit._staged == set()
        assert lane.loaded_to_hub is False
        assert rig.afc.save_vars.call_count == 0
        assert rig.unit._prev_states_stale is False
        assert rig.logger.messages == [("info", (
            f"BMCU BMCU_1: lane1 not staged, dist_hub {dist_hub:.0f}mm is not calibrated, "
            "run CALIBRATE_AFC LANE=lane1"))]

    def test_the_uncalibrated_lane_is_named_even_without_a_link(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        lane = _stage(rig, dist_hub=0.0)
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        assert rig.logger.messages == [("info", (
            "BMCU BMCU_1: lane1 not staged, dist_hub 0mm is not calibrated, run CALIBRATE_AFC "
            "LANE=lane1"))]

    def test_a_lane_that_is_never_fed_is_not_called_uncalibrated(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, dist_hub=0.0, load_to_hub=False)
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        assert rig.logger.messages == []

    def test_a_feed_stopped_by_the_buffer_is_staged_at_the_merger(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig)
        _script(rig, state=OP_STATE_FAILED, reason=BUFFER_LIMIT, measured_mm=41.0)
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        assert rig.unit._staged == {"lane1"}
        assert rig.logger.messages == [("info", (
            "BMCU BMCU_1: lane1 met resistance after 41mm of 60mm, treating it as staged at "
            "the merger"))]


class TestAfcBMCUStagingBusy:

    def test_a_held_operation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._hold_status_sync()
        assert rig.unit._staging_busy() == "a BMCU operation"

    @pytest.mark.parametrize("state", ["Loading", "Unloading", "ToolSwap", "ToolDock",
                                       "ToolPickup", "Ejecting", "Moving"])
    def test_afc_moving_filament(self, monkeypatch: pytest.MonkeyPatch, state: str) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.afc.current_state = state
        assert rig.unit._staging_busy() == f"AFC ({state})"

    @pytest.mark.parametrize("state", ["Idle", "Error", "Initialized", "Restoring"])
    def test_other_afc_states_do_not_wait(self, monkeypatch: pytest.MonkeyPatch,
                                          state: str) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.afc.current_state = state
        assert rig.unit._staging_busy() is None


class TestAfcBMCUQueueStaging:
    def test_queues_once_logs_once_and_starts_one_timer(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.reactor.timers.clear()
        lane = rig.lane("lane2")
        rig.unit._queue_staging(lane, "AFC (Loading)")
        rig.unit._queue_staging(lane, "AFC (Loading)")
        assert rig.unit._staging_pending == ["lane2"]
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: staging lane2 waits for AFC (Loading)")]
        assert rig.reactor.timers == [(rig.unit._staging_tick, 100.5)]
        assert rig.unit._staging_timer == (rig.unit._staging_tick, 100.5)

    def test_lanes_keep_their_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._queue_staging(rig.lane("lane2"), "a BMCU operation")
        rig.unit._queue_staging(rig.lane("lane1"), "a BMCU operation")
        assert rig.unit._staging_pending == ["lane2", "lane1"]


class TestAfcBMCUStagingTick:
    def test_still_busy_looks_again(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._staging_pending = ["lane1"]
        rig.afc.current_state = "Loading"
        assert rig.unit._staging_tick(200.0) == 200.5
        assert rig.unit._staging_pending == ["lane1"]
        assert rig.wire.received == []

    def test_free_runs_the_waiting_lanes_in_order(self, monkeypatch: pytest.MonkeyPatch
                                                  ) -> None:
        rig = make_unit(monkeypatch)
        rig.afc.current_state = "Idle"
        _stage(rig, "lane2")
        _stage(rig, "lane1")
        _script(rig, reason=TARGET, measured_mm=60.0)
        _script(rig, reason=TARGET, measured_mm=60.0)
        rig.unit._staging_pending = ["lane2", "lane1"]
        assert rig.unit._staging_tick(200.0) == rig.reactor.NEVER
        assert [item[3][0] for item in rig.wire.sent(MSG_FEED_DISTANCE)] == [1, 0]
        assert (rig.unit._staging_pending, rig.unit._staged) == ([], {"lane1", "lane2"})

    def test_a_lane_no_longer_on_the_unit_is_skipped(self, monkeypatch: pytest.MonkeyPatch
                                                     ) -> None:
        rig = make_unit(monkeypatch)
        rig.afc.current_state = "Idle"
        rig.unit._staging_pending = ["gone"]
        assert rig.unit._staging_tick(200.0) == rig.reactor.NEVER
        assert rig.wire.received == []


class TestAfcBMCUInsertDuringAMove:
    """Filament inserted in one channel while another lane moves."""

    def _insert(self, rig: UnitRig) -> Any:
        # the unit's own connect watch is not part of these
        rig.reactor.timers.clear()
        lane = _stage(rig, "lane2")
        rig.unit.on_filament_insert(lane, gcmd=GCMD)
        return lane

    def test_an_insert_during_a_load_waits_then_stages(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.afc.current_state = "Loading"
        lane = self._insert(rig)
        # nothing reaches the BMCU while the load runs
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert rig.unit._staging_pending == ["lane2"]
        rig.afc.current_state = "Idle"
        _script(rig, reason=TARGET, measured_mm=60.0)
        assert rig.reactor.fire_timers() == [rig.reactor.NEVER]
        assert struct.unpack("<BfBI", rig.wire.sent(MSG_FEED_DISTANCE)[0][3]) == (
            1, 60.0, 82, 100000)
        assert rig.unit._strand_of(lane) == "staged"
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: staging lane2 waits for AFC (Loading)"),
            ("info", "BMCU BMCU_1: lane2 staged at the merger (dist_hub=60mm)")]

    def test_an_insert_during_the_units_own_load_waits_for_its_hold(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.afc.current_state = "Idle"
        with rig.unit._operation():
            lane = self._insert(rig)
            assert rig.reactor.fire_timers() == [100.5]
            assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        _script(rig, reason=TARGET, measured_mm=60.0)
        rig.reactor.fire_timers()
        assert rig.unit._strand_of(lane) == "staged"

    def test_an_insert_during_an_unload_waits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.afc.current_state = "Unloading"
        self._insert(rig)
        assert rig.reactor.fire_timers() == [100.5]
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: staging lane2 waits for AFC (Unloading)")]

    def test_the_units_own_staging_inside_its_operation_does_not_wait(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, "lane2")
        _script(rig, reason=TARGET, measured_mm=60.0)
        with rig.unit._operation():
            rig.unit.prep_post_load(lane, wait=False, gcmd=GCMD)
        assert rig.unit._staging_pending == []
        assert rig.unit._strand_of(lane) == "staged"


class TestAfcBMCUCmdAFCSetMergerDist:
    def test_each_lane_gets_the_command_on_its_own_name(self, monkeypatch: pytest.MonkeyPatch
                                                        ) -> None:
        rig = make_unit(monkeypatch, connected=False, connect_handler=False,
                        lanes=[("lane1", 1), ("lane3", 3)])
        registered: List[Any] = []

        def register(cmd: str, key: str, value: str, func: Any, desc: Any = None) -> None:
            registered.append((cmd, key, value, func, desc))
        rig.unit.gcode.register_mux_command = register  # type: ignore[method-assign]
        rig.unit.handle_connect()
        found = [item for item in registered if item[0] == "AFC_BMCU_SET_MERGER_DIST"]
        assert [(item[1], item[2]) for item in found] == [("LANE", "lane1"), ("LANE", "lane3")]
        assert all(item[3] == rig.unit.cmd_AFC_BMCU_SET_MERGER_DIST for item in found)
        assert found[0][4] == ("Set a BMCU lane's dist_hub, the mm from the BMCU to the "
                               "merger, by hand")

    def test_the_distance_is_saved_and_the_console_says_so(self, monkeypatch: pytest.MonkeyPatch
                                                           ) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        gcmd = _FloatGcmd(LANE="lane1", DISTANCE="812")
        rig.unit.cmd_AFC_BMCU_SET_MERGER_DIST(gcmd)
        assert gcmd.responses == []
        assert lane.dist_hub == 812.0
        assert rig.afc.function.ConfigRewrite.call_args_list == [
            (("AFC_lane lane1", "dist_hub", 812.0,
              "\nlane1 dist_hub: New: 812.0 Old: 60.0"), {})]
        assert rig.unit._merger_measures == {}
        assert rig.logger.messages == [("raw", "lane1 dist_hub: 812.0 mm (set by hand)")]

    def test_the_route_the_asking_run_measured_is_recorded_and_forgotten(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._measured_routes = {"lane1": 1705.96, "lane2": 1600.0}
        rig.unit.cmd_AFC_BMCU_SET_MERGER_DIST(_FloatGcmd(LANE="lane1", DISTANCE="990.5"))
        assert rig.unit._merger_measures == {
            "lane1": {"route_mm": 1705.96, "merger_mm": 990.5}}
        assert rig.unit._measured_routes == {"lane2": 1600.0}

    def test_a_lane_with_its_tip_at_the_switch_is_staged_with_the_new_distance(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig)
        _script(rig, reason=TARGET, measured_mm=812.0)
        rig.unit.cmd_AFC_BMCU_SET_MERGER_DIST(_FloatGcmd(LANE="lane1", DISTANCE="812"))
        assert _feed_payload(rig, MSG_FEED_DISTANCE) == (0, 812.0, 82, 100000)
        assert rig.unit._staged == {"lane1"}
        assert lane.dist_hub == 812.0
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: lane1 staged at the merger (dist_hub=812mm)"),
            ("raw", "lane1 dist_hub: 812.0 mm (set by hand)")]

    def test_prep_post_load_is_asked_for_the_lane_when_its_channel_has_filament(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        prepared = Recorder()
        monkeypatch.setattr(rig.unit, "prep_post_load", prepared)
        gcmd = _FloatGcmd(LANE="lane2", DISTANCE="800")
        rig.unit.cmd_AFC_BMCU_SET_MERGER_DIST(gcmd)
        assert prepared.calls == [((rig.lane("lane2"),), {"gcmd": gcmd})]

    def test_an_empty_channel_is_not_staged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        prepared = Recorder()
        monkeypatch.setattr(rig.unit, "prep_post_load", prepared)
        rig.unit.cmd_AFC_BMCU_SET_MERGER_DIST(_FloatGcmd(LANE="lane3", DISTANCE="800"))
        assert prepared.called is False
        assert rig.lane("lane3").dist_hub == 800.0

    def test_without_a_link_nothing_is_staged_and_the_distance_is_saved(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        prepared = Recorder()
        monkeypatch.setattr(rig.unit, "prep_post_load", prepared)
        rig.unit.cmd_AFC_BMCU_SET_MERGER_DIST(_FloatGcmd(LANE="lane1", DISTANCE="800"))
        assert prepared.called is False
        assert rig.lane("lane1").dist_hub == 800.0

    @pytest.mark.parametrize("distance", ["0", "-5", "-0.5"])
    def test_a_distance_that_is_not_above_zero_is_refused(
            self, monkeypatch: pytest.MonkeyPatch, distance: str) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._measured_routes = {"lane1": 1705.96}
        gcmd = _FloatGcmd(LANE="lane1", DISTANCE=distance)
        rig.unit.cmd_AFC_BMCU_SET_MERGER_DIST(gcmd)
        assert gcmd.responses == [
            "lane1: DISTANCE must be more than 0 (mm from the BMCU to the merger)"]
        assert rig.lane("lane1").dist_hub == 60.0
        assert rig.afc.function.ConfigRewrite.called is False
        assert rig.unit._measured_routes == {"lane1": 1705.96}
        assert rig.logger.messages == []


class TestAfcBMCUStateMergerMeasures:
    @staticmethod
    def _file(measures: Any) -> str:
        return json.dumps({**_record_file(), "merger_measures": measures})

    def test_the_measures_of_the_units_lanes_are_restored(self, monkeypatch: pytest.MonkeyPatch,
                                                          tmp_path: Any) -> None:
        rig = _state_rig(monkeypatch, tmp_path, self._file({
            "lane3": {"route_mm": 1705, "merger_mm": 982.5},
            "lane1": {"route_mm": 1761.35, "merger_mm": 919.0}}))
        rig.unit._load_state()
        assert rig.unit._merger_measures == {
            "lane1": {"route_mm": 1761.35, "merger_mm": 919.0},
            "lane3": {"route_mm": 1705.0, "merger_mm": 982.5}}
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: restored merger measures: lane1, lane3")]

    def test_a_file_without_measures_restores_none(self, monkeypatch: pytest.MonkeyPatch,
                                                   tmp_path: Any) -> None:
        rig = _state_rig(monkeypatch, tmp_path, json.dumps(_record_file()))
        rig.unit._load_state()
        assert rig.unit._merger_measures == {}
        assert rig.logger.messages == []

    def test_lanes_that_are_not_the_units_are_dropped_with_a_warning(
            self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        rig = _state_rig(monkeypatch, tmp_path, self._file({
            "lane2": {"route_mm": 1800.0, "merger_mm": 900.0},
            "lane9": {"route_mm": 1800.0, "merger_mm": 900.0}}))
        rig.unit._load_state()
        assert rig.unit._merger_measures == {"lane2": {"route_mm": 1800.0, "merger_mm": 900.0}}
        assert rig.logger.messages == [
            ("warning", "BMCU BMCU_1: state file names lanes not on this unit, ignored: lane9"),
            ("info", "BMCU BMCU_1: restored merger measures: lane2")]

    def test_only_unknown_lanes_restore_nothing(self, monkeypatch: pytest.MonkeyPatch,
                                                tmp_path: Any) -> None:
        rig = _state_rig(monkeypatch, tmp_path, self._file({
            "lane9": {"route_mm": 1800.0, "merger_mm": 900.0}}))
        rig.unit._load_state()
        assert rig.unit._merger_measures == {}
        assert rig.logger.messages == [
            ("warning", "BMCU BMCU_1: state file names lanes not on this unit, ignored: lane9")]

    @pytest.mark.parametrize("measures", [
        "[]", '"lane1"', '{"lane1": []}', '{"lane1": {"route_mm": 1.0}}',
        '{"lane1": {"merger_mm": 1.0}}', '{"lane1": {"route_mm": "1", "merger_mm": 1.0}}',
        '{"lane1": {"route_mm": 1.0, "merger_mm": true}}',
        '{"lane1": {"route_mm": NaN, "merger_mm": 1.0}}',
        '{"lane1": {"route_mm": 1.0, "merger_mm": Infinity}}',
        '{"lane1": {"route_mm": 1.0, "merger_mm": null}}'])
    def test_a_measure_of_the_wrong_shape_is_a_warning_and_nothing_is_used(
            self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any, measures: str) -> None:
        rig = _state_rig(monkeypatch, tmp_path,
                         '{"version": 1, "unretracted": ["lane2"], "merger_measures": '
                         f'{measures}}}')
        rig.unit._load_state()
        assert rig.unit._unretracted == set()
        assert rig.unit._merger_measures == {}
        assert rig.logger.messages == [("warning", (
            f"BMCU BMCU_1: state file {_file_of(tmp_path)} not used: "
            "not a version 1 lane record file"))]

    def test_the_measures_are_written_with_the_records(self, monkeypatch: pytest.MonkeyPatch,
                                                       tmp_path: Any) -> None:
        rig = _state_rig(monkeypatch, tmp_path)
        rig.unit._merger_measures = {"lane1": {"route_mm": 1761.35, "merger_mm": 919.0}}
        assert _saved(rig) == _record_file(
            merger_measures={"lane1": {"route_mm": 1761.35, "merger_mm": 919.0}})

    def test_no_measures_leave_the_key_out(self, monkeypatch: pytest.MonkeyPatch,
                                           tmp_path: Any) -> None:
        rig = _state_rig(monkeypatch, tmp_path)
        assert "merger_measures" not in _saved(rig)

    def test_a_restart_restores_what_a_measure_saved(self, monkeypatch: pytest.MonkeyPatch,
                                                     tmp_path: Any) -> None:
        rig = _state_rig(monkeypatch, tmp_path)
        rig.unit._save_dist_hub(rig.lane("lane1"), 919.0, 1761.35)
        _saved(rig)
        again = _state_rig(monkeypatch, tmp_path)
        again.unit._load_state()
        assert again.unit._merger_measures == {
            "lane1": {"route_mm": 1761.35, "merger_mm": 919.0}}


class TestAfcBMCUValidMeasure:
    @pytest.mark.parametrize("measure", [
        {"route_mm": 1761.35, "merger_mm": 919.0}, {"route_mm": 1700, "merger_mm": 900}])
    def test_two_finite_numbers_are_valid(self, measure: Any) -> None:
        assert afcBMCU._valid_measure(measure) is True

    @pytest.mark.parametrize("measure", [
        None, [], "x", {}, {"route_mm": 1.0}, {"merger_mm": 1.0},
        {"route_mm": "1", "merger_mm": 1.0}, {"route_mm": 1.0, "merger_mm": "1"},
        {"route_mm": True, "merger_mm": 1.0}, {"route_mm": 1.0, "merger_mm": False},
        {"route_mm": float("nan"), "merger_mm": 1.0},
        {"route_mm": 1.0, "merger_mm": float("inf")}, {"route_mm": None, "merger_mm": 1.0}])
    def test_anything_else_is_not(self, measure: Any) -> None:
        assert afcBMCU._valid_measure(measure) is False


class TestAfcBMCUGetStatusMerger:
    def test_the_measures_are_reported_in_lane_order_as_copies(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._merger_measures = {"lane3": {"route_mm": 1705.0, "merger_mm": 982.5},
                                     "lane1": {"route_mm": 1761.35, "merger_mm": 919.0},
                                     "lane9": {"route_mm": 1.0, "merger_mm": 1.0}}
        status = rig.unit.get_status()
        assert list(status["merger_measures"]) == ["lane1", "lane3"]
        assert status["merger_measures"]["lane1"] == {"route_mm": 1761.35, "merger_mm": 919.0}
        status["merger_measures"]["lane1"]["route_mm"] = 0.0
        assert rig.unit._merger_measures["lane1"]["route_mm"] == 1761.35

    def test_a_unit_without_a_link_still_reports_them(self, monkeypatch: pytest.MonkeyPatch
                                                      ) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.lane("lane2").need_purge = True
        assert rig.unit.get_status()["need_purge_lanes"] == ["lane2"]


class TestAfcBMCUCalibrateBowden:
    def test_disconnected_unit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        assert rig.unit.calibrate_bowden(rig.lane("lane1"), 50.0, 1.0, gcmd=GCMD) == (
            False, "BMCU not connected", 0)

    def test_lane_without_a_hub(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        lane.hub_obj = None
        assert rig.unit.calibrate_bowden(lane, 50.0, 1.0, gcmd=GCMD) == (
            False, "Lane has no hub configured", 0)

    def test_extruder_without_a_toolhead_sensor(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, tool_start=None)
        assert rig.unit.calibrate_bowden(rig.lane("lane1"), 50.0, 1.0, gcmd=GCMD) == (
            False, "Bowden calibration needs a toolhead sensor (pin_tool_start)", 0)

    def test_runs_the_measurement_inside_an_operation(self, monkeypatch: pytest.MonkeyPatch
                                                      ) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane3")
        seen: List[Any] = []

        def inner(*args: Any) -> Any:
            seen.append((args, rig.unit._operation_active))
            return True, "measured", 640.0

        rig.unit._calibrate_bowden_inner = inner  # type: ignore[method-assign]
        assert rig.unit.calibrate_bowden(lane, 50.0, 1.0, gcmd=GCMD) == (True, "measured", 640.0)
        assert seen == [((connection_of(rig), lane, rig.hub, 2), True)]
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True


def _bowden_rig(monkeypatch: pytest.MonkeyPatch, measured: float = 700.0,
                reason: str = "contact", readings: Any = (False, True)) -> UnitRig:
    rig = make_unit(monkeypatch)
    lane = rig.lane("lane1")
    lane.sensor_readings = list(readings)
    rig.feed = Recorder(result={"measured_mm": measured, "reason": reason})  # type: ignore
    rig.retract = Recorder()  # type: ignore[attr-defined]
    rig.unit._feed_to_contact = rig.feed  # type: ignore[method-assign]
    rig.unit._retract_distance = rig.retract  # type: ignore[attr-defined,method-assign]
    return rig


def _inner(rig: UnitRig, name: str = "lane1") -> Any:
    lane = rig.lane(name)
    return rig.unit._calibrate_bowden_inner(connection_of(rig), lane, rig.hub,
                                            rig.unit._channel(lane))


CALIBRATING = ("raw", "Calibrating afc_bowden_length for lane1 (up to 5000mm)")


class TestAfcBMCUCalibrateBowdenInner:
    def test_sensor_already_triggered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _bowden_rig(monkeypatch, readings=(True,))
        lane = rig.lane("lane1")
        assert _inner(rig) == (False, "Toolhead sensor already triggered, unload first", 0)
        assert lane.extruder_obj.clear_stale_sensor_state.calls == [((lane,), {})]
        assert rig.feed.calls == []
        assert rig.logger.messages == []

    def test_no_filament_in_the_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _bowden_rig(monkeypatch)
        rig.wire.present[0] = 0
        push_status(rig)
        assert _inner(rig) == (False, "No filament in BMCU channel 1", 0)
        assert rig.feed.calls == []

    def test_a_refused_feed_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.lane("lane1").sensor_readings = [False]
        rig.wire.refuse[MSG_FEED_TO_CONTACT] = 5
        assert _inner(rig) == (False, "BMCU feed failed: BMCU BMCU_1: command rejected, "
                                      "error 5", 0)
        assert rig.logger.messages == [CALIBRATING]

    def test_a_value_error_from_the_feed_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _bowden_rig(monkeypatch)
        rig.feed.raises = ValueError("bad feed")
        assert _inner(rig) == (False, "BMCU feed failed: bad feed", 0)
        assert rig.logger.messages == [CALIBRATING]

    def test_a_sensor_that_never_triggers_fails_after_the_pull_back(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _bowden_rig(monkeypatch, measured=800.0, reason="distance_limit",
                          readings=(False, False))
        lane = rig.lane("lane1")
        rig.unit._staged.add("lane1")
        before = rig.reactor.monotonic()
        result = _inner(rig)
        assert result == (False, "Toolhead sensor did not trigger after 800mm "
                                 "(distance_limit). Check filament path and sensor wiring.",
                          800.0)
        assert rig.retract.calls == [((connection_of(rig), 0, 805.0), {})]
        assert rig.logger.messages == [CALIBRATING,
                                       ("info", "BMCU calibrate: pulling back 805mm")]
        assert rig.reactor.pauses[-1] == before + 2.0
        assert len(lane.extruder_obj.clear_stale_sensor_state.calls) == 2
        assert lane.loaded_to_hub is True
        assert rig.hub.afc_bowden_length == 900.0
        assert rig.afc.function.ConfigRewrite.call_count == 0

    def test_a_failed_pull_back_is_logged_and_the_result_stands(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _bowden_rig(monkeypatch, measured=760.0)
        rig.retract.raises = BMCUError("jammed")
        result = _inner(rig)
        assert result == (True, "afc_bowden_length calibration: 700.0mm (was 900.0mm)", 700.0)
        assert rig.logger.messages == [
            CALIBRATING, ("info", "BMCU calibrate: pulling back 765mm"),
            ("error", "BMCU calibrate: pull-back failed: jammed"),
            ("info", "BMCU calibrate: filament started in the BMCU, taking dist_hub=60mm off "
                     "the measured 760.0mm")]

    def test_a_lane_started_in_the_bmcu_takes_dist_hub_off(self, monkeypatch: pytest.MonkeyPatch
                                                           ) -> None:
        rig = _bowden_rig(monkeypatch, measured=700.126)
        lane = rig.lane("lane1")
        lane.loaded_to_hub = False
        lane.dist_hub = 60.0
        lane._load_state = True
        result = _inner(rig)
        assert result == (True, "afc_bowden_length calibration: 640.13mm (was 900.0mm)", 640.13)
        assert rig.logger.messages == [
            CALIBRATING, ("info", "BMCU calibrate: pulling back 705mm"),
            ("info", "BMCU calibrate: filament started in the BMCU, taking dist_hub=60mm "
                     "off the measured 700.1mm")]
        assert rig.hub.afc_bowden_length == 640.13
        assert rig.hub.afc_unload_bowden_length == 740.13
        assert rig.afc.function.ConfigRewrite.call_args_list == [
            (("AFC_hub BMCU_1_hub", "afc_bowden_length", 640.13,
              "\n afc_bowden_length: New: 640.13 Old: 900.0"), {}),
            (("AFC_hub BMCU_1_hub", "afc_unload_bowden_length", 740.13,
              "\n afc_unload_bowden_length: 740.13"), {})]
        assert lane.loaded_to_hub is True
        assert rig.unit._strand_of(lane) is None
        assert lane._load_state is False

    def test_a_lane_staged_at_the_merger_measures_the_bowden_itself(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _bowden_rig(monkeypatch, measured=700.126)
        lane = rig.lane("lane1")
        rig.unit._staged.add("lane1")
        lane.dist_hub = 60.0
        rig.hub.hub_clear_move_dis = 65.0
        result = _inner(rig)
        assert result == (True, "afc_bowden_length calibration: 700.13mm (was 900.0mm)", 700.13)
        assert rig.logger.messages == [
            CALIBRATING, ("info", "BMCU calibrate: pulling back 705mm"),
            ("info", "BMCU calibrate: filament staged at the merger, the measured 700.1mm is "
                     "the bowden length")]
        assert lane.loaded_to_hub is True
        assert rig.unit._staged == set()
        assert rig.hub.afc_bowden_length == 700.13
        assert rig.hub.afc_unload_bowden_length == 800.13

    @pytest.mark.parametrize("record", ["_unretracted", "_at_head", "_in_tool"])
    def test_a_lane_with_its_strand_past_the_merger_is_refused_before_anything(
            self, monkeypatch: pytest.MonkeyPatch, record: str) -> None:
        rig = _bowden_rig(monkeypatch, readings=(True,))
        lane = rig.lane("lane1")
        getattr(rig.unit, record).add("lane1")
        assert _inner(rig) == (
            False, "lane1 has its strand past the merger: AFC_BMCU_CLEAR_LANE first", 0)
        assert lane.extruder_obj.clear_stale_sensor_state.calls == []
        assert rig.feed.calls == []
        assert rig.logger.messages == []
        assert getattr(rig.unit, record) == {"lane1"}

    def test_a_zero_dist_hub_keeps_the_whole_distance(self, monkeypatch: pytest.MonkeyPatch
                                                      ) -> None:
        rig = _bowden_rig(monkeypatch, measured=500.0)
        lane = rig.lane("lane1")
        lane.loaded_to_hub = False
        lane.dist_hub = 0.0
        result = _inner(rig)
        assert result == (True, "afc_bowden_length calibration: 500.0mm (was 900.0mm)", 500.0)
        assert rig.logger.messages == [CALIBRATING,
                                       ("info", "BMCU calibrate: pulling back 505mm")]


class TestAfcBMCUGetStatus:
    def test_connected_unit_reports_every_channel(self, monkeypatch: pytest.MonkeyPatch
                                                  ) -> None:
        rig = make_unit(monkeypatch, lanes=(("lane1", 1), ("lane3", 3)),
                        values={"rewind_on_unload": True, "lane_change_retract": "unit"})
        wire = rig.wire
        wire.route = [ROUTE_LOADED, ROUTE_EMPTY, ROUTE_UNCERTAIN, ROUTE_EMPTY]
        wire.motion = [MOTION_ON_USE, 0, 5, 0]
        wire.present = [1, 0, 1, 0]
        wire.buffer_pct = [61, 7, 99, 0]
        wire.cal_mask = 0b0101
        wire.error_flags = 0x12
        rig.unit._unretracted.update({"lane3", "lane9"})
        rig.unit._at_head.add("lane1")
        push_status(rig)
        assert rig.unit.get_status() == {
            "lanes": ["lane1", "lane3"], "extruders": ["extruder"], "hubs": ["BMCU_1_hub"],
            "buffers": [],
            "bmcu_connected": True, "bmcu_firmware": "1.0.4",
            "bmcu_uid": "0102030405060708090A0B0C", "bmcu_session": 0x1234ABCD,
            "bmcu_error_flags": 0x12, "bmcu_connected_mask": 0x0F,
            "bmcu_operation": {"id": 0, "type": "none", "channel": 0, "state": "idle",
                               "reason": "none", "running": False},
            "bmcu_auto_calibration": {"active": False, "stage": "idle", "progress": 0,
                                      "selected_mask": 0, "done_mask": 0, "state": "idle",
                                      "reason": "none"},
            "rewind_on_unload": True, "lane_change_retract": "unit", "unretracted_lanes": ["lane3"],
            "staged_lanes": [], "at_head_lanes": ["lane1"], "in_tool_lanes": [],
            "merger_measures": {}, "need_purge_lanes": [],
            "bmcu_channels": [
                {"index": 0, "lane": "lane1", "present": True, "route": "LOADED",
                 "motion": "on_use", "buffer_pct": 61, "calibrated": True,
                 "strand": "at_head"},
                {"index": 1, "lane": None, "present": False, "route": "EMPTY",
                 "motion": "idle", "buffer_pct": 7, "calibrated": False, "strand": None},
                {"index": 2, "lane": "lane3", "present": True, "route": "UNCERTAIN",
                 "motion": "pull_back", "buffer_pct": 99, "calibrated": True,
                 "strand": "unretracted"},
                {"index": 3, "lane": None, "present": False, "route": "EMPTY",
                 "motion": "idle", "buffer_pct": 0, "calibrated": False, "strand": None},
            ]}

    def test_staged_and_in_tool_lanes_are_reported(self, monkeypatch: pytest.MonkeyPatch
                                                   ) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._staged.update({"lane4", "lane9"})
        rig.unit._in_tool.add("lane2")
        status = rig.unit.get_status()
        assert status["staged_lanes"] == ["lane4"]
        assert status["in_tool_lanes"] == ["lane2"]
        assert status["at_head_lanes"] == []
        assert status["unretracted_lanes"] == []
        assert [channel["strand"] for channel in status["bmcu_channels"]] == [
            None, "in_tool", None, "staged"]

    def test_a_unit_without_a_link_reports_defaults(self, monkeypatch: pytest.MonkeyPatch
                                                    ) -> None:
        rig = make_unit(monkeypatch, connected=False, lanes=(("lane2", 2),))
        status = rig.unit.get_status(12.5)
        assert status["bmcu_connected"] is False
        assert status["bmcu_firmware"] == ""
        assert status["bmcu_uid"] == ""
        assert status["bmcu_session"] == 0
        assert status["bmcu_error_flags"] == 0
        assert status["bmcu_connected_mask"] == 0
        assert status["bmcu_operation"] == {"id": 0, "type": "none", "channel": None,
                                            "state": "idle", "reason": "none",
                                            "running": False}
        assert status["bmcu_auto_calibration"] == {
            "active": False, "stage": "idle", "progress": 0, "selected_mask": 0,
            "done_mask": 0, "state": "idle", "reason": "none"}
        assert status["rewind_on_unload"] is False
        assert status["lane_change_retract"] == "ask"
        assert status["unretracted_lanes"] == []
        assert status["bmcu_channels"] == [
            {"index": 0, "lane": None, "present": False, "route": "EMPTY", "motion": "idle",
             "buffer_pct": 0, "calibrated": False, "strand": None},
            {"index": 1, "lane": "lane2", "present": False, "route": "EMPTY", "motion": "idle",
             "buffer_pct": 0, "calibrated": False, "strand": None},
            {"index": 2, "lane": None, "present": False, "route": "EMPTY", "motion": "idle",
             "buffer_pct": 0, "calibrated": False, "strand": None},
            {"index": 3, "lane": None, "present": False, "route": "EMPTY", "motion": "idle",
             "buffer_pct": 0, "calibrated": False, "strand": None},
        ]
        assert status["lanes"] == ["lane2"]

    def test_a_running_operation_is_reported_with_its_names(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        extra = _status_fields(rig)
        extra.update({"op_id": 7, "op_type": OP_FEED_DISTANCE, "op_channel": 1,
                      "op_state": OP_STATE_RUNNING, "connected_mask": 0b0110})
        push_status(rig)
        status = rig.unit.get_status()
        assert status["bmcu_connected_mask"] == 0b0110
        assert status["bmcu_operation"] == {"id": 7, "type": "feed_distance", "channel": 1,
                                            "state": "running", "reason": "none",
                                            "running": True}

    def test_a_status_with_no_such_fields_reports_defaults(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        connection_of(rig).status = {}
        status = rig.unit.get_status()
        assert status["bmcu_connected_mask"] == 0
        assert status["bmcu_operation"] == {"id": 0, "type": "none", "channel": None,
                                            "state": "idle", "reason": "none",
                                            "running": False}
        assert status["bmcu_auto_calibration"] == {
            "active": False, "stage": "idle", "progress": 0, "selected_mask": 0,
            "done_mask": 0, "state": "idle", "reason": "none"}

    def test_a_dropped_link_is_not_connected_but_keeps_the_last_state(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.buffer_pct = [44, 50, 50, 50]
        push_status(rig)
        connection_of(rig).disconnect()
        status = rig.unit.get_status()
        assert status["bmcu_connected"] is False
        assert status["bmcu_firmware"] == "1.0.4"
        assert status["bmcu_channels"][0]["buffer_pct"] == 44
        assert status["bmcu_channels"][0]["present"] is True


class TestAfcBMCUCmdAFCBMCUStatus:
    def test_disconnected_unit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_STATUS(gcmd)
        assert gcmd.responses == ["BMCU BMCU_1 not connected (/dev/ttyACM0)"]

    def test_failed_refresh(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        connection_of(rig).refresh = Recorder(  # type: ignore[method-assign]
            raises=BMCUError("link gone"))
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_STATUS(gcmd)
        assert gcmd.responses == ["BMCU BMCU_1: status refresh failed: link gone"]

    def test_lists_the_unit_and_every_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, lanes=(("lane1", 1), ("lane3", 3)))
        wire = rig.wire
        extra = _status_fields(rig)
        extra.update({"op_channel": 0xFF})
        wire.route = [ROUTE_LOADED, ROUTE_EMPTY, ROUTE_UNCERTAIN, ROUTE_EMPTY]
        wire.motion = [MOTION_ON_USE, 0, 5, 0]
        wire.present = [1, 0, 1, 0]
        wire.buffer_pct = [61, 7, 99, 0]
        wire.cal_mask = 0b0101
        wire.error_flags = 0x1A
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_STATUS(gcmd)
        assert gcmd.responses == [
            "BMCU BMCU_1: firmware 1.0.4, session 305441741, error flags 0x001A, "
            "connected 0xF\n"
            "Operation: last none id 0 channel - state idle reason none\n"
            "Auto calibration: inactive stage idle progress 0% selected 0x0 done 0x0 state "
            "idle reason none\n"
            "Channel 1 (lane1): present=True route=LOADED motion=on_use buffer=61% "
            "calibrated=True\n"
            "Channel 2 (-): present=False route=EMPTY motion=idle buffer=7% "
            "calibrated=False\n"
            "Channel 3 (lane3): present=True route=UNCERTAIN motion=pull_back buffer=99% "
            "calibrated=True\n"
            "Channel 4 (-): present=False route=EMPTY motion=idle buffer=0% "
            "calibrated=False"]
        assert len(wire.sent(MSG_GET_STATUS)) == 1

    def test_a_stuck_auto_calibration(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, lanes=())
        extra = _status_fields(rig)
        extra.update({"connected_mask": 0x0F, "op_id": 12, "op_type": OP_BUFFER_CALIBRATION,
                      "op_channel": 0xFF, "op_state": OP_STATE_RUNNING,
                      "auto": [1, 0, 0x0F, 0, OP_STATE_RUNNING, 0]})
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_STATUS(gcmd)
        assert gcmd.responses[0].split("\n")[:3] == [
            "BMCU BMCU_1: firmware 1.0.4, session 305441741, error flags 0x0000, "
            "connected 0xF",
            "Operation: running buffer_calibration id 12 channel - state running reason none",
            "Auto calibration: active stage baseline progress 0% selected 0xF done 0x0 state "
            "running reason none"]

    def test_a_status_with_no_such_fields_prints_defaults(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, lanes=())
        conn = connection_of(rig)
        conn.refresh = Recorder(result={})  # type: ignore[method-assign]
        conn.status = {}
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_STATUS(gcmd)
        assert gcmd.responses[0].split("\n")[:3] == [
            "BMCU BMCU_1: firmware 1.0.4, session None, error flags 0x0000, connected 0x0",
            "Operation: last none id 0 channel - state idle reason none",
            "Auto calibration: inactive stage idle progress 0% selected 0x0 done 0x0 state "
            "idle reason none"]


BUSY = ("BMCU BMCU_1 is busy: a buffer calibration is running; "
        "AFC_BMCU_CALIBRATE_CANCEL UNIT=BMCU_1 cancels it")


def _start_async(rig: UnitRig, **params: Any) -> Tuple[FakeGcmd, Dict[str, Any]]:
    """
    Start a calibration with the command, the firmware holding it running.

    :param rig: the rig
    :param params: the command's parameters
    :return tuple: (the gcmd, the _status_fields dict)
    """
    extra = _status_fields(rig)
    _hang(rig)
    gcmd = FakeGcmd(**params)
    rig.unit.cmd_AFC_BMCU_CALIBRATE_BUFFER(gcmd)
    return gcmd, extra


def _watch_timers(rig: UnitRig) -> List[Any]:
    """
    :param rig: the rig
    :return list: the reactor timers that are the calibration watch
    """
    return [timer for timer in rig.reactor.timers if timer[0] == rig.unit._calibration_tick]


def _tick(rig: UnitRig) -> float:
    """
    Run the calibration watch once at the current clock.

    :param rig: the rig
    :return float: the next wake time the watch asked for
    """
    return rig.unit._calibration_tick(rig.reactor.monotonic())


class TestAfcBMCUCmdAFCBMCUCalibrateBuffer:
    def test_help_states_the_precondition(self) -> None:
        assert afcBMCU.cmd_AFC_BMCU_CALIBRATE_BUFFER_help == (
            "Start the BMCU's buffer sensor calibration; needs an empty route and no "
            "filament detected in the channel")

    def test_disconnected_unit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_CALIBRATE_BUFFER(gcmd)
        assert gcmd.responses == ["BMCU BMCU_1 not connected"]

    def test_lane_not_on_the_unit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch)
        gcmd = FakeGcmd(LANE="lane9")
        rig.unit.cmd_AFC_BMCU_CALIBRATE_BUFFER(gcmd)
        assert gcmd.responses == ["Lane lane9 is not on unit BMCU_1"]
        assert rig.wire.received == []

    def test_a_unit_without_lanes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, lanes=())
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_CALIBRATE_BUFFER(gcmd)
        assert gcmd.responses == ["No lanes on unit BMCU_1"]
        assert rig.wire.received == []

    def test_one_lane_starts_only_its_channel_and_returns(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch)
        gcmd, _ = _start_async(rig, LANE="lane2")
        assert gcmd.responses == [_started("lane2")]
        assert [item[3] for item in rig.wire.sent(MSG_CAL_AUTO_START)] == [b"\x02"]
        assert [item[0] for item in rig.wire.received] == [
            MSG_GET_STATUS, MSG_STOP_ALL, MSG_GET_STATUS, MSG_RUNTIME_SYNC,
            MSG_CAL_AUTO_START]
        assert rig.unit._calibration is not None
        assert rig.unit._calibration.mask == 0b0010
        assert rig.unit._calibration.timeout == 210.0
        assert rig.logger.messages == []

    def test_the_lane_sync_stays_paused_and_a_timer_watches(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch)
        _start_async(rig)
        run = rig.unit._calibration
        assert run is not None
        assert rig.unit._operation_active is True
        assert len(_watch_timers(rig)) == 1
        assert _watch_timers(rig)[0][1] == pytest.approx(rig.reactor.monotonic() + 0.5)
        assert run.timer == _watch_timers(rig)[0]
        assert run.stack is not None
        assert run.conn is connection_of(rig)

    def test_a_refusal_leaves_nothing_running(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.present = [0, 1, 0, 0]
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_CALIBRATE_BUFFER(gcmd)
        assert gcmd.responses == [f"remove the filament from lane2: {NO_FILAMENT_TEXT}"]
        assert rig.wire.sent(MSG_CAL_AUTO_START) == []
        assert rig.unit._calibration is None
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True
        assert _watch_timers(rig) == []

    def test_a_filament_in_one_lane_refuses_only_that_lane_for_a_lane_start(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.present = [0, 1, 0, 0]
        gcmd, _ = _start_async(rig, LANE="lane1")
        assert gcmd.responses == [_started("lane1")]

    def test_a_refused_start_is_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch)
        rig.wire.refuse[MSG_CAL_AUTO_START] = 4
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_CALIBRATE_BUFFER(gcmd)
        assert gcmd.responses == [
            "BMCU buffer calibration failed: BMCU BMCU_1: command rejected, error 4"]
        assert rig.unit._calibration is None
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True
        assert _watch_timers(rig) == []

    def test_a_running_calibration_refuses_a_second_and_stops_nothing(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch)
        _start_async(rig)
        rig.wire.received.clear()
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_CALIBRATE_BUFFER(gcmd)
        assert gcmd.responses == [BUSY]
        assert rig.wire.received == []
        assert rig.unit._operation_active is True

    def test_a_calibration_the_firmware_reports_running_is_busy(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch)
        extra = _status_fields(rig)
        extra.update({"auto": [2, 0, 0x0F, 0, OP_STATE_RUNNING, 0]})
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_CALIBRATE_BUFFER(gcmd)
        assert gcmd.responses == [BUSY]
        assert [item[0] for item in rig.wire.received] == [MSG_GET_STATUS]
        assert rig.unit._calibration is None


class TestAfcBMCUCmdAFCBMCUCalibrateBufferWatch:
    def test_a_full_run_prints_every_step_then_the_result(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch, lanes=FOUR_LANES)
        gcmd, extra = _start_async(rig, LANE="B1")
        run = rig.unit._calibration
        assert run is not None
        assert gcmd.responses == [_started("B1")]
        timer = run.timer
        assert timer is not None
        for stage, channel in ((1, 0xFF), (1, 0xFF), (2, 0), (3, 0), (4, 0), (5, 0),
                               (6, 0xFF)):
            rig.reactor.advance(0.5)
            _calibrating(rig, extra, stage, channel)
            assert _tick(rig) == pytest.approx(rig.reactor.monotonic() + 0.5)
        assert rig.unit._operation_active is True
        rig.reactor.advance(0.5)
        _calibration_finished(rig, extra)
        assert _tick(rig) == rig.reactor.NEVER
        assert rig.logger.messages == [
            ("raw", f"BMCU_1: {STAGE_TEXT[1]}"),
            ("raw", f"BMCU_1 B1: {STAGE_TEXT[2]}"),
            ("raw", f"BMCU_1 B1: {STAGE_TEXT[3]}"),
            ("raw", f"BMCU_1 B1: {STAGE_TEXT[4]}"),
            ("raw", f"BMCU_1 B1: {STAGE_TEXT[5]}"),
            ("raw", f"BMCU_1: {STAGE_TEXT[6]}"),
            ("raw", "BMCU_1 buffer calibration finished for B1")]
        assert rig.unit._calibration is None
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is False
        assert _watch_timers(rig) == []
        assert rig.reactor.unregistered_timers == [timer]
        assert run.timer is None
        assert run.stack is None

    def test_a_timeout_at_stage_2_on_the_first_lane(self, monkeypatch: pytest.MonkeyPatch
                                                    ) -> None:
        rig = _cal_rig(monkeypatch, lanes=FOUR_LANES)
        gcmd, extra = _start_async(rig)
        _calibrating(rig, extra, 1, 0xFF)
        _tick(rig)
        _calibrating(rig, extra, 2, 0)
        _tick(rig)
        _calibration_finished(rig, extra, OP_STATE_FAILED, TIMEOUT)
        _tick(rig)
        assert rig.logger.messages == [
            ("raw", f"BMCU_1: {STAGE_TEXT[1]}"),
            ("raw", f"BMCU_1 B1: {STAGE_TEXT[2]}"),
            ("raw", "BMCU_1 buffer calibration stopped on B1 at stage 2 (BLUE light: press "
                    "the lit buffer fully DOWN to the lower end, then release it): timeout - "
                    "no buffer movement within 30 s")]
        assert rig.unit._calibration is None
        assert rig.unit._operation_active is False

    def test_the_cancel_ends_with_the_aborted_result(self, monkeypatch: pytest.MonkeyPatch
                                                     ) -> None:
        rig = _cal_rig(monkeypatch, lanes=FOUR_LANES)
        _, extra = _start_async(rig)
        _calibrating(rig, extra, 4, 2)
        _tick(rig)
        cancel = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_CALIBRATE_CANCEL(cancel)
        assert cancel.responses == ["BMCU BMCU_1 calibration cancel requested"]
        assert len(rig.wire.sent(MSG_ABORT_OP)) == 1
        # The scripted firmware answers the abort with the aborted OP_RESULT.
        _tick(rig)
        assert rig.logger.messages[-1] == (
            "raw", "BMCU_1 buffer calibration stopped on B3 at stage 4 (RED light: pull the "
                   "lit buffer fully UP to the upper end, then release it): aborted - "
                   "cancelled")
        assert rig.unit._calibration is None


class TestAfcBMCUCmdAFCBMCUCalibrateCancel:
    def test_help(self) -> None:
        assert afcBMCU.cmd_AFC_BMCU_CALIBRATE_CANCEL_help == (
            "Cancel the BMCU's running buffer calibration")

    def test_disconnected_unit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_CALIBRATE_CANCEL(gcmd)
        assert gcmd.responses == ["BMCU BMCU_1 not connected"]

    def test_our_own_calibration_is_cancelled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch)
        _start_async(rig)
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_CALIBRATE_CANCEL(gcmd)
        assert gcmd.responses == ["BMCU BMCU_1 calibration cancel requested"]
        assert len(rig.wire.sent(MSG_ABORT_OP)) == 1

    def test_a_calibration_only_the_status_shows_is_cancelled(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        extra = _status_fields(rig)
        _calibrating(rig, extra, 2, 0)
        assert rig.unit._calibration is None
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_CALIBRATE_CANCEL(gcmd)
        assert gcmd.responses == ["BMCU BMCU_1 calibration cancel requested"]
        assert len(rig.wire.sent(MSG_ABORT_OP)) == 1

    def test_a_status_with_no_auto_calibration_is_not_active(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        connection_of(rig).status = {}
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_CALIBRATE_CANCEL(gcmd)
        assert gcmd.responses == ["BMCU BMCU_1 has no active calibration"]

    def test_a_refused_abort_is_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch)
        _start_async(rig)
        rig.wire.refuse[MSG_ABORT_OP] = 4
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_CALIBRATE_CANCEL(gcmd)
        assert gcmd.responses == [
            "BMCU BMCU_1: cancel failed: BMCU BMCU_1: command rejected, error 4"]


class TestCalibrationTables:
    def test_operation_type_names(self) -> None:
        assert bmcu_module.OP_TYPE_NAMES == {
            0: "none", 1: "encoder_test", 2: "channel_autoload", 3: "feed_to_contact",
            4: "feed_distance", 5: "buffer_calibration", 6: "channel_retract"}

    def test_operation_state_names(self) -> None:
        assert bmcu_module.OP_STATE_NAMES == {
            0: "idle", 1: "running", 2: "done", 3: "failed", 4: "aborted"}

    def test_auto_calibration_stage_names(self) -> None:
        assert bmcu_module.AUTO_CAL_STAGE_NAMES == {
            0: "idle", 1: "baseline", 2: "first_move", 3: "first_release", 4: "second_move",
            5: "second_release", 6: "saving"}

    def test_stage_texts_are_bmcu_klipperss(self) -> None:
        assert bmcu_module.CAL_STAGE_TEXT == STAGE_TEXT

    def test_the_procedure(self) -> None:
        assert "\n".join(bmcu_module.CAL_PROCEDURE) == PROCEDURE

    def test_the_precondition(self) -> None:
        assert bmcu_module.CAL_PRECONDITION == NO_FILAMENT_TEXT

    def test_failure_reasons_in_plain_words(self) -> None:
        assert bmcu_module.CAL_REASON_TEXT == {
            "timeout": "no buffer movement within 30 s",
            "aborted": "cancelled",
            "busy": "the BMCU was busy with another operation or motion",
            "calibration_range": "the buffer's travel was too short; press it fully down and "
                                 "pull it fully up",
            "nvm_write": "saving the calibration to the BMCU's flash failed",
            "sensor": "the lane still detects filament, or its buffer sensor voltage is "
                      "outside 0.05-3.25 V; remove the filament, and if a buffer reads 0 % "
                      "check that buffer's sensor and cable",
            "encoder_io": "the motor and magnetic encoder test failed"}

    def test_every_reason_text_is_a_firmware_reason(self) -> None:
        assert set(bmcu_module.CAL_REASON_TEXT) <= set(bmcu_module.OP_REASON.values())


class TestCalibrationRunInit:
    def test_keeps_what_it_is_given_and_starts_unseen(self, monkeypatch: pytest.MonkeyPatch
                                                      ) -> None:
        rig = make_unit(monkeypatch)
        conn = connection_of(rig)
        run = CalibrationRun(conn, 7, 0b0011, 330.0, 430.0)
        assert (run.conn, run.op_id, run.mask, run.timeout, run.deadline) == (
            conn, 7, 0b0011, 330.0, 430.0)
        assert (run.key, run.stage, run.channel, run.seen_active) == (None, None, None, False)
        assert (run.timer, run.stack) == (None, None)


class TestAfcBMCUConsole:
    def test_prints_the_message_verbatim(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._console("one\ntwo")
        assert rig.logger.messages == [("raw", "one\ntwo")]


class TestAfcBMCUChannelLabel:
    def test_a_mapped_channel_is_its_lane(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False, lanes=FOUR_LANES)
        assert [rig.unit._channel_label(channel) for channel in range(4)] == [
            "B1", "B2", "B3", "B4"]

    def test_an_unmapped_channel_is_numbered_from_1(self, monkeypatch: pytest.MonkeyPatch
                                                    ) -> None:
        rig = make_unit(monkeypatch, connected=False, lanes=(("B1", 1),))
        assert rig.unit._channel_label(2) == "channel 3"


class TestAfcBMCUMaskLabels:
    def test_names_the_lanes_of_the_set_bits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False, lanes=FOUR_LANES)
        assert rig.unit._mask_labels(0b1010) == "B2, B4"
        assert rig.unit._mask_labels(0b0001) == "B1"
        assert rig.unit._mask_labels(0b1111) == "B1, B2, B3, B4"


class TestAfcBMCUCalibrationStartText:
    def test_the_start_line_then_the_procedure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False, lanes=FOUR_LANES)
        assert rig.unit._calibration_start_text(0b0101) == (
            "BMCU_1 automatic calibration started for B1, B3\n" + PROCEDURE)


class TestAfcBMCUCalibrationStageText:
    @pytest.mark.parametrize("stage", range(7))
    def test_every_stage_has_its_text(self, stage: int) -> None:
        assert afcBMCU._calibration_stage_text(stage) == STAGE_TEXT[stage]


class TestAfcBMCUCalibrationStepText:
    def test_a_lane_step_names_the_lane(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False, lanes=FOUR_LANES)
        assert rig.unit._calibration_step_text(2, 0) == f"BMCU_1 B1: {STAGE_TEXT[2]}"
        assert rig.unit._calibration_step_text(4, 3) == f"BMCU_1 B4: {STAGE_TEXT[4]}"

    def test_a_step_with_no_channel_names_only_the_unit(self, monkeypatch: pytest.MonkeyPatch
                                                        ) -> None:
        rig = make_unit(monkeypatch, connected=False, lanes=FOUR_LANES)
        assert rig.unit._calibration_step_text(1, 0xFF) == f"BMCU_1: {STAGE_TEXT[1]}"
        assert rig.unit._calibration_step_text(6, 4) == f"BMCU_1: {STAGE_TEXT[6]}"


def _run(rig: UnitRig, mask: int = 0b0001) -> CalibrationRun:
    """
    :return CalibrationRun: a calibration record on the rig's link
    """
    return CalibrationRun(connection_of(rig), 21, mask, 210.0, 400.0)


def _auto(stage: int = 2, channel: int = 0, active: bool = True, state: int = OP_STATE_RUNNING,
          reason: str = "none") -> Dict[str, Any]:
    """
    :return dict: a status holding an auto_calibration record
    """
    return {"auto_calibration": {"active": active, "stage": stage, "channel": channel,
                                 "state": state, "reason": reason}}


class TestAfcBMCURelayCalibration:

    def test_the_same_step_is_printed_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, lanes=FOUR_LANES)
        run = _run(rig)
        rig.unit._relay_calibration(run, _auto(2, 1))
        rig.unit._relay_calibration(run, _auto(2, 1))
        assert rig.logger.messages == [("raw", f"BMCU_1 B2: {STAGE_TEXT[2]}")]

    def test_another_channel_at_the_same_stage_is_printed(self, monkeypatch: pytest.MonkeyPatch
                                                          ) -> None:
        rig = make_unit(monkeypatch, lanes=FOUR_LANES)
        run = _run(rig)
        rig.unit._relay_calibration(run, _auto(2, 0))
        rig.unit._relay_calibration(run, _auto(2, 1))
        assert rig.logger.messages == [("raw", f"BMCU_1 B1: {STAGE_TEXT[2]}"),
                                       ("raw", f"BMCU_1 B2: {STAGE_TEXT[2]}")]
        assert run.channel == 1

    def test_another_stage_on_the_same_channel_is_printed(self, monkeypatch: pytest.MonkeyPatch
                                                          ) -> None:
        rig = make_unit(monkeypatch, lanes=FOUR_LANES)
        run = _run(rig)
        rig.unit._relay_calibration(run, _auto(2, 0))
        rig.unit._relay_calibration(run, _auto(3, 0))
        assert rig.logger.messages == [("raw", f"BMCU_1 B1: {STAGE_TEXT[2]}"),
                                       ("raw", f"BMCU_1 B1: {STAGE_TEXT[3]}")]
        assert run.stage == 3

    def test_a_step_with_no_channel_keeps_the_last_channel(self, monkeypatch: pytest.MonkeyPatch
                                                           ) -> None:
        rig = make_unit(monkeypatch, lanes=FOUR_LANES)
        run = _run(rig)
        rig.unit._relay_calibration(run, _auto(5, 3))
        rig.unit._relay_calibration(run, _auto(6, 0xFF))
        assert rig.logger.messages == [("raw", f"BMCU_1 B4: {STAGE_TEXT[5]}"),
                                       ("raw", f"BMCU_1: {STAGE_TEXT[6]}")]
        assert (run.stage, run.channel) == (6, 3)

    def test_an_inactive_calibration_prints_and_remembers_nothing(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, lanes=FOUR_LANES)
        run = _run(rig)
        rig.unit._relay_calibration(run, _auto(2, 0, active=False))
        assert rig.logger.messages == []
        assert (run.key, run.stage, run.channel, run.seen_active) == (None, None, None, False)

    def test_an_active_record_with_no_stage_or_channel_is_the_first_step(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, lanes=FOUR_LANES)
        run = _run(rig)
        rig.unit._relay_calibration(run, {"auto_calibration": {"active": True}})
        assert rig.logger.messages == [("raw", f"BMCU_1: {STAGE_TEXT[0]}")]
        assert run.key == (0, 0xFF)


class TestAfcBMCUCalibrationStoppedText:

    def test_a_stage_without_a_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        run = _run(rig)
        run.stage = 1
        assert rig.unit._calibration_stopped_text(run, "sensor").startswith(
            "BMCU_1 buffer calibration stopped at stage 1 (Release all buffers - reading "
            "neutral position): sensor - ")

    def test_a_channel_without_a_stage(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, lanes=FOUR_LANES)
        run = _run(rig)
        run.channel = 2
        assert rig.unit._calibration_stopped_text(run, "aborted") == (
            "BMCU_1 buffer calibration stopped on B3: aborted - cancelled")

    def test_a_channel_and_a_stage(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, lanes=FOUR_LANES)
        run = _run(rig)
        run.channel = 0
        run.stage = 4
        assert rig.unit._calibration_stopped_text(run, "timeout") == (
            "BMCU_1 buffer calibration stopped on B1 at stage 4 (RED light: pull the lit "
            "buffer fully UP to the upper end, then release it): timeout - no buffer "
            "movement within 30 s")

    @pytest.mark.parametrize("reason,text", [
        ("timeout", "no buffer movement within 30 s"),
        ("aborted", "cancelled"),
        ("busy", "the BMCU was busy with another operation or motion"),
        ("calibration_range", "the buffer's travel was too short; press it fully down and "
                              "pull it fully up"),
        ("nvm_write", "saving the calibration to the BMCU's flash failed"),
        ("sensor", "the lane still detects filament, or its buffer sensor voltage is outside "
                   "0.05-3.25 V; remove the filament, and if a buffer reads 0 % check that "
                   "buffer's sensor and cable"),
        ("encoder_io", "the motor and magnetic encoder test failed")])
    def test_every_reason_is_in_plain_words(self, monkeypatch: pytest.MonkeyPatch, reason: str,
                                            text: str) -> None:
        rig = make_unit(monkeypatch)
        assert rig.unit._calibration_stopped_text(_run(rig), reason) == (
            f"BMCU_1 buffer calibration stopped: {reason} - {text}")

    def test_a_reason_with_no_words_is_its_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        assert rig.unit._calibration_stopped_text(_run(rig), "77") == (
            "BMCU_1 buffer calibration stopped: 77")


class TestAfcBMCUCalibrationResult:
    def test_the_op_result_of_the_calibration(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        run = _run(rig)
        run.conn.last_op = {"op_id": 21, "ok": True, "reason": "target"}
        assert rig.unit._calibration_result(run) == {"op_id": 21, "ok": True,
                                                     "reason": "target"}
        assert rig.wire.received == []

    def test_another_operations_result_is_not_ours(self, monkeypatch: pytest.MonkeyPatch
                                                   ) -> None:
        rig = make_unit(monkeypatch)
        run = _run(rig)
        run.conn.last_op = {"op_id": 20, "ok": True, "reason": "target"}
        run.conn.status = _auto()
        run.seen_active = True
        assert rig.unit._calibration_result(run) is None

    def test_still_running_has_no_result(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        run = _run(rig)
        run.conn.status = _auto()
        run.seen_active = True
        assert rig.unit._calibration_result(run) is None
        assert rig.wire.received == []

    def test_not_yet_seen_running_has_no_result(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        run = _run(rig)
        run.conn.status = _auto(active=False, state=OP_STATE_IDLE)
        assert rig.unit._calibration_result(run) is None
        assert rig.wire.received == []

    def test_leaving_running_asks_the_bmcu_for_the_result(self, monkeypatch: pytest.MonkeyPatch
                                                          ) -> None:
        rig = _cal_rig(monkeypatch)
        _hang(rig)
        op_id = connection_of(rig).start_auto_calibration(1)
        rig.wire.finish_op(OP_STATE_FAILED, TIMEOUT)
        run = CalibrationRun(connection_of(rig), op_id, 1, 210.0, 400.0)
        run.conn.status = _auto(active=False, state=OP_STATE_DONE)
        run.seen_active = True
        result = rig.unit._calibration_result(run)
        assert result is not None
        assert (result["op_id"], result["ok"], result["reason"]) == (op_id, False, "timeout")

    def test_an_unanswered_query_falls_back_to_the_status_done(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch)
        run = _run(rig)
        run.conn.status = _auto(active=False, state=OP_STATE_DONE, reason="target")
        run.seen_active = True
        assert rig.unit._calibration_result(run) == {"ok": True, "reason": "target"}
        assert len(rig.wire.sent(bmcu_module.MSG_GET_OP_RESULT)) == 1


class TestAfcBMCUCalibrationTick:
    def test_no_calibration_stops_the_timer(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        assert rig.unit._calibration_tick(5.0) == rig.reactor.NEVER
        assert rig.logger.messages == []

    def test_a_dropped_link_is_printed_and_cleaned_up(self, monkeypatch: pytest.MonkeyPatch
                                                      ) -> None:
        rig = _cal_rig(monkeypatch)
        _start_async(rig)
        connection_of(rig).disconnect()
        rig.logger.messages.clear()
        assert _tick(rig) == rig.reactor.NEVER
        assert rig.logger.messages == [
            ("raw", "BMCU BMCU_1: link dropped during the buffer calibration")]
        assert rig.unit._calibration is None
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True
        assert _watch_timers(rig) == []

    def test_a_running_calibration_asks_for_the_next_tick(self, monkeypatch: pytest.MonkeyPatch
                                                          ) -> None:
        rig = _cal_rig(monkeypatch)
        _start_async(rig)
        assert rig.unit._calibration_tick(250.0) == 250.5
        assert rig.unit._calibration is not None
        assert rig.wire.sent(MSG_ABORT_OP) == []

    def test_the_end_of_the_wait_aborts_and_says_so(self, monkeypatch: pytest.MonkeyPatch
                                                    ) -> None:
        rig = _cal_rig(monkeypatch)
        _start_async(rig)
        run = rig.unit._calibration
        assert run is not None
        assert rig.unit._calibration_tick(run.deadline - 0.1) == run.deadline - 0.1 + 0.5
        assert rig.unit._calibration_tick(run.deadline) == rig.reactor.NEVER
        assert rig.logger.messages == [("raw", "BMCU_1 buffer calibration did not finish in "
                                               "570 s")]
        assert len(rig.wire.sent(MSG_ABORT_OP)) == 1
        assert rig.unit._calibration is None
        assert rig.unit._operation_active is False

    def test_a_refused_abort_at_the_end_of_the_wait_still_ends_it(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch, lanes=(("lane1", 1),))
        _start_async(rig)
        run = rig.unit._calibration
        assert run is not None
        rig.wire.refuse[MSG_ABORT_OP] = 4
        assert rig.unit._calibration_tick(run.deadline) == rig.reactor.NEVER
        assert rig.logger.messages == [("raw", "BMCU_1 buffer calibration did not finish in "
                                               "210 s")]
        assert rig.unit._calibration is None

    def test_a_status_that_left_running_ends_with_the_queried_result(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch, lanes=FOUR_LANES)
        _, extra = _start_async(rig, LANE="B2")
        _calibrating(rig, extra, 4, 1)
        _tick(rig)
        # The OP_RESULT frame is lost; the status says it is over and the BMCU is asked.
        rig.wire.finish_op(OP_STATE_FAILED, TIMEOUT)
        extra.update({"auto": [0, 0, 0x02, 0, OP_STATE_FAILED, TIMEOUT]})
        push_status(rig)
        assert _tick(rig) == rig.reactor.NEVER
        assert rig.logger.messages[-1] == (
            "raw", "BMCU_1 buffer calibration stopped on B2 at stage 4 (RED light: pull the "
                   "lit buffer fully UP to the upper end, then release it): timeout - no "
                   "buffer movement within 30 s")

    def test_a_status_that_left_running_and_no_answer_uses_the_status(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch, lanes=FOUR_LANES)
        _, extra = _start_async(rig, LANE="B2")
        _calibrating(rig, extra, 6, 0xFF)
        _tick(rig)
        extra.update({"auto": [0, 100, 0x02, 0x02, OP_STATE_DONE, 0]})
        push_status(rig)
        assert _tick(rig) == rig.reactor.NEVER
        assert rig.logger.messages[-1] == ("raw", "BMCU_1 buffer calibration finished for B2")

    def test_the_result_arrives_before_the_first_status_shows_it_running(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch, lanes=FOUR_LANES)
        _, extra = _start_async(rig, LANE="B1")
        _calibration_finished(rig, extra, OP_STATE_FAILED, 7)
        _tick(rig)
        assert rig.logger.messages == [
            ("raw", "BMCU_1 buffer calibration stopped: busy - the BMCU was busy with "
                    "another operation or motion")]


class TestAfcBMCUEndCalibration:
    def test_releases_everything_and_prints(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch)
        _start_async(rig)
        run = rig.unit._calibration
        assert run is not None
        timer = run.timer
        rig.wire.received.clear()
        rig.unit._end_calibration(run, "done")
        assert rig.logger.messages == [("raw", "done")]
        assert rig.unit._calibration is None
        assert run.timer is None
        assert run.stack is None
        assert rig.reactor.unregistered_timers == [timer]
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True
        assert rig.wire.received == []

    def test_a_refresh_is_asked_for_after_the_pause_is_released(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch)
        _start_async(rig)
        run = rig.unit._calibration
        assert run is not None
        rig.wire.received.clear()
        rig.unit._end_calibration(run, "done", True)
        assert [item[0] for item in rig.wire.received] == [MSG_GET_STATUS]
        assert rig.unit._prev_states_stale is False

    def test_a_failing_refresh_is_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch)
        _start_async(rig)
        run = rig.unit._calibration
        assert run is not None
        rig.wire.silent.append(MSG_GET_STATUS)
        rig.unit._end_calibration(run, "done", True)
        assert rig.logger.messages == [("raw", "done")]
        assert rig.unit._prev_states_stale is True

    def test_a_record_with_no_timer_or_pause_ends_quietly(self, monkeypatch: pytest.MonkeyPatch
                                                          ) -> None:
        rig = _cal_rig(monkeypatch)
        run = _run(rig)
        rig.unit._calibration = run
        rig.unit._end_calibration(run, "done")
        assert rig.unit._calibration is None
        assert rig.reactor.unregistered_timers == []
        assert rig.logger.messages == [("raw", "done")]
        assert rig.unit._prev_states_stale is False

    def test_a_timer_that_will_not_unregister_is_ignored(self, monkeypatch: pytest.MonkeyPatch
                                                         ) -> None:
        rig = _cal_rig(monkeypatch)
        run = _run(rig)
        run.timer = object()
        rig.unit._calibration = run

        def unregister(timer: Any) -> None:
            raise RuntimeError("gone")
        rig.reactor.unregister_timer = unregister  # type: ignore[method-assign]
        rig.unit._end_calibration(run, "done")
        assert run.timer is None
        assert rig.logger.messages == [("raw", "done")]


class TestAfcBMCUPrepareCalibration:
    def test_a_clean_unit_sends_the_pre_steps_in_order(self, monkeypatch: pytest.MonkeyPatch
                                                       ) -> None:
        rig = _cal_rig(monkeypatch)
        assert rig.unit._prepare_calibration(connection_of(rig), 0b1111, False) == (0b1111, None)
        assert [item[0] for item in rig.wire.received] == [
            MSG_GET_STATUS, MSG_STOP_ALL, MSG_GET_STATUS, MSG_RUNTIME_SYNC]
        assert rig.reactor.pauses == [pytest.approx(100.15)]
        assert [item[3] for item in rig.wire.sent(MSG_RUNTIME_SYNC)] == [
            connection_of(rig).runtime_payload]
        assert rig.logger.messages == []

    def test_a_calibration_of_ours_is_busy_and_nothing_is_sent(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch)
        rig.unit._calibration = _run(rig)
        assert rig.unit._prepare_calibration(connection_of(rig), 0b1111, False) == (0, BUSY)
        assert rig.wire.received == []

    def test_a_calibration_the_firmware_reports_is_busy_and_not_stopped(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch)
        _status_fields(rig).update({"auto": [3, 0, 0x0F, 0, OP_STATE_RUNNING, 0]})
        assert rig.unit._prepare_calibration(connection_of(rig), 0b1111, False) == (0, BUSY)
        assert [item[0] for item in rig.wire.received] == [MSG_GET_STATUS]
        assert rig.reactor.pauses == []

    def test_all_lanes_with_no_connected_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch)
        _status_fields(rig).update({"connected_mask": 0b0000})
        assert rig.unit._prepare_calibration(connection_of(rig), 0b1111, False) == (
            0, "BMCU BMCU_1 has no connected BMCU channels")
        assert rig.wire.sent(MSG_STOP_ALL) == []
        assert rig.wire.sent(MSG_RUNTIME_SYNC) == []

    def test_one_lane_whose_channel_is_disconnected(self, monkeypatch: pytest.MonkeyPatch
                                                    ) -> None:
        rig = _cal_rig(monkeypatch)
        _status_fields(rig).update({"connected_mask": 0b1011})
        assert rig.unit._prepare_calibration(connection_of(rig), 0b0100, True) == (
            0, "BMCU BMCU_1 channel 3 is disconnected")
        assert rig.wire.sent(MSG_STOP_ALL) == []
        assert rig.wire.sent(MSG_RUNTIME_SYNC) == []

    def test_an_uncertain_route_with_no_filament_is_marked_unloaded(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch, lanes=FOUR_LANES)
        rig.wire.route = [ROUTE_EMPTY, ROUTE_UNCERTAIN, ROUTE_EMPTY, ROUTE_UNCERTAIN]
        assert rig.unit._prepare_calibration(connection_of(rig), 0b1111, False) == (0b1111, None)
        assert [item[3] for item in rig.wire.sent(MSG_MARK_UNLOADED)] == [b"\x01", b"\x03"]
        assert rig.wire.route == [ROUTE_EMPTY] * 4
        assert [item[0] for item in rig.wire.received].count(MSG_GET_STATUS) == 3
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: B2 was UNCERTAIN with no filament detected, marked "
                     "unloaded before the calibration"),
            ("info", "BMCU BMCU_1: B4 was UNCERTAIN with no filament detected, marked "
                     "unloaded before the calibration")]

    def test_an_uncertain_route_with_filament_is_left_and_refused(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch, lanes=FOUR_LANES)
        rig.wire.route = [ROUTE_UNCERTAIN, ROUTE_EMPTY, ROUTE_EMPTY, ROUTE_EMPTY]
        rig.wire.present = [1, 0, 0, 0]
        assert rig.unit._prepare_calibration(connection_of(rig), 0b1111, False) == (
            0, f"remove the filament from B1: {NO_FILAMENT_TEXT}")
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []
        assert rig.wire.route[0] == ROUTE_UNCERTAIN

    def test_a_print_refuses_and_nothing_is_stopped(self, monkeypatch: pytest.MonkeyPatch
                                                    ) -> None:
        rig = _cal_rig(monkeypatch, lanes=FOUR_LANES)
        rig.afc.function.in_print.return_value = True
        rig.wire.route = [ROUTE_UNCERTAIN, ROUTE_EMPTY, ROUTE_EMPTY, ROUTE_EMPTY]
        assert rig.unit._prepare_calibration(connection_of(rig), 0b1111, False) == (
            0, "BMCU BMCU_1: a buffer calibration stops every channel and cannot run "
               "during a print")
        assert [item[0] for item in rig.wire.received] == [MSG_GET_STATUS]
        assert rig.reactor.pauses == []
        assert rig.logger.messages == []

    def test_an_uncertain_route_is_not_cleared_when_another_lane_refuses(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch, lanes=FOUR_LANES)
        rig.wire.route = [ROUTE_UNCERTAIN, ROUTE_EMPTY, ROUTE_EMPTY, ROUTE_EMPTY]
        rig.wire.present = [0, 1, 0, 0]
        assert rig.unit._prepare_calibration(connection_of(rig), 0b1111, False) == (
            0, f"remove the filament from B2: {NO_FILAMENT_TEXT}")
        assert [item[0] for item in rig.wire.received] == [MSG_GET_STATUS]
        assert rig.wire.route[0] == ROUTE_UNCERTAIN

    def test_filament_that_shows_after_the_stop_refuses(self, monkeypatch: pytest.MonkeyPatch
                                                        ) -> None:
        rig = _cal_rig(monkeypatch, lanes=FOUR_LANES)
        conn = connection_of(rig)
        stop_all = conn.stop_all

        def stop_then_insert() -> None:
            stop_all()
            rig.wire.present = [0, 0, 1, 0]
        monkeypatch.setattr(conn, "stop_all", stop_then_insert)
        assert rig.unit._prepare_calibration(conn, 0b1111, False) == (
            0, f"remove the filament from B3: {NO_FILAMENT_TEXT}")
        assert rig.wire.sent(MSG_RUNTIME_SYNC) == []

    def test_a_channel_that_is_not_selected_is_not_cleared(self, monkeypatch: pytest.MonkeyPatch
                                                           ) -> None:
        rig = _cal_rig(monkeypatch, lanes=FOUR_LANES)
        rig.wire.route = [ROUTE_EMPTY, ROUTE_UNCERTAIN, ROUTE_EMPTY, ROUTE_EMPTY]
        assert rig.unit._prepare_calibration(connection_of(rig), 0b0001, True) == (0b0001, None)
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []
        assert rig.wire.route[1] == ROUTE_UNCERTAIN

    def test_a_loaded_route_without_filament_is_refused(self, monkeypatch: pytest.MonkeyPatch
                                                        ) -> None:
        rig = _cal_rig(monkeypatch, lanes=FOUR_LANES)
        rig.wire.route = [ROUTE_EMPTY, ROUTE_EMPTY, ROUTE_LOADED, ROUTE_EMPTY]
        assert rig.unit._prepare_calibration(connection_of(rig), 0b1111, False) == (
            0, f"remove the filament from B3: {NO_FILAMENT_TEXT}")
        assert rig.wire.sent(MSG_STOP_ALL) == []
        assert rig.wire.sent(MSG_RUNTIME_SYNC) == []

    def test_filament_on_an_empty_route_is_refused(self, monkeypatch: pytest.MonkeyPatch
                                                   ) -> None:
        rig = _cal_rig(monkeypatch, lanes=FOUR_LANES)
        rig.wire.present = [0, 1, 0, 0]
        assert rig.unit._prepare_calibration(connection_of(rig), 0b1111, False) == (
            0, f"remove the filament from B2: {NO_FILAMENT_TEXT}")
        assert rig.wire.sent(MSG_STOP_ALL) == []

    def test_every_lane_with_filament_is_named_on_its_own_line(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch, lanes=FOUR_LANES)
        rig.wire.present = [1, 0, 0, 1]
        rig.wire.route = [ROUTE_EMPTY, ROUTE_EMPTY, ROUTE_LOADED, ROUTE_EMPTY]
        assert rig.unit._prepare_calibration(connection_of(rig), 0b1111, False) == (
            0, f"remove the filament from B1: {NO_FILAMENT_TEXT}\n"
               f"remove the filament from B3: {NO_FILAMENT_TEXT}\n"
               f"remove the filament from B4: {NO_FILAMENT_TEXT}")

    def test_a_channel_with_no_lane_is_numbered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch, lanes=(("B1", 1),))
        rig.wire.present = [0, 0, 1, 0]
        assert rig.unit._prepare_calibration(connection_of(rig), 0b1111, False) == (
            0, f"remove the filament from channel 3: {NO_FILAMENT_TEXT}")

    def test_motion_on_any_channel_refuses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch)
        _status_fields(rig).update({"motion": [MOTION_IDLE, MOTION_IDLE, MOTION_IDLE,
                                               MOTION_PULL_BACK]})
        assert rig.unit._prepare_calibration(connection_of(rig), 0b0001, True) == (
            0, "Stop BMCU motion before calibration")
        assert rig.wire.sent(MSG_RUNTIME_SYNC) == []

    def test_a_refused_stop_all_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch)
        rig.wire.refuse[MSG_STOP_ALL] = 4
        with pytest.raises(BMCUError, match="^BMCU BMCU_1: command rejected, error 4$"):
            rig.unit._prepare_calibration(connection_of(rig), 0b1111, False)
        assert rig.wire.sent(MSG_RUNTIME_SYNC) == []

    def test_a_refused_runtime_sync_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch)
        rig.wire.refuse[MSG_RUNTIME_SYNC] = 35
        with pytest.raises(BMCUError, match="^BMCU BMCU_1: command rejected, error 35$"):
            rig.unit._prepare_calibration(connection_of(rig), 0b1111, False)


class TestAfcBMCUBeginCalibration:
    def test_a_refusal_is_returned_and_nothing_is_started(self, monkeypatch: pytest.MonkeyPatch
                                                          ) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.present = [1, 0, 0, 0]
        assert rig.unit._begin_calibration(connection_of(rig), 0b1111, False) == (
            f"remove the filament from lane1: {NO_FILAMENT_TEXT}")
        assert rig.wire.sent(MSG_CAL_AUTO_START) == []

    def test_starts_the_mask_the_pre_steps_return(self, monkeypatch: pytest.MonkeyPatch
                                                  ) -> None:
        rig = _cal_rig(monkeypatch)
        _status_fields(rig).update({"connected_mask": 0b0110})
        _hang(rig)
        run = rig.unit._begin_calibration(connection_of(rig), 0b1111, False)
        assert isinstance(run, CalibrationRun)
        assert run.mask == 0b0110
        assert [item[3] for item in rig.wire.sent(MSG_CAL_AUTO_START)] == [b"\x06"]
        assert run.op_id == rig.wire.sent(MSG_CAL_AUTO_START)[0][2]
        assert run.conn is connection_of(rig)
        assert (run.key, run.stage, run.channel, run.seen_active) == (None, None, None, False)

    @pytest.mark.parametrize("mask,timeout", [(0b0001, 210.0), (0b0101, 330.0),
                                              (0b0111, 450.0), (0b1111, 570.0)])
    def test_the_timeout_is_sized_from_the_channel_count(
            self, monkeypatch: pytest.MonkeyPatch, mask: int, timeout: float) -> None:
        rig = _cal_rig(monkeypatch)
        _hang(rig)
        run = rig.unit._begin_calibration(connection_of(rig), mask, mask == 0b0001)
        assert isinstance(run, CalibrationRun)
        # Stages: one baseline, four per channel and the save, each up to 30 s, plus 30 s.
        assert run.timeout == (1 + 4 * bin(mask).count("1") + 1) * 30.0 + 30.0 == timeout
        assert run.deadline == pytest.approx(rig.reactor.monotonic() + timeout)

    def test_a_refused_start_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _cal_rig(monkeypatch)
        rig.wire.refuse[MSG_CAL_AUTO_START] = 4
        with pytest.raises(BMCUError, match="^BMCU BMCU_1: command rejected, error 4$"):
            rig.unit._begin_calibration(connection_of(rig), 0b1111, False)


class TestAfcBMCUCmdAFCBMCUStop:
    def test_disconnected_unit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_STOP(gcmd)
        assert gcmd.responses == ["BMCU BMCU_1 not connected"]

    def test_stops_and_clears_the_errors_by_default(self, monkeypatch: pytest.MonkeyPatch
                                                    ) -> None:
        rig = make_unit(monkeypatch)
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_STOP(gcmd)
        assert [item[0] for item in rig.wire.received] == [MSG_STOP_ALL, MSG_RESET_ERROR]
        assert gcmd.responses == ["BMCU BMCU_1: stopped, errors cleared"]

    def test_reset_zero_only_stops(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        gcmd = FakeGcmd(RESET=0)
        rig.unit.cmd_AFC_BMCU_STOP(gcmd)
        assert [item[0] for item in rig.wire.received] == [MSG_STOP_ALL]
        assert gcmd.responses == ["BMCU BMCU_1: stopped"]

    def test_a_refused_stop_skips_the_reset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.refuse[MSG_STOP_ALL] = 2
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_STOP(gcmd)
        assert gcmd.responses == [
            "BMCU BMCU_1: stop failed: BMCU BMCU_1: command rejected, error 2"]
        assert rig.wire.sent(MSG_RESET_ERROR) == []

    def test_a_refused_reset_is_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.refuse[MSG_RESET_ERROR] = 6
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_STOP(gcmd)
        assert len(rig.wire.sent(MSG_STOP_ALL)) == 1
        assert gcmd.responses == [
            "BMCU BMCU_1: stop failed: BMCU BMCU_1: command rejected, error 6"]


# Helpers

class _LoadMacro:
    """gcode_macro _FILAMENT_FEED_VARIABLE stand-in."""

    def __init__(self, variables: Dict[str, Any]) -> None:
        self.variables = variables
        self.event_times: List[float] = []

    def get_status(self, eventtime: float) -> Dict[str, Any]:
        self.event_times.append(eventtime)
        return self.variables


class _LoadFeeder:
    """filament_feed <module> stand-in: one state per head."""

    def __init__(self, states: Dict[str, Any]) -> None:
        self.states = states
        self.event_times: List[float] = []

    def get_status(self, eventtime: float) -> Dict[str, Any]:
        self.event_times.append(eventtime)
        return self.states


def _feed_payload(rig: UnitRig, msg_type: int) -> Any:
    """
    :return tuple: (channel, millimeters, contact pct, timeout ms) of the last feed frame
    """
    return struct.unpack("<BfBI", rig.wire.sent(msg_type)[-1][3])


# Predicates

class TestAfcBMCUHasToolheadSensor:
    @pytest.mark.parametrize("tool_start", ["pin", "buffer"])
    def test_a_real_tool_start_is_a_sensor(self, monkeypatch: pytest.MonkeyPatch,
                                           tool_start: str) -> None:
        rig = make_unit(monkeypatch, tool_start=tool_start)
        assert rig.unit._has_toolhead_sensor(rig.lane("lane1")) is True


def _arm_load(rig: Any, lane: FakeLane) -> None:
    """Toolhead sensor clear before the feed, triggered once the feed has run a little."""
    lane.sensor_readings = [False, False, True, True]


class TestAfcBMCUIsU1Head:

    def test_an_empty_sensor_name_still_makes_a_u1_head(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.extruder.filament_sensor_name = ""
        assert rig.unit._is_u1_head(rig.extruder) is True


class TestAfcBMCUIsSoft:
    @pytest.mark.parametrize("material", ["TPU", "tpu", "TPU95A", "Tpu-85", "TPE", "tpe",
                                          "FLEX", "flex"])
    def test_soft_materials(self, monkeypatch: pytest.MonkeyPatch, material: str) -> None:
        rig = make_unit(monkeypatch)
        assert rig.unit._is_soft(material) is True


class TestAfcBMCUCoilSignal:
    @staticmethod
    def _probe(rig: UnitRig, sensor: Any) -> None:
        rig.extruder.toolhead_extruder.binding_probe = types.SimpleNamespace(sensor=sensor)

    def test_no_binding_probe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        assert rig.unit._coil_signal(rig.extruder) is None
        assert rig.logger.messages == []

    def test_a_sensor_without_get_coil_freq(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        self._probe(rig, types.SimpleNamespace(other=1))
        assert rig.unit._coil_signal(rig.extruder) is None
        assert rig.logger.messages == []

    def test_a_failing_read_is_logged_and_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)

        def broken() -> float:
            raise RuntimeError("coil offline")
        self._probe(rig, types.SimpleNamespace(get_coil_freq=broken))
        assert rig.unit._coil_signal(rig.extruder) is None
        assert rig.logger.messages == [("debug", "BMCU BMCU_1: U1 coil read failed: coil offline")]

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    def test_a_non_finite_value_is_none(self, monkeypatch: pytest.MonkeyPatch,
                                        value: float) -> None:
        rig = make_unit(monkeypatch)
        self._probe(rig, types.SimpleNamespace(get_coil_freq=lambda: value))
        assert rig.unit._coil_signal(rig.extruder) is None
        assert rig.logger.messages == []


class TestAfcBMCUFeederState:
    def test_returns_the_heads_entry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        entry = {"disable_auto": True, "channel_state": "inited"}
        feeder = _LoadFeeder({"extruder0": {"disable_auto": False}, "extruder2": entry})
        rig.printer._objects["filament_feed right"] = feeder
        assert rig.unit._feeder_state("right", 2) == entry
        assert feeder.event_times == [100.0]

    def test_no_feeder_object(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        assert rig.unit._feeder_state("left", 0) is None


class TestAfcBMCUFeederTarget:
    @staticmethod
    def _macro(rig: UnitRig, modules: Any, channels: Any) -> _LoadMacro:
        macro = _LoadMacro({"module_sequence": modules, "channel_sequence": channels})
        rig.printer._objects["gcode_macro _FILAMENT_FEED_VARIABLE"] = macro
        return macro

    def test_head_from_the_extruder_index(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.extruder.toolhead_extruder.extruder_index = 1
        macro = self._macro(rig, ["left", "right"], [2, 3])
        assert rig.unit._feeder_target(rig.extruder) == ("right", 3, 1)
        assert macro.event_times == [100.0]

    def test_a_missing_toolhead_extruder_falls_back_to_the_name(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.extruder.toolhead_extruder = None
        rig.extruder.th_extruder_name = "extruder1"
        self._macro(rig, ["left", "right"], [5, 6])
        assert rig.unit._feeder_target(rig.extruder) == ("right", 6, 1)

    def test_head_beyond_the_sequences(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.extruder.toolhead_extruder.extruder_index = 2
        self._macro(rig, ["left", "right"], [1, 2])
        with pytest.raises(BMCUError) as info:
            rig.unit._feeder_target(rig.extruder)
        assert str(info.value) == (
            "BMCU BMCU_1: no U1 feeder entry for head 2 in _FILAMENT_FEED_VARIABLE")

    def test_missing_sequences(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.printer._objects["gcode_macro _FILAMENT_FEED_VARIABLE"] = _LoadMacro({})
        with pytest.raises(BMCUError) as info:
            rig.unit._feeder_target(rig.extruder)
        assert str(info.value) == (
            "BMCU BMCU_1: no U1 feeder entry for head 0 in _FILAMENT_FEED_VARIABLE")


# Feed helpers

def _open_gate(rig: UnitRig) -> None:
    """
    Make the connection's last status report motor PWM on every channel.

    :param rig: the unit rig
    """
    rig.wire.pwm = [50] * 4
    connection_of(rig).refresh()


def _finish_feed_at(rig: UnitRig, when: float, state: int = OP_STATE_DONE, reason: int = 1,
                    measured: float = 0.0) -> None:
    """
    Let the running operation end once the reactor clock reaches `when`.

    :param rig: the unit rig
    :param when: reactor time
    :param state: final operation state
    :param reason: firmware reason code
    :param measured: distance moved
    """
    fired: List[bool] = []

    def hook(now: float) -> None:
        if (now >= when
            and not fired):
            fired.append(True)
            frame = rig.wire.finish_op(state, reason, measured)
            rig.module.port.unsolicited.append(frame)  # type: ignore[union-attr]
    rig.reactor.on_pause = hook


def _get_status_fails(rig: UnitRig, allow: int = 0) -> List[int]:
    """
    Make GET_STATUS writes raise BMCUError after the first `allow` of them; other frames
    go through.

    :param rig: the unit rig
    :param allow: GET_STATUS writes that still go through first
    :return list: one entry per refused GET_STATUS
    """
    conn = connection_of(rig)
    original = conn.send
    refused: List[int] = []
    passed: List[int] = []

    def send(msg_type: int, payload: bytes = b"", cmd_id: Optional[int] = None) -> int:
        if msg_type == MSG_GET_STATUS:
            if len(passed) < allow:
                passed.append(1)
                return original(msg_type, payload, cmd_id)
            refused.append(1)
            raise BMCUError("write failed")
        return original(msg_type, payload, cmd_id)
    conn.send = send  # type: ignore[method-assign]
    return refused


def _gate_text(motion: str) -> str:
    """
    :return str: the closed-gate message of channel 1 with no buffer blocking it
    """
    return (f"BMCU {UNIT}: the motion gate is closed, channel 1 stayed at motor PWM 0 during "
            f"the {motion}; it opens once every buffer stays still for 2s")


class TestAfcBMCUFeedDistance:
    def test_sends_a_feed_distance_and_returns_the_result(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.op_script.append({"state": OP_STATE_DONE, "reason": 1, "measured_mm": 99.5})
        result = rig.unit._feed_distance(connection_of(rig), 2, 321.5)
        assert len(rig.wire.sent(MSG_FEED_DISTANCE)) == 1
        assert rig.wire.sent(MSG_FEED_TO_CONTACT) == []
        assert _feed_payload(rig, MSG_FEED_DISTANCE) == (2, 321.5, 82, 100000)
        assert (result["ok"], result["reason"], result["measured_mm"]) == (True, "target", 99.5)
        assert result["interrupted"] is False
        assert rig.logger.messages == []

    def test_a_given_contact_pct_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"load_contact_pct": 77})
        rig.wire.op_script.append({})
        rig.unit._feed_distance(connection_of(rig), 0, 100.0, None, 98)
        assert _feed_payload(rig, MSG_FEED_DISTANCE)[2] == 98

    def test_the_interrupt_aborts_the_feed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.op_script.append({"hang": True})
        calls: List[int] = []

        def interrupt() -> bool:
            calls.append(1)
            return True
        result = rig.unit._feed_distance(connection_of(rig), 0, 100.0, interrupt)
        assert len(calls) == 1
        assert len(rig.wire.sent(MSG_ABORT_OP)) == 1
        assert result["interrupted"] is True
        assert result["reason"] == "aborted"


class TestAfcBMCUFeedToContact:
    def test_sends_a_feed_to_contact_and_returns_the_result(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.op_script.append({"state": OP_STATE_DONE, "reason": 10, "measured_mm": 410.0})
        result = rig.unit._feed_to_contact(connection_of(rig), 3, 650.5)
        assert len(rig.wire.sent(MSG_FEED_TO_CONTACT)) == 1
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert _feed_payload(rig, MSG_FEED_TO_CONTACT) == (3, 650.5, 82, 100000)
        assert (result["ok"], result["reason"], result["measured_mm"]) == (True, "contact",
                                                                           410.0)
        assert rig.logger.messages == []

    def test_the_interrupt_aborts_the_feed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.op_script.append({"hang": True})
        result = rig.unit._feed_to_contact(connection_of(rig), 0, 100.0, lambda: True)
        assert len(rig.wire.sent(MSG_ABORT_OP)) == 1
        assert result["interrupted"] is True


class TestAfcBMCUWaitFeed:
    @staticmethod
    def _start(rig: UnitRig, hang: bool = True) -> int:
        if hang:
            rig.wire.op_script.append({"hang": True})
        return connection_of(rig).start_feed(MSG_FEED_DISTANCE, 0, 100.0, 82, 1000)

    def test_returns_the_result_without_a_log(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.op_script.append({"state": OP_STATE_DONE, "reason": 1, "measured_mm": 80.0})
        op_id = self._start(rig, hang=False)
        result = rig.unit._wait_feed(connection_of(rig), 0, op_id, None)
        assert (result["op_id"], result["ok"], result["measured_mm"]) == (op_id, True, 80.0)
        assert result["interrupted"] is False
        assert rig.logger.messages == []
        assert rig.wire.sent(MSG_ABORT_OP) == []

    def test_no_interrupt_never_aborts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _open_gate(rig)
        op_id = self._start(rig)
        _finish_feed_at(rig, 100.5)
        result = rig.unit._wait_feed(connection_of(rig), 0, op_id, None)
        assert result["interrupted"] is False
        assert rig.wire.sent(MSG_ABORT_OP) == []

    def test_an_interrupt_that_stays_false_does_not_abort(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _open_gate(rig)
        op_id = self._start(rig)
        _finish_feed_at(rig, 100.5)
        calls: List[int] = []

        def interrupt() -> bool:
            calls.append(1)
            return False
        result = rig.unit._wait_feed(connection_of(rig), 0, op_id, interrupt)
        assert len(calls) >= 2
        assert result["interrupted"] is False
        assert rig.wire.sent(MSG_ABORT_OP) == []

    def test_an_interrupt_that_turns_true_aborts_once(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _open_gate(rig)
        op_id = self._start(rig)
        answers = [False, False, True]
        result = rig.unit._wait_feed(connection_of(rig), 0, op_id,
                                     lambda: answers.pop(0) if answers else True)
        assert len(rig.wire.sent(MSG_ABORT_OP)) == 1
        assert result["interrupted"] is True
        assert result["reason"] == "aborted"

    def test_a_timeout_with_the_gate_open_is_reraised_as_it_was(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"feed_timeout": 1.0})
        _open_gate(rig)
        op_id = self._start(rig)
        with pytest.raises(BMCUTimeoutError) as info:
            rig.unit._wait_feed(connection_of(rig), 0, op_id, None)
        assert str(info.value) == f"BMCU {UNIT}: operation {op_id} did not finish in 6s"
        assert rig.logger.messages == []

    def test_a_timeout_behind_a_closed_gate_names_the_gate(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"feed_timeout": 1.0})
        op_id = self._start(rig)
        with pytest.raises(BMCUTimeoutError) as info:
            rig.unit._wait_feed(connection_of(rig), 0, op_id, None)
        assert str(info.value) == (f"BMCU {UNIT}: operation {op_id} did not finish in 6s; "
                                   + _gate_text("feed"))
        assert rig.logger.messages == []
        assert rig.wire.sent(MSG_ABORT_OP) == []

    def test_a_timeout_names_the_buffers_holding_the_gate(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"feed_timeout": 1.0})
        rig.wire.buffer_pct = [80, 50, 50, 50]
        connection_of(rig).refresh()
        op_id = self._start(rig)
        with pytest.raises(BMCUTimeoutError) as info:
            rig.unit._wait_feed(connection_of(rig), 0, op_id, None)
        assert str(info.value) == (
            f"BMCU {UNIT}: operation {op_id} did not finish in 6s; BMCU {UNIT}: the motion "
            "gate is closed, channel 1 stayed at motor PWM 0 during the feed; it opens once "
            "the buffer of channel 1 (80%) sits within 5-65% and stays still for 2s")

    def test_a_failed_feed_behind_a_closed_gate_logs_the_gate(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        op_id = self._start(rig)
        _finish_feed_at(rig, 103.0, OP_STATE_FAILED, 5, 12.0)
        result = rig.unit._wait_feed(connection_of(rig), 0, op_id, None)
        assert result["ok"] is False
        assert result["reason"] == "buffer_limit"
        assert rig.logger.messages == [("warning", _gate_text("feed"))]

    def test_a_failed_feed_with_the_gate_open_logs_nothing(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _open_gate(rig)
        op_id = self._start(rig)
        _finish_feed_at(rig, 103.0, OP_STATE_FAILED, 5, 12.0)
        result = rig.unit._wait_feed(connection_of(rig), 0, op_id, None)
        assert result["ok"] is False
        assert rig.logger.messages == []

    def test_a_failed_feed_before_the_gate_is_judged_logs_nothing(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.op_script.append({"state": OP_STATE_FAILED, "reason": 11})
        op_id = self._start(rig, hang=False)
        result = rig.unit._wait_feed(connection_of(rig), 0, op_id, None)
        assert result["ok"] is False
        assert rig.logger.messages == []

    def test_a_good_feed_behind_a_closed_gate_logs_nothing(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        op_id = self._start(rig)
        _finish_feed_at(rig, 103.0, OP_STATE_DONE, 1, 100.0)
        result = rig.unit._wait_feed(connection_of(rig), 0, op_id, None)
        assert result["ok"] is True
        assert rig.logger.messages == []


def _pulling(rig: UnitRig, channel: int = 0, meters: float = 2.0, pwm: int = 50) -> None:
    """
    Make the connection's last status show a channel mid pull-back with an odometer
    reading, motor PWM and the wire's other channels at rest.

    :param rig: the unit rig
    :param channel: 0-based channel
    :param meters: the channel's odometer
    :param pwm: motor PWM of every channel
    """
    rig.wire.meters[channel] = meters
    rig.wire.motion[channel] = MOTION_PULL_BACK
    rig.wire.pwm = [pwm] * 4
    connection_of(rig).refresh()


DRIVEN_PWM = 600


def _driven(rig: UnitRig) -> None:
    """
    Make every status frame show the motors driven past the pull-back's hold PWM, so a
    slaved pull queues the extruder's move on its first frame.

    :param rig: the unit rig
    """
    rig.wire.pwm = [DRIVEN_PWM] * 4


def _trace_driven(pull: int, step: int = 100, runs: str = "-4.00s to +0.00s",
                  buf: int = 50) -> Tuple[str, str]:
    """
    :return tuple: the debug line a slaved pull logs once the BMCU's motor is driven. The
        rig's toolhead is a mock whose times read 1.0, so its move ends now: 100mm at the
        rig's 25mm/s began 4 s before
    """
    return ("debug", f"BMCU BMCU_1: slaved pull of lane1 {pull}: the BMCU's motor is "
                     f"driven, the extruder's {step}mm move runs from {runs} of now, buffer "
                     f"{buf}%")


def _trace_frame(pull: int, at: str, motion: str, pulled: str, buf: int = 50,
                 pwm: int = 0) -> Tuple[str, str]:
    """
    :return tuple: the debug line a slaved pull logs for one status frame
    """
    return ("debug", f"BMCU BMCU_1: slaved pull of lane1 {pull}: +{at}s {motion} buf "
                     f"{buf}% pwm {pwm} pulled {pulled}mm")


def _trace_end(pull: int, pulled: str, buf: int = 50) -> Tuple[str, str]:
    """
    :return tuple: the debug line a slaved pull logs once the BMCU's pull ended
    """
    return ("debug", f"BMCU BMCU_1: slaved pull of lane1 {pull}: the BMCU pulled "
                     f"{pulled}mm, buffer {buf}%")


def _last_motion(rig: UnitRig) -> bytes:
    """
    :return bytes: the payload of the last SET_MOTION frame the wire got
    """
    return rig.wire.sent(MSG_SET_MOTION)[-1][3]


class TestAfcBMCUPullBack:
    def test_ends_when_the_channel_is_idle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 4, "meters": 0.12, "present": None}
        result = rig.unit._pull_back(connection_of(rig), 1, 10.0)
        assert result == {"buffer_pct": 50, "encoder_mm": pytest.approx(120.0),
                          "held_s": 0.0}
        types = [item[0] for item in rig.wire.received]
        assert types[:2] == [MSG_SET_MOTION, MSG_GET_STATUS]
        assert rig.wire.received[0][3] == bytes([1, MOTION_PULL_BACK])
        # the refresh, two polls and the motion gate watch's first status request
        assert types.count(MSG_GET_STATUS) == 5

    def test_no_trace_logs_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 4, "meters": 0.12, "present": None}
        rig.unit._pull_back(connection_of(rig), 1, 10.0)
        assert rig.logger.messages == []

    def test_a_trace_logs_each_fresh_status_frame_once(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 3, "meters": 0.03, "present": None}
        rig.wire.pullback_buffer = [44, 38]
        rig.wire.pwm[1] = 512
        result = rig.unit._pull_back(connection_of(rig), 1, 10.0, trace="my pull")
        assert result["encoder_mm"] == pytest.approx(30.0)
        # Four rounds of the loop, one of them on a frame already logged: three lines.
        assert len(rig.reactor.pauses) == 3
        assert rig.logger.messages == [
            ("debug", "BMCU BMCU_1: my pull: +0.00s pull_back buf 44% pwm 512 pulled 0.0mm"),
            ("debug", "BMCU BMCU_1: my pull: +0.10s pull_back buf 38% pwm 512 pulled 0.0mm"),
            ("debug", "BMCU BMCU_1: my pull: +0.30s idle buf 38% pwm 512 pulled 30.0mm")]

    def test_the_cached_idle_status_is_not_read_as_the_end(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 3, "meters": 0.05, "present": None}
        # Before the command the cache says idle; the wait must still poll until the end.
        assert connection_of(rig).channel_motion(0) == MOTION_IDLE
        rig.unit._pull_back(connection_of(rig), 0, 10.0)
        assert [item[0] for item in rig.wire.received].count(MSG_GET_STATUS) == 3

    def test_a_pinned_buffer_is_a_jam(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = None
        rig.wire.pullback_buffer = [99] * 40
        with pytest.raises(BMCUError, match=r"^BMCU BMCU_1: pull-back jammed, buffer stayed at "
                                            r"99% across \d+ status frames \(motors stopped\)$"):
            rig.unit._pull_back(connection_of(rig), 0, 10.0)
        assert rig.wire.motion[0] == MOTION_IDLE

    def test_an_empty_buffer_is_a_jam_too(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = None
        rig.wire.pullback_buffer = [2] * 40
        with pytest.raises(BMCUError, match="buffer stayed at 2% across"):
            rig.unit._pull_back(connection_of(rig), 0, 10.0)

    def test_a_short_spike_resets_the_count(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 12, "meters": 0.1, "present": None}
        rig.wire.pullback_buffer = [99, 99, 50] * 4
        result = rig.unit._pull_back(connection_of(rig), 0, 10.0)
        assert result["buffer_pct"] == 50

    def test_timeout_stops_the_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = None
        start = rig.reactor.monotonic()
        with pytest.raises(BMCUError, match="^BMCU BMCU_1: pull-back did not finish in 2s$"):
            rig.unit._pull_back(connection_of(rig), 0, 2.0)
        assert rig.reactor.monotonic() >= start + 2.0
        assert rig.wire.motion[0] == MOTION_IDLE

    def test_link_drop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = None
        conn = connection_of(rig)
        rig.reactor.on_pause = lambda now: conn.disconnect()
        with pytest.raises(BMCUError, match="^BMCU BMCU_1: link dropped during the pull-back$"):
            rig.unit._pull_back(conn, 0, 10.0)

    def test_refused_command(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.refuse = {MSG_SET_MOTION: 7}
        with pytest.raises(BMCUError, match="^BMCU BMCU_1: command rejected, error 7$"):
            rig.unit._pull_back(connection_of(rig), 0, 10.0)

    def test_an_interrupt_stops_the_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = None
        interrupt = stop_at(3)
        start = rig.reactor.monotonic()
        with pytest.raises(BMCUStoppedError, match="^BMCU BMCU_1: pull-back stopped$"):
            rig.unit._pull_back(connection_of(rig), 2, 10.0, interrupt)
        assert interrupt.calls == 3
        assert rig.reactor.monotonic() == pytest.approx(start + 0.2)
        assert rig.wire.motion[2] == MOTION_IDLE
        assert issubclass(BMCUStoppedError, BMCUError)

    def test_an_interrupt_that_stays_false_changes_nothing(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 4, "meters": 0.12, "present": None}
        interrupt = StopScript()
        result = rig.unit._pull_back(connection_of(rig), 1, 10.0, interrupt)
        assert result == {"buffer_pct": 50, "encoder_mm": pytest.approx(120.0),
                          "held_s": 0.0}
        assert interrupt.calls > 1
        assert [item[3] for item in rig.wire.sent(MSG_SET_MOTION)] == [
            bytes([1, MOTION_PULL_BACK])]

    def test_an_interrupt_with_a_failed_stop_still_ends(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        wire = _StuckMotionWire()
        rig = make_unit(monkeypatch, wire=wire)
        with pytest.raises(BMCUStoppedError):
            rig.unit._pull_back(connection_of(rig), 0, 10.0, stop_at(1))

    def test_returns_the_buffer_and_the_distance_pulled(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 2, "meters": 0.25, "present": None}
        _pulling(rig)
        result = rig.unit._pull_back(connection_of(rig), 0, 60.0)
        assert result["buffer_pct"] == 50
        assert result["encoder_mm"] == pytest.approx(250.0, abs=0.01)
        assert _last_motion(rig) == bytes([0, MOTION_PULL_BACK])
        assert rig.wire.motion[0] == MOTION_IDLE
        assert rig.logger.messages == []

    def test_the_status_after_the_command_is_read_before_the_cached_one(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The cached frame from before the command reads the channel idle; the status read
        # after the command shows the pull-back the firmware ran (here it ends on that read).
        rig = make_unit(monkeypatch)
        rig.wire.meters[0] = 2.0
        connection_of(rig).refresh()
        rig.wire.received.clear()
        result = rig.unit._pull_back(connection_of(rig), 0, 60.0)
        assert result["buffer_pct"] == 50
        assert result["encoder_mm"] == pytest.approx(150.0)
        assert _last_motion(rig) == bytes([0, MOTION_PULL_BACK])
        assert len(rig.wire.sent(MSG_GET_STATUS)) == 1

    def test_a_failing_status_read_after_the_command_raises(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        refused = _get_status_fails(rig)
        with pytest.raises(BMCUError) as info:
            rig.unit._pull_back(connection_of(rig), 0, 60.0)
        assert str(info.value) == "write failed"
        assert refused == [1]
        assert _last_motion(rig) == bytes([0, MOTION_PULL_BACK])

    def test_a_dropped_link_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = None
        _pulling(rig)
        conn = connection_of(rig)

        def drop(now: float) -> None:
            conn._ready = False
        rig.reactor.on_pause = drop
        with pytest.raises(BMCUError) as info:
            rig.unit._pull_back(conn, 0, 60.0)
        assert str(info.value) == f"BMCU {UNIT}: link dropped during the pull-back"

    def test_a_timeout_stops_the_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = None
        _pulling(rig)
        with pytest.raises(BMCUError) as info:
            rig.unit._pull_back(connection_of(rig), 0, 1.0)
        assert str(info.value) == f"BMCU {UNIT}: pull-back did not finish in 1s"
        assert _last_motion(rig) == bytes([0, MOTION_IDLE])
        assert rig.wire.motion[0] == MOTION_IDLE
        assert rig.reactor.monotonic() == pytest.approx(101.0)

    def test_a_timeout_behind_a_closed_gate_names_the_gate(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = None
        _pulling(rig, pwm=0)
        with pytest.raises(BMCUError) as info:
            rig.unit._pull_back(connection_of(rig), 0, 5.0)
        assert str(info.value) == (f"BMCU {UNIT}: pull-back did not finish in 5s; "
                                   + _gate_text("pull-back"))
        assert _last_motion(rig) == bytes([0, MOTION_IDLE])

    def test_a_closed_gate_alone_does_not_end_the_pull_back(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 30, "meters": 0.1, "present": None}
        _pulling(rig, pwm=0)
        result = rig.unit._pull_back(connection_of(rig), 0, 60.0)
        assert result["encoder_mm"] == pytest.approx(100.0, abs=0.01)
        assert rig.reactor.monotonic() > 102.0
        assert rig.logger.messages == []

    @pytest.mark.parametrize("pct", [1, 2, 98, 100])
    def test_a_buffer_pinned_at_a_stop_is_a_jam(self, monkeypatch: pytest.MonkeyPatch,
                                                pct: int) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = None
        rig.wire.pullback_buffer = [pct] * 40
        _pulling(rig)
        start = rig.reactor.monotonic()
        with pytest.raises(BMCUError, match=rf"^BMCU {UNIT}: pull-back jammed, buffer stayed "
                                            rf"at {pct}% across \d+ status frames \(motors "
                                            r"stopped\)$"):
            rig.unit._pull_back(connection_of(rig), 0, 60.0)
        # Not before the buffer has stayed there for PULL_HELD_S, and soon after.
        assert 2.0 <= rig.reactor.monotonic() - start < 2.5
        assert _last_motion(rig) == bytes([0, MOTION_IDLE])

    def test_a_buffer_at_a_stop_for_under_the_hold_time_is_no_jam(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        # Eight frames at the stop, more than the three a jam needs, then it springs back.
        rig.wire.pullback = {"polls": 10, "meters": 0.1, "present": None}
        rig.wire.pullback_buffer = [1] * 8 + [50]
        _pulling(rig)
        result = rig.unit._pull_back(connection_of(rig), 0, 60.0)
        assert result == {"buffer_pct": 50, "encoder_mm": pytest.approx(100.0, abs=0.01),
                          "held_s": 0.0}
        assert rig.logger.messages == []

    def test_two_pinned_frames_are_not_yet_a_jam(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 3, "meters": 0.1, "present": None}
        rig.wire.pullback_buffer = [1, 1, 60]
        _pulling(rig)
        result = rig.unit._pull_back(connection_of(rig), 0, 60.0)
        assert result["buffer_pct"] == 60

    @pytest.mark.parametrize("pcts", [[3, 97, 3, 97, 3, 97], [3, 3, 3, 3, 3, 3],
                                      [97, 97, 97, 97, 97, 97]])
    def test_buffers_just_inside_the_stops_are_no_jam(self, monkeypatch: pytest.MonkeyPatch,
                                                      pcts: List[int]) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 6, "meters": 0.1, "present": None}
        rig.wire.pullback_buffer = list(pcts)
        _pulling(rig)
        result = rig.unit._pull_back(connection_of(rig), 0, 60.0)
        assert result["buffer_pct"] == pcts[-1]

    def test_on_drive_runs_once_when_the_pwm_passes_the_hold(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 6, "meters": 0.0, "present": None}
        rig.wire.pullback_pwm = [16, 500, 500, 501, 560]
        seen: List[int] = []
        conn = connection_of(rig)
        rig.unit._pull_back(conn, 0, 10.0, on_drive=lambda: seen.append(conn.channel_pwm(0)))
        # Not at the hold PWM itself, and not again on the frames after.
        assert seen == [501]

    def test_on_drive_counts_a_reverse_pwm(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 4, "meters": 0.0, "present": None}
        rig.wire.pullback_pwm = [-500, -501]
        seen: List[int] = []
        conn = connection_of(rig)
        rig.unit._pull_back(conn, 0, 10.0, on_drive=lambda: seen.append(conn.channel_pwm(0)))
        assert seen == [-501]

    def test_on_drive_runs_when_the_odometer_moves_at_the_hold_pwm(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 6, "meters": 0.0, "present": None}
        rig.wire.pwm = [500] * 4
        # 0.4mm in all is under PULL_DRIVEN_MM, 0.5mm is not.
        rig.wire.pullback_travel = [0.0002, 0.0002, 0.0001, 0.001]
        start = rig.wire.meters[0]
        seen: List[float] = []
        conn = connection_of(rig)
        rig.unit._pull_back(
            conn, 0, 10.0, on_drive=lambda: seen.append((start - conn.channel_meters(0)) * 1000.0))
        assert seen == [pytest.approx(0.5)]

    def test_on_drive_is_not_run_for_a_pull_back_that_ends_first(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        # The first frame is already idle, with the motor's PWM over the hold and the
        # whole length on the odometer.
        rig.wire.pullback = {"polls": 1, "meters": 0.02, "present": None}
        rig.wire.pwm = [600] * 4
        seen: List[bool] = []
        result = rig.unit._pull_back(connection_of(rig), 0, 10.0,
                                     on_drive=lambda: seen.append(True))
        assert result["encoder_mm"] == pytest.approx(20.0)
        assert seen == []

    def test_on_drive_is_not_run_once_stop_when_ends_the_pull_back(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = None
        rig.wire.pwm = [600] * 4
        seen: List[bool] = []
        rig.unit._pull_back(connection_of(rig), 0, 10.0, stop_when=lambda: True,
                            on_drive=lambda: seen.append(True))
        assert seen == []

    def test_on_drive_runs_with_the_buffer_at_the_limit(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = None
        rig.wire.pullback_buffer = [4] * 40
        rig.wire.pwm = [600] * 4
        seen: List[bool] = []
        with pytest.raises(BMCUError, match="pull-back was held at the buffer limit"):
            rig.unit._pull_back(connection_of(rig), 0, 10.0, limit_pct=5,
                                on_drive=lambda: seen.append(True))
        assert seen == [True]

    def test_stop_when_stops_the_channel_and_ends_the_pull_back(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = None
        _pulling(rig)
        answers = [False, False, True]
        result = rig.unit._pull_back(connection_of(rig), 0, 60.0,
                                     stop_when=lambda: answers.pop(0))
        assert result == {"buffer_pct": 50, "encoder_mm": 0.0,
                          "held_s": 0.0}
        assert answers == []
        assert _last_motion(rig) == bytes([0, MOTION_IDLE])
        assert rig.logger.messages == []

    def test_stop_when_that_stays_false_lets_the_pull_back_finish(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 2, "meters": 0.25, "present": None}
        _pulling(rig)
        result = rig.unit._pull_back(connection_of(rig), 0, 60.0, stop_when=lambda: False)
        assert result["encoder_mm"] == pytest.approx(250.0, abs=0.01)
        assert _last_motion(rig) == bytes([0, MOTION_PULL_BACK])

    @pytest.mark.parametrize("pct", [4, 5])
    def test_a_buffer_held_at_or_under_the_limit_stops_the_pull_back(
            self, monkeypatch: pytest.MonkeyPatch, pct: int) -> None:
        rig = make_unit(monkeypatch)
        # Over the jam rule's 2 %, so only the limit can end it.
        rig.wire.pullback = None
        rig.wire.pullback_buffer = [pct] * 40
        _pulling(rig)
        start = rig.reactor.monotonic()
        with pytest.raises(BMCUError, match=rf"^BMCU {UNIT}: pull-back was held at the buffer "
                                            rf"limit for 2\.\ds, at {pct}% after 0mm \(motors "
                                            r"stopped\)$"):
            rig.unit._pull_back(connection_of(rig), 0, 60.0, limit_pct=5)
        assert 2.0 <= rig.reactor.monotonic() - start < 2.5
        assert _last_motion(rig) == bytes([0, MOTION_IDLE])

    def test_a_buffer_just_over_the_limit_is_not_held(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 30, "meters": 0.1, "present": None}
        rig.wire.pullback_buffer = [6] * 30
        _pulling(rig)
        start = rig.reactor.monotonic()
        result = rig.unit._pull_back(connection_of(rig), 0, 60.0, limit_pct=5)
        assert result == {"buffer_pct": 6, "encoder_mm": pytest.approx(100.0, abs=0.01),
                          "held_s": 0.0}
        assert rig.reactor.monotonic() - start > 2.5

    def test_a_dip_to_the_limit_that_springs_back_lets_the_pull_back_finish(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 6, "meters": 0.1, "present": None}
        rig.wire.pullback_buffer = [4, 3, 4, 50]
        _pulling(rig)
        result = rig.unit._pull_back(connection_of(rig), 0, 60.0, limit_pct=5)
        assert result == {"buffer_pct": 50, "encoder_mm": pytest.approx(100.0, abs=0.01),
                          "held_s": 0.0}
        assert _last_motion(rig) == bytes([0, MOTION_PULL_BACK])
        assert rig.logger.messages == []

    def test_a_frame_over_the_limit_starts_the_hold_time_again(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        # Two stays of eight frames with one frame over the limit between them: each is
        # shorter than PULL_HELD_S, together they are longer.
        rig.wire.pullback = {"polls": 19, "meters": 0.1, "present": None}
        rig.wire.pullback_buffer = [4] * 8 + [6] + [4] * 8 + [50]
        _pulling(rig)
        start = rig.reactor.monotonic()
        result = rig.unit._pull_back(connection_of(rig), 0, 60.0, limit_pct=5)
        assert result["buffer_pct"] == 50
        assert rig.reactor.monotonic() - start > 2.0

    def test_a_pull_back_that_ends_at_the_limit_reports_how_long_it_was_there(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        # Too short a stay to fail by itself: the pull-back ends first.
        rig.wire.pullback = {"polls": 8, "meters": 0.02, "present": None}
        rig.wire.pullback_buffer = [36, 36] + [4] * 6
        _pulling(rig)
        result = rig.unit._pull_back(connection_of(rig), 0, 60.0, limit_pct=5)
        assert result["buffer_pct"] == 4
        assert 0.5 <= result["held_s"] < 2.0

    def test_a_pull_back_that_ends_over_the_limit_reports_no_held_time(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 8, "meters": 0.02, "present": None}
        rig.wire.pullback_buffer = [4] * 6 + [36]
        _pulling(rig)
        result = rig.unit._pull_back(connection_of(rig), 0, 60.0, limit_pct=5, held_s=1.0)
        assert result["buffer_pct"] == 36
        assert result["held_s"] == 0.0

    def test_stop_when_reports_the_held_time_too(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = None
        rig.wire.pullback_buffer = [4] * 40
        _pulling(rig)
        answers = [False] * 5 + [True]
        result = rig.unit._pull_back(connection_of(rig), 0, 60.0, limit_pct=5, held_s=1.0,
                                     stop_when=lambda: answers.pop(0))
        assert answers == []
        # What the pull before it counted, and this one's own stay on top.
        assert 1.0 < result["held_s"] < 2.0

    def test_held_time_of_the_pull_before_counts_towards_the_hold(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = None
        # Over the limit while the motor winds up, which does not void the time carried in.
        rig.wire.pullback_buffer = [36, 36] + [4] * 40
        _pulling(rig)
        start = rig.reactor.monotonic()
        with pytest.raises(BMCUError, match=rf"^BMCU {UNIT}: pull-back was held at the buffer "
                                            r"limit for 2\.\ds, at 4% after 0mm \(motors "
                                            r"stopped\)$"):
            rig.unit._pull_back(connection_of(rig), 0, 60.0, limit_pct=5, held_s=1.5)
        # Half a second of this pull's own, far under PULL_HELD_S.
        assert rig.reactor.monotonic() - start < 1.2

    def test_a_frame_over_the_limit_after_one_at_it_voids_the_time_carried_in(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = None
        rig.wire.pullback_buffer = [4, 4, 36] + [4] * 40
        _pulling(rig)
        start = rig.reactor.monotonic()
        with pytest.raises(BMCUError, match=r"held at the buffer limit for 2\.\ds, at 4%"):
            rig.unit._pull_back(connection_of(rig), 0, 60.0, limit_pct=5, held_s=1.5)
        # The whole PULL_HELD_S again from the second stay, with none of the 1.5 s.
        assert rig.reactor.monotonic() - start >= 2.0

    def test_no_limit_given_ignores_a_low_buffer(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 30, "meters": 0.1, "present": None}
        rig.wire.pullback_buffer = [4] * 30
        _pulling(rig)
        result = rig.unit._pull_back(connection_of(rig), 0, 60.0)
        assert result["buffer_pct"] == 4

    def test_a_good_frame_resets_the_jam_count(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 6, "meters": 0.1, "present": None}
        rig.wire.pullback_buffer = [1, 1, 50, 1, 1, 60]
        _pulling(rig)
        result = rig.unit._pull_back(connection_of(rig), 0, 60.0)
        assert result["buffer_pct"] == 60

    def test_a_low_then_a_high_stop_do_not_add_up_with_a_good_frame_between(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 6, "meters": 0.1, "present": None}
        rig.wire.pullback_buffer = [1, 98, 50, 98, 1, 55]
        _pulling(rig)
        result = rig.unit._pull_back(connection_of(rig), 0, 60.0)
        assert result["buffer_pct"] == 55

    def test_a_failing_status_poll_is_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = None
        _pulling(rig)
        rig.wire.received.clear()
        refused = _get_status_fails(rig, allow=1)
        with pytest.raises(BMCUError) as info:
            rig.unit._pull_back(connection_of(rig), 0, 1.0)
        assert str(info.value) == f"BMCU {UNIT}: pull-back did not finish in 1s"
        assert len(refused) >= 2
        assert len(rig.wire.sent(MSG_GET_STATUS)) == 1

    def test_a_failing_stop_after_a_timeout_keeps_the_timeout(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = None
        _pulling(rig)
        conn = connection_of(rig)
        stops: List[int] = []

        def stop(channel: int) -> None:
            stops.append(channel)
            raise BMCUError("did not stop")
        conn.stop_channel = stop  # type: ignore[method-assign]
        with pytest.raises(BMCUError) as info:
            rig.unit._pull_back(conn, 0, 1.0)
        assert str(info.value) == f"BMCU {UNIT}: pull-back did not finish in 1s"
        assert stops == [0]

    def test_a_failing_stop_after_a_jam_keeps_the_jam(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = None
        rig.wire.pullback_buffer = [1] * 40
        _pulling(rig)
        conn = connection_of(rig)

        def stop(channel: int) -> None:
            raise BMCUError("did not stop")
        conn.stop_channel = stop  # type: ignore[method-assign]
        with pytest.raises(BMCUError, match=rf"^BMCU {UNIT}: pull-back jammed, buffer stayed "
                                            r"at 1% across \d+ status frames \(motors "
                                            r"stopped\)$"):
            rig.unit._pull_back(conn, 0, 60.0)


class TestAfcBMCUWaitUnloadBufferReady:

    @pytest.mark.parametrize("pct", [5, 95])
    def test_at_a_stop_it_waits_then_fails(self, monkeypatch: pytest.MonkeyPatch,
                                           pct: int) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.buffer_pct[0] = pct
        connection_of(rig).refresh()
        start = rig.reactor.monotonic()
        with pytest.raises(BMCUError, match=f"^BMCU BMCU_1: buffer stayed at {pct}% before the "
                                            "pull-back$"):
            rig.unit._wait_unload_buffer_ready(connection_of(rig), 0)
        assert rig.reactor.monotonic() >= start + 4.0
        assert rig.wire.sent(MSG_GET_STATUS)

    def test_becomes_ready_while_waiting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.buffer_pct[2] = 99
        connection_of(rig).refresh()
        rig.reactor.on_pause = lambda now: rig.wire.buffer_pct.__setitem__(2, 60)
        assert rig.unit._wait_unload_buffer_ready(connection_of(rig), 2) == 60

    def test_link_drop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        conn = connection_of(rig)
        conn.disconnect()
        with pytest.raises(BMCUError, match="^BMCU BMCU_1: link dropped before the pull-back$"):
            rig.unit._wait_unload_buffer_ready(conn, 0)

    def test_an_interrupt_stops_the_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.buffer_pct[1] = 99
        rig.wire.motion[1] = MOTION_BEFORE_PULL_BACK
        connection_of(rig).refresh()
        interrupt = stop_at(2)
        start = rig.reactor.monotonic()
        with pytest.raises(BMCUStoppedError, match="^BMCU BMCU_1: wait for the buffer "
                                                   "stopped$"):
            rig.unit._wait_unload_buffer_ready(connection_of(rig), 1, interrupt)
        assert interrupt.calls == 2
        assert rig.reactor.monotonic() == pytest.approx(start + 0.1)
        assert rig.wire.motion[1] == MOTION_IDLE

    def test_an_interrupt_that_stays_false_changes_nothing(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        interrupt = StopScript()
        assert rig.unit._wait_unload_buffer_ready(connection_of(rig), 0, interrupt) == 50
        assert interrupt.calls == 1
        assert rig.wire.received == []

    def test_an_interrupt_with_a_failed_stop_still_ends(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        wire = _StuckMotionWire()
        rig = make_unit(monkeypatch, wire=wire)
        wire.motion[0] = MOTION_BEFORE_PULL_BACK
        with pytest.raises(BMCUStoppedError):
            rig.unit._wait_unload_buffer_ready(connection_of(rig), 0, stop_at(1))
        assert wire.motion[0] == MOTION_BEFORE_PULL_BACK

    @pytest.mark.parametrize("pct", [6, 50, 94])
    def test_a_buffer_off_its_stops_returns_at_once(self, monkeypatch: pytest.MonkeyPatch,
                                                    pct: int) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.buffer_pct = [pct] * 4
        connection_of(rig).refresh()
        rig.wire.received.clear()
        assert rig.unit._wait_unload_buffer_ready(connection_of(rig), 0) == pct
        assert rig.wire.sent(MSG_GET_STATUS) == []
        assert rig.reactor.monotonic() == 100.0

    def test_a_buffer_that_comes_off_its_stop_returns_the_new_reading(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.buffer_pct = [3] * 4
        connection_of(rig).refresh()
        rig.wire.buffer_pct = [55] * 4
        rig.wire.received.clear()
        assert rig.unit._wait_unload_buffer_ready(connection_of(rig), 0) == 55
        assert len(rig.wire.sent(MSG_GET_STATUS)) == 1
        assert rig.reactor.monotonic() == pytest.approx(100.1)

    def test_a_failing_status_poll_is_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.buffer_pct = [97] * 4
        connection_of(rig).refresh()
        refused = _get_status_fails(rig)
        with pytest.raises(BMCUError) as info:
            rig.unit._wait_unload_buffer_ready(connection_of(rig), 0)
        assert str(info.value) == f"BMCU {UNIT}: buffer stayed at 97% before the pull-back"
        assert len(refused) >= 2


class TestAfcBMCURetractDistance:
    @staticmethod
    def _make(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> UnitRig:
        rig = make_unit(monkeypatch, **kwargs)
        rig.wire.runtime_payloads.clear()
        return rig

    @staticmethod
    def _retracts(rig: UnitRig) -> List[List[float]]:
        """
        :return list: per RUNTIME_SYNC frame, the four pull-back lengths in mm
        """
        lengths = []
        for payload in rig.wire.runtime_payloads:
            values = struct.unpack("<14f3B4B", payload)
            lengths.append([round(v * 1000.0, 3) for v in values[6:10]])
        return lengths

    def test_a_pull_speed_holds_for_this_pull_only(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._make(monkeypatch)
        pulls = Recorder(result={"buffer_pct": 50, "encoder_mm": 0.0})
        monkeypatch.setattr(rig.unit, "_pull_back", pulls)
        conn = connection_of(rig)
        rig.unit._retract_distance(conn, 0, 20.0, pull_speed=12.0)
        speeds = [struct.unpack("<14f3B4B", payload)[2:4]
                  for payload in rig.wire.runtime_payloads]
        assert speeds == [(12.0, 12.0), (80.0, 12.0)]
        # The speed is the sync's, not an option of the pull-back.
        assert pulls.calls[0][1] == {}

    def test_passes_the_pull_back_options_through(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._make(monkeypatch, values={"unload_timeout": 33.0})
        pulls = Recorder(result={"buffer_pct": 50, "encoder_mm": 0.0})
        monkeypatch.setattr(rig.unit, "_pull_back", pulls)
        conn = connection_of(rig)

        def stop() -> bool:
            return False
        rig.unit._retract_distance(conn, 0, 120.0, stop_when=stop, limit_pct=5)
        assert pulls.calls == [((conn, 0, 33.0), {"stop_when": stop, "limit_pct": 5})]
        assert self._retracts(rig) == [[120.0, 200.0, 200.0, 200.0], [200.0] * 4]

    def test_from_rest_stops_a_channel_in_before_pull_back_first(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._make(monkeypatch)
        monkeypatch.setattr(rig.unit, "_pull_back", Recorder())
        rig.wire.motion[2] = MOTION_BEFORE_PULL_BACK
        rig.wire.received.clear()
        rig.unit._retract_distance(connection_of(rig), 2, 120.0, from_rest=True)
        assert _motions(rig) == [bytes([2, MOTION_IDLE])]

    def test_from_rest_leaves_any_other_motion_as_it_is(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._make(monkeypatch)
        monkeypatch.setattr(rig.unit, "_pull_back", Recorder())
        rig.wire.motion[2] = MOTION_ON_USE
        rig.wire.received.clear()
        rig.unit._retract_distance(connection_of(rig), 2, 120.0, from_rest=True)
        assert _motions(rig) == []

    def test_a_failing_restore_is_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._make(monkeypatch)
        pulls = Recorder(result={"buffer_pct": 50, "encoder_mm": 0.0})
        monkeypatch.setattr(rig.unit, "_pull_back", pulls)
        conn = connection_of(rig)
        original = conn.runtime_sync
        calls: List[Optional[bytes]] = []

        def runtime_sync(payload: Optional[bytes] = None) -> None:
            calls.append(payload)
            if payload is None:
                raise BMCUError("no reply")
            original(payload)
        conn.runtime_sync = runtime_sync  # type: ignore[method-assign]
        rig.unit._retract_distance(conn, 0, 300.0)
        assert len(calls) == 2
        assert calls[1] is None
        assert pulls.call_count == 1

    def test_a_refused_length_push_never_starts_the_pull_back(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._make(monkeypatch)
        pulls = Recorder()
        monkeypatch.setattr(rig.unit, "_pull_back", pulls)
        rig.wire.refuse[MSG_RUNTIME_SYNC] = 35
        with pytest.raises(BMCUError) as info:
            rig.unit._retract_distance(connection_of(rig), 0, 300.0)
        assert str(info.value) == f"BMCU {UNIT}: command rejected, error 35"
        assert pulls.called is False
        assert len(rig.wire.sent(MSG_RUNTIME_SYNC)) == 1

    def test_the_real_pull_back_runs_on_the_channel(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._make(monkeypatch)
        rig.wire.pullback = {"polls": 1, "meters": 0.3, "present": None}
        _pulling(rig, channel=1)
        rig.unit._retract_distance(connection_of(rig), 1, 300.0)
        assert _last_motion(rig) == bytes([1, MOTION_PULL_BACK])
        assert rig.wire.motion[1] == MOTION_IDLE
        assert rig.wire.meters[1] == pytest.approx(1.7)


def default_runtime_payload_for(retract_mm: float, channel: int) -> List[bytes]:
    """
    :param retract_mm: one channel's pull-back length
    :param channel: that channel
    :return list: the RUNTIME_SYNC payload with BMCU-Klipper's defaults and that override
    """
    retract = [200.0] * 4
    retract[channel] = retract_mm
    return [pack_runtime_sync(82, 80.0, 80.0, 12.0, 20000.0, 40, retract, [120.0] * 4,
                              (255, 255, 255))]


# Snapmaker U1 head

class _LoadCoil:
    """A coil sensor that answers its readings in order, then repeats the last."""

    def __init__(self, readings: List[float]) -> None:
        self.readings = list(readings)
        self.reads = 0

    def get_coil_freq(self) -> float:
        self.reads += 1
        if len(self.readings) > 1:
            return self.readings.pop(0)
        return self.readings[0]


def _u1_unload_config(rig: UnitRig) -> None:
    """
    Give the rig's extruder and lanes the unload values the template sets for a U1 head.

    :param rig: the unit rig
    """
    rig.extruder.tool_stn_unload = 120.0
    rig.extruder.tool_unload_speed = 12.0


def _u1_rig(monkeypatch: pytest.MonkeyPatch, state: Optional[Dict[str, Any]] = None,
            flips: bool = True, head: int = 0, **kwargs: Any) -> Any:
    """
    A rig whose extruder is a Snapmaker U1 head: the feeder macro and the head's feeder
    are registered, the shuttle reports the head active, and FEED_AUTO scripts flip the
    feeder's disable_auto as the firmware would.

    :param monkeypatch: pytest monkeypatch
    :param state: the head's feeder state (a free feeder when None)
    :param flips: whether FEED_AUTO changes disable_auto
    :param head: the head index
    :param kwargs: make_unit arguments
    :return tuple: (rig, feeder, scripts the unit ran)
    """
    rig = make_unit(monkeypatch, **kwargs)
    _u1_unload_config(rig)
    rig.extruder.filament_sensor_name = "e0_filament"
    rig.extruder.toolhead_extruder.extruder_index = head
    rig.afc.function.get_current_extruder.return_value = rig.extruder.th_extruder_name
    modules = ["left", "right"]
    rig.printer._objects["gcode_macro _FILAMENT_FEED_VARIABLE"] = _LoadMacro(
        {"module_sequence": modules, "channel_sequence": [2, 5]})
    entry = state if state is not None else {
        "disable_auto": False, "channel_state": "wait_insert", "filament_detected": False}
    feeder = _LoadFeeder({f"extruder{head}": entry})
    rig.printer._objects[f"filament_feed {modules[head]}"] = feeder
    scripts: List[str] = []

    def run(script: str) -> None:
        scripts.append(script)
        if (flips
            and script.startswith("FEED_AUTO")):
            entry["disable_auto"] = "AUTO=0" in script
    rig.unit.gcode.run_script_from_command = run  # type: ignore[method-assign]
    return rig, feeder, scripts


class TestAfcBMCUTakeOverFeeder:
    def test_the_first_takeover_saves_and_logs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, feeder, scripts = _u1_rig(monkeypatch)
        assert rig.unit._take_over_feeder(rig.lane("lane1"), rig.extruder, gcmd=GCMD) is None
        assert scripts == ["FEED_AUTO MODULE=left CHANNEL=2 AUTO=0 SAVE=1"]
        assert rig.unit._feeder_saved == {"extruder"}
        assert feeder.states["extruder0"]["disable_auto"] is True
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: U1 feeder left channel 2 AUTO off for extruder")]

    def test_a_later_call_with_the_feeder_off_does_nothing(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(
            monkeypatch, {"disable_auto": True, "channel_state": "loading"})
        rig.unit._feeder_saved.add("extruder")
        assert rig.unit._take_over_feeder(rig.lane("lane1"), rig.extruder, gcmd=GCMD) is None
        assert scripts == []
        assert rig.unit._feeder_saved == {"extruder"}
        assert rig.logger.messages == []

    def test_a_later_call_with_the_feeder_on_turns_it_off_without_saving(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, feeder, scripts = _u1_rig(
            monkeypatch, {"disable_auto": False, "channel_state": "wait_insert"})
        rig.unit._feeder_saved.add("extruder")
        assert rig.unit._take_over_feeder(rig.lane("lane1"), rig.extruder, gcmd=GCMD) is None
        assert scripts == ["FEED_AUTO MODULE=left CHANNEL=2 AUTO=0 SAVE=0"]
        assert feeder.states["extruder0"]["disable_auto"] is True
        assert rig.unit._feeder_saved == {"extruder"}
        assert rig.logger.messages == []

    def test_the_first_takeover_saves_even_when_the_feeder_is_already_off(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(
            monkeypatch, {"disable_auto": True, "channel_state": "inited"})
        assert rig.unit._take_over_feeder(rig.lane("lane1"), rig.extruder, gcmd=GCMD) is None
        assert scripts == ["FEED_AUTO MODULE=left CHANNEL=2 AUTO=0 SAVE=1"]
        assert rig.unit._feeder_saved == {"extruder"}
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: U1 feeder left channel 2 AUTO off for extruder")]

    def test_a_missing_feeder_entry_in_the_macro_fails(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch)
        rig.printer._objects.pop("gcode_macro _FILAMENT_FEED_VARIABLE")
        assert rig.unit._take_over_feeder(rig.lane("lane1"), rig.extruder, gcmd=GCMD) == (
            "BMCU BMCU_1: no U1 feeder entry for head 0 in _FILAMENT_FEED_VARIABLE")
        assert scripts == []
        assert rig.unit._feeder_saved == set()

    def test_a_missing_feeder_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch)
        rig.printer._objects.pop("filament_feed left")
        assert rig.unit._take_over_feeder(rig.lane("lane1"), rig.extruder, gcmd=GCMD) == (
            "BMCU BMCU_1: U1 feeder status for head 0 (filament_feed left) is unavailable")
        assert scripts == []

    @pytest.mark.parametrize("channel_state", ["load_finish", "unload_finish", "preload_finish"])
    def test_a_released_input_alone_allows_the_takeover(
            self, monkeypatch: pytest.MonkeyPatch, channel_state: str) -> None:
        rig, _feeder, scripts = _u1_rig(
            monkeypatch, {"disable_auto": False, "channel_state": channel_state,
                          "filament_detected": False})
        assert rig.unit._take_over_feeder(rig.lane("lane1"), rig.extruder, gcmd=GCMD) is None
        assert scripts == ["FEED_AUTO MODULE=left CHANNEL=2 AUTO=0 SAVE=1"]

    def test_a_lane_in_the_toolhead_alone_allows_the_takeover(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(
            monkeypatch, {"disable_auto": False, "channel_state": "loading",
                          "filament_detected": True})
        rig.lane("lane2").tool_loaded = True
        assert rig.unit._take_over_feeder(rig.lane("lane1"), rig.extruder, gcmd=GCMD) is None
        assert scripts == ["FEED_AUTO MODULE=left CHANNEL=2 AUTO=0 SAVE=1"]

    @pytest.mark.parametrize("detected", [True, None])
    def test_a_busy_state_without_a_released_input_is_refused(
            self, monkeypatch: pytest.MonkeyPatch, detected: Optional[bool]) -> None:
        state: Dict[str, Any] = {"disable_auto": False, "channel_state": "load_finish"}
        if detected is not None:
            state["filament_detected"] = detected
        rig, feeder, scripts = _u1_rig(monkeypatch, state)
        assert rig.unit._take_over_feeder(rig.lane("lane1"), rig.extruder, gcmd=GCMD) == (
            "BMCU BMCU_1: the U1 feeder path of head 0 is occupied (load_finish), manually "
            "retract the stock filament before lane1 loads")
        assert scripts == []
        assert feeder.states["extruder0"]["disable_auto"] is False
        assert rig.unit._feeder_saved == set()
        assert rig.logger.messages == []

    def test_a_busy_state_with_a_released_input_but_an_active_state_is_refused(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(
            monkeypatch, {"disable_auto": False, "channel_state": "loading",
                          "filament_detected": False})
        assert rig.unit._take_over_feeder(rig.lane("lane1"), rig.extruder, gcmd=GCMD) == (
            "BMCU BMCU_1: the U1 feeder path of head 0 is occupied (loading), manually "
            "retract the stock filament before lane1 loads")
        assert scripts == []

    def test_a_feeder_that_keeps_its_auto_on_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, feeder, scripts = _u1_rig(monkeypatch, flips=False)
        assert rig.unit._take_over_feeder(rig.lane("lane1"), rig.extruder, gcmd=GCMD) == (
            "BMCU BMCU_1: the U1 feeder of head 0 did not turn its AUTO off")
        assert scripts == ["FEED_AUTO MODULE=left CHANNEL=2 AUTO=0 SAVE=1"]
        assert feeder.states["extruder0"]["disable_auto"] is False
        assert rig.unit._feeder_saved == set()
        assert rig.logger.messages == []

    def test_a_feeder_that_vanishes_after_the_script_fails(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch, flips=False)
        original = rig.unit.gcode.run_script_from_command

        def run(script: str) -> None:
            original(script)
            rig.printer._objects.pop("filament_feed left")
        rig.unit.gcode.run_script_from_command = run  # type: ignore[method-assign]
        assert rig.unit._take_over_feeder(rig.lane("lane1"), rig.extruder, gcmd=GCMD) == (
            "BMCU BMCU_1: the U1 feeder of head 0 did not turn its AUTO off")
        assert len(scripts) == 1
        assert rig.unit._feeder_saved == set()


class TestAfcBMCUU1PrepareHead:
    def test_the_active_head_takes_over_the_feeder(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch)
        assert rig.unit._u1_prepare_head(rig.lane("lane1"), rig.extruder, gcmd=GCMD) is None
        assert scripts == ["FEED_AUTO MODULE=left CHANNEL=2 AUTO=0 SAVE=1"]

    def test_a_refused_takeover_is_returned(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch)
        rig.printer._objects.pop("filament_feed left")
        assert rig.unit._u1_prepare_head(rig.lane("lane1"), rig.extruder, gcmd=GCMD) == (
            "BMCU BMCU_1: U1 feeder status for head 0 (filament_feed left) is unavailable")
        assert scripts == []

    @pytest.mark.parametrize("active", [None, ""])
    def test_no_head_on_the_shuttle_is_refused(self, monkeypatch: pytest.MonkeyPatch,
                                               active: Optional[str]) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch)
        rig.afc.function.get_current_extruder.return_value = active
        assert rig.unit._u1_prepare_head(rig.lane("lane1"), rig.extruder, gcmd=GCMD) == (
            "BMCU BMCU_1: extruder is not the selected U1 head for lane1 "
            "(active: none on the shuttle)")
        assert scripts == []

    def test_the_head_is_matched_on_its_th_extruder_name(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch)
        rig.extruder.th_extruder_name = "extruder1"
        rig.afc.function.get_current_extruder.return_value = "extruder"
        assert rig.unit._u1_prepare_head(rig.lane("lane1"), rig.extruder, gcmd=GCMD) == (
            "BMCU BMCU_1: extruder is not the selected U1 head for lane1 (active: extruder)")
        rig.afc.function.get_current_extruder.return_value = "extruder1"
        assert rig.unit._u1_prepare_head(rig.lane("lane1"), rig.extruder, gcmd=GCMD) is None
        assert len(scripts) == 1


NAN = float("nan")


def _coil(rig: UnitRig, readings: List[float]) -> _LoadCoil:
    """
    Give the head a coil sensor; its first reading is the baseline, the next ones the
    reads after the push.

    :param rig: the unit rig
    :param readings: coil frequencies in the order they are read
    :return _LoadCoil: the sensor
    """
    sensor = _LoadCoil(readings)
    rig.extruder.toolhead_extruder.binding_probe = types.SimpleNamespace(sensor=sensor)
    return sensor


def _nozzle_load(rig: UnitRig, lane: str = "lane1", channel: int = 0) -> Optional[str]:
    """
    A load limited to one attempt, for what a single coil check does.

    :return Optional[str]: the result of _u1_load_to_nozzle for the lane
    """
    rig.unit.bite_retries = 1
    return rig.unit._u1_load_to_nozzle(connection_of(rig), rig.lane(lane), rig.extruder,
                                       channel, gcmd=GCMD)


def _motions(rig: UnitRig) -> List[bytes]:
    """
    :return list: the SET_MOTION payloads the wire got, in order
    """
    return [item[3] for item in rig.wire.sent(MSG_SET_MOTION)]


class _NoCommitWire(BmcuWire):
    """A firmware model that acknowledges MARK_UNLOADED without changing the route."""

    def reply(self, msg_type: int, seq: int, cmd_id: int, payload: bytes) -> List[bytes]:
        """
        :return list: the normal answer, except MARK_UNLOADED is acknowledged and ignored
        """
        if msg_type == MSG_MARK_UNLOADED:
            self.received.append((msg_type, seq, cmd_id, payload))
            return [self._frame(MSG_ACK, cmd_id, ack_payload(cmd_id))]
        return super().reply(msg_type, seq, cmd_id, payload)


def _hang_then_finish(rig: Any, state: int, reason: int, measured_mm: float) -> None:
    """Let the next feed run one wait round, then finish it with the given result."""
    def finish(now: float) -> None:
        if rig.wire.running_op is not None:
            rig.reactor.on_pause = None
            rig.module.port.unsolicited.append(rig.wire.finish_op(state, reason, measured_mm))
            rig.reactor.idle()
    rig.reactor.on_pause = finish


def _afc_would_load(rig: Any, lane: FakeLane) -> bool:
    """
    TOOL_LOAD's test before it loads a lane (AFC.py:1764): the lane ready and its hub clear,
    read through the real AFCLane.load_state and AFC_hub.state.

    :return bool: whether AFC's own load would go on to the unit
    """
    load_state: Any = AFCLane.load_state.fget
    hub_state: Any = afc_hub.state.fget
    return (bool(load_state(lane))
            and (not hub_state(lane.hub_obj)
                 or lane.is_direct_hub()))


def _no_coil_text(total: str, shown: str, needs: str, attempts: str = "1 of 1",
                  moved: str = "0.0") -> str:
    """
    :return str: the failure text of a load none of whose attempts was proven
    """
    return (f"BMCU {UNIT}: extruder saw no coil response after the {total}mm push for lane1 "
            f"(delta {shown}, needs {needs}) and the BMCU measured {moved}mm going in, attempt "
            f"{attempts}; the BMCU and the head were stopped before the purge. Load lane1 "
            "again to run the push and the coil check again, or SET_LANE_LOADED LANE=lane1 if "
            "it is loaded.")


def _coil_line(start: str, end: str, delta: str, threshold: str, confirmed: int,
               soft: bool = False, attempt: str = "1/1", moved: str = "0.0",
               feed: str = "none", bite: str = "50->50", went_in: int = 0) -> Tuple[str, str]:
    """
    :return tuple: the info log of one coil check, as ("info", text). A hard filament is
        read five times half a second apart, a soft one eight times: the first after half
        a second, the others a second apart
    """
    if soft:
        speed, material, flag, reads, elapsed = "200.0", "TPU", 1, 8, "7.500"
    else:
        speed, material, flag, reads, elapsed = "360.0", "PLA", 0, 5, "2.500"
    return ("info", f"BMCU {UNIT}: extruder coil check for lane1: attempt={attempt} "
                    "stock_total=72.0mm "
                    f"already_confirmed=36.0mm remaining=36.0mm speed={speed}mm/min "
                    f"material={material} soft={flag} nozzle=0.400 path_start={start} "
                    f"final_end={end} path_delta={delta} gentle_threshold={threshold} "
                    f"confirmed={confirmed} final_reads={reads} elapsed={elapsed}s "
                    f"buffer_bite={bite}% bmcu_moved={moved}mm went_in={went_in} feed={feed}")


# One attempt's coil readings: the baseline, then what every read during the last push
# answers. GOOD_COIL is over the hard threshold of 1500, WEAK_COIL far under it.
GOOD_COIL = [1000.0, 3000.0]
WEAK_COIL = [1000.0] + [1100.0] * 5
REACHED = ("info", "BMCU BMCU_1: lane1 reached the nozzle of extruder (coil delta 2000.0)")
# The clock at a hard and at a soft filament's coil reads, from the rig's 100.0.
HARD_READS_AT = [100.5, 101.0, 101.5, 102.0, 102.5]
SOFT_READS_AT = [100.5, 101.5, 102.5, 103.5, 104.5, 105.5, 106.5, 107.5]


def _odometer_reads(rig: UnitRig, readings: List[Optional[float]]) -> None:
    """
    Make the unit's odometer reads answer the next value, then the last one again.

    :param rig: the unit rig
    :param readings: odometer values in mm in the order they are read, None for a read
        that failed
    """
    def read(_conn: Any, _channel: int) -> Optional[float]:
        return readings.pop(0) if len(readings) > 1 else readings[0]
    rig.unit._odometer_mm = read  # type: ignore[method-assign]


class TestAfcBMCUU1LoadToNozzle:
    def test_loads_to_the_nozzle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, GOOD_COIL)
        lane = rig.lane("lane1")
        assert _nozzle_load(rig) is None
        assert rig.afc.move_e_pos.calls == [
            ((8.0, 3.0, "BMCU bite"), {"wait_tool": True}),
            ((28.0, 5.0, "BMCU capture"), {"wait_tool": True}),
            ((36.0, 6.0, "BMCU to nozzle"), {"wait_tool": False}),
        ]
        assert lane.activate_toolhead_extruder.call_count == 1
        assert _motions(rig) == [bytes([0, MOTION_BEFORE_ON_USE]), bytes([0, MOTION_ON_USE])]
        assert rig.wire.route[0] == ROUTE_LOADED
        assert rig.reactor.pauses == pytest.approx(HARD_READS_AT)
        assert rig.afc.toolhead.wait_moves.call_count == 1
        assert rig.logger.messages == [
            _coil_line("1000.0", "3000.0", "2000.0", "1500.0", 1), REACHED]
        assert rig.unit._in_tool == set()

    def test_the_config_sets_the_bite_and_the_capture(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(
            monkeypatch, values={"bite_mm": 10.0, "bite_feed": 120, "capture_mm": 20.0,
                                 "capture_feed": 600})
        _coil(rig, GOOD_COIL)
        assert _nozzle_load(rig) is None
        assert rig.afc.move_e_pos.calls == [
            ((10.0, 2.0, "BMCU bite"), {"wait_tool": True}),
            ((20.0, 10.0, "BMCU capture"), {"wait_tool": True}),
            ((42.0, 6.0, "BMCU to nozzle"), {"wait_tool": False}),
        ]

    def test_uses_the_given_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, GOOD_COIL)
        assert _nozzle_load(rig, "lane3", 2) is None
        assert _motions(rig) == [bytes([2, MOTION_BEFORE_ON_USE]), bytes([2, MOTION_ON_USE])]
        assert rig.wire.route[2] == ROUTE_LOADED
        assert rig.lane("lane3").activate_toolhead_extruder.call_count == 1

    @pytest.mark.parametrize("material, nozzle, speed", [
        ("PLA", 0.4, 6.0), ("TPU", 0.4, 200.0 / 60.0), ("PLA", 0.25, 3.5), ("TPU", 0.25, 1.0),
        ("PLA", 0.3, 6.0), ("TPU", 0.3, 200.0 / 60.0), ("PLA", 0.29, 3.5), ("PLA", 0.6, 6.0),
    ])
    def test_the_push_speed(self, monkeypatch: pytest.MonkeyPatch, material: str,
                            nozzle: float, speed: float) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, GOOD_COIL)
        rig.lane("lane1").material = material
        rig.extruder.toolhead_extruder.nozzle_diameter = nozzle
        assert _nozzle_load(rig) is None
        assert rig.afc.move_e_pos.calls[2] == ((36.0, pytest.approx(speed), "BMCU to nozzle"),
                                               {"wait_tool": False})

    @pytest.mark.parametrize("nozzle", [None, 0, 0.0])
    def test_an_unset_nozzle_diameter_counts_as_0_4(self, monkeypatch: pytest.MonkeyPatch,
                                                     nozzle: Any) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, GOOD_COIL)
        rig.extruder.toolhead_extruder.nozzle_diameter = nozzle
        assert _nozzle_load(rig) is None
        assert rig.afc.move_e_pos.calls[2][0][1] == 6.0

    def test_a_missing_nozzle_diameter_counts_as_0_4(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, GOOD_COIL)
        del rig.extruder.toolhead_extruder.nozzle_diameter
        assert _nozzle_load(rig) is None
        assert rig.afc.move_e_pos.calls[2][0][1] == 6.0

    def test_a_hard_delta_at_its_threshold_passes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, [1000.0, 2500.0])
        assert _nozzle_load(rig) is None
        assert rig.logger.messages == [
            _coil_line("1000.0", "2500.0", "1500.0", "1500.0", 1),
            ("info", "BMCU BMCU_1: lane1 reached the nozzle of extruder (coil delta 1500.0)")]

    def test_a_hard_delta_below_its_threshold_fails(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, [1000.0, 2499.0])
        assert _nozzle_load(rig) == _no_coil_text("72.0", "1499.0", "1500.0")
        assert rig.logger.messages == [
            _coil_line("1000.0", "2499.0", "1499.0", "1500.0", 0)]
        assert rig.unit._in_tool == set()
        assert rig.unit._strand_of(rig.lane("lane1")) is None
        assert _motions(rig) == [bytes([0, MOTION_BEFORE_ON_USE])]
        assert rig.wire.route[0] == ROUTE_EMPTY

    def test_a_soft_lane_needs_the_whole_soft_threshold(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        rig.lane("lane1").material = "TPU"
        _coil(rig, [1000.0, 1799.0])
        assert _nozzle_load(rig) == _no_coil_text("72.0", "799.0", "800.0")

    def test_a_soft_delta_at_its_threshold_passes_after_the_longer_reads(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        rig.lane("lane1").material = "TPU"
        sensor = _coil(rig, [1000.0, 1800.0])
        assert _nozzle_load(rig) is None
        # The baseline and eight reads, a second apart after the first.
        assert sensor.reads == 9
        assert rig.reactor.pauses == pytest.approx(SOFT_READS_AT)
        assert rig.logger.messages == [
            _coil_line("1000.0", "1800.0", "800.0", "800.0", 1, soft=True),
            ("info", "BMCU BMCU_1: lane1 reached the nozzle of extruder (coil delta 800.0)")]

    def test_a_hard_lane_does_not_get_the_soft_threshold(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        sensor = _coil(rig, [1000.0, 1900.0])
        assert _nozzle_load(rig) == _no_coil_text("72.0", "900.0", "1500.0")
        # The baseline and five reads, not a soft filament's eight.
        assert sensor.reads == 6
        assert rig.reactor.pauses == pytest.approx(HARD_READS_AT)

    def test_a_configured_hard_threshold_is_used_as_it_is(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch, values={"u1_coil_threshold_hard": 150.0})
        _coil(rig, [1000.0, 1149.0])
        assert _nozzle_load(rig) == _no_coil_text("72.0", "149.0", "150.0")
        rig2, _feeder2, _scripts2 = _u1_rig(monkeypatch,
                                            values={"u1_coil_threshold_hard": 150.0})
        _coil(rig2, [1000.0, 1150.0])
        assert _nozzle_load(rig2) is None

    def test_a_configured_soft_threshold_is_used_as_it_is(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch, values={"u1_coil_threshold_soft": 240.0})
        rig.lane("lane1").material = "FLEX"
        _coil(rig, [1000.0, 1239.0])
        assert _nozzle_load(rig) == _no_coil_text("72.0", "239.0", "240.0")
        rig2, _feeder2, _scripts2 = _u1_rig(monkeypatch,
                                            values={"u1_coil_threshold_soft": 240.0})
        rig2.lane("lane1").material = "FLEX"
        _coil(rig2, [1000.0, 1240.0])
        assert _nozzle_load(rig2) is None

    def test_a_falling_coil_counts_by_its_size(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, [4000.0, 2400.0])
        assert _nozzle_load(rig) is None
        assert rig.logger.messages == [
            _coil_line("4000.0", "2400.0", "1600.0", "1500.0", 1),
            ("info", "BMCU BMCU_1: lane1 reached the nozzle of extruder (coil delta 1600.0)")]

    def test_a_good_first_read_does_not_end_the_reads(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        sensor = _coil(rig, [1000.0, 3000.0, 1100.0, 1200.0, 1300.0, 1400.0])
        assert _nozzle_load(rig) is None
        assert sensor.reads == 6
        assert rig.reactor.pauses == pytest.approx(HARD_READS_AT)
        assert rig.logger.messages == [
            _coil_line("1000.0", "3000.0", "2000.0", "1500.0", 1), REACHED]

    def test_the_read_furthest_from_the_baseline_is_kept_when_it_comes_later(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, [1000.0, 1100.0, 1300.0, 2900.0, 1200.0, 1250.0])
        assert _nozzle_load(rig) is None
        assert rig.logger.messages == [
            _coil_line("1000.0", "2900.0", "1900.0", "1500.0", 1),
            ("info", "BMCU BMCU_1: lane1 reached the nozzle of extruder (coil delta 1900.0)")]

    def test_weak_reads_fail_with_the_largest_delta_when_the_first_is_largest(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        sensor = _coil(rig, [1000.0, 1300.0, 1100.0])
        assert _nozzle_load(rig) == _no_coil_text("72.0", "300.0", "1500.0")
        assert sensor.reads == 6
        assert rig.logger.messages == [
            _coil_line("1000.0", "1300.0", "300.0", "1500.0", 0)]

    def test_weak_reads_fail_with_the_largest_delta_when_a_later_one_is_largest(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, [1000.0, 1100.0, 1300.0, 1200.0])
        assert _nozzle_load(rig) == _no_coil_text("72.0", "300.0", "1500.0")
        assert rig.reactor.pauses == pytest.approx(HARD_READS_AT)
        assert rig.logger.messages == [
            _coil_line("1000.0", "1300.0", "300.0", "1500.0", 0)]

    def test_a_later_read_as_far_from_the_baseline_does_not_replace_the_one_kept(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, [1000.0, 1300.0, 700.0])
        assert _nozzle_load(rig) == _no_coil_text("72.0", "300.0", "1500.0")
        assert rig.logger.messages == [
            _coil_line("1000.0", "1300.0", "300.0", "1500.0", 0)]

    def test_a_coil_that_cannot_be_read_at_all_is_logged_unavailable(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        assert _nozzle_load(rig) == _no_coil_text("72.0", "unavailable", "1500.0")
        assert rig.logger.messages == [
            _coil_line("unavailable", "unavailable", "unavailable", "1500.0", 0)]
        assert rig.reactor.pauses == pytest.approx(HARD_READS_AT)
        assert rig.unit._in_tool == set()

    def test_a_first_read_that_failed_leaves_the_later_ones(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, [1000.0, NAN, 2600.0])
        assert _nozzle_load(rig) is None
        assert rig.logger.messages == [
            _coil_line("1000.0", "2600.0", "1600.0", "1500.0", 1),
            ("info", "BMCU BMCU_1: lane1 reached the nozzle of extruder (coil delta 1600.0)")]

    def test_no_read_after_the_push_is_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        sensor = _coil(rig, [1000.0, NAN])
        assert _nozzle_load(rig) == _no_coil_text("72.0", "unavailable", "1500.0")
        assert sensor.reads == 6
        assert rig.logger.messages == [
            _coil_line("1000.0", "unavailable", "unavailable", "1500.0", 0)]

    def test_no_baseline_is_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, [NAN, 5000.0, 6000.0])
        assert _nozzle_load(rig) == _no_coil_text("72.0", "unavailable", "1500.0")
        # Without a baseline no read is further than another: the first one is logged.
        assert rig.logger.messages == [
            _coil_line("unavailable", "5000.0", "unavailable", "1500.0", 0)]

    def test_a_strand_the_bmcu_measured_going_in_loads_whatever_the_coil_reads(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, WEAK_COIL)
        _odometer_reads(rig, [2000.0, 2050.0])
        assert _nozzle_load(rig) is None
        assert _motions(rig) == [bytes([0, MOTION_BEFORE_ON_USE]), bytes([0, MOTION_ON_USE])]
        assert rig.wire.route[0] == ROUTE_LOADED
        assert rig.logger.messages == [
            _coil_line("1000.0", "1100.0", "100.0", "1500.0", 0, moved="50.0", went_in=1),
            ("info", "BMCU BMCU_1: lane1 was taken by the gears of extruder, the BMCU measured "
                     "50.0mm going in (coil delta 100.0, below 1500.0)")]

    @pytest.mark.parametrize("tool_stn", [36.0, 30.0, 0.0, None])
    def test_a_tool_stn_without_room_for_the_push_fails(
            self, monkeypatch: pytest.MonkeyPatch, tool_stn: Optional[float]) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        rig.extruder.tool_stn = tool_stn  # type: ignore[assignment]
        shown = f"{tool_stn or 0.0:.1f}"
        assert _nozzle_load(rig) == (
            f"BMCU BMCU_1: extruder tool_stn {shown}mm leaves no push to the nozzle after the "
            "8.0mm bite and the 28.0mm capture")
        assert rig.afc.move_e_pos.calls == []
        assert _motions(rig) == []
        assert rig.lane("lane1").activate_toolhead_extruder.call_count == 0
        assert rig.unit._in_tool == set()

    def test_a_tool_stn_just_above_the_bite_and_capture_pushes(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        rig.extruder.tool_stn = 36.5
        _coil(rig, GOOD_COIL)
        assert _nozzle_load(rig) is None
        assert rig.afc.move_e_pos.calls[2][0][0] == 0.5

    def test_a_refused_pressure_hold_fails_before_any_move(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        rig.wire.refuse[MSG_SET_MOTION] = 35
        assert _nozzle_load(rig) == (
            "BMCU BMCU_1: could not hold load pressure for lane1: BMCU BMCU_1: command "
            "rejected, error 35")
        assert rig.afc.move_e_pos.calls == []
        assert rig.lane("lane1").activate_toolhead_extruder.call_count == 0
        assert rig.afc.toolhead.wait_moves.call_count == 0
        assert rig.logger.messages == []

    def test_a_failed_follow_start_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, GOOD_COIL)
        conn = connection_of(rig)
        original = conn.set_motion

        def set_motion(channel: int, motion: int) -> None:
            if motion == MOTION_ON_USE:
                raise BMCUError("no ack")
            original(channel, motion)
        conn.set_motion = set_motion  # type: ignore[method-assign]
        assert _nozzle_load(rig) == (
            "BMCU BMCU_1: could not start following the extruder for lane1: no ack")
        assert rig.logger.messages == [
            _coil_line("1000.0", "3000.0", "2000.0", "1500.0", 1), REACHED]
        assert rig.unit._in_tool == {"lane1"}

    def test_a_failed_refresh_after_the_follow_start_fails(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, GOOD_COIL)
        conn = connection_of(rig)
        original_motion = conn.set_motion
        original_refresh = conn.refresh
        following: List[bool] = []

        def set_motion(channel: int, motion: int) -> None:
            if motion == MOTION_ON_USE:
                following.append(True)
            original_motion(channel, motion)

        def refresh() -> Dict[str, Any]:
            if following:
                raise BMCUError("no status")
            return original_refresh()
        conn.set_motion = set_motion  # type: ignore[method-assign]
        conn.refresh = refresh  # type: ignore[method-assign]
        assert _nozzle_load(rig) == (
            "BMCU BMCU_1: could not start following the extruder for lane1: no status")
        assert rig.unit._in_tool == {"lane1"}

    @pytest.mark.parametrize("route", [ROUTE_EMPTY, 2])
    def test_a_route_that_is_not_loaded_fails(self, monkeypatch: pytest.MonkeyPatch,
                                              route: int) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, GOOD_COIL)
        conn = connection_of(rig)
        original = conn.set_motion

        def set_motion(channel: int, motion: int) -> None:
            if motion == MOTION_ON_USE:
                rig.wire.motion[channel] = motion
                rig.wire.route[channel] = route
                return
            original(channel, motion)
        conn.set_motion = set_motion  # type: ignore[method-assign]
        assert _nozzle_load(rig) == "BMCU BMCU_1: channel 1 did not commit LOADED"
        assert rig.logger.messages == [
            _coil_line("1000.0", "3000.0", "2000.0", "1500.0", 1), REACHED]
        assert rig.unit._in_tool == {"lane1"}

    def test_a_load_taken_on_movement_alone_that_cannot_be_committed_is_in_the_tool(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, WEAK_COIL)
        _odometer_reads(rig, [2000.0, 2050.0])
        conn = connection_of(rig)
        original = conn.set_motion

        def set_motion(channel: int, motion: int) -> None:
            if motion == MOTION_ON_USE:
                raise BMCUError("no ack")
            original(channel, motion)
        conn.set_motion = set_motion  # type: ignore[method-assign]
        assert _nozzle_load(rig) == (
            "BMCU BMCU_1: could not start following the extruder for lane1: no ack")
        assert rig.unit._in_tool == {"lane1"}


# Load

def _failures(rig: UnitRig) -> List[Any]:
    """
    :return list: (message, pause) of every handle_lane_failure call
    """
    return [(call.args[1], call.kwargs["pause"])
            for call in rig.afc.error.handle_lane_failure.call_args_list]


def _arrive(rig: UnitRig, reason: int = 10, state: int = OP_STATE_DONE,
            measured: float = 950.0, readings: Any = (False, True)) -> None:
    """
    Script a feed that ends at once and the toolhead sensor's readings on lane1: the
    precheck first, then the check after the feed.

    :param rig: the unit rig
    :param reason: firmware reason code of the feed result
    :param state: final state of the feed
    :param measured: distance fed
    :param readings: lane1's sensor readings in order
    """
    rig.wire.op_script.append({"state": state, "reason": reason, "measured_mm": measured})
    rig.lane("lane1").sensor_readings = list(readings)


def _load(rig: UnitRig, lane: str = "lane1") -> bool:
    """
    :return bool: _load_inner for the lane on the rig's extruder, as unit_load_lane runs it
    """
    with rig.unit._operation():
        return rig.unit._load_inner(rig.lane(lane), rig.extruder, gcmd=GCMD)


def _nozzle_retries(rig: UnitRig, **kwargs: Any) -> Optional[str]:
    """
    :return Optional[str]: _u1_load_to_nozzle for lane1 with the rig's own bite_retries
    """
    return rig.unit._u1_load_to_nozzle(connection_of(rig), rig.lane("lane1"), rig.extruder, 0,
                                       gcmd=GCMD, **kwargs)


def _moves(rig: UnitRig) -> List[Tuple[float, str]]:
    """
    :return list: (distance, label) of every extruder move
    """
    return [(call[0][0], call[0][2]) for call in rig.afc.move_e_pos.calls]


ATTEMPT = ["BMCU bite", "BMCU capture", "BMCU to nozzle"]
ONE_ATTEMPT = [(8.0, "BMCU bite"), (28.0, "BMCU capture"), (36.0, "BMCU to nozzle")]
NO_RESPONSE = ("BMCU BMCU_1: extruder saw no coil response after the 72.0mm push for lane1 "
               "(delta 100.0, needs 1500.0) and the BMCU measured 0.0mm going in")


class TestAfcBMCUU1LoadToNozzleRetries:
    def test_a_failed_coil_check_passes_on_the_retry(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        sensor = _coil(rig, WEAK_COIL + GOOD_COIL)
        lane = _on_head(rig)
        assert _nozzle_retries(rig, feed="arrival target 900mm") is None
        # Two attempts, each its baseline and five reads.
        assert sensor.reads == 12
        assert _moves(rig) == ONE_ATTEMPT + ONE_ATTEMPT
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        # The channel is stopped and pulled back between the attempts.
        assert _motions(rig) == [bytes([0, MOTION_BEFORE_ON_USE]), bytes([0, MOTION_IDLE]),
                                 bytes([0, MOTION_PULL_BACK]),
                                 bytes([0, MOTION_BEFORE_ON_USE]), bytes([0, MOTION_ON_USE])]
        assert rig.afc.toolhead.wait_moves.call_count == 2
        assert rig.wire.route[0] == ROUTE_LOADED
        assert rig.unit._in_tool == set()
        assert lane.activate_toolhead_extruder.call_count == 2
        assert rig.logger.messages == [
            _coil_line("1000.0", "1100.0", "100.0", "1500.0", 0, attempt="1/2",
                       feed="arrival target 900mm"),
            ("raw", f"{NO_RESPONSE}: retrying lane1, attempt 2 of 2"),
            _coil_line("1000.0", "3000.0", "2000.0", "1500.0", 1, attempt="2/2"),
            REACHED]

    def test_the_buffer_at_the_bite_is_logged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, GOOD_COIL)
        _on_head(rig)
        rig.wire.buffer_pct[0] = 70
        original = rig.afc.move_e_pos

        def bite(*args: Any, **kwargs: Any) -> Any:
            rig.wire.buffer_pct[0] = 91
            return original(*args, **kwargs)
        rig.afc.move_e_pos = bite
        assert _nozzle_retries(rig) is None
        assert rig.logger.messages[0] == _coil_line(
            "1000.0", "3000.0", "2000.0", "1500.0", 1, attempt="1/2", bite="70->91")

    def test_what_the_extruder_moved_is_taken_back_before_the_retry(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, WEAK_COIL + GOOD_COIL)
        _on_head(rig)
        # Under half of tool_stn: the BMCU did not measure the strand going in.
        _odometer_reads(rig, [1000.0, 1030.0, 1030.0])
        assert _nozzle_retries(rig) is None
        assert _moves(rig)[3] == (-30.0, "BMCU undo push")
        assert rig.afc.move_e_pos.calls[3][0][1] == 3.0
        assert rig.afc.move_e_pos.calls[3][1] == {"wait_tool": True}
        assert _moves(rig)[4:] == ONE_ATTEMPT

    def test_every_attempt_failing_ends_with_the_tip_recorded_at_the_head(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, WEAK_COIL + WEAK_COIL)
        lane = _on_head(rig)
        assert _nozzle_retries(rig) == _no_coil_text("72.0", "100.0", "1500.0", "2 of 2")
        assert rig.unit._strand_of(lane) == "at_head"
        assert rig.unit._in_tool == set()
        assert _saved(rig)["in_tool"] == []
        assert rig.wire.route[0] == ROUTE_EMPTY
        assert [item for item in rig.logger.messages if item[0] == "raw"] == [
            ("raw", f"{NO_RESPONSE}: retrying lane1, attempt 2 of 2")]

    def test_the_last_attempt_is_not_announced_as_a_retry(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch, values={"bite_retries": 1})
        _coil(rig, WEAK_COIL)
        _on_head(rig)
        assert _nozzle_retries(rig) == _no_coil_text("72.0", "100.0", "1500.0")
        assert [item for item in rig.logger.messages if item[0] == "raw"] == []
        assert _moves(rig) == ONE_ATTEMPT

    def test_a_clear_sensor_is_fed_to_before_the_retry(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, WEAK_COIL + GOOD_COIL)
        lane = rig.lane("lane1")
        rig.unit._at_head.add("lane1")
        rig.wire.op_script.append({"state": OP_STATE_ABORTED, "reason": 6, "measured_mm": 40.0})
        lane.sensor_readings = [False, True, True]
        assert _nozzle_retries(rig) is None
        assert _feed_payload(rig, MSG_FEED_DISTANCE) == (0, 1056.0, 98, 100000)
        assert rig.logger.messages[2] == _coil_line(
            "1000.0", "3000.0", "2000.0", "1500.0", 1, attempt="2/2",
            feed="arrival aborted 40mm")

    def test_a_retry_whose_feed_fails_stops_the_load(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        sensor = _coil(rig, WEAK_COIL)
        lane = rig.lane("lane1")
        rig.unit._at_head.add("lane1")
        rig.wire.op_script.append({"state": OP_STATE_DONE, "reason": 1, "measured_mm": 90.0})
        assert _nozzle_retries(rig) == (
            "Filament did not reach the toolhead sensor after 90mm for lane1 and met no "
            "resistance: the filament is not moving or the head sensor does not read it, "
            "check the filament path")
        assert sensor.reads == 6
        assert _moves(rig) == ONE_ATTEMPT
        assert rig.unit._strand_of(lane) is None
        assert rig.unit._in_tool == set()

    def test_a_refused_hold_is_not_retried(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        rig.wire.refuse[MSG_SET_MOTION] = 35
        assert _nozzle_retries(rig) == (
            "BMCU BMCU_1: could not hold load pressure for lane1: BMCU BMCU_1: command "
            "rejected, error 35")
        assert rig.afc.move_e_pos.calls == []

    def test_a_manual_load_after_the_failure_runs_the_full_sequence_and_does_not_purge(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, WEAK_COIL + WEAK_COIL)
        lane = _on_head(rig)
        rig.unit._at_head.add("lane1")
        assert _load(rig) is False
        assert len(_failures(rig)) == 1
        rig.afc.move_e_pos.calls.clear()
        rig.wire.received.clear()
        rig.logger.messages.clear()
        sensor = _coil(rig, GOOD_COIL)
        assert _load(rig) is True
        assert sensor.reads == 6
        assert [label for _distance, label in _moves(rig)] == ATTEMPT
        assert ("raw", IN_NOZZLE_TEXT) not in rig.logger.messages
        assert rig.wire.sent(MSG_MARK_LOADED) == []
        assert rig.wire.route[0] == ROUTE_LOADED
        assert rig.unit._strand_of(lane) == "at_head"


CHUTE = "MOVE_TO_DISCARD_FILAMENT_POSITION EXTRUDER=extruder\nM400"


def _record_order(rig: UnitRig) -> List[str]:
    """
    Record the feeds, scripts, hold and extruder moves of a load, in order.

    :param rig: the unit rig
    :return list: filled as the load runs
    """
    events: List[str] = []
    conn = connection_of(rig)
    start_feed, set_motion = conn.start_feed, conn.set_motion
    run, move = rig.unit.gcode.run_script_from_command, rig.afc.move_e_pos

    def feed(*args: Any) -> int:
        events.append("feed")
        return start_feed(*args)

    def motion(channel: int, wanted: int) -> None:
        events.append(f"motion {wanted}")
        set_motion(channel, wanted)

    def script(text: str) -> None:
        events.append(text)
        run(text)

    def extrude(*args: Any, **kwargs: Any) -> None:
        events.append(args[2])
        move(*args, **kwargs)
    conn.start_feed = feed  # type: ignore[method-assign]
    conn.set_motion = motion  # type: ignore[method-assign]
    rig.unit.gcode.run_script_from_command = script  # type: ignore[method-assign]
    rig.afc.move_e_pos = extrude
    return events


class TestAfcBMCUU1LoadToNozzleChute:
    def test_a_load_reaches_the_sensor_then_the_chute_then_holds_and_bites(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, GOOD_COIL)
        _arrive(rig, 1, OP_STATE_DONE, 1059.0)
        events = _record_order(rig)
        assert _load(rig) is True
        assert events == [
            "FEED_AUTO MODULE=left CHANNEL=2 AUTO=0 SAVE=1", "feed", CHUTE,
            f"motion {MOTION_BEFORE_ON_USE}", "BMCU bite", "BMCU capture", "BMCU to nozzle",
            f"motion {MOTION_ON_USE}"]

    def test_a_retry_does_not_move_to_the_chute_again(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, WEAK_COIL + GOOD_COIL)
        _on_head(rig)
        events = _record_order(rig)
        assert _nozzle_retries(rig) is None
        assert events.count(CHUTE) == 1
        assert events.index(CHUTE) == 0
        assert events.count("BMCU bite") == 2

    def test_a_carry_on_from_the_head_moves_to_the_chute_before_the_hold(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, GOOD_COIL)
        _on_head(rig)
        rig.unit._at_head.add("lane1")
        events = _record_order(rig)
        assert _load(rig) is True
        assert events[:3] == ["FEED_AUTO MODULE=left CHANNEL=2 AUTO=0 SAVE=1", CHUTE,
                              f"motion {MOTION_BEFORE_ON_USE}"]
        assert "feed" not in events

    def test_the_move_is_afcs_park_macro_for_the_head(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch)
        rig.afc.park_cmd = "AFC_PARK"
        _coil(rig, GOOD_COIL)
        _on_head(rig)
        assert _nozzle_retries(rig) is None
        assert scripts == ["AFC_PARK EXTRUDER=extruder\nM400"]

    def test_no_move_with_afcs_park_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch)
        rig.afc.park = False
        _coil(rig, GOOD_COIL)
        _on_head(rig)
        events = _record_order(rig)
        assert _nozzle_retries(rig) is None
        assert scripts == []
        assert events.count("BMCU bite") == 1

    def test_no_move_without_a_park_macro(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch)
        rig.afc.park_cmd = None
        _coil(rig, GOOD_COIL)
        _on_head(rig)
        events = _record_order(rig)
        assert _nozzle_retries(rig) is None
        assert scripts == []
        assert events.count("BMCU bite") == 1

    def test_a_tool_stn_without_room_does_not_move_to_the_chute(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch)
        rig.extruder.tool_stn = 36.0
        assert _nozzle_retries(rig) is not None
        assert scripts == []


class TestAfcBMCUU1PrepareRetry:
    @staticmethod
    def _prepare(rig: UnitRig, moved: float = 0.0) -> Tuple[Optional[str], str]:
        return rig.unit._u1_prepare_retry(connection_of(rig), rig.lane("lane1"), 0, moved)

    def test_a_reading_sensor_needs_no_feed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _on_head(rig)
        assert self._prepare(rig) == (None, "none")
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert rig.afc.move_e_pos.calls == []
        # Stopped, then pulled back for the next bite.
        assert _motions(rig) == [bytes([0, MOTION_IDLE]), bytes([0, MOTION_PULL_BACK])]
        assert rig.logger.messages == []

    def test_the_stopped_channel_is_pulled_back_the_retry_length(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        lane = _on_head(rig)
        conn = connection_of(rig)
        events: List[Any] = []
        stop = conn.stop_channel

        def stopped(channel: int) -> None:
            events.append(("stop", channel))
            stop(channel)

        def retract(*args: Any) -> float:
            events.append(("retract", args))
            return 50.0
        conn.stop_channel = stopped  # type: ignore[method-assign]
        monkeypatch.setattr(rig.unit, "_retract_before_retry", retract)
        assert self._prepare(rig) == (None, "none")
        assert events == [("stop", 0), ("retract", (conn, lane, 0, 50.0))]

    def test_a_tip_that_needed_no_pull_back_goes_on(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _on_head(rig)
        monkeypatch.setattr(rig.unit, "_retract_before_retry", Recorder(result=0.0))
        assert self._prepare(rig) == (None, "none")

    def test_a_pull_back_that_fails_ends_the_retries(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        lane = rig.lane("lane1")
        # Never read: a clear sensor would otherwise be fed to.
        lane.sensor_readings = [False, True, True]
        monkeypatch.setattr(rig.unit, "_retract_before_retry", Recorder(result=None))
        assert self._prepare(rig) == (
            "BMCU BMCU_1: lane1 could not be pulled back for another bite", "failed")
        assert lane.sensor_readings == [False, True, True]
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert _motions(rig) == [bytes([0, MOTION_IDLE])]
        assert rig.logger.messages == []

    def test_a_pull_back_the_firmware_refuses_ends_the_retries(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _on_head(rig)
        rig.wire.refuse[MSG_RUNTIME_SYNC] = 35
        assert self._prepare(rig) == (
            "BMCU BMCU_1: lane1 could not be pulled back for another bite", "failed")
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: no retry for lane1: BMCU BMCU_1: command rejected, "
                     "error 35")]

    def test_what_moved_is_taken_back_first(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _on_head(rig)
        assert self._prepare(rig, 30.0) == (None, "none")
        assert rig.afc.move_e_pos.calls == [
            ((-30.0, 3.0, "BMCU undo push"), {"wait_tool": True})]

    def test_a_clear_sensor_is_fed_to(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        rig.unit._at_head.add("lane1")
        rig.wire.op_script.append({"state": OP_STATE_ABORTED, "reason": 6, "measured_mm": 40.0})
        rig.lane("lane1").sensor_readings = [False, True, True]
        assert self._prepare(rig) == (None, "arrival aborted 40mm")
        assert _feed_payload(rig, MSG_FEED_DISTANCE) == (0, 1056.0, 98, 100000)
        # The pull-back comes before the feed.
        types = [item[0] for item in rig.wire.received
                 if item[0] in (MSG_FEED_DISTANCE, MSG_SET_MOTION)]
        assert types == [MSG_SET_MOTION, MSG_SET_MOTION, MSG_FEED_DISTANCE]

    def test_a_feed_that_never_reaches_the_sensor_fails(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch, values={"feed_retries": 0})
        rig.unit._at_head.add("lane1")
        rig.wire.op_script.append({"state": OP_STATE_FAILED, "reason": 5, "measured_mm": 80.0})
        assert self._prepare(rig) == (
            "BMCU feed for lane1 met resistance after 80mm before reaching the toolhead "
            "sensor, check the filament path between the BMCU and the toolhead",
            "arrival buffer_limit 80mm")

    def test_a_channel_that_will_not_stop_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _on_head(rig)
        retract = Recorder(result=50.0)
        monkeypatch.setattr(rig.unit, "_retract_before_retry", retract)

        def stop(_channel: int) -> None:
            raise BMCUError("did not stop")
        connection_of(rig).stop_channel = stop  # type: ignore[method-assign]
        assert self._prepare(rig) == ("BMCU feed failed for lane1: did not stop", "failed")
        assert retract.calls == []
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []


class TestAfcBMCUBufferReading:
    def test_it_reads_a_fresh_status(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        rig.wire.buffer_pct[0] = 77
        assert rig.unit._buffer_reading(connection_of(rig), 0) == "77"

    def test_a_failed_status_is_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)

        def refresh() -> Dict[str, Any]:
            raise BMCUError("no status")
        connection_of(rig).refresh = refresh  # type: ignore[method-assign]
        assert rig.unit._buffer_reading(connection_of(rig), 0) == "unavailable"


class TestAfcBMCUOdometerMm:
    def test_it_reads_a_fresh_status_in_mm(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        rig.wire.meters[0] = 1.5
        assert rig.unit._odometer_mm(connection_of(rig), 0) == pytest.approx(1500.0)

    def test_a_failed_status_is_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)

        def refresh() -> Dict[str, Any]:
            raise BMCUError("no status")
        connection_of(rig).refresh = refresh  # type: ignore[method-assign]
        assert rig.unit._odometer_mm(connection_of(rig), 0) is None


class TestAfcBMCUU1RecordFailedLoad:
    def test_a_reading_sensor_is_at_the_head(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        lane = _on_head(rig)
        rig.unit._u1_record_failed_load(lane)
        assert rig.unit._at_head == {"lane1"}

    def test_a_clear_sensor_is_no_record(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        lane = rig.lane("lane1")
        rig.unit._at_head.add("lane1")
        rig.unit._u1_record_failed_load(lane)
        assert rig.unit._at_head == set()
        assert rig.unit._strand_of(lane) is None


class TestAfcBMCUU1NozzleAttempt:
    TAKEN = ("info", "BMCU BMCU_1: lane1 was taken by the gears of extruder, the BMCU measured "
                     "{moved}mm going in (coil delta {delta}, below 1500.0)")

    @staticmethod
    def _attempt(rig: UnitRig) -> Tuple[Optional[str], bool, float]:
        return rig.unit._u1_nozzle_attempt(connection_of(rig), rig.lane("lane1"), rig.extruder,
                                           0, 72.0, 36.0, 1, "none")

    def _taken(self, moved: str, delta: str = "100.0") -> Tuple[str, str]:
        return (self.TAKEN[0], self.TAKEN[1].format(moved=moved, delta=delta))

    def test_a_confirmed_coil_cannot_be_retried(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, GOOD_COIL)
        assert self._attempt(rig) == (None, False, 0.0)
        assert rig.wire.motion[0] == MOTION_ON_USE
        assert rig.logger.messages == [
            _coil_line("1000.0", "3000.0", "2000.0", "1500.0", 1, attempt="1/2"), REACHED]

    def test_the_coil_is_read_while_the_last_push_runs_and_the_push_is_then_waited_out(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        sensor = _coil(rig, GOOD_COIL)
        events: List[str] = []
        move, pause = rig.afc.move_e_pos, rig.reactor.pause
        read = sensor.get_coil_freq

        def extrude(*args: Any, **kwargs: Any) -> None:
            events.append(f"{args[2]} wait_tool={kwargs['wait_tool']}")
            move(*args, **kwargs)

        def wait(until: float) -> None:
            events.append(f"pause {until - rig.reactor.monotonic():.1f}")
            pause(until)

        def coil() -> float:
            events.append("coil")
            return read()
        rig.afc.move_e_pos = extrude
        rig.reactor.pause = wait  # type: ignore[method-assign]
        sensor.get_coil_freq = coil  # type: ignore[method-assign]
        rig.afc.toolhead.wait_moves.side_effect = lambda: events.append("wait_moves")
        assert self._attempt(rig)[0] is None
        assert events == [
            "coil", "BMCU bite wait_tool=True", "BMCU capture wait_tool=True",
            "BMCU to nozzle wait_tool=False", "pause 0.5", "coil", "pause 0.5", "coil",
            "pause 0.5", "coil", "pause 0.5", "coil", "pause 0.5", "coil", "wait_moves"]

    def test_a_failed_check_can_be_retried_and_reports_the_move(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, WEAK_COIL)
        _odometer_reads(rig, [2000.0, 2035.0])
        assert self._attempt(rig) == (
            "BMCU BMCU_1: extruder saw no coil response after the 72.0mm push for lane1 "
            "(delta 100.0, needs 1500.0) and the BMCU measured 35.0mm going in", True, 35.0)
        assert rig.wire.motion[0] == MOTION_BEFORE_ON_USE
        assert rig.logger.messages == [
            _coil_line("1000.0", "1100.0", "100.0", "1500.0", 0, attempt="1/2", moved="35.0")]

    def test_half_of_tool_stn_measured_going_in_proves_the_load_without_the_coil(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, WEAK_COIL)
        _odometer_reads(rig, [2000.0, 2036.0])
        assert self._attempt(rig) == (None, False, 36.0)
        assert rig.wire.motion[0] == MOTION_ON_USE
        assert rig.wire.route[0] == ROUTE_LOADED
        assert rig.logger.messages == [
            _coil_line("1000.0", "1100.0", "100.0", "1500.0", 0, attempt="1/2", moved="36.0",
                       went_in=1),
            self._taken("36.0")]

    def test_a_strand_measured_going_in_loads_without_any_coil_reading(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _odometer_reads(rig, [2000.0, 2060.0])
        assert self._attempt(rig) == (None, False, 60.0)
        assert rig.logger.messages == [
            _coil_line("unavailable", "unavailable", "unavailable", "1500.0", 0, attempt="1/2",
                       moved="60.0", went_in=1),
            self._taken("60.0", "unavailable")]

    def test_a_confirmed_coil_and_a_measured_move_log_the_coil(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, GOOD_COIL)
        _odometer_reads(rig, [2000.0, 2060.0])
        assert self._attempt(rig) == (None, False, 60.0)
        assert rig.logger.messages == [
            _coil_line("1000.0", "3000.0", "2000.0", "1500.0", 1, attempt="1/2", moved="60.0",
                       went_in=1),
            REACHED]

    def test_the_move_is_capped_at_the_whole_push(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, WEAK_COIL)
        _odometer_reads(rig, [2000.0, 2500.0])
        assert self._attempt(rig) == (None, False, 72.0)
        assert rig.logger.messages[1] == self._taken("72.0")

    def test_a_backward_move_counts_by_its_size(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, WEAK_COIL)
        _odometer_reads(rig, [2000.0, 1990.0])
        failure, can_retry, moved = self._attempt(rig)
        assert failure is not None and "measured 10.0mm going in" in failure
        assert (can_retry, moved) == (True, 10.0)

    @pytest.mark.parametrize("readings", [[None, 2072.0], [2000.0, None]])
    def test_an_unread_odometer_takes_the_whole_push_and_proves_nothing(
            self, monkeypatch: pytest.MonkeyPatch, readings: List[Optional[float]]) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, WEAK_COIL)
        _odometer_reads(rig, readings)
        # The whole push is taken back before a retry, but it is no measurement.
        assert self._attempt(rig) == (
            "BMCU BMCU_1: extruder saw no coil response after the 72.0mm push for lane1 "
            "(delta 100.0, needs 1500.0) and the BMCU's odometer could not be read", True,
            72.0)
        assert rig.wire.motion[0] == MOTION_BEFORE_ON_USE
        assert rig.logger.messages == [
            _coil_line("1000.0", "1100.0", "100.0", "1500.0", 0, attempt="1/2", moved="72.0")]

    def test_an_unread_odometer_does_not_stop_a_confirmed_coil(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, GOOD_COIL)
        _odometer_reads(rig, [None])
        assert self._attempt(rig) == (None, False, 72.0)
        assert rig.logger.messages == [
            _coil_line("1000.0", "3000.0", "2000.0", "1500.0", 1, attempt="1/2", moved="72.0"),
            REACHED]


class TestAfcBMCUHeadFeedBudget:
    """The whole route with 10 % for slip, whatever the record says of the tip."""

    def test_no_record_is_the_whole_route_with_slip(self, monkeypatch: pytest.MonkeyPatch
                                                    ) -> None:
        rig = make_unit(monkeypatch)
        hub = rig.lane("lane1").hub_obj
        assert rig.unit._head_feed_budget(rig.lane("lane1")) == pytest.approx(
            (hub.afc_bowden_length + 60.0) * 1.1)

    @pytest.mark.parametrize("record", ["staged", "unretracted", "at_head", "in_tool"])
    def test_a_record_does_not_shorten_it(self, monkeypatch: pytest.MonkeyPatch,
                                          record: str) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        rig.unit._set_strand(lane, record)
        assert rig.unit._head_feed_budget(lane) == pytest.approx(1056.0)

    def test_no_hub_has_no_bowden(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        lane.hub_obj = None
        assert rig.unit._head_feed_budget(lane) == pytest.approx(66.0)


class TestAfcBMCUTipPastMerger:
    def test_no_record_is_a_tip_from_the_switch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        assert rig.unit._tip_past_merger(rig.lane("lane1")) is False

    @pytest.mark.parametrize("record", ["staged", "unretracted", "at_head", "in_tool"])
    def test_a_record_is_past_it(self, monkeypatch: pytest.MonkeyPatch, record: str) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        rig.unit._set_strand(lane, record)
        assert rig.unit._tip_past_merger(lane) is True


class TestAfcBMCUNotAtHeadText:
    @pytest.mark.parametrize("reason", ["contact", "buffer_limit"])
    def test_resistance(self, monkeypatch: pytest.MonkeyPatch, reason: str) -> None:
        rig = make_unit(monkeypatch)
        assert rig.unit._not_at_head_text(
            rig.lane("lane1"), {"reason": reason, "measured_mm": 80.4}) == (
            "BMCU feed for lane1 met resistance after 80mm before reaching the toolhead "
            "sensor, check the filament path between the BMCU and the toolhead")

    @pytest.mark.parametrize("reason", ["distance_limit", "target"])
    def test_distance(self, monkeypatch: pytest.MonkeyPatch, reason: str) -> None:
        rig = make_unit(monkeypatch)
        assert rig.unit._not_at_head_text(
            rig.lane("lane1"), {"reason": reason, "measured_mm": 80.4}) == (
            "Filament did not reach the toolhead sensor after 80mm for lane1 and met no "
            "resistance: the filament is not moving or the head sensor does not read it, "
            "check the filament path")

    def test_any_other_end(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        assert rig.unit._not_at_head_text(
            rig.lane("lane1"), {"reason": "no_filament", "measured_mm": 80.4}) == (
            "BMCU feed for lane1 stopped: no_filament after 80mm")


class TestAfcBMCUUnitLoadLane:
    def test_a_good_load_marks_the_lane_loaded_and_saves(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        seen: List[Any] = []

        def load_inner(cur_lane: Any, cur_extruder: Any, **kwargs: Any) -> bool:
            seen.append((cur_lane, cur_extruder, rig.unit._operation_active))
            return True
        monkeypatch.setattr(rig.unit, "_load_inner", load_inner)
        assert rig.unit.unit_load_lane(lane, rig.extruder, gcmd=GCMD) is True
        assert seen == [(lane, rig.extruder, True)]
        assert lane.status == AFCLaneState.TOOL_LOADED
        assert rig.afc.save_vars.call_count == 1
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True
        assert rig.logger.messages == []

    def test_a_good_load_clears_the_unretracted_state(self, monkeypatch: pytest.MonkeyPatch
                                                      ) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._unretracted.update({"lane1", "lane2"})
        monkeypatch.setattr(rig.unit, "_load_inner", lambda cur_lane, cur_extruder, **kwargs: True)
        assert rig.unit.unit_load_lane(rig.lane("lane1"), rig.extruder, gcmd=GCMD) is True
        assert rig.unit._unretracted == {"lane2"}

    def test_a_failed_load_leaves_the_lane_alone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        monkeypatch.setattr(rig.unit, "_load_inner", lambda cur_lane, cur_extruder, **kwargs: False)
        assert rig.unit.unit_load_lane(lane, rig.extruder, gcmd=GCMD) is False
        assert lane.status is None
        assert rig.afc.save_vars.call_count == 0
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True

    def test_an_error_still_ends_the_operation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)

        def load_inner(cur_lane: Any, cur_extruder: Any, **kwargs: Any) -> bool:
            raise RuntimeError("boom")
        monkeypatch.setattr(rig.unit, "_load_inner", load_inner)
        with pytest.raises(RuntimeError):
            rig.unit.unit_load_lane(rig.lane("lane1"), rig.extruder, gcmd=GCMD)
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True
        assert rig.lane("lane1").status is None
        assert rig.afc.save_vars.call_count == 0

    @pytest.mark.parametrize("load_to_gears", [True, False])
    def test_load_to_gears_and_the_command_are_handed_on(
            self, monkeypatch: pytest.MonkeyPatch, load_to_gears: bool) -> None:
        rig = make_unit(monkeypatch)
        inner = Recorder(result=True)
        monkeypatch.setattr(rig.unit, "_load_inner", inner)
        lane = rig.lane("lane1")
        assert rig.unit.unit_load_lane(lane, rig.extruder, load_to_gears, gcmd=GCMD) is True
        assert inner.calls == [
            ((lane, rig.extruder), {"load_to_gears": load_to_gears, "gcmd": GCMD})]
        assert rig.afc.error.AFC_error.call_count == 0
        assert lane.status == AFCLaneState.TOOL_LOADED

    @pytest.mark.parametrize("in_print", [True, False])
    def test_a_gear_only_load_into_a_u1_head_is_refused(
            self, monkeypatch: pytest.MonkeyPatch, in_print: bool) -> None:
        rig = make_unit(monkeypatch)
        rig.afc.function.in_print.return_value = in_print
        rig.extruder.filament_sensor_name = "e0_filament"
        inner = Recorder(result=True)
        monkeypatch.setattr(rig.unit, "_load_inner", inner)
        lane = rig.lane("lane1")
        assert rig.unit.unit_load_lane(lane, rig.extruder, True, gcmd=GCMD) is False
        assert inner.calls == []
        assert rig.afc.error.AFC_error.call_args_list == [
            (("lane1: a BMCU load into a Snapmaker U1 head cannot stop at the extruder gears.",),
             {"pause": in_print, "gcmd": GCMD})]
        assert lane.status is None
        assert rig.afc.save_vars.call_count == 0
        assert rig.unit._operation_active is False
        assert rig.logger.messages == []

    def test_a_real_load_runs_end_to_end(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _arrive(rig)
        lane = rig.lane("lane1")
        assert rig.unit.unit_load_lane(lane, rig.extruder, gcmd=GCMD) is True
        assert lane.status == AFCLaneState.TOOL_LOADED
        assert rig.afc.save_vars.call_count == 1
        assert rig.wire.route[0] == ROUTE_LOADED


def _loaded_lane(rig: Any, name: str = "lane1") -> FakeLane:
    """A lane in the toolhead with the BMCU following it."""
    lane = rig.lane(name)
    lane.tool_loaded = True
    lane.loaded_to_hub = True
    lane._load_state = True
    rig.extruder.lane_loaded = name
    return lane


class TestAfcBMCULoadInner:
    @pytest.mark.parametrize("load_to_gears", [True, False])
    def test_load_to_gears_reaches_the_load_from_the_head(
            self, monkeypatch: pytest.MonkeyPatch, load_to_gears: bool) -> None:
        rig = make_unit(monkeypatch)
        _arrive(rig)
        steps = Recorder(result=True)
        monkeypatch.setattr(rig.unit, "_load_from_head", steps)
        lane = rig.lane("lane1")
        with rig.unit._operation():
            assert rig.unit._load_inner(lane, rig.extruder, load_to_gears, gcmd=GCMD) is True
        assert steps.calls == [(
            (connection_of(rig), lane, rig.extruder, 0),
            {"feed": "arrival contact 950mm", "load_to_gears": load_to_gears, "gcmd": GCMD})]

    @pytest.mark.parametrize("load_to_gears", [True, False])
    def test_load_to_gears_reaches_a_load_carried_on_from_the_head(
            self, monkeypatch: pytest.MonkeyPatch, load_to_gears: bool) -> None:
        rig = make_unit(monkeypatch)
        lane = _on_head(rig)
        rig.unit._at_head.add("lane1")
        carry = Recorder(result=True)
        monkeypatch.setattr(rig.unit, "_carry_forward", carry)
        with rig.unit._operation():
            assert rig.unit._load_inner(lane, rig.extruder, load_to_gears, gcmd=GCMD) is True
        assert carry.calls == [(
            (connection_of(rig), lane, rig.extruder, 0, "at_head"),
            {"load_to_gears": load_to_gears, "gcmd": GCMD})]

    def test_a_missing_connection_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        assert _load(rig) is False
        assert _failures(rig) == [("BMCU not connected (/dev/ttyACM0)", False)]
        assert rig.afc.move_e_pos.calls == []

    def test_a_connection_that_is_down_fails_and_pauses_in_a_print(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.afc.function.in_print.return_value = True
        connection_of(rig)._ready = False
        assert _load(rig) is False
        assert _failures(rig) == [("BMCU not connected (/dev/ttyACM0)", True)]

    def test_an_uncalibrated_channel_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.cal_mask = 0b1110
        connection_of(rig).refresh()
        assert _load(rig) is False
        assert _failures(rig) == [(
            "BMCU channel 1 buffer is not calibrated, run AFC_BMCU_CALIBRATE_BUFFER "
            "UNIT=BMCU_1 LANE=lane1 first", False)]
        assert rig.wire.sent(MSG_FEED_TO_CONTACT) == []

    def test_the_calibration_of_the_lanes_own_channel_counts(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.cal_mask = 0b1110
        connection_of(rig).refresh()
        rig.wire.op_script.append({"reason": 10})
        rig.lane("lane2").sensor_readings = [False, True]
        assert _load(rig, "lane2") is True
        assert _feed_payload(rig, MSG_FEED_TO_CONTACT)[0] == 1

    def test_a_lane_in_the_way_stops_the_load_before_any_motion(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._unretracted.add("lane2")
        assert _load(rig) is False
        assert rig.wire.sent(MSG_FEED_TO_CONTACT) == []
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert rig.wire.sent(MSG_SET_MOTION) == []
        assert [call.args[0] for call in rig.afc.error.AFC_error.call_args_list] == [(
            "BMCU BMCU_1: tip past the merger of lane2, retract before loading lane1 "
            "(see the prompt)")]
        assert _failures(rig) == []

    def test_a_staged_lane_does_not_stop_the_load(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.lane("lane2").loaded_to_hub = True
        rig.wire.op_script.append({"reason": 10})
        rig.lane("lane1").sensor_readings = [False, True]
        assert _load(rig) is True
        assert rig.afc.error.AFC_error.called is False
        assert _failures(rig) == []
        assert rig.lane("lane2").loaded_to_hub is True

    def test_a_lane_unretracted_on_its_own_load_is_fed_the_whole_budget(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._unretracted.add("lane1")
        rig.lane("lane1").loaded_to_hub = False
        rig.wire.op_script.append({"reason": 10})
        rig.lane("lane1").sensor_readings = [False, True]
        assert _load(rig) is True
        assert _feed_payload(rig, MSG_FEED_TO_CONTACT)[1] == 1056.0

    def test_a_lane_in_the_way_is_retracted_before_the_feed(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"lane_change_retract": "unit"})
        rig.unit._unretracted.add("lane2")
        pulls = Recorder(result={"buffer_pct": 50, "encoder_mm": 300.0})
        monkeypatch.setattr(rig.unit, "_pull_back", pulls)
        rig.wire.op_script.append({"reason": 10})
        rig.lane("lane1").sensor_readings = [False, True]
        assert _load(rig) is True
        assert pulls.calls == [((connection_of(rig), 1, 60.0), {})]
        assert "lane2" not in rig.unit._unretracted
        assert _failures(rig) == []

    def test_a_channel_without_filament_pauses_in_a_print(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.afc.function.in_print.return_value = True
        rig.wire.present = [0, 1, 0, 0]
        connection_of(rig).refresh()
        assert _load(rig) is False
        assert _failures(rig) == [("no filament in BMCU channel 1", True)]

    def test_a_generic_load_feeds_to_contact_and_follows_the_extruder(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _arrive(rig)
        lane = rig.lane("lane1")
        lane.tool_loaded = True
        assert lane._load_state is False
        assert _load(rig) is True
        assert _feed_payload(rig, MSG_FEED_TO_CONTACT) == (0, 1056.0, 82, 100000)
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert len(rig.wire.sent(MSG_MARK_LOADED)) == 1
        assert _motions(rig) == [bytes([0, MOTION_ON_USE])]
        assert rig.wire.route[0] == ROUTE_LOADED
        assert lane.loaded_to_hub is True
        assert lane.activate_toolhead_extruder.call_count == 1
        assert rig.afc.move_e_pos.calls == [((72.0, 25.0, "tool stn"), {})]
        assert lane._load_state is True
        assert _failures(rig) == []
        assert rig.logger.messages == [
            ("info", "BMCU load: advancing tool_stn 72mm to nozzle for lane1")]

    @pytest.mark.parametrize("tool_stn", [0, None])
    def test_no_tool_stn_means_no_advance(self, monkeypatch: pytest.MonkeyPatch,
                                          tool_stn: Optional[float]) -> None:
        rig = make_unit(monkeypatch)
        rig.extruder.tool_stn = tool_stn  # type: ignore[assignment]
        _arrive(rig)
        lane = rig.lane("lane1")
        assert _load(rig) is True
        assert rig.afc.move_e_pos.calls == []
        assert lane.activate_toolhead_extruder.call_count == 0
        assert rig.logger.messages == []
        assert _motions(rig) == [bytes([0, MOTION_ON_USE])]

    @pytest.mark.parametrize("record", ["_staged", "_unretracted", "_at_head", "_in_tool"])
    def test_a_recorded_tip_is_fed_the_whole_route_with_slip(
            self, monkeypatch: pytest.MonkeyPatch, record: str) -> None:
        rig = make_unit(monkeypatch)
        getattr(rig.unit, record).add("lane1")
        _arrive(rig)
        assert _load(rig) is True
        # afc_bowden_length 900 + dist_hub 60, and 10 % for an odometer that slips
        assert _feed_payload(rig, MSG_FEED_TO_CONTACT)[1] == pytest.approx(1056.0)

    def test_a_lane_without_a_hub_has_a_zero_bowden(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.lane("lane1").hub_obj = None
        _arrive(rig)
        assert _load(rig) is True
        assert _feed_payload(rig, MSG_FEED_TO_CONTACT)[1] == 66.0

    def test_the_advance_latch_of_the_buffer_is_enabled(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        buffer_obj = FakeBuffer()
        rig.lane("lane1").buffer_obj = buffer_obj
        _arrive(rig)
        assert _load(rig) is True
        assert buffer_obj.enable_advance_latch.call_count == 1

    def test_a_buffer_without_the_latch_is_left_alone(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.lane("lane1").buffer_obj = types.SimpleNamespace()  # type: ignore[assignment]
        _arrive(rig)
        assert _load(rig) is True

    def test_the_sensor_interrupts_the_feed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.op_script.append({"hang": True})
        rig.lane("lane1").sensor_readings = [False, False, True]
        assert _load(rig) is True
        assert len(rig.wire.sent(MSG_ABORT_OP)) == 1
        assert _failures(rig) == []

    def test_without_a_sensor_the_feed_is_not_interrupted(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, tool_start=None)
        lane = rig.lane("lane1")
        lane.sensor_readings = [True, True]
        rig.wire.op_script.append({"reason": 10})
        assert _load(rig) is True
        assert lane.sensor_readings == [True, True]
        assert rig.wire.sent(MSG_ABORT_OP) == []

    @pytest.mark.parametrize("reason, state", [(10, OP_STATE_DONE), (5, OP_STATE_FAILED)])
    def test_resistance_before_the_sensor_fails(self, monkeypatch: pytest.MonkeyPatch,
                                                reason: int, state: int) -> None:
        rig = make_unit(monkeypatch, values={"feed_retries": 0})
        _arrive(rig, reason, state, 430.4, (False, False))
        assert _load(rig) is False
        assert _failures(rig) == [(
            "BMCU feed for lane1 met resistance after 430mm before reaching the toolhead "
            "sensor, check the filament path between the BMCU and the toolhead", False)]
        # the tip moved into the shared path: Unloaded, its route committed occupied
        assert rig.unit._strand_of(rig.lane("lane1")) == "unretracted"
        assert rig.wire.route[0] == ROUTE_LOADED
        assert _motions(rig) == []
        assert rig.logger.messages == []

    @pytest.mark.parametrize("reason, state", [(11, OP_STATE_FAILED), (1, OP_STATE_DONE)])
    def test_running_out_of_distance_before_the_sensor_fails(
            self, monkeypatch: pytest.MonkeyPatch, reason: int, state: int) -> None:
        rig = make_unit(monkeypatch)
        _arrive(rig, reason, state, 1056.0, (False, False))
        assert _load(rig) is False
        assert _failures(rig) == [(
            "Filament did not reach the toolhead sensor after 1056mm for lane1 and met no "
            "resistance: the filament is not moving or the head sensor does not read it, "
            "check the filament path", False)]

    def test_any_other_stop_before_the_sensor_fails_with_its_reason(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _arrive(rig, 2, OP_STATE_FAILED, 400.0, (False, False))
        rig.afc.function.in_print.return_value = True
        assert _load(rig) is False
        assert _failures(rig) == [("BMCU feed for lane1 stopped: timeout after 400mm", True)]

    def test_without_a_sensor_a_good_stop_loads(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, tool_start=None)
        rig.wire.op_script.append({"state": OP_STATE_DONE, "reason": 10, "measured_mm": 600.0})
        assert _load(rig) is True
        assert _failures(rig) == []

    def test_without_a_sensor_a_failed_stop_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, tool_start=None)
        rig.wire.op_script.append({"state": OP_STATE_FAILED, "reason": 11,
                                   "measured_mm": 1059.6})
        assert _load(rig) is False
        assert _failures(rig) == [(
            "BMCU feed for lane1 stopped: distance_limit after 1060mm without meeting the "
            "extruder", False)]
        assert _motions(rig) == []

    def test_a_refused_feed_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.lane("lane1").sensor_readings = [False]
        rig.wire.refuse[MSG_FEED_TO_CONTACT] = 35
        assert _load(rig) is False
        assert _failures(rig) == [(
            "BMCU feed failed for lane1: BMCU BMCU_1: command rejected, error 35", False)]
        assert rig.unit._strand_of(rig.lane("lane1")) is None

    def test_a_feed_value_error_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        monkeypatch.setattr(rig.unit, "_feed_to_contact",
                            Recorder(raises=ValueError("bad distance")))
        assert _load(rig) is False
        assert _failures(rig) == [("BMCU feed failed for lane1: bad distance", False)]

    def test_a_refused_mark_loaded_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _arrive(rig)
        rig.wire.refuse[MSG_MARK_LOADED] = 35
        assert _load(rig) is False
        assert _failures(rig) == [(
            "BMCU could not start following the extruder for lane1: BMCU BMCU_1: command "
            "rejected, error 35", False)]
        assert _motions(rig) == []
        assert rig.lane("lane1").loaded_to_hub is True
        assert rig.afc.move_e_pos.calls == []

    def test_a_refused_follow_start_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _arrive(rig)
        rig.wire.refuse[MSG_SET_MOTION] = 35
        assert _load(rig) is False
        assert _failures(rig) == [(
            "BMCU could not start following the extruder for lane1: BMCU BMCU_1: command "
            "rejected, error 35", False)]
        assert len(rig.wire.sent(MSG_MARK_LOADED)) == 1
        assert rig.afc.move_e_pos.calls == []
        assert rig.logger.messages == []

    def test_a_u1_load_feeds_a_distance_then_loads_to_the_nozzle(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, feeder, scripts = _u1_rig(monkeypatch)
        _coil(rig, GOOD_COIL)
        _arrive(rig, 1, OP_STATE_DONE, 1059.0)
        lane = rig.lane("lane1")
        lane.tool_loaded = True
        assert _load(rig) is True
        assert _feed_payload(rig, MSG_FEED_DISTANCE) == (0, 1056.0, 98, 100000)
        assert rig.wire.sent(MSG_FEED_TO_CONTACT) == []
        assert scripts == ["FEED_AUTO MODULE=left CHANNEL=2 AUTO=0 SAVE=1", CHUTE]
        assert feeder.states["extruder0"]["disable_auto"] is True
        assert rig.wire.sent(MSG_MARK_LOADED) == []
        assert _motions(rig) == [bytes([0, MOTION_BEFORE_ON_USE]), bytes([0, MOTION_ON_USE])]
        assert [call[0][2] for call in rig.afc.move_e_pos.calls] == [
            "BMCU bite", "BMCU capture", "BMCU to nozzle"]
        assert lane.loaded_to_hub is True
        assert lane._load_state is True
        assert _failures(rig) == []
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: U1 feeder left channel 2 AUTO off for extruder"),
            _coil_line("1000.0", "3000.0", "2000.0", "1500.0", 1, attempt="1/2",
                       feed="arrival target 1059mm"),
            REACHED]
        assert rig.unit._at_head == {"lane1"}

    def test_a_u1_head_that_is_not_selected_fails_before_any_motion(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch)
        rig.afc.function.get_current_extruder.return_value = None
        rig.afc.function.in_print.return_value = True
        assert _load(rig) is False
        assert _failures(rig) == [(
            "BMCU BMCU_1: extruder is not the selected U1 head for lane1 "
            "(active: none on the shuttle)", True)]
        assert scripts == []
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert rig.unit._strand_of(rig.lane("lane1")) is None

    def test_a_u1_feeder_that_cannot_be_taken_over_fails_before_any_motion(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch, flips=False)
        assert _load(rig) is False
        assert _failures(rig) == [(
            "BMCU BMCU_1: the U1 feeder of head 0 did not turn its AUTO off", False)]
        assert len(scripts) == 1
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []

    def test_a_u1_load_that_fails_at_the_nozzle_stops_the_channel(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, WEAK_COIL)
        _arrive(rig, 1, OP_STATE_DONE, 1059.0)
        lane = rig.lane("lane1")
        lane.tool_loaded = True
        rig.afc.function.in_print.return_value = True
        rig.unit.bite_retries = 1
        assert _load(rig) is False
        assert _failures(rig) == [(_no_coil_text("72.0", "100.0", "1500.0"), True)]
        assert _motions(rig) == [bytes([0, MOTION_BEFORE_ON_USE]), bytes([0, MOTION_IDLE])]
        assert rig.wire.motion[0] == MOTION_IDLE
        assert lane._load_state is False
        assert lane.loaded_to_hub is True

    def test_a_failing_stop_does_not_hide_the_nozzle_failure(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, WEAK_COIL)
        _arrive(rig, 1, OP_STATE_DONE, 1059.0)
        conn = connection_of(rig)
        stops: List[int] = []

        def stop(channel: int) -> None:
            stops.append(channel)
            raise BMCUError("did not stop")
        conn.stop_channel = stop  # type: ignore[method-assign]
        rig.unit.bite_retries = 1
        assert _load(rig) is False
        assert _failures(rig) == [(_no_coil_text("72.0", "100.0", "1500.0"), False)]
        assert stops == [0]

    def test_a_u1_load_without_a_sensor_needs_a_good_stop(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch, tool_start=None)
        rig.wire.op_script.append({"state": OP_STATE_FAILED, "reason": 5, "measured_mm": 200.0})
        assert _load(rig) is False
        assert _failures(rig) == [(
            "BMCU feed for lane1 stopped: buffer_limit after 200mm without meeting the "
            "extruder", False)]
        assert rig.wire.sent(MSG_FEED_DISTANCE) != []

    def test_a_u1_load_without_a_sensor_loads_after_a_good_stop(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch, tool_start=None)
        _coil(rig, GOOD_COIL)
        rig.wire.op_script.append({"state": OP_STATE_DONE, "reason": 1, "measured_mm": 1060.0})
        assert _load(rig) is True
        assert rig.wire.route[0] == ROUTE_LOADED


class TestAfcBMCUFeedToHead:
    """The owner's extension: a feed that met resistance short of the head sensor is pulled
    back and fed again."""

    @staticmethod
    def _feed(rig: UnitRig, budget: float = 1000.0, u1: bool = True,
              sensor: bool = True) -> Dict[str, Any]:
        lane = rig.lane("lane1")
        interrupt = lane.get_toolhead_pre_sensor_state if sensor else None
        result: Dict[str, Any] = rig.unit._feed_to_head(connection_of(rig), lane, 0, budget,
                                                        interrupt, u1)
        return result

    @staticmethod
    def _staged(monkeypatch: pytest.MonkeyPatch, **values: Any) -> UnitRig:
        """A lane staged at the merger, whose retries pull back the whole 50 mm."""
        rig = make_unit(monkeypatch, values=values or None)
        rig.unit._set_strand(rig.lane("lane1"), "staged")
        rig.wire.pullback = {"polls": 1, "meters": 0.05, "present": None}
        return rig

    @staticmethod
    def _retry_line(fed: int, retry: int, reason: str = "buffer_limit", pct: int = 50,
                    retries: int = 2) -> Tuple[str, str]:
        return ("info", f"BMCU BMCU_1: feed of lane1 met resistance ({reason}, {pct}%) after "
                        f"{fed}mm short of the head sensor, pulling it back and feeding again "
                        f"(retry {retry} of {retries})")

    @staticmethod
    def _feeds(rig: UnitRig, message: int = MSG_FEED_DISTANCE) -> List[float]:
        return [struct.unpack("<BfBI", item[3])[1] for item in rig.wire.sent(message)]

    def test_a_feed_that_arrives_is_not_fed_again(self, monkeypatch: pytest.MonkeyPatch
                                                  ) -> None:
        rig = self._staged(monkeypatch)
        _script(rig, state=OP_STATE_ABORTED, reason=6, measured_mm=950.0)
        result = self._feed(rig)
        assert (result["reason"], result["measured_mm"]) == ("aborted", 950.0)
        assert [struct.unpack("<BfBI", item[3]) for item in rig.wire.sent(MSG_FEED_DISTANCE)] == [
            (0, 1000.0, 98, 100000)]
        assert _motions(rig) == []
        assert rig.logger.messages == []

    def test_resistance_short_of_the_sensor_is_pulled_back_and_fed_again(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._staged(monkeypatch)
        rig.lane("lane1").sensor_readings = [False, True]
        _script(rig, state=OP_STATE_FAILED, reason=BUFFER_LIMIT, measured_mm=97.0)
        _script(rig, state=OP_STATE_ABORTED, reason=6, measured_mm=850.0)
        result = self._feed(rig)
        # 97 fed, 50 pulled back, 850 fed
        assert (result["reason"], result["measured_mm"]) == ("aborted", pytest.approx(897.0))
        assert self._feeds(rig) == pytest.approx([1000.0, 953.0])
        assert _motions(rig) == [bytes([0, MOTION_PULL_BACK])]
        assert rig.logger.messages == [self._retry_line(97, 1)]

    def test_a_contact_stop_of_a_plain_head_is_fed_again_to_contact(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._staged(monkeypatch)
        rig.lane("lane1").sensor_readings = [False, True]
        _script(rig, reason=CONTACT, measured_mm=80.0)
        _script(rig, state=OP_STATE_ABORTED, reason=6, measured_mm=870.0)
        result = self._feed(rig, u1=False)
        assert result["measured_mm"] == pytest.approx(900.0)
        assert self._feeds(rig, MSG_FEED_TO_CONTACT) == pytest.approx([1000.0, 970.0])
        assert rig.logger.messages == [self._retry_line(80, 1, reason="contact")]

    def test_a_buffer_stop_with_the_sensor_reading_is_an_arrival(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._staged(monkeypatch)
        rig.lane("lane1").sensor = True
        _script(rig, state=OP_STATE_FAILED, reason=BUFFER_LIMIT, measured_mm=930.0)
        assert self._feed(rig)["measured_mm"] == 930.0
        assert len(rig.wire.sent(MSG_FEED_DISTANCE)) == 1
        assert _motions(rig) == []
        assert rig.logger.messages == []

    def test_without_a_sensor_contact_is_the_extruder(self, monkeypatch: pytest.MonkeyPatch
                                                      ) -> None:
        rig = self._staged(monkeypatch)
        _script(rig, reason=CONTACT, measured_mm=980.0)
        assert self._feed(rig, u1=False, sensor=False)["measured_mm"] == 980.0
        assert len(rig.wire.sent(MSG_FEED_TO_CONTACT)) == 1
        assert _motions(rig) == []

    def test_a_first_feed_that_barely_moved_is_pulled_back_and_fed_again(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._staged(monkeypatch)
        rig.lane("lane1").sensor_readings = [False, True]
        _script(rig, state=OP_STATE_FAILED, reason=BUFFER_LIMIT, measured_mm=4.0)
        _script(rig, state=OP_STATE_ABORTED, reason=6, measured_mm=200.0)
        result = self._feed(rig)
        # 4 fed, 50 pulled back, 200 fed
        assert result["measured_mm"] == pytest.approx(154.0)
        assert self._feeds(rig) == pytest.approx([1000.0, 1046.0])
        assert rig.logger.messages == [self._retry_line(4, 1)]

    def test_a_tip_left_behind_where_it_started_reports_no_distance(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._staged(monkeypatch, feed_retries=1)
        rig.lane("lane1").sensor_readings = [False]
        _script(rig, state=OP_STATE_FAILED, reason=BUFFER_LIMIT, measured_mm=4.0)
        _script(rig, state=OP_STATE_FAILED, reason=BUFFER_LIMIT, measured_mm=6.0)
        result = self._feed(rig)
        assert (result["reason"], result["measured_mm"]) == ("buffer_limit", 0.0)

    def test_three_attempts_in_all_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._staged(monkeypatch)
        rig.lane("lane1").sensor_readings = [False, False]
        for _ in range(3):
            _script(rig, state=OP_STATE_FAILED, reason=BUFFER_LIMIT, measured_mm=100.0)
        result = self._feed(rig)
        # 100, back 50, 100, back 50, 100
        assert (result["reason"], result["measured_mm"]) == ("buffer_limit",
                                                             pytest.approx(200.0))
        assert self._feeds(rig) == pytest.approx([1000.0, 950.0, 900.0])
        assert _motions(rig) == [bytes([0, MOTION_PULL_BACK])] * 2
        assert rig.logger.messages == [self._retry_line(100, 1), self._retry_line(150, 2)]

    def test_no_retries_configured(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._staged(monkeypatch, feed_retries=0)
        _script(rig, state=OP_STATE_FAILED, reason=BUFFER_LIMIT, measured_mm=97.0)
        assert self._feed(rig)["measured_mm"] == 97.0
        assert len(rig.wire.sent(MSG_FEED_DISTANCE)) == 1
        assert _motions(rig) == []
        assert rig.logger.messages == []

    def test_a_budget_used_up_is_not_fed_again(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._staged(monkeypatch)
        _script(rig, state=OP_STATE_FAILED, reason=BUFFER_LIMIT, measured_mm=996.0)
        assert self._feed(rig)["measured_mm"] == 996.0
        assert len(rig.wire.sent(MSG_FEED_DISTANCE)) == 1
        assert _motions(rig) == []

    @pytest.mark.parametrize("state, reason", [(OP_STATE_DONE, TARGET),
                                               (OP_STATE_FAILED, TIMEOUT)])
    def test_other_ends_are_not_fed_again(self, monkeypatch: pytest.MonkeyPatch, state: int,
                                          reason: int) -> None:
        rig = self._staged(monkeypatch)
        _script(rig, state=state, reason=reason, measured_mm=500.0)
        assert self._feed(rig)["measured_mm"] == 500.0
        assert len(rig.wire.sent(MSG_FEED_DISTANCE)) == 1
        assert _motions(rig) == []

    def test_a_pull_back_that_fails_ends_the_retries(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._staged(monkeypatch)
        rig.lane("lane1").sensor_readings = [False]
        _script(rig, state=OP_STATE_FAILED, reason=BUFFER_LIMIT, measured_mm=97.0)
        monkeypatch.setattr(rig.unit, "_retract_distance", Recorder(
            raises=BMCUError("BMCU BMCU_1: pull-back jammed")))
        result = self._feed(rig)
        assert (result["reason"], result["measured_mm"]) == ("buffer_limit", 97.0)
        assert len(rig.wire.sent(MSG_FEED_DISTANCE)) == 1
        assert rig.logger.messages == [
            self._retry_line(97, 1),
            ("info", "BMCU BMCU_1: no retry for lane1: BMCU BMCU_1: pull-back jammed")]


class TestAfcBMCURetractBeforeRetry:
    @staticmethod
    def _retract(rig: UnitRig, fed: float) -> Optional[float]:
        pulled: Optional[float] = rig.unit._retract_before_retry(
            connection_of(rig), rig.lane("lane1"), 0, fed)
        return pulled

    def test_a_tip_past_the_merger_is_pulled_back_50_mm(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._set_strand(rig.lane("lane1"), "staged")
        pull = Recorder(result={"buffer_pct": 50, "encoder_mm": 48.5})
        monkeypatch.setattr(rig.unit, "_retract_distance", pull)
        # even when this load fed less than that
        assert self._retract(rig, 4.0) == 48.5
        assert pull.calls == [((connection_of(rig), 0, 50.0), {"from_rest": True})]

    def test_a_tip_from_the_switch_is_pulled_back_no_more_than_it_was_fed(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        pull = Recorder(result={"buffer_pct": 50, "encoder_mm": 30.0})
        monkeypatch.setattr(rig.unit, "_retract_distance", pull)
        assert self._retract(rig, 30.0) == 30.0
        assert pull.calls[0][0][2] == 30.0

    def test_a_tip_from_the_switch_fed_far_is_pulled_back_50_mm(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        pull = Recorder(result={"buffer_pct": 50, "encoder_mm": 50.0})
        monkeypatch.setattr(rig.unit, "_retract_distance", pull)
        assert self._retract(rig, 400.0) == 50.0
        assert pull.calls[0][0][2] == 50.0

    def test_a_tip_from_the_switch_fed_under_the_least_pull_is_not_pulled_back(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        pull = Recorder()
        monkeypatch.setattr(rig.unit, "_retract_distance", pull)
        assert self._retract(rig, 9.9) == 0.0
        assert pull.calls == []

    def test_a_buffer_still_on_its_stop_does_not_hold_the_pull_back(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._set_strand(rig.lane("lane1"), "staged")
        monkeypatch.setattr(rig.unit, "_wait_unload_buffer_ready", Recorder(
            raises=BMCUError("BMCU BMCU_1: buffer stayed at 98% before the pull-back")))
        pull = Recorder(result={"buffer_pct": 50, "encoder_mm": 50.0})
        monkeypatch.setattr(rig.unit, "_retract_distance", pull)
        assert self._retract(rig, 100.0) == 50.0
        assert rig.logger.messages == []

    def test_a_failed_pull_back_means_no_retry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._set_strand(rig.lane("lane1"), "staged")
        monkeypatch.setattr(rig.unit, "_retract_distance", Recorder(
            raises=BMCUError("BMCU BMCU_1: pull-back jammed")))
        assert self._retract(rig, 100.0) is None
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: no retry for lane1: BMCU BMCU_1: pull-back jammed")]


class TestAfcBMCURecordShortFeed:
    def test_a_feed_that_moved_leaves_the_lane_unloaded(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        rig.unit._set_strand(lane, "staged")
        rig.unit._record_short_feed(lane, {"measured_mm": 97.0})
        assert rig.unit._strand_of(lane) == "unretracted"
        assert rig.wire.route[0] == ROUTE_LOADED
        assert rig.wire.motion[0] == MOTION_IDLE

    def test_a_feed_that_did_not_move_leaves_the_record(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        rig.unit._set_strand(lane, "staged")
        rig.unit._record_short_feed(lane, {"measured_mm": 4.9})
        assert rig.unit._strand_of(lane) == "staged"
        assert rig.wire.sent(MSG_MARK_LOADED) == []


class TestAfcBMCUPrinterSequences:
    """Two load sequences on a Snapmaker U1, end to end on the test firmware."""

    @staticmethod
    def _rig(monkeypatch: pytest.MonkeyPatch, **values: Any) -> Any:
        rig = make_unit(monkeypatch, values=values or None)
        rig.wire.feeds_begin_route_changes = True
        rig.wire.present = [1, 1, 1, 1]
        for lane in rig.lanes:
            lane.dist_hub = 1700.0
            lane.loaded_to_hub = True
        connection_of(rig).refresh()
        return rig

    def test_a_load_stopped_at_the_merger_loads_on_the_retry(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        lane = rig.lane("lane2")
        rig.unit._set_strand(lane, "staged")
        rig.afc.current_loading = "lane2"  # type: ignore[attr-defined]
        # the precheck, the retry's check, then the sensor reads the arrival
        lane.sensor_readings = [False, False, True]
        rig.wire.pullback = {"polls": 1, "meters": 0.05, "present": None}
        _script(rig, state=OP_STATE_FAILED, reason=BUFFER_LIMIT, measured_mm=97.0)
        _script(rig, state=OP_STATE_ABORTED, reason=6, measured_mm=820.0)
        assert _load(rig, "lane2") is True
        # (900 + 1700) * 1.1, then what is left after 97 fed and 50 pulled back
        assert [struct.unpack("<BfBI", item[3])[:2]
                for item in rig.wire.sent(MSG_FEED_TO_CONTACT)] == [
            (1, 2860.0), (1, pytest.approx(2813.0))]
        assert rig.errors() == []
        assert rig.wire.route[1] == ROUTE_LOADED
        assert ("info", "BMCU BMCU_1: feed of lane2 met resistance (buffer_limit, 50%) after "
                        "97mm short of the head sensor, pulling it back and feeding again "
                        "(retry 1 of 2)") in rig.logger.messages

    def test_a_load_that_cannot_pass_the_stop_fails_and_shows_the_lane_unloaded(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        lane = rig.lane("lane2")
        for other in ("lane3", "lane4"):
            rig.unit._set_strand(rig.lane(other), "staged")
        rig.unit._set_strand(lane, "staged")
        lane.sensor_readings = [False, False, False, False]
        rig.wire.pullback = {"polls": 1, "meters": 0.05, "present": None}
        _script(rig, state=OP_STATE_FAILED, reason=BUFFER_LIMIT, measured_mm=97.0)
        _script(rig, state=OP_STATE_FAILED, reason=BUFFER_LIMIT, measured_mm=52.0)
        _script(rig, state=OP_STATE_FAILED, reason=BUFFER_LIMIT, measured_mm=50.0)
        assert _load(rig, "lane2") is False
        # three attempts, each back to the same stop
        assert rig.errors() == [
            "BMCU feed for lane2 met resistance after 99mm before reaching the toolhead "
            "sensor, check the filament path between the BMCU and the toolhead"]
        # the status shows each lane where it is: lane1 at the unit, lane2 Unloaded in the
        # shared path, lane3 and lane4 at the merger
        assert [(channel["lane"], channel["strand"])
                for channel in rig.unit.get_status()["bmcu_channels"]] == [
            ("lane1", None), ("lane2", "unretracted"), ("lane3", "staged"),
            ("lane4", "staged")]
        assert rig.wire.route[1] == ROUTE_LOADED

    def test_a_lane_pushed_to_the_head_by_hand_loads_after_another_lanes_prep_move(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        lane1 = rig.lane("lane1")
        # lane1: pulled back and recorded pulled back by hand, then PREP's pull and push
        rig.unit._clear_records(lane1)
        rig.wire.pullback = {"polls": 1, "meters": 0.1, "present": None}
        _script(rig, reason=TARGET, measured_mm=100.0)
        monkeypatch.setattr(rig.unit, "_is_printing", lambda: False)
        rig.unit._move_lane(lane1, gcmd=GCMD)
        assert len(rig.wire.sent(MSG_FEED_DISTANCE)) == 1
        # the feed back began a route change; PREP commits the route as it was
        assert rig.wire.route[0] == ROUTE_EMPTY
        assert rig.unit.get_status()["bmcu_channels"][0]["strand"] is None
        # lane2's tip pushed to the head sensor by hand, then CHANGE_TOOL LANE=lane2
        # the pull finds it is lane2's, and the load feeds it to the head again
        _strand_at_head(rig, "lane2", "lane2", refeeds=True)
        rig.afc.current_loading = "lane2"  # type: ignore[attr-defined]
        rig.wire.received.clear()
        _script(rig, state=OP_STATE_ABORTED, reason=6, measured_mm=100.0)
        assert _load(rig, "lane2") is True
        assert rig.errors() == []
        assert len(rig.wire.sent(MSG_FEED_TO_CONTACT)) == 1
        assert ("raw", "lane2 was already at the head sensor of extruder; feeding it to the "
                       "head again") in rig.logger.messages

    def test_another_lanes_strand_at_the_head_is_found_retracted_and_the_load_goes_on(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The tubes were shortened: staging by the old dist_hub left lane4's tip at the head
        # sensor, recorded staged. Then lane2 is loaded.
        rig = self._rig(monkeypatch)
        rig.hub.afc_bowden_length = 20.0
        rig.unit._set_strand(rig.lane("lane4"), "staged")
        rig.unit._set_strand(rig.lane("lane2"), "staged")
        rig.afc.current_loading = "lane2"  # type: ignore[attr-defined]
        at_m = rig.wire.meters[3]
        arrived = {"lane2": False}
        rig.lane("lane2").get_toolhead_pre_sensor_state = (  # type: ignore[method-assign]
            lambda: rig.wire.meters[3] >= at_m or arrived["lane2"])

        def on_feed(op: Dict[str, Any]) -> None:
            # only lane2's feed to the head (FEED_TO_CONTACT) brings filament to the sensor
            if op["msg_type"] == MSG_FEED_TO_CONTACT:
                arrived["lane2"] = True
        rig.wire.on_op_start = on_feed
        rig.wire.pullback = {"polls": 1, "meters": 0.05, "present": None}
        for _ in range(3):
            _script(rig, reason=TARGET, measured_mm=50.0)        # the feeds back
        _script(rig, state=OP_STATE_ABORTED, reason=6, measured_mm=870.0)
        rig.wire.received.clear()
        assert _load(rig, "lane2") is True
        assert rig.errors() == []
        # lane2 first, then lane1 and lane3: pulled back, the sensor still read, fed back
        # what they moved; lane4's pull cleared it, and it went on to the merger
        assert [item[3][0] for item in rig.wire.sent(MSG_SET_MOTION)
                if item[3][1] == MOTION_PULL_BACK] == [1, 0, 2, 3, 3]
        assert [struct.unpack("<BfBI", item[3])[:2]
                for item in rig.wire.sent(MSG_FEED_DISTANCE)] == [
                    (1, 50.0), (0, 50.0), (2, 50.0)]
        assert len(rig.wire.sent(MSG_FEED_TO_CONTACT)) == 1
        assert rig.unit._strand_of(rig.lane("lane4")) == "staged"
        assert rig.wire.route == [ROUTE_EMPTY, ROUTE_LOADED, ROUTE_EMPTY, ROUTE_EMPTY]
        assert ("raw", "lane4, not lane2, was at the head sensor of extruder; retracting "
                       "lane4 to the merger") in rig.logger.messages

    def test_an_uncommitted_route_of_another_lane_does_not_hold_the_head(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        rig.wire.route[0] = ROUTE_UNCERTAIN
        connection_of(rig).refresh()
        _strand_at_head(rig, "lane2", "lane2", refeeds=True)
        rig.afc.current_loading = "lane2"  # type: ignore[attr-defined]
        _script(rig, state=OP_STATE_ABORTED, reason=6, measured_mm=100.0)
        assert _load(rig, "lane2") is True
        assert rig.errors() == []
        # lane1 was never pulled on: lane2's own pull cleared the sensor
        assert [item[3][0] for item in rig.wire.sent(MSG_SET_MOTION)
                if item[3][1] == MOTION_PULL_BACK] == [1]

    def test_filament_at_the_head_of_no_requested_lane_is_still_refused(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        lane2 = rig.lane("lane2")
        lane2.sensor = True
        rig.afc.current_loading = None  # type: ignore[attr-defined]
        rig.wire.pullback = {"polls": 1, "meters": 0.05, "present": None}
        for _ in range(4):
            _script(rig, reason=TARGET, measured_mm=50.0)
        assert _load(rig, "lane2") is False
        assert rig.errors() == [
            "The head sensor of extruder detects filament before lane2 loads, and it still "
            "does after each lane of BMCU_1 on that head was pulled back 50mm and fed back: no "
            "lane of this unit holds it. Take the filament out of the head by hand, then load "
            "lane2 again."]
        # every lane pulled back and fed back the same distance, lane2 first
        assert [item[3][0] for item in rig.wire.sent(MSG_SET_MOTION)
                if item[3][1] == MOTION_PULL_BACK] == [1, 0, 2, 3]
        assert [struct.unpack("<BfBI", item[3])[:2]
                for item in rig.wire.sent(MSG_FEED_DISTANCE)] == [
                    (1, 50.0), (0, 50.0), (2, 50.0), (3, 50.0)]
        assert rig.wire.route == [ROUTE_EMPTY] * 4

    def _prepped_unloaded(self, monkeypatch: pytest.MonkeyPatch, **values: Any) -> Any:
        """
        AFC's saved state has lane2 tool loaded in extruder (a TOOL_UNLOAD failed after its
        assist), the head sensor reads clear, lane3 and lane4 are at the merger; then PREP.
        """
        rig = self._rig(monkeypatch, **values)
        for other in ("lane3", "lane4"):
            rig.unit._set_strand(rig.lane(other), "staged")
        rig.wire.route[1] = ROUTE_LOADED
        rig.wire.motion[1] = MOTION_ON_USE
        connection_of(rig).refresh()
        lane2 = _in_tool(rig, "lane2")
        _afc_set_tool_unloaded(rig, lane2)
        rig.afc.current = "lane2"
        assert rig.unit.system_Test(lane2, 0.0, False, False, gcmd=GCMD) is True
        rig.afc.current = None
        rig.wire.received.clear()
        return rig

    def test_prep_shows_a_saved_load_with_a_clear_head_as_unloaded(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._prepped_unloaded(monkeypatch)
        lane2 = rig.lane("lane2")
        assert rig.errors() == []
        assert rig.afc.error.AFC_error.called is False
        assert (lane2.tool_loaded, lane2.extruder_obj.lane_loaded) == (False, None)
        assert (rig.wire.route[1], rig.wire.motion[1]) == (ROUTE_LOADED, MOTION_IDLE)
        assert [(channel["lane"], channel["strand"])
                for channel in rig.unit.get_status()["bmcu_channels"]] == [
            ("lane1", None), ("lane2", "unretracted"), ("lane3", "staged"),
            ("lane4", "staged")]
        assert ("raw", "lane2 was saved as loaded in extruder, but its head sensor reads no "
                       "filament: recorded Unloaded (out of the head, tip in the shared path); "
                       "its next load carries on from there, another lane's load retracts it "
                       "first") in rig.logger.messages

    def test_then_a_tool_change_to_that_lane_loads_it_from_where_it_is(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._prepped_unloaded(monkeypatch)
        rig.afc.current_loading = "lane2"  # type: ignore[attr-defined]
        rig.lane("lane2").sensor_readings = [False, True]
        _script(rig, state=OP_STATE_ABORTED, reason=6, measured_mm=850.0)
        assert _load(rig, "lane2") is True
        assert rig.errors() == []
        assert rig.afc.error.AFC_error.called is False
        # Unloaded: the whole budget, with no retract of the lane itself first
        assert [struct.unpack("<BfBI", item[3])[:2]
                for item in rig.wire.sent(MSG_FEED_TO_CONTACT)] == [(1, 2860.0)]
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert rig.wire.route[1] == ROUTE_LOADED

    def test_then_a_tool_change_to_another_lane_asks_to_retract_it(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._prepped_unloaded(monkeypatch)
        rig.afc.current_loading = "lane3"  # type: ignore[attr-defined]
        assert _load(rig, "lane3") is False
        assert rig.afc.error.AFC_error.call_args_list[0].args == (
            "BMCU BMCU_1: tip past the merger of lane2, retract before loading lane3 "
            "(see the prompt)",)
        assert ("raw", "// action:prompt_button Retract lane2 with the BMCU|AFC_BMCU_CLEAR_LANE "
                       "UNIT=BMCU_1 LANE=lane2 LOAD=lane3|primary") in rig.logger.messages
        assert rig.wire.sent(MSG_FEED_TO_CONTACT) == []
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []

    def test_then_a_tool_change_to_another_lane_retracts_it_first_in_unit_mode(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._prepped_unloaded(monkeypatch, lane_change_retract="unit")
        retracted: List[str] = []

        def retract(conn: Any, lane: Any) -> None:
            # the rewind sequence's end: the route committed clear, the tip at the merger
            retracted.append(lane.name)
            rig.wire.route[rig.unit._channel(lane)] = ROUTE_EMPTY
            rig.unit._set_strand(lane, "staged")

        monkeypatch.setattr(rig.unit, "_retract_lane", retract)
        rig.afc.current_loading = "lane3"  # type: ignore[attr-defined]
        rig.lane("lane3").sensor_readings = [False, True]
        _script(rig, state=OP_STATE_ABORTED, reason=6, measured_mm=850.0)
        assert _load(rig, "lane3") is True
        assert retracted == ["lane2"]
        assert rig.errors() == []
        assert len(rig.wire.sent(MSG_FEED_TO_CONTACT)) == 1


class TestAfcBMCURequireExclusiveRoute:
    def _occupy(self, rig: Any, channel: int, route: int = ROUTE_LOADED) -> None:
        rig.wire.route[channel] = route
        connection_of(rig).refresh()
        rig.wire.received.clear()

    def _run(self, rig: Any, name: str = "lane2") -> bool:
        lane = rig.lane(name)
        result: bool = rig.unit._require_exclusive_route(connection_of(rig), lane, rig.extruder,
                                                         rig.unit._channel(lane), gcmd=GCMD)
        return result

    def test_no_other_route_loaded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        assert self._run(rig) is True
        assert (rig.wire.received, rig.errors()) == ([], [])

    def test_its_own_route_loaded_is_not_a_conflict(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        self._occupy(rig, 1)
        assert self._run(rig) is True

    def test_a_route_to_another_head_is_not_counted(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.lane("lane1").extruder_obj = FakeExtruder(name="extruder3")
        self._occupy(rig, 0)
        assert self._run(rig) is True

    def test_a_lane_outside_the_channel_map_is_not_counted(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, lanes=(("lane2", 2),))
        stray = FakeLane("lane9", 9, rig.extruder, rig.hub)
        rig.unit.lanes["lane9"] = stray  # type: ignore[assignment]
        self._occupy(rig, 0)
        assert self._run(rig) is True

    @pytest.mark.parametrize("in_print, tail", [
        (False, ""), (True, "\nOnce cleared, click resume to continue printing")])
    def test_another_route_to_the_head_loaded_is_refused(
            self, monkeypatch: pytest.MonkeyPatch, in_print: bool, tail: str) -> None:
        rig = make_unit(monkeypatch)
        rig.afc.function.in_print.return_value = in_print
        self._occupy(rig, 0)
        assert self._run(rig) is False
        message = ("extruder is already occupied by lane1 (BMCU channel 1 reads LOADED); "
                   "unload that route before loading another lane.\nIts filament may still be "
                   "in the tube from an unload whose pull-back did not end.\n"
                   "To resolve, load lane1 with its own tool change (it feeds from where "
                   "it is), or eject it with LANE_UNLOAD LANE=lane1." + tail)
        rig.afc.error.handle_lane_failure.assert_called_once_with(rig.lane("lane2"), message,
                                                                 pause=in_print, gcmd=GCMD)
        assert rig.wire.received == []

    def test_every_occupying_route_is_named(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.route[0] = ROUTE_LOADED
        self._occupy(rig, 3)
        assert self._run(rig) is False
        assert rig.errors() == [
            "extruder is already occupied by lane1 (BMCU channel 1 reads LOADED), lane4 (BMCU "
            "channel 4 reads LOADED); unload that route before loading another lane.\nIts "
            "filament may still be in the tube from an unload whose pull-back did not end.\n"
            "To resolve, load lane1 with its own tool change (it "
            "feeds from where it is), or eject it with LANE_UNLOAD LANE=lane1.\nTo resolve, "
            "load lane4 with its own tool change (it feeds from where it is), or eject it with "
            "LANE_UNLOAD LANE=lane4."]

    def test_an_eject_of_the_occupying_lane_clears_it(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        self._occupy(rig, 0)
        # LANE_UNLOAD reaches eject_lane for a lane not in the toolhead (AFC.py:1514-1527)
        rig.wire.op_script = [{"state": OP_STATE_DONE, "reason": 1}]
        rig.unit.eject_lane(rig.lane("lane1"), gcmd=GCMD)
        assert rig.wire.route[0] == ROUTE_EMPTY
        # the BMCU sends its status on a route change (bmcu_protocol.cpp:1784-1796)
        push_status(rig)
        assert self._run(rig) is True

    def test_a_stock_load_refuses_before_it_feeds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A U1 head: no pin_tool_start, its own U1 sensor, reading clear
        rig = make_unit(monkeypatch, tool_start=None)
        rig.extruder.fila_tool_start = object()
        self._occupy(rig, 0)
        lane = rig.lane("lane2")
        rig.wire.op_script = [{"state": OP_STATE_DONE, "reason": 10, "measured_mm": 120.0}]
        assert rig.unit.unit_load_lane(lane, rig.extruder, gcmd=GCMD) is False
        assert rig.errors()[0].startswith("extruder is already occupied by lane1 (BMCU "
                                          "channel 1 reads LOADED)")
        assert (rig.wire.received, rig.afc.move_e_pos.calls) == ([], [])
        assert lane.status is None

    def test_filament_at_the_sensor_is_reported_first(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        self._occupy(rig, 0)
        lane = rig.lane("lane2")
        lane.sensor = True
        monkeypatch.setattr(rig.unit, "_find_head_strand", Recorder(result=None))
        assert rig.unit._load_inner(lane, rig.extruder, gcmd=GCMD) is False
        assert len(rig.errors()) == 1
        assert rig.errors()[0].startswith("The head sensor of extruder detects filament before "
                                          "lane2 loads, and it still does after each lane")


class _LoadPark:
    """A park detector that answers its states in order, then repeats the last."""

    def __init__(self, states: List[str]) -> None:
        self.states = list(states)
        self.reads = 0

    def get_park_detector_status(self) -> Dict[str, Any]:
        self.reads += 1
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return {"state": state} if state is not None else {}


class TestAfcBMCUClearToolheadSensor:
    def test_no_sensor_is_clear_without_a_look(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, tool_start=None)
        lane = rig.lane("lane1")
        lane.sensor_readings = [True]
        assert rig.unit._clear_toolhead_sensor(lane, rig.extruder, gcmd=GCMD) is True
        assert lane.sensor_readings == [True]
        assert rig.afc.move_e_pos.calls == []
        assert rig.logger.messages == []

    def test_a_clear_sensor_needs_no_retract(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        lane.sensor = False
        assert rig.unit._clear_toolhead_sensor(lane, rig.extruder, gcmd=GCMD) is True
        assert rig.afc.move_e_pos.calls == []
        assert rig.logger.messages == []
        assert _failures(rig) == []

    def test_extra_retracts_clear_the_sensor(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        lane.sensor_readings = [True, True, False]
        assert rig.unit._clear_toolhead_sensor(lane, rig.extruder, gcmd=GCMD) is True
        assert rig.afc.move_e_pos.calls == [
            ((-10.0, 25.0, "BMCU STN unload retry"), {"wait_tool": True}),
            ((-10.0, 25.0, "BMCU STN unload retry"), {"wait_tool": True}),
        ]
        assert rig.logger.messages == [
            ("info", "BMCU unload: toolhead sensor still triggered for lane1, extra retract 1/2"),
            ("info", "BMCU unload: toolhead sensor still triggered for lane1, extra retract 2/2")]
        assert _failures(rig) == []

    def test_a_sensor_that_stays_set_fails_after_the_attempts(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        lane.sensor = True
        rig.afc.function.in_print.return_value = True
        assert rig.unit._clear_toolhead_sensor(lane, rig.extruder, gcmd=GCMD) is False
        assert _failures(rig) == [(
            "filament of lane1 is still detected at the toolhead sensor after retracting "
            "tool_stn_unload (100mm) and 2 extra moves, the unload failed. Check the toolhead "
            "for a jam before resuming.", True)]
        assert len(rig.afc.move_e_pos.calls) == 2
        assert rig.logger.messages == [
            ("info", f"BMCU unload: toolhead sensor still triggered for lane1, extra retract "
                     f"{attempt}/2")
            for attempt in (1, 2)]

    @pytest.mark.parametrize("attempts", [0, None])
    def test_no_attempts_fails_at_once(self, monkeypatch: pytest.MonkeyPatch,
                                       attempts: Optional[int]) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        lane.sensor = True
        lane.tool_max_unload_attempts = attempts  # type: ignore[assignment]
        assert rig.unit._clear_toolhead_sensor(lane, rig.extruder, gcmd=GCMD) is False
        assert _failures(rig) == [(
            "filament of lane1 is still detected at the toolhead sensor after retracting "
            "tool_stn_unload (100mm) and 0 extra moves, the unload failed. Check the toolhead "
            "for a jam before resuming.", False)]
        assert rig.afc.move_e_pos.calls == []
        assert rig.logger.messages == []


def _types(rig: Any) -> List[int]:
    """
    :return list: the message ids the unit sent, in order
    """
    return [item[0] for item in rig.wire.received]


class TestAfcBMCUQueueSyncedRetract:
    def test_queues_the_extruders_move_and_notes_when_it_ends(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.buffer_pct[2] = 37
        connection_of(rig).refresh()
        # The move ends 2 s after the print time of now: 100mm at 25mm/s takes 4 s.
        rig.afc.toolhead.get_last_move_time.side_effect = [50.0]
        rig.afc.toolhead.mcu.estimated_print_time.side_effect = [48.0]
        now = rig.reactor.monotonic()
        move: Dict[str, float] = {}
        rig.unit._queue_synced_retract(connection_of(rig), 2, 100.0, 25.0, "my pull", move)
        assert move == {"end": 50.0}
        assert rig.afc.move_e_pos.calls == [
            ((-100.0, 25.0, "BMCU slaved pull"), {"wait_tool": False})]
        assert rig.afc.toolhead.get_last_move_time.call_count == 1
        assert rig.afc.toolhead.mcu.estimated_print_time.call_args_list[0][0][0] == now
        assert rig.afc.toolhead.wait_moves.call_count == 0
        assert rig.logger.messages == [
            ("debug", "BMCU BMCU_1: my pull: the BMCU's motor is driven, the extruder's "
                      "100mm move runs from -2.00s to +2.00s of now, buffer 37%")]

    def test_a_shorter_and_faster_move_starts_later(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        # 10mm at 40mm/s takes a quarter of a second.
        rig.afc.toolhead.get_last_move_time.side_effect = [61.5]
        rig.afc.toolhead.mcu.estimated_print_time.side_effect = [59.5]
        move = {"end": 3.0}
        rig.unit._queue_synced_retract(connection_of(rig), 0, 10.0, 40.0, "my pull", move)
        assert move == {"end": 61.5}
        assert rig.afc.move_e_pos.calls == [
            ((-10.0, 40.0, "BMCU slaved pull"), {"wait_tool": False})]
        assert rig.logger.messages == [
            ("debug", "BMCU BMCU_1: my pull: the BMCU's motor is driven, the extruder's "
                      "10mm move runs from +1.75s to +2.00s of now, buffer 50%")]


class TestAfcBMCUSyncedRetractEnded:
    def test_a_move_that_is_not_queued_has_not_ended(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        # Print times that would read as ended, were they looked at.
        rig.afc.toolhead.mcu.estimated_print_time.return_value = 99.0
        assert rig.unit._synced_retract_ended({}) is False
        assert rig.afc.toolhead.mcu.estimated_print_time.call_count == 0

    @pytest.mark.parametrize("print_time, ended", [(49.99, False), (50.0, True), (50.01, True)])
    def test_it_has_ended_once_the_print_time_reaches_its_end(
            self, monkeypatch: pytest.MonkeyPatch, print_time: float, ended: bool) -> None:
        rig = make_unit(monkeypatch)
        rig.afc.toolhead.mcu.estimated_print_time.return_value = print_time
        assert rig.unit._synced_retract_ended({"end": 50.0}) is ended
        assert rig.afc.toolhead.mcu.estimated_print_time.call_args_list == [
            ((rig.reactor.monotonic(),), {})]
        assert rig.logger.messages == []


def _moving_toolhead(rig: UnitRig) -> Recorder:
    """
    Make the rig's toolhead keep time: its print time is the reactor's clock less 100, and
    an extruder move queued through move_e_pos ends its length over its speed later.

    :param rig: the unit rig
    :return Recorder: the recorder of the move_e_pos calls
    """
    record = rig.afc.move_e_pos
    last = [0.0]

    def move(distance: float, speed: float, *args: Any, **kwargs: Any) -> None:
        record(distance, speed, *args, **kwargs)
        last[0] = rig.reactor.monotonic() - 100.0 + abs(distance) / speed
    rig.afc.move_e_pos = move
    rig.afc.toolhead.get_last_move_time.side_effect = lambda: last[0]
    rig.afc.toolhead.mcu.estimated_print_time.side_effect = lambda clock: clock - 100.0
    return record  # type: ignore[no-any-return]


def _runtime_frames(rig: UnitRig) -> List[Tuple[float, float, List[float]]]:
    """
    :return list: per RUNTIME_SYNC frame, the pull speed, the pull speed near the end and
        the four pull-back lengths in mm
    """
    frames = []
    for payload in rig.wire.runtime_payloads:
        values = struct.unpack("<14f3B4B", payload)
        frames.append((values[2], values[3], [round(v * 1000.0, 3) for v in values[6:10]]))
    return frames


class TestAfcBMCUSlavedPull:
    RESULT = {"buffer_pct": 40, "encoder_mm": 98.0, "held_s": 0.5}

    def test_the_bmcu_pulls_the_moves_length_and_a_margin_at_its_speed(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        conn = connection_of(rig)
        waited: List[int] = []

        def retract(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            waited.append(rig.afc.toolhead.wait_moves.call_count)
            calls.append((args, kwargs))
            return dict(self.RESULT)
        calls: List[Any] = []
        monkeypatch.setattr(rig.unit, "_retract_distance", retract)
        assert rig.unit._slaved_pull(conn, 2, 100.0, 25.0, "my pull", 1.25) == self.RESULT
        # The queue is emptied before the pull starts, and the extruder's move waited out.
        assert waited == [1]
        assert rig.afc.toolhead.wait_moves.call_count == 2
        assert len(calls) == 1
        args, kwargs = calls[0]
        # The extruder's 100mm and the 40mm margin.
        assert args == (conn, 2, 140.0)
        stop_when, on_drive = kwargs.pop("stop_when"), kwargs.pop("on_drive")
        assert kwargs == {"from_rest": True, "pull_speed": 25.0, "limit_pct": 5,
                          "trace": "my pull", "held_s": 1.25}
        assert stop_when.func == rig.unit._synced_retract_ended
        assert stop_when.args == ({},)
        assert on_drive.func == rig.unit._queue_synced_retract
        assert on_drive.args == (conn, 2, 100.0, 25.0, "my pull", {})
        # The move the pull is ended by is the one the drive queues.
        assert on_drive.args[5] is stop_when.args[0]
        assert rig.afc.move_e_pos.calls == []
        assert rig.logger.messages == []

    def test_the_extruders_move_is_waited_out_when_the_pull_fails(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        waited: List[int] = []

        def retract(*_args: Any, **_kwargs: Any) -> Dict[str, Any]:
            waited.append(rig.afc.toolhead.wait_moves.call_count)
            raise BMCUError("held")
        monkeypatch.setattr(rig.unit, "_retract_distance", retract)
        with pytest.raises(BMCUError, match="^held$"):
            rig.unit._slaved_pull(connection_of(rig), 0, 100.0, 25.0, "my pull", 0.0)
        assert waited == [1]
        assert rig.afc.toolhead.wait_moves.call_count == 2

    def test_the_pull_is_ended_when_the_extruders_move_has_run(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.runtime_payloads.clear()
        # A pull-back that would never end by itself.
        rig.wire.pullback = None
        _driven(rig)
        moves = _moving_toolhead(rig)
        start = rig.reactor.monotonic()
        result = rig.unit._slaved_pull(connection_of(rig), 0, 30.0, 20.0, "my pull", 0.0)
        assert result == {"buffer_pct": 50, "encoder_mm": 0.0, "held_s": 0.0}
        assert moves.calls == [((-30.0, 20.0, "BMCU slaved pull"), {"wait_tool": False})]
        # 30mm at 20mm/s, queued on the first frame: stopped a second and a half later,
        # on that poll or the one after it.
        assert 1.49 < rig.reactor.monotonic() - start < 1.61
        assert _motions(rig) == [bytes([0, MOTION_PULL_BACK]), bytes([0, MOTION_IDLE])]
        # 70mm for the BMCU at the move's speed over its whole length, then the configured
        # length and speeds again.
        assert _runtime_frames(rig) == [(20.0, 20.0, [70.0, 200.0, 200.0, 200.0]),
                                        (80.0, 12.0, [200.0] * 4)]
        assert rig.afc.toolhead.wait_moves.call_count == 2
        assert rig.logger.messages[:2] == [
            ("debug", f"BMCU BMCU_1: my pull: +0.00s pull_back buf 50% pwm {DRIVEN_PWM} pulled "
                      "0.0mm"),
            ("debug", "BMCU BMCU_1: my pull: the BMCU's motor is driven, the extruder's 30mm "
                      "move runs from +0.00s to +1.50s of now, buffer 50%")]
        frame = re.compile(r"BMCU BMCU_1: my pull: \+\d\.\d\ds pull_back buf 50% pwm "
                           rf"{DRIVEN_PWM} pulled 0\.0mm")
        later = rig.logger.messages[2:]
        assert len(later) >= 5
        assert all(level == "debug" and frame.fullmatch(text) for level, text in later)

    def test_a_motor_that_is_never_driven_queues_no_move_and_the_pull_runs_out(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 4, "meters": 0.0, "present": None}
        # The firmware's hold PWM, with an odometer that does not move.
        rig.wire.pwm = [500] * 4
        moves = _moving_toolhead(rig)
        result = rig.unit._slaved_pull(connection_of(rig), 0, 30.0, 20.0, "my pull", 0.0)
        assert result == {"buffer_pct": 50, "encoder_mm": 0.0, "held_s": 0.0}
        assert moves.calls == []
        assert rig.afc.toolhead.get_last_move_time.call_count == 0
        # Ended by the firmware, not stopped.
        assert _motions(rig) == [bytes([0, MOTION_PULL_BACK])]
        assert rig.afc.toolhead.wait_moves.call_count == 2


def _slaved_stub(rig: UnitRig, monkeypatch: pytest.MonkeyPatch,
                 results: List[Any]) -> List[Tuple[Any, ...]]:
    """
    Stand in for _slaved_pull: each call takes the next result, raising it when it is an
    error, and the last one answers every call after it.

    :param rig: the unit rig
    :param monkeypatch: pytest monkeypatch
    :param results: _pull_back results or errors, in order
    :return list: the arguments of every call, filled as they come
    """
    calls: List[Tuple[Any, ...]] = []

    def pull(*args: Any) -> Dict[str, Any]:
        calls.append(args)
        result = results.pop(0) if len(results) > 1 else results[0]
        if isinstance(result, Exception):
            raise result
        return dict(result)
    monkeypatch.setattr(rig.unit, "_slaved_pull", pull)
    return calls


def _pulled(encoder_mm: float, buffer_pct: int = 40, held_s: float = 0.0) -> Dict[str, Any]:
    """
    :return dict: a pull-back result
    """
    return {"buffer_pct": buffer_pct, "encoder_mm": encoder_mm, "held_s": held_s}


class TestAfcBMCUU1UnloadHead:
    HELD = (". The filament is held in the head: release the extruder's tension arm and pull "
            "it out by hand, then unload lane1 again")
    EXTRA = "BMCU unload: toolhead sensor still triggered for lane1, extra retract {}/{}"

    @staticmethod
    def _unload(rig: UnitRig, lane: str = "lane1", channel: int = 0) -> Optional[str]:
        return rig.unit._u1_unload_head(connection_of(rig), rig.lane(lane), rig.extruder,
                                        channel)

    def test_one_pull_of_tool_stn_unload_at_the_unload_speed_clears_the_head(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        calls = _slaved_stub(rig, monkeypatch, [_pulled(98.4)])
        ready = Recorder(result=50)
        monkeypatch.setattr(rig.unit, "_wait_unload_buffer_ready", ready)
        conn = connection_of(rig)
        assert self._unload(rig) is None
        assert ready.calls == [((conn, 0), {})]
        assert calls == [(conn, 0, 100.0, 25.0, "slaved pull of lane1 1", 0.0)]
        assert rig.logger.messages == [
            ("debug", "BMCU BMCU_1: slaved pull of lane1 1: the BMCU pulled 98.4mm, buffer 40%"),
            ("info", "BMCU BMCU_1: lane1 is out of the head after a 98mm pull-back with the "
                     "extruder")]

    def test_uses_the_given_lane_and_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        calls = _slaved_stub(rig, monkeypatch, [_pulled(100.0, 61)])
        assert self._unload(rig, "lane3", 2) is None
        assert calls == [(connection_of(rig), 2, 100.0, 25.0, "slaved pull of lane3 1", 0.0)]
        assert rig.logger.messages == [
            ("debug", "BMCU BMCU_1: slaved pull of lane3 1: the BMCU pulled 100.0mm, buffer "
                      "61%"),
            ("info", "BMCU BMCU_1: lane3 is out of the head after a 100mm pull-back with the "
                     "extruder")]

    @pytest.mark.parametrize("unload_speed, pulled_at", [
        (5.0, 10.0), (10.0, 10.0), (12.5, 12.5), (40.0, 40.0), (100.0, 40.0)])
    def test_the_speed_is_held_within_what_the_firmware_takes(
            self, monkeypatch: pytest.MonkeyPatch, unload_speed: float,
            pulled_at: float) -> None:
        rig = make_unit(monkeypatch)
        calls = _slaved_stub(rig, monkeypatch, [_pulled(100.0)])
        rig.extruder.tool_unload_speed = unload_speed
        assert self._unload(rig) is None
        assert [call[3] for call in calls] == [pulled_at]

    def test_a_sensor_still_reading_gets_short_extra_pulls_until_it_clears(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        calls = _slaved_stub(rig, monkeypatch, [_pulled(97.0, 30), _pulled(9.0, 31),
                                                _pulled(10.4, 32)])
        ready = Recorder(result=50)
        monkeypatch.setattr(rig.unit, "_wait_unload_buffer_ready", ready)
        lane = rig.lane("lane1")
        lane.sensor_readings = [True, True, False]
        conn = connection_of(rig)
        assert self._unload(rig) is None
        assert lane.sensor_readings == []
        assert ready.call_count == 3
        # tool_stn_unload, then the lane's short_move_dis.
        assert calls == [(conn, 0, 100.0, 25.0, "slaved pull of lane1 1", 0.0),
                         (conn, 0, 10.0, 25.0, "slaved pull of lane1 2", 0.0),
                         (conn, 0, 10.0, 25.0, "slaved pull of lane1 3", 0.0)]
        assert rig.logger.messages == [
            ("debug", "BMCU BMCU_1: slaved pull of lane1 1: the BMCU pulled 97.0mm, buffer 30%"),
            ("info", self.EXTRA.format(1, 2)),
            ("debug", "BMCU BMCU_1: slaved pull of lane1 2: the BMCU pulled 9.0mm, buffer 31%"),
            ("info", self.EXTRA.format(2, 2)),
            ("debug", "BMCU BMCU_1: slaved pull of lane1 3: the BMCU pulled 10.4mm, buffer 32%"),
            ("info", "BMCU BMCU_1: lane1 is out of the head after a 116mm pull-back with the "
                     "extruder")]

    def test_a_sensor_still_reading_after_every_extra_pull_fails_the_unload(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        calls = _slaved_stub(rig, monkeypatch, [_pulled(100.0), _pulled(10.0), _pulled(8.0)])
        lane = rig.lane("lane1")
        lane.sensor = True
        assert self._unload(rig) == (
            "filament of lane1 is still detected at the toolhead sensor after retracting "
            "tool_stn_unload (100mm) and 2 extra moves, a 118mm pull-back with the extruder, "
            "the unload failed. Check the toolhead for a jam before resuming.")
        assert [call[2] for call in calls] == [100.0, 10.0, 10.0]
        assert rig.logger.messages == [
            ("debug", "BMCU BMCU_1: slaved pull of lane1 1: the BMCU pulled 100.0mm, buffer "
                      "40%"),
            ("info", self.EXTRA.format(1, 2)),
            ("debug", "BMCU BMCU_1: slaved pull of lane1 2: the BMCU pulled 10.0mm, buffer 40%"),
            ("info", self.EXTRA.format(2, 2)),
            ("debug", "BMCU BMCU_1: slaved pull of lane1 3: the BMCU pulled 8.0mm, buffer 40%")]

    def test_the_lanes_own_number_of_extra_pulls_is_made(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        calls = _slaved_stub(rig, monkeypatch, [_pulled(100.0), _pulled(10.0)])
        lane = rig.lane("lane1")
        lane.sensor = True
        lane.tool_max_unload_attempts = 1
        assert self._unload(rig) == (
            "filament of lane1 is still detected at the toolhead sensor after retracting "
            "tool_stn_unload (100mm) and 1 extra moves, a 110mm pull-back with the extruder, "
            "the unload failed. Check the toolhead for a jam before resuming.")
        assert len(calls) == 2
        assert [item for item in rig.logger.messages if item[0] == "info"] == [
            ("info", self.EXTRA.format(1, 1))]

    @pytest.mark.parametrize("attempts", [None, 0])
    def test_no_extra_attempts_fails_after_the_one_pull(
            self, monkeypatch: pytest.MonkeyPatch, attempts: Optional[int]) -> None:
        rig = make_unit(monkeypatch)
        calls = _slaved_stub(rig, monkeypatch, [_pulled(100.0)])
        lane = rig.lane("lane1")
        lane.sensor = True
        lane.tool_max_unload_attempts = attempts  # type: ignore[assignment]
        assert self._unload(rig) == (
            "filament of lane1 is still detected at the toolhead sensor after retracting "
            "tool_stn_unload (100mm) and 0 extra moves, a 100mm pull-back with the extruder, "
            "the unload failed. Check the toolhead for a jam before resuming.")
        assert len(calls) == 1
        assert rig.logger.messages == [
            ("debug", "BMCU BMCU_1: slaved pull of lane1 1: the BMCU pulled 100.0mm, buffer "
                      "40%")]

    def test_the_time_held_at_the_limit_is_carried_from_pull_to_pull(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        calls = _slaved_stub(rig, monkeypatch, [_pulled(100.0, 1, held_s=1.5),
                                                _pulled(10.0, 40, held_s=0.0),
                                                _pulled(10.0, 40, held_s=0.25)])
        lane = rig.lane("lane1")
        lane.sensor = True
        assert self._unload(rig) is not None
        # What each pull ended with goes into the next, also when it ended free.
        assert [call[5] for call in calls] == [0.0, 1.5, 0.0]

    def test_no_tool_stn_unload_makes_no_first_pull(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        calls = _slaved_stub(rig, monkeypatch, [_pulled(100.0)])
        ready = Recorder(result=50)
        monkeypatch.setattr(rig.unit, "_wait_unload_buffer_ready", ready)
        rig.extruder.tool_stn_unload = 0
        assert self._unload(rig) is None
        assert calls == []
        assert ready.calls == []
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: lane1 is out of the head after a 0mm pull-back with the "
                     "extruder")]

    def test_no_tool_stn_unload_still_makes_the_extra_pulls(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        calls = _slaved_stub(rig, monkeypatch, [_pulled(10.0)])
        rig.extruder.tool_stn_unload = 0
        lane = rig.lane("lane1")
        lane.sensor_readings = [True, False]
        assert self._unload(rig) is None
        assert calls == [(connection_of(rig), 0, 10.0, 25.0, "slaved pull of lane1 2", 0.0)]
        assert rig.logger.messages == [
            ("info", self.EXTRA.format(1, 2)),
            ("debug", "BMCU BMCU_1: slaved pull of lane1 2: the BMCU pulled 10.0mm, buffer 40%"),
            ("info", "BMCU BMCU_1: lane1 is out of the head after a 10mm pull-back with the "
                     "extruder")]

    def test_no_short_move_dis_only_reads_the_sensor_again(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        calls = _slaved_stub(rig, monkeypatch, [_pulled(100.0)])
        lane = rig.lane("lane1")
        lane.short_move_dis = 0.0
        lane.sensor_readings = [True, True, False]
        assert self._unload(rig) is None
        assert [call[2] for call in calls] == [100.0]
        assert rig.logger.messages == [
            ("debug", "BMCU BMCU_1: slaved pull of lane1 1: the BMCU pulled 100.0mm, buffer "
                      "40%"),
            ("info", self.EXTRA.format(1, 2)),
            ("info", self.EXTRA.format(2, 2)),
            ("info", "BMCU BMCU_1: lane1 is out of the head after a 100mm pull-back with the "
                     "extruder")]

    def test_no_pull_is_under_the_firmwares_shortest(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        calls = _slaved_stub(rig, monkeypatch, [_pulled(10.0)])
        rig.extruder.tool_stn_unload = 4.0
        lane = rig.lane("lane1")
        lane.short_move_dis = 3.0
        lane.tool_max_unload_attempts = 1
        lane.sensor = True
        # The message names the configured length, not what was pulled for it.
        assert self._unload(rig) == (
            "filament of lane1 is still detected at the toolhead sensor after retracting "
            "tool_stn_unload (4mm) and 1 extra moves, a 20mm pull-back with the extruder, "
            "the unload failed. Check the toolhead for a jam before resuming.")
        assert [call[2] for call in calls] == [10.0, 10.0]

    def test_a_pull_that_fails_fails_the_unload(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        calls = _slaved_stub(rig, monkeypatch, [_pulled(100.0), BMCUError("held at 3%")])
        lane = rig.lane("lane1")
        lane.sensor_readings = [True, False]
        assert self._unload(rig) == (
            "BMCU pull-back of lane1 out of the U1 head with the extruder failed: held at 3%"
            + self.HELD)
        assert len(calls) == 2
        # The sensor is not read again after the failed pull.
        assert lane.sensor_readings == [False]
        assert rig.logger.messages == [
            ("debug", "BMCU BMCU_1: slaved pull of lane1 1: the BMCU pulled 100.0mm, buffer "
                      "40%"),
            ("info", self.EXTRA.format(1, 2))]

    def test_a_buffer_at_a_stop_before_the_pull_fails(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.buffer_pct[0] = 0
        connection_of(rig).refresh()
        lane = rig.lane("lane1")
        lane.sensor = True
        assert self._unload(rig) == (
            "BMCU pull-back of lane1 out of the U1 head with the extruder failed: BMCU "
            "BMCU_1: buffer stayed at 0% before the pull-back" + self.HELD)
        assert rig.wire.sent(MSG_SET_MOTION) == []
        assert rig.afc.move_e_pos.calls == []
        assert rig.afc.toolhead.wait_moves.call_count == 0
        assert rig.logger.messages == []

    def test_the_extruder_and_the_bmcu_take_the_strand_out_together(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.runtime_payloads.clear()
        rig.wire.pullback = None
        _driven(rig)
        lane = rig.lane("lane1")
        assert self._unload(rig) is None
        assert rig.afc.move_e_pos.calls == [
            ((-100.0, 25.0, "BMCU slaved pull"), {"wait_tool": False})]
        assert rig.afc.toolhead.wait_moves.call_count == 2
        assert rig.afc.toolhead.get_last_move_time.call_count == 1
        assert _last_motion(rig) == bytes([0, MOTION_IDLE])
        # The move's length and its margin at the extruder's speed over the whole length,
        # then the configured length and speeds again.
        assert _runtime_frames(rig) == [(25.0, 25.0, [140.0, 200.0, 200.0, 200.0]),
                                        (80.0, 12.0, [200.0] * 4)]
        # The extruder's move is queued after the frame that shows the BMCU's motor driven.
        assert rig.logger.messages == [
            _trace_frame(1, "0.00", "pull_back", "0.0", pwm=DRIVEN_PWM), _trace_driven(1),
            _trace_frame(1, "0.10", "pull_back", "0.0", pwm=DRIVEN_PWM), _trace_end(1, "0.0"),
            ("info", "BMCU BMCU_1: lane1 is out of the head after a 0mm pull-back with the "
                     "extruder")]
        assert lane.sensor is False

    def test_the_extruder_stays_still_while_the_bmcus_motor_is_not_driven(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = {"polls": 2, "meters": 0.0, "present": None}
        # The firmware's hold PWM, with an odometer that does not move.
        rig.wire.pwm = [500] * 4
        assert self._unload(rig) is None
        assert rig.afc.move_e_pos.calls == []
        assert rig.afc.toolhead.get_last_move_time.call_count == 0
        assert rig.afc.toolhead.wait_moves.call_count == 2
        assert rig.logger.messages == [
            _trace_frame(1, "0.00", "pull_back", "0.0", pwm=500),
            _trace_frame(1, "0.10", "idle", "0.0", pwm=500), _trace_end(1, "0.0"),
            ("info", "BMCU BMCU_1: lane1 is out of the head after a 0mm pull-back with the "
                     "extruder")]

    def test_a_buffer_under_the_limit_fails_the_unload(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.pullback = None
        rig.wire.pullback_buffer = [4] * 60
        _driven(rig)
        moves = _moving_toolhead(rig)
        lane = rig.lane("lane1")
        lane.sensor = True
        message = self._unload(rig)
        assert message is not None
        assert re.fullmatch(
            r"BMCU pull-back of lane1 out of the U1 head with the extruder failed: BMCU "
            r"BMCU_1: pull-back was held at the buffer limit for 2\.\ds, at 4% after 0mm "
            r"\(motors stopped\)" + re.escape(self.HELD), message)
        assert _last_motion(rig) == bytes([0, MOTION_IDLE])
        # The extruder's one move is waited out before the failure is reported.
        assert len(moves.calls) == 1
        assert rig.afc.toolhead.wait_moves.call_count == 2
        assert rig.logger.messages[:2] == [
            _trace_frame(1, "0.00", "pull_back", "0.0", buf=4, pwm=DRIVEN_PWM),
            _trace_driven(1, runs="+0.00s to +4.00s", buf=4)]
        # Then only the frames of the two seconds the buffer stayed at the limit.
        frame = re.compile(r"BMCU BMCU_1: slaved pull of lane1 1: \+\d\.\d\ds pull_back "
                           rf"buf 4% pwm {DRIVEN_PWM} pulled 0\.0mm")
        later = rig.logger.messages[2:]
        assert len(later) >= 10
        assert all(level == "debug" and frame.fullmatch(text) for level, text in later)

    def test_a_strand_held_through_the_pulls_fails_once_the_time_adds_up(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        # Each pull ends with the buffer at the limit for under PULL_HELD_S, and the buffer
        # springs back while the motor rests between them.
        rig.wire.pullback = {"polls": 9, "meters": 0.02, "present": None}
        rig.wire.pullback_buffer = ([36, 36] + [1] * 7) * 3
        _driven(rig)

        def rested(_conn: Any, channel: int) -> int:
            rig.wire.buffer_pct[channel] = 36
            return 36
        monkeypatch.setattr(rig.unit, "_wait_unload_buffer_ready", rested)
        # Moves that have not run when the firmware ends each pull.
        rig.afc.toolhead.get_last_move_time.return_value = 1000.0
        rig.afc.toolhead.mcu.estimated_print_time.return_value = 0.0
        lane = rig.lane("lane1")
        lane.sensor = True
        message = self._unload(rig)
        assert message is not None
        assert re.fullmatch(
            r"BMCU pull-back of lane1 out of the U1 head with the extruder failed: BMCU "
            r"BMCU_1: pull-back was held at the buffer limit for 2\.\ds, at 1% after "
            r"\d+mm \(motors stopped\)" + re.escape(self.HELD), message)
        # Stopped in the second pull, the first extra one, not after all three.
        assert [call[0][0] for call in rig.afc.move_e_pos.calls] == [-100.0, -10.0]
        assert rig.afc.toolhead.wait_moves.call_count == 4
        assert _last_motion(rig) == bytes([0, MOTION_IDLE])
        ends = [text for _level, text in rig.logger.messages if "the BMCU pulled" in text]
        assert ends == ["BMCU BMCU_1: slaved pull of lane1 1: the BMCU pulled 20.0mm, "
                        "buffer 1%"]

    def test_the_pull_counts_from_its_own_start_after_the_assist(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The firmware takes what a channel moved in BEFORE_PULL_BACK off the pull-back
        # that follows it, so the channel is stopped first.
        rig = make_unit(monkeypatch)
        rig.wire.motion[0] = MOTION_BEFORE_PULL_BACK
        rig.wire.received.clear()
        assert self._unload(rig) is None
        assert _motions(rig)[:2] == [bytes([0, MOTION_IDLE]), bytes([0, MOTION_PULL_BACK])]


class TestAfcBMCURetractFromHead:
    @staticmethod
    def _retract(rig: UnitRig, lane: str = "lane1", channel: int = 0) -> Optional[str]:
        return rig.unit._retract_from_head(connection_of(rig), rig.lane(lane), channel)

    def test_the_tip_is_pulled_back_unload_head_retract(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        delta = _delta(rig)
        ready = Recorder(result=50)
        retracts = Recorder(result={"buffer_pct": 50, "encoder_mm": 98.6, "held_s": 0.0})
        monkeypatch.setattr(rig.unit, "_wait_unload_buffer_ready", ready)
        monkeypatch.setattr(rig.unit, "_retract_distance", retracts)
        conn = connection_of(rig)
        assert self._retract(rig) is None
        assert ready.calls == [((conn, 0), {})]
        assert retracts.calls == [((conn, 0, 100.0), {"from_rest": True})]
        assert delta.logged == ["BMCU unload: pulled lane1 back 99mm from the head"]
        assert rig.logger.messages == []

    def test_a_configured_length_on_the_given_channel(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"unload_head_retract": 60.0})
        delta = _delta(rig)
        rig.wire.runtime_payloads.clear()
        rig.wire.pullback = {"polls": 1, "meters": 0.06, "present": None}
        assert self._retract(rig, "lane3", 2) is None
        assert rig.wire.runtime_payloads[0] == default_runtime_payload_for(60.0, 2)[0]
        assert _motions(rig) == [bytes([2, MOTION_PULL_BACK])]
        assert delta.logged == ["BMCU unload: pulled lane3 back 60mm from the head"]

    def test_zero_pulls_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"unload_head_retract": 0.0})
        delta = _delta(rig)
        # A buffer at a stop, which a pull-back would wait on and fail.
        rig.wire.buffer_pct[0] = 0
        connection_of(rig).refresh()
        rig.wire.received.clear()
        assert self._retract(rig) is None
        assert rig.wire.received == []
        assert delta.logged == []
        assert rig.logger.messages == []

    def test_a_buffer_at_a_stop_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        delta = _delta(rig)
        rig.wire.buffer_pct[0] = 0
        connection_of(rig).refresh()
        assert self._retract(rig) == (
            "BMCU pull-back of lane1 from the head failed: BMCU BMCU_1: buffer stayed at 0% "
            "before the pull-back")
        assert rig.wire.sent(MSG_SET_MOTION) == []
        assert delta.logged == []

    def test_a_failed_pull_back_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        delta = _delta(rig)
        monkeypatch.setattr(rig.unit, "_retract_distance", Recorder(raises=BMCUError("jammed")))
        assert self._retract(rig) == "BMCU pull-back of lane1 from the head failed: jammed"
        assert delta.logged == []
        assert rig.logger.messages == []


class TestAfcBMCUWaitHeadParked:
    def test_no_detector_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        assert rig.unit._wait_head_parked(rig.extruder) == (
            "BMCU BMCU_1: extruder has no park detector to confirm its park")
        assert rig.reactor.pauses == []

    def test_a_detector_without_a_status_call_fails(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.extruder.park_detector_obj = types.SimpleNamespace()
        assert rig.unit._wait_head_parked(rig.extruder) == (
            "BMCU BMCU_1: extruder has no park detector to confirm its park")

    @pytest.mark.parametrize("state", ["PARKED", "parked", "Parked"])
    def test_a_parked_head_returns_at_once(self, monkeypatch: pytest.MonkeyPatch,
                                           state: str) -> None:
        rig = make_unit(monkeypatch)
        detector = _LoadPark([state])
        rig.extruder.park_detector_obj = detector
        assert rig.unit._wait_head_parked(rig.extruder) is None
        assert detector.reads == 1
        assert rig.reactor.pauses == []
        assert rig.logger.messages == []

    def test_polls_until_the_head_parks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        detector = _LoadPark(["MOVING", "ACTIVATE", "PARKED"])
        rig.extruder.park_detector_obj = detector
        assert rig.unit._wait_head_parked(rig.extruder) is None
        assert detector.reads == 3
        assert rig.reactor.pauses == pytest.approx([100.05, 100.1])

    def test_a_head_that_never_parks_fails_with_its_state(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"u1_prestage_park_timeout": 0.2})
        rig.extruder.park_detector_obj = _LoadPark(["activate"])
        assert rig.unit._wait_head_parked(rig.extruder) == (
            "BMCU BMCU_1: extruder did not read PARKED within 0.2s (state ACTIVATE)")
        assert rig.reactor.monotonic() == pytest.approx(100.2)
        assert rig.reactor.pauses[-1] == pytest.approx(100.2)

    def test_a_zero_timeout_fails_without_waiting(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"u1_prestage_park_timeout": 0.0})
        detector = _LoadPark(["ACTIVATE"])
        rig.extruder.park_detector_obj = detector
        assert rig.unit._wait_head_parked(rig.extruder) == (
            "BMCU BMCU_1: extruder did not read PARKED within 0.0s (state ACTIVATE)")
        assert detector.reads == 1
        assert rig.reactor.pauses == []


class TestAfcBMCUParkHead:
    def test_no_unselect_macro_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        scripts: List[str] = []
        rig.unit.gcode.run_script_from_command = scripts.append  # type: ignore[method-assign]
        assert rig.unit._park_head(rig.extruder, gcmd=GCMD) == (
            "BMCU BMCU_1: extruder has no custom_unselect to park it before the pull-back")
        assert scripts == []

    def test_runs_the_macro_then_m400_and_waits_for_the_park(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.extruder.custom_unselect = "PARK_EXTRUDER0"
        rig.extruder.park_detector_obj = _LoadPark(["MOVING", "PARKED"])
        scripts: List[str] = []
        rig.unit.gcode.run_script_from_command = scripts.append  # type: ignore[method-assign]
        assert rig.unit._park_head(rig.extruder, gcmd=GCMD) is None
        assert scripts == ["PARK_EXTRUDER0", "M400"]
        assert rig.reactor.pauses == pytest.approx([100.05])

    def test_a_head_that_does_not_park_returns_the_wait_failure(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"u1_prestage_park_timeout": 0.0})
        rig.extruder.custom_unselect = "PARK_EXTRUDER0"
        rig.extruder.park_detector_obj = _LoadPark(["ACTIVATE"])
        scripts: List[str] = []
        rig.unit.gcode.run_script_from_command = scripts.append  # type: ignore[method-assign]
        assert rig.unit._park_head(rig.extruder, gcmd=GCMD) == (
            "BMCU BMCU_1: extruder did not read PARKED within 0.0s (state ACTIVATE)")
        assert scripts == ["PARK_EXTRUDER0", "M400"]

    def test_no_park_detector_returns_the_wait_failure(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.extruder.custom_unselect = "PARK_EXTRUDER0"
        scripts: List[str] = []
        rig.unit.gcode.run_script_from_command = scripts.append  # type: ignore[method-assign]
        assert rig.unit._park_head(rig.extruder, gcmd=GCMD) == (
            "BMCU BMCU_1: extruder has no park detector to confirm its park")
        assert scripts == ["PARK_EXTRUDER0", "M400"]


class TestAfcBMCUU1FinishUnload:
    @staticmethod
    def _ready(rig: UnitRig, route: int = ROUTE_LOADED) -> None:
        rig.extruder.park_detector_obj = _LoadPark(["PARKED"])
        rig.wire.route[0] = route
        connection_of(rig).refresh()
        rig.wire.received.clear()

    def test_the_park_is_not_checked_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        self._ready(rig)
        # no detector at all: with the park wanted this fails (see the next test)
        rig.extruder.park_detector_obj = None
        assert rig.unit.u1_park_on_unload is False
        assert rig.unit._u1_finish_unload(connection_of(rig), rig.lane("lane1"), rig.extruder,
                                          0, True) is None
        assert rig.wire.route[0] == ROUTE_EMPTY
        assert rig.logger.messages == []

    def test_a_head_that_is_not_parked_fails_first(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit.u1_park_on_unload = True
        self._ready(rig)
        rig.extruder.park_detector_obj = None
        lane = rig.lane("lane1")
        lane.sensor_readings = [True]
        assert rig.unit._u1_finish_unload(connection_of(rig), lane, rig.extruder, 0, True) == (
            "BMCU BMCU_1: extruder has no park detector to confirm its park")
        assert lane.sensor_readings == [True]
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []

    def test_a_sensor_that_still_reads_filament_fails(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        self._ready(rig)
        lane = rig.lane("lane1")
        lane.sensor = True
        assert rig.unit._u1_finish_unload(connection_of(rig), lane, rig.extruder, 0, True) == (
            "BMCU BMCU_1: the head sensor of extruder still reads filament after the "
            "pull-back of lane1")
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []
        assert rig.wire.route[0] == ROUTE_LOADED

    def test_a_refused_mark_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        self._ready(rig)
        rig.wire.refuse[MSG_MARK_UNLOADED] = 35
        assert rig.unit._u1_finish_unload(connection_of(rig), rig.lane("lane1"), rig.extruder,
                                          0, True) == (
            "BMCU BMCU_1: could not mark channel 1 unloaded: BMCU BMCU_1: command rejected, "
            "error 35")
        assert rig.wire.route[0] == ROUTE_LOADED

    def test_a_failed_refresh_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        self._ready(rig)
        conn = connection_of(rig)

        def refresh() -> Dict[str, Any]:
            raise BMCUError("no status")
        conn.refresh = refresh  # type: ignore[method-assign]
        assert rig.unit._u1_finish_unload(conn, rig.lane("lane1"), rig.extruder, 0, True) == (
            "BMCU BMCU_1: could not mark channel 1 unloaded: no status")
        assert len(rig.wire.sent(MSG_MARK_UNLOADED)) == 1

    @pytest.mark.parametrize("route", [ROUTE_LOADED, 2])
    def test_a_route_that_is_not_empty_fails(self, monkeypatch: pytest.MonkeyPatch,
                                             route: int) -> None:
        rig = make_unit(monkeypatch)
        self._ready(rig, route)
        conn = connection_of(rig)
        conn.mark_unloaded = lambda channel: None  # type: ignore[method-assign]
        assert rig.unit._u1_finish_unload(conn, rig.lane("lane1"), rig.extruder, 0, True) == (
            "BMCU BMCU_1: channel 1 did not commit EMPTY")

    def test_a_tip_left_in_the_tube_commits_the_channel_loaded_with_the_motion_idle(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        self._ready(rig, ROUTE_EMPTY)
        assert rig.unit._u1_finish_unload(connection_of(rig), rig.lane("lane1"), rig.extruder,
                                          0, False) is None
        assert [item[3] for item in rig.wire.sent(MSG_MARK_LOADED)] == [bytes([0])]
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []
        assert rig.wire.sent(MSG_SET_MOTION) == []
        assert rig.wire.route[0] == ROUTE_LOADED
        assert connection_of(rig).channel_route(0) == ROUTE_LOADED
        assert rig.wire.motion[0] == MOTION_IDLE

    def test_a_refused_loaded_mark_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        self._ready(rig, ROUTE_EMPTY)
        rig.wire.refuse[MSG_MARK_LOADED] = 35
        assert rig.unit._u1_finish_unload(connection_of(rig), rig.lane("lane1"), rig.extruder,
                                          0, False) == (
            "BMCU BMCU_1: could not mark channel 1 loaded: BMCU BMCU_1: command rejected, "
            "error 35")
        assert rig.wire.route[0] == ROUTE_EMPTY

    @pytest.mark.parametrize("route", [ROUTE_EMPTY, 2])
    def test_a_route_that_is_not_loaded_fails(self, monkeypatch: pytest.MonkeyPatch,
                                              route: int) -> None:
        rig = make_unit(monkeypatch)
        self._ready(rig, route)
        conn = connection_of(rig)
        conn.mark_loaded = lambda channel: None  # type: ignore[method-assign]
        assert rig.unit._u1_finish_unload(conn, rig.lane("lane1"), rig.extruder, 0, False) == (
            "BMCU BMCU_1: channel 1 did not commit LOADED")


class TestAfcBMCUUnitUnloadLane:
    @staticmethod
    def _stub(rig: UnitRig, monkeypatch: pytest.MonkeyPatch, result: bool,
              seen: List[Any]) -> None:
        lane = rig.lane("lane1")

        def unload_inner(cur_lane: Any, cur_extruder: Any, **kwargs: Any) -> bool:
            seen.append((cur_lane, cur_extruder, lane.status, rig.unit._operation_active,
                         lane.disable_buffer.call_count, lane.sync_to_extruder.call_count,
                         lane.select_lane.call_count, list(rig.afc.move_e_pos.calls)))
            return result
        monkeypatch.setattr(rig.unit, "_unload_inner", unload_inner)

    def test_a_good_unload_finalizes_the_lane(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        lane.tool_loaded = False
        lane._load_state = True
        seen: List[Any] = []
        self._stub(rig, monkeypatch, True, seen)
        assert rig.unit.unit_unload_lane(lane, rig.extruder, gcmd=GCMD) is True
        assert seen == [(lane, rig.extruder, AFCLaneState.TOOL_UNLOADING, True, 1, 1, 1,
                         [((-2, 25.0, "Quick Pull"), {"wait_tool": False})])]
        assert lane.set_tool_unloaded.calls == [
            ((), {"normal_toolchange": True, "gcmd": GCMD})]
        assert lane.status == AFCLaneState.NONE
        assert lane._load_state is False
        assert rig.afc.save_vars.call_count == 1
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True
        assert rig.logger.messages == []

    def test_a_post_unload_macro_runs_after_a_good_unload(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.afc.post_unload_macro = "AFTER_UNLOAD"
        scripts: List[str] = []
        rig.unit.gcode.run_script_from_command = scripts.append  # type: ignore[method-assign]
        self._stub(rig, monkeypatch, True, [])
        assert rig.unit.unit_unload_lane(rig.lane("lane1"), rig.extruder, gcmd=GCMD) is True
        assert scripts == ["AFTER_UNLOAD"]

    def test_a_failed_unload_leaves_the_lane_unloading(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        rig.afc.post_unload_macro = "AFTER_UNLOAD"
        scripts: List[str] = []
        rig.unit.gcode.run_script_from_command = scripts.append  # type: ignore[method-assign]
        self._stub(rig, monkeypatch, False, [])
        assert rig.unit.unit_unload_lane(lane, rig.extruder, gcmd=GCMD) is False
        assert lane.status == AFCLaneState.TOOL_UNLOADING
        assert lane.set_tool_unloaded.called is False
        assert scripts == []
        assert rig.afc.save_vars.call_count == 0
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True

    def test_an_error_still_ends_the_operation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)

        def unload_inner(cur_lane: Any, cur_extruder: Any, **kwargs: Any) -> bool:
            raise RuntimeError("boom")
        monkeypatch.setattr(rig.unit, "_unload_inner", unload_inner)
        with pytest.raises(RuntimeError):
            rig.unit.unit_unload_lane(rig.lane("lane1"), rig.extruder, gcmd=GCMD)
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True
        assert rig.lane("lane1").set_tool_unloaded.called is False


def _unload_stubs(rig: UnitRig, monkeypatch: pytest.MonkeyPatch,
                  encoder_mm: float = 930.0, rewind: bool = True) -> Any:
    """
    Stub the pull-back (its own tests cover it) and the LED call of the base unit, which the
    unit's unload runs through super().

    :param rig: the unit rig
    :param monkeypatch: pytest monkeypatch
    :param encoder_mm: the distance the stub pull-back reports; the default is the whole
        pull back to the merger of the rig's hub (afc_bowden_length 900 + clear distance 30)
    :param rewind: the unit's rewind_on_unload option
    :return tuple: (pull-back recorder, lane_tool_unloaded recorder)
    """
    rig.unit.rewind_on_unload = rewind
    pulls = Recorder(result={"buffer_pct": 50, "encoder_mm": encoder_mm,
                             "held_s": 0.0})
    led = Recorder()
    monkeypatch.setattr(rig.unit, "_pull_back", pulls)
    monkeypatch.setattr(afcUnit, "lane_tool_unloaded", led)
    return pulls, led


def _unload(rig: UnitRig, lane: str = "lane1") -> bool:
    """
    :return bool: _unload_inner for the lane on the rig's extruder, as unit_unload_lane
        runs it
    """
    with rig.unit._operation():
        return rig.unit._unload_inner(rig.lane(lane), rig.extruder, gcmd=GCMD)


def _delta(rig: UnitRig) -> _DeltaTime:
    """
    Attach a delta-time logger so the unit's _log_delta lines can be asserted.

    :param rig: the unit rig
    :return _DeltaTime: the attached logger
    """
    delta = _DeltaTime(start_time=5.0)
    rig.afc.afcDeltaTime = delta  # type: ignore[attr-defined]
    return delta


def _wire_order(rig: UnitRig) -> List[int]:
    """
    :return list: the MARK_UNLOADED and FEED_DISTANCE message ids the wire got, in order
    """
    return [item[0] for item in rig.wire.received
            if item[0] in (MSG_MARK_UNLOADED, MSG_FEED_DISTANCE)]


SLAVED_TRACE = "slaved pull of lane1 1"
OUT_OF_HEAD = ("info", "BMCU BMCU_1: lane1 is out of the head after a 930mm pull-back with "
                       "the extruder")


def _pull_traces(pulls: Recorder) -> List[Optional[str]]:
    """
    :return list: the trace label of every pull-back a stubbed _pull_back got: a slaved
        pull's label, None for a pull-back without one
    """
    return [call[1].get("trace") for call in pulls.calls]


class TestAfcBMCUUnloadInner:
    def test_a_generic_unload_runs_the_whole_sequence(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        pulls, led = _unload_stubs(rig, monkeypatch)
        lane = rig.lane("lane1")
        lane.loaded_to_hub = True
        rig.wire.route[0] = ROUTE_LOADED
        connection_of(rig).refresh()
        rig.wire.received.clear()
        order: List[str] = []
        rig.afc.do_tool_cut_tip_form = (  # type: ignore[method-assign]
            lambda *args, **kwargs: order.append("tip"))
        lane.unsync_to_extruder = lambda **kwargs: order.append("unsync")  # type: ignore
        assert _unload(rig) is True
        assert order == ["tip", "unsync"]
        # the channel is brought to rest so the pull-back's length counts from its start
        assert _motions(rig) == [bytes([0, MOTION_BEFORE_PULL_BACK]), bytes([0, MOTION_IDLE])]
        assert rig.reactor.pauses[0] == pytest.approx(100.2)
        assert rig.afc.move_e_pos.calls == [
            ((-100.0, 25.0, "BMCU STN unload"), {"wait_tool": True})]
        rig.afc.function.log_toolhead_pos.assert_called_once_with("BMCU STN unload after ")
        assert pulls.calls == [((connection_of(rig), 0, 60.0), {})]
        # pulled back behind the merger and committed EMPTY; nothing is fed
        assert [item[3] for item in rig.wire.sent(MSG_MARK_UNLOADED)] == [bytes([0]), bytes([0])]
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert rig.wire.route[0] == ROUTE_EMPTY
        assert rig.unit._strand_of(lane) == "staged"
        assert lane.loaded_to_hub is True
        assert led.calls == [((lane,), {"gcmd": GCMD})]
        assert _failures(rig) == []
        assert rig.logger.messages == []

    def test_the_tip_form_gets_the_lane_and_the_extruder(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _unload_stubs(rig, monkeypatch)
        assert _unload(rig) is True
        assert rig.afc.do_tool_cut_tip_form.calls == [
            ((rig.lane("lane1"), rig.extruder), {"gcmd": GCMD})]

    def test_the_real_pull_back_hands_the_filament_to_the_bmcu(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        monkeypatch.setattr(rig.unit, "lane_tool_unloaded", Recorder())
        rig.unit.rewind_on_unload = True
        rig.wire.pullback = {"polls": 1, "meters": 0.48, "present": None}
        _pulling(rig)
        rig.wire.received.clear()
        rig.wire.op_script.append({"state": OP_STATE_DONE, "reason": TARGET, "measured_mm": 60.0})
        assert _unload(rig) is True
        assert _motions(rig) == [bytes([0, MOTION_BEFORE_PULL_BACK]),
                                 bytes([0, MOTION_IDLE]),
                                 bytes([0, MOTION_PULL_BACK])]
        assert rig.wire.route[0] == ROUTE_EMPTY
        assert rig.wire.motion[0] == MOTION_IDLE

    def test_a_missing_connection_pauses_in_a_print(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.afc.function.in_print.return_value = True
        assert _unload(rig) is False
        assert _failures(rig) == [("BMCU not connected (/dev/ttyACM0)", True)]

    def test_a_tail_that_passed_the_bmcu_is_warned_about(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        pulls, _led = _unload_stubs(rig, monkeypatch)
        rig.wire.present = [0, 1, 0, 0]
        connection_of(rig).refresh()
        assert _unload(rig) is True
        assert rig.logger.messages == [("warning", (
            "BMCU BMCU_1: channel 1 reports no filament at its switch, the tail of lane1 has "
            "passed the BMCU (runout). The pull-back cannot be verified; check the filament "
            "path by hand afterwards."))]
        assert pulls.call_count == 1
        assert _failures(rig) == []

    def test_a_refused_unload_preparation_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        pulls, _led = _unload_stubs(rig, monkeypatch)
        rig.wire.refuse[MSG_SET_MOTION] = 35
        assert _unload(rig) is False
        assert _failures(rig) == [(
            "BMCU could not prepare the unload for lane1: BMCU BMCU_1: command rejected, "
            "error 35", False)]
        assert rig.afc.do_tool_cut_tip_form.called is False
        assert pulls.called is False

    def test_no_tool_stn_unload_skips_the_retract(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _unload_stubs(rig, monkeypatch)
        rig.extruder.tool_stn_unload = 0
        assert _unload(rig) is True
        assert rig.afc.move_e_pos.calls == []
        assert rig.afc.function.log_toolhead_pos.called is False

    def test_a_sensor_that_stays_set_fails_the_unload(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        pulls, led = _unload_stubs(rig, monkeypatch)
        lane = rig.lane("lane1")
        lane.sensor = True
        lane.loaded_to_hub = True
        assert _unload(rig) is False
        assert len(_failures(rig)) == 1
        assert _failures(rig)[0][0].startswith(
            "filament of lane1 is still detected at the toolhead sensor after retracting")
        assert pulls.called is False
        assert led.called is False
        assert lane.loaded_to_hub is True

    def test_a_clear_sensor_goes_on_to_the_pull_back(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        pulls, _led = _unload_stubs(rig, monkeypatch)
        rig.lane("lane1").sensor_readings = [True, False]
        assert _unload(rig) is True
        assert [call[0][2] for call in rig.afc.move_e_pos.calls] == [
            "BMCU STN unload", "BMCU STN unload retry"]
        assert pulls.call_count == 1

    def test_a_buffer_stuck_at_a_stop_fails_before_the_pull_back(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        pulls, led = _unload_stubs(rig, monkeypatch)
        rig.wire.buffer_pct = [2] * 4
        connection_of(rig).refresh()
        assert _unload(rig) is False
        assert _failures(rig) == [(
            "BMCU pull-back failed for lane1: BMCU BMCU_1: buffer stayed at 2% before the "
            "pull-back", False)]
        assert pulls.called is False
        assert led.called is False

    def test_a_failed_pull_back_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _pulls, led = _unload_stubs(rig, monkeypatch)
        monkeypatch.setattr(rig.unit, "_pull_back", Recorder(raises=BMCUError("jammed")))
        rig.afc.function.in_print.return_value = True
        assert _unload(rig) is False
        assert _failures(rig) == [("BMCU pull-back failed for lane1: jammed", True)]
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []
        assert led.called is False

    def test_filament_that_did_not_return_to_the_bmcu_fails(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _pulls, led = _unload_stubs(rig, monkeypatch)
        rig.wire.present = [0, 1, 0, 0]
        assert connection_of(rig).channel_present(0) is True
        assert _unload(rig) is False
        assert _failures(rig) == [(
            "filament of lane1 did not return to BMCU channel 1 after a 930mm pull-back, "
            "check whether it is stuck in the tube or has left the BMCU", False)]
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []
        assert led.called is False

    def test_a_failed_status_refresh_after_the_pull_back_is_only_logged(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        pulls, led = _unload_stubs(rig, monkeypatch)
        conn = connection_of(rig)
        real_refresh = conn.refresh

        def refresh() -> Dict[str, Any]:
            if not pulls.called:
                return real_refresh()
            rig.wire.present = [0, 1, 0, 0]
            raise BMCUError("no status")
        conn.refresh = refresh  # type: ignore[method-assign]
        assert _unload(rig) is True
        assert rig.logger.messages == [
            ("debug", "BMCU BMCU_1: status refresh after the pull-back failed: no status")]
        assert led.call_count == 1

    def test_a_refused_mark_unloaded_is_only_warned_about(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _pulls, led = _unload_stubs(rig, monkeypatch)
        lane = rig.lane("lane1")
        lane.loaded_to_hub = True
        rig.wire.refuse[MSG_MARK_UNLOADED] = 35
        assert _unload(rig) is True
        assert rig.logger.messages == [
            ("warning", "BMCU BMCU_1: could not mark channel 1 unloaded: BMCU BMCU_1: command "
                        "rejected, error 35"),
            ("warning", "BMCU BMCU_1: could not commit lane1 as clear on the BMCU: BMCU "
                        "BMCU_1: command rejected, error 35")]
        assert lane.loaded_to_hub is True
        assert led.call_count == 1

    def test_uses_the_lanes_channel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        pulls, _led = _unload_stubs(rig, monkeypatch)
        assert _unload(rig, "lane3") is True
        assert _motions(rig) == [bytes([2, MOTION_BEFORE_PULL_BACK]), bytes([2, MOTION_IDLE])]
        assert pulls.calls[0][0][1] == 2
        assert [item[3] for item in rig.wire.sent(MSG_MARK_UNLOADED)] == [bytes([2]), bytes([2])]

    def test_a_u1_unload_parks_pulls_back_and_commits_empty(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, feeder, scripts = _u1_rig(monkeypatch)
        rig.unit.u1_park_on_unload = True
        pulls, led = _unload_stubs(rig, monkeypatch)
        rig.extruder.custom_unselect = "PARK_EXTRUDER0"
        rig.extruder.park_detector_obj = _LoadPark(["PARKED"])
        lane = rig.lane("lane1")
        lane.sensor_readings = [False]
        lane.loaded_to_hub = True
        rig.wire.route[0] = ROUTE_LOADED
        connection_of(rig).refresh()
        assert _unload(rig) is True
        assert scripts == ["FEED_AUTO MODULE=left CHANNEL=2 AUTO=0 SAVE=1", "PARK_EXTRUDER0",
                           "M400"]
        assert feeder.states["extruder0"]["disable_auto"] is True
        assert rig.afc.move_e_pos.calls == []
        assert rig.afc.function.log_toolhead_pos.called is False
        # The slaved pull out of the head, then the rewind to the merger.
        assert _pull_traces(pulls) == [SLAVED_TRACE, None]
        assert rig.wire.route[0] == ROUTE_EMPTY
        assert lane.loaded_to_hub is True
        assert led.call_count == 1
        assert _failures(rig) == []
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: U1 feeder left channel 2 AUTO off for extruder"),
            _trace_end(1, "930.0"), OUT_OF_HEAD]

    def test_a_u1_unload_leaves_the_head_on_the_carriage_by_default(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch)
        pulls, led = _unload_stubs(rig, monkeypatch)
        # a park would run this macro and need the detector the head does not have here
        rig.extruder.custom_unselect = "PARK_EXTRUDER0"
        lane = rig.lane("lane1")
        lane.sensor_readings = [False]
        lane.loaded_to_hub = True
        rig.wire.route[0] = ROUTE_LOADED
        connection_of(rig).refresh()
        assert rig.unit.u1_park_on_unload is False
        assert _unload(rig) is True
        assert scripts == ["FEED_AUTO MODULE=left CHANNEL=2 AUTO=0 SAVE=1"]
        assert _pull_traces(pulls) == [SLAVED_TRACE, None]
        assert rig.wire.route[0] == ROUTE_EMPTY
        assert led.call_count == 1
        assert _failures(rig) == []
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: U1 feeder left channel 2 AUTO off for extruder"),
            _trace_end(1, "930.0"), OUT_OF_HEAD]

    def test_a_sensor_still_reading_gets_an_extra_pull_without_a_park(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch)
        pulls, _led = _unload_stubs(rig, monkeypatch, rewind=False)
        rig.extruder.custom_unselect = "PARK_EXTRUDER0"
        lane = rig.lane("lane1")
        lane.sensor_readings = [True, False]
        rig.wire.route[0] = ROUTE_LOADED
        connection_of(rig).refresh()
        assert _unload(rig) is True
        assert scripts == ["FEED_AUTO MODULE=left CHANNEL=2 AUTO=0 SAVE=1"]
        # Two slaved pulls out of the head, then the short pull back from it.
        assert _pull_traces(pulls) == [SLAVED_TRACE, "slaved pull of lane1 2", None]
        assert [call[1].get("limit_pct") for call in pulls.calls] == [5, 5, None]
        assert rig.wire.route[0] == ROUTE_LOADED
        assert _failures(rig) == []

    def test_a_u1_head_that_is_not_selected_fails_before_the_motion(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch)
        _unload_stubs(rig, monkeypatch)
        rig.afc.function.get_current_extruder.return_value = "extruder1"
        rig.afc.function.in_print.return_value = True
        assert _unload(rig) is False
        assert _failures(rig) == [(
            "BMCU BMCU_1: extruder is not the selected U1 head for lane1 (active: extruder1)",
            True)]
        assert _motions(rig) == []
        assert rig.afc.do_tool_cut_tip_form.called is False
        assert scripts == []

    def test_a_u1_head_is_unloaded_by_a_slaved_pull_before_the_park(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch)
        rig.unit.u1_park_on_unload = True
        pulls, led = _unload_stubs(rig, monkeypatch, rewind=False)
        rig.extruder.custom_unselect = "PARK_EXTRUDER0"
        rig.extruder.park_detector_obj = _LoadPark(["PARKED"])
        lane = rig.lane("lane1")
        # The sensor reads clear after the tip form, and the head is unloaded all the same.
        lane.sensor = False
        rig.wire.route[0] = ROUTE_LOADED
        conn = connection_of(rig)
        conn.refresh()
        assert _unload(rig) is True
        assert scripts == ["FEED_AUTO MODULE=left CHANNEL=2 AUTO=0 SAVE=1", "PARK_EXTRUDER0",
                           "M400"]
        # No retract by the extruder alone: its only move is the slaved pull's, which the
        # pull-back queues once the BMCU's motor is driven.
        assert rig.afc.move_e_pos.calls == []
        assert _pull_traces(pulls) == [SLAVED_TRACE, None]
        slaved = dict(pulls.calls[0][1])
        stop_when, on_drive = slaved.pop("stop_when"), slaved.pop("on_drive")
        assert slaved == {"limit_pct": 5, "trace": SLAVED_TRACE, "held_s": 0.0}
        assert stop_when.func == rig.unit._synced_retract_ended
        assert on_drive.func == rig.unit._queue_synced_retract
        # The U1 rig's tool_stn_unload at its tool_unload_speed.
        assert on_drive.args == (conn, 0, 120.0, 12.0, SLAVED_TRACE, stop_when.args[0])
        assert rig.wire.route[0] == ROUTE_LOADED
        assert led.call_count == 1
        assert _failures(rig) == []
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: U1 feeder left channel 2 AUTO off for extruder"),
            _trace_end(1, "930.0"), OUT_OF_HEAD]
        on_drive()
        assert rig.afc.move_e_pos.calls == [
            ((-120.0, 12.0, "BMCU slaved pull"), {"wait_tool": False})]

    def test_the_head_is_unloaded_after_the_follower_is_at_rest_and_before_the_short_pull(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _unload_stubs(rig, monkeypatch, rewind=False)
        lane = rig.lane("lane1")
        conn = connection_of(rig)
        order: List[Any] = []

        def unload_head(*args: Any) -> None:
            order.append(("head", args, rig.wire.motion[0]))

        def from_head(*args: Any) -> None:
            order.append(("retract", args))
        monkeypatch.setattr(rig.unit, "_u1_unload_head", unload_head)
        monkeypatch.setattr(rig.unit, "_retract_from_head", from_head)
        assert _unload(rig) is True
        assert order == [("head", (conn, lane, rig.extruder, 0), MOTION_IDLE),
                         ("retract", (conn, lane, 0))]

    @pytest.mark.parametrize("in_print", [True, False])
    def test_a_u1_head_that_cannot_be_unloaded_fails_before_the_park(
            self, monkeypatch: pytest.MonkeyPatch, in_print: bool) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch)
        rig.unit.u1_park_on_unload = True
        _pulls, led = _unload_stubs(rig, monkeypatch, rewind=False)
        rig.extruder.custom_unselect = "PARK_EXTRUDER0"
        rig.extruder.park_detector_obj = _LoadPark(["PARKED"])
        rig.afc.function.in_print.return_value = in_print
        from_head = Recorder(result=None)
        monkeypatch.setattr(rig.unit, "_u1_unload_head", Recorder(result="still in the head"))
        monkeypatch.setattr(rig.unit, "_retract_from_head", from_head)
        assert _unload(rig) is False
        assert _failures(rig) == [("still in the head", in_print)]
        assert scripts == ["FEED_AUTO MODULE=left CHANNEL=2 AUTO=0 SAVE=1"]
        assert from_head.calls == []
        assert led.called is False

    @pytest.mark.parametrize("u1", [True, False])
    def test_a_rewind_makes_no_short_pull_back_from_the_head(
            self, monkeypatch: pytest.MonkeyPatch, u1: bool) -> None:
        rig = _u1_rig(monkeypatch)[0] if u1 else make_unit(monkeypatch)
        pulls, _led = _unload_stubs(rig, monkeypatch)
        from_head = Recorder(result=None)
        monkeypatch.setattr(rig.unit, "_u1_unload_head", Recorder(result=None))
        monkeypatch.setattr(rig.unit, "_retract_from_head", from_head)
        assert _unload(rig) is True
        assert from_head.calls == []
        # Only the rewind to the merger.
        assert pulls.calls == [((connection_of(rig), 0, 60.0), {})]

    @pytest.mark.parametrize("u1", [True, False])
    @pytest.mark.parametrize("in_print", [True, False])
    def test_a_short_pull_back_from_the_head_that_fails_fails_the_unload(
            self, monkeypatch: pytest.MonkeyPatch, u1: bool, in_print: bool) -> None:
        rig = _u1_rig(monkeypatch)[0] if u1 else make_unit(monkeypatch)
        _pulls, led = _unload_stubs(rig, monkeypatch, rewind=False)
        delta = _delta(rig)
        rig.afc.function.in_print.return_value = in_print
        lane = rig.lane("lane1")
        lane.loaded_to_hub = False
        # The tip form moved the strand 200mm, which a finished unload would note.
        rig.afc.do_tool_cut_tip_form = (  # type: ignore[method-assign]
            lambda *args, **_kwargs: rig.wire.meters.__setitem__(0, rig.wire.meters[0] - 0.2))
        from_head = Recorder(result="could not pull back")
        monkeypatch.setattr(rig.unit, "_u1_unload_head", Recorder(result=None))
        monkeypatch.setattr(rig.unit, "_retract_from_head", from_head)
        assert _unload(rig) is False
        assert from_head.calls == [((connection_of(rig), lane, 0), {})]
        assert _failures(rig) == [("could not pull back", in_print)]
        assert rig.unit._unload_past_head_mm == {}
        assert rig.wire.sent(MSG_MARK_LOADED) == []
        assert lane.loaded_to_hub is False
        assert rig.unit._unretracted == set()
        assert led.called is False
        # A generic head's own retract is logged, the unload's last line is not.
        assert delta.logged == ([] if u1 else ["BMCU unload: retracting tool_stn_unload"])

    @pytest.mark.parametrize("retract, shown", [(60.0, "60"), (0.0, "0")])
    def test_the_last_line_names_the_configured_pull_back_from_the_head(
            self, monkeypatch: pytest.MonkeyPatch, retract: float, shown: str) -> None:
        rig = make_unit(monkeypatch, values={"unload_head_retract": retract})
        pulls, _led = _unload_stubs(rig, monkeypatch, rewind=False)
        delta = _delta(rig)
        assert _unload(rig) is True
        made = [] if retract == 0.0 else ["BMCU unload: pulled lane1 back 930mm from the head"]
        assert delta.logged == ["BMCU unload: retracting tool_stn_unload"] + made + [
            f"BMCU unload: rewind off, tip left {shown}mm behind the head"]
        assert pulls.call_count == len(made)

    def test_a_u1_pull_that_hits_the_buffer_limit_fails_the_unload(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch)
        rig.unit.u1_park_on_unload = True
        _pulls, led = _unload_stubs(rig, monkeypatch, rewind=False)
        monkeypatch.setattr(rig.unit, "_pull_back", Recorder(raises=BMCUError(
            "BMCU BMCU_1: pull-back hit the buffer limit at 3% after 12mm (motors stopped)")))
        rig.extruder.custom_unselect = "PARK_EXTRUDER0"
        rig.extruder.park_detector_obj = _LoadPark(["PARKED"])
        lane = rig.lane("lane1")
        lane.sensor = True
        lane.loaded_to_hub = False
        assert _unload(rig) is False
        assert _failures(rig) == [(
            "BMCU pull-back of lane1 out of the U1 head with the extruder failed: BMCU "
            "BMCU_1: pull-back hit the buffer limit at 3% after 12mm (motors stopped). The "
            "filament is held in the head: release the extruder's tension arm and pull it out "
            "by hand, then unload lane1 again", False)]
        # The head is not parked on a strand it still holds.
        assert scripts == ["FEED_AUTO MODULE=left CHANNEL=2 AUTO=0 SAVE=1"]
        assert rig.wire.sent(MSG_MARK_LOADED) == []
        assert lane.loaded_to_hub is False
        assert led.called is False

    def test_a_u1_slaved_pull_runs_before_the_park(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        rig.unit.u1_park_on_unload = True
        pulls, led = _unload_stubs(rig, monkeypatch, rewind=False)
        assert _unload(rig) is False
        assert _failures(rig) == [(
            "BMCU BMCU_1: extruder has no custom_unselect to park it before the pull-back",
            False)]
        # The slaved pull was made, the short pull back from the head was not.
        assert _pull_traces(pulls) == [SLAVED_TRACE]
        assert led.called is False

    def test_a_u1_head_sensor_still_reading_after_the_pull_fails_the_unload(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _pulls, led = _unload_stubs(rig, monkeypatch, rewind=False)
        rig.extruder.custom_unselect = "PARK_EXTRUDER0"
        rig.extruder.park_detector_obj = _LoadPark(["PARKED"])
        lane = rig.lane("lane1")
        lane.sensor = True
        rig.wire.route[0] = ROUTE_LOADED
        connection_of(rig).refresh()
        assert _unload(rig) is False
        assert rig.wire.sent(MSG_MARK_LOADED) == []
        assert led.called is False
        # tool_stn_unload and the lane's two extra pulls, each reported as 930mm.
        assert _failures(rig) == [(
            "filament of lane1 is still detected at the toolhead sensor after retracting "
            "tool_stn_unload (120mm) and 2 extra moves, a 2790mm pull-back with the extruder, "
            "the unload failed. Check the toolhead for a jam before resuming.", False)]

    def test_a_u1_park_that_fails_stops_before_the_pull_back(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch)
        rig.unit.u1_park_on_unload = True
        pulls, led = _unload_stubs(rig, monkeypatch)
        rig.lane("lane1").sensor_readings = [False]
        assert _unload(rig) is False
        assert _failures(rig) == [(
            "BMCU BMCU_1: extruder has no custom_unselect to park it before the pull-back",
            False)]
        # Out of the head, but not rewound.
        assert _pull_traces(pulls) == [SLAVED_TRACE]
        assert led.called is False

    def test_a_u1_head_that_is_not_parked_after_the_pull_back_fails(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        rig.unit.u1_park_on_unload = True
        pulls, led = _unload_stubs(rig, monkeypatch)
        rig.extruder.custom_unselect = "PARK_EXTRUDER0"
        rig.extruder.park_detector_obj = _LoadPark(["PARKED", "ACTIVATE"])
        lane = rig.lane("lane1")
        lane.sensor_readings = [False]
        lane.loaded_to_hub = True
        rig.unit.u1_prestage_park_timeout = 0.0
        assert _unload(rig) is False
        assert _failures(rig) == [(
            "BMCU BMCU_1: extruder did not read PARKED within 0.0s (state ACTIVATE)", False)]
        assert _pull_traces(pulls) == [SLAVED_TRACE, None]
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []
        assert lane.loaded_to_hub is True
        assert led.called is False

    def test_a_u1_sensor_that_reads_after_the_pull_back_fails(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _unload_stubs(rig, monkeypatch)
        rig.extruder.custom_unselect = "PARK_EXTRUDER0"
        rig.extruder.park_detector_obj = _LoadPark(["PARKED"])
        lane = rig.lane("lane1")
        lane.sensor_readings = [True, False, True]
        lane.loaded_to_hub = True
        assert _unload(rig) is False
        assert _failures(rig) == [(
            "BMCU BMCU_1: the head sensor of extruder still reads filament after the "
            "pull-back of lane1", False)]
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []
        assert lane.loaded_to_hub is True

    def test_the_default_unload_pulls_the_tip_a_short_way_back_from_the_head(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        assert rig.unit.rewind_on_unload is False
        pulls = Recorder(result={"buffer_pct": 50, "encoder_mm": 1.0, "held_s": 0.0})
        led = Recorder()
        monkeypatch.setattr(rig.unit, "_pull_back", pulls)
        monkeypatch.setattr(afcUnit, "lane_tool_unloaded", led)
        lane = rig.lane("lane1")
        lane.loaded_to_hub = True
        rig.wire.runtime_payloads.clear()
        assert _unload(rig) is True
        # One pull-back, of the default 100mm, and no rewind after it.
        assert pulls.calls == [((connection_of(rig), 0, 60.0), {})]
        assert rig.wire.runtime_payloads[0] == default_runtime_payload_for(100.0, 0)[0]
        assert lane.loaded_to_hub is True
        assert rig.unit._unretracted == {"lane1"}
        assert led.call_count == 1

    def test_a_generic_unload_marks_the_channel_and_keeps_the_hub_state(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        pulls, led = _unload_stubs(rig, monkeypatch, rewind=False)
        delta = _delta(rig)
        lane = rig.lane("lane1")
        lane.loaded_to_hub = True
        rig.wire.route[0] = ROUTE_LOADED
        connection_of(rig).refresh()
        rig.wire.received.clear()
        order: List[str] = []
        rig.afc.do_tool_cut_tip_form = (  # type: ignore[method-assign]
            lambda *args, **kwargs: order.append("tip"))
        lane.unsync_to_extruder = lambda **kwargs: order.append("unsync")  # type: ignore
        assert _unload(rig) is True
        assert order == ["tip", "unsync"]
        assert _motions(rig) == [bytes([0, MOTION_BEFORE_PULL_BACK]), bytes([0, MOTION_IDLE])]
        assert rig.afc.move_e_pos.calls == [
            ((-100.0, 25.0, "BMCU STN unload"), {"wait_tool": True})]
        assert pulls.calls == [((connection_of(rig), 0, 60.0), {})]
        assert [item[3] for item in rig.wire.sent(MSG_MARK_LOADED)] == [bytes([0])]
        assert rig.wire.route[0] == ROUTE_LOADED
        assert rig.wire.motion[0] == MOTION_IDLE
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert lane.loaded_to_hub is True
        assert rig.unit._unretracted == {"lane1"}
        assert led.calls == [((lane,), {"gcmd": GCMD})]
        assert delta.logged == ["BMCU unload: retracting tool_stn_unload",
                                "BMCU unload: pulled lane1 back 930mm from the head",
                                "BMCU unload: rewind off, tip left 100mm behind the head"]
        assert _failures(rig) == []
        assert rig.logger.messages == []

    def test_a_buffer_at_a_stop_fails_the_short_pull_back_from_the_head(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        pulls, led = _unload_stubs(rig, monkeypatch, rewind=False)
        rig.wire.buffer_pct = [2] * 4
        connection_of(rig).refresh()
        assert _unload(rig) is False
        assert _failures(rig) == [(
            "BMCU pull-back of lane1 from the head failed: BMCU BMCU_1: buffer stayed at 2% "
            "before the pull-back", False)]
        assert pulls.called is False
        assert led.called is False

    def test_a_buffer_at_a_stop_does_not_hold_an_unload_without_a_pull_back(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"unload_head_retract": 0.0})
        pulls, led = _unload_stubs(rig, monkeypatch, rewind=False)
        rig.wire.buffer_pct = [2] * 4
        connection_of(rig).refresh()
        assert _unload(rig) is True
        assert _failures(rig) == []
        assert pulls.called is False
        assert led.call_count == 1

    def test_a_refused_mark_unloaded_without_a_rewind_is_only_warned_about(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _pulls, led = _unload_stubs(rig, monkeypatch, rewind=False)
        lane = rig.lane("lane1")
        lane.loaded_to_hub = False
        rig.wire.refuse[MSG_MARK_LOADED] = 35
        assert _unload(rig) is True
        assert rig.logger.messages == [("warning", (
            "BMCU BMCU_1: could not mark channel 1 loaded: BMCU BMCU_1: command rejected, "
            "error 35"))]
        assert lane.loaded_to_hub is True
        assert rig.unit._unretracted == {"lane1"}
        assert led.call_count == 1

    def test_a_u1_unload_parks_and_keeps_the_route_after_the_short_pull_back(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, feeder, scripts = _u1_rig(monkeypatch)
        rig.unit.u1_park_on_unload = True
        pulls, led = _unload_stubs(rig, monkeypatch, rewind=False)
        delta = _delta(rig)
        rig.extruder.custom_unselect = "PARK_EXTRUDER0"
        rig.extruder.park_detector_obj = _LoadPark(["PARKED"])
        lane = rig.lane("lane1")
        lane.sensor_readings = [False]
        lane.loaded_to_hub = False
        rig.wire.route[0] = ROUTE_LOADED
        connection_of(rig).refresh()
        assert _unload(rig) is True
        assert scripts == ["FEED_AUTO MODULE=left CHANNEL=2 AUTO=0 SAVE=1", "PARK_EXTRUDER0",
                           "M400"]
        assert feeder.states["extruder0"]["disable_auto"] is True
        assert rig.afc.move_e_pos.calls == []
        # The slaved pull out of the head, then the short pull back from it.
        assert _pull_traces(pulls) == [SLAVED_TRACE, None]
        assert rig.wire.route[0] == ROUTE_LOADED
        assert rig.wire.motion[0] == MOTION_IDLE
        assert lane.loaded_to_hub is True
        assert rig.unit._unretracted == {"lane1"}
        assert led.call_count == 1
        assert delta.logged == ["BMCU unload: pulled lane1 back 930mm from the head",
                                "BMCU unload: rewind off, tip left 100mm behind the head"]
        assert _failures(rig) == []
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: U1 feeder left channel 2 AUTO off for extruder"),
            _trace_end(1, "930.0"), OUT_OF_HEAD]

    def test_a_u1_unload_stops_the_follower_before_parking_and_notes_the_travel(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # In BEFORE_PULL_BACK the firmware pulls a strand the gears have let go of: here
        # 200mm during the tip form, with the nozzle 50mm from the head sensor.
        rig, _feeder, scripts = _u1_rig(monkeypatch)
        rig.unit.u1_park_on_unload = True
        pulls, _led = _unload_stubs(rig, monkeypatch, rewind=False)
        rig.extruder.custom_unselect = "PARK_EXTRUDER0"
        rig.extruder.park_detector_obj = _LoadPark(["PARKED"])
        rig.extruder.tool_stn = 50.0
        lane = rig.lane("lane1")
        lane.sensor_readings = [False]
        rig.wire.route[0] = ROUTE_LOADED
        connection_of(rig).refresh()
        motion_at_park: List[int] = []
        real_park = rig.unit._park_head

        def park(extruder: Any, gcmd: Any) -> Any:
            motion_at_park.append(rig.wire.motion[0])
            return real_park(extruder, gcmd=gcmd)
        monkeypatch.setattr(rig.unit, "_park_head", park)
        rig.afc.do_tool_cut_tip_form = (  # type: ignore[method-assign]
            lambda *args, **kwargs: rig.wire.meters.__setitem__(0, rig.wire.meters[0] - 0.2))
        assert _unload(rig) is True
        assert motion_at_park == [MOTION_IDLE]
        assert _pull_traces(pulls) == [SLAVED_TRACE, None]
        assert rig.unit._unload_past_head_mm == {0: pytest.approx(150.0)}

    def test_an_unload_that_moved_no_further_than_the_head_notes_nothing(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _unload_stubs(rig, monkeypatch, rewind=False)
        rig.extruder.custom_unselect = "PARK_EXTRUDER0"
        rig.extruder.park_detector_obj = _LoadPark(["PARKED"])
        rig.extruder.tool_stn = 50.0
        rig.unit._unload_past_head_mm[0] = 80.0
        lane = rig.lane("lane1")
        lane.sensor_readings = [False]
        rig.wire.route[0] = ROUTE_LOADED
        connection_of(rig).refresh()
        rig.afc.do_tool_cut_tip_form = (  # type: ignore[method-assign]
            lambda *args, **kwargs: rig.wire.meters.__setitem__(0, rig.wire.meters[0] - 0.047))
        assert _unload(rig) is True
        assert rig.unit._unload_past_head_mm == {}

    def test_a_u1_head_that_is_not_parked_fails_and_leaves_the_hub_state(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        rig.unit.u1_park_on_unload = True
        pulls, led = _unload_stubs(rig, monkeypatch, rewind=False)
        rig.extruder.custom_unselect = "PARK_EXTRUDER0"
        rig.extruder.park_detector_obj = _LoadPark(["PARKED", "ACTIVATE"])
        lane = rig.lane("lane1")
        lane.sensor_readings = [False]
        lane.loaded_to_hub = False
        rig.unit.u1_prestage_park_timeout = 0.0
        assert _unload(rig) is False
        assert _failures(rig) == [(
            "BMCU BMCU_1: extruder did not read PARKED within 0.0s (state ACTIVATE)", False)]
        assert _pull_traces(pulls) == [SLAVED_TRACE, None]
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []
        assert lane.loaded_to_hub is False
        assert led.called is False

    def test_a_u1_sensor_that_reads_at_the_end_fails(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        pulls, led = _unload_stubs(rig, monkeypatch, rewind=False)
        rig.extruder.custom_unselect = "PARK_EXTRUDER0"
        rig.extruder.park_detector_obj = _LoadPark(["PARKED"])
        lane = rig.lane("lane1")
        lane.sensor_readings = [False, True]
        lane.loaded_to_hub = False
        assert _unload(rig) is False
        assert _failures(rig) == [(
            "BMCU BMCU_1: the head sensor of extruder still reads filament after the "
            "pull-back of lane1", False)]
        assert _pull_traces(pulls) == [SLAVED_TRACE, None]
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []
        assert lane.loaded_to_hub is False
        assert led.called is False

    def test_a_rewind_pulls_only_the_distance_back_to_the_merger(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"rewind_on_unload": True})
        _unload_stubs(rig, monkeypatch)
        retracts = Recorder(result={"buffer_pct": 50, "encoder_mm": 150.0})
        monkeypatch.setattr(rig.unit, "_retract_distance", retracts)
        hub = rig.lane("lane1").hub_obj
        hub.afc_bowden_length = 120.0
        assert _unload(rig) is True
        assert retracts.calls == [((connection_of(rig), 0, 150.0), {"from_rest": True})]
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert rig.unit._strand_of(rig.lane("lane1")) == "staged"

    def test_a_rewind_stages_the_tip_at_the_merger(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"rewind_on_unload": True})
        pulls, led = _unload_stubs(rig, monkeypatch)
        delta = _delta(rig)
        lane = rig.lane("lane1")
        lane.loaded_to_hub = True
        assert _unload(rig) is True
        assert pulls.call_count == 1
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert _wire_order(rig) == [MSG_MARK_UNLOADED, MSG_MARK_UNLOADED]
        assert rig.wire.route[0] == ROUTE_EMPTY
        assert rig.unit._strand_of(lane) == "staged"
        assert lane.loaded_to_hub is True
        assert led.call_count == 1
        assert delta.logged == ["BMCU unload: retracting tool_stn_unload",
                                "BMCU unload: pulled back 930mm, behind the merger"]
        assert _failures(rig) == []
        assert rig.logger.messages == []

    def test_a_u1_head_stages_the_tip_at_the_merger_after_the_pull_back(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch, values={"rewind_on_unload": True})
        pulls, led = _unload_stubs(rig, monkeypatch)
        rig.extruder.custom_unselect = "PARK_EXTRUDER0"
        rig.extruder.park_detector_obj = _LoadPark(["PARKED"])
        lane = rig.lane("lane1")
        lane.sensor_readings = [False]
        lane.loaded_to_hub = True
        assert _unload(rig) is True
        assert _pull_traces(pulls) == [SLAVED_TRACE, None]
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert rig.wire.route[0] == ROUTE_EMPTY
        assert rig.unit._strand_of(lane) == "staged"
        assert lane.loaded_to_hub is True
        assert led.call_count == 1

    def test_a_pull_that_ended_short_is_recorded_at_the_unit(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"rewind_on_unload": True})
        pulls, led = _unload_stubs(rig, monkeypatch, encoder_mm=480.4)
        delta = _delta(rig)
        lane = rig.lane("lane1")
        assert _unload(rig) is True
        assert pulls.call_count == 1
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert rig.wire.sent(MSG_MARK_LOADED) == []
        assert rig.wire.route[0] == ROUTE_EMPTY
        assert lane.loaded_to_hub is True
        assert rig.unit._strand_of(lane) is None
        assert rig.unit._unretracted == set()
        assert led.call_count == 1
        assert delta.logged == ["BMCU unload: retracting tool_stn_unload",
                                "BMCU unload: pulled back 480mm, to the switch"]
        assert rig.logger.messages == []

    def test_a_u1_pull_that_ended_short_commits_empty(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch, values={"rewind_on_unload": True})
        _unload_stubs(rig, monkeypatch, encoder_mm=480.0)
        rig.extruder.custom_unselect = "PARK_EXTRUDER0"
        rig.extruder.park_detector_obj = _LoadPark(["PARKED"])
        rig.lane("lane1").sensor_readings = [True, False]
        assert _unload(rig) is True
        assert rig.wire.route[0] == ROUTE_EMPTY
        assert rig.unit._strand_of(rig.lane("lane1")) is None

    def test_a_rewind_clears_the_unretracted_state(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"rewind_on_unload": True})
        _unload_stubs(rig, monkeypatch)
        rig.unit._unretracted.add("lane1")
        assert _unload(rig) is True
        assert rig.unit._unretracted == set()


class TestAfcBMCUSetUnretracted:
    def test_records_a_lane_and_saves_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        saves = Recorder()
        rig.unit._save_state = saves  # type: ignore[method-assign]
        rig.lane("lane2").loaded_to_hub = False
        rig.unit._set_unretracted(rig.lane("lane2"), True)
        assert rig.unit._unretracted == {"lane2"}
        assert rig.lane("lane2").loaded_to_hub is False
        assert saves.call_count == 1

    def test_forgets_only_that_lane_and_saves_once(self, monkeypatch: pytest.MonkeyPatch
                                                   ) -> None:
        rig = make_unit(monkeypatch)
        saves = Recorder()
        rig.unit._save_state = saves  # type: ignore[method-assign]
        rig.unit._unretracted.update({"lane2", "lane3"})
        rig.unit._set_unretracted(rig.lane("lane2"), False)
        assert rig.unit._unretracted == {"lane3"}
        assert saves.call_count == 1

    def test_a_lane_already_recorded_is_not_saved_again(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        saves = Recorder()
        rig.unit._save_state = saves  # type: ignore[method-assign]
        rig.unit._unretracted.add("lane2")
        rig.unit._set_unretracted(rig.lane("lane2"), True)
        assert rig.unit._unretracted == {"lane2"}
        assert saves.called is False

    def test_forgetting_a_lane_that_is_not_recorded_saves_nothing(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        saves = Recorder()
        rig.unit._save_state = saves  # type: ignore[method-assign]
        rig.unit._set_unretracted(rig.lane("lane2"), False)
        assert rig.unit._unretracted == set()
        assert saves.called is False
        assert _saved_nothing(rig)

    def test_recording_moves_a_lane_out_of_its_other_record(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._save_state = Recorder()  # type: ignore[method-assign]
        rig.unit._in_tool.add("lane2")
        rig.unit._set_unretracted(rig.lane("lane2"), True)
        assert rig.unit._unretracted == {"lane2"}
        assert rig.unit._in_tool == set()


class TestAfcBMCUStrandOf:
    @pytest.mark.parametrize("record, expected", [
        ("_staged", "staged"), ("_unretracted", "unretracted"), ("_at_head", "at_head"),
        ("_in_tool", "in_tool")])
    def test_names_the_record_that_holds_the_lane(
            self, monkeypatch: pytest.MonkeyPatch, record: str, expected: str) -> None:
        rig = make_unit(monkeypatch)
        getattr(rig.unit, record).add("lane2")
        assert rig.unit._strand_of(rig.lane("lane2")) == expected
        assert rig.unit._strand_of(rig.lane("lane1")) is None


class TestAfcBMCUSetStrand:
    @pytest.mark.parametrize("where", ["staged", "unretracted", "at_head", "in_tool"])
    def test_records_the_lane_in_exactly_one_record_and_saves_once(
            self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any, where: str) -> None:
        rig = _state_rig(monkeypatch, tmp_path)
        before = "_at_head" if where != "at_head" else "_staged"
        getattr(rig.unit, before).add("lane1")
        saves = Recorder()
        original = rig.unit._save_state
        rig.unit._save_state = lambda: (saves(), original())  # type: ignore[method-assign]
        rig.unit._set_strand(rig.lane("lane1"), where)
        assert {key: sorted(records) for key, records in rig.unit._records.items()} == {
            key: (["lane1"] if key == where else []) for key in rig.unit._records}
        assert saves.call_count == 1
        assert _saved(rig)[where] == ["lane1"]

    def test_none_clears_every_record(self, monkeypatch: pytest.MonkeyPatch,
                                      tmp_path: Any) -> None:
        rig = _state_rig(monkeypatch, tmp_path)
        rig.unit._at_head.add("lane1")
        rig.unit._set_strand(rig.lane("lane1"), None)
        assert rig.unit._strand_of(rig.lane("lane1")) is None
        assert _saved(rig) == {
            "version": 1, "unretracted": [], "at_head": [], "in_tool": [], "staged": []}

    def test_the_same_record_again_saves_nothing(self, monkeypatch: pytest.MonkeyPatch,
                                                 tmp_path: Any) -> None:
        rig = _state_rig(monkeypatch, tmp_path)
        rig.unit._in_tool.add("lane1")
        rig.unit._set_strand(rig.lane("lane1"), "in_tool")
        rig.unit._set_strand(rig.lane("lane2"), None)
        assert _saved_nothing(rig)

    def test_other_lanes_keep_their_records(self, monkeypatch: pytest.MonkeyPatch,
                                            tmp_path: Any) -> None:
        rig = _state_rig(monkeypatch, tmp_path)
        rig.unit._at_head.add("lane2")
        rig.unit._set_strand(rig.lane("lane1"), "in_tool")
        assert rig.unit._at_head == {"lane2"}
        assert rig.unit._in_tool == {"lane1"}


class TestAfcBMCUClearRecords:
    def test_forgets_every_record_of_the_lane_and_saves_once(
            self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        rig = _state_rig(monkeypatch, tmp_path)
        rig.unit._staged.update({"lane1", "lane2"})
        rig.unit._clear_records(rig.lane("lane1"))
        assert rig.unit._staged == {"lane2"}
        assert _saved(rig)["staged"] == ["lane2"]

    def test_a_lane_without_a_record_saves_nothing(self, monkeypatch: pytest.MonkeyPatch,
                                                   tmp_path: Any) -> None:
        rig = _state_rig(monkeypatch, tmp_path)
        rig.unit._clear_records(rig.lane("lane1"))
        assert _saved_nothing(rig)


def _state_rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Any, content: Optional[str] = None,
               connect_handler: bool = False) -> Any:
    """
    :param content: the unit's entry to write to the units' state file first (None: no file)
    :return UnitRig: a rig whose units' state file is in tmp_path
    """
    rig = make_unit(monkeypatch, connected=False, connect_handler=connect_handler)
    rig.afc.VarFile = str(tmp_path / "AFC.var")
    if content is not None:
        _file_of(tmp_path).write_text('{"BMCU_1": ' + content + '}')
    return rig


class TestAfcBMCULoadState:
    def test_a_missing_file_means_the_defaults(self, monkeypatch: pytest.MonkeyPatch,
                                               tmp_path: Any) -> None:
        rig = _state_rig(monkeypatch, tmp_path)
        rig.unit._load_state()
        assert rig.unit._unretracted == set()
        assert rig.logger.messages == []

    def test_a_valid_file_restores_its_lanes(self, monkeypatch: pytest.MonkeyPatch,
                                             tmp_path: Any) -> None:
        rig = _state_rig(monkeypatch, tmp_path,
                         '{"version": 1, "unretracted": ["lane3", "lane1", "lane3"]}')
        rig.unit._load_state()
        assert rig.unit._unretracted == {"lane1", "lane3"}
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: restored unretracted lanes: lane1, lane3")]

    def test_an_empty_list_restores_nothing_quietly(self, monkeypatch: pytest.MonkeyPatch,
                                                    tmp_path: Any) -> None:
        rig = _state_rig(monkeypatch, tmp_path, '{"version": 1, "unretracted": []}')
        rig.unit._load_state()
        assert rig.unit._unretracted == set()
        assert rig.logger.messages == []

    @pytest.mark.parametrize("content", [
        '["lane1"]',
        '{"version": 2, "unretracted": ["lane1"]}',
        '{"unretracted": ["lane1"]}',
        '{"version": 1}',
        '{"version": 1, "unretracted": "lane1"}',
        '{"version": 1, "unretracted": ["lane1", 2]}',
    ])
    def test_a_file_of_the_wrong_shape_is_a_warning(
            self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any, content: str) -> None:
        rig = _state_rig(monkeypatch, tmp_path, content)
        rig.unit._load_state()
        assert rig.unit._unretracted == set()
        assert rig.logger.messages == [("warning", (
            f"BMCU BMCU_1: state file {_file_of(tmp_path)} not used: "
            "not a version 1 lane record file"))]

    def test_names_that_are_not_lanes_of_the_unit_are_dropped(
            self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        rig = _state_rig(monkeypatch, tmp_path,
                         '{"version": 1, "unretracted": ["lane2", "lane9", "other"]}')
        rig.unit._load_state()
        assert rig.unit._unretracted == {"lane2"}
        assert rig.logger.messages == [
            ("warning", "BMCU BMCU_1: state file names lanes not on this unit, ignored: "
                        "lane9, other"),
            ("info", "BMCU BMCU_1: restored unretracted lanes: lane2")]

    def test_only_unknown_names_restore_nothing(self, monkeypatch: pytest.MonkeyPatch,
                                                tmp_path: Any) -> None:
        rig = _state_rig(monkeypatch, tmp_path, '{"version": 1, "unretracted": ["lane9"]}')
        rig.unit._load_state()
        assert rig.unit._unretracted == set()
        assert rig.logger.messages == [
            ("warning", "BMCU BMCU_1: state file names lanes not on this unit, ignored: "
                        "lane9")]

    def test_the_new_lists_are_restored(self, monkeypatch: pytest.MonkeyPatch,
                                        tmp_path: Any) -> None:
        rig = _state_rig(monkeypatch, tmp_path, json.dumps(_record_file(
            unretracted=["lane1"], at_head=["lane2"], in_tool=["lane3"], staged=["lane4"])))
        rig.unit._load_state()
        assert rig.unit._unretracted == {"lane1"}
        assert rig.unit._at_head == {"lane2"}
        assert rig.unit._in_tool == {"lane3"}
        assert rig.unit._staged == {"lane4"}
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: restored in-tool lanes: lane3"),
            ("info", "BMCU BMCU_1: restored at-head lanes: lane2"),
            ("info", "BMCU BMCU_1: restored unretracted lanes: lane1"),
            ("info", "BMCU BMCU_1: restored staged lanes: lane4")]

    @pytest.mark.parametrize("key", ["at_head", "in_tool", "staged"])
    @pytest.mark.parametrize("value", ['"lane1"', '["lane1", 2]', '{"lane1": 1}'])
    def test_a_bad_new_list_is_a_warning_and_nothing_is_used(
            self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any, key: str, value: str) -> None:
        rig = _state_rig(monkeypatch, tmp_path,
                         f'{{"version": 1, "unretracted": ["lane2"], "{key}": {value}}}')
        rig.unit._load_state()
        assert rig.unit._unretracted == set()
        assert getattr(rig.unit, f"_{key}") == set()
        assert rig.logger.messages == [("warning", (
            f"BMCU BMCU_1: state file {_file_of(tmp_path)} not used: "
            "not a version 1 lane record file"))]

    def test_unknown_names_in_the_new_lists_are_dropped(
            self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        rig = _state_rig(monkeypatch, tmp_path, json.dumps(_record_file(
            unretracted=["other"], at_head=["lane2", "lane9"], staged=["lane7"])))
        rig.unit._load_state()
        assert rig.unit._at_head == {"lane2"}
        assert rig.logger.messages == [
            ("warning", "BMCU BMCU_1: state file names lanes not on this unit, ignored: "
                        "lane7, lane9, other"),
            ("info", "BMCU BMCU_1: restored at-head lanes: lane2")]

    def test_a_lane_in_two_lists_keeps_the_record_nearest_the_nozzle(
            self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        rig = _state_rig(monkeypatch, tmp_path, json.dumps(_record_file(
            unretracted=["lane1", "lane2", "lane3"], at_head=["lane2", "lane3"],
            in_tool=["lane3"], staged=["lane1", "lane4"])))
        rig.unit._load_state()
        assert rig.unit._in_tool == {"lane3"}
        assert rig.unit._at_head == {"lane2"}
        assert rig.unit._unretracted == {"lane1"}
        assert rig.unit._staged == {"lane4"}
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: restored in-tool lanes: lane3"),
            ("info", "BMCU BMCU_1: restored at-head lanes: lane2"),
            ("info", "BMCU BMCU_1: restored unretracted lanes: lane1"),
            ("info", "BMCU BMCU_1: restored staged lanes: lane4"),
            ("warning", "BMCU BMCU_1: state file records lanes more than once, kept the "
                        "record nearest the nozzle: lane1, lane2, lane3")]


def _saved(rig: UnitRig) -> Any:
    """
    Save the lane records as once AFC's prep is done, let the writer finish, and read this
    unit's entry back from the units' state file.

    :return Any: the entry, None when the file holds none
    """
    rig.afc.prep_done = True
    path = rig.unit._unstaged_file()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    rig.unit._save_state()
    rig.unit._join_unstaged_thread()
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as handle:
        return json.load(handle).get(rig.unit.name)


def _saved_nothing(rig: UnitRig) -> bool:
    """
    :return bool: True when no save was asked for (a save before AFC's prep waits to retry)
    """
    return (rig.unit._unstaged_retries == 0
            and rig.unit._unstaged_queued is None)


def _record_file(**lists: List[str]) -> Dict[str, Any]:
    """
    :param lists: the lists the file holds, by record name
    :return dict: the state file's JSON with the other lists empty
    """
    content: Dict[str, Any] = {"version": 1, "unretracted": [], "at_head": [], "in_tool": [],
                               "staged": []}
    content.update(lists)
    return content


# Unit: the units' state file and its writer (<VarFile>.bmcu)

def _filed(monkeypatch: pytest.MonkeyPatch, tmp_path: Any, prep_done: bool = True,
           name: str = "BMCU_1", **kwargs: Any) -> Any:
    """A unit whose AFC variables file is in tmp_path, with AFC's prep done or not."""
    rig = make_unit(monkeypatch, **kwargs)
    rig.afc.VarFile = str(tmp_path / "AFC.var")
    rig.afc.prep_done = prep_done
    rig.unit.name = name
    rig.unit.state_file = str(tmp_path / f"AFC_BMCU_{name}.state.json")
    return rig


def _file_of(tmp_path: Any) -> Any:
    """
    :return Path: the units' state file beside the variables file
    """
    return tmp_path / "AFC.var.bmcu"


def _units_file(rig: Any, tmp_path: Any) -> Any:
    """Let the writer thread finish, then read the file back (None when there is none)."""
    rig.unit._join_unstaged_thread()
    path = _file_of(tmp_path)
    if not path.exists():
        return None
    return json.loads(path.read_text())


class TestAfcBMCUUnstagedFile:
    def test_beside_the_variables_file(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.afc.VarFile = "/somewhere/AFC.var"
        assert rig.unit._unstaged_file() == "/somewhere/AFC.var.bmcu"

    @pytest.mark.parametrize("var_file", ["", None])
    def test_no_variables_file(self, monkeypatch: pytest.MonkeyPatch, var_file: Any) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.afc.VarFile = var_file
        assert rig.unit._unstaged_file() is None


class TestAfcBMCUStateEntry:
    def test_the_records_sorted_and_the_optional_parts_left_out_when_empty(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._unretracted.update({"lane3", "lane1"})
        rig.unit._staged.add("lane2")
        assert rig.unit._state_entry() == _record_file(unretracted=["lane1", "lane3"],
                                                       staged=["lane2"])

    def test_the_merger_measures(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._merger_measures = {"lane2": {"route_mm": 1800.0, "merger_mm": 900.0}}
        assert rig.unit._state_entry() == _record_file(
            merger_measures={"lane2": {"route_mm": 1800.0,
                                                           "merger_mm": 900.0}})


class TestAfcBMCUSaveUnstaged:
    def test_a_change_is_written(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        rig = _filed(monkeypatch, tmp_path, connected=False)
        rig.unit._set_strand(rig.lane("lane2"), "unretracted")
        assert (rig.unit._unstaged_queued, rig.unit._unstaged_saved) == (
            _record_file(unretracted=["lane2"]), None)
        assert _units_file(rig, tmp_path) == {"BMCU_1": _record_file(unretracted=["lane2"])}
        # the writer reports back on the reactor
        assert rig.reactor.run_callbacks() == 1
        assert rig.unit._unstaged_saved == _record_file(unretracted=["lane2"])
        rig.unit._set_not_ready(rig.lane("lane2"))
        assert _units_file(rig, tmp_path) == {"BMCU_1": _record_file()}

    def test_a_failed_write_is_written_again_at_the_next_save(
            self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        rig = _filed(monkeypatch, tmp_path / "missing", connected=False)
        rig.unit._set_strand(rig.lane("lane2"), "at_head")
        rig.unit._join_unstaged_thread()
        assert rig.reactor.run_callbacks() == 1
        assert (rig.unit._unstaged_queued, rig.unit._unstaged_saved) == (None, None)
        assert [level for level, _text in rig.logger.messages] == ["error"]
        # the folder appears, the records have not changed: the same entry is written now
        (tmp_path / "missing").mkdir()
        rig.unit._save_state()
        assert _units_file(rig, tmp_path / "missing") == {
            "BMCU_1": _record_file(at_head=["lane2"])}

    def test_nothing_is_written_when_nothing_changed(self, monkeypatch: pytest.MonkeyPatch,
                                                     tmp_path: Any) -> None:
        rig = _filed(monkeypatch, tmp_path, connected=False)
        rig.unit._set_strand(rig.lane("lane2"), "staged")
        assert _units_file(rig, tmp_path) == {"BMCU_1": _record_file(staged=["lane2"])}
        _file_of(tmp_path).unlink()
        rig.unit._save_state()
        assert _units_file(rig, tmp_path) is None

    def test_no_variables_file_writes_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.afc.VarFile = None
        rig.afc.prep_done = True
        rig.unit._set_strand(rig.lane("lane2"), "staged")
        assert (rig.unit._staged, rig.unit._unstaged_saved, rig.unit._unstaged_thread) == (
            {"lane2"}, None, None)

    def test_nothing_is_written_before_prep_is_done(self, monkeypatch: pytest.MonkeyPatch,
                                                    tmp_path: Any) -> None:
        rig = _filed(monkeypatch, tmp_path, prep_done=False, connected=False)
        _file_of(tmp_path).write_text(json.dumps({"BMCU_1": _record_file(staged=["lane4"])}))
        start = rig.reactor.monotonic()
        rig.unit._set_strand(rig.lane("lane2"), "staged")
        rig.unit._set_strand(rig.lane("lane3"), "staged")
        assert (rig.unit._unstaged_thread, rig.unit._unstaged_saved) == (None, None)
        assert json.loads(_file_of(tmp_path).read_text()) == {
            "BMCU_1": _record_file(staged=["lane4"])}
        # one retry is waiting, however many changes there were
        assert rig.reactor.callbacks == [(rig.unit._save_unstaged_retry, start + 1.0)]
        assert rig.unit._unstaged_retries == 600

    def test_an_afc_without_a_prep_flag_is_not_done(self, monkeypatch: pytest.MonkeyPatch,
                                                    tmp_path: Any) -> None:
        rig = _filed(monkeypatch, tmp_path, connected=False)
        del rig.afc.prep_done
        rig.unit._set_strand(rig.lane("lane2"), "staged")
        assert rig.unit._unstaged_thread is None
        assert len(rig.reactor.callbacks) == 1

    def test_one_thread_serves_every_write(self, monkeypatch: pytest.MonkeyPatch,
                                           tmp_path: Any) -> None:
        rig = _filed(monkeypatch, tmp_path, connected=False)
        rig.unit._set_strand(rig.lane("lane2"), "staged")
        thread = rig.unit._unstaged_thread
        rig.unit._set_strand(rig.lane("lane1"), "staged")
        assert rig.unit._unstaged_thread is thread
        assert (thread.daemon, thread.name) == (True, "afc_bmcu_BMCU_1")
        assert _units_file(rig, tmp_path) == {"BMCU_1": _record_file(staged=["lane1", "lane2"])}

    def test_two_units_share_the_file(self, monkeypatch: pytest.MonkeyPatch,
                                      tmp_path: Any) -> None:
        one = _filed(monkeypatch, tmp_path, connected=False)
        two = _filed(monkeypatch, tmp_path, name="BMCU_2", connected=False)
        one.unit._set_strand(one.lane("lane1"), "unretracted")
        _units_file(one, tmp_path)
        two.unit._set_strand(two.lane("lane4"), "staged")
        assert _units_file(two, tmp_path) == {"BMCU_1": _record_file(unretracted=["lane1"]),
                                              "BMCU_2": _record_file(staged=["lane4"])}
        one.unit._set_not_ready(one.lane("lane1"))
        assert _units_file(one, tmp_path) == {"BMCU_1": _record_file(),
                                              "BMCU_2": _record_file(staged=["lane4"])}


class TestAfcBMCUSaveUnstagedRetry:
    def test_saves_once_prep_is_done(self, monkeypatch: pytest.MonkeyPatch,
                                     tmp_path: Any) -> None:
        rig = _filed(monkeypatch, tmp_path, prep_done=False, connected=False)
        rig.unit._set_strand(rig.lane("lane2"), "staged")
        rig.reactor.callbacks.clear()
        rig.afc.prep_done = True
        rig.unit._save_unstaged_retry(0.0)
        assert (rig.unit._unstaged_retries, rig.reactor.callbacks) == (0, [])
        assert _units_file(rig, tmp_path) == {"BMCU_1": _record_file(staged=["lane2"])}

    def test_looks_again_while_prep_is_not_done(self, monkeypatch: pytest.MonkeyPatch,
                                                tmp_path: Any) -> None:
        rig = _filed(monkeypatch, tmp_path, prep_done=False, connected=False)
        rig.unit._set_strand(rig.lane("lane2"), "staged")
        rig.reactor.callbacks.clear()
        start = rig.reactor.monotonic()
        rig.unit._save_unstaged_retry(0.0)
        assert rig.unit._unstaged_retries == 599
        assert rig.reactor.callbacks == [(rig.unit._save_unstaged_retry, start + 1.0)]
        assert _units_file(rig, tmp_path) is None

    def test_gives_up_after_the_last_retry(self, monkeypatch: pytest.MonkeyPatch,
                                           tmp_path: Any) -> None:
        rig = _filed(monkeypatch, tmp_path, prep_done=False, connected=False)
        rig.unit._set_strand(rig.lane("lane2"), "staged")
        rig.reactor.callbacks.clear()
        rig.unit._unstaged_retries = 1
        rig.unit._save_unstaged_retry(0.0)
        assert (rig.unit._unstaged_retries, rig.reactor.callbacks) == (0, [])
        # a later change starts the retries again
        rig.unit._set_strand(rig.lane("lane3"), "staged")
        assert (rig.unit._unstaged_retries, len(rig.reactor.callbacks)) == (600, 1)


class TestAfcBMCUUnstagedWorker:
    def test_writes_in_order_until_the_sentinel(self, monkeypatch: pytest.MonkeyPatch,
                                                tmp_path: Any) -> None:
        rig = _filed(monkeypatch, tmp_path, connected=False)
        path = str(_file_of(tmp_path))
        written: List[Any] = []
        rig.unit._write_unstaged = lambda *args: written.append(args)  # type: ignore[method-assign]
        rig.unit._unstaged_queue.put_nowait((path, {"a": 1}))
        rig.unit._unstaged_queue.put_nowait((path, {"a": 2}))
        rig.unit._unstaged_queue.put_nowait(rig.unit._unstaged_sentinel)
        rig.unit._unstaged_queue.put_nowait((path, {"never": 3}))
        rig.unit._unstaged_worker()
        assert written == [(path, {"a": 1}), (path, {"a": 2})]
        assert rig.unit._unstaged_queue.qsize() == 1


class TestAfcBMCUWriteUnstaged:
    def test_writes_json_through_a_temporary_file(self, monkeypatch: pytest.MonkeyPatch,
                                                  tmp_path: Any) -> None:
        rig = _filed(monkeypatch, tmp_path, connected=False)
        replaced: List[Any] = []
        real_replace = os.replace

        def replace(source: str, target: str) -> None:
            replaced.append((source, target))
            real_replace(source, target)
        monkeypatch.setattr(bmcu_module.os, "replace", replace)
        path = str(_file_of(tmp_path))
        entry = _record_file(staged=["lane1", "lane3"])
        rig.unit._write_unstaged(path, entry)
        assert replaced == [(f"{path}.tmp", path)]
        assert _file_of(tmp_path).read_text() == json.dumps({"BMCU_1": entry}, indent=4)
        # no temporary file is left (vars is the test's own AFC folder)
        assert sorted(item.name for item in tmp_path.iterdir()) == ["AFC.var.bmcu", "vars"]

    def test_other_units_entries_are_kept(self, monkeypatch: pytest.MonkeyPatch,
                                          tmp_path: Any) -> None:
        rig = _filed(monkeypatch, tmp_path, connected=False)
        _file_of(tmp_path).write_text(json.dumps({"BMCU_2": ["lane7"], "BMCU_1": ["old"]}))
        rig.unit._write_unstaged(str(_file_of(tmp_path)), _record_file())
        assert json.loads(_file_of(tmp_path).read_text()) == {"BMCU_2": ["lane7"],
                                                              "BMCU_1": _record_file()}

    @pytest.mark.parametrize("content", ["{not json", '["lane1"]'])
    def test_a_file_that_cannot_be_used_is_replaced(self, monkeypatch: pytest.MonkeyPatch,
                                                    tmp_path: Any, content: str) -> None:
        rig = _filed(monkeypatch, tmp_path, connected=False)
        _file_of(tmp_path).write_text(content)
        rig.unit._write_unstaged(str(_file_of(tmp_path)), _record_file())
        assert json.loads(_file_of(tmp_path).read_text()) == {"BMCU_1": _record_file()}
        assert rig.reactor.run_callbacks() == 1
        assert (rig.unit._unstaged_saved, rig.logger.messages) == (_record_file(), [])

    def test_a_failed_write_is_logged_on_the_reactor(self, monkeypatch: pytest.MonkeyPatch,
                                                     tmp_path: Any) -> None:
        rig = _filed(monkeypatch, tmp_path, connected=False)
        rig.unit._write_unstaged(str(tmp_path / "no_such_folder" / "AFC.var.bmcu"),
                                 _record_file())
        assert rig.logger.messages == []
        assert rig.reactor.run_callbacks() == 1
        assert [level for level, _text in rig.logger.messages] == ["error"]
        text = rig.logger.messages[0][1]
        assert text.startswith("BMCU BMCU_1: could not save the lane records: Error:[Errno 2] "
                               "No such file or directory: ")
        assert "Traceback (most recent call last)" in text


class TestAfcBMCUUnstagedWritten:
    def test_records_what_the_file_holds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._unstaged_written(_record_file(staged=["lane4"]))
        assert rig.unit._unstaged_saved == _record_file(staged=["lane4"])


class TestAfcBMCUUnstagedWriteFailed:
    def test_the_failed_entry_is_queued_again_next_time(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._unstaged_saved = _record_file()
        rig.unit._unstaged_queued = _record_file(staged=["lane2"])
        rig.unit._unstaged_write_failed("Error:disk full", _record_file(staged=["lane2"]))
        assert (rig.unit._unstaged_queued, rig.unit._unstaged_saved) == (
            _record_file(), _record_file())
        assert rig.logger.messages == [("error", "BMCU BMCU_1: could not save the lane "
                                                 "records: Error:disk full")]

    def test_a_newer_queued_entry_is_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._unstaged_queued = _record_file(staged=["lane3"])
        rig.unit._unstaged_write_failed("Error:disk full", _record_file(staged=["lane2"]))
        assert rig.unit._unstaged_queued == _record_file(staged=["lane3"])


class TestAfcBMCULogUnstagedError:
    def test_logs_the_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._log_unstaged_error("Error:disk full")
        assert rig.logger.messages == [("error", "BMCU BMCU_1: could not save the lane "
                                                 "records: Error:disk full")]


class TestAfcBMCUJoinUnstagedThread:
    def test_no_thread_does_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._join_unstaged_thread()
        assert (rig.unit._unstaged_thread, rig.unit._unstaged_queue.qsize()) == (None, 0)

    def test_the_thread_is_joined_on_disconnect(self, monkeypatch: pytest.MonkeyPatch,
                                                tmp_path: Any) -> None:
        rig = _filed(monkeypatch, tmp_path)
        rig.unit._set_strand(rig.lane("lane2"), "staged")
        thread = rig.unit._unstaged_thread
        assert thread is not None
        rig.unit._handle_klippy_disconnect()
        assert (thread.is_alive(), rig.unit._unstaged_thread) == (False, None)
        # what was queued was written before the thread ended
        assert json.loads(_file_of(tmp_path).read_text()) == {
            "BMCU_1": _record_file(staged=["lane2"])}
        # and a later change starts a new one
        rig.unit._set_strand(rig.lane("lane1"), "staged")
        assert rig.unit._unstaged_thread is not thread
        assert _units_file(rig, tmp_path) == {"BMCU_1": _record_file(staged=["lane1", "lane2"])}


class TestAfcBMCULoadStateUnitsFile:
    def test_round_trip_through_a_real_file(self, monkeypatch: pytest.MonkeyPatch,
                                            tmp_path: Any) -> None:
        first = _filed(monkeypatch, tmp_path, connected=False)
        first.unit._set_strand(first.lane("lane3"), "unretracted")
        first.unit._set_strand(first.lane("lane1"), "staged")
        _units_file(first, tmp_path)
        # A restart: a new unit reads its records back
        second = _filed(monkeypatch, tmp_path, prep_done=False, connected=False)
        second.unit._load_state()
        assert (second.unit._unretracted, second.unit._staged) == ({"lane3"}, {"lane1"})
        assert second.unit._unstaged_saved == _record_file(unretracted=["lane3"],
                                                           staged=["lane1"])
        assert second.unit._unstaged_queued == second.unit._unstaged_saved
        assert second.unit._migrate_staged == set()
        assert second.reactor.callbacks == []

    def test_missing_file_is_normal(self, monkeypatch: pytest.MonkeyPatch,
                                    tmp_path: Any) -> None:
        rig = _filed(monkeypatch, tmp_path, connected=False)
        rig.unit._load_state()
        assert (rig.unit._staged, rig.logger.messages) == (set(), [])
        assert rig.unit._migrate_staged == set(rig.unit.lanes)
        assert _units_file(rig, tmp_path) is None

    @pytest.mark.parametrize("content, problem", [
        ("{not json", "Expecting property name enclosed in double quotes: line 1 column 2 "
                      "(char 1)"),
        ('["lane1"]', "not a json object"),
    ])
    def test_a_file_that_cannot_be_read(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
                                        content: str, problem: str) -> None:
        rig = _filed(monkeypatch, tmp_path, connected=False)
        _file_of(tmp_path).write_text(content)
        rig.unit._load_state()
        assert rig.unit._staged == set()
        assert rig.logger.messages == [
            ("warning", f"BMCU BMCU_1: could not read {_file_of(tmp_path)}, starting with no "
                        f"lane records: {problem}")]

    def test_a_bad_entry_is_not_used(self, monkeypatch: pytest.MonkeyPatch,
                                     tmp_path: Any) -> None:
        rig = _filed(monkeypatch, tmp_path, connected=False)
        _file_of(tmp_path).write_text(json.dumps({"BMCU_1": {"version": 2}}))
        rig.unit._load_state()
        assert rig.logger.messages == [
            ("warning", f"BMCU BMCU_1: state file {_file_of(tmp_path)} not used: not a "
                        "version 1 lane record file")]

    def test_another_units_entry_is_not_this_units(self, monkeypatch: pytest.MonkeyPatch,
                                                   tmp_path: Any) -> None:
        rig = _filed(monkeypatch, tmp_path, connected=False)
        _file_of(tmp_path).write_text(json.dumps({"BMCU_2": _record_file(staged=["lane1"])}))
        rig.unit._load_state()
        assert (rig.unit._staged, rig.unit._unstaged_saved) == (set(), None)

    def test_newer_records_in_the_units_file_win_over_the_old_file(
            self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        rig = _filed(monkeypatch, tmp_path, connected=False)
        (tmp_path / "AFC_BMCU_BMCU_1.state.json").write_text(
            json.dumps(_record_file(unretracted=["lane2"])))
        _file_of(tmp_path).write_text(json.dumps({"BMCU_1": _record_file(staged=["lane3"])}))
        rig.unit._load_state()
        assert (rig.unit._unretracted, rig.unit._staged) == (set(), {"lane3"})
        assert rig.unit._unstaged_thread is None


class TestAfcBMCURestoredStateBeforePrep:
    def test_a_restored_lane_is_never_staged_and_the_others_are(
            self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        # AFC runs handle_connect (klippy:connect) before klippy:ready and before the PREP
        # command that calls each lane's prep_post_load.
        _file_of(tmp_path / "vars").write_text(
            '{"BMCU_1": {"version": 1, "unretracted": ["lane2"], "staged": []}}')
        rig = make_unit(monkeypatch)
        assert rig.unit._unretracted == {"lane2"}
        for name in ("lane1", "lane2", "lane3", "lane4"):
            lane = rig.lane(name)
            lane.load_to_hub = True
            lane.prep_state = True
            lane.dist_hub = 60.0
        rig.wire.present = [1, 1, 1, 1]
        for _ in range(3):
            _script(rig, reason=TARGET, measured_mm=60.0)
        for name in ("lane1", "lane2", "lane3", "lane4"):
            rig.unit.prep_post_load(rig.lane(name), gcmd=GCMD)
        rig.unit.on_filament_insert(rig.lane("lane2"), gcmd=GCMD)
        feeds = rig.wire.sent(MSG_FEED_DISTANCE)
        assert [struct.unpack("<BfBI", item[3])[0] for item in feeds] == [0, 2, 3]
        assert [rig.lane(name).loaded_to_hub for name in ("lane1", "lane2", "lane3", "lane4")
                ] == [True, True, True, True]
        assert rig.unit._unretracted == {"lane2"}
        assert rig.unit._staged == {"lane1", "lane3", "lane4"}


class TestAfcBMCURecordPark:
    def test_at_the_unit_clears_the_records(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        rig.unit._unretracted.add("lane1")
        rig.wire.route[0] = ROUTE_LOADED
        rig.unit._record_park(lane, False)
        assert lane.loaded_to_hub is True
        assert (rig.unit._unretracted, rig.unit._staged) == (set(), set())
        assert rig.wire.sent(MSG_MARK_UNLOADED)[0][3] == b"\x00"
        assert rig.wire.sent(MSG_MARK_LOADED) == []
        assert rig.wire.route[0] == ROUTE_EMPTY
        assert rig.logger.messages == []

    def test_at_the_merger_is_staged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        rig.unit._unretracted.add("lane1")
        rig.unit._record_park(lane, True)
        assert lane.loaded_to_hub is True
        assert (rig.unit._unretracted, rig.unit._staged) == (set(), {"lane1"})
        assert len(rig.wire.sent(MSG_MARK_UNLOADED)) == 1
        assert rig.wire.sent(MSG_MARK_LOADED) == []


class TestAfcBMCUMarkStrandLoaded:
    def test_commits_loaded_with_the_motion_idle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._mark_strand_loaded(rig.lane("lane3"))
        assert rig.wire.sent(MSG_MARK_LOADED)[0][3] == b"\x02"
        assert rig.wire.sent(MSG_SET_MOTION) == []
        assert rig.wire.route[2] == ROUTE_LOADED
        assert rig.logger.messages == []

    def test_without_a_link_it_warns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._mark_strand_loaded(rig.lane("lane1"))
        assert rig.logger.messages == [("warning", (
            "BMCU BMCU_1: not connected, lane1 not committed as occupied on the BMCU"))]

    def test_a_refusal_warns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.refuse[MSG_MARK_LOADED] = 35
        rig.unit._mark_strand_loaded(rig.lane("lane1"))
        assert rig.logger.messages == [("warning", (
            "BMCU BMCU_1: could not commit lane1 as occupied on the BMCU: BMCU BMCU_1: "
            "command rejected, error 35"))]


class TestAfcBMCUMarkStrandUnloaded:
    def test_commits_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.route[1] = ROUTE_UNCERTAIN
        rig.unit._mark_strand_unloaded(rig.lane("lane2"))
        assert rig.wire.sent(MSG_MARK_UNLOADED)[0][3] == b"\x01"
        assert rig.wire.route[1] == ROUTE_EMPTY
        assert rig.logger.messages == []

    def test_without_a_link_it_warns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._mark_strand_unloaded(rig.lane("lane1"))
        assert rig.logger.messages == [("warning", (
            "BMCU BMCU_1: not connected, lane1 not committed as clear on the BMCU"))]

    def test_a_refusal_warns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.refuse[MSG_MARK_UNLOADED] = 35
        rig.unit._mark_strand_unloaded(rig.lane("lane1"))
        assert rig.logger.messages == [("warning", (
            "BMCU BMCU_1: could not commit lane1 as clear on the BMCU: BMCU BMCU_1: "
            "command rejected, error 35"))]


class TestAfcBMCULanesInTheWay:
    def test_a_lane_with_its_tip_in_the_shared_path_is_found(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._unretracted.add("lane2")
        rig.unit._unretracted.add("lane4")
        assert rig.unit._lanes_in_the_way(rig.lane("lane1")) == [rig.lane("lane2"),
                                                                 rig.lane("lane4")]

    def test_a_lane_on_another_hub_is_not_in_the_way(self, monkeypatch: pytest.MonkeyPatch
                                                     ) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._unretracted.add("lane2")
        rig.lane("lane2").hub_obj = FakeHub(name="other_hub")
        assert rig.unit._lanes_in_the_way(rig.lane("lane1")) == []


class TestAfcBMCUClearSharedPath:
    BLOCKED = ("BMCU BMCU_1: tip past the merger of lane2, retract before loading lane1 "
               "(see the prompt)")

    def test_a_free_path_loads_as_before(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        retract = Recorder()
        monkeypatch.setattr(rig.unit, "_retract_lane", retract)
        assert rig.unit._clear_shared_path(connection_of(rig), rig.lane("lane1"), gcmd=GCMD) is True
        assert retract.called is False
        assert rig.logger.messages == []
        assert _failures(rig) == []
        assert rig.afc.error.AFC_error.called is False

    def test_the_unit_mode_retracts_every_lane_in_the_way(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"lane_change_retract": "unit"})
        rig.unit._unretracted.add("lane2")
        rig.unit._unretracted.add("lane3")
        retract = Recorder(result=None)
        monkeypatch.setattr(rig.unit, "_retract_lane", retract)
        conn = connection_of(rig)
        assert rig.unit._clear_shared_path(conn, rig.lane("lane1"), gcmd=GCMD) is True
        assert retract.calls == [((conn, rig.lane("lane2")), {}),
                                 ((conn, rig.lane("lane3")), {})]
        assert rig.logger.messages == []
        assert _failures(rig) == []

    def test_a_failed_read_after_the_retracts_is_only_logged(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"lane_change_retract": "unit"})
        rig.unit._unretracted.add("lane2")
        monkeypatch.setattr(rig.unit, "_retract_lane", Recorder(result=None))
        conn = connection_of(rig)
        monkeypatch.setattr(conn, "refresh", Recorder(raises=BMCUError("no reply")))
        assert rig.unit._clear_shared_path(conn, rig.lane("lane1"), gcmd=GCMD) is True
        assert rig.logger.messages == [
            ("debug", "BMCU BMCU_1: status refresh after the retract failed: no reply")]

    def test_the_rewind_option_retracts_without_asking(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"rewind_on_unload": True})
        assert rig.unit.lane_change_retract == "ask"
        rig.unit._unretracted.add("lane2")
        retract = Recorder(result=None)
        monkeypatch.setattr(rig.unit, "_retract_lane", retract)
        assert rig.unit._clear_shared_path(connection_of(rig), rig.lane("lane1"), gcmd=GCMD) is True
        assert retract.call_count == 1
        assert rig.logger.messages == []

    def test_a_failed_retract_fails_the_load_and_stops_there(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"lane_change_retract": "unit"})
        rig.unit._unretracted.add("lane2")
        rig.unit._unretracted.add("lane3")
        retract = Recorder(result="BMCU BMCU_1: could not retract lane2: jammed")
        monkeypatch.setattr(rig.unit, "_retract_lane", retract)
        assert rig.unit._clear_shared_path(connection_of(rig), rig.lane("lane1"),
                                           gcmd=GCMD) is False
        assert retract.call_count == 1
        assert _failures(rig) == [("BMCU BMCU_1: could not retract lane2: jammed", False)]

    def test_ask_shows_the_prompt_and_fails_without_a_pause_outside_a_print(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._unretracted.add("lane2")
        rig.unit._unretracted.add("lane3")
        retract = Recorder()
        monkeypatch.setattr(rig.unit, "_retract_lane", retract)
        assert rig.unit._clear_shared_path(connection_of(rig), rig.lane("lane1"),
                                           gcmd=GCMD) is False
        assert retract.called is False
        raw = [msg for kind, msg in rig.logger.messages if kind == "raw"]
        assert raw[0] == "// action:prompt_begin BMCU_1 lane change"
        assert raw[1] == "// action:prompt_text Tip past the merger: lane2, lane3."
        assert raw[3] == ("// action:prompt_button Retract lane2, lane3 with the BMCU|"
                          "AFC_BMCU_CLEAR_LANE UNIT=BMCU_1 LANE=lane2,lane3 LOAD=lane1|primary")
        assert rig.afc.error.AFC_error.call_args_list[0].args == (
            "BMCU BMCU_1: tip past the merger of lane2, lane3, retract before loading lane1 "
            "(see the prompt)",)
        assert rig.afc.error.AFC_error.call_args_list[0].kwargs == {"pause": False,
                                                                    "gcmd": GCMD}
        assert rig.afc.error.handle_lane_failure.called is False

    def test_ask_pauses_in_a_print(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.afc.function.in_print.return_value = True
        rig.unit._unretracted.add("lane2")
        assert rig.unit._clear_shared_path(connection_of(rig), rig.lane("lane1"),
                                           gcmd=GCMD) is False
        assert _failures(rig) == [(self.BLOCKED, True)]
        assert rig.afc.error.AFC_error.called is False
        assert rig.afc.error.handle_lane_failure.call_args.args[0] is rig.lane("lane1")


class TestAfcBMCUPromptLaneChange:
    def test_the_prompt_names_the_lane_and_carries_the_four_buttons(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._prompt_lane_change(rig.lane("lane1"), [rig.lane("lane2")])
        base = "AFC_BMCU_CLEAR_LANE UNIT=BMCU_1 LANE=lane2 LOAD=lane1"
        assert rig.logger.messages == [
            ("raw", "// action:prompt_begin BMCU_1 lane change"),
            ("raw", "// action:prompt_text Tip past the merger: lane2."),
            ("raw", "// action:prompt_text lane1 cannot load until they are retracted."),
            ("raw", f"// action:prompt_button Retract lane2 with the BMCU|{base}|primary"),
            ("raw", "// action:prompt_button Always retract with the BMCU|"
                    f"{base} ALWAYS=1|secondary"),
            ("raw", "// action:prompt_button I pulled lane2 back by hand|"
                    f"{base} MANUAL=1|secondary"),
            ("raw", "// action:prompt_footer_button Cancel|RESPOND TYPE=command "
                    "MSG=action:prompt_end|warning"),
            ("raw", "// action:prompt_show"),
        ]


class TestAfcBMCUMergerRetractMm:

    def test_a_saved_unload_length_from_another_layout_is_not_used(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        hub = rig.lane("lane2").hub_obj
        hub.afc_bowden_length = 120.0
        hub.afc_unload_bowden_length = 1752.66
        assert rig.unit._merger_retract_mm(rig.lane("lane2")) == 150.0

    @pytest.mark.parametrize("bowden", [0.0, -1.0])
    def test_a_hub_without_a_bowden_length_uses_unload_retract(
            self, monkeypatch: pytest.MonkeyPatch, bowden: float) -> None:
        rig = make_unit(monkeypatch)
        rig.lane("lane2").hub_obj.afc_bowden_length = bowden
        assert rig.unit._merger_retract_mm(rig.lane("lane2")) == rig.unit.unload_retract


class TestAfcBMCUPullToMerger:
    def test_pulls_the_merger_distance_on_the_lanes_channel_and_commits_empty(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        retracts = Recorder(result={"buffer_pct": 50, "encoder_mm": 930.0})
        monkeypatch.setattr(rig.unit, "_retract_distance", retracts)
        rig.wire.route[1] = ROUTE_LOADED
        conn = connection_of(rig)
        assert rig.unit._pull_to_merger(conn, rig.lane("lane2")) == (
            {"buffer_pct": 50, "encoder_mm": 930.0}, True)
        assert retracts.calls == [((conn, 1, 930.0), {"from_rest": True})]
        # the caller commits the route
        assert rig.wire.route[1] == ROUTE_LOADED
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []

    def test_what_the_unload_left_behind_the_head_comes_off_the_distance(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        retracts = Recorder(result={"buffer_pct": 50, "encoder_mm": 780.0})
        monkeypatch.setattr(rig.unit, "_retract_distance", retracts)
        rig.unit._unload_past_head_mm[1] = 150.0
        conn = connection_of(rig)
        assert rig.unit._pull_to_merger(conn, rig.lane("lane2")) == (
            {"buffer_pct": 50, "encoder_mm": 780.0}, True)
        assert retracts.calls == [((conn, 1, 780.0), {"from_rest": True})]
        assert rig.unit._unload_past_head_mm == {}
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: the unload left lane2 150mm behind the head, 780mm of the "
                     "930mm to the merger are left")]

    def test_a_tip_the_unload_left_behind_the_merger_is_not_pulled(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        retracts = Recorder(result={"buffer_pct": 50, "encoder_mm": 930.0})
        monkeypatch.setattr(rig.unit, "_retract_distance", retracts)
        rig.unit._unload_past_head_mm[1] = 925.0
        conn = connection_of(rig)
        pulled, behind = rig.unit._pull_to_merger(conn, rig.lane("lane2"))
        assert (pulled["encoder_mm"], behind) == (0.0, True)
        assert retracts.called is False
        assert rig.unit._unload_past_head_mm == {}

    def test_a_failed_pull_keeps_what_the_unload_left(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        monkeypatch.setattr(rig.unit, "_retract_distance", Recorder(raises=BMCUError("jam")))
        rig.unit._unload_past_head_mm[1] = 150.0
        with pytest.raises(BMCUError, match="jam"):
            rig.unit._pull_to_merger(connection_of(rig), rig.lane("lane2"))
        assert rig.unit._unload_past_head_mm == {1: 150.0}

    def test_a_buffer_at_a_stop_raises_before_the_pull(self, monkeypatch: pytest.MonkeyPatch
                                                       ) -> None:
        rig = make_unit(monkeypatch)
        retracts = Recorder(result={"buffer_pct": 50, "encoder_mm": 930.0})
        monkeypatch.setattr(rig.unit, "_retract_distance", retracts)
        rig.wire.buffer_pct = [2] * 4
        connection_of(rig).refresh()
        with pytest.raises(BMCUError, match="buffer stayed at 2% before the pull-back"):
            rig.unit._pull_to_merger(connection_of(rig), rig.lane("lane2"))
        assert retracts.called is False


class TestAfcBMCURetractLane:
    @staticmethod
    def _stub(rig: UnitRig, monkeypatch: pytest.MonkeyPatch, encoder_mm: float = 930.0) -> Any:
        pulls = Recorder(result={"buffer_pct": 50, "encoder_mm": encoder_mm,
                                 "held_s": 0.0})
        monkeypatch.setattr(rig.unit, "_pull_back", pulls)
        return pulls

    def test_pulls_back_to_the_merger_and_feeds_nothing(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        pulls = self._stub(rig, monkeypatch)
        lane = rig.lane("lane2")
        rig.unit._unretracted.add("lane2")
        rig.wire.route[1] = ROUTE_LOADED
        assert rig.unit._retract_lane(connection_of(rig), lane) is None
        assert pulls.calls == [((connection_of(rig), 1, 60.0), {})]
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert (rig.unit._strand_of(lane), lane.loaded_to_hub) == ("staged", True)
        assert rig.unit._unretracted == set()
        assert rig.wire.route[1] == ROUTE_EMPTY
        assert rig.afc.save_vars.call_count == 1
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: retracting lane2 to the merger"),
            ("info", "BMCU BMCU_1: pulled lane2 back 930mm, behind the merger"),
            ("info", "BMCU BMCU_1: lane2 is clear of the shared path")]

    def test_a_pull_that_ended_short_is_recorded_at_the_unit_and_not_fed(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        self._stub(rig, monkeypatch, 300.4)
        lane = rig.lane("lane2")
        rig.unit._unretracted.add("lane2")
        assert rig.unit._retract_lane(connection_of(rig), lane) is None
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert (rig.unit._strand_of(lane), lane.loaded_to_hub) == (None, True)
        assert rig.wire.route[1] == ROUTE_EMPTY
        assert ("info", "BMCU BMCU_1: pulled lane2 back 300mm, to its switch"
                ) in rig.logger.messages

    def test_without_staging_the_tip_is_pulled_to_the_switch(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        self._stub(rig, monkeypatch, 1510.4)
        lane = rig.lane("lane2")
        rig.unit._at_head.add("lane2")
        rig.wire.route[1] = ROUTE_LOADED
        assert rig.unit._retract_lane(connection_of(rig), lane, stage=False) is None
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert rig.unit._strand_of(lane) is None
        assert rig.unit._at_head == set()
        assert rig.wire.route[1] == ROUTE_EMPTY
        assert lane.loaded_to_hub is True
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: retracting lane2 out of the shared path"),
            ("info", "BMCU BMCU_1: pulled lane2 back 1510mm to its switch"),
            ("info", "BMCU BMCU_1: lane2 is clear of the shared path")]

    def test_an_eject_pull_that_used_the_whole_length_leaves_the_tip_in_the_tube(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        self._stub(rig, monkeypatch, 2000.0)
        lane = rig.lane("lane2")
        rig.unit._at_head.add("lane2")
        rig.wire.route[1] = ROUTE_UNCERTAIN
        connection_of(rig).refresh()
        assert rig.unit._retract_lane(connection_of(rig), lane, stage=False) == (
            "BMCU BMCU_1: pulled lane2 back 2000mm of 2000mm; the tip is still in the tube")
        assert rig.unit._unretracted == {"lane2"}
        assert rig.unit._at_head == set()
        assert lane.loaded_to_hub is True
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []
        assert [item[3] for item in rig.wire.sent(MSG_MARK_LOADED)] == [b"\x01"]
        assert rig.wire.route[1] == ROUTE_LOADED
        assert rig.afc.save_vars.call_count == 0

    def test_a_failed_pull_back_fails_and_keeps_the_record(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        monkeypatch.setattr(rig.unit, "_pull_back", Recorder(raises=BMCUError("jammed")))
        lane = rig.lane("lane2")
        rig.unit._unretracted.add("lane2")
        assert rig.unit._retract_lane(connection_of(rig), lane) == (
            "BMCU BMCU_1: could not retract lane2: jammed")
        assert "lane2" in rig.unit._unretracted
        assert rig.afc.save_vars.call_count == 0
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: retracting lane2 to the merger")]

    def test_a_buffer_at_a_stop_fails_before_the_pull_back(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        pulls = self._stub(rig, monkeypatch)
        rig.wire.buffer_pct = [2] * 4
        connection_of(rig).refresh()
        lane = rig.lane("lane2")
        rig.unit._unretracted.add("lane2")
        assert rig.unit._retract_lane(connection_of(rig), lane) == (
            "BMCU BMCU_1: could not retract lane2: BMCU BMCU_1: buffer stayed at 2% before "
            "the pull-back")
        assert pulls.called is False
        assert "lane2" in rig.unit._unretracted

    def test_a_refused_empty_commit_fails_the_retract(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        self._stub(rig, monkeypatch)
        rig.unit._unretracted.add("lane2")
        rig.wire.refuse[MSG_MARK_UNLOADED] = 35
        assert rig.unit._retract_lane(connection_of(rig), rig.lane("lane2")) == (
            "BMCU BMCU_1: could not retract lane2: BMCU BMCU_1: command rejected, error 35")
        assert rig.unit._unretracted == {"lane2"}


class TestAfcBMCUCmdAFCClearLane:
    @staticmethod
    def _rig(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> Any:
        rig = make_unit(monkeypatch, **kwargs)
        rig.afc.lanes = {name: rig.lane(name) for name in ("lane1", "lane2")}
        scripts: List[str] = []
        rig.unit.gcode.run_script_from_command = scripts.append  # type: ignore[method-assign]
        rig.unit._unretracted.add("lane2")
        return rig, scripts

    def test_an_unknown_lane_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, scripts = self._rig(monkeypatch)
        gcmd = FakeGcmd(LANE="lane9")
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(gcmd)
        assert gcmd.responses == ["Lane lane9 is not on unit BMCU_1"]
        assert scripts == []
        assert rig.wire.sent(MSG_SET_MOTION) == []

    def test_a_missing_lane_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _scripts = self._rig(monkeypatch)
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(gcmd)
        assert gcmd.responses == ["BMCU BMCU_1: LANE needs at least one lane"]

    def test_a_lane_that_is_not_unretracted_is_refused(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, scripts = self._rig(monkeypatch)
        retract = Recorder(result=None)
        monkeypatch.setattr(rig.unit, "_retract_lane", retract)
        gcmd = FakeGcmd(LANE="lane1", LOAD="lane2")
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(gcmd)
        assert gcmd.responses == [
            "BMCU BMCU_1: lane1 has no tip past the merger to retract"]
        assert retract.called is False
        assert scripts == []

    def test_a_failed_retract_stops_before_the_next_lane(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, scripts = self._rig(monkeypatch)
        rig.unit._unretracted.add("lane3")
        retract = Recorder(result="BMCU BMCU_1: could not retract lane2: jammed")
        monkeypatch.setattr(rig.unit, "_retract_lane", retract)
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(FakeGcmd(LANE="lane2,lane3", LOAD="lane1"))
        assert retract.call_count == 1
        assert scripts == []

    def test_one_bad_lane_in_the_list_refuses_all_before_any_motion(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, scripts = self._rig(monkeypatch)
        retract = Recorder(result=None)
        monkeypatch.setattr(rig.unit, "_retract_lane", retract)
        gcmd = FakeGcmd(LANE="lane2,lane9")
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(gcmd)
        assert gcmd.responses == ["Lane lane9 is not on unit BMCU_1"]
        assert retract.called is False
        assert rig.unit._unretracted == {"lane2"}

    def test_manual_records_every_lane_as_clear(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, scripts = self._rig(monkeypatch)
        rig.unit._unretracted.add("lane3")
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(FakeGcmd(LANE="lane2,lane3", MANUAL=1))
        assert rig.unit._unretracted == set()
        assert rig.logger.messages == [
            ("raw", "// action:prompt_end"),
            ("info", "BMCU BMCU_1: lane2 recorded as pulled back by hand"),
            ("info", "BMCU BMCU_1: lane3 recorded as pulled back by hand")]
        assert rig.afc.save_vars.call_count == 1

    def test_a_lane_in_the_toolhead_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, scripts = self._rig(monkeypatch)
        rig.lane("lane2").tool_loaded = True
        gcmd = FakeGcmd(LANE="lane2", LOAD="lane1")
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(gcmd)
        assert gcmd.responses == [
            "BMCU BMCU_1: lane2 is loaded in the toolhead, run TOOL_UNLOAD first"]
        assert "lane2" in rig.unit._unretracted
        assert scripts == []

    def test_a_load_target_that_is_not_a_lane_is_refused(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, scripts = self._rig(monkeypatch)
        gcmd = FakeGcmd(LANE="lane2", LOAD="lane9")
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(gcmd)
        assert gcmd.responses == ["Lane lane9 to load is not a lane"]
        assert "lane2" in rig.unit._unretracted
        assert scripts == []

    def test_retracts_with_the_bmcu_closes_the_prompt_and_loads(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, scripts = self._rig(monkeypatch)
        retract = Recorder(result=None)
        monkeypatch.setattr(rig.unit, "_retract_lane", retract)
        gcmd = FakeGcmd(LANE="lane2", LOAD="lane1")
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(gcmd)
        assert retract.calls == [((connection_of(rig), rig.lane("lane2")), {})]
        assert rig.logger.messages == [("raw", "// action:prompt_end")]
        assert scripts == ["TOOL_LOAD LANE=lane1"]
        assert rig.afc.function.ConfigRewrite.called is False
        assert rig.unit.lane_change_retract == "ask"
        assert gcmd.responses == []
        assert rig.unit._operation_active is False

    def test_a_failed_retract_closes_the_prompt_and_still_saves_always(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, scripts = self._rig(monkeypatch)
        monkeypatch.setattr(rig.unit, "_retract_lane",
                            Recorder(result="BMCU BMCU_1: could not retract lane2: jammed"))
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(FakeGcmd(LANE="lane2", LOAD="lane1", ALWAYS=1))
        # the prompt is closed before the retract starts, so it never stays up over a failure
        assert rig.logger.messages == [
            ("raw", "// action:prompt_end"),
            ("error", "BMCU BMCU_1: could not retract lane2: jammed")]
        assert scripts == []
        assert rig.unit.lane_change_retract == "unit"
        assert rig.afc.function.ConfigRewrite.call_count == 1

    def test_the_prompt_closes_before_the_retract_starts(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _scripts = self._rig(monkeypatch)
        seen: List[Any] = []
        monkeypatch.setattr(rig.unit, "_retract_lane",
                            lambda conn, lane: seen.append(list(rig.logger.messages)))
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(FakeGcmd(LANE="lane2"))
        assert seen == [[("raw", "// action:prompt_end")]]

    def test_a_refused_manual_keeps_the_prompt_open(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _scripts = self._rig(monkeypatch)
        rig.unit._unretracted.add("lane2")
        _on_head(rig, "lane2")
        gcmd = FakeGcmd(LANE="lane2", MANUAL=1, ALWAYS=1)
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(gcmd)
        assert rig.logger.messages == []
        assert rig.unit.lane_change_retract == "ask"

    def test_a_disconnected_unit_does_not_retract(self, monkeypatch: pytest.MonkeyPatch
                                                  ) -> None:
        rig, scripts = self._rig(monkeypatch, connected=False)
        gcmd = FakeGcmd(LANE="lane2", LOAD="lane1")
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(gcmd)
        assert gcmd.responses == ["BMCU BMCU_1 not connected"]
        assert scripts == []
        assert "lane2" in rig.unit._unretracted

    def test_always_writes_the_option_after_the_retract(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, scripts = self._rig(monkeypatch)
        monkeypatch.setattr(rig.unit, "_retract_lane", Recorder(result=None))
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(FakeGcmd(LANE="lane2", LOAD="lane1", ALWAYS=1))
        assert rig.unit.lane_change_retract == "unit"
        assert rig.afc.function.ConfigRewrite.call_args_list[0].args == (
            "AFC_BMCU BMCU_1", "lane_change_retract", "unit", "\n lane_change_retract: unit")
        assert rig.afc.function.ConfigRewrite.call_count == 1
        assert scripts == ["TOOL_LOAD LANE=lane1"]

    def test_manual_only_records_the_lane_as_clear(self, monkeypatch: pytest.MonkeyPatch
                                                   ) -> None:
        rig, scripts = self._rig(monkeypatch)
        retract = Recorder(result=None)
        monkeypatch.setattr(rig.unit, "_retract_lane", retract)
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(FakeGcmd(LANE="lane2", LOAD="lane1", MANUAL=1))
        assert retract.called is False
        assert rig.wire.sent(MSG_SET_MOTION) == []
        assert "lane2" not in rig.unit._unretracted
        assert rig.afc.save_vars.call_count == 1
        assert rig.logger.messages == [
            ("raw", "// action:prompt_end"),
            ("info", "BMCU BMCU_1: lane2 recorded as pulled back by hand")]
        assert scripts == ["TOOL_LOAD LANE=lane1"]
        assert rig.afc.function.ConfigRewrite.called is False

    def test_manual_works_without_a_link(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _scripts = self._rig(monkeypatch, connected=False)
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(FakeGcmd(LANE="lane2", MANUAL=1))
        assert "lane2" not in rig.unit._unretracted


# Carry forward from the head

REFUSAL = ("The head sensor of extruder detects filament before lane1 loads, and it still does "
           "after each lane of BMCU_1 on that head was pulled back 50mm and fed back: no lane of "
           "this unit holds it. Take the filament out of the head by hand, then load lane1 "
           "again.")
AT_HEAD_TEXT = ("lane1 is already at the head sensor of extruder; carrying on from the head")
IN_NOZZLE_TEXT = ("lane1 is already in the nozzle of extruder (its last load pushed it "
                  "there); carrying on to the purge")


def _on_head(rig: UnitRig, name: str = "lane1") -> Any:
    """
    The head sensor reads filament and AFC is loading nothing.

    :param rig: the unit rig
    :param name: the lane whose sensor reads
    :return FakeLane: the lane
    """
    rig.afc.current_loading = None  # type: ignore[attr-defined]
    lane = rig.lane(name)
    lane.sensor = True
    return lane


def _strand_at_head(rig: UnitRig, holder: str, reader: str, refeeds: bool = False) -> None:
    """
    The head sensor as the holder lane's strand trips it: it reads until that channel's
    odometer moves back, on the reader lane (the one whose load reads the sensor).

    :param rig: the unit rig
    :param holder: the lane whose strand is at the sensor
    :param reader: the lane the sensor is read through
    :param refeeds: True when a feed of the holder's channel brings the strand back to it
    """
    channel = int(holder[-1]) - 1
    at_m = rig.wire.meters[channel]
    rig.lane(reader).get_toolhead_pre_sensor_state = (  # type: ignore[method-assign]
        lambda: rig.wire.meters[channel] >= at_m)
    if refeeds:
        def arrive(op: Dict[str, Any]) -> None:
            if op["channel"] == channel:
                rig.wire.meters[channel] = at_m
        rig.wire.on_op_start = arrive


def _route(rig: UnitRig, **routes: int) -> None:
    """
    Set the firmware routes by lane name and take a fresh status.

    :param rig: the unit rig
    :param routes: route values by lane
    """
    for name, route in routes.items():
        rig.wire.route[int(name[-1]) - 1] = route
    connection_of(rig).refresh()


class TestAfcBMCUHeadHolders:
    def test_no_other_lane_holds_a_free_head(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        assert rig.unit._head_holders(rig.lane("lane1"), connection_of(rig)) == []

    def test_the_extruders_loaded_lane_holds_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.extruder.lane_loaded = "lane9"
        assert rig.unit._head_holders(rig.lane("lane1")) == ["lane9"]

    def test_the_lane_itself_loaded_is_not_another_holder(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.extruder.lane_loaded = "lane1"
        assert rig.unit._head_holders(rig.lane("lane1")) == []

    @pytest.mark.parametrize("record", ["_at_head", "_in_tool"])
    def test_a_recorded_lane_on_the_extruder_holds_it(
            self, monkeypatch: pytest.MonkeyPatch, record: str) -> None:
        rig = make_unit(monkeypatch)
        getattr(rig.unit, record).add("lane3")
        assert rig.unit._head_holders(rig.lane("lane1")) == ["lane3"]

    def test_a_lane_in_the_toolhead_holds_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.lane("lane2").tool_loaded = True
        assert rig.unit._head_holders(rig.lane("lane1")) == ["lane2"]

    def test_a_loaded_route_holds_it_only_when_routes_are_read(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _route(rig, lane4=ROUTE_LOADED)
        assert rig.unit._head_holders(rig.lane("lane1")) == []
        assert rig.unit._head_holders(rig.lane("lane1"), connection_of(rig)) == ["lane4"]

    def test_an_uncommitted_route_alone_does_not_hold_it(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # every feed and pull-back leaves one, also PREP's pull and push
        rig = make_unit(monkeypatch)
        _route(rig, lane4=ROUTE_UNCERTAIN)
        assert rig.unit._head_holders(rig.lane("lane1"), connection_of(rig)) == []

    def test_a_staged_lane_with_an_uncommitted_route_does_not_hold_it(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._staged.add("lane4")
        _route(rig, lane4=ROUTE_UNCERTAIN)
        assert rig.unit._head_holders(rig.lane("lane1"), connection_of(rig)) == []

    def test_a_lane_on_another_extruder_does_not_hold_it(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        other = FakeExtruder("extruder1")
        rig.lane("lane2").extruder_obj = other
        rig.lane("lane2").tool_loaded = True
        rig.unit._at_head.add("lane2")
        _route(rig, lane2=ROUTE_LOADED)
        assert rig.unit._head_holders(rig.lane("lane1"), connection_of(rig)) == []

    def test_the_names_are_sorted_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.extruder.lane_loaded = "lane3"
        rig.lane("lane3").tool_loaded = True
        rig.unit._at_head.add("lane3")
        rig.unit._in_tool.add("lane2")
        assert rig.unit._head_holders(rig.lane("lane1")) == ["lane2", "lane3"]


class TestAfcBMCUStrandState:
    @staticmethod
    def _state(rig: UnitRig, name: str = "lane1") -> Any:
        rig.afc.current_loading = None  # type: ignore[attr-defined]
        return rig.unit._strand_state(connection_of(rig), rig.lane(name), rig.extruder)

    def test_filament_nobody_knows_is_not_the_lanes(self, monkeypatch: pytest.MonkeyPatch
                                                    ) -> None:
        rig = make_unit(monkeypatch)
        assert self._state(rig) is None

    def test_an_in_tool_record_is_in_the_nozzle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._in_tool.add("lane1")
        assert self._state(rig) == "in_tool"

    def test_a_loaded_route_alone_is_no_evidence(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # every strand in the shared path reads LOADED: the pull on the lanes settles it
        rig = make_unit(monkeypatch)
        _route(rig, lane1=ROUTE_LOADED)
        assert self._state(rig) is None

    def test_the_extruder_reporting_the_lane_loaded_is_in_the_nozzle(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.extruder.lane_loaded = "lane1"
        assert self._state(rig) == "in_tool"

    def test_an_at_head_record_is_at_the_head(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._at_head.add("lane1")
        assert self._state(rig) == "at_head"

    def test_a_load_afc_started_for_the_lane_is_no_evidence(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # AFC sets it for every load, also when another lane's strand is at the sensor
        rig = make_unit(monkeypatch)
        rig.afc.current_loading = "lane1"  # type: ignore[attr-defined]
        assert rig.unit._strand_state(connection_of(rig), rig.lane("lane1"),
                                      rig.extruder) is None

    @pytest.mark.parametrize("record", ["_at_head", "_unretracted"])
    def test_a_strand_left_in_the_tube_is_at_the_head_though_its_route_reads_loaded(
            self, monkeypatch: pytest.MonkeyPatch, record: str) -> None:
        rig = make_unit(monkeypatch)
        getattr(rig.unit, record).add("lane1")
        _route(rig, lane1=ROUTE_LOADED)
        assert self._state(rig) == "at_head"

    def test_the_nozzle_wins_over_the_head(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._in_tool.add("lane1")
        rig.unit._at_head.add("lane1")
        _route(rig, lane1=ROUTE_UNCERTAIN)
        assert self._state(rig) == "in_tool"

    def test_another_lane_holding_the_head_makes_it_not_the_lanes(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._at_head.add("lane1")
        rig.lane("lane2").tool_loaded = True
        assert self._state(rig) is None

    def test_afc_loading_another_lane_makes_it_not_the_lanes(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._at_head.add("lane1")
        assert self._state(rig) == "at_head"
        rig.afc.current_loading = "lane2"  # type: ignore[attr-defined]
        assert rig.unit._strand_state(connection_of(rig), rig.lane("lane1"),
                                      rig.extruder) is None


class TestAfcBMCULoadInnerCarry:
    def test_filament_nobody_knows_is_refused_with_the_real_routes(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _on_head(rig)
        monkeypatch.setattr(rig.unit, "_find_head_strand", Recorder(result=None))
        assert _load(rig) is False
        assert _failures(rig) == [(REFUSAL, False)]
        assert rig.wire.sent(MSG_FEED_TO_CONTACT) == []
        assert rig.wire.sent(MSG_MARK_LOADED) == []
        assert rig.logger.messages == []

    def test_the_refusal_asks_for_a_resume_in_a_print(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.afc.function.in_print.return_value = True
        _on_head(rig)
        monkeypatch.setattr(rig.unit, "_find_head_strand", Recorder(result=None))
        assert _load(rig) is False
        assert _failures(rig) == [(
            REFUSAL + "\nOnce cleared, click resume to continue printing", True)]

    @pytest.mark.parametrize("holder,command", [
        ("tool_loaded", "TOOL_UNLOAD LANE=lane2"),
        ("in_tool", "SET_LANE_LOADED LANE=lane2 then TOOL_UNLOAD LANE=lane2"),
        ("loading", "AFC_BMCU_CLEAR_LANE UNIT=BMCU_1 LANE=lane2"),
        ("extruder", "TOOL_UNLOAD LANE=lane2")])
    def test_own_filament_is_refused_while_another_lane_holds_the_head(
            self, monkeypatch: pytest.MonkeyPatch, holder: str, command: str) -> None:
        rig = make_unit(monkeypatch)
        _on_head(rig)
        rig.unit._at_head.add("lane1")
        if holder == "tool_loaded":
            rig.lane("lane2").tool_loaded = True
        elif holder == "in_tool":
            rig.unit._in_tool.add("lane2")
        elif holder == "loading":
            rig.afc.current_loading = "lane2"  # type: ignore[attr-defined]
        else:
            rig.extruder.lane_loaded = "lane2"
        assert _load(rig) is False
        assert _failures(rig) == [(
            "The head sensor of extruder detects filament before lane1 loads, and lane2 holds "
            f"that head. lane2: {command}. Then load lane1 again.", False)]
        assert rig.wire.sent(MSG_MARK_LOADED) == []
        assert rig.afc.move_e_pos.calls == []

    def test_own_filament_is_not_refused_for_a_staged_neighbour(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _on_head(rig)
        rig.unit._at_head.add("lane1")
        rig.unit._staged.add("lane2")
        _route(rig, lane2=ROUTE_UNCERTAIN)
        assert _load(rig) is True
        assert _failures(rig) == []

    def test_the_head_sensor_is_read_once_before_the_decision(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.afc.current_loading = None  # type: ignore[attr-defined]
        lane = rig.lane("lane1")
        lane.sensor_readings = [True]
        assert _load(rig) is False
        assert lane.sensor_readings == []

    def test_a_lane_at_the_head_loads_from_the_head_without_the_bmcu_feed(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _on_head(rig)
        rig.unit._at_head.add("lane1")
        lane.loaded_to_hub = False
        assert _load(rig) is True
        assert rig.wire.sent(MSG_FEED_TO_CONTACT) == []
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert len(rig.wire.sent(MSG_MARK_LOADED)) == 1
        assert _motions(rig) == [bytes([0, MOTION_ON_USE])]
        assert rig.wire.route[0] == ROUTE_LOADED
        assert rig.afc.move_e_pos.calls == [((72.0, 25.0, "tool stn"), {})]
        assert lane.loaded_to_hub is True
        assert _failures(rig) == []
        assert rig.logger.messages == [
            ("raw", AT_HEAD_TEXT),
            ("info", "BMCU load: advancing tool_stn 72mm to nozzle for lane1")]

    def test_a_lane_in_the_nozzle_goes_straight_to_the_purge(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _on_head(rig)
        rig.unit._in_tool.add("lane1")
        lane.tool_loaded = True
        lane._load_state = False
        _route(rig, lane1=ROUTE_UNCERTAIN)
        assert _load(rig) is True
        assert rig.wire.sent(MSG_FEED_TO_CONTACT) == []
        assert len(rig.wire.sent(MSG_MARK_LOADED)) == 1
        assert _motions(rig) == [bytes([0, MOTION_ON_USE])]
        assert rig.wire.route[0] == ROUTE_LOADED
        assert connection_of(rig).channel_route(0) == ROUTE_LOADED
        assert rig.afc.move_e_pos.calls == []
        assert lane.activate_toolhead_extruder.call_count == 0
        assert lane.loaded_to_hub is True
        assert lane._load_state is True
        assert rig.logger.messages == [("raw", IN_NOZZLE_TEXT)]

    def test_a_refused_follow_start_from_the_nozzle_fails(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _on_head(rig)
        rig.unit._in_tool.add("lane1")
        rig.wire.refuse[MSG_SET_MOTION] = 35
        assert _load(rig) is False
        assert _failures(rig) == [(
            "BMCU could not start following the extruder for lane1: BMCU BMCU_1: command "
            "rejected, error 35", False)]
        assert rig.logger.messages == []
        assert rig.unit._in_tool == {"lane1"}

    def test_a_failed_refresh_after_the_follow_start_fails(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _on_head(rig)
        rig.unit._in_tool.add("lane1")

        def refresh() -> Dict[str, Any]:
            raise BMCUError("no status")
        connection_of(rig).refresh = refresh  # type: ignore[method-assign]
        assert _load(rig) is False
        assert _failures(rig) == [(
            "BMCU could not start following the extruder for lane1: no status", False)]

    def test_a_good_load_from_the_nozzle_forgets_the_record(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _on_head(rig)
        rig.unit._in_tool.add("lane1")
        assert rig.unit.unit_load_lane(rig.lane("lane1"), rig.extruder, gcmd=GCMD) is True
        assert rig.unit._in_tool == set()
        assert rig.lane("lane1").status == AFCLaneState.TOOL_LOADED

    def test_a_good_feed_records_the_strand_at_the_head(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._staged.add("lane1")
        _arrive(rig)
        rig.wire.refuse[MSG_MARK_LOADED] = 35
        assert _load(rig) is False
        assert rig.unit._at_head == {"lane1"}
        assert rig.unit._staged == set()
        assert rig.lane("lane1").loaded_to_hub is True


class TestAfcBMCULoadInnerCarryU1:
    def test_a_lane_at_the_head_runs_the_nozzle_steps_on_a_fresh_baseline(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, feeder, scripts = _u1_rig(monkeypatch)
        sensor = _coil(rig, GOOD_COIL)
        lane = _on_head(rig)
        rig.unit._at_head.add("lane1")
        assert _load(rig) is True
        assert scripts == ["FEED_AUTO MODULE=left CHANNEL=2 AUTO=0 SAVE=1", CHUTE]
        assert feeder.states["extruder0"]["disable_auto"] is True
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert rig.wire.sent(MSG_MARK_LOADED) == []
        assert _motions(rig) == [bytes([0, MOTION_BEFORE_ON_USE]), bytes([0, MOTION_ON_USE])]
        assert [call[0][2] for call in rig.afc.move_e_pos.calls] == [
            "BMCU bite", "BMCU capture", "BMCU to nozzle"]
        assert sensor.reads == 6
        assert rig.wire.route[0] == ROUTE_LOADED
        assert lane.loaded_to_hub is True
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: U1 feeder left channel 2 AUTO off for extruder"),
            ("raw", AT_HEAD_TEXT),
            _coil_line("1000.0", "3000.0", "2000.0", "1500.0", 1, attempt="1/2"),
            REACHED]

    def test_a_coil_failure_from_the_head_stays_recorded_at_the_head(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, WEAK_COIL)
        _on_head(rig)
        rig.unit._at_head.add("lane1")
        rig.unit.bite_retries = 1
        assert _load(rig) is False
        assert _failures(rig) == [(_no_coil_text("72.0", "100.0", "1500.0"), False)]
        assert rig.unit._in_tool == set()
        assert rig.unit._at_head == {"lane1"}
        assert rig.wire.motion[0] == MOTION_IDLE

    def test_a_lane_in_the_nozzle_skips_the_push_and_the_coil_check(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch)
        sensor = _coil(rig, WEAK_COIL)
        lane = _on_head(rig)
        rig.unit._in_tool.add("lane1")
        _route(rig, lane1=ROUTE_UNCERTAIN)
        assert _load(rig) is True
        assert scripts == ["FEED_AUTO MODULE=left CHANNEL=2 AUTO=0 SAVE=1"]
        assert sensor.reads == 0
        assert rig.afc.move_e_pos.calls == []
        assert len(rig.wire.sent(MSG_MARK_LOADED)) == 1
        assert _motions(rig) == [bytes([0, MOTION_ON_USE])]
        assert rig.wire.route[0] == ROUTE_LOADED
        assert lane.loaded_to_hub is True
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: U1 feeder left channel 2 AUTO off for extruder"),
            ("raw", IN_NOZZLE_TEXT)]

    @pytest.mark.parametrize("record", ["_at_head", "_in_tool"])
    def test_a_head_that_is_not_selected_fails_the_carry(
            self, monkeypatch: pytest.MonkeyPatch, record: str) -> None:
        rig, _feeder, scripts = _u1_rig(monkeypatch)
        rig.afc.function.get_current_extruder.return_value = None
        rig.afc.function.in_print.return_value = True
        _on_head(rig)
        getattr(rig.unit, record).add("lane1")
        assert _load(rig) is False
        assert _failures(rig) == [(
            "BMCU BMCU_1: extruder is not the selected U1 head for lane1 "
            "(active: none on the shuttle)", True)]
        assert scripts == []
        assert rig.wire.sent(MSG_MARK_LOADED) == []
        assert rig.logger.messages == []


class TestAfcBMCULoadFromHead:
    def test_a_u1_head_gets_the_feed_report(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        steps = Recorder(result=None)
        monkeypatch.setattr(rig.unit, "_u1_load_to_nozzle", steps)
        conn = connection_of(rig)
        assert rig.unit._load_from_head(conn, rig.lane("lane1"), rig.extruder, 0,
                                        feed="arrival target 9mm", gcmd=GCMD) is True
        assert steps.calls == [((conn, rig.lane("lane1"), rig.extruder, 0),
                                {"feed": "arrival target 9mm", "gcmd": GCMD})]

    def test_every_attempt_failing_is_a_lane_failure_that_pauses_the_print(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, WEAK_COIL + WEAK_COIL)
        lane = _on_head(rig)
        rig.afc.function.in_print.return_value = True
        assert rig.unit._load_from_head(connection_of(rig), lane, rig.extruder, 0,
                                        gcmd=GCMD) is False
        assert _failures(rig) == [(_no_coil_text("72.0", "100.0", "1500.0", "2 of 2"), True)]
        assert rig.wire.motion[0] == MOTION_IDLE
        assert rig.unit._strand_of(lane) == "at_head"

    def test_a_generic_head_follows_the_extruder_and_advances_tool_stn(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        lane._load_state = False
        lane.tool_loaded = True
        assert rig.unit._load_from_head(connection_of(rig), lane, rig.extruder, 0,
                                        gcmd=GCMD) is True
        assert len(rig.wire.sent(MSG_MARK_LOADED)) == 1
        assert _motions(rig) == [bytes([0, MOTION_ON_USE])]
        assert connection_of(rig).channel_route(0) == ROUTE_LOADED
        assert rig.afc.move_e_pos.calls == [((72.0, 25.0, "tool stn"), {})]
        assert lane._load_state is True

    def test_a_gear_only_load_follows_the_extruder_without_the_tool_stn_move(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        lane._load_state = False
        lane.tool_loaded = True
        assert rig.unit._load_from_head(connection_of(rig), lane, rig.extruder, 0,
                                        load_to_gears=True, gcmd=GCMD) is True
        assert len(rig.wire.sent(MSG_MARK_LOADED)) == 1
        assert _motions(rig) == [bytes([0, MOTION_ON_USE])]
        assert connection_of(rig).channel_route(0) == ROUTE_LOADED
        assert rig.afc.move_e_pos.calls == []
        assert lane._load_state is True
        assert rig.logger.messages == []

    def test_a_refused_status_after_the_follow_start_fails(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)

        def refresh() -> Dict[str, Any]:
            raise BMCUError("no status")
        connection_of(rig).refresh = refresh  # type: ignore[method-assign]
        assert rig.unit._load_from_head(connection_of(rig), rig.lane("lane1"), rig.extruder,
                                        0, gcmd=GCMD) is False
        assert _failures(rig) == [(
            "BMCU could not start following the extruder for lane1: no status", False)]
        assert rig.afc.move_e_pos.calls == []


# Hooks for manual status changes

MARKED_TEXT = ("lane1 marked loaded in extruder; purge required: the next load of lane1 or a "
               "short extrude covers it")


def _fresh(rig: UnitRig) -> None:
    """
    Take a fresh status and forget the traffic so far.

    :param rig: the unit rig
    """
    connection_of(rig).refresh()
    rig.wire.received.clear()
    rig.logger.messages.clear()


class TestAfcBMCULaneToolLoaded:
    @staticmethod
    def _lane(rig: UnitRig) -> Any:
        lane = rig.lane("lane1")
        lane.tool_loaded = True
        lane.need_purge = False
        lane.loaded_to_hub = False
        return lane

    def test_a_lane_the_bmcu_follows_with_no_record_sends_nothing(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = self._lane(rig)
        rig.wire.route[0] = ROUTE_LOADED
        rig.wire.motion[0] = MOTION_ON_USE
        _fresh(rig)
        lane.loaded_to_hub = False
        rig.unit.lane_tool_loaded(lane, gcmd=GCMD)
        assert rig.wire.received == []
        assert lane.need_purge is False
        assert lane.loaded_to_hub is False
        assert lane.current_led_state == "tool_loaded"
        assert rig.logger.messages == []
        assert rig.unit._prev_states_stale is False

    def test_a_route_that_is_not_loaded_is_committed_and_the_lane_marked_for_a_purge(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = self._lane(rig)
        lane._load_state = False
        rig.wire.route[0] = ROUTE_UNCERTAIN
        _fresh(rig)
        rig.unit.lane_tool_loaded(lane, gcmd=GCMD)
        assert [item[0] for item in rig.wire.received] == [MSG_MARK_LOADED, MSG_SET_MOTION,
                                                          MSG_GET_STATUS]
        assert rig.wire.route[0] == ROUTE_LOADED
        assert rig.wire.motion[0] == MOTION_ON_USE
        assert connection_of(rig).channel_motion(0) == MOTION_ON_USE
        assert lane.need_purge is True
        assert lane.loaded_to_hub is True
        assert lane._load_state is True
        assert lane.current_led_state == "tool_loaded"
        assert rig.logger.messages == [("raw", MARKED_TEXT)]
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True

    def test_an_empty_route_with_filament_present_is_committed(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = self._lane(rig)
        _fresh(rig)
        rig.unit.lane_tool_loaded(lane, gcmd=GCMD)
        assert rig.wire.route[0] == ROUTE_LOADED
        assert lane.need_purge is True

    def test_a_loaded_route_that_is_idle_follows_again_with_no_purge(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = self._lane(rig)
        rig.wire.route[0] = ROUTE_LOADED
        _fresh(rig)
        rig.unit.lane_tool_loaded(lane, gcmd=GCMD)
        assert rig.wire.motion[0] == MOTION_ON_USE
        assert rig.wire.sent(MSG_MARK_LOADED) == []
        assert lane.need_purge is False
        assert rig.logger.messages[-1:] == [
            ("info", "BMCU BMCU_1: lane1 follows the extruder again")]

    def test_another_lane_holding_the_head_is_not_committed(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = self._lane(rig)
        rig.wire.route[0] = ROUTE_UNCERTAIN
        rig.wire.route[1] = ROUTE_LOADED
        _fresh(rig)
        rig.unit.lane_tool_loaded(lane, gcmd=GCMD)
        assert rig.wire.sent(MSG_MARK_LOADED) == []
        assert ("warning", "BMCU BMCU_1: lane1 not committed as loaded on the BMCU, lane2 "
                           "still holds extruder") in rig.logger.messages

    @pytest.mark.parametrize("record", ["_staged", "_unretracted", "_at_head", "_in_tool"])
    def test_a_lane_in_a_record_is_committed_and_its_record_cleared(
            self, monkeypatch: pytest.MonkeyPatch, record: str) -> None:
        rig = make_unit(monkeypatch)
        lane = self._lane(rig)
        getattr(rig.unit, record).add("lane1")
        rig.wire.route[0] = ROUTE_LOADED
        rig.wire.motion[0] = MOTION_ON_USE
        _fresh(rig)
        rig.unit.lane_tool_loaded(lane, gcmd=GCMD)
        assert [item[0] for item in rig.wire.received] == [MSG_MARK_LOADED, MSG_SET_MOTION,
                                                          MSG_GET_STATUS]
        assert getattr(rig.unit, record) == set()
        assert lane.need_purge is True

    def test_other_lanes_records_stay(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = self._lane(rig)
        rig.unit._in_tool.add("lane1")
        rig.unit._staged.add("lane2")
        _fresh(rig)
        rig.unit.lane_tool_loaded(lane, gcmd=GCMD)
        assert rig.unit._staged == {"lane2"}
        assert rig.unit._in_tool == set()

    def test_a_channel_with_no_filament_and_a_route_that_is_not_uncertain_is_not_committed(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = self._lane(rig)
        rig.wire.present = [0, 1, 0, 0]
        _fresh(rig)
        rig.unit.lane_tool_loaded(lane, gcmd=GCMD)
        assert rig.wire.received == []
        assert rig.logger.messages == [
            ("warning", "BMCU BMCU_1: lane1 not committed as loaded on the BMCU, its channel "
                        "detects no filament and the route is not UNCERTAIN")]
        assert lane.need_purge is False

    def test_a_channel_with_no_filament_and_an_uncertain_route_is_committed(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = self._lane(rig)
        rig.wire.present = [0, 1, 0, 0]
        rig.wire.route[0] = ROUTE_UNCERTAIN
        _fresh(rig)
        rig.unit.lane_tool_loaded(lane, gcmd=GCMD)
        assert rig.wire.route[0] == ROUTE_LOADED
        assert rig.logger.messages == [("raw", MARKED_TEXT)]

    def test_an_uncalibrated_channel_is_not_committed(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = self._lane(rig)
        rig.wire.cal_mask = 0b1110
        _fresh(rig)
        rig.unit.lane_tool_loaded(lane, gcmd=GCMD)
        assert rig.wire.received == []
        assert rig.logger.messages == [
            ("warning", "BMCU BMCU_1: lane1 not committed as loaded on the BMCU, its buffer "
                        "is not calibrated")]
        assert lane.need_purge is False

    def test_a_refused_mark_is_a_warning_with_no_purge(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = self._lane(rig)
        rig.wire.refuse[MSG_MARK_LOADED] = 35
        _fresh(rig)
        rig.unit.lane_tool_loaded(lane, gcmd=GCMD)
        assert rig.wire.sent(MSG_SET_MOTION) == []
        assert rig.logger.messages == [
            ("warning", "BMCU BMCU_1: could not commit lane1 as loaded on the BMCU: BMCU "
                        "BMCU_1: command rejected, error 35")]
        assert lane.need_purge is False
        assert rig.unit._operation_active is False

    def test_a_refused_follow_start_is_a_warning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = self._lane(rig)
        rig.wire.refuse[MSG_SET_MOTION] = 3
        _fresh(rig)
        rig.unit.lane_tool_loaded(lane, gcmd=GCMD)
        assert rig.logger.messages == [
            ("warning", "BMCU BMCU_1: could not commit lane1 as loaded on the BMCU: BMCU "
                        "BMCU_1: command rejected, error 3")]
        assert lane.need_purge is False

    def test_without_a_link_it_warns_and_changes_nothing_else(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        lane = self._lane(rig)
        rig.unit._in_tool.add("lane1")
        rig.unit.lane_tool_loaded(lane, gcmd=GCMD)
        assert rig.logger.messages == [("warning", (
            "BMCU BMCU_1: not connected, lane1 not committed as loaded on the BMCU"))]
        assert lane.need_purge is False
        assert lane.loaded_to_hub is False
        assert rig.unit._in_tool == {"lane1"}


class TestAfcBMCULaneToolUnloaded:
    def test_a_following_channel_is_stopped_and_its_route_left_alone(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.route[0] = ROUTE_LOADED
        rig.wire.motion[0] = MOTION_ON_USE
        _fresh(rig)
        rig.unit.lane_tool_unloaded(rig.lane("lane1"), gcmd=GCMD)
        assert _motions(rig) == [bytes([0, MOTION_IDLE])]
        assert rig.wire.motion[0] == MOTION_IDLE
        assert rig.wire.route[0] == ROUTE_LOADED
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []
        assert rig.lane("lane1").current_led_state == "tool_unloaded"
        # nothing reads it at the head and nothing pulled it back: Unloaded
        assert rig.unit._strand_of(rig.lane("lane1")) == "unretracted"
        assert rig.logger.messages == [("raw", ("lane1 set unloaded with its tip still in the shared path (Unloaded); its "
                     "next load carries on from there, another lane's load retracts it first"))]
        assert rig.unit._operation_active is False
        assert rig.unit._prev_states_stale is True

    @pytest.mark.parametrize("motion", [MOTION_IDLE, MOTION_BEFORE_PULL_BACK,
                                        MOTION_BEFORE_ON_USE])
    def test_a_channel_that_is_not_following_is_not_touched(
            self, monkeypatch: pytest.MonkeyPatch, motion: int) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.motion[0] = motion
        _fresh(rig)
        rig.unit.lane_tool_unloaded(rig.lane("lane1"), gcmd=GCMD)
        assert rig.wire.received == []
        assert rig.logger.messages == []
        assert rig.unit._prev_states_stale is False

    def test_a_refusal_is_a_warning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.motion[0] = MOTION_ON_USE
        rig.wire.refuse[MSG_SET_MOTION] = 3
        _fresh(rig)
        rig.unit.lane_tool_unloaded(rig.lane("lane1"), gcmd=GCMD)
        assert rig.logger.messages == [("warning", (
            "BMCU BMCU_1: could not stop lane1 following the extruder: BMCU BMCU_1: command "
            "rejected, error 3")), ("raw", ("lane1 set unloaded with its tip still in the shared path (Unloaded); its "
                     "next load carries on from there, another lane's load retracts it first"))]
        assert rig.unit._operation_active is False

    def test_without_a_link_the_hub_signal_still_follows(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        lane = rig.lane("lane1")
        lane._load_state = True
        rig.unit.lane_tool_unloaded(lane, gcmd=GCMD)
        assert lane._load_state is False

    def test_a_following_lane_set_unloaded_with_filament_at_the_head_is_at_the_head_sensor(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        rig.wire.route[0] = ROUTE_LOADED
        rig.wire.motion[0] = MOTION_ON_USE
        lane.sensor = True
        _fresh(rig)
        rig.unit.lane_tool_unloaded(lane, gcmd=GCMD)
        assert rig.unit._strand_of(lane) == "at_head"
        assert (rig.wire.route[0], rig.wire.motion[0]) == (ROUTE_LOADED, MOTION_IDLE)
        assert rig.logger.messages == [("raw", (
            "lane1 set unloaded with its filament at the head sensor of extruder; its next "
            "load carries on from there"))]

    def test_a_lane_that_was_not_following_gets_no_record(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        rig.wire.motion[0] = MOTION_IDLE
        lane.sensor = True
        _fresh(rig)
        rig.unit.lane_tool_unloaded(lane, gcmd=GCMD)
        assert rig.unit._strand_of(lane) is None


class TestAfcBMCUUnsetLaneLoadedThenLoad:
    """
    A lane loaded, UNSET_LANE_LOADED, then a fresh load of that lane
    and of another lane on the same head, with no AFC_BMCU_CLEAR_LANE in between.
    """

    def _unset(self, rig: UnitRig, sensor: bool = False) -> Any:
        """Load lane1 through the unit, then do what AFC's unset_lane_loaded does."""
        lane = rig.lane("lane1")
        _arm_load(rig, lane)
        assert rig.unit.unit_load_lane(lane, rig.extruder, gcmd=GCMD) is True
        lane.tool_loaded = True
        lane._load_state = True
        rig.extruder.lane_loaded = "lane1"
        assert rig.wire.motion[0] == MOTION_ON_USE
        # AFC_functions.unset_lane_loaded: set_tool_unloaded, which runs the unit's hook
        lane.sensor = sensor
        lane.sensor_readings = []
        lane.tool_loaded = False
        rig.extruder.lane_loaded = None
        rig.unit.lane_tool_unloaded(lane, gcmd=GCMD)
        rig.wire.received.clear()
        rig.logger.messages.clear()
        return lane

    def test_the_lane_is_unloaded_and_the_hub_reads_clear(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = self._unset(rig)
        assert rig.unit._strand_of(lane) == "unretracted"
        assert (rig.wire.route[0], rig.wire.motion[0]) == (ROUTE_LOADED, MOTION_IDLE)
        assert afc_hub.state.fget(rig.hub) is False
        assert rig.unit.get_status()["unretracted_lanes"] == ["lane1"]

    def test_the_same_lane_loads_again_from_where_it_is(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = self._unset(rig)
        _arm_load(rig, lane)
        assert rig.unit.unit_load_lane(lane, rig.extruder, gcmd=GCMD) is True
        assert _feed_payload(rig, MSG_FEED_TO_CONTACT)[1] == 1056.0
        assert rig.unit._strand_of(lane) is None
        assert rig.errors() == []

    def test_another_lane_loads_after_the_unit_retracts_it(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"lane_change_retract": "unit"})
        lane = self._unset(rig)
        pulls = Recorder(result={"buffer_pct": 50, "encoder_mm": 930.0})
        monkeypatch.setattr(rig.unit, "_pull_back", pulls)
        other = rig.lane("lane2")
        _arm_load(rig, other)
        assert rig.unit.unit_load_lane(other, rig.extruder, gcmd=GCMD) is True
        # lane1 was pulled back behind the merger, then lane2 fed: nothing typed
        assert pulls.calls[0][0][1] == 0
        assert rig.unit._strand_of(lane) == "staged"
        assert rig.wire.sent(MSG_FEED_TO_CONTACT)[0][3][0] == 1
        assert rig.errors() == []

    def test_another_lane_in_ask_mode_gets_the_retract_prompt(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        self._unset(rig)
        other = rig.lane("lane2")
        assert rig.unit.unit_load_lane(other, rig.extruder, gcmd=GCMD) is False
        assert rig.wire.sent(MSG_FEED_TO_CONTACT) == []
        assert rig.afc.error.AFC_error.call_args[0][0] == (
            "BMCU BMCU_1: tip past the merger of lane1, retract before loading lane2 (see the "
            "prompt)")

    def test_with_the_head_sensor_reading_it_is_at_the_head_sensor(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = self._unset(rig, sensor=True)
        assert rig.unit._strand_of(lane) == "at_head"
        # its own next load carries on from the head: no BMCU feed
        assert rig.unit.unit_load_lane(lane, rig.extruder, gcmd=GCMD) is True
        assert rig.wire.sent(MSG_FEED_TO_CONTACT) == []
        assert rig.errors() == []


class TestAfcBMCULaneNotReady:
    def test_an_empty_channel_with_a_route_is_marked_unloaded_and_forgotten(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.present = [0, 1, 0, 0]
        rig.wire.route[0] = ROUTE_LOADED
        rig.unit._unretracted.add("lane1")
        rig.unit._staged.add("lane2")
        _fresh(rig)
        rig.unit.lane_not_ready(rig.lane("lane1"), gcmd=GCMD)
        assert [item[3] for item in rig.wire.sent(MSG_MARK_UNLOADED)] == [bytes([0])]
        assert rig.wire.route[0] == ROUTE_EMPTY
        assert rig.unit._unretracted == set()
        assert rig.unit._staged == {"lane2"}
        assert rig.lane("lane1").current_led_state == "not_ready"
        assert rig.logger.messages == []
        assert rig.unit._prev_states_stale is True

    def test_an_uncertain_route_is_cleared_too(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.present = [0, 1, 0, 0]
        rig.wire.route[0] = ROUTE_UNCERTAIN
        _fresh(rig)
        rig.unit.lane_not_ready(rig.lane("lane1"), gcmd=GCMD)
        assert rig.wire.route[0] == ROUTE_EMPTY

    def test_a_channel_with_filament_is_left_alone(self, monkeypatch: pytest.MonkeyPatch
                                                   ) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.route[0] = ROUTE_LOADED
        rig.unit._unretracted.add("lane1")
        _fresh(rig)
        rig.unit.lane_not_ready(rig.lane("lane1"), gcmd=GCMD)
        assert rig.wire.received == []
        assert rig.unit._unretracted == {"lane1"}
        assert rig.unit._prev_states_stale is False

    def test_an_empty_channel_with_an_empty_route_is_left_alone(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.present = [0, 1, 0, 0]
        rig.unit._unretracted.add("lane1")
        _fresh(rig)
        rig.unit.lane_not_ready(rig.lane("lane1"), gcmd=GCMD)
        assert rig.wire.received == []
        assert rig.unit._unretracted == {"lane1"}

    def test_a_refusal_is_a_warning_and_the_records_are_still_forgotten(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.present = [0, 1, 0, 0]
        rig.wire.route[0] = ROUTE_LOADED
        rig.wire.refuse[MSG_MARK_UNLOADED] = 35
        rig.unit._at_head.add("lane1")
        _fresh(rig)
        rig.unit.lane_not_ready(rig.lane("lane1"), gcmd=GCMD)
        assert rig.logger.messages == [("warning", (
            "BMCU BMCU_1: could not mark lane1 unloaded on the BMCU: BMCU BMCU_1: command "
            "rejected, error 35"))]
        assert rig.unit._at_head == set()
        assert rig.unit._operation_active is False

    def test_without_a_link_it_warns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._unretracted.add("lane1")
        rig.unit.lane_not_ready(rig.lane("lane1"), gcmd=GCMD)
        assert rig.logger.messages == [("warning", (
            "BMCU BMCU_1: not connected, lane1 not marked unloaded on the BMCU"))]
        assert rig.unit._unretracted == {"lane1"}


# AFC's view of a lane in the unit

def _card(lane: Any) -> Dict[str, Any]:
    """
    The fields AFC's lane card reads from a lane's status (AFC_lane.get_status): the card
    shows the lane only when load and prep are both true.

    :param lane: the lane
    :return dict: load (the lane's load state for a virtual hub), prep, tool_loaded,
        loaded_to_hub and status
    """
    return {"load": lane.loaded_to_hub, "prep": lane.prep_state, "tool_loaded": lane.tool_loaded,
            "loaded_to_hub": lane.loaded_to_hub, "status": lane.status}


class TestAfcBMCUSyncChannelStatesLoadState:

    def test_the_records_do_not_decide_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit._unretracted.add("lane1")
        rig.unit._staged.add("lane2")
        rig.unit._sync_channel_states({"present": [1, 0, 0, 0]}, gcmd=GCMD)
        assert rig.lane("lane1").loaded_to_hub is True
        assert rig.lane("lane2").loaded_to_hub is False


class TestAfcBMCUStateStagedAt:
    def test_an_older_files_staged_positions_are_dropped(
            self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        rig = _state_rig(monkeypatch, tmp_path, json.dumps({
            "version": 1, "unretracted": [], "staged": ["lane1"], "staged_at": {"lane1": 30.0}}))
        rig.unit._load_state()
        assert rig.unit._staged == {"lane1"}
        rig.unit._set_strand(rig.lane("lane2"), "at_head")
        assert "staged_at" not in _saved(rig)


class TestAfcBMCUCoilText:
    @pytest.mark.parametrize("value,text", [(None, "unavailable"), (1234.56, "1234.6")])
    def test_a_reading_is_shown_to_one_decimal(self, value: Optional[float], text: str) -> None:
        assert afcBMCU._coil_text(value) == text


class TestAfcBMCUHolderCommand:
    def test_a_lane_of_another_unit_is_unloaded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        assert rig.unit._holder_command("other") == "TOOL_UNLOAD LANE=other"

    def test_a_lane_in_the_nozzle_is_marked_then_unloaded(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._in_tool.add("lane2")
        assert rig.unit._holder_command("lane2") == (
            "SET_LANE_LOADED LANE=lane2 then TOOL_UNLOAD LANE=lane2")

    def test_any_other_lane_is_cleared(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        assert rig.unit._holder_command("lane2") == "AFC_BMCU_CLEAR_LANE UNIT=BMCU_1 LANE=lane2"


class TestAfcBMCUResumeFollowing:
    def test_a_refusal_is_a_warning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        conn = connection_of(rig)
        def refused(*_args: Any) -> None:
            raise BMCUError("refused")
        monkeypatch.setattr(conn, "set_motion", refused)
        rig.unit._resume_following(conn, rig.lane("lane1"), 0)
        assert rig.logger.messages == [
            ("warning", "BMCU BMCU_1: could not resume following for lane1: refused")]


class TestAfcBMCUCarryForward:
    @staticmethod
    def _carry(rig: UnitRig, where: str) -> bool:
        with rig.unit._operation():
            return rig.unit._carry_forward(connection_of(rig), rig.lane("lane1"), rig.extruder,
                                           0, where, gcmd=GCMD)

    def test_from_the_nozzle_it_commits_and_goes_to_the_purge(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        assert self._carry(rig, "in_tool") is True
        assert rig.wire.route[0] == ROUTE_LOADED
        assert rig.wire.motion[0] == MOTION_ON_USE
        assert rig.afc.move_e_pos.calls == []
        assert ("raw", IN_NOZZLE_TEXT) in rig.logger.messages

    def test_from_the_head_a_gear_only_load_stays_gear_only(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        steps = Recorder(result=True)
        monkeypatch.setattr(rig.unit, "_load_from_head", steps)
        with rig.unit._operation():
            assert rig.unit._carry_forward(connection_of(rig), rig.lane("lane1"), rig.extruder,
                                           0, "at_head", True, gcmd=GCMD) is True
        assert steps.calls == [((connection_of(rig), rig.lane("lane1"), rig.extruder, 0),
                                {"load_to_gears": True, "gcmd": GCMD})]
        assert ("raw", AT_HEAD_TEXT) in rig.logger.messages

    def test_a_commit_the_bmcu_refuses_fails_the_load(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        def refused(*_args: Any) -> None:
            raise BMCUError("refused")
        monkeypatch.setattr(connection_of(rig), "mark_loaded", refused)
        assert self._carry(rig, "in_tool") is False
        assert _failures(rig) == [("BMCU could not start following the extruder for lane1: "
                                   "refused", False)]

    def test_a_u1_head_that_cannot_be_prepared_fails_the_load(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.extruder.filament_sensor_name = "e2_filament"
        monkeypatch.setattr(rig.unit, "_u1_prepare_head", Recorder(result="not selected"))
        assert self._carry(rig, "in_tool") is False
        assert _failures(rig) == [("not selected", False)]


class TestAfcBMCUMigrateStagedRecord:
    OLD_FILE = '{"version": 1, "unretracted": []}'

    @staticmethod
    def _rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Any, content: Optional[str]) -> UnitRig:
        rig = _state_rig(monkeypatch, tmp_path, content)
        rig.unit._load_state()
        rig.logger.messages.clear()
        return rig

    def test_a_missing_file_reads_every_lane(self, monkeypatch: pytest.MonkeyPatch,
                                             tmp_path: Any) -> None:
        rig = self._rig(monkeypatch, tmp_path, None)
        assert rig.unit._migrate_staged == {"lane1", "lane2", "lane3", "lane4"}

    def test_a_bad_file_reads_every_lane(self, monkeypatch: pytest.MonkeyPatch,
                                         tmp_path: Any) -> None:
        rig = self._rig(monkeypatch, tmp_path, "{not json")
        assert rig.unit._migrate_staged == {"lane1", "lane2", "lane3", "lane4"}

    def test_a_file_without_the_staged_list_reads_every_lane(
            self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        rig = self._rig(monkeypatch, tmp_path, '{"version": 1, "unretracted": []}')
        assert rig.unit._migrate_staged == {"lane1", "lane2", "lane3", "lane4"}

    def test_a_file_with_the_staged_list_reads_none(self, monkeypatch: pytest.MonkeyPatch,
                                                    tmp_path: Any) -> None:
        rig = self._rig(monkeypatch, tmp_path,
                        '{"version": 1, "unretracted": [], "staged": []}')
        assert rig.unit._migrate_staged == set()

    def test_a_lane_afc_restored_as_staged_is_recorded(self, monkeypatch: pytest.MonkeyPatch,
                                                       tmp_path: Any) -> None:
        rig = self._rig(monkeypatch, tmp_path, self.OLD_FILE)
        lane = rig.lane("lane2")
        lane.loaded_to_hub = True
        rig.unit._migrate_staged_record(lane, True)
        assert rig.unit._staged == {"lane2"}
        assert "lane2" not in rig.unit._migrate_staged
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: lane2 recorded as staged at the merger")]

    @pytest.mark.parametrize("present,hub,tool,record", [
        (False, True, False, None), (True, False, False, None), (True, True, True, None),
        (True, True, False, "_unretracted")])
    def test_any_other_lane_is_not_recorded(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
                                            present: bool, hub: bool, tool: bool,
                                            record: Optional[str]) -> None:
        rig = self._rig(monkeypatch, tmp_path, self.OLD_FILE)
        lane = rig.lane("lane2")
        lane.loaded_to_hub = hub
        lane.tool_loaded = tool
        if record is not None:
            getattr(rig.unit, record).add("lane2")
        rig.unit._migrate_staged_record(lane, present)
        assert rig.unit._staged == set()
        assert "lane2" not in rig.unit._migrate_staged
        assert rig.logger.messages == []

    def test_a_lane_already_read_is_left_alone(self, monkeypatch: pytest.MonkeyPatch,
                                               tmp_path: Any) -> None:
        rig = self._rig(monkeypatch, tmp_path, '{"version": 1, "unretracted": [], "staged": []}')
        lane = rig.lane("lane2")
        lane.loaded_to_hub = True
        rig.unit._migrate_staged_record(lane, True)
        assert rig.unit._staged == set()

    def test_the_records_are_saved_once_every_lane_has_been_read(
            self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        rig = self._rig(monkeypatch, tmp_path, self.OLD_FILE)
        for lane in rig.lanes:
            rig.unit._migrate_staged_record(lane, False)
        assert _saved(rig)["staged"] == []

    def test_status_frames_leave_a_lane_still_to_be_read(self, monkeypatch: pytest.MonkeyPatch,
                                                         tmp_path: Any) -> None:
        rig = self._rig(monkeypatch, tmp_path, self.OLD_FILE)
        rig.lane("lane1").loaded_to_hub = False
        rig.unit._migrate_staged.discard("lane2")
        rig.unit._sync_channel_states({"present": [1, 1, 0, 0]}, gcmd=GCMD)
        assert rig.lane("lane1").loaded_to_hub is False
        assert rig.lane("lane2").loaded_to_hub is True

    def test_prep_records_the_lane_and_commits_its_uncertain_route_empty(
            self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        _file_of(tmp_path / "vars").write_text('{"BMCU_1": ' + self.OLD_FILE + '}')
        rig = make_unit(monkeypatch)
        rig.unit._load_state()
        lane = rig.lane("lane1")
        lane.loaded_to_hub = True
        rig.wire.route[0] = ROUTE_UNCERTAIN
        assert rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD) is True
        assert rig.unit._staged == {"lane1"}
        assert rig.wire.route[0] == ROUTE_EMPTY

    def test_prep_without_a_link_counts_the_lane_as_read_and_not_staged(
            self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        rig = self._rig(monkeypatch, tmp_path, self.OLD_FILE)
        monkeypatch.setattr(rig.unit, "_connected", lambda: None)
        monkeypatch.setattr(rig.unit, "_wait_first_connect", lambda: None)
        lane = rig.lane("lane1")
        lane.loaded_to_hub = True
        assert rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD) is False
        assert rig.unit._staged == set()
        assert "lane1" not in rig.unit._migrate_staged


class TestAfcBMCUOnFilamentRemoveRecords:
    @pytest.mark.parametrize("record", ["_staged", "_unretracted", "_at_head", "_in_tool"])
    def test_every_record_of_that_lane_goes(self, monkeypatch: pytest.MonkeyPatch,
                                            record: str) -> None:
        rig = make_unit(monkeypatch)
        getattr(rig.unit, record).update({"lane1", "lane2"})
        rig.unit.on_filament_remove(rig.lane("lane1"), gcmd=GCMD)
        assert getattr(rig.unit, record) == {"lane2"}


class TestAfcBMCUSystemTestRecords:
    @pytest.mark.parametrize("record", ["_staged", "_unretracted", "_at_head", "_in_tool"])
    def test_a_present_lane_after_a_restart_is_loaded_with_its_record_kept(
            self, monkeypatch: pytest.MonkeyPatch, record: str) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        lane.loaded_to_hub = False
        getattr(rig.unit, record).add("lane1")
        rig.wire.route[0] = ROUTE_LOADED
        assert rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD) is True
        assert _card(lane) == {"load": True, "prep": True, "tool_loaded": False,
                               "loaded_to_hub": True, "status": AFCLaneState.LOADED}
        assert getattr(rig.unit, record) == {"lane1"}
        assert rig.wire.sent(MSG_SET_MOTION) == []
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []
        assert rig.logger.messages == _log(LOCKED)

    def test_an_empty_channel_clears_the_records_and_the_load_state(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane3")
        lane.loaded_to_hub = True
        rig.unit._at_head.add("lane3")
        rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD)
        assert rig.unit._at_head == set()
        assert (lane.loaded_to_hub, lane.prep_state) == (False, False)

    def test_a_staged_lane_with_an_uncommitted_route_is_committed_empty(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        rig.unit._staged.add("lane1")
        rig.wire.route[0] = ROUTE_UNCERTAIN
        rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD)
        assert [item[3] for item in rig.wire.sent(MSG_MARK_UNLOADED)] == [bytes([0])]
        assert rig.wire.route[0] == ROUTE_EMPTY
        assert rig.unit._staged == {"lane1"}
        assert rig.unit._operation_active is False

    @pytest.mark.parametrize("route", [ROUTE_EMPTY, ROUTE_LOADED])
    def test_a_staged_lane_whose_route_is_not_uncertain_is_left_alone(
            self, monkeypatch: pytest.MonkeyPatch, route: int) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._staged.add("lane1")
        rig.wire.route[0] = route
        rig.unit.system_Test(rig.lane("lane1"), 0.0, False, False, gcmd=GCMD)
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []
        assert rig.wire.route[0] == route

    @pytest.mark.parametrize("record", ["_unretracted", "_at_head", "_in_tool"])
    def test_an_uncertain_route_of_a_lane_with_another_record_is_left_alone(
            self, monkeypatch: pytest.MonkeyPatch, record: str) -> None:
        rig = make_unit(monkeypatch)
        getattr(rig.unit, record).add("lane1")
        rig.wire.route[0] = ROUTE_UNCERTAIN
        rig.unit.system_Test(rig.lane("lane1"), 0.0, False, False, gcmd=GCMD)
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []
        assert rig.wire.route[0] == ROUTE_UNCERTAIN

    def test_a_staged_lane_in_the_toolhead_keeps_its_route(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        lane.tool_loaded = True
        rig.unit._staged.add("lane1")
        rig.wire.route[0] = ROUTE_UNCERTAIN
        rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD)
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []


class TestAfcBMCUResumeFollowRecords:
    @pytest.mark.parametrize("record", ["_staged", "_unretracted", "_at_head", "_in_tool"])
    def test_a_lane_in_a_record_is_never_set_following_after_a_reconnect(
            self, monkeypatch: pytest.MonkeyPatch, record: str) -> None:
        rig = make_unit(monkeypatch)
        rig.afc.function.in_print.return_value = True
        getattr(rig.unit, record).add("lane1")
        rig.wire.route[0] = ROUTE_LOADED
        connection_of(rig).refresh()
        rig.wire.received.clear()
        rig.unit._resume_follow(0.0)
        assert rig.wire.sent(MSG_SET_MOTION) == []


class TestAfcBMCUCardFields:
    def test_a_rewind_off_unload_leaves_the_lane_present_and_loaded_to_the_hub(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _unload_stubs(rig, monkeypatch, rewind=False)
        lane = rig.lane("lane1")
        lane.status = AFCLaneState.NONE
        assert _unload(rig) is True
        assert _card(lane) == {"load": True, "prep": True, "tool_loaded": False,
                               "loaded_to_hub": True, "status": AFCLaneState.NONE}
        assert rig.unit.get_status()["unretracted_lanes"] == ["lane1"]

    def test_a_rewind_on_unload_parked_at_the_switch_is_loaded_and_present(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _unload_stubs(rig, monkeypatch, rewind=True)
        lane = rig.lane("lane1")
        assert _unload(rig) is True
        assert _card(lane)["load"] is True
        assert _card(lane)["prep"] is True
        assert rig.unit.get_status()["unretracted_lanes"] == []

    def test_a_clear_to_the_switch_keeps_the_lane_present_and_loaded(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        monkeypatch.setattr(rig.unit, "_pull_back",
                            Recorder(result={"buffer_pct": 50, "encoder_mm": 1500.0}))
        lane = rig.lane("lane1")
        rig.unit._unretracted.add("lane1")
        assert rig.unit._retract_lane(connection_of(rig), lane, stage=False) is None
        assert _card(lane)["load"] is True
        assert _card(lane)["prep"] is True
        assert rig.unit._unretracted == set()

    def test_a_manual_clear_keeps_the_lane_present_and_loaded(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.afc.lanes = {"lane1": rig.lane("lane1")}
        lane = rig.lane("lane1")
        lane.loaded_to_hub = False
        rig.unit._unretracted.add("lane1")
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(FakeGcmd(LANE="lane1", MANUAL=1))
        assert _card(lane)["load"] is True
        assert _card(lane)["prep"] is True

    def test_at_head_reads_loaded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        lane.loaded_to_hub = False
        rig.unit.cmd_AFC_BMCU_SET_LANE_AT_HEAD(FakeGcmd(LANE="lane1"))
        assert _card(lane)["load"] is True
        assert _card(lane)["prep"] is True

    def test_a_staged_lane_reads_loaded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig)
        lane.loaded_to_hub = False
        _script(rig, reason=TARGET, measured_mm=60.0)
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        assert _card(lane)["load"] is True

    def test_an_eject_reads_not_loaded_once_the_channel_is_empty(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig)
        lane.loaded_to_hub = True
        _script(rig, reason=CONTACT)
        rig.unit.eject_lane(lane, gcmd=GCMD)
        rig.wire.present = [0, 1, 0, 0]
        push_status(rig)
        assert _card(lane)["load"] is False
        assert _card(lane)["prep"] is False
        assert lane.tool_loaded is False

    def test_an_insert_reads_present_and_loaded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane3")
        rig.wire.present = [1, 1, 1, 0]
        push_status(rig)
        assert _card(lane)["load"] is True
        assert _card(lane)["prep"] is True

    def test_a_removal_reads_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane2")
        rig.unit._staged.add("lane2")
        rig.wire.present = [1, 0, 0, 0]
        push_status(rig)
        rig.unit.on_filament_remove(lane, gcmd=GCMD)
        assert _card(lane)["load"] is False
        assert _card(lane)["prep"] is False
        assert rig.unit._staged == set()


# AFC_BMCU_SET_LANE_AT_HEAD

AT_HEAD_RECORDED = ("lane1 recorded at the head sensor of extruder; its next load finishes "
                    "from the head")


class TestAfcBMCUHandleConnectRegistersAtHead:
    def test_each_lane_gets_the_command_on_its_own_name(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False, connect_handler=False,
                        lanes=[("lane1", 1), ("lane3", 3)])
        registered: List[Any] = []

        def register(cmd: str, key: str, value: str, func: Any, desc: Any = None) -> None:
            registered.append((cmd, key, value, func, desc))
        rig.unit.gcode.register_mux_command = register  # type: ignore[method-assign]
        rig.unit.handle_connect()
        at_head = [item for item in registered if item[0] == "AFC_BMCU_SET_LANE_AT_HEAD"]
        assert [(item[1], item[2]) for item in at_head] == [("LANE", "lane1"),
                                                           ("LANE", "lane3")]
        assert all(item[3] == rig.unit.cmd_AFC_BMCU_SET_LANE_AT_HEAD for item in at_head)
        assert at_head[0][4] == ("Record that a lane's filament is at its head sensor, so its "
                                 "next load finishes from the head")


class TestAfcBMCUCmdAFCSetLaneAtHead:
    def test_a_filament_at_the_head_is_recorded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        lane.loaded_to_hub = False
        rig.unit._unretracted.add("lane1")
        rig.wire.route[0] = ROUTE_UNCERTAIN
        rig.wire.motion[0] = MOTION_ON_USE
        gcmd = FakeGcmd(LANE="lane1")
        rig.unit.cmd_AFC_BMCU_SET_LANE_AT_HEAD(gcmd)
        assert gcmd.responses == []
        assert rig.unit._at_head == {"lane1"}
        assert rig.unit._unretracted == set()
        assert lane.loaded_to_hub is True
        assert lane._load_state is False
        assert rig.afc.save_vars.call_count == 1
        assert lane.set_tool_unloaded.called is False
        assert [item[3] for item in rig.wire.sent(MSG_MARK_LOADED)] == [bytes([0])]
        assert rig.wire.sent(MSG_SET_MOTION) == []
        assert rig.wire.route[0] == ROUTE_LOADED
        assert rig.wire.motion[0] == MOTION_IDLE
        assert rig.logger.messages == [("raw", AT_HEAD_RECORDED)]
        assert _saved(rig)["at_head"] == ["lane1"]
        assert rig.unit._operation_active is False

    def test_a_lane_afc_has_in_the_toolhead_is_set_unloaded_first(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        lane.tool_loaded = True
        rig.extruder.lane_loaded = "lane1"
        gcmd = FakeGcmd(LANE="lane1")
        rig.unit.cmd_AFC_BMCU_SET_LANE_AT_HEAD(gcmd)
        assert lane.set_tool_unloaded.calls == [((), {"gcmd": gcmd})]
        assert rig.unit._at_head == {"lane1"}

    def test_a_channel_without_filament_is_refused(self, monkeypatch: pytest.MonkeyPatch
                                                   ) -> None:
        rig = make_unit(monkeypatch)
        gcmd = FakeGcmd(LANE="lane3")
        rig.unit.cmd_AFC_BMCU_SET_LANE_AT_HEAD(gcmd)
        assert gcmd.responses == ["lane3: no filament detected in its BMCU channel"]
        assert rig.unit._at_head == set()
        assert rig.wire.sent(MSG_MARK_LOADED) == []
        assert rig.afc.save_vars.called is False

    @pytest.mark.parametrize("holder", ["tool_loaded", "at_head", "in_tool", "extruder"])
    def test_a_head_another_lane_holds_is_refused(
            self, monkeypatch: pytest.MonkeyPatch, holder: str) -> None:
        rig = make_unit(monkeypatch)
        if holder == "tool_loaded":
            rig.lane("lane2").tool_loaded = True
        elif holder == "extruder":
            rig.extruder.lane_loaded = "lane2"
        else:
            getattr(rig.unit, f"_{holder}").add("lane2")
        gcmd = FakeGcmd(LANE="lane1")
        rig.unit.cmd_AFC_BMCU_SET_LANE_AT_HEAD(gcmd)
        assert gcmd.responses == ["lane2 already holds extruder; unload it first"]
        assert "lane1" not in rig.unit._at_head
        assert rig.wire.sent(MSG_MARK_LOADED) == []

    def test_without_a_link_it_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        gcmd = FakeGcmd(LANE="lane1")
        rig.unit.cmd_AFC_BMCU_SET_LANE_AT_HEAD(gcmd)
        assert gcmd.responses == ["BMCU BMCU_1 not connected"]
        assert rig.unit._at_head == set()

    def test_a_refused_commit_is_only_a_warning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.refuse[MSG_MARK_LOADED] = 35
        gcmd = FakeGcmd(LANE="lane1")
        rig.unit.cmd_AFC_BMCU_SET_LANE_AT_HEAD(gcmd)
        assert rig.unit._at_head == {"lane1"}
        assert rig.logger.messages == [
            ("warning", "BMCU BMCU_1: could not commit lane1 as occupied on the BMCU: BMCU "
                        "BMCU_1: command rejected, error 35"),
            ("raw", AT_HEAD_RECORDED)]


# AFC_BMCU_CLEAR_LANE for the new records

class TestAfcBMCUCmdAFCClearLaneRecords:
    @staticmethod
    def _rig(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> Any:
        rig = make_unit(monkeypatch, **kwargs)
        rig.afc.lanes = {name: rig.lane(name) for name in ("lane1", "lane2")}
        scripts: List[str] = []
        rig.unit.gcode.run_script_from_command = scripts.append  # type: ignore[method-assign]
        return rig, scripts

    @pytest.mark.parametrize("record", ["_at_head", "_staged", "_unretracted"])
    def test_a_lane_in_these_records_is_retracted(
            self, monkeypatch: pytest.MonkeyPatch, record: str) -> None:
        rig, scripts = self._rig(monkeypatch)
        getattr(rig.unit, record).add("lane2")
        retract = Recorder(result=None)
        monkeypatch.setattr(rig.unit, "_retract_lane", retract)
        gcmd = FakeGcmd(LANE="lane2", LOAD="lane1")
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(gcmd)
        assert retract.calls == [((connection_of(rig), rig.lane("lane2")), {})]
        assert gcmd.responses == []
        assert scripts == ["TOOL_LOAD LANE=lane1"]

    @pytest.mark.parametrize("route", [ROUTE_LOADED, ROUTE_UNCERTAIN])
    def test_a_lane_with_no_record_whose_route_is_occupied_is_retracted(
            self, monkeypatch: pytest.MonkeyPatch, route: int) -> None:
        rig, _ = self._rig(monkeypatch)
        _route(rig, lane2=route)
        retract = Recorder(result=None)
        monkeypatch.setattr(rig.unit, "_retract_lane", retract)
        gcmd = FakeGcmd(LANE="lane2")
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(gcmd)
        assert retract.calls == [((connection_of(rig), rig.lane("lane2")), {})]

    def test_without_a_link_a_lane_with_no_record_is_refused(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _ = self._rig(monkeypatch, connected=False)
        gcmd = FakeGcmd(LANE="lane1", MANUAL=1)
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(gcmd)
        assert gcmd.responses == ["BMCU BMCU_1: lane1 has no tip past the merger to retract"]

    def test_a_manual_clear_is_refused_while_the_head_sensor_reads_filament(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _ = self._rig(monkeypatch)
        rig.unit._unretracted.add("lane2")
        _on_head(rig, "lane2")
        gcmd = FakeGcmd(LANE="lane2", MANUAL=1)
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(gcmd)
        assert gcmd.responses == ["BMCU BMCU_1: the head sensor of extruder still reads "
                                  "filament, lane2 is not pulled back"]
        assert rig.unit._unretracted == {"lane2"}
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []

    def test_a_lane_loaded_to_the_hub_with_no_record_is_refused(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, scripts = self._rig(monkeypatch)
        rig.lane("lane1").loaded_to_hub = True
        gcmd = FakeGcmd(LANE="lane1")
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(gcmd)
        assert gcmd.responses == ["BMCU BMCU_1: lane1 has no tip past the merger to retract"]
        assert scripts == []

    def test_a_lane_in_the_nozzle_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, scripts = self._rig(monkeypatch)
        rig.unit._in_tool.add("lane2")
        retract = Recorder(result=None)
        monkeypatch.setattr(rig.unit, "_retract_lane", retract)
        gcmd = FakeGcmd(LANE="lane2", LOAD="lane1")
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(gcmd)
        assert gcmd.responses == [
            "lane2 is in the nozzle: SET_LANE_LOADED LANE=lane2 then TOOL_UNLOAD LANE=lane2"]
        assert retract.called is False
        assert rig.unit._in_tool == {"lane2"}
        assert scripts == []

    def test_a_lane_in_the_toolhead_is_refused_before_the_records_are_read(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _scripts = self._rig(monkeypatch)
        rig.lane("lane2").tool_loaded = True
        rig.unit._in_tool.add("lane2")
        gcmd = FakeGcmd(LANE="lane2")
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(gcmd)
        assert gcmd.responses == [
            "BMCU BMCU_1: lane2 is loaded in the toolhead, run TOOL_UNLOAD first"]

    @pytest.mark.parametrize("record", ["_at_head", "_staged", "_unretracted"])
    def test_manual_clears_the_record_keeps_the_lane_in_the_unit_and_commits_empty(
            self, monkeypatch: pytest.MonkeyPatch, record: str) -> None:
        rig, _scripts = self._rig(monkeypatch)
        getattr(rig.unit, record).add("lane2")
        rig.wire.route[1] = ROUTE_LOADED
        lane = rig.lane("lane2")
        lane._load_state = True
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(FakeGcmd(LANE="lane2", MANUAL=1))
        assert getattr(rig.unit, record) == set()
        assert lane.loaded_to_hub is True
        assert lane._load_state is False
        assert [item[3] for item in rig.wire.sent(MSG_MARK_UNLOADED)] == [bytes([1])]
        assert rig.wire.route[1] == ROUTE_EMPTY
        assert rig.afc.save_vars.call_count == 1
        assert rig.unit._operation_active is False

    def test_manual_without_a_link_still_records_and_warns(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _scripts = self._rig(monkeypatch, connected=False)
        rig.unit._at_head.add("lane2")
        rig.unit.cmd_AFC_BMCU_CLEAR_LANE(FakeGcmd(LANE="lane2", MANUAL=1))
        assert rig.unit._at_head == set()
        assert rig.logger.messages == [
            ("raw", "// action:prompt_end"),
            ("warning", "BMCU BMCU_1: not connected, lane2 not committed as clear on the BMCU"),
            ("info", "BMCU BMCU_1: lane2 recorded as pulled back by hand")]


# Pull-back that reaches the switch

class TestAfcBMCUPullToSwitch:
    def test_a_pull_that_ended_short_of_the_length_reached_the_switch(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        pulls = Recorder(result={"buffer_pct": 50, "encoder_mm": 1510.4})
        monkeypatch.setattr(rig.unit, "_pull_back", pulls)
        rig.wire.runtime_payloads.clear()
        pulled, at_switch = rig.unit._pull_to_switch(connection_of(rig), 0)
        assert pulled == {"buffer_pct": 50, "encoder_mm": 1510.4}
        assert at_switch is True
        assert pulls.calls == [((connection_of(rig), 0, 60.0), {})]
        lengths = [round(struct.unpack("<14f3B4B", payload)[6] * 1000.0, 3)
                   for payload in rig.wire.runtime_payloads]
        assert lengths == [2000.0, 200.0]

    def test_a_failed_pull_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        monkeypatch.setattr(rig.unit, "_pull_back", Recorder(raises=BMCUError("jammed")))
        with pytest.raises(BMCUError):
            rig.unit._pull_to_switch(connection_of(rig), 0)


class TestAfcBMCURetractDistanceResult:
    def test_returns_the_pull_back_result(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        monkeypatch.setattr(rig.unit, "_pull_back",
                            Recorder(result={"buffer_pct": 50, "encoder_mm": 12.0}))
        assert rig.unit._retract_distance(connection_of(rig), 0, 300.0) == {
            "buffer_pct": 50, "encoder_mm": 12.0}


# Eject pulls a strand out of the tube first

class TestAfcBMCUEjectLaneStrand:
    @pytest.mark.parametrize("record", ["_unretracted", "_at_head"])
    def test_the_strand_is_retracted_before_the_channel_retract(
            self, monkeypatch: pytest.MonkeyPatch, record: str) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, loaded_to_hub=True)
        getattr(rig.unit, record).add("lane1")
        order: List[str] = []

        def retract_lane(conn: Any, retracting: Any, stage: bool = True) -> None:
            assert stage is False
            order.append("retract")
            rig.wire.route[0] = ROUTE_EMPTY
            getattr(rig.unit, record).discard("lane1")
        monkeypatch.setattr(rig.unit, "_retract_lane", retract_lane)
        _script(rig, reason=CONTACT)
        rig.unit.eject_lane(lane, gcmd=GCMD)
        assert order == ["retract"]
        assert len(rig.wire.sent(MSG_CHANNEL_RETRACT)) == 1
        assert lane.loaded_to_hub is False
        assert getattr(rig.unit, record) == set()

    def test_a_failed_retract_stops_the_eject_and_keeps_the_records(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, loaded_to_hub=True)
        lane._load_state = False
        rig.unit._unretracted.add("lane1")
        monkeypatch.setattr(rig.unit, "_retract_lane", Recorder(
            result="BMCU BMCU_1: pulled lane1 back 2000mm of 2000mm; the tip is still in the "
                   "tube"))
        rig.unit.eject_lane(lane, gcmd=GCMD)
        assert rig.logger.messages == [("error", (
            "BMCU BMCU_1: pulled lane1 back 2000mm of 2000mm; the tip is still in the tube"))]
        assert rig.wire.sent(MSG_CHANNEL_RETRACT) == []
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []
        assert lane.loaded_to_hub is True
        assert rig.unit._unretracted == {"lane1"}
        assert rig.unit._operation_active is False

    @pytest.mark.parametrize("record", ["_staged", "_in_tool"])
    def test_a_staged_lane_or_one_in_the_nozzle_is_not_pulled_out_of_the_tube(
            self, monkeypatch: pytest.MonkeyPatch, record: str) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, loaded_to_hub=True)
        getattr(rig.unit, record).add("lane1")
        retract = Recorder(result=None)
        monkeypatch.setattr(rig.unit, "_retract_lane", retract)
        _script(rig, reason=CONTACT)
        rig.unit.eject_lane(lane, gcmd=GCMD)
        assert retract.called is False
        assert getattr(rig.unit, record) == set()

    def test_a_finished_eject_clears_every_record(self, monkeypatch: pytest.MonkeyPatch
                                                  ) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, name="lane3", loaded_to_hub=True)
        rig.unit._in_tool.add("lane3")
        rig.unit.eject_lane(lane, gcmd=GCMD)
        assert rig.unit._in_tool == set()


class TestAfcBMCUCmdAFCBMCUStatusStrand:
    def test_a_lane_in_a_record_is_named_on_its_channel_line(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._at_head.add("lane1")
        rig.unit._staged.add("lane2")
        gcmd = FakeGcmd()
        rig.unit.cmd_AFC_BMCU_STATUS(gcmd)
        lines = gcmd.responses[0].split("\n")
        assert lines[3].endswith("calibrated=True strand=at_head")
        assert lines[4].endswith("calibrated=True strand=staged")
        assert "strand" not in lines[5]
        assert "strand" not in lines[6]


# A load from wherever the lane's filament is

class TestAfcBMCUUnitLoadLaneFromAnywhere:
    @pytest.mark.parametrize("record", [None, "_staged", "_unretracted"])
    def test_a_lane_in_the_unit_is_fed_to_the_head_sensor_with_the_whole_budget(
            self, monkeypatch: pytest.MonkeyPatch, record: Optional[str]) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        if record is not None:
            getattr(rig.unit, record).add("lane1")
        assert lane.loaded_to_hub is True
        _arrive(rig)
        assert rig.unit.unit_load_lane(lane, rig.extruder, gcmd=GCMD) is True
        assert _feed_payload(rig, MSG_FEED_TO_CONTACT)[1] == 1056.0
        assert rig.unit._strand_of(lane) is None
        assert lane.status == AFCLaneState.TOOL_LOADED
        assert rig.wire.route[0] == ROUTE_LOADED

    @pytest.mark.parametrize("record", ["_at_head", "_in_tool"])
    def test_a_lane_at_the_head_or_in_the_nozzle_is_carried_on_without_a_feed(
            self, monkeypatch: pytest.MonkeyPatch, record: str) -> None:
        rig = make_unit(monkeypatch)
        lane = _on_head(rig)
        getattr(rig.unit, record).add("lane1")
        assert rig.unit.unit_load_lane(lane, rig.extruder, gcmd=GCMD) is True
        assert rig.wire.sent(MSG_FEED_TO_CONTACT) == []
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert rig.unit._strand_of(lane) is None
        assert lane.status == AFCLaneState.TOOL_LOADED
        assert rig.wire.route[0] == ROUTE_LOADED

    @pytest.mark.parametrize("record", ["_staged", "_unretracted", "_at_head", "_in_tool"])
    def test_a_good_load_forgets_every_kind_of_record(
            self, monkeypatch: pytest.MonkeyPatch, record: str) -> None:
        rig = make_unit(monkeypatch)
        getattr(rig.unit, record).update({"lane1", "lane2"})
        monkeypatch.setattr(rig.unit, "_load_inner", lambda cur_lane, cur_extruder, **kwargs: True)
        assert rig.unit.unit_load_lane(rig.lane("lane1"), rig.extruder, gcmd=GCMD) is True
        assert getattr(rig.unit, record) == {"lane2"}

    def test_the_lane_afc_left_in_error_after_a_nozzle_check_loads_with_a_plain_retry(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # B1 on the rig: its tip about 200mm above the head sensor in the bowden, sensor
        # clear, no records, route UNCERTAIN, channel present, AFC's lane status Error,
        # AFC's state still Loading with current_loading naming the lane.
        rig, _feeder, _scripts = _u1_rig(monkeypatch)
        _coil(rig, [1000.0, 4030.0])
        lane = rig.lane("lane1")
        lane.status = AFCLaneState.ERROR
        rig.afc.current_loading = "lane1"  # type: ignore[attr-defined]
        rig.afc.current_state = "Loading"
        _route(rig, lane1=ROUTE_UNCERTAIN)
        assert lane.loaded_to_hub is True
        assert rig.unit._strand_of(lane) is None
        _arrive(rig, 10, OP_STATE_DONE, 205.0)
        assert rig.unit.unit_load_lane(lane, rig.extruder, gcmd=GCMD) is True
        assert _feed_payload(rig, MSG_FEED_DISTANCE) == (0, 1056.0, 98, 100000)
        assert _failures(rig) == []
        assert rig.afc.error.AFC_error.called is False
        assert [call[0][2] for call in rig.afc.move_e_pos.calls] == [
            "BMCU bite", "BMCU capture", "BMCU to nozzle"]
        assert rig.wire.route[0] == ROUTE_LOADED
        assert rig.wire.motion[0] == MOTION_ON_USE
        assert lane.status == AFCLaneState.TOOL_LOADED
        assert rig.unit._strand_of(lane) is None
        assert rig.logger.messages[-2:] == [
            _coil_line("1000.0", "4030.0", "3030.0", "1500.0", 1, attempt="1/2",
                       feed="arrival contact 205mm"),
            ("info", "BMCU BMCU_1: lane1 reached the nozzle of extruder (coil delta 3030.0)")]

    def test_the_budget_from_the_switch_is_the_bowden_plus_dist_hub_with_slip(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.hub.afc_bowden_length = 1700.0
        rig.lane("lane1").dist_hub = 60.0
        _arrive(rig)
        assert _load(rig) is True
        assert _feed_payload(rig, MSG_FEED_TO_CONTACT)[1] == 1936.0


def _afc_set_tool_unloaded(rig: UnitRig, lane: Any) -> None:
    """Give a fake lane AFCLane.set_tool_unloaded's body (AFC_lane.py set_tool_unloaded)."""
    def set_tool_unloaded(normal_toolchange: bool = False, *, gcmd: Any) -> None:
        lane.set_tool_unloaded_calls.append(normal_toolchange)
        lane.tool_loaded = False
        lane.extruder_obj.lane_loaded = None
        lane.status = AFCLaneState.NONE
        if normal_toolchange:
            rig.afc.current_loading = None  # type: ignore[attr-defined]
            rig.afc.spool.set_active_spool(None)
        lane.unit_obj.lane_tool_unloaded(lane, gcmd=gcmd)
    lane.set_tool_unloaded_calls = []
    lane.set_tool_unloaded = set_tool_unloaded


UNLOADED_LINE = ("lane1 was saved as loaded in extruder, but its head sensor reads no "
                 "filament: recorded Unloaded (out of the head, tip in the shared path); its "
                 "next load carries on from there, another lane's load retracts it first")


class TestAfcBMCUHeadReadsClear:

    def test_filament_at_the_head_sensor_is_not_clear(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _in_tool(rig)
        lane.sensor = True
        assert rig.unit._head_reads_clear(lane) is False

    def test_filament_at_tool_end_is_not_clear(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _in_tool(rig)
        lane.extruder_obj.tool_end_state = True
        assert rig.unit._head_reads_clear(lane) is False

    @pytest.mark.parametrize("tool_start", [None, "virtual", "buffer"])
    def test_a_head_without_a_presence_sensor_cannot_tell(
            self, monkeypatch: pytest.MonkeyPatch, tool_start: Optional[str]) -> None:
        rig = make_unit(monkeypatch, tool_start=tool_start)
        assert rig.unit._head_reads_clear(_in_tool(rig)) is False


class TestAfcBMCUResumeUnloaded:
    def _rig(self, monkeypatch: pytest.MonkeyPatch, route: int = ROUTE_LOADED,
             motion: int = MOTION_ON_USE) -> Tuple[UnitRig, Any]:
        rig = make_unit(monkeypatch)
        rig.wire.route[0] = route
        rig.wire.motion[0] = motion
        connection_of(rig).refresh()
        rig.wire.received.clear()
        lane = _in_tool(rig)
        _afc_set_tool_unloaded(rig, lane)
        return rig, lane

    def test_the_lane_is_recorded_unloaded_and_stops_following(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, lane = self._rig(monkeypatch)
        rig.afc.current = "lane1"
        rig.unit._resume_unloaded(connection_of(rig), lane, gcmd=GCMD)
        assert [item[3] for item in rig.wire.sent(MSG_SET_MOTION)] == [
            bytes([0, MOTION_IDLE])]
        assert rig.wire.sent(MSG_MARK_LOADED) == []
        assert (rig.wire.route[0], rig.wire.motion[0]) == (ROUTE_LOADED, MOTION_IDLE)
        assert lane.set_tool_unloaded_calls == [True]
        assert rig.afc.spool.set_active_spool.call_args_list == [((None,), {})]
        assert (lane.tool_loaded, lane.extruder_obj.lane_loaded) == (False, None)
        assert lane.status == AFCLaneState.LOADED
        assert lane.loaded_to_hub is True
        assert lane._load_state is False
        assert rig.unit._strand_of(lane) == "unretracted"
        assert lane.current_led_state == "tool_unloaded"
        assert rig.afc.save_vars.call_count == 1
        assert rig.logger.messages == [("raw", UNLOADED_LINE)]

    def test_a_lane_of_an_idle_head_keeps_the_active_spool(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, lane = self._rig(monkeypatch)
        rig.afc.current = "lane2"
        rig.unit._resume_unloaded(connection_of(rig), lane, gcmd=GCMD)
        assert lane.set_tool_unloaded_calls == [False]
        assert rig.afc.spool.set_active_spool.called is False

    def test_an_idle_channel_is_not_sent_a_motion(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, lane = self._rig(monkeypatch, motion=MOTION_IDLE)
        rig.unit._resume_unloaded(connection_of(rig), lane, gcmd=GCMD)
        assert rig.wire.sent(MSG_SET_MOTION) == []
        assert rig.unit._strand_of(lane) == "unretracted"

    @pytest.mark.parametrize("route", [ROUTE_UNCERTAIN, ROUTE_EMPTY])
    def test_a_route_not_committed_loaded_is_committed_occupied(
            self, monkeypatch: pytest.MonkeyPatch, route: int) -> None:
        rig, lane = self._rig(monkeypatch, route=route, motion=MOTION_IDLE)
        rig.unit._resume_unloaded(connection_of(rig), lane, gcmd=GCMD)
        assert len(rig.wire.sent(MSG_MARK_LOADED)) == 1
        assert (rig.wire.route[0], rig.wire.motion[0]) == (ROUTE_LOADED, MOTION_IDLE)

    def test_a_refused_motion_is_a_warning_and_the_record_still_follows_the_sensor(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, lane = self._rig(monkeypatch)
        rig.wire.refuse[MSG_SET_MOTION] = 3
        rig.unit._resume_unloaded(connection_of(rig), lane, gcmd=GCMD)
        assert rig.logger.messages[0] == (
            "warning", "BMCU BMCU_1: could not stop lane1 following the extruder: "
                       "BMCU BMCU_1: command rejected, error 3")
        assert rig.unit._strand_of(lane) == "unretracted"
        assert lane.tool_loaded is False
        assert rig.afc.error.handle_lane_failure.called is False
        assert rig.afc.error.AFC_error.called is False

    def test_a_failed_refresh_is_logged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, lane = self._rig(monkeypatch)
        connection_of(rig).refresh = Recorder(  # type: ignore[method-assign]
            raises=BMCUError("link busy"))
        rig.unit._resume_unloaded(connection_of(rig), lane, gcmd=GCMD)
        assert ("debug", "BMCU BMCU_1: status refresh failed: link busy") in rig.logger.messages
        assert rig.unit._strand_of(lane) == "unretracted"


class TestAfcBMCUSystemTestHeadClear:
    def test_a_tool_loaded_lane_with_a_clear_head_is_prepped_unloaded(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.route[0] = ROUTE_LOADED
        rig.wire.motion[0] = MOTION_ON_USE
        lane = _in_tool(rig)
        _afc_set_tool_unloaded(rig, lane)
        rig.afc.current = "lane1"
        events: List[Any] = []
        rig.printer.register_event_handler("afc:tool_loaded", events.append)
        assert rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD) is True
        assert rig.logger.messages == [("raw", UNLOADED_LINE)] + _log(
            LOCKED + "<span class=warning--text> UNLOADED, head sensor clear</span>")
        assert lane.status == AFCLaneState.LOADED
        assert lane.tool_loaded is False
        assert lane.extruder_obj.lane_loaded is None
        assert lane.sync_to_extruder.call_count == 0
        assert lane.enable_buffer.call_count == 0
        assert events == []
        assert lane.current_led_state == "tool_unloaded"
        assert (rig.wire.route[0], rig.wire.motion[0]) == (ROUTE_LOADED, MOTION_IDLE)
        assert rig.unit._strand_of(lane) == "unretracted"
        assert rig.afc.error.handle_lane_failure.called is False
        assert rig.afc.error.AFC_error.called is False
        assert lane.set_afc_prep_done.call_count == 1

    def test_a_tool_loaded_lane_on_a_head_without_a_sensor_is_tooled_as_before(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, tool_start=None)
        rig.unit._toolhead_active = True
        lane = _in_tool(rig)
        rig.afc.current = "lane1"
        assert rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD) is True
        assert lane.status == AFCLaneState.TOOLED
        assert rig.wire.motion[0] == MOTION_ON_USE
        assert rig.unit._strand_of(lane) is None

    def test_a_lane_with_no_loaded_record_and_filament_at_the_head_is_left_to_its_load(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The other way round: PREP reports it as any ready lane; the next load decides
        # whose filament it is (_strand_state).
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        lane.sensor = True
        assert rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD) is True
        assert rig.logger.messages == _log(LOCKED)
        assert lane.status == AFCLaneState.LOADED
        assert rig.unit._strand_of(lane) is None
        assert rig.wire.sent(MSG_SET_MOTION) == []


HEAD_WARNING = ("BMCU BMCU_1: lane1 reached the head sensor of extruder after 412mm while "
                "staging (dist_hub=60mm is longer than its tube), pulling it back to the "
                "merger; run CALIBRATE_AFC LANE=lane1")


class TestAfcBMCUPrepPostLoadHead:
    def test_a_feed_that_ends_with_the_head_reading_backs_off(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig)
        back_off = Recorder()
        monkeypatch.setattr(rig.unit, "_back_off_head", back_off)
        # clear as the feed begins, reading once it ended
        lane.sensor_readings = [False, True]
        _script(rig, reason=TARGET, measured_mm=60.0)
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        assert len(back_off.calls) == 1
        args, kwargs = back_off.calls[0]
        assert (args[0], args[1], kwargs) == (connection_of(rig), lane, {})
        assert (args[2]["ok"], args[2]["measured_mm"]) == (True, 60.0)
        # not staged by the feed: the back-off records the lane
        assert rig.unit._strand_of(lane) is None
        assert lane.loaded_to_hub is False
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []
        assert rig.afc.save_vars.call_count == 0
        assert rig.logger.messages == []

    def test_the_head_sensor_stops_the_running_feed(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, dist_hub=1700.0)
        back_off = Recorder()
        monkeypatch.setattr(rig.unit, "_back_off_head", back_off)
        rig.wire.abort_measured_mm = 412.0
        # clear as the feed begins, then the tip reaches the head while the feed runs
        lane.sensor_readings = [False, True]
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        assert len(rig.wire.sent(MSG_ABORT_OP)) == 1
        assert len(back_off.calls) == 1
        result = back_off.calls[0][0][2]
        assert (result["interrupted"], result["measured_mm"]) == (True, 412.0)
        assert rig.unit._strand_of(lane) is None

    def test_a_head_that_stays_clear_is_staged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig)
        back_off = Recorder()
        monkeypatch.setattr(rig.unit, "_back_off_head", back_off)
        _script(rig, reason=TARGET, measured_mm=60.0)
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        assert back_off.calls == []
        assert rig.unit._strand_of(lane) == "staged"
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: lane1 staged at the merger (dist_hub=60mm)")]

    def test_a_head_already_reading_is_not_watched(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # another lane's filament is there: the reading says nothing about this feed
        rig = make_unit(monkeypatch)
        lane = _stage(rig)
        lane.sensor = True
        back_off = Recorder()
        monkeypatch.setattr(rig.unit, "_back_off_head", back_off)
        _script(rig, reason=TARGET, measured_mm=60.0)
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        assert back_off.calls == []
        assert rig.unit._strand_of(lane) == "staged"

    def test_the_tip_at_the_head_is_pulled_back_to_the_merger_and_staged(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _stage(rig, dist_hub=1700.0)
        pulls = Recorder(result={"buffer_pct": 50, "encoder_mm": 930.0})
        monkeypatch.setattr(rig.unit, "_pull_back", pulls)
        rig.wire.abort_measured_mm = 412.0
        lane.sensor_readings = [False, True]
        rig.unit.prep_post_load(lane, gcmd=GCMD)
        # the hub's 900mm from the merger to the head and its 30mm clear move, whatever
        # the feed measured
        assert struct.unpack("<14f3B4B", rig.wire.runtime_payloads[0])[6] == (
            pytest.approx(0.93))
        assert len(pulls.calls) == 1
        assert (rig.unit._strand_of(lane), lane.loaded_to_hub) == ("staged", True)
        assert rig.wire.route[0] == ROUTE_EMPTY
        assert rig.logger.messages == [
            ("warning", "BMCU BMCU_1: lane1 reached the head sensor of extruder after 412mm "
                        "while staging (dist_hub=1700mm is longer than its tube), pulling it "
                        "back to the merger; run CALIBRATE_AFC LANE=lane1"),
            ("info", "BMCU BMCU_1: retracting lane1 to the merger"),
            ("info", "BMCU BMCU_1: pulled lane1 back 930mm, behind the merger"),
            ("info", "BMCU BMCU_1: lane1 is clear of the shared path")]


class TestAfcBMCUHeadSensorWatch:
    @pytest.mark.parametrize("tool_start", [None, "virtual"])
    def test_none_without_a_head_sensor(self, monkeypatch: pytest.MonkeyPatch,
                                        tool_start: Any) -> None:
        rig = make_unit(monkeypatch, connected=False, tool_start=tool_start)
        assert rig.unit._head_sensor_watch(rig.lane("lane1")) is None

    def test_none_for_a_buffer_as_tool_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False, tool_start="buffer")
        assert rig.unit._head_sensor_watch(rig.lane("lane1")) is None

    def test_none_while_the_sensor_reads(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.lane("lane1").sensor = True
        assert rig.unit._head_sensor_watch(rig.lane("lane1")) is None

    def test_a_clear_sensor_is_watched(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        lane = rig.lane("lane1")
        watch = rig.unit._head_sensor_watch(lane)
        assert watch is not None
        assert watch() is False
        lane.sensor = True
        assert watch() is True


class TestAfcBMCUBackOffHead:
    def test_retracts_to_the_merger_whatever_the_unload_left(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        lane._load_state = True
        retract = Recorder(result=None)
        monkeypatch.setattr(rig.unit, "_retract_lane", retract)
        rig.unit._unload_past_head_mm[0] = 33.0
        rig.unit._back_off_head(connection_of(rig), lane, {"measured_mm": 412.3})
        assert retract.calls == [((connection_of(rig), lane), {})]
        assert rig.unit._unload_past_head_mm == {}
        assert rig.unit._strand_of(lane) is None
        assert lane._load_state is False
        assert rig.wire.sent(MSG_MARK_LOADED) == []
        assert rig.afc.save_vars.call_count == 0
        assert rig.unit._operation_holds == 0
        assert rig.logger.messages == [("warning", HEAD_WARNING)]

    def test_a_failed_pull_leaves_the_lane_recorded_at_the_head(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        monkeypatch.setattr(rig.unit, "_retract_lane", Recorder(
            result="BMCU BMCU_1: could not retract lane1: jammed"))
        rig.unit._back_off_head(connection_of(rig), lane, {"measured_mm": 412.3})
        assert (rig.unit._strand_of(lane), lane.loaded_to_hub) == ("at_head", True)
        assert rig.wire.route[0] == ROUTE_LOADED
        assert rig.afc.save_vars.call_count == 1
        assert rig.logger.messages == [
            ("warning", HEAD_WARNING),
            ("error", "BMCU BMCU_1: could not retract lane1: jammed; lane1 is left at the "
                      "head sensor")]


class TestAfcBMCUToolHolders:
    @staticmethod
    def _holders(rig: UnitRig) -> List[str]:
        return rig.unit._tool_holders(rig.lane("lane1"))

    @staticmethod
    def _rig(monkeypatch: pytest.MonkeyPatch) -> UnitRig:
        rig = make_unit(monkeypatch)
        rig.afc.current_loading = None  # type: ignore[attr-defined]
        return rig

    def test_the_extruders_loaded_lane(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        rig.extruder.lane_loaded = "lane9"
        assert self._holders(rig) == ["lane9"]

    def test_the_lane_itself_in_the_extruder_is_no_other(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        rig.extruder.lane_loaded = "lane1"
        assert self._holders(rig) == []

    def test_another_lane_afc_is_loading(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        rig.afc.current_loading = "lane3"  # type: ignore[attr-defined]
        assert self._holders(rig) == ["lane3"]

    def test_the_lane_itself_loading_is_no_other(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        rig.afc.current_loading = "lane1"  # type: ignore[attr-defined]
        assert self._holders(rig) == []

    def test_a_lane_in_the_toolhead(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        rig.lane("lane2").tool_loaded = True
        assert self._holders(rig) == ["lane2"]

    def test_a_lane_recorded_in_the_nozzle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        rig.unit._in_tool.add("lane2")
        assert self._holders(rig) == ["lane2"]

    def test_the_lane_itself_is_never_its_own_holder(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        rig.lane("lane1").tool_loaded = True
        rig.unit._in_tool.add("lane1")
        assert self._holders(rig) == []

    def test_a_lane_of_another_extruder_does_not_hold_this_one(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        rig.lane("lane2").extruder_obj = FakeExtruder("extruder1")
        rig.lane("lane2").tool_loaded = True
        rig.unit._in_tool.add("lane2")
        assert self._holders(rig) == []

    def test_a_strand_in_the_shared_path_is_no_tool_holder(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # those are found by pulling on them
        rig = self._rig(monkeypatch)
        rig.unit._at_head.add("lane2")
        rig.unit._unretracted.add("lane3")
        _route(rig, lane4=ROUTE_LOADED)
        assert self._holders(rig) == []

    def test_every_holder_once_and_sorted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        rig.extruder.lane_loaded = "lane3"
        rig.afc.current_loading = "lane3"  # type: ignore[attr-defined]
        rig.lane("lane2").tool_loaded = True
        assert self._holders(rig) == ["lane2", "lane3"]


class TestAfcBMCUHeadProbeLanes:
    @staticmethod
    def _names(rig: UnitRig, cur: str = "lane1") -> List[str]:
        return [lane.name for lane in rig.unit._head_probe_lanes(connection_of(rig),
                                                                 rig.lane(cur))]

    @staticmethod
    def _rig(monkeypatch: pytest.MonkeyPatch) -> UnitRig:
        rig = make_unit(monkeypatch)
        rig.wire.present = [1, 1, 1, 1]
        connection_of(rig).refresh()
        return rig

    def test_a_channel_without_filament_is_left_out(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        rig.wire.present = [0, 1, 0, 1]
        connection_of(rig).refresh()
        assert self._names(rig) == ["lane2", "lane4"]

    def test_an_uncalibrated_channel_is_left_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        rig.wire.cal_mask = 0x0D
        connection_of(rig).refresh()
        assert self._names(rig) == ["lane1", "lane3", "lane4"]

    def test_a_lane_of_another_extruder_is_left_out(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        rig.lane("lane2").extruder_obj = FakeExtruder("extruder1")
        assert self._names(rig) == ["lane1", "lane3", "lane4"]

    def test_a_lane_without_a_channel_is_left_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._rig(monkeypatch)
        del rig.unit._slot_map["lane2"]
        assert self._names(rig) == ["lane1", "lane3", "lane4"]


class TestAfcBMCUProbeHeadStrand:
    @staticmethod
    def _rig(monkeypatch: pytest.MonkeyPatch, moves_mm: float = 30.0,
             clears: bool = False) -> Tuple[UnitRig, List[Any], Dict[str, bool]]:
        """
        A unit whose pull on a lane moves its odometer back and, with clears, takes the
        strand off the head sensor.

        :return tuple: the rig, the pulls as (channel, mm, from_rest, stop_when) and the
            head sensor's state
        """
        rig = make_unit(monkeypatch)
        head = {"reads": True}
        pulls: List[Any] = []

        def pull(conn: Any, channel: int, millimeters: float, from_rest: bool = False,
                 **options: Any) -> Dict[str, Any]:
            pulls.append((channel, millimeters, from_rest, options["stop_when"]))
            rig.wire.meters[channel] -= moves_mm / 1000.0
            head["reads"] = not clears
            return {"buffer_pct": 50, "encoder_mm": moves_mm}
        monkeypatch.setattr(rig.unit, "_retract_distance", pull)
        return rig, pulls, head

    @staticmethod
    def _probe(rig: UnitRig, head: Dict[str, bool]) -> bool:
        return rig.unit._probe_head_strand(connection_of(rig), rig.lane("lane2"),
                                           lambda: head["reads"])

    def test_a_pull_that_clears_the_sensor_found_the_strand(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, pulls, head = self._rig(monkeypatch, clears=True)
        assert self._probe(rig, head) is True
        assert [pull[:3] for pull in pulls] == [(1, 50.0, True)]
        # nothing fed back and no route committed: the caller deals with the lane
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []
        assert rig.wire.sent(MSG_MARK_LOADED) == []
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: head probe: the head sensor cleared after lane2 was pulled "
                     "back 30.0mm")]

    def test_the_pull_stops_as_soon_as_the_sensor_reads_clear(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, pulls, head = self._rig(monkeypatch, clears=True)
        head["reads"] = True
        self._probe(rig, head)
        stop_when = pulls[0][3]
        head["reads"] = True
        assert stop_when() is False
        head["reads"] = False
        assert stop_when() is True

    def test_a_sensor_still_reading_feeds_the_lane_back_what_it_moved(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _pulls, head = self._rig(monkeypatch)
        rig.wire.feeds_begin_route_changes = True
        _script(rig, reason=TARGET, measured_mm=30.0)
        assert self._probe(rig, head) is False
        feeds = [struct.unpack("<BfBI", item[3])[:2]
                 for item in rig.wire.sent(MSG_FEED_DISTANCE)]
        assert feeds == [(1, pytest.approx(30.0, abs=0.01))]
        # the route as it was before the pull: EMPTY
        assert [item[3][0] for item in rig.wire.sent(MSG_MARK_UNLOADED)] == [1]
        assert rig.wire.sent(MSG_MARK_LOADED) == []
        assert rig.wire.route[1] == ROUTE_EMPTY
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: head probe: the head sensor still reads after lane2 was "
                     "pulled back 30.0mm, feeding it back")]

    def test_a_route_that_was_loaded_is_committed_loaded_again(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _pulls, head = self._rig(monkeypatch)
        rig.wire.feeds_begin_route_changes = True
        _route(rig, lane2=ROUTE_LOADED)
        _script(rig, reason=TARGET, measured_mm=30.0)
        assert self._probe(rig, head) is False
        assert [item[3][0] for item in rig.wire.sent(MSG_MARK_LOADED)] == [1]
        assert rig.wire.sent(MSG_MARK_UNLOADED) == []
        assert rig.wire.route[1] == ROUTE_LOADED

    def test_a_move_under_the_least_feed_is_not_fed_back(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _pulls, head = self._rig(monkeypatch, moves_mm=4.0)
        assert self._probe(rig, head) is False
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert [item[3][0] for item in rig.wire.sent(MSG_MARK_UNLOADED)] == [1]
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: head probe: the head sensor still reads after lane2 was "
                     "pulled back 4.0mm, feeding it back")]

    def test_a_pull_that_fails_is_logged_and_the_sensor_still_decides(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        monkeypatch.setattr(rig.unit, "_retract_distance",
                            Recorder(raises=BMCUError("pull-back jammed")))
        assert rig.unit._probe_head_strand(connection_of(rig), rig.lane("lane2"),
                                           lambda: True) is False
        assert rig.wire.sent(MSG_FEED_DISTANCE) == []
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: lane2 head probe pull ended: pull-back jammed"),
            ("info", "BMCU BMCU_1: head probe: the head sensor still reads after lane2 was "
                     "pulled back 0.0mm, feeding it back")]

    def test_a_failed_status_read_after_the_pull_is_only_logged(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _pulls, head = self._rig(monkeypatch, clears=True)
        conn = connection_of(rig)
        monkeypatch.setattr(conn, "refresh", Recorder(raises=BMCUError("no reply")))
        assert self._probe(rig, head) is True
        assert rig.logger.messages == [
            ("debug", "BMCU BMCU_1: status refresh after the head probe of lane2 failed: no "
                      "reply"),
            ("info", "BMCU BMCU_1: head probe: the head sensor cleared after lane2 was pulled "
                     "back 0.0mm")]

    def test_a_feed_back_that_fails_is_a_warning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _pulls, head = self._rig(monkeypatch)
        monkeypatch.setattr(rig.unit, "_feed_distance",
                            Recorder(raises=BMCUError("motion gate closed")))
        assert self._probe(rig, head) is False
        assert [item[3][0] for item in rig.wire.sent(MSG_MARK_UNLOADED)] == [1]
        assert rig.logger.messages == [
            ("info", "BMCU BMCU_1: head probe: the head sensor still reads after lane2 was "
                     "pulled back 30.0mm, feeding it back"),
            ("warning", "BMCU BMCU_1: lane2 not fed back after its head probe: motion gate "
                        "closed")]


class TestAfcBMCUFindHeadStrand:
    @staticmethod
    def _rig(monkeypatch: pytest.MonkeyPatch, clears: Optional[str],
             names: Tuple[str, ...] = ("lane1", "lane2", "lane3")) -> Tuple[UnitRig, List[Any]]:
        rig = make_unit(monkeypatch)
        probed: List[Any] = []
        monkeypatch.setattr(rig.unit, "_head_probe_lanes",
                            Recorder(result=[rig.lane(name) for name in names]))

        def probe(conn: Any, lane: Any, reads_head: Callable[[], bool]) -> bool:
            probed.append((lane.name, reads_head))
            return lane.name == clears
        monkeypatch.setattr(rig.unit, "_probe_head_strand", probe)
        return rig, probed

    def test_the_first_lane_whose_pull_clears_the_sensor(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, probed = self._rig(monkeypatch, "lane2")
        found = rig.unit._find_head_strand(connection_of(rig), rig.lane("lane1"))
        assert found is rig.lane("lane2")
        # lane3 is not pulled on once lane2 was found
        assert [name for name, _reads in probed] == ["lane1", "lane2"]

    def test_none_when_no_pull_clears_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, probed = self._rig(monkeypatch, None)
        assert rig.unit._find_head_strand(connection_of(rig), rig.lane("lane1")) is None
        assert [name for name, _reads in probed] == ["lane1", "lane2", "lane3"]

    def test_none_without_a_lane_to_pull_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, probed = self._rig(monkeypatch, "lane1", names=())
        assert rig.unit._find_head_strand(connection_of(rig), rig.lane("lane1")) is None
        assert probed == []

    def test_the_sensor_is_read_through_the_lane_to_load(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, probed = self._rig(monkeypatch, None)
        rig.unit._find_head_strand(connection_of(rig), rig.lane("lane1"))
        reads_head = probed[1][1]
        rig.lane("lane1").sensor = True
        assert reads_head() is True
        rig.lane("lane1").sensor = False
        rig.lane("lane2").sensor = True
        assert reads_head() is False


DETECTS = "The head sensor of extruder detects filament before lane1 loads"


class TestAfcBMCUClearHeadSensor:
    @staticmethod
    def _rig(monkeypatch: pytest.MonkeyPatch, found: Optional[str] = None,
             retract: Optional[str] = None) -> Tuple[UnitRig, Recorder, Recorder]:
        """
        :param found: the lane the probe finds at the head sensor
        :param retract: why that lane's retract fails
        :return tuple: the rig, the _find_head_strand recorder and the _retract_lane one
        """
        rig = make_unit(monkeypatch)
        rig.afc.current_loading = "lane1"  # type: ignore[attr-defined]
        find = Recorder(result=None if found is None else rig.lane(found))
        retracts = Recorder(result=retract)
        monkeypatch.setattr(rig.unit, "_find_head_strand", find)
        monkeypatch.setattr(rig.unit, "_retract_lane", retracts)
        return rig, find, retracts

    @staticmethod
    def _clear(rig: UnitRig) -> bool:
        return rig.unit._clear_head_sensor(connection_of(rig), rig.lane("lane1"), rig.extruder,
                                           gcmd=GCMD)

    def test_a_lane_in_the_toolhead_is_refused_without_a_pull(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, find, _retracts = self._rig(monkeypatch)
        rig.lane("lane2").tool_loaded = True
        rig.unit._in_tool.add("lane3")
        assert self._clear(rig) is False
        assert find.calls == []
        assert _failures(rig) == [(
            f"{DETECTS}, and lane2, lane3 holds that head. lane2: TOOL_UNLOAD LANE=lane2; "
            "lane3: SET_LANE_LOADED LANE=lane3 then TOOL_UNLOAD LANE=lane3. Then load lane1 "
            "again.", False)]
        assert rig.logger.messages == []

    def test_the_lanes_own_strand_is_recorded_unretracted_for_its_feed(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, find, retracts = self._rig(monkeypatch, found="lane1")
        lane = rig.lane("lane1")
        assert self._clear(rig) is True
        assert find.calls == [((connection_of(rig), lane), {})]
        assert retracts.calls == []
        assert (rig.unit._strand_of(lane), lane.loaded_to_hub) == ("unretracted", True)
        assert rig.wire.route[0] == ROUTE_LOADED
        assert _failures(rig) == []
        assert rig.logger.messages == [
            ("raw", "lane1 was already at the head sensor of extruder; feeding it to the head "
                    "again")]

    def test_another_lanes_strand_is_retracted_to_the_merger(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _find, retracts = self._rig(monkeypatch, found="lane4")
        rig.unit._unload_past_head_mm[3] = 12.0
        rig.wire.received.clear()
        assert self._clear(rig) is True
        assert retracts.calls == [((connection_of(rig), rig.lane("lane4")), {})]
        # the whole distance from the head: no unload's travel comes off it
        assert rig.unit._unload_past_head_mm == {}
        assert rig.unit._strand_of(rig.lane("lane1")) is None
        # the routes are read again for the exclusive-route check
        assert [item[0] for item in rig.wire.received] == [MSG_GET_STATUS]
        assert _failures(rig) == []
        assert rig.logger.messages == [
            ("raw", "lane4, not lane1, was at the head sensor of extruder; retracting lane4 "
                    "to the merger")]

    def test_a_failed_status_read_after_the_retract_is_only_logged(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _find, _retracts = self._rig(monkeypatch, found="lane4")
        conn = connection_of(rig)
        monkeypatch.setattr(conn, "refresh", Recorder(raises=BMCUError("no reply")))
        assert rig.unit._clear_head_sensor(conn, rig.lane("lane1"), rig.extruder, gcmd=GCMD) is True
        assert rig.logger.messages == [
            ("raw", "lane4, not lane1, was at the head sensor of extruder; retracting lane4 "
                    "to the merger"),
            ("debug", "BMCU BMCU_1: status refresh after the retract failed: no reply")]

    def test_a_retract_that_fails_fails_the_load(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _find, _retracts = self._rig(
            monkeypatch, found="lane4", retract="BMCU BMCU_1: could not retract lane4: jammed")
        assert self._clear(rig) is False
        assert _failures(rig) == [("BMCU BMCU_1: could not retract lane4: jammed", False)]

    def test_filament_no_lane_moves_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, find, retracts = self._rig(monkeypatch)
        assert self._clear(rig) is False
        assert len(find.calls) == 1
        assert retracts.calls == []
        assert _failures(rig) == [(REFUSAL, False)]
        assert rig.logger.messages == []

    def test_a_refusal_in_a_print_pauses_and_asks_for_a_resume(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig, _find, _retracts = self._rig(monkeypatch)
        rig.afc.function.in_print.return_value = True
        assert self._clear(rig) is False
        assert _failures(rig) == [(
            REFUSAL + "\nOnce cleared, click resume to continue printing", True)]


# Stop following on idle and the readings log
def _following(rig: UnitRig, *names: str) -> None:
    """
    Make the fake BMCU hold these lanes LOADED and following, and take a fresh status.

    :param rig: the unit rig
    :param names: lane names
    """
    for name in names:
        channel = rig.lane(name).index - 1
        rig.wire.route[channel] = ROUTE_LOADED
        rig.wire.motion[channel] = MOTION_ON_USE
    _fresh(rig)


def _idle_stopped_lane(rig: UnitRig, name: str = "lane1") -> FakeLane:
    """
    A lane in its toolhead whose following the idle timeout stopped: LOADED and idle.

    :param rig: the unit rig
    :param name: lane name
    :return FakeLane: the lane
    """
    lane = _loaded_in_head(rig, name)
    rig.wire.route[lane.index - 1] = ROUTE_LOADED
    rig.unit._idle_stopped.add(name)
    _fresh(rig)
    return lane


def _reading_status(rig: UnitRig, **fields: Any) -> Dict[str, Any]:
    """
    A status as parse_status gives it, of the fake BMCU's state with fields replaced.

    :param rig: the unit rig
    :param fields: status_payload arguments
    :return dict: the parsed status
    """
    return parse_status(status_payload(**fields))


READINGS_REST = (f"BMCU {UNIT}: readings: "
                 "lane1 EMPTY idle sw 1 buf 50% raw 0.000 pwm 0 odo 0.000m | "
                 "lane2 EMPTY idle sw 1 buf 50% raw 0.000 pwm 0 odo 0.000m | "
                 "lane3 EMPTY idle sw 0 buf 50% raw 0.000 pwm 0 odo 0.000m | "
                 "lane4 EMPTY idle sw 0 buf 50% raw 0.000 pwm 0 odo 0.000m")


class TestAfcBMCUInitIdleAndReadings:
    def test_defaults_and_event_handlers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        unit = rig.unit
        assert unit.stop_follow_on_idle is True
        assert unit.readings_log_interval == 2.0
        assert unit.readings_log_idle_interval == 60.0
        assert unit._idle_stopped == set()
        assert unit._readings_timer is None
        assert unit._readings_due is False
        assert unit._readings_logged_at == 0.0
        assert unit._readings_state is None
        assert unit._toolhead_active is False
        assert unit.passive_when_idle is True
        assert unit._resting == set()
        assert unit._rest_timer is None
        handlers = rig.printer._event_handlers
        assert unit._handle_idle in handlers["idle_timeout:idle"]
        assert unit._handle_idle in handlers["idle_timeout:ready"]
        assert unit._handle_active in handlers["idle_timeout:printing"]
        assert unit._handle_shutdown in handlers["klippy:shutdown"]


class TestAfcBMCUHandleReadyReadingsTimer:
    def test_starts_the_readings_timer(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False)
        rig.unit.handle_ready()
        assert rig.unit._readings_timer == (rig.unit._readings_tick,
                                            rig.reactor.monotonic() + 2.0)
        assert rig.unit._readings_timer in rig.reactor.timers
        assert rig.logger.messages == []

    def test_an_interval_of_zero_starts_no_timer(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False, values={"readings_log_interval": 0.0})
        rig.unit.handle_ready()
        assert rig.unit._readings_timer is None
        assert rig.reactor.timers == [rig.unit._rest_timer]
        assert rig.logger.messages == []

    @pytest.mark.parametrize("values", [
        {"stop_follow_on_idle": False}, {"passive_when_idle": False}])
    def test_either_option_alone_keeps_the_rest_timer(
            self, monkeypatch: pytest.MonkeyPatch, values: Dict[str, Any]) -> None:
        rig = make_unit(monkeypatch, connected=False, values=values)
        rig.unit.handle_ready()
        assert rig.unit._rest_timer == (rig.unit._rest_tick, rig.reactor.NEVER)

    def test_with_both_options_off_there_is_no_rest_timer(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, connected=False, values={
            "stop_follow_on_idle": False, "passive_when_idle": False})
        rig.unit.handle_ready()
        assert rig.unit._rest_timer is None
        assert rig.reactor.timers == [rig.unit._readings_timer]


class TestAfcBMCUHandleActive:
    def test_queues_the_resume_for_stopped_lanes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._idle_stopped.add("lane1")
        rig.unit._handle_active(12.0)
        assert rig.unit._toolhead_active is True
        assert rig.reactor.callbacks == [(rig.unit._resume_follow_active, None)]
        assert rig.unit._idle_stopped == {"lane1"}

    def test_with_nothing_stopped_it_queues_nothing(self, monkeypatch: pytest.MonkeyPatch
                                                    ) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._handle_active(12.0)
        assert rig.unit._toolhead_active is True
        assert rig.reactor.callbacks == []


class TestAfcBMCUResumeFollowActive:

    def test_a_resting_lane_follows_again_and_the_others_stay_at_rest(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _idle_stopped_lane(rig)
        rig.wire.motion[:2] = [MOTION_STOP_ON_USE, MOTION_STOP_ON_USE]
        rig.unit._resting.update({0, 1})
        _fresh(rig)
        rig.unit._resume_follow_active(0.0)
        assert [item[3] for item in rig.wire.sent(MSG_SET_MOTION)] == [
            bytes([0, MOTION_ON_USE])]
        assert rig.wire.motion[:2] == [MOTION_ON_USE, MOTION_STOP_ON_USE]
        assert rig.unit._resting == {1}

    def test_a_refused_resume_is_a_warning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _idle_stopped_lane(rig)
        rig.unit._resting.add(0)
        rig.wire.refuse[MSG_SET_MOTION] = 3
        rig.unit._resume_follow_active(0.0)
        assert rig.wire.motion[0] == MOTION_IDLE
        assert rig.unit._resting == {0}
        assert rig.unit._idle_stopped == set()
        assert rig.logger.messages == [("warning", (
            f"BMCU {UNIT}: could not resume following for lane1: BMCU {UNIT}: command "
            "rejected, error 3"))]

    def test_without_a_link_the_lanes_are_forgotten(self, monkeypatch: pytest.MonkeyPatch
                                                    ) -> None:
        rig = make_unit(monkeypatch)
        _idle_stopped_lane(rig)
        rig.unit._conn = None
        rig.unit._resume_follow_active(0.0)
        assert rig.wire.received == []
        assert rig.unit._idle_stopped == set()
        assert rig.logger.messages == []

    def test_during_an_operation_it_waits_and_tries_again(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _idle_stopped_lane(rig)
        rig.unit._operation_active = True
        rig.unit._resume_follow_active(0.0)
        assert rig.wire.received == []
        assert rig.wire.motion[0] == MOTION_IDLE
        assert rig.unit._idle_stopped == {"lane1"}
        assert rig.reactor.callbacks == [
            (rig.unit._resume_follow_active, rig.reactor.monotonic() + 0.5)]
        assert rig.logger.messages == []
        # Once the operation is over the retry resumes it.
        rig.unit._operation_active = False
        rig.reactor.run_callbacks()
        assert rig.wire.motion[0] == MOTION_ON_USE
        assert rig.unit._idle_stopped == set()

    def test_a_lane_no_longer_in_the_toolhead_is_skipped(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _idle_stopped_lane(rig)
        lane.tool_loaded = False
        rig.unit._resume_follow_active(0.0)
        assert rig.wire.received == []
        assert rig.wire.motion[0] == MOTION_IDLE
        assert rig.logger.messages == []

    def test_a_lane_the_extruder_no_longer_holds_is_skipped(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _idle_stopped_lane(rig)
        lane.extruder_obj.lane_loaded = "lane2"
        rig.unit._resume_follow_active(0.0)
        assert rig.wire.received == []
        assert rig.wire.motion[0] == MOTION_IDLE
        assert rig.logger.messages == []

    def test_a_route_that_is_no_longer_loaded_is_skipped(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _idle_stopped_lane(rig)
        rig.wire.route[0] = ROUTE_EMPTY
        _fresh(rig)
        rig.unit._resume_follow_active(0.0)
        assert rig.wire.received == []
        assert rig.wire.motion[0] == MOTION_IDLE
        assert rig.logger.messages == []

    def test_a_channel_that_is_not_idle_is_skipped(self, monkeypatch: pytest.MonkeyPatch
                                                   ) -> None:
        rig = make_unit(monkeypatch)
        _idle_stopped_lane(rig)
        rig.wire.motion[0] = MOTION_PULL_BACK
        _fresh(rig)
        rig.unit._resume_follow_active(0.0)
        assert rig.wire.received == []
        assert rig.wire.motion[0] == MOTION_PULL_BACK
        assert rig.logger.messages == []


class TestAfcBMCUReadingsTick:
    def test_asks_for_a_status_and_marks_it_due(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        conn = connection_of(rig)
        sends: List[int] = []
        monkeypatch.setattr(conn, "send", lambda msg_type: sends.append(msg_type))
        assert rig.unit._readings_tick(500.0) == 502.0
        assert sends == [MSG_GET_STATUS]
        assert rig.unit._readings_due is True
        assert rig.logger.messages == []

    def test_follows_the_configured_interval(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"readings_log_interval": 7.5})
        assert rig.unit._readings_tick(500.0) == 507.5

    def test_without_a_link_it_only_reschedules(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._conn = None
        assert rig.unit._readings_tick(500.0) == 502.0
        assert rig.wire.received == []
        assert rig.unit._readings_due is False


class TestAfcBMCULogReadings:
    @staticmethod
    def _logged(rig: UnitRig, at: float = 40.0) -> Tuple[Any, ...]:
        """
        Make the rig look as if the resting readings were logged `at` seconds ago.
        """
        state = ((ROUTE_EMPTY,) * 4, (MOTION_IDLE,) * 4, (1, 1, 0, 0))
        rig.unit._readings_state = state
        rig.unit._readings_logged_at = rig.reactor.monotonic() - at
        rig.unit._readings_due = True
        return state

    def test_a_frame_the_timer_did_not_ask_for_is_not_logged(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._log_readings(_reading_status(rig, pwm=[900, 0, 0, 0]))
        assert rig.logger.messages == []
        assert rig.unit._readings_state is None
        assert rig.unit._readings_logged_at == 0.0

    def test_every_reading_of_a_channel_is_written(self, monkeypatch: pytest.MonkeyPatch
                                                   ) -> None:
        rig = make_unit(monkeypatch, lanes=[("lane1", 1), ("lane3", 3)])
        rig.unit._readings_due = True
        rig.unit._log_readings(_reading_status(
            rig, route=[ROUTE_EMPTY, ROUTE_EMPTY, ROUTE_LOADED, ROUTE_UNCERTAIN],
            motion=[MOTION_IDLE, MOTION_IDLE, MOTION_ON_USE, MOTION_IDLE],
            present=[0, 0, 1, 0], buffer_pct=[50, 50, 47, 50],
            buffer_raw=[0.0, 0.0, 1.5, 0.0], pwm=[0, 0, -380, 0],
            meters=[0.0, 0.0, 12.25, 0.0]))
        assert rig.logger.messages == [("debug", (
            f"BMCU {UNIT}: readings: "
            "lane1 EMPTY idle sw 0 buf 50% raw 0.000 pwm 0 odo 0.000m | "
            "lane3 LOADED on_use sw 1 buf 47% raw 1.500 pwm -380 odo 12.250m"))]

    def test_at_rest_and_unchanged_it_waits_for_the_idle_interval(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        state = self._logged(rig, at=59.0)
        logged_at = rig.unit._readings_logged_at
        rig.unit._log_readings(_reading_status(rig, buffer_pct=[52, 50, 50, 50]))
        assert rig.logger.messages == []
        assert rig.unit._readings_due is False
        assert rig.unit._readings_state == state
        assert rig.unit._readings_logged_at == logged_at

    def test_at_rest_it_logs_once_the_idle_interval_has_passed(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        self._logged(rig, at=60.0)
        rig.unit._log_readings(_reading_status(rig))
        assert rig.logger.messages == [("debug", READINGS_REST)]
        assert rig.unit._readings_logged_at == rig.reactor.monotonic()

    def test_during_an_operation_every_asked_frame_is_logged(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        self._logged(rig, at=2.0)
        rig.unit._operation_active = True
        rig.unit._log_readings(_reading_status(rig))
        assert rig.logger.messages == [("debug", READINGS_REST)]
        assert rig.unit._readings_logged_at == rig.reactor.monotonic()

    @pytest.mark.parametrize("fields, old, new", [
        ({"route": [ROUTE_EMPTY, ROUTE_LOADED, ROUTE_EMPTY, ROUTE_EMPTY]},
         "lane2 EMPTY", "lane2 LOADED"),
        ({"motion": [MOTION_IDLE, MOTION_ON_USE, MOTION_IDLE, MOTION_IDLE]},
         "lane2 EMPTY idle", "lane2 EMPTY on_use"),
        ({"present": [1, 0, 0, 0]}, "lane2 EMPTY idle sw 1", "lane2 EMPTY idle sw 0"),
    ])
    def test_a_change_of_state_is_logged_at_once(self, monkeypatch: pytest.MonkeyPatch,
                                                 fields: Dict[str, Any], old: str, new: str
                                                 ) -> None:
        rig = make_unit(monkeypatch)
        self._logged(rig, at=2.0)
        status = _reading_status(rig, **fields)
        rig.unit._log_readings(status)
        assert rig.logger.messages == [("debug", READINGS_REST.replace(old, new))]
        assert rig.unit._readings_state == (
            tuple(status["route_state"]), tuple(status["motion"]), tuple(status["present"]))


class TestAfcBMCUOnStatusReadings:
    def test_the_asked_frame_is_logged_even_during_an_operation(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._operation_active = True
        rig.unit._readings_due = True
        push_status(rig)
        assert rig.logger.messages == [("debug", READINGS_REST)]
        assert rig.unit._readings_due is False

    def test_the_readings_timer_logs_through_the_link(self, monkeypatch: pytest.MonkeyPatch
                                                      ) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._readings_tick(rig.reactor.monotonic())
        rig.reactor.idle()
        assert [item[0] for item in rig.wire.received] == [MSG_GET_STATUS]
        assert rig.logger.messages == [("debug", READINGS_REST)]
        assert rig.afc.error.AFC_error.call_count == 0


class TestAfcBMCUHandleShutdown:
    def test_stops_every_channel_without_waiting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _following(rig, "lane1")
        rig.unit._idle_stopped.add("lane2")
        pauses = len(rig.reactor.pauses)
        rig.unit._handle_shutdown()
        assert len(rig.reactor.pauses) == pauses
        rig.reactor.idle()
        assert [item[0] for item in rig.wire.received] == [MSG_STOP_ALL]
        assert rig.wire.motion == [MOTION_IDLE] * 4
        assert rig.unit._idle_stopped == set()
        assert rig.logger.messages == []

    def test_without_a_link_it_only_forgets_the_stopped_lanes(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._idle_stopped.add("lane2")
        rig.unit._conn = None
        rig.unit._handle_shutdown()
        rig.reactor.idle()
        assert rig.wire.received == []
        assert rig.unit._idle_stopped == set()
        assert rig.logger.messages == []

    def test_a_failed_send_is_swallowed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)

        def send(msg_type: int) -> int:
            raise BMCUError("port gone")
        monkeypatch.setattr(connection_of(rig), "send", send)
        rig.unit._handle_shutdown()
        assert rig.wire.received == []
        assert rig.logger.messages == []


class TestAfcBMCUSystemTestFollow:
    @staticmethod
    def _prep(rig: UnitRig) -> FakeLane:
        lane = _in_tool(rig)
        lane.sensor = True
        rig.afc.current = "lane1"
        assert rig.unit.system_Test(lane, 0.0, False, False, gcmd=GCMD) is True
        return lane

    def test_with_the_toolhead_still_following_waits_for_the_next_activity(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = self._prep(rig)
        assert rig.wire.sent(MSG_SET_MOTION) == []
        assert rig.wire.motion[0] == MOTION_IDLE
        assert rig.unit._idle_stopped == {"lane1"}
        assert lane.status == AFCLaneState.TOOLED

    def test_with_the_toolhead_active_it_follows_at_once(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._toolhead_active = True
        self._prep(rig)
        assert [item[3] for item in rig.wire.sent(MSG_SET_MOTION)] == [
            bytes([0, MOTION_ON_USE])]
        assert rig.unit._idle_stopped == set()

    def test_with_the_option_off_it_follows_at_once(self, monkeypatch: pytest.MonkeyPatch
                                                    ) -> None:
        rig = make_unit(monkeypatch, values={"stop_follow_on_idle": False})
        self._prep(rig)
        assert [item[3] for item in rig.wire.sent(MSG_SET_MOTION)] == [
            bytes([0, MOTION_ON_USE])]
        assert rig.unit._idle_stopped == set()


# Channels at rest (passive_when_idle)
def _rest_schedules(rig: UnitRig, monkeypatch: pytest.MonkeyPatch) -> Recorder:
    """
    Record the reactor's update_timer calls, which is how a rest is scheduled.

    :param rig: the unit rig
    :param monkeypatch: pytest monkeypatch
    :return Recorder: the recorder
    """
    updates = Recorder()
    monkeypatch.setattr(rig.reactor, "update_timer", updates)
    return updates


def _rest_due(rig: UnitRig) -> List[Any]:
    """
    :param rig: the unit rig
    :return list: the update_timer call that schedules one rest from the current clock
    """
    return [((rig.unit._rest_timer, rig.reactor.monotonic() + 1.0), {})]


def _moved(rig: UnitRig) -> List[Tuple[int, int]]:
    """
    :param rig: the unit rig
    :return list: (channel, motion) of every SET_MOTION the fake BMCU received
    """
    return [(item[3][0], item[3][1]) for item in rig.wire.sent(MSG_SET_MOTION)]


class TestAfcBMCUHandleIdle:
    def test_marks_the_toolhead_still_and_schedules_a_rest(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        updates = _rest_schedules(rig, monkeypatch)
        rig.unit._toolhead_active = True
        rig.unit._handle_idle(12.0)
        assert rig.unit._toolhead_active is False
        assert updates.calls == _rest_due(rig)
        assert rig.reactor.callbacks == []
        assert rig.logger.messages == []


class TestAfcBMCUScheduleRest:
    def test_sets_the_rest_timer_a_second_ahead(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        updates = _rest_schedules(rig, monkeypatch)
        rig.reactor.advance(7.0)
        rig.unit._schedule_rest()
        assert updates.calls == [((rig.unit._rest_timer, 108.0), {})]

    def test_without_the_timer_nothing_is_scheduled(self, monkeypatch: pytest.MonkeyPatch
                                                    ) -> None:
        rig = make_unit(monkeypatch, connected=False)
        updates = _rest_schedules(rig, monkeypatch)
        assert rig.unit._rest_timer is None
        rig.unit._schedule_rest()
        assert updates.calls == []


class TestAfcBMCURestTick:
    def test_rests_the_channels_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rest = Recorder()
        rig.unit._rest_channels = rest  # type: ignore[method-assign]
        assert rig.unit._rest_tick(5.0) == rig.reactor.NEVER
        assert rest.calls == [((), {})]


class TestAfcBMCURestChannels:
    def test_channels_with_filament_rest_and_empty_ones_stay_idle(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._rest_channels()
        assert [item[0] for item in rig.wire.received] == [
            MSG_GET_STATUS, MSG_SET_MOTION, MSG_SET_MOTION]
        assert _moved(rig) == [(0, MOTION_STOP_ON_USE), (1, MOTION_STOP_ON_USE)]
        assert rig.wire.motion == [MOTION_STOP_ON_USE, MOTION_STOP_ON_USE, MOTION_IDLE,
                                   MOTION_IDLE]
        assert rig.unit._resting == {0, 1}
        assert rig.unit._idle_stopped == set()
        assert rig.unit._operation_active is False
        assert rig.logger.messages == [
            ("debug", f"BMCU {UNIT}: the toolhead is still, lane1 idle -> stop_on_use"),
            ("debug", f"BMCU {UNIT}: the toolhead is still, lane2 idle -> stop_on_use")]

    def test_the_log_never_reaches_the_console(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, lanes=[("lane1", 1)])
        debug = Recorder()
        rig.logger.debug = debug  # type: ignore[method-assign]
        rig.unit._rest_channels()
        assert debug.calls == [((
            f"BMCU {UNIT}: the toolhead is still, lane1 idle -> stop_on_use",),
            {"only_debug": True})]

    def test_a_following_lane_rests_and_is_remembered(self, monkeypatch: pytest.MonkeyPatch
                                                      ) -> None:
        rig = make_unit(monkeypatch, lanes=[("lane1", 1)])
        _following(rig, "lane1")
        rig.unit._rest_channels()
        assert _moved(rig) == [(0, MOTION_STOP_ON_USE)]
        assert rig.wire.route[0] == ROUTE_LOADED
        assert rig.unit._resting == {0}
        assert rig.unit._idle_stopped == {"lane1"}
        assert rig.logger.messages == [
            ("debug", f"BMCU {UNIT}: the toolhead is still, lane1 on_use -> stop_on_use")]

    def test_a_following_lane_with_no_filament_at_its_switch_goes_idle(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, lanes=[("lane3", 3)])
        _following(rig, "lane3")
        rig.unit._rest_channels()
        assert _moved(rig) == [(2, MOTION_IDLE)]
        assert rig.unit._resting == set()
        assert rig.unit._idle_stopped == {"lane3"}
        assert rig.logger.messages == [
            ("debug", f"BMCU {UNIT}: the toolhead is still, lane3 on_use -> idle")]

    def test_without_passive_a_following_lane_goes_idle_and_the_rest_are_left(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"passive_when_idle": False})
        _following(rig, "lane1")
        rig.unit._rest_channels()
        assert _moved(rig) == [(0, MOTION_IDLE)]
        assert rig.wire.motion == [MOTION_IDLE] * 4
        assert rig.unit._resting == set()
        assert rig.unit._idle_stopped == {"lane1"}

    def test_without_stop_follow_a_following_lane_keeps_following(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, values={"stop_follow_on_idle": False})
        _following(rig, "lane1")
        rig.unit._rest_channels()
        assert _moved(rig) == [(1, MOTION_STOP_ON_USE)]
        assert rig.wire.motion[0] == MOTION_ON_USE
        assert rig.unit._resting == {1}
        assert rig.unit._idle_stopped == set()

    def test_a_channel_in_another_motion_is_left_alone(self, monkeypatch: pytest.MonkeyPatch
                                                       ) -> None:
        rig = make_unit(monkeypatch, lanes=[("lane1", 1)])
        rig.wire.motion[0] = MOTION_PULL_BACK
        rig.unit._rest_channels()
        assert _moved(rig) == []
        assert rig.unit._resting == set()
        assert rig.logger.messages == []

    def test_a_channel_already_at_rest_is_left_alone(self, monkeypatch: pytest.MonkeyPatch
                                                     ) -> None:
        rig = make_unit(monkeypatch, lanes=[("lane1", 1)])
        rig.wire.motion[0] = MOTION_STOP_ON_USE
        rig.unit._resting.add(0)
        rig.unit._rest_channels()
        assert _moved(rig) == []
        assert rig.unit._resting == {0}
        assert rig.logger.messages == []

    def test_a_resting_channel_whose_filament_left_goes_idle(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, lanes=[("lane1", 1)])
        rig.wire.motion[0] = MOTION_STOP_ON_USE
        rig.wire.present[0] = 0
        rig.unit._resting.add(0)
        rig.unit._rest_channels()
        assert _moved(rig) == [(0, MOTION_IDLE)]
        assert rig.unit._resting == set()
        assert rig.unit._idle_stopped == set()
        assert rig.logger.messages == [
            ("debug", f"BMCU {UNIT}: the toolhead is still, lane1 stop_on_use -> idle")]

    def test_without_a_link_nothing_happens(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._conn = None
        rig.unit._rest_channels()
        assert rig.wire.received == []
        assert rig.unit._resting == set()
        assert rig.logger.messages == []

    def test_during_an_operation_nothing_happens(self, monkeypatch: pytest.MonkeyPatch
                                                 ) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._operation_active = True
        rig.unit._rest_channels()
        assert rig.wire.received == []
        assert rig.unit._resting == set()
        assert rig.logger.messages == []

    def test_with_the_toolhead_active_nothing_happens(self, monkeypatch: pytest.MonkeyPatch
                                                      ) -> None:
        rig = make_unit(monkeypatch)
        _following(rig, "lane1")
        rig.unit._toolhead_active = True
        rig.unit._rest_channels()
        assert rig.wire.received == []
        assert rig.wire.motion[0] == MOTION_ON_USE
        assert rig.unit._idle_stopped == set()
        assert rig.logger.messages == []

    def test_a_failed_status_read_is_a_warning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.refuse[MSG_GET_STATUS] = 3
        rig.unit._rest_channels()
        assert _moved(rig) == []
        assert rig.unit._resting == set()
        assert rig.logger.messages == [("warning", (
            f"BMCU {UNIT}: could not read the channels with the toolhead still, a motor may "
            f"still run: BMCU {UNIT}: command rejected, error 3"))]

    def test_a_refusal_is_a_warning_and_the_next_lane_is_still_tried(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        _following(rig, "lane1")
        rig.wire.refuse[MSG_SET_MOTION] = 3
        rig.unit._rest_channels()
        assert _moved(rig) == [(0, MOTION_STOP_ON_USE), (1, MOTION_STOP_ON_USE)]
        assert rig.wire.motion[:2] == [MOTION_ON_USE, MOTION_IDLE]
        assert rig.unit._resting == set()
        assert rig.unit._idle_stopped == set()
        assert rig.logger.messages == [
            ("warning", (f"BMCU {UNIT}: could not set lane1 stop_on_use with the toolhead "
                         f"still: BMCU {UNIT}: command rejected, error 3")),
            ("warning", (f"BMCU {UNIT}: could not set lane2 stop_on_use with the toolhead "
                         f"still: BMCU {UNIT}: command rejected, error 3"))]

    def test_a_refused_return_to_idle_keeps_the_channel_recorded(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, lanes=[("lane1", 1)])
        rig.wire.motion[0] = MOTION_STOP_ON_USE
        rig.wire.present[0] = 0
        rig.wire.refuse[MSG_SET_MOTION] = 3
        rig.unit._rest_channels()
        assert rig.unit._resting == set()
        assert rig.logger.messages == [("warning", (
            f"BMCU {UNIT}: could not set lane1 idle with the toolhead still: BMCU {UNIT}: "
            "command rejected, error 3"))]

    @pytest.mark.parametrize("flag", ["_operation_active", "_toolhead_active"])
    def test_it_stops_when_work_begins_while_it_waits_on_the_link(
            self, monkeypatch: pytest.MonkeyPatch, flag: str) -> None:
        rig = make_unit(monkeypatch)
        conn = connection_of(rig)
        real = conn.set_motion
        seen: List[set] = []

        def set_motion(channel: int, motion: int) -> None:
            # The channel is recorded before the command goes out.
            seen.append(set(rig.unit._resting))
            real(channel, motion)
            setattr(rig.unit, flag, True)
        monkeypatch.setattr(conn, "set_motion", set_motion)
        rig.unit._rest_channels()
        assert seen == [{0}]
        assert _moved(rig) == [(0, MOTION_STOP_ON_USE)]
        assert rig.unit._resting == {0}


class TestAfcBMCUWakeChannels:
    def test_sets_every_resting_channel_idle_in_order(self, monkeypatch: pytest.MonkeyPatch
                                                      ) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.motion[:2] = [MOTION_STOP_ON_USE, MOTION_STOP_ON_USE]
        rig.unit._resting.update({1, 0})
        rig.unit._wake_channels(connection_of(rig))
        assert [item[0] for item in rig.wire.received] == [
            MSG_SET_MOTION, MSG_SET_MOTION, MSG_GET_STATUS]
        assert _moved(rig) == [(0, MOTION_IDLE), (1, MOTION_IDLE)]
        assert rig.wire.motion == [MOTION_IDLE] * 4
        assert connection_of(rig).status["motion"] == [MOTION_IDLE] * 4
        assert rig.unit._resting == set()
        assert rig.logger.messages == []

    def test_a_failed_status_read_is_swallowed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.motion[0] = MOTION_STOP_ON_USE
        rig.unit._resting.add(0)
        rig.wire.refuse[MSG_GET_STATUS] = 3
        rig.unit._wake_channels(connection_of(rig))
        assert rig.wire.motion[0] == MOTION_IDLE
        assert rig.unit._resting == set()
        assert rig.logger.messages == []

    def test_a_refusal_is_a_warning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.motion[2] = MOTION_STOP_ON_USE
        rig.unit._resting.add(2)
        rig.wire.refuse[MSG_SET_MOTION] = 3
        rig.unit._wake_channels(connection_of(rig))
        assert rig.unit._resting == set()
        assert rig.logger.messages == [("warning", (
            f"BMCU {UNIT}: could not wake {rig.unit._channel_label(2)} from its rest: "
            f"BMCU {UNIT}: command rejected, error 3"))]


class TestAfcBMCUHoldStatusSyncWake:
    def test_resting_channels_are_woken_for_the_operation(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.wire.motion[0] = MOTION_STOP_ON_USE
        rig.unit._resting.add(0)
        rig.unit._hold_status_sync()
        assert _moved(rig) == [(0, MOTION_IDLE)]
        assert rig.unit._resting == set()
        assert (rig.unit._operation_holds, rig.unit._operation_active) == (1, True)

    def test_with_nothing_at_rest_nothing_is_sent(self, monkeypatch: pytest.MonkeyPatch
                                                  ) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._hold_status_sync()
        assert rig.wire.received == []
        assert (rig.unit._operation_holds, rig.unit._operation_active) == (1, True)

    def test_without_a_link_the_channels_stay_recorded(self, monkeypatch: pytest.MonkeyPatch
                                                       ) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._resting.add(0)
        rig.unit._conn = None
        rig.unit._hold_status_sync()
        assert rig.wire.received == []
        assert rig.unit._resting == {0}
        assert rig.unit._operation_active is True


class TestAfcBMCUReleaseStatusSyncRest:
    def test_the_last_release_schedules_a_rest(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        updates = _rest_schedules(rig, monkeypatch)
        rig.unit._hold_status_sync()
        rig.unit._release_status_sync()
        assert rig.unit._operation_active is False
        assert updates.calls == _rest_due(rig)

    def test_a_release_with_a_hold_left_schedules_nothing(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        updates = _rest_schedules(rig, monkeypatch)
        rig.unit._hold_status_sync()
        rig.unit._hold_status_sync()
        rig.unit._release_status_sync()
        assert rig.unit._operation_active is True
        assert updates.calls == []


class TestAfcBMCUConnectRest:
    def test_a_finished_connect_forgets_the_resting_channels_and_schedules_a_rest(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        updates = _rest_schedules(rig, monkeypatch)
        rig.unit._resting.add(2)
        rig.unit._finish_connect(gcmd=GCMD)
        assert rig.unit._resting == set()
        assert updates.calls == _rest_due(rig)

    def test_a_reconnect_forgets_the_resting_channels_and_schedules_a_rest(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        updates = _rest_schedules(rig, monkeypatch)
        rig.unit._resting.add(2)
        rig.unit._on_reconnect()
        assert rig.unit._resting == set()
        assert updates.calls == _rest_due(rig)
        assert rig.logger.messages == [("info", f"BMCU {UNIT}: reconnected")]


class TestAfcBMCUSyncChannelStatesRest:
    def test_a_change_at_a_channel_switch_schedules_a_rest(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        push_status(rig)
        updates = _rest_schedules(rig, monkeypatch)
        rig.wire.present[2] = 1
        push_status(rig)
        assert updates.calls == _rest_due(rig)

    def test_an_unchanged_status_schedules_nothing(self, monkeypatch: pytest.MonkeyPatch
                                                   ) -> None:
        rig = make_unit(monkeypatch)
        push_status(rig)
        updates = _rest_schedules(rig, monkeypatch)
        push_status(rig)
        assert updates.calls == []


class TestAfcBMCUHandleShutdownRest:
    def test_forgets_the_resting_channels(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._resting.add(1)
        rig.unit._handle_shutdown()
        assert rig.unit._resting == set()


class TestAfcBMCULaneToolLoadedStopped:
    def test_a_lane_stopped_with_the_toolhead_still_is_not_set_following(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _idle_stopped_lane(rig)
        rig.unit.lane_tool_loaded(lane, gcmd=GCMD)
        assert rig.wire.received == []
        assert rig.wire.motion[0] == MOTION_IDLE
        assert rig.unit._idle_stopped == {"lane1"}

    def test_an_idle_lane_that_was_not_stopped_follows_again(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _idle_stopped_lane(rig)
        rig.unit._idle_stopped.clear()
        rig.unit.lane_tool_loaded(lane, gcmd=GCMD)
        assert rig.wire.motion[0] == MOTION_ON_USE


class TestAfcBMCULaneToolUnloadedStopped:
    def test_a_stopped_lane_counts_as_following(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = _idle_stopped_lane(rig)
        rig.wire.motion[0] = MOTION_STOP_ON_USE
        rig.unit._resting.add(0)
        _fresh(rig)
        lane.sensor = True
        rig.unit.lane_tool_unloaded(lane, gcmd=GCMD)
        assert rig.wire.motion[0] == MOTION_IDLE
        assert rig.unit._idle_stopped == set()
        assert rig.unit._strand_of(lane) == "at_head"

    def test_a_lane_that_neither_follows_nor_was_stopped_is_not_touched(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        lane = rig.lane("lane1")
        lane.sensor = True
        _fresh(rig)
        rig.unit.lane_tool_unloaded(lane, gcmd=GCMD)
        assert rig.wire.received == []
        assert rig.unit._strand_of(lane) is None


class TestAfcBMCUNoteUnloadTravel:
    def test_travel_past_the_head_is_recorded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        conn = connection_of(rig)
        conn.refresh()
        start = conn.channel_meters(0)
        rig.wire.meters[0] -= 0.2
        rig.unit._note_unload_travel(conn, rig.extruder, 0, start)
        # 200mm moved, less the 72mm from the nozzle to the sensor
        assert rig.unit._unload_past_head_mm == {0: pytest.approx(128.0)}
        assert rig.logger.messages == [
            ("debug", f"BMCU {UNIT}: channel 1 moved 200mm during the unload, tip 128mm behind "
                      "the head")]

    def test_travel_that_stays_in_the_head_is_not_recorded(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        conn = connection_of(rig)
        conn.refresh()
        start = conn.channel_meters(0)
        rig.wire.meters[0] -= 0.072
        rig.unit._note_unload_travel(conn, rig.extruder, 0, start)
        assert rig.unit._unload_past_head_mm == {}
        assert rig.logger.messages == []

    def test_a_channel_that_cannot_be_read_records_nothing(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        conn = connection_of(rig)
        conn.refresh()
        start = conn.channel_meters(0)
        rig.wire.meters[0] -= 0.2
        monkeypatch.setattr(rig.unit, "_end_unload_follow",
                            Recorder(raises=BMCUError("no answer")))
        rig.unit._note_unload_travel(conn, rig.extruder, 0, start)
        assert rig.unit._unload_past_head_mm == {}
        assert rig.logger.messages == [
            ("debug", f"BMCU {UNIT}: unload travel of channel 1 not measured: no answer")]


class TestAfcBMCUUnloadInnerStopped:
    def test_an_unload_forgets_that_its_lane_was_stopped(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch)
        rig.unit._idle_stopped.update({"lane1", "lane2"})
        rig.unit._conn = None
        assert rig.unit._unload_inner(rig.lane("lane1"), rig.extruder, gcmd=GCMD) is False
        assert rig.unit._idle_stopped == {"lane2"}


class TestAfcBMCUResumeFollowFullCheck:
    """The reconnect checks every lane and head, in a print or not."""

    def _ready(self, monkeypatch: pytest.MonkeyPatch, in_print: bool = True) -> Any:
        rig = make_unit(monkeypatch)
        rig.afc.function.in_print.return_value = in_print
        rig.afc.prep_done = True
        _set_routes(rig, [ROUTE_LOADED] * 4)
        connection_of(rig).status["present"] = [1, 1, 1, 1]
        _cleared(rig)
        return rig

    def test_outside_a_print_a_route_that_is_not_loaded_is_an_error_without_a_pause(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._ready(monkeypatch, in_print=False)
        _loaded_in_head(rig, "lane1").sensor = True
        _set_routes(rig, [ROUTE_EMPTY, ROUTE_LOADED, ROUTE_LOADED, ROUTE_LOADED])
        rig.unit._resume_follow(0.0)
        message = (f"BMCU {UNIT}: lane1 is loaded in its toolhead but channel 1 reads EMPTY "
                   "after the reconnect, so the BMCU does not follow the extruder. Check the "
                   "filament path before resuming.")
        assert rig.afc.error.AFC_error.call_args_list == [
            ((message,), {"pause": False, "gcmd": "callback"})]
        assert rig.wire.sent(MSG_SET_MOTION) == []

    def test_outside_a_print_a_lane_in_the_head_is_left_as_it_is(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._ready(monkeypatch, in_print=False)
        _loaded_in_head(rig, "lane1").sensor = True
        rig.unit._resume_follow(0.0)
        assert rig.afc.error.AFC_error.call_count == 0
        assert rig.wire.sent(MSG_SET_MOTION) == []
        assert rig.logger.messages == []

    @pytest.mark.parametrize("in_print", [True, False])
    def test_a_lane_in_the_head_that_the_sensor_reads_clear_is_reported(
            self, monkeypatch: pytest.MonkeyPatch, in_print: bool) -> None:
        rig = self._ready(monkeypatch, in_print=in_print)
        _loaded_in_head(rig, "lane1").sensor = False
        rig.unit._resume_follow(0.0)
        message = (f"BMCU {UNIT}: lane1 is recorded in {rig.extruder.name} but the head's "
                   "sensors read no filament after the reconnect. Check the filament path "
                   "and run PREP.")
        assert rig.afc.error.AFC_error.call_args_list == [
            ((message,), {"pause": in_print, "gcmd": "callback"})]
        assert rig.wire.sent(MSG_SET_MOTION) == []

    def test_after_prep_a_head_that_reads_filament_with_no_lane_in_it_is_reported(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._ready(monkeypatch, in_print=False)
        rig.extruder.lane_loaded = None
        rig.lane("lane1").sensor = True
        rig.unit._resume_follow(0.0)
        message = (f"BMCU {UNIT}: {rig.extruder.name} reads filament after the reconnect "
                   "while AFC has no lane loaded in it (lane1's channel holds filament). "
                   "Check the filament path and run PREP.")
        assert rig.afc.error.AFC_error.call_args_list == [
            ((message,), {"pause": False, "gcmd": "callback"})]

    def test_a_head_that_reads_filament_with_no_lane_in_it_is_reported_once(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._ready(monkeypatch)
        rig.extruder.lane_loaded = None
        rig.lane("lane1").sensor = True
        rig.lane("lane2").sensor = True
        rig.unit._resume_follow(0.0)
        message = (f"BMCU {UNIT}: {rig.extruder.name} reads filament after the reconnect "
                   "while AFC has no lane loaded in it (lane1's channel holds filament). "
                   "Check the filament path and run PREP.")
        assert rig.afc.error.AFC_error.call_args_list == [
            ((message,), {"pause": True, "gcmd": "callback"})]

    def test_a_head_that_reads_clear_with_no_lane_in_it_is_fine(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._ready(monkeypatch)
        rig.extruder.lane_loaded = None
        rig.unit._resume_follow(0.0)
        assert rig.afc.error.AFC_error.call_count == 0

    def test_a_head_that_reads_filament_but_has_a_lane_in_it_is_fine(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._ready(monkeypatch)
        rig.extruder.lane_loaded = "lane2"
        rig.lane("lane1").sensor = True
        rig.unit._resume_follow(0.0)
        assert rig.afc.error.AFC_error.call_count == 0

    def test_a_head_that_reads_filament_without_a_channel_holding_it_is_fine(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._ready(monkeypatch)
        connection_of(rig).status["present"] = [0, 0, 0, 0]
        rig.extruder.lane_loaded = None
        rig.lane("lane1").sensor = True
        rig.unit._resume_follow(0.0)
        assert rig.afc.error.AFC_error.call_count == 0

    def test_a_head_without_a_presence_sensor_is_not_judged(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = make_unit(monkeypatch, tool_start=None)
        rig.afc.function.in_print.return_value = True
        _set_routes(rig, [ROUTE_LOADED] * 4)
        connection_of(rig).status["present"] = [1, 1, 1, 1]
        _cleared(rig)
        rig.extruder.lane_loaded = None
        rig.lane("lane1").sensor = True
        rig.unit._resume_follow(0.0)
        assert rig.afc.error.AFC_error.call_count == 0

    def test_a_problem_lane_does_not_stop_the_next_lane_following(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = self._ready(monkeypatch)
        _loaded_in_head(rig, "lane1").sensor = False
        rig.lane("lane2").extruder_obj = FakeExtruder(name="extruder1", lane_loaded="lane2")
        rig.lane("lane2").tool_loaded = True
        rig.lane("lane2").sensor = True
        rig.unit._resume_follow(0.0)
        assert rig.afc.error.AFC_error.call_count == 1
        assert [item[3] for item in rig.wire.sent(MSG_SET_MOTION)] == [
            bytes([1, MOTION_ON_USE])]
