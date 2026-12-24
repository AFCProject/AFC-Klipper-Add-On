# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# This file includes an implementation of ACE commands adapted from the Kobra-S1/ACEPRO project. https://github.com/Kobra-S1/ACEPRO
# Originally authored by Kobra-S1 and licensed under the GNU General Public License v3.0.
# Full license text available at: https://www.gnu.org/licenses/gpl-3.0.html
from __future__ import annotations

# ACE V1 serial wire protocol: JSON-RPC over USB serial in binary frames with
# CRC-16/CCITT (reflected):
#   [0xFF 0xAA][len_le16][json][crc_le16][0xFE]
FRAME_HEADER = b'\xff\xaa'
FRAME_FOOTER = b'\xfe'
MAX_PAYLOAD_SIZE = 1024


def crc16_ccitt_reflected(data: bytes) -> int:
    """
    Calculate CRC-16/CCITT-FALSE (reflected) checksum.

    Compatible with ACEPRO's _calc_crc implementation.
    Uses polynomial 0x8408 (bit-reflected 0x1021).

    :param data: Bytes to checksum.
    :return int: 16-bit CRC value.
    """
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0x8408
            else:
                crc >>= 1
    return crc & 0xFFFF
