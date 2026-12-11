"""
Unit tests for afc_lib's afc_lib/sensors/runout.py

Covers:
  - VirtualRunoutHelper
  - VirtualFilamentSensor
"""

from __future__ import annotations

from unittest.mock import MagicMock

from afc_lib.sensors import VirtualRunoutHelper, VirtualFilamentSensor
from tests.conftest import MockGCodeCommand


# ── VirtualRunoutHelper ─────────────────────────────────────────────────────
class TestVirtualRunoutHelper:
    """VirtualRunoutHelper is the minimal runout-tracking backend used by
    VirtualFilamentSensor (FPS_PSF virtual sensors)."""

    def _make_helper(self, runout_cb=None, enable_runout=False):
        from tests.conftest import MockPrinter
        printer = MockPrinter()
        helper = VirtualRunoutHelper(printer, "FPS1_expanded", runout_cb=runout_cb,
                                     enable_runout=enable_runout)
        return helper, printer

    def test_init_defaults(self):
        helper, printer = self._make_helper()
        assert helper.printer is printer
        assert helper.name == "FPS1_expanded"
        assert helper.sensor_enabled is False
        assert helper.filament_present is False
        assert helper.runout_callback is None
        assert helper.insert_gcode is None
        assert helper.runout_gcode is None
        assert helper.event_delay == 0.0
        assert helper._reactor is printer.get_reactor()
        assert helper.min_event_systime == helper._reactor.NEVER

    def test_init_enable_runout_coerced_to_bool(self):
        helper, _ = self._make_helper(enable_runout=1)
        assert helper.sensor_enabled is True

    def test_init_no_runout_cb_caches_keyword_only_as_false(self):
        helper, _ = self._make_helper(runout_cb=None)
        assert helper._runout_callback_is_keyword_only is False

    def test_init_positional_runout_cb_caches_keyword_only_as_false(self):
        def positional_cb(eventtime):
            pass

        helper, _ = self._make_helper(runout_cb=positional_cb)
        assert helper._runout_callback_is_keyword_only is False

    def test_init_keyword_only_runout_cb_caches_keyword_only_as_true(self):
        def keyword_only_cb(*, eventtime):
            pass

        helper, _ = self._make_helper(runout_cb=keyword_only_cb)
        assert helper._runout_callback_is_keyword_only is True

    def test_init_kwargs_only_runout_cb_caches_keyword_only_as_true(self):
        """A **kwargs-only callback's first param kind is VAR_KEYWORD, not
        KEYWORD_ONLY, so a check on the first param's kind alone would
        misclassify this as positional and fail to bind eventtime at all."""
        def kwargs_cb(**kwargs):
            pass

        helper, _ = self._make_helper(runout_cb=kwargs_cb)
        assert helper._runout_callback_is_keyword_only is True

    def test_init_args_then_eventtime_runout_cb_caches_keyword_only_as_true(self):
        """*args makes the trailing eventtime keyword-only, but the first
        param's kind is VAR_POSITIONAL, not KEYWORD_ONLY, so a check on the
        first param's kind alone would misclassify this as positional."""
        def args_then_eventtime_cb(*args, eventtime):
            pass

        helper, _ = self._make_helper(runout_cb=args_then_eventtime_cb)
        assert helper._runout_callback_is_keyword_only is True

    def test_note_filament_present_updates_state(self):
        helper, _ = self._make_helper()
        helper.note_filament_present(100.0, True)
        assert helper.filament_present is True

    def test_note_filament_present_same_state_is_noop(self):
        """No state change -> early return, no callback invoked even if enabled."""
        cb = MagicMock()
        helper, _ = self._make_helper(runout_cb=cb, enable_runout=True)
        # filament_present already False; calling with False again should no-op
        helper.note_filament_present(100.0, False)
        cb.assert_not_called()
        assert helper.filament_present is False

    def test_note_filament_present_transition_to_absent_fires_callback(self):
        cb = MagicMock()
        helper, _ = self._make_helper(runout_cb=cb, enable_runout=True)
        idle_to = helper.printer.lookup_object("idle_timeout")
        idle_to.get_status.return_value = {"state": "Printing"}
        helper.note_filament_present(100.0, True)   # present
        cb.assert_not_called()
        helper.note_filament_present(101.0, False)  # -> absent, should fire
        cb.assert_called_once_with(101.0)
        assert helper.filament_present is False

    def test_note_filament_present_transition_to_present_never_fires_callback(self):
        """Independent coverage of the `not new_state` operand of
        `not new_state and self.sensor_enabled and callable(self.runout_callback)
        and is_printing`: sensor_enabled, a callable callback, and is_printing
        are all held True here, so only the transition-to-present (not
        new_state is False) direction is what prevents the callback firing."""
        cb = MagicMock()
        helper, _ = self._make_helper(runout_cb=cb, enable_runout=True)
        idle_to = helper.printer.lookup_object("idle_timeout")
        idle_to.get_status.return_value = {"state": "Printing"}
        helper.note_filament_present(100.0, True)  # absent -> present
        cb.assert_not_called()
        assert helper.filament_present is True

    def test_note_filament_present_no_callback_when_runout_disabled(self):
        """Independent coverage of the `self.sensor_enabled` operand: the
        transition is to absent, the callback is callable, and is_printing
        is True -- only sensor_enabled=False prevents the callback firing."""
        cb = MagicMock()
        helper, _ = self._make_helper(runout_cb=cb, enable_runout=False)
        idle_to = helper.printer.lookup_object("idle_timeout")
        idle_to.get_status.return_value = {"state": "Printing"}
        helper.note_filament_present(100.0, True)
        helper.note_filament_present(101.0, False)
        cb.assert_not_called()
        assert helper.filament_present is False

    def test_note_filament_present_no_callback_when_none(self):
        """Independent coverage of the `callable(self.runout_callback)`
        operand: the transition is to absent, sensor_enabled and is_printing
        are both True -- only runout_callback being None prevents the
        callback firing (and prevents a crash from calling None)."""
        helper, _ = self._make_helper(runout_cb=None, enable_runout=True)
        idle_to = helper.printer.lookup_object("idle_timeout")
        idle_to.get_status.return_value = {"state": "Printing"}
        helper.note_filament_present(100.0, True)
        helper.note_filament_present(101.0, False)  # should not raise
        assert helper.filament_present is False

    def test_note_filament_present_no_callback_when_not_printing(self):
        """Independent coverage of the `is_printing` operand: the transition
        is to absent, sensor_enabled is True, and the callback is callable --
        only the printer not being in the "Printing" state prevents the
        callback firing."""
        cb = MagicMock()
        helper, _ = self._make_helper(runout_cb=cb, enable_runout=True)
        idle_to = helper.printer.lookup_object("idle_timeout")
        idle_to.get_status.return_value = {"state": "Ready"}
        helper.note_filament_present(100.0, True)
        helper.note_filament_present(101.0, False)
        cb.assert_not_called()
        assert helper.filament_present is False

    def test_note_filament_present_exception_fallback_uses_kwarg(self):
        """Some callers' runout callbacks only accept eventtime as a kwarg;
        the Exception fallback should retry with eventtime=eventtime."""
        calls = []

        def picky_callback(*, eventtime):
            calls.append(eventtime)

        helper, _ = self._make_helper(runout_cb=picky_callback, enable_runout=True)
        pause_resume = helper.printer.lookup_object("pause_resume")
        idle_to = helper.printer.lookup_object("idle_timeout")
        idle_to.get_status.return_value = {"state": "Printing"}
        helper.note_filament_present(100.0, True)
        helper.note_filament_present(101.0, False)
        assert calls == [101.0]
        assert helper.filament_present is False
        pause_resume.cmd_PAUSE.assert_not_called()

    def test_callback_raising_type_error_is_not_retried(self):
        """A TypeError raised from inside the callback's own body (not from
        a signature mismatch on the call itself) must not be mistaken for
        one and retried with a different calling convention -- that would
        invoke the callback twice."""
        failing_callback = MagicMock()
        failing_callback.side_effect = TypeError("Raise Type Error 1")
        helper, _ = self._make_helper(
            runout_cb=failing_callback, enable_runout=True)
        idle_to = helper.printer.lookup_object("idle_timeout")
        idle_to.get_status.return_value = {"state": "Printing"}
        pause_resume = helper.printer.lookup_object("pause_resume")
        # Setting filament present
        helper.note_filament_present(100.0, True)
        helper.runout_callback.assert_not_called()
        helper.note_filament_present(101.0, False)

        assert helper.runout_callback.call_count == 1
        first_call = helper.runout_callback.call_args_list[0]
        assert first_call.args == (101.0,)
        assert first_call.kwargs == {}
        pause_resume.cmd_PAUSE.assert_called_once()

    def test_callback_does_not_try_second_time(self):
        failing_callback = MagicMock()
        helper, _ = self._make_helper(
            runout_cb=failing_callback, enable_runout=True)
        idle_to = helper.printer.lookup_object("idle_timeout")
        idle_to.get_status.side_effect = [
            {"state": "Printing"},
            {"state": "Printing"},
            {"state": "Paused"},
        ]
        # Setting filament present
        helper.note_filament_present(100.0, True)
        helper.runout_callback.assert_not_called()
        helper.note_filament_present(101.0, False)
        helper.note_filament_present(102.0, False)

        assert helper.runout_callback.call_count == 1
        first_call = helper.runout_callback.call_args_list[0]

        assert first_call.args == (101.0,)
        assert first_call.kwargs == {}

    def test_note_filament_present_eventtime_defaults_to_monotonic(self):
        seen_eventtimes = []
        helper, printer = self._make_helper(runout_cb=seen_eventtimes.append, enable_runout=True)
        idle_to = helper.printer.lookup_object("idle_timeout")
        idle_to.get_status.return_value = {"state": "Printing"}
        printer.get_reactor()._monotonic = 555.0
        helper.note_filament_present(None, True)   # present, no callback yet
        helper.note_filament_present(None, False)  # absent -> callback fires with monotonic()
        assert seen_eventtimes == [555.0]
        assert helper.filament_present is False

    def test_note_filament_present_ignores_extra_kwargs(self):
        """**_kwargs lets this be called with the same signature as the real
        Klipper runout_helper.note_filament_present (which some callers use)."""
        helper, _ = self._make_helper()
        helper.note_filament_present(eventtime=100.0, is_filament_present=True,
                                     extra_unused_kwarg="ignored")
        assert helper.filament_present is True

    def test_get_status_reports_present_and_enabled(self):
        helper, _ = self._make_helper(enable_runout=True)
        helper.note_filament_present(100.0, True)
        status = helper.get_status()
        assert status == {"filament_detected": True, "enabled": True}

    def test_get_status_reports_absent_and_disabled(self):
        helper, _ = self._make_helper(enable_runout=False)
        status = helper.get_status(123.0)
        assert status == {"filament_detected": False, "enabled": False}


# ── VirtualFilamentSensor ───────────────────────────────────────────────────

class TestVirtualFilamentSensor:
    """VirtualFilamentSensor lets FPS_PSF buffers expose a
    filament_switch_sensor-shaped object for Mainsail/Fluidd, without
    requiring a physical sensor pin."""

    def _make_printer_with_add_object(self):
        from tests.conftest import MockPrinter
        printer = MockPrinter()
        # MockPrinter has no add_object; give it a real dict-backed one so we
        # can exercise the success path (including the GUI-hide rename).
        def add_object(name, obj):
            printer.objects[name] = obj
        printer.add_object = add_object
        return printer

    def test_init_registers_object_visible_in_gui(self):
        printer = self._make_printer_with_add_object()
        mock_logger = MagicMock()
        sensor = VirtualFilamentSensor(printer, "FPS1_expanded", logger=mock_logger,
                                       show_in_gui=True)
        assert "filament_switch_sensor FPS1_expanded" in printer.objects
        assert printer.objects["filament_switch_sensor FPS1_expanded"] is sensor
        assert sensor.printer is printer
        assert sensor.logger is mock_logger
        assert sensor._object_name == "filament_switch_sensor FPS1_expanded"

    def test_init_hides_object_from_gui_when_requested(self):
        printer = self._make_printer_with_add_object()
        sensor = VirtualFilamentSensor(printer, "FPS1_expanded", logger=MagicMock(),
                                       show_in_gui=False)
        assert "filament_switch_sensor FPS1_expanded" not in printer.objects
        assert "_filament_switch_sensor FPS1_expanded" in printer.objects
        assert printer.objects["_filament_switch_sensor FPS1_expanded"] is sensor

    def test_init_falls_back_to_dict_registration_when_add_object_missing(self):
        """MockPrinter has no add_object attribute by default -- this exercises
        the except-Exception fallback path (direct dict registration)."""
        from tests.conftest import MockPrinter
        printer = MockPrinter()
        assert not hasattr(printer, "add_object")
        sensor = VirtualFilamentSensor(printer, "FPS1_expanded", logger=MagicMock())
        assert printer.objects.get("filament_switch_sensor FPS1_expanded") is sensor

    def test_init_fallback_noop_when_objects_is_not_a_dict(self):
        """When add_object is missing AND printer.objects isn't a dict, the
        fallback registration should silently no-op rather than raise."""
        class BarePrinter:
            def get_reactor(self):
                from tests.conftest import MockReactor
                return MockReactor()

            def lookup_object(self, name, default=None):
                return default

        printer = BarePrinter()
        assert not hasattr(printer, "add_object")
        assert not hasattr(printer, "objects")
        sensor = VirtualFilamentSensor(printer, "FPS1_expanded", logger=MagicMock())
        assert sensor.name == "FPS1_expanded"

    def test_init_registers_gcode_commands(self):
        printer = self._make_printer_with_add_object()
        gcode = printer.lookup_object("gcode")
        gcode.register_mux_command = MagicMock()
        VirtualFilamentSensor(printer, "FPS1_expanded", logger=MagicMock())
        registered = [c.args[0] for c in gcode.register_mux_command.call_args_list]
        assert "QUERY_FILAMENT_SENSOR" in registered
        assert "SET_FILAMENT_SENSOR" in registered

    def test_init_returns_early_when_gcode_object_missing(self):
        """When printer has no gcode object yet, init should not raise and
        should simply skip command registration."""
        printer = self._make_printer_with_add_object()
        printer._gcode = None
        sensor = VirtualFilamentSensor(printer, "FPS1_expanded", logger=MagicMock())
        assert sensor.name == "FPS1_expanded"

    def test_init_swallows_gcode_registration_exceptions(self):
        """If register_mux_command raises (e.g. duplicate registration),
        init should not propagate the exception."""
        printer = self._make_printer_with_add_object()
        gcode = printer.lookup_object("gcode")
        gcode.register_mux_command = MagicMock(side_effect=Exception("already registered"))
        sensor = VirtualFilamentSensor(printer, "FPS1_expanded", logger=MagicMock())
        assert sensor.name == "FPS1_expanded"

    def test_get_status_delegates_to_runout_helper(self):
        printer = self._make_printer_with_add_object()
        sensor = VirtualFilamentSensor(printer, "FPS1_expanded", logger=MagicMock())
        sensor.runout_helper.note_filament_present(100.0, True)
        assert sensor.get_status(100.0) == {"filament_detected": True, "enabled": False}

    def test_cmd_query_filament_sensor_reports_detected(self):
        printer = self._make_printer_with_add_object()
        sensor = VirtualFilamentSensor(printer, "FPS1_expanded", logger=MagicMock())
        sensor.runout_helper.note_filament_present(100.0, True)
        gcmd = MockGCodeCommand()
        sensor.cmd_QUERY_FILAMENT_SENSOR(gcmd)
        gcmd.respond_info.assert_called_once_with(
            "Filament Sensor FPS1_expanded: filament detected")

    def test_cmd_query_filament_sensor_reports_not_detected(self):
        printer = self._make_printer_with_add_object()
        sensor = VirtualFilamentSensor(printer, "FPS1_expanded", logger=MagicMock())
        gcmd = MockGCodeCommand()
        sensor.cmd_QUERY_FILAMENT_SENSOR(gcmd)
        gcmd.respond_info.assert_called_once_with(
            "Filament Sensor FPS1_expanded: filament not detected")

    def test_cmd_set_filament_sensor_enables(self):
        printer = self._make_printer_with_add_object()
        sensor = VirtualFilamentSensor(printer, "FPS1_expanded", logger=MagicMock())
        gcmd = MockGCodeCommand(params={"ENABLE": 1})
        sensor.cmd_SET_FILAMENT_SENSOR(gcmd)
        gcmd.get_int.assert_called_once_with("ENABLE", 1, minval=0, maxval=1)
        assert sensor.runout_helper.sensor_enabled is True

    def test_cmd_set_filament_sensor_disables(self):
        printer = self._make_printer_with_add_object()
        sensor = VirtualFilamentSensor(printer, "FPS1_expanded", logger=MagicMock())
        sensor.runout_helper.sensor_enabled = True
        gcmd = MockGCodeCommand(params={"ENABLE": 0})
        sensor.cmd_SET_FILAMENT_SENSOR(gcmd)
        assert sensor.runout_helper.sensor_enabled is False

    def test_cmd_set_filament_sensor_invokes_enable_callback(self):
        printer = self._make_printer_with_add_object()
        enable_cb = MagicMock()
        sensor = VirtualFilamentSensor(printer, "FPS1_expanded", logger=MagicMock(),
                                       enable_cb=enable_cb)
        gcmd = MockGCodeCommand(params={"ENABLE": 1})
        sensor.cmd_SET_FILAMENT_SENSOR(gcmd)
        assert sensor.runout_helper.sensor_enabled is True
        enable_cb.assert_called_once_with(True, gcmd=gcmd)

        gcmd = MockGCodeCommand(params={"ENABLE": 0})
        sensor.cmd_SET_FILAMENT_SENSOR(gcmd)
        assert sensor.runout_helper.sensor_enabled is False
        enable_cb.assert_called_with(False, gcmd=gcmd)

    def test_cmd_set_filament_sensor_without_callback(self):
        """Buffers and other users pass no enable_cb -- toggling must still work."""
        printer = self._make_printer_with_add_object()
        sensor = VirtualFilamentSensor(printer, "FPS1_expanded", logger=MagicMock())
        gcmd = MockGCodeCommand(params={"ENABLE": 1})
        sensor.cmd_SET_FILAMENT_SENSOR(gcmd)
        assert sensor.runout_helper.sensor_enabled is True
