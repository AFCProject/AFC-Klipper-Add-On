"""Unit tests for lib/src/afc_lib/unit/ace/v1/protocol.py."""

from __future__ import annotations

from afc_lib.unit.ace.v1 import crc16_ccitt_reflected


class TestCrc16CcittReflected:
    def test_empty_is_init_value(self):
        assert crc16_ccitt_reflected(b"") == 0xFFFF

    def test_known_check_vector(self):
        # The published CRC-16/MCRF4XX check value for "123456789".
        assert crc16_ccitt_reflected(b"123456789") == 0x6F91
