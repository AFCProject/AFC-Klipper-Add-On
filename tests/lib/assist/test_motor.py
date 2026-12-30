"""
Unit tests for lib/src/afc_lib/assist/motor.py

All test objects are built through their real __init__ (mocking only the
Klipper-level dependencies -- config/printer/reactor/pins via MockConfig/
MockPrinter), rather than bypassing construction with __new__.

Covers:
  - AFCassistMotor: init (digital/PWM, deprecated static_value/
    maximum_mcu_duration branches), _set_pin, _resend_current_val, get_status
"""

from __future__ import annotations

from unittest.mock import MagicMock
import pytest

from afc_lib.assist.motor import AFCassistMotor, PIN_MIN_TIME, RESEND_HOST_TIME


# ── Helpers ───────────────────────────────────────────────────────────────────
#
# All helpers below build test objects through their real __init__ (mocking
# only the Klipper-level dependencies -- config/printer/reactor/pins).

def _make_assist_motor(motor_type="fwd", is_pwm=False, printer=None, **config_overrides):
    """Build a real AFCassistMotor via its actual __init__."""
    from tests.conftest import MockConfig, MockPrinter

    printer = printer or MockPrinter()
    values = {"pwm": is_pwm, "afc_motor_{}".format(motor_type): "some_mcu:PIN"}
    values.update(config_overrides)
    config = MockConfig(printer=printer, values=values)
    return AFCassistMotor(config, motor_type)


# ── Initialization ────────────────────────────────────────────────────────────

class TestAFCassistMotorInit:
    def test_last_value_initially_zero(self):
        motor = _make_assist_motor()
        assert motor.last_value == 0.0

    def test_last_print_time_initially_zero(self):
        motor = _make_assist_motor()
        assert motor.last_print_time == 0.0

    def test_resend_interval_initially_zero(self):
        motor = _make_assist_motor()
        assert motor.resend_interval == 0.0

    def test_is_pwm_stored(self):
        motor = _make_assist_motor(is_pwm=True)
        assert motor.is_pwm is True

    def test_scale_default_one(self):
        motor = _make_assist_motor()
        assert motor.scale == 1.0


# ── _set_pin ──────────────────────────────────────────────────────────────────

class TestSetPin:
    def test_same_value_no_resend_skips_pin(self):
        """When value matches last_value and is_resend=False, pin is not touched."""
        motor = _make_assist_motor(is_pwm=False)
        motor.last_value = 0.5
        motor._set_pin(0.0, 0.5, is_resend=False)
        motor.mcu_pin.set_digital.assert_not_called()
        motor.mcu_pin.set_pwm.assert_not_called()

    def test_same_value_with_resend_calls_digital_pin(self):
        """When is_resend=True, pin is called even if value is the same."""
        motor = _make_assist_motor(is_pwm=False)
        motor.last_value = 1.0
        motor._set_pin(1.0, 1.0, is_resend=True)
        motor.mcu_pin.set_digital.assert_called()

    def test_digital_pin_called_when_not_pwm(self):
        motor = _make_assist_motor(is_pwm=False)
        motor._set_pin(0.0, 1.0)
        motor.mcu_pin.set_digital.assert_called()
        motor.mcu_pin.set_pwm.assert_not_called()

    def test_pwm_pin_called_when_pwm(self):
        motor = _make_assist_motor(is_pwm=True)
        motor._set_pin(0.0, 0.75)
        motor.mcu_pin.set_pwm.assert_called()
        motor.mcu_pin.set_digital.assert_not_called()

    def test_last_value_updated_after_set(self):
        motor = _make_assist_motor()
        motor._set_pin(0.0, 1.0)
        assert motor.last_value == 1.0

    def test_last_print_time_updated_after_set(self):
        motor = _make_assist_motor()
        motor._set_pin(1.5, 1.0)
        # print_time = max(1.5, 0.0 + 0.1) = 1.5
        assert motor.last_print_time == 1.5

    def test_print_time_minimum_enforced(self):
        """print_time is clamped to max(requested, last + PIN_MIN_TIME)."""
        motor = _make_assist_motor(is_pwm=False)
        motor.last_print_time = 5.0
        motor._set_pin(0.0, 1.0)  # 0.0 < 5.0 + 0.1 = 5.1 → clamped
        call_args = motor.mcu_pin.set_digital.call_args
        actual_time = call_args[0][0]
        assert actual_time >= 5.0 + PIN_MIN_TIME


# ── get_status ────────────────────────────────────────────────────────────────

class TestGetStatus:
    def test_returns_dict_with_value_key(self):
        motor = _make_assist_motor()
        motor.last_value = 0.42
        status = motor.get_status(0.0)
        assert "value" in status

    def test_value_reflects_last_value(self):
        motor = _make_assist_motor()
        motor.last_value = 0.75
        status = motor.get_status(0.0)
        assert status["value"] == 0.75


# ── AFCassistMotor: __init__ deprecated-value branches ─────────────────────────

class TestAFCassistMotorInitDeprecatedBranches:
    def test_max_mcu_duration_sets_resend_interval_and_deprecates(self):
        motor = _make_assist_motor(maximum_mcu_duration=1.0)
        assert motor.resend_interval == pytest.approx(1.0 - RESEND_HOST_TIME)

    def test_no_max_mcu_duration_leaves_resend_interval_zero(self):
        motor = _make_assist_motor()
        assert motor.resend_interval == 0.0

    def test_static_value_sets_last_and_shutdown_value(self):
        motor = _make_assist_motor(static_value=0.5)
        assert motor.last_value == 0.5
        assert motor.shutdown_value == 0.5

    def test_no_static_value_uses_value_and_shutdown_value_keys(self):
        motor = _make_assist_motor(value=0.3, shutdown_value=0.2)
        assert motor.last_value == 0.3
        assert motor.shutdown_value == 0.2

    def test_pwm_scale_applied_to_value(self):
        """value/shutdown_value are divided by scale -- verify the scaling,
        not just that some number came back."""
        motor = _make_assist_motor(motor_type="fwd", is_pwm=True, scale=2.0, value=1.0)
        assert motor.last_value == 0.5

    def test_enb_type_forces_digital_even_when_pwm_requested(self):
        """type == 'enb' always goes digital, regardless of the pwm config key."""
        motor = _make_assist_motor(motor_type="enb", is_pwm=True)
        assert motor.is_pwm is False
        assert motor.scale == 1.0


# ── AFCassistMotor._resend_current_val ─────────────────────────────────────────

class TestResendCurrentVal:
    def test_unregisters_timer_when_value_matches_shutdown(self):
        motor = _make_assist_motor(maximum_mcu_duration=1.0)
        motor.last_value = motor.shutdown_value = 0.0
        motor.resend_timer = "sentinel_timer"
        motor.reactor.unregister_timer = MagicMock()

        result = motor._resend_current_val(0.0)

        motor.reactor.unregister_timer.assert_called_once_with("sentinel_timer")
        assert motor.resend_timer is None
        assert result == motor.reactor.NEVER

    def test_reschedules_when_time_diff_positive(self):
        motor = _make_assist_motor(maximum_mcu_duration=1.0)
        motor.last_value = 1.0
        motor.shutdown_value = 0.0
        motor.last_print_time = 100.0
        motor.reactor.monotonic = MagicMock(return_value=50.0)
        motor.mcu_pin.get_mcu.return_value.estimated_print_time = MagicMock(return_value=40.0)
        # time_diff = (last_print_time + resend_interval) - print_time
        #           = (100.0 + resend_interval) - 40.0 > 0 -> reschedule
        original_set_pin = motor._set_pin
        motor._set_pin = MagicMock(wraps=original_set_pin)

        result = motor._resend_current_val(50.0)

        motor._set_pin.assert_not_called()
        expected_time_diff = (100.0 + motor.resend_interval) - 40.0
        assert result == pytest.approx(50.0 + expected_time_diff)

    def test_resends_pin_when_time_diff_not_positive(self):
        motor = _make_assist_motor(maximum_mcu_duration=1.0)
        motor.last_value = 1.0
        motor.shutdown_value = 0.0
        motor.last_print_time = 0.0
        motor.reactor.monotonic = MagicMock(return_value=1000.0)
        motor.mcu_pin.get_mcu.return_value.estimated_print_time = MagicMock(return_value=2000.0)
        # time_diff = (0.0 + resend_interval) - 2000.0 -- very negative
        original_set_pin = motor._set_pin
        motor._set_pin = MagicMock(wraps=original_set_pin)

        result = motor._resend_current_val(1000.0)

        motor._set_pin.assert_called_once_with(2000.0 + PIN_MIN_TIME, 1.0, True)
        assert result == pytest.approx(1000.0 + motor.resend_interval)

