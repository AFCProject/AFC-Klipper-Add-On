"""Unit tests for lib/src/afc_lib/unit/ace/v2/protobuf.py."""
from __future__ import annotations

import pytest

from afc_lib.unit.ace.v2 import (
    dump_fields, pb_bool, pb_decode, pb_decode_varint, pb_string, pb_varint, _fstr, _fval,
)
from tests.ace_helpers import Ace2Wire


class TestPbVarint:
    def test_single_byte(self):
        assert pb_varint(0x7F) == b"\x7f"

    def test_multi_byte(self):
        # 300 = 0b10_0101100: low seven bits with the continuation bit, then 2.
        assert pb_varint(300) == bytes([0xAC, 0x02])
        # 0x80 is the first value that needs a second byte.
        assert pb_varint(0x80) == bytes([0x80, 0x01])

    def test_zero(self):
        assert pb_varint(0) == b"\x00"

    def test_negative_rejected(self):
        with pytest.raises(ValueError) as excinfo:
            pb_varint(-1)

        assert str(excinfo.value) == "pb_varint cannot encode negative value -1"


class TestPbBool:
    def test_truthy_encodes_one(self):
        # Field 2, wire type 0: tag 0x10.
        assert pb_bool(2, True) == bytes([0x10, 0x01])
        assert pb_bool(2, "yes") == bytes([0x10, 0x01])

    def test_falsy_encodes_zero(self):
        assert pb_bool(2, 0) == bytes([0x10, 0x00])
        assert pb_bool(2, None) == bytes([0x10, 0x00])


class TestPbString:
    def test_pb_string_encodes_tag_len_and_bytes(self):
        # Field 2, wire type 2: tag 0x12; length 2; then the text.
        assert pb_string(2, "AB") == bytes([0x12, 0x02]) + b"AB"
        # The length counts UTF-8 bytes, not characters.
        assert pb_string(2, "hé") == bytes([0x12, 0x03, 0x68, 0xC3, 0xA9])
        # A length past 127 takes a two-byte varint.
        assert pb_string(1, "x" * 130) == bytes([0x0A, 0x82, 0x01]) + b"x" * 130

    def test_pb_string_accepts_bytes(self):
        assert pb_string(1, b"\x01\x02") == bytes([0x0A, 0x02, 0x01, 0x02])
        assert pb_string(1, bytearray(b"\x03")) == bytes([0x0A, 0x01, 0x03])

    def test_pb_string_roundtrips_through_pb_decode(self):
        assert pb_decode(pb_string(2, "hello")) == {2: [(2, b"hello")]}


class TestPbDecodeVarint:
    def test_multi_byte(self):
        assert pb_decode_varint(bytes([0xAC, 0x02]), 0) == (300, 2)
        # Decoding starts at pos and stops after the varint's last byte.
        assert pb_decode_varint(bytes([0x00, 0xAC, 0x02, 0x05]), 1) == (300, 3)

    def test_truncated_continuation_returns_partial(self):
        # The last byte still has its continuation bit: the loop runs out of
        # data and returns what it has, with pos at the end.
        assert pb_decode_varint(bytes([0x85]), 0) == (5, 1)
        assert pb_decode_varint(b"", 0) == (0, 0)


class TestPbDecode:
    def test_varint_field(self):
        assert pb_decode(bytes([0x08, 0x05])) == {1: [(0, 5)]}

    def test_double_field(self):
        assert pb_decode(Ace2Wire.fixed64(1, 2.5)) == {1: [(1, 2.5)]}

    def test_double_truncated_breaks(self):
        # Field 2 decodes; the double after it has two of its eight bytes, so
        # decoding stops and drops it.
        assert pb_decode(bytes([0x10, 0x07, 0x09, 0x00, 0x00])) == {2: [(0, 7)]}

    def test_length_delimited_field(self):
        assert pb_decode(bytes([0x12, 0x02]) + b"AB") == {2: [(2, b"AB")]}

    def test_float_field(self):
        assert pb_decode(Ace2Wire.fixed32(3, 1.5)) == {3: [(5, 1.5)]}

    def test_float_truncated_breaks(self):
        assert pb_decode(bytes([0x10, 0x07, 0x1D, 0x00])) == {2: [(0, 7)]}

    def test_unsupported_wire_type_breaks(self):
        # Wire type 3 (start group) is not supported: decoding stops there and
        # a later valid field is not reached.
        assert pb_decode(bytes([0x0B, 0x00, 0x10, 0x07])) == {}

    def test_repeated_field_kept_in_order(self):
        assert pb_decode(bytes([0x08, 0x07, 0x08, 0x08])) == {1: [(0, 7), (0, 8)]}


class TestFval:
    def test_present(self):
        assert _fval({1: [(0, 42)]}, 1) == 42
        # A repeated field reads its first value.
        assert _fval({1: [(0, 42), (0, 43)]}, 1) == 42

    def test_absent_returns_default(self):
        assert _fval({}, 1, default=99) == 99
        assert _fval({2: [(0, 5)]}, 1) == 0


class TestFstr:
    def test_utf8_decode(self):
        assert _fstr({1: [(2, b"hi")]}, 1) == "hi"

    def test_invalid_utf8_falls_back_to_hex(self):
        assert _fstr({1: [(2, b"\xff\xfe")]}, 1) == "fffe"

    def test_non_bytes_returns_default(self):
        # A varint value under the field number is not bytes: the default.
        assert _fstr({1: [(0, 5)]}, 1, default="d") == "d"
        assert _fstr({1: [(0, 5)]}, 1) == ""

    def test_absent_field_reads_empty_not_default(self):
        # An absent field reads as empty bytes, which decode to "", so the
        # default only stands in for a non-bytes value.
        assert _fstr({}, 1, default="d") == ""


class TestDumpFields:
    def test_varint_scalar(self):
        assert dump_fields({1: [(0, 5)]}) == {1: 5}
        # Fields come out in field-number order.
        assert list(dump_fields({3: [(0, 1)], 1: [(0, 2)]})) == [1, 3]

    def test_float_is_rounded(self):
        assert dump_fields({1: [(5, 1.234567)], 2: [(1, 2.718281)]}) == {1: 1.2346, 2: 2.7183}

    def test_printable_bytes_repr(self):
        assert dump_fields({1: [(2, b"AB")]}) == {1: "'AB'"}

    def test_nonprintable_bytes_hex(self):
        # Valid UTF-8 that is not printable is shown as hex.
        assert dump_fields({1: [(2, b"\x01\x02")]}) == {1: "hex:0102"}

    def test_invalid_utf8_bytes_hex(self):
        assert dump_fields({1: [(2, b"\xff\xfe")]}) == {1: "hex:fffe"}

    def test_non_bytes_wire2_falls_through_to_else(self):
        assert dump_fields({1: [(2, 123)]}) == {1: 123}

    def test_repeated_field_becomes_list(self):
        assert dump_fields({1: [(0, 1), (0, 2)]}) == {1: [1, 2]}
