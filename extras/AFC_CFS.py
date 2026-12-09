# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# Creality CFS support originally written by Mikeinredding (with AI assistance) and
# Jean-Claude Van Code (Claude, Anthropic's AI).
# Idea and support from Pellcorp and the incredible SimpleAF community.
# Protocol details from tomaspakosta/k1c-cfs-klipper (GNU GPLv3).

# Creality CFS (Color Filament System) unit.
#
# The CFS is a closed box: it moves filament itself and reports its own
# sensors over RS-485 (a CH340 USB adapter is built into its cable). Klipper
# never drives a CFS motor directly. This unit:
#   - owns the serial link to one box (non-blocking, reactor-driven),
#   - polls the box and mirrors per-slot filament presence into AFC lanes,
#   - runs tool load/unload for its lanes. Lanes are plain [AFC_lane]
#     sections (unit: <name>:<1-4>); this unit sets their custom load/unload
#     commands, so Mainsail/Fluidd/GrumpyScreen see them as ordinary lanes.
#
# Tested on a K1 with one box and a K1 Max with two boxes on one chain.
from __future__ import annotations

import errno
import json
import os
import queue
import struct
import sys
import termios
import threading
import time
import traceback
from enum import Enum
from typing import TYPE_CHECKING, Any, Callable, Dict, List, NamedTuple, Optional, Set, Tuple

import configfile

if TYPE_CHECKING:
    from configfile import ConfigWrapper
    from gcode import GCodeCommand
    from extras.AFC_utils import AFCGcmd
    from extras.AFC_lane import (AFCHomingPoints, AFCLane, AssistActive, MoveDirection,
                                 SpeedMode)

CONFIG_ERROR = getattr(configfile, "error", Exception)

try:
    from extras.AFC_utils import ERROR_STR
except Exception:
    error_str = f"Error when trying to import AFC_utils.ERROR_STR\n{traceback.format_exc()}"
    raise CONFIG_ERROR(error_str)

try:
    from extras.AFC_unit import afcUnit
except Exception:
    error_str = ERROR_STR.format(import_lib="AFC_unit", trace=traceback.format_exc())
    raise CONFIG_ERROR(error_str)

try:
    from extras.AFC_lane import AFCLaneState, AFCMoveWarning
except Exception:
    error_str = ERROR_STR.format(import_lib="AFC_lane", trace=traceback.format_exc())
    raise CONFIG_ERROR(error_str)

try:
    from extras.temperature_afc import register_on_heaters
except Exception:
    error_str = ERROR_STR.format(import_lib="temperature_afc", trace=traceback.format_exc())
    raise CONFIG_ERROR(error_str)

try:
    from extras.AFC_respond import AFCprompt
except Exception:
    error_str = ERROR_STR.format(import_lib="AFC_respond", trace=traceback.format_exc())
    raise CONFIG_ERROR(error_str)



# Wire protocol
#
# Framing, CRC8, function codes and payload helpers. Plain Python, no Klipper
# imports. The rest of this file refers to these as P.<name>.
#
# Protocol knowledge comes from the community reverse-engineering work of:
#   - tomaspakosta/k1c-cfs-klipper   (hardware-validated client, PROTOCOL.md)
#   - ityshchenko/klipper-cfs        (CRC8/framing + real captured traffic)
#   - gitstonelabs/creality-cfs-klipper, FrederickAlt's K1 CFS docs,
#     fake-name/cfs-reverse-engineering, Jacob10383/k2-plus-custom-firmware
# All GPL-3.0, same as this project.

DEFAULT_BAUD = 230400

FRAME_HEAD = 0xF7
# Request "status" byte: 0xFF for normal box functions, 0x00 for the
# auto-addressing family (0xA0-0xA3).
REQ_STATUS_NORMAL = 0xFF
REQ_STATUS_ADDRESSING = 0x00

BROADCAST_BOXES = 0xFE
BROADCAST_ALL = 0xFF

# Function codes (numbering validated against real hardware by tomaspakosta).
GET_RFID = 0x02
GET_REMAIN_LEN = 0x03
SET_BOX_MODE = 0x04
GET_BUFFER_STATE = 0x05
CTRL_CONNECTION_MOTOR_ACTION = 0x07
GET_FILAMENT_SENSOR_STATE = 0x08
GET_BOX_STATE = 0x0A
SET_PRE_LOADING = 0x0D
GET_MEASURING_WHEEL = 0x0E
TIGHTEN_UP_ENABLE = 0x0F
EXTRUDE_PROCESS = 0x10
RETRUDE_PROCESS = 0x11
GET_VERSION_SN = 0x14
GET_HARDWARE_STATUS = 0x15
MOVE_DISTANCE = 0x31
CMD_SET_SLAVE_ADDR = 0xA0
CMD_GET_SLAVE_INFO = 0xA1
CMD_ONLINE_CHECK = 0xA2
CMD_GET_ADDR_TABLE = 0xA3

FN_NAMES = {
    GET_RFID: "GET_RFID",
    GET_REMAIN_LEN: "GET_REMAIN_LEN",
    SET_BOX_MODE: "SET_BOX_MODE",
    GET_BUFFER_STATE: "GET_BUFFER_STATE",
    CTRL_CONNECTION_MOTOR_ACTION: "CTRL_CONNECTION_MOTOR_ACTION",
    GET_FILAMENT_SENSOR_STATE: "GET_FILAMENT_SENSOR_STATE",
    GET_BOX_STATE: "GET_BOX_STATE",
    SET_PRE_LOADING: "SET_PRE_LOADING",
    GET_MEASURING_WHEEL: "GET_MEASURING_WHEEL",
    TIGHTEN_UP_ENABLE: "TIGHTEN_UP_ENABLE",
    EXTRUDE_PROCESS: "EXTRUDE_PROCESS",
    RETRUDE_PROCESS: "RETRUDE_PROCESS",
    GET_VERSION_SN: "GET_VERSION_SN",
    GET_HARDWARE_STATUS: "GET_HARDWARE_STATUS",
    MOVE_DISTANCE: "MOVE_DISTANCE",
    CMD_SET_SLAVE_ADDR: "CMD_SET_SLAVE_ADDR",
    CMD_GET_SLAVE_INFO: "CMD_GET_SLAVE_INFO",
    CMD_ONLINE_CHECK: "CMD_ONLINE_CHECK",
    CMD_GET_ADDR_TABLE: "CMD_GET_ADDR_TABLE",
}

# Response status codes actually observed on hardware (not exhaustive).
ST_OK = 0x00
ST_PARAMS_ERR = 0x01
ST_CRC_ERR = 0x02
ST_STATE_ERR = 0x03
ST_LENGTH_ERR = 0x04
ST_EXTRUDE_ERR4 = 0x08
ST_EXTRUDE_ERR8 = 0x0C
ST_EXTRUDE_ERR10 = 0x0D
ST_RETRUDE_DONE = 0x12  # treated as "retrude finished" by the stock firmware's recovery path
ST_RETRUDE_ERR2 = 0x13
ST_RETRUDE_ERR7 = 0x1A
ST_UPDATE_STATE = 0x30  # informational, not an error

STATUS_NAMES = {
    ST_OK: "OK",
    ST_PARAMS_ERR: "PARAMS_ERR",
    ST_CRC_ERR: "CRC_ERR",
    ST_STATE_ERR: "STATE_ERR",
    ST_LENGTH_ERR: "LENGTH_ERR",
    ST_EXTRUDE_ERR4: "EXTRUDE_ERR4",
    ST_EXTRUDE_ERR8: "EXTRUDE_ERR8",
    ST_EXTRUDE_ERR10: "EXTRUDE_ERR10",
    ST_RETRUDE_DONE: "RETRUDE_DONE",
    ST_RETRUDE_ERR2: "RETRUDE_ERR2",
    ST_RETRUDE_ERR7: "RETRUDE_ERR7",
    ST_UPDATE_STATE: "UPDATE_STATE",
}

# SET_BOX_MODE mode byte
MODE_PRINT = 0x00
MODE_IDLE = 0x01

# CTRL_CONNECTION_MOTOR_ACTION action byte
CONN_STOP = 0x00
CONN_EXTRUDE = 0x01
CONN_RETRUDE = 0x02

# SET_PRE_LOADING action byte
# GET_BOX_STATE data[3]: 0x02 while a slot is in print mode (SET_BOX_MODE
# [slot][PRINT]), 0x00 in feed/change mode
BOX_STATE_PRINT_LOCKED = 0x02

PRELOAD_CLOSE = 0x00
PRELOAD_OPEN = 0x01
PRELOAD_RUN = 0x02
PRELOAD_TIGHT = 0x03

# GET_FILAMENT_SENSOR_STATE banks
SENSOR_BANK_MATERIAL = 0x00
SENSOR_BANK_CONNECTIONS = 0x01

# GET_BUFFER_STATE values
BUFFER_MIDDLE = 0x00
BUFFER_FULL = 0x01
BUFFER_EMPTY = 0x02

class TagReadBlocker(str, Enum):
    """Why a tag read has to wait (tag_read_blocker); the value is shown to the user."""
    PRINTING      = "a print is running"
    OFFLINE       = "box offline"
    BUSY          = "box busy"
    LOADED        = "lane is loaded"
    OTHER_LOADED  = "another slot of this box is loaded"
    EMPTY         = "slot is empty"


# Blockers that won't clear on their own: the queued read is dropped, not retried
BLOCKS_FOR_GOOD = (TagReadBlocker.EMPTY, TagReadBlocker.LOADED)

DISCOVERY_ROUNDS = 8   # two per possible box: room to resend an address whose ack was lost

# Slot bits, physical left-to-right. AFC lane index 1..4 maps to A..D.
SLOT_BITS = (0x01, 0x02, 0x04, 0x08)
SLOT_LETTERS = ("A", "B", "C", "D")
SLOT_ALL = 0x0F

# Upper bound on a sane length byte. Real frames seen are < 0x20; anything
# huge means we've lost sync and should resync on the next 0xF7.
MAX_LENGTH = 0x80


class Frame(NamedTuple):
    addr: int
    status: int
    fn: int
    data: bytes

    @property
    def ok(self) -> bool:
        """
        Whether the box answered with status OK.

        :return bool: True for ST_OK
        """
        return self.status == ST_OK

    def status_name(self) -> str:
        """
        Readable name of this frame's status byte.

        :return str: status name
        """
        return status_name(self.status)

    def hex(self) -> str:
        """
        The whole frame as hex, for logs and traces.

        :return str: hex string
        """
        return encode_frame(self.addr, self.status, self.fn, self.data).hex()


def status_name(code: Optional[int]) -> str:
    """
    Readable name of a status byte.

    :param code: status byte, or None for no reply
    :return str: status name, NO_REPLY for None or 0x.. for unknown codes
    """
    if code is None:
        return "NO_REPLY"
    return STATUS_NAMES.get(code, f"0x{code:02X}")


def fn_name(fn: int) -> str:
    """
    Readable name of a function code.

    :param fn: function code
    :return str: function name, or 0x.. for unknown codes
    """
    return FN_NAMES.get(fn, f"0x{fn:02X}")


def crc8(data: bytes) -> int:
    """
    CRC-8, polynomial 0x07, no init/xorout.

    :param data: bytes to checksum
    :return int: CRC-8 of data
    """
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) if crc & 0x80 else (crc << 1)
            crc &= 0xFF
    return crc


def encode_frame(addr: int, status: int, fn: int, data: bytes = b"") -> bytes:
    """
    head(0xF7) addr len status fn data... crc8

    len counts status + fn + data + crc. The CRC covers len..data.

    :param addr: box address (1-4, or a broadcast address)
    :param status: request status byte (normal or addressing)
    :param fn: function code
    :param data: payload bytes
    :return bytes: the complete frame
    """
    data = bytes(data)
    length = 3 + len(data)
    body = bytes([length, status & 0xFF, fn & 0xFF]) + data
    return bytes([FRAME_HEAD, addr & 0xFF]) + body + bytes([crc8(body)])


class FrameParser:
    """
    Incremental parser for the RX byte stream. Feed it whatever the serial
    port produced; it returns every complete, CRC-valid frame and silently
    resyncs past garbage. Bad-CRC frames are counted, not returned.
    """

    def __init__(self) -> None:
        """
        Start with an empty buffer.
        """
        self._buf = bytearray()
        self.crc_errors = 0
        self.discarded_bytes = 0

    def reset(self) -> None:
        """
        Drop any partial frame, e.g. after reopening the port.
        """
        self._buf.clear()

    def feed(self, chunk: bytes) -> List[Frame]:
        """
        Add received bytes and return every complete frame in them. Skips garbage before a frame
        head and counts frames with a bad CRC.

        :param chunk: bytes read from the port
        :return List[Frame]: frames completed by this chunk
        """
        self._buf.extend(chunk)
        frames: List[Frame] = []
        buf = self._buf
        while True:
            head = buf.find(FRAME_HEAD)
            if head < 0:
                self.discarded_bytes += len(buf)
                buf.clear()
                break
            if head > 0:
                self.discarded_bytes += head
                del buf[:head]
            if len(buf) < 3:
                break
            length = buf[2]
            if (length < 3
                or length > MAX_LENGTH):
                # Not a real header, skip this 0xF7 and look for the next one
                self.discarded_bytes += 1
                del buf[0]
                continue
            total = 3 + length
            if len(buf) < total:
                break
            raw = bytes(buf[:total])
            if crc8(raw[2:-1]) != raw[-1]:
                self.crc_errors += 1
                self.discarded_bytes += 1
                del buf[0]
                continue
            del buf[:total]
            frames.append(Frame(addr=raw[1], status=raw[3], fn=raw[4], data=raw[5:-1]))
        return frames


def decode_float_be(data: bytes) -> Optional[float]:
    """
    Measuring wheel / stage-5 telemetry: 4-byte big-endian IEEE-754 float.

    :param data: payload starting with the float
    :return Optional[float]: the value, or None if data is too short
    """
    if len(data) < 4:
        return None
    return float(struct.unpack(">f", bytes(data[:4]))[0])


def slot_bit(index: int) -> int:
    """
    AFC lane index (1..4) -> CFS slot bit.

    :param index: lane index on the unit, 1-4
    :return int: slot bit (0x01, 0x02, 0x04 or 0x08)
    """
    if (index < 1
        or index > 4):
        error_str = f"CFS slot index must be 1-4, got {index}"
        raise ValueError(error_str)
    return SLOT_BITS[index - 1]


def slot_letter(index: int) -> str:
    """
    Slot letter A-D for a lane index.

    :param index: lane index, 1-4
    :return str: slot letter
    """
    return SLOT_LETTERS[index - 1]


def bits_to_slots(mask: int) -> List[int]:
    """
    Bitmask -> list of 1-based slot indices.

    :param mask: slot bitmask
    :return List[int]: slot indices, 1-4
    """
    return [i + 1 for i, bit in enumerate(SLOT_BITS) if mask & bit]


def decode_ascii(data: bytes) -> Optional[str]:
    """
    Decode an ASCII payload, dropping NUL padding.

    :param data: payload bytes
    :return Optional[str]: the text, or None if it isn't ASCII
    """
    try:
        return bytes(data).decode("ascii").strip("\x00")
    except UnicodeDecodeError:
        return None


# RFID tags (GET_RFID)
# The box answers GET_RFID [slot_bits] with ASCII "<letter>:<record>;" per
# slot, "<letter>:unknown;" when it has no tag for it. The record is Creality's
# 40-character tag format (community documented, verified on a real tag):
#   date 5 | vendor 4 | batch 2 | filament id 6 ('1' + 5-digit material code)
#   | color 7 ('0' + RRGGBB) | length 4 | serial 6 | reserved 6
# Jacob10383's K2 firmware treats an integer > 1 in "reserved" as a Spoolman
# spool ID; tag writers can put one there.

RFID_RECORD_LEN = 40

# Length code -> spool weight in grams
RFID_LENGTH_GRAMS = {"0330": 1000, "0247": 750, "0198": 600, "0165": 500, "0082": 250}

# Creality material codes -> AFC material. Only codes checked against a real
# tag or the published catalogue; add others with rfid_materials.
RFID_MATERIALS = {
    "00001": "PLA",      # Generic PLA
    "00002": "PLA",      # Generic PLA-Silk
    "01001": "PLA",      # Hyper PLA
}


def parse_rfid_reply(data: bytes) -> Dict[int, Optional[str]]:
    """
    GET_RFID reply -> {slot index (1-4): 40-char record, or None if unknown}.

    :param data: GET_RFID reply payload
    :return Dict[int, Optional[str]]: tag record per slot index
    """
    text = decode_ascii(data) or ""
    result: Dict[int, Optional[str]] = {}
    for part in text.split(";"):
        part = part.strip()
        if (len(part) < 2
            or part[1] != ":"
            or part[0] not in SLOT_LETTERS):
            continue
        index = SLOT_LETTERS.index(part[0]) + 1
        record = part[2:]
        result[index] = record if len(record) == RFID_RECORD_LEN and record.isalnum() else None
    return result


def decode_rfid_record(record: str, materials: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """
    Split a 40-character tag record into its fields.

    :param record: 40-character tag record
    :param materials: extra material codes on top of RFID_MATERIALS
    :return Dict[str, Any]: the record's fields, with material, color, weight and spool_id decoded
    """
    if len(record) != RFID_RECORD_LEN:
        error_str = f"RFID record must be {RFID_RECORD_LEN} characters"
        raise ValueError(error_str)
    table = dict(RFID_MATERIALS)
    table.update(materials or {})
    material_code = record[12:17]
    color = record[18:24].upper()
    reserved = record[34:40]
    spool_id = int(reserved) if reserved.isdigit() and int(reserved) > 1 else None
    return {
        "record": record,
        "date": record[0:5],
        "vendor": record[5:9],
        "batch": record[9:11],
        "material_code": material_code,
        "material": table.get(material_code),
        "color": color if all(c in "0123456789ABCDEF" for c in color) else None,
        "length_code": record[24:28],
        "weight": RFID_LENGTH_GRAMS.get(record[24:28]),
        "serial": record[28:34],
        "spool_id": spool_id,
    }


# The protocol names above, as P.<name>
P = sys.modules[__name__]


class CFSTrace:
    """
    Optional JSON-lines trace of everything the unit does with the box: every
    frame sent and received (with reply latency), timeouts, connection
    changes, and load/unload/cut events with timings. Used to debug and tune
    the integration from real prints (cfs_trace_summary.py in
    github.com/mikeinredding/afc-creality-cfs summarizes one).

    Writes happen on a background thread so a slow SD/eMMC write can never
    stall Klipper's reactor; the reactor side only appends to a bounded queue.
    The file rotates at max_bytes, keeping `backups` older copies.
    """

    QUEUE_SIZE = 20000

    def __init__(self, path: Optional[str], max_bytes: int, backups: int,
                 logger: Any) -> None:
        """
        Set up a trace file; nothing is written until start().

        :param path: trace file, or None for no trace
        :param max_bytes: size at which the file is rotated
        :param backups: rotated copies to keep
        :param logger: AFC logger for problems with the file
        """
        self.path = os.path.expanduser(path) if path else None
        self.max_bytes = max_bytes
        self.backups = backups
        self.logger = logger
        self.enabled = False
        self.dropped = 0
        self.written = 0
        self.last_error: Optional[str] = None
        self._queue: "queue.Queue[Optional[str]]" = queue.Queue(maxsize=self.QUEUE_SIZE)
        self._thread: Optional[threading.Thread] = None
        self._t0 = time.monotonic()

    def start(self) -> bool:
        """
        Open the file and start the writer thread.

        :return bool: True if recording
        """
        if not self.path:
            return False
        if (self._thread is None
            or not self._thread.is_alive()):
            self._thread = threading.Thread(target=self._run, name="cfs-trace", daemon=True)
            self._thread.start()
        self.enabled = True
        return True

    def stop(self, timeout: float = 2.0) -> None:
        """
        Stop the writer thread after it has written what is queued.

        :param timeout: seconds to wait for the writer
        """
        self.enabled = False
        if (self._thread is not None
            and self._thread.is_alive()):
            try:
                self._queue.put(None, timeout=timeout)
            except queue.Full:
                pass
            self._thread.join(timeout)
        self._thread = None

    def event(self, ev: str, **fields: Any) -> None:
        """
        Record one event. Cheap and non-blocking; safe from the reactor.

        :param ev: event name
        :param fields: event fields
        """
        if not self.enabled:
            return
        now = time.time()
        record = {"ts": round(now, 4), "t": round(time.monotonic() - self._t0, 4), "ev": ev}
        record.update(fields)
        try:
            line = json.dumps(record, separators=(",", ":"), default=str)
            self._queue.put_nowait(line)
        except queue.Full:
            self.dropped += 1
        except (TypeError, ValueError):
            self.dropped += 1

    # Writer thread

    def _open(self) -> Any:
        """
        Open the trace file for appending, creating its folder.

        :return Any: the open file
        """
        path = self.path or ""
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        handle = open(path, "a", encoding="utf-8")
        self._size = os.path.getsize(path)
        return handle

    def _rotate(self, handle: Any) -> Any:
        """
        Rotate the trace file once it has grown past max_bytes.

        :param handle: currently open file
        :return Any: the new open file
        """
        handle.close()
        path = self.path or ""
        for i in range(self.backups, 0, -1):
            src = path if i == 1 else f"{path}.{i - 1}"
            dst = f"{path}.{i}"
            if os.path.exists(src):
                os.replace(src, dst)
        if (self.backups == 0
            and os.path.exists(path)):
            os.remove(path)
        return self._open()

    def _run(self) -> None:
        """
        Writer thread: write queued events until stopped.
        """
        try:
            handle = self._open()
        except OSError as e:
            self.last_error = f"cannot open trace file: {e}"
            self.enabled = False
            return
        try:
            while True:
                line = self._queue.get()
                if line is None:
                    break
                handle.write(line + "\n")
                self.written += 1
                self._size += len(line.encode("utf-8")) + 1
                if self._size >= self.max_bytes:
                    handle = self._rotate(handle)
                elif self._queue.empty():
                    handle.flush()
        except OSError as e:
            self.last_error = f"trace write failed: {e}"
            self.enabled = False
        finally:
            try:
                handle.flush()
                handle.close()
            except Exception:
                pass


class CFSTransport:
    """
    Reactor-safe request/response link to a CFS box.

    Nothing here blocks the reactor: the port is opened O_NONBLOCK, received
    bytes arrive through reactor.register_fd(), and request() waits on a
    reactor completion. It must be called from a greenlet that may pause
    (gcode handlers and timer callbacks both qualify).
    """

    def __init__(self, reactor: Any, path: str, baud: int, logger: Any,
                 name: str, debug: bool = False) -> None:
        """
        Set up the link; the port opens on first use.

        :param reactor: Klipper reactor
        :param path: serial device path
        :param baud: baud rate
        :param logger: AFC logger
        :param name: name used in log messages
        :param debug: log every frame
        """
        self.reactor = reactor
        self.path = path
        self.baud = baud
        self.logger = logger
        self.name = name
        self.debug = debug

        self.fd: Optional[int] = None
        self._fd_handle = None
        self._parser = P.FrameParser()
        self._mutex = reactor.mutex()
        self._pending: Optional[Dict[str, Any]] = None
        self.last_error: Optional[str] = None
        self.tx_count = 0
        self.rx_count = 0
        self.timeouts = 0
        self.trace: Optional[CFSTrace] = None
        self._traced_crc_errors = 0
        # The box handles one command at a time and answers motor commands
        # only once the motion finishes. Requests that timed out are still
        # being processed; their replies arrive late. Count them and wait for
        # them before sending anything else, so nothing queues up behind a
        # busy box and a late reply can't be taken as the answer to a newer
        # request.
        self.resync_timeout = 15.0
        self._outstanding = 0
        self._drain: Optional[Any] = None

    def _trace(self, ev: str, **fields: Any) -> None:
        """
        Record a trace event if a trace is attached.

        :param ev: event name
        :param fields: event fields
        """
        if self.trace is not None:
            self.trace.event(ev, **fields)

    # Port management

    @property
    def is_open(self) -> bool:
        """
        Whether the serial port is open.

        :return bool: True if open
        """
        return self.fd is not None

    def open(self) -> bool:
        """
        Open the serial port raw at the configured baud rate and register it with the reactor.

        :return bool: True if the port is open
        """
        if self.fd is not None:
            return True
        baud_const = getattr(termios, f"B{self.baud}", None)
        if baud_const is None:
            self.last_error = f"unsupported baud {self.baud}"
            return False
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        except OSError as e:
            self.last_error = f"open {self.path} failed: {e}"
            self._trace("port_error", error=self.last_error)
            return False
        try:
            attrs = termios.tcgetattr(fd)
            attrs[0] = 0                                    # iflag: raw
            attrs[1] = 0                                    # oflag: raw
            cflag = attrs[2]
            cflag &= ~(termios.PARENB | termios.CSTOPB | termios.CSIZE)
            cflag &= ~getattr(termios, "CRTSCTS", 0)
            cflag |= termios.CS8 | termios.CREAD | termios.CLOCAL
            attrs[2] = cflag
            attrs[3] = 0                                    # lflag: raw
            attrs[4] = baud_const                           # ispeed
            attrs[5] = baud_const                           # ospeed
            attrs[6][termios.VMIN] = 0
            attrs[6][termios.VTIME] = 0
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
            termios.tcflush(fd, termios.TCIOFLUSH)
        except termios.error as e:
            # A pty used for testing may reject some attributes; that's fine.
            self.logger.debug(f"{self.name}: termios setup warning: {e}")
        self.fd = fd
        self._parser.reset()
        self._fd_handle = self.reactor.register_fd(fd, self._on_readable)
        self.last_error = None
        self._trace("port_open", path=self.path, baud=self.baud)
        return True

    def close(self) -> None:
        """
        Close the port and complete any waiting request with no reply.
        """
        if self._fd_handle is not None:
            try:
                self.reactor.unregister_fd(self._fd_handle)
            except Exception:
                pass
            self._fd_handle = None
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        pending = self._pending
        if (pending is not None
            and not pending["completion"].test()):
            pending["completion"].complete(None)
        self._outstanding = 0
        if (self._drain is not None
            and not self._drain.test()):
            self._drain.complete(False)

    # I/O

    def _on_readable(self, eventtime: float) -> None:
        """
        Reactor callback: read what arrived and hand each frame to the waiting request.

        :param eventtime: reactor time
        """
        if self.fd is None:
            return
        chunks = []
        while True:
            try:
                chunk = os.read(self.fd, 4096)
            except OSError as e:
                if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                # Device went away (USB unplugged, box powered off)
                self.last_error = f"read error: {e}"
                self.logger.warning(f"{self.name}: serial {self.last_error}")
                self._trace("port_error", error=self.last_error)
                self.close()
                return
            if not chunk:
                break
            chunks.append(chunk)
        if not chunks:
            return
        for frame in self._parser.feed(b"".join(chunks)):
            self.rx_count += 1
            if self.debug:
                self.logger.debug(f"{self.name}: RX {P.fn_name(frame.fn)} "
                                  f"{frame.status_name()} {frame.data.hex()}")
            pending = self._pending
            if pending is not None and frame.fn == pending["fn"] \
                    and (pending["addr"] == P.BROADCAST_BOXES or frame.addr == pending["addr"]) \
                    and not pending["completion"].test():
                if not pending["quiet"]:
                    self._trace("rx", fn=P.fn_name(frame.fn), addr=frame.addr,
                                st=frame.status_name(), data=frame.data.hex(),
                                ms=round((self.reactor.monotonic() - pending["sent"]) * 1000, 1))
                pending["completion"].complete(frame)
            elif self._outstanding > 0:
                # Reply to a request we had already given up on
                self._outstanding -= 1
                self._trace("late_reply", fn=P.fn_name(frame.fn), addr=frame.addr,
                            st=frame.status_name(), data=frame.data.hex(),
                            still_outstanding=self._outstanding)
                if self._outstanding == 0 and self._drain is not None \
                        and not self._drain.test():
                    self._drain.complete(True)
            else:
                self._trace("rx_unsolicited", fn=P.fn_name(frame.fn), addr=frame.addr,
                            st=frame.status_name(), data=frame.data.hex())
                if self.debug:
                    self.logger.debug(f"{self.name}: unsolicited frame {frame.hex()}")
        if self._parser.crc_errors != self._traced_crc_errors:
            self._trace("crc_error", total=self._parser.crc_errors,
                        new=self._parser.crc_errors - self._traced_crc_errors)
            self._traced_crc_errors = self._parser.crc_errors

    def _write_all(self, data: bytes) -> bool:
        """
        Write a frame, pausing cooperatively while the port is busy.

        :param data: frame bytes
        :return bool: True if everything was written
        """
        view = memoryview(data)
        deadline = self.reactor.monotonic() + 0.5
        while view:
            if self.fd is None:
                return False
            try:
                written = os.write(self.fd, view)
                view = view[written:]
            except OSError as e:
                if e.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                    self.last_error = f"write error: {e}"
                    self.close()
                    return False
                now = self.reactor.monotonic()
                if now > deadline:
                    self.last_error = "write timeout"
                    return False
                self.reactor.pause(now + 0.002)
        return True

    def request(self, addr: int, fn: int, data: bytes = b"",
                status: int = P.REQ_STATUS_NORMAL, timeout: float = 1.0,
                retries: int = 1, motor: bool = False,
                quiet: bool = False) -> Optional[Frame]:
        """
        Send one request and wait (cooperatively) for the matching reply.

        motor=True marks a command the box only answers after a motion
        finishes. If one of those times out the box is still busy with it, so
        the next request first waits for its late reply. A non-motor request
        that times out is treated as lost (box gone, frame dropped): nothing
        to wait for.

        quiet=True leaves the tx/rx frames out of the trace (idle status
        polls); timeouts are always traced.

        :param addr: box address
        :param fn: function code
        :param data: payload bytes
        :param status: request status byte
        :param timeout: seconds to wait for each reply
        :param retries: extra attempts after a timeout
        :param motor: the box answers only when a motion ends
        :param quiet: leave the frames out of the trace
        :return Optional[Frame]: the reply, or None
        """
        with self._mutex:
            for attempt in range(retries + 1):
                if (self.fd is None
                    and not self.open()):
                    return None
                if self._outstanding:
                    self._wait_for_late_replies()
                frame = P.encode_frame(addr, status, fn, data)
                completion = self.reactor.completion()
                self._pending = {"fn": fn, "addr": addr, "quiet": quiet,
                                 "completion": completion,
                                 "sent": self.reactor.monotonic()}
                if self.debug:
                    self.logger.debug(f"{self.name}: TX {P.fn_name(fn)} {frame.hex()}")
                if not self._write_all(frame):
                    self._pending = None
                    self._trace("tx_failed", fn=P.fn_name(fn), error=self.last_error)
                    continue
                self.tx_count += 1
                self._pending["sent"] = self.reactor.monotonic()
                if not quiet:
                    self._trace("tx", fn=P.fn_name(fn), addr=addr, data=bytes(data).hex(),
                                attempt=attempt + 1)
                result: Optional[Frame] = completion.wait(self.reactor.monotonic() + timeout)
                self._pending = None
                if result is not None:
                    return result
                self.timeouts += 1
                if motor:
                    self._outstanding += 1
                self._trace("timeout", fn=P.fn_name(fn), addr=addr, data=bytes(data).hex(),
                            attempt=attempt + 1, of=retries + 1, timeout_s=timeout)
                if self.debug:
                    self.logger.debug(f"{self.name}: timeout {P.fn_name(fn)} "
                                      f"(attempt {attempt + 1}/{retries + 1})")
            return None

    def _wait_for_late_replies(self) -> None:
        """
        Block (cooperatively) until every timed-out request has been
        answered, or resync_timeout passes.
        """
        waiting = self._outstanding
        start = self.reactor.monotonic()
        self._drain = self.reactor.completion()
        done = self._drain.wait(start + self.resync_timeout)
        self._drain = None
        waited = round(self.reactor.monotonic() - start, 2)
        if done:
            self._trace("resync", waited_s=waited, late_replies=waiting)
        else:
            self._trace("resync_gave_up", waited_s=waited, still_outstanding=self._outstanding)
            self.logger.warning(f"{self.name}: box never answered {self._outstanding} "
                                f"request(s); continuing")
            self._outstanding = 0

    @property
    def busy(self) -> bool:
        """
        Whether a request is in progress.

        :return bool: True if busy
        """
        return bool(self._mutex.test())


class CFSBus:
    """
    One RS-485 chain: up to four CFS boxes daisy-chained behind one USB
    adapter (printer -> box 1 IN, box 1 OUT -> box 2 IN, ... -> buffer).
    Every [AFC_CFS] unit on the same serial port shares this bus and its
    transport, so requests to different boxes take turns on the wire.

    Boxes lose their address when they power off and answer broadcast
    discovery one at a time until addressed. Discovery gives each box the
    box_addr of the unit configured with its box_uid, so the lanes can't
    swap boxes when the discovery order changes.
    """

    _buses: Dict[str, "CFSBus"] = {}

    @classmethod
    def get(cls, reactor: Any, path: str, baud: int, logger: Any,
            debug: bool = False) -> "CFSBus":
        """
        The shared bus for a serial port, created on first use.

        :param reactor: Klipper reactor
        :param path: serial device path
        :param baud: baud rate
        :param logger: AFC logger
        :param debug: log every frame
        :return CFSBus: the bus for path
        """
        bus = cls._buses.get(path)
        # Klipper builds a new reactor on RESTART; don't reuse a stale bus
        if (bus is None
            or bus.reactor is not reactor):
            bus = cls(reactor, path, baud, logger, debug)
            cls._buses[path] = bus
        elif bus.transport.baud != baud:
            error_str = f"serial {path}: every CFS on one chain must use the same baud"
            raise ValueError(error_str)
        return bus

    def __init__(self, reactor: Any, path: str, baud: int, logger: Any, debug: bool) -> None:
        """
        Create the bus and its transport.

        :param reactor: Klipper reactor
        :param path: serial device path
        :param baud: baud rate
        :param logger: AFC logger
        :param debug: log every frame
        """
        self.reactor = reactor
        self.logger = logger
        self.transport = CFSTransport(reactor, path, baud, logger,
                                      f"CFS bus {path}", debug=debug)
        self.units: List[Any] = []

    def register(self, unit: Any) -> None:
        """
        Add a unit to the chain, refusing a clashing box_addr or box_uid, or a second
        box when not every box has a box_uid.

        :param unit: afcCFS unit
        """
        for other in self.units:
            if other.box_addr == unit.box_addr:
                error_str = (f"CFS {other.name} and {unit.name} are both box_addr "
                             f"{unit.box_addr} on {self.transport.path}; give each box on a "
                             f"chain its own box_addr (1-4)")
                raise ValueError(error_str)
            if (unit.box_uid
                and other.box_uid == unit.box_uid):
                error_str = f"CFS {other.name} and {unit.name} have the same box_uid"
                raise ValueError(error_str)
        if (self.units
            and (not unit.box_uid or not all(u.box_uid for u in self.units))):
            # Without uids, a box that restarts alone can't be told apart from the
            # others, and could take an address that is still in use
            error_str = (f"more than one box on {self.transport.path}: set box_uid on "
                         f"each. AFC_CFS_STATUS shows a configured box's uid; AFC.log "
                         f"names a box that isn't in any [AFC_CFS] section")
            raise ValueError(error_str)
        self.units.append(unit)

    @property
    def operation_active(self) -> bool:
        """
        True while any box on this chain is in a load/unload sequence.
        Status polls of the other boxes must stay off the wire then: a poll
        squeezed in between a box's stage 5 polls can make that box miss
        the next one (seen with two boxes on a K1 Max).
        """
        return any(u._operation_depth > 0 for u in self.units)

    def unit_for_uid(self, uid: bytes) -> Optional[Any]:
        """
        The unit configured for a box uid.

        :param uid: 12-byte box uid
        :return Optional[Any]: the unit, or None
        """
        for unit in self.units:
            if (unit.box_uid
                and unit.box_uid == uid):
                return unit
        return None

    def discover(self, timeout: float = 1.5) -> List[Tuple[Any, ...]]:
        """
        Address every unaddressed box on the chain. Each GET_SLAVE_INFO
        broadcast is answered by one unaddressed box; giving it an address
        silences it, so repeat until nobody answers. A box that answers again
        missed its address (a dropped CMD_SET_SLAVE_ADDR), so it is sent again;
        rounds allow for that on every one of the four addresses.

        :param timeout: seconds to wait for each broadcast
        :return List[Tuple[Any, ...]]: (uid, address) for each box addressed
        """
        assigned: List[Tuple[Any, ...]] = []
        taken: Set[Any] = set()
        sent: Dict[bytes, int] = {}
        for _ in range(DISCOVERY_ROUNDS):
            reply = self.transport.request(P.BROADCAST_BOXES, P.CMD_GET_SLAVE_INFO,
                                           bytes([P.BROADCAST_BOXES, P.BROADCAST_BOXES]),
                                           status=P.REQ_STATUS_ADDRESSING,
                                           timeout=timeout, retries=1)
            if (reply is None
                or len(reply.data) < 14):
                break
            uid = bytes(reply.data[2:14])
            if uid in sent:
                self.logger.debug(f"CFS bus {self.transport.path}: box uid {uid.hex()} answered "
                                  f"again; resending address {sent[uid]}")
                self.transport.request(P.BROADCAST_BOXES, P.CMD_SET_SLAVE_ADDR,
                                       bytes([sent[uid]]) + uid, status=P.REQ_STATUS_ADDRESSING,
                                       timeout=timeout)
                continue
            unit = self.unit_for_uid(uid)
            if unit is None:
                # A single box may leave box_uid unset (two or more must set it,
                # see register): it takes the box if it hasn't got one yet.
                free = [u for u in self.units
                        if not u.box_uid and u.box_addr not in taken]
                unit = free[0] if free else None
            if unit is not None:
                addr = unit.box_addr
            else:
                used = {u.box_addr for u in self.units} | taken
                spare = [a for a in range(1, 5) if a not in used]
                if not spare:
                    self.logger.warning(f"CFS bus {self.transport.path}: no free address for "
                                        f"box uid {uid.hex()}")
                    break
                addr = spare[0]
                self.logger.warning(
                    f"CFS bus {self.transport.path}: box uid {uid.hex()} isn't in any "
                    f"[AFC_CFS] section (box_uid); parked at address {addr}")
            self.transport.request(P.BROADCAST_BOXES, P.CMD_SET_SLAVE_ADDR,
                                   bytes([addr]) + uid, status=P.REQ_STATUS_ADDRESSING,
                                   timeout=timeout)
            taken.add(addr)
            sent[uid] = addr
            assigned.append((uid, addr))
            owner = f" ({unit.name})" if unit is not None else ""
            self.logger.debug(f"CFS bus {self.transport.path}: box uid {uid.hex()} -> "
                             f"address {addr}{owner}")
        else:
            self.logger.warning(f"CFS bus {self.transport.path}: boxes still answering discovery "
                                f"after {DISCOVERY_ROUNDS} rounds; some may be unaddressed")
        return assigned


def set_lane_sensors(lane: AFCLane, present: bool, connected_mask: Optional[int]) -> None:
    """
    Map the box's sensors onto AFC's lane model for a virtual hub:
      - prep / loaded_to_hub: a spool is in the slot (the box keeps it
        staged, so it is always ready to load)
      - load sensor (_load_state): this slot's filament is past the merge,
        in the shared tube. AFC's virtual hub reads "occupied" when any
        lane's load sensor is set, so it must not follow spool presence.

    :param lane: lane to act on
    :param present: a spool is in the slot
    :param connected_mask: box connection sensor bitmask, or None
    """
    lane.prep_state = present
    lane.loaded_to_hub = present
    lane._load_state = bool(connected_mask is not None
                            and connected_mask & P.slot_bit(lane.index))


# Stock tip-forming wiggle, (distance_mm, speed_mm_per_min). Nets about -0.5mm.
TIP_WIGGLE_STEPS = [(0.5, 600), (-5, 600), (2.5, 600), (-1.25, 600), (1.75, 600), (1, 60)]


class afcCFS(afcUnit):
    """
    One Creality CFS box. Lanes are plain [AFC_lane laneN] sections with
    unit: <name>:1..4 mapping to physical slots A..D (left to right).
    """

    CALIBRATION_UNSUPPORTED = "CFS lanes are fed by the box itself; there is nothing to calibrate."

    def __init__(self, config: ConfigWrapper) -> None:
        """
        Read the config, set up the shared serial link and register the unit's commands and
        AFC's aht2x temperature sensor type.

        :param config: [AFC_CFS] config section
        """
        super().__init__(config)
        self.type = config.get("type", "CFS")
        self.reactor = self.printer.get_reactor()
        self._load_cfs_config(config)
        register_on_heaters(self.printer.load_object(config, "heaters"))

        if self.cutter_sensor_pin is not None:
            buttons = self.printer.load_object(config, "buttons")
            buttons.register_buttons([self.cutter_sensor_pin], self._cutter_callback)

        try:
            self._init_cfs_runtime()
        except ValueError as e:      # two units on one chain configured to clash
            error_str = f"[AFC_CFS {self.name}]: {e}"
            raise config.error(error_str)

        self.printer.register_event_handler("klippy:ready", self._cfs_handle_ready)
        self.printer.register_event_handler("klippy:disconnect", self._cfs_handle_disconnect)

        # The first [AFC_CFS] in the config also answers when UNIT is left out, matching the
        # UNIT default the web interface shows (its macro is created by the first unit).
        first_unit = config.get_prefix_sections("AFC_CFS ")[0].get_name() == config.get_name()
        for value in ([self.name, None] if first_unit else [self.name]):
            # Only AFC_CFS_STATUS is offered in the web interface; the rest are for debugging
            self.function.register_mux_command(
                self.afc.show_macros, "AFC_CFS_STATUS", "UNIT", value, self.cmd_AFC_CFS_STATUS,
                self.cmd_AFC_CFS_STATUS_help, {"UNIT": {"type": "string", "default": self.name}})
            for cmd, handler in (("AFC_CFS_RECONNECT", self.cmd_AFC_CFS_RECONNECT),
                                 ("AFC_CFS_RAW", self.cmd_AFC_CFS_RAW),
                                 ("AFC_CFS_TRACE", self.cmd_AFC_CFS_TRACE)):
                self.gcode.register_mux_command(cmd, "UNIT", value, handler,
                                                desc=getattr(self, f"cmd_{cmd}_help"))
        # Lane commands are registered now, while the config is read, like AFC's own (the
        # web interface macros can only be added then); the lanes attach at connect.
        for section in config.get_prefix_sections("AFC_lane "):
            if section.get("unit", "").split(":")[0] == self.name:
                self._register_lane_commands(section.get_name().split()[-1])

    def _register_lane_commands(self, lane_name: str) -> None:
        """
        Register this lane's AFC_CFS_* commands. Only EJECT is offered in the web interface;
        TOOL_LOAD/UNLOAD are AFC's custom load/unload commands (T macros do a tool change).

        :param lane_name: name of an [AFC_lane] on this unit
        """
        lane_option = {"LANE": {"type": "string", "default": lane_name}}
        for cmd, handler, options in (
                ("AFC_CFS_TOOL_LOAD", self.cmd_AFC_CFS_TOOL_LOAD, None),
                ("AFC_CFS_TOOL_UNLOAD", self.cmd_AFC_CFS_TOOL_UNLOAD, None),
                ("AFC_CFS_EJECT", self.cmd_AFC_CFS_EJECT, lane_option),
                ("AFC_CFS_READ_TAG", self.cmd_AFC_CFS_READ_TAG, None)):
            def run(gcmd: GCodeCommand,
                    handler: Callable[[AFCLane, GCodeCommand], None] = handler) -> None:
                """
                Run the command on this lane.

                :param gcmd: the command
                :param handler: cmd_AFC_CFS_* method taking (lane, gcmd)
                """
                self._run_lane_command(lane_name, handler, gcmd)
            desc = getattr(self, f"cmd_{cmd}_help")
            if options is None:
                self.gcode.register_mux_command(cmd, "LANE", lane_name, run, desc=desc)
            else:
                self.function.register_mux_command(self.afc.show_macros, cmd, "LANE", lane_name,
                                                   run, desc, options)

    def _run_lane_command(self, lane_name: str, handler: Callable[[AFCLane, GCodeCommand], None],
                          gcmd: GCodeCommand) -> None:
        """
        Run a lane command on the lane AFC attached at connect.

        :param lane_name: lane the command was registered for
        :param handler: cmd_AFC_CFS_* method taking (lane, gcmd)
        :param gcmd: the command
        """
        lane = self.lanes.get(lane_name)
        if lane is None:
            error_str = f"CFS {self.name}: {lane_name} isn't attached to this unit"
            raise gcmd.error(error_str)
        handler(lane, gcmd)

    def _load_cfs_config(self, config: ConfigWrapper) -> None:
        """
        Read every CFS-specific option. Kept separate so tests can apply
        the real defaults without constructing a full AFC unit.

        :param config: [AFC_CFS] config section
        """
        self.serial_path = config.get("serial")
        self.baud = config.getint("baud", P.DEFAULT_BAUD)
        self.box_addr = config.getint("box_addr", 1, minval=1, maxval=4)
        # 12-byte box ID (24 hex digits, AFC_CFS_STATUS shows it). Needed with
        # more than one box on a chain so each section always gets its box.
        uid = (config.get("box_uid", "") or "").replace(":", "").replace(" ", "").lower()
        if (uid
            and (len(uid) != 24 or any(c not in "0123456789abcdef" for c in uid))):
            msg = f"box_uid must be 24 hex digits, got '{uid}'"
            raise config.error(msg)
        self.box_uid: Optional[bytes] = bytes.fromhex(uid) if uid else None
        self.poll_interval = config.getfloat("poll_interval", 1.0, minval=0.2)
        # Stock firmware sends CMD_ONLINE_CHECK every 1.5s (10s while printing);
        # without it the box shows its "no printer" light (red, cycling).
        self.heartbeat_interval = config.getfloat("heartbeat_interval", 1.5, minval=0.5)
        self.heartbeat_interval_printing = config.getfloat(
            "heartbeat_interval_printing", 10.0, minval=0.5)
        self.request_timeout = config.getfloat("request_timeout", 0.8, minval=0.05)
        # Motor commands (EXTRUDE/RETRUDE_PROCESS stages) are only answered once
        # the motion finishes. On a K1: EXTRUDE stage 0 ~3.7s, RETRUDE stage 1
        # (the full reel-back) ~12.4s; a K1 Max's longer tube takes longer.
        self.stage_timeout = config.getfloat("stage_timeout", 30.0, minval=1.0)
        # Generic RETRUDE_PROCESS check-ins during unload
        self.checkin_timeout = config.getfloat("checkin_timeout", 5.0, minval=0.2)
        # After a timeout, how long to wait for the box to finish the timed-out
        # command (its late reply) before sending anything else. Must cover the
        # slowest motor stage, so it is deliberately longer than stage_timeout.
        self.resync_timeout = config.getfloat("resync_timeout", 60.0, minval=1.0)
        self.offline_after = config.getint("offline_after_failures", 3, minval=1)
        self.reconnect_interval = config.getfloat("reconnect_interval", 5.0, minval=0.5)
        # The box starts answering a few seconds after power-on, often after
        # Klipper is already prepping lanes. PREP keeps trying this long.
        self.boot_wait = config.getfloat("boot_wait", 20.0, minval=0.)
        self.protocol_debug = config.getboolean("protocol_debug", False)

        # Trace recording (see docs/CFS.md, "Recording a trace")
        # JSON-lines record of box traffic and load/unload events. Off unless set.
        self.trace_file = config.get("trace_file", None)
        self.trace_max_size = config.getfloat("trace_max_size", 5.0, minval=0.1)   # MB
        self.trace_backups = config.getint("trace_backups", 1, minval=0, maxval=10)
        # Idle status polls run every poll_interval; leave them out of the trace
        # unless asked (presence changes are always recorded).
        self.trace_polls = config.getboolean("trace_polls", False)

        # Tool load sequence (EXTRUDE_PROCESS stages 0/4/5/6/7)
        self.load_attempts = config.getint("load_attempts", 2, minval=1)
        self.stage_settle_time = config.getfloat("stage_settle_time", 0.3, minval=0.)
        self.stage5_poll_interval = config.getfloat("stage5_poll_interval", 0.4, minval=0.05)
        # Stage 5 polls are answered at once (~20 ms) while the box feeds;
        # a missed one is just skipped, not waited for like a motor command
        self.stage5_reply_timeout = config.getfloat("stage5_reply_timeout", 2.0, minval=0.2)
        # Max time for the box to push filament from the spool to the toolhead sensor
        self.stage5_timeout = config.getfloat("stage5_timeout", 60.0, minval=5.)
        # Abort stage 5 early if the measuring wheel hasn't moved for this long
        self.stage5_stall_time = config.getfloat("stage5_stall_time", 8.0, minval=1.)
        self.stage5_stall_distance = config.getfloat("stage5_stall_distance", 2.0, minval=0.)
        # Toolhead-side prime moves interleaved with stages 6 and 7. Stock firmware:
        # 10mm @ 35mm/min, then 5mm @ 10mm/min. Stock runs that slow second push only
        # as a fallback; 600 mm/min loaded reliably on a K1 Max and saves ~30 s a load.
        # The box holds EXTRUDE_ERR8 (slot light red) from the toolhead sensor until
        # stage 6, so prime1 at 300 mm/min keeps that to ~2 s instead of ~17 s.
        self.prime1_length = config.getfloat("prime1_length", 10.0, minval=0.)
        self.prime1_speed = config.getfloat("prime1_speed", 300.0, above=0.)  # mm/min
        self.prime2_length = config.getfloat("prime2_length", 5.0, minval=0.)
        self.prime2_speed = config.getfloat("prime2_speed", 600.0, above=0.)  # mm/min
        self.stage7_arg = config.getint("stage7_arg", 3, minval=0, maxval=255)
        # Send SET_BOX_MODE [00][01] after the load to clear the EXTRUDE_ERR8 the
        # box latches. Those bytes are the feed/change-mode command and take the
        # slot back out of print mode, so the box stops feeding during the print.
        # Leave False; only for experiments.
        self.clear_mode_after_load = config.getboolean("clear_mode_after_load", False)

        # Tool unload sequence (cut, extruder retract, box reel-back)
        # Extruder retract steps after RETRUDE start, "distance:speed_mm_per_min",
        # pulling out of the gears before the box reels. 60mm total like stock's
        # Tn_retrude -60; the first 15mm slower while the cut end is still warm.
        self.unload_retract_steps = self._parse_steps(config.get(
            "unload_retract_steps", "12:300"))
        # Optional tip-forming wiggle before retracting. Not needed with a cutter.
        self.unload_tip_wiggle = config.getboolean("unload_tip_wiggle", False)
        self.unload_timeout = config.getfloat("unload_timeout", 30.0, minval=1.)
        self.cutter_wait_time = config.getfloat("cutter_wait_time", 3.0, minval=0.1)
        # On the K1 CFS kit the cutter switch only closes near the end of the
        # blade's travel, so seeing it fire during AFC_CUT proves the cut
        # completed. When True, a cut where it never fired is retried, then
        # fails the unload instead of retracting possibly uncut filament.
        self.cutter_require_trigger = config.getboolean("cutter_require_trigger", True)

        # Optional cutter switch on the CFS toolhead kit (Klipper MCU pin)
        self.cutter_sensor_pin = config.get("cutter_sensor_pin", None)

        # RFID tags (Creality format)
        # Read a spool's tag once when it goes into a slot and set the lane's
        # colour, material and weight (or its Spoolman spool, if the tag has
        # an ID). Never during a print. Off by default.
        self.rfid_read = config.getboolean("rfid_read", False)
        # Wait after the spool is detected, so the box finishes drawing it in
        self.rfid_insert_delay = config.getfloat("rfid_insert_delay", 10.0, minval=0.)
        # Turn the slot first (SET_PRE_LOADING RUN), like stock BOX_INFO_REFRESH.
        # With no tag the box can stay busy for about a minute.
        self.rfid_spin = config.getboolean("rfid_spin", True)
        self.rfid_busy_timeout = config.getfloat("rfid_busy_timeout", 150.0, minval=5.)
        self.rfid_read_attempts = config.getint("rfid_read_attempts", 3, minval=1)
        self.rfid_retry_interval = config.getfloat("rfid_retry_interval", 5.0, minval=0.)
        # Also read every full slot once after Klipper starts (like stock "read
        # RFID after Klipper starts"), for spools swapped while the printer was
        # off. Each slot is turned; an untagged one can keep the box busy for
        # about a minute. Off by default.
        self.rfid_read_at_startup = config.getboolean("rfid_read_at_startup", False)
        self.rfid_startup_delay = config.getfloat("rfid_startup_delay", 15.0, minval=0.)
        # Extra Creality material codes, "CODE=MATERIAL, ..." (e.g. 00003=PETG)
        self.rfid_materials = self._parse_materials(config.get("rfid_materials", ""))

    def _init_cfs_runtime(self) -> None:
        """
        Join the serial chain and reset the box state.
        """
        self.cutter_sensor_state = False
        self.cutter_trigger_count = 0
        self.bus = CFSBus.get(self.reactor, self.serial_path, self.baud, self.logger,
                              debug=self.protocol_debug)
        self.bus.register(self)
        self.transport = self.bus.transport
        self.transport.resync_timeout = max(self.transport.resync_timeout, self.resync_timeout)
        self.trace = CFSTrace(self.trace_file, int(self.trace_max_size * 1024 * 1024),
                              self.trace_backups, self.logger)
        # The wire trace goes to the first unit on the chain that records one
        if (self.trace_file
            and (self.transport.trace is None or not self.transport.trace.enabled)):
            self.transport.trace = self.trace
        self.seen_uid: Optional[bytes] = None
        self._wrong_uid_reported: Optional[bytes] = None   # logged once per wrong box
        # Set at connect for a box without its own cutter_sensor_pin
        self.cutter_source: Optional[Any] = None
        if self.trace_file:
            self.trace.start()
            self.trace.event("trace_start", unit=self.name, serial=self.serial_path,
                             box_addr=self.box_addr, settings=self._trace_settings())
        self._traced_mask: Optional[int] = None
        self._connection_reading: Optional[int] = None
        self._presence_reading: Optional[int] = None
        self._traced_print_state: Optional[str] = None

        # Box state, as last seen
        self.online = False
        self.version_sn: Optional[str] = None
        self.material_mask: Optional[int] = None
        self.connected_mask: Optional[int] = None
        self.buffer_state: Optional[int] = None
        self.box_status: Optional[int] = None
        self.temperature: Optional[int] = None
        self.humidity: Optional[int] = None
        self._consecutive_failures = 0
        self._last_reconnect_attempt = 0.0
        self._last_heartbeat = 0.0
        self._boot_wait_done = False
        self._operation_depth = 0
        self._quiet_requests = False
        self._poll_timer = None
        self._offline_warned = False     # an "offline" warning is showing; say when it's back
        # Per lane: last slot presence seen (None = unknown) and the last load report
        self.present_last: Dict[str, Optional[bool]] = {}
        self._runout_pending = set()
        self._runout_swapping = set()
        self._runout_loading = set()
        self._runout_debouncing = set()
        self.load_reports: Dict[str, Dict[str, Any]] = {}
        # RFID: last tag read per lane, lanes waiting for a read, read in progress
        self.lane_tags: Dict[str, Optional[Dict[str, Any]]] = {}
        self._rfid_queue: Dict[str, float] = {}
        self._rfid_timer = None
        self._rfid_busy = False
        self._rfid_startup_queued = False

    @staticmethod
    def _parse_materials(value: str) -> Dict[str, str]:
        """
        Parse rfid_materials.

        :param value: 'CODE=MATERIAL, ...'
        :return Dict[str, str]: material per 5-digit code
        """
        table = {}
        for item in (value or "").split(","):
            item = item.strip()
            if not item:
                continue
            code, sep, material = item.partition("=")
            code = code.strip()
            if (not sep
                or len(code) != 5
                or not code.isdigit()
                or not material.strip()):
                error_str = (f"rfid_materials: expected 'CODE=MATERIAL' with a 5-digit code, "
                             f"got '{item}'")
                raise CONFIG_ERROR(error_str)
            table[code] = material.strip()
        return table

    @staticmethod
    def _parse_steps(value: str) -> List[Tuple[Any, ...]]:
        """
        Parse unload_retract_steps.

        :param value: 'distance:speed, ...' in mm and mm/min
        :return List[Tuple[Any, ...]]: (distance, speed) pairs
        """
        steps = []
        for item in value.split(","):
            item = item.strip()
            if not item:
                continue
            try:
                dist, speed = item.split(":")
                steps.append((abs(float(dist)), float(speed)))
            except ValueError:
                error_str = f"unload_retract_steps: expected 'distance:speed' pairs, got '{item}'"
                raise CONFIG_ERROR(error_str)
        return steps

    # Lifecycle

    def handle_connect(self) -> None:
        """
        Klippy connect: let AFC attach the lanes, then set them up and pick the chain's cutter
        switch.
        """
        super().handle_connect()     # AFC attaches this unit's lanes here
        self._setup_lanes()
        if not self.cutter_sensor_pin:
            # One toolhead cutter: boxes on the chain share whichever box has the pin
            self.cutter_source = next((u for u in self.bus.units if u.cutter_sensor_pin), None)
        self.logo = '<span class=success--text>CFS Ready</span>\n'
        self.logo_error = '<span class=error--text>CFS Not Ready</span>\n'

    def _cfs_handle_ready(self) -> None:
        """
        Klippy ready: start polling the box.
        """
        self._poll_timer = self.reactor.register_timer(self._poll, self.reactor.NOW)

    def _cfs_handle_disconnect(self) -> None:
        """
        Klippy disconnect: stop timers, close the port and the trace.
        """
        if self._poll_timer is not None:
            self.reactor.unregister_timer(self._poll_timer)
            self._poll_timer = None
        if self._rfid_timer is not None:
            self.reactor.unregister_timer(self._rfid_timer)
            self._rfid_timer = None
        self.transport.close()
        self.trace.event("trace_stop", reason="klippy disconnect")
        self.trace.stop()

    def _cutter_callback(self, eventtime: float, state: int) -> None:
        """
        Cutter switch changed; count each time it fires.

        :param eventtime: reactor time
        :param state: switch state
        """
        state = bool(state)
        if (state
            and not self.cutter_sensor_state):
            self.cutter_trigger_count += 1
        self.cutter_sensor_state = state
        self.trace.event("cutter_sensor", triggered=state, count=self.cutter_trigger_count)

    def _trace_settings(self) -> Dict[str, Any]:
        """
        Settings recorded at the start of a trace.

        :return Dict[str, Any]: option values
        """
        keys = ("poll_interval", "request_timeout", "load_attempts", "stage_settle_time",
                "stage_timeout", "checkin_timeout", "resync_timeout",
            "stage5_poll_interval", "stage5_reply_timeout", "stage5_timeout", "stage5_stall_time",
                "stage5_stall_distance", "prime1_length", "prime1_speed", "prime2_length",
                "prime2_speed", "stage7_arg", "clear_mode_after_load",
                "unload_retract_steps", "unload_tip_wiggle", "unload_timeout")
        return {k: getattr(self, k, None) for k in keys}

    def heartbeat(self) -> Optional[Frame]:
        """
        The stock host's periodic CMD_ONLINE_CHECK, which keeps the box's
        connection light happy.
        """
        return self.request(P.CMD_ONLINE_CHECK, status=P.REQ_STATUS_ADDRESSING)

    def _trace_print_state(self) -> None:
        """
        Record print start/stop so trace events can be tied to a job.
        """
        if not self.trace.enabled:
            return
        stats = self.printer.lookup_object("print_stats", None)
        if stats is None:
            return
        try:
            status = stats.get_status(self.reactor.monotonic())
        except Exception:
            return
        state = status.get("state")
        if state != self._traced_print_state:
            self._traced_print_state = state
            self.trace.event("print_state", state=state, filename=status.get("filename"))

    # Connection

    def connect(self) -> bool:
        """
        Open the chain's port and make sure this unit's box answers at
        box_addr. A box keeps its address while powered and then ignores
        broadcast discovery, so probe the address first; after a power cycle
        the boxes are unaddressed and get (re)addressed by discovery.
        """
        if not self.transport.open():
            self._set_offline(self.transport.last_error)
            return False

        reply = self._probe()
        if reply is None:
            self.logger.debug(f"CFS {self.name}: no reply at address {self.box_addr}, "
                             f"trying discovery")
            found = self.bus.discover(timeout=max(self.request_timeout, 1.5))
            reply = self._probe() if found else None
            if reply is None:
                self._set_offline("box did not answer discovery" if not found
                                  else "box did not answer after addressing")
                return False
            for uid, addr in found:
                if addr == self.box_addr:
                    self.logger.debug(f"CFS {self.name}: addressed box uid {uid.hex()} at {addr}")
        uid = bytes(reply.data[2:14]) if len(reply.data) >= 14 else None
        if uid is not None:
            self.seen_uid = uid
            if (self.box_uid
                and uid != self.box_uid):
                msg = (f"box at address {self.box_addr} is uid {uid.hex()}, expected "
                       f"{self.box_uid.hex()} (box_uid); power-cycle the CFS chain so the "
                       f"boxes are addressed again")
                # Reconnects retry every few seconds: say it once per wrong box
                if uid != self._wrong_uid_reported:
                    self._wrong_uid_reported = uid
                    self.logger.error(f"CFS {self.name}: {msg}")
                self._set_offline(msg)
                return False
        self._wrong_uid_reported = None
        return self._set_online()

    def _probe(self) -> Optional[Frame]:
        """
        Check whether the box answers at its address.

        :return Optional[Frame]: ONLINE_CHECK reply, or None
        """
        for status in (P.REQ_STATUS_ADDRESSING, P.REQ_STATUS_NORMAL):
            reply = self.transport.request(self.box_addr, P.CMD_ONLINE_CHECK, b"",
                                           status=status, timeout=self.request_timeout)
            if reply is not None:
                return reply
        return None

    def _set_online(self) -> bool:
        """
        Mark the box online and read its version.

        :return bool: True
        """
        if not self.online:
            self.online = True
            self._consecutive_failures = 0
            reply = self.transport.request(self.box_addr, P.GET_VERSION_SN,
                                           timeout=self.request_timeout)
            if reply is not None:
                self.version_sn = P.decode_ascii(reply.data)
            self.trace.event("online", box_addr=self.box_addr, version=self.version_sn)
            version = self.version_sn or "unknown"
            # Shown only when it follows an "offline" warning; at start-up PREP's "CFS Ready"
            # already says so
            log = self.logger.info if self._offline_warned else self.logger.debug
            self._offline_warned = False
            log(f"CFS {self.name}: online (addr {self.box_addr}, version {version})")
        return True

    def _set_offline(self, reason: Optional[str]) -> None:
        """
        Mark the box offline and drop its last temperature/humidity.

        :param reason: why, for the log
        """
        if self.online:
            self.logger.warning(f"CFS {self.name}: offline ({reason})")
            self._offline_warned = True
            self.trace.event("offline", reason=reason)
        self.online = False
        self.temperature = None
        self.humidity = None

    # Box requests (used by lanes)

    def request(self, fn: int, data: bytes = b"", timeout: Optional[float] = None,
                retries: int = 1, motor: bool = False,
                status: int = P.REQ_STATUS_NORMAL) -> Optional[Frame]:
        """
        Send one request to this box and track whether it is online.

        :param fn: function code
        :param data: payload bytes
        :param timeout: seconds to wait, default request_timeout
        :param retries: extra attempts after a timeout
        :param motor: the box answers only when a motion ends
        :param status: request status byte
        :return Optional[Frame]: the reply, or None
        """
        reply = self.transport.request(self.box_addr, fn, data, status=status,
                                       timeout=timeout or self.request_timeout,
                                       retries=retries, motor=motor,
                                       quiet=self._quiet_requests)
        if reply is None:
            # A box turning a slot to find a tag answers nothing for a while;
            # that isn't the box going away
            if not self._rfid_busy:
                self._consecutive_failures += 1
                if self._consecutive_failures >= self.offline_after:
                    self._set_offline(f"no reply to {P.fn_name(fn)}")
        else:
            self._consecutive_failures = 0
            if not self.online:
                self._set_online()
        return reply

    def set_box_mode(self, mode: int, slot_bits: int = 0x00) -> Optional[Frame]:
        """
        SET_BOX_MODE: idle/feed mode, or print mode for a slot.

        :param mode: MODE_IDLE or MODE_PRINT
        :param slot_bits: slot for print mode, 0 otherwise
        :return Optional[Frame]: the reply, or None
        """
        return self.request(P.SET_BOX_MODE, bytes([slot_bits, mode]))

    def connection_motor(self, action: int) -> Optional[Frame]:
        """
        Run or stop the connection motor (the merge).

        :param action: CONN_STOP, CONN_EXTRUDE or CONN_RETRUDE
        :return Optional[Frame]: the reply, or None
        """
        return self.request(P.CTRL_CONNECTION_MOTOR_ACTION, bytes([action]))

    def tighten_up(self, enable: bool) -> Optional[Frame]:
        """
        Switch the box's tightening on or off.

        :param enable: True to tighten
        :return Optional[Frame]: the reply, or None
        """
        return self.request(P.TIGHTEN_UP_ENABLE, bytes([0x01 if enable else 0x00]))

    def pre_loading(self, action: int, slot_bits: int = P.SLOT_ALL,
                    timeout: Optional[float] = None, retries: int = 1) -> Optional[Frame]:
        """
        SET_PRE_LOADING for slots. RUN and TIGHT move the slot motor and are only answered when they
        finish.

        :param action: PRELOAD_CLOSE, OPEN, RUN or TIGHT
        :param slot_bits: slots, default all
        :param timeout: seconds to wait, default by action
        :param retries: extra attempts after a timeout
        :return Optional[Frame]: the reply, or None
        """
        return self._stage_request(P.SET_PRE_LOADING, bytes([slot_bits, action]),
                                   motor=action in (P.PRELOAD_RUN, P.PRELOAD_TIGHT),
                                   timeout=timeout, quick_timeout=None, retries=retries)

    def _stage_request(self, fn: int, data: bytes, motor: bool, timeout: Optional[float],
                       quick_timeout: Optional[float], retries: int = 0) -> Optional[Frame]:
        """
        Send a box process command. A motor command is answered only when its motion ends, so
        it waits stage_timeout; anything else is answered at once and waits quick_timeout.

        :param fn: function code
        :param data: payload bytes
        :param motor: the box answers only when a motion ends
        :param timeout: seconds to wait, None for the default by kind
        :param quick_timeout: default for a command that isn't a motor command (None:
            request_timeout)
        :param retries: extra attempts after a timeout
        :return Optional[Frame]: the reply, or None
        """
        if timeout is None:
            timeout = self.stage_timeout if motor else quick_timeout
        return self.request(fn, data, timeout=timeout, retries=retries, motor=motor)

    def extrude_stage(self, slot_bits: int, stage: int, arg: int = 0x00,
                      timeout: Optional[float] = None) -> Optional[Frame]:
        """
        Motor command: the box answers once the stage's motion finishes.
        Stage 5 is the exception: a status poll answered at once while the
        box feeds, so a lost one costs stage5_reply_timeout, not a resync.

        :param slot_bits: slot
        :param stage: EXTRUDE_PROCESS stage (0, 4, 5, 6 or 7)
        :param arg: stage argument (stage 7 uses stage7_arg)
        :param timeout: seconds to wait, default by stage
        :return Optional[Frame]: the reply, or None
        """
        return self._stage_request(P.EXTRUDE_PROCESS, bytes([slot_bits, stage, arg]),
                                   motor=stage != 0x05, timeout=timeout,
                                   quick_timeout=self.stage5_reply_timeout)

    def retrude_stage(self, slot_bits: int, stage: int,
                      timeout: Optional[float] = None) -> Optional[Frame]:
        """
        Motor command; slot_bits 0 is the generic check-in used during unload.

        :param slot_bits: slot, or 0 for a check-in
        :param stage: RETRUDE_PROCESS stage (0 start, 1 finish)
        :param timeout: seconds to wait, default by kind
        :return Optional[Frame]: the reply, or None
        """
        return self._stage_request(P.RETRUDE_PROCESS, bytes([slot_bits, stage]),
                                   motor=bool(slot_bits), timeout=timeout,
                                   quick_timeout=self.checkin_timeout)

    def read_material_mask(self) -> Optional[int]:
        """
        Read which slots have filament (spool sensors).

        :return Optional[int]: slot bitmask, or None
        """
        reply = self.request(P.GET_FILAMENT_SENSOR_STATE, bytes([P.SENSOR_BANK_MATERIAL]))
        if (reply is not None
            and reply.data):
            self.material_mask = reply.data[0] & P.SLOT_ALL
            return self.material_mask
        return None

    def read_connected_mask(self) -> Optional[int]:
        """
        Read which slot's filament is past the merge.

        :return Optional[int]: slot bitmask, or None
        """
        reply = self.request(P.GET_FILAMENT_SENSOR_STATE, bytes([P.SENSOR_BANK_CONNECTIONS]))
        if (reply is not None
            and reply.data):
            self.connected_mask = reply.data[0] & P.SLOT_ALL
            return self.connected_mask
        return None

    def read_buffer_state(self) -> Optional[int]:
        """
        Read the buffer position.

        :return Optional[int]: BUFFER_* value, or None
        """
        reply = self.request(P.GET_BUFFER_STATE)
        if (reply is not None
            and reply.data):
            self.buffer_state = reply.data[0]
            return self.buffer_state
        return None

    def read_measuring_wheel(self) -> Optional[float]:
        """
        Read the measuring wheel.

        :return Optional[float]: position in mm, or None
        """
        reply = self.request(P.GET_MEASURING_WHEEL, bytes([0x01]))
        if reply is not None:
            return decode_float_be(reply.data)
        return None

    def read_box_status(self) -> Optional[int]:
        """
        Read the box's latched status, temperature and humidity.

        :return Optional[int]: status byte, or None
        """
        reply = self.request(P.GET_BOX_STATE)
        if reply is not None:
            self.box_status = reply.status
            if len(reply.data) >= 2:
                self.temperature = reply.data[0]
                self.humidity = reply.data[1]
            return reply.status
        return None

    def clear_latched_error(self) -> None:
        """
        A finished extrude can leave GET_BOX_STATE latched on EXTRUDE_ERR8
        even though it worked; a fresh SET_BOX_MODE(IDLE) clears it.
        """
        self.set_box_mode(P.MODE_IDLE)

    class _Operation:
        def __init__(self, unit: "afcCFS") -> None:
            """
            Context for one box sequence.

            :param unit: unit running the sequence
            """
            self.unit = unit

        def __enter__(self) -> "afcCFS":
            # A tag read turns a slot and can keep the box (and the shared
            # line) busy for a minute; don't start a load/unload in the middle
            """
            Wait for any tag read on the chain, then pause polling.

            :return afcCFS: the unit
            """
            self.unit.wait_for_tag_reads()
            self.unit._operation_depth += 1
            return self.unit

        def __exit__(self, *exc: Any) -> None:
            """
            Resume polling. Exceptions propagate.

            :param exc: exception info, if any
            """
            self.unit._operation_depth -= 1

    def wait_for_tag_reads(self) -> None:
        """
        Block (cooperatively) while a tag read runs on any box of this chain.
        """
        units = self.bus.units
        if not any(u._rfid_busy for u in units):
            return
        limit = (self.rfid_busy_timeout + self.resync_timeout
                 + self.rfid_read_attempts * (2.0 + self.rfid_retry_interval) + 10.0)
        start = self.reactor.monotonic()
        self.logger.info(f"CFS {self.name}: waiting for an RFID tag read to finish")
        self.trace.event("wait_for_tag_read")
        while any(u._rfid_busy for u in units):
            if self.reactor.monotonic() - start > limit:
                self.logger.warning(f"CFS {self.name}: tag read still running after "
                                    f"{limit:.0f}s; continuing")
                break
            self.reactor.pause(self.reactor.monotonic() + 0.2)
        self.trace.event("tag_read_done", waited_s=round(self.reactor.monotonic() - start, 2))

    def operation(self) -> "afcCFS._Operation":
        """
        Context manager that pauses background polling during a box sequence.

        :return afcCFS._Operation: context manager
        """
        return self._Operation(self)

    # Polling

    def _poll(self, eventtime: float) -> float:
        """
        Background poll: heartbeat with box state, presence, connection and buffer state. Skipped
        while any box on the chain runs a sequence.

        :param eventtime: reactor time
        :return float: next wake time
        """
        if (self.bus.operation_active
            or self.transport.busy):
            return eventtime + self.poll_interval

        if not self.online:
            if eventtime - self._last_reconnect_attempt >= self.reconnect_interval:
                self._last_reconnect_attempt = eventtime
                try:
                    self.connect()
                except Exception:
                    trace = traceback.format_exc()
                    self.logger.debug(f"CFS {self.name}: reconnect failed\n{trace}")
            # A reconnect waits on the bus, and a box sequence may start meanwhile
            if (not self.online
                or self.bus.operation_active):
                return self.reactor.monotonic() + self.poll_interval

        self._quiet_requests = not self.trace_polls
        try:
            interval = (self.heartbeat_interval_printing if self.afc.function.is_printing()
                        else self.heartbeat_interval)
            # Each request can wait, and a box sequence may start meanwhile: stop then
            if eventtime - self._last_heartbeat >= interval:
                self._last_heartbeat = eventtime
                self.heartbeat()
                if not self.bus.operation_active:
                    self.read_box_status()
            if not self.bus.operation_active:
                mask = self.read_material_mask()
                if mask is not None:
                    self._mirror_presence(mask, gcmd="callback")
            if not self.bus.operation_active:
                connected = self.read_connected_mask()
                if connected is not None:
                    self._mirror_connections(connected)
            if not self.bus.operation_active:
                self.read_buffer_state()
                self._queue_startup_tag_reads()
        except Exception:
            self.logger.debug(f"CFS {self.name}: poll failed\n{traceback.format_exc()}")
        finally:
            self._quiet_requests = False
        self._trace_print_state()
        return self.reactor.monotonic() + self.poll_interval

    def _mirror_presence(self, mask: int, *, gcmd: AFCGcmd) -> None:
        """
        Pass each slot's spool sensor to its lane once two polls in a row agree, like the
        connection sensors: a sensor reply carries no bank, so a late reply to one read could
        otherwise be taken as the other bank's and look like a runout.

        :param mask: material bitmask
        :param gcmd: command context the led macros/runout handling are run through
        """
        if mask != self._presence_reading:
            self._presence_reading = mask
            return
        if mask != self._traced_mask:
            self.trace.event("presence", mask=mask,
                             slots="".join(P.slot_letter(i) for i in P.bits_to_slots(mask)),
                             previous=self._traced_mask)
            self._traced_mask = mask
        for lane in self.lanes.values():
            self.update_lane_presence(lane, bool(mask & P.slot_bit(lane.index)), gcmd=gcmd)

    def _mirror_connections(self, mask: int) -> None:
        """
        Set each lane's load sensor from the connection sensors once two polls in a row agree,
        so a single noisy reading can't change what AFC's virtual hub reports. Loads and
        unloads set the load sensor themselves as they finish.

        :param mask: connection bitmask
        """
        if mask != self._connection_reading:
            self._connection_reading = mask
            return
        for lane in self.lanes.values():
            lane._load_state = bool(mask & P.slot_bit(lane.index))

    # AFC unit hooks

    def system_Test(self, cur_lane: AFCLane, delay: float, assignTcmd: bool,
                    enable_movement: bool, gcmd: AFCGcmd) -> bool:
        """
        Restore lane state during PREP from the box's own sensors.

        :param cur_lane: lane to act on
        :param delay: unused, part of AFC's interface
        :param assignTcmd: assign the lane's T command
        :param enable_movement: unused, the box moves filament
        :param gcmd: command context the led macros are run through, if any
        :return bool: True if the box is online
        """
        if not self.online:
            self.connect()
        if (not self.online
            and not self._boot_wait_done):
            self._wait_for_box()
        self._boot_wait_done = True
        if (self.online
            and self.material_mask is None):
            self.read_material_mask()
        if (self.online
            and self.connected_mask is None):
            self.read_connected_mask()

        if not self.online:
            # Unknown, not empty: the first poll after the box answers syncs
            # this lane quietly instead of treating it as a new spool.
            self.present_last[cur_lane.name] = None
            msg = "<span class=error--text>CFS NOT RESPONDING</span>"
            self.lane_not_ready(cur_lane, gcmd=gcmd)
        else:
            present = bool(self.material_mask is not None
                           and self.material_mask & P.slot_bit(cur_lane.index))
            self.present_last[cur_lane.name] = present
            msg = self.apply_lane_state(cur_lane, present, gcmd=gcmd)

        if assignTcmd:
            self.afc.function.TcmdAssign(cur_lane)
        cur_lane.send_lane_data()
        cur_lane.do_enable(False)
        self.logger.info(f"{cur_lane.name} tool cmd: {cur_lane.map_to_string():3} {msg}")
        cur_lane.set_afc_prep_done()
        return self.online

    def ensure_print_mode(self, lane: AFCLane) -> None:
        """
        A lane AFC has loaded in the toolhead needs its slot in print mode, or
        the box won't feed during the print. A box that restarted (or was
        left in change mode) has lost that, so restore it at PREP.

        :param lane: lane to act on
        """
        if not self.online:
            return
        reply = self.request(P.GET_BOX_STATE)
        if (reply is None
            or len(reply.data) < 4):
            return
        if reply.data[3] == P.BOX_STATE_PRINT_LOCKED:
            return
        bits = P.slot_bit(lane.index)
        self.set_box_mode(P.MODE_PRINT, bits)
        self.trace.event("print_mode_restored", lane=lane.name,
                         slot=P.slot_letter(lane.index), box_state=reply.data.hex())
        self.logger.debug(f"CFS {self.name}: slot {P.slot_letter(lane.index)} is loaded in "
                         f"the toolhead; set print mode again (box state was "
                         f"{reply.data.hex()})")

    def _wait_for_box(self) -> None:
        """
        Keep trying to reach a box that is still booting, up to boot_wait.
        """
        if self.boot_wait <= 0:
            return
        self.logger.info(f"CFS {self.name}: waiting up to {self.boot_wait:.0f}s for the box "
                         f"to start")
        deadline = self.reactor.monotonic() + self.boot_wait
        while (not self.online
               and self.reactor.monotonic() < deadline):
            self.reactor.pause(self.reactor.monotonic() + 1.0)
            self.connect()

    # Lanes
    #
    # Lanes are plain [AFC_lane laneN] sections with unit: <cfs>:<1-4>. The box
    # owns the slot motor and sensors, so a lane has no prep/load pins and no
    # stepper: presence comes from the poll. Tool loads run this unit's
    # Loads and unloads go through AFC's unit_load_lane/unit_unload_lane hooks, like
    # the ACE's, so a failed one stops AFC instead of being recorded as done.
    #
    def _setup_lanes(self) -> None:
        """
        At connect, once AFC has attached this unit's lanes.
        """
        for lane in list(self.lanes.values()):
            self._setup_lane(lane)

    def _setup_lane(self, lane: AFCLane) -> None:
        """
        Turn a plain [AFC_lane] section into a CFS lane: check it and set its load/unload
        commands.

        :param lane: lane to act on
        """
        where = f"[AFC_lane {lane.name}]"
        if (lane.prep is not None
            or lane.load is not None):
            error_str = (f"{where}: CFS lanes take filament presence from the box; "
                         f"remove prep/load pins")
            raise CONFIG_ERROR(error_str)
        if (lane.index < 1
            or lane.index > 4):
            error_str = (f"{where}: unit must be '{self.name}:<1-4>' (slot A-D), "
                         f"got index {lane.index}")
            raise CONFIG_ERROR(error_str)
        # No load switch: AFC defaults _load_state to True; the box's
        # connection sensor drives it instead (see set_lane_sensors)
        lane._load_state = False
        self.present_last[lane.name] = None
        self.load_reports[lane.name] = {}

    # Lane plumbing

    def _pause(self, seconds: float) -> None:
        """
        Pause cooperatively.

        :param seconds: how long
        """
        if seconds > 0:
            self.reactor.pause(self.reactor.monotonic() + seconds)

    def _e_move(self, distance: float, speed_mm_min: float, label: str) -> None:
        """
        Extruder-only move that leaves the user's M82/M83 mode alone.

        :param distance: mm, negative to retract
        :param speed_mm_min: speed in mm/min
        :param label: move name for the log
        """
        self.afc.move_e_pos(distance, speed_mm_min / 60.0, f"CFS {label}", wait_tool=True)

    @staticmethod
    def _toolhead_sensor(lane: AFCLane) -> bool:
        """
        Whether the toolhead sensor sees filament.

        :param lane: lane to act on
        :return bool: True if triggered
        """
        return bool(lane.get_toolhead_pre_sensor_state())

    def _cutter(self) -> Any:
        """
        The unit whose cutter switch to watch: the cutter is on the
        toolhead, so a box without cutter_sensor_pin uses the chain's.

        :return Any: unit with the cutter switch
        """
        return self.cutter_source or self

    def _cutter_engaged(self) -> bool:
        """
        Whether the cutter switch is closed.

        :return bool: True if closed
        """
        cutter = self._cutter()
        return bool(cutter.cutter_sensor_pin and cutter.cutter_sensor_state)

    def _lane_trace(self, lane: AFCLane, ev: str, **fields: Any) -> None:
        """
        Record a trace event for a lane.

        :param lane: lane to act on
        :param ev: event name
        :param fields: event fields
        """
        self.trace.event(ev, lane=lane.name, slot=P.slot_letter(lane.index), **fields)

    def _trace_box_state(self, lane: AFCLane, point: str) -> None:
        """
        With tracing on, read the box's state and record it, to see when
        the box latches an error during the handoff. Nothing is sent
        without a trace.

        :param lane: lane to act on
        :param point: where in the load this is
        """
        if not self.trace.enabled:
            return
        status = self.read_box_status()
        self._lane_trace(lane, "box_state", point=point, status=P.status_name(status),
                         toolhead_sensor=self._toolhead_sensor(lane))

    def _lane_fail(self, lane: AFCLane, message: str, *, gcmd: AFCGcmd) -> None:
        """
        Log a lane failure and hand it to AFC's error handling.

        :param lane: lane to act on
        :param message: what went wrong
        :param gcmd: command context the failure is reported through
        """
        self._lane_trace(lane, "fail", message=message, toolhead_sensor=self._toolhead_sensor(lane))
        self.logger.error(f"CFS {lane.name} (slot {P.slot_letter(lane.index)}): {message}")
        self.afc.error.handle_lane_failure(lane, f"CFS {lane.name}: {message}", gcmd=gcmd)

    # Presence from the box poll

    def update_lane_presence(self, lane: AFCLane, present: bool, *, gcmd: AFCGcmd) -> None:
        """
        Called by the poll with this slot's material sensor state.

        :param lane: lane to act on
        :param present: a spool is in the slot
        :param gcmd: command context the led macros/runout handling are run through
        """
        if present == self.present_last.get(lane.name):
            if not present:
                self._finish_pending_runout(lane, gcmd=gcmd)
            return
        previous = self.present_last.get(lane.name)
        self.present_last[lane.name] = present
        lane.prep_state = present
        lane.loaded_to_hub = present
        slot = P.slot_letter(lane.index)

        if not lane._afc_prep_done:
            self.afc.save_vars()
            return
        if previous is None:
            # PREP ran while the box was offline: this is the first real
            # reading, not an insert or a runout.
            msg = self.apply_lane_state(lane, present, gcmd=gcmd)
            if (not present
                and not lane.tool_loaded):
                lane.set_unloaded(gcmd=gcmd)
            self.logger.debug(f"CFS {lane.name}: box online, slot {slot}: {msg}")
            self.afc.save_vars()
            return

        if present:
            self._runout_pending.discard(lane.name)
            self.logger.debug(f"CFS {lane.name}: spool detected in slot {slot}")
            if lane.status not in (AFCLaneState.LOADED, AFCLaneState.TOOLED,
                                   AFCLaneState.TOOL_LOADED):
                lane.set_loaded(gcmd=gcmd)
            self.on_filament_insert(lane, gcmd=gcmd)
        else:
            self.logger.debug(f"CFS {lane.name}: slot {slot} is empty")
            self.on_filament_remove(lane, gcmd=gcmd)
            if (lane.tool_loaded
                and self.afc.function.is_printing()):
                self._lane_trace(lane, "runout", runout_lane=lane.runout_lane)
                if lane.runout_lane is not None:
                    self._runout_pending.add(lane.name)
                    self._lane_trace(lane, "runout_pending", runout_lane=lane.runout_lane)
                    self._finish_pending_runout(lane, gcmd=gcmd)
                else:
                    lane._perform_pause_runout(gcmd=gcmd)
            elif not lane.tool_loaded:
                lane.set_unloaded(gcmd=gcmd)
        self.afc.save_vars()

    def _finish_pending_runout(self, lane: AFCLane, *, gcmd: AFCGcmd) -> None:
        if lane.name not in self._runout_pending:
            return
        if not lane.tool_loaded:
            self._runout_pending.discard(lane.name)
            return
        if (not self.afc.function.is_printing()
            or self.afc.error_state
            or self.afc.in_toolchange
            or self._toolhead_sensor(lane)):
            return

        # Claim the runout before CHANGE_TOOL yields to the reactor.
        self._runout_pending.remove(lane.name)
        if lane.runout_lane is None:
            lane._perform_pause_runout(gcmd=gcmd)
            return
        self._runout_swapping.add(lane.name)
        target = self.afc.lanes.get(lane.runout_lane)
        target_unit = target.unit_obj if target is not None else None
        behind_tail = (isinstance(target_unit, afcCFS)
                       and target.extruder_obj is lane.extruder_obj)
        if behind_tail:
            target_unit._runout_loading.add(target.name)
        try:
            lane._perform_infinite_runout(gcmd=gcmd)
        finally:
            self._runout_swapping.discard(lane.name)
            if behind_tail:
                target_unit._runout_loading.discard(target.name)

    def handle_toolhead_runout(self, lane: AFCLane, sensor: str, *, gcmd: AFCGcmd) -> bool:
        if lane.name in self._runout_pending:
            if sensor == "tool_start":
                self._finish_pending_runout(lane, gcmd=gcmd)
            return True
        if (sensor != "tool_start"
            or not lane.tool_loaded
            or lane.runout_lane is None
            or self.present_last.get(lane.name) is not True
            or self._presence_reading is None
            or self._presence_reading & P.slot_bit(lane.index)):
            return False

        # One empty sample is already in flight. Give the normal poll a
        # bounded chance to confirm it before treating this as a toolhead jam.
        if lane.name not in self._runout_debouncing:
            self._runout_debouncing.add(lane.name)

            def recheck(eventtime):
                self._runout_debouncing.discard(lane.name)
                if (lane.tool_loaded
                    and not self.afc.error_state
                    and not self._toolhead_sensor(lane)):
                    lane.handle_toolhead_runout(gcmd=gcmd, sensor=sensor, consult_unit=False)

            self.reactor.register_callback(
                recheck, self.reactor.monotonic() + 2 * self.poll_interval)
        return True

    # Tool load

    def _stage5_feed(self, lane: AFCLane) -> Tuple[Any, ...]:
        """
        Poll EXTRUDE_PROCESS stage 5 (the box motor runs while we poll) until
        the toolhead sensor trips. Stops early on timeout or when the measuring
        wheel has made no new progress for stage5_stall_time. Progress is the
        distance from the first reading, so a wheel bouncing back and forth
        doesn't count as moving.

        :param lane: lane to act on
        :return tuple: (reached the sensor, detail)
        """
        bits = P.slot_bit(lane.index)
        start = self.reactor.monotonic()
        last_progress_time = start
        first_wheel: Optional[float] = None
        best_progress = 0.0
        polls = 0
        while True:
            if self._toolhead_sensor(lane):
                return True, f"toolhead sensor triggered after {polls} polls"
            now = self.reactor.monotonic()
            if now - start > self.stage5_timeout:
                return False, (f"timed out after {now - start:.0f}s without reaching the "
                               f"toolhead sensor")
            reply = self.extrude_stage(bits, 0x05)
            polls += 1
            if (reply is not None
                and not reply.ok
                and reply.status != P.ST_UPDATE_STATE):
                self.logger.debug(f"CFS {lane.name}: stage 5 status {reply.status_name()}")
            wheel = P.decode_float_be(reply.data) if reply is not None else None
            if wheel is not None:
                if first_wheel is None:
                    first_wheel = wheel
                progress = abs(wheel - first_wheel)
                if progress >= best_progress + self.stage5_stall_distance:
                    best_progress = progress
                    last_progress_time = now
                elif now - last_progress_time > self.stage5_stall_time:
                    if self._toolhead_sensor(lane):
                        continue
                    return False, f"measuring wheel stalled at {wheel:.1f}mm"
            self.load_reports[lane.name]["stage5_polls"] = polls
            self.load_reports[lane.name]["wheel"] = wheel
            self._pause(self.stage5_poll_interval)

    def _box_cleanup(self) -> None:
        """
        Stop the box's motors after a failed load step.
        """
        self.tighten_up(False)
        self.connection_motor(P.CONN_STOP)
        self.clear_latched_error()

    def _load_attempt(self, lane: AFCLane, attempt: int) -> Tuple[Any, ...]:
        """
        One try of the stock load sequence, up to setting the slot to print mode.

        :param lane: lane to act on
        :param attempt: 0-based attempt number
        :return tuple: (loaded, detail)
        """
        bits = P.slot_bit(lane.index)
        settle = self.stage_settle_time

        self.pre_loading(P.PRELOAD_CLOSE)
        status = self.read_box_status()
        if status not in (None, P.ST_OK, P.ST_UPDATE_STATE):
            self.logger.debug(f"CFS {lane.name}: box reported {P.status_name(status)} before "
                             f"load, clearing")
        self.set_box_mode(P.MODE_IDLE)
        self._pause(settle)

        reply = self.connection_motor(P.CONN_EXTRUDE)
        if reply is None:
            # It may have started anyway: stop it like any other failed step
            self._box_cleanup()
            return False, "box did not answer CTRL_CONNECTION_MOTOR_ACTION"
        self._pause(0.5)
        reply = self.tighten_up(True)
        if reply is None:
            self._box_cleanup()
            return False, "box did not answer TIGHTEN_UP_ENABLE"
        if not reply.ok:
            self._box_cleanup()
            return False, f"TIGHTEN_UP_ENABLE returned {reply.status_name()}"
        self._pause(settle)

        for stage in (0x00, 0x04):
            reply = self.extrude_stage(bits, stage)
            if reply is None:
                self._box_cleanup()
                return False, f"no reply to EXTRUDE_PROCESS stage {stage}"
            if not reply.ok:
                self._box_cleanup()
                return False, f"EXTRUDE_PROCESS stage {stage} returned {reply.status_name()}"
            self._pause(settle)

        stage5_start = self.reactor.monotonic()
        reached, detail = self._stage5_feed(lane)
        self._lane_trace(lane, "stage5_result", reached=reached, detail=detail, attempt=attempt + 1,
                         polls=self.load_reports[lane.name].get("stage5_polls"),
                         wheel=self.load_reports[lane.name].get("wheel"),
                         seconds=round(self.reactor.monotonic() - stage5_start, 2))
        self.logger.debug(f"CFS {lane.name}: stage 5 {detail}")
        if not reached:
            self._box_cleanup()
            # Pull the partial feed back so the next attempt starts clean
            self.retrude_stage(bits, 0x00)
            self._pause(0.5)
            self.retrude_stage(bits, 0x01)
            self.clear_latched_error()
            return False, detail

        # Handoff: the toolhead extruder grabs the filament while the box
        # finishes its stages.
        self._trace_box_state(lane, "toolhead")
        if self.prime1_length > 0:
            self._e_move(self.prime1_length, self.prime1_speed, "prime 1")
        self._trace_box_state(lane, "prime1")
        reply = self.extrude_stage(bits, 0x06)
        self.load_reports[lane.name]["stage6"] = P.status_name(reply.status if reply else None)
        self._trace_box_state(lane, "stage6")
        if self.prime2_length > 0:
            self._e_move(self.prime2_length, self.prime2_speed, "prime 2")
        self._trace_box_state(lane, "prime2")
        reply = self.extrude_stage(bits, 0x07, self.stage7_arg)
        self.load_reports[lane.name]["stage7"] = P.status_name(reply.status if reply else None)
        self._trace_box_state(lane, "stage7")
        if (reply is None
            or not reply.ok):
            stage7 = self.load_reports[lane.name]["stage7"]
            self.logger.warning(f"CFS {lane.name}: stage 7 returned {stage7}")
        self._lane_trace(lane, "handoff", attempt=attempt + 1,
                         stage6=self.load_reports[lane.name]["stage6"],
                         stage7=self.load_reports[lane.name]["stage7"], stage7_arg=self.stage7_arg,
                         toolhead_sensor=self._toolhead_sensor(lane))

        # Mark this slot as the active PRINT slot: the box then runs its own
        # buffer feed loop for the print. Nothing may send SET_BOX_MODE
        # [00][01] (feed/change mode) after this until the next unload.
        mode_reply = self.set_box_mode(P.MODE_PRINT, bits)
        if (mode_reply is None
            or not mode_reply.ok):
            mode_reply = self.set_box_mode(P.MODE_PRINT, bits)
        self.tighten_up(False)
        self.connection_motor(P.CONN_STOP)
        if self.clear_mode_after_load:
            self.clear_latched_error()
        self._trace_box_state(lane, "print_mode")

        if not self._toolhead_sensor(lane):
            return False, "toolhead sensor cleared after the handoff"
        if (mode_reply is None
            or not mode_reply.ok):
            # Without print mode the box won't feed the print
            status = P.status_name(mode_reply.status if mode_reply else None)
            return False, f"box did not enter print mode ({status})"
        return True, "loaded"

    # Load follows the stock sequence tomaspakosta/k1c-cfs-klipper validated on
    # hardware: connection motor -> tighten -> EXTRUDE_PROCESS stages 0, 4, 5
    # (until the toolhead sensor trips) -> prime -> stage 6 -> prime -> stage
    # 7 -> mark slot PRINT. Unload cuts, runs RETRUDE start, retracts the
    # extruder, then RETRUDE finish reels the slot back.
    cmd_AFC_CFS_TOOL_LOAD_help = "Load a CFS lane into the toolhead"

    def cmd_AFC_CFS_TOOL_LOAD(self, lane: AFCLane, gcmd: GCodeCommand) -> None:
        """
        Load this CFS lane to the nozzle. AFC's own tool changes use unit_load_lane
        instead; this runs the same load by hand.

        Usage
        -----
        `AFC_CFS_TOOL_LOAD LANE=<lane>`

        Example
        -------
        ```
        AFC_CFS_TOOL_LOAD LANE=lane1
        ```
        """
        self._tool_load(lane, gcmd=gcmd)

    def unit_load_lane(self, cur_lane: AFCLane, cur_extruder: Any, load_to_gears: bool=False, *,
                       gcmd: AFCGcmd) -> bool:
        """
        AFC's load hook (AFC.load_sequence), used like the ACE's: returns False on a
        failed load so AFC stops without recording the lane as loaded. With a
        custom_load_cmd AFC only checks the toolhead sensor, which can still see
        filament after a failed load.

        :param cur_lane: lane to load
        :param cur_extruder: unused, the lane knows its extruder
        :param load_to_gears: Stop after loading filament to the extruder gears or sensor.
        :param gcmd: command context for the macros, if any
        :return bool: True if the lane is loaded to the nozzle
        """
        if not self._tool_load(cur_lane, load_to_gears, gcmd=gcmd):
            return False
        cur_lane.status = AFCLaneState.TOOL_LOADED
        self.afc.save_vars()
        return True

    def _tool_load(self, lane: AFCLane, load_to_gears: bool=False, *, gcmd: AFCGcmd) -> bool:
        """
        Load a lane to the toolhead sensor: checks, park, then load attempts the push to tool_stn,
        unless load_to_gears is set.

        :param lane: lane to load
        :param gcmd: command context for the macros, if any
        :param load_to_gears: Stop after loading filament to the extruder gears or sensor.
        :return bool: True if the lane is loaded to the nozzle
        """
        self.wait_for_tag_reads()   # a tag read keeps the box busy; finish it first
        started = self.reactor.monotonic()
        slot = P.slot_letter(lane.index)
        self._lane_trace(lane, "load_start", toolhead_sensor=self._toolhead_sensor(lane))
        lane.select_lane(gcmd=gcmd)
        self.afc._check_extruder_temp(lane)
        self.load_reports[lane.name] = {"slot": slot}

        if (not self.online
            and not self.connect()):
            self._lane_fail(lane, f'box is offline ({self.transport.last_error or "no reply"})',
                            gcmd=gcmd)
            return False
        if self._cutter_engaged():
            self._lane_fail(lane, "cutter sensor is engaged; reset the cutter before loading",
                            gcmd=gcmd)
            return False
        if self._toolhead_sensor(lane):
            self._lane_fail(lane, "toolhead sensor already sees filament; unload the other "
                                  "lane first", gcmd=gcmd)
            return False
        mask = self.read_material_mask()
        if (mask is not None
            and not mask & P.slot_bit(lane.index)):
            self._lane_fail(lane, f"no filament in slot {slot}", gcmd=gcmd)
            return False

        if (self.afc.park
            and self.afc.park_cmd):
            self.afc.run_script(
                f"{self.afc.park_cmd} EXTRUDER={lane.extruder_obj.name}", gcmd=gcmd)

        attempts_used = 0
        detail = ""
        with self.operation():
            for attempt in range(self.load_attempts):
                attempts_used = attempt + 1
                self.logger.debug(f"CFS {lane.name}: loading slot {slot}, "
                                 f"try {attempt + 1}/{self.load_attempts}")
                try:
                    ok, detail = self._load_attempt(lane, attempt)
                except Exception as e:
                    self._box_cleanup()
                    ok, detail = False, f"error: {e}"
                    self.logger.debug(traceback.format_exc())
                if ok:
                    break
                self._lane_trace(lane, "load_attempt_failed", attempt=attempt + 1, detail=detail,
                                 toolhead_sensor=self._toolhead_sensor(lane))
                self.logger.warning(f"CFS {lane.name}: load attempt {attempt + 1} failed: {detail}")
                if self._toolhead_sensor(lane):
                    # Filament is stuck in the toolhead; don't keep pushing.
                    break
            else:
                ok = False

        self.load_reports[lane.name]["result"] = detail
        if not ok:
            self._lane_trace(lane, "load_end", ok=False, detail=detail, attempts=attempts_used,
                             seconds=round(self.reactor.monotonic() - started, 2))
            self._lane_fail(lane, f"load failed after {attempts_used} attempt(s): {detail}",
                            gcmd=gcmd)
            return False

        # The handoff already pushed prime1 + prime2 past the sensor.
        remaining = lane.extruder_obj.tool_stn - (self.prime1_length + self.prime2_length)
        tool_stn_push = 0.0
        if (remaining > 0
            and not load_to_gears):
            speed = lane.extruder_obj.tool_load_speed
            if lane.name in self._runout_loading:
                speed = min(speed, self.prime1_speed / 60.0)
            self.afc.move_e_pos(remaining, speed,
                                "CFS tool_stn", wait_tool=True)
            tool_stn_push = remaining
        lane._load_state = True          # our filament now occupies the shared path
        self._mark_tool_state(lane, loaded=True, gcmd=gcmd)
        self._lane_trace(lane, "load_end", ok=True, detail=detail, attempts=attempts_used,
                         tool_stn_push=round(tool_stn_push, 2),
                         seconds=round(self.reactor.monotonic() - started, 2))
        return True

    # Tool unload

    def _run_cutter_sequence(self, lane: AFCLane, *, gcmd: AFCGcmd) -> Optional[str]:
        """
        Run AFC's cut macro. With a cutter switch configured, verify it: the
        switch must have fired during the cut (blade reached the end of its
        travel, if cutter_require_trigger) and be released afterwards. Retries
        the cut.

        :param lane: lane to act on
        :param gcmd: command context the macro runs through
        :return Optional[str]: None, or why the cut failed
        """
        if not self.afc.tool_cut:
            return None
        cutter = self._cutter()
        reason = None
        for attempt in range(max(self.load_attempts, 1) + 1):
            triggers_before = cutter.cutter_trigger_count
            lane.extruder_obj.estats.increase_cut_total()
            self.afc.run_script(
                f"{self.afc.tool_cut_cmd} EXTRUDER={lane.extruder_obj.name}", gcmd=gcmd)
            if not cutter.cutter_sensor_pin:
                self._lane_trace(lane, "cut", attempt=attempt + 1, verified=False)
                return None
            # Let the cut moves finish and the switch report arrive
            self.afc.toolhead.wait_moves()
            start = self.reactor.monotonic()
            self._pause(0.1)
            while self._cutter_engaged():
                if self.reactor.monotonic() - start > cutter.cutter_wait_time:
                    break
                self._pause(0.01)
            released = not self._cutter_engaged()
            fired = cutter.cutter_trigger_count > triggers_before
            self._lane_trace(lane, "cut", attempt=attempt + 1, verified=True, fired=fired,
                             released=released, seconds=round(self.reactor.monotonic() - start, 2))
            if not released:
                reason = "cutter sensor did not release after cutting"
            elif (not fired
                  and cutter.cutter_require_trigger):
                reason = ("cutter switch never fired during the cut (blade did not reach "
                          "the end of its travel; check pin_loc_xy / cut_move_dist)")
            else:
                return None
            self.logger.warning(f"CFS {lane.name}: cut {attempt + 1} not confirmed: {reason}")
        return reason

    def _run_post_cut_macros(self, lane: AFCLane, *, gcmd: AFCGcmd) -> None:
        """
        Park and form a tip after the cut, if enabled.

        :param lane: lane to act on
        :param gcmd: command context the macros run through
        """
        if (self.afc.park
            and self.afc.park_cmd):
            self.afc.run_script(
                f"{self.afc.park_cmd} EXTRUDER={lane.extruder_obj.name}", gcmd=gcmd)
        if self.afc.form_tip:
            if self.afc.form_tip_cmd == "AFC":
                self.printer.lookup_object("AFC_form_tip").tip_form()
            elif self.afc.form_tip_cmd:
                self.afc.run_script(self.afc.form_tip_cmd, gcmd=gcmd)

    def _retract_to_box(self, lane: AFCLane) -> Tuple[Any, ...]:
        """
        After the cut, stock order (Hi captures, confirmed on a K1):
          1. RETRUDE stage 0 (START) while the extruder gears still hold the
             filament: the box pulls the buffer to its empty limit. With the
             end already free it reels slack and fails RETRUDE_ERR2.
          2. Extruder retract, just far enough to clear the gears
             (unload_retract_steps). The box doesn't reel and the buffer
             only takes up slack toward the toolhead, so retracting further
             makes the gears click.
          3. RETRUDE stage 1 (FINISH): the box reels the slot back and
             answers when it has finished.

        :param lane: lane to act on
        :return tuple: (unloaded, detail)
        """
        bits = P.slot_bit(lane.index)
        self.pre_loading(P.PRELOAD_CLOSE)
        self.set_box_mode(P.MODE_IDLE)
        self._pause(self.stage_settle_time)

        if self.unload_tip_wiggle:
            for dist, speed in TIP_WIGGLE_STEPS:
                self._e_move(dist, speed, "tip wiggle")

        started = self.reactor.monotonic()
        reply = self.retrude_stage(bits, 0x00)
        start_status = P.status_name(reply.status if reply else None)
        self._lane_trace(lane, "retrude_start", status=start_status,
                         seconds=round(self.reactor.monotonic() - started, 2),
                         toolhead_sensor=self._toolhead_sensor(lane))
        # No reply in stage_timeout means the box may not have pulled the buffer back at all,
        # and the buffer can't take filament pushed back toward the box, so retracting out of
        # the gears could jam: stop. An error status is an answer (e.g. RETRUDE_ERR2, end
        # already free), and FINISH can recover it.
        if reply is None:
            return False, "box did not answer RETRUDE start"
        if not reply.ok:
            # FINISH still works on its own (it recovered a failed unload on
            # the K1), so carry on rather than leave filament in the path.
            self.logger.warning(f"CFS {lane.name}: RETRUDE start returned {start_status}")

        for i, (dist, speed) in enumerate(self.unload_retract_steps):
            self._e_move(-dist, speed, f"unload retract {i + 1}")
            self._lane_trace(lane, "retract_step", step=i + 1, mm=dist, speed=speed,
                             toolhead_sensor=self._toolhead_sensor(lane))

        started = self.reactor.monotonic()
        reply = self.retrude_stage(bits, 0x01)
        finish_status = P.status_name(reply.status if reply else None)
        reel_seconds = round(self.reactor.monotonic() - started, 2)
        done = reply is not None and reply.ok
        self.clear_latched_error()
        self._lane_trace(lane, "reel", done=done, replies=[start_status, finish_status],
                         seconds=reel_seconds, toolhead_sensor=self._toolhead_sensor(lane))

        deadline = self.reactor.monotonic() + self.unload_timeout
        while self._toolhead_sensor(lane):
            if self.reactor.monotonic() > deadline:
                return False, (f"toolhead sensor still triggered {self.unload_timeout:.0f}s "
                               f"after reel-back (box start {start_status}, finish "
                               f"{finish_status})")
            self._pause(0.5)
        if not done:
            return False, (f"box did not confirm reel-back (start {start_status}, "
                           f"finish {finish_status})")
        return True, f"reeled back in {reel_seconds:.1f}s"

    cmd_AFC_CFS_TOOL_UNLOAD_help = "Unload a CFS lane from the toolhead back to the box"

    def cmd_AFC_CFS_TOOL_UNLOAD(self, lane: AFCLane, gcmd: GCodeCommand) -> None:
        """
        Cut and unload this CFS lane back to the box. AFC's own tool changes use
        unit_unload_lane instead; this runs the same unload by hand.

        Usage
        -----
        `AFC_CFS_TOOL_UNLOAD LANE=<lane>`

        Example
        -------
        ```
        AFC_CFS_TOOL_UNLOAD LANE=lane1
        ```
        """
        self._tool_unload(lane, gcmd=gcmd)

    def unit_unload_lane(self, cur_lane: AFCLane, cur_extruder: Any, *, gcmd: AFCGcmd) -> bool:
        """
        AFC's unload hook (AFC.unload_sequence), used like the ACE's: returns False on a
        failed unload so AFC stops without recording the tool as unloaded, which a
        custom_unload_cmd can't do.

        :param cur_lane: lane to unload
        :param cur_extruder: unused, the lane knows its extruder
        :param gcmd: command context for the macros, if any
        :return bool: True if the lane is back in the box
        """
        cur_lane.status = AFCLaneState.TOOL_UNLOADING
        if not self._tool_unload(cur_lane, gcmd=gcmd):
            return False
        if self.afc.post_unload_macro is not None:
            self.afc.run_script(self.afc.post_unload_macro, gcmd=gcmd)
        cur_lane.status = AFCLaneState.NONE
        return True

    def _tool_unload(self, lane: AFCLane, *, gcmd: AFCGcmd) -> bool:
        """
        Cut, then RETRUDE start, extruder retract and RETRUDE finish (see _retract_to_box).
        A failure goes to AFC's error handling.

        :param lane: lane to unload
        :param gcmd: command context for the macros, if any
        :return bool: True if the lane is back in the box
        """
        self.wait_for_tag_reads()   # a tag read keeps the box busy; finish it first
        started = self.reactor.monotonic()
        self._lane_trace(lane, "unload_start", toolhead_sensor=self._toolhead_sensor(lane))
        lane.select_lane(gcmd=gcmd)
        self.afc._check_extruder_temp(lane)
        lane.disable_buffer()

        if lane.name in self._runout_pending or lane.name in self._runout_swapping:
            if self._toolhead_sensor(lane):
                self._lane_fail(lane, "runout tail is still in the toolhead", gcmd=gcmd)
                return False
            self._runout_pending.discard(lane.name)
            if self.afc.park and self.afc.park_cmd:
                self.afc.run_script(
                    f"{self.afc.park_cmd} EXTRUDER={lane.extruder_obj.name}", gcmd=gcmd)
            lane._load_state = False
            self._mark_tool_state(lane, loaded=False, gcmd=gcmd)
            self._lane_trace(lane, "runout_tail_cleared")
            return True

        if (not self.online
            and not self.connect()):
            self._lane_fail(lane, f'box is offline ({self.transport.last_error or "no reply"})',
                            gcmd=gcmd)
            return False
        if self._cutter_engaged():
            self._lane_fail(lane, "cutter sensor is engaged before cutting; check the cutter "
                                  "lever", gcmd=gcmd)
            return False
        cut_problem = self._run_cutter_sequence(lane, gcmd=gcmd)
        if cut_problem:
            self._lane_fail(lane, cut_problem, gcmd=gcmd)
            return False
        self._run_post_cut_macros(lane, gcmd=gcmd)

        with self.operation():
            try:
                ok, detail = self._retract_to_box(lane)
            except Exception as e:
                self.clear_latched_error()
                ok, detail = False, f"error: {e}"
                self.logger.debug(traceback.format_exc())

        self.logger.debug(f"CFS {lane.name}: unload {detail}")
        self._lane_trace(lane, "unload_end", ok=ok, detail=detail,
                         seconds=round(self.reactor.monotonic() - started, 2))
        if not ok:
            self._lane_fail(lane, f"unload failed: {detail}", gcmd=gcmd)
            return False
        lane._load_state = False         # reeled back past the merge
        self._mark_tool_state(lane, loaded=False, gcmd=gcmd)
        return True

    def _mark_tool_state(self, lane: AFCLane, loaded: bool, *, gcmd: AFCGcmd) -> None:
        """
        Record the tool state in AFC. AFC's own TOOL_LOAD/TOOL_UNLOAD flow
        does this after our custom command returns, but running
        AFC_CFS_TOOL_LOAD/UNLOAD directly would otherwise leave AFC thinking
        nothing (or the old lane) is in the toolhead. Setting it twice is
        harmless.

        :param lane: lane to act on
        :param loaded: True after a load, False after an unload
        :param gcmd: command context the led macros are run through, if any
        """
        try:
            if loaded:
                lane.set_tool_loaded(normal_toolchange=True, gcmd=gcmd)
            else:
                lane.set_tool_unloaded(normal_toolchange=True, gcmd=gcmd)
            self.afc.save_vars()
        except Exception as e:
            self.logger.warning(f"CFS {lane.name}: could not record tool state: {e}")

    cmd_AFC_CFS_EJECT_help = "Reel a CFS lane's filament back into the box (box motors only)"

    def cmd_AFC_CFS_EJECT(self, lane: AFCLane, gcmd: GCodeCommand) -> None:
        """
        Reel this lane's filament back into the box using only the box
        motors. For filament that stopped short of the extruder gears (an
        interrupted load); filament in the toolhead needs AFC_CFS_TOOL_UNLOAD.

        Usage
        -----
        `AFC_CFS_EJECT LANE=<lane>`

        Example
        -------
        ```
        AFC_CFS_EJECT LANE=lane1
        ```
        """
        self.wait_for_tag_reads()
        if (not self.online
            and not self.connect()):
            error_str = f"CFS {lane.name}: box is offline"
            raise gcmd.error(error_str)
        ok, detail = self.reel_back(lane)
        gcmd.respond_info(f"CFS {lane.name} (slot {P.slot_letter(lane.index)}) eject: {detail}")
        if not ok:
            error_str = f"CFS {lane.name}: eject did not finish cleanly: {detail}"
            raise gcmd.error(error_str)

    cmd_AFC_CFS_READ_TAG_help = "Read a CFS lane's RFID tag and set its color/material"

    def cmd_AFC_CFS_READ_TAG(self, lane: AFCLane, gcmd: GCodeCommand) -> None:
        """
        Read this lane's RFID tag (Creality format) and set the lane's color,
        material and weight from it, or its Spoolman spool if the tag carries
        an ID. Not during a print or with the lane loaded. Without a tag the
        box can be busy for about a minute.

        SPIN=0 skips turning the slot first; APPLY=0 only reports the tag.

        Usage
        -----
        `AFC_CFS_READ_TAG LANE=<lane> [SPIN=<0|1>] [APPLY=<0|1>]`

        Example
        -------
        ```
        AFC_CFS_READ_TAG LANE=lane1 APPLY=0
        ```
        """
        slot = P.slot_letter(lane.index)
        if (not self.online
            and not self.connect()):
            error_str = f"CFS {lane.name}: box is offline"
            raise gcmd.error(error_str)
        blocker = self.tag_read_blocker(lane)
        if blocker is not None:
            error_str = f"CFS {lane.name}: can't read the tag now ({blocker.value})"
            raise gcmd.error(error_str)
        spin = gcmd.get_int("SPIN", 1 if self.rfid_spin else 0, minval=0, maxval=1)
        tag = self.read_tag(lane, spin=bool(spin))
        if tag is None:
            gcmd.respond_info(f"CFS {lane.name} (slot {slot}): no tag found")
            return
        record = tag["record"]
        gcmd.respond_info(f"CFS {lane.name} (slot {slot}) tag: {self._tag_summary(tag)}\n"
                          f"  record {record}")
        if gcmd.get_int("APPLY", 1, minval=0, maxval=1):
            for cmd in self.apply_tag(lane, tag, gcmd=gcmd):
                gcmd.respond_info("  " + cmd)

    # RFID tags

    def on_filament_insert(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        Spool inserted: AFC's event, then a tag read if rfid_read is on.

        :param lane: lane to act on
        :param gcmd: command context the insert is run through, if any
        """
        super().on_filament_insert(lane, gcmd=gcmd)
        if self.rfid_read:
            self.queue_tag_read(lane, self.rfid_insert_delay)

    def on_filament_remove(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        Spool removed: forget its tag and any queued read.

        :param lane: lane to act on
        :param gcmd: command context the removal is run through, if any
        """
        super().on_filament_remove(lane, gcmd=gcmd)
        self._rfid_queue.pop(lane.name, None)
        self.lane_tags.pop(lane.name, None)

    def _queue_startup_tag_reads(self) -> None:
        """
        Once per Klipper start, after PREP: queue a tag read for every slot
        with a spool (they run one at a time, never during a print).
        """
        if (not self.rfid_read_at_startup
            or self._rfid_startup_queued):
            return
        if (self.material_mask is None
            or not self.lanes
            or not all(lane._afc_prep_done for lane in self.lanes.values())):
            return
        self._rfid_startup_queued = True
        for lane in self.lanes.values():
            if self.material_mask & P.slot_bit(lane.index):
                self.queue_tag_read(lane, self.rfid_startup_delay)

    def queue_tag_read(self, lane: AFCLane, delay: float = 0.) -> None:
        """
        Read this lane's tag once the box is free (never during a print).

        :param lane: lane to act on
        :param delay: seconds to wait first
        """
        due = self.reactor.monotonic() + delay
        self._rfid_queue[lane.name] = due
        if self._rfid_timer is None:
            self._rfid_timer = self.reactor.register_timer(self._rfid_tick, due)
        else:
            self.reactor.update_timer(self._rfid_timer, min(self._rfid_queue.values()))

    def tag_read_blocker(self, lane: AFCLane) -> Optional[TagReadBlocker]:
        """
        Why this lane's tag can't be read right now, or None.

        :param lane: lane to act on
        :return Optional[TagReadBlocker]: reason, or None
        """
        if self.afc.function.in_print():
            return TagReadBlocker.PRINTING
        if not self.online:
            return TagReadBlocker.OFFLINE
        if (self.bus.operation_active
            or self.transport.busy):
            return TagReadBlocker.BUSY
        if (lane.tool_loaded
            or (self.connected_mask is not None
                and self.connected_mask & P.slot_bit(lane.index))):
            return TagReadBlocker.LOADED
        # Untested: turning one slot while another of this box is loaded
        # (that slot is in print mode). Wait until the box is unloaded.
        if (self.connected_mask
            or any(other.tool_loaded for other in self.lanes.values())):
            return TagReadBlocker.OTHER_LOADED
        if (self.material_mask is not None
            and not self.material_mask & P.slot_bit(lane.index)):
            return TagReadBlocker.EMPTY
        return None

    def _rfid_tick(self, eventtime: float) -> float:
        """
        Timer: read the next queued tag when nothing blocks it.

        :param eventtime: reactor time
        :return float: next wake time
        """
        if not self._rfid_queue:
            self._rfid_timer = None
            return self.reactor.NEVER
        name, due = min(self._rfid_queue.items(), key=lambda kv: kv[1])
        if due > eventtime:
            return due
        lane = self.lanes.get(name)
        if lane is None:
            self._rfid_queue.pop(name, None)
            return eventtime
        blocker = self.tag_read_blocker(lane)
        if blocker in BLOCKS_FOR_GOOD:
            self._rfid_queue.pop(name, None)
        elif blocker is not None:
            # Try again later (after the print, once the box is free)
            self._rfid_queue[name] = eventtime + 10.0
        else:
            self._rfid_queue.pop(name, None)
            try:
                tag = self.read_tag(lane)
                if tag is not None:
                    self.apply_tag(lane, tag, gcmd="callback")
            except Exception:
                self.logger.warning(f"CFS {lane.name}: tag read failed\n{traceback.format_exc()}")
        if not self._rfid_queue:
            self._rfid_timer = None
            return self.reactor.NEVER
        return min(self._rfid_queue.values())

    def read_tag(self, lane: AFCLane, spin: Optional[bool] = None) -> Optional[Dict[str, Any]]:
        """
        Ask the box for a slot's tag. Like stock BOX_INFO_REFRESH, the slot is turned
        first (SET_PRE_LOADING RUN) so the reader can see the tag.

        :param lane: lane to act on
        :param spin: turn the slot first, default rfid_spin
        :return Optional[Dict[str, Any]]: the decoded tag, or None
        """
        spin = self.rfid_spin if spin is None else spin
        bits = P.slot_bit(lane.index)
        record = None
        replies = []
        try:
            with self.operation():
                self._rfid_busy = True
                if spin:
                    # Answered once the box is done; with no tag that can be
                    # over 90 s. Never resent: a timeout means slow, not lost,
                    # and a second RUN makes the box search all over again.
                    self.pre_loading(P.PRELOAD_RUN, bits, timeout=self.rfid_busy_timeout,
                                     retries=0)
                for attempt in range(self.rfid_read_attempts):
                    reply = self.request(P.GET_RFID, bytes([bits]), timeout=2.0)
                    if reply is not None:
                        replies.append(P.decode_ascii(reply.data))
                        record = P.parse_rfid_reply(reply.data).get(lane.index)
                        if record:
                            break
                    if attempt + 1 < self.rfid_read_attempts:
                        self.reactor.pause(self.reactor.monotonic() + self.rfid_retry_interval)
                if spin:
                    self.pre_loading(P.PRELOAD_CLOSE)
        finally:
            self._rfid_busy = False
        tag = P.decode_rfid_record(record, self.rfid_materials) if record else None
        self.lane_tags[lane.name] = tag
        self.trace.event("rfid", lane=lane.name, slot=P.slot_letter(lane.index), spin=spin,
                         replies=replies, tag=tag)
        # A found tag is news; "none" from an automatic read isn't
        log = self.logger.info if tag is not None else self.logger.debug
        log(f"CFS {lane.name}: slot {P.slot_letter(lane.index)} tag: {self._tag_summary(tag)}")
        return tag

    @staticmethod
    def _tag_summary(tag: Optional[Dict[str, Any]]) -> str:
        """
        One-line description of a tag for the console.

        :param tag: decoded tag, or None
        :return str: summary
        """
        if tag is None:
            return "none"
        parts = [tag["material"] or f'material code {tag["material_code"]}']
        if tag["color"]:
            parts.append("#" + tag["color"])
        if tag["weight"]:
            parts.append(f'{tag["weight"]} g')
        if tag["spool_id"]:
            parts.append(f'Spoolman spool {tag["spool_id"]}')
        return ", ".join(parts)

    def apply_tag(self, lane: AFCLane, tag: Dict[str, Any], *, gcmd: AFCGcmd) -> List[str]:
        """
        Set the lane from its tag with AFC's own commands. A Spoolman ID on
        the tag wins; a lane that already has a Spoolman spool is left alone.

        :param lane: lane to act on
        :param tag: decoded tag
        :param gcmd: command context to run them through
        :return List[str]: the commands run
        """
        cmds = []
        if (tag.get("spool_id")
            and self.afc.spoolman is not None):
            cmds.append(f'SET_SPOOL_ID LANE={lane.name} SPOOL_ID={tag["spool_id"]}')
        elif lane.spool_id:
            self.logger.info(f"CFS {lane.name}: lane has Spoolman spool {lane.spool_id}; "
                             f"tag not applied")
        else:
            if tag.get("color"):
                cmds.append(f'SET_COLOR LANE={lane.name} COLOR={tag["color"]}')
            if tag.get("material"):
                cmds.append(f'SET_MATERIAL LANE={lane.name} MATERIAL={tag["material"]}')
            elif tag.get("material_code"):
                code = tag["material_code"]
                self.logger.info(
                    f"CFS {lane.name}: material code {code} isn't known; add it to "
                    f"rfid_materials in [AFC_CFS {self.name}], e.g. rfid_materials: {code}=PETG")
            if tag.get("weight"):
                cmds.append(f'SET_WEIGHT LANE={lane.name} WEIGHT={tag["weight"]}')
        for cmd in cmds:
            self.afc.run_script(cmd, gcmd=gcmd)
        return cmds

    def apply_lane_state(self, cur_lane: AFCLane, present: bool, *, gcmd: AFCGcmd) -> str:
        """
        Set a lane's presence and LEDs from the box's sensor.

        :param cur_lane: lane to act on
        :param present: a spool is in the slot
        :param gcmd: command context the led macros are run through, if any
        :return str: status message for PREP
        """
        cur_lane.prep_state = present
        set_lane_sensors(cur_lane, present, self.connected_mask)
        if not present:
            self.lane_not_ready(cur_lane, gcmd=gcmd)
            return "EMPTY READY FOR SPOOL"
        self.lane_loaded(cur_lane, gcmd=gcmd)
        msg = "FILAMENT PRESENT"
        if (cur_lane.tool_loaded
                and cur_lane.extruder_obj is not None
                and cur_lane.extruder_obj.lane_loaded == cur_lane.name):
            self.ensure_print_mode(cur_lane)
            if self.afc.current == cur_lane.name:
                self.lane_tool_loaded(cur_lane, gcmd=gcmd)
            else:
                self.lane_tool_loaded_idle(cur_lane, gcmd=gcmd)
            msg += " in ToolHead"
        return msg

    def prep_load(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        Nothing to do: the box draws an inserted spool in itself.

        :param lane: lane to act on
        :param gcmd: command context, unused here but accepted for interface parity
        """
        return

    def prep_post_load(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        Nothing to do after a CFS insert.

        :param lane: lane to act on
        :param gcmd: command context, unused here but accepted for interface parity
        """
        return

    def eject_lane(self, lane: AFCLane, gcmd: AFCGcmd) -> None:
        """
        AFC's eject hook: reel a lane back onto its spool.

        :param lane: lane to act on
        :param gcmd: command context, unused here but accepted for interface parity
        """
        if lane.name in self._runout_swapping:
            self._lane_trace(lane, "runout_eject_skipped")
            return
        ok, detail = self.reel_back(lane)
        log = self.logger.info if ok else self.logger.error
        log(f"CFS {self.name}: eject {lane.name}: {detail}")

    def reel_back(self, lane: AFCLane) -> Tuple[Any, ...]:
        """
        Reel a slot's filament back into the box with the box motors only.
        Only valid while the filament is short of the extruder gears (e.g.
        after a load that stopped before the handoff); filament gripped by the
        extruder needs a full unload instead.

        :param lane: lane to act on
        :return tuple: (done, detail)
        """
        if lane.tool_loaded:
            return False, "lane is loaded in the toolhead; use AFC_CFS_TOOL_UNLOAD"
        bits = P.slot_bit(lane.index)
        self.trace.event("eject_start", lane=lane.name, slot=P.slot_letter(lane.index))
        started = self.reactor.monotonic()
        with self.operation():
            done, replies = self.reel_slot(bits)
        toolhead_clear = not lane.get_toolhead_pre_sensor_state()
        seconds = round(self.reactor.monotonic() - started, 2)
        ok = toolhead_clear and done
        if done:
            lane._load_state = False     # out of the shared path
        stages = "/".join(replies)
        box = "finished" if done else "did not confirm"
        sensor = "clear" if toolhead_clear else "STILL TRIGGERED"
        detail = f"retrude stages {stages}, box {box}, toolhead sensor {sensor}"
        self.trace.event("eject_end", lane=lane.name, ok=ok, detail=detail, seconds=seconds)
        return ok, detail

    def reel_slot(self, bits: int) -> Tuple[Any, ...]:
        """
        Reel a slot back into the box: pre-loading off, box idle, then
        RETRUDE_PROCESS stage 0 and stage 1. The caller holds operation().
        Stage 1 is the reel-back itself and is only answered once it has
        finished (12.4s for 1.5m on a K1), so its OK means "done"; generic
        check-ins just answer OK while idle and say nothing.

        :param bits: slot bit
        :return tuple: (done, stage reply names)
        """
        self.pre_loading(P.PRELOAD_CLOSE)
        self.set_box_mode(P.MODE_IDLE)
        self.reactor.pause(self.reactor.monotonic() + self.stage_settle_time)
        replies = []
        reply = self.retrude_stage(bits, 0x00)
        replies.append(P.status_name(reply.status if reply else None))
        # A failed start (RETRUDE_ERR2 when nothing holds the far end) doesn't
        # stop the finish from reeling the slot back, so always send it, unless
        # the box isn't answering at all.
        if reply is not None:
            self.reactor.pause(self.reactor.monotonic() + 0.3)
            reply = self.retrude_stage(bits, 0x01)
            replies.append(P.status_name(reply.status if reply else None))
        done = reply is not None and reply.ok and len(replies) == 2
        self.clear_latched_error()
        return done, replies

    def move_to_hub(self, lane: AFCLane, dist: float, dir: MoveDirection,
                    use_homing: bool = True, speed_mode: Optional[SpeedMode] = None,
                    assist_active: Optional[AssistActive] = None, *,
                    gcmd: AFCGcmd) -> Tuple[Any, ...]:
        """
        Not used: the box feeds its own filament.

        :param lane: lane to act on
        :param dist: unused
        :param dir: unused
        :param use_homing: unused
        :param speed_mode: unused
        :param assist_active: unused
        :param gcmd: unused
        :return tuple: (False, 0, AFCMoveWarning.ERROR)
        """
        self.logger.debug(f"CFS {self.name}: move_to_hub not supported, box handles feeding")
        return False, 0, AFCMoveWarning.ERROR

    def load_then_home(self, lane: AFCLane, distance: float, assist_active: AssistActive,
                       endstop: AFCHomingPoints, gcmd: AFCGcmd) -> Tuple[Any, ...]:
        """
        Not used: the box feeds its own filament.

        :param lane: lane to act on
        :param distance: unused
        :param assist_active: unused
        :param endstop: unused
        :param gcmd: unused
        :return tuple: (False, 0, AFCMoveWarning.ERROR)
        """
        self.logger.debug(f"CFS {self.name}: load_then_home not supported, box handles feeding")
        return False, 0, AFCMoveWarning.ERROR

    def calibrate_lane(self, cur_lane: AFCLane, tol: float, gcmd: AFCGcmd) -> Tuple[Any, ...]:
        """
        CFS lanes have nothing to calibrate.

        :param cur_lane: lane to act on
        :param tol: unused
        :param gcmd: unused
        :return tuple: (False, message, 0.0)
        """
        return False, self.CALIBRATION_UNSUPPORTED, 0.0

    def calibrate_bowden(self, cur_lane: AFCLane, dis: float, tol: float,
                         gcmd: AFCGcmd) -> Tuple[Any, ...]:
        """
        CFS lanes have nothing to calibrate.

        :param cur_lane: lane to act on
        :param dis: unused
        :param tol: unused
        :param gcmd: unused
        :return tuple: (False, message, 0.0)
        """
        return False, self.CALIBRATION_UNSUPPORTED, 0.0

    def prep_capture_td1(self, cur_lane: AFCLane, gcmd: AFCGcmd) -> Tuple[Any, ...]:
        """
        AFC's hook for capture_td1_when_loaded during PREP. The box feeds the filament and can't
        stop it at a TD-1, so say so instead of letting AFC try its stepper path.

        :param cur_lane: lane to act on
        :param gcmd: command context, unused here but accepted for interface parity
        :return tuple: (False, message), which tells AFC the capture was handled here
        """
        message = f"CFS {cur_lane.name}: TD-1 capture isn't supported on CFS lanes"
        self.logger.info(f"{message}; ignoring capture_td1_when_loaded")
        return False, message

    def calibrate_td1(self, cur_lane: AFCLane, dis: float, tol: float,
                      gcmd: AFCGcmd) -> Tuple[Any, ...]:
        """
        CFS lanes have nothing to calibrate.

        :param cur_lane: lane to act on
        :param dis: unused
        :param tol: unused
        :param gcmd: unused
        :return tuple: (False, message, 0.0)
        """
        return False, self.CALIBRATION_UNSUPPORTED, 0.0

    def cmd_UNIT_CALIBRATION(self, gcmd: GCodeCommand) -> None:
        """
        CFS lanes are fed by the box itself, so there is nothing to calibrate. Shows a prompt saying
        so.

        Usage
        -----
        `UNIT_CALIBRATION UNIT=<unit>`

        Example
        -------
        ```
        UNIT_CALIBRATION UNIT=CFS_1
        ```
        """
        prompt = AFCprompt(gcmd, self.logger)
        prompt.create_custom_p(f"{self.name} Calibration",
                               self.CALIBRATION_UNSUPPORTED, cancel=True)

    def cmd_UNIT_LANE_CALIBRATION(self, gcmd: GCodeCommand) -> None:
        """
        Same as UNIT_CALIBRATION: nothing to calibrate on a CFS.

        Usage
        -----
        `UNIT_LANE_CALIBRATION UNIT=<unit>`

        Example
        -------
        ```
        UNIT_LANE_CALIBRATION UNIT=CFS_1
        ```
        """
        self.cmd_UNIT_CALIBRATION(gcmd)

    def cmd_UNIT_BOW_CALIBRATION(self, gcmd: GCodeCommand) -> None:
        """
        Same as UNIT_CALIBRATION: nothing to calibrate on a CFS.

        Usage
        -----
        `UNIT_BOW_CALIBRATION UNIT=<unit>`

        Example
        -------
        ```
        UNIT_BOW_CALIBRATION UNIT=CFS_1
        ```
        """
        self.cmd_UNIT_CALIBRATION(gcmd)

    def cmd_AFC_UNIT_TD_ONE_CALIBRATION(self, gcmd: GCodeCommand) -> None:
        """
        Same as UNIT_CALIBRATION: nothing to calibrate on a CFS.

        Usage
        -----
        `AFC_UNIT_TD_ONE_CALIBRATION UNIT=<unit>`

        Example
        -------
        ```
        AFC_UNIT_TD_ONE_CALIBRATION UNIT=CFS_1
        ```
        """
        self.cmd_UNIT_CALIBRATION(gcmd)

    # Gcode

    cmd_AFC_CFS_STATUS_help = "Query a CFS box and report its state"

    def cmd_AFC_CFS_STATUS(self, gcmd: GCodeCommand) -> None:
        """
        Query this CFS box and report its state: version, filament per slot,
        buffer, measuring wheel, cutter sensor, temperature, humidity, link
        counters and lanes.

        Usage
        -----
        `AFC_CFS_STATUS UNIT=<unit>`

        Example
        -------
        ```
        AFC_CFS_STATUS UNIT=CFS_1
        ```
        """
        with self.operation():
            if not self.online:
                self.connect()
            if not self.online:
                error = self.transport.last_error or "no reply"
                gcmd.respond_info(f"CFS {self.name}: offline ({error})")
                return
            material = self.read_material_mask()
            connected = self.read_connected_mask()
            buffer_state = self.read_buffer_state()
            box_status = self.read_box_status()
            wheel = self.read_measuring_wheel()

        def slots(mask: Optional[int]) -> str:
            """
            Slot letters in a mask.

            :param mask: slot bitmask, or None
            :return str: e.g. 'A,C', 'none' or '?'
            """
            if mask is None:
                return "?"
            return ",".join(P.slot_letter(i) for i in P.bits_to_slots(mask)) or "none"

        buffer_names = {P.BUFFER_MIDDLE: "middle", P.BUFFER_FULL: "full",
                        P.BUFFER_EMPTY: "empty"}
        seen_uid = self.seen_uid.hex() if self.seen_uid else "?"
        uid_note = ""
        if (self.box_uid
            and self.seen_uid != self.box_uid):
            uid_note = f" (box_uid is {self.box_uid.hex()})"
        wheel_text = f"{wheel:.2f} mm" if wheel is not None else "?"
        temperature_text = f"{self.temperature} C" if self.temperature is not None else "?"
        humidity_text = f"{self.humidity} %" if self.humidity is not None else "?"
        if not self.cutter_sensor_pin:
            cutter_text = "not configured"
        elif self.cutter_sensor_state:
            cutter_text = "triggered"
        else:
            cutter_text = "open"
        link = self.transport
        lines = [
            f"CFS {self.name} @ {self.serial_path} addr {self.box_addr}",
            f'  version: {self.version_sn or "unknown"}',
            f"  box uid: {seen_uid}{uid_note}",
            f"  box state: {P.status_name(box_status)}",
            f"  filament present: {slots(material)}",
            f"  connected slot: {slots(connected)}",
            f"  buffer: {buffer_names.get(buffer_state, P.status_name(buffer_state))}",
            f"  measuring wheel: {wheel_text}",
            f"  cutter sensor: {cutter_text}",
            f"  temperature: {temperature_text}",
            f"  humidity: {humidity_text}",
            f"  link: tx {link.tx_count} rx {link.rx_count} timeouts {link.timeouts} "
            f"crc errors {link._parser.crc_errors}",
            f"  trace: {self._trace_summary()}",
        ]
        for lane in self.lanes.values():
            present = material is not None and material & P.slot_bit(lane.index)
            state = "present" if present else "empty"
            line = f"  {lane.name} -> slot {P.slot_letter(lane.index)}: {state}"
            if lane.name in self.lane_tags:
                line += f", tag: {self._tag_summary(self.lane_tags[lane.name])}"
            lines.append(line)
        gcmd.respond_info("\n".join(lines))

    cmd_AFC_CFS_RECONNECT_help = "Close and reopen the link to a CFS box"

    def cmd_AFC_CFS_RECONNECT(self, gcmd: GCodeCommand) -> None:
        """
        Close and reopen the link to a box and check it answers. The port stays open if other boxes
        share the chain.

        Usage
        -----
        `AFC_CFS_RECONNECT UNIT=<unit>`

        Example
        -------
        ```
        AFC_CFS_RECONNECT UNIT=CFS_1
        ```
        """
        with self.operation():
            if len(self.bus.units) == 1:      # other boxes on the chain keep the port
                self.transport.close()
            self.online = False
            ok = self.connect()
        state = "online" if ok else f'offline ({self.transport.last_error or "no reply"})'
        gcmd.respond_info(f"CFS {self.name}: {state}")

    def _trace_summary(self) -> str:
        """
        Trace state for AFC_CFS_STATUS.

        :return str: summary
        """
        if not self.trace_file:
            return "off (set trace_file to enable)"
        if not self.trace.enabled:
            return f"paused ({self.trace.last_error or self.trace.path})"
        extra = f", {self.trace.dropped} dropped" if self.trace.dropped else ""
        return f"recording to {self.trace.path} ({self.trace.written} events{extra})"

    cmd_AFC_CFS_TRACE_help = "Control the CFS trace recording or add a marker to it"

    def cmd_AFC_CFS_TRACE(self, gcmd: GCodeCommand) -> None:
        """
        Pause/resume the trace or write a marker into it (e.g. before a test).

        Usage
        -----
        `AFC_CFS_TRACE UNIT=<unit> [ENABLE=<0|1>] [MARK=<text>]`

        Example
        -------
        ```
        AFC_CFS_TRACE UNIT=CFS_1 MARK="test plan step 4, slot A"
        ```
        """
        enable = gcmd.get_int("ENABLE", None, minval=0, maxval=1)
        mark = gcmd.get("MARK", None)
        if enable is not None:
            if enable:
                if not self.trace_file:
                    error_str = f"CFS {self.name}: set trace_file in [AFC_CFS {self.name}] first"
                    raise gcmd.error(error_str)
                self.trace.start()
                self.trace.event("trace_resume")
            else:
                self.trace.event("trace_pause")
                self.trace.enabled = False
        if mark is not None:
            self.trace.event("mark", text=mark)
        gcmd.respond_info(f"CFS {self.name} trace: {self._trace_summary()}")

    cmd_AFC_CFS_RAW_help = "Send one raw CFS frame (debugging only)"

    def cmd_AFC_CFS_RAW(self, gcmd: GCodeCommand) -> None:
        """
        Send a single raw request to the box and print the reply. For protocol
        bring-up only: motor commands sent this way bypass all of AFC's safety.

        Usage
        -----
        `AFC_CFS_RAW UNIT=<unit> FN=<hex> [DATA=<hex>] [ADDR=<int>] [STATUS=<hex>] [TIMEOUT=<s>]`

        Example
        -------
        ```
        AFC_CFS_RAW UNIT=CFS_1 FN=08 DATA=00
        ```
        """
        fn = int(gcmd.get("FN"), 16)
        data = bytes.fromhex(gcmd.get("DATA", ""))
        addr = gcmd.get_int("ADDR", self.box_addr)
        status = int(gcmd.get("STATUS", "FF"), 16)
        timeout = gcmd.get_float("TIMEOUT", 2.0, above=0.)
        with self.operation():
            reply = self.transport.request(addr, fn, data, status=status, timeout=timeout,
                                           retries=0)
        tx = P.encode_frame(addr, status, fn, data).hex()
        if reply is None:
            gcmd.respond_info(f"TX {tx}\nRX (no reply)")
        else:
            gcmd.respond_info(f"TX {tx}\nRX {reply.hex()} status={reply.status_name()} "
                              f"data={reply.data.hex()}")

    def get_status(self, eventtime: Optional[float] = None) -> Dict[str, Any]:
        """
        AFC's unit status plus the box state and per-lane CFS details.

        :param eventtime: reactor time
        :return Dict[str, Any]: status
        """
        response: Dict[str, Any] = super().get_status(eventtime)
        response["cfs"] = {
            "online": self.online,
            "box_addr": self.box_addr,
            "version": self.version_sn,
            "material_mask": self.material_mask,
            "connected_mask": self.connected_mask,
            "buffer_state": self.buffer_state,
            "box_status": P.status_name(self.box_status) if self.box_status is not None else None,
            "temperature": self.temperature,
            "humidity": self.humidity,
            "cutter_sensor": self.cutter_sensor_state if self.cutter_sensor_pin else None,
            "trace": self.trace.path if self.trace.enabled else None,
            "lanes": {
                lane.name: {
                    "slot": P.slot_letter(lane.index),
                    "present": self.present_last.get(lane.name),
                    "last_load": dict(self.load_reports.get(lane.name, {})),
                    "tag": self.lane_tags.get(lane.name),
                } for lane in self.lanes.values()
            },
        }
        return response


def load_config_prefix(config: ConfigWrapper) -> afcCFS:
    """
    Klipper entry point for [AFC_CFS <name>] sections.

    :param config: config section
    :return afcCFS: the unit
    """
    return afcCFS(config)
