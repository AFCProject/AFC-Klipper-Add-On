# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.

# Unit tests for afc_lib's afc_lib/toolchanger/lanes.py

from __future__ import annotations

from unittest.mock import MagicMock

from afc_lib.toolchanger.lanes import sort_lanes_by_tool
from tests.test_AFC_Toolchanger import _make_tool_lane


class TestSortLanesByTool:
    def _sorted(self, lanes):
        return list(sort_lanes_by_tool(dict(lanes)))

    def test_it_returns_a_new_dict_and_leaves_the_input_alone(self):
        lanes = {"extruder1": _make_tool_lane(1), "extruder": _make_tool_lane(0)}
        result = sort_lanes_by_tool(lanes)
        assert list(lanes) == ["extruder1", "extruder"]
        assert list(result) == ["extruder", "extruder1"]
        assert result["extruder"] is lanes["extruder"]

    def test_tool_zero_comes_first_although_its_name_has_no_digits(self):
        order = self._sorted([("extruder1", _make_tool_lane(1)), ("extruder", _make_tool_lane(0))])
        assert order == ["extruder", "extruder1"]

    def test_tool_ten_comes_after_tool_nine(self):
        lanes = [("extruder10", _make_tool_lane(10)), ("extruder9", _make_tool_lane(9)),
                 ("extruder", _make_tool_lane(0)), ("extruder2", _make_tool_lane(2))]
        assert self._sorted(lanes) == ["extruder", "extruder2", "extruder9", "extruder10"]

    def test_the_order_follows_the_tool_number_not_the_name(self):
        lanes = [("a_tool", _make_tool_lane(2)), ("z_tool", _make_tool_lane(1))]
        assert self._sorted(lanes) == ["z_tool", "a_tool"]

    def test_a_lane_without_an_extruder_goes_after_every_tool(self):
        lane = MagicMock()
        lane.extruder_obj = None
        lanes = [("extruder1", _make_tool_lane(1)), ("spare", lane),
                 ("extruder", _make_tool_lane(0))]
        assert self._sorted(lanes) == ["extruder", "extruder1", "spare"]

    def test_lanes_with_the_same_tool_number_are_ordered_naturally_by_name(self):
        lanes = [("lane10", _make_tool_lane(0)), ("lane2", _make_tool_lane(0)),
                 ("lane1", _make_tool_lane(0))]
        assert self._sorted(lanes) == ["lane1", "lane2", "lane10"]

    def test_no_lanes_is_fine(self):
        assert self._sorted([]) == []
