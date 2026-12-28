# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.

# Unit tests for afc_lib's afc_lib/toolchanger/transform.py

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from afc_lib.toolchanger.transform import AFCToolGcodeTransform


def _make_transform(tool=None, position=None):
    transform = AFCToolGcodeTransform()
    transform.next_transform = MagicMock()
    transform.tool = tool
    if position is not None:
        transform.next_transform.get_position.return_value = list(position)
    return transform


def _offset_tool(x, y, z):
    tool = MagicMock()
    tool.gcode_x_offset, tool.gcode_y_offset, tool.gcode_z_offset = x, y, z
    return tool


class TestAFCToolGcodeTransform:
    def test_starts_without_tool_or_next_transform(self):
        transform = AFCToolGcodeTransform()
        assert transform.tool is None
        assert transform.next_transform is None


class TestAFCToolGcodeTransformMove:
    def test_no_tool_passes_move_unchanged(self):
        transform = _make_transform()
        transform.move([1.0, 2.0, 3.0, 4.0], 50.0)
        transform.next_transform.move.assert_called_once_with([1.0, 2.0, 3.0, 4.0], 50.0)

    def test_tool_offsets_added_to_xyz_only(self):
        transform = _make_transform(_offset_tool(0.5, -1.5, 0.25))
        transform.move([10.0, 20.0, 30.0, 7.0], 50.0)
        transform.next_transform.move.assert_called_once_with([10.5, 18.5, 30.25, 7.0], 50.0)

    def test_caller_position_list_is_not_modified(self):
        transform = _make_transform(_offset_tool(1.0, 1.0, 1.0))
        newpos = [10.0, 20.0, 30.0, 7.0]
        transform.move(newpos, 50.0)
        assert newpos == [10.0, 20.0, 30.0, 7.0]


class TestAFCToolGcodeTransformGetPosition:
    def test_no_tool_returns_position_unchanged(self):
        transform = _make_transform(position=(10.5, 18.5, 30.25, 7.0))
        assert transform.get_position() == [10.5, 18.5, 30.25, 7.0]

    def test_tool_offsets_taken_back_out(self):
        transform = _make_transform(_offset_tool(0.5, -1.5, 0.25),
                                    position=(10.5, 18.5, 30.25, 7.0))
        assert transform.get_position() == [10.0, 20.0, 30.0, 7.0]

    def test_same_gcode_position_lands_at_each_tools_own_offset(self):
        """Two tools with different offsets: the same gcode position moves the toolhead to
        a different spot for each, and reading the position back gives the gcode position."""
        gcode_position = [50.0, 60.0, 10.0, 0.0]
        landed = {}
        for name, tool in (("a", _offset_tool(0.0, 0.0, 0.0)),
                           ("b", _offset_tool(1.2, -0.7, 0.3))):
            transform = _make_transform(tool)
            transform.move(list(gcode_position), 100.0)
            landed[name] = transform.next_transform.move.call_args.args[0]
            transform.next_transform.get_position.return_value = landed[name]
            assert transform.get_position() == pytest.approx(gcode_position)
        assert landed["a"] == [50.0, 60.0, 10.0, 0.0]
        assert landed["b"] == pytest.approx([51.2, 59.3, 10.3, 0.0])
