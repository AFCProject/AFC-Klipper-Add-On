# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from __future__ import annotations

from typing import Any, Dict, Optional


def _ams_box_logo(title: str, n_slots: int, name: str) -> str:
    """
    AMS-style unit logo: a titled box with one spool bay per slot, fronted by
    the R/E/A/D/Y banner (prep console output). ASCII borders for portability.

    :param title: Box title (e.g. the unit model name).
    :param n_slots: Number of slot bays to draw.
    :param name: Unit name shown under the box.
    :return str: HTML-tagged multi-line logo string.
    """
    n = max(1, int(n_slots) if n_slots else 1)
    bay_w = 3
    while n * bay_w + (n - 1) < len(title):
        bay_w += 1
    inner = n * bay_w + (n - 1)
    bar = "-" * bay_w
    spool = "O".center(bay_w)
    rows = [
        "+" + "-" * inner + "+",
        "|" + title.center(inner) + "|",
        "+" + "+".join([bar] * n) + "+",
        "|" + "|".join([spool] * n) + "|",
        "+" + "+".join([bar] * n) + "+",
    ]
    body = "\n".join(f"{L}  {r}" for L, r in zip("READY", rows))
    return f"<span class=success--text>{body}</span>\n   {name}\n"


def _ams_box_logo_error(title: str, n_slots: int, name: str) -> str:
    """
    Error variant of the AMS-style logo (red box, ERROR banner).

    :param title: Box title (e.g. the unit model name).
    :param n_slots: Number of slot bays sizing the box width.
    :param name: Unit name shown under the box.
    :return str: HTML-tagged multi-line error logo string.
    """
    n = max(1, int(n_slots) if n_slots else 1)
    bay_w = 3
    while n * bay_w + (n - 1) < len(title):
        bay_w += 1
    inner = max(n * bay_w + (n - 1), len("X ERROR"))
    rows = [
        "+" + "-" * inner + "+",
        "|" + title.center(inner) + "|",
        "+" + "-" * inner + "+",
        "|" + "X ERROR".center(inner) + "|",
        "+" + "-" * inner + "+",
    ]
    body = "\n".join(f"{L}  {r}" for L, r in zip("ERROR", rows))
    return f"<span class=error--text>{body}</span>\n   {name}\n"


def _derive_buffer_state(slot_sensor: Optional[Dict[str, Any]]) -> str:
    """
    Map a slot's decoded buffer switches to a per-lane buffer state.

    BUF_BACK = buffer retracted (tension, "feed me"),
    BUF_RST = buffer at rest/home, and neither-set = buffer extended, which is
    the normal loaded/feeding position (the shared BUF_FEED sensor). Only
    BUF_RST/BUF_BACK are per-slot, so 'neutral' is derived from their absence
    rather than the shared bit.

    :param slot_sensor: A slot dict from GET_SENSOR_STATE's `slot_sensors`
        (`{insert, empty, buf_rst, buf_back}`), or None/{}.
    :return str: 'advancing' (buf_back), 'rest' (buf_rst), 'neutral' (extended /
        normal), or '' when no sensor data is available.
    """
    if not slot_sensor:
        return ''
    if slot_sensor.get('buf_back'):
        return 'advancing'
    if slot_sensor.get('buf_rst'):
        return 'rest'
    return 'neutral'
