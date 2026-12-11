"""
Unit tests for afc_lib's afc_lib/sensors/switch.py

Covers:
  - add_filament_switch()
  - DebounceButton
"""

from __future__ import annotations

from unittest.mock import MagicMock

from afc_lib.sensors import add_filament_switch, DebounceButton


# ── add_filament_switch ──────────────────────────────────────────────────────

def _make_printer_for_filament_switch():
    """MockPrinter/MockAFC pair for add_filament_switch: it builds a real
    configfile.ConfigWrapper and calls printer.load_object with it, which
    resolves to a fresh MagicMock since no real filament_switch_sensor
    module is registered under that name in tests."""
    from tests.conftest import MockAFC, MockPrinter
    afc = MockAFC()
    return MockPrinter(afc=afc)


class TestAddFilamentSwitch:
    def test_registers_switch_under_full_sensor_name_when_shown(self):
        printer = _make_printer_for_filament_switch()
        fila, _ = add_filament_switch("test_switch", "PA0", printer, show_sensor=True)
        assert printer._objects["filament_switch_sensor test_switch"] is fila

    def test_hides_sensor_by_prefixing_object_name_when_not_shown(self):
        printer = _make_printer_for_filament_switch()
        add_filament_switch("test_switch", "PA0", printer, show_sensor=False)
        assert "_filament_switch_sensor test_switch" in printer._objects
        assert "filament_switch_sensor test_switch" not in printer._objects

    def test_returns_debounce_button_instance(self):
        printer = _make_printer_for_filament_switch()
        _, debounce = add_filament_switch("test_switch", "PA0", printer)
        assert isinstance(debounce, DebounceButton)

    def test_sets_sensor_enabled_from_enable_runout(self):
        printer = _make_printer_for_filament_switch()
        fila, _ = add_filament_switch("test_switch", "PA0", printer, enable_runout=True)
        assert fila.runout_helper.sensor_enabled is True

    def test_sensor_enabled_false_when_enable_runout_false(self):
        printer = _make_printer_for_filament_switch()
        fila, _ = add_filament_switch("test_switch", "PA0", printer, enable_runout=False)
        assert fila.runout_helper.sensor_enabled is False

    def test_disables_runout_pause_always(self):
        """AFC handles its own pausing; runout_pause must always end up
        False regardless of what the underlying sensor defaults to."""
        printer = _make_printer_for_filament_switch()
        fila, _ = add_filament_switch("test_switch", "PA0", printer)
        assert fila.runout_helper.runout_pause is False

    def test_runout_callback_overrides_runout_event_handler(self):
        """When a runout_callback is supplied, it must replace the sensor's
        internal runout event handler and clear insert_gcode, and set
        runout_gcode to 1."""
        printer = _make_printer_for_filament_switch()
        callback = MagicMock()
        fila, _ = add_filament_switch("test_switch", "PA0", printer, runout_callback=callback)
        assert fila.runout_helper.insert_gcode is None
        assert fila.runout_helper.runout_gcode == 1
        assert fila.runout_helper._runout_event_handler is callback

    def test_no_runout_callback_leaves_runout_event_handler_untouched(self):
        """Proves the runout_callback branch is conditional: without one,
        insert_gcode must stay whatever the underlying sensor object already
        had, not be reset to None the way the callback branch would."""
        printer = _make_printer_for_filament_switch()
        fila, _ = add_filament_switch("test_switch", "PA0", printer)
        assert fila.runout_helper.insert_gcode is not None

    def test_strips_pulldown_prefix_for_allow_multi_use_pin(self):
        printer = _make_printer_for_filament_switch()
        add_filament_switch("test_switch", "~PA0", printer)
        ppins = printer._objects["pins"]
        ppins.allow_multi_use_pin.assert_called_once_with("PA0")

    def test_strips_combined_pulldown_and_invert_prefixes(self):
        printer = _make_printer_for_filament_switch()
        add_filament_switch("test_switch", "!~PA0", printer)
        ppins = printer._objects["pins"]
        ppins.allow_multi_use_pin.assert_called_once_with("PA0")

    def test_pulldown_prefix_kept_in_sensor_switch_pin_config(self):
        """Only the multi-use registration is stripped; the sensor itself must
        still get `~` so Klipper enables the pulldown."""
        printer = _make_printer_for_filament_switch()
        load_object = MagicMock(wraps=printer.load_object)
        printer.load_object = load_object
        add_filament_switch("test_switch", "~PA0", printer)
        cfg_wrap, name = load_object.call_args.args
        assert name == "filament_switch_sensor test_switch"
        assert cfg_wrap.fileconfig.get(name, "switch_pin") == "~PA0"


# ── DebounceButton ────────────────────────────────────────────────────────────
class TestDebounceButton:
    """DebounceButton wraps a filament sensor's note_filament_present method."""

    def _make_filament_sensor(self, sig_params):
        """
        Build a minimal filament-sensor mock with the given parameter names
        on its runout_helper.note_filament_present signature.
        """
        import inspect

        # Construct a function with the desired signature dynamically
        arg_list = ", ".join(sig_params)
        exec_globals: dict = {}
        exec(f"def note_filament_present({arg_list}): pass", exec_globals)
        func = exec_globals["note_filament_present"]

        helper = MagicMock()
        helper.note_filament_present = func
        sensor = MagicMock()
        sensor.runout_helper = helper
        return sensor

    def _make_config(self, debounce_delay=0.0):
        from tests.conftest import MockConfig, MockPrinter, MockReactor
        reactor = MockReactor()
        printer = MockPrinter()
        printer._reactor = reactor
        cfg = MockConfig(printer=printer, values={"debounce_delay": debounce_delay})
        return cfg

    def test_init_sets_debounce_delay(self):
        cfg = self._make_config(debounce_delay=0.05)
        sensor = self._make_filament_sensor(["self", "eventtime", "state"])
        btn = DebounceButton(cfg, sensor)
        assert btn.debounce_delay == 0.05

    def test_initial_states_are_none(self):
        cfg = self._make_config()
        sensor = self._make_filament_sensor(["self", "eventtime", "state"])
        btn = DebounceButton(cfg, sensor)
        assert btn.logical_state is None
        assert btn.physical_state is None
        assert btn.latest_eventtime == 0.0

    def test_button_handler_records_state(self):
        cfg = self._make_config()
        sensor = self._make_filament_sensor(["self", "eventtime", "state"])
        btn = DebounceButton(cfg, sensor)
        btn._button_handler(100.0, True)
        assert btn.physical_state is True
        assert btn.latest_eventtime == 100.0

    def test_same_state_does_not_re_register_callback(self):
        cfg = self._make_config()
        sensor = self._make_filament_sensor(["self", "eventtime", "state"])
        btn = DebounceButton(cfg, sensor)
        btn.logical_state = True
        reactor = cfg.get_printer().get_reactor()
        reactor.register_callback = MagicMock()
        btn._button_handler(100.0, True)  # same as logical_state → no callback
        reactor.register_callback.assert_not_called()

    def test_state_change_registers_callback(self):
        cfg = self._make_config()
        sensor = self._make_filament_sensor(["self", "eventtime", "state"])
        btn = DebounceButton(cfg, sensor)
        btn.logical_state = False
        reactor = cfg.get_printer().get_reactor()
        reactor.register_callback = MagicMock()
        btn._button_handler(100.0, True)  # transition False→True
        reactor.register_callback.assert_called_once()

    def test_debounce_event_ignored_if_no_transition(self):
        cfg = self._make_config()
        sensor = self._make_filament_sensor(["self", "eventtime", "state"])
        btn = DebounceButton(cfg, sensor)
        btn.logical_state = True
        btn.physical_state = True
        btn.button_action = MagicMock()
        btn._debounce_event(100.0)
        btn.button_action.assert_not_called()

    def test_debounce_event_updates_logical_state(self):
        cfg = self._make_config(debounce_delay=0.0)
        sensor = self._make_filament_sensor(["self", "eventtime", "state"])
        btn = DebounceButton(cfg, sensor)
        btn.logical_state = False
        btn.physical_state = True
        btn.latest_eventtime = 100.0
        btn.button_action = MagicMock()
        btn._debounce_event(100.0)
        assert btn.logical_state is True

    def test_init_kalico_signature_uses_button_handler(self):
        """Exact Kalico-match signature (4 params) assigns _button_handler."""
        cfg = self._make_config()
        # Exact Kalico params (no 'self' since inspect works on function signature)
        sensor = self._make_filament_sensor(
            ["eventtime", "is_filament_present", "force", "immediate"]
        )
        btn = DebounceButton(cfg, sensor)
        assert sensor.runout_helper.note_filament_present == btn._button_handler

    def test_init_two_param_signature_uses_button_handler_else(self):
        """Exactly 2 params that don't match the snapmaker names → falls
        through every if/elif to the final else, which assigns _button_handler."""
        cfg = self._make_config()
        # Only 2 parameters: eventtime, state (not > 2, not == 1, and not a
        # snapmaker-shaped 2-param match either)
        sensor = self._make_filament_sensor(["eventtime", "state"])
        btn = DebounceButton(cfg, sensor)
        assert sensor.runout_helper.note_filament_present == btn._button_handler

    def test_init_three_param_signature_uses_button_handler(self):
        """Independent coverage of the `len(sig.parameters) > 2` operand of
        the `> 2 or == 1` elif: a 3-param signature that isn't an exact
        match for either named signature must still route to button_handler."""
        cfg = self._make_config()
        sensor = self._make_filament_sensor(["self", "eventtime", "state"])
        btn = DebounceButton(cfg, sensor)
        assert sensor.runout_helper.note_filament_present == btn.button_handler

    def test_init_one_param_signature_uses_button_handler(self):
        """Independent coverage of the `len(sig.parameters) == 1` operand of
        the `> 2 or == 1` elif: a single-param signature must route to
        button_handler even though `1 > 2` is False."""
        cfg = self._make_config()
        sensor = self._make_filament_sensor(["state"])
        btn = DebounceButton(cfg, sensor)
        assert sensor.runout_helper.note_filament_present == btn.button_handler

    def test_init_snapmaker_signature_uses_button_handler(self):
        """An exact match on the snapmaker signature (is_filament_present,
        force) must assign button_handler, not _button_handler."""
        cfg = self._make_config()
        sensor = self._make_filament_sensor(["is_filament_present", "force"])
        btn = DebounceButton(cfg, sensor)
        assert sensor.runout_helper.note_filament_present == btn.button_handler

    def test_button_handler_delegates_to_internal_handler(self):
        """button_handler calls _button_handler with reactor time."""
        cfg = self._make_config()
        sensor = self._make_filament_sensor(["self", "eventtime", "state"])
        btn = DebounceButton(cfg, sensor)
        btn._button_handler = MagicMock()
        btn.button_handler(True)
        btn._button_handler.assert_called_once()

    def test_button_handler_accepts_force_and_immediate_kwargs(self):
        """Older Kalico's reset() (is_filament_present, force) and
        check_on_print_start (is_filament_present, force, immediate) calls
        route here (3-param signature) and must not raise."""
        cfg = self._make_config()
        sensor = self._make_filament_sensor(["self", "eventtime", "state"])
        btn = DebounceButton(cfg, sensor)
        btn._button_handler = MagicMock()

        btn.button_handler(True, force=True)
        btn.button_handler(True, True, True)

        assert btn._button_handler.call_count == 2

    def test_button_handler_force_and_immediate_do_not_affect_dispatch(self):
        cfg = self._make_config()
        sensor = self._make_filament_sensor(["self", "eventtime", "state"])
        btn = DebounceButton(cfg, sensor)
        btn._button_handler = MagicMock()

        btn.button_handler(True, force=True, immediate=True)

        btn._button_handler.assert_called_once_with(btn.reactor.monotonic(), True)

    def test_internal_button_handler_accepts_force_and_immediate(self):
        """Current Kalico's reset() (eventtime, is_filament_present, force)
        and check_on_print_start (eventtime, is_filament_present, force,
        immediate) calls route to the exact-signature-matched
        _button_handler and must not raise."""
        cfg = self._make_config()
        sensor = self._make_filament_sensor(
            ["eventtime", "is_filament_present", "force", "immediate"])
        btn = DebounceButton(cfg, sensor)

        sensor.runout_helper.note_filament_present(100.0, True, True, True)

        assert btn.physical_state is True
        assert btn.latest_eventtime == 100.0

    def test_debounce_event_ignores_stale_event(self):
        """Stale event (more recent event exists) → returns early."""
        cfg = self._make_config(debounce_delay=1.0)
        sensor = self._make_filament_sensor(["self", "eventtime", "state"])
        btn = DebounceButton(cfg, sensor)
        btn.logical_state = False
        btn.physical_state = True
        btn.latest_eventtime = 100.0
        btn.button_action = MagicMock()
        # eventtime=100.5 → 100.5 - 1.0 = 99.5 < 100.0 → stale → returns early
        btn._debounce_event(100.5)
        btn.button_action.assert_not_called()

    def test_debounce_event_falls_back_to_positional_args(self):
        """button_action that doesn't accept kwargs → except branch."""
        cfg = self._make_config(debounce_delay=0.0)
        sensor = self._make_filament_sensor(["self", "eventtime", "state"])
        btn = DebounceButton(cfg, sensor)
        btn.logical_state = False
        btn.physical_state = True
        btn.latest_eventtime = 100.0
        pause_resume = btn.printer.lookup_object("pause_resume")

        # A callback that only accepts positional args → raises Exception on kwargs call
        calls = []

        def positional_only(eventtime, state):
            calls.append((eventtime, state))

        btn.button_action = positional_only
        btn._debounce_event(101.0)
        assert len(calls) == 1
        assert calls[0] == (101.0, True)
        pause_resume.cmd_PAUSE.assert_not_called()

    def test_debounce_event_falls_back_to_positional_args_raise_exception(self):
        """button_action that doesn't accept kwargs → except branch."""
        cfg = self._make_config(debounce_delay=0.0)
        sensor = self._make_filament_sensor(["self", "eventtime", "state"])
        btn = DebounceButton(cfg, sensor)
        btn.logical_state = False
        btn.physical_state = True
        btn.latest_eventtime = 100.0
        pause_resume = btn.printer.lookup_object("pause_resume")

        # A callback that only accepts positional args → raises Exception on kwargs call
        calls = []

        def positional_only(eventtime, state):
            calls.append((eventtime, state))
            raise Exception("Raise Exception 1")

        btn.button_action = positional_only
        btn._debounce_event(101.0)
        assert len(calls) == 1
        assert calls[0] == (101.0, True)
        pause_resume.cmd_PAUSE.assert_called_once()

    def test_debounce_event_type_error_from_kwarg_callback_is_not_retried(self):
        """A button_action that accepts is_filament_present but raises a
        TypeError from inside its own body must not be mistaken for a
        signature mismatch and retried positionally -- that would invoke
        it twice."""
        cfg = self._make_config(debounce_delay=0.0)
        sensor = self._make_filament_sensor(["self", "eventtime", "state"])
        btn = DebounceButton(cfg, sensor)
        btn.logical_state = False
        btn.physical_state = True
        btn.latest_eventtime = 100.0
        pause_resume = btn.printer.lookup_object("pause_resume")

        calls = []
        def raises_type_error(is_filament_present):
            calls.append(is_filament_present)
            raise TypeError("boom")

        btn.button_action = raises_type_error
        btn._debounce_event(101.0)
        assert calls == [True]
        pause_resume.cmd_PAUSE.assert_called_once()

    def test_debounce_event_kalico_style_action_with_eventtime_is_called_positionally(self):
        """Current Kalico's and mainline's note_filament_present(eventtime,
        is_filament_present=None, ...) has an is_filament_present parameter,
        but eventtime is still required with no default, so calling with
        only is_filament_present=... raises a TypeError. Signature.bind()
        (not a real call) must catch that and fall back to the positional
        call instead of raising it for real."""
        cfg = self._make_config(debounce_delay=0.0)
        sensor = self._make_filament_sensor(["self", "eventtime", "state"])
        btn = DebounceButton(cfg, sensor)
        btn.logical_state = False
        btn.physical_state = True
        btn.latest_eventtime = 100.0
        pause_resume = btn.printer.lookup_object("pause_resume")

        calls = []
        def kalico_style(eventtime, is_filament_present=None, force=False, immediate=False):
            calls.append((eventtime, is_filament_present, force, immediate))

        btn.button_action = kalico_style
        btn._debounce_event(101.0)
        assert calls == [(101.0, True, False, False)]
        pause_resume.cmd_PAUSE.assert_not_called()

    def test_debounce_event_old_kalico_style_action_is_called_by_kwarg(self):
        """Old Kalico's note_filament_present(is_filament_present=None,
        force=False, immediate=False) has no eventtime at all, so
        Signature.bind(is_filament_present=...) succeeds and the
        kwarg-only call is used."""
        cfg = self._make_config(debounce_delay=0.0)
        sensor = self._make_filament_sensor(["self", "eventtime", "state"])
        btn = DebounceButton(cfg, sensor)
        btn.logical_state = False
        btn.physical_state = True
        btn.latest_eventtime = 100.0
        pause_resume = btn.printer.lookup_object("pause_resume")

        calls = []
        def old_kalico_style(is_filament_present=None, force=False, immediate=False):
            calls.append((is_filament_present, force, immediate))

        btn.button_action = old_kalico_style
        btn._debounce_event(101.0)
        assert calls == [(True, False, False)]
        pause_resume.cmd_PAUSE.assert_not_called()
