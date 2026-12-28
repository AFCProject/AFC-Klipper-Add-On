"""Unit tests for lib/src/afc_lib/unit/ace/v2/protocol.py."""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

import pytest

from afc_lib.unit.ace.v2 import (
    decode_frames, encode_frame, encode_request, method_to_v2, v2_response_to_v1, _decode_status,
)
from extras.AFC_ACE import afcACE
from tests.ace_helpers import Ace2Wire, ace2_status_slot, AceLogger, capture_log


class TestMethodToV2:
    @staticmethod
    def _map(method: str, params: Optional[Dict[str, Any]]
             ) -> Tuple[Tuple[int, bytes], List[Tuple[str, str]]]:
        """
        :param method: V1 method name
        :param params: its params
        :return tuple: (method_to_v2's result, the "AFC_ACE2" log lines it wrote)
        """
        with capture_log("AFC_ACE2") as log:
            result = method_to_v2(method, params)
        return result, log.messages

    def test_get_info(self):
        assert self._map("get_info", None) == ((7, b""), [])

    def test_get_status(self):
        assert self._map("get_status", {}) == ((6, b""), [])

    def test_discover_device(self):
        assert self._map("discover_device", {}) == ((0, b""), [])

    def test_start_feed_assist(self):
        # slot 2, speed 15, length 0, mode 2 (assist).
        assert self._map("start_feed_assist", {"index": 2, "speed": 15}) == (
            (8, bytes([0x08, 0x02, 0x10, 0x0F, 0x18, 0x00, 0x20, 0x02])), [])

    def test_start_feed_assist_defaults(self):
        # slot 0 and speed 10 when not given.
        assert self._map("start_feed_assist", {}) == (
            (8, bytes([0x08, 0x00, 0x10, 0x0A, 0x18, 0x00, 0x20, 0x02])), [])

    def test_stop_feed_assist(self):
        assert self._map("stop_feed_assist", {"index": 3}) == ((9, bytes([0x08, 0x03])), [])

    def test_start_rollback_assist(self):
        # slot 1, speed 10, length 0, mode 3 (rollback assist).
        assert self._map("start_rollback_assist", {"index": 1}) == (
            (8, bytes([0x08, 0x01, 0x10, 0x0A, 0x18, 0x00, 0x20, 0x03])), [])

    def test_feed_filament(self):
        # slot 1, speed 60, length 40, mode 0 (feed).
        assert self._map("feed_filament", {"index": 1, "length": 40, "speed": 60}) == (
            (8, bytes([0x08, 0x01, 0x10, 0x3C, 0x18, 0x28, 0x20, 0x00])), [])

    def test_unwind_filament(self):
        # Same layout as a feed, mode 1 (rollback).
        assert self._map("unwind_filament", {"index": 1, "length": 40, "speed": 60}) == (
            (8, bytes([0x08, 0x01, 0x10, 0x3C, 0x18, 0x28, 0x20, 0x01])), [])

    def test_stop_feed_filament(self):
        assert self._map("stop_feed_filament", {"index": 2}) == ((9, bytes([0x08, 0x02])), [])

    def test_stop_unwind_filament(self):
        """Must map to STOP_FEED_OR_ROLLBACK like the other stop methods, not
        fall through to the unknown-method GET_STATUS fallback. That would
        silently turn ACEConnection.stop_unwind_filament into a no-op query
        and never actually stop the rollback."""
        assert self._map("stop_unwind_filament", {"index": 2}) == ((9, bytes([0x08, 0x02])), [])

    def test_update_feeding_speed(self):
        assert self._map("update_feeding_speed", {"index": 1, "speed": 70}) == (
            (10, bytes([0x08, 0x01, 0x10, 0x46])), [])

    def test_get_filament_info(self):
        assert self._map("get_filament_info", {"index": 3}) == ((13, bytes([0x08, 0x03])), [])

    def test_drying_fan_on(self):
        # temp 55, duration 120, and any positive fan_speed sends fan on (1).
        assert self._map("drying", {"temp": 55, "duration": 120, "fan_speed": 40}) == (
            (11, bytes([0x08, 0x37, 0x10, 0x78, 0x18, 0x01])), [])

    def test_drying_fan_off(self):
        assert self._map("drying", {"temp": 55, "duration": 120, "fan_speed": 0}) == (
            (11, bytes([0x08, 0x37, 0x10, 0x78, 0x18, 0x00])), [])

    def test_drying_stop(self):
        assert self._map("drying_stop", {}) == ((11, bytes([0x08, 0x00, 0x10, 0x00])), [])

    def test_set_fan_speed_on(self):
        # speed 80, then both on/off flags set.
        assert self._map("set_fan_speed", {"speed": 80}) == (
            (71, bytes([0x08, 0x50, 0x10, 0x01, 0x18, 0x01])), [])

    def test_set_fan_speed_off(self):
        assert self._map("set_fan_speed", {"speed": 0}) == (
            (71, bytes([0x08, 0x00, 0x10, 0x00, 0x18, 0x00])), [])

    def test_set_rfid_enable_true(self):
        assert self._map("set_rfid_enable", {"index": 1, "enable": True}) == (
            (14, bytes([0x08, 0x01, 0x10, 0x01])), [])

    def test_set_rfid_enable_false(self):
        assert self._map("set_rfid_enable", {"index": 1, "enable": False}) == (
            (14, bytes([0x08, 0x01, 0x10, 0x00])), [])

    def test_set_feed_check(self):
        assert self._map("set_feed_check", {"check_length": 100, "error_length": 90}) == (
            (19, bytes([0x08, 0x64, 0x10, 0x5A])), [])

    def test_mfrc522_reg_read(self):
        # arg 0x010203 = 66051 as a varint: 0x83 0x84 0x04.
        assert self._map("mfrc522_reg_read", {"arg": 0x010203}) == (
            (0x50, bytes([0x08, 0x83, 0x84, 0x04])), [])

    def test_mfrc522_reg_read_masks_arg_to_32_bits(self):
        # -1 masks to 0xFFFFFFFF, which encodes, where -1 itself would not.
        assert self._map("mfrc522_reg_read", {"arg": -1}) == (
            (0x50, bytes([0x08, 0xFF, 0xFF, 0xFF, 0xFF, 0x0F])), [])
        assert self._map("mfrc522_reg_read", {"arg": (1 << 32) | 5}) == (
            (0x50, bytes([0x08, 0x05])), [])

    def test_mfrc522_reg_write(self):
        # arg 0x0405 = 1029 as a varint: 0x85 0x08.
        assert self._map("mfrc522_reg_write", {"arg": 0x0405}) == (
            (0x51, bytes([0x08, 0x85, 0x08])), [])

    def test_mfrc522_reader_power(self):
        # arg 0x10001 = 65537 as a varint: 0x81 0x80 0x04.
        assert self._map("mfrc522_reader_power", {"arg": 0x10001}) == (
            (0x52, bytes([0x08, 0x81, 0x80, 0x04])), [])

    def test_filament_identify(self):
        assert self._map("filament_identify", {"index": 2}) == ((68, bytes([0x08, 0x02])), [])

    def test_set_dry_temp(self):
        assert self._map("set_dry_temp", {"temp": 65}) == ((12, bytes([0x08, 0x41])), [])

    def test_get_temp(self):
        assert self._map("get_temp", {}) == ((64, b""), [])

    def test_get_feed_info(self):
        assert self._map("get_feed_info", {}) == ((76, b""), [])

    def test_raw_valid_hex(self):
        assert self._map("raw", {"cmd": 20, "hex": "0102"}) == ((20, b"\x01\x02"), [])

    def test_raw_invalid_hex_falls_back_to_empty(self):
        assert self._map("raw", {"cmd": 20, "hex": "zz"}) == ((20, b""), [])

    def test_raw_empty_hex(self):
        assert self._map("raw", {"cmd": 7}) == ((7, b""), [])
        assert self._map("raw", {"cmd": 7, "hex": None}) == ((7, b""), [])

    def test_unknown_method_falls_back_to_get_status(self):
        assert self._map("no_such_method", {}) == (
            (6, b""), [("debug", "ACE2: unknown method 'no_such_method' -> GET_STATUS")])

    def test_method_get_material_info(self):
        assert self._map("get_material_info", {"index": 3}) == ((16, bytes([0x08, 0x03])), [])

    def test_method_get_material_info_defaults_slot_zero(self):
        assert self._map("get_material_info", {}) == ((16, bytes([0x08, 0x00])), [])

    def test_method_set_material_name(self):
        # Field 1 the slot, field 2 the name string.
        assert self._map("set_material_name", {"index": 2, "name": "PLA"}) == (
            (18, bytes([0x08, 0x02, 0x12, 0x03]) + b"PLA"), [])

    def test_method_set_material_name_defaults(self):
        assert self._map("set_material_name", {}) == (
            (18, bytes([0x08, 0x00, 0x12, 0x00])), [])

    def test_method_get_sensor_state_aliases(self):
        assert self._map("get_sensor_state", {}) == ((73, b""), [])
        assert self._map("get_key_state", {}) == ((73, b""), [])

    @pytest.mark.parametrize("method,expected", [
        ("stop_feed_assist", (9, bytes([0x08, 0x00]))),
        ("feed_filament", (8, bytes([0x08, 0x00, 0x10, 0x32, 0x18, 0x00, 0x20, 0x00]))),
        ("unwind_filament", (8, bytes([0x08, 0x00, 0x10, 0x32, 0x18, 0x00, 0x20, 0x01]))),
        ("update_feeding_speed", (10, bytes([0x08, 0x00, 0x10, 0x32]))),
        ("drying", (11, bytes([0x08, 0x32, 0x10, 0x00, 0x18, 0x01]))),
        ("set_fan_speed", (71, bytes([0x08, 0x00, 0x10, 0x00, 0x18, 0x00]))),
        ("set_rfid_enable", (14, bytes([0x08, 0x00, 0x10, 0x01]))),
        ("set_feed_check", (19, bytes([0x08, 0xFE, 0x01, 0x10, 0xFE, 0x01]))),
        ("mfrc522_reg_write", (0x51, bytes([0x08, 0x00]))),
        ("set_dry_temp", (12, bytes([0x08, 0x32]))),
        ("raw", (0, b"")),
    ])
    def test_defaults_when_params_omitted(self, method, expected):
        # None params read as empty: slot 0, speed 50, drying at 50C with
        # the fan on, feed check 254/254 and RFID enabled.
        assert self._map(method, None) == (expected, [])


class TestEncodeFrame:
    def test_encode_frame_structure(self):
        # FF AA, request flag 00, seq 7 (LE), opcode 0x40, length 0, CRC (LE), FE.
        expected = bytes.fromhex("ff aa 00 07 00 40 00 cf 21 fe")

        assert encode_frame(7, 0x40, b"") == expected
        assert encode_frame(7, 0x40) == expected

    def test_encode_frame_embeds_payload(self):
        assert encode_frame(9, 20, b"\x01\x02\x03") == bytes.fromhex(
            "ff aa 00 09 00 14 03 01 02 03 df da fe")
        assert encode_frame(9, 20, b"\x01\x02\x03") == Ace2Wire.frame(9, 20, b"\x01\x02\x03")

    def test_encode_frame_masks_seq_to_16_bits(self):
        # 86480 wraps to 20944 = 0x51D0, sent low byte first.
        assert encode_frame(86480, 6, b"") == bytes.fromhex("ff aa 00 d0 51 06 00 1f 45 fe")

    def test_encode_frame_rejects_oversized_payload(self):
        with pytest.raises(ValueError) as excinfo:
            encode_frame(1, 20, b"\x00" * 101)

        assert str(excinfo.value) == "V2 payload exceeds 100 bytes for opcode 20"
        # 100 bytes is the largest payload a frame carries.
        assert encode_frame(1, 20, b"\x00" * 100) == Ace2Wire.frame(1, 20, b"\x00" * 100)


class TestEncodeRequest:
    def test_encode_request_delegates_to_encode_frame(self):
        assert encode_request(42, "get_temp", {}) == Ace2Wire.frame(42, Ace2Wire.GET_TEMP)
        assert encode_request(42, "get_info", None) == Ace2Wire.frame(42, Ace2Wire.GET_INFO)
        assert encode_request(42, "feed_filament", {"index": 1, "length": 40, "speed": 60}) == (
            Ace2Wire.frame(42, Ace2Wire.FEED_OR_ROLLBACK,
                           bytes([0x08, 0x01, 0x10, 0x3C, 0x18, 0x28, 0x20, 0x00])))

    def test_encode_request_rejects_oversized_payload(self):
        # A 200-character material name makes a 205-byte payload.
        with pytest.raises(ValueError) as excinfo:
            encode_request(1, "set_material_name", {"index": 0, "name": "x" * 200})

        assert str(excinfo.value) == "V2 payload exceeds 100 bytes for opcode 18"

    def test_encode_masks_id_to_16_bits(self):
        assert encode_request(86480, "get_status", {}) == Ace2Wire.frame(20944,
                                                                         Ace2Wire.GET_STATUS)


class TestDecodeStatus:
    IDLE_DRYER = {"status": "stop", "target_temp": 0, "duration": 0, "remain_time": 0}

    @classmethod
    def _status(cls, status: str, slots: List[Dict[str, Any]],
                **fields: Any) -> Dict[str, Any]:
        """
        :param status: overall "busy" or "ready"
        :param slots: the four slot entries
        :param fields: top-level values other than the zero defaults
        :return dict: the whole expected status
        """
        expected: Dict[str, Any] = {
            "status": status, "dryer_status": cls.IDLE_DRYER, "temp": 0, "humidity": 0,
            "enable_rfid": 0, "fan_speed": 0, "feed_assist_count": 0,
            "cont_assist_time": 0.0, "slots": slots}
        expected.update(fields)
        return expected

    def test_ace2_decode_status_indexes_and_tags_busy_slot(self):
        # One slot sent: motor state 1 (feeding), filament state 1 (unknown,
        # which still counts as present); the other three are padded.
        status = _decode_status({9: [(2, bytes([0x08, 0x01, 0x10, 0x01]))]})

        assert status == self._status("busy", [
            ace2_status_slot(0, "ready", "feeding"), ace2_status_slot(1),
            ace2_status_slot(2), ace2_status_slot(3)])
        # The slot index lets the unit tag its current action with the slot.
        assert afcACE._derive_action(status) == "feeding(slot 0)"

    def test_ace2_decode_status_pads_slots_with_index(self):
        assert _decode_status({}) == self._status("ready", [
            ace2_status_slot(0), ace2_status_slot(1), ace2_status_slot(2),
            ace2_status_slot(3)])

    @pytest.mark.parametrize("code,name,overall", [
        (0, "ready", "ready"), (1, "feeding", "busy"), (2, "rollback", "busy"),
        (3, "assisting", "ready"), (4, "rollback_assisting", "ready"),
        (5, "preloading", "busy"), (6, "upgrading", "ready"), (129, "feed_error", "ready"),
        (133, "stuck_error", "ready"), (99, "unknown", "ready"),
    ])
    def test_only_feeding_rollback_and_preloading_are_busy(self, code, name, overall):
        status = _decode_status({9: [(2, Ace2Wire.message((1, code), (2, 2)))]})

        assert status["status"] == overall
        # Filament state 2 (identified) is present and RFID-read.
        assert status["slots"][0] == ace2_status_slot(0, "ready", name, rfid=2)

    def test_unknown_filament_state_reads_empty(self):
        status = _decode_status({9: [(2, bytes([0x08, 0x00, 0x10, 0x09]))]})

        assert status["slots"][0] == ace2_status_slot(0, "empty", "ready")

    def test_first_dryer_entry_wins(self):
        first = bytes([0x08, 0x01, 0x10, 0x32, 0x18, 0x3C, 0x20, 0x1E])
        second = bytes([0x08, 0x02, 0x10, 0x46, 0x18, 0x0A, 0x20, 0x05])

        status = _decode_status({2: [(2, first), (2, second)]})

        assert status["dryer_status"] == {"status": "starting", "target_temp": 50,
                                          "duration": 60, "remain_time": 30}


class TestV2ResponseToV1:
    @staticmethod
    def _convert(cmd: int, seq: int, payload: Any) -> Tuple[Dict[str, Any],
                                                            List[Tuple[str, str]]]:
        """
        :param cmd: response opcode
        :param seq: echoed sequence id
        :param payload: response payload
        :return tuple: (the V1-shaped response, the "AFC_ACE2" log lines written)
        """
        with capture_log("AFC_ACE2") as log:
            ret = v2_response_to_v1(cmd, seq, payload)
        return ret, log.messages

    @staticmethod
    def _ok(cmd: int, seq: int, result: Dict[str, Any]) -> Dict[str, Any]:
        """
        :param cmd: response opcode
        :param seq: echoed sequence id
        :param result: the decoded result
        :return dict: a successful V1-shaped response
        """
        return {"id": seq, "_cmd": cmd, "code": 0, "msg": "success", "result": result}

    @staticmethod
    def _bits(*on: int) -> List[bool]:
        """
        :param on: channels that are set
        :return list: the 17 sensor channels
        """
        return [channel in on for channel in range(17)]

    @staticmethod
    def _slot_sensors(insert: bool = False, empty: bool = False, buf_rst: bool = False,
                      buf_back: bool = False) -> Dict[str, bool]:
        """
        :return dict: one slot's named sensor signals
        """
        return {"insert": insert, "empty": empty, "buf_rst": buf_rst, "buf_back": buf_back}

    @staticmethod
    def _filament(**fields: Any) -> Dict[str, Any]:
        """
        :param fields: values other than the empty-tag defaults
        :return dict: a whole filament-info result
        """
        expected: Dict[str, Any] = {
            "index": 0, "version": 0, "sku": "", "type": "", "brand": "",
            "color": [0, 0, 0], "colors_rgba": [], "rfid": 0, "diameter": 0.0,
            "total_length": 0, "length": 0, "icon_type": 0,
            "extruder_temp": {}, "hotbed_temp": {}, "raw": {}}
        expected.update(fields)
        return expected

    # GET_SENSOR_STATE: four sensors per slot (insert, empty, buf_rst,
    # buf_back), then the shared buffer-feed sensor at channel 16.

    def test_decode_slot_bit_offsets(self):
        mask = (1 << 3) | (1 << 5) | (1 << 8) | (1 << 14) | (1 << 16)

        ret, logs = self._convert(73, 1, Ace2Wire.message((1, mask)))

        assert ret == self._ok(73, 1, {
            "sensor_bitmask": 82216, "sensors": self._bits(3, 5, 8, 14, 16),
            "slot_sensors": [self._slot_sensors(buf_back=True), self._slot_sensors(empty=True),
                             self._slot_sensors(insert=True), self._slot_sensors(buf_rst=True)],
            "buf_feed": True})
        assert logs == []

    def test_decode_all_clear(self):
        ret, logs = self._convert(73, 1, bytes([0x08, 0x00]))

        assert ret == self._ok(73, 1, {
            "sensor_bitmask": 0, "sensors": [False] * 17,
            "slot_sensors": [self._slot_sensors()] * 4, "buf_feed": False})
        assert logs == []

    def test_decode_keeps_raw_sensor_list(self):
        ret, logs = self._convert(73, 1, Ace2Wire.message((1, 1 << 16)))

        assert ret == self._ok(73, 1, {
            "sensor_bitmask": 65536, "sensors": self._bits(16),
            "slot_sensors": [self._slot_sensors()] * 4, "buf_feed": True})
        assert logs == []

    def test_get_sensor_state_decodes_bitmask_not_error(self):
        # 70928, a mask read from a live unit: channels 4, 8, 10, 12 and 16.
        ret, logs = self._convert(73, 9, Ace2Wire.message((1, 70928)))

        assert ret == self._ok(73, 9, {
            "sensor_bitmask": 70928, "sensors": self._bits(4, 8, 10, 12, 16),
            "slot_sensors": [self._slot_sensors(), self._slot_sensors(insert=True),
                             self._slot_sensors(insert=True, buf_rst=True),
                             self._slot_sensors(insert=True)],
            "buf_feed": True})
        assert logs == []

    def test_get_sensor_state_zero_mask_all_false(self):
        ret, logs = self._convert(73, 9, bytes([0x08, 0x00]))

        assert ret == self._ok(73, 9, {
            "sensor_bitmask": 0, "sensors": [False] * 17,
            "slot_sensors": [self._slot_sensors()] * 4, "buf_feed": False})
        assert logs == []

    def test_get_sensor_state_individual_bits(self):
        ret, logs = self._convert(73, 9, bytes([0x08, 0x11]))

        assert ret == self._ok(73, 9, {
            "sensor_bitmask": 17, "sensors": self._bits(0, 4),
            "slot_sensors": [self._slot_sensors(insert=True), self._slot_sensors(insert=True),
                             self._slot_sensors(), self._slot_sensors()],
            "buf_feed": False})
        assert logs == []

    def test_get_sensor_state_non_int_mask_reads_as_zero(self):
        # Field 1 arriving length-delimited is no bitmask: every channel off.
        ret, logs = self._convert(73, 9, bytes([0x0A, 0x01, 0xFF]))

        assert ret == self._ok(73, 9, {
            "sensor_bitmask": 0, "sensors": [False] * 17,
            "slot_sensors": [self._slot_sensors()] * 4, "buf_feed": False})
        assert logs == []

    # GET_STATUS, decoded by _decode_status.

    def test_busy_slot_identified_and_dryer(self):
        payload = (Ace2Wire.message((9, bytes([0x08, 0x01, 0x10, 0x02])),
                                    (9, bytes([0x08, 0x00, 0x10, 0x00])))
                   + Ace2Wire.message((2, Ace2Wire.message((1, 2), (2, 60), (3, 3600),
                                                           (4, 1800)))))
        payload += Ace2Wire.message((3, 25), (4, 40), (5, 3), (7, 9), (8, 12))

        ret, logs = self._convert(6, 4, payload)

        assert ret == self._ok(6, 4, {
            "status": "busy",
            "dryer_status": {"status": "keeping", "target_temp": 60, "duration": 3600,
                             "remain_time": 1800},
            "temp": 25, "humidity": 40, "enable_rfid": 1, "fan_speed": 0,
            "feed_assist_count": 9, "cont_assist_time": 12.0,
            "slots": [ace2_status_slot(0, "ready", "feeding", rfid=2),
                      ace2_status_slot(1, "empty", "ready"), ace2_status_slot(2),
                      ace2_status_slot(3)]})
        assert isinstance(ret["result"]["cont_assist_time"], float)
        assert logs == []

    def test_ready_when_no_busy_slot_and_rfid_disabled(self):
        # A ready slot holding filament of unknown type; no RFID field.
        ret, logs = self._convert(6, 4, Ace2Wire.message((9, bytes([0x08, 0x00, 0x10, 0x01]))))

        assert ret == self._ok(6, 4, {
            "status": "ready",
            "dryer_status": {"status": "stop", "target_temp": 0, "duration": 0,
                             "remain_time": 0},
            "temp": 0, "humidity": 0, "enable_rfid": 0, "fan_speed": 0,
            "feed_assist_count": 0, "cont_assist_time": 0.0,
            "slots": [ace2_status_slot(0, "ready", "ready"), ace2_status_slot(1),
                      ace2_status_slot(2), ace2_status_slot(3)]})
        assert logs == []

    def test_non_message_slot_and_dryer_entries_skipped(self):
        # Fields 9 and 2 arriving as varints are not slot or dryer messages.
        ret, logs = self._convert(6, 4, Ace2Wire.message((9, 5), (2, 5)))

        assert ret == self._ok(6, 4, {
            "status": "ready",
            "dryer_status": {"status": "stop", "target_temp": 0, "duration": 0,
                             "remain_time": 0},
            "temp": 0, "humidity": 0, "enable_rfid": 0, "fan_speed": 0,
            "feed_assist_count": 0, "cont_assist_time": 0.0,
            "slots": [ace2_status_slot(0), ace2_status_slot(1), ace2_status_slot(2),
                      ace2_status_slot(3)]})
        assert logs == []

    def test_empty_payload_short_circuits(self):
        ret, logs = self._convert(7, 3, b"")

        assert ret == {"id": 3, "_cmd": 7, "code": 0, "msg": "success", "result": {}}
        assert logs == []

    def test_decode_failure_is_logged_and_returns_default(self):
        logger = AceLogger()

        with capture_log("AFC_ACE2") as module_log:
            # Text instead of bytes: indexing yields str, which the varint
            # decoder cannot mask.
            ret = v2_response_to_v1(7, 5, "\x08\x05", logger)

        assert ret == {"id": 5, "_cmd": 7, "code": 0, "msg": "success", "result": {}}
        assert logger.messages == [
            ("debug", "ACE2 protobuf decode failure cmd=7: unsupported operand type(s) "
                      "for &: 'str' and 'int'")]
        assert module_log.messages == []

    def test_decode_failure_without_logger_uses_module_logger(self):
        ret, logs = self._convert(13, 5, "\x08")

        assert ret == {"id": 5, "_cmd": 13, "code": 0, "msg": "success", "result": {}}
        assert logs == [("debug", "ACE2 protobuf decode failure cmd=13: unsupported "
                                  "operand type(s) for &: 'str' and 'int'")]

    def test_discover_device(self):
        ret, logs = self._convert(0, 1, Ace2Wire.message((1, 11), (2, 22), (3, 33)))

        assert ret == self._ok(0, 1, {"uid1": 11, "uid2": 22, "uid3": 33})
        assert logs == []

    def test_get_info(self):
        ret, logs = self._convert(7, 1, Ace2Wire.message((1, "v1.1.31"), (2, "boot9")))

        assert ret == self._ok(7, 1, {"model": "ACE 2 Pro", "firmware": "v1.1.31",
                                      "boot_version": "boot9"})
        assert logs == []

    def test_get_info_surfaces_extra_fields(self):
        ret, logs = self._convert(7, 1, Ace2Wire.message((1, "v1"), (5, b"AB"), (3, 42)))

        assert ret == self._ok(7, 1, {"model": "ACE 2 Pro", "firmware": "v1",
                                      "boot_version": "", "field3": 42, "field5": b"AB"})
        assert list(ret["result"]) == ["model", "firmware", "boot_version", "field3", "field5"]
        assert logs == []

    def test_get_feed_info(self):
        # A varint field 1 is not a FeedInfo message and is skipped.
        payload = Ace2Wire.message((1, Ace2Wire.message((1, 100), (2, 200), (3, 300))),
                                   (1, 5), (4, 0))

        ret, logs = self._convert(76, 1, payload)

        assert ret == self._ok(76, 1, {
            "feed_info": [{"steps": 100, "length": 200, "decoder": 300}],
            "raw_fields": [1, 4]})
        assert logs == []

    def test_mfrc522_reg_read_masks_low_byte(self):
        ret, logs = self._convert(0x50, 1, Ace2Wire.message((1, 0x1FF)))

        assert ret == self._ok(0x50, 1, {"val": 0xFF})
        assert logs == []

    def test_filament_info_full(self):
        payload = Ace2Wire.message(
            (1, 2), (3, "SKU9"), (4, "PLA"), (5, Ace2Wire.message((1, 0x11223344))),
            (8, 175), (11, 330000), (6, Ace2Wire.message((1, 190), (2, 230))),
            (7, Ace2Wire.message((1, 55), (2, 65))))

        ret, logs = self._convert(13, 1, payload)

        assert ret == self._ok(13, 1, self._filament(
            index=2, sku="SKU9", type="PLA", color=[0x11, 0x22, 0x33],
            colors_rgba=[0x11223344], rfid=2,
            diameter=1.75, total_length=330000, extruder_temp={"min": 190, "max": 230},
            hotbed_temp={"min": 55, "max": 65},
            raw={1: 2, 3: "'SKU9'", 4: "'PLA'", 5: "hex:08c4e6888901", 6: "hex:08be0110e601",
                 7: "hex:08371041", 8: 175, 11: 330000}))
        assert logs == []

    def test_filament_info_every_colour_and_fields_9_and_10(self):
        # Field 5 repeats once per colour of a multi-colour spool.
        payload = Ace2Wire.message(
            (2, 0x0303), (3, "B:eSUN"), (4, "PLA Plus"),
            (5, Ace2Wire.message((1, 0xB87333FF))), (5, Ace2Wire.message((1, 0x50C878FF))),
            (9, 0x047B1F31), (10, (7 << 24) | 0xC92A81))

        result = self._convert(13, 1, payload)[0]["result"]

        assert result["colors_rgba"] == [0xB87333FF, 0x50C878FF]
        assert result["color"] == [0xB8, 0x73, 0x33]
        assert (result["length"], result["icon_type"]) == (0x047B1F31, 0x07C92A81)

    def test_filament_identify_no_type_no_color(self):
        # No type: not identified. A varint colour is skipped and an all-zero
        # temperature range reads as unset.
        payload = Ace2Wire.message((1, 0), (5, 9), (6, Ace2Wire.message((1, 0))))

        ret, logs = self._convert(68, 1, payload)

        assert ret == self._ok(68, 1, self._filament(raw={1: 0, 5: 9, 6: "hex:0800"}))
        assert logs == []

    def test_filament_info_temp_range_non_message_skipped(self):
        ret, logs = self._convert(13, 1, Ace2Wire.message((4, "PETG"), (6, 5)))

        assert ret == self._ok(13, 1, self._filament(type="PETG", rfid=2,
                                                     raw={4: "'PETG'", 6: 5}))
        assert logs == []

    def test_filament_info_temp_range_half_set_is_kept(self):
        # Only a nozzle minimum, only a bed maximum: either one keeps the range.
        payload = Ace2Wire.message((6, Ace2Wire.message((1, 190))),
                                   (7, Ace2Wire.message((2, 65))))

        ret, logs = self._convert(13, 1, payload)

        assert ret == self._ok(13, 1, self._filament(
            extruder_temp={"min": 190, "max": 0}, hotbed_temp={"min": 0, "max": 65},
            raw={6: "hex:08be01", 7: "hex:1041"}))
        assert logs == []

    def test_identify_reply_surfaces_tag_version(self):
        payload = Ace2Wire.message((1, 1), (2, 0x0102), (3, "SM0123ABCD"), (4, "PLA Basic"))

        ret, logs = self._convert(68, 5, payload)

        assert ret == self._ok(68, 5, self._filament(
            index=1, version=258, sku="SM0123ABCD", type="PLA Basic", rfid=2,
            raw={1: 1, 2: 258, 3: "'SM0123ABCD'", 4: "'PLA Basic'"}))
        assert logs == []

    def test_material_info_non_message_name_entry_skipped(self):
        ret, logs = self._convert(16, 1, Ace2Wire.message((1, 1), (2, 7)))

        assert ret == self._ok(16, 1, {"index": 1, "material_name": "", "status": 0,
                                       "raw": {1: 1, 2: 7}})
        assert logs == []

    def test_get_material_info_decode_extracts_name(self):
        # The name sits in a nested message: field 2 -> field 1.
        name = "S0395MB251230046650C3"

        ret, logs = self._convert(16, 5, Ace2Wire.message((1, 0),
                                                          (2, Ace2Wire.message((1, name)))))

        assert ret == self._ok(16, 5, {
            "index": 0, "material_name": name, "status": 0,
            "raw": {1: 0, 2: "hex:0a15" + name.encode("ascii").hex()}})
        assert logs == []

    def test_get_material_info_decode_with_status_and_slot(self):
        payload = Ace2Wire.message((1, 3), (2, Ace2Wire.message((1, "PETG"))), (3, 1))

        ret, logs = self._convert(16, 5, payload)

        assert ret == self._ok(16, 5, {"index": 3, "material_name": "PETG", "status": 1,
                                       "raw": {1: 3, 2: "hex:0a0450455447", 3: 1}})
        assert logs == []

    def test_get_material_info_first_name_entry_wins(self):
        payload = Ace2Wire.message((2, Ace2Wire.message((1, "AB"))),
                                   (2, Ace2Wire.message((1, "CD"))))

        ret, logs = self._convert(16, 5, payload)

        assert ret["result"]["material_name"] == "AB"
        assert ret["result"]["raw"] == {2: ["hex:0a024142", "hex:0a024344"]}
        assert logs == []

    def test_get_material_info_empty_name(self):
        ret, logs = self._convert(16, 5, bytes([0x08, 0x01]))

        assert ret == self._ok(16, 5, {"index": 1, "material_name": "", "status": 0,
                                       "raw": {1: 1}})
        assert logs == []

    def test_get_temp_decode_maps_all_channels_varint(self):
        payload = Ace2Wire.message((1, 21), (2, 22), (3, 23), (4, 24), (5, 25), (6, 40))

        ret, logs = self._convert(64, 3, payload)

        assert ret == self._ok(64, 3, {"box1_temp": 21, "box2_temp": 22, "ptc1_temp": 23,
                                       "ptc2_temp": 24, "env_temp": 25, "env_humidity": 40})
        assert logs == []

    def test_get_temp_decode_float_channels(self):
        payload = b"".join(Ace2Wire.fixed32(num, value) for num, value in (
            (1, 30.5), (2, 31.5), (3, 55.0), (4, 60.0), (5, 24.25), (6, 41.5)))

        ret, logs = self._convert(64, 1, payload)

        assert ret == self._ok(64, 1, {"box1_temp": 30.5, "box2_temp": 31.5, "ptc1_temp": 55.0,
                                       "ptc2_temp": 60.0, "env_temp": 24.25,
                                       "env_humidity": 41.5})
        assert logs == []

    def test_get_temp_missing_channels_default_zero(self):
        ret, logs = self._convert(64, 1, Ace2Wire.message((1, 27)))

        assert ret == self._ok(64, 1, {"box1_temp": 27, "box2_temp": 0.0, "ptc1_temp": 0.0,
                                       "ptc2_temp": 0.0, "env_temp": 0.0,
                                       "env_humidity": 0.0})
        assert logs == []

    def test_unmapped_opcode_surfaces_raw_fields(self):
        ret, logs = self._convert(20, 11, Ace2Wire.message((1, 0), (5, 99)))

        assert ret == self._ok(20, 11, {"raw_fields": {1: 0, 5: 99}})
        assert logs == []

    def test_non_error_opcode_does_not_extract_field1_as_error(self):
        # Outside the feed family field 1 is data, not a status code.
        ret, logs = self._convert(20, 11, Ace2Wire.message((1, 400)))

        assert ret == self._ok(20, 11, {"raw_fields": {1: 400}})
        assert logs == []

    @pytest.mark.parametrize("cmd", [8, 9, 10])
    def test_feed_family_opcode_still_extracts_error_code(self, cmd):
        ret, logs = self._convert(cmd, 11, bytes([0x08, 0x02]))

        assert ret == {"id": 11, "_cmd": cmd, "code": 2, "msg": "error_2",
                       "result": {"raw_fields": {1: 2}}}
        assert logs == []
        # A clean ack (field 1 = 0) is not an error.
        ok, ok_logs = self._convert(cmd, 11, bytes([0x08, 0x00]))
        assert ok == self._ok(cmd, 11, {"raw_fields": {1: 0}})
        assert ok_logs == []

    def test_feed_family_non_integer_field1_is_not_an_error(self):
        ret, logs = self._convert(8, 11, bytes([0x0A, 0x01, 0x02]))

        assert ret == self._ok(8, 11, {"raw_fields": {1: "hex:02"}})
        assert logs == []

    def test_unmapped_opcode_empty_payload_no_raw_fields(self):
        ret, logs = self._convert(20, 11, b"")

        assert ret == self._ok(20, 11, {})
        assert logs == []


class TestDecodeFrames:
    @staticmethod
    def _decode(buffer: bytearray, logger: Optional[AceLogger] = None
                ) -> Tuple[List[Dict[str, Any]], List[Tuple[str, str]]]:
        """
        :param buffer: received bytes, consumed in place
        :param logger: logger handed to decode_frames, None for the module's
        :return tuple: (the decoded responses, the "AFC_ACE2" log lines written)
        """
        with capture_log("AFC_ACE2") as log:
            results = decode_frames(buffer, logger)
        return results, log.messages

    @staticmethod
    def _temp(seq: int, box1: int) -> Dict[str, Any]:
        """
        :param seq: echoed sequence id
        :param box1: the only channel sent
        :return dict: the decoded GET_TEMP reply
        """
        return {"id": seq, "_cmd": 64, "code": 0, "msg": "success",
                "result": {"box1_temp": box1, "box2_temp": 0.0, "ptc1_temp": 0.0,
                           "ptc2_temp": 0.0, "env_temp": 0.0, "env_humidity": 0.0}}

    def test_short_buffer_returns_empty(self):
        # Nine bytes with no preamble: without the length guard the
        # no-preamble path would clear the buffer.
        buf = bytearray(b"\x11" * 9)

        assert self._decode(buf) == ([], [])
        assert buf == bytearray(b"\x11" * 9)

    def test_no_preamble_ending_in_ff_keeps_last_byte(self):
        # The trailing FF may be the first half of the next preamble.
        buf = bytearray(b"\x11" * 9 + b"\xff")

        assert self._decode(buf) == ([], [])
        assert buf == bytearray(b"\xff")

    def test_no_preamble_clears_buffer(self):
        buf = bytearray(b"\x11" * 10)

        assert self._decode(buf) == ([], [])
        assert buf == bytearray()

    def test_leading_garbage_before_preamble_is_dropped(self):
        buf = bytearray(b"\x00\x00" + Ace2Wire.reply(3, 64, bytes([0x08, 0x14])))

        assert self._decode(buf) == ([self._temp(3, 20)], [])
        assert buf == bytearray()

    def test_preamble_then_too_short_header_breaks(self):
        buf = bytearray(b"\x00" * 8 + b"\xff\xaa")

        assert self._decode(buf) == ([], [])
        assert buf == bytearray(b"\xff\xaa")

    def test_oversize_payload_len_resyncs(self):
        # A length byte of 101 cannot be a real frame: skip the preamble and
        # rescan, leaving eight bytes, too few for another frame.
        buf = bytearray(b"\xff\xaa" + bytes([0x80, 0x00, 0x00, 0x40, 101]) + b"\x00" * 3)

        assert self._decode(buf) == ([], [])
        assert buf == bytearray(bytes([0x80, 0x00, 0x00, 0x40, 101]) + b"\x00" * 3)

    def test_incomplete_frame_is_retained(self):
        # The header promises five payload bytes; three bytes follow it.
        partial = b"\xff\xaa" + bytes([0x80, 0x00, 0x00, 0x40, 0x05]) + b"\x00" * 3
        buf = bytearray(partial)

        assert self._decode(buf) == ([], [])
        assert buf == bytearray(partial)

    def test_bad_end_marker_resyncs(self):
        frame = bytearray(Ace2Wire.reply(3, 64, bytes([0x08, 0x14])))
        frame[-1] = 0x00
        good = Ace2Wire.reply(4, 64, bytes([0x08, 0x15]))
        buf = frame + bytearray(good)

        # The bad frame is skipped and the next frame still decodes.
        assert self._decode(buf) == ([self._temp(4, 21)], [])
        assert buf == bytearray()

    def test_crc_mismatch_is_dropped_and_logged(self):
        logger = AceLogger()
        # A complete frame hides in the bad frame's payload; only dropping the
        # whole bad frame, not resyncing past its preamble, keeps it hidden.
        inner = Ace2Wire.reply(9, 64, bytes([0x08, 0x16]))
        frame = bytearray(Ace2Wire.reply(3, 64, inner))
        frame[-3] ^= 0xFF
        buf = frame + bytearray(Ace2Wire.reply(4, 64, bytes([0x08, 0x15])))

        assert self._decode(buf, logger) == ([self._temp(4, 21)], [])
        assert logger.messages == [("debug", "ACE2 CRC mismatch, dropping frame")]
        assert buf == bytearray()

    def test_crc_mismatch_without_logger_uses_module_logger(self):
        frame = bytearray(Ace2Wire.reply(3, 64, bytes([0x08, 0x14])))
        frame[10] ^= 0xFF

        assert self._decode(frame) == ([], [("debug", "ACE2 CRC mismatch, dropping frame")])
        assert frame == bytearray()

    def test_request_frame_is_skipped(self):
        # A well-formed request with no response flag is consumed, not returned.
        buf = bytearray(Ace2Wire.frame(3, 6) + Ace2Wire.reply(5, 64, bytes([0x08, 0x16])))

        assert self._decode(buf) == ([self._temp(5, 22)], [])
        assert buf == bytearray()

    def test_valid_response_frame_decoded(self):
        buf = bytearray(Ace2Wire.reply(7, 64, bytes([0x08, 0x15])))

        assert self._decode(buf) == ([self._temp(7, 21)], [])
        assert buf == bytearray()

    def test_two_frames_decoded_in_order(self):
        buf = bytearray(Ace2Wire.reply(1, 64, bytes([0x08, 0x0A]))
                        + Ace2Wire.reply(0x0102, 64, bytes([0x08, 0x14])))

        assert self._decode(buf) == ([self._temp(1, 10), self._temp(258, 20)], [])
        assert buf == bytearray()
