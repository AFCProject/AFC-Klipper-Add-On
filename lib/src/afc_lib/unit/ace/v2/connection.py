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

import collections
import contextlib
from typing import Any, Dict, Optional, Tuple

from afc_lib.unit.ace.v1.connection import ACEConnection, REQUEST_TIMEOUT
from afc_lib.unit.ace.v1.errors import ACESerialError, ACETimeoutError
from afc_lib.unit.ace.v2.discovery import probe_ace2_uid, resolve_ace2_port
from afc_lib.unit.ace.v2.protocol import decode_frames, encode_frame, encode_request, method_to_v2

# Longest wait for the reply to the request on the wire before the next one is
# sent. Replies normally take well under 0.1 s.
BUS_REPLY_TIMEOUT = 0.5

# Transport: V2 framing over the inherited connection machinery
class ACE2Connection(ACEConnection):
    """ACE 2 Pro transport. Reuses the V1 connection's reactor I/O, request
    completion, heartbeat and reconnect machinery, but encodes/decodes the V2
    binary protocol. The high-level command wrappers (feed_filament, get_status,
    get_filament_info, …) are inherited verbatim, they just call send_command,
    which here speaks V2 and returns the same V1-shaped result dicts."""

    # UID bound on the first successful resolve, so a later reconnect can
    # still validate the cached port even when no ace_uid is configured.
    _bound_uid: Optional[Tuple[int, int, int]] = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """
        Set up the V1 connection state plus the RS-485 send queue.

        The ACE 2 link is half-duplex RS-485: a request sent while the unit is
        still answering another one can be lost, along with that answer. So one
        request is on the wire at a time; the next leaves once its reply is in
        or BUS_REPLY_TIMEOUT has passed.

        :param args: positional arguments forwarded to `ACEConnection.__init__`
        :param kwargs: keyword arguments forwarded to `ACEConnection.__init__`
        """
        super().__init__(*args, **kwargs)
        # (request_id, frame, log_msg) waiting to be sent; polls go after
        # everything else. log_msg is logged when the frame actually reaches the
        # wire, not when it is queued, None to log nothing.
        self._bus_queue: collections.deque[Tuple[int, bytes, Optional[str]]] = (
            collections.deque())
        self._bus_polls: collections.deque[Tuple[int, bytes, Optional[str]]] = (
            collections.deque())
        self._bus_request_id: Optional[int] = None     # request on the wire
        self._bus_deadline = 0.0
        self._bus_timer: Optional[Any] = None
        self._bus_write_errors: Dict[int, Exception] = {}

    def _bus_submit(self, request_id: int, frame: bytes, poll: bool = False,
                    log_msg: Optional[str] = None) -> None:
        """
        Queue a frame and send it now if the bus is free.

        :param request_id: wire id of the request
        :param frame: encoded request frame
        :param poll: True for a routine heartbeat poll, sent after other requests
        :param log_msg: message to log once the frame reaches the wire, None to log nothing
        """
        queue = self._bus_polls if poll else self._bus_queue
        queue.append((request_id, frame, log_msg))
        self._bus_pump()

    def _bus_pump(self) -> None:
        """
        Send the next queued frame unless a reply is still outstanding.
        """
        if (not self._connected
            or self._serial is None):
            return
        now = self._reactor.monotonic()
        if self._bus_request_id is not None:
            if now < self._bus_deadline:
                return
            self._logger.debug(f"ACE2 no reply to id={self._bus_request_id} within "
                               f"{BUS_REPLY_TIMEOUT}s")
            self._bus_request_id = None
        queue = self._bus_queue or self._bus_polls
        if not queue:
            return
        request_id, frame, log_msg = queue.popleft()
        self._bus_request_id = request_id
        self._bus_deadline = now + BUS_REPLY_TIMEOUT
        try:
            self._serial.write(frame)
            self._serial.flush()
        except Exception as e:
            self._bus_request_id = None
            if request_id in self._pending:
                self._bus_write_errors[request_id] = e
            else:
                self._logger.debug(f"ACE2 async write failed: {e}")
            # Write failure is a strong disconnect signal, reconnect now rather
            # than limp until the heartbeat-silence check.
            self.reconnect()
            return
        if log_msg is not None:
            self._logger.debug(log_msg)
        if self._bus_request_id is None:
            return
        if self._bus_timer is None:
            self._bus_timer = self._reactor.register_timer(self._bus_tick, self._bus_deadline)
        else:
            self._reactor.update_timer(self._bus_timer, self._bus_deadline)

    def _bus_tick(self, eventtime: float) -> float:
        """
        Reactor timer: move on when the request on the wire got no reply.

        :param eventtime: reactor event time
        :return float: when to check again, NEVER while the bus is idle
        """
        self._bus_pump()
        return self._reactor.NEVER if self._bus_request_id is None else self._bus_deadline

    def _handle_response(self, response: Dict[str, Any]) -> None:
        """
        Free the bus when the awaited reply is in, route it, then send the next frame.

        A stale reply can land on a reused wire id with the right id but the
        wrong opcode, see `_response_matches_pending`. The bus must stay held for
        that case too, or the request actually on the wire is abandoned.

        :param response: the decoded response
        """
        response_id = response.get("id")
        if (response_id == self._bus_request_id
            and self._response_matches_pending(response_id, response)):
            self._bus_request_id = None
        super()._handle_response(response)
        self._bus_pump()

    def disconnect(self) -> None:
        """
        Close the port and drop everything still waiting to be sent.
        """
        self._bus_queue.clear()
        self._bus_polls.clear()
        self._bus_request_id = None
        super().disconnect()

    def _resolve_connect_port(self, logger: Optional[Any] = None) -> str:
        """
        ACE2 override: resolve serial_port: auto with the V2 discover probe
        (V1's uses a JSON get_info). Cache-first on reconnect: re-check the
        last port before the full settle-window scan. Runs on a worker thread,
        so it logs to `logger`.

        :param logger: logger to use from the worker thread
        :return str: the serial port to open
        """
        if not self._auto:
            return self._serial_port
        if self._resolved_port:
            with contextlib.suppress(Exception):
                uid = probe_ace2_uid(self._resolved_port, self._baud_rate)
                want = self._ace_uid or self._bound_uid
                if (uid is not None
                    and want is not None
                    and uid == tuple(want)):
                    self._bound_uid = uid
                    return self._resolved_port
        port = resolve_ace2_port(self._ace_index, self._baud_rate, ace_uid=self._ace_uid,
                                 logger=logger or self._logger)
        if port is None:
            error_str = (f"ACE2 autodetect: no unit found for ace_index " f"{self._ace_index}"
                         + (f" / ace_uid {self._ace_uid}" if self._ace_uid else "")
                         + " (serial_port: auto). Is it plugged in / powered?")
            raise ACESerialError(error_str)
        # _bound_uid gets (re)set from this port's own discover_device reply
        # in _pre_info_handshake once connected, not probed again here, so
        # resolving doesn't open a second throwaway serial connection.
        return port

    def _pre_info_handshake(self) -> None:
        """
        ACE 2 Pro must be discovered before it answers other commands. The V2
        initial handshake sends discover_device first (then get_info); without it
        the unit ignores get_status/get_info and never replies.

        Also binds this connection's uid from the discover reply, so a later
        reconnect with no ace_uid configured can still trust the cached-port
        fast path in _resolve_connect_port.
        """
        try:
            result = self.send_command("discover_device", timeout=3.0)
        except Exception as e:
            self._logger.debug(f"ACE2 discover_device failed (non-fatal): {e}")
            return
        if isinstance(result, dict):
            uid = (result.get("uid1"), result.get("uid2"), result.get("uid3"))
            if all(v is not None for v in uid):
                self._bound_uid = uid

    def _poll_extras(self) -> None:
        """
        Poll GET_TEMP and GET_SENSOR_STATE each heartbeat so the unit caches
        the box/PTC/env thermal channels (for temperature_ace sensors) and the
        per-lane buffer/filament sensor state (for get_status). Fire-and-forget:
        the replies are routed to the unit's caches by _on_hw_status_callback.
        ACE2 only (the V1 firmware has neither command).
        """
        self.send_command_async("get_temp", quiet=True)
        self.send_command_async("get_sensor_state", quiet=True)

    def send_command(self, method: str, params: Optional[Dict[str, Any]] = None,
                     timeout: float = REQUEST_TIMEOUT) -> Any:
        """
        Encode and send a V2 request, then block for its matching response.

        :param method: V1 method name to send.
        :param params: Optional dict of method parameters.
        :param timeout: Maximum time in seconds to wait for the response.
        :return Any: The `result` portion of the decoded response.
        :raises ACESerialError: When not connected, encoding/writing fails, or
                                the device reports a non-zero error code.
        :raises ACETimeoutError: When no response arrives before the deadline.
        """
        if (not self._connected
            or self._serial is None):
            error_str = "ACE2 not connected"
            raise ACESerialError(error_str)
        # The V2 wire id is 16 bits, so key the pending completion by the masked
        # value or requests past id 65535 would never match their reply.
        request_id = self._next_request_id & 0xFFFF
        self._next_request_id += 1
        try:
            cmd, payload = method_to_v2(method, params or {})
            frame = encode_frame(request_id, cmd, payload)
        except Exception as e:
            error_str = f"ACE2 encode failed for '{method}': {e}"
            raise ACESerialError(error_str)

        completion = self._reactor.completion()
        self._pending[request_id] = completion
        # Remember the opcode so a stale reply landing on a reused 16-bit id
        # (which recycle every 65536 requests) can't complete this request with
        # another command's data, see _response_matches_pending.
        self._pending_cmd[request_id] = cmd
        # try/finally so both pending maps are always cleared, even if wait() is
        # interrupted.
        log_msg = f"ACE2 TX: id={request_id} {method} {params or {}}"
        try:
            self._bus_submit(request_id, frame, log_msg=log_msg)
            if request_id not in self._bus_write_errors:
                result = completion.wait(self._reactor.monotonic() + timeout)
        finally:
            self._pending.pop(request_id, None)
            self._pending_cmd.pop(request_id, None)
            # Never send a request its caller has already given up on.
            for entry in [e for e in self._bus_queue if e[0] == request_id]:
                self._bus_queue.remove(entry)

        write_error = self._bus_write_errors.pop(request_id, None)
        if write_error is not None:
            self._track_timeout()
            error_str = f"ACE2 write failed: {write_error}"
            raise ACESerialError(error_str)
        if result is None:
            self._track_timeout()
            error_str = (f"ACE2 command '{method}' (id={request_id}) timed out "
                         f"after {timeout}s")
            raise ACETimeoutError(error_str)
        if isinstance(result, dict):
            code = result.get("code", 0)
            if code != 0:
                error_str = (f"ACE2 command '{method}' failed: code={code}, "
                             f"msg={result.get('msg') or 'error'}")
                raise ACESerialError(error_str)
            return result.get("result", result)
        return result

    def send_command_async(self, method: str, params: Optional[Dict[str, Any]] = None,
                           quiet: bool = False) -> None:
        """
        Send a V2 request without waiting for a response (fire-and-forget).

        Encode/write failures are logged and swallowed so the caller never
        blocks; the request id is tracked so its reply can be discarded.

        :param method: V1 method name to send.
        :param params: Optional dict of method parameters.
        :param quiet: True for a routine heartbeat poll, see `_maybe_log_rx`.
        """
        if (not self._connected
            or self._serial is None):
            return
        # 16-bit wire id (see send_command): track the masked value so the
        # unit's echoed id matches and its reply is recognised, not logged as
        # an "unknown request".
        request_id = self._next_request_id & 0xFFFF
        self._next_request_id += 1
        if len(self._async_ids) == self._async_ids.maxlen:
            evicted_id = self._async_ids[0]
            self._quiet_async_ids.discard(evicted_id)
            self._quiet_request_methods.pop(evicted_id, None)
        self._async_ids.append(request_id)
        if quiet:
            self._quiet_async_ids.add(request_id)
            self._quiet_request_methods[request_id] = method
        try:
            frame = encode_request(request_id, method, params or {})
        except Exception as e:
            self._logger.debug(f"ACE2 async encode failed: {e}")
            return
        log_msg = (f"ACE2 TX (async): id={request_id} {method}"
                  if (not quiet or self._debug) else None)
        self._bus_submit(request_id, frame, poll=quiet, log_msg=log_msg)

    def _response_matches_pending(self, response_id: int, response: Any) -> bool:
        """
        Reject a reply whose opcode doesn't match the pending request's. The
        16-bit wire id recycles every 65536 requests, so a very late reply for a
        timed-out id could otherwise complete a different later request that
        reused the id. The decoded response carries its opcode in '_cmd'. If we
        have no recorded opcode for the id (async, or already cleared), don't block.

        :param response_id: the id echoed by the unit
        :param response: the decoded response
        :return bool: True if the response may complete the pending request
        """
        expected = self._pending_cmd.get(response_id)
        if expected is None:
            return True
        got = response.get('_cmd') if isinstance(response, dict) else None
        return got is None or got == expected

    def _parse_frames(self) -> None:
        """
        Decode V2 frames from the read buffer and dispatch to _handle_response
        (inherited), which routes by response id to the pending completion.
        """
        buf = bytearray(self._read_buffer)
        responses = decode_frames(buf, self._logger)
        self._read_buffer = bytes(buf)
        for response in responses:
            self._maybe_log_rx(response, "ACE2")
            self._handle_response(response)

    def start_rollback_assist(self, slot_index: int, timeout: float = 2.0) -> Any:
        """
        Enable rollback assist for a slot and wait for ACK.

        :param slot_index: 0-based slot index.
        :param timeout: Seconds to wait for the ACK.
        :return Any: The response result payload.
        """
        return self.send_command("start_rollback_assist", params={"index": slot_index},
                                 timeout=timeout)

    def enable_rfid(self) -> None:
        """
        Nothing to turn on: the ACE 2 has no firmware tag reader (AFC_ACE2_rfid
        reads tags host-side). Its per-slot "RFID enable" is the factory
        identify, see set_identify.
        """

    def set_identify(self, enable: bool) -> None:
        """
        Turn the factory identify on or off on every slot, fire-and-forget.
        On, an insert runs the unit's own slow identify cycle, which feeds and
        stages the filament; off, AFC stages it.

        :param enable: True for on.
        """
        for slot in range(self.slot_count):
            self.send_command_async("set_rfid_enable", {"index": slot, "enable": enable})
