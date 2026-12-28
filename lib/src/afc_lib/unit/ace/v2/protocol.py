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

import logging
from typing import Any, Dict, List, Optional, Tuple, Union

from afc_lib.unit.ace.v2.protobuf import (_fstr, _fval, dump_fields, pb_bool, pb_decode,
                                          pb_string, pb_uint32)

_logger = logging.getLogger("AFC_ACE2")

# V2 wire protocol (adapted from multiACE, decay71/multiace, GPL-3.0)
# Frame: PREAMBLE(2) | flags(1) | seq(2 LE) | cmd(1) | payLen(1) | payload |
#        CRC16(2 LE) | END_MARKER(1)
PREAMBLE = b'\xFF\xAA'
END_MARKER = 0xFE
FLAG_REQUEST = 0x00
FLAG_RESPONSE = 0x80
# ACE2 firmware encoder-per-mm scale: the feed-check expects
# encoder_reading = commanded_mm * 1.2342. Used to validate SET_FEED_CHECK
# params and report slip.
ACE2_ENCODER_SCALE = 1.2342
HEADER_LEN = 7
TRAILER_LEN = 3
MIN_FRAME_LEN = HEADER_LEN + TRAILER_LEN
MAX_PAYLOAD_LEN = 100


class Cmd:
    """ACE2 serial-protocol command opcodes.

    Each attribute is the integer command byte sent to (or received from) the
    ACE2 controller in a protocol frame. Grouped roughly by function: device
    discovery/identity, status/info queries, feed/rollback motion, drying, RFID,
    and miscellaneous hardware controls (valve, fan, temperature).
    """
    DISCOVER_DEVICE = 0
    ASSIGN_DEVICE_ID = 1
    IAP_VERSION = 5
    GET_STATUS = 6
    GET_INFO = 7
    FEED_OR_ROLLBACK = 8
    STOP_FEED_OR_ROLLBACK = 9
    UPDATE_SPEED = 10
    DRYING = 11
    SET_DRY_TEMP = 12
    GET_FILAMENT_INFO = 13
    SET_RFID_ENABLE = 14
    GET_MATERIAL_INFO = 16
    SET_MATERIAL_NAME = 18
    SET_FEED_CHECK = 19
    GET_TEMP = 64
    SET_DRY_POWER = 65
    SET_VALVE = 66
    FILAMENT_IDENTIFY = 68
    RFID_TEST = 69
    SET_FAN = 71
    # Opcode 73 (GET_SENSOR_STATE) returns the 17-channel filament-sensor
    # bitmask; kept under both names for clarity.
    GET_KEY_STATE = 73
    GET_SENSOR_STATE = 73
    GET_FEED_INFO = 76
    # Custom firmware patch (ace2_rfid): expose the MFRC522 registers so the host
    # runs the full OpenRFID stack (Bambu MIFARE, Anycubic NTAG, raw UID). Both
    # take a single packed-u32 field 1; reg-read replies field 1 = value.
    #   reg-read  arg = (slot<<16) | reg                -> {1: value}
    #   reg-write arg = (slot<<16) | (reg<<8) | value   -> {} (ack)
    MFRC522_REG_READ = 0x50
    MFRC522_REG_WRITE = 0x51
    # ace2_rfid v2: host-owned reader power so encrypted (Bambu MIFARE) reads
    # aren't interrupted by the firmware's own identify power-gating.
    #   reader-power arg = (reader_index<<16) | on   (on=1 power, 0 off) -> {} ack
    # reader_index is the physical slot >> 1 (2 readers cover 4 slots).
    MFRC522_READER_POWER = 0x52

SLOT_STATES = {0: 'ready', 1: 'feeding', 2: 'rollback', 3: 'assisting', 4: 'rollback_assisting',
               5: 'preloading', 6: 'upgrading', 129: 'feed_error', 130: 'rollback_error',
               131: 'assist_error', 132: 'preload_error', 133: 'stuck_error', 134: 'tangled_error',
               135: 'motor_error'}
FILAMENT_STATES = {0: 'empty', 1: 'unknown', 2: 'identified', 3: 'identifying'}

# GET_SENSOR_STATE (opcode 73) 17-channel bitmask layout: each of the 4 slots
# has 4 optical sensors, then a single shared buffer-feed sensor at bit 16.
# INSERT (4*slot+0) toggles on spool insert. BUF_RST (4*slot+2) is on at rest and
# BUF_BACK (4*slot+3) at the back limit (the slot's buffer-position switches).
# The shared BUF_FEED (bit 16) pulses while the buffer moves between the two.
SENSORS_PER_SLOT = 4
SENSOR_INSERT, SENSOR_EMPTY, SENSOR_BUF_RST, SENSOR_BUF_BACK = 0, 1, 2, 3
SENSOR_BUF_FEED_BIT = 16     # shared buffer-feed sensor (not per-slot)
SENSOR_BITMASK_WIDTH = 17
DRY_STATES = {0: 'stop', 1: 'starting', 2: 'keeping', 3: 'stopping', 4: 'ptc_error', 5: 'ntc_error'}

FEED_MODE_FEED = 0
FEED_MODE_ROLLBACK = 1
FEED_MODE_ASSIST = 2
FEED_MODE_ROLLBACK_ASSIST = 3

# Opcodes whose response reports a status/error in protobuf field 1 (0 = ok).
# For every other opcode field 1 is data; the feed/rollback family's error_2
# refusal is relied on by _start_feed_assist and the load sequence.
_ERROR_CODE_OPCODES = frozenset({Cmd.FEED_OR_ROLLBACK, Cmd.STOP_FEED_OR_ROLLBACK, Cmd.UPDATE_SPEED})


def crc16_kermit(data: Union[bytes, bytearray]) -> int:
    """
    Compute the Kermit-style CRC16 used by the ACE 2 Pro framing.

    :param data: Bytes-like sequence to checksum.
    :return int: 16-bit CRC value as an integer.
    """
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc & 0xFFFF

def method_to_v2(method: str, params: Optional[Dict[str, Any]]) -> Tuple[int, bytes]:
    """
    Map a V1 method name + params to a (cmd_opcode, protobuf_payload) tuple.

    Unknown methods fall back to a harmless `GET_STATUS` query.

    :param method: V1 method name (e.g. `feed_filament`, `get_status`).
    :param params: Optional dict of method parameters; treated as empty if None.
    :return Tuple[int, bytes]: Tuple of (V2 command opcode, protobuf-encoded payload bytes).
    """
    params = params or {}
    if method == 'get_info':
        return Cmd.GET_INFO, b''
    if method == 'get_status':
        return Cmd.GET_STATUS, b''
    if method == 'discover_device':
        return Cmd.DISCOVER_DEVICE, b''
    if method == 'start_feed_assist':
        slot = int(params.get('index', 0))
        speed = int(params.get('speed', 10))
        return Cmd.FEED_OR_ROLLBACK, (pb_uint32(1, slot) + pb_uint32(2, speed) + pb_uint32(3, 0)
                                      + pb_uint32(4, FEED_MODE_ASSIST))
    if method == 'start_rollback_assist':
        # Assist in reverse: the ACE reels in what the extruder pushes back into
        # its buffer. STOP_FEED_OR_ROLLBACK (stop_feed_assist) ends it.
        slot = int(params.get('index', 0))
        speed = int(params.get('speed', 10))
        return Cmd.FEED_OR_ROLLBACK, (pb_uint32(1, slot) + pb_uint32(2, speed) + pb_uint32(3, 0)
                                      + pb_uint32(4, FEED_MODE_ROLLBACK_ASSIST))
    if method == 'stop_feed_assist':
        return Cmd.STOP_FEED_OR_ROLLBACK, pb_uint32(1, int(params.get('index', 0)))
    if method == 'feed_filament':
        slot = int(params.get('index', 0))
        length = int(params.get('length', 0))
        speed = int(params.get('speed', 50))
        return Cmd.FEED_OR_ROLLBACK, (pb_uint32(1, slot) + pb_uint32(2, speed)
                                      + pb_uint32(3, length) + pb_uint32(4, FEED_MODE_FEED))
    if method == 'unwind_filament':
        slot = int(params.get('index', 0))
        length = int(params.get('length', 0))
        speed = int(params.get('speed', 50))
        return Cmd.FEED_OR_ROLLBACK, (pb_uint32(1, slot) + pb_uint32(2, speed)
                                      + pb_uint32(3, length) + pb_uint32(4, FEED_MODE_ROLLBACK))
    if method in ('stop_feed_filament', 'stop_unwind_filament'):
        return Cmd.STOP_FEED_OR_ROLLBACK, pb_uint32(1, int(params.get('index', 0)))
    if method == 'update_feeding_speed':
        slot = int(params.get('index', 0))
        speed = int(params.get('speed', 50))
        return Cmd.UPDATE_SPEED, pb_uint32(1, slot) + pb_uint32(2, speed)
    if method == 'get_filament_info':
        return Cmd.GET_FILAMENT_INFO, pb_uint32(1, int(params.get('index', 0)))
    if method == 'drying':
        temp = int(params.get('temp', 50))
        duration = int(params.get('duration', 0))
        # The DRYING fan field is on/off, not a speed: map any positive fan_speed
        # to 1 (unlike SET_FAN's 0-100% scale).
        fan_on = 1 if int(params.get('fan_speed', 1)) > 0 else 0
        return Cmd.DRYING, (pb_uint32(1, temp) + pb_uint32(2, duration) + pb_uint32(3, fan_on))
    if method == 'drying_stop':
        return Cmd.DRYING, pb_uint32(1, 0) + pb_uint32(2, 0)
    if method == 'set_fan_speed':
        speed = int(params.get('speed', 0))
        return Cmd.SET_FAN, (pb_uint32(1, speed) + pb_bool(2, speed > 0) + pb_bool(3, speed > 0))
    if method == 'set_rfid_enable':
        slot = int(params.get('index', 0))
        enable = bool(params.get('enable', True))
        return Cmd.SET_RFID_ENABLE, pb_uint32(1, slot) + pb_bool(2, enable)
    if method == 'set_feed_check':
        # V2 SET_FEED_CHECK: field 1 = check_length (minimum encoder reading to
        # pass), field 2 = error_length (checkpoint distance). Both 3..254.
        check_len = int(params.get('check_length', 254))
        error_len = int(params.get('error_length', 254))
        return Cmd.SET_FEED_CHECK, (pb_uint32(1, check_len) + pb_uint32(2, error_len))
    if method == 'mfrc522_reg_read':
        # arg = (slot<<16) | reg  (see Cmd.MFRC522_REG_READ)
        return Cmd.MFRC522_REG_READ, pb_uint32(1, int(params.get('arg', 0)) & 0xFFFFFFFF)
    if method == 'mfrc522_reg_write':
        # arg = (slot<<16) | (reg<<8) | value
        return Cmd.MFRC522_REG_WRITE, pb_uint32(1, int(params.get('arg', 0)) & 0xFFFFFFFF)
    if method == 'mfrc522_reader_power':
        # arg = (reader_index<<16) | on  (see Cmd.MFRC522_READER_POWER)
        return Cmd.MFRC522_READER_POWER, pb_uint32(1, int(params.get('arg', 0)) & 0xFFFFFFFF)
    if method == 'filament_identify':
        return Cmd.FILAMENT_IDENTIFY, pb_uint32(1, int(params.get('index', 0)))
    if method == 'set_dry_temp':
        return Cmd.SET_DRY_TEMP, pb_uint32(1, int(params.get('temp', 50)))
    if method == 'get_temp':
        return Cmd.GET_TEMP, b''
    if method == 'get_feed_info':
        return Cmd.GET_FEED_INFO, b''
    if method == 'get_material_info':
        return Cmd.GET_MATERIAL_INFO, pb_uint32(1, int(params.get('index', 0)))
    if method == 'set_material_name':
        # field 1 = slot index, field 2 = the material-name string. Variable
        # length, persists to NVM, and clears the slot status byte.
        slot = int(params.get('index', 0))
        name = str(params.get('name', ''))
        return Cmd.SET_MATERIAL_NAME, pb_uint32(1, slot) + pb_string(2, name)
    if method in ('get_sensor_state', 'get_key_state'):
        return Cmd.GET_SENSOR_STATE, b''
    if method == 'raw':
        cmd_id = int(params.get('cmd', 0))
        hex_payload = params.get('hex', '') or ''
        try:
            payload = bytes.fromhex(hex_payload) if hex_payload else b''
        except ValueError:
            payload = b''
        return cmd_id, payload
    # Unknown method (e.g. V1-only enable_rfid/disable_rfid/drying_stop variants):
    # fall back to a harmless status query rather than sending garbage.
    _logger.debug(f"ACE2: unknown method {method!r} -> GET_STATUS")
    return Cmd.GET_STATUS, b''

def encode_frame(request_id: int, cmd: int, payload: bytes = b'') -> bytes:
    """
    Build a complete V2 request frame from an explicit opcode and payload.

    Lower-level than :func:`encode_request`: takes the command byte directly
    instead of mapping a method name.

    :param request_id: Sequence number for the request (truncated to 16 bits).
    :param cmd: Command opcode byte to send.
    :param payload: Raw protobuf payload bytes (default empty).
    :return bytes: Complete framed request as bytes (preamble, header, payload, CRC,
             end marker).
    :raises ValueError: When the payload exceeds `MAX_PAYLOAD_LEN`.
    """
    seq = int(request_id) & 0xFFFF
    payload = bytes(payload)
    if len(payload) > MAX_PAYLOAD_LEN:
        error_str = f"V2 payload exceeds {MAX_PAYLOAD_LEN} bytes for opcode {cmd}"
        raise ValueError(error_str)
    inner = bytearray([FLAG_REQUEST, seq & 0xFF, (seq >> 8) & 0xFF, cmd & 0xFF,
                       len(payload) & 0xFF])
    inner.extend(payload)
    crc = crc16_kermit(bytes(inner))
    return (bytes(PREAMBLE) + bytes(inner) + bytes([crc & 0xFF, (crc >> 8) & 0xFF, END_MARKER]))

def encode_request(request_id: int, method: str, params: Optional[Dict[str, Any]]) -> bytes:
    """
    Build a complete V2 request frame for a method/params.

    :param request_id: Sequence number for the request (truncated to 16 bits).
    :param method: V1 method name to encode.
    :param params: Optional dict of method parameters.
    :return bytes: Complete framed request as bytes (preamble, header, payload, CRC,
             end marker).
    :raises ValueError: When the encoded payload exceeds `MAX_PAYLOAD_LEN`.
    """
    cmd, payload = method_to_v2(method, params)
    return encode_frame(request_id, cmd, payload)

def _decode_status(fields: Dict[int, List[Tuple[int, Any]]]) -> Dict[str, Any]:
    """
    Convert a decoded GET_STATUS message into a V1-shaped status dict.

    Builds a list of four slot entries (padding missing slots as empty), decodes
    the dryer sub-message, and derives an overall busy/ready status.

    :param fields: Decoded protobuf fields from :func:`pb_decode`.
    :return Dict[str, Any]: V1-shaped status dict with `slots`, `dryer_status`, `temp`,
             `humidity` and related keys.
    """
    slots: List[Dict[str, Any]] = []
    for wtype, slot_payload in fields.get(9, []):
        if wtype != 2:
            continue
        sub = pb_decode(slot_payload)
        slot_state = SLOT_STATES.get(_fval(sub, 1, 0), 'unknown')
        filament_state = FILAMENT_STATES.get(_fval(sub, 2, 0), 'empty')
        slots.append({
            # Slot index (0-based, by position), matches the V1 status shape so
            # consumers (e.g. _derive_action's slot tag) can name the slot.
            'index': len(slots),
            # Any non-empty filament state means present ('identified' needs an
            # RFID read); RFID identification is carried separately in 'rfid'.
            'status': 'empty' if filament_state == 'empty' else 'ready',
            'slot_status': slot_state,
            'sku': '', 'type': '',
            'rfid': 2 if filament_state == 'identified' else 0,
            'brand': '',
            'color': [0, 0, 0],
        })
    while len(slots) < 4:
        slots.append({
            'index': len(slots),
            'status': 'empty', 'slot_status': 'unknown',
            'sku': '', 'type': '', 'rfid': 0, 'brand': '',
            'color': [0, 0, 0],
        })
    dry_status = {'status': 'stop', 'target_temp': 0, 'duration': 0, 'remain_time': 0}
    for wtype, dry_payload in fields.get(2, []):
        if wtype != 2:
            continue
        dsub = pb_decode(dry_payload)
        dry_status = {
            'status': DRY_STATES.get(_fval(dsub, 1, 0), 'stop'),
            'target_temp': _fval(dsub, 2, 0),
            'duration': _fval(dsub, 3, 0),
            'remain_time': _fval(dsub, 4, 0),
        }
        break
    any_busy = any(s.get('slot_status') in ('feeding', 'rollback', 'preloading') for s in slots)
    return {
        'status': 'busy' if any_busy else 'ready',
        'dryer_status': dry_status,
        'temp': _fval(fields, 3, 0),
        'humidity': _fval(fields, 4, 0),
        'enable_rfid': 1 if _fval(fields, 5, 0) else 0,
        'fan_speed': 0,
        'feed_assist_count': _fval(fields, 7, 0),
        'cont_assist_time': float(_fval(fields, 8, 0)),
        'slots': slots,
    }

def v2_response_to_v1(cmd: int, seq: int, payload: bytes,
                      logger: Optional[logging.Logger] = None) -> Dict[str, Any]:
    """
    Decode a V2 response payload into a V1-shaped {id, code, msg, result}.

    :param cmd: V2 command opcode the response corresponds to.
    :param seq: Sequence number echoed from the request.
    :param payload: Raw protobuf payload bytes from the response frame.
    :param logger: Optional logger for decode failures; module logger if None.
    :return Dict[str, Any]: V1-shaped dict with `id`, `code`, `msg` and `result` keys.
    """
    # '_cmd' lets the transport verify a reply's opcode matches the pending
    # request (id-reuse guard in ACE2Connection._response_matches_pending). It's
    # a top-level key, so send_command's result.get('result') never exposes it.
    ret = {'id': seq, '_cmd': cmd, 'code': 0, 'msg': 'success', 'result': {}}
    if not payload:
        return ret
    try:
        fields = pb_decode(payload)
    except Exception as e:
        # f-string, not printf args: AFC's logger.debug takes
        # (message, only_debug, traceback).
        (logger or _logger).debug(f"ACE2 protobuf decode failure cmd={cmd}: {e}")
        return ret
    if cmd == Cmd.DISCOVER_DEVICE:
        ret['result'] = {'uid1': _fval(fields, 1), 'uid2': _fval(fields, 2),
                         'uid3': _fval(fields, 3)}
    elif cmd == Cmd.GET_INFO:
        res = {'model': 'ACE 2 Pro',
               'firmware': _fstr(fields, 1, ''),
               'boot_version': _fstr(fields, 2, '')}
        # Surface any additional get_info protobuf fields the firmware sends
        # (e.g. a per-unit / chain id), so daisy-chain support can key off them
        # instead of silently dropping them. Numeric value if scalar.
        for k in sorted(fields):
            if k not in (1, 2):
                res[f'field{k}'] = _fval(fields, k)
        ret['result'] = res
    elif cmd == Cmd.GET_STATUS:
        ret['result'] = _decode_status(fields)
    elif cmd == Cmd.GET_TEMP:
        ret['result'] = {
            'box1_temp': _fval(fields, 1, 0.0), 'box2_temp': _fval(fields, 2, 0.0),
            'ptc1_temp': _fval(fields, 3, 0.0), 'ptc2_temp': _fval(fields, 4, 0.0),
            'env_temp': _fval(fields, 5, 0.0), 'env_humidity': _fval(fields, 6, 0.0),
        }
    elif cmd == Cmd.GET_MATERIAL_INFO:
        # Stored per-slot material name (+ status byte). The name lives in a
        # nested message at field 2 -> field 1 (request field 1 = slot index;
        # response field 2 = {1: name}). Written by SET_MATERIAL_NAME (cmd 18).
        material_name = ''
        for wtype, sub_payload in fields.get(2, []):
            if wtype != 2:
                continue
            material_name = _fstr(pb_decode(sub_payload), 1, '')
            break
        ret['result'] = {
            'index': _fval(fields, 1, 0),
            'material_name': material_name,
            'status': _fval(fields, 3, 0),
            'raw': dump_fields(fields),
        }
    elif cmd == Cmd.GET_SENSOR_STATE:
        # 17-channel filament-sensor bitmask in field 1 (not an error code).
        # Decode it into the raw mask plus a per-channel boolean list.
        mask = _fval(fields, 1, 0)
        mask = int(mask) if isinstance(mask, int) else 0
        sensors = [bool(mask & (1 << i)) for i in range(SENSOR_BITMASK_WIDTH)]
        # Decode into per-slot named signals so callers get each lane's buffer
        # state (buf_rst / buf_back) without re-deriving bit offsets.
        slot_sensors = []
        for slot in range(4):
            base = slot * SENSORS_PER_SLOT
            slot_sensors.append({
                'insert': sensors[base + SENSOR_INSERT],
                'empty': sensors[base + SENSOR_EMPTY],
                'buf_rst': sensors[base + SENSOR_BUF_RST],
                'buf_back': sensors[base + SENSOR_BUF_BACK],
            })
        ret['result'] = {
            'sensor_bitmask': mask,
            'sensors': sensors,
            'slot_sensors': slot_sensors,
            'buf_feed': sensors[SENSOR_BUF_FEED_BIT],
        }
    elif cmd == Cmd.GET_FEED_INFO:
        # Per-slot feed diagnostics: repeated FeedInfo { steps, length, decoder }.
        # Field numbers follow the declaration order; best-effort decode for
        # tuning/diagnostics only.
        feeds = []
        for wtype, sub_payload in fields.get(1, []):
            if wtype != 2:
                continue
            sub = pb_decode(sub_payload)
            feeds.append({
                'steps': _fval(sub, 1, 0),
                'length': _fval(sub, 2, 0),
                'decoder': _fval(sub, 3, 0),
            })
        ret['result'] = {'feed_info': feeds, 'raw_fields': sorted(fields.keys())}
    elif cmd in (Cmd.GET_FILAMENT_INFO, Cmd.FILAMENT_IDENTIFY):
        ftype = _fstr(fields, 4, '')
        # Field 5 is repeated (up to 10), one per colour of the spool.
        colors_rgba = []
        for wtype, color_payload in fields.get(5, []):
            if wtype == 2:
                colors_rgba.append(_fval(pb_decode(color_payload), 1, 0))
        color = [0, 0, 0]
        if colors_rgba:
            rgba = colors_rgba[0]
            color = [(rgba >> 24) & 0xFF, (rgba >> 16) & 0xFF, (rgba >> 8) & 0xFF]
        # Temperature ranges live in nested {1: min, 2: max} tag fields: field 6
        # = nozzle, field 7 = bed, as the {min,max} dicts _apply_slot_info reads.
        def _temp_range(fnum: int) -> Dict[str, Any]:
            """
            Pull a min/max temperature pair out of a nested protobuf field.

            :param fnum: field number holding the range message
            :return dict: {'min', 'max'}, empty when unset
            """
            for _w, _payload in fields.get(fnum, []):
                if _w != 2:
                    continue
                _sub = pb_decode(_payload)
                _lo, _hi = _fval(_sub, 1, 0), _fval(_sub, 2, 0)
                return {'min': _lo, 'max': _hi} if (_lo or _hi) else {}
            return {}
        extruder_temp = _temp_range(6)
        bed_temp = _temp_range(7)
        ret['result'] = {
            'index': _fval(fields, 1, 0),
            # Tag format version; stock Anycubic tags carry 101.
            'version': _fval(fields, 2, 0),
            'sku': _fstr(fields, 3, ''),
            'type': ftype, 'brand': '', 'color': color,
            'colors_rgba': colors_rgba,
            'rfid': 2 if ftype else 0,
            # diameter is uint32 in 0.01mm units. Field 11 is a static tag value
            # surfaced as total_length (mm), not a live remaining.
            'diameter': _fval(fields, 8, 0) / 100.0,
            'total_length': _fval(fields, 11, 0),
            # Fields 9 (length) and 10 (icon_type): AFC's firmware formats
            # (version 0x03xx) carry the tag's UID in them; see fw_info_to_tag.
            'length': _fval(fields, 9, 0),
            'icon_type': _fval(fields, 10, 0),
            'extruder_temp': extruder_temp,
            'hotbed_temp': bed_temp,
            # Full raw field map for diagnostics (see AFC_ACE_RFID_DUMP).
            'raw': dump_fields(fields),
        }
    elif cmd == Cmd.MFRC522_REG_READ:
        # Custom passthrough reply: field 1 = the MFRC522 register byte.
        ret['result'] = {'val': _fval(fields, 1, 0) & 0xFF}
    else:
        # Only opcodes in _ERROR_CODE_OPCODES treat field 1 as an error code.
        if cmd in _ERROR_CODE_OPCODES:
            code = _fval(fields, 1, 0)
            if (isinstance(code, int)
                and code != 0):
                ret['code'] = code
                ret['msg'] = f"error_{code}"
        # No dedicated decoder for this opcode. Surface the decoded protobuf
        # field map under raw_fields. Action commands (feed/drying/valve/…)
        # land here; their callers ignore the result, so this key is harmless.
        ret['result'] = {'raw_fields': dump_fields(fields)}
    return ret

def decode_frames(buffer: bytearray,
                  logger: Optional[logging.Logger] = None) -> List[Dict[str, Any]]:
    """
    Consume complete V2 frames from a bytearray, returning V1-shaped
    response dicts (request frames are skipped). Mutates buffer in place.

    Resyncs on the preamble, validates payload length, end marker and CRC,
    dropping malformed or partial frames as needed.

    :param buffer: Mutable `bytearray` of received bytes; consumed in place.
    :param logger: Optional logger for diagnostics; module logger if None.
    :return List[Dict[str, Any]]: List of V1-shaped response dicts decoded from complete frames.
    """
    log = logger or _logger
    results = []
    while len(buffer) >= MIN_FRAME_LEN:
        start = buffer.find(PREAMBLE)
        if start < 0:
            if buffer.endswith(b'\xFF'):
                del buffer[:-1]
            else:
                del buffer[:]
            break
        if start > 0:
            del buffer[:start]
        if len(buffer) < HEADER_LEN:
            break
        payload_len = buffer[6]
        if payload_len > MAX_PAYLOAD_LEN:
            del buffer[:2]
            continue
        total_len = HEADER_LEN + payload_len + TRAILER_LEN
        if len(buffer) < total_len:
            break
        if buffer[total_len - 1] != END_MARKER:
            del buffer[:2]
            continue
        inner = bytes(buffer[2:HEADER_LEN + payload_len])
        crc_in_frame = (buffer[HEADER_LEN + payload_len]
                        | (buffer[HEADER_LEN + payload_len + 1] << 8))
        if crc_in_frame != crc16_kermit(inner):
            log.debug("ACE2 CRC mismatch, dropping frame")
            del buffer[:total_len]
            continue
        flags = buffer[2]
        seq = buffer[3] | (buffer[4] << 8)
        cmd = buffer[5]
        payload = bytes(buffer[HEADER_LEN:HEADER_LEN + payload_len])
        del buffer[:total_len]
        if not (flags & FLAG_RESPONSE):
            continue
        results.append(v2_response_to_v1(cmd, seq, payload, log))
    return results
