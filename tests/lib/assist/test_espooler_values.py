"""
Unit tests for lib/src/afc_lib/assist/espooler_values.py

All test objects are built through their real __init__ (mocking only the
Klipper-level dependencies -- config/printer via MockConfig/MockPrinter),
rather than bypassing construction with __new__.

Covers:
  - Espooler_values: init, calculate_cruise_time, handle_connect
    (lane_obj/unit_obj fallback logic), every property getter/setter
"""

from __future__ import annotations

import math

from unittest.mock import MagicMock
import pytest

from afc_lib.assist.espooler_values import Espooler_values


# ── Helpers ───────────────────────────────────────────────────────────────────
#
# All helpers below build test objects through their real __init__ (mocking
# only the Klipper-level dependencies -- config/printer).

ESPOOLER_VALUES_CONFIG = {
    "max_motor_rpm": 6000.0,
    "espool_rot_dist": 5.0,
    "spool_ratio": 2.0,
    "full_weight": 1000.0,
    "spool_outer_diameter": 200.0,
    "spool_inner_diameter": 100.0,
    "delta_movement": 10.0,
    "spoolrate": 1.0,
    "kick_start_time": 0.5,
}


def _expected_cruise_time(weight, cfg=ESPOOLER_VALUES_CONFIG):
    """Independently computes the same formula as Espooler_values.calculate_cruise_time,
    so tests aren't just trusting the code under test to grade itself."""
    rps = cfg["max_motor_rpm"] / 60
    outer_circ = cfg["spool_outer_diameter"] * math.pi
    delta_circ = (cfg["spool_outer_diameter"] - cfg["spool_inner_diameter"]) * math.pi
    spool_rot_s = (cfg["espool_rot_dist"] * (rps / cfg["spool_ratio"])) / outer_circ
    w_r = ((weight / cfg["full_weight"]) + 1) * delta_circ
    return cfg["delta_movement"] / w_r / spool_rot_s


def _make_espooler_values(printer=None, **config_overrides):
    """Build a real Espooler_values via its actual __init__."""
    from tests.conftest import MockConfig, MockPrinter

    printer = printer or MockPrinter()
    values = dict(ESPOOLER_VALUES_CONFIG)
    values.update(config_overrides)
    config = MockConfig(printer=printer, values=values)
    return Espooler_values(config)


# ── Espooler_values.__init__ ────────────────────────────────────────────────

class TestEspoolerValuesInit:
    def test_reads_config_values(self):
        values = _make_espooler_values()
        assert values.max_motor_rpm == ESPOOLER_VALUES_CONFIG["max_motor_rpm"]
        assert values.espool_rot_dist == ESPOOLER_VALUES_CONFIG["espool_rot_dist"]
        assert values.spool_ratio == ESPOOLER_VALUES_CONFIG["spool_ratio"]
        assert values.full_weight == ESPOOLER_VALUES_CONFIG["full_weight"]
        assert values.spool_outer_diameter == ESPOOLER_VALUES_CONFIG["spool_outer_diameter"]
        assert values.spool_inner_diameter == ESPOOLER_VALUES_CONFIG["spool_inner_diameter"]

    def test_unset_values_default_to_none(self):
        values = _make_espooler_values(max_motor_rpm=None, espool_rot_dist=None,
                                       spool_ratio=None, full_weight=None,
                                       spool_outer_diameter=100.0, spool_inner_diameter=1.0)
        assert values._max_motor_rpm is None
        assert values._espool_rot_dist is None
        assert values._spool_ratio is None
        assert values._full_weight is None


# ── Espooler_values.calculate_cruise_time ──────────────────────────────────

class TestCalculateCruiseTime:
    def test_matches_independently_computed_formula(self):
        values = _make_espooler_values()
        result = values.calculate_cruise_time(250.0)
        assert result == pytest.approx(_expected_cruise_time(250.0))

    def test_sets_cruise_time_attribute(self):
        values = _make_espooler_values()
        result = values.calculate_cruise_time(250.0)
        assert values.cruise_time == result


# ── Espooler_values.handle_connect ─────────────────────────────────────────

class TestEspoolerValuesHandleConnect:
    def _make_lane_obj(self, **overrides):
        lane = MagicMock()
        lane.printer = "sentinel_printer"
        lane.outer_diameter = 111.0
        lane.inner_diameter = 22.0
        lane.max_motor_rpm = 3000.0
        lane.unit_obj.kick_start_time = 0.9
        lane.unit_obj.espool_rot_dist = 9.0
        lane.unit_obj.delta_movement = 8.0
        lane.unit_obj.scaling = 2.0
        lane.unit_obj.spool_ratio = 4.0
        lane.unit_obj.full_weight = 1500.0
        for key, value in overrides.items():
            setattr(lane, key, value)
        return lane

    def test_all_unset_fields_fall_back_to_lane_or_unit_obj(self):
        # None of the espooler_values config keys are set, so every field
        # should be pulled from lane_obj/lane_obj.unit_obj.
        values = _make_espooler_values(
            max_motor_rpm=None, espool_rot_dist=None, spool_ratio=None,
            full_weight=None, spool_outer_diameter=None, spool_inner_diameter=None,
            delta_movement=None, spoolrate=None, kick_start_time=None,
        )
        lane = self._make_lane_obj()

        values.handle_connect(lane)

        assert values._kick_start_time == 0.9
        assert values._spool_outer_diameter == 111.0
        assert values._spool_inner_diameter == 22.0
        assert values._max_motor_rpm == 3000.0
        assert values._espool_rot_dist == 9.0
        assert values._delta_movement == 8.0
        assert values._scaling == 2.0
        assert values._spool_ratio == 4.0
        assert values._full_weight == 1500.0
        assert values.printer == "sentinel_printer"

    def test_already_set_fields_are_not_overridden(self):
        values = _make_espooler_values()  # every field already set via config
        lane = self._make_lane_obj()

        values.handle_connect(lane)

        assert values._max_motor_rpm == ESPOOLER_VALUES_CONFIG["max_motor_rpm"]
        assert values._espool_rot_dist == ESPOOLER_VALUES_CONFIG["espool_rot_dist"]
        assert values._spool_ratio == ESPOOLER_VALUES_CONFIG["spool_ratio"]
        assert values._full_weight == ESPOOLER_VALUES_CONFIG["full_weight"]
        assert values._spool_outer_diameter == ESPOOLER_VALUES_CONFIG["spool_outer_diameter"]
        assert values._spool_inner_diameter == ESPOOLER_VALUES_CONFIG["spool_inner_diameter"]
        assert values._delta_movement == ESPOOLER_VALUES_CONFIG["delta_movement"]
        assert values._scaling == ESPOOLER_VALUES_CONFIG["spoolrate"]
        assert values._kick_start_time == ESPOOLER_VALUES_CONFIG["kick_start_time"]
        # lane's values should never have been touched
        assert values._max_motor_rpm != lane.max_motor_rpm

    def test_recomputes_cruise_time_using_full_weight(self):
        values = _make_espooler_values()
        lane = self._make_lane_obj()

        values.handle_connect(lane)

        assert values.cruise_time == pytest.approx(
            _expected_cruise_time(ESPOOLER_VALUES_CONFIG["full_weight"]))


# ── Espooler_values: property getters/setters ──────────────────────────────

class TestEspoolerValuesProperties:
    def test_cruise_time_getter_setter(self):
        values = _make_espooler_values()
        values.cruise_time = 1.5
        assert values.cruise_time == 1.5

    def test_kick_start_time_scaled_by_scaling(self):
        values = _make_espooler_values(kick_start_time=2.0, spoolrate=3.0)
        assert values.kick_start_time == 6.0

    def test_kick_start_time_setter_updates_raw_value(self):
        values = _make_espooler_values(spoolrate=1.0)
        values.kick_start_time = 4.0
        assert values._kick_start_time == 4.0
        assert values.kick_start_time == 4.0  # scaling is 1.0 here

    def test_delta_movement_scaled_by_scaling(self):
        values = _make_espooler_values(delta_movement=5.0, spoolrate=2.0)
        assert values.delta_movement == 10.0

    def test_delta_movement_setter_updates_raw_value(self):
        values = _make_espooler_values(spoolrate=1.0)
        values.delta_movement = 7.0
        assert values._delta_movement == 7.0

    def test_outer_circ_is_diameter_times_pi(self):
        values = _make_espooler_values(spool_outer_diameter=100.0)
        assert values.outer_circ == pytest.approx(100.0 * math.pi)

    def test_delta_circ_is_diameter_difference_times_pi(self):
        values = _make_espooler_values(spool_outer_diameter=100.0, spool_inner_diameter=40.0)
        assert values.delta_circ == pytest.approx(60.0 * math.pi)

    def test_scaling_getter_setter(self):
        values = _make_espooler_values()
        values.scaling = 9.0
        assert values.scaling == 9.0

    def test_full_weight_getter_setter(self):
        values = _make_espooler_values()
        values.full_weight = 2500.0
        assert values.full_weight == 2500.0

    def test_spool_ratio_getter_setter(self):
        values = _make_espooler_values()
        values.spool_ratio = 3.5
        assert values.spool_ratio == 3.5

    def test_max_motor_rpm_getter_setter(self):
        values = _make_espooler_values()
        values.max_motor_rpm = 8000.0
        assert values.max_motor_rpm == 8000.0

    def test_espool_rot_dist_getter_setter(self):
        values = _make_espooler_values()
        values.espool_rot_dist = 12.0
        assert values.espool_rot_dist == 12.0

    def test_spool_outer_diameter_getter_setter(self):
        values = _make_espooler_values()
        values.spool_outer_diameter = 150.0
        assert values.spool_outer_diameter == 150.0

    def test_spool_inner_diameter_getter_setter(self):
        values = _make_espooler_values()
        values.spool_inner_diameter = 50.0
        assert values.spool_inner_diameter == 50.0

