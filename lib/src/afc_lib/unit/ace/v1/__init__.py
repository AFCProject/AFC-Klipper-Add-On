# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from __future__ import annotations

from afc_lib.unit.ace.v1.connection import (
    ACEConnection, COMM_SUPERVISION_WINDOW, COMM_TIMEOUT_THRESHOLD, COMM_UNSOLICITED_THRESHOLD,
    HEARTBEAT_INTERVAL, RECONNECT_BACKOFF_FACTOR, RECONNECT_BACKOFF_MAX, RECONNECT_BACKOFF_MIN,
    REQUEST_TIMEOUT, SUPERVISION_CHECK_INTERVAL,
)
from afc_lib.unit.ace.v1.discovery import (
    ACE_BYID_GLOB, DEFAULT_BAUD, probe_ace_get_info_id, resolve_ace_port_by_index,
    _ACE_CLAIMED_PORTS, _ace_extract_get_info_id, _ace_scan_candidates,
)
from afc_lib.unit.ace.v1.errors import ACESerialError, ACETimeoutError
from afc_lib.unit.ace.v1.protocol import (
    crc16_ccitt_reflected, FRAME_FOOTER, FRAME_HEADER, MAX_PAYLOAD_SIZE,
)
from afc_lib.unit.ace.v1.reactor_utils import AUTODETECT_WAIT_MAX, run_off_reactor, _HeldLog

__all__ = [
    "ACEConnection",
    "ACESerialError",
    "ACETimeoutError",
    "ACE_BYID_GLOB",
    "AUTODETECT_WAIT_MAX",
    "COMM_SUPERVISION_WINDOW",
    "COMM_TIMEOUT_THRESHOLD",
    "COMM_UNSOLICITED_THRESHOLD",
    "DEFAULT_BAUD",
    "FRAME_FOOTER",
    "FRAME_HEADER",
    "HEARTBEAT_INTERVAL",
    "MAX_PAYLOAD_SIZE",
    "RECONNECT_BACKOFF_FACTOR",
    "RECONNECT_BACKOFF_MAX",
    "RECONNECT_BACKOFF_MIN",
    "REQUEST_TIMEOUT",
    "SUPERVISION_CHECK_INTERVAL",
    "crc16_ccitt_reflected",
    "probe_ace_get_info_id",
    "resolve_ace_port_by_index",
    "_ACE_CLAIMED_PORTS",
    "_ace_extract_get_info_id",
    "_ace_scan_candidates",
    "_HeldLog",
    "run_off_reactor",
]
