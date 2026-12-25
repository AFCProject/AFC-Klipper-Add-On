"""
Typed test fakes and real-construction builders for the BMCU unit tests.

Every fake declares its attribute set explicitly so a typo'd or missing attribute fails
the test instead of returning a truthy MagicMock. The BMCU firmware is modelled by
BmcuWire: FakeSerial hands every frame the driver writes to the wire, which answers as
the BMCU-Klipper firmware would (HELLO_ACK, ACK, STATUS, OP_RESULT ...), and
BmcuReactor delivers those answers to the driver's fd callback while it waits on a
completion or pauses, so the real BMCUConnection runs its real handshake and request
matching against scripted hardware.

Self-contained on purpose: the BMCU tests import nothing from the ACE or OpenAMS test
helpers so the BMCU work can be upstreamed on its own.
"""

from __future__ import annotations

import struct
import sys
import termios
import types
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import pytest

import extras.AFC_BMCU as bmcu_module
from extras.AFC_BMCU import (
    CHANNELS, MOTION_IDLE, MOTION_ON_USE, MSG_ABORT_OP, MSG_ACK, MSG_CAL_AUTO_START,
    MSG_CALIBRATION, MSG_CHANNEL_RETRACT, MSG_FEED_DISTANCE, MSG_FEED_TO_CONTACT,
    MSG_GET_OP_RESULT, MSG_GET_SNAPSHOT, MSG_GET_STATUS, MSG_HELLO, MSG_HELLO_ACK,
    MSG_MARK_LOADED, MSG_MARK_UNLOADED, MSG_OP_RESULT, MSG_PING, MSG_PONG, MSG_RESET_ERROR,
    MSG_RUNTIME_SYNC, MSG_SESSION_CONFIRM, MSG_SET_MOTION, MSG_SET_SLOT_INFO, MSG_SLOT_INFO,
    MSG_SNAPSHOT, MSG_STATUS, MSG_STOP_ALL, OP_BUFFER_CALIBRATION, OP_CHANNEL_RETRACT,
    OP_FEED_DISTANCE, OP_FEED_TO_CONTACT, OP_STATE_ABORTED, OP_STATE_DONE, OP_STATE_IDLE,
    OP_STATE_RUNNING, ROUTE_EMPTY, ROUTE_LOADED, ROUTE_UNCERTAIN, BMCUConnection, afcBMCU,
    encode_packet,
)
from tests.conftest import MockAFC, MockConfig, MockLogger, MockPrinter

UID = bytes(range(1, 13))
SESSION = 0x1234ABCD
_STATUS = struct.Struct("<B4B4B4B4BB4BBBH4f4f4hIII4B6B")
_HELLO_ACK = struct.Struct("<12sBBBBIIBB")
_CALIBRATION = struct.Struct("<BBBbfffff")
_OP_RESULT = struct.Struct("<IBBBBffI")
_ACK = struct.Struct("<IBH")
_ERROR = struct.Struct("<BHI")


class Recorder:
    """A plain callable that records calls; optionally returns a value or raises."""

    def __init__(self, result: Any = None, raises: Optional[BaseException] = None) -> None:
        """
        :param result: value every call returns
        :param raises: exception every call raises instead
        """
        self.calls: List[Tuple[Tuple[Any, ...], Dict[str, Any]]] = []
        self.result = result
        self.raises = raises

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """
        Record the call.

        :return Any: result
        """
        self.calls.append((args, kwargs))
        if self.raises is not None:
            raise self.raises
        return self.result

    @property
    def called(self) -> bool:
        """
        :return bool: whether it was called at all
        """
        return len(self.calls) > 0

    @property
    def call_count(self) -> int:
        """
        :return int: number of calls
        """
        return len(self.calls)

    @property
    def last_args(self) -> Tuple[Any, ...]:
        """
        :return tuple: positional arguments of the last call
        """
        return self.calls[-1][0]


class StopScript:
    """
    A should_stop stand-in: answers the scripted values in order, then `then` for every
    later call, and counts its calls.
    """

    def __init__(self, *values: bool, then: bool = False) -> None:
        """
        :param values: answers of the first calls, in order
        :param then: answer once the script has run out
        """
        self.values = list(values)
        self.then = then
        self.calls = 0

    def __call__(self) -> bool:
        """
        :return bool: the next answer
        """
        self.calls += 1
        if self.values:
            return self.values.pop(0)
        return self.then


def stop_at(call: int) -> StopScript:
    """
    :param call: 1-based call from which the answer is True
    :return StopScript: False for the calls before it, True from it on
    """
    return StopScript(*([False] * (call - 1)), then=True)


# Payload builders

def hello_payload(uid: bytes = UID, firmware: Tuple[int, int, int] = (1, 0, 4), proto: int = 1,
                  caps: int = 0, session: int = SESSION, channels: int = CHANNELS,
                  load_pressure_pct: int = 82) -> bytes:
    """
    :return bytes: a HELLO_ACK payload
    """
    return _HELLO_ACK.pack(uid, firmware[0], firmware[1], firmware[2], proto, caps, session,
                           channels, load_pressure_pct)


def status_payload(now_channel: int = 0xFF, route: Optional[List[int]] = None,
                   motion: Optional[List[int]] = None, present: Optional[List[int]] = None,
                   buffer_pct: Optional[List[int]] = None, cal_mask: int = 0x0F,
                   capture_mask: Optional[List[int]] = None, encoder_mask: int = 0x0F,
                   connected_mask: int = 0x0F, error_flags: int = 0,
                   meters: Optional[List[float]] = None,
                   buffer_raw: Optional[List[float]] = None, pwm: Optional[List[int]] = None,
                   session: int = SESSION, event_counter: int = 1, op_id: int = 0,
                   op_type: int = 0, op_channel: int = 0, op_state: int = OP_STATE_IDLE,
                   op_reason: int = 0, auto: Optional[List[int]] = None) -> bytes:
    """
    :return bytes: an 88-byte STATUS payload with every channel field defaulted
    """
    route = route if route is not None else [ROUTE_EMPTY] * 4
    motion = motion if motion is not None else [MOTION_IDLE] * 4
    present = present if present is not None else [1, 1, 0, 0]
    buffer_pct = buffer_pct if buffer_pct is not None else [50] * 4
    capture_mask = capture_mask if capture_mask is not None else [0] * 4
    meters = meters if meters is not None else [0.0] * 4
    buffer_raw = buffer_raw if buffer_raw is not None else [0.0] * 4
    pwm = pwm if pwm is not None else [0] * 4
    auto = auto if auto is not None else [0] * 6
    return _STATUS.pack(now_channel, *route, *motion, *present, *buffer_pct, cal_mask,
                        *capture_mask, encoder_mask, connected_mask, error_flags, *meters,
                        *buffer_raw, *pwm, session, event_counter, op_id, op_type, op_channel,
                        op_state, op_reason, *auto)


def calibration_payload(channel: int, valid: bool = True, mask: int = 0x07,
                        polarity: int = 1) -> bytes:
    """
    :return bytes: a 24-byte CALIBRATION payload
    """
    return _CALIBRATION.pack(channel, mask, 1 if valid else 0, polarity, 0.5, 0.0, 0.1, 0.5, 0.9)


def snapshot_payload(status: Optional[bytes] = None, valid: Iterable[bool] = (True,) * 4,
                     channels: Optional[List[int]] = None) -> bytes:
    """
    :return bytes: a SNAPSHOT payload (status + four calibrations)
    """
    status = status if status is not None else status_payload()
    channels = channels if channels is not None else list(range(CHANNELS))
    return status + b"".join(calibration_payload(ch, ok) for ch, ok in zip(channels, valid))


def op_result_payload(op_id: int, op_type: int = OP_FEED_TO_CONTACT, channel: int = 0,
                      state: int = OP_STATE_DONE, reason: int = 10, target_mm: float = 500.0,
                      measured_mm: float = 480.0, duration_ms: int = 6000) -> bytes:
    """
    :return bytes: an OP_RESULT payload
    """
    return _OP_RESULT.pack(op_id, op_type, channel, state, reason, target_mm, measured_mm,
                           duration_ms)


def ack_payload(cmd_id: int, ok: bool = True, err: int = 0) -> bytes:
    """
    :return bytes: an ACK payload
    """
    return _ACK.pack(cmd_id, 1 if ok else 0, err)


def error_payload(channel: int = 0, code: int = 35, details: int = 0) -> bytes:
    """
    :return bytes: an ERROR payload
    """
    return _ERROR.pack(channel, code, details)


def frame(msg_type: int, seq: int, cmd_id: int, payload: bytes = b"") -> bytes:
    """
    :return bytes: one wire frame as the firmware sends it
    """
    return encode_packet(msg_type, seq, cmd_id, payload)


# Logger and reactor

class BmcuLogger(MockLogger):
    """conftest's MockLogger with raw lines recorded as ("raw", message) too."""

    def raw(self, msg: str, **kwargs: Any) -> None:
        """
        :param msg: finished message
        """
        self.messages.append(("raw", msg))


class BmcuCompletion:
    """Reactor completion whose wait lets the fake firmware answer."""

    def __init__(self, reactor: BmcuReactor) -> None:
        """
        :param reactor: the reactor whose idle hook delivers frames
        """
        self._reactor = reactor
        self.result: Any = None
        self.completed = False

    def complete(self, value: Any) -> None:
        """
        :param value: completion value
        """
        self.result = value
        self.completed = True

    def wait(self, waketime: Optional[float] = None, waketime_result: Any = None) -> Any:
        """
        Run the reactor's idle hook until completed or waketime passes.

        :param waketime: deadline on the reactor clock
        :param waketime_result: returned on a timeout
        :return Any: the completion value or waketime_result
        """
        while not self.completed:
            self._reactor.idle()
            if self.completed:
                break
            if (waketime is None
                or self._reactor.monotonic() >= waketime):
                return waketime_result
            self._reactor.advance(self._reactor.wait_step)
        return self.result


class BmcuReactor:
    """
    Klipper reactor stand-in with a settable clock.

    pause() moves the clock forward and runs the idle hook (frame delivery). Timers and
    callbacks are recorded; run_callbacks() and fire_timers() run them on demand.
    """
    NOW = 0.0
    NEVER = 9_999_999_999.0

    def __init__(self, monotonic: float = 100.0) -> None:
        """
        :param monotonic: initial clock
        """
        self._monotonic = monotonic
        self.wait_step = 0.05
        self.fd_callbacks: Dict[int, Callable[[float], None]] = {}
        self.unregistered_fds: List[Any] = []
        self.timers: List[Tuple[Callable[[float], float], float]] = []
        self.unregistered_timers: List[Any] = []
        self.callbacks: List[Tuple[Callable[[float], Any], Optional[float]]] = []
        self.pauses: List[float] = []
        self.idle_hooks: List[Callable[[], None]] = []
        # Called on every pause, for tests that change the world while the driver waits.
        self.on_pause: Optional[Callable[[float], None]] = None

    def monotonic(self) -> float:
        """
        :return float: the clock
        """
        return self._monotonic

    def advance(self, seconds: float) -> None:
        """
        :param seconds: how far to move the clock
        """
        self._monotonic += seconds

    def idle(self) -> None:
        """Run every idle hook (delivers the firmware's frames to the fd callbacks)."""
        for hook in list(self.idle_hooks):
            hook()

    def pause(self, until: float) -> None:
        """
        :param until: clock value to sleep to
        """
        self.pauses.append(until)
        if until > self._monotonic:
            self._monotonic = until
        self.idle()
        if self.on_pause is not None:
            self.on_pause(self._monotonic)

    def register_fd(self, fd: int, read_callback: Callable[[float], None],
                    write_callback: Any = None) -> Dict[str, Any]:
        """
        :return dict: the fd handle
        """
        self.fd_callbacks[fd] = read_callback
        return {"fd": fd}

    def unregister_fd(self, handle: Dict[str, Any]) -> None:
        """
        :param handle: a register_fd result
        """
        self.unregistered_fds.append(handle)
        self.fd_callbacks.pop(handle["fd"], None)

    def register_timer(self, callback: Callable[[float], float],
                       waketime: float = NEVER) -> Tuple[Callable[[float], float], float]:
        """
        :return tuple: the timer handle
        """
        handle = (callback, waketime)
        self.timers.append(handle)
        return handle

    def update_timer(self, timer: Any, waketime: float) -> None:
        """
        :param timer: a register_timer result
        :param waketime: new wake time
        """

    def unregister_timer(self, timer: Any) -> None:
        """
        :param timer: a register_timer result
        """
        self.unregistered_timers.append(timer)
        if timer in self.timers:
            self.timers.remove(timer)

    def fire_timers(self) -> List[float]:
        """
        Run every registered timer once at the current clock.

        :return list: the timers' return values
        """
        results = []
        for callback, _waketime in list(self.timers):
            results.append(callback(self._monotonic))
        return results

    def register_callback(self, callback: Callable[[float], Any],
                          waketime: Optional[float] = None) -> None:
        """
        :param callback: reactor callback
        :param waketime: when it is due
        """
        self.callbacks.append((callback, waketime))

    def register_async_callback(self, callback: Callable[[float], Any],
                                waketime: Optional[float] = None) -> None:
        """
        :param callback: reactor callback
        :param waketime: when it is due
        """
        self.callbacks.append((callback, waketime))

    def run_callbacks(self) -> int:
        """
        Run the pending callbacks once, in order; callbacks they add stay pending.

        :return int: how many ran
        """
        pending = self.callbacks
        self.callbacks = []
        for callback, _waketime in pending:
            callback(self._monotonic)
        return len(pending)

    def completion(self) -> BmcuCompletion:
        """
        :return BmcuCompletion: a completion bound to this reactor
        """
        return BmcuCompletion(self)


# Serial port and firmware model

class BmcuWire:
    """
    The BMCU-Klipper firmware as the driver sees it on the wire.

    reply() answers each frame the driver writes. Channel state (present, route, motion,
    buffer_pct, meters, cal_mask) is editable between calls; status() packs it. Operations
    (feeds, retract, calibration) finish per op_script: each started operation pops the
    next entry, a dict of op_result_payload fields, or runs until finish_op() when the
    script is empty. refuse maps a message id to an ACK error code; silent lists message
    ids that get no answer at all; raise_error lists message ids answered with ERROR.
    """

    def __init__(self, firmware: Tuple[int, int, int] = (1, 0, 4), proto: int = 1,
                 channels: int = CHANNELS, session: int = SESSION, uid: bytes = UID) -> None:
        """
        :param firmware: version reported in HELLO_ACK
        :param proto: protocol reported in HELLO_ACK
        :param channels: channel count reported in HELLO_ACK
        :param session: session id
        :param uid: hardware uid
        """
        self.firmware = firmware
        self.proto = proto
        self.channels = channels
        self.session = session
        self.uid = uid
        self.present = [1, 1, 0, 0]
        self.route = [ROUTE_EMPTY] * 4
        self.motion = [MOTION_IDLE] * 4
        self.buffer_pct = [50] * 4
        self.meters = [0.0] * 4
        self.pwm = [0] * 4
        # Whether a feed leaves the route UNCERTAIN as the firmware does (off for the tests
        # written before it was modelled).
        self.feeds_begin_route_changes = False
        self.cal_mask = 0x0F
        self.error_flags = 0
        self.event_counter = 1
        self.tx_seq = 1
        self.received: List[Tuple[int, int, int, bytes]] = []
        self.runtime_payloads: List[bytes] = []
        self.slots: List[bytes] = []
        self.refuse: Dict[int, int] = {}
        self.silent: List[int] = []
        self.raise_error: Dict[int, int] = {}
        self.op_script: List[Dict[str, Any]] = []
        self.running_op: Optional[Dict[str, Any]] = None
        self.finished_ops: Dict[int, bytes] = {}
        self.hellos = 0
        # Distance an aborted operation reports as moved.
        self.abort_measured_mm = 0.0
        # How a pull-back ends: after `polls` GET_STATUS requests the channel goes idle,
        # its odometer moves back `meters` and its present flag becomes `present`
        # (None keeps it). None here: the pull-back never ends.
        self.pullback: Optional[Dict[str, Any]] = {"polls": 1, "meters": 0.15, "present": None}
        self._pullback_channel: Optional[int] = None
        self._pullback_polls = 0
        # Buffer readings the next GET_STATUS replies report on the pulled-back channel.
        self.pullback_buffer: List[int] = []
        # Motor PWM readings the next GET_STATUS replies report on the pulled-back channel.
        self.pullback_pwm: List[int] = []
        # Metres the pulled-back channel's odometer moves back by on the next GET_STATUS replies.
        self.pullback_travel: List[float] = []
        # Hooks a test may set: called with the op dict when an operation starts.
        self.on_op_start: Optional[Callable[[Dict[str, Any]], None]] = None

    def _frame(self, msg_type: int, cmd_id: int, payload: bytes = b"") -> bytes:
        """
        :return bytes: a frame with the next tx sequence number
        """
        data = frame(msg_type, self.tx_seq, cmd_id, payload)
        self.tx_seq += 1
        return data

    def status(self, cmd_id: int = 0) -> bytes:
        """
        :param cmd_id: command id to echo (0 for an unsolicited status)
        :return bytes: a STATUS frame of the current state
        """
        op = self.running_op
        return self._frame(MSG_STATUS, cmd_id, self.status_payload(op))

    def status_payload(self, op: Optional[Dict[str, Any]] = None) -> bytes:
        """
        :param op: the running operation, if any
        :return bytes: STATUS payload of the current state
        """
        return status_payload(
            route=list(self.route), motion=list(self.motion), present=list(self.present),
            buffer_pct=list(self.buffer_pct), cal_mask=self.cal_mask,
            error_flags=self.error_flags, meters=list(self.meters), pwm=list(self.pwm),
            session=self.session,
            event_counter=self.event_counter,
            op_id=op["op_id"] if op else 0, op_type=op["op_type"] if op else 0,
            op_channel=op["channel"] if op else 0,
            op_state=OP_STATE_RUNNING if op else OP_STATE_IDLE)

    def snapshot(self, cmd_id: int) -> bytes:
        """
        :return bytes: a SNAPSHOT frame of the current state
        """
        valid = [bool(self.cal_mask & (1 << ch)) for ch in range(CHANNELS)]
        return self._frame(MSG_SNAPSHOT, cmd_id, snapshot_payload(self.status_payload(), valid))

    def finish_op(self, state: int = OP_STATE_DONE, reason: int = 10, measured_mm: float = 0.0,
                  target_mm: Optional[float] = None) -> bytes:
        """
        Finish the running operation and return its OP_RESULT frame (unsolicited, cmd_id =
        op_id as the firmware sends it).

        :param state: final state
        :param reason: reason code
        :param measured_mm: distance moved
        :param target_mm: target, the operation's own when None
        :return bytes: the OP_RESULT frame
        """
        op = self.running_op
        assert op is not None, "no operation running"
        self.running_op = None
        target = op["target_mm"] if target_mm is None else target_mm
        payload = op_result_payload(op["op_id"], op["op_type"], op["channel"], state, reason,
                                    target, measured_mm, 1000)
        self.finished_ops[op["op_id"]] = payload
        return self._frame(MSG_OP_RESULT, op["op_id"], payload)

    def _start_op(self, msg_type: int, cmd_id: int, channel: int, op_type: int,
                  target_mm: float) -> List[bytes]:
        """
        Accept an operation: ACK, then an OP_RESULT at once when scripted.

        :return list: frames to send
        """
        self.running_op = {"op_id": cmd_id, "op_type": op_type, "channel": channel,
                           "target_mm": target_mm, "msg_type": msg_type}
        # A feed begins a route change (firmware main.cpp ams_state_begin_change, called by
        # bmcu_protocol.cpp start_distance_op for every feed): the route reads UNCERTAIN
        # until the host commits it.
        if (self.feeds_begin_route_changes
            and msg_type in (MSG_FEED_TO_CONTACT, MSG_FEED_DISTANCE)):
            self.route[channel] = ROUTE_UNCERTAIN
        if self.on_op_start is not None:
            self.on_op_start(self.running_op)
        out = [self._frame(MSG_ACK, cmd_id, ack_payload(cmd_id))]
        if self.op_script:
            script = self.op_script.pop(0)
            if script.get("hang"):
                return out
            out.append(self.finish_op(script.get("state", OP_STATE_DONE),
                                      script.get("reason", 10),
                                      script.get("measured_mm", 0.0),
                                      script.get("target_mm")))
        return out

    def reply(self, msg_type: int, seq: int, cmd_id: int, payload: bytes) -> List[bytes]:
        """
        Answer one frame from the driver.

        :return list: frames the firmware sends back, in order
        """
        self.received.append((msg_type, seq, cmd_id, payload))
        if msg_type in self.silent:
            return []
        if msg_type in self.raise_error:
            return [self._frame(bmcu_module.MSG_ERROR, cmd_id,
                                error_payload(0, self.raise_error[msg_type]))]
        if msg_type in self.refuse:
            return [self._frame(MSG_ACK, cmd_id, ack_payload(cmd_id, False, self.refuse[msg_type]))]
        ack = [self._frame(MSG_ACK, cmd_id, ack_payload(cmd_id))]
        if msg_type == MSG_HELLO:
            self.hellos += 1
            self.motion = [MOTION_IDLE] * 4
            return [self._frame(MSG_HELLO_ACK, cmd_id,
                                hello_payload(self.uid, self.firmware, self.proto, 0,
                                              self.session, self.channels))]
        if msg_type == MSG_SESSION_CONFIRM:
            return ack
        if msg_type == MSG_RUNTIME_SYNC:
            self.runtime_payloads.append(payload)
            return ack
        if msg_type == MSG_GET_SNAPSHOT:
            return [self.snapshot(cmd_id)]
        if msg_type == MSG_GET_STATUS:
            self._advance_pullback()
            return [self.status(cmd_id)]
        if msg_type == MSG_PING:
            return [self._frame(MSG_PONG, cmd_id, payload)]
        if msg_type == MSG_SET_MOTION:
            self.motion[payload[0]] = payload[1]
            # Firmware 1.0.4 commits the route LOADED on ON_USE.
            if payload[1] == bmcu_module.MOTION_ON_USE:
                self.route[payload[0]] = ROUTE_LOADED
            if payload[1] == bmcu_module.MOTION_PULL_BACK:
                self._pullback_channel = payload[0]
                self._pullback_polls = 0
            return ack
        if msg_type == MSG_MARK_LOADED:
            self.route[payload[0]] = ROUTE_LOADED
            self.motion[payload[0]] = MOTION_IDLE
            return ack
        if msg_type == MSG_MARK_UNLOADED:
            self.route[payload[0]] = ROUTE_EMPTY
            self.motion[payload[0]] = MOTION_IDLE
            return ack
        if msg_type in (MSG_FEED_TO_CONTACT, MSG_FEED_DISTANCE):
            channel, millimeters, _pct, _timeout = struct.unpack("<BfBI", payload)
            op_type = OP_FEED_TO_CONTACT if msg_type == MSG_FEED_TO_CONTACT else OP_FEED_DISTANCE
            return self._start_op(msg_type, cmd_id, channel, op_type, millimeters)
        if msg_type == MSG_CHANNEL_RETRACT:
            return self._start_op(msg_type, cmd_id, payload[0], OP_CHANNEL_RETRACT, 0.0)
        if msg_type == MSG_CAL_AUTO_START:
            return self._start_op(msg_type, cmd_id, 0, OP_BUFFER_CALIBRATION, 0.0)
        if msg_type == MSG_ABORT_OP:
            if self.running_op is not None:
                return ack + [self.finish_op(OP_STATE_ABORTED, 6, self.abort_measured_mm)]
            return ack
        if msg_type == MSG_GET_OP_RESULT:
            op_id: int = struct.unpack("<I", payload)[0]
            if op_id in self.finished_ops:
                return [self._frame(MSG_OP_RESULT, cmd_id, self.finished_ops[op_id])]
            return []
        if msg_type in (MSG_STOP_ALL, MSG_RESET_ERROR):
            if msg_type == MSG_STOP_ALL:
                self.motion = [MOTION_IDLE] * 4
            return ack
        if msg_type == MSG_SET_SLOT_INFO:
            self.slots.append(payload)
            return [self._frame(MSG_SLOT_INFO, cmd_id, payload)]
        if msg_type == bmcu_module.MSG_GET_CALIBRATION:
            return [self._frame(MSG_CALIBRATION, cmd_id, calibration_payload(payload[0]))]
        return ack

    def _advance_pullback(self) -> None:
        """Move a running pull-back one status poll forward."""
        channel = self._pullback_channel
        if channel is None:
            return
        self.event_counter += 1
        if self.pullback_buffer:
            self.buffer_pct[channel] = self.pullback_buffer.pop(0)
        if self.pullback_pwm:
            self.pwm[channel] = self.pullback_pwm.pop(0)
        if self.pullback_travel:
            self.meters[channel] -= self.pullback_travel.pop(0)
        if self.pullback is None:
            return
        self._pullback_polls += 1
        if self._pullback_polls < self.pullback["polls"]:
            return
        self.motion[channel] = MOTION_IDLE
        self.meters[channel] -= self.pullback["meters"]
        if self.pullback["present"] is not None:
            self.present[channel] = self.pullback["present"]
        self._pullback_channel = None

    def sent(self, msg_type: int) -> List[Tuple[int, int, int, bytes]]:
        """
        :param msg_type: message id
        :return list: the received frames of that type
        """
        return [item for item in self.received if item[0] == msg_type]


class FakeSerial:
    """pyserial.Serial stand-in wired to a BmcuWire."""

    def __init__(self, wire: BmcuWire, **kwargs: Any) -> None:
        """
        :param wire: the firmware model answering writes
        :param kwargs: the Serial() arguments, kept for assertions
        """
        self.wire = wire
        self.kwargs = kwargs
        self.inbox = bytearray()
        self.written: List[bytes] = []
        self.closed = False
        self.flushes = 0
        # Most bytes one write() takes; None takes everything, 0 models a full port.
        self.write_limit: Optional[int] = None
        self._decoder = bmcu_module.StreamDecoder()
        self.resets = 0
        self.write_error: Optional[Exception] = None
        self.read_error: Optional[Exception] = None
        # Frames queued here are delivered before the wire's answers.
        self.unsolicited: List[bytes] = []

    def fileno(self) -> int:
        """
        :return int: a fixed descriptor
        """
        return 7

    def open(self) -> None:
        """pyserial's open() after the settings are set: nothing to do on the fake."""

    def setDTR(self, value: bool = True) -> None:
        """
        :param value: the DTR level, not modelled
        """

    def setRTS(self, value: bool = True) -> None:
        """
        :param value: the RTS level, not modelled
        """

    def reset_input_buffer(self) -> None:
        """Count the reset."""
        self.resets += 1

    def reset_output_buffer(self) -> None:
        """Count the reset."""
        self.resets += 1

    def write(self, data: bytes) -> int:
        """
        Decode the driver's frame and queue the wire's answers.

        :param data: the frame
        :return int: bytes written
        """
        if self.write_error is not None:
            raise self.write_error
        if self.write_limit is not None:
            data = data[:self.write_limit]
        self.written.append(data)
        for msg_type, seq, cmd_id, payload in self._decoder.feed(data):
            for reply in self.wire.reply(msg_type, seq, cmd_id, payload):
                self.inbox.extend(reply)
        return len(data)

    def flush(self) -> None:
        """Count the flush."""
        self.flushes += 1

    def read(self, size: int = 1) -> bytes:
        """
        :param size: most bytes to return
        :return bytes: queued frames
        """
        if self.read_error is not None:
            raise self.read_error
        while self.unsolicited:
            self.inbox.extend(self.unsolicited.pop(0))
        data = bytes(self.inbox[:size])
        del self.inbox[:size]
        return data

    def close(self) -> None:
        """Mark closed."""
        self.closed = True


class FakeSerialModule:
    """A `serial` module stand-in: Serial() returns FakeSerials on one wire."""

    def __init__(self, wire: Optional[BmcuWire] = None,
                 open_error: Optional[Exception] = None) -> None:
        """
        :param wire: firmware model, a default one when None
        :param open_error: raised by Serial() when set
        """
        self.wire = wire if wire is not None else BmcuWire()
        self.open_error = open_error
        self.ports: List[FakeSerial] = []

    def Serial(self, **kwargs: Any) -> FakeSerial:
        """
        :return FakeSerial: the opened port
        """
        if self.open_error is not None:
            raise self.open_error
        port = FakeSerial(self.wire, **kwargs)
        self.ports.append(port)
        return port

    @property
    def port(self) -> FakeSerial:
        """
        :return FakeSerial: the last opened port
        """
        return self.ports[-1]


_REAL_SETTLE = bmcu_module.BMCUConnection._settle


class FakeSelect:
    """select stand-in: the fake port's descriptor is writable unless its limit is 0."""

    def __init__(self, module: "FakeSerialModule") -> None:
        """
        :param module: the fake serial module whose ports are asked
        """
        self.module = module

    def select(self, rlist: List[int], wlist: List[int], xlist: List[int],
               timeout: float = 0) -> Tuple[List[int], List[int], List[int]]:
        """
        :param rlist: unused
        :param wlist: the descriptors asked for writing
        :param xlist: unused
        :param timeout: must be 0, the driver never waits
        :return tuple: wlist when the last port takes bytes, else nothing
        """
        assert timeout == 0
        if (self.module.ports
            and self.module.port.write_limit == 0):
            return [], [], []
        return [], list(wlist), []


class FakeTermios:
    """termios stand-in: the port's descriptor is a fake, so no real tty is ever touched."""

    HUPCL = 0o2000
    TCSANOW = 0

    def tcgetattr(self, fd: int) -> List[Any]:
        """
        :param fd: the descriptor
        :return list: an attribute list with HUPCL set
        """
        return [0, 0, self.HUPCL, 0, 0, 0, []]

    def tcsetattr(self, fd: int, when: int, attrs: List[Any]) -> None:
        """
        :param fd: the descriptor
        :param when: TCSANOW
        :param attrs: the attribute list
        """


def install_serial(monkeypatch: pytest.MonkeyPatch, module: FakeSerialModule) -> None:
    """
    Make `import serial` inside the driver return the fake module, give the driver a fake
    termios for the fake port, and skip the settle after the open (the connect tests run
    the settle themselves).

    :param monkeypatch: pytest monkeypatch
    :param module: the fake
    """
    monkeypatch.setitem(sys.modules, "serial", module)
    monkeypatch.setattr(bmcu_module, "select", FakeSelect(module))
    # A test that installed its own fakes for these keeps them.
    if bmcu_module.termios is termios:
        monkeypatch.setattr(bmcu_module, "termios", FakeTermios())
    if bmcu_module.BMCUConnection._settle is _REAL_SETTLE:
        monkeypatch.setattr(bmcu_module.BMCUConnection, "_settle", lambda self: None)


def deliver(reactor: BmcuReactor, port: FakeSerial) -> Callable[[], None]:
    """
    Make the reactor's idle hook feed the port's queued frames to the registered fd callback.

    :param reactor: the reactor
    :param port: the port whose inbox is read
    :return callable: the hook (already registered)
    """
    def hook() -> None:
        callback = reactor.fd_callbacks.get(port.fileno())
        if (callback is not None
            and (port.inbox or port.unsolicited)):
            callback(reactor.monotonic())
    reactor.idle_hooks.append(hook)
    return hook


def make_connection(monkeypatch: pytest.MonkeyPatch, wire: Optional[BmcuWire] = None,
                    connect: bool = True,
                    open_error: Optional[Exception] = None,
                    runtime_payload: Any = "default", name: str = "BMCU_1",
                    port: str = "/dev/ttyACM0") -> Tuple[BMCUConnection, BmcuReactor, BmcuLogger,
                                                         FakeSerialModule]:
    """
    A real BMCUConnection on a fake serial module, connected unless told otherwise.

    :param monkeypatch: pytest monkeypatch
    :param wire: firmware model
    :param connect: run connect()
    :param open_error: Serial() failure
    :param runtime_payload: the payload to set; "default" builds a valid one
    :param name: unit name
    :param port: serial device path
    :return tuple: (connection, reactor, logger, serial module)
    """
    reactor = BmcuReactor()
    logger = BmcuLogger()
    module = FakeSerialModule(wire, open_error)
    install_serial(monkeypatch, module)
    conn = BMCUConnection(reactor, port, logger, 115200, name)  # type: ignore
    if runtime_payload == "default":
        runtime_payload = default_runtime_payload()
    conn.runtime_payload = runtime_payload
    # Deliver frames for whatever port Serial() opens.
    def hook() -> None:
        for opened in module.ports:
            callback = reactor.fd_callbacks.get(opened.fileno())
            if (callback is not None
                and (opened.inbox or opened.unsolicited)):
                callback(reactor.monotonic())
    reactor.idle_hooks.append(hook)
    if connect:
        conn.connect()
        logger.messages.clear()
    return conn, reactor, logger, module


def default_runtime_payload() -> bytes:
    """
    :return bytes: a RUNTIME_SYNC payload with BMCU-Klipper's defaults
    """
    return bmcu_module.pack_runtime_sync(82, 80.0, 80.0, 12.0, 20000.0, 40, [200.0] * 4,
                                         [120.0] * 4, (255, 255, 255))


# Lane, extruder, hub fakes

class FakeHub:
    """AFC_hub stand-in. virtual=None means a hub with no is_virtual_pin attribute."""

    def __init__(self, name: str = "BMCU_1_hub", virtual: Optional[bool] = True,
                 bowden: float = 900.0) -> None:
        """
        :param name: hub name
        :param virtual: is_virtual_pin() result; None removes the method
        :param bowden: afc_bowden_length
        """
        self.name = name
        self.fullname = f"AFC_hub {name}"
        self.afc_bowden_length = bowden
        self.afc_unload_bowden_length = bowden + 100
        # AFC_hub.hub_clear_move_dis, as the BMCU template sets it.
        self.hub_clear_move_dis = 30.0
        self._virtual = virtual
        # What the real AFC_hub.state reads: its switch, and for a virtual hub its lanes.
        self._state = False
        self.lanes: Dict[str, Any] = {}
        # A hub type without is_virtual_pin() at all, as the driver must cope with.
        if virtual is not None:
            self.is_virtual_pin = self._is_virtual_pin

    def _is_virtual_pin(self) -> bool:
        """
        :return bool: whether the hub is virtual
        """
        return bool(self._virtual)


class FakeExtruder:
    """AFC_extruder stand-in with the attributes the BMCU driver reads."""

    def __init__(self, name: str = "extruder", tool_start: Optional[str] = "pin",
                 tool_stn: float = 72.0, tool_stn_unload: float = 100.0,
                 lane_loaded: Optional[str] = None) -> None:
        """
        :param name: extruder name
        :param tool_start: pin_tool_start value: a pin, "buffer", "virtual" or None
        :param tool_stn: toolhead sensor to nozzle distance
        :param tool_stn_unload: unload retract from the sensor
        :param lane_loaded: lane the extruder reports loaded
        """
        self.name = name
        self.th_extruder_name = name
        self.tool_start = tool_start
        self.filament_sensor_name: Optional[str] = None
        self.custom_unselect: Optional[str] = None
        self.park_detector_obj: Any = None
        self.toolhead_extruder: Any = types.SimpleNamespace(nozzle_diameter=0.4)
        self.tool_stn = tool_stn
        self.tool_stn_unload = tool_stn_unload
        self.tool_load_speed = 25.0
        self.tool_unload_speed = 25.0
        self.lane_loaded = lane_loaded
        # A U1 head's own motion sensor (u1_filament_sensor_name), None without one.
        self.fila_tool_start: Any = None
        # The tool_end sensor's reading (AFCExtruder.tool_end_state).
        self.tool_end_state = False
        # Whether the head is picked up; False is docked.
        self.picked = False
        self.prep_on_shuttle_check = Recorder(result="")
        self.clear_stale_sensor_state = Recorder()
        self.set_status_led = Recorder()

    @property
    def has_toolhead_sensor(self) -> bool:
        """
        :return bool: as AFCExtruder.has_toolhead_sensor: a pin, a buffer or a U1 sensor
        """
        if self.tool_start == "virtual":
            return False
        return bool(self.tool_start) or self.fila_tool_start is not None

    def on_shuttle(self) -> bool:
        """
        :return bool: whether the head is picked up
        """
        return self.picked


class FakeBuffer:
    """AFC_buffer stand-in with the advance latch the load enables."""

    def __init__(self) -> None:
        """
        Start with the latch untouched.
        """
        self.enable_advance_latch = Recorder()


class FakeLane:
    """AFCLane stand-in with the explicit state the BMCU unit touches."""

    def __init__(self, name: str, index: int, extruder_obj: Optional[FakeExtruder] = None,
                 hub_obj: Optional[FakeHub] = None, tool_loaded: bool = False,
                 prep_state: bool = False, loaded_to_hub: bool = False,
                 sensor: bool = False) -> None:
        """
        :param name: lane name
        :param index: 1-based channel from the unit: option
        :param extruder_obj: the lane's extruder
        :param hub_obj: the lane's hub
        :param tool_loaded: in the toolhead
        :param prep_state: filament present
        :param loaded_to_hub: staged at the hub
        :param sensor: the toolhead sensor's current reading
        """
        self.name = name
        self.index = index
        self.extruder_obj = extruder_obj if extruder_obj is not None else FakeExtruder()
        self.hub_obj = hub_obj
        self.hub = hub_obj.name if hub_obj is not None else None
        self.buffer_obj: Optional[FakeBuffer] = None
        self.buffer_name: Optional[str] = None
        self.afc_extruder_name = self.extruder_obj.name
        self.unit_obj: Any = None
        self.tool_loaded = tool_loaded
        self.prep_state = prep_state
        self.loaded_to_hub = loaded_to_hub
        self._load_state = False
        self.status: Any = None
        self.dist_hub = 60.0
        self.load_to_hub = False
        self.tool_max_unload_attempts = 2
        self.short_move_dis = 10.0
        self.color = "FF0000"
        self.material = "PLA"
        # AFC_lane.extruder_temp: the lane's one extruder temperature, None without one.
        self.extruder_temp: Optional[int] = None
        self.spool_id = 7
        self.map = ["T0"]
        self.sensor = sensor
        self.sensor_readings: List[bool] = []
        self.led_index = "AFC_Indicator:1"
        self.led_spool_index: Optional[str] = None
        self.led_use_filament_color = False
        self.led_ready = "0,1,0,0"
        self.led_not_ready = "0,0,0,0.25"
        self.led_fault = "1,0,0,0"
        self.led_tool_loaded = "0,1,0,0"
        self.led_tool_loaded_idle = "0.4,0.4,0,0"
        self.led_tool_unloaded = "1,0,0,0"
        self.led_spool_illum = "1,1,1,1"
        self.led_loading = "0,0,1,0"
        self.led_unloading = "0,0,1,0"
        self.current_led_state = ""
        self.handle_load_runout = Recorder()
        self.unsync_to_extruder = Recorder()
        self.sync_to_extruder = Recorder()
        self.select_lane = Recorder()
        self.disable_buffer = Recorder()
        self.enable_buffer = Recorder()
        self.send_lane_data = Recorder()
        self.do_enable = Recorder()
        self.set_afc_prep_done = Recorder()
        self.set_tool_unloaded = Recorder()
        self.activate_toolhead_extruder = Recorder()

    @property
    def raw_load_state(self) -> bool:
        """
        :return bool: _load_state, as AFCLane.raw_load_state
        """
        return self._load_state

    def is_direct_hub(self) -> bool:
        """
        :return bool: False, the lanes share the unit's hub
        """
        return False

    def get_toolhead_pre_sensor_state(self) -> bool:
        """
        The toolhead sensor: the next scripted reading, else the fixed one.

        :return bool: sensor state
        """
        if self.sensor_readings:
            self.sensor = self.sensor_readings.pop(0)
        return self.sensor

    def map_to_string(self) -> str:
        """
        :return str: the lane's T commands
        """
        return ", ".join(self.map) if self.map else "NONE"


class FakeGcmd:
    """Gcode command stand-in: params plus the responses it got."""

    def __init__(self, **params: Any) -> None:
        """
        :param params: the command's parameters
        """
        self._params = params
        self.responses: List[str] = []

    def get(self, name: str, default: Any = None) -> Any:
        """
        :return Any: the parameter
        """
        return self._params.get(name, default)

    def get_int(self, name: str, default: Any = None, minval: Any = None,
                maxval: Any = None) -> Any:
        """
        :return Any: the parameter as int
        """
        value = self._params.get(name, default)
        return int(value) if value is not None else None

    def respond_info(self, msg: str) -> None:
        """
        :param msg: the response
        """
        self.responses.append(msg)


# The command context the tests pass where the unit only hands it on
GCMD = FakeGcmd()
# A make_unit value that leaves the option out of the config.
UNSET = object()


# Unit builder

class UnitRig:
    """Everything make_unit built, for assertions."""

    def __init__(self, unit: afcBMCU, afc: MockAFC, printer: MockPrinter, reactor: BmcuReactor,
                 logger: BmcuLogger, module: Optional[FakeSerialModule], hub: FakeHub,
                 extruder: FakeExtruder) -> None:
        """
        :param unit: the unit
        :param afc: its AFC
        :param printer: its printer
        :param reactor: the reactor
        :param logger: the AFC logger
        :param module: the fake serial module (None when unconnected)
        :param hub: the unit's hub
        :param extruder: the unit's extruder
        """
        self.unit = unit
        self.afc = afc
        self.printer = printer
        self.reactor = reactor
        self.logger = logger
        self.module = module
        self.hub = hub
        self.extruder = extruder
        # printer.send_event calls made after the build, as (event, args)
        self.events: List[Tuple[str, Tuple[Any, ...]]] = []

    @property
    def wire(self) -> BmcuWire:
        """
        :return BmcuWire: the firmware model
        """
        assert self.module is not None
        return self.module.wire

    @property
    def lanes(self) -> List[FakeLane]:
        """
        :return list: the unit's lanes in order
        """
        return list(self.unit.lanes.values())  # type: ignore[arg-type]

    def lane(self, name: str) -> FakeLane:
        """
        :return FakeLane: the named lane
        """
        return self.unit.lanes[name]  # type: ignore[return-value]

    def errors(self) -> List[str]:
        """
        :return list: handle_lane_failure messages, in order
        """
        return [call.args[1] for call in self.afc.error.handle_lane_failure.call_args_list]


def make_unit(monkeypatch: pytest.MonkeyPatch, lanes: Iterable[Tuple[str, int]] = (
        ("lane1", 1), ("lane2", 2), ("lane3", 3), ("lane4", 4)),
        values: Optional[Dict[str, Any]] = None, connected: bool = True,
        wire: Optional[BmcuWire] = None, hub_virtual: Optional[bool] = True,
        tool_start: Optional[str] = "pin", connect_handler: bool = True) -> UnitRig:
    """
    Build an afcBMCU through its real __init__ on conftest's mocks, with FakeLanes in
    its channel map, a FakeHub and FakeExtruder registered on the printer, handle_connect
    run, and (connected=True) handle_ready run with the reactor callbacks drained so the
    real BMCUConnection is up on a BmcuWire. Records are cleared once wiring is done.

    :param monkeypatch: pytest monkeypatch
    :param lanes: (name, index) pairs
    :param values: [AFC_BMCU] options over the rig's defaults, UNSET to leave one out
    :param connected: connect the unit to a fake BMCU
    :param wire: firmware model for the connection
    :param hub_virtual: the hub's is_virtual_pin result (None: no such method)
    :param tool_start: the extruder's pin_tool_start
    :param connect_handler: run handle_connect
    :return UnitRig: the built objects
    """
    afc = MockAFC()
    reactor = BmcuReactor()
    logger = BmcuLogger()
    afc.reactor = reactor
    afc.logger = logger
    afc.function.in_print.return_value = False
    afc.function.is_printing.return_value = False
    afc.post_unload_macro = None
    afc.park = True
    afc.park_cmd = "MOVE_TO_DISCARD_FILAMENT_POSITION"
    printer = MockPrinter(afc=afc)
    printer._reactor = reactor
    printer.reactor = reactor
    printer._gcode.register_mux_command = Recorder()  # type: ignore[method-assign]
    # One gcode object, as on a printer: afc.run_script runs scripts through AFC's.
    afc.gcode = printer._gcode
    events: List[Tuple[str, Tuple[Any, ...]]] = []
    real_send_event = printer.send_event

    def send_event(event: str, *args: Any) -> None:
        events.append((event, args))
        real_send_event(event, *args)
    printer.send_event = send_event  # type: ignore[method-assign]
    hub = FakeHub(virtual=hub_virtual)
    extruder = FakeExtruder(tool_start=tool_start)
    printer._objects["AFC_hub BMCU_1_hub"] = hub
    printer._objects["AFC_extruder extruder"] = extruder
    options: Dict[str, Any] = {"serial_port": "/dev/ttyACM0", "hub": "BMCU_1_hub",
                               "extruder": "extruder",
                               "arrival_contact_pct": 98}
    if values:
        options.update(values)
    options = {key: value for key, value in options.items() if value is not UNSET}
    config = MockConfig(name="AFC_BMCU BMCU_1", printer=printer, values=options)
    unit = afcBMCU(config)
    for name, index in lanes:
        lane = FakeLane(name, index, extruder, hub)
        lane.unit_obj = unit
        unit.lanes[name] = lane  # type: ignore[assignment]
        hub.lanes[name] = lane
    module: Optional[FakeSerialModule] = None
    if connect_handler:
        unit.handle_connect()
        # The rigs are past the one-time staged record migration; its own tests re-arm it.
        unit._migrate_staged.clear()

    def hook() -> None:
        # Deliver for whichever fake serial module is installed, also one a test
        # installs after the build.
        installed = sys.modules.get("serial")
        for opened in getattr(installed, "ports", []):
            callback = reactor.fd_callbacks.get(opened.fileno())
            if (callback is not None
                and (opened.inbox or opened.unsolicited)):
                callback(reactor.monotonic())
    reactor.idle_hooks.append(hook)
    if connected:
        module = FakeSerialModule(wire)
        install_serial(monkeypatch, module)
        unit.handle_ready()
        reactor.run_callbacks()
        assert unit._conn is not None and unit._conn.connected, logger.messages
        reactor.callbacks.clear()
        module.wire.received.clear()
        module.wire.runtime_payloads.clear()
    logger.messages.clear()
    afc.error.reset_mock()
    afc.save_vars.reset_mock()
    afc.move_e_pos = Recorder()  # type: ignore[assignment]
    afc.do_tool_cut_tip_form = Recorder()  # type: ignore[attr-defined]
    events.clear()
    rig = UnitRig(unit, afc, printer, reactor, logger, module, hub, extruder)
    rig.events = events
    return rig


def connection_of(rig: UnitRig) -> BMCUConnection:
    """
    :return BMCUConnection: the unit's live connection
    """
    conn = rig.unit._conn
    assert conn is not None
    return conn


def push_status(rig: UnitRig) -> None:
    """
    Make the firmware send an unsolicited STATUS of its current state and deliver it.

    :param rig: the rig
    """
    rig.module.port.unsolicited.append(rig.wire.status())  # type: ignore[union-attr]
    rig.reactor.idle()


