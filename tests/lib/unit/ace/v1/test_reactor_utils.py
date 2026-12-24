"""Unit tests for lib/src/afc_lib/unit/ace/v1/reactor_utils.py."""

from __future__ import annotations

import threading
import time
from typing import Dict

import pytest

from afc_lib.unit.ace.v1 import ACESerialError, run_off_reactor, _HeldLog
from tests.ace_helpers import AceLogger, AceP2ThreadedReactor, Recorder


class TestRunOffReactor:
    def test_runs_on_a_worker_while_the_reactor_turns(self):
        reactor = AceP2ThreadedReactor()
        main = threading.get_ident()
        seen: Dict[str, int] = {}

        def slow() -> str:
            """A blocking probe."""
            seen["thread"] = threading.get_ident()
            time.sleep(0.3)
            return "/dev/ttyACM2"

        assert run_off_reactor(reactor, slow) == "/dev/ttyACM2"
        assert seen["thread"] != main
        # The reactor kept turning for the whole probe ...
        assert reactor.ticks >= 10
        # ... and the wake-up ran on the reactor thread, not the worker.
        assert reactor.completions[0].completed_on == main

    def test_worker_exception_is_raised_on_the_reactor(self):
        reactor = AceP2ThreadedReactor()
        failure = ACESerialError("no unit found")

        def boom() -> None:
            """A probe that fails."""
            raise failure

        with pytest.raises(ACESerialError) as excinfo:
            run_off_reactor(reactor, boom)
        assert excinfo.value is failure

    def test_gives_up_after_the_timeout(self):
        reactor = AceP2ThreadedReactor()
        gate = threading.Event()
        try:
            with pytest.raises(ACESerialError, match=r"^probe did not finish within 0s$"):
                run_off_reactor(reactor, lambda: gate.wait(5), what="probe", timeout=0.2)
        finally:
            gate.set()

    def test_reactor_without_async_callbacks_runs_inline(self):
        class _Bare:
            """A reactor with no register_async_callback."""

        assert run_off_reactor(_Bare(), threading.get_ident) == threading.get_ident()


class TestHeldLog:
    def test_holds_lines_then_replays_them_in_order(self):
        held = _HeldLog()
        held.debug("d")
        held.info("i")
        held.warning("w")
        held.error("e")
        logger = AceLogger()

        held.replay(logger)

        assert logger.messages == [("debug", "d"), ("info", "i"),
                                   ("warning", "w"), ("error", "e")]
        assert held._lines == []

    def test_unsupported_attribute_raises(self):
        held = _HeldLog()

        with pytest.raises(AttributeError):
            held.respond_info("nope")

    def test_replay_swallows_a_logger_exception(self):
        held = _HeldLog()
        held.info("boom")
        logger = AceLogger()
        logger.info = Recorder(raises=RuntimeError("down"))

        held.replay(logger)

        assert held._lines == []
