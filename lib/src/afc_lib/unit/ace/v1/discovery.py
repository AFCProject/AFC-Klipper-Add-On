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

import contextlib
import glob
import json
import os
import struct
import time
from typing import Any, List, Optional, Set

from afc_lib.unit.ace.v1.protocol import crc16_ccitt_reflected, FRAME_FOOTER, FRAME_HEADER

DEFAULT_BAUD = 115200

# ACE auto-discovery: serial_port: auto + ace_index
# Chained V1 ACEs get ttyACMs that shuffle on re-enumeration, so a section binds to
# the unit whose get_info id (cable order) matches its ace_index, re-resolved on each
# connect. An explicit serial_port skips this.
ACE_BYID_GLOB = "/dev/serial/by-id/*ANYCUBIC*-if00"

# Real tty paths already claimed by a live ACEConnection, so autodetect never
# probes (double-opens) a port another unit is using. Keyed by realpath.
_ACE_CLAIMED_PORTS: Set[str] = set()


def _ace_scan_candidates() -> List[str]:
    """
    Anycubic ACE serial devices currently present, as real tty paths.

    :return List[str]: resolved tty paths, sorted by their by-id link
    """
    out: List[str] = []
    for p in sorted(glob.glob(ACE_BYID_GLOB)):
        try:
            out.append(os.path.realpath(p))
        except Exception:
            out.append(p)
    return out


def _ace_extract_get_info_id(buf: bytes) -> Optional[int]:
    """
    Pull result.id out of the first complete ACE frame in buf.

    :param buf: bytes read from the port so far
    :return Optional[int]: the unit id, or None if not found yet
    """
    i = buf.find(FRAME_HEADER)
    if (i < 0
        or len(buf) < i + 4):
        return None
    length = struct.unpack_from('<H', buf, i + 2)[0]
    end = i + 4 + length + 3           # header2 + len2 + payload + crc2 + footer1
    if len(buf) < end:
        return None
    payload = buf[i + 4:i + 4 + length]
    try:
        obj = json.loads(payload.decode('utf-8', 'replace'))
        res = obj.get('result') or {}
        rid = res.get('id')
        return int(rid) if rid is not None else None
    except Exception:
        return None


def probe_ace_get_info_id(port: str, baud: int = DEFAULT_BAUD,
                          timeout: float = 1.5) -> Optional[int]:
    """
    Open `port`, send one get_info, and return the firmware's self-reported
    unit id (result.id). Standalone (no reactor) so it can bind a section to
    a unit before the real connection exists. Never raises.

    :param port: serial device path to probe
    :param baud: baud rate to open it at
    :param timeout: seconds to wait for the reply
    :return Optional[int]: the unit id, or None
    """
    try:
        import serial as pyserial
    except ImportError:
        return None
    ser = None
    try:
        ser = pyserial.Serial(port=port, baudrate=baud, timeout=0.2, write_timeout=0.5)
        with contextlib.suppress(Exception):
            ser.reset_input_buffer()
        payload = json.dumps({'id': 0, 'method': 'get_info'}, separators=(',', ':')).encode('utf-8')
        crc = crc16_ccitt_reflected(payload)
        frame = (FRAME_HEADER + struct.pack('<H', len(payload)) + payload + struct.pack('<H', crc) +
                 FRAME_FOOTER)
        ser.write(frame)
        buf = b''
        deadline = time.time() + timeout
        while time.time() < deadline:
            chunk = ser.read(256)
            if chunk:
                buf += chunk
                rid = _ace_extract_get_info_id(buf)
                if rid is not None:
                    return rid
            else:
                time.sleep(0.02)
        return None
    except Exception:
        return None
    finally:
        with contextlib.suppress(Exception):
            if ser is not None:
                ser.close()


def resolve_ace_port_by_index(ace_index: int, baud: int = DEFAULT_BAUD, settle: float = 6.0,
                              logger: Optional[Any] = None) -> Optional[str]:
    """
    Return the tty whose ACE reports get_info id == ace_index, probing every
    Anycubic serial device over a settle window (to ride the ~3.5s watchdog
    re-enumeration). Ports already claimed by other live units are left alone.

    :param ace_index: 1-based unit id to look for
    :param baud: baud rate for the probe
    :param settle: seconds to keep rescanning for devices
    :param logger: optional logger for each probed port
    :return Optional[str]: the port, or None if no unit matched
    """
    deadline = time.time() + max(settle, 0.5)
    while True:
        for port in _ace_scan_candidates():
            if port in _ACE_CLAIMED_PORTS:
                continue
            rid = probe_ace_get_info_id(port, baud)
            if (rid is not None
                and logger is not None):
                logger.info(f"ACE autodetect: {port} reports id {rid}")
            if rid == ace_index:
                return port
        if time.time() >= deadline:
            return None
        time.sleep(0.5)
