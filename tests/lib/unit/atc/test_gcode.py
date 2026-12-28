"""
Tests for the built-in pickup and dropoff gcode of an ATC unit in afc_lib/unit/atc/gcode.py.

The text is rendered through a real jinja2.Environment with Klipper's macro delimiters, the
same way the toolchanger renders a tool template.
"""

from __future__ import annotations

from typing import Any, Dict, List

import jinja2
import pytest

from afc_lib.unit.atc.gcode import ATC_DEFAULT_TEMPLATES, ATC_DROPOFF_GCODE, ATC_PICKUP_GCODE

DROPOFF_PATH = [{'z': 4, 'y': 5}, {'z': 0, 'y': 0}, {'z': -10, 'y': 0}]
PICKUP_PATH = [{'z': -10, 'y': 2}, {'z': -10, 'y': 0},
               {'z': 2, 'y': 0, 'f': 0.5, 'verify': 1}, {'z': 6, 'y': 8}]


def _tool(**overrides: Any) -> Dict[str, Any]:
    tool: Dict[str, Any] = {
        "name": "T1", "extruder": "extruder1",
        "params_park_x": 100, "params_park_y": -10, "params_park_z": 300,
        "params_safe_y": 120, "params_close_y": 25,
        "params_fast_speed": 30000, "params_path_speed": 1800,
        "params_dropoff_path": DROPOFF_PATH, "params_pickup_path": PICKUP_PATH,
    }
    tool.update(overrides)
    return {key: value for key, value in tool.items() if value is not None}


def _raise(message: str) -> None:
    raise RuntimeError(message)


def _render(text: str, tool: Dict[str, Any], pickup_tool: Any = "extruder1",
            cur_z: float = 20.0, max_z: float = 330.0) -> List[str]:
    env = jinja2.Environment("{%", "%}", "{", "}")
    context = {
        "tool": tool,
        "pickup_tool": pickup_tool,
        "printer": {"toolhead": {"position": [0.0, 0.0, cur_z], "axis_maximum": {"z": max_z}}},
        "action_raise_error": _raise,
    }
    output = env.from_string(text).render(context)
    return [line.strip() for line in output.splitlines() if line.strip()]


class TestAtcDropoffGcode:
    def test_plain_moves_then_path_then_verify_empty(self):
        assert _render(ATC_DROPOFF_GCODE, _tool()) == [
            'AFC_LOG MSG="Dropoff T1: start"',
            "G90",
            "G0 Z21.0 F30000.0",
            "G0 Y120.0 F30000.0",
            "G0 X100.0 F30000.0",
            "G0 Z304.0 F30000.0",
            "G0 Y-5.0 F30000.0",
            "G0 Y-5.0 Z304.0 F1800.0",
            "G0 Y-10.0 Z300.0 F1800.0",
            "G0 Y-10.0 Z290.0 F1800.0",
            "AFC_VERIFY_TOOL_DETECTED EXTRUDER=none",
            'AFC_LOG MSG="Dropoff T1: done"',
        ]

    def test_verify_flag_checks_for_no_tool_right_after_that_move(self):
        path = [{'y': 8}, {'y': 0}, {'x': 3, 'y': 15, 'verify': 1}, {'x': 3, 'y': 45}]
        lines = _render(ATC_DROPOFF_GCODE, _tool(params_dropoff_path=path))
        assert lines[9:13] == [
            "G0 X103.0 Y5.0 F1800.0",
            "AFC_VERIFY_TOOL_DETECTED EXTRUDER=none",
            "G0 X103.0 Y35.0 F1800.0",
            "AFC_VERIFY_TOOL_DETECTED EXTRUDER=none",
        ]

    def test_only_the_final_check_without_a_verify_flag(self):
        lines = _render(ATC_DROPOFF_GCODE, _tool())
        checks = [line for line in lines if line.startswith("AFC_VERIFY_TOOL_DETECTED")]
        assert checks == ["AFC_VERIFY_TOOL_DETECTED EXTRUDER=none"]

    def test_first_point_x_offsets_the_fast_x_approach(self):
        path = [{'x': 4, 'y': 8}, {'y': 0}]
        lines = _render(ATC_DROPOFF_GCODE, _tool(params_dropoff_path=path))
        assert "G0 X104.0 F30000.0" in lines
        assert "G0 X100.0 F30000.0" not in lines

    def test_first_point_without_x_approaches_at_park_x(self):
        path = [{'y': 8}, {'y': 0}]
        lines = _render(ATC_DROPOFF_GCODE, _tool(params_dropoff_path=path))
        assert "G0 X100.0 F30000.0" in lines

    def test_returns_to_safe_y_when_no_tool_follows(self):
        lines = _render(ATC_DROPOFF_GCODE, _tool(), pickup_tool=None)
        assert lines[-2:] == ['AFC_LOG MSG="Dropoff T1: done"', "G0 Y120.0 F30000.0"]

    def test_does_not_return_to_safe_y_when_a_tool_follows(self):
        lines = _render(ATC_DROPOFF_GCODE, _tool(), pickup_tool="extruder1")
        assert lines[-1] == 'AFC_LOG MSG="Dropoff T1: done"'

    def test_round_distance_rounds_the_approach_and_ends_with_d0(self):
        lines = _render(ATC_DROPOFF_GCODE, _tool(params_round_distance=5))
        assert lines[3:7] == [
            "ROUNDED_G0 Y=120.0 F=30000.0 D=5.0",
            "ROUNDED_G0 X=100.0 F=30000.0 D=5.0",
            "ROUNDED_G0 Z=304.0 F=30000.0 D=5.0",
            "ROUNDED_G0 Y=-5.0 F=30000.0 D=0",
        ]
        assert lines[7] == "G0 Y-5.0 Z304.0 F1800.0"

    def test_zero_round_distance_uses_plain_moves(self):
        lines = _render(ATC_DROPOFF_GCODE, _tool(params_round_distance=0))
        assert not any(line.startswith("ROUNDED_G0") for line in lines)

    def test_z_lift_is_capped_at_the_axis_maximum(self):
        lines = _render(ATC_DROPOFF_GCODE, _tool(), cur_z=329.5)
        assert lines[2] == "G0 Z330.0 F30000.0"

    def test_path_speed_factor_scales_the_path_speed(self):
        path = [{'z': 4, 'y': 5, 'f': 0.5}, {'x': 3}]
        lines = _render(ATC_DROPOFF_GCODE, _tool(params_dropoff_path=path))
        assert "G0 Y-5.0 Z304.0 F900.0" in lines
        assert "G0 X103.0 F1800.0" in lines

    def test_first_path_point_without_axes_keeps_the_park_position(self):
        lines = _render(ATC_DROPOFF_GCODE, _tool(params_dropoff_path=[{'x': 1}]))
        assert lines[5:7] == ["G0 Z300.0 F30000.0", "G0 Y-10.0 F30000.0"]

    @pytest.mark.parametrize("option", [
        "params_park_x", "params_park_y", "params_park_z", "params_safe_y",
        "params_fast_speed", "params_path_speed", "params_dropoff_path"])
    def test_missing_param_raises_naming_it(self, option):
        with pytest.raises(RuntimeError) as exc_info:
            _render(ATC_DROPOFF_GCODE, _tool(**{option: None}))
        assert str(exc_info.value) == f"Dropoff of T1: {option} is not set"

    def test_close_y_is_not_needed(self):
        lines = _render(ATC_DROPOFF_GCODE, _tool(params_close_y=None))
        assert lines[0] == 'AFC_LOG MSG="Dropoff T1: start"'

    @pytest.mark.parametrize("flag", [0, False])
    def test_a_false_verify_flag_only_leaves_the_final_check(self, flag):
        path = [{'y': 8}, {'y': 0, 'verify': flag}, {'y': 4}]
        lines = _render(ATC_DROPOFF_GCODE, _tool(params_dropoff_path=path))
        assert lines.count("AFC_VERIFY_TOOL_DETECTED EXTRUDER=none") == 1

    @pytest.mark.parametrize("flag", [1, True])
    def test_a_true_verify_flag_adds_a_check_at_that_point(self, flag):
        path = [{'y': 8}, {'y': 0, 'verify': flag}, {'y': 4}]
        lines = _render(ATC_DROPOFF_GCODE, _tool(params_dropoff_path=path))
        assert lines.count("AFC_VERIFY_TOOL_DETECTED EXTRUDER=none") == 2


class TestAtcPickupGcode:
    def test_plain_moves_path_and_verify_at_flagged_point(self):
        assert _render(ATC_PICKUP_GCODE, _tool()) == [
            'AFC_LOG MSG="Pickup T1: start"',
            "G90",
            "G0 Y25.0 F30000.0",
            "G0 X100.0 Z290.0 F30000.0",
            "G0 Y-8.0 F30000.0",
            "G0 Y-8.0 Z290.0 F1800.0",
            "G0 Y-10.0 Z290.0 F1800.0",
            "G0 Y-10.0 Z302.0 F900.0",
            "AFC_VERIFY_TOOL_DETECTED EXTRUDER=extruder1",
            "G0 Y-2.0 Z306.0 F1800.0",
            "G0 Y120.0 F30000.0",
            'AFC_LOG MSG="Pickup T1: done"',
        ]

    def test_close_y_defaults_to_safe_y(self):
        lines = _render(ATC_PICKUP_GCODE, _tool(params_close_y=None))
        assert lines[2] == "G0 Y120.0 F30000.0"

    def test_close_y_is_used_when_set(self):
        lines = _render(ATC_PICKUP_GCODE, _tool(params_close_y=30))
        assert lines[2] == "G0 Y30.0 F30000.0"

    def test_close_y_of_zero_is_used_and_not_replaced_by_safe_y(self):
        lines = _render(ATC_PICKUP_GCODE, _tool(params_close_y=0))
        assert lines[2] == "G0 Y0.0 F30000.0"

    def test_negative_close_y_is_used(self):
        lines = _render(ATC_PICKUP_GCODE, _tool(params_close_y=-5))
        assert lines[2] == "G0 Y-5.0 F30000.0"

    def test_close_y_set_to_none_in_the_tool_defaults_to_safe_y(self):
        tool = _tool()
        tool["params_close_y"] = None
        assert _render(ATC_PICKUP_GCODE, tool)[2] == "G0 Y120.0 F30000.0"

    @pytest.mark.parametrize("flag", [0, False])
    def test_a_false_verify_flag_does_not_check(self, flag):
        path = [{'y': 2}, {'y': 0, 'verify': flag}]
        lines = _render(ATC_PICKUP_GCODE, _tool(params_pickup_path=path))
        assert not any(line.startswith("AFC_VERIFY_TOOL_DETECTED") for line in lines)

    @pytest.mark.parametrize("flag", [1, True])
    def test_a_true_verify_flag_checks(self, flag):
        path = [{'y': 2}, {'y': 0, 'verify': flag}]
        lines = _render(ATC_PICKUP_GCODE, _tool(params_pickup_path=path))
        assert lines.count("AFC_VERIFY_TOOL_DETECTED EXTRUDER=extruder1") == 1

    def test_no_verify_without_a_flagged_point(self):
        path = [{'z': -10, 'y': 2}, {'z': 0, 'y': 0}]
        lines = _render(ATC_PICKUP_GCODE, _tool(params_pickup_path=path))
        assert not any(line.startswith("AFC_VERIFY_TOOL_DETECTED") for line in lines)

    def test_first_point_x_offsets_the_fast_x_approach(self):
        path = [{'x': 6, 'y': 2}, {'x': 6, 'y': 0}, {'x': 0, 'y': 0, 'verify': 1}]
        lines = _render(ATC_PICKUP_GCODE, _tool(params_pickup_path=path))
        assert lines[1:7] == [
            "G90",
            "G0 Y25.0 F30000.0",
            "G0 X106.0 Z300.0 F30000.0",
            "G0 Y-8.0 F30000.0",
            "G0 X106.0 Y-8.0 F1800.0",
            "G0 X106.0 Y-10.0 F1800.0",
        ]

    def test_first_point_without_x_approaches_at_park_x(self):
        path = [{'y': 2}, {'y': 0, 'verify': 1}]
        lines = _render(ATC_PICKUP_GCODE, _tool(params_pickup_path=path))
        assert "G0 X100.0 Z300.0 F30000.0" in lines

    def test_round_distance_rounds_the_approach_and_ends_with_d0(self):
        lines = _render(ATC_PICKUP_GCODE, _tool(params_round_distance=3))
        assert lines[2:5] == [
            "ROUNDED_G0 Y=25.0 F=30000.0 D=3.0",
            "ROUNDED_G0 X=100.0 Z=290.0 F=30000.0 D=3.0",
            "ROUNDED_G0 Y=-8.0 F=30000.0 D=0",
        ]
        assert lines[5] == "G0 Y-8.0 Z290.0 F1800.0"

    def test_zero_round_distance_uses_plain_moves(self):
        lines = _render(ATC_PICKUP_GCODE, _tool(params_round_distance=0))
        assert not any(line.startswith("ROUNDED_G0") for line in lines)

    @pytest.mark.parametrize("option", [
        "params_park_x", "params_park_y", "params_park_z", "params_safe_y",
        "params_fast_speed", "params_path_speed", "params_pickup_path"])
    def test_missing_param_raises_naming_it(self, option):
        with pytest.raises(RuntimeError) as exc_info:
            _render(ATC_PICKUP_GCODE, _tool(**{option: None}))
        assert str(exc_info.value) == f"Pickup of T1: {option} is not set"


class TestAtcDefaultTemplates:
    def test_maps_the_option_names_to_the_built_in_text(self):
        assert ATC_DEFAULT_TEMPLATES == {"pickup_gcode": ATC_PICKUP_GCODE,
                                         "dropoff_gcode": ATC_DROPOFF_GCODE}
