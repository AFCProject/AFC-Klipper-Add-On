# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# This file includes an implementation of ACE2 commands adapted from the multiACE project. https://github.com/decay71/multiace
# Originally authored by decay71 and licensed under the GNU General Public License v3.0.
# Full license text available at: https://www.gnu.org/licenses/gpl-3.0.html
from __future__ import annotations

import struct
from typing import Any, Dict, List, Tuple, Union


def pb_varint(value: int) -> bytes:
    """
    Encode an unsigned integer as a protobuf base-128 varint.

    :param value: Non-negative integer to encode.
    :return bytes: Bytes containing the varint encoding.
    """
    r = bytearray()
    value = int(value)
    if value < 0:
        # A negative slot/length/speed would silently truncate to a bogus small
        # positive (7-bit mask), sending the unit a wrong motion parameter with
        # no diagnostic. Reject it instead.
        error_str = f"pb_varint cannot encode negative value {value}"
        raise ValueError(error_str)
    while value > 0x7F:
        r.append((value & 0x7F) | 0x80)
        value >>= 7
    r.append(value & 0x7F)
    return bytes(r)

def pb_uint32(field: int, value: int) -> bytes:
    """
    Encode a protobuf varint field (wire type 0) with a uint32 value.

    :param field: Protobuf field number.
    :param value: Integer value to encode.
    :return bytes: Bytes containing the tag and varint-encoded value.
    """
    return pb_varint((field << 3) | 0) + pb_varint(int(value))

def pb_bool(field: int, value: Any) -> bytes:
    """
    Encode a protobuf varint field (wire type 0) with a boolean value.

    :param field: Protobuf field number.
    :param value: Truthy value encoded as 1, falsy as 0.
    :return bytes: Bytes containing the tag and varint-encoded boolean.
    """
    return pb_varint((field << 3) | 0) + pb_varint(1 if value else 0)

def pb_string(field: int, text: Union[str, bytes]) -> bytes:
    """
    Encode a protobuf length-delimited field (wire type 2) with a UTF-8 string.

    :param field: Protobuf field number.
    :param text: str (UTF-8 encoded) or bytes-like value.
    :return bytes: Bytes containing the tag, length varint, and the raw bytes.
    """
    data = text.encode('utf-8') if isinstance(text, str) else bytes(text)
    return pb_varint((field << 3) | 2) + pb_varint(len(data)) + data

# protobuf decode helpers
def pb_decode_varint(data: Union[bytes, bytearray], pos: int) -> Tuple[int, int]:
    """
    Decode a single base-128 varint from a buffer at a given offset.

    :param data: Bytes-like buffer to read from.
    :param pos: Index at which to start decoding.
    :return Tuple[int, int]: Tuple of (decoded integer, index past the varint).
    """
    result, shift = 0, 0
    while pos < len(data):
        b = data[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
    return result, pos

def pb_decode(data: Union[bytes, bytearray]) -> Dict[int, List[Tuple[int, Any]]]:
    """
    Decode a protobuf message into a mapping of field number to entries.

    Supports varint (0), 64-bit (1), length-delimited (2) and 32-bit (5) wire
    types; decoding stops on an unsupported wire type or truncated data.

    :param data: Raw protobuf-encoded bytes.
    :return dict: Dict mapping each field number to a list of
                  `(wire_type, value)` tuples in the order they appeared.
    """
    fields: Dict[int, Any] = {}
    pos = 0
    val: Any
    while pos < len(data):
        tag, pos = pb_decode_varint(data, pos)
        fnum, wtype = tag >> 3, tag & 7
        if wtype == 0:
            val, pos = pb_decode_varint(data, pos)
        elif wtype == 1:
            if pos + 8 > len(data):
                break
            val = struct.unpack_from('<d', data, pos)[0]
            pos += 8
        elif wtype == 2:
            ln, pos = pb_decode_varint(data, pos)
            val = bytes(data[pos:pos + ln])
            pos += ln
        elif wtype == 5:
            if pos + 4 > len(data):
                break
            val = struct.unpack_from('<f', data, pos)[0]
            pos += 4
        else:
            break
        fields.setdefault(fnum, []).append((wtype, val))
    return fields

def _fval(fields: Dict[int, List[Tuple[int, Any]]], num: int, default: Any = 0) -> Any:
    """
    Return the value of the first entry for a protobuf field.

    :param fields: Decoded fields mapping from :func:`pb_decode`.
    :param num: Field number to look up.
    :param default: Value returned when the field is absent.
    :return Any: The field's first value, or `default` if not present.
    """
    return fields.get(num, [(0, default)])[0][1]

def _fstr(fields: Dict[int, List[Tuple[int, Any]]], num: int, default: str = '') -> str:
    """
    Return a decoded string for the first entry of a length-delimited field.

    :param fields: Decoded fields mapping from :func:`pb_decode`.
    :param num: Field number to look up.
    :param default: Value returned when the field is not bytes.
    :return str: UTF-8 decoded string, a hex string if decoding fails, or
             `default` when the field value is not bytes.
    """
    val = fields.get(num, [(2, b'')])[0][1]
    if isinstance(val, bytes):
        try:
            return val.decode('utf-8')
        except UnicodeDecodeError:
            return val.hex()
    return default

def dump_fields(fields: Dict[int, List[Tuple[int, Any]]]) -> Dict[int, Any]:
    """
    Render a pb_decode field map into a readable diagnostic mapping, for
    raw-dump commands. field number -> decoded entry (int, float, printable
    'string', or 'hex:..' for binary / nested data).

    :param fields: Decoded fields mapping from :func:`pb_decode`.
    :return Dict[int, Any]: Dict of field number -> value (or list when a field repeats).
    """
    out = {}
    for fnum in sorted(fields):
        entries = []
        for wtype, val in fields[fnum]:
            if wtype == 0:
                entries.append(val)
            elif wtype in (1, 5):
                entries.append(round(float(val), 4))
            elif isinstance(val, (bytes, bytearray)):
                try:
                    s = val.decode('utf-8')
                    entries.append(repr(s) if s.isprintable() else 'hex:' + val.hex())
                except Exception:
                    entries.append('hex:' + val.hex())
            else:
                entries.append(val)
        out[fnum] = entries if len(entries) > 1 else entries[0]
    return out
