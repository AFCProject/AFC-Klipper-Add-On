"""
Unit tests for afc_lib's afc_lib/utils/position.py

Covers:
  - limit_to_axis_range()
  - mounted_tool_offsets()
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from afc_lib.utils.position import (AXIS_LIMIT_MARGIN, limit_to_axis_range,
                                    mounted_tool_offsets)

STATUS = {"axis_minimum": [-5.0, -4.0, -2.0, 0.0], "axis_maximum": [350.0, 355.0, 310.0, 0.0]}


class TestLimitToAxisRange:
    def test_margin_is_the_precision_of_a_formatted_move(self):
        assert AXIS_LIMIT_MARGIN == 0.001

    def test_position_in_range_is_unchanged(self):
        assert limit_to_axis_range(123.456789, 0.3, 0, STATUS) == 123.456789

    @pytest.mark.parametrize("axis,expected", [(0, 349.999), (1, 354.999), (2, 309.999)])
    def test_above_the_maximum_of_each_axis(self, axis, expected):
        assert limit_to_axis_range(400.0, 0.0, axis, STATUS) == pytest.approx(expected)

    @pytest.mark.parametrize("axis,expected", [(0, -4.999), (1, -3.999)])
    def test_below_the_minimum_of_x_and_y(self, axis, expected):
        assert limit_to_axis_range(-50.0, 0.0, axis, STATUS) == pytest.approx(expected)

    def test_offset_lowers_the_highest_position(self):
        assert limit_to_axis_range(355.0, 0.5, 1, STATUS) == pytest.approx(354.499)

    def test_negative_offset_raises_the_lowest_position(self):
        assert limit_to_axis_range(-4.0, -0.5, 1, STATUS) == pytest.approx(-3.499)

    def test_offset_can_bring_a_position_into_range(self):
        assert limit_to_axis_range(355.4, -0.53, 1, STATUS) == 355.4

    @pytest.mark.parametrize("offset", [0.08375, -0.08375, 0.0004999, -0.53])
    def test_a_limited_position_stays_in_range_when_formatted(self, offset):
        limited = limit_to_axis_range(400.0, offset, 1, STATUS)
        assert float(f"{limited:.3f}") + offset <= 355.0

    def test_z_below_the_minimum_is_unchanged(self):
        assert limit_to_axis_range(-50.0, 0.0, 2, STATUS) == -50.0

    def test_reached_position_past_the_maximum_is_unchanged(self):
        assert limit_to_axis_range(380.0, 0.5, 0, STATUS, 380.5) == 380.0

    def test_reached_position_past_the_minimum_is_unchanged(self):
        assert limit_to_axis_range(-30.0, 0.5, 0, STATUS, -29.5) == -30.0

    def test_position_above_the_reached_one_is_limited(self):
        assert limit_to_axis_range(381.0, 0.5, 0, STATUS, 380.5) == pytest.approx(379.999)

    def test_position_below_the_reached_one_is_limited(self):
        assert limit_to_axis_range(-31.0, 0.5, 0, STATUS, -29.5) == pytest.approx(-29.999)

    def test_reached_position_does_not_narrow_the_range(self):
        assert limit_to_axis_range(300.0, 0.0, 0, STATUS, 10.0) == 300.0


def _tool(x, y, z):
    return SimpleNamespace(gcode_x_offset=x, gcode_y_offset=y, gcode_z_offset=z)


class TestMountedToolOffsets:
    def test_no_transform(self):
        assert mounted_tool_offsets(None) == [0.0, 0.0, 0.0]

    def test_transform_without_a_tool_attribute(self):
        assert mounted_tool_offsets(SimpleNamespace()) == [0.0, 0.0, 0.0]

    def test_no_mounted_tool(self):
        transform = SimpleNamespace(tool=None, next_transform=None)
        assert mounted_tool_offsets(transform) == [0.0, 0.0, 0.0]

    def test_tool_transform_below_another_transform(self):
        tool_transform = SimpleNamespace(tool=_tool(0.5, -0.25, 0.125),
                                         next_transform=SimpleNamespace())
        skew = SimpleNamespace(next_transform=tool_transform)
        assert mounted_tool_offsets(skew) == [0.5, -0.25, 0.125]
