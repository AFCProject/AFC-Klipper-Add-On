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

import collections
import contextlib
import json
import logging
import os
import struct
import traceback
from typing import Any, Callable, Dict, List, Optional, Tuple, TYPE_CHECKING

from afc_lib.unit.ace.v1.discovery import (
    DEFAULT_BAUD, probe_ace_get_info_id, resolve_ace_port_by_index, _ACE_CLAIMED_PORTS,
)
from afc_lib.unit.ace.v1.errors import ACESerialError, ACETimeoutError
from afc_lib.unit.ace.v1.protocol import (
    crc16_ccitt_reflected, FRAME_FOOTER, FRAME_HEADER, MAX_PAYLOAD_SIZE,
)
from afc_lib.unit.ace.v1.reactor_utils import run_off_reactor, _HeldLog

if TYPE_CHECKING:
    from reactor import SelectReactor as Reactor

_logger = logging.getLogger("AFC_ACE_serial")

REQUEST_TIMEOUT = 5.0

RECONNECT_BACKOFF_MIN = 5.0
RECONNECT_BACKOFF_MAX = 30.0
RECONNECT_BACKOFF_FACTOR = 1.5

HEARTBEAT_INTERVAL = 2.0  # Must be < 3s to prevent ACE USB autosuspend
COMM_SUPERVISION_WINDOW = 30.0
COMM_TIMEOUT_THRESHOLD = 15
COMM_UNSOLICITED_THRESHOLD = 15
SUPERVISION_CHECK_INTERVAL = 10.0


class ACEConnection:
    """Serial connection to a single ACE PRO hardware unit.

    Integrates with Klipper's reactor for non-blocking I/O. Commands are
    sent as JSON-RPC over a binary-framed USB serial protocol. Responses
    are matched by request ID and delivered via reactor completions.

    Features (modelled after Kobra-S1/ACEPRO serial_manager.py):
    - Automatic reconnection with exponential backoff
    - Periodic heartbeat to detect dead connections
    - Communication health supervision (timeout/unsolicited tracking)
    """

    def __init__(self, reactor: Reactor, serial_port: str, logger: Optional[Any] = None,
                 baud_rate: int = DEFAULT_BAUD, ace_index: int = 1,
                 ace_uid: Optional[Tuple[int, int, int]] = None,
                 debug: bool = False) -> None:
        """
        Initialize the serial connection state (no port is opened yet).

        :param reactor: Klipper reactor used for fd registration, timers and
            command completions.
        :param serial_port: Path to the ACE serial device, or the literal
            string 'auto' to resolve the port by firmware id (see ace_index).
        :param logger: Optional logger; defaults to the module serial logger.
        :param baud_rate: Serial baud rate.
        :param ace_index: When serial_port is 'auto', bind to the unit whose
            get_info id equals this (1-based, cable order).
        :param ace_uid: optional STM32 UID pin (ACE2 only)
        :param debug: True disables the routine heartbeat polls' log quieting.
        """
        # 'auto' resolves to a real tty on every connect via the unit's
        # firmware id; _resolved_port holds the last-resolved path for logs.
        self._auto = (isinstance(serial_port, str) and serial_port.strip().lower() == "auto")
        self._ace_index = ace_index
        # Optional per-box pin (ACE2 only: the STM32 UID tuple from discover).
        self._ace_uid = ace_uid
        self._debug = debug
        self._resolved_port: Optional[str] = None
        self._reactor = reactor
        self._serial_port = serial_port
        self._baud_rate = baud_rate
        self._logger = logger or _logger

        self._serial: Optional[Any] = None
        self._fd_handle = None
        self._connected = False
        # True while connect() waits for autodetect on its worker thread.
        self._connecting = False

        self._next_request_id = 0
        self._pending: Dict[int, Any] = {}  # request_id -> reactor.completion()
        # request_id -> command opcode, used by the V2 transport to reject a
        # reply whose opcode doesn't match the pending request (id-reuse guard).
        # Unused by V1 (full-width ids don't recycle).
        self._pending_cmd: Dict[int, int] = {}
        # Async request IDs we've sent, whose replies go to status_callback.
        # Bounded so lost responses can't grow it forever.
        self._async_ids: collections.deque[int] = collections.deque(maxlen=256)
        # Request ids sent with quiet=True, see send_command_async.
        self._quiet_async_ids: set[int] = set()
        self._quiet_request_methods: Dict[int, str] = {}
        self._quiet_last_payload: Dict[Optional[str], Any] = {}

        self._read_buffer = b''

        self.device_info: Dict[str, Any] = {}
        self.slot_count = 4

        self._reconnect_timer = None
        self._reconnect_backoff = RECONNECT_BACKOFF_MIN
        self._reconnect_enabled = True

        self._heartbeat_timer = None
        self._last_rx_time = 0.0

        self._timeout_timestamps: List[float] = []
        self._unsolicited_timestamps: List[float] = []
        self._last_supervision_check = 0.0

        self.status_callback: Optional[Callable[[Dict[str, Any]], None]] = None
        self.reconnect_callback: Optional[Callable[[], None]] = None

    @property
    def connected(self) -> bool:
        """
        Whether the serial link is up.

        :return bool: True while the serial port is open and registered.
        """
        return self._connected

    def _pre_info_handshake(self) -> None:
        """
        Hook run on connect, just before the get_info query. No-op for V1;
        ACE2Connection overrides it to send the V2 discover handshake.
        """
        pass

    def connect(self) -> None:
        """
        Open the serial port and register with Klipper's reactor for reads.
        """
        if self._connected:
            return

        try:
            import serial as pyserial
        except ImportError:
            error_str = "pyserial not installed. Install with: pip install pyserial"
            raise ACESerialError(error_str)

        # Resolve serial_port: auto on every (re)connect, off the reactor; a
        # second connect arriving while one waits is refused.
        if self._connecting:
            error_str = "ACE connect already in progress"
            raise ACESerialError(error_str)
        self._connecting = True
        held = _HeldLog()
        try:
            port = run_off_reactor(self._reactor, lambda: self._resolve_connect_port(held))
        finally:
            self._connecting = False
            held.replay(self._logger)
        if self._connected:
            return

        try:
            self._serial = pyserial.Serial(
                port=port,
                baudrate=self._baud_rate,
                timeout=0,           # Non-blocking reads
                write_timeout=0.5,
            )
            self._serial.reset_input_buffer()
            self._serial.reset_output_buffer()
        except Exception as e:
            error_str = f"Failed to open ACE serial port {port}: {e}"
            raise ACESerialError(error_str)

        # Claim the resolved tty so another unit's autodetect never double-opens
        # it. Tracked by realpath; released in disconnect().
        self._resolved_port = port
        with contextlib.suppress(Exception):
            _ACE_CLAIMED_PORTS.add(os.path.realpath(port))

        self._fd_handle = self._reactor.register_fd(self._serial.fileno(), self._handle_read)
        self._connected = True
        self._last_rx_time = self._reactor.monotonic()
        self._logger.info(f"ACE serial connected: {port} @ {self._baud_rate}" +
                          (f" (auto, ace_index {self._ace_index})" if self._auto else ""))

        # Query device info (V2 needs a discover handshake first, see the
        # ACE2Connection._pre_info_handshake override; the base is a no-op).
        try:
            self._pre_info_handshake()
            self.device_info = self.send_command("get_info", timeout=3.0)
            self._logger.info(f"ACE device info: {self.device_info}")
        except Exception as e:
            self._logger.debug(f"ACE get_info failed (non-fatal): {e}")

        self._reconnect_backoff = RECONNECT_BACKOFF_MIN

        self._start_heartbeat()

    def _resolve_connect_port(self, logger: Optional[Any] = None) -> str:
        """
        The tty to open. Explicit serial_port is returned as-is; 'auto'
        resolves to the unit whose firmware id == ace_index. Runs on a worker
        thread (see connect), so it logs to `logger`, not the reactor's.

        Fast path on reconnect: re-check the last-resolved port first (one quick
        probe) so the common case doesn't run the full settle-window scan; only
        fall back to the scan if that unit has moved/renumbered.

        :param logger: logger to use from the worker thread
        :return str: the serial port to open
        """
        if not self._auto:
            return self._serial_port
        if self._resolved_port:
            with contextlib.suppress(Exception):
                if probe_ace_get_info_id(self._resolved_port, self._baud_rate) == self._ace_index:
                    return self._resolved_port
        port = resolve_ace_port_by_index(self._ace_index, self._baud_rate,
                                         logger=logger or self._logger)
        if port is None:
            error_str = (f"ACE autodetect: no unit reporting id {self._ace_index} "
                         f"found (serial_port: auto). Is it plugged in / powered?")
            raise ACESerialError(error_str)
        return port

    def disconnect(self) -> None:
        """
        Close serial port and clean up reactor registrations.
        """
        was_connected = self._connected
        self._connected = False

        # Release the claimed tty so autodetect can probe it again.
        if self._resolved_port is not None:
            with contextlib.suppress(Exception):
                _ACE_CLAIMED_PORTS.discard(os.path.realpath(self._resolved_port))

        self._stop_heartbeat()

        if self._fd_handle is not None:
            try:
                self._reactor.unregister_fd(self._fd_handle)
            except Exception:
                pass
            self._fd_handle = None

        if self._serial is not None:
            try:
                self._serial.close()
            except Exception:
                pass
            self._serial = None

        for req_id, completion in list(self._pending.items()):
            try:
                completion.complete(None)
            except Exception:
                pass
        self._pending.clear()
        self._pending_cmd.clear()
        self._async_ids.clear()
        self._quiet_async_ids.clear()
        self._quiet_request_methods.clear()
        self._quiet_last_payload.clear()
        self._read_buffer = b''

        if was_connected:
            self._logger.info("ACE serial disconnected")

    def reconnect(self) -> None:
        """
        Disconnect and schedule automatic reconnection.
        """
        if not self._reconnect_enabled:
            return

        self.disconnect()

        delay = self._reconnect_backoff
        self._reconnect_backoff = min(self._reconnect_backoff * RECONNECT_BACKOFF_FACTOR,
                                      RECONNECT_BACKOFF_MAX)

        self._logger.info(f"ACE scheduling reconnect in {delay:.0f}s "
                          f"(next backoff: {self._reconnect_backoff:.0f}s)")

        def _reconnect_callback(eventtime: float) -> float:
            """
            Reactor timer: attempt reconnect, firing reconnect_callback on
            success or rescheduling with backoff on failure.

            :param eventtime: Reactor event time.
            :return float: reactor.NEVER when done/disabled, else the next retry time.
            """
            if not self._reconnect_enabled:
                return self._reactor.NEVER
            try:
                self.connect()
                self._logger.info("ACE reconnected successfully")
                if self.reconnect_callback:
                    try:
                        self.reconnect_callback()
                    except Exception as e:
                        self._logger.warning(f"ACE reconnect callback failed: {e}")
                return self._reactor.NEVER
            except Exception as e:
                self._logger.warning(f"ACE reconnect failed: {e}")
                next_delay = self._reconnect_backoff
                self._reconnect_backoff = min(self._reconnect_backoff * RECONNECT_BACKOFF_FACTOR,
                                              RECONNECT_BACKOFF_MAX)
                return eventtime + next_delay

        if self._reconnect_timer is not None:
            try:
                self._reactor.unregister_timer(self._reconnect_timer)
            except Exception:
                pass

        self._reconnect_timer = self._reactor.register_timer(_reconnect_callback,
                                                              self._reactor.monotonic() + delay)

    def _quick_reconnect(self) -> None:
        """
        Fast reconnect for USB autosuspend - no backoff delay.
        """
        if not self._reconnect_enabled:
            return

        self.disconnect()

        def _quick_reconnect_cb(eventtime: float) -> float:
            """
            Reactor timer: fast reconnect after USB autosuspend, falling back
            to the backoff reconnect on failure.

            :param eventtime: Reactor event time.
            :return float: Always reactor.NEVER.
            """
            if not self._reconnect_enabled:
                return self._reactor.NEVER
            try:
                self.connect()
                self._logger.debug("ACE quick reconnect succeeded")
                if self.reconnect_callback:
                    try:
                        self.reconnect_callback()
                    except Exception as e:
                        self._logger.warning(f"ACE reconnect callback failed: {e}")
                return self._reactor.NEVER
            except Exception as e:
                self._logger.warning(f"ACE quick reconnect failed: {e}")
                self.reconnect()
                return self._reactor.NEVER

        if self._reconnect_timer is not None:
            try:
                self._reactor.unregister_timer(self._reconnect_timer)
            except Exception:
                pass

        # Reconnect after just 0.5s - enough for USB to re-enumerate
        self._reconnect_timer = self._reactor.register_timer(_quick_reconnect_cb,
                                                              self._reactor.monotonic() + 0.5)

    def send_command(self, method: str, params: Optional[Dict[str, Any]] = None,
                     timeout: float = REQUEST_TIMEOUT) -> Any:
        """
        Send a JSON-RPC command and wait for the response.

        Uses Klipper's reactor completion mechanism to block the calling
        greenlet while still allowing other reactor events to be processed.

        :param method: ACE protocol method name.
        :param params: Optional params dict for the request.
        :param timeout: Seconds to wait for the matching response.
        :return Any: The response's `result` payload (or the full dict).
        :raises ACESerialError: On write failure or an error-code reply.
        :raises ACETimeoutError: When no response arrives before timeout.
        """
        if (not self._connected
            or self._serial is None):
            error_str = "ACE not connected"
            raise ACESerialError(error_str)

        request_id = self._next_request_id
        self._next_request_id += 1

        request = {"id": request_id, "method": method}
        if params is not None:
            request["params"] = params

        payload = json.dumps(request, separators=(',', ':')).encode('utf-8')
        if len(payload) > MAX_PAYLOAD_SIZE:
            error_str = f"ACE payload too large ({len(payload)} > {MAX_PAYLOAD_SIZE})"
            raise ACESerialError(error_str)

        completion = self._reactor.completion()
        self._pending[request_id] = completion

        frame = self._build_frame(payload)
        try:
            self._serial.write(frame)
            self._serial.flush()
        except Exception as e:
            self._pending.pop(request_id, None)
            self._track_timeout()
            # A write failure is a strong disconnect signal (cable/USB drop),
            # trigger reconnect now instead of limping until the ~8s
            # heartbeat-silence check notices.
            self.reconnect()
            error_str = f"ACE write failed: {e}"
            raise ACESerialError(error_str)

        self._logger.debug(f"ACE TX: {request}")

        # try/finally so the pending entry is always removed, even if wait() is
        # interrupted.
        deadline = self._reactor.monotonic() + timeout
        try:
            result = completion.wait(deadline)
        finally:
            self._pending.pop(request_id, None)

        if result is None:
            self._track_timeout()
            error_str = f"ACE command '{method}' (id={request_id}) timed out after {timeout}s"
            raise ACETimeoutError(error_str)

        if isinstance(result, dict):
            code = result.get("code", 0)
            msg = result.get("msg", "")
            if (code != 0
                or (msg
                    and msg.upper() == "FORBIDDEN")):
                if not msg:
                    msg = "unknown error"
                error_str = f"ACE command '{method}' failed: code={code}, msg={msg}"
                raise ACESerialError(error_str)
            return result.get("result", result)

        return result

    def send_command_async(self, method: str, params: Optional[Dict[str, Any]] = None,
                           quiet: bool = False) -> None:
        """
        Send a JSON-RPC command without waiting for a response.

        :param method: ACE protocol method name.
        :param params: Optional params dict for the request.
        :param quiet: True for a routine heartbeat poll, see `_maybe_log_rx`.
        """
        if (not self._connected
            or self._serial is None):
            return

        request_id = self._next_request_id
        self._next_request_id += 1
        if len(self._async_ids) == self._async_ids.maxlen:
            evicted_id = self._async_ids[0]
            self._quiet_async_ids.discard(evicted_id)
            self._quiet_request_methods.pop(evicted_id, None)
        self._async_ids.append(request_id)
        if quiet:
            self._quiet_async_ids.add(request_id)
            self._quiet_request_methods[request_id] = method

        request = {"id": request_id, "method": method}
        if params is not None:
            request["params"] = params

        payload = json.dumps(request, separators=(',', ':')).encode('utf-8')
        frame = self._build_frame(payload)

        try:
            self._serial.write(frame)
            self._serial.flush()
        except Exception as e:
            self._logger.debug(f"ACE async write failed: {e}")
            # Same disconnect signal as the sync path, reconnect rather than
            # wait for the heartbeat-silence timeout.
            self.reconnect()
            return

        if (not quiet
            or self._debug):
            self._logger.debug(f"ACE TX (async): {request}")

    # Heartbeat
    def _start_heartbeat(self) -> None:
        """
        Start periodic heartbeat to detect dead connections.
        """
        if self._heartbeat_timer is not None:
            return
        self._heartbeat_timer = self._reactor.register_timer(self._heartbeat_tick,
            self._reactor.monotonic() + HEARTBEAT_INTERVAL)

    def _stop_heartbeat(self) -> None:
        """
        Stop heartbeat timer.
        """
        if self._heartbeat_timer is not None:
            try:
                self._reactor.unregister_timer(self._heartbeat_timer)
            except Exception:
                pass
            self._heartbeat_timer = None

    def _heartbeat_tick(self, eventtime: float) -> float:
        """
        Send periodic get_status to verify connection is alive.

        :param eventtime: Reactor event time.
        :return float: reactor.NEVER if disconnected/reconnecting, else the next tick
            time.
        """
        if not self._connected:
            return self._reactor.NEVER

        silence = eventtime - self._last_rx_time
        if silence > HEARTBEAT_INTERVAL * 4:
            self._logger.warning(f"ACE no data received for {silence:.0f}s, reconnecting")
            self.reconnect()
            return self._reactor.NEVER

        try:
            self.send_command_async("get_status", quiet=True)
        except Exception:
            pass

        # Transport-specific extra polls (ACE2 caches get_temp here); no-op on V1.
        try:
            self._poll_extras()
        except Exception:
            pass

        self._supervision_check()

        return eventtime + HEARTBEAT_INTERVAL

    def _poll_extras(self) -> None:
        """
        Hook for transport-specific periodic polls issued from the heartbeat.
        Base connection has nothing extra to poll; ACE2 overrides this to cache
        GET_TEMP. Kept fire-and-forget so the heartbeat never blocks.
        """
        pass

    # Health Supervision
    def _track_timeout(self) -> None:
        """
        Record a timeout event.
        """
        now = self._reactor.monotonic()
        self._timeout_timestamps.append(now)
        cutoff = now - COMM_SUPERVISION_WINDOW
        self._timeout_timestamps = [t for t in self._timeout_timestamps if t > cutoff]

    def _track_unsolicited(self) -> None:
        """
        Record an unsolicited message event.
        """
        now = self._reactor.monotonic()
        self._unsolicited_timestamps.append(now)
        cutoff = now - COMM_SUPERVISION_WINDOW
        self._unsolicited_timestamps = [t for t in self._unsolicited_timestamps if t > cutoff]

    def _supervision_check(self) -> None:
        """
        Check communication health; force reconnect if degraded.
        """
        now = self._reactor.monotonic()
        if now - self._last_supervision_check < SUPERVISION_CHECK_INTERVAL:
            return
        self._last_supervision_check = now

        if not self._connected:
            return

        cutoff = now - COMM_SUPERVISION_WINDOW
        self._timeout_timestamps = [t for t in self._timeout_timestamps if t > cutoff]
        self._unsolicited_timestamps = [t for t in self._unsolicited_timestamps if t > cutoff]

        timeout_count = len(self._timeout_timestamps)
        unsolicited_count = len(self._unsolicited_timestamps)

        if (timeout_count >= COMM_TIMEOUT_THRESHOLD
            and unsolicited_count >= COMM_UNSOLICITED_THRESHOLD):
            self._logger.warning(f"ACE communication unhealthy: {timeout_count} timeouts + "
                                 f"{unsolicited_count} unsolicited in {COMM_SUPERVISION_WINDOW}s, "
                                 "forcing reconnect")
            self._timeout_timestamps.clear()
            self._unsolicited_timestamps.clear()
            self.reconnect()

    # Frame Protocol
    def _build_frame(self, payload: bytes) -> bytes:
        """
        Build a binary frame wrapping the JSON payload.

        :param payload: JSON-encoded request bytes.
        :return bytes: Header + length + payload + CRC + footer frame.
        """
        length = len(payload)
        crc = crc16_ccitt_reflected(payload)
        return (FRAME_HEADER + struct.pack('<H', length) + payload + struct.pack('<H', crc) +
                FRAME_FOOTER)

    def _handle_read(self, eventtime: float) -> None:
        """
        Reactor callback invoked when data is available on the serial fd.

        Reads available bytes, appends them to the reassembly buffer and parses
        complete frames; handles USB autosuspend/disconnect by reconnecting.

        :param eventtime: Reactor event time (records last receive time).
        """
        if self._serial is None:
            return
        try:
            data = self._serial.read(4096)
        except Exception as e:
            err_msg = str(e)
            if ("returned no data" in err_msg
                or "disconnected" in err_msg):
                # USB autosuspend - device briefly disappeared.
                # Quick reconnect without backoff since it's not a real failure.
                self._logger.debug("ACE USB idle disconnect detected, quick reconnect")
                self._reconnect_backoff = RECONNECT_BACKOFF_MIN
                self._quick_reconnect()
            else:
                self._logger.error(f"ACE read error: {e}")
                self.reconnect()
            return

        if not data:
            return

        self._last_rx_time = eventtime
        self._read_buffer += data
        self._parse_frames()

    # Maximum sane payload size to reject false headers with garbage lengths
    _MAX_PAYLOAD = 8192

    # Quiet methods that never log even on change: get_temp drifts continuously.
    _NEVER_LOG_QUIET_METHODS = frozenset({"get_temp"})

    # result fields ignored only for the change comparison, not from what's logged.
    _NOISY_RESULT_FIELDS = frozenset({"temp", "humidity"})

    def _maybe_log_rx(self, response: Dict[str, Any], prefix: str) -> None:
        """
        Log an RX debug line, shared by the V1 and ACE2 frame parsers.

        A quiet reply only logs when its payload changed from the last one
        logged for that method, ignoring `_NOISY_RESULT_FIELDS`. debug=True
        or a non-quiet reply always logs.

        :param response: Decoded response dict, as received on the wire.
        :param prefix: Log line prefix ("ACE" or "ACE2").
        """
        response_id = response.get("id")
        if (self._debug
            or response_id not in self._quiet_async_ids):
            self._logger.debug(f"{prefix} RX: {response}")
            return
        method = self._quiet_request_methods.get(response_id)
        if method in self._NEVER_LOG_QUIET_METHODS:
            return
        payload = {k: v for k, v in response.items() if k != "id"}
        result = payload.get("result")
        if isinstance(result, dict):
            payload["result"] = {k: v for k, v in result.items()
                                 if k not in self._NOISY_RESULT_FIELDS}
        if payload != self._quiet_last_payload.get(method):
            self._logger.debug(f"{prefix} RX: {response}")
            self._quiet_last_payload[method] = payload

    def _parse_frames(self) -> None:
        """
        Extract and process complete frames from the read buffer.
        """
        while True:
            header_pos = self._read_buffer.find(FRAME_HEADER)
            if header_pos < 0:
                self._read_buffer = b''
                return
            if header_pos > 0:
                self._read_buffer = self._read_buffer[header_pos:]

            if len(self._read_buffer) < 7:
                return

            payload_length = struct.unpack_from('<H', self._read_buffer, 2)[0]

            # Reject impossibly large payloads (likely a false header in data)
            if payload_length > self._MAX_PAYLOAD:
                self._logger.debug(f"ACE frame: payload length {payload_length} exceeds max, "
                                   "skipping false header")
                self._read_buffer = self._read_buffer[2:]
                continue

            frame_size = 2 + 2 + payload_length + 2 + 1
            if len(self._read_buffer) < frame_size:
                return

            payload = self._read_buffer[4:4 + payload_length]
            crc_received = struct.unpack_from('<H', self._read_buffer, 4 + payload_length)[0]
            footer = self._read_buffer[4 + payload_length + 2]

            # Validate footer and CRC BEFORE consuming the frame.
            # On failure, skip past just the header bytes and rescan,
            # since a false header in data would produce garbage framing.
            if footer != FRAME_FOOTER[0]:
                self._logger.debug(f"ACE frame: invalid footer byte 0x{footer:02x}, "
                                   "rescanning for next header")
                self._read_buffer = self._read_buffer[2:]
                continue

            crc_calculated = crc16_ccitt_reflected(payload)
            if crc_received != crc_calculated:
                self._logger.debug(f"ACE frame: CRC mismatch (recv=0x{crc_received:04x}, "
                                   f"calc=0x{crc_calculated:04x}), rescanning")
                self._read_buffer = self._read_buffer[2:]
                continue

            # Frame is valid - consume it from the buffer
            self._read_buffer = self._read_buffer[frame_size:]

            try:
                response = json.loads(payload.decode('utf-8'))
            except (json.JSONDecodeError, UnicodeDecodeError) as e:
                self._logger.warning(f"ACE frame: JSON parse error: {e}")
                continue

            self._maybe_log_rx(response, "ACE")
            self._handle_response(response)

    def _response_matches_pending(self, response_id: Any, response: Dict[str, Any]) -> bool:
        """
        Whether a reply keyed to a pending request id is genuinely that
        request's reply. V1's JSON ids span the full 32-bit space and don't
        recycle in any realistic window, so a matched id is always the right
        reply. The V2 transport (16-bit wire ids) overrides this to also require
        the response opcode to match the request's, guarding the id-reuse race.

        :param response_id: the id echoed by the unit
        :param response: the decoded response
        :return bool: always True for V1
        """
        return True

    def _handle_response(self, response: Dict[str, Any]) -> None:
        """
        Route a parsed response to its pending request completion.

        Unsolicited notifications and async/heartbeat replies are forwarded to
        status_callback; id-matched replies complete their pending request.

        :param response: Parsed JSON response dict from the ACE.
        """
        response_id = response.get("id")

        if response_id is None:
            # Unsolicited notification
            self._track_unsolicited()
            if self.status_callback:
                try:
                    self.status_callback(response)
                except Exception as e:
                    # Never silent: a runout's TOOL_UNLOAD chain runs under this.
                    self._logger.error(f"ACE status_callback error: {e}\n"
                                       f"{traceback.format_exc()}")
            return

        completion = self._pending.get(response_id)
        if completion is not None:
            if not self._response_matches_pending(response_id, response):
                # id matched a pending request but the reply is for a different
                # command, a stale/late reply landing on a reused id. Drop it
                # rather than complete the request with the wrong data.
                self._logger.debug(f"ACE dropping mismatched reply for id={response_id}")
                return
            # Popped now, not left for the waiter's own cleanup in send_command,
            # so a disconnect triggered before that waiter resumes can't
            # re-complete this id and clobber the response just delivered.
            self._pending.pop(response_id, None)
            try:
                completion.complete(response)
            except Exception:
                pass
            return

        # No pending completion, check if this matches an async request
        # we fired earlier (heartbeat, etc.). Those are expected.
        try:
            self._async_ids.remove(response_id)
            is_async = True
        except ValueError:
            is_async = False
        self._quiet_async_ids.discard(response_id)
        self._quiet_request_methods.pop(response_id, None)

        # Only replies not matching an async request count as unsolicited, or
        # heartbeat replies would trip the health check on a healthy link.
        if not is_async:
            self._track_unsolicited()

        # Forward to the status callback so the unit can process slot data
        # in near-real-time.
        if self.status_callback:
            try:
                self.status_callback(response)
            except Exception as e:
                # Never silent: see the note on the unsolicited path above.
                self._logger.error(f"ACE status_callback error: {e}\n" f"{traceback.format_exc()}")

        if not is_async:
            self._logger.debug(f"ACE response for unknown request id={response_id}")

    # High-Level Hardware Commands
    def get_status(self, timeout: float = 3.0) -> Any:
        """
        Query current device status (temperatures, sensors, slots).

        :param timeout: Seconds to wait for the response.
        :return Any: The status result payload.
        """
        return self.send_command("get_status", timeout=timeout)

    def get_temp(self, timeout: float = 3.0) -> Any:
        """
        Query the unit's temperature/humidity channels.

        On the ACE2 this maps to the GET_TEMP opcode and returns the box/PTC/env
        temperatures plus humidity; the V1 ACE firmware has no such method and
        will report it as unsupported.

        :param timeout: Seconds to wait for the response.
        :return Any: The temperature result payload.
        """
        return self.send_command("get_temp", timeout=timeout)

    def get_filament_info(self, slot_index: int, timeout: float = 3.0) -> Any:
        """
        Get RFID/NFC filament data for a specific slot (0-based).

        :param slot_index: 0-based slot index.
        :param timeout: Seconds to wait for the response.
        :return Any: The filament-info result payload.
        """
        return self.send_command("get_filament_info", params={"index": slot_index},
                                 timeout=timeout)

    def get_material_info(self, slot_index: int, timeout: float = 3.0) -> Any:
        """
        Read a slot's stored material name + status (ACE2 GET_MATERIAL_INFO).

        This is the name written by set_material_name and persisted to the
        unit's NVM, distinct from the live RFID tag read (get_filament_info).

        :param slot_index: 0-based slot index.
        :param timeout: Seconds to wait for the response.
        :return Any: The material-info result payload.
        """
        return self.send_command("get_material_info", params={"index": slot_index},
                                 timeout=timeout)

    def set_material_name(self, slot_index: int, name: str, timeout: float = 3.0) -> Any:
        """
        Write a slot's stored material name (ACE2 SET_MATERIAL_NAME).

        Persists to the unit's NVM and clears the slot status byte.
        Variable-length names are accepted.

        :param slot_index: 0-based slot index.
        :param name: Material-name string to store.
        :param timeout: Seconds to wait for the response.
        :return Any: The command result payload.
        """
        return self.send_command("set_material_name", params={"index": slot_index, "name": name},
                                 timeout=timeout)

    def get_sensor_state(self, timeout: float = 3.0) -> Any:
        """
        Read the ACE2 17-channel filament-sensor bitmask (GET_SENSOR_STATE).

        :param timeout: Seconds to wait for the response.
        :return Any: A dict with `sensor_bitmask` and a per-channel `sensors`
            boolean list.
        """
        return self.send_command("get_sensor_state", timeout=timeout)

    def feed_filament(self, slot_index: int, length_mm: float, speed_mm_s: float) -> Any:
        """
        Feed filament forward from the specified slot.

        :param slot_index: Slot index (0-based)
        :param length_mm: Distance to feed in mm
        :param speed_mm_s: Feed speed in mm/s (ACE firmware native unit)
        :return Any: The response result payload.
        """
        return self.send_command(
            "feed_filament",
            params={
                "index": slot_index,
                "length": length_mm,
                "speed": speed_mm_s,
            },
            timeout=max(REQUEST_TIMEOUT, (length_mm / max(speed_mm_s, 1)) + 10),
        )

    def stop_feed_filament(self, slot_index: int) -> None:
        """
        Stop an active feed operation on the specified slot.

        :param slot_index: 0-based slot index.
        """
        self.send_command_async("stop_feed_filament", params={"index": slot_index})

    def unwind_filament(self, slot_index: int, length_mm: float, speed_mm_s: float,
                        mode: str = "normal") -> Any:
        """
        Retract/unwind filament back into the specified slot.

        :param slot_index: Slot index (0-based)
        :param length_mm: Distance to retract in mm
        :param speed_mm_s: Retract speed in mm/s (ACE firmware native unit)
        :param mode: Unwind mode ("normal" or other firmware-supported modes)
        :return Any: The response result payload.
        """
        return self.send_command(
            "unwind_filament",
            params={
                "index": slot_index,
                "length": length_mm,
                "speed": speed_mm_s,
                "mode": mode,
            },
            timeout=max(REQUEST_TIMEOUT, (length_mm / max(speed_mm_s, 1)) + 10),
        )

    def stop_unwind_filament(self, slot_index: int) -> None:
        """
        Stop an active unwind/retract operation.

        :param slot_index: 0-based slot index.
        """
        self.send_command_async("stop_unwind_filament", params={"index": slot_index})

    def start_feed_assist(self, slot_index: int, timeout: float = 2.0) -> Any:
        """
        Enable continuous motorized feed assist for a slot and wait for ACK.

        :param slot_index: 0-based slot index.
        :param timeout: Seconds to wait for the ACK.
        :return Any: The response result payload.
        """
        return self.send_command("start_feed_assist", params={"index": slot_index},
                                 timeout=timeout)

    def stop_feed_assist(self, slot_index: int) -> None:
        """
        Disable feed assist for a slot.

        :param slot_index: 0-based slot index.
        """
        self.send_command_async("stop_feed_assist", params={"index": slot_index})

    def stop_feed_assist_sync(self, slot_index: int, timeout: float = 2.0) -> Any:
        """
        Disable feed assist for a slot and wait for ACK.

        :param slot_index: 0-based slot index.
        :param timeout: Seconds to wait for the ACK.
        :return Any: The response result payload.
        """
        return self.send_command("stop_feed_assist", params={"index": slot_index}, timeout=timeout)

    def update_feeding_speed(self, slot_index: int, speed_mm_s: float) -> None:
        """
        Update the speed of an active feed operation.

        Speed is mm/s, matching feed_filament/unwind_filament, not mm/min.

        :param slot_index: 0-based slot index.
        :param speed_mm_s: New feed speed in mm/s.
        """
        self.send_command_async("update_feeding_speed",
                                params={"index": slot_index, "speed": speed_mm_s})

    def update_unwinding_speed(self, slot_index: int, speed_mm_s: float) -> None:
        """
        Update the speed of an active unwind operation.

        Speed is mm/s (see update_feeding_speed).

        :param slot_index: 0-based slot index.
        :param speed_mm_s: New unwind speed in mm/s.
        """
        self.send_command_async(
            "update_feeding_speed",   # UPDATE_SPEED opcode; direction is per-slot
            params={"index": slot_index, "speed": speed_mm_s},
        )

    def start_drying(self, temp_c: float, fan_speed_rpm: int, duration_min: float) -> Any:
        """
        Start a filament drying cycle.
        NOTE: the firmware ignores fan_speed and runs the fan fixed at 7000.

        :param temp_c: Target dryer temperature in degrees Celsius.
        :param fan_speed_rpm: Requested fan speed (ignored by firmware).
        :param duration_min: Drying duration in minutes.
        :return Any: The response result payload.
        """
        return self.send_command(
            "drying",
            params={
                "temp": temp_c,
                "fan_speed": fan_speed_rpm,
                "duration": duration_min,
            },
        )

    def stop_drying(self) -> Any:
        """
        Stop an active drying cycle.

        :return Any: The response result payload.
        """
        return self.send_command("drying_stop")

    def enable_rfid(self) -> Any:
        """
        Enable RFID/NFC tag detection.

        :return Any: The response result payload.
        """
        return self.send_command("enable_rfid")

    def disable_rfid(self) -> Any:
        """
        Disable RFID/NFC tag detection.

        :return Any: The response result payload.
        """
        return self.send_command("disable_rfid")

    # Commands from Anycubic's ACE protocol
    # set_filament_info works (code 0); other protocol methods return 400
    # InvalidCommand on this firmware, so probe with AFC_ACE_CMD before adding wrappers.

    def set_filament_info(self, slot_index: int, filament_type: str, color_rgb: Any) -> Any:
        """
        Write filament type + colour to a slot (SetFilamentInfo). Accepted by
        the firmware (code 0) but has no effect on an empty slot
        (get_filament_info still reads blank). Not wired into any flow.

        :param slot_index: 0-based slot index.
        :param filament_type: Material type string to write.
        :param color_rgb: [r, g, b] (0-255).
        :return Any: The response result payload.
        """
        return self.send_command("set_filament_info", params={"index": slot_index,
                                 "type": filament_type, "color": list(color_rgb)})

