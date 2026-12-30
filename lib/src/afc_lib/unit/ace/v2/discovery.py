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

import contextlib
import glob
import os
import time
from typing import Any, Dict, List, Optional, Tuple

from afc_lib.unit.ace.v1.discovery import _ACE_CLAIMED_PORTS
from afc_lib.unit.ace.v2.protobuf import _fval, pb_decode
from afc_lib.unit.ace.v2.protocol import (
    Cmd, encode_frame, FLAG_RESPONSE, HEADER_LEN, PREAMBLE, TRAILER_LEN,
)

# ACE2 auto-discovery: serial_port: auto + ace_index (V2 probe)
# Like V1's autodetect with a V2 probe. ace_index orders units by USB topology
# (cable order); the STM32 UID confirms an ACE 2 and allows pinning via ace_uid.
# Only unclaimed ports are probed.
ACE2_BYID_GLOB = "/dev/serial/by-id/*1a86_USB_Single_Serial*-if00"
def _ace2_scan_candidates() -> List[str]:
    """
    CH34x serial devices currently present, as real tty paths.

    :return List[str]: resolved tty paths, sorted by their by-id link
    """
    out: List[str] = []
    for p in sorted(glob.glob(ACE2_BYID_GLOB)):
        try:
            out.append(os.path.realpath(p))
        except Exception:
            out.append(p)
    return out

def _ace2_topology_key(real_tty: str) -> str:
    """
    Stable USB-topology sort key so 'cable order' is consistent across
    reboots: the /dev/serial/by-path link for this tty, with digit runs
    zero-padded so 2.10 sorts after 2.2 rather than lexically before it.

    :param real_tty: resolved tty path of the device
    :return str: the sort key
    """
    import re
    bypath = ""
    try:
        for p in glob.glob("/dev/serial/by-path/*"):
            with contextlib.suppress(Exception):
                if os.path.realpath(p) == real_tty:
                    bypath = os.path.basename(p)
                    break
    except Exception:
        pass
    return re.sub(r"\d+", lambda m: m.group().zfill(6), bypath or real_tty)

def _ace2_extract_uid(buf: bytearray) -> Optional[Tuple[int, int, int]]:
    """
    Pull (uid1,uid2,uid3) from the first complete discover response in buf.

    :param buf: bytes read from the port so far
    :return Optional[Tuple[int, int, int]]: the UID, or None if not found yet
    """
    i = buf.find(PREAMBLE)
    if (i < 0
        or len(buf) < i + HEADER_LEN):
        return None
    flags = buf[i + 2]
    cmd = buf[i + 5]
    payload_len = buf[i + 6]
    end = i + HEADER_LEN + payload_len + TRAILER_LEN
    if len(buf) < end:
        return None
    if (not (flags & FLAG_RESPONSE)
        or cmd != Cmd.DISCOVER_DEVICE):
        return None
    payload = bytes(buf[i + HEADER_LEN:i + HEADER_LEN + payload_len])
    try:
        fields = pb_decode(payload)
        u1 = _fval(fields, 1)
        if u1 is None:
            return None
        return (int(u1), int(_fval(fields, 2) or 0), int(_fval(fields, 3) or 0))
    except Exception:
        return None

def probe_ace2_uid(port: str, baud: int, timeout: float = 1.5) -> Optional[Tuple[int, int, int]]:
    """
    Open `port`, send one V2 discover_device, and return the ACE 2's 96-bit
    STM32 UID. Standalone (no reactor); never raises.

    :param port: serial device path to probe
    :param baud: baud rate to open it at
    :param timeout: seconds to wait for the discover reply
    :return Optional[Tuple[int, int, int]]: (uid1, uid2, uid3), or None if it is
                                            not a live ACE 2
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
        ser.write(encode_frame(0, Cmd.DISCOVER_DEVICE))
        buf = bytearray()
        deadline = time.time() + timeout
        while time.time() < deadline:
            chunk = ser.read(256)
            if chunk:
                buf += chunk
                uid = _ace2_extract_uid(buf)
                if uid is not None:
                    return uid
            else:
                time.sleep(0.02)
        return None
    except Exception:
        return None
    finally:
        with contextlib.suppress(Exception):
            if ser is not None:
                ser.close()

def resolve_ace2_port(ace_index: int, baud: int, ace_uid: Optional[Tuple[int, int, int]] = None,
                      settle: float = 6.0, logger: Optional[Any] = None) -> Optional[str]:
    """
    The tty for the ACE 2 this section wants. Probes CH34x devices over a
    settle window (rides the watchdog re-enumeration). With ace_uid, binds to
    the box reporting that UID; otherwise binds ace_index (1-based) by
    USB-topology (cable) order.

    A claimed port is never re-probed (another unit's connection already has it open),
    but still occupies its topology position so other units' indices don't shift;
    resolving to a claimed port itself returns None rather than handing out a port in use.

    :param ace_index: 1-based unit index in cable order
    :param baud: baud rate for the probe
    :param ace_uid: optional UID to bind to instead of ace_index
    :param settle: seconds to keep rescanning for devices
    :param logger: optional logger for each discovered unit
    :return Optional[str]: the port, or None if no matching unit was found
    """
    deadline = time.time() + max(settle, 0.5)
    found: Dict[str, Tuple[int, int, int]] = {}
    while True:
        for port in _ace2_scan_candidates():
            if (port in _ACE_CLAIMED_PORTS
                or port in found):
                continue
            uid = probe_ace2_uid(port, baud)
            if uid is not None:
                found[port] = uid
                if logger is not None:
                    # f-string: this can be AFC's logger, whose info() takes
                    # (message, console_only).
                    logger.info(f"ACE2 autodetect: {port} -> uid {uid}")
                if (ace_uid is not None
                    and uid == tuple(ace_uid)):
                    return port
        if time.time() >= deadline:
            break
        time.sleep(0.5)
    if ace_uid is not None:
        return next((p for p, u in found.items() if u == tuple(ace_uid)), None)
    # A currently-claimed candidate is a known-real ACE2 (claiming only ever
    # follows a successful connect), so it counts toward topology position
    # even though this pass couldn't re-probe it.
    claimed_candidates = {p for p in _ace2_scan_candidates() if p in _ACE_CLAIMED_PORTS}
    known = set(found) | claimed_candidates
    if known:
        ordered = sorted(known, key=_ace2_topology_key)
        if 1 <= ace_index <= len(ordered):
            candidate = ordered[ace_index - 1]
            if candidate not in _ACE_CLAIMED_PORTS:
                return candidate
    return None
