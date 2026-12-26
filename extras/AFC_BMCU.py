# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# The BMCU wire protocol implemented here (COBS framing, CRC32, message ids and payload
# layouts) follows the BMCU-Klipper project by jarczakpawel, licensed under the GNU
# General Public License v3.0 or later. https://github.com/jarczakpawel/BMCU-Klipper
# Full license text available at: https://www.gnu.org/licenses/gpl-3.0.html

"""AFC unit driver for a BMCU running the BMCU-Klipper firmware."""

from __future__ import annotations

import binascii
import contextlib
import json
import math
import os
import queue
import select
import struct
import termios
import threading
import traceback
from configparser import Error as error
from functools import partial
from typing import (
    Any, Callable, Dict, Iterator, List, Optional, Sequence, Set, Tuple, TYPE_CHECKING, Union,
)

if TYPE_CHECKING:
    from configfile import ConfigWrapper
    from gcode import GCodeCommand, GCodeDispatch
    from reactor import SelectReactor as Reactor
    from extras.AFC_extruder import AFCExtruder
    from extras.AFC_lane import AFCLane
    from extras.AFC_utils import AFCGcmd

try: from extras.AFC_utils import ERROR_STR
except:
    error_str = f"Error when trying to import AFC_utils.ERROR_STR\n{traceback.format_exc()}"
    raise error(error_str)

try: from extras.AFC_lane import AFCLaneState
except:
    error_str = ERROR_STR.format(import_lib="AFC_lane", trace=traceback.format_exc())
    raise error(error_str)

try: from extras.AFC_unit import afcUnit
except:
    error_str = ERROR_STR.format(import_lib="AFC_unit", trace=traceback.format_exc())
    raise error(error_str)

try: from extras.AFC_respond import AFCprompt
except:
    error_str = ERROR_STR.format(import_lib="AFC_respond", trace=traceback.format_exc())
    raise error(error_str)

# BMCU-Klipper protocol v1
PROTO_VERSION = 1
CHANNELS = 4
DEFAULT_BAUD = 115200
# The one firmware this driver runs with, as BMCU-Klipper v1.1.1 requires it: package
# 1.1.1 pairs with firmware 1.0.4 (its version file), and only that exact firmware is
# accepted for operation (bmcu_core/protocol.py firmware_is_compatible).
REQUIRED_FIRMWARE: Tuple[int, int, int] = (1, 0, 4)
REQUIRED_FIRMWARE_TEXT = "1.0.4"
REQUEST_TIMEOUT = 2.0
HELLO_TIMEOUT = 3.0
RUNTIME_SYNC_TIMEOUT = 15.0
# The firmware takes the host offline after 15 s without a valid frame, so ping well
# inside that and treat the same silence from the unit as a dead link.
HEARTBEAT_INTERVAL = 5.0
# A frame the port did not take whole is retried every TX_RETRY_S; the link is dropped
# when the port has taken nothing more for TX_STALL_S.
TX_RETRY_S = 0.005
TX_STALL_S = 0.5
LINK_SILENCE_LIMIT = 15.0
RECONNECT_BACKOFF_MIN = 5.0
RECONNECT_BACKOFF_MAX = 30.0
RECONNECT_BACKOFF_FACTOR = 1.5
# Seconds the port is left alone after it opens, before the first command: BMCU-Klipper
# v1.1.1 scripts/bmcu_transportd.py sets serial_settle_until to now + connect_settle
# (lines 567-569, default 1.5 at line 1150) and sends nothing before it. A CH340 board
# can reset when the port opens, and the firmware needs this long to be listening.
CONNECT_SETTLE_S = 1.5
# Largest reply is the snapshot (status + four calibrations, 184 B) plus header and CRC.
MAX_FRAME = 320
# Poll period while a feed runs and the toolhead sensor is watched.
FEED_POLL_S = 0.1
# How often a running operation is asked for its result while waiting on it.
OP_QUERY_S = 1.0
# The unit's own state file holds the lanes left unretracted across a Klipper restart:
# {"version": 1, "unretracted": [lane names]}. Shape ported from BMCU-Klipper v1.1.1
# (bmcu_core/state.py load() and save()); the reads are bounded the way it bounds them.
# PREP's pull: the firmware's shortest pull-back.
PREP_PULL_MIN_MM = 10.0
# The firmware's own limit for a retract (bmcu_protocol.cpp process_distance_op: below 5 is
# its buffer limit). A buffer under it means the filament is held.
HELD_BUFFER_PCT = 5

PULL_MAX_MM = 2000.0
PULL_CONFIRM_MARGIN_MM = 20.0
# The firmware's shortest pull-back (_retract_distance clamps to it).
PULL_MIN_MM = 10.0
STATE_VERSION = 1
# What a load does when another lane's tip is in the shared path.
LANE_CHANGE_RETRACT_MODES = ("ask", "unit")
# The unload's pull-back must see the buffer away from its stops before it starts.
UNLOAD_BUFFER_READY_S = 4.0
# A staging feed asked for while the unit or AFC is busy waits; it is looked at again this
# often. The AFC states (AFC.py State) in which a lane is being loaded, unloaded, swapped,
# ejected or moved: the BMCU runs one distance operation at a time and refuses a feed while
# another channel feeds (BMCU-Klipper firmware bmcu_protocol.cpp, start_distance_op),
# so a staging feed then would fail the other move with "busy".
STAGING_WAIT_S = 0.5
AFC_MOTION_STATES = ("Loading", "Unloading", "ToolSwap", "ToolDock", "ToolPickup", "Ejecting",
                     "Moving")
# The units' one state file, beside AFC's variables file: per unit its lane records. A save
# asked for before AFC's prep is done is tried again every second, for ten minutes at most.
UNSTAGED_FILE_SUFFIX = ".bmcu"
UNSTAGED_SAVE_RETRY_S = 1.0
UNSTAGED_SAVE_RETRIES = 600
# One file for every BMCU unit: a unit reads, changes and replaces it under this lock.
_UNSTAGED_FILE_LOCK = threading.Lock()
# The firmware holds every motor at PWM 0 from RUNTIME_SYNC until the buffers have been
# stable for 2 s with each inserted, calibrated buffer within 5..65 % (firmware 1.0.4,
# Motion_control.cpp HOST_MOTION_*). The unit only names this gate: after a connect, and
# next to a feed or pull-back that failed with its channel at PWM 0.
HOST_MOTION_SETTLE_S = 2.0
HOST_MOTION_NEUTRAL_LO_PCT = 5
HOST_MOTION_NEUTRAL_HI_PCT = 65
GATE_POLL_S = 0.15
# How long after the toolhead goes still or an operation ends the channels are put to rest,
# and how long a resume of following waits for a running operation.
REST_DELAY_S = 1.0
RESUME_RETRY_S = 0.5
# A U1 head is unloaded as AFC unloads a lane slaved to its extruder: after the tip form the
# extruder retracts its tool_stn_unload at its tool_unload_speed and the BMCU pulls at the
# same speed for as long as that move runs. The BMCU's motor is not step-locked to the
# extruder and does not turn at once, so it is told to pull first, the extruder's move is
# queued once its motor is driven, and the pull is ended when that move has run. Its length
# is the move's plus U1_SLAVE_MARGIN_MM, so it does not end before the move does. The speed
# is held within what the firmware takes for both of its pull-back speeds. The BMCU's buffer
# staying at HELD_BUFFER_PCT for PULL_HELD_S means the filament is held: the unload failed.
U1_SLAVE_MARGIN_MM = 40.0
U1_SLAVE_SPEED_MIN = 10.0
U1_SLAVE_SPEED_MAX = 40.0
# The firmware's pull-back holds its motor at this PWM, which does not turn it, until its
# speed controller has wound past it (Motion_control.cpp: pwm_zero is pull mode's floor, and
# MOTOR_PID(2, 20, 0) on a 12 mm/s error takes about 2 s to get there). A PWM over it, or an
# odometer that moved PULL_DRIVEN_MM, is the motor starting.
PULL_HOLD_PWM = 500
PULL_DRIVEN_MM = 0.5
# Extension, ours. A formed tip is stiffer than the strand and snags for a moment in the
# bends and connectors of the path, which takes the buffer to its stop and lets it spring
# back. A pull-back fails on its buffer only once the buffer has stayed at a stop this long.
PULL_HELD_S = 2.0
# U1 head park and coil checks (SnapmakerU1Endpoint.wait_parked_for_prestage, load_ready).
U1_PARK_POLL_S = 0.05
# The coil is read as Snapmaker's own load reads it (filament_feed.py, load_extruding): while
# the last push runs, after a first wait, a number of reads an interval apart, the reading
# furthest from the baseline kept. A soft filament is read longer.
U1_COIL_FIRST_READ_S = 0.5
U1_COIL_READS = 5
U1_COIL_READ_S = 0.5
U1_COIL_READS_SOFT = 8
U1_COIL_READ_SOFT_S = 1.0
# Snapmaker's load takes its feeder wheel turning under the extruder's push as proof before
# it looks at the coil. The BMCU's odometer is that wheel here: a strand it measured going in
# for this share of tool_stn was taken by the gears, whatever the coil reads.
U1_LOAD_MOVED_SHARE = 0.5
U1_SOFT_MATERIALS = ("TPE", "FLEX")
# U1 feeder channel states that leave the head's path free (SnapmakerU1Endpoint
# native_path_status).
U1_FEEDER_SAFE_STATES = ("", "none", "inited", "wait_insert")
U1_FEEDER_RELEASED_STATES = ("load_finish", "unload_finish", "preload_finish")
# The firmware's least feed distance (pack_feed, 5..5000 mm).
FEED_MIN_MM = 5.0
# Not in BMCU-Klipper: a feed to the head sensor runs until the sensor reads or the buffer
# meets resistance, wherever the lane's record puts the tip: the whole route times
# HEAD_FEED_SLIP at most, for an odometer that slips. A feed that met resistance short of
# the sensor is pulled back HEAD_FEED_RETRY_RETRACT_MM, then fed again.
HEAD_FEED_SLIP = 1.1
HEAD_FEED_RETRY_RETRACT_MM = 50.0
# Not in BMCU-Klipper: the merger's bend shows in the buffer of a feed that runs the whole
# route to the head sensor. The detectors below (merger_bump and merger_step) find it with
# these constants. A status counts only when its odometer moved by more
# than ODOMETER_STILL_M. A bump is a rise of MERGER_BUMP_RISE_PCT buffer points above the
# median of the BUMP_LEVEL_SAMPLES moving statuses before it that lasts at most
# MERGER_BUMP_SAMPLES statuses; nothing in the first MERGER_BUMP_IGNORE_MM counts. A step is
# a rise of MERGER_STEP_PCT points that stays within MERGER_STEP_SAMPLES statuses and
# beyond the noise (at least MERGER_STEP_NOISE_MIN_PCT) of the MERGER_STEP_HISTORY_MIN or
# more statuses before; the last MERGER_STEP_TAIL_MM before the head are the arrival's own.
ODOMETER_STILL_M = 0.0005
MERGER_BUMP_RISE_PCT = 8.0
MERGER_BUMP_SAMPLES = 3
BUMP_LEVEL_SAMPLES = 4
MERGER_BUMP_IGNORE_MM = 300.0
MERGER_STEP_PCT = 3.0
MERGER_STEP_SAMPLES = 6
MERGER_STEP_NOISE_MIN_PCT = 1.0
MERGER_STEP_HISTORY_MIN = 4
MERGER_STEP_TAIL_MM = 100.0
# From feed traces on a four-lane BMCU: a step whose window sits at least this many points
# above the level is the merger (a +3 step is too faint), and a measure may differ this much
# from the other lanes' merger-to-head distance (the same path and tube) before the lane is
# asked about instead of saved.
MERGER_HELD_MIN_PCT = 4
MERGER_PEER_TOLERANCE_MM = 60.0

MSG_HELLO = 0x01
MSG_PING = 0x02
MSG_GET_STATUS = 0x03
MSG_GET_CAPS = 0x04
MSG_GET_CALIBRATION = 0x05
MSG_GET_OP_RESULT = 0x06
MSG_GET_SNAPSHOT = 0x07
MSG_SESSION_CONFIRM = 0x08
MSG_SET_MOTION = 0x10
MSG_ABORT_OP = 0x16
MSG_FEED_TO_CONTACT = 0x18
MSG_FEED_DISTANCE = 0x19
MSG_MARK_UNLOADED = 0x1A
MSG_MARK_LOADED = 0x1B
MSG_CAL_AUTO_START = 0x1C
MSG_SET_SLOT_INFO = 0x20
MSG_CHANNEL_RETRACT = 0x23
MSG_RUNTIME_SYNC = 0x34
MSG_STOP_ALL = 0x50
MSG_RESET_ERROR = 0x51

MSG_HELLO_ACK = 0x81
MSG_PONG = 0x82
MSG_STATUS = 0x90
MSG_CAPS = 0x91
MSG_SLOT_INFO = 0x92
MSG_CONFIG_VAL = 0x93
MSG_CALIBRATION = 0x94
MSG_OP_RESULT = 0x95
MSG_NVM_DATA = 0x96
MSG_SNAPSHOT = 0x97
MSG_STATE_CHANGED = 0xA0
MSG_MOTION_DONE = 0xA1
MSG_JAM = 0xA2
MSG_ERROR = 0xA4
MSG_ACK = 0xB0

MOTION_IDLE = 0
MOTION_SEND_OUT = 1
MOTION_BEFORE_ON_USE = 2
MOTION_ON_USE = 3
MOTION_BEFORE_PULL_BACK = 4
MOTION_PULL_BACK = 5
MOTION_STOP_ON_USE = 6
MOTION_NAMES = {
    MOTION_IDLE: "idle", MOTION_SEND_OUT: "send_out", MOTION_BEFORE_ON_USE: "before_on_use",
    MOTION_ON_USE: "on_use", MOTION_BEFORE_PULL_BACK: "before_pull_back",
    MOTION_PULL_BACK: "pull_back", MOTION_STOP_ON_USE: "stop_on_use",
}

ROUTE_EMPTY = 0
ROUTE_LOADED = 1
ROUTE_UNCERTAIN = 2
ROUTE_NAMES = {ROUTE_EMPTY: "EMPTY", ROUTE_LOADED: "LOADED", ROUTE_UNCERTAIN: "UNCERTAIN"}

OP_ENCODER_TEST = 1
OP_CHANNEL_AUTOLOAD = 2
OP_FEED_TO_CONTACT = 3
OP_FEED_DISTANCE = 4
OP_BUFFER_CALIBRATION = 5
OP_CHANNEL_RETRACT = 6
OP_TYPES = (0, OP_ENCODER_TEST, OP_CHANNEL_AUTOLOAD, OP_FEED_TO_CONTACT, OP_FEED_DISTANCE,
            OP_BUFFER_CALIBRATION, OP_CHANNEL_RETRACT)
OP_STATE_IDLE = 0
OP_STATE_RUNNING = 1
OP_STATE_DONE = 2
OP_STATE_FAILED = 3
OP_STATE_ABORTED = 4
OP_STATES = (OP_STATE_IDLE, OP_STATE_RUNNING, OP_STATE_DONE, OP_STATE_FAILED, OP_STATE_ABORTED)
OP_TYPE_NAMES = {
    0: "none", OP_ENCODER_TEST: "encoder_test", OP_CHANNEL_AUTOLOAD: "channel_autoload",
    OP_FEED_TO_CONTACT: "feed_to_contact", OP_FEED_DISTANCE: "feed_distance",
    OP_BUFFER_CALIBRATION: "buffer_calibration", OP_CHANNEL_RETRACT: "channel_retract",
}
OP_STATE_NAMES = {
    OP_STATE_IDLE: "idle", OP_STATE_RUNNING: "running", OP_STATE_DONE: "done",
    OP_STATE_FAILED: "failed", OP_STATE_ABORTED: "aborted",
}
# The firmware's automatic buffer calibration stages (MC_PULL_calibration.h BmcuAutoCalStage).
AUTO_CAL_STAGE_NAMES = {
    0: "idle", 1: "baseline", 2: "first_move", 3: "first_release", 4: "second_move",
    5: "second_release", 6: "saving",
}
OP_REASON = {
    0: "none", 1: "target", 2: "timeout", 3: "no_filament", 4: "encoder_io",
    5: "buffer_limit", 6: "aborted", 7: "busy", 8: "not_calibrated", 9: "motion_stopped",
    10: "contact", 11: "distance_limit", 12: "calibration_range", 13: "nvm_write",
    14: "sensor",
}

# What the user does at each automatic calibration stage, BMCU-Klipper's CAL_STAGE
# (web/panel.js) verbatim.
CAL_STAGE_TEXT = {
    0: "Preparing",
    1: "Release all buffers - reading neutral position",
    2: "BLUE light: press the lit buffer fully DOWN to the lower end, then release it",
    3: "Release the lit buffer",
    4: "RED light: pull the lit buffer fully UP to the upper end, then release it",
    5: "Release the lit buffer",
    6: "Testing motor and magnetic encoder, then saving",
}
# The whole procedure, printed once when a calibration starts.
CAL_PROCEDURE = (
    "Keep the channels empty: no filament in the BMCU channels or the route.",
    "Do not touch the buffers while the neutral position is read.",
    "Then for each lit lane: BLUE light means press the buffer fully DOWN and let go, RED "
    "light means pull it fully UP and let go.",
    "Then the motor and magnetic encoder are tested and the calibration is saved.",
    "Each step waits about 30 s.",
)
# Calibration needs this of every selected channel (BMCU-Klipper docs/COMMANDS.md).
CAL_PRECONDITION = "calibration needs an empty route and no filament detected (BMCU-Klipper)"
# Why a calibration stopped, in plain words, for the firmware's reasons
# (MC_PULL_calibration.cpp auto_fail sites).
CAL_REASON_TEXT = {
    "timeout": "no buffer movement within 30 s",
    "aborted": "cancelled",
    "busy": "the BMCU was busy with another operation or motion",
    "calibration_range": "the buffer's travel was too short; press it fully down and pull "
                         "it fully up",
    "nvm_write": "saving the calibration to the BMCU's flash failed",
    "sensor": "the lane still detects filament, or its buffer sensor voltage is outside "
              "0.05-3.25 V; remove the filament, and if a buffer reads 0 % check that "
              "buffer's sensor and cable",
    "encoder_io": "the motor and magnetic encoder test failed",
}
# Each stage waits up to 30 s for the user (MC_PULL_calibration.cpp CAL_STAGE_TIMEOUT_MS).
CAL_STAGE_TIMEOUT_S = 30.0
# The firmware sends a status every 500 ms while an operation is active.
CAL_POLL_S = 0.5

_HEADER = struct.Struct("<BBHII")
_STATUS = struct.Struct("<B4B4B4B4BB4BBBH4f4f4hIII4B6B")
_HELLO_ACK = struct.Struct("<12sBBBBIIBB")
_CALIBRATION = struct.Struct("<BBBbfffff")
_OP_RESULT = struct.Struct("<IBBBBffI")
_SLOT = struct.Struct("<BBBBBHH20s8s")
_ACK = struct.Struct("<IBH")
_ERROR = struct.Struct("<BHI")
_FEED = struct.Struct("<BfBI")
_RUNTIME_SYNC = struct.Struct("<14f3B4B")


class BMCUError(Exception):
    """A BMCU link or command failure."""


class BMCUStoppedError(BMCUError):
    """Raised when a wait ended because its caller asked it to stop."""


class BMCUTimeoutError(BMCUError):
    """The BMCU did not answer in time."""


def crc32(data: bytes) -> int:
    """
    CRC32 as the BMCU firmware computes it over header and payload.

    :param data: bytes to checksum
    :return int: unsigned 32-bit CRC
    """
    return binascii.crc32(data) & 0xffffffff


def cobs_encode(data: bytes) -> bytes:
    """
    Consistent Overhead Byte Stuffing, so a frame holds no zero bytes.

    :param data: raw frame bytes
    :return bytes: the stuffed frame without its zero delimiters
    """
    out = bytearray([0])
    code_index = 0
    code = 1
    for value in bytearray(data):
        if value == 0:
            out[code_index] = code
            code_index = len(out)
            out.append(0)
            code = 1
        else:
            out.append(value)
            code += 1
            if code == 0xff:
                out[code_index] = code
                code_index = len(out)
                out.append(0)
                code = 1
    out[code_index] = code
    return bytes(out)


def cobs_decode(data: bytes) -> bytes:
    """
    Undo cobs_encode.

    :param data: a stuffed frame without its zero delimiters
    :return bytes: the raw frame bytes
    :raises ValueError: on a zero byte inside the frame or a truncated block
    """
    src = bytearray(data)
    out = bytearray()
    index = 0
    while index < len(src):
        code = src[index]
        if code == 0:
            error_str = "zero byte in COBS frame"
            raise ValueError(error_str)
        index += 1
        end = index + code - 1
        if end > len(src):
            error_str = "truncated COBS frame"
            raise ValueError(error_str)
        out.extend(src[index:end])
        index = end
        if (code != 0xff
            and index < len(src)):
            out.append(0)
    return bytes(out)


def encode_packet(msg_type: int, seq: int, cmd_id: int, payload: bytes = b"") -> bytes:
    """
    Build one wire frame: zero, COBS(header + payload + CRC32), zero.

    :param msg_type: message id
    :param seq: strictly increasing sequence number
    :param cmd_id: command id echoed by the reply
    :param payload: message payload
    :return bytes: the frame ready to write to the serial port
    """
    header = _HEADER.pack(PROTO_VERSION, msg_type, len(payload), seq, cmd_id)
    body = header + payload
    return b"\x00" + cobs_encode(body + struct.pack("<I", crc32(body))) + b"\x00"


def decode_packet(decoded: bytes) -> Tuple[int, int, int, bytes]:
    """
    Check and split a COBS-decoded frame.

    :param decoded: header + payload + CRC32
    :return tuple: (msg_type, seq, cmd_id, payload)
    :raises ValueError: on a short frame, bad CRC, foreign protocol version or length
    """
    if len(decoded) < _HEADER.size + 4:
        error_str = "short packet"
        raise ValueError(error_str)
    body = decoded[:-4]
    stored_crc: int = struct.unpack_from("<I", decoded, len(decoded) - 4)[0]
    if crc32(body) != stored_crc:
        error_str = "CRC mismatch"
        raise ValueError(error_str)
    version, msg_type, length, seq, cmd_id = _HEADER.unpack_from(body)
    if version != PROTO_VERSION:
        error_str = f"unsupported protocol version {version}"
        raise ValueError(error_str)
    payload = body[_HEADER.size:]
    if len(payload) != length:
        error_str = "payload length mismatch"
        raise ValueError(error_str)
    return int(msg_type), int(seq), int(cmd_id), bytes(payload)


class StreamDecoder:
    """Splits a serial byte stream on zero delimiters and decodes each frame."""

    def __init__(self, max_frame: int = MAX_FRAME) -> None:
        """
        Start with an empty buffer.

        :param max_frame: bytes after which a frame without a delimiter is dropped
        """
        self._buffer = bytearray()
        self._discarding = False
        self.max_frame = max_frame
        self.errors = 0

    def feed(self, data: bytes) -> List[Tuple[int, int, int, bytes]]:
        """
        Consume bytes and return every complete, valid packet in them.

        :param data: bytes read from the serial port
        :return list: decode_packet tuples, oldest first
        """
        packets: List[Tuple[int, int, int, bytes]] = []
        for value in bytearray(data):
            if value == 0:
                if self._discarding:
                    self._discarding = False
                    self._buffer[:] = b""
                    continue
                if self._buffer:
                    frame = bytes(self._buffer)
                    self._buffer[:] = b""
                    try:
                        packets.append(decode_packet(cobs_decode(frame)))
                    except (ValueError, struct.error):
                        self.errors += 1
                continue
            if self._discarding:
                continue
            if len(self._buffer) >= self.max_frame:
                self._buffer[:] = b""
                self._discarding = True
                self.errors += 1
                continue
            self._buffer.append(value)
        return packets


def parse_hello(payload: bytes) -> Dict[str, Any]:
    """
    Decode a HELLO_ACK.

    :param payload: HELLO_ACK payload
    :return dict: uid, firmware, firmware_tuple, protocol, capabilities, session_id,
        channels, load_pressure_pct
    :raises ValueError: on a wrong length, blank UID or zero session id
    """
    if len(payload) != _HELLO_ACK.size:
        error_str = "invalid hello length"
        raise ValueError(error_str)
    (uid, major, minor, patch, proto, caps, session, channels,
     load_pressure_pct) = _HELLO_ACK.unpack_from(payload)
    if uid in (b"\x00" * 12, b"\xff" * 12):
        error_str = "invalid hardware UID"
        raise ValueError(error_str)
    if session == 0:
        error_str = "invalid zero session id"
        raise ValueError(error_str)
    return {
        "uid": uid.hex().upper(), "firmware": f"{major}.{minor}.{patch}",
        "firmware_tuple": (int(major), int(minor), int(patch)), "protocol": int(proto),
        "capabilities": int(caps), "session_id": int(session), "channels": int(channels),
        "load_pressure_pct": int(load_pressure_pct),
    }


def parse_status(payload: bytes) -> Dict[str, Any]:
    """
    Decode a STATUS frame.

    :param payload: STATUS payload
    :return dict: per-channel lists (route_state, motion, present, buffer_pct, meters,
        buffer_raw, motor_pwm), the masks and flags, session and event counters and the
        active operation fields
    :raises ValueError: on a wrong length or an out-of-range field
    """
    if len(payload) != _STATUS.size:
        error_str = f"invalid status payload length {len(payload)}"
        raise ValueError(error_str)
    v = _STATUS.unpack(payload)
    now_channel = int(v[0])
    route_state = [int(x) for x in v[1:5]]
    motion = [int(x) for x in v[5:9]]
    present = [int(x) for x in v[9:13]]
    buffer_pct = [int(x) for x in v[13:17]]
    cal_valid_mask = int(v[17])
    capture_mask = [int(x) for x in v[18:22]]
    encoder_mask, connected_mask, error_flags = int(v[22]), int(v[23]), int(v[24])
    meters = [float(x) for x in v[25:29]]
    buffer_raw = [float(x) for x in v[29:33]]
    pwm = [int(x) for x in v[33:37]]
    session_id, event_counter, active_op_id = int(v[37]), int(v[38]), int(v[39])
    op_type, op_channel, op_state, op_reason = (int(x) for x in v[40:44])
    auto = [int(x) for x in v[44:50]]
    if any(value not in ROUTE_NAMES for value in route_state):
        error_str = "status contains an invalid route state"
        raise ValueError(error_str)
    if any(value not in MOTION_NAMES for value in motion):
        error_str = "status contains an invalid motion state"
        raise ValueError(error_str)
    if any(value not in (0, 1) for value in present):
        error_str = "status contains an invalid filament-present flag"
        raise ValueError(error_str)
    if any(value > 100 for value in buffer_pct):
        error_str = "status contains an invalid buffer percentage"
        raise ValueError(error_str)
    if (op_type not in OP_TYPES
        or op_state not in OP_STATES):
        error_str = "status contains an invalid operation field"
        raise ValueError(error_str)
    return {
        "now_channel": now_channel, "route_state": route_state, "motion": motion,
        "present": present, "buffer_pct": buffer_pct, "calibration_valid_mask": cal_valid_mask,
        "calibration_capture_mask": capture_mask, "encoder_io_mask": encoder_mask,
        "connected_mask": connected_mask, "error_flags": error_flags, "meters": meters,
        "buffer_raw": buffer_raw, "motor_pwm": pwm, "session_id": session_id,
        "event_counter": event_counter, "active_op_id": active_op_id,
        "active_op_type": op_type, "active_op_channel": op_channel,
        "active_op_state": op_state, "active_op_reason": OP_REASON.get(op_reason, str(op_reason)),
        "auto_calibration": {
            "active": auto[4] == OP_STATE_RUNNING,
            "stage": auto[0], "progress": auto[1], "selected_mask": auto[2],
            "done_mask": auto[3], "state": auto[4],
            "reason": OP_REASON.get(auto[5], str(auto[5])),
            "channel": op_channel if op_type == OP_BUFFER_CALIBRATION else 0xff,
        },
    }


def parse_calibration(payload: bytes) -> Dict[str, Any]:
    """
    Decode one channel's buffer CALIBRATION record.

    :param payload: CALIBRATION payload
    :return dict: channel, capture_mask, valid, polarity, current_raw, offset, minimum,
        neutral, maximum
    :raises ValueError: on a wrong length or channel
    """
    if len(payload) != _CALIBRATION.size:
        error_str = "invalid calibration length"
        raise ValueError(error_str)
    (ch, mask, valid, polarity, current, offset, minimum, neutral,
     maximum) = _CALIBRATION.unpack_from(payload)
    if ch >= CHANNELS:
        error_str = "invalid calibration channel"
        raise ValueError(error_str)
    return {
        "channel": int(ch), "capture_mask": int(mask), "valid": bool(valid),
        "polarity": int(polarity), "current_raw": float(current), "offset": float(offset),
        "minimum": float(minimum), "neutral": float(neutral), "maximum": float(maximum),
    }


def parse_snapshot(payload: bytes) -> Dict[str, Any]:
    """
    Decode a SNAPSHOT: a STATUS followed by the four CALIBRATION records.

    :param payload: SNAPSHOT payload
    :return dict: status (parse_status) and calibration (list of parse_calibration)
    :raises ValueError: on a wrong length or calibration order
    """
    expected = _STATUS.size + CHANNELS * _CALIBRATION.size
    if len(payload) != expected:
        error_str = f"invalid snapshot payload length {len(payload)}"
        raise ValueError(error_str)
    status = parse_status(payload[:_STATUS.size])
    calibrations = []
    offset = _STATUS.size
    for channel in range(CHANNELS):
        calibration = parse_calibration(payload[offset:offset + _CALIBRATION.size])
        if calibration["channel"] != channel:
            error_str = "snapshot calibration channel order mismatch"
            raise ValueError(error_str)
        calibrations.append(calibration)
        offset += _CALIBRATION.size
    return {"status": status, "calibration": calibrations}


def parse_op_result(payload: bytes) -> Dict[str, Any]:
    """
    Decode an OP_RESULT.

    :param payload: OP_RESULT payload
    :return dict: op_id, type, channel, state, reason_code, reason, target_mm,
        measured_mm, duration_ms and ok (state is DONE)
    :raises ValueError: on a wrong length or field
    """
    if len(payload) != _OP_RESULT.size:
        error_str = "invalid operation result length"
        raise ValueError(error_str)
    (op_id, op_type, ch, state, reason, target_mm, measured_mm,
     duration_ms) = _OP_RESULT.unpack_from(payload)
    if (op_type not in OP_TYPES
        or state not in OP_STATES):
        error_str = "invalid operation result field"
        raise ValueError(error_str)
    return {
        "op_id": int(op_id), "type": int(op_type), "channel": int(ch), "state": int(state),
        "reason_code": int(reason), "reason": OP_REASON.get(reason, str(reason)),
        "target_mm": float(target_mm), "measured_mm": float(measured_mm),
        "duration_ms": int(duration_ms), "ok": state == OP_STATE_DONE,
    }


def parse_slot(payload: bytes) -> Dict[str, Any]:
    """
    Decode a SLOT_INFO record.

    :param payload: SLOT_INFO payload
    :return dict: channel, color (RRGGBB), temperature_min, temperature_max, name, material
    :raises ValueError: on a wrong length or channel
    """
    if len(payload) != _SLOT.size:
        error_str = "invalid slot length"
        raise ValueError(error_str)
    ch, r, g, b, _alpha, tmin, tmax, name, material = _SLOT.unpack_from(payload)
    if ch >= CHANNELS:
        error_str = "invalid slot channel"
        raise ValueError(error_str)
    return {
        "channel": int(ch), "color": f"{r:02X}{g:02X}{b:02X}", "temperature_min": int(tmin),
        "temperature_max": int(tmax),
        "name": name.split(b"\0", 1)[0].decode("utf-8", "replace"),
        "material": material.split(b"\0", 1)[0].decode("ascii", "replace"),
    }


def parse_ack(payload: bytes) -> Tuple[int, bool, int]:
    """
    Decode an ACK.

    :param payload: ACK payload
    :return tuple: (echoed cmd_id, ok, error code)
    :raises ValueError: on a wrong length
    """
    if len(payload) != _ACK.size:
        error_str = "invalid ACK length"
        raise ValueError(error_str)
    echo, ok, err = _ACK.unpack_from(payload)
    return int(echo), bool(ok), int(err)


def parse_error(payload: bytes) -> Tuple[int, int, int]:
    """
    Decode an ERROR.

    :param payload: ERROR payload
    :return tuple: (channel, error code, details)
    :raises ValueError: on a wrong length
    """
    if len(payload) != _ERROR.size:
        error_str = "invalid ERROR length"
        raise ValueError(error_str)
    channel, code, details = _ERROR.unpack_from(payload)
    return int(channel), int(code), int(details)


def parse_rgb(color: str) -> Tuple[int, int, int]:
    """
    Turn an RRGGBB string (with or without a leading #) into an RGB tuple.

    :param color: six hex digits
    :return tuple: (red, green, blue), each 0..255
    :raises ValueError: when the text is not six hex digits
    """
    text = color.strip().lstrip("#")
    if (len(text) != 6
        or any(ch not in "0123456789abcdefABCDEF" for ch in text)):
        error_str = f"color must be RRGGBB, got {color!r}"
        raise ValueError(error_str)
    return int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16)


def pack_feed(channel: int, millimeters: float, contact_pct: int, timeout_ms: int) -> bytes:
    """
    Payload of FEED_TO_CONTACT and FEED_DISTANCE, range checked as the firmware does.

    :param channel: 0-based channel
    :param millimeters: feed limit, 5..5000 mm
    :param contact_pct: buffer percentage that counts as contact, 55..98
    :param timeout_ms: operation timeout, 250..300000 ms
    :return bytes: the 10-byte payload
    :raises ValueError: on an out-of-range value
    """
    if not 0 <= channel < CHANNELS:
        error_str = f"channel must be within 0..{CHANNELS - 1}"
        raise ValueError(error_str)
    if not 5.0 <= millimeters <= 5000.0:
        error_str = "feed distance must be within 5..5000 mm"
        raise ValueError(error_str)
    if not 55 <= contact_pct <= 98:
        error_str = "contact percentage must be within 55..98"
        raise ValueError(error_str)
    if not 250 <= timeout_ms <= 300000:
        error_str = "operation timeout must be within 250..300000 ms"
        raise ValueError(error_str)
    return _FEED.pack(channel, millimeters, contact_pct, timeout_ms)


def pack_slot(channel: int, color: str, name: str, tmin: int, tmax: int, material: str) -> bytes:
    """
    Payload of SET_SLOT_INFO: the colour and labels the BMCU shows for a channel.

    :param channel: 0-based channel
    :param color: RRGGBB
    :param name: shown name, cut to 20 UTF-8 bytes
    :param tmin: minimum material temperature, 0..65535
    :param tmax: maximum material temperature, tmin..65535
    :param material: material code, cut to 8 ASCII characters
    :return bytes: the 37-byte payload
    :raises ValueError: on an out-of-range value or a bad colour
    """
    if not 0 <= channel < CHANNELS:
        error_str = f"channel must be within 0..{CHANNELS - 1}"
        raise ValueError(error_str)
    if (not 0 <= tmin <= 65535
        or not tmin <= tmax <= 65535):
        error_str = "slot temperatures must be within 0..65535 with minimum <= maximum"
        raise ValueError(error_str)
    r, g, b = parse_rgb(color)
    name_bytes = bytearray()
    for character in name:
        item = character.encode("utf-8")
        if len(name_bytes) + len(item) > 20:
            break
        name_bytes.extend(item)
    material_bytes = material.encode("ascii", "replace")[:8]
    return _SLOT.pack(channel, r, g, b, 0xff, tmin, tmax, bytes(name_bytes).ljust(20, b"\0"),
                      material_bytes.ljust(8, b"\0"))


def pack_runtime_sync(load_pressure_pct: int, load_speed: float, pull_speed: float,
                      pull_speed_end: float, jam_timeout_ms: float,
                      before_pullback_target_pct: int, retract_mm: List[float],
                      autoload_mm: List[float], rgb: Tuple[int, int, int]) -> bytes:
    """
    Payload of RUNTIME_SYNC: the motion settings the BMCU runs with while this host is
    connected. The firmware only follows host motion commands after a valid sync. The
    policy bytes are fixed to host control (standalone off), so the BMCU never loads or
    unloads on its own while AFC drives it.

    :param load_pressure_pct: buffer pressure held while feeding, 75..95
    :param load_speed: feed speed in mm/s, 10..120
    :param pull_speed: pull-back speed in mm/s, 10..120
    :param pull_speed_end: pull-back speed near its end in mm/s, 4..40
    :param jam_timeout_ms: time without movement that counts as a jam, 1000..120000
    :param before_pullback_target_pct: buffer target of the gentle pre-unload retract, 20..60
    :param retract_mm: pull-back length per channel, four values of 10..2000
    :param autoload_mm: autoload length per channel, four values of 10..1000
    :param rgb: colour of the BMCU's system LED
    :return bytes: the 63-byte payload
    :raises ValueError: on an out-of-range value
    """
    if not 75 <= load_pressure_pct <= 95:
        error_str = "load_pressure_pct must be within 75..95"
        raise ValueError(error_str)
    if (not 10.0 <= load_speed <= 120.0
        or not 10.0 <= pull_speed <= 120.0):
        error_str = "load_speed and pull_speed must be within 10..120 mm/s"
        raise ValueError(error_str)
    if not 4.0 <= pull_speed_end <= 40.0:
        error_str = "pull_speed_end must be within 4..40 mm/s"
        raise ValueError(error_str)
    if not 1000.0 <= jam_timeout_ms <= 120000.0:
        error_str = "jam_timeout must be within 1..120 s"
        raise ValueError(error_str)
    if not 20 <= before_pullback_target_pct <= 60:
        error_str = "before_pullback_target_pct must be within 20..60"
        raise ValueError(error_str)
    if (len(retract_mm) != CHANNELS
        or any(not 10.0 <= value <= 2000.0 for value in retract_mm)):
        error_str = "four pull-back lengths of 10..2000 mm are required"
        raise ValueError(error_str)
    if (len(autoload_mm) != CHANNELS
        or any(not 10.0 <= value <= 1000.0 for value in autoload_mm)):
        error_str = "four autoload lengths of 10..1000 mm are required"
        raise ValueError(error_str)
    values = [float(load_pressure_pct), float(load_speed), float(pull_speed),
              float(pull_speed_end), float(jam_timeout_ms), float(before_pullback_target_pct)]
    values += [value / 1000.0 for value in retract_mm]
    values += [value / 1000.0 for value in autoload_mm]
    standalone = 0
    autonomous_assist = 0
    autonomous_unload = 0
    policy_version = 1
    return _RUNTIME_SYNC.pack(*values, rgb[0], rgb[1], rgb[2], standalone, autonomous_assist,
                              autonomous_unload, policy_version)


# Serial link
class _PendingRequest:
    """A sent command waiting for its reply, woken through a reactor completion."""

    def __init__(self, cmd_id: int, expected: Tuple[int, ...], completion: Any) -> None:
        """
        Remember what reply types finish this request.

        :param cmd_id: the command id the reply echoes
        :param expected: reply message ids that complete the request
        :param completion: reactor completion the waiter sleeps on
        """
        self.cmd_id = cmd_id
        self.expected = expected
        self.completion = completion
        self.result: Optional[Tuple[str, Any]] = None

    def complete(self, value: Any) -> None:
        """
        Finish the request with a reply value.

        :param value: decoded reply
        """
        if self.result is None:
            self.result = ("ok", value)
            self.completion.complete(True)

    def fail(self, message: str) -> None:
        """
        Finish the request with an error.

        :param message: why it failed
        """
        if self.result is None:
            self.result = ("error", message)
            self.completion.complete(True)


class BMCUConnection:
    """
    Serial link to one BMCU on Klipper's reactor.

    Opens the port non-blocking, reads through reactor.register_fd, and matches replies to
    requests by the command id the firmware echoes. Keeps the firmware's host session alive
    with a PING heartbeat and reconnects with backoff when the link drops.
    """

    def __init__(self, reactor: Reactor, serial_port: str, logger: Any,
                 baud_rate: int = DEFAULT_BAUD, name: str = "BMCU") -> None:
        """
        Prepare the link state. Nothing is opened until connect().

        :param reactor: Klipper reactor for fd registration, timers and completions
        :param serial_port: path of the BMCU's serial device
        :param logger: AFC logger
        :param baud_rate: serial baud rate
        :param name: unit name for log lines
        """
        self._reactor = reactor
        self._serial_port = serial_port
        self._logger = logger
        self._baud_rate = baud_rate
        self._name = name

        self._serial: Optional[Any] = None
        self._fd_handle: Any = None
        self._decoder = StreamDecoder()
        self._port_open = False
        self._ready = False
        self._seq = 0
        self._cmd_id = 1
        self._last_rx_seq: Optional[int] = None
        self._last_rx_time = 0.0
        self._session_id = 0
        self._pending: Dict[int, _PendingRequest] = {}

        self._heartbeat_timer: Any = None
        self._tx = bytearray()
        self._tx_timer: Any = None
        self._tx_since = 0.0
        self._reconnect_timer: Any = None
        self._reconnect_backoff = RECONNECT_BACKOFF_MIN
        self.reconnect_enabled = True

        # Set by the unit before connect(); sent on every handshake.
        self.runtime_payload: Optional[bytes] = None
        self.hello: Dict[str, Any] = {}
        self.status: Dict[str, Any] = {}
        # Counts every status the unit sends, so a wait can tell a fresh frame from the
        # cached one (BMCU-Klipper's status_revision).
        self.status_revision = 0
        self.calibration: List[Dict[str, Any]] = []
        self.last_op: Optional[Dict[str, Any]] = None

        self.status_callback: Optional[Callable[[Dict[str, Any]], None]] = None
        self.reconnect_callback: Optional[Callable[[], None]] = None
        self.disconnect_callback: Optional[Callable[[], None]] = None

    @property
    def connected(self) -> bool:
        """
        Whether the handshake finished and commands may be sent.

        :return bool: True once HELLO, SESSION_CONFIRM, RUNTIME_SYNC and the snapshot are done
        """
        return self._ready

    @property
    def port_open(self) -> bool:
        """
        Whether the serial port is open (the handshake may still be running).

        :return bool: True while the port is open
        """
        return self._port_open

    def _next_cmd_id(self) -> int:
        """
        The next command id; never 0, which the firmware uses for unsolicited frames.

        :return int: command id
        """
        value = self._cmd_id
        self._cmd_id = (self._cmd_id + 1) & 0xffffffff
        if self._cmd_id == 0:
            self._cmd_id = 1
        return value

    def _next_seq(self) -> int:
        """
        The next sequence number. The firmware drops frames that do not increase it.

        :return int: sequence number
        """
        value = self._seq
        self._seq = (self._seq + 1) & 0xffffffff
        return value

    def _accept_rx_seq(self, seq: int) -> bool:
        """
        Drop a frame whose sequence number did not move forward (a replay or a reorder).

        :param seq: sequence number of the received frame
        :return bool: True when the frame is new
        """
        if self._last_rx_seq is None:
            self._last_rx_seq = seq
            return True
        delta = (seq - self._last_rx_seq) & 0xffffffff
        if (delta == 0
            or delta >= 0x80000000):
            return False
        self._last_rx_seq = seq
        return True

    def connect(self) -> None:
        """
        Open the port the way BMCU-Klipper v1.1.1 does (bmcu_transportd.py 519-543), let it
        settle for CONNECT_SETTLE_S (same file, 567-569) without blocking the reactor, and run
        the handshake: HELLO, SESSION_CONFIRM, RUNTIME_SYNC and the first snapshot. Leaves
        the port closed again when any step fails.

        :raises BMCUError: when pyserial is missing, the port cannot be opened, the
            firmware is unsupported or the handshake fails
        """
        if self._ready:
            return
        if self.runtime_payload is None:
            error_str = f"BMCU {self._name}: runtime settings were not set before connect"
            raise BMCUError(error_str)
        try:
            import serial as pyserial
        except ImportError:
            error_str = "pyserial not installed. Install with: pip install pyserial"
            raise BMCUError(error_str)

        # The open sequence of BMCU-Klipper v1.1.1 scripts/bmcu_transportd.py 519-543 (the
        # same as scripts/bmcu_runtime.py 70-80): flow control off and DTR asserted, RTS
        # released, all set before open() so the port never opens with the board's reset
        # and boot lines driven by pyserial's defaults.
        port = None
        try:
            port = pyserial.Serial()
            port.port = self._serial_port
            port.baudrate = self._baud_rate
            port.timeout = 0
            # Writes never wait: send() keeps what the port did not take and retries it.
            port.write_timeout = 0
            port.rtscts = False
            port.dsrdtr = False
            port.exclusive = True
            port.dtr = True
            port.rts = False
            port.open()
            self._serial = port
            self._hold_control_lines(port)
            port.reset_input_buffer()
            port.reset_output_buffer()
        except Exception as e:
            self._serial = None
            if port is not None:
                with contextlib.suppress(Exception):
                    port.close()
            error_str = f"Failed to open BMCU serial port {self._serial_port}: {e}"
            raise BMCUError(error_str)
        self._settle()

        self._decoder = StreamDecoder()
        del self._tx[:]
        self._last_rx_seq = None
        self._session_id = 0
        self._fd_handle = self._reactor.register_fd(self._serial.fileno(), self._handle_read)
        self._port_open = True
        self._last_rx_time = self._reactor.monotonic()
        try:
            self._handshake()
        except Exception:
            self.disconnect()
            raise
        self._ready = True
        self._reconnect_backoff = RECONNECT_BACKOFF_MIN
        self._start_heartbeat()
        self._logger.info(f"BMCU {self._name}: connected on {self._serial_port}, firmware "
                          f"{self.hello.get('firmware')}, session {self._session_id}")

    def _settle(self) -> None:
        """
        Leave the freshly opened port alone for CONNECT_SETTLE_S before the first command
        (bmcu_transportd.py 567-569). Pauses the reactor, so Klipper keeps running.
        """
        self._reactor.pause(self._reactor.monotonic() + CONNECT_SETTLE_S)

    def _hold_control_lines(self, port: Any) -> None:
        """
        Right after open, set DTR and RTS again and clear HUPCL so closing the port does
        not drop the lines (bmcu_transportd.py 536-543). A failure is only logged.

        :param port: the open pyserial port
        """
        try:
            port.setDTR(True)
            port.setRTS(False)
            attrs = termios.tcgetattr(port.fileno())
            attrs[2] &= ~termios.HUPCL
            termios.tcsetattr(port.fileno(), termios.TCSANOW, attrs)
        except Exception as e:
            self._logger.debug(f"BMCU {self._name}: could not hold DTR/RTS or clear HUPCL: {e}")

    def _handshake(self) -> None:
        """
        HELLO, then confirm the session the unit hands out, push the runtime settings
        (which also enables host motion on the firmware) and take the first snapshot.

        :raises BMCUError: on a refused step, a timeout or unsupported firmware
        """
        nonce: int = struct.unpack("<I", os.urandom(4))[0]
        hello = self.request(MSG_HELLO, struct.pack("<I", nonce), (MSG_HELLO_ACK,),
                             HELLO_TIMEOUT)
        self._check_firmware(hello)
        self.hello = hello
        self._session_id = int(hello["session_id"])
        self.request(MSG_SESSION_CONFIRM, struct.pack("<I", self._session_id))
        assert self.runtime_payload is not None
        self.request(MSG_RUNTIME_SYNC, self.runtime_payload, (MSG_ACK,), RUNTIME_SYNC_TIMEOUT)
        snapshot = self.request(MSG_GET_SNAPSHOT, b"", (MSG_SNAPSHOT,), HELLO_TIMEOUT)
        self.status = snapshot["status"]
        self.calibration = snapshot["calibration"]

    def _check_firmware(self, hello: Dict[str, Any]) -> None:
        """
        Refuse a unit this driver cannot drive, as BMCU-Klipper v1.1.1 does: four channels,
        protocol 1 and exactly firmware 1.0.4 (bmcu_core/device.py _validate_hello_candidate).

        :param hello: parse_hello result
        :raises BMCUError: on another channel count, protocol or firmware
        """
        if hello["channels"] != CHANNELS:
            error_str = (f"BMCU {self._name}: unsupported BMCU channel count "
                         f"{hello['channels']}; expected {CHANNELS}")
            raise BMCUError(error_str)
        if (hello["protocol"] == PROTO_VERSION
            and hello["firmware_tuple"] == REQUIRED_FIRMWARE):
            return
        reported = hello["firmware"] or "unknown"
        if hello["protocol"] != PROTO_VERSION:
            error_str = (f"BMCU {self._name}: BMCU protocol {hello['protocol']} / firmware "
                         f"{reported} is not supported for operation; firmware "
                         f"{REQUIRED_FIRMWARE_TEXT} is required. Flash BMCU-Klipper's firmware "
                         f"{REQUIRED_FIRMWARE_TEXT}.")
        else:
            error_str = (f"BMCU {self._name}: BMCU firmware {reported} is not supported for "
                         f"operation; firmware {REQUIRED_FIRMWARE_TEXT} is required. Flash "
                         f"BMCU-Klipper's firmware {REQUIRED_FIRMWARE_TEXT}.")
        raise BMCUError(error_str)

    def disconnect(self) -> None:
        """
        Close the port, fail every waiting request and stop the heartbeat.
        """
        was_ready = self._ready
        self._ready = False
        self._port_open = False
        self._stop_heartbeat()
        self._stop_tx()
        del self._tx[:]
        if self._fd_handle is not None:
            with contextlib.suppress(Exception):
                self._reactor.unregister_fd(self._fd_handle)
            self._fd_handle = None
        if self._serial is not None:
            with contextlib.suppress(Exception):
                self._serial.close()
            self._serial = None
        for pending in list(self._pending.values()):
            pending.fail(f"BMCU {self._name}: link closed")
        self._pending.clear()
        if was_ready:
            self._logger.info(f"BMCU {self._name}: disconnected")
            if self.disconnect_callback is not None:
                try:
                    self.disconnect_callback()
                except Exception as e:
                    self._logger.warning(f"BMCU {self._name}: disconnect callback failed: {e}")

    def _link_lost(self, reason: str) -> None:
        """
        Drop the link after a read, write or protocol failure and arrange a reconnect.

        :param reason: what went wrong, for the log
        """
        self._logger.warning(f"BMCU {self._name}: {reason}, reconnecting")
        self.disconnect()
        self.schedule_reconnect()

    def schedule_reconnect(self) -> None:
        """
        Try connect() again after the current backoff, growing it on each failure.
        """
        if not self.reconnect_enabled:
            return
        delay = self._reconnect_backoff
        self._reconnect_backoff = min(self._reconnect_backoff * RECONNECT_BACKOFF_FACTOR,
                                      RECONNECT_BACKOFF_MAX)
        if self._reconnect_timer is not None:
            with contextlib.suppress(Exception):
                self._reactor.unregister_timer(self._reconnect_timer)
        self._logger.info(f"BMCU {self._name}: reconnect in {delay:.0f}s")
        self._reconnect_timer = self._reactor.register_timer(self._reconnect_tick,
                                                             self._reactor.monotonic() + delay)

    def _reconnect_tick(self, eventtime: float) -> float:
        """
        Reactor timer: one reconnect attempt.

        :param eventtime: reactor event time
        :return float: reactor.NEVER once connected or disabled, else the next attempt
        """
        if (not self.reconnect_enabled
            or self._ready):
            return float(self._reactor.NEVER)
        try:
            self.connect()
        except Exception as e:
            self._logger.warning(f"BMCU {self._name}: reconnect failed: {e}")
            delay = self._reconnect_backoff
            self._reconnect_backoff = min(self._reconnect_backoff * RECONNECT_BACKOFF_FACTOR,
                                          RECONNECT_BACKOFF_MAX)
            return eventtime + delay
        if self.reconnect_callback is not None:
            try:
                self.reconnect_callback()
            except Exception as e:
                self._logger.warning(f"BMCU {self._name}: reconnect callback failed: {e}")
        return float(self._reactor.NEVER)

    def _start_heartbeat(self) -> None:
        """
        Start the PING timer.
        """
        if self._heartbeat_timer is not None:
            return
        self._heartbeat_timer = self._reactor.register_timer(
            self._heartbeat_tick, self._reactor.monotonic() + HEARTBEAT_INTERVAL)

    def _stop_heartbeat(self) -> None:
        """
        Stop the PING timer.
        """
        if self._heartbeat_timer is not None:
            with contextlib.suppress(Exception):
                self._reactor.unregister_timer(self._heartbeat_timer)
            self._heartbeat_timer = None

    def _heartbeat_tick(self, eventtime: float) -> float:
        """
        Reactor timer: drop a silent link, otherwise PING so the firmware keeps the host.

        :param eventtime: reactor event time
        :return float: reactor.NEVER when the link is down, else the next tick
        """
        if not self._ready:
            return float(self._reactor.NEVER)
        silence = eventtime - self._last_rx_time
        if silence > LINK_SILENCE_LIMIT:
            self._link_lost(f"no data for {silence:.0f}s")
            return float(self._reactor.NEVER)
        try:
            self.send(MSG_PING)
        except BMCUError:
            return float(self._reactor.NEVER)
        return eventtime + HEARTBEAT_INTERVAL

    def send(self, msg_type: int, payload: bytes = b"", cmd_id: Optional[int] = None) -> int:
        """
        Write one frame without waiting for a reply.

        :param msg_type: message id
        :param payload: message payload
        :param cmd_id: command id, allocated when None
        :return int: the command id used
        :raises BMCUError: when the port is closed or the write fails (the link is then
            dropped and a reconnect scheduled)
        """
        if (not self._port_open
            or self._serial is None):
            error_str = f"BMCU {self._name} not connected"
            raise BMCUError(error_str)
        if cmd_id is None:
            cmd_id = self._next_cmd_id()
        frame = encode_packet(msg_type, self._next_seq(), cmd_id, payload)
        self._tx += frame
        try:
            self._write_pending()
        except Exception as e:
            self._link_lost(f"write failed: {e}")
            error_str = f"BMCU {self._name}: write failed: {e}"
            raise BMCUError(error_str)
        if (self._tx
            and self._tx_timer is None):
            now = self._reactor.monotonic()
            self._tx_since = now
            self._tx_timer = self._reactor.register_timer(self._tx_tick, now + TX_RETRY_S)
        return cmd_id

    def _port_writable(self) -> bool:
        """
        Whether the port takes bytes now, asked without waiting.

        :return bool: True when a write would not block
        """
        assert self._serial is not None
        return bool(select.select([], [self._serial.fileno()], [], 0)[1])

    def _write_pending(self) -> None:
        """
        Hand the port as much of the queued frames as it takes now. Never waits, so the
        reactor is not held by a full or stalled port; what is left stays queued in order.
        """
        assert self._serial is not None
        while (self._tx
               and self._port_writable()):
            taken = self._serial.write(bytes(self._tx))
            if not taken:
                break
            del self._tx[:taken]
            self._tx_since = self._reactor.monotonic()

    def _stop_tx(self) -> None:
        """
        Stop the timer that retries queued frames.
        """
        if self._tx_timer is not None:
            with contextlib.suppress(Exception):
                self._reactor.unregister_timer(self._tx_timer)
            self._tx_timer = None

    def _tx_tick(self, eventtime: float) -> float:
        """
        Reactor timer: retry the frames the port did not take, and drop the link when it
        has taken nothing for TX_STALL_S.

        :param eventtime: reactor event time
        :return float: reactor.NEVER once nothing is queued or the link is down, else the
            next retry
        """
        if (not self._port_open
            or self._serial is None):
            self._stop_tx()
            return float(self._reactor.NEVER)
        try:
            self._write_pending()
        except Exception as e:
            self._link_lost(f"write failed: {e}")
            return float(self._reactor.NEVER)
        if not self._tx:
            self._stop_tx()
            return float(self._reactor.NEVER)
        if eventtime - self._tx_since > TX_STALL_S:
            self._link_lost(f"port took no data for {TX_STALL_S}s")
            return float(self._reactor.NEVER)
        return eventtime + TX_RETRY_S

    def request(self, msg_type: int, payload: bytes = b"",
                expected: Tuple[int, ...] = (MSG_ACK,),
                timeout: float = REQUEST_TIMEOUT) -> Any:
        """
        Send a command and wait for its reply, letting the reactor run meanwhile.

        :param msg_type: message id
        :param payload: message payload
        :param expected: reply message ids that answer this command
        :param timeout: seconds to wait
        :return Any: the decoded reply (a dict for ACK, STATUS, SNAPSHOT, OP_RESULT, HELLO_ACK,
            SLOT_INFO and CALIBRATION, raw bytes otherwise)
        :raises BMCUTimeoutError: when nothing answers in time
        :raises BMCUError: when the firmware refuses the command or the link drops
        """
        if not self._port_open:
            error_str = f"BMCU {self._name} not connected"
            raise BMCUError(error_str)
        cmd_id = self._next_cmd_id()
        pending = _PendingRequest(cmd_id, expected, self._reactor.completion())
        self._pending[cmd_id] = pending
        try:
            self.send(msg_type, payload, cmd_id)
            pending.completion.wait(self._reactor.monotonic() + timeout)
        finally:
            self._pending.pop(cmd_id, None)
        if pending.result is None:
            error_str = (f"BMCU {self._name}: no reply to command 0x{msg_type:02X} "
                         f"(id {cmd_id}) within {timeout:.1f}s")
            raise BMCUTimeoutError(error_str)
        kind, value = pending.result
        if kind == "error":
            raise BMCUError(value)
        return value

    def _handle_read(self, eventtime: float) -> None:
        """
        Reactor fd callback: read what arrived and handle every complete frame.

        :param eventtime: reactor event time
        """
        if self._serial is None:
            return
        try:
            data = self._serial.read(4096)
        except Exception as e:
            self._link_lost(f"read error: {e}")
            return
        if not data:
            return
        self._last_rx_time = eventtime
        for msg_type, seq, cmd_id, payload in self._decoder.feed(data):
            try:
                self._handle_packet(msg_type, seq, cmd_id, payload)
            except Exception as e:
                self._logger.warning(f"BMCU {self._name}: rejected packet 0x{msg_type:02X}: {e}")

    def _complete(self, cmd_id: int, msg_type: int, value: Any) -> None:
        """
        Hand a reply to the request waiting for it, if that request expects this type.

        :param cmd_id: echoed command id
        :param msg_type: reply message id
        :param value: decoded reply
        """
        pending = self._pending.get(cmd_id)
        if (pending is not None
            and msg_type in pending.expected):
            pending.complete(value)

    def _handle_packet(self, msg_type: int, seq: int, cmd_id: int, payload: bytes) -> None:
        """
        Decode one frame, update the cached state and finish the request it answers.

        :param msg_type: message id
        :param seq: sequence number
        :param cmd_id: echoed command id (0 for frames the unit sends on its own)
        :param payload: message payload
        :raises ValueError: on a malformed payload
        """
        if msg_type == MSG_HELLO_ACK:
            hello = parse_hello(payload)
            self._last_rx_seq = seq
            self._complete(cmd_id, msg_type, hello)
            return
        if not self._accept_rx_seq(seq):
            return
        if msg_type == MSG_ACK:
            echo, ok, err = parse_ack(payload)
            if echo != cmd_id:
                error_str = "ACK command id mismatch"
                raise ValueError(error_str)
            pending = self._pending.get(cmd_id)
            if pending is None:
                return
            if ok:
                pending.complete({"ok": True, "error": err})
            else:
                pending.fail(f"BMCU {self._name}: command rejected, error {err}")
        elif msg_type == MSG_ERROR:
            channel, code, details = parse_error(payload)
            pending = self._pending.get(cmd_id)
            message = f"BMCU {self._name}: error {code} on channel {channel} (details {details})"
            if pending is not None:
                pending.fail(message)
            else:
                self._logger.debug(message)
        elif msg_type == MSG_STATUS:
            status = parse_status(payload)
            if (self._session_id
                and status["session_id"] != self._session_id):
                self._link_lost("session changed without a new HELLO")
                return
            self.status = status
            self.status_revision += 1
            self._complete(cmd_id, msg_type, status)
            self._notify_status(status)
        elif msg_type == MSG_SNAPSHOT:
            snapshot = parse_snapshot(payload)
            self.status = snapshot["status"]
            self.status_revision += 1
            self.calibration = snapshot["calibration"]
            self._complete(cmd_id, msg_type, snapshot)
        elif msg_type == MSG_OP_RESULT:
            result = parse_op_result(payload)
            self.last_op = result
            self._complete(cmd_id, msg_type, result)
        elif msg_type == MSG_CALIBRATION:
            calibration = parse_calibration(payload)
            if len(self.calibration) == CHANNELS:
                self.calibration[calibration["channel"]] = calibration
            self._complete(cmd_id, msg_type, calibration)
        elif msg_type == MSG_SLOT_INFO:
            self._complete(cmd_id, msg_type, parse_slot(payload))
        elif msg_type in (MSG_PONG, MSG_CAPS, MSG_CONFIG_VAL, MSG_NVM_DATA):
            self._complete(cmd_id, msg_type, payload)
        elif msg_type == MSG_JAM:
            self._logger.warning(f"BMCU {self._name}: jam reported ({payload.hex()})")
        elif msg_type in (MSG_STATE_CHANGED, MSG_MOTION_DONE):
            self._logger.debug(f"BMCU {self._name}: event 0x{msg_type:02X} {payload.hex()}")
        else:
            self._logger.debug(f"BMCU {self._name}: unknown message 0x{msg_type:02X}")

    def _notify_status(self, status: Dict[str, Any]) -> None:
        """
        Run the status callback, never letting its failure break the read path.

        :param status: parse_status result
        """
        if self.status_callback is None:
            return
        try:
            self.status_callback(status)
        except Exception as e:
            # Never silent: a runout's TOOL_UNLOAD chain runs under this.
            self._logger.error(f"BMCU {self._name}: status callback error: {e}\n"
                               f"{traceback.format_exc()}")

    # Cached status helpers
    def channel_present(self, channel: int) -> bool:
        """
        Whether filament sits in a channel (inserted and at its switch), per the last status.

        :param channel: 0-based channel
        :return bool: True when present
        """
        present = self.status.get("present")
        return bool(present[channel]) if present else False

    def channel_route(self, channel: int) -> int:
        """
        The firmware's route state for a channel, per the last status.

        :param channel: 0-based channel
        :return int: ROUTE_EMPTY, ROUTE_LOADED or ROUTE_UNCERTAIN (EMPTY without a status)
        """
        route = self.status.get("route_state")
        return int(route[channel]) if route else ROUTE_EMPTY

    def channel_motion(self, channel: int) -> int:
        """
        The motion a channel is running, per the last status.

        :param channel: 0-based channel
        :return int: a MOTION_* value (MOTION_IDLE without a status)
        """
        motion = self.status.get("motion")
        return int(motion[channel]) if motion else MOTION_IDLE

    def channel_buffer_pct(self, channel: int) -> int:
        """
        A channel's buffer position, per the last status.

        :param channel: 0-based channel
        :return int: 0..100 (0 without a status)
        """
        buffer_pct = self.status.get("buffer_pct")
        return int(buffer_pct[channel]) if buffer_pct else 0

    def channel_meters(self, channel: int) -> float:
        """
        A channel's encoder odometer, per the last status.

        :param channel: 0-based channel
        :return float: metres (0.0 without a status)
        """
        meters = self.status.get("meters")
        return float(meters[channel]) if meters else 0.0

    def channel_calibrated(self, channel: int) -> bool:
        """
        Whether a channel's buffer sensor is calibrated, per the last status.

        :param channel: 0-based channel
        :return bool: True when the firmware marks it valid
        """
        mask = int(self.status.get("calibration_valid_mask", 0))
        return bool(mask & (1 << channel))

    def channel_pwm(self, channel: int) -> int:
        """
        A channel's motor PWM, per the last status.

        :param channel: 0-based channel
        :return int: signed PWM (0 without a status)
        """
        pwm = self.status.get("motor_pwm")
        return int(pwm[channel]) if pwm else 0

    def motion_gate_blockers(self) -> List[int]:
        """
        The channels whose buffers keep the firmware's host-motion gate from opening: filament
        present, buffer calibrated and the buffer outside 5..65 %, per the last status.

        :return list: 0-based channels, in order
        """
        blockers = []
        for channel in range(CHANNELS):
            buffer_pct = self.channel_buffer_pct(channel)
            if (self.channel_present(channel)
                and self.channel_calibrated(channel)
                and (buffer_pct < HOST_MOTION_NEUTRAL_LO_PCT
                     or buffer_pct > HOST_MOTION_NEUTRAL_HI_PCT)):
                blockers.append(channel)
        return blockers

    # Commands
    def refresh(self) -> Dict[str, Any]:
        """
        Ask for a fresh STATUS.

        :return dict: parse_status result
        """
        result: Dict[str, Any] = self.request(MSG_GET_STATUS, b"", (MSG_STATUS,), 1.0)
        return result

    def set_motion(self, channel: int, motion: int) -> None:
        """
        Put a channel into a motion mode.

        :param channel: 0-based channel
        :param motion: a MOTION_* value
        """
        self.request(MSG_SET_MOTION, bytes([channel, motion]), (MSG_ACK,), 1.0)

    def mark_loaded(self, channel: int) -> None:
        """
        Tell the firmware the channel's filament is loaded through to the toolhead. This
        also stops the channel's motion.

        :param channel: 0-based channel
        """
        self.request(MSG_MARK_LOADED, bytes([channel]), (MSG_ACK,), 1.0)

    def mark_unloaded(self, channel: int) -> None:
        """
        Tell the firmware the channel's filament is back in the unit. This also stops the
        channel's motion.

        :param channel: 0-based channel
        """
        self.request(MSG_MARK_UNLOADED, bytes([channel]), (MSG_ACK,), 1.0)

    def stop_all(self) -> None:
        """
        Stop every channel and operation.
        """
        self.request(MSG_STOP_ALL, b"", (MSG_ACK,), 1.0)

    def reset_error(self) -> None:
        """
        Clear the firmware's latched errors.
        """
        self.request(MSG_RESET_ERROR, b"", (MSG_ACK,), 1.0)

    def abort_operation(self) -> None:
        """
        Abort the running operation (feed, retract or calibration).
        """
        self.request(MSG_ABORT_OP, b"", (MSG_ACK,), 1.0)

    def query_operation(self, op_id: int, timeout: float = 1.0) -> Dict[str, Any]:
        """
        Ask for an operation's result record.

        :param op_id: the operation (command) id
        :param timeout: seconds to wait
        :return dict: parse_op_result result
        """
        result: Dict[str, Any] = self.request(MSG_GET_OP_RESULT, struct.pack("<I", op_id),
                                              (MSG_OP_RESULT,), timeout)
        return result

    def runtime_sync(self, payload: Optional[bytes] = None) -> None:
        """
        Push motion settings to the firmware.

        :param payload: pack_runtime_sync result, the stored one when None
        """
        if payload is None:
            payload = self.runtime_payload
        if payload is None:
            error_str = f"BMCU {self._name}: runtime settings were not set"
            raise BMCUError(error_str)
        self.request(MSG_RUNTIME_SYNC, payload, (MSG_ACK,), RUNTIME_SYNC_TIMEOUT)

    def start_operation(self, msg_type: int, payload: bytes, label: str) -> int:
        """
        Start a firmware operation and return its id once the unit accepted it. The
        operation id is the command id; an OP_RESULT that arrives at once (a refused start)
        also completes the wait and is kept in last_op.

        :param msg_type: FEED_TO_CONTACT, FEED_DISTANCE, CHANNEL_RETRACT or CAL_AUTO_START
        :param payload: message payload
        :param label: operation name for the timeout error
        :return int: operation id
        :raises BMCUError: when the start is refused or not acknowledged
        """
        if not self._port_open:
            error_str = f"BMCU {self._name} not connected"
            raise BMCUError(error_str)
        op_id = self._next_cmd_id()
        pending = _PendingRequest(op_id, (MSG_ACK, MSG_OP_RESULT), self._reactor.completion())
        self._pending[op_id] = pending
        try:
            self.send(msg_type, payload, op_id)
            pending.completion.wait(self._reactor.monotonic() + REQUEST_TIMEOUT)
        finally:
            self._pending.pop(op_id, None)
        if pending.result is None:
            error_str = f"BMCU {self._name}: {label} start was not acknowledged"
            raise BMCUTimeoutError(error_str)
        kind, value = pending.result
        if kind == "error":
            raise BMCUError(value)
        return op_id

    def start_feed(self, msg_type: int, channel: int, millimeters: float, contact_pct: int,
                   timeout_ms: int) -> int:
        """
        Start a feed. FEED_TO_CONTACT ends when the buffer reaches contact_pct (DONE,
        contact) or the distance runs out (FAILED, distance_limit); FEED_DISTANCE ends at
        the distance (DONE, target) or when the buffer hits contact_pct first (FAILED,
        buffer_limit).

        :param msg_type: MSG_FEED_TO_CONTACT or MSG_FEED_DISTANCE
        :param channel: 0-based channel
        :param millimeters: distance limit, 5..5000
        :param contact_pct: buffer percentage that counts as contact, 55..98
        :param timeout_ms: firmware-side timeout, 250..300000
        :return int: operation id
        """
        label = "feed to contact" if msg_type == MSG_FEED_TO_CONTACT else "feed distance"
        return self.start_operation(msg_type, pack_feed(channel, millimeters, contact_pct,
                                                        timeout_ms), label)

    def start_channel_retract(self, channel: int) -> int:
        """
        Start the firmware's eject: pull the filament back until the channel's switch
        releases. Only runs on an EMPTY route with filament present and the channel idle.

        :param channel: 0-based channel
        :return int: operation id
        """
        return self.start_operation(MSG_CHANNEL_RETRACT, bytes([channel]), "channel retract")

    def start_auto_calibration(self, mask: int) -> int:
        """
        Start the buffer sensor calibration for the channels in mask.

        :param mask: channel bit mask, 1..15
        :return int: operation id
        """
        if not 1 <= mask <= 0x0f:
            error_str = "calibration channel mask must be within 1..15"
            raise ValueError(error_str)
        return self.start_operation(MSG_CAL_AUTO_START, bytes([mask]), "buffer calibration")

    def set_slot(self, channel: int, color: str, name: str, tmin: int, tmax: int,
                 material: str) -> Dict[str, Any]:
        """
        Set the colour and labels the BMCU shows for a channel.

        :param channel: 0-based channel
        :param color: RRGGBB
        :param name: shown name
        :param tmin: minimum material temperature
        :param tmax: maximum material temperature
        :param material: material code
        :return dict: the SLOT_INFO the unit stored
        """
        payload = pack_slot(channel, color, name, tmin, tmax, material)
        result: Dict[str, Any] = self.request(MSG_SET_SLOT_INFO, payload, (MSG_SLOT_INFO,),
                                              RUNTIME_SYNC_TIMEOUT)
        return result

    def wait_for_op(self, op_id: int, timeout: float,
                    interrupt: Optional[Callable[[], bool]] = None) -> Dict[str, Any]:
        """
        Wait for an operation's result, asking for it once a second. When interrupt()
        turns True the operation is aborted once and the wait continues for the result the
        abort produces.

        :param op_id: operation id from start_operation
        :param timeout: seconds to wait for the result
        :param interrupt: polled each round; True aborts the operation
        :return dict: parse_op_result result plus "interrupted" (bool)
        :raises BMCUTimeoutError: when no result arrives in time
        :raises BMCUError: when the link drops meanwhile
        """
        reactor = self._reactor
        deadline = reactor.monotonic() + timeout
        next_query = reactor.monotonic() + OP_QUERY_S
        interrupted = False
        while True:
            if not self._port_open:
                error_str = f"BMCU {self._name}: link dropped while waiting for an operation"
                raise BMCUError(error_str)
            result = self.last_op
            if (result is not None
                and result.get("op_id") == op_id):
                finished = dict(result)
                finished["interrupted"] = interrupted
                return finished
            if (not interrupted
                and interrupt is not None
                and interrupt()):
                interrupted = True
                try:
                    self.abort_operation()
                except BMCUError as e:
                    self._logger.debug(f"BMCU {self._name}: abort failed: {e}")
            now = reactor.monotonic()
            if now >= deadline:
                error_str = f"BMCU {self._name}: operation {op_id} did not finish in {timeout:.0f}s"
                raise BMCUTimeoutError(error_str)
            if now >= next_query:
                try:
                    queried = self.query_operation(op_id, 0.75)
                    if queried.get("op_id") == op_id:
                        finished = dict(queried)
                        finished["interrupted"] = interrupted
                        return finished
                except BMCUError:
                    pass
                next_query = reactor.monotonic() + OP_QUERY_S
            reactor.pause(min(deadline, reactor.monotonic() + FEED_POLL_S))

    def stop_channel(self, channel: int) -> None:
        """
        Stop whatever a channel is doing: abort a running operation on it, set it idle and
        confirm the firmware reports it idle.

        :param channel: 0-based channel
        :raises BMCUError: when the channel does not come to rest
        """
        status = self.refresh()
        if (status["active_op_state"] == OP_STATE_RUNNING
            and status["active_op_channel"] == channel):
            self.abort_operation()
            self.refresh()
        self.set_motion(channel, MOTION_IDLE)
        status = self.refresh()
        if status["motion"][channel] != MOTION_IDLE:
            error_str = f"BMCU {self._name}: channel {channel + 1} did not stop"
            raise BMCUError(error_str)


class CalibrationRun:
    """
    One buffer calibration (AFC_BMCU_CALIBRATE_BUFFER): what the stage relay has seen, the
    timer that watches it and the held lane-sync pause.
    """

    def __init__(self, conn: BMCUConnection, op_id: int, mask: int, timeout: float,
                 deadline: float) -> None:
        """
        :param conn: the link the calibration runs on
        :param op_id: the start command's operation id
        :param mask: channel mask the BMCU was told to calibrate
        :param timeout: seconds the whole calibration may take
        :param deadline: reactor time after which the watch gives up
        """
        self.conn = conn
        self.op_id = op_id
        self.mask = mask
        self.timeout = timeout
        self.deadline = deadline
        # The last (stage, channel) printed, the stage and channel of the last step seen
        # while running (the firmware clears both when it finishes) and whether the
        # firmware has reported the calibration running.
        self.key: Optional[Tuple[int, int]] = None
        self.stage: Optional[int] = None
        self.channel: Optional[int] = None
        self.seen_active = False
        self.timer: Any = None
        self.stack: Optional[contextlib.ExitStack] = None


class MotionGateWatch:
    """
    Watch a commanded motion for the firmware's closed host-motion gate.

    While the gate is closed the firmware holds every motor at PWM 0, so a channel that is
    still at PWM 0 the gate's settle time after its motion was commanded is behind a closed
    gate. Once the channel's PWM moves, the gate is open for the rest of the motion.
    """

    def __init__(self, conn: BMCUConnection, channel: int, reactor: Reactor) -> None:
        """
        Start watching from now.

        :param conn: the link whose status frames are read
        :param channel: 0-based channel that was commanded
        :param reactor: Klipper reactor for the clock
        """
        self._conn = conn
        self._channel = channel
        self._reactor = reactor
        self._started = reactor.monotonic()
        self._next_poll = 0.0
        self.opened = False
        self.closed = False

    def check(self) -> bool:
        """
        Read the channel's PWM from the last status and ask for a fresh one.

        :return bool: True once the gate is known to be closed
        """
        if (self.opened
            or self.closed):
            return self.closed
        if self._conn.channel_pwm(self._channel) != 0:
            self.opened = True
            return False
        now = self._reactor.monotonic()
        if now - self._started > HOST_MOTION_SETTLE_S:
            self.closed = True
            return True
        if now >= self._next_poll:
            with contextlib.suppress(BMCUError):
                self._conn.send(MSG_GET_STATUS)
            self._next_poll = now + GATE_POLL_S
        return False


def _median(values: Sequence[float]) -> float:
    """
    The median of a non-empty list of numbers.

    :param values: the numbers
    :return float: the middle one, the mean of the two middle ones for an even count
    """
    ordered = sorted(values)
    half = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[half])
    return (ordered[half - 1] + ordered[half]) / 2


def merger_bump(samples: Sequence[Tuple[float, float, int]], start_m: float,
                seen_m: Optional[float] = None, rise_pct: float = MERGER_BUMP_RISE_PCT,
                max_samples: int = MERGER_BUMP_SAMPLES,
                ignore_mm: float = MERGER_BUMP_IGNORE_MM,
                stalled: bool = False) -> Optional[Dict[str, Any]]:
    """
    Not in BMCU-Klipper: where a feed met the merger's bend, from its (time s, odometer m,
    buffer %) statuses, `start_m` the odometer as the filament went in and `seen_m` where
    the head sensor saw it.

    Only statuses whose odometer moved since the one before count, and only from `ignore_mm`
    from the unit up to the head sensor. A rise is a status reading `rise_pct` or more above
    its level, the median of the BUMP_LEVEL_SAMPLES moving statuses before it; it lasts while
    the statuses after it stay that high. It is a bump when it falls back within
    `max_samples` statuses. The merger point is the distance from the unit of a bump's first
    status; of several bumps, the highest above its level (the later on a tie). A rise still
    high when the sensor saw the filament is the head, not a bend.

    `stalled`: the feed ended standing short of the head. Then the rise still high at the
    last moving status is the joint that stopped it, a bump however long, and it is the
    merger point whatever else was found.

    :param samples: (seconds, odometer in metres, buffer percent) per status
    :param start_m: odometer in metres as the filament went in
    :param seen_m: odometer in metres where the head sensor saw the filament, None if not
    :param rise_pct: points above the level that count as a rise
    :param max_samples: statuses a rise may last to be a bump
    :param ignore_mm: distance from the unit before which nothing counts
    :param stalled: the feed ended short of the head
    :return Optional[dict]: None for no bump, else mm, level_pct, peak_pct, samples, stall
        and candidates (every bump found, each with the same fields)
    """
    points: List[Tuple[float, int]] = []          # (mm from the unit, buffer %), moving only
    last_m: Optional[float] = None
    for _t, m, pct in samples:
        if (last_m is not None
            and m - last_m <= ODOMETER_STILL_M):
            continue
        last_m = m
        mm = (m - start_m) * 1000.0
        if (seen_m is not None
            and mm >= (seen_m - start_m) * 1000.0):
            break
        points.append((mm, int(pct)))

    def level(i: int) -> Optional[float]:
        before = [p for _, p in points[max(0, i - BUMP_LEVEL_SAMPLES):i]]
        if len(before) < 2:
            return None
        return _median(before)

    found: List[Dict[str, Any]] = []
    i = 0
    while i < len(points):
        mm, pct = points[i]
        base = level(i)
        if (mm < ignore_mm
            or base is None
            or pct - base < rise_pct):
            i += 1
            continue
        j = i
        while (j + 1 < len(points)
               and points[j + 1][1] - base >= rise_pct):
            j += 1
        stall = stalled and j + 1 == len(points)       # still risen where the feed stood
        if (stall
            or (j + 1 < len(points)
                and j - i + 1 <= max_samples)):
            found.append({"mm": round(mm, 1), "level_pct": round(base, 1),
                          "peak_pct": max(p for _, p in points[i:j + 1]),
                          "samples": j - i + 1, "stall": stall})
        i = j + 1
    if not found:
        return None
    best = max(found, key=lambda b: (b["stall"], b["peak_pct"] - b["level_pct"], b["mm"]))
    return {**best, "candidates": [dict(b) for b in found]}


def merger_step(trace: Sequence[Sequence[float]], end_mm: Optional[float] = None,
                step_pct: float = MERGER_STEP_PCT, window: int = MERGER_STEP_SAMPLES,
                ignore_mm: float = MERGER_BUMP_IGNORE_MM) -> Optional[Dict[str, Any]]:
    """
    Not in BMCU-Klipper: where a feed's buffer stepped up and stayed up, from its statuses as
    [seconds, mm from the unit, buffer %], `end_mm` the head sensor (the route) when known.

    Only statuses whose odometer moved since the one before count, and not those within
    MERGER_STEP_TAIL_MM of `end_mm` (the arrival's rise at the head). A status departs when
    it lies more than its noise above the level (the median of the moving statuses before
    it, at least MERGER_STEP_HISTORY_MIN of them; the noise their largest deviation from it,
    at least MERGER_STEP_NOISE_MIN_PCT) and is at `ignore_mm` or more from the unit. The
    departure counts when every status of the `window` statuses from it (its own included)
    stays more than the noise above the level (a blip that falls back is no departure), one
    of them reaches `step_pct` above the level, and every status from that one to the last
    read stays within the noise of that height. The point is the first such departure's
    distance. A rise that falls back is the brief bump of `merger_bump`, not a step.

    :param trace: [seconds, mm from the unit, buffer percent] per status
    :param end_mm: mm from the unit where the head sensor saw the filament, None if not
    :param step_pct: points above the level the buffer must reach
    :param window: statuses from the departure in which it must reach them
    :param ignore_mm: distance from the unit before which nothing counts
    :return Optional[dict]: None for no step, else mm, level_pct, peak_pct, samples, stall,
        step, noise_pct, source and held_pct (the median of the window's statuses minus the
        level)
    """
    points: List[Tuple[float, int]] = []
    last_mm: Optional[float] = None
    for row in trace:
        mm, pct = float(row[1]), int(row[2])
        if (last_mm is not None
            and mm - last_mm <= ODOMETER_STILL_M * 1000.0):
            continue
        last_mm = mm
        if (end_mm is not None
            and mm >= end_mm - MERGER_STEP_TAIL_MM):
            break
        points.append((mm, pct))
    for i in range(MERGER_STEP_HISTORY_MIN, len(points)):
        mm, pct = points[i]
        before = [p for _, p in points[:i]]
        base = _median(before)
        noise = max(MERGER_STEP_NOISE_MIN_PCT, max(abs(p - base) for p in before))
        if (mm < ignore_mm
            or pct <= base + noise):
            continue
        top = base + step_pct
        span = points[i:i + window]
        if any(p <= base + noise for _, p in span):
            continue                    # a blip: back at the level
        reached = next((k for k in range(i, min(i + window, len(points)))
                        if points[k][1] >= top), None)
        if (reached is None
            or any(p < top - noise for _, p in points[reached:])):
            continue
        return {"mm": round(mm, 1), "level_pct": round(base, 1),
                "peak_pct": max(p for _, p in points[i:]), "samples": reached - i + 1,
                "stall": False, "step": True, "noise_pct": round(noise, 1),
                "source": "step", "held_pct": round(_median([p for _, p in span]) - base, 1)}
    return None


# Unit
def _bmcu_logo(name: str) -> str:
    """
    Prep console banner: a box with four spool bays and the R/E/A/D/Y letters.

    :param name: unit name shown under the box
    :return str: HTML-tagged multi-line logo string
    """
    rows = [
        "+-----------------+",
        "|      B M C U    |",
        "+---+---+---+---+-+",
        "| O | O | O | O | |",
        "+---+---+---+---+-+",
    ]
    body = "\n".join(f"{letter}  {row}" for letter, row in zip("READY", rows))
    return f"<span class=success--text>{body}</span>\n   {name}\n"


def _bmcu_logo_error(name: str) -> str:
    """
    Error variant of the prep console banner.

    :param name: unit name shown under the box
    :return str: HTML-tagged multi-line error logo string
    """
    rows = [
        "+-----------------+",
        "|      B M C U    |",
        "+-----------------+",
        "|     X ERROR     |",
        "+-----------------+",
    ]
    body = "\n".join(f"{letter}  {row}" for letter, row in zip("ERROR", rows))
    return f"<span class=error--text>{body}</span>\n   {name}\n"


class afcBMCU(afcUnit):
    """
    Four-lane BMCU driven over its own serial link.

    The BMCU moves the filament itself, so its lanes are plain [AFC_lane] sections with no
    steppers (stepperless_drive). Loads feed until the toolhead sensor triggers or the
    filament meets resistance, unloads hand the filament back to the BMCU's pull-back, and
    while a lane is in the toolhead the BMCU follows the extruder with its pressure buffer.
    The hub is virtual: the BMCU has no hub switch.
    """

    _CONNECT_MAX_RETRIES = 3
    _CONNECT_RETRY_DELAYS = (5.0, 10.0, 20.0)
    _CONNECT_WATCH_INTERVAL = 30.0
    _PREP_CONNECT_WAIT = 45.0

    def __init__(self, config: ConfigWrapper) -> None:
        """
        Configure the BMCU unit and register its gcode commands.

        :param config: Klipper ConfigWrapper for this unit section. Reads the serial port,
            the BMCU motion settings pushed with RUNTIME_SYNC, the feed and unload limits
            and the hub staging option, then registers the AFC_BMCU_* commands.
        """
        super().__init__(config)
        self.type = config.get("type", "BMCU")
        self.stepperless_drive: bool = True

        self.serial_port: str = config.get("serial_port")
        self.baud_rate = config.getint("baud_rate", DEFAULT_BAUD)

        # Motion settings the BMCU runs with (BMCU-Klipper's defaults). Pushed to the
        # firmware on every connect; the ranges are the firmware's.
        self.load_speed = config.getfloat("load_speed", 80.0, minval=10.0, maxval=120.0)
        self.pull_speed = config.getfloat("pull_speed", 80.0, minval=10.0, maxval=120.0)
        self.pull_speed_end = config.getfloat("pull_speed_end", 12.0, minval=4.0, maxval=40.0)
        self.load_pressure_pct = config.getint("load_pressure_pct", 82, minval=75, maxval=95)
        self.jam_timeout = config.getfloat("jam_timeout", 20.0, minval=1.0, maxval=120.0)
        self.before_pullback_target_pct = config.getint("before_pullback_target_pct", 40,
                                                        minval=20, maxval=60)
        # The unload's pull-back length. The firmware stops earlier when the channel's
        # switch releases, then feeds forward until it triggers again, so the tip parks at
        # the switch. Set it longer than the toolhead-to-BMCU path.
        self.unload_retract = config.getfloat("unload_retract", 200.0, minval=10.0,
                                              maxval=2000.0)
        self.autoload_length = config.getfloat("autoload_length", 120.0, minval=10.0,
                                               maxval=1000.0)
        self.system_led_color = config.get("system_led_color", "FFFFFF")
        try:
            self._system_led_rgb = parse_rgb(self.system_led_color)
        except ValueError as e:
            error_str = f"[{config.get_name()}] system_led_color: {e}"
            raise error(error_str)

        # Feeding: a load stops when the buffer reaches load_contact_pct (filament meets
        # resistance) or the toolhead sensor triggers, whichever comes first.
        self.load_contact_pct = config.getint("load_contact_pct", 82, minval=55, maxval=98)
        # Buffer percentage that ends a feed to the head sensor short of it. BMCU-Klipper
        # feeds a U1 head at 98 (manager._start_endpoint_arrival_operation).
        self.arrival_contact_pct = config.getint("arrival_contact_pct", self.load_contact_pct,
                                                 minval=55, maxval=98)
        self.feed_timeout = config.getfloat("feed_timeout", 100.0, minval=1.0, maxval=300.0)
        self.unload_timeout = config.getfloat("unload_timeout", 60.0, minval=1.0)
        # Off: an unload stops with the tip just out of the head (Unloaded, for lanes behind
        # passive rewinders). On: the BMCU pulls the tip back from the head to behind the
        # merger (the hub's afc_bowden_length plus hub_clear_move_dis) and leaves it there.
        self.rewind_on_unload = config.getboolean("rewind_on_unload", False)
        # With rewind_on_unload off: how far the BMCU pulls the tip back from the head once
        # the head is clear, so it does not rest at the head's entry. 0 leaves it there.
        self.unload_head_retract = config.getfloat("unload_head_retract", 100.0, minval=0.0,
                                                   maxval=PULL_MAX_MM)
        if 0.0 < self.unload_head_retract < PULL_MIN_MM:
            error_str = (f"[{config.get_name()}] unload_head_retract must be 0 or at least "
                         f"{PULL_MIN_MM:.0f}, got {self.unload_head_retract}")
            raise error(error_str)
        # A load finds another lane unloaded but not retracted (its tip sits past the
        # merger in the shared path): ask retracts it only on the user's say, unit has the
        # BMCU retract it by itself. rewind_on_unload also retracts by itself.
        self.lane_change_retract = config.get("lane_change_retract", "ask").lower()
        if self.lane_change_retract not in LANE_CHANGE_RETRACT_MODES:
            error_str = (f"[{config.get_name()}] lane_change_retract must be one of "
                         f"{', '.join(LANE_CHANGE_RETRACT_MODES)}, got "
                         f"'{self.lane_change_retract}'")
            raise error(error_str)
        self._unit_load_to_hub = config.getboolean("load_to_hub", None)

        # Snapmaker U1 heads (an extruder with u1_filament_sensor_name), from BMCU-Klipper
        # v1.1.1: the bite and capture pushes after the head sensor (manager.py [bmcu]
        # defaults), the rest of the extruder's tool_stn to the nozzle, the coil thresholds
        # that confirm it and the park wait before the pull-back (presets.py snapmaker_u1).
        self.bite_mm = config.getfloat("bite_mm", 8.0, minval=1.0, maxval=40.0)
        self.bite_feed = config.getint("bite_feed", 180, minval=10, maxval=3000)
        self.capture_mm = config.getfloat("capture_mm", 28.0, minval=1.0, maxval=150.0)
        self.capture_feed = config.getint("capture_feed", 300, minval=10, maxval=5000)
        # How many times in all the load tries the bite, the push and the coil check
        # (manager.py bite_retries: attempts in all, 1..3, default 2).
        self.bite_retries = config.getint("bite_retries", 2, minval=1, maxval=3)
        # Not in BMCU-Klipper, which fails here: how many times a feed to the head
        # sensor that met resistance short of it is pulled back and fed again. 0 fails at
        # the first stop.
        self.feed_retries = config.getint("feed_retries", 2, minval=0, maxval=5)
        # The back-and-forth PREP uses to find a strand held by the gears, capped per lane by
        # how far its tip is from the channel switch.
        self.prep_pull_distance = config.getfloat("prep_pull_distance", 100.0,
                                                  minval=PREP_PULL_MIN_MM, maxval=PULL_MAX_MM)
        # Extension, ours: how far each lane of a head is pulled back, and fed back when the
        # head sensor still reads, to find whose strand the sensor reads before a load.
        self.head_probe_distance = config.getfloat("head_probe_distance", 50.0,
                                                   minval=PULL_MIN_MM, maxval=PULL_MAX_MM)
        self.u1_coil_threshold_hard = config.getfloat("u1_coil_threshold_hard", 1500.0, minval=0.0)
        self.u1_coil_threshold_soft = config.getfloat("u1_coil_threshold_soft", 800.0, minval=0.0)
        self.u1_prestage_park_timeout = config.getfloat("u1_prestage_park_timeout", 20.0,
                                                        minval=0.0, maxval=60.0)
        # BMCU-Klipper docks a U1 head before the pull-back of an unload. A swap picks the
        # head up again right after, so by default it stays on the carriage.
        self.u1_park_on_unload = config.getboolean("u1_park_on_unload", False)
        # A lane left following the extruder runs its motor whenever the buffer leaves its
        # band, with no stall cutoff, so a lane only follows while the toolhead is active
        # (Klipper's idle_timeout state Printing: a move or a running command).
        self.stop_follow_on_idle = config.getboolean("stop_follow_on_idle", True)
        # The firmware's idle motion is not passive: with filament at the switch it drives
        # the motor whenever the buffer is under 30% or over 70%, with no stall cutoff. A
        # channel with filament therefore rests in STOP_ON_USE (motor off) whenever the
        # toolhead is still and no operation runs, and is set idle again for an operation.
        self.passive_when_idle = config.getboolean("passive_when_idle", True)
        # Channel readings written to AFC.log (never the console): a status is asked for
        # every readings_log_interval seconds (0: off) and logged while a motor runs or an
        # operation is active, on a state change, or every readings_log_idle_interval.
        self.readings_log_interval = config.getfloat("readings_log_interval", 2.0, minval=0.0,
                                                     maxval=60.0)
        self.readings_log_idle_interval = config.getfloat("readings_log_idle_interval", 60.0,
                                                          minval=1.0, maxval=3600.0)
        self._feeder_saved: set[str] = set()
        # Lanes unloaded with the tip left past the merger and not retracted yet: they are in
        # the way of a swap, unlike a lane staged behind the merger. AFC's loaded_to_hub cannot
        # say so (for a virtual hub it is the lane's load state, true for any lane with
        # filament in its channel), and AFC persists no per-lane field a unit can use, so the
        # unit keeps them in the units' state file next to AFC's var file (<VarFile>.bmcu).
        # Three more records live there,
        # each lane in at most one of the four: staged behind the merger (staged), the tip at the
        # head sensor short of the extruder (at_head), or the coil confirmed the nozzle and
        # the BMCU could not be committed (in_tool).
        self._unretracted: set[str] = set()
        self._at_head: set[str] = set()
        self._in_tool: set[str] = set()
        # A lane staged at the merger by the staging feed (load_to_hub), or rewound there.
        # short of it. AFC's own loaded_to_hub no longer says so: it follows the channel's
        # presence.
        self._staged: set[str] = set()
        self._records: Dict[str, set[str]] = {
            "in_tool": self._in_tool, "at_head": self._at_head,
            "unretracted": self._unretracted, "staged": self._staged}
        # Lanes still to read their staged state from AFC's restored loaded_to_hub, set when
        # the state file has no staged record (see _migrate_staged_record).
        self._migrate_staged: set[str] = set()
        # Not in BMCU-Klipper: what a dist_hub measure learned per lane, kept in the state file
        # as {lane: {"route_mm": unit to head sensor, "merger_mm": unit to merger}}. The
        # lanes share the merger-to-head path, so route_mm - merger_mm is the same for them.
        self._merger_measures: Dict[str, Dict[str, float]] = {}
        # Not in BMCU-Klipper: per lane, the route the dist_hub measure found when it asked the
        # user instead of saving, for AFC_BMCU_SET_MERGER_DIST to record with the distance.
        self._measured_routes: Dict[str, float] = {}

        self._conn: Optional[BMCUConnection] = None
        self._slot_map: Dict[str, int] = {}
        self._slot_warned: set[str] = set()
        self._operation_active = False
        self._operation_holds = 0
        # Lanes whose staging feed waits for the unit and AFC to be free, the timer that
        # runs them, and whether the next re-baseline after the last hold reads inserts.
        self._staging_pending: List[str] = []
        self._staging_timer: Any = None
        self._inserts_after_hold = False
        # The lane records are kept in the units' one file so they survive a restart:
        # what the file holds for this unit, what was last queued for it,
        # the retries left for a save that waits for AFC's prep, and the writer thread with
        # its queue.
        self._unstaged_saved: Optional[Dict[str, Any]] = None
        self._unstaged_queued: Optional[Dict[str, Any]] = None
        self._unstaged_retries = 0
        self._unstaged_queue: queue.Queue[Any] = queue.Queue()
        self._unstaged_sentinel = object()
        self._unstaged_thread: Optional[threading.Thread] = None
        # Per channel: mm the last unload already left the tip behind the head (see
        # _note_unload_travel). The retract to the merger is shortened by it.
        self._unload_past_head_mm: Dict[int, float] = {}
        # Lanes whose following stopped when the toolhead went still, resumed on the next
        # activity, and whether the toolhead is active (idle_timeout state Printing).
        self._idle_stopped: set[str] = set()
        self._toolhead_active = False
        # Channels this unit put to rest in STOP_ON_USE, and the timer that does it.
        self._resting: set[int] = set()
        self._rest_timer: Any = None
        # Readings log: its timer, whether the next status frame is the one it asked for,
        # when a line was last written and the channel states it showed.
        self._readings_timer: Any = None
        self._readings_due = False
        self._readings_logged_at = 0.0
        self._readings_state: Optional[Tuple[Any, ...]] = None
        self._prev_states_stale = False
        self._calibration: Optional[CalibrationRun] = None
        self._prev_present: Dict[str, bool] = {}
        self._first_connect_pending = False
        self.logo = _bmcu_logo(self.name)
        self.logo_error = _bmcu_logo_error(self.name)

        self.gcode: GCodeDispatch = self.printer.lookup_object("gcode")
        self.printer.register_event_handler("klippy:disconnect", self._handle_klippy_disconnect)
        self.printer.register_event_handler("klippy:shutdown", self._handle_shutdown)
        self.printer.register_event_handler("idle_timeout:ready", self._handle_idle)
        self.printer.register_event_handler("idle_timeout:idle", self._handle_idle)
        self.printer.register_event_handler("idle_timeout:printing", self._handle_active)
        self.gcode.register_mux_command("AFC_BMCU_STATUS", "UNIT", self.name,
                                        self.cmd_AFC_BMCU_STATUS,
                                        desc=self.cmd_AFC_BMCU_STATUS_help)
        self.gcode.register_mux_command("AFC_BMCU_CALIBRATE_BUFFER", "UNIT", self.name,
                                        self.cmd_AFC_BMCU_CALIBRATE_BUFFER,
                                        desc=self.cmd_AFC_BMCU_CALIBRATE_BUFFER_help)
        self.gcode.register_mux_command("AFC_BMCU_CALIBRATE_CANCEL", "UNIT", self.name,
                                        self.cmd_AFC_BMCU_CALIBRATE_CANCEL,
                                        desc=self.cmd_AFC_BMCU_CALIBRATE_CANCEL_help)
        self.gcode.register_mux_command("AFC_BMCU_STOP", "UNIT", self.name,
                                        self.cmd_AFC_BMCU_STOP, desc=self.cmd_AFC_BMCU_STOP_help)
        self.gcode.register_mux_command("AFC_BMCU_CLEAR_LANE", "UNIT", self.name,
                                        self.cmd_AFC_BMCU_CLEAR_LANE,
                                        desc=self.cmd_AFC_BMCU_CLEAR_LANE_help)

    # Connection lifecycle
    def handle_connect(self) -> None:
        """
        Map lanes to channels and seed each lane's virtual-hub load state.

        BMCU lanes have no load pin, so _load_state would default True. Start it False so
        the virtual hub reads clear until a load drives it. Restores the lane records
        (unretracted, at the head, in the nozzle) from the state file first, before any check
        uses them, and registers AFC_BMCU_SET_LANE_AT_HEAD and AFC_BMCU_SET_MERGER_DIST for each
        lane.
        """
        super().handle_connect()
        self._slot_map = self._build_slot_map()
        self._load_state()
        for lane in self.lanes.values():
            self.gcode.register_mux_command("AFC_BMCU_SET_LANE_AT_HEAD", "LANE", lane.name,
                                            self.cmd_AFC_BMCU_SET_LANE_AT_HEAD,
                                            desc=self.cmd_AFC_BMCU_SET_LANE_AT_HEAD_help)
            self.gcode.register_mux_command("AFC_BMCU_SET_MERGER_DIST", "LANE", lane.name,
                                            self.cmd_AFC_BMCU_SET_MERGER_DIST,
                                            desc=self.cmd_AFC_BMCU_SET_MERGER_DIST_help)
            lane._load_state = False

    def handle_ready(self) -> None:
        """
        `klippy:ready`: sort the lanes, seed the virtual hub, then defer the serial connect
        onto a reactor callback so it runs once the reactor is fully up. Registers the
        timer that puts the channels to rest (unless both options are off) and starts the
        readings log's timer unless readings_log_interval is 0.
        """
        super().handle_ready()
        for lane in self.lanes.values():
            self._set_hub_state(lane)
        self._first_connect_pending = True
        self.afc.reactor.register_callback(self._deferred_connect)
        if (self.stop_follow_on_idle
            or self.passive_when_idle):
            self._rest_timer = self.afc.reactor.register_timer(self._rest_tick)
        if self.readings_log_interval > 0:
            waketime = self.afc.reactor.monotonic() + self.readings_log_interval
            self._readings_timer = self.afc.reactor.register_timer(self._readings_tick,
                                                                   waketime)

    def _handle_klippy_disconnect(self) -> None:
        """
        Release the serial port on teardown so a restart can open it again, and end the
        writer thread of the unstaged lanes file.
        """
        conn = self._conn
        if conn is not None:
            conn.reconnect_enabled = False
            with contextlib.suppress(Exception):
                conn.disconnect()
        self._conn = None
        self._join_unstaged_thread()

    def _runtime_payload(self, retract_override: Optional[Tuple[int, float]] = None,
                         pull_speed: Optional[float] = None) -> bytes:
        """
        The RUNTIME_SYNC payload for this unit's settings.

        :param retract_override: (channel, mm) to use for one channel's pull-back length
            instead of unload_retract
        :param pull_speed: mm/s to pull back at over the whole length, with no slower end,
            instead of pull_speed and pull_speed_end
        :return bytes: pack_runtime_sync result
        """
        speed = self.pull_speed
        speed_end = self.pull_speed_end
        if pull_speed is not None:
            speed = speed_end = pull_speed
        retract = [self.unload_retract] * CHANNELS
        if retract_override is not None:
            channel, millimeters = retract_override
            retract[channel] = millimeters
        return pack_runtime_sync(self.load_pressure_pct, self.load_speed, speed,
                                 speed_end, self.jam_timeout * 1000.0,
                                 self.before_pullback_target_pct, retract,
                                 [self.autoload_length] * CHANNELS, self._system_led_rgb)

    def _make_connection(self) -> BMCUConnection:
        """
        Create the serial link with this unit's runtime settings attached.

        :return BMCUConnection: the new, not yet opened link
        """
        conn = BMCUConnection(self.afc.reactor, self.serial_port, self.logger, self.baud_rate,
                              self.name)
        conn.runtime_payload = self._runtime_payload()
        return conn

    def _deferred_connect(self, eventtime: float) -> None:
        """
        Connect after the reactor is running, retrying a few times for a slow USB
        enumeration, then keep looking for a unit that is still missing.

        :param eventtime: reactor event time (unused)
        """
        last_err: Optional[Exception] = None
        for attempt in range(self._CONNECT_MAX_RETRIES):
            try:
                self._conn = self._make_connection()
                try:
                    self._conn.connect()
                finally:
                    self._first_connect_pending = False
                if attempt > 0:
                    self.logger.info(f"BMCU {self.name}: connected on attempt {attempt + 1}")
                break
            except Exception as e:
                last_err = e
                self._conn = None
                if attempt < self._CONNECT_MAX_RETRIES - 1:
                    delay = self._CONNECT_RETRY_DELAYS[attempt]
                    self.logger.info(f"BMCU {self.name}: serial port not available ({e}), "
                                     f"retrying in {delay:.0f}s (attempt {attempt + 1}/"
                                     f"{self._CONNECT_MAX_RETRIES})")
                    self.afc.reactor.pause(self.afc.reactor.monotonic() + delay)
        else:
            self.logger.error(f"BMCU {self.name}: failed to connect at {self.serial_port} "
                              f"after {self._CONNECT_MAX_RETRIES} attempts: {last_err}")
            self.logger.info(f"BMCU {self.name}: will keep looking for it every "
                             f"{self._CONNECT_WATCH_INTERVAL:.0f}s")
            waketime = self.afc.reactor.monotonic() + self._CONNECT_WATCH_INTERVAL
            self.afc.reactor.register_callback(self._watch_for_unit, waketime)
            return
        self._finish_connect(gcmd="callback")

    def _watch_for_unit(self, eventtime: float) -> None:
        """
        Try one connect to a unit that was missing at startup, and look again later while
        it stays missing.

        :param eventtime: reactor event time (unused)
        """
        if (self._conn is not None
            and self._conn.connected):
            return
        try:
            self._conn = self._make_connection()
            self._conn.connect()
        except Exception as e:
            self._conn = None
            self.logger.debug(f"BMCU {self.name}: still not found: {e}")
            waketime = self.afc.reactor.monotonic() + self._CONNECT_WATCH_INTERVAL
            self.afc.reactor.register_callback(self._watch_for_unit, waketime)
            return
        self.logger.info(f"BMCU {self.name}: found it, connecting late")
        self._finish_connect(gcmd="callback")

    def _finish_connect(self, gcmd: AFCGcmd) -> None:
        """
        Set the unit up once its link is connected: take the lane states from the snapshot,
        hook the status stream and the reconnect, and send the lanes' colours to the BMCU.

        :param gcmd: command context AFC runs scripts and reports errors through
        """
        conn = self._conn
        if conn is None:
            return
        self._prev_states_stale = True
        self._sync_channel_states(conn.status, gcmd=gcmd)
        conn.status_callback = self._on_status
        conn.reconnect_callback = self._on_reconnect
        self._report_motion_gate(conn)
        self.afc.reactor.register_callback(self._push_all_slots)
        self.afc.reactor.register_callback(self._resume_follow)
        self._resting.clear()
        self._schedule_rest()

    def _on_reconnect(self) -> None:
        """
        The BMCU reset its session (the handshake ran again), so re-baseline the lane
        states before the next status frame can look like an insert or a removal, report
        the buffers that hold the motion gate closed and resume following for a loaded lane.
        """
        self.logger.info(f"BMCU {self.name}: reconnected")
        self._prev_states_stale = True
        conn = self._connected()
        if conn is not None:
            self._report_motion_gate(conn)
        self.afc.reactor.register_callback(self._push_all_slots)
        self.afc.reactor.register_callback(self._resume_follow)
        # A new session starts with every channel idle.
        self._resting.clear()
        self._schedule_rest()

    def _report_motion_gate(self, conn: BMCUConnection) -> None:
        """
        After a connect, warn when a buffer keeps the firmware's host-motion gate closed.

        :param conn: the link that just connected
        """
        blockers = conn.motion_gate_blockers()
        if not blockers:
            return
        self.logger.warning(f"BMCU {self.name}: the motion gate stays closed until "
                            f"{self._buffer_list(conn, blockers)} within "
                            f"{HOST_MOTION_NEUTRAL_LO_PCT}-{HOST_MOTION_NEUTRAL_HI_PCT}%")

    def _buffer_list(self, conn: BMCUConnection, channels: List[int]) -> str:
        """
        Name channels with their buffer positions for a message.

        :param conn: the link
        :param channels: 0-based channels
        :return str: e.g. "the buffer of channel 2 (88%) sits" or "the buffers of channels 2
            (88%), 4 (1%) sit"
        """
        names = ", ".join(f"{channel + 1} ({conn.channel_buffer_pct(channel)}%)"
                          for channel in channels)
        if len(channels) == 1:
            return f"the buffer of channel {names} sits"
        return f"the buffers of channels {names} sit"

    def _gate_message(self, conn: BMCUConnection, channel: int, motion: str) -> str:
        """
        Describe a motion stopped by the firmware's closed host-motion gate.

        :param conn: the link
        :param channel: 0-based channel that was commanded
        :param motion: what was commanded, for the message
        :return str: the message
        """
        message = (f"BMCU {self.name}: the motion gate is closed, channel {channel + 1} stayed "
                   f"at motor PWM 0 during the {motion}")
        blockers = conn.motion_gate_blockers()
        if blockers:
            message += (f"; it opens once {self._buffer_list(conn, blockers)} within "
                        f"{HOST_MOTION_NEUTRAL_LO_PCT}-{HOST_MOTION_NEUTRAL_HI_PCT}% and "
                        f"stay{'s' if len(blockers) == 1 else ''} still for "
                        f"{HOST_MOTION_SETTLE_S:.0f}s")
        else:
            message += (f"; it opens once every buffer stays still for "
                        f"{HOST_MOTION_SETTLE_S:.0f}s")
        return message

    def _resume_follow(self, eventtime: float) -> None:
        """
        Reactor callback after a connect: check every lane and head of the unit so an issue
        shows now and not at the next load (an error, and a pause in a print). During a print,
        a lane that is loaded in its toolhead and passed the check is put back into following
        the extruder, with the U1 head's feeder taken over again first, as BMCU-Klipper does
        after a reconnect. Nothing is checked before PREP has run: the heads' lane records
        are only restored by PREP, which checks every lane itself.

        :param eventtime: reactor event time (unused)
        """
        conn = self._connected()
        if (conn is None
            or self._operation_active
            or not self.afc.prep_done):
            return
        in_print = self.afc.function.in_print()
        checked_heads: Set[str] = set()
        for lane in self.lanes.values():
            problem = self._reconnect_problem(lane, conn, checked_heads)
            if problem is not None:
                self.afc.error.AFC_error(problem, pause=in_print, gcmd="callback")
                continue
            if (not in_print
                or not lane.tool_loaded
                or lane.extruder_obj.lane_loaded != lane.name):
                continue
            channel = self._channel(lane)
            if self._is_u1_head(lane.extruder_obj):
                refusal = self._take_over_feeder(lane, lane.extruder_obj, gcmd="callback")
                if refusal is not None:
                    self.afc.error.AFC_error(refusal, pause=True, gcmd="callback")
                    continue
            try:
                conn.set_motion(channel, MOTION_ON_USE)
            except BMCUError as e:
                message = (f"BMCU {self.name}: could not resume following the extruder for "
                           f"{lane.name} after the reconnect: {e}")
                self.afc.error.AFC_error(message, pause=True, gcmd="callback")
                continue
            self.logger.info(f"BMCU {self.name}: {lane.name} follows the extruder again after "
                             "the reconnect")

    def _handle_shutdown(self) -> None:
        """
        `klippy:shutdown`: stop every channel. The host keeps the link alive in a shutdown,
        so the BMCU would otherwise carry on with whatever it was doing. Nothing waits for
        the answer: a shutdown handler may not block.
        """
        self._idle_stopped.clear()
        self._resting.clear()
        conn = self._connected()
        if conn is None:
            return
        with contextlib.suppress(BMCUError):
            conn.send(MSG_STOP_ALL)

    def _handle_idle(self, print_time: float) -> None:
        """
        `idle_timeout:ready` and `idle_timeout:idle` (no move and no command running): have
        the channels put to rest.

        :param print_time: the event's print time (unused)
        """
        self._toolhead_active = False
        self._schedule_rest()

    def _schedule_rest(self) -> None:
        """
        Have `_rest_tick` look at the channels REST_DELAY_S from now. Nothing happens
        without the timer (both options off, or before `klippy:ready`).
        """
        if self._rest_timer is None:
            return
        reactor = self.afc.reactor
        reactor.update_timer(self._rest_timer, reactor.monotonic() + REST_DELAY_S)

    def _rest_tick(self, eventtime: float) -> float:
        """
        Reactor timer: put the channels to rest, once per `_schedule_rest`.

        :param eventtime: reactor event time (unused)
        :return float: reactor.NEVER
        """
        self._rest_channels()
        return float(self.afc.reactor.NEVER)

    def _rest_channels(self) -> None:
        """
        With the toolhead still and no operation running, take the motors out of the
        firmware's hands: a channel following the extruder stops following and its lane is
        remembered for `_resume_follow_active` (stop_follow_on_idle), and a channel with
        filament rests in STOP_ON_USE, the one motion that keeps its motor off
        (passive_when_idle). A resting channel whose filament left goes back to idle.
        Routes are not touched. Best effort: a refusal is a warning.
        """
        conn = self._connected()
        if (conn is None
            or self._operation_active
            or self._toolhead_active):
            return
        try:
            conn.refresh()
        except BMCUError as e:
            self.logger.warning(f"BMCU {self.name}: could not read the channels with the "
                                f"toolhead still, a motor may still run: {e}")
            return
        for lane in self.lanes.values():
            if (self._operation_active
                or self._toolhead_active):
                # An operation or a move began while this waited on the link.
                return
            channel = self._channel(lane)
            motion = conn.channel_motion(channel)
            rests = (self.passive_when_idle
                     and conn.channel_present(channel))
            if (motion == MOTION_ON_USE
                and self.stop_follow_on_idle):
                target = MOTION_STOP_ON_USE if rests else MOTION_IDLE
            elif (motion == MOTION_IDLE
                  and rests):
                target = MOTION_STOP_ON_USE
            elif (motion == MOTION_STOP_ON_USE
                  and not conn.channel_present(channel)):
                target = MOTION_IDLE
            else:
                continue
            # Recorded before the command: an operation that starts while this waits for
            # the answer must wake the channel too.
            if target == MOTION_STOP_ON_USE:
                self._resting.add(channel)
            try:
                conn.set_motion(channel, target)
            except BMCUError as e:
                self._resting.discard(channel)
                self.logger.warning(f"BMCU {self.name}: could not set {lane.name} "
                                    f"{MOTION_NAMES[target]} with the toolhead still: {e}")
                continue
            if target == MOTION_IDLE:
                self._resting.discard(channel)
            if motion == MOTION_ON_USE:
                self._idle_stopped.add(lane.name)
            self.logger.debug(f"BMCU {self.name}: the toolhead is still, {lane.name} "
                              f"{MOTION_NAMES[motion]} -> {MOTION_NAMES[target]}",
                              only_debug=True)

    def _wake_channels(self, conn: BMCUConnection) -> None:
        """
        Set the channels resting in STOP_ON_USE idle again, as every operation expects
        them, and take a fresh status. Best effort: a refusal is a warning.

        :param conn: the link
        """
        for channel in sorted(self._resting):
            try:
                conn.set_motion(channel, MOTION_IDLE)
            except BMCUError as e:
                self.logger.warning(f"BMCU {self.name}: could not wake "
                                    f"{self._channel_label(channel)} from its rest: {e}")
        self._resting.clear()
        # The operation that follows reads the channels' motion from the last status.
        with contextlib.suppress(BMCUError):
            conn.refresh()

    def _handle_active(self, print_time: float) -> None:
        """
        `idle_timeout:printing` (the toolhead moves again): resume following for the lanes
        stopped while it was still, from a reactor callback.

        :param print_time: the event's print time (unused)
        """
        self._toolhead_active = True
        if self._idle_stopped:
            self.afc.reactor.register_callback(self._resume_follow_active)

    def _resume_follow_active(self, eventtime: float) -> None:
        """
        Reactor callback of the first activity after the toolhead was still: a lane stopped
        then follows the extruder again when it is still the one loaded in its toolhead
        and its channel is still LOADED and idle or resting. While an operation runs this
        waits for it: the operation may be another lane's, and its own lane no longer
        passes these checks once it is unloaded. The other resting channels stay at rest.

        :param eventtime: reactor event time (unused)
        """
        conn = self._connected()
        if conn is None:
            self._idle_stopped.clear()
            return
        if self._operation_active:
            reactor = self.afc.reactor
            reactor.register_callback(self._resume_follow_active,
                                      reactor.monotonic() + RESUME_RETRY_S)
            return
        names = sorted(self._idle_stopped)
        self._idle_stopped.clear()
        for name in names:
            lane = self.lanes[name]
            channel = self._channel(lane)
            if (not lane.tool_loaded
                or lane.extruder_obj.lane_loaded != lane.name
                or conn.channel_route(channel) != ROUTE_LOADED
                or conn.channel_motion(channel) not in (MOTION_IDLE, MOTION_STOP_ON_USE)):
                continue
            try:
                conn.set_motion(channel, MOTION_ON_USE)
            except BMCUError as e:
                self.logger.warning(f"BMCU {self.name}: could not resume following for "
                                    f"{lane.name}: {e}")
                continue
            self._resting.discard(channel)
            self.logger.debug(f"BMCU {self.name}: {lane.name} follows the extruder again",
                              only_debug=True)

    def _readings_tick(self, eventtime: float) -> float:
        """
        Reactor timer of the readings log: ask the BMCU for a status, whose frame
        `_log_readings` then looks at. Nothing waits for the answer.

        :param eventtime: reactor event time
        :return float: the next tick
        """
        conn = self._connected()
        if conn is not None:
            self._readings_due = True
            with contextlib.suppress(BMCUError):
                conn.send(MSG_GET_STATUS)
        return eventtime + self.readings_log_interval

    def _log_readings(self, status: Dict[str, Any]) -> None:
        """
        Write the channels' readings to AFC.log when the readings timer asked for this
        frame: always while a motor runs or an operation is active, otherwise on a change
        of route, motion or filament switch, or once per readings_log_idle_interval.
        Informational only: nothing acts on it and it never reaches the console.

        :param status: parse_status result
        """
        if not self._readings_due:
            return
        self._readings_due = False
        now = self.afc.reactor.monotonic()
        state = (tuple(status["route_state"]), tuple(status["motion"]),
                 tuple(status["present"]))
        if (not self._operation_active
            and not any(status["motor_pwm"])
            and state == self._readings_state
            and now - self._readings_logged_at < self.readings_log_idle_interval):
            return
        self._readings_state = state
        self._readings_logged_at = now
        parts = []
        for lane in self.lanes.values():
            channel = self._channel(lane)
            parts.append(f"{lane.name} {ROUTE_NAMES[status['route_state'][channel]]} "
                         f"{MOTION_NAMES[status['motion'][channel]]} "
                         f"sw {status['present'][channel]} "
                         f"buf {status['buffer_pct'][channel]}% "
                         f"raw {status['buffer_raw'][channel]:.3f} "
                         f"pwm {status['motor_pwm'][channel]} "
                         f"odo {status['meters'][channel]:.3f}m")
        self.logger.debug(f"BMCU {self.name}: readings: {' | '.join(parts)}", only_debug=True)

    def _reconnect_problem(self, lane: AFCLane, conn: BMCUConnection,
                           checked_heads: Set[str]) -> Optional[str]:
        """
        What the reconnect check finds wrong with a lane or its head: a lane recorded in its
        toolhead whose channel is not LOADED or whose head reads no filament, or a head that
        reads filament while AFC has no lane in it. A head is reported once.

        :param lane: the lane
        :param conn: the link
        :param checked_heads: names of the heads already reported, added to here
        :return Optional[str]: the message, None when nothing is wrong
        """
        extruder = lane.extruder_obj
        if (lane.tool_loaded
            and extruder.lane_loaded == lane.name):
            channel = self._channel(lane)
            if conn.channel_route(channel) != ROUTE_LOADED:
                return (f"BMCU {self.name}: {lane.name} is loaded in its toolhead but channel "
                        f"{channel + 1} reads {ROUTE_NAMES[conn.channel_route(channel)]} after "
                        "the reconnect, so the BMCU does not follow the extruder. Check the "
                        "filament path before resuming.")
            if self._head_reads_clear(lane):
                return (f"BMCU {self.name}: {lane.name} is recorded in {extruder.name} but the "
                        "head's sensors read no filament after the reconnect. Check the "
                        "filament path and run PREP.")
        elif (extruder.name not in checked_heads
              and extruder.lane_loaded is None
              and self._has_toolhead_sensor(lane)
              and conn.channel_present(self._channel(lane))
              and lane.get_toolhead_pre_sensor_state()):
            checked_heads.add(extruder.name)
            return (f"BMCU {self.name}: {extruder.name} reads filament after the reconnect "
                    f"while AFC has no lane loaded in it ({lane.name}'s channel holds "
                    "filament). Check the filament path and run PREP.")
        return None

    def _wait_first_connect(self) -> None:
        """
        Let the first connect attempt after ready finish before PREP reads the unit, so a
        slow port does not make every lane read BMCU NOT CONNECTED.
        """
        reactor = self.afc.reactor
        deadline = reactor.monotonic() + self._PREP_CONNECT_WAIT
        said = False
        while (self._first_connect_pending
               and reactor.monotonic() < deadline):
            if not said:
                said = True
                self.logger.debug(f"BMCU {self.name}: PREP waiting for the serial connect")
            reactor.pause(reactor.monotonic() + 0.1)

    def _connected(self) -> Optional[BMCUConnection]:
        """
        The link when it is up.

        :return Optional[BMCUConnection]: the connection, or None while disconnected
        """
        conn = self._conn
        if (conn is not None
            and conn.connected):
            return conn
        return None

    # Lane and channel bookkeeping
    def _build_slot_map(self) -> Dict[str, int]:
        """
        Map each lane name to its 0-based channel from the 1-based config index, so an
        out-of-range or duplicate index is a clear config error instead of two lanes
        driving one channel.

        :return dict: lane name -> 0-based channel
        :raises error: on an out-of-range or duplicate lane index
        """
        slot_map: Dict[str, int] = {}
        owner: Dict[int, str] = {}
        for lane_name, lane in self.lanes.items():
            idx = lane.index
            if not (1 <= idx <= CHANNELS):
                error_str = (f"BMCU {self.name}: lane '{lane_name}' has index {idx}, outside "
                             f"this unit's channels 1..{CHANNELS}, fix the lane's unit: value.")
                raise error(error_str)
            channel = idx - 1
            if channel in owner:
                error_str = (f"BMCU {self.name}: lanes '{owner[channel]}' and '{lane_name}' both "
                             f"map to channel {idx}, each lane needs a unique index.")
                raise error(error_str)
            owner[channel] = lane_name
            slot_map[lane_name] = channel
        return slot_map

    def _channel(self, lane: AFCLane) -> int:
        """
        A lane's 0-based channel. An unknown lane falls back to channel 0 with a warning
        once; a correctly configured unit never hits this.

        :param lane: the lane
        :return int: the channel
        """
        channel = self._slot_map.get(lane.name)
        if channel is None:
            if lane.name not in self._slot_warned:
                self._slot_warned.add(lane.name)
                self.logger.warning(f"BMCU {self.name}: lane {lane.name!r} is not in this unit's "
                                    f"channel map {sorted(self._slot_map)}, defaulting to "
                                    "channel 1; check the unit/lane configuration")
            return 0
        return channel

    def _is_virtual_hub(self, lane: AFCLane) -> bool:
        """
        Whether the lane's hub is a virtual (pinless) hub.

        :param lane: the lane
        :return bool: True when the lane has a hub that reports is_virtual_pin()
        """
        hub = lane.hub_obj
        return (hub is not None
                and hasattr(hub, "is_virtual_pin")
                and bool(hub.is_virtual_pin()))

    def _set_hub_state(self, lane: AFCLane, state: Optional[bool] = None) -> None:
        """
        Drive the virtual hub's live signal: occupied only while the lane is loaded through
        to the toolhead. A real hub switch keeps its own pin callback.

        :param lane: the lane
        :param state: the signal to set; None takes it from the lane's tool_loaded
        """
        if self._is_virtual_hub(lane):
            lane._load_state = lane.tool_loaded if state is None else state

    def _set_not_ready(self, lane: AFCLane) -> None:
        """
        Mark a lane whose channel no longer holds usable filament not ready to load: its
        records are forgotten.

        :param lane: the lane
        """
        lane.loaded_to_hub = False
        self._clear_records(lane)

    @contextlib.contextmanager
    def _operation(self) -> Iterator[None]:
        """
        Pause the status-driven lane sync while this unit moves filament, then force a
        re-baseline so the moves are not read as inserts or removals.
        """
        self._hold_status_sync()
        try:
            yield
        finally:
            self._release_status_sync()

    def _hold_status_sync(self) -> None:
        """
        Take one hold on the status-driven lane sync. Holds are counted, so an
        operation that ends while another still holds the sync does not release it.
        Channels at rest are set idle first: every operation starts from idle channels.
        """
        self._operation_holds += 1
        self._operation_active = True
        if self._resting:
            conn = self._connected()
            if conn is not None:
                self._wake_channels(conn)

    def _release_status_sync(self) -> None:
        """
        Give one hold back. The sync resumes with the last hold, and the next status frame
        re-baselines: a removal seen then is not acted on (the unit's own pull-back or eject
        may have released the switch), an insert is (only a user puts filament in a channel).
        With the last hold the channels are put to rest again, unless the toolhead is active.
        """
        self._operation_holds = max(self._operation_holds - 1, 0)
        if self._operation_holds == 0:
            self._operation_active = False
            self._inserts_after_hold = True
            self._schedule_rest()
        self._prev_states_stale = True

    def _on_status(self, status: Dict[str, Any]) -> None:
        """
        Status stream callback: log the readings when the readings timer asked for this
        frame, and keep the lanes in step with the hardware when idle.

        :param status: parse_status result
        """
        self._log_readings(status)
        if self._operation_active:
            return
        self._sync_channel_states(status, gcmd="callback")

    def _sync_channel_states(self, status: Dict[str, Any], *, gcmd: AFCGcmd) -> None:
        """
        Read each lane's filament-present flag from a status frame, which is also the lane's
        loaded_to_hub (AFC's load state for a virtual hub: filament anywhere from the unit
        on), true as well for a lane in the toolhead. A change since the
        previous frame is an insert or a removal and goes through the lane's load/runout
        handler, except right after a connect, when the previous frame is stale and the new
        one only re-baselines. Right after the unit's own operations a removal is not acted
        on either (its own pull-back or eject may have released the switch), while an insert
        is: filament that arrived while the sync was held is not lost.

        :param status: parse_status result
        :param gcmd: command context AFC runs scripts and reports errors through
        """
        present = status.get("present")
        if not present:
            return
        resync = self._prev_states_stale
        self._prev_states_stale = False
        inserts_only = resync and self._inserts_after_hold
        self._inserts_after_hold = False
        for lane in self.lanes.values():
            channel = self._channel(lane)
            is_present = bool(present[channel])
            self._set_hub_state(lane)
            lane.prep_state = is_present
            if lane.name not in self._migrate_staged:
                lane.loaded_to_hub = is_present or lane.tool_loaded
            prev = self._prev_present.get(lane.name)
            if (prev is not None
                and prev != is_present
                and (not resync
                     or (inserts_only
                         and is_present))):
                self._dispatch_load_runout(lane, self.afc.reactor.monotonic(), is_present,
                                           gcmd=gcmd)
                # Filament arrived at or left a channel: it rests, or stops resting.
                self._schedule_rest()
            self._prev_present[lane.name] = is_present

    def _dispatch_load_runout(self, lane: AFCLane, eventtime: float, load_state: bool, *,
                              gcmd: AFCGcmd) -> None:
        """
        Run a lane's load/runout handler with its failures made visible.

        This runs inside the serial read path, which would otherwise swallow an exception
        into a log line. Catching it here logs it to AFC and raises an AFC error so a
        failed unload is visible and recoverable.

        :param lane: lane whose filament-present flag changed
        :param eventtime: reactor event time of the change
        :param load_state: True when filament is now present
        :param gcmd: command context AFC runs scripts and reports errors through
        """
        if (not load_state
            and lane.extruder_obj.lane_loaded == lane.name
            and not self.check_runout(lane)):
            # AFC's handler would call set_unloaded, which clears tool_loaded but not the
            # extruder's lane_loaded. The channel emptying says nothing about the head.
            self.logger.info(f"BMCU {self.name}: {lane.name} left its channel while "
                             f"{lane.extruder_obj.name} holds it; it stays loaded")
            return
        kind = "load" if load_state else "runout"
        try:
            lane.handle_load_runout(eventtime, load_state)
        except Exception as e:
            self.logger.error(f"{lane.name}: {kind} handling failed: {e}",
                              traceback=traceback.format_exc())
            try:
                self.afc.error.AFC_error(f"Lane {lane.name} {kind} handling failed: {e}\n"
                                         "Filament may still be loaded in the toolhead, check "
                                         "the toolhead before resuming.",
                                         pause=self.afc.function.in_print(), gcmd=gcmd)
            except Exception:
                self.logger.debug("Unable to raise AFC error for the failed runout handler",
                                  traceback=traceback.format_exc())

    def _push_all_slots(self, eventtime: float) -> None:
        """
        Reactor callback: send every lane's colour and material to the BMCU's LEDs.

        :param eventtime: reactor event time (unused)
        """
        for lane in self.lanes.values():
            self._push_slot(lane)

    def _push_slot(self, lane: AFCLane) -> None:
        """
        Show a lane's colour, material and temperature on its BMCU channel. Never fatal.

        The lane's one extruder temperature (Spoolman's, through AFC) is sent as both the
        minimum and the maximum, 0 when the lane has none.

        :param lane: the lane
        """
        conn = self._connected()
        if (conn is None
            or self._operation_active):
            return
        color = lane.color or "FFFFFF"
        material = lane.material or ""
        temperature = int(lane.extruder_temp or 0)
        try:
            conn.set_slot(self._channel(lane), color, lane.name, temperature, temperature,
                          material)
        except (BMCUError, ValueError) as e:
            self.logger.debug(f"BMCU {self.name}: slot info for {lane.name} not set: {e}")

    def _log_delta(self, msg: str) -> None:
        """
        Call AFC's delta-time logger defensively: it raises when used before a toolchange
        started its clock, and a timing-log failure must never break a move.

        :param msg: message to log
        """
        dt = getattr(self.afc, "afcDeltaTime", None)
        if dt is None:
            return
        try:
            if dt.start_time is None:
                dt.set_start_time()
            dt.log_with_time(msg)
        except Exception:
            pass

    def lane_loaded(self, lane: AFCLane, force: bool = False, *, gcmd: AFCGcmd) -> None:
        """
        Lane LED hook: also show the lane's colour on the BMCU, off the caller's path.

        :param lane: the lane
        :param force: forwarded to the base hook
        :param gcmd: command context AFC runs scripts and reports errors through
        """
        super().lane_loaded(lane, force, gcmd=gcmd)
        self.afc.reactor.register_callback(lambda et, ln=lane: self._push_slot(ln))

    def lane_tool_loaded(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        Lane LED hook, which AFC also runs for SET_LANE_LOADED: commit the BMCU's route
        LOADED so AFC and the BMCU agree. A route already loaded and following needs
        nothing; an idle one only follows again. Any other lane is committed, which needs
        the channel present or UNCERTAIN, calibrated, and no other lane holding the head,
        and is then loaded with a purge required. Best effort: a missing link or a refusal
        is a warning, never an error.

        :param lane: the lane
        :param gcmd: command context AFC runs scripts and reports errors through
        """
        super().lane_tool_loaded(lane, gcmd=gcmd)
        conn = self._connected()
        if conn is None:
            self.logger.warning(f"BMCU {self.name}: not connected, {lane.name} not committed "
                                "as loaded on the BMCU")
            self._set_hub_state(lane)
            return
        channel = self._channel(lane)
        route = conn.channel_route(channel)
        if (route == ROUTE_LOADED
            and self._strand_of(lane) is None):
            # AFC passes the hook nothing to tell a manual mark from a re-activation
            # (handle_activate_extruder): the firmware and the records tell. A lane they
            # already hold as loaded only needs to follow again, with no purge.
            # A lane stopped while the toolhead is still follows again on its own.
            if (conn.channel_motion(channel) != MOTION_ON_USE
                and lane.name not in self._idle_stopped):
                self._resume_following(conn, lane, channel)
            self._set_hub_state(lane)
            return
        holders = self._head_holders(lane, conn)
        reason = ""
        if (not conn.channel_present(channel)
            and route != ROUTE_UNCERTAIN):
            reason = "its channel detects no filament and the route is not UNCERTAIN"
        elif not conn.channel_calibrated(channel):
            reason = "its buffer is not calibrated"
        elif holders:
            # BMCU_ROUTE_CONFIRM's _require_exclusive_endpoint_route (manager.py 7602-7613).
            reason = f"{', '.join(holders)} still holds {lane.extruder_obj.name}"
        committed = False
        if reason:
            self.logger.warning(f"BMCU {self.name}: {lane.name} not committed as loaded on the "
                                f"BMCU, {reason}")
        else:
            with self._operation():
                try:
                    conn.mark_loaded(channel)
                    conn.set_motion(channel, MOTION_ON_USE)
                    conn.refresh()
                    committed = True
                except BMCUError as e:
                    self.logger.warning(f"BMCU {self.name}: could not commit {lane.name} as "
                                        f"loaded on the BMCU: {e}")
        self._clear_records(lane)
        lane.loaded_to_hub = True
        self._set_hub_state(lane)
        if not committed:
            return
        lane.need_purge = True
        self._console(f"{lane.name} marked loaded in {lane.extruder_obj.name}; purge required: "
                      f"the next load of {lane.name} or a short extrude covers it")

    def _resume_following(self, conn: BMCUConnection, lane: AFCLane, channel: int) -> None:
        """
        Put a lane the firmware already holds as loaded back into following the extruder.
        Best effort: a refusal is a warning.

        :param conn: the link
        :param lane: the lane
        :param channel: its channel
        """
        with self._operation():
            try:
                conn.set_motion(channel, MOTION_ON_USE)
                conn.refresh()
            except BMCUError as e:
                self.logger.warning(f"BMCU {self.name}: could not resume following for "
                                    f"{lane.name}: {e}")
                return
        self.logger.info(f"BMCU {self.name}: {lane.name} follows the extruder again")

    def lane_tool_unloaded(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        Lane LED hook, which AFC also runs for UNSET_LANE_LOADED: the virtual hub's signal
        follows the lane out of the toolhead and a channel still following the extruder
        stops following. The route is left alone. A channel left following means nothing
        unloaded the lane, so the tip record is set from the head sensor (at the head, or
        Unloaded when it reads clear or the head has none). Best effort: a missing link or a
        refusal is a warning. Nothing moves.

        :param lane: the lane
        :param gcmd: command context AFC runs scripts and reports errors through
        """
        super().lane_tool_unloaded(lane, gcmd=gcmd)
        self._set_hub_state(lane)
        conn = self._connected()
        if conn is None:
            self.logger.warning(f"BMCU {self.name}: not connected, {lane.name} still follows "
                                "the extruder on the BMCU")
            return
        channel = self._channel(lane)
        # A lane whose following only stopped because the toolhead is still counts as
        # following: nothing unloaded it either.
        stopped = lane.name in self._idle_stopped
        self._idle_stopped.discard(lane.name)
        if (conn.channel_motion(channel) != MOTION_ON_USE
            and not stopped):
            return
        with self._operation():
            try:
                conn.set_motion(channel, MOTION_IDLE)
            except BMCUError as e:
                self.logger.warning(f"BMCU {self.name}: could not stop {lane.name} following "
                                    f"the extruder: {e}")
        # The route stays committed (LOADED, the channel idle) as for any strand in the path.
        if (self._has_toolhead_sensor(lane)
            and lane.get_toolhead_pre_sensor_state()):
            # The filament still reads at the head: at the head sensor.
            self._set_strand(lane, "at_head")
            self._console(f"{lane.name} set unloaded with its filament at the head sensor of "
                          f"{lane.extruder_obj.name}; its next load carries on from there")
            return
        # Nothing reads it and nothing pulled it back: Unloaded, still in the shared path.
        # Its own next load feeds on from there; another lane's load retracts it first
        # (lane_change_retract).
        self._set_strand(lane, "unretracted")
        self._console(f"{lane.name} set unloaded with its tip still in the shared path "
                      f"(Unloaded); its next load carries on from there, another lane's load "
                      "retracts it first")

    def lane_not_ready(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        Lane LED hook, which AFC also runs when a lane empties (set_unloaded): a channel
        that detects no filament cannot hold a route, so mark it unloaded on the BMCU and
        forget the lane's records. A present channel or an EMPTY route is left alone. Best
        effort: a missing link or a refusal is a warning, never an error.

        :param lane: the lane
        :param gcmd: command context AFC runs scripts and reports errors through
        """
        super().lane_not_ready(lane, gcmd=gcmd)
        conn = self._connected()
        if conn is None:
            self.logger.warning(f"BMCU {self.name}: not connected, {lane.name} not marked "
                                "unloaded on the BMCU")
            return
        channel = self._channel(lane)
        if (conn.channel_present(channel)
            or conn.channel_route(channel) == ROUTE_EMPTY):
            return
        with self._operation():
            try:
                conn.mark_unloaded(channel)
            except BMCUError as e:
                self.logger.warning(f"BMCU {self.name}: could not mark {lane.name} unloaded on "
                                    f"the BMCU: {e}")
        self._clear_records(lane)

    # Unit interface
    def prep_load(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        No-op: the BMCU stages filament in prep_post_load, with a feed, not during prep_load.

        :param lane: lane being prepped (unused)
        :param gcmd: command context AFC runs scripts and reports errors through
        """
        pass

    def prep_post_load(self, lane: AFCLane, gcmd: AFCGcmd, wait: bool = True) -> None:
        """
        Stage a lane's filament at the merger when load_to_hub is set: feed dist_hub so the
        tip stops just before the shared path. The hub is virtual, so a feed that meets
        resistance earlier is treated as staged and logged. A dist_hub under the firmware's
        least feed is not calibrated and the lane is not fed; neither is a lane already
        staged, unretracted, at the head, in the nozzle or in the toolhead. A staged lane's
        route is committed EMPTY.

        Not in BMCU-Klipper: a dist_hub longer than the tube runs the tip to the head, so
        the feed stops when the head sensor reads filament and the tip is pulled back to the
        merger.

        While the unit or AFC is busy the feed is queued and runs once they are free.

        :param lane: lane to stage
        :param wait: False for the unit's own call from inside its operation, which stages
            at once
        :param gcmd: command context AFC runs scripts and reports errors through
        """
        if self._unit_load_to_hub is not None:
            load_to_hub = self._unit_load_to_hub
        else:
            load_to_hub = lane.load_to_hub
        if (not load_to_hub
            or self._strand_of(lane) is not None
            or lane.tool_loaded
            or not lane.prep_state):
            return
        if lane.dist_hub < FEED_MIN_MM:
            self.logger.info(f"BMCU {self.name}: {lane.name} not staged, dist_hub "
                             f"{lane.dist_hub:.0f}mm is not calibrated, run CALIBRATE_AFC "
                             f"LANE={lane.name}")
            return
        conn = self._connected()
        if conn is None:
            return
        busy = self._staging_busy() if wait else None
        if busy is not None:
            self._queue_staging(lane, busy)
            return
        channel = self._channel(lane)
        reads_head = self._head_sensor_watch(lane)
        with self._operation():
            try:
                result = self._feed_distance(conn, channel, lane.dist_hub, reads_head)
            except (BMCUError, ValueError) as e:
                self.logger.error(f"BMCU {self.name}: staging {lane.name} at the hub failed: {e}")
                return
        if (reads_head is not None
            and reads_head()):
            self._back_off_head(conn, lane, result)
            return
        if result["ok"]:
            self.logger.info(f"BMCU {self.name}: {lane.name} staged at the merger "
                             f"(dist_hub={lane.dist_hub:.0f}mm)")
        elif result["reason"] == "buffer_limit":
            self.logger.info(f"BMCU {self.name}: {lane.name} met resistance after "
                             f"{result['measured_mm']:.0f}mm of {lane.dist_hub:.0f}mm, "
                             "treating it as staged at the merger")
        else:
            self.logger.error(f"BMCU {self.name}: staging {lane.name} at the hub stopped: "
                              f"{result['reason']} after {result['measured_mm']:.0f}mm")
            return
        self._set_strand(lane, "staged")
        lane.loaded_to_hub = True
        self._set_hub_state(lane)
        with self._operation():
            self._mark_strand_unloaded(lane)
        self.afc.save_vars()

    def _head_sensor_watch(self, lane: AFCLane) -> Optional[Callable[[], bool]]:
        """
        The read of a lane's head sensor that ends a staging feed: only a real presence
        sensor (not a buffer used as tool_start) that reads clear now, so filament arriving
        at it during the feed can only be this lane's.

        :param lane: the lane about to be staged
        :return Optional[Callable]: the sensor read, None when the head cannot be watched
        """
        if (not self._has_toolhead_sensor(lane)
            or lane.extruder_obj.tool_start == "buffer"
            or lane.get_toolhead_pre_sensor_state()):
            return None
        return lambda: bool(lane.get_toolhead_pre_sensor_state())

    def _back_off_head(self, conn: BMCUConnection, lane: AFCLane,
                       result: Dict[str, Any]) -> None:
        """
        A staging feed ran a lane's tip into its head sensor: pull it back the distance from
        the head to the merger (_retract_lane), whatever the feed measured, and record it
        staged there. A pull that fails leaves the lane recorded at the head with its route
        committed LOADED, so another lane's load retracts it first.

        :param conn: the link
        :param lane: the lane whose tip is at the head sensor
        :param result: the staging feed's result
        """
        self.logger.warning(f"BMCU {self.name}: {lane.name} reached the head sensor of "
                            f"{lane.extruder_obj.name} after {result['measured_mm']:.0f}mm "
                            f"while staging (dist_hub={lane.dist_hub:.0f}mm is longer than "
                            "its tube), pulling it back to the merger; run CALIBRATE_AFC "
                            f"LANE={lane.name}")
        # The tip is at the head: no unload's travel comes off the pull.
        self._unload_past_head_mm.pop(self._channel(lane), None)
        with self._operation():
            failure = self._retract_lane(conn, lane)
            if failure is not None:
                self.logger.error(f"{failure}; {lane.name} is left at the head sensor")
                self._set_strand(lane, "at_head")
                lane.loaded_to_hub = True
                self._mark_strand_loaded(lane)
                self.afc.save_vars()
        self._set_hub_state(lane)

    def _staging_busy(self) -> Optional[str]:
        """
        Why a staging feed cannot start now: the unit holds an operation (its own load,
        unload or calibration), or AFC is loading, unloading, swapping, ejecting or moving a
        lane (AFC_MOTION_STATES).

        :return Optional[str]: what it waits for, None when it can start
        """
        if self._operation_holds > 0:
            return "a BMCU operation"
        state = str(getattr(self.afc, "current_state", ""))
        if state in AFC_MOTION_STATES:
            return f"AFC ({state})"
        return None

    def _queue_staging(self, lane: AFCLane, busy: str) -> None:
        """
        Keep a lane's staging feed for when the unit and AFC are free, and start the timer
        that looks again. Nothing moves now and nothing is dropped.

        :param lane: the lane to stage
        :param busy: what it waits for
        """
        if lane.name not in self._staging_pending:
            self._staging_pending.append(lane.name)
            self.logger.info(f"BMCU {self.name}: staging {lane.name} waits for {busy}")
        reactor = self.afc.reactor
        waketime = reactor.monotonic() + STAGING_WAIT_S
        if self._staging_timer is None:
            self._staging_timer = reactor.register_timer(self._staging_tick, waketime)
        else:
            reactor.update_timer(self._staging_timer, waketime)

    def _staging_tick(self, eventtime: float) -> float:
        """
        Reactor timer: once the unit and AFC are free, run the waiting staging feeds in the
        order they were asked for; each checks its lane again (prep_post_load).

        :param eventtime: reactor event time
        :return float: when to look again, NEVER once nothing waits (the timer is kept and
            started again by the next wait)
        """
        if self._staging_busy() is not None:
            return eventtime + STAGING_WAIT_S
        pending, self._staging_pending = self._staging_pending, []
        for name in pending:
            lane = self.lanes.get(name)
            if lane is not None:
                self.prep_post_load(lane, gcmd="callback")
        return self.afc.reactor.NEVER

    def _feed_distance(self, conn: BMCUConnection, channel: int, millimeters: float,
                       interrupt: Optional[Callable[[], bool]] = None,
                       contact_pct: Optional[int] = None) -> Dict[str, Any]:
        """
        Feed a set distance and wait for the result.

        :param conn: the link
        :param channel: 0-based channel
        :param millimeters: distance (clamped to the firmware's 5..5000)
        :param interrupt: see BMCUConnection.wait_for_op
        :param contact_pct: buffer percentage that ends the feed, load_contact_pct when None
        :return dict: the operation result
        :raises BMCUError: when the firmware's motion gate held the feed
        """
        distance = min(max(millimeters, 5.0), 5000.0)
        if contact_pct is None:
            contact_pct = self.load_contact_pct
        op_id = conn.start_feed(MSG_FEED_DISTANCE, channel, distance, contact_pct,
                                int(self.feed_timeout * 1000.0))
        return self._wait_feed(conn, channel, op_id, interrupt)

    def _feed_to_contact(self, conn: BMCUConnection, channel: int, millimeters: float,
                         interrupt: Optional[Callable[[], bool]] = None) -> Dict[str, Any]:
        """
        Feed until the filament meets resistance, the distance runs out or interrupt()
        fires, and wait for the result.

        :param conn: the link
        :param channel: 0-based channel
        :param millimeters: distance limit (clamped to the firmware's 5..5000)
        :param interrupt: see BMCUConnection.wait_for_op
        :return dict: the operation result
        :raises BMCUError: when the firmware's motion gate held the feed
        """
        distance = min(max(millimeters, 5.0), 5000.0)
        op_id = conn.start_feed(MSG_FEED_TO_CONTACT, channel, distance, self.load_contact_pct,
                                int(self.feed_timeout * 1000.0))
        return self._wait_feed(conn, channel, op_id, interrupt)

    def _wait_feed(self, conn: BMCUConnection, channel: int, op_id: int,
                   interrupt: Optional[Callable[[], bool]]) -> Dict[str, Any]:
        """
        Wait for a feed's result. A feed that fails while its channel stayed at motor PWM 0
        gets the firmware's closed motion gate named next to its failure; the watch never
        stops a feed by itself.

        :param conn: the link
        :param channel: 0-based channel
        :param op_id: the feed's operation id
        :param interrupt: see BMCUConnection.wait_for_op
        :return dict: the operation result
        :raises BMCUTimeoutError: when no result arrives, with the gate named when it was shut
        """
        watch = MotionGateWatch(conn, channel, self.afc.reactor)

        def poll() -> bool:
            """
            Update the gate watch, then ask the caller's interrupt.

            :return bool: True to abort the feed
            """
            watch.check()
            return (interrupt is not None
                    and interrupt())

        try:
            result = conn.wait_for_op(op_id, self.feed_timeout + 5.0, poll)
        except BMCUTimeoutError as e:
            if not watch.closed:
                raise
            error_str = f"{e}; {self._gate_message(conn, channel, 'feed')}"
            raise BMCUTimeoutError(error_str)
        if (not result["ok"]
            and watch.closed):
            self.logger.warning(self._gate_message(conn, channel, "feed"))
        return result

    def _pull_back(self, conn: BMCUConnection, channel: int, timeout: float,
                   interrupt: Optional[Callable[[], bool]] = None,
                   stop_when: Optional[Callable[[], bool]] = None,
                   limit_pct: Optional[int] = None,
                   trace: Optional[str] = None,
                   on_drive: Optional[Callable[[], None]] = None,
                   held_s: float = 0.0) -> Dict[str, Any]:
        """
        Run the firmware's pull-back on a channel and wait until the channel is idle again,
        as BMCU-Klipper's _wait_pullback_safe does. The status is refreshed once after the
        command so the cached frame from before it is never read as the end. A buffer
        pinned at either stop (2 % or less, 98 % or more) across three fresh status frames
        spanning PULL_HELD_S is a jam: the channel is stopped and a BMCUError raised. A
        timeout names the firmware's closed motion gate when the channel stayed at PWM 0.

        :param conn: the link
        :param channel: 0-based channel
        :param timeout: seconds to wait for the channel to come to rest
        :param interrupt: polled each round; True stops the channel and ends the wait
        :param stop_when: polled each round; True stops the channel and ends the pull-back
            normally
        :param limit_pct: a buffer at or under it on every fresh frame for PULL_HELD_S stops
            the channel and raises; a frame over it after one at it starts the count again
        :param trace: a label to log every fresh status frame under at debug level, None
            for no trace
        :param on_drive: called once, when the motor is first seen driven: its PWM over
            PULL_HOLD_PWM or the odometer moved PULL_DRIVEN_MM. Never called for a pull-back
            that ends, stops or fails first
        :param held_s: seconds the buffer was already at limit_pct when the pull-back before
            this one ended, which count towards PULL_HELD_S. A pull in short lengths ends
            each one before a held strand has been at the limit that long
        :return dict: buffer_pct at the end, encoder_mm pulled and held_s, the seconds the
            buffer had been at limit_pct when the pull-back ended, 0.0 when it was over it
        :raises BMCUStoppedError: when interrupt() turned True
        :raises BMCUError: on a jam, the buffer held at limit_pct, a timeout or a dropped link
        """
        reactor = self.afc.reactor
        start_m = conn.channel_meters(channel)
        started = reactor.monotonic()
        trace_revision = -1
        conn.set_motion(channel, MOTION_PULL_BACK)
        deadline = reactor.monotonic() + timeout
        conn.refresh()
        watch = MotionGateWatch(conn, channel, reactor)
        next_poll = 0.0
        extreme_since: Optional[float] = None
        extreme_samples = 0
        last_revision = conn.status_revision
        limit_revision = -1
        limit_since: Optional[float] = None
        poll_s = FEED_POLL_S
        query_s = 0.15
        while True:
            # The cancel check of BMCU-Klipper's _wait_pullback_safe (manager.py).
            if (interrupt is not None
                and interrupt()):
                with contextlib.suppress(BMCUError):
                    conn.stop_channel(channel)
                error_str = f"BMCU {self.name}: pull-back stopped"
                raise BMCUStoppedError(error_str)
            if not conn.connected:
                error_str = f"BMCU {self.name}: link dropped during the pull-back"
                raise BMCUError(error_str)
            motion = conn.channel_motion(channel)
            buffer_pct = conn.channel_buffer_pct(channel)
            encoder_mm = abs(conn.channel_meters(channel) - start_m) * 1000.0
            now = reactor.monotonic()
            if (trace is not None
                and conn.status_revision != trace_revision):
                trace_revision = conn.status_revision
                self.logger.debug(f"BMCU {self.name}: {trace}: +{now - started:.2f}s "
                                  f"{MOTION_NAMES.get(motion, motion)} buf {buffer_pct}% pwm "
                                  f"{conn.channel_pwm(channel)} pulled {encoder_mm:.1f}mm")
            held = 0.0
            if limit_since is not None:
                held = held_s + now - limit_since
            if motion == MOTION_IDLE:
                return {"buffer_pct": buffer_pct, "encoder_mm": encoder_mm, "held_s": held}
            if (stop_when is not None
                and stop_when()):
                with contextlib.suppress(BMCUError):
                    conn.stop_channel(channel)
                return {"buffer_pct": buffer_pct, "encoder_mm": encoder_mm, "held_s": held}
            watch.check()
            # The frame the refresh after the command brought counts for the limit.
            if (limit_pct is not None
                and conn.status_revision != limit_revision):
                if buffer_pct > limit_pct:
                    # The strand got past what held it: what an earlier pull counted is void.
                    if limit_since is not None:
                        held_s = 0.0
                    limit_since = None
                elif limit_since is None:
                    limit_since = now
                elif held_s + now - limit_since >= PULL_HELD_S:
                    with contextlib.suppress(BMCUError):
                        conn.stop_channel(channel)
                    error_str = (f"BMCU {self.name}: pull-back was held at the buffer limit "
                                 f"for {held_s + now - limit_since:.1f}s, at {buffer_pct}% "
                                 f"after {encoder_mm:.0f}mm (motors stopped)")
                    raise BMCUError(error_str)
            limit_revision = conn.status_revision
            if (on_drive is not None
                and (abs(conn.channel_pwm(channel)) > PULL_HOLD_PWM
                     or encoder_mm >= PULL_DRIVEN_MM)):
                on_drive()
                on_drive = None
            if conn.status_revision != last_revision:
                last_revision = conn.status_revision
                if (buffer_pct <= 2
                    or buffer_pct >= 98):
                    if extreme_samples == 0:
                        extreme_since = now
                    extreme_samples += 1
                    if (extreme_samples >= 3
                        and extreme_since is not None
                        and now - extreme_since >= PULL_HELD_S):
                        with contextlib.suppress(BMCUError):
                            conn.stop_channel(channel)
                        error_str = (f"BMCU {self.name}: pull-back jammed, buffer stayed at "
                                     f"{buffer_pct}% across {extreme_samples} status frames "
                                     "(motors stopped)")
                        raise BMCUError(error_str)
                else:
                    extreme_since = None
                    extreme_samples = 0
            if now >= deadline:
                with contextlib.suppress(BMCUError):
                    conn.stop_channel(channel)
                error_str = f"BMCU {self.name}: pull-back did not finish in {timeout:.0f}s"
                if watch.closed:
                    error_str += f"; {self._gate_message(conn, channel, 'pull-back')}"
                raise BMCUError(error_str)
            if now >= next_poll:
                with contextlib.suppress(BMCUError):
                    conn.send(MSG_GET_STATUS)
                next_poll = now + query_s
            reactor.pause(min(deadline, now + poll_s))

    def _wait_unload_buffer_ready(self, conn: BMCUConnection, channel: int,
                                  interrupt: Optional[Callable[[], bool]] = None) -> int:
        """
        Wait for the buffer to sit away from its stops (5..95 %) so the pull-back starts
        from a safe position, as BMCU-Klipper's _wait_unload_buffer_ready does.

        :param conn: the link
        :param channel: 0-based channel
        :param interrupt: polled each round; True stops the channel and ends the wait
        :return int: the buffer percentage seen
        :raises BMCUStoppedError: when interrupt() turned True
        :raises BMCUError: when it stays at a stop for UNLOAD_BUFFER_READY_S, or the link drops
        """
        reactor = self.afc.reactor
        deadline = reactor.monotonic() + UNLOAD_BUFFER_READY_S
        next_poll = 0.0
        while True:
            # The cancel check of BMCU-Klipper's _wait_unload_buffer_ready
            # (manager.py).
            if (interrupt is not None
                and interrupt()):
                with contextlib.suppress(BMCUError):
                    conn.stop_channel(channel)
                error_str = f"BMCU {self.name}: wait for the buffer stopped"
                raise BMCUStoppedError(error_str)
            if not conn.connected:
                error_str = f"BMCU {self.name}: link dropped before the pull-back"
                raise BMCUError(error_str)
            buffer_pct = conn.channel_buffer_pct(channel)
            if 5 < buffer_pct < 95:
                return buffer_pct
            now = reactor.monotonic()
            if now >= deadline:
                error_str = (f"BMCU {self.name}: buffer stayed at {buffer_pct}% before the "
                             "pull-back")
                raise BMCUError(error_str)
            if now >= next_poll:
                with contextlib.suppress(BMCUError):
                    conn.send(MSG_GET_STATUS)
                next_poll = now + 0.15
            reactor.pause(min(deadline, now + FEED_POLL_S))

    def _retract_distance(self, conn: BMCUConnection, channel: int, millimeters: float,
                          from_rest: bool = False, pull_speed: Optional[float] = None,
                          **pull_options: Any) -> Dict[str, Any]:
        """
        Pull a channel back a set distance by running the pull-back with a temporary
        length, then restore the configured length. The firmware counts a pull-back that
        follows BEFORE_PULL_BACK from where that began (Motion_control.cpp:2773-2788), so
        what the channel moved since then comes off the distance. from_rest stops such a
        channel first, which makes the distance this pull's own.

        :param conn: the link
        :param channel: 0-based channel
        :param millimeters: distance (clamped to the firmware's 10..2000)
        :param from_rest: True to bring a channel in BEFORE_PULL_BACK to rest first
        :param pull_speed: mm/s for this pull's whole length instead of the configured
            speeds, which are restored with the length
        :param pull_options: _pull_back's stop_when, limit_pct, trace and on_drive
        :return dict: _pull_back's result
        """
        distance = min(max(millimeters, PULL_MIN_MM), PULL_MAX_MM)
        if from_rest:
            conn.refresh()
            if conn.channel_motion(channel) == MOTION_BEFORE_PULL_BACK:
                conn.stop_channel(channel)
        conn.runtime_sync(self._runtime_payload((channel, distance), pull_speed))
        try:
            return self._pull_back(conn, channel, self.unload_timeout, **pull_options)
        finally:
            with contextlib.suppress(BMCUError):
                conn.runtime_sync()

    def _pull_to_switch(self, conn: BMCUConnection, channel: int) -> Tuple[Dict[str, Any], bool]:
        """
        Pull a channel's filament back as far as the firmware allows (PULL_MAX_MM, whatever
        unload_retract says, because the strand may fill the whole tube). The firmware ends
        the pull-back at that length or as soon as the channel's switch reads empty, and
        then feeds forward until the switch reads filament again (its redetect state), so the
        channel reads present either way. Only a pull measurably short of the requested
        length proves the tip reached the switch.

        :param conn: the link
        :param channel: 0-based channel
        :return tuple: (_pull_back's result, True when the pull ended short of the requested
            length, so the tip is at the switch)
        """
        pulled = self._retract_distance(conn, channel, PULL_MAX_MM)
        return pulled, pulled["encoder_mm"] < PULL_MAX_MM - PULL_CONFIRM_MARGIN_MM

    def eject_lane(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        Pull a lane's filament back into the BMCU until its channel switch releases, so the
        spool can be taken out. Refused while the lane is in the toolhead. A lane recorded
        unretracted or at the head has its strand in the tube: that is pulled back to the
        channel switch first (see _retract_lane), and a failed pull-back stops the eject. The
        lane's hub and strand records are cleared only when the retract finished or there was
        no filament to eject; a failed eject keeps them.

        :param lane: lane to eject
        :param gcmd: command context AFC runs scripts and reports errors through
        """
        conn = self._connected()
        if conn is None:
            self.logger.error(f"BMCU {self.name}: not connected, cannot eject {lane.name}")
            return
        channel = self._channel(lane)
        if lane.tool_loaded:
            self.logger.error(f"BMCU {self.name}: {lane.name} is loaded in the toolhead, run "
                              "TOOL_UNLOAD first")
            return
        ejected = False
        with self._operation():
            if lane.name in self._unretracted or lane.name in self._at_head:
                message = self._retract_lane(conn, lane, stage=False)
                if message is not None:
                    self.logger.error(message)
                    self._set_hub_state(lane)
                    return
            try:
                if conn.channel_route(channel) != ROUTE_EMPTY:
                    conn.mark_unloaded(channel)
                if not conn.channel_present(channel):
                    ejected = True
                    self.logger.info(f"BMCU {self.name}: no filament in channel {channel + 1} "
                                     f"to eject for {lane.name}")
                else:
                    op_id = conn.start_channel_retract(channel)
                    result = conn.wait_for_op(op_id, self.unload_timeout)
                    ejected = bool(result["ok"])
                    if not ejected:
                        self.logger.error(f"BMCU {self.name}: eject of {lane.name} stopped: "
                                          f"{result['reason']} after "
                                          f"{result['measured_mm']:.0f}mm")
            except BMCUError as e:
                if isinstance(e, BMCUTimeoutError):
                    # Stop the firmware's retract together with the host's wait.
                    with contextlib.suppress(BMCUError):
                        conn.abort_operation()
                self.logger.error(f"BMCU {self.name}: eject failed for {lane.name}: {e}")
        if ejected:
            self._set_not_ready(lane)
        self._set_hub_state(lane)

    def lane_move(self, cur_lane: AFCLane, distance: float, speed_mode: Any) -> None:
        """
        Move a lane's filament with the BMCU instead of a stepper.

        :param cur_lane: the lane
        :param distance: signed distance in mm; positive feeds, negative pulls back
        :param speed_mode: AFC speed mode (unused; the BMCU runs its own speeds)
        """
        conn = self._connected()
        if conn is None:
            self.logger.error(f"BMCU {self.name}: not connected for lane_move")
            return
        channel = self._channel(cur_lane)
        with self._operation():
            try:
                if distance > 0:
                    result = self._feed_distance(conn, channel, distance)
                    if not result["ok"]:
                        self.logger.warning(f"BMCU {self.name}: {cur_lane.name} move stopped: "
                                            f"{result['reason']} after "
                                            f"{result['measured_mm']:.0f}mm")
                elif distance < 0:
                    self._retract_distance(conn, channel, abs(distance))
            except (BMCUError, ValueError) as e:
                self.logger.error(f"BMCU {self.name}: lane_move failed for {cur_lane.name}: {e}")

    def _move_lane(self, lane: AFCLane, delay: float=0.0, enable_movement: bool=True, *,
                   gcmd: AFCGcmd) -> bool:
        """
        PREP's lane move, on AFC's [AFC_prep] setting like every other unit's: a short pull and
        push that leaves the strand where it was. The pull draws the buffer negative only
        when the gears hold the strand, and that marks a lane AFC doesn't have loaded as
        loaded through AFC's own call. The pull never reaches past the lane's dist_hub, so it
        can't back the filament out of the unit.

        :param lane: lane being prepped
        :param delay: unused (the BMCU reports when each move ends)
        :param enable_movement: False leaves the lane still
        :param gcmd: command context AFC runs scripts and reports errors through
        :return bool: the lane's prep state
        """
        conn = self._connected()
        if (not enable_movement
            or conn is None):
            return lane.prep_state
        channel = self._channel(lane)
        distance = min(self.prep_pull_distance, lane.dist_hub)
        if (distance < PREP_PULL_MIN_MM
            or self._is_printing()
            or lane.tool_loaded
            or not conn.channel_calibrated(channel)):
            return lane.prep_state
        # A head whose sensor reads filament while AFC has no lane loaded in it lost its
        # record (a restart, a power cut): every lane of that head is pulled, whatever its
        # route or records say, until the one the gears hold is found.
        lost = self._head_lost_its_lane(lane, conn)
        route = conn.channel_route(channel)
        if (not lost
            and (self._head_holders(lane, conn)
                 or route != ROUTE_EMPTY)):
            return lane.prep_state
        start = conn.channel_buffer_pct(channel)
        start_m = conn.channel_meters(channel)
        with self._operation():
            try:
                self._retract_distance(conn, channel, distance)
            except BMCUError as e:
                self.logger.info(f"BMCU {self.name}: {lane.name} PREP pull ended: {e}")
            end = conn.channel_buffer_pct(channel)
            moved = abs(conn.channel_meters(channel) - start_m) * 1000.0
            self.logger.info(f"BMCU {self.name}: {lane.name} PREP pull: buffer {start}->{end}%, "
                             f"moved {moved:.1f}mm of {distance:.1f}mm")
            if moved > 0.0:
                try:
                    self._feed_distance(conn, channel, moved)
                except BMCUError as e:
                    self.logger.warning(f"BMCU {self.name}: {lane.name} not fed back after its "
                                        f"PREP pull: {e}")
            # The pull and the feed back left the route UNCERTAIN (firmware main.cpp
            # ams_state_begin_change); the strand is back where it started, so the route is
            # committed as it was before the pull.
            if route == ROUTE_LOADED:
                self._mark_strand_loaded(lane)
            else:
                self._mark_strand_unloaded(lane)
        if end < HELD_BUFFER_PCT:
            self._console(f"{lane.name} is held by the gears of {lane.extruder_obj.name}; "
                          "marking it loaded")
            self._clear_records(lane)
            lane.set_tool_loaded(gcmd=gcmd)
            self.afc.save_vars()
        return lane.prep_state

    def _head_lost_its_lane(self, lane: AFCLane, conn: BMCUConnection) -> bool:
        """
        Whether the lane's head holds filament that AFC has no lane for: its toolhead sensor
        reads filament, the extruder reports no lane loaded, and the lane's channel has
        filament. PREP then pulls on the lane to learn whether the gears hold it.

        :param lane: lane being prepped
        :param conn: the link
        :return bool: True when the lane may be the one in the head
        """
        extruder = lane.extruder_obj
        if (extruder.lane_loaded is not None
            or not self._has_toolhead_sensor(lane)
            or not conn.channel_present(self._channel(lane))):
            return False
        return bool(lane.get_toolhead_pre_sensor_state())

    def check_runout(self, cur_lane: AFCLane) -> bool:
        """
        The BMCU's channel switch reports a runout while printing.

        :param cur_lane: the lane (unused beyond context)
        :return bool: True when AFC reports a print in progress
        """
        return self._is_printing()

    def _is_printing(self) -> bool:
        """
        Whether AFC reports a print in progress.

        :return bool: True while printing
        """
        try:
            return bool(self.afc.function.is_printing())
        except Exception:
            return False

    def on_filament_insert(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        Filament arrived at a channel: stage it at the hub when configured, then the base
        insert event.

        :param lane: the lane
        :param gcmd: command context AFC runs scripts and reports errors through
        """
        try:
            self.prep_post_load(lane, gcmd=gcmd)
        except Exception as e:
            self.logger.error(f"BMCU {self.name}: prep_post_load error for {lane.name}: {e}")
        super().on_filament_insert(lane, gcmd=gcmd)

    def on_filament_remove(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        Filament left a channel: it is no longer in the unit, at the hub or in the shared
        path.

        :param lane: the lane
        :param gcmd: command context AFC runs scripts and reports errors through
        """
        self._set_not_ready(lane)
        self._set_hub_state(lane)

    def system_Test(self, cur_lane: AFCLane, delay: float, assignTcmd: bool,
                    enable_movement: bool, gcmd: AFCGcmd) -> bool:
        """
        PREP for one lane: read the channel from the BMCU instead of switches, set the
        lane's prep/loaded/tooled state and LEDs, and report.

        :param cur_lane: lane being prepped
        :param delay: unused (kept for interface compatibility)
        :param assignTcmd: when True, assign the lane's tool (Tn) command
        :param enable_movement: unused (kept for interface compatibility)
        :param gcmd: command context AFC runs scripts and reports errors through
        :return bool: True when the lane passed the prep checks
        """
        msg = ""
        succeeded = True
        cur_lane.unsync_to_extruder(False, gcmd=gcmd)
        self._wait_first_connect()
        conn = self._connected()
        if conn is not None:
            channel = self._channel(cur_lane)
            try:
                conn.refresh()
            except BMCUError as e:
                self.logger.debug(f"BMCU {self.name}: status refresh failed during PREP: {e}")
            present = conn.channel_present(channel)
            self._migrate_staged_record(cur_lane, present)
            cur_lane.prep_state = present
            cur_lane.loaded_to_hub = present
            if not present:
                self._set_not_ready(cur_lane)
                self._set_hub_state(cur_lane)
            elif (cur_lane.name in self._staged
                  and not cur_lane.tool_loaded
                  and conn.channel_route(channel) == ROUTE_UNCERTAIN):
                # Staging used to leave the feed's route change uncommitted.
                with self._operation():
                    self._mark_strand_unloaded(cur_lane)
            if present:
                self._move_lane(cur_lane, delay, enable_movement, gcmd=gcmd)
            if not conn.channel_calibrated(channel):
                msg += ("<span class=warning--text>BUFFER NOT CALIBRATED, run "
                        f"AFC_BMCU_CALIBRATE_BUFFER UNIT={self.name} LANE={cur_lane.name}"
                        "</span> ")
        else:
            self._migrate_staged_record(cur_lane, False)
            msg = "<span class=error--text>BMCU NOT CONNECTED</span>"
            succeeded = False

        if succeeded:
            if not cur_lane.prep_state:
                if not cur_lane.raw_load_state:
                    self.lane_not_ready(cur_lane, gcmd=gcmd)
                    msg += "<span class=success--text>EMPTY READY FOR SPOOL</span>"
                else:
                    self.lane_fault(cur_lane, gcmd=gcmd)
                    msg += "<span class=error--text>CHECK FILAMENT Prep: False - Load: True</span>"
                    succeeded = False
            else:
                self.lane_loaded(cur_lane, gcmd=gcmd)
                msg += "<span class=success--text>LOCKED</span>"
                # The channel switch is the BMCU's load indicator, so LOADED is not gated on
                # raw_load_state (the virtual hub signal).
                cur_lane.status = AFCLaneState.LOADED
                msg += "<span class=success--text> AND LOADED</span>"
                self.lane_illuminate_spool(cur_lane)

                if (cur_lane.tool_loaded
                    and cur_lane.extruder_obj.lane_loaded == cur_lane.name
                    and self._head_reads_clear(cur_lane)):
                    # succeeded is only still True with a link.
                    assert conn is not None
                    self._resume_unloaded(conn, cur_lane, gcmd=gcmd)
                    msg += "<span class=warning--text> UNLOADED, head sensor clear</span>"
                elif (cur_lane.tool_loaded
                      and cur_lane.extruder_obj.lane_loaded == cur_lane.name):
                    cur_lane.loaded_to_hub = True
                    self._set_hub_state(cur_lane)
                    cur_lane.sync_to_extruder(gcmd=gcmd)
                    msg += cur_lane.extruder_obj.prep_on_shuttle_check(cur_lane, gcmd=gcmd)
                    if self.afc.current == cur_lane.name:
                        self.afc.spool.set_active_spool(cur_lane.spool_id)
                        # The LED hook only: the follower is resumed below, and PREP is
                        # no manual mark (no purge flag).
                        super().lane_tool_loaded(cur_lane, gcmd=gcmd)
                        cur_lane.status = AFCLaneState.TOOLED
                        self.printer.send_event("afc:tool_loaded", cur_lane)
                    else:
                        self.lane_tool_loaded_idle(cur_lane, gcmd=gcmd)
                    cur_lane.enable_buffer()
                    # The BMCU must follow the extruder again for a lane found in the tool:
                    # now with the toolhead active, else on its next activity.
                    # succeeded is only still True with a link.
                    assert conn is not None
                    if (self.stop_follow_on_idle
                        and not self._toolhead_active):
                        self._idle_stopped.add(cur_lane.name)
                    else:
                        try:
                            conn.set_motion(self._channel(cur_lane), MOTION_ON_USE)
                        except BMCUError as e:
                            self.logger.warning(f"BMCU {self.name}: could not resume following "
                                                f"for {cur_lane.name}: {e}")

        if assignTcmd:
            self.afc.function.TcmdAssign(cur_lane)
        cur_lane.send_lane_data()
        cur_lane.do_enable(False)
        self.logger.info(f"{cur_lane.name} tool cmd: {cur_lane.map_to_string():3} {msg}")
        cur_lane.set_afc_prep_done()
        return succeeded

    def _head_reads_clear(self, cur_lane: AFCLane) -> bool:
        """
        Whether a lane AFC restored as loaded in its toolhead is shown out of it by the head's
        sensors, as AFC's own units judge it in PREP (AFC_BoxTurtle.system_Test): neither the
        toolhead pre sensor nor tool_end reads filament. A head without a presence sensor (none,
        a virtual one, or a buffer as tool_start, which AFC checks by ramming instead) cannot
        tell, so it reads False.

        :param cur_lane: the lane, recorded tool loaded
        :return bool: True when the head's sensors read no filament
        """
        extruder = cur_lane.extruder_obj
        if (not self._has_toolhead_sensor(cur_lane)
            or extruder.tool_start == "buffer"):
            return False
        return not (cur_lane.get_toolhead_pre_sensor_state()
                    or extruder.tool_end_state)

    def _resume_unloaded(self, conn: BMCUConnection, cur_lane: AFCLane, *,
                         gcmd: AFCGcmd) -> None:
        """
        PREP found a lane AFC restored as loaded in its toolhead while the head's sensors read
        no filament (an unload that failed after its tip form, say): the lane is Unloaded, out of
        the head and still in the shared path. No error and no fault: the channel stops
        following, its route is committed occupied, AFC's lane and extruder state are set
        unloaded as an unload's finish does (set_tool_unloaded), and the next load of this
        lane carries on from there while another lane's load retracts it first
        (lane_change_retract). Best effort on the BMCU: a refusal is a warning.

        :param conn: the link
        :param cur_lane: the lane, with its channel present
        :param gcmd: command context AFC runs scripts and reports errors through
        """
        channel = self._channel(cur_lane)
        extruder = cur_lane.extruder_obj
        with self._operation():
            try:
                if conn.channel_motion(channel) != MOTION_IDLE:
                    conn.set_motion(channel, MOTION_IDLE)
            except BMCUError as e:
                self.logger.warning(f"BMCU {self.name}: could not stop {cur_lane.name} following "
                                    f"the extruder: {e}")
            if conn.channel_route(channel) != ROUTE_LOADED:
                self._mark_strand_loaded(cur_lane)
            try:
                conn.refresh()
            except BMCUError as e:
                self.logger.debug(f"BMCU {self.name}: status refresh failed: {e}")
        # The channel no longer follows, so lane_tool_unloaded only drops the hub signal.
        cur_lane.set_tool_unloaded(normal_toolchange=self.afc.current == cur_lane.name, gcmd=gcmd)
        cur_lane.status = AFCLaneState.LOADED
        cur_lane.loaded_to_hub = True
        self._set_hub_state(cur_lane)
        self._set_strand(cur_lane, "unretracted")
        self.afc.save_vars()
        self._console(f"{cur_lane.name} was saved as loaded in {extruder.name}, but its head "
                      "sensor reads no filament: recorded Unloaded (out of the head, tip in the "
                      "shared path); its next load carries on from there, another lane's load "
                      "retracts it first")

    # Toolhead load and unload
    def unit_load_lane(self, cur_lane: AFCLane, cur_extruder: AFCExtruder,
                       load_to_gears: bool = False, *, gcmd: AFCGcmd) -> bool:
        """
        Full toolhead load for a BMCU lane (AFC.load_sequence's unit_load_lane hook). Feeds
        with the BMCU until the toolhead sensor triggers, then on a Snapmaker U1 head runs
        BMCU-Klipper's U1 load into the nozzle, elsewhere sets the BMCU to follow the
        extruder and advances tool_stn, and finalizes the lane state. A strand already at
        the head sensor or in the nozzle is carried on from there (see _load_inner). A good
        load forgets every record of the lane (unretracted, at the head, in the nozzle).

        :param cur_lane: lane to load
        :param cur_extruder: extruder the lane loads into
        :param load_to_gears: stop once the BMCU follows the extruder, without the tool_stn
            move. A Snapmaker U1 head's load cannot stop there and is refused.
        :param gcmd: command context AFC runs scripts and reports errors through
        :return bool: True on a verified load, False on failure
        """
        if (load_to_gears
            and self._is_u1_head(cur_extruder)):
            message = (f"{cur_lane.name}: a BMCU load into a Snapmaker U1 head cannot stop at the "
                       "extruder gears.")
            self.afc.error.AFC_error(message, pause=self.afc.function.in_print(), gcmd=gcmd)
            return False
        with self._operation():
            if not self._load_inner(cur_lane, cur_extruder, load_to_gears=load_to_gears,
                                    gcmd=gcmd):
                return False
        self._clear_records(cur_lane)
        cur_lane.status = AFCLaneState.TOOL_LOADED
        self.afc.save_vars()
        return True

    def _has_toolhead_sensor(self, cur_lane: AFCLane) -> bool:
        """
        Whether the lane's extruder has a real toolhead sensor to confirm against, as AFC
        counts it: a pin or buffer tool_start, or a U1 head's u1_filament_sensor_name.

        :param cur_lane: the lane
        :return bool: False for no sensor or a virtual one
        """
        return bool(cur_lane.extruder_obj.has_toolhead_sensor)

    def _is_u1_head(self, cur_extruder: AFCExtruder) -> bool:
        """
        Whether the extruder is a Snapmaker U1 head, which AFC marks with
        u1_filament_sensor_name; BMCU-Klipper selects its snapmaker_u1 driver for it.

        :param cur_extruder: the extruder
        :return bool: True for a U1 head
        """
        return cur_extruder.filament_sensor_name is not None

    def _load_inner(self, cur_lane: AFCLane, cur_extruder: AFCExtruder,
                    load_to_gears: bool = False, *, gcmd: AFCGcmd) -> bool:
        """
        Load transport: BMCU feed to the toolhead sensor (or to contact without one), then
        the U1 head load, or the follower on and tool_stn into the nozzle.

        A load works from wherever the lane's filament is. When the head sensor already reads
        filament and it is known to be this lane's (see _strand_state) the load carries on
        from there: from the nozzle (its last load pushed it there) straight to the purge, or
        from the head sensor without the BMCU feed. Filament that is not known to be this
        lane's is refused.

        :param cur_lane: lane to load
        :param cur_extruder: extruder the lane loads into
        :param load_to_gears: stop once the BMCU follows the extruder, without the tool_stn move
        :param gcmd: command context AFC runs scripts and reports errors through
        :return bool: True once the filament is in the toolhead; False on any failure
            (reported through handle_lane_failure)
        """
        afc = self.afc
        conn = self._connected()
        if conn is None:
            afc.error.handle_lane_failure(cur_lane, f"BMCU not connected ({self.serial_port})",
                                          pause=afc.function.in_print(), gcmd=gcmd)
            return False
        channel = self._channel(cur_lane)
        if not conn.channel_calibrated(channel):
            afc.error.handle_lane_failure(
                cur_lane, f"BMCU channel {channel + 1} buffer is not calibrated, run "
                f"AFC_BMCU_CALIBRATE_BUFFER UNIT={self.name} LANE={cur_lane.name} first",
                pause=afc.function.in_print(), gcmd=gcmd)
            return False
        if not conn.channel_present(channel):
            afc.error.handle_lane_failure(cur_lane, f"no filament in BMCU channel {channel + 1}",
                                          pause=afc.function.in_print(), gcmd=gcmd)
            return False
        has_sensor = self._has_toolhead_sensor(cur_lane)
        if (has_sensor
            and cur_lane.get_toolhead_pre_sensor_state()):
            where = self._strand_state(conn, cur_lane, cur_extruder)
            if where is not None:
                return self._carry_forward(conn, cur_lane, cur_extruder, channel, where,
                                           load_to_gears=load_to_gears, gcmd=gcmd)
            if not self._clear_head_sensor(conn, cur_lane, cur_extruder, gcmd=gcmd):
                return False
        if not self._clear_shared_path(conn, cur_lane, gcmd=gcmd):
            return False
        # A route to this head still LOADED that no record explains is refused, as
        # BMCU-Klipper refuses it.
        if not self._require_exclusive_route(conn, cur_lane, cur_extruder, channel, gcmd=gcmd):
            return False
        u1_head = self._is_u1_head(cur_extruder)
        if u1_head:
            refusal = self._u1_prepare_head(cur_lane, cur_extruder, gcmd=gcmd)
            if refusal is not None:
                afc.error.handle_lane_failure(cur_lane, refusal,
                                              pause=afc.function.in_print(), gcmd=gcmd)
                return False

        budget = self._head_feed_budget(cur_lane)
        buffer_obj = cur_lane.buffer_obj
        if (buffer_obj is not None
            and hasattr(buffer_obj, "enable_advance_latch")):
            buffer_obj.enable_advance_latch()

        interrupt: Optional[Callable[[], bool]] = None
        if has_sensor:
            interrupt = cur_lane.get_toolhead_pre_sensor_state
        try:
            result = self._feed_to_head(conn, cur_lane, channel, budget, interrupt, u1_head)
        except (BMCUError, ValueError) as e:
            afc.error.handle_lane_failure(cur_lane, f"BMCU feed failed for {cur_lane.name}: {e}",
                                          pause=afc.function.in_print(), gcmd=gcmd)
            return False

        fed = result["measured_mm"]
        if has_sensor:
            reached = bool(cur_lane.get_toolhead_pre_sensor_state())
            if not reached:
                self._record_short_feed(cur_lane, result)
                afc.error.handle_lane_failure(cur_lane, self._not_at_head_text(cur_lane, result),
                                              pause=afc.function.in_print(), gcmd=gcmd)
                return False
        elif not result["ok"]:
            message = (f"BMCU feed for {cur_lane.name} stopped: {result['reason']} after "
                       f"{fed:.0f}mm without meeting the extruder")
            afc.error.handle_lane_failure(cur_lane, message,
                                          pause=afc.function.in_print(), gcmd=gcmd)
            return False
        self._log_delta(f"BMCU load: fed {fed:.0f}mm to the toolhead")

        self._set_strand(cur_lane, "at_head")
        cur_lane.loaded_to_hub = True
        return self._load_from_head(conn, cur_lane, cur_extruder, channel,
                                    feed=f"arrival {result['reason']} {fed:.0f}mm",
                                    load_to_gears=load_to_gears, gcmd=gcmd)

    def _require_exclusive_route(self, conn: BMCUConnection, cur_lane: AFCLane,
                                 cur_extruder: AFCExtruder, channel: int, *,
                                 gcmd: AFCGcmd) -> bool:
        """
        Refuse a load while another channel's route to the same head reads LOADED, as
        BMCU-Klipper's _require_exclusive_endpoint_route does with
        _loaded_devices_for_endpoint (manager.py): the lanes of this
        unit that feed the same extruder, the channel being loaded left out, ROUTE_LOADED
        only, read from the last status. Their filament may still fill the shared tube, and
        a feed meeting it would read as contact. Nothing is sent to the BMCU.

        :param conn: the link
        :param cur_lane: lane about to load
        :param cur_extruder: extruder it loads into
        :param channel: its channel
        :param gcmd: command context AFC runs scripts and reports errors through
        :return bool: True when no other route to the head reads LOADED; False on a refusal
            (reported through handle_lane_failure)
        """
        occupied: List[Tuple[AFCLane, int]] = []
        for other in self.lanes.values():
            other_channel = self._slot_map.get(other.name)
            if (other_channel is None
                or other_channel == channel
                or other.extruder_obj is not cur_extruder):
                continue
            if conn.channel_route(other_channel) == ROUTE_LOADED:
                occupied.append((other, other_channel))
        if not occupied:
            return True
        afc = self.afc
        summary = ", ".join(f"{other.name} (BMCU channel {other_channel + 1} reads LOADED)"
                            for other, other_channel in occupied)
        message = (f"{cur_extruder.name} is already occupied by {summary}; unload that route "
                   f"before loading another lane.\nIts filament may still be in the tube from "
                   "an unload whose pull-back did not end.")
        for other, _other_channel in occupied:
            message += (f"\nTo resolve, load {other.name} with its own tool change (it feeds "
                        f"from where it is), or eject it with LANE_UNLOAD LANE={other.name}.")
        if afc.function.in_print():
            message += "\nOnce cleared, click resume to continue printing"
        afc.error.handle_lane_failure(cur_lane, message, pause=afc.function.in_print(), gcmd=gcmd)
        return False

    def _head_feed_budget(self, cur_lane: AFCLane) -> float:
        """
        The most a feed to the head sensor may run for a lane: the whole route from the
        channel switch to the head with HEAD_FEED_SLIP, whatever its record says of the tip.
        The feed ends at the sensor or at resistance; this length or feed_timeout only ends
        one whose filament does not move.

        :param cur_lane: the lane
        :return float: mm
        """
        hub = cur_lane.hub_obj
        bowden = float(getattr(hub, "afc_bowden_length", 0.0)) if hub is not None else 0.0
        return (bowden + cur_lane.dist_hub) * HEAD_FEED_SLIP

    def _tip_past_merger(self, cur_lane: AFCLane) -> bool:
        """
        Whether a lane's record puts its tip at the merger or past it, so a pull-back of
        HEAD_FEED_RETRY_RETRACT_MM cannot take it out of the channel.

        :param cur_lane: the lane
        :return bool: True for a recorded strand
        """
        return self._strand_of(cur_lane) is not None

    def _not_at_head_text(self, cur_lane: AFCLane, result: Dict[str, Any]) -> str:
        """
        Why a feed to the head sensor failed, from its result.

        :param cur_lane: the lane
        :param result: the feed's operation result
        :return str: the lane failure's message
        """
        fed = result["measured_mm"]
        if result["reason"] in ("contact", "buffer_limit"):
            return (f"BMCU feed for {cur_lane.name} met resistance after {fed:.0f}mm before "
                    "reaching the toolhead sensor, check the filament path between the BMCU "
                    "and the toolhead")
        if result["reason"] in ("distance_limit", "target"):
            return (f"Filament did not reach the toolhead sensor after {fed:.0f}mm for "
                    f"{cur_lane.name} and met no resistance: the filament is not moving or "
                    "the head sensor does not read it, check the filament path")
        return f"BMCU feed for {cur_lane.name} stopped: {result['reason']} after {fed:.0f}mm"

    def _feed_to_head(self, conn: BMCUConnection, cur_lane: AFCLane, channel: int,
                      budget: float, interrupt: Optional[Callable[[], bool]],
                      u1_head: bool) -> Dict[str, Any]:
        """
        Feed a lane to its head sensor: on a U1 head a feed of the budget with
        arrival_contact_pct as BMCU-Klipper's U1 load runs it, elsewhere a feed to
        contact.

        Not in BMCU-Klipper, which fails the load here: a feed the buffer ended short of the
        head sensor is pulled back HEAD_FEED_RETRY_RETRACT_MM (_retract_before_retry) and
        fed again for what is left of the budget, feed_retries times at most. A buffer end
        with the head sensor reading, or with no head sensor, is an arrival and is not fed
        again.

        :param conn: the link
        :param cur_lane: the lane
        :param channel: 0-based channel
        :param budget: mm the feeds may run in all
        :param interrupt: the head sensor read that ends a feed, None without a sensor
        :param u1_head: True for a U1 head
        :return dict: the last feed's result, measured_mm the distance of all of them
        :raises BMCUError: when a feed cannot run (see _feed_distance, _feed_to_contact)
        """
        def feed(millimeters: float) -> Dict[str, Any]:
            if u1_head:
                return self._feed_distance(conn, channel, millimeters, interrupt,
                                           self.arrival_contact_pct)
            return self._feed_to_contact(conn, channel, millimeters, interrupt)

        result = feed(budget)
        fed = float(result["measured_mm"])
        tries = 0
        while (result["reason"] in ("buffer_limit", "contact")
               and budget - fed >= FEED_MIN_MM
               and tries < self.feed_retries
               and interrupt is not None
               and not interrupt()):
            tries += 1
            buffer_pct = conn.channel_buffer_pct(channel)
            self.logger.info(f"BMCU {self.name}: feed of {cur_lane.name} met resistance "
                             f"({result['reason']}, {buffer_pct}%) after {fed:.0f}mm short of "
                             "the head sensor, pulling it back and feeding again (retry "
                             f"{tries} of {self.feed_retries})")
            pulled = self._retract_before_retry(conn, cur_lane, channel, fed)
            if pulled is None:
                break
            fed -= pulled
            result = feed(budget - fed)
            fed += float(result["measured_mm"])
        return dict(result, measured_mm=max(fed, 0.0))

    def _retract_before_retry(self, conn: BMCUConnection, cur_lane: AFCLane, channel: int,
                              fed: float) -> Optional[float]:
        """
        Pull a lane back before a feed that met resistance is run again, so the tip meets
        the stop moving: HEAD_FEED_RETRY_RETRACT_MM, or no more than this load fed when the
        tip came from the channel switch (a longer pull would take it out of the channel).
        Such a tip fed less than the firmware's least pull is not pulled back.

        :param conn: the link
        :param cur_lane: the lane
        :param channel: 0-based channel
        :param fed: mm the tip is forward of where this load started
        :return Optional[float]: mm pulled back, None when the pull failed (no retry)
        """
        distance = HEAD_FEED_RETRY_RETRACT_MM
        if not self._tip_past_merger(cur_lane):
            distance = min(distance, fed)
        if distance < PULL_MIN_MM:
            return 0.0
        with contextlib.suppress(BMCUError):
            self._wait_unload_buffer_ready(conn, channel)
        try:
            pulled = self._retract_distance(conn, channel, distance, from_rest=True)
        except BMCUError as e:
            self.logger.info(f"BMCU {self.name}: no retry for {cur_lane.name}: {e}")
            return None
        return float(pulled["encoder_mm"])

    def _record_short_feed(self, cur_lane: AFCLane, result: Dict[str, Any]) -> None:
        """
        A feed to the head sensor that moved the filament (the firmware's least feed or more)
        and stopped short of the sensor left the tip in the shared path: the lane is Unloaded
        (the unretracted record), with its route committed LOADED and idle as for any strand
        there, so its own next load feeds on from there and another lane's load retracts it
        first. A feed that moved less leaves the record as it was.

        :param cur_lane: the lane
        :param result: the feed's result
        """
        if float(result["measured_mm"]) < FEED_MIN_MM:
            return
        self._set_strand(cur_lane, "unretracted")
        with self._operation():
            self._mark_strand_loaded(cur_lane)

    def _load_from_head(self, conn: BMCUConnection, cur_lane: AFCLane,
                        cur_extruder: AFCExtruder, channel: int, feed: str = "none",
                        load_to_gears: bool = False, *, gcmd: AFCGcmd) -> bool:
        """
        The load from the toolhead sensor on: on a U1 head BMCU-Klipper's load into the nozzle
        with its coil check, elsewhere the follower on and tool_stn into the nozzle.

        :param conn: the link
        :param cur_lane: lane being loaded, its tip at the toolhead sensor
        :param cur_extruder: extruder the lane loads into
        :param channel: 0-based channel
        :param feed: what the feed that brought the tip here reported, for the coil log
        :param load_to_gears: stop once the BMCU follows the extruder, without the tool_stn move
        :param gcmd: command context AFC runs scripts and reports errors through
        :return bool: True once the filament is in the toolhead; False on any failure
            (reported through handle_lane_failure)
        """
        afc = self.afc
        if self._is_u1_head(cur_extruder):
            failure = self._u1_load_to_nozzle(conn, cur_lane, cur_extruder, channel,
                                              feed=feed, gcmd=gcmd)
            if failure is not None:
                with contextlib.suppress(BMCUError):
                    conn.stop_channel(channel)
                afc.error.handle_lane_failure(cur_lane, failure,
                                              pause=afc.function.in_print(), gcmd=gcmd)
                return False
            self._set_hub_state(cur_lane)
            self._log_delta("BMCU load transport complete")
            return True
        try:
            conn.mark_loaded(channel)
            conn.set_motion(channel, MOTION_ON_USE)
            conn.refresh()
        except BMCUError as e:
            afc.error.handle_lane_failure(cur_lane, f"BMCU could not start following the "
                                          f"extruder for {cur_lane.name}: {e}",
                                          pause=afc.function.in_print(), gcmd=gcmd)
            return False

        tool_stn = cur_extruder.tool_stn or 0
        if (tool_stn > 0
            and not load_to_gears):
            self.logger.info(f"BMCU load: advancing tool_stn {tool_stn:.0f}mm to nozzle for "
                             f"{cur_lane.name}")
            cur_lane.activate_toolhead_extruder()
            afc.move_e_pos(tool_stn, cur_extruder.tool_load_speed, "tool stn")
            self._log_delta("BMCU load: tool_stn to nozzle")
        self._set_hub_state(cur_lane)
        self._log_delta("BMCU load transport complete")
        return True

    def _head_holders(self, lane: AFCLane, conn: Optional[BMCUConnection] = None) -> List[str]:
        """
        The other lanes that hold the lane's extruder: the lane the extruder reports loaded,
        and this unit's lanes on it that are in the toolhead or recorded at the head or in
        the nozzle. With a link also this unit's lanes on it whose route is committed LOADED,
        except a staged lane. An UNCERTAIN route alone is no evidence: every feed and
        pull-back leaves one until the host commits it (firmware main.cpp
        ams_state_begin_change), also a PREP pull and push or a feed that stopped at the
        merger, none of which reaches the head.

        :param lane: the lane
        :param conn: the link, to read routes with (None: records only)
        :return list: the other lanes' names, sorted
        """
        holders = set()
        loaded = lane.extruder_obj.lane_loaded
        if (loaded is not None
            and loaded != lane.name):
            holders.add(loaded)
        for other in self.lanes.values():
            if (other is lane
                or other.extruder_obj is not lane.extruder_obj):
                continue
            if (other.tool_loaded
                or other.name in self._at_head
                or other.name in self._in_tool
                or (conn is not None
                    and other.name not in self._staged
                    and conn.channel_route(self._channel(other)) == ROUTE_LOADED)):
                holders.add(other.name)
        return sorted(holders)

    def _holder_command(self, name: str) -> str:
        """
        The command that frees a head from the lane holding it.

        :param name: the holding lane
        :return str: the command to run
        """
        lane = self.lanes.get(name)
        if (lane is None
            or lane.tool_loaded
            or lane.extruder_obj.lane_loaded == name):
            return f"TOOL_UNLOAD LANE={name}"
        if name in self._in_tool:
            return f"SET_LANE_LOADED LANE={name} then TOOL_UNLOAD LANE={name}"
        return f"AFC_BMCU_CLEAR_LANE UNIT={self.name} LANE={name}"

    def _tool_holders(self, lane: AFCLane) -> List[str]:
        """
        The other lanes whose filament the gears of the lane's extruder hold, or may: the
        lane the extruder reports loaded, this unit's lanes on it that are in the toolhead
        or recorded in the nozzle, and another lane AFC is loading. A pull on a lane does
        not clear the head sensor of those, so they are never probed.

        :param lane: the lane about to load
        :return list: the other lanes' names, sorted
        """
        holders = set()
        loaded = lane.extruder_obj.lane_loaded
        if (loaded is not None
            and loaded != lane.name):
            holders.add(loaded)
        loading = self.afc.current_loading
        if (loading is not None
            and loading != lane.name):
            holders.add(loading)
        for other in self.lanes.values():
            if (other is not lane
                and other.extruder_obj is lane.extruder_obj
                and (other.tool_loaded
                     or other.name in self._in_tool)):
                holders.add(other.name)
        return sorted(holders)

    def _head_probe_lanes(self, conn: BMCUConnection, cur_lane: AFCLane) -> List[AFCLane]:
        """
        The lanes pulled on to find whose strand the head sensor reads: the lane about to
        load first, then this unit's other lanes of the same extruder in channel order. Only
        channels with filament and a calibrated buffer.

        :param conn: the link
        :param cur_lane: the lane about to load
        :return list: the lanes to probe, in order
        """
        others = sorted((lane for lane in self.lanes.values()
                         if (lane is not cur_lane
                             and lane.extruder_obj is cur_lane.extruder_obj)),
                        key=lambda lane: self._slot_map.get(lane.name, -1))
        lanes: List[AFCLane] = []
        for lane in [cur_lane] + others:
            channel = self._slot_map.get(lane.name)
            if (channel is None
                or not conn.channel_present(channel)
                or not conn.channel_calibrated(channel)):
                continue
            lanes.append(lane)
        return lanes

    def _probe_head_strand(self, conn: BMCUConnection, lane: AFCLane,
                           reads_head: Callable[[], bool]) -> bool:
        """
        Pull a lane back head_probe_distance at most, stopping as soon as the head sensor
        reads clear: that lane's strand was the one at the sensor. When the sensor still
        reads, the lane is fed back what it moved (the firmware's least feed or more) and
        its route committed as it was, so it rests where it started.

        :param conn: the link
        :param lane: the lane to pull on
        :param reads_head: the head sensor read
        :return bool: True when the pull cleared the head sensor
        """
        channel = self._channel(lane)
        route = conn.channel_route(channel)
        start_m = conn.channel_meters(channel)
        try:
            self._retract_distance(conn, channel, self.head_probe_distance, from_rest=True,
                                   stop_when=lambda: not reads_head())
        except BMCUError as e:
            self.logger.info(f"BMCU {self.name}: {lane.name} head probe pull ended: {e}")
        try:
            conn.refresh()
        except BMCUError as e:
            self.logger.debug(f"BMCU {self.name}: status refresh after the head probe of "
                              f"{lane.name} failed: {e}")
        moved = abs(conn.channel_meters(channel) - start_m) * 1000.0
        if not reads_head():
            self.logger.info(f"BMCU {self.name}: head probe: the head sensor cleared after "
                             f"{lane.name} was pulled back {moved:.1f}mm")
            return True
        self.logger.info(f"BMCU {self.name}: head probe: the head sensor still reads after "
                         f"{lane.name} was pulled back {moved:.1f}mm, feeding it back")
        if moved >= FEED_MIN_MM:
            try:
                self._feed_distance(conn, channel, moved)
            except BMCUError as e:
                self.logger.warning(f"BMCU {self.name}: {lane.name} not fed back after its "
                                    f"head probe: {e}")
        # The pull and the feed back left the route UNCERTAIN: committed as it was.
        if route == ROUTE_LOADED:
            self._mark_strand_loaded(lane)
        else:
            self._mark_strand_unloaded(lane)
        return False

    def _find_head_strand(self, conn: BMCUConnection, cur_lane: AFCLane) -> Optional[AFCLane]:
        """
        Find the lane whose strand the head sensor reads by pulling on each in turn
        (_head_probe_lanes, _probe_head_strand), the lane about to load first.

        :param conn: the link
        :param cur_lane: the lane about to load
        :return Optional[AFCLane]: the lane whose pull cleared the sensor, None when none did
        """
        def reads_head() -> bool:
            """
            Read the head sensor.

            :return bool: True while it reads filament
            """
            return bool(cur_lane.get_toolhead_pre_sensor_state())

        for lane in self._head_probe_lanes(conn, cur_lane):
            if self._probe_head_strand(conn, lane, reads_head):
                return lane
        return None

    def _clear_head_sensor(self, conn: BMCUConnection, cur_lane: AFCLane,
                           cur_extruder: AFCExtruder, *, gcmd: AFCGcmd) -> bool:
        """
        The head sensor reads filament before a load and no record says whose it is. Unless
        the extruder's gears may hold it (_tool_holders), each lane
        of the head is pulled on to find it (_find_head_strand). The lane about to load is
        recorded unretracted and its load feeds it to the head again; another lane is
        retracted to the merger (_retract_lane) and the load goes on. Filament that no lane
        moves is refused.

        :param conn: the link
        :param cur_lane: lane about to load
        :param cur_extruder: its extruder
        :param gcmd: command context AFC runs scripts and reports errors through
        :return bool: True when the load can go on with the BMCU feed; False on a refusal
            (reported through handle_lane_failure)
        """
        afc = self.afc
        name = cur_lane.name
        detects = f"The head sensor of {cur_extruder.name} detects filament before {name} loads"
        holders = self._tool_holders(cur_lane)
        if holders:
            routes = "; ".join(f"{holder}: {self._holder_command(holder)}"
                               for holder in holders)
            message = (f"{detects}, and {', '.join(holders)} holds that head. {routes}. Then "
                       f"load {name} again.")
        else:
            found = self._find_head_strand(conn, cur_lane)
            if found is cur_lane:
                self._console(f"{name} was already at the head sensor of {cur_extruder.name}; "
                              "feeding it to the head again")
                self._set_strand(cur_lane, "unretracted")
                cur_lane.loaded_to_hub = True
                self._mark_strand_loaded(cur_lane)
                return True
            if found is None:
                message = (f"{detects}, and it still does after each lane of {self.name} on "
                           f"that head was pulled back {self.head_probe_distance:.0f}mm and "
                           "fed back: no lane of this unit holds it. Take the filament out "
                           f"of the head by hand, then load {name} again.")
            else:
                self._console(f"{found.name}, not {name}, was at the head sensor of "
                              f"{cur_extruder.name}; retracting {found.name} to the merger")
                # The tip is just behind the head sensor: the whole distance to the merger.
                self._unload_past_head_mm.pop(self._channel(found), None)
                failure = self._retract_lane(conn, found)
                if failure is None:
                    # The routes as the retract left them, for the exclusive-route check.
                    try:
                        conn.refresh()
                    except BMCUError as e:
                        self.logger.debug(f"BMCU {self.name}: status refresh after the "
                                          f"retract failed: {e}")
                    return True
                message = failure
        if afc.function.in_print():
            message += "\nOnce cleared, click resume to continue printing"
        afc.error.handle_lane_failure(cur_lane, message, pause=afc.function.in_print(), gcmd=gcmd)
        return False

    def _strand_state(self, conn: BMCUConnection, cur_lane: AFCLane,
                      cur_extruder: AFCExtruder) -> Optional[str]:
        """
        Whose filament reads at the head sensor before a load, and how far it got. It is the
        lane's own when the lane is recorded at the head, unretracted or in the nozzle, or
        the extruder reports it loaded. AFC loading the lane, or its BMCU route reading
        LOADED or UNCERTAIN, is no evidence: every load sets the first and every feed leaves
        the second, so another lane's strand at the sensor was taken for this lane's. Those
        are settled by pulling on the lanes (_clear_head_sensor). It is not the lane's to
        carry on when
        another lane holds the head (see _head_holders) or
        AFC is loading another lane.

        :param conn: the link
        :param cur_lane: lane about to load
        :param cur_extruder: its extruder
        :return Optional[str]: "in_tool" when the filament is in the nozzle (recorded so
            after the coil confirmed it, or the extruder reporting the lane loaded),
            "at_head" when the tip is at the head sensor (recorded at the head or
            unretracted), None when the filament is not known to be the lane's or is
            another lane's
        """
        name = cur_lane.name
        loading = self.afc.current_loading
        if (self._head_holders(cur_lane, conn)
            or (loading is not None
                and loading != name)):
            return None
        if name in self._in_tool:
            return "in_tool"
        # Before the route: an at-head or unretracted strand also reads LOADED, with its
        # motion idle, and has not been pushed to the nozzle.
        if (name in self._at_head
            or name in self._unretracted):
            return "at_head"
        if cur_extruder.lane_loaded == name:
            return "in_tool"
        return None

    def _carry_forward(self, conn: BMCUConnection, cur_lane: AFCLane,
                       cur_extruder: AFCExtruder, channel: int, where: str,
                       load_to_gears: bool = False, *, gcmd: AFCGcmd) -> bool:
        """
        Carry a load on from the lane's own strand at the head sensor, without the BMCU
        feed. From the nozzle there is no push and no coil check either (a new baseline would
        be read with the nozzle already filled): the BMCU is committed and AFC purges. From
        the head sensor the load runs its head steps as normal.

        :param conn: the link
        :param cur_lane: lane being loaded
        :param cur_extruder: its extruder
        :param channel: 0-based channel
        :param where: "in_tool" or "at_head" (see _strand_state)
        :param load_to_gears: stop once the BMCU follows the extruder, without the tool_stn move
        :param gcmd: command context AFC runs scripts and reports errors through
        :return bool: True once the filament is in the toolhead; False on any failure
            (reported through handle_lane_failure)
        """
        afc = self.afc
        if self._is_u1_head(cur_extruder):
            refusal = self._u1_prepare_head(cur_lane, cur_extruder, gcmd=gcmd)
            if refusal is not None:
                afc.error.handle_lane_failure(cur_lane, refusal,
                                              pause=afc.function.in_print(), gcmd=gcmd)
                return False
        if where == "at_head":
            self._console(f"{cur_lane.name} is already at the head sensor of "
                          f"{cur_extruder.name}; carrying on from the head")
            cur_lane.loaded_to_hub = True
            return self._load_from_head(conn, cur_lane, cur_extruder, channel,
                                        load_to_gears=load_to_gears, gcmd=gcmd)
        try:
            conn.mark_loaded(channel)
            conn.set_motion(channel, MOTION_ON_USE)
            conn.refresh()
        except BMCUError as e:
            afc.error.handle_lane_failure(cur_lane, f"BMCU could not start following the "
                                          f"extruder for {cur_lane.name}: {e}",
                                          pause=afc.function.in_print(), gcmd=gcmd)
            return False
        cur_lane.loaded_to_hub = True
        self._set_hub_state(cur_lane)
        self._console(f"{cur_lane.name} is already in the nozzle of {cur_extruder.name} (its "
                      "last load pushed it there); carrying on to the purge")
        self._log_delta("BMCU load: carried on from the nozzle")
        return True

    def _strand_of(self, lane: AFCLane) -> Optional[str]:
        """
        Which record holds a lane: its tip staged behind the merger, left past the merger,
        at the head sensor, or in the nozzle.

        :param lane: the lane
        :return Optional[str]: "staged", "unretracted", "at_head", "in_tool" or None for no
            record
        """
        for key, records in self._records.items():
            if lane.name in records:
                return key
        return None

    def _set_strand(self, lane: AFCLane, where: Optional[str]) -> None:
        """
        Record where a lane's tip is when it is not tool loaded: exactly one of the four
        records, or none. Saved only on a change.

        :param lane: the lane
        :param where: "staged" (at the merger), "unretracted" (Unloaded: out of the head,
            in the shared path), "at_head" (at the head sensor), "in_tool" (in the nozzle) or
            None for none (at the unit)
        """
        if self._strand_of(lane) == where:
            return
        for key, records in self._records.items():
            if key == where:
                records.add(lane.name)
            else:
                records.discard(lane.name)
        self._save_state()

    def _set_unretracted(self, lane: AFCLane, unretracted: bool) -> None:
        """
        Record whether a lane is unloaded but not retracted: its tip sits past the merger
        in the path the lanes share. Clearing it forgets only that record.

        :param lane: the lane
        :param unretracted: True when its tip was left past the merger
        """
        if unretracted:
            self._set_strand(lane, "unretracted")
        elif lane.name in self._unretracted:
            self._set_strand(lane, None)

    def _clear_records(self, lane: AFCLane) -> None:
        """
        Forget every record of a lane, saving once and only when one was set.

        :param lane: the lane
        """
        self._set_strand(lane, None)

    def _migrate_staged_record(self, lane: AFCLane, present: bool) -> None:
        """
        Once per lane at the first PREP when the state file is missing or has no staged
        list, so AFC's loaded_to_hub, just restored from its var
        file, is the last word on which lanes were staged behind the merger. Status frames
        leave it alone until then, because they overwrite it with the channel's presence. The
        file is rewritten when every lane has been read, so a later start never takes
        loaded_to_hub for a staged state again.

        :param lane: the lane being prepped
        :param present: whether its channel reads filament (False without a link: the lane
            then counts as not staged)
        """
        if lane.name not in self._migrate_staged:
            return
        self._migrate_staged.discard(lane.name)
        if (present
            and lane.loaded_to_hub
            and not lane.tool_loaded
            and self._strand_of(lane) is None):
            self._set_strand(lane, "staged")
            self.logger.info(f"BMCU {self.name}: {lane.name} recorded as staged at the merger")
        if not self._migrate_staged:
            self._save_state()

    def _load_state(self) -> None:
        """
        Restore the lane records, once, at connect. From this unit's entry in the units'
        state file (<VarFile>.bmcu): the unretracted lanes, and the lanes recorded staged, at
        the head or in the nozzle, each of those lists optional, and merger_measures (per lane
        the route_mm and merger_mm of its last dist_hub measure), optional too. Names that are
        not lanes of this unit are dropped. A lane listed twice keeps the record nearest the nozzle
        (in_tool, at_head, unretracted, staged). A missing file means no records; one that
        cannot be read, or an entry in the wrong shape, is logged as a warning and read as
        none. Never raises.
        """
        self._migrate_staged = set(self.lanes)
        path = self._unstaged_file()
        entry: Any = None
        if (path is not None
            and os.path.exists(path)):
            try:
                with open(path, "r") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    raise ValueError("not a json object")
                entry = data.get(self.name)
            except (OSError, ValueError) as e:
                self.logger.warning(f"BMCU {self.name}: could not read {path}, starting with no "
                                    f"lane records: {e}")
                return
        if entry is None:
            return
        loaded = entry
        try:
            self._check_state_entry(loaded)
        except ValueError as e:
            self.logger.warning(f"BMCU {self.name}: state file {path} not used: {e}")
            return
        measures = loaded.get("merger_measures", {})
        if "staged" in loaded:
            self._migrate_staged.clear()
        unknown = sorted({name for key in self._records
                          for name in loaded.get(key, []) if name not in self.lanes}
                         | {name for name in measures if name not in self.lanes})
        if unknown:
            self.logger.warning(f"BMCU {self.name}: state file names lanes not on this unit, "
                                f"ignored: {', '.join(unknown)}")
        taken: set[str] = set()
        doubled: set[str] = set()
        for key, label in (("in_tool", "in-tool"), ("at_head", "at-head"),
                           ("unretracted", "unretracted"), ("staged", "staged")):
            records = self._records[key]
            names = {name for name in loaded.get(key, []) if name in self.lanes}
            doubled |= names & taken
            known = sorted(names - taken)
            taken |= names
            if known:
                records.update(known)
                self.logger.info(f"BMCU {self.name}: restored {label} lanes: "
                                 f"{', '.join(known)}")
        if doubled:
            self.logger.warning(f"BMCU {self.name}: state file records lanes more than once, "
                                f"kept the record nearest the nozzle: "
                                f"{', '.join(sorted(doubled))}")
        kept = [name for name in self.lanes if name in measures]
        if kept:
            self._merger_measures = {name: {"route_mm": float(measures[name]["route_mm"]),
                                            "merger_mm": float(measures[name]["merger_mm"])}
                                     for name in kept}
            self.logger.info(f"BMCU {self.name}: restored merger measures: {', '.join(kept)}")
        # What the file holds, not what was kept of it: an entry read without its staged
        # list, or with names dropped, is written again by the next save.
        self._unstaged_saved = dict(loaded)
        self._unstaged_queued = self._unstaged_saved

    def _check_state_entry(self, loaded: Any) -> None:
        """
        Check the shape of a unit's lane records.

        :param loaded: the entry
        :raises ValueError: when it is not a version 1 lane record entry
        """
        if (not isinstance(loaded, dict)
            or loaded.get("version") != STATE_VERSION
            or not isinstance(loaded.get("unretracted"), list)):
            raise ValueError("not a version 1 lane record file")
        for key in self._records:
            if (not isinstance(loaded.get(key, []), list)
                or not all(isinstance(name, str) for name in loaded.get(key, []))):
                raise ValueError("not a version 1 lane record file")
        measures = loaded.get("merger_measures", {})
        if (not isinstance(measures, dict)
            or not all(self._valid_measure(measure) for measure in measures.values())):
            raise ValueError("not a version 1 lane record file")

    @staticmethod
    def _valid_measure(measure: Any) -> bool:
        """
        Whether a merger_measures entry of the state file has the right shape.

        :param measure: the entry's value
        :return bool: True for a dict with finite numbers (not booleans) as route_mm and
            merger_mm
        """
        if not isinstance(measure, dict):
            return False
        return all(afcBMCU._valid_number(measure.get(key)) for key in ("route_mm", "merger_mm"))

    @staticmethod
    def _valid_number(value: Any) -> bool:
        """
        Whether a state file value is a usable distance.

        :param value: the value
        :return bool: True for a finite number that is not a boolean
        """
        return (not isinstance(value, bool)
                and isinstance(value, (int, float))
                and math.isfinite(value))

    def _state_entry(self) -> Dict[str, Any]:
        """
        This unit's entry in the units' state file: the four records, and the merger
        measures when there are any.

        :return dict: the entry
        """
        content: Dict[str, Any] = {"version": STATE_VERSION,
                                   "unretracted": sorted(self._unretracted),
                                   "at_head": sorted(self._at_head),
                                   "in_tool": sorted(self._in_tool),
                                   "staged": sorted(self._staged)}
        if self._merger_measures:
            content["merger_measures"] = {name: dict(values) for name, values
                                          in sorted(self._merger_measures.items())}
        return content

    def _save_state(self) -> None:
        """
        Save the lane records through the units' file writer (_save_unstaged): queued for its
        thread, written once AFC's prep is done. Never raises.
        """
        self._save_unstaged()

    def _unstaged_file(self) -> Optional[str]:
        """
        Path of the units' state file beside AFC's variables file (<VarFile>.bmcu).

        :return Optional[str]: the path, None when AFC has no variables file
        """
        var_file = getattr(self.afc, "VarFile", None)
        if not var_file:
            return None
        return f"{var_file}{UNSTAGED_FILE_SUFFIX}"

    def _save_unstaged(self) -> None:
        """
        Queue this unit's lane records (_state_entry) for the units' file when they differ
        from what was last queued for it. As AFC.save_vars (AFC.py) nothing is written
        before AFC's prep is done, so a start-up cannot replace the file before it was read;
        the save is tried again later.
        """
        names = self._state_entry()
        path = self._unstaged_file()
        if (names == self._unstaged_queued
            or path is None):
            return
        if not getattr(self.afc, "prep_done", False):
            if self._unstaged_retries == 0:
                self._unstaged_retries = UNSTAGED_SAVE_RETRIES
                reactor = self.afc.reactor
                reactor.register_callback(self._save_unstaged_retry,
                                          reactor.monotonic() + UNSTAGED_SAVE_RETRY_S)
            return
        self._unstaged_queued = names
        if self._unstaged_thread is None:
            # A queue and a writer thread, as AFC keeps for its own variables file
            # (AFC.py), so a slow disk does not block the reactor.
            self._unstaged_thread = threading.Thread(target=self._unstaged_worker, daemon=True,
                                                     name=f"afc_bmcu_{self.name}")
            self._unstaged_thread.start()
        self._unstaged_queue.put_nowait((path, names))

    def _save_unstaged_retry(self, eventtime: float) -> None:
        """
        Reactor callback: save the unstaged lanes once AFC's prep is done, else look again
        while retries are left.

        :param eventtime: reactor event time (unused)
        """
        self._unstaged_retries -= 1
        if getattr(self.afc, "prep_done", False):
            self._unstaged_retries = 0
            self._save_unstaged()
            return
        if self._unstaged_retries > 0:
            reactor = self.afc.reactor
            reactor.register_callback(self._save_unstaged_retry,
                                      reactor.monotonic() + UNSTAGED_SAVE_RETRY_S)

    def _unstaged_worker(self) -> None:
        """
        Writer thread loop: write the queued lists in order until the sentinel arrives
        (AFC.py, _var_write_worker).
        """
        while True:
            item = self._unstaged_queue.get()
            if item is self._unstaged_sentinel:
                return
            path, names = item
            self._write_unstaged(path, names)

    def _write_unstaged(self, path: str, names: Dict[str, Any]) -> None:
        """
        Write this unit's lane records into the file, keeping the other units' entries.
        Runs on the writer thread. The file is written to a temporary one first and then
        replaced, so it is never left half written (AFC.py,
        _write_vars_snapshot).

        :param path: the file
        :param names: the unit's entry (_state_entry)
        """
        try:
            with _UNSTAGED_FILE_LOCK:
                data: Dict[str, Any] = {}
                if os.path.exists(path):
                    with contextlib.suppress(OSError, ValueError):
                        with open(path, "r") as f:
                            existing = json.load(f)
                        if isinstance(existing, dict):
                            data = existing
                data[self.name] = names
                temp_path = f"{path}.tmp"
                with open(temp_path, "w") as f:
                    f.write(json.dumps(data, indent=4))
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(temp_path, path)
        except Exception as e:
            err = f"Error:{e}\n{traceback.format_exc()}"
            # Back onto the reactor thread before logging, as AFC does (AFC.py).
            self.afc.reactor.register_async_callback(
                lambda et, err=err, names=names: self._unstaged_write_failed(err, names))
            return
        self.afc.reactor.register_async_callback(
            lambda et, names=names: self._unstaged_written(names))

    def _unstaged_written(self, names: Dict[str, Any]) -> None:
        """
        On the reactor thread: the file now holds this entry for the unit.

        :param names: the entry written
        """
        self._unstaged_saved = names

    def _unstaged_write_failed(self, err: str, names: Dict[str, Any]) -> None:
        """
        On the reactor thread: a write failed. It is logged, and the file is taken to hold
        what it held before, so the next save writes again. Nothing retries on a timer, as
        for AFC's own variables file, which its next save_vars rewrites (AFC.py).

        :param err: formatted error and traceback
        :param names: the entry that was not written
        """
        self._log_unstaged_error(err)
        if self._unstaged_queued == names:
            self._unstaged_queued = self._unstaged_saved

    def _log_unstaged_error(self, err: str) -> None:
        """
        Log a failed write of the units' state file, on the reactor thread.

        :param err: formatted error and traceback
        """
        self.logger.error(f"BMCU {self.name}: could not save the lane records: {err}")

    def _join_unstaged_thread(self) -> None:
        """
        End the writer thread after it has written what is queued, as AFC.join_threads
        does on klippy:disconnect (AFC.py).
        """
        thread = self._unstaged_thread
        if thread is None:
            return
        self._unstaged_queue.put_nowait(self._unstaged_sentinel)
        thread.join()
        self._unstaged_thread = None


    def _lanes_in_the_way(self, cur_lane: AFCLane) -> List[AFCLane]:
        """
        Lanes of this unit that are unloaded but not retracted or recorded at the head, with
        their strand past the merger in the path they share with cur_lane. A lane staged at
        the merger is not in the way.

        :param cur_lane: lane about to load
        :return list: the lanes on the same hub and extruder with a tip in the shared path
        """
        return [lane for lane in self.lanes.values()
                if (lane is not cur_lane
                    and lane.hub_obj is cur_lane.hub_obj
                    and lane.extruder_obj is cur_lane.extruder_obj
                    and (lane.name in self._unretracted
                         or lane.name in self._at_head))]

    def _clear_shared_path(self, conn: BMCUConnection, cur_lane: AFCLane, *,
                           gcmd: AFCGcmd) -> bool:
        """
        Before a load, deal with another lane's tip in the shared path. With
        rewind_on_unload on or lane_change_retract set to unit the BMCU retracts it first.
        Otherwise a prompt offers the retract and the load fails without any motion.

        :param conn: the link
        :param cur_lane: lane about to load
        :param gcmd: command context AFC runs scripts and reports errors through
        :return bool: True when the path is free; False when the load must stop (reported
            through handle_lane_failure or AFC_error)
        """
        afc = self.afc
        in_the_way = self._lanes_in_the_way(cur_lane)
        if not in_the_way:
            return True
        if (self.rewind_on_unload
            or self.lane_change_retract == "unit"):
            for lane in in_the_way:
                message = self._retract_lane(conn, lane)
                if message is not None:
                    afc.error.handle_lane_failure(cur_lane, message,
                                                  pause=afc.function.in_print(), gcmd=gcmd)
                    return False
            # The routes as the retracts left them, for the exclusive-route check after this.
            try:
                conn.refresh()
            except BMCUError as e:
                self.logger.debug(f"BMCU {self.name}: status refresh after the retract failed: "
                                  f"{e}")
            return True
        self._prompt_lane_change(cur_lane, in_the_way)
        names = ", ".join(lane.name for lane in in_the_way)
        message = (f"BMCU {self.name}: tip past the merger of {names}, retract before "
                   f"loading {cur_lane.name} (see the prompt)")
        if afc.function.in_print():
            afc.error.handle_lane_failure(cur_lane, message, pause=True, gcmd=gcmd)
        else:
            afc.error.AFC_error(message, pause=False, gcmd=gcmd)
        return False

    def _prompt_lane_change(self, cur_lane: AFCLane, blockers: List[AFCLane]) -> None:
        """
        Show the prompt that clears the lanes out of the way of cur_lane's load. Its buttons
        run AFC_BMCU_CLEAR_LANE with every lane in the way, comma separated.

        :param cur_lane: lane about to load
        :param blockers: lanes whose tip is past the merger
        """
        names = ",".join(lane.name for lane in blockers)
        shown = ", ".join(lane.name for lane in blockers)
        command = f"AFC_BMCU_CLEAR_LANE UNIT={self.name} LANE={names} LOAD={cur_lane.name}"
        text = (f"Tip past the merger: {shown}.\n{cur_lane.name} cannot load until "
                f"they are retracted.")
        buttons = [
            (f"Retract {shown} with the BMCU", command, "primary"),
            ("Always retract with the BMCU", f"{command} ALWAYS=1", "secondary"),
            (f"I pulled {shown} back by hand", f"{command} MANUAL=1", "secondary"),
        ]
        prompt = AFCprompt(None, self.logger)
        prompt.create_custom_p(f"{self.name} lane change", text, buttons, True)

    def _record_park(self, lane: AFCLane, staged: bool) -> None:
        """
        Record where a lane's tip came to rest after the BMCU pulled it back to its channel
        switch: at the unit (no record), or fed on to the merger (staged). The lane is in the
        unit either way (loaded_to_hub, AFC's load state), and the BMCU's route is EMPTY
        (BMCU-Klipper's PARKED; the park feed began a change to commit).

        :param lane: the lane
        :param staged: True when the tip was fed on to the merger
        """
        lane.loaded_to_hub = True
        self._set_strand(lane, "staged" if staged else None)
        self._mark_strand_unloaded(lane)

    def _mark_strand_unloaded(self, lane: AFCLane) -> None:
        """
        Commit a lane's channel EMPTY (mark_unloaded): its strand was pulled back by hand
        behind the merger (BMCU-Klipper's PARKED), so the route is clear. Best effort: a
        missing link or a refusal is a warning.

        :param lane: the lane
        """
        conn = self._connected()
        if conn is None:
            self.logger.warning(f"BMCU {self.name}: not connected, {lane.name} not committed "
                                "as clear on the BMCU")
            return
        try:
            conn.mark_unloaded(self._channel(lane))
        except BMCUError as e:
            self.logger.warning(f"BMCU {self.name}: could not commit {lane.name} as clear on "
                                f"the BMCU: {e}")

    def _mark_strand_loaded(self, lane: AFCLane) -> None:
        """
        Commit a lane's channel LOADED with its motion idle (mark_loaded): the strand fills
        the shared tube, so the route is occupied, but the channel does not follow the
        extruder. EMPTY would let the firmware autoload, preload, calibrate or pull as if the
        route were clear. Best effort: a missing link or a refusal is a warning.

        :param lane: the lane
        """
        conn = self._connected()
        if conn is None:
            self.logger.warning(f"BMCU {self.name}: not connected, {lane.name} not committed "
                                "as occupied on the BMCU")
            return
        try:
            conn.mark_loaded(self._channel(lane))
        except BMCUError as e:
            self.logger.warning(f"BMCU {self.name}: could not commit {lane.name} as occupied "
                                f"on the BMCU: {e}")

    def _merger_retract_mm(self, lane: AFCLane) -> float:
        """
        How far a tip resting at the head is pulled back to rest behind the merger: the
        hub's afc_bowden_length, the distance from the merger to the head, plus its
        hub_clear_move_dis, so the tip stops clear of the shared path. The hub's
        afc_unload_bowden_length is not used: it is the length of a whole unload and may be
        a saved value from another layout. A lane without a hub, or a hub without a bowden
        length, uses unload_retract. Capped at the firmware's longest pull-back.

        :param lane: the lane
        :return float: the pull-back length in mm
        """
        hub = lane.hub_obj
        bowden = float(getattr(hub, "afc_bowden_length", 0.0)) if hub is not None else 0.0
        if bowden <= 0.0:
            return min(self.unload_retract, PULL_MAX_MM)
        clear = float(getattr(hub, "hub_clear_move_dis", 0.0))
        return min(bowden + max(clear, 0.0), PULL_MAX_MM)

    def _pull_to_merger(self, conn: BMCUConnection, lane: AFCLane) -> Tuple[Dict[str, Any], bool]:
        """
        Wait for the buffer, then pull a lane's tip back from the head to behind the merger
        (_merger_retract_mm). The caller commits the route. Nothing is fed afterwards: the tip
        rests where a staging feed would have left it. The firmware ends a pull-back early
        when the channel switch reads empty, so a pull measurably short of the length means
        the strand was shorter than that and the tip is back at the switch.

        :param conn: the link
        :param lane: lane to pull back
        :return tuple: (_pull_back's result, True when the pull ran its whole length, so the
            tip rests behind the merger; False when it ended short, at the switch)
        :raises BMCUError: on a buffer at a stop, a jam, a timeout or a refusal
        """
        channel = self._channel(lane)
        distance = self._merger_retract_mm(lane)
        past_head = self._unload_past_head_mm.get(channel, 0.0)
        if past_head > 0.0:
            self.logger.info(f"BMCU {self.name}: the unload left {lane.name} {past_head:.0f}mm "
                             f"behind the head, {max(distance - past_head, 0.0):.0f}mm of the "
                             f"{distance:.0f}mm to the merger are left")
            distance -= past_head
        if distance < PULL_MIN_MM:
            # Already behind the merger: nothing to pull.
            self._unload_past_head_mm.pop(channel, None)
            return {"buffer_pct": conn.channel_buffer_pct(channel), "encoder_mm": 0.0}, True
        self._wait_unload_buffer_ready(conn, channel)
        pulled = self._retract_distance(conn, channel, distance, from_rest=True)
        self._unload_past_head_mm.pop(channel, None)
        return pulled, pulled["encoder_mm"] >= distance - PULL_CONFIRM_MARGIN_MM

    def _retract_from_head(self, conn: BMCUConnection, lane: AFCLane,
                           channel: int) -> Optional[str]:
        """
        Pull a lane's tip unload_head_retract back from the head it has just left, so an
        unload without a rewind does not leave it at the head's entry. The tip still rests
        past the merger. Nothing is pulled when unload_head_retract is 0.

        :param conn: the link
        :param lane: lane being unloaded
        :param channel: 0-based channel
        :return Optional[str]: why the pull-back failed, None once done or not wanted
        """
        if self.unload_head_retract <= 0.0:
            return None
        try:
            self._wait_unload_buffer_ready(conn, channel)
            pulled = self._retract_distance(conn, channel, self.unload_head_retract,
                                            from_rest=True)
        except BMCUError as e:
            return f"BMCU pull-back of {lane.name} from the head failed: {e}"
        self._log_delta(f"BMCU unload: pulled {lane.name} back {pulled['encoder_mm']:.0f}mm "
                        "from the head")
        return None

    def _end_unload_follow(self, conn: BMCUConnection, channel: int) -> None:
        """
        Bring a channel left in BEFORE_PULL_BACK to rest. In that state the firmware holds
        the buffer at before_pullback_target_pct by pulling (Motion_control.cpp:1660-1680)
        until the channel has moved its whole pull-back length (2813-2819). Once the gears
        have let go of the strand nothing holds it, and the BMCU keeps pulling the tip back
        through the tube.

        :param conn: the link
        :param channel: 0-based channel
        :raises BMCUError: when the channel does not come to rest
        """
        conn.refresh()
        if conn.channel_motion(channel) == MOTION_BEFORE_PULL_BACK:
            conn.stop_channel(channel)

    def _note_unload_travel(self, conn: BMCUConnection, cur_extruder: AFCExtruder,
                            channel: int, start_m: float) -> None:
        """
        Record how far an unload left the tip behind the head: what the channel's encoder
        moved since the unload began, less the extruder's tool_stn (nozzle to sensor), the
        travel that only brings the tip out of the head. _pull_to_merger takes it off the
        retract to the merger, which is measured from the head. The channel is brought to
        rest first (_end_unload_follow).

        :param conn: the link
        :param cur_extruder: the extruder unloaded from
        :param channel: 0-based channel
        :param start_m: the channel's encoder reading when the unload began, in metres
        """
        try:
            self._end_unload_follow(conn, channel)
            conn.refresh()
        except BMCUError as e:
            self.logger.debug(f"BMCU {self.name}: unload travel of channel {channel + 1} not "
                              f"measured: {e}")
            return
        moved = abs(conn.channel_meters(channel) - start_m) * 1000.0
        past_head = moved - float(getattr(cur_extruder, "tool_stn", 0.0) or 0.0)
        if past_head > 0.0:
            self.logger.debug(f"BMCU {self.name}: channel {channel + 1} moved {moved:.0f}mm "
                              f"during the unload, tip {past_head:.0f}mm behind the head")
            self._unload_past_head_mm[channel] = past_head

    def _pull_lane_to_switch(self, conn: BMCUConnection, lane: AFCLane) -> Optional[str]:
        """
        Wait for the buffer, then pull a lane's tip back to its channel switch (see
        _pull_to_switch). A pull that did not reach the switch leaves the lane recorded
        unretracted, its route committed LOADED with the motion idle. A pull that did commits
        the route EMPTY. The records are left as they are.

        :param conn: the link
        :param lane: lane to pull back
        :return Optional[str]: why the tip is still in the tube, None once it is at the switch
        :raises BMCUError: on a buffer at a stop, a jam, a timeout or a refusal
        """
        channel = self._channel(lane)
        self._wait_unload_buffer_ready(conn, channel)
        pulled, at_switch = self._pull_to_switch(conn, channel)
        if not at_switch:
            self._set_strand(lane, "unretracted")
            self._mark_strand_loaded(lane)
            lane.loaded_to_hub = True
            return (f"BMCU {self.name}: pulled {lane.name} back "
                    f"{pulled['encoder_mm']:.0f}mm of {PULL_MAX_MM:.0f}mm; the tip is still "
                    "in the tube")
        self.logger.info(f"BMCU {self.name}: pulled {lane.name} back "
                         f"{pulled['encoder_mm']:.0f}mm to its switch")
        conn.mark_unloaded(channel)
        return None

    def _retract_lane(self, conn: BMCUConnection, lane: AFCLane,
                      stage: bool = True) -> Optional[str]:
        """
        Retract a lane's tip out of the shared path with the BMCU's motors. The tip rests
        just out of the head, so it is pulled back only as far as the merger
        (_pull_to_merger) and recorded staged there; nothing is fed afterwards. A pull that
        ended short of that length brought the tip to the channel switch: the lane is
        recorded at the unit. The route is committed EMPTY (it was LOADED with its motion
        idle while the strand filled the tube). Clears the unretracted and at-head records.

        An eject (stage False) pulls the tip all the way back to the channel switch instead
        (_pull_lane_to_switch), where the eject takes it out.

        :param conn: the link
        :param lane: lane to retract
        :param stage: False pulls back to the switch for an eject
        :return Optional[str]: why the retract failed (the lane stays unretracted), None once
            the tip is behind the merger
        """
        try:
            if stage:
                self.logger.info(f"BMCU {self.name}: retracting {lane.name} to the merger")
                pulled, staged = self._pull_to_merger(conn, lane)
                conn.mark_unloaded(self._channel(lane))
                where = "behind the merger" if staged else "to its switch"
                self.logger.info(f"BMCU {self.name}: pulled {lane.name} back "
                                 f"{pulled['encoder_mm']:.0f}mm, {where}")
            else:
                self.logger.info(f"BMCU {self.name}: retracting {lane.name} out of the shared "
                                 "path")
                failure = self._pull_lane_to_switch(conn, lane)
                if failure is not None:
                    return failure
                staged = False
        except (BMCUError, ValueError) as e:
            return f"BMCU {self.name}: could not retract {lane.name}: {e}"
        self._record_park(lane, staged)
        self.afc.save_vars()
        self.logger.info(f"BMCU {self.name}: {lane.name} is clear of the shared path")
        return None

    # Snapmaker U1 head
    def _u1_prepare_head(self, cur_lane: AFCLane, cur_extruder: AFCExtruder, *,
                         gcmd: AFCGcmd) -> Optional[str]:
        """
        Before BMCU motion on a U1 head: the head must be the active one and grabbed, and the
        head's own feeder channel must be off. AFC's get_current_extruder names the active
        extruder only while it is on the shuttle, which on a U1 is its park detector reading
        ACTIVATE (AFC_extruder.on_shuttle); AFC's TOOL_LOAD picks the head when it is not.

        :param cur_lane: the lane about to move
        :param cur_extruder: its U1 head
        :param gcmd: command context AFC runs scripts and reports errors through
        :return Optional[str]: why the motion cannot start, None when it can
        """
        active = self.afc.function.get_current_extruder()
        if active != cur_extruder.th_extruder_name:
            return (f"BMCU {self.name}: {cur_extruder.name} is not the selected U1 head for "
                    f"{cur_lane.name} (active: {active or 'none on the shuttle'})")
        return self._take_over_feeder(cur_lane, cur_extruder, gcmd=gcmd)

    def _feeder_target(self, cur_extruder: AFCExtruder) -> Tuple[str, int, int]:
        """
        The U1 feeder module and channel that feed a head, from the firmware's
        `_FILAMENT_FEED_VARIABLE` macro (as AFC_STANDALONE_LOAD_U1 reads it).

        :param cur_extruder: the U1 head
        :return tuple: (module, feeder channel, head index)
        :raises BMCUError: when the macro or the head's entry is missing
        """
        head = getattr(cur_extruder.toolhead_extruder, "extruder_index", None)
        if head is None:
            suffix = cur_extruder.th_extruder_name[len("extruder"):]
            head = int(suffix) if suffix.isdigit() else 0
        macro = self.printer.lookup_object("gcode_macro _FILAMENT_FEED_VARIABLE", None)
        variables = (macro.get_status(self.afc.reactor.monotonic())
                     if macro is not None else {})
        modules = variables.get("module_sequence")
        channels = variables.get("channel_sequence")
        try:
            return str(modules[head]), int(channels[head]), int(head)
        except (TypeError, IndexError, KeyError, ValueError):
            error_str = (f"BMCU {self.name}: no U1 feeder entry for head {head} in "
                         "_FILAMENT_FEED_VARIABLE")
            raise BMCUError(error_str)

    def _feeder_state(self, module: str, head: int) -> Optional[Dict[str, Any]]:
        """
        The U1 feeder's state for a head.

        :param module: feeder module, left or right
        :param head: head index
        :return Optional[dict]: the `filament_feed <module>` entry for the head, None when
            the feeder or the entry is missing
        """
        feeder = self.printer.lookup_object(f"filament_feed {module}", None)
        if feeder is None:
            return None
        state = feeder.get_status(self.afc.reactor.monotonic()).get(f"extruder{head}")
        return state if isinstance(state, dict) else None

    def _take_over_feeder(self, cur_lane: AFCLane, cur_extruder: AFCExtruder, *,
                          gcmd: AFCGcmd) -> Optional[str]:
        """
        Turn the U1 head's own feeder channel off before BMCU motion, as BMCU-Klipper v1.1.1
        does for a head that a BMCU channel feeds: saved once per start, then kept off.
        Refused while stock filament occupies the head's path and no BMCU lane holds it.

        :param cur_lane: the lane about to move
        :param cur_extruder: its U1 head
        :param gcmd: command context AFC runs scripts and reports errors through
        :return Optional[str]: why the takeover failed, None once the feeder is off
        """
        try:
            module, feed_channel, head = self._feeder_target(cur_extruder)
        except BMCUError as e:
            return str(e)
        state = self._feeder_state(module, head)
        if state is None:
            return (f"BMCU {self.name}: U1 feeder status for head {head} "
                    f"(filament_feed {module}) is unavailable")
        save = cur_extruder.name not in self._feeder_saved
        if (not save
            and bool(state.get("disable_auto", False))):
            return None
        channel_state = str(state.get("channel_state", "") or "").strip().lower()
        input_released = (state.get("filament_detected") is False
                          and channel_state in U1_FEEDER_RELEASED_STATES)
        occupied = any(lane.tool_loaded
                       for lane in self.lanes.values()
                       if lane.extruder_obj is cur_extruder)
        if (channel_state not in U1_FEEDER_SAFE_STATES
            and not input_released
            and not occupied):
            return (f"BMCU {self.name}: the U1 feeder path of head {head} is occupied "
                    f"({channel_state}), manually retract the stock filament before "
                    f"{cur_lane.name} loads")
        self.afc.run_script(f"FEED_AUTO MODULE={module} CHANNEL={feed_channel} "
                            f"AUTO=0 SAVE={1 if save else 0}", gcmd=gcmd)
        state = self._feeder_state(module, head)
        if (state is None
            or not bool(state.get("disable_auto", False))):
            return f"BMCU {self.name}: the U1 feeder of head {head} did not turn its AUTO off"
        if save:
            self._feeder_saved.add(cur_extruder.name)
            self.logger.info(f"BMCU {self.name}: U1 feeder {module} channel {feed_channel} "
                             f"AUTO off for {cur_extruder.name}")
        return None

    def _coil_signal(self, cur_extruder: AFCExtruder) -> Optional[float]:
        """
        The U1 head's inductance coil reading (its binding probe), BMCU-Klipper's proof that
        filament reached the nozzle.

        :param cur_extruder: the U1 head
        :return Optional[float]: the coil frequency, None when it cannot be read
        """
        probe = getattr(cur_extruder.toolhead_extruder, "binding_probe", None)
        sensor = getattr(probe, "sensor", None)
        if (sensor is None
            or not hasattr(sensor, "get_coil_freq")):
            return None
        try:
            value = float(sensor.get_coil_freq())
        except Exception as e:
            self.logger.debug(f"BMCU {self.name}: U1 coil read failed: {e}")
            return None
        return value if math.isfinite(value) else None

    @staticmethod
    def _coil_text(value: Optional[float]) -> str:
        """
        A coil reading for the check's log line.

        :param value: the reading, None when it could not be read
        :return str: the value to one decimal, or `unavailable`
        """
        return "unavailable" if value is None else f"{value:.1f}"

    def _is_soft(self, material: Optional[str]) -> bool:
        """
        Whether a material is soft, as BMCU-Klipper's U1 load treats it (TPU*, TPE, FLEX).

        :param material: the lane's material
        :return bool: True for a soft material
        """
        name = str(material or "").upper()
        return (name.startswith("TPU")
                or name in U1_SOFT_MATERIALS)

    def _odometer_mm(self, conn: BMCUConnection, channel: int) -> Optional[float]:
        """
        A fresh read of a channel's encoder odometer.

        :param conn: the link
        :param channel: 0-based channel
        :return Optional[float]: mm, None when the status could not be read
        """
        try:
            conn.refresh()
        except BMCUError:
            return None
        return conn.channel_meters(channel) * 1000.0

    def _u1_record_failed_load(self, cur_lane: AFCLane) -> None:
        """
        Record where a load that stopped short of the nozzle left the tip: at the head while
        the sensor reads filament, otherwise nowhere. Never in the nozzle: the next load must
        run the feed, the push and the coil check again.

        :param cur_lane: lane that failed to load
        """
        reading = bool(cur_lane.get_toolhead_pre_sensor_state())
        self._set_strand(cur_lane, "at_head" if reading else None)

    def _buffer_reading(self, conn: BMCUConnection, channel: int) -> str:
        """
        A fresh buffer percentage for a log line.

        :param conn: the link
        :param channel: 0-based channel
        :return str: the percentage, or `unavailable` when the status could not be read
        """
        try:
            conn.refresh()
        except BMCUError:
            return "unavailable"
        return str(conn.channel_buffer_pct(channel))

    def _u1_prepare_retry(self, conn: BMCUConnection, cur_lane: AFCLane, channel: int,
                          moved: float) -> Tuple[Optional[str], str]:
        """
        Get a strand ready for another bite after an attempt the gears did not take. The
        extruder takes back what the last attempt moved (BMCU-Klipper retracts between its
        bite tries with the hold on and at bite_feed), so the new baseline is not read against
        a filled nozzle and the attempts do not add up. The channel is then stopped (the
        firmware refuses a feed on a channel in motion) and pulled back
        HEAD_FEED_RETRY_RETRACT_MM, so the tip meets the gears moving instead of being pushed
        again from where it stuck, and, when the head sensor reads clear, fed to it as a load
        is.

        :param conn: the link
        :param cur_lane: lane being loaded
        :param channel: 0-based channel
        :param moved: mm the last attempt moved the filament, 0 for none
        :return tuple: why it failed (None when the tip is at the sensor) and what the feed
            reported, for the coil log
        """
        if moved > 0.0:
            self.afc.move_e_pos(-moved, self.bite_feed / 60.0, "BMCU undo push", wait_tool=True)
        try:
            conn.stop_channel(channel)
            if self._retract_before_retry(conn, cur_lane, channel,
                                          HEAD_FEED_RETRY_RETRACT_MM) is None:
                return (f"BMCU {self.name}: {cur_lane.name} could not be pulled back for "
                        f"another bite"), "failed"
            if cur_lane.get_toolhead_pre_sensor_state():
                return None, "none"
            result = self._feed_to_head(conn, cur_lane, channel,
                                        self._head_feed_budget(cur_lane),
                                        cur_lane.get_toolhead_pre_sensor_state, True)
        except (BMCUError, ValueError) as e:
            return f"BMCU feed failed for {cur_lane.name}: {e}", "failed"
        report = f"arrival {result['reason']} {result['measured_mm']:.0f}mm"
        if not cur_lane.get_toolhead_pre_sensor_state():
            return self._not_at_head_text(cur_lane, result), report
        return None, report

    def _u1_nozzle_attempt(self, conn: BMCUConnection, cur_lane: AFCLane,
                           cur_extruder: AFCExtruder, channel: int, total: float,
                           remaining: float, attempt: int,
                           feed: str) -> Tuple[Optional[str], bool, float]:
        """
        One bite, capture and push to the nozzle with its coil check, as BMCU-Klipper v1.1.1's
        U1 load: the BMCU holds load pressure (BEFORE_ON_USE) while the extruder moves, then
        follows the extruder (ON_USE), which commits the route LOADED. The load is proven as
        Snapmaker's own is: by the BMCU's odometer measuring the strand going in
        (U1_LOAD_MOVED_SHARE of tool_stn), or by the head's coil, read while the last push
        runs. Every check is logged as BMCU-Klipper does (endpoints.py load_ready):
        path_start is the coil read before the bite, final_end the read kept (the one with
        the larger delta), path_delta their difference, gentle_threshold what it must reach
        and final_reads how many reads it took, with the attempt, the buffer before and
        after the bite, the mm the BMCU's odometer moved, whether that proves the load and
        what the feed before it reported. A proven load that cannot be committed leaves the
        lane recorded in the nozzle, where it is proven to be.

        :param conn: the link
        :param cur_lane: lane being loaded
        :param cur_extruder: its U1 head
        :param channel: 0-based channel
        :param total: the head's tool_stn in mm
        :param remaining: mm of tool_stn left after the bite and the capture
        :param attempt: 1-based attempt number
        :param feed: what the feed before this attempt reported
        :return tuple: why the attempt failed (None once loaded), whether another attempt
            may fix it, and the mm the filament moved in this attempt
        """
        afc = self.afc
        reactor = afc.reactor
        try:
            conn.set_motion(channel, MOTION_BEFORE_ON_USE)
        except BMCUError as e:
            return (f"BMCU {self.name}: could not hold load pressure for {cur_lane.name}: {e}",
                    False, 0.0)
        cur_lane.activate_toolhead_extruder()
        started_mm = self._odometer_mm(conn, channel)
        bite_buffer = self._buffer_reading(conn, channel)
        baseline = self._coil_signal(cur_extruder)
        afc.move_e_pos(self.bite_mm, self.bite_feed / 60.0, "BMCU bite", wait_tool=True)
        bite_buffer += f"->{self._buffer_reading(conn, channel)}"
        afc.move_e_pos(self.capture_mm, self.capture_feed / 60.0, "BMCU capture", wait_tool=True)
        soft = self._is_soft(cur_lane.material)
        nozzle = float(getattr(cur_extruder.toolhead_extruder, "nozzle_diameter", 0.4) or 0.4)
        if nozzle < 0.3:
            speed = 60.0 if soft else 210.0
        else:
            speed = 200.0 if soft else 360.0
        afc.move_e_pos(remaining, speed / 60.0, "BMCU to nozzle", wait_tool=False)
        # Snapmaker's own limits, as its reads are used.
        threshold = self.u1_coil_threshold_soft if soft else self.u1_coil_threshold_hard
        delta: Optional[float] = None
        final_end: Optional[float] = None
        reads = 0
        started = reactor.monotonic()
        interval = U1_COIL_READ_SOFT_S if soft else U1_COIL_READ_S
        wait = U1_COIL_FIRST_READ_S
        for _ in range(U1_COIL_READS_SOFT if soft else U1_COIL_READS):
            reactor.pause(reactor.monotonic() + wait)
            wait = interval
            final = self._coil_signal(cur_extruder)
            reads += 1
            if reads == 1:
                final_end = final
            if (baseline is not None
                and final is not None):
                read = abs(final - baseline)
                if (delta is None
                    or read > delta):
                    delta = read
                    final_end = final
        afc.toolhead.wait_moves()
        confirmed = (delta is not None
                     and delta >= threshold)
        elapsed = max(0.0, reactor.monotonic() - started)
        ended_mm = self._odometer_mm(conn, channel)
        measured = (started_mm is not None
                    and ended_mm is not None)
        moved = min(total, abs(ended_mm - started_mm)) if measured else total
        went_in = (measured
                   and moved >= total * U1_LOAD_MOVED_SHARE)
        self.logger.info(
            f"BMCU {self.name}: {cur_extruder.name} coil check for {cur_lane.name}: "
            f"attempt={attempt}/{self.bite_retries} stock_total={total:.1f}mm "
            f"already_confirmed={self.bite_mm + self.capture_mm:.1f}mm "
            f"remaining={remaining:.1f}mm speed={speed:.1f}mm/min "
            f"material={cur_lane.material or 'UNKNOWN'} soft={1 if soft else 0} "
            f"nozzle={nozzle:.3f} "
            f"path_start={self._coil_text(baseline)} final_end={self._coil_text(final_end)} "
            f"path_delta={self._coil_text(delta)} gentle_threshold={threshold:.1f} "
            f"confirmed={1 if confirmed else 0} final_reads={reads} elapsed={elapsed:.3f}s "
            f"buffer_bite={bite_buffer}% bmcu_moved={moved:.1f}mm "
            f"went_in={1 if went_in else 0} feed={feed}")
        seen = (f"the BMCU measured {moved:.1f}mm going in" if measured
                else "the BMCU's odometer could not be read")
        if (not confirmed
            and not went_in):
            return (f"BMCU {self.name}: {cur_extruder.name} saw no coil response after the "
                    f"{total:.1f}mm push for {cur_lane.name} (delta {self._coil_text(delta)}, "
                    f"needs {threshold:.1f}) and {seen}"), True, moved
        if confirmed:
            self.logger.info(f"BMCU {self.name}: {cur_lane.name} reached the nozzle of "
                             f"{cur_extruder.name} (coil delta {delta:.1f})")
        else:
            self.logger.info(f"BMCU {self.name}: {cur_lane.name} was taken by the gears of "
                             f"{cur_extruder.name}, the BMCU measured {moved:.1f}mm going in "
                             f"(coil delta {self._coil_text(delta)}, below {threshold:.1f})")
        try:
            conn.set_motion(channel, MOTION_ON_USE)
            conn.refresh()
        except BMCUError as e:
            self._set_strand(cur_lane, "in_tool")
            return (f"BMCU {self.name}: could not start following the extruder for "
                    f"{cur_lane.name}: {e}"), False, moved
        if conn.channel_route(channel) != ROUTE_LOADED:
            self._set_strand(cur_lane, "in_tool")
            return f"BMCU {self.name}: channel {channel + 1} did not commit LOADED", False, moved
        return None, False, moved

    def _u1_load_to_nozzle(self, conn: BMCUConnection, cur_lane: AFCLane,
                           cur_extruder: AFCExtruder, channel: int,
                           feed: str = "none", *, gcmd: AFCGcmd) -> Optional[str]:
        """
        BMCU-Klipper v1.1.1's U1 load after the head sensor, tried up to bite_retries times
        (see _u1_nozzle_attempt). The head first moves to the purge chute, once, so nothing
        the extruder pushes lands on the plate. A coil check below its threshold says the
        filament never
        reached the nozzle, so the strand is made ready again (see _u1_prepare_retry) and the
        bite, push and coil check run on a fresh baseline. Only when the attempts run out
        does the load fail, recording the tip where it is (see _u1_record_failed_load) so a
        later load runs them again and AFC purges nothing. A coil that is confirmed is never
        retried.

        :param conn: the link
        :param cur_lane: lane being loaded
        :param cur_extruder: its U1 head
        :param channel: 0-based channel
        :param feed: what the feed that brought the tip here reported, for the coil log
        :param gcmd: command context AFC runs scripts and reports errors through
        :return Optional[str]: why the load failed, None once loaded
        """
        total = float(cur_extruder.tool_stn or 0)
        remaining = total - self.bite_mm - self.capture_mm
        if remaining <= 0:
            return (f"BMCU {self.name}: {cur_extruder.name} tool_stn {total:.1f}mm leaves no "
                    f"push to the nozzle after the {self.bite_mm:.1f}mm bite and the "
                    f"{self.capture_mm:.1f}mm capture")
        # AFC's park macro puts the head over the purge chute before the bite.
        if (self.afc.park
            and self.afc.park_cmd):
            self.afc.run_script(f"{self.afc.park_cmd} EXTRUDER={cur_extruder.name}\nM400",
                                gcmd=gcmd)
        name = cur_lane.name
        moved = 0.0
        failure: Optional[str] = None
        for attempt in range(1, self.bite_retries + 1):
            if attempt > 1:
                failure, feed = self._u1_prepare_retry(conn, cur_lane, channel, moved)
                if failure is not None:
                    self._u1_record_failed_load(cur_lane)
                    return failure
            failure, can_retry, moved = self._u1_nozzle_attempt(
                conn, cur_lane, cur_extruder, channel, total, remaining, attempt, feed)
            if not can_retry:
                return failure
            if attempt < self.bite_retries:
                self._console(f"{failure}: retrying {name}, attempt {attempt + 1} of "
                              f"{self.bite_retries}")
        self._u1_record_failed_load(cur_lane)
        return (f"{failure}, attempt {self.bite_retries} of {self.bite_retries}; the BMCU and "
                f"the head were stopped before the purge. Load {name} again to run the push "
                f"and the coil check again, or SET_LANE_LOADED LANE={name} if it is loaded.")

    def unit_unload_lane(self, cur_lane: AFCLane, cur_extruder: AFCExtruder, *,
                         gcmd: AFCGcmd) -> bool:
        """
        Full toolhead unload for a BMCU lane (AFC.unload_sequence's unit_unload_lane hook).
        Runs the shared toolhead phase (quick pull, buffer, sync, cut or tip form) with the
        BMCU already easing its buffer, retracts the filament out of the extruder, checks the
        toolhead sensor reads clear, then either stops there (rewind_on_unload off) or hands
        the rest to the BMCU's pull-back (on), and finalizes the lane state.

        :param cur_lane: lane to unload
        :param cur_extruder: extruder the lane is synced to on entry
        :param gcmd: command context AFC runs scripts and reports errors through
        :return bool: True on success, False on failure
        """
        afc = self.afc
        cur_lane.status = AFCLaneState.TOOL_UNLOADING
        with self._operation():
            afc.move_e_pos(-2, cur_extruder.tool_unload_speed, "Quick Pull", wait_tool=False)
            cur_lane.disable_buffer()
            cur_lane.sync_to_extruder(gcmd=gcmd)
            cur_lane.select_lane(gcmd=gcmd)
            if not self._unload_inner(cur_lane, cur_extruder, gcmd=gcmd):
                return False
        if afc.post_unload_macro is not None:
            self.afc.run_script(afc.post_unload_macro, gcmd=gcmd)
        cur_lane.set_tool_unloaded(normal_toolchange=True, gcmd=gcmd)
        cur_lane.status = AFCLaneState.NONE
        self._set_hub_state(cur_lane)
        afc.save_vars()
        return True

    def _unload_inner(self, cur_lane: AFCLane, cur_extruder: AFCExtruder, *,
                      gcmd: AFCGcmd) -> bool:
        """
        Unload transport, from the tip form to the filament out of the head. On a Snapmaker
        U1 head the BMCU and the extruder take it out of the head together after the tip
        form (see _u1_unload_head), then the head is parked and the BMCU pulls back. With
        rewind_on_unload off that is unload_head_retract, which leaves the tip a short way
        behind the head (Unloaded). With it on, the tip is pulled back to behind the merger
        and recorded staged there.

        :param cur_lane: lane to unload
        :param cur_extruder: extruder the lane is synced to
        :param gcmd: command context AFC runs scripts and reports errors through
        :return bool: True once the filament is out of the head (and, with rewind_on_unload,
            behind the merger); False on failure (reported through handle_lane_failure)
        """
        afc = self.afc
        # The unload takes over: nothing resumes following for this lane afterwards.
        self._idle_stopped.discard(cur_lane.name)
        conn = self._connected()
        if conn is None:
            afc.error.handle_lane_failure(cur_lane, f"BMCU not connected ({self.serial_port})",
                                          pause=afc.function.in_print(), gcmd=gcmd)
            return False
        channel = self._channel(cur_lane)
        self._unload_past_head_mm.pop(channel, None)
        tail_present = conn.channel_present(channel)
        with contextlib.suppress(BMCUError):
            conn.refresh()
        start_m = conn.channel_meters(channel)
        if not tail_present:
            self.logger.warning(f"BMCU {self.name}: channel {channel + 1} reports no filament at "
                                f"its switch, the tail of {cur_lane.name} has passed the BMCU "
                                "(runout). The pull-back cannot be verified; check the "
                                "filament path by hand afterwards.")
        u1_head = self._is_u1_head(cur_extruder)
        if u1_head:
            message = self._u1_prepare_head(cur_lane, cur_extruder, gcmd=gcmd)
            if message is not None:
                afc.error.handle_lane_failure(cur_lane, message,
                                              pause=afc.function.in_print(), gcmd=gcmd)
                return False

        try:
            # Ease the buffer toward its pre-unload target while the tip is formed, so the
            # extruder's retract is not fighting the follower.
            conn.set_motion(channel, MOTION_BEFORE_PULL_BACK)
        except BMCUError as e:
            afc.error.handle_lane_failure(cur_lane, f"BMCU could not prepare the unload for "
                                          f"{cur_lane.name}: {e}", pause=afc.function.in_print(),
                                          gcmd=gcmd)
            return False
        afc.reactor.pause(afc.reactor.monotonic() + 0.2)
        afc.do_tool_cut_tip_form(cur_lane, cur_extruder, gcmd=gcmd)

        cur_lane.unsync_to_extruder(gcmd=gcmd)
        if u1_head:
            # The BMCU must not go on pulling while the head parks.
            with contextlib.suppress(BMCUError):
                self._end_unload_follow(conn, channel)
            # Before the park: the slaved pull moves the extruder.
            message = self._u1_unload_head(conn, cur_lane, cur_extruder, channel)
            if (message is None
                and self.u1_park_on_unload):
                message = self._park_head(cur_extruder, gcmd=gcmd)
            if message is not None:
                afc.error.handle_lane_failure(cur_lane, message,
                                              pause=afc.function.in_print(), gcmd=gcmd)
                return False
        else:
            if cur_extruder.tool_stn_unload > 0:
                self._log_delta("BMCU unload: retracting tool_stn_unload")
                afc.move_e_pos(cur_extruder.tool_stn_unload * -1,
                               cur_extruder.tool_unload_speed, "BMCU STN unload",
                               wait_tool=True)
                afc.function.log_toolhead_pos("BMCU STN unload after ")

            if not self._clear_toolhead_sensor(cur_lane, cur_extruder, gcmd=gcmd):
                return False

        if not self.rewind_on_unload:
            message = self._retract_from_head(conn, cur_lane, channel)
            if message is not None:
                afc.error.handle_lane_failure(cur_lane, message, pause=afc.function.in_print(),
                                              gcmd=gcmd)
                return False
        self._note_unload_travel(conn, cur_extruder, channel, start_m)
        rewound = False
        staged = False
        if self.rewind_on_unload:
            # The rewind goes back to the merger, not to the unit: the tip is just out of
            # the head, and behind the merger it is out of every other lane's way.
            try:
                pulled, staged = self._pull_to_merger(conn, cur_lane)
            except BMCUError as e:
                afc.error.handle_lane_failure(cur_lane, f"BMCU pull-back failed for "
                                              f"{cur_lane.name}: {e}",
                                              pause=afc.function.in_print(), gcmd=gcmd)
                return False
            rewound = True
            where = "behind the merger" if staged else "to the switch"
            self._log_delta(f"BMCU unload: pulled back {pulled['encoder_mm']:.0f}mm, {where}")

            try:
                conn.refresh()
            except BMCUError as e:
                self.logger.debug(f"BMCU {self.name}: status refresh after the pull-back "
                                  f"failed: {e}")
            if (tail_present
                and not conn.channel_present(channel)):
                afc.error.handle_lane_failure(
                    cur_lane, f"filament of {cur_lane.name} did not return to BMCU channel "
                    f"{channel + 1} after a {pulled['encoder_mm']:.0f}mm pull-back, check "
                    "whether it is stuck in the tube or has left the BMCU",
                    pause=afc.function.in_print(), gcmd=gcmd)
                return False
        if u1_head:
            message = self._u1_finish_unload(conn, cur_lane, cur_extruder, channel, rewound)
            if message is not None:
                afc.error.handle_lane_failure(cur_lane, message,
                                              pause=afc.function.in_print(), gcmd=gcmd)
                return False
        else:
            # Without a rewind the strand stays in the tube: the route stays occupied (LOADED,
            # motion idle). A rewind pulled it back behind the merger: EMPTY.
            occupied = not rewound
            try:
                if occupied:
                    conn.mark_loaded(channel)
                else:
                    conn.mark_unloaded(channel)
            except BMCUError as e:
                word = "loaded" if occupied else "unloaded"
                self.logger.warning(f"BMCU {self.name}: could not mark channel {channel + 1} "
                                    f"{word}: {e}")

        if rewound:
            self._record_park(cur_lane, staged)
        else:
            # The tip sits in the tube past the merger, not retracted. The lane is in the unit
            # for AFC (loaded_to_hub is its load state, true for any filament from the unit
            # on).
            cur_lane.loaded_to_hub = True
            self._set_unretracted(cur_lane, True)
            self._log_delta("BMCU unload: rewind off, tip left "
                            f"{self.unload_head_retract:.0f}mm behind the head")
        super().lane_tool_unloaded(cur_lane, gcmd=gcmd)
        return True

    def _clear_toolhead_sensor(self, cur_lane: AFCLane, cur_extruder: AFCExtruder, *,
                               gcmd: AFCGcmd) -> bool:
        """
        After the extruder's retract the toolhead sensor must read clear; filament still
        detected there is a failed unload. A few extra short retracts are tried first.

        :param cur_lane: lane being unloaded
        :param cur_extruder: its extruder
        :param gcmd: command context AFC runs scripts and reports errors through
        :return bool: True when the sensor reads clear or there is no sensor
        """
        if not self._has_toolhead_sensor(cur_lane):
            return True
        tries = 0
        attempts = cur_lane.tool_max_unload_attempts or 0
        while cur_lane.get_toolhead_pre_sensor_state():
            if tries >= attempts:
                afc = self.afc
                message = (f"filament of {cur_lane.name} is still detected at the toolhead sensor "
                           f"after retracting tool_stn_unload ({cur_extruder.tool_stn_unload:.0f}"
                           f"mm) and {tries} extra moves, the unload failed. Check the "
                           "toolhead for a jam before resuming.")
                afc.error.handle_lane_failure(cur_lane, message,
                                              pause=afc.function.in_print(), gcmd=gcmd)
                return False
            tries += 1
            self.logger.info(f"BMCU unload: toolhead sensor still triggered for {cur_lane.name}, "
                             f"extra retract {tries}/{attempts}")
            self.afc.move_e_pos(cur_lane.short_move_dis * -1, cur_extruder.tool_unload_speed,
                                "BMCU STN unload retry", wait_tool=True)
        return True

    def _u1_unload_head(self, conn: BMCUConnection, cur_lane: AFCLane,
                        cur_extruder: AFCExtruder, channel: int) -> Optional[str]:
        """
        Take the filament out of a U1 head after the tip form as AFC's own sequence unloads
        a lane slaved to its extruder: the extruder retracts its `tool_stn_unload` at its
        `tool_unload_speed` in one move while the BMCU pulls with it (see _slaved_pull), then
        the head sensor must read clear. A sensor still reading gets up to the lane's
        `tool_max_unload_attempts` further pulls of `short_move_dis`, as AFC makes them. The
        buffer at or under HELD_BUFFER_PCT for PULL_HELD_S, counted over all of the
        pulls, means the filament is held and the unload failed.

        :param conn: the link
        :param cur_lane: lane being unloaded
        :param cur_extruder: the U1 head it is loaded in
        :param channel: 0-based channel
        :return Optional[str]: why the unload failed, None once the head sensor reads clear
        """
        speed = min(max(float(cur_extruder.tool_unload_speed), U1_SLAVE_SPEED_MIN),
                    U1_SLAVE_SPEED_MAX)
        length = float(cur_extruder.tool_stn_unload)
        attempts = cur_lane.tool_max_unload_attempts or 0
        step = length
        tries = 0
        pulled_mm = 0.0
        held_s = 0.0
        try:
            while True:
                if step > 0.0:
                    step = max(step, PULL_MIN_MM)
                    trace = f"slaved pull of {cur_lane.name} {tries + 1}"
                    self._wait_unload_buffer_ready(conn, channel)
                    pulled = self._slaved_pull(conn, channel, step, speed, trace, held_s)
                    held_s = pulled["held_s"]
                    pulled_mm += pulled["encoder_mm"]
                    self.logger.debug(f"BMCU {self.name}: {trace}: the BMCU pulled "
                                      f"{pulled['encoder_mm']:.1f}mm, buffer "
                                      f"{pulled['buffer_pct']}%")
                if not cur_lane.get_toolhead_pre_sensor_state():
                    self.logger.info(f"BMCU {self.name}: {cur_lane.name} is out of the head "
                                     f"after a {pulled_mm:.0f}mm pull-back with the extruder")
                    return None
                if tries >= attempts:
                    break
                tries += 1
                step = float(cur_lane.short_move_dis)
                self.logger.info(f"BMCU unload: toolhead sensor still triggered for "
                                 f"{cur_lane.name}, extra retract {tries}/{attempts}")
        except BMCUError as e:
            return (f"BMCU pull-back of {cur_lane.name} out of the U1 head with the extruder "
                    f"failed: {e}. The filament is held in the head: release the extruder's "
                    f"tension arm and pull it out by hand, then unload {cur_lane.name} again")
        return (f"filament of {cur_lane.name} is still detected at the toolhead sensor after "
                f"retracting tool_stn_unload ({length:.0f}mm) and {tries} extra moves, a "
                f"{pulled_mm:.0f}mm pull-back with the extruder, the unload failed. Check the "
                "toolhead for a jam before resuming.")

    def _slaved_pull(self, conn: BMCUConnection, channel: int, millimeters: float,
                     speed: float, trace: str, held_s: float) -> Dict[str, Any]:
        """
        Pull a channel back while the extruder retracts the same length at the same speed.
        The BMCU is told to pull first, the extruder's move is queued when its motor is
        driven (see _queue_synced_retract) and the pull is ended when that move has run, so
        neither goes on alone. The extruder's move is waited out whatever the pull does.

        :param conn: the link
        :param channel: 0-based channel
        :param millimeters: mm the extruder retracts
        :param speed: mm/s of both
        :param trace: a label to log the pull's status frames and the move's timing under
        :param held_s: seconds the buffer was at the limit when the pull before it ended
        :return dict: _pull_back's result
        :raises BMCUError: on a held strand, a jam, a timeout or a dropped link
        """
        move: Dict[str, float] = {}
        # Moves still queued, the tip forming's last ones, would hold the extruder's retract
        # back while the BMCU already pulls against the gears.
        self.afc.toolhead.wait_moves()
        try:
            return self._retract_distance(
                conn, channel, millimeters + U1_SLAVE_MARGIN_MM, from_rest=True,
                pull_speed=speed, limit_pct=HELD_BUFFER_PCT, trace=trace,
                held_s=held_s, stop_when=partial(self._synced_retract_ended, move),
                on_drive=partial(self._queue_synced_retract, conn, channel, millimeters,
                                 speed, trace, move))
        finally:
            self.afc.toolhead.wait_moves()

    def _queue_synced_retract(self, conn: BMCUConnection, channel: int, step: float,
                              speed: float, trace: str, move: Dict[str, float]) -> None:
        """
        Queue the extruder's retract of a slaved pull without waiting for it, so it runs
        while the BMCU pulls, and note the print time it ends at.

        :param conn: the link
        :param channel: 0-based channel
        :param step: mm the extruder retracts
        :param speed: mm/s of the retract
        :param trace: a label to log the move's timing under at debug level
        :param move: gets the move's end as `end`, in print time
        """
        afc = self.afc
        afc.move_e_pos(-step, speed, "BMCU slaved pull", wait_tool=False)
        # Flush the move queue so the extruder's start is known.
        move["end"] = float(afc.toolhead.get_last_move_time())
        ends_in = move["end"] - float(afc.toolhead.mcu.estimated_print_time(
            afc.reactor.monotonic()))
        starts_in = ends_in - step / speed
        self.logger.debug(f"BMCU {self.name}: {trace}: the BMCU's motor is driven, the "
                          f"extruder's {step:.0f}mm move runs from {starts_in:+.2f}s to "
                          f"{ends_in:+.2f}s of now, buffer "
                          f"{conn.channel_buffer_pct(channel)}%")

    def _synced_retract_ended(self, move: Dict[str, float]) -> bool:
        """
        Whether the extruder's retract of a slaved pull has run.

        :param move: the move's end as `end`, in print time; empty while it is not queued
        :return bool: True once the print time has passed the move's end
        """
        if "end" not in move:
            return False
        afc = self.afc
        now = float(afc.toolhead.mcu.estimated_print_time(afc.reactor.monotonic()))
        return now >= move["end"]

    def _wait_head_parked(self, cur_extruder: AFCExtruder) -> Optional[str]:
        """
        Wait for a U1 head's park detector to read PARKED, up to u1_prestage_park_timeout.

        :param cur_extruder: the U1 head
        :return Optional[str]: why the head is not parked, None once it is
        """
        detector = cur_extruder.park_detector_obj
        if (detector is None
            or not hasattr(detector, "get_park_detector_status")):
            return f"BMCU {self.name}: {cur_extruder.name} has no park detector to confirm its park"
        reactor = self.afc.reactor
        deadline = reactor.monotonic() + self.u1_prestage_park_timeout
        while True:
            state = str(detector.get_park_detector_status().get("state", "")).upper()
            if state == "PARKED":
                return None
            now = reactor.monotonic()
            if now >= deadline:
                return (f"BMCU {self.name}: {cur_extruder.name} did not read PARKED within "
                        f"{self.u1_prestage_park_timeout:.1f}s (state {state or 'unknown'})")
            reactor.pause(min(deadline, now + U1_PARK_POLL_S))

    def _park_head(self, cur_extruder: AFCExtruder, *, gcmd: AFCGcmd) -> Optional[str]:
        """
        Park a U1 head before the BMCU's pull-back with the head's custom_unselect macro
        (PARK_EXTRUDER<n>), as BMCU-Klipper's park_selected_head_for_pullback does.

        :param cur_extruder: the U1 head
        :param gcmd: command context AFC runs scripts and reports errors through
        :return Optional[str]: why the park failed, None once the head reads PARKED
        """
        macro = cur_extruder.custom_unselect
        if not macro:
            return (f"BMCU {self.name}: {cur_extruder.name} has no custom_unselect to park it "
                    "before the pull-back")
        self.afc.run_script(macro, gcmd=gcmd)
        self.afc.run_script("M400", gcmd=gcmd)
        return self._wait_head_parked(cur_extruder)

    def _u1_finish_unload(self, conn: BMCUConnection, cur_lane: AFCLane,
                          cur_extruder: AFCExtruder, channel: int,
                          rewound: bool) -> Optional[str]:
        """
        After a U1 pull-back: the head's sensor must be clear, and with u1_park_on_unload the
        head must still be parked, then the
        channel is committed (BMCU-Klipper's _finish_unload_locked). When the tip is back
        behind the merger (rewound) the route is EMPTY. Otherwise the strand still fills the tube up
        to the head, so the route is LOADED with its motion idle.

        :param conn: the link
        :param cur_lane: lane being unloaded
        :param cur_extruder: its U1 head
        :param channel: 0-based channel
        :param rewound: True when the pull-back brought the tip behind the merger
        :return Optional[str]: why the unload is not finished, None once committed
        """
        if self.u1_park_on_unload:
            message = self._wait_head_parked(cur_extruder)
            if message is not None:
                return message
        if cur_lane.get_toolhead_pre_sensor_state():
            return (f"BMCU {self.name}: the head sensor of {cur_extruder.name} still reads "
                    f"filament after the pull-back of {cur_lane.name}")
        occupied = not rewound
        try:
            if occupied:
                conn.mark_loaded(channel)
            else:
                conn.mark_unloaded(channel)
            conn.refresh()
        except BMCUError as e:
            word = "loaded" if occupied else "unloaded"
            return f"BMCU {self.name}: could not mark channel {channel + 1} {word}: {e}"
        expected = ROUTE_LOADED if occupied else ROUTE_EMPTY
        if conn.channel_route(channel) != expected:
            return (f"BMCU {self.name}: channel {channel + 1} did not commit "
                    f"{ROUTE_NAMES[expected]}")
        return None

    # Calibration
    def calibration_lane_message(self) -> str:
        """
        What AFC's closing calibration prompt says about the lanes that returned
        `calibration_lane`: the merger could not be identified on them. AFC builds this once
        per unit, at the first lane that asks, so the lane's candidate and reason go to the
        console (_ask_merger) and not here. AFC formats the text with `lanes`, so no other
        braces may appear in it.

        :return str: the message
        """
        return ("\nThe merger could not be identified on {lanes}; the console shows what was "
                "found on each.\nMeasure from the BMCU to the merger and run "
                "AFC_BMCU_SET_MERGER_DIST LANE=<lane> DISTANCE=<mm> for each lane (mm from the "
                "BMCU to the merger).\n")

    @staticmethod
    def _ask_text(name: str, ask: Dict[str, Any]) -> str:
        """
        One lane's remembered ask, for the console and the closing prompt.

        :param name: lane name
        :param ask: the candidate mm or None, and the reason
        :return str: e.g. `lane1: candidate 982.5 mm (faint rise of 3 points)`
        """
        candidate = ask["candidate"]
        found = "no candidate" if candidate is None else f"candidate {candidate:.1f} mm"
        return f"{name}: {found} ({ask['reason']})"

    def _ask_merger(self, cur_lane: AFCLane, candidate: Optional[float], reason: str,
                    route_mm: Optional[float]) -> Tuple[bool, str, float]:
        """
        Ask the user for the lane's dist_hub instead of saving one: print the candidate and
        the reason, remember the route when the feed found it, and answer AFC with
        `calibration_lane` so its closing prompt tells the user what to run.

        :param cur_lane: lane being calibrated
        :param candidate: the merger's distance from the unit the buffer pointed to, if any
        :param reason: why it was not saved
        :param route_mm: unit to head sensor measured, None when the feed did not arrive
        :return tuple: (True, `calibration_lane`, 0)
        """
        name = cur_lane.name
        ask = {"candidate": candidate, "reason": reason}
        if route_mm is None:
            self._measured_routes.pop(name, None)
        else:
            self._measured_routes[name] = route_mm
        self._console(f"{self._ask_text(name, ask)}; the merger could not be identified: "
                      f"measure from the BMCU to the merger and run AFC_BMCU_SET_MERGER_DIST "
                      f"LANE={name} DISTANCE=<mm>")
        return True, "calibration_lane", 0

    def _save_dist_hub(self, cur_lane: AFCLane, merger_mm: float,
                       route_mm: Optional[float]) -> float:
        """
        Save a lane's dist_hub, the mm from the BMCU to the merger, to its config as
        AFC_BoxTurtle.calibrate_lane does (`cur_lane.dist_hub = cal` and ConfigRewrite with
        the New and Old message). Unlike BoxTurtle, which stores the measure less the hub's
        hub_clear_move_dis, dist_hub here is the merger itself: staging feeds it.
        When the route was measured the pair is kept in the state file for the peer check.

        :param cur_lane: the lane
        :param merger_mm: mm from the BMCU to the merger
        :param route_mm: mm from the BMCU to the head sensor when this run measured it
        :return float: the value saved
        """
        cal = round(merger_mm, 2)
        cal_msg = f"\n{cur_lane.name} dist_hub: New: {cal} Old: {cur_lane.dist_hub}"
        cur_lane.dist_hub = cal
        self.afc.function.ConfigRewrite(cur_lane.fullname, "dist_hub", cal, cal_msg)
        if route_mm is not None:
            self._merger_measures[cur_lane.name] = {"route_mm": round(route_mm, 2),
                                                    "merger_mm": cal}
            self._save_state()
        return cal

    def _peer_spans(self, cur_lane: AFCLane) -> List[float]:
        """
        The merger-to-head distances the lane's peers measured: the other lanes of this unit
        on the same hub and extruder that have a saved measure.

        :param cur_lane: the lane being measured
        :return list: route_mm less merger_mm for each peer, in mm
        """
        return [measure["route_mm"] - measure["merger_mm"]
                for name, measure in self._merger_measures.items()
                if (self.lanes[name] is not cur_lane
                    and self.lanes[name].hub_obj is cur_lane.hub_obj
                    and self.lanes[name].extruder_obj is cur_lane.extruder_obj)]

    def _merger_verdict(self, cur_lane: AFCLane, trace: List[List[float]], route_mm: float,
                        arrived: bool) -> Dict[str, Any]:
        """
        Not in BMCU-Klipper: whether
        a feed's trace identifies the merger well enough to save. It does when the feed
        arrived at the head sensor, merger_step found a step held at least MERGER_HELD_MIN_PCT
        points above the level (or merger_bump a bump), and the merger-to-head distance it
        implies is within MERGER_PEER_TOLERANCE_MM of the median of the lane's peers. A feed
        that did not arrive is asked about, its candidate the stalled bump.

        :param cur_lane: the lane being measured
        :param trace: [seconds, mm from the unit, buffer percent] per status
        :param route_mm: mm the feed measured
        :param arrived: the head sensor read filament at the end of the feed
        :return dict: accept (bool), point (mm or None), source, reason (why not accepted)
        """
        samples = [(t, mm / 1000.0, pct) for t, mm, pct in trace]
        if not arrived:
            bump = merger_bump(samples, 0.0, stalled=True)
            return {"accept": False, "point": None if bump is None else bump["mm"],
                    "source": "stall", "reason": "the feed never reached the head sensor"}
        held: Optional[float] = None
        found = merger_step(trace, route_mm)
        if found is not None:
            held = found["held_pct"]
        else:
            found = merger_bump(samples, 0.0, seen_m=route_mm / 1000.0)
            if found is None:
                return {"accept": False, "point": None, "source": "none",
                        "reason": "no rise in the buffer found"}
        point = found["mm"]
        source = "step" if held is not None else "bump"
        if (held is not None
            and held < MERGER_HELD_MIN_PCT):
            return {"accept": False, "point": point, "source": source,
                    "reason": f"faint rise of {held:g} points"}
        peers = self._peer_spans(cur_lane)
        if peers:
            off = abs((route_mm - point) - _median(peers))
            if off > MERGER_PEER_TOLERANCE_MM:
                return {"accept": False, "point": point, "source": source,
                        "reason": f"disagrees with the other lanes by {off:.0f} mm"}
        return {"accept": True, "point": point, "source": source, "reason": ""}

    def calibrate_lane(self, cur_lane: AFCLane, tol: float,
                       gcmd: GCodeCommand) -> Tuple[bool, str, float]:
        """
        Measure and save a lane's dist_hub, the mm from the BMCU to the merger (AFC's
        CALIBRATE_AFC LANE= on a BMCU lane). The tip is pulled back to the channel switch,
        then fed to the head sensor while the buffer is recorded, the merger's bend is read
        from that trace and the tip pulled back again. When the trace does not identify the
        merger well enough, or there is no head sensor to measure against, nothing is saved
        and AFC's closing prompt asks the user to run AFC_BMCU_SET_MERGER_DIST. The buffer's own
        calibration is AFC_BMCU_CALIBRATE_BUFFER. On a Snapmaker printer the tool is
        selected first, as AFC's CALIBRATE_AFC BOWDEN= does (cmd_CALIBRATE_AFC).

        :param cur_lane: lane to calibrate
        :param tol: tolerance (unused)
        :param gcmd: command context AFC runs scripts and reports errors through
        :return tuple: (success, message, 0); the message `calibration_lane` when the user
            is asked
        """
        conn = self._connected()
        if conn is None:
            return False, "BMCU not connected", 0
        name = cur_lane.name
        channel = self._channel(cur_lane)
        extruder = cur_lane.extruder_obj
        if not conn.channel_calibrated(channel):
            return (False, f"BMCU channel {channel + 1} buffer is not calibrated, run "
                    f"AFC_BMCU_CALIBRATE_BUFFER UNIT={self.name} LANE={name} first", 0)
        if not conn.channel_present(channel):
            return False, f"No filament in BMCU channel {channel + 1}", 0
        if (cur_lane.tool_loaded
            or name in self._in_tool):
            return False, f"{name} is in the toolhead or the nozzle, unload it first", 0
        has_sensor = self._has_toolhead_sensor(cur_lane)
        if has_sensor:
            extruder.clear_stale_sensor_state(cur_lane)
            if cur_lane.get_toolhead_pre_sensor_state():
                return False, "Toolhead sensor already triggered, unload first", 0
        in_the_way = self._lanes_in_the_way(cur_lane)
        if in_the_way:
            shown = ", ".join(lane.name for lane in in_the_way)
            names = ",".join(lane.name for lane in in_the_way)
            return (False, f"BMCU {self.name}: tip past the merger of {shown}, run "
                    f"AFC_BMCU_CLEAR_LANE UNIT={self.name} LANE={names} first", 0)
        if not has_sensor:
            return self._ask_merger(cur_lane, None, "no head sensor to measure against", None)
        with self._operation():
            selected = False
            try:
                # Ported from cmd_CALIBRATE_AFC's BOWDEN branch (AFC_functions.py): select the
                # tool first on a Snapmaker printer, and unselect it in the finally.
                if (self.afc.snapmaker_printer
                    and self.afc.park_pre_load):
                    error_msg = ("Printer needs to be homed before calibrating dist_hub "
                                 "to the merger")
                    if not self.afc.function.check_homed(error_msg, gcmd=gcmd):
                        return False, error_msg, 0
                    self.afc.run_script(f"AFC_SELECT_TOOL TOOL={extruder.name}", gcmd=gcmd)
                    selected = True
                    selected_tool = self.afc.function.get_current_extruder_obj()
                    if (selected_tool is None
                        or selected_tool.name != extruder.name):
                        return (False, f"Failed to select tool '{extruder.name}' before "
                                "dist_hub calibration", 0)
                    if self.afc.park_pre_load_cmd:
                        self.afc.run_script(f"{self.afc.park_pre_load_cmd}", gcmd=gcmd)
                if self._is_u1_head(extruder):
                    refusal = self._u1_prepare_head(cur_lane, extruder, gcmd=gcmd)
                    if refusal is not None:
                        return False, refusal, 0
                return self._measure_dist_hub(conn, cur_lane, channel, gcmd=gcmd)
            finally:
                if selected:
                    self.afc.run_script("AFC_UNSELECT_TOOL", gcmd=gcmd)

    def _pull_home(self, conn: BMCUConnection, cur_lane: AFCLane) -> Optional[str]:
        """
        Pull a lane's tip back to its channel switch for a dist_hub measure (see
        _pull_lane_to_switch), a failure turned into its text.

        :param conn: the link
        :param cur_lane: the lane
        :return Optional[str]: why the tip is not at the switch, None once it is
        """
        try:
            return self._pull_lane_to_switch(conn, cur_lane)
        except BMCUError as e:
            return f"BMCU {self.name}: could not pull {cur_lane.name} back to its switch: {e}"

    def _measure_dist_hub(self, conn: BMCUConnection, cur_lane: AFCLane,
                          channel: int, *, gcmd: AFCGcmd) -> Tuple[bool, str, float]:
        """
        calibrate_lane's measure: zero the tip at the channel switch, feed to the head sensor
        recording the buffer, read the merger from the trace, return the tip to the switch and
        save or ask.

        :param conn: the link
        :param cur_lane: lane to measure
        :param channel: the lane's channel
        :param gcmd: command context AFC runs scripts and reports errors through
        :return tuple: (success, message, 0)
        """
        name = cur_lane.name
        failure = self._pull_home(conn, cur_lane)
        if failure is not None:
            return False, failure, 0
        self._clear_records(cur_lane)
        reactor = self.afc.reactor
        start_m = conn.channel_meters(channel)
        began = reactor.monotonic()
        trace: List[List[float]] = []

        def interrupt() -> bool:
            """
            Record a sample of the feed: seconds since it began, mm since it started, buffer
            percent. Then ask whether the head sensor reads filament.

            :return bool: True to end the feed
            """
            trace.append([round(reactor.monotonic() - began, 2),
                          round((conn.channel_meters(channel) - start_m) * 1000.0, 1),
                          conn.channel_buffer_pct(channel)])
            return bool(cur_lane.get_toolhead_pre_sensor_state())

        try:
            # Short of the longest pull, so the strand can still be pulled to a confirmed switch.
            result = self._feed_distance(conn, channel, PULL_MAX_MM - PULL_CONFIRM_MARGIN_MM,
                                         interrupt, self.arrival_contact_pct)
        except (BMCUError, ValueError) as e:
            message = f"BMCU feed failed for {name}: {e}"
            failure = self._pull_home(conn, cur_lane)
            if failure is not None:
                message += f"; {failure}"
            return False, message, 0
        arrived = bool(cur_lane.get_toolhead_pre_sensor_state())
        route_mm = float(result["measured_mm"])
        verdict = self._merger_verdict(cur_lane, trace, route_mm, arrived)
        failure = self._pull_home(conn, cur_lane)
        if failure is not None:
            return False, failure, 0
        if not verdict["accept"]:
            return self._ask_merger(cur_lane, verdict["point"], verdict["reason"],
                                    route_mm if arrived else None)
        cal = self._save_dist_hub(cur_lane, verdict["point"], route_mm)
        self._measured_routes.pop(name, None)
        self.prep_post_load(cur_lane, wait=False, gcmd=gcmd)
        self._console(f"{name} dist_hub: {cal} mm (merger found by the buffer: "
                      f"{verdict['source']})")
        return True, f"{name} dist_hub {cal} mm", 0

    def _console(self, message: str) -> None:
        """
        Print a message to the console (Fluidd, Mainsail) and the log.

        :param message: the text
        """
        self.logger.raw(message)

    def _channel_label(self, channel: int) -> str:
        """
        The lane on a channel, for messages.

        :param channel: 0-based channel
        :return str: the lane's name, or `channel <N>` when no lane is mapped to it
        """
        for name, mapped in self._slot_map.items():
            if mapped == channel:
                return name
        return f"channel {channel + 1}"

    def _mask_labels(self, mask: int) -> str:
        """
        The lanes of the channels in a mask, for messages.

        :param mask: channel bit mask
        :return str: the lane names, comma separated
        """
        return ", ".join(self._channel_label(channel) for channel in range(CHANNELS)
                         if mask & (1 << channel))

    def _calibration_channels(self, conn: BMCUConnection, mask: int, single: bool,
                              clear: bool) -> Tuple[int, List[int], Optional[str]]:
        """
        The channels a buffer calibration may run on, from the last status: the connected
        ones, each with an empty route and no filament detected.

        :param conn: the link
        :param mask: channel bit mask to calibrate
        :param single: True when the mask is one lane's channel, False for all lanes
        :param clear: True marks a route left UNCERTAIN with no filament unloaded; False
            only lets it pass
        :return tuple: (the mask, its channels, None) or (0, [], why it is refused)
        """
        # Reference: 13787-13798.
        connected_mask = int(conn.status.get("connected_mask", 0))
        if single:
            channel = mask.bit_length() - 1
            if not connected_mask & mask:
                return 0, [], f"BMCU {self.name} channel {channel + 1} is disconnected"
        else:
            mask &= connected_mask
            if mask == 0:
                return 0, [], f"BMCU {self.name} has no connected BMCU channels"
        channels = [channel for channel in range(CHANNELS) if mask & (1 << channel)]
        # Reference: 13817-13836. A route left UNCERTAIN with no filament is cleared.
        uncertain = [channel for channel in channels
                     if (conn.channel_route(channel) == ROUTE_UNCERTAIN
                         and not conn.channel_present(channel))]
        if clear:
            for channel in uncertain:
                conn.mark_unloaded(channel)
                self.logger.info(f"BMCU {self.name}: {self._channel_label(channel)} was "
                                 "UNCERTAIN with no filament detected, marked unloaded "
                                 "before the calibration")
            if uncertain:
                conn.refresh()
            uncertain = []
        # Reference: 13838-13852, an empty route and no filament in every selected channel.
        refused = []
        for channel in channels:
            if channel in uncertain:
                continue
            if (conn.channel_present(channel)
                or conn.channel_route(channel) != ROUTE_EMPTY):
                refused.append(f"remove the filament from {self._channel_label(channel)}: "
                               f"{CAL_PRECONDITION}")
        if refused:
            return 0, [], "\n".join(refused)
        return mask, channels, None

    def _prepare_calibration(self, conn: BMCUConnection, mask: int,
                             single: bool) -> Tuple[int, Optional[str]]:
        """
        The steps BMCU-Klipper runs before it starts a buffer calibration (bmcu_core
        manager.py cmd_CALIBRATE). Not ported, because this unit has nothing to check
        there: the durable-tail recovery and the U1 refill-pending checks.

        :param conn: the link
        :param mask: channel bit mask to calibrate
        :param single: True when the mask is one lane's channel, False for all lanes
        :return tuple: (the mask to send, None) or (0, why the calibration is refused)
        """
        # Reference: manager.py 13756-13757, a running calibration refuses a new one.
        busy = (f"BMCU {self.name} is busy: a buffer calibration is running; "
                f"AFC_BMCU_CALIBRATE_CANCEL UNIT={self.name} cancels it")
        if self._calibration is not None:
            return 0, busy
        if conn.refresh()["auto_calibration"]["active"]:
            return 0, busy
        if self.afc.function.in_print():
            return 0, (f"BMCU {self.name}: a buffer calibration stops every channel and "
                       "cannot run during a print")
        # Checked before anything is stopped, so a refused calibration changes nothing.
        mask, channels, refusal = self._calibration_channels(conn, mask, single, False)
        if refusal is not None:
            return 0, refusal
        # Reference: 13784-13786. STOP_ALL also aborts an operation the firmware kept
        # (bmcu_protocol.cpp, MSG_STOP_ALL), which would answer the start with busy.
        reactor = self.afc.reactor
        conn.stop_all()
        reactor.pause(reactor.monotonic() + 0.15)
        conn.refresh()
        mask, channels, refusal = self._calibration_channels(conn, mask, single, True)
        if refusal is not None:
            return 0, refusal
        # Reference: 13853-13854, any channel, not only the selected ones.
        if any(conn.channel_motion(channel) != MOTION_IDLE for channel in range(CHANNELS)):
            return 0, "Stop BMCU motion before calibration"
        # Reference: 13856-13858. The policy bytes are always host control here, so the
        # reference's policy suspension changes nothing.
        conn.runtime_sync()
        return mask, None

    def _begin_calibration(self, conn: BMCUConnection, mask: int,
                           single: bool) -> Union[CalibrationRun, str]:
        """
        Run the pre-steps and start the buffer calibration.

        :param conn: the link
        :param mask: channel bit mask to calibrate
        :param single: True when the mask is one lane's channel, False for all lanes
        :return Union[CalibrationRun, str]: the started calibration, or why it is refused
        :raises BMCUError: when the BMCU does not answer
        """
        sent, refusal = self._prepare_calibration(conn, mask, single)
        if refusal is not None:
            return refusal
        # One baseline, four steps per channel and the save, each up to 30 s, plus 30 s.
        timeout = (1 + 4 * bin(sent).count("1") + 1) * CAL_STAGE_TIMEOUT_S + CAL_STAGE_TIMEOUT_S
        op_id = conn.start_auto_calibration(sent)
        return CalibrationRun(conn, op_id, sent, timeout, self.afc.reactor.monotonic() + timeout)

    def _calibration_start_text(self, mask: int) -> str:
        """
        The start line and the whole procedure.

        :param mask: channel bit mask being calibrated
        :return str: the text to print
        """
        start = f"{self.name} automatic calibration started for {self._mask_labels(mask)}"
        return "\n".join((start,) + CAL_PROCEDURE)

    @staticmethod
    def _calibration_stage_text(stage: int) -> str:
        """
        What the user does at a calibration stage.

        :param stage: the firmware's auto calibration stage
        :return str: BMCU-Klipper's text for it, `stage <N>` for an unknown stage
        """
        return CAL_STAGE_TEXT.get(stage, f"stage {stage}")

    def _calibration_step_text(self, stage: int, channel: int) -> str:
        """
        What the user does at a calibration step.

        :param stage: the firmware's auto calibration stage
        :param channel: 0-based channel being calibrated, 0xFF for none
        :return str: the step, with the lane when there is one
        """
        text = self._calibration_stage_text(stage)
        if channel < CHANNELS:
            return f"{self.name} {self._channel_label(channel)}: {text}"
        return f"{self.name}: {text}"

    def _relay_calibration(self, run: CalibrationRun, status: Dict[str, Any]) -> None:
        """
        Print the step the calibration is at when it changed, and remember it.

        :param run: the calibration
        :param status: the latest STATUS
        """
        auto = status.get("auto_calibration", {})
        if not auto.get("active"):
            return
        run.seen_active = True
        stage = int(auto.get("stage", 0))
        channel = int(auto.get("channel", 0xff))
        if run.key == (stage, channel):
            return
        run.key = (stage, channel)
        run.stage = stage
        if channel < CHANNELS:
            run.channel = channel
        self._console(self._calibration_step_text(stage, channel))

    def _calibration_stopped_text(self, run: CalibrationRun, reason: str) -> str:
        """
        Why a calibration stopped, with the lane and step it was at.

        :param run: the calibration
        :param reason: the firmware's reason name
        :return str: the message
        """
        where = ""
        if run.channel is not None:
            where += f" on {self._channel_label(run.channel)}"
        if run.stage is not None:
            where += f" at stage {run.stage} ({self._calibration_stage_text(run.stage)})"
        explanation = CAL_REASON_TEXT.get(reason)
        if explanation is not None:
            reason = f"{reason} - {explanation}"
        return f"{self.name} buffer calibration stopped{where}: {reason}"

    def _calibration_result(self, run: CalibrationRun) -> Optional[Dict[str, Any]]:
        """
        The calibration's result when it is over: the OP_RESULT for its operation id, or
        when the firmware reports the calibration no longer running, the result asked for
        from the BMCU (the status' own state and reason when that is not answered).

        :param run: the calibration
        :return Optional[Dict[str, Any]]: the result with ok and reason, None while running
        """
        last = run.conn.last_op
        if (last is not None
            and last.get("op_id") == run.op_id):
            return last
        auto = run.conn.status.get("auto_calibration", {})
        if (run.seen_active
            and not auto.get("active")):
            try:
                return run.conn.query_operation(run.op_id, 0.75)
            except BMCUError:
                return {"ok": auto.get("state") == OP_STATE_DONE,
                        "reason": auto.get("reason", "none")}
        return None

    def _calibration_tick(self, eventtime: float) -> float:
        """
        Reactor timer: relay the calibration's steps and print its end.

        :param eventtime: reactor event time
        :return float: the next tick, reactor.NEVER once it is over
        """
        run = self._calibration
        if run is None:
            return float(self.afc.reactor.NEVER)
        if not run.conn.connected:
            self._end_calibration(run, f"BMCU {self.name}: link dropped during the buffer "
                                       "calibration")
            return float(self.afc.reactor.NEVER)
        self._relay_calibration(run, run.conn.status)
        result = self._calibration_result(run)
        if result is not None:
            if result["ok"]:
                message = (f"{self.name} buffer calibration finished for "
                           f"{self._mask_labels(run.mask)}")
            else:
                message = self._calibration_stopped_text(run, result["reason"])
            self._end_calibration(run, message, True)
            return float(self.afc.reactor.NEVER)
        if eventtime >= run.deadline:
            with contextlib.suppress(BMCUError):
                run.conn.abort_operation()
            self._end_calibration(run, f"{self.name} buffer calibration did not finish in "
                                       f"{run.timeout:.0f} s")
            return float(self.afc.reactor.NEVER)
        return eventtime + CAL_POLL_S

    def _end_calibration(self, run: CalibrationRun, message: str, refresh: bool = False) -> None:
        """
        Finish the asynchronous calibration: release the lane-sync pause, re-baseline from
        a fresh status and print the outcome.

        :param run: the calibration
        :param message: the outcome to print
        :param refresh: True to ask for a fresh status after the pause is released
        """
        self._calibration = None
        if run.timer is not None:
            with contextlib.suppress(Exception):
                self.afc.reactor.unregister_timer(run.timer)
            run.timer = None
        if run.stack is not None:
            run.stack.close()
            run.stack = None
        if refresh:
            with contextlib.suppress(BMCUError):
                run.conn.refresh()
        self._console(message)

    def calibrate_bowden(self, cur_lane: AFCLane, dis: float, tol: float,
                         gcmd: GCodeCommand) -> Tuple[bool, str, float]:
        """
        Measure afc_bowden_length (merger to toolhead sensor) by feeding until the toolhead
        sensor triggers, then pull the filament back and save the length to the config. A
        lane that starts staged is hub_clear_move_dis short of the merger; one that starts
        behind it is dist_hub short. A lane with its strand past the merger is refused.

        :param cur_lane: lane to calibrate
        :param dis: step size (unused; the BMCU feeds in one move)
        :param tol: tolerance (unused)
        :param gcmd: command context AFC runs scripts and reports errors through
        :return tuple: (success, message, measured_distance)
        """
        conn = self._connected()
        if conn is None:
            return False, "BMCU not connected", 0
        cur_hub = cur_lane.hub_obj
        if cur_hub is None:
            return False, "Lane has no hub configured", 0
        if not self._has_toolhead_sensor(cur_lane):
            return False, "Bowden calibration needs a toolhead sensor (pin_tool_start)", 0
        channel = self._channel(cur_lane)
        with self._operation():
            return self._calibrate_bowden_inner(conn, cur_lane, cur_hub, channel)

    def _calibrate_bowden_inner(self, conn: BMCUConnection, cur_lane: AFCLane, cur_hub: Any,
                                channel: int) -> Tuple[bool, str, float]:
        """
        calibrate_bowden's body.

        :param conn: the link
        :param cur_lane: lane to calibrate
        :param cur_hub: hub the measured length is saved to
        :param channel: the lane's channel
        :return tuple: (success, message, measured_distance)
        """
        strand = self._strand_of(cur_lane)
        if (strand is not None
            and strand != "staged"):
            return (False, f"{cur_lane.name} has its strand past the merger: AFC_BMCU_CLEAR_LANE "
                    "first", 0)
        cur_lane.extruder_obj.clear_stale_sensor_state(cur_lane)
        if cur_lane.get_toolhead_pre_sensor_state():
            return False, "Toolhead sensor already triggered, unload first", 0
        if not conn.channel_present(channel):
            return False, f"No filament in BMCU channel {channel + 1}", 0
        old_bowden = getattr(cur_hub, "afc_bowden_length", 0)
        max_distance = 5000.0
        self.logger.raw(f"Calibrating afc_bowden_length for {cur_lane.name} (up to "
                        f"{max_distance:.0f}mm)")
        try:
            result = self._feed_to_contact(conn, channel, max_distance,
                                           cur_lane.get_toolhead_pre_sensor_state)
        except (BMCUError, ValueError) as e:
            return False, f"BMCU feed failed: {e}", 0
        measured = float(result["measured_mm"])
        triggered = bool(cur_lane.get_toolhead_pre_sensor_state())

        retract = measured + 5.0
        self.logger.info(f"BMCU calibrate: pulling back {retract:.0f}mm")
        try:
            self._retract_distance(conn, channel, retract)
        except BMCUError as e:
            self.logger.error(f"BMCU calibrate: pull-back failed: {e}")
        cur_lane.extruder_obj.clear_stale_sensor_state(cur_lane)
        self.afc.reactor.pause(self.afc.reactor.monotonic() + 2.0)

        if not triggered:
            return (False, f"Toolhead sensor did not trigger after {measured:.0f}mm "
                    f"({result['reason']}). Check filament path and sensor wiring.", measured)

        # The feed started at the channel switch, dist_hub short of the merger, unless the lane
        # was staged: then it started where staging left the tip.
        distance = measured
        if strand == "staged":
            self.logger.info(f"BMCU calibrate: filament staged at the merger, the measured "
                             f"{measured:.1f}mm is the bowden length")
        elif cur_lane.dist_hub > 0:
            self.logger.info(f"BMCU calibrate: filament started in the BMCU, taking dist_hub="
                             f"{cur_lane.dist_hub:.0f}mm off the measured {measured:.1f}mm")
            distance = max(measured - cur_lane.dist_hub, 0.0)
        cur_lane.loaded_to_hub = True
        self._clear_records(cur_lane)
        self._set_hub_state(cur_lane)
        bowden_dist = round(distance, 2)
        unload_distance = bowden_dist + 100
        cal_msg = f"\n afc_bowden_length: New: {bowden_dist} Old: {old_bowden}"
        cur_hub.afc_bowden_length = bowden_dist
        cur_hub.afc_unload_bowden_length = unload_distance
        self.afc.function.ConfigRewrite(cur_hub.fullname, "afc_bowden_length", bowden_dist,
                                        cal_msg)
        self.afc.function.ConfigRewrite(cur_hub.fullname, "afc_unload_bowden_length",
                                        unload_distance,
                                        f"\n afc_unload_bowden_length: {unload_distance}")
        return (True, f"afc_bowden_length calibration: {bowden_dist}mm (was {old_bowden}mm)",
                bowden_dist)

    # Status
    def get_status(self, eventtime: Optional[float] = None) -> Dict[str, Any]:
        """
        Extend the base unit status with the BMCU's live state for Moonraker clients.

        Adds the link (bmcu_connected, bmcu_firmware, bmcu_uid, bmcu_session,
        bmcu_error_flags, bmcu_connected_mask), bmcu_channels (per channel the lane, present
        flag, route, motion, buffer_pct, calibrated flag and strand record), bmcu_operation,
        bmcu_auto_calibration, the rewind_on_unload and lane_change_retract options, the
        lane records (staged_lanes, unretracted_lanes, at_head_lanes, in_tool_lanes),
        merger_measures and need_purge_lanes.

        :param eventtime: reactor event time (unused; Klipper status interface)
        :return dict: the status dict
        """
        response: Dict[str, Any] = super().get_status(eventtime)
        conn = self._conn
        connected = bool(conn is not None and conn.connected)
        status = conn.status if conn is not None else {}
        hello = conn.hello if conn is not None else {}
        response["bmcu_connected"] = connected
        response["bmcu_firmware"] = hello.get("firmware", "")
        response["bmcu_uid"] = hello.get("uid", "")
        response["bmcu_session"] = status.get("session_id", 0)
        response["bmcu_error_flags"] = status.get("error_flags", 0)
        response["bmcu_connected_mask"] = status.get("connected_mask", 0)
        op_channel = status.get("active_op_channel", 0xff)
        op_state = status.get("active_op_state", OP_STATE_IDLE)
        response["bmcu_operation"] = {
            "id": status.get("active_op_id", 0),
            "type": OP_TYPE_NAMES.get(status.get("active_op_type", 0), "none"),
            "channel": op_channel if op_channel < CHANNELS else None,
            "state": OP_STATE_NAMES.get(op_state, "idle"),
            "reason": status.get("active_op_reason", "none"),
            "running": op_state == OP_STATE_RUNNING,
        }
        auto = status.get("auto_calibration", {})
        response["bmcu_auto_calibration"] = {
            "active": bool(auto.get("active", False)),
            "stage": AUTO_CAL_STAGE_NAMES.get(auto.get("stage", 0), "idle"),
            "progress": auto.get("progress", 0),
            "selected_mask": auto.get("selected_mask", 0),
            "done_mask": auto.get("done_mask", 0),
            "state": OP_STATE_NAMES.get(auto.get("state", 0), "idle"),
            "reason": auto.get("reason", "none"),
        }
        response["rewind_on_unload"] = self.rewind_on_unload
        response["lane_change_retract"] = self.lane_change_retract
        response["unretracted_lanes"] = [name for name in self.lanes
                                         if name in self._unretracted]
        response["staged_lanes"] = [name for name in self.lanes if name in self._staged]
        response["at_head_lanes"] = [name for name in self.lanes if name in self._at_head]
        response["in_tool_lanes"] = [name for name in self.lanes if name in self._in_tool]
        response["merger_measures"] = {name: dict(self._merger_measures[name])
                                       for name in self.lanes if name in self._merger_measures}
        response["need_purge_lanes"] = [name for name, lane in self.lanes.items()
                                        if lane.need_purge]
        lanes_by_channel = {channel: name for name, channel in self._slot_map.items()}
        channels = []
        for channel in range(CHANNELS):
            lane_name = lanes_by_channel.get(channel)
            channels.append({
                "index": channel,
                "lane": lane_name,
                "present": conn.channel_present(channel) if conn is not None else False,
                "route": ROUTE_NAMES.get(conn.channel_route(channel), "EMPTY")
                if conn is not None else "EMPTY",
                "motion": MOTION_NAMES.get(conn.channel_motion(channel), "idle")
                if conn is not None else "idle",
                "buffer_pct": conn.channel_buffer_pct(channel) if conn is not None else 0,
                "calibrated": conn.channel_calibrated(channel) if conn is not None else False,
                "strand": self._strand_of(self.lanes[lane_name])
                if lane_name is not None else None,
            })
        response["bmcu_channels"] = channels
        return response

    # Gcode commands
    cmd_AFC_BMCU_STATUS_help = "Show the BMCU's link state and each channel's live status"
    def cmd_AFC_BMCU_STATUS(self, gcmd: GCodeCommand) -> None:
        """
        Query and display the BMCU's status: firmware, session, error flags and connected
        channels, the firmware's active or last operation and its automatic calibration,
        then per channel the lane, filament present, route, motion and buffer position.

        Usage
        -----
        `AFC_BMCU_STATUS UNIT=<unit>`

        Example
        -----
        ```
        AFC_BMCU_STATUS UNIT=BMCU_1
        ```
        """
        conn = self._connected()
        if conn is None:
            gcmd.respond_info(f"BMCU {self.name} not connected ({self.serial_port})")
            return
        try:
            conn.refresh()
        except BMCUError as e:
            gcmd.respond_info(f"BMCU {self.name}: status refresh failed: {e}")
            return
        lanes_by_channel = {channel: name for name, channel in self._slot_map.items()}
        status = conn.status
        op_channel = status.get("active_op_channel", 0xff)
        op_state = status.get("active_op_state", OP_STATE_IDLE)
        auto = status.get("auto_calibration", {})
        lines = [f"BMCU {self.name}: firmware {conn.hello.get('firmware')}, session "
                 f"{status.get('session_id')}, error flags "
                 f"0x{int(status.get('error_flags', 0)):04X}, connected "
                 f"0x{int(status.get('connected_mask', 0)):X}",
                 f"Operation: {'running' if op_state == OP_STATE_RUNNING else 'last'} "
                 f"{OP_TYPE_NAMES.get(status.get('active_op_type', 0), 'none')} id "
                 f"{status.get('active_op_id', 0)} channel "
                 f"{op_channel + 1 if op_channel < CHANNELS else '-'} state "
                 f"{OP_STATE_NAMES.get(op_state, 'idle')} reason "
                 f"{status.get('active_op_reason', 'none')}",
                 f"Auto calibration: {'active' if auto.get('active') else 'inactive'} stage "
                 f"{AUTO_CAL_STAGE_NAMES.get(auto.get('stage', 0), 'idle')} progress "
                 f"{auto.get('progress', 0)}% selected 0x{int(auto.get('selected_mask', 0)):X} "
                 f"done 0x{int(auto.get('done_mask', 0)):X} state "
                 f"{OP_STATE_NAMES.get(auto.get('state', 0), 'idle')} reason "
                 f"{auto.get('reason', 'none')}"]
        for channel in range(CHANNELS):
            lane = lanes_by_channel.get(channel, "-")
            line = (f"Channel {channel + 1} ({lane}): present={conn.channel_present(channel)}"
                    f" route={ROUTE_NAMES.get(conn.channel_route(channel))}"
                    f" motion={MOTION_NAMES.get(conn.channel_motion(channel))}"
                    f" buffer={conn.channel_buffer_pct(channel)}%"
                    f" calibrated={conn.channel_calibrated(channel)}")
            strand = self._strand_of(self.lanes[lane]) if lane in self.lanes else None
            if strand is not None:
                line += f" strand={strand}"
            lines.append(line)
        gcmd.respond_info("\n".join(lines))

    cmd_AFC_BMCU_CALIBRATE_BUFFER_help = ("Start the BMCU's buffer sensor calibration; needs an "
                                          "empty route and no filament detected in the channel")
    def cmd_AFC_BMCU_CALIBRATE_BUFFER(self, gcmd: GCodeCommand) -> None:
        """
        Start the BMCU's buffer sensor calibration for one lane's channel, or for every
        channel when no lane is given, and return. Calibration needs an empty route and no
        filament detected in the channel (BMCU-Klipper). It is hands-on: the console prints
        each step, and each waits about 30 s for the lit buffer to be moved. The result is
        printed when it ends; AFC_BMCU_CALIBRATE_CANCEL cancels it. Refused during a print,
        and nothing is stopped until the channels are known to be empty.

        Usage
        -----
        `AFC_BMCU_CALIBRATE_BUFFER UNIT=<unit> [LANE=<lane>]`

        Example
        -----
        ```
        AFC_BMCU_CALIBRATE_BUFFER UNIT=BMCU_1 LANE=lane1
        ```
        """
        conn = self._connected()
        if conn is None:
            gcmd.respond_info(f"BMCU {self.name} not connected")
            return
        lane_name = gcmd.get("LANE", None)
        mask = 0
        if lane_name is not None:
            lane = self.lanes.get(lane_name)
            if lane is None:
                gcmd.respond_info(f"Lane {lane_name} is not on unit {self.name}")
                return
            mask = 1 << self._channel(lane)
        else:
            for lane in self.lanes.values():
                mask |= 1 << self._channel(lane)
            if mask == 0:
                gcmd.respond_info(f"No lanes on unit {self.name}")
                return
        with contextlib.ExitStack() as stack:
            # The pause on the lane sync stays until the watch ends the calibration.
            stack.enter_context(self._operation())
            try:
                run = self._begin_calibration(conn, mask, lane_name is not None)
            except BMCUError as e:
                gcmd.respond_info(f"BMCU buffer calibration failed: {e}")
                return
            if isinstance(run, str):
                gcmd.respond_info(run)
                return
            gcmd.respond_info(self._calibration_start_text(run.mask))
            run.stack = stack.pop_all()
        self._calibration = run
        reactor = self.afc.reactor
        run.timer = reactor.register_timer(self._calibration_tick,
                                           reactor.monotonic() + CAL_POLL_S)

    cmd_AFC_BMCU_CALIBRATE_CANCEL_help = "Cancel the BMCU's running buffer calibration"
    def cmd_AFC_BMCU_CALIBRATE_CANCEL(self, gcmd: GCodeCommand) -> None:
        """
        Cancel the running buffer calibration. The console prints the result once the BMCU
        has stopped.

        Usage
        -----
        `AFC_BMCU_CALIBRATE_CANCEL UNIT=<unit>`

        Example
        -----
        ```
        AFC_BMCU_CALIBRATE_CANCEL UNIT=BMCU_1
        ```
        """
        conn = self._connected()
        if conn is None:
            gcmd.respond_info(f"BMCU {self.name} not connected")
            return
        if (self._calibration is None
            and not conn.status.get("auto_calibration", {}).get("active")):
            gcmd.respond_info(f"BMCU {self.name} has no active calibration")
            return
        try:
            conn.abort_operation()
        except BMCUError as e:
            gcmd.respond_info(f"BMCU {self.name}: cancel failed: {e}")
            return
        gcmd.respond_info(f"BMCU {self.name} calibration cancel requested")

    cmd_AFC_BMCU_CLEAR_LANE_help = ("Retract a BMCU lane out of the shared path or from its head "
                                    "sensor, then load a lane")
    def cmd_AFC_BMCU_CLEAR_LANE(self, gcmd: GCodeCommand) -> None:
        """
        Clear the lanes that are unloaded but not retracted (their tip sits past the merger
        in the shared path), recorded at the head sensor (AFC_BMCU_SET_LANE_AT_HEAD or a load
        that stopped there) or staged behind the merger, so another lane can load. LANE takes
        one lane or several, comma separated. With the BMCU's motors, or (MANUAL=1) by only
        recording that the lanes were pulled back by hand. Either way every record of the
        lane is cleared, the lane stays in the unit for AFC (loaded_to_hub) and the BMCU's
        route for it is EMPTY. A BMCU retract whose pull ended without reaching the channel
        switch fails and leaves the lane unretracted. A lane in the nozzle is
        refused: it is set loaded and unloaded through AFC. ALWAYS=1 also sets
        lane_change_retract to unit in the unit's config. When LOAD is given that lane is
        loaded afterwards with TOOL_LOAD. Run from the lane change prompt.

        Usage
        -------
        `AFC_BMCU_CLEAR_LANE UNIT=<unit> LANE=<lane>[,<lane>] [LOAD=<lane>] [ALWAYS=<0|1>]
        [MANUAL=<0|1>]`

        Example
        -------
        ```
        AFC_BMCU_CLEAR_LANE UNIT=BMCU_1 LANE=lane1 LOAD=lane2
        ```
        """
        names = [name.strip() for name in str(gcmd.get("LANE", "")).split(",") if name.strip()]
        if not names:
            gcmd.respond_info(f"BMCU {self.name}: LANE needs at least one lane")
            return
        lanes = []
        for name in names:
            lane = self.lanes.get(name)
            if lane is None:
                gcmd.respond_info(f"Lane {name} is not on unit {self.name}")
                return
            if lane.tool_loaded:
                gcmd.respond_info(f"BMCU {self.name}: {lane.name} is loaded in the toolhead, "
                                  "run TOOL_UNLOAD first")
                return
            if lane.name in self._in_tool:
                gcmd.respond_info(f"{lane.name} is in the nozzle: SET_LANE_LOADED "
                                  f"LANE={lane.name} then TOOL_UNLOAD LANE={lane.name}")
                return
            conn = self._connected()
            occupied = (conn is not None
                        and conn.channel_route(self._channel(lane)) in (ROUTE_LOADED,
                                                                        ROUTE_UNCERTAIN))
            if (self._strand_of(lane) is None
                and not occupied):
                gcmd.respond_info(f"BMCU {self.name}: {lane.name} has no tip past the merger "
                                  "to retract")
                return
            lanes.append(lane)
        load_name = gcmd.get("LOAD", None)
        if (load_name is not None
            and load_name not in self.afc.lanes):
            gcmd.respond_info(f"Lane {load_name} to load is not a lane")
            return
        manual = bool(gcmd.get_int("MANUAL", 0))
        if manual:
            for lane in lanes:
                # BMCU_ROUTE_CONFIRM STATE=PARKED reads the head's sensor expecting it clear
                # (require_entry_sensor_snapshot, manager.py 18370-18375).
                if (self._has_toolhead_sensor(lane)
                    and lane.get_toolhead_pre_sensor_state()):
                    gcmd.respond_info(f"BMCU {self.name}: the head sensor of "
                                      f"{lane.extruder_obj.name} still reads filament, "
                                      f"{lane.name} is not pulled back")
                    return
        # The prompt closes as soon as a button is taken, before any filament moves: the
        # retract takes a while, and a prompt left open through it (or after a failure) asks
        # to be clicked again.
        AFCprompt(gcmd, self.logger).p_end()
        # Saved before the retract, so "always" holds even when this retract fails.
        if gcmd.get_int("ALWAYS", 0):
            self.lane_change_retract = "unit"
            self.afc.function.ConfigRewrite(f"AFC_BMCU {self.name}", "lane_change_retract",
                                            "unit", "\n lane_change_retract: unit")
        if manual:
            with self._operation():
                for lane in lanes:
                    self._clear_records(lane)
                    lane.loaded_to_hub = True
                    self._set_hub_state(lane)
                    self._mark_strand_unloaded(lane)
                    self.logger.info(f"BMCU {self.name}: {lane.name} recorded as pulled back "
                                     "by hand")
            self.afc.save_vars()
        else:
            conn = self._connected()
            if conn is None:
                gcmd.respond_info(f"BMCU {self.name} not connected")
                return
            with self._operation():
                for lane in lanes:
                    message = self._retract_lane(conn, lane)
                    if message is not None:
                        self.logger.error(message)
                        return
        if load_name is not None:
            self.afc.run_script(f"TOOL_LOAD LANE={load_name}", gcmd)

    cmd_AFC_BMCU_SET_LANE_AT_HEAD_help = ("Record that a lane's filament is at its head sensor, so "
                                          "its next load finishes from the head")
    def cmd_AFC_BMCU_SET_LANE_AT_HEAD(self, gcmd: GCodeCommand) -> None:
        """
        Record that a lane's filament is at its head sensor, short of the extruder, so its
        next load skips the BMCU feed and finishes from the head. The BMCU's route for the
        lane is committed LOADED with its motion idle: the strand fills the route but the
        channel does not follow the extruder. Refused when the channel detects no filament
        or another lane already holds the same extruder. A lane AFC has in the toolhead is
        set unloaded first.

        Usage
        -------
        `AFC_BMCU_SET_LANE_AT_HEAD LANE=<lane>`

        Example
        -------
        ```
        AFC_BMCU_SET_LANE_AT_HEAD LANE=lane1
        ```
        """
        lane = self.lanes[gcmd.get("LANE")]
        conn = self._connected()
        if conn is None:
            gcmd.respond_info(f"BMCU {self.name} not connected")
            return
        if not conn.channel_present(self._channel(lane)):
            gcmd.respond_info(f"{lane.name}: no filament detected in its BMCU channel")
            return
        holders = self._head_holders(lane)
        if holders:
            gcmd.respond_info(f"{holders[0]} already holds {lane.extruder_obj.name}; unload it "
                              "first")
            return
        if lane.tool_loaded:
            lane.set_tool_unloaded(gcmd=gcmd)
        self._set_strand(lane, "at_head")
        lane.loaded_to_hub = True
        self._set_hub_state(lane)
        self.afc.save_vars()
        with self._operation():
            self._mark_strand_loaded(lane)
        self._console(f"{lane.name} recorded at the head sensor of {lane.extruder_obj.name}; "
                      "its next load finishes from the head")

    cmd_AFC_BMCU_SET_MERGER_DIST_help = ("Set a BMCU lane's dist_hub, the mm from the BMCU to the "
                                         "merger, by hand")
    def cmd_AFC_BMCU_SET_MERGER_DIST(self, gcmd: GCodeCommand) -> None:
        """
        Set a lane's dist_hub, the distance from the BMCU to the merger in mm, and save it to
        the config. Run it after CALIBRATE_AFC LANE= could not identify the merger. When
        that run measured the route to the head sensor it is kept with the distance for the
        other lanes to compare against. A lane with its tip at the channel switch and no
        record is then staged behind the merger.

        Usage
        -------
        `AFC_BMCU_SET_MERGER_DIST LANE=<lane> DISTANCE=<mm>`

        Example
        -------
        ```
        AFC_BMCU_SET_MERGER_DIST LANE=lane1 DISTANCE=812
        ```
        """
        lane = self.lanes[gcmd.get("LANE")]
        distance = gcmd.get_float("DISTANCE")
        if distance <= 0.0:
            gcmd.respond_info(f"{lane.name}: DISTANCE must be more than 0 (mm from the BMCU "
                              "to the merger)")
            return
        cal = self._save_dist_hub(lane, distance, self._measured_routes.pop(lane.name, None))
        conn = self._connected()
        if (conn is not None
            and conn.channel_present(self._channel(lane))):
            self.prep_post_load(lane, gcmd=gcmd)
        self._console(f"{lane.name} dist_hub: {cal} mm (set by hand)")

    cmd_AFC_BMCU_STOP_help = "Stop every BMCU channel and clear its errors"
    def cmd_AFC_BMCU_STOP(self, gcmd: GCodeCommand) -> None:
        """
        Stop all motion and operations on the BMCU, then clear its latched errors.

        Usage
        -----
        `AFC_BMCU_STOP UNIT=<unit> [RESET=<0|1>]`

        Example
        -----
        ```
        AFC_BMCU_STOP UNIT=BMCU_1
        ```
        """
        conn = self._connected()
        if conn is None:
            gcmd.respond_info(f"BMCU {self.name} not connected")
            return
        reset = gcmd.get_int("RESET", 1)
        try:
            conn.stop_all()
            if reset:
                conn.reset_error()
        except BMCUError as e:
            gcmd.respond_info(f"BMCU {self.name}: stop failed: {e}")
            return
        gcmd.respond_info(f"BMCU {self.name}: stopped" + (", errors cleared" if reset else ""))


def load_config_prefix(config: ConfigWrapper) -> afcBMCU:
    """
    Klipper entry point: construct the BMCU unit from a config section.

    :param config: ConfigWrapper for the `[AFC_BMCU ...]` section
    :return afcBMCU: the configured unit
    """
    return afcBMCU(config)
