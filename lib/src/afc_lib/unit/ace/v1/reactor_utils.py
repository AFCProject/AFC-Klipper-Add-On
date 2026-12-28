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
import threading
from typing import Any, Dict, List, Tuple

from afc_lib.unit.ace.v1.errors import ACESerialError

# Autodetect probes are blocking pyserial I/O that can take 8 s or more, long
# enough to lose MCU clock sync, so they run on a worker thread. One at a time,
# so two units cannot steal each other's replies on the same tty.
_ACE_AUTODETECT_LOCK = threading.Lock()
#: Longest the reactor waits for a worker autodetect before giving up on it.
AUTODETECT_WAIT_MAX = 60.0


def run_off_reactor(reactor: Any, fn: Any, what: str = "ACE autodetect",
                    timeout: float = AUTODETECT_WAIT_MAX) -> Any:
    """
    Run the blocking fn() on a worker thread and wait for it without
    blocking the reactor, returning its result or re-raising its exception.
    fn must not touch the reactor. Falls back to calling fn() inline on a
    reactor without register_async_callback.

    :param reactor: Klipper reactor to wait on
    :param fn: blocking callable to run
    :param what: description used in the timeout error
    :param timeout: seconds to wait for fn
    :return Any: fn's result
    :raises ACESerialError: when fn has not finished within timeout.
    """
    post = getattr(reactor, "register_async_callback", None)
    if post is None:
        return fn()
    completion = reactor.completion()
    box: Dict[str, Any] = {}

    def _worker() -> None:
        """
        Run fn under the autodetect lock and signal the waiting reactor.
        """
        try:
            with _ACE_AUTODETECT_LOCK:
                box["result"] = fn()
        except BaseException as e:
            box["error"] = e
        post(lambda eventtime: completion.complete(True))

    threading.Thread(target=_worker, name="ace-autodetect", daemon=True).start()
    if completion.wait(reactor.monotonic() + timeout) is None:
        error_str = f"{what} did not finish within {timeout:.0f}s"
        raise ACESerialError(error_str)
    if "error" in box:
        raise box["error"]
    return box.get("result")


class _HeldLog:
    """Logger stand-in for a worker thread: holds each line so the reactor can
    write it afterwards (AFC's logger also echoes to the console, which is
    not safe from another thread)."""

    def __init__(self) -> None:
        """
        Start with no held lines.
        """
        self._lines: List[Tuple[str, str]] = []

    def __getattr__(self, level: str) -> Any:
        """
        Return a logging method for `level` that holds the line.

        :param level: debug, info, warning or error
        :return Any: a callable taking the message
        """
        if level not in ("debug", "info", "warning", "error"):
            raise AttributeError(level)
        return lambda msg, *args, **kw: self._lines.append((level, msg))

    def replay(self, logger: Any) -> None:
        """
        Write the held lines to logger, oldest first.

        :param logger: logger to write the held lines to
        """
        for level, msg in self._lines:
            with contextlib.suppress(Exception):
                getattr(logger, level)(msg)
        self._lines.clear()
