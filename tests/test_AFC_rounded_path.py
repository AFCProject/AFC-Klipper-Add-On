# Unit tests for extras/AFC_rounded_path.py

from __future__ import annotations

import math
from unittest.mock import MagicMock

import pytest

from extras.AFC_rounded_path import (
    ControlPoint, RoundedPath, _bezier_curve, _vadd, _vangle, _vdist, _vecto, _vmul, _vnorm,
    load_config,
)
from tests.conftest import CommandError, MockConfig, MockGCodeCommand, MockPrinter


def _make_gcode_move(absolute=True, position=None):
    gcode_move = MagicMock()
    gcode_move.get_status.return_value = {
        'absolute_coordinates': absolute,
        'gcode_position': list(position) if position is not None else [0.0, 0.0, 0.0, 0.0],
    }
    return gcode_move


def _make_rounded_path(values=None, absolute=True, position=None):
    """Build a RoundedPath through its real __init__ and record every emitted G0."""
    printer = MockPrinter()
    gcode_move = _make_gcode_move(absolute=absolute, position=position)
    printer._objects['gcode_move'] = gcode_move
    config = MockConfig(name="AFC_rounded_path", printer=printer, values=values)
    rp = RoundedPath(config)
    rp.emitted = []

    def _cmd_g1(gcmd):
        # Only the rounded path's own G0 moves the toolhead, like the real G1 handler would
        if gcmd is not rp.G0_cmd:
            return
        rp.emitted.append(dict(rp.G0_params))
        position = gcode_move.get_status.return_value['gcode_position']
        position[:3] = [rp.G0_params['X'], rp.G0_params['Y'], rp.G0_params['Z']]

    gcode_move.cmd_G1.side_effect = _cmd_g1
    return rp


def _pt(x=0.0, y=0.0, z=0.0, d=0.0, f=0.0):
    return ControlPoint(x, y, z, d, f)


class TestControlPoint:
    def test_stores_position_deviation_and_feedrate(self):
        p = ControlPoint(1.0, 2.0, 3.0, 4.0, 5.0)
        assert p.vec == [1.0, 2.0, 3.0]
        assert p.maxd == 4.0
        assert p.f == 5.0

    def test_derived_values_start_at_zero(self):
        p = ControlPoint(1.0, 2.0, 3.0, 4.0, 5.0)
        assert p.angle == 0.0
        assert p.len == 0.0
        assert p.lin_d == 0.0
        assert p.lin_d_to_r == 0.0


class TestVecto:
    def test_vector_from_first_to_second(self):
        assert _vecto(_pt(1, 2, 3), _pt(4, 6, 8)) == [3, 4, 5]


class TestVadd:
    def test_adds_componentwise(self):
        assert _vadd([1, 2, 3], [10, 20, 30]) == [11, 22, 33]


class TestVmul:
    def test_scales_each_component(self):
        assert _vmul([1, -2, 3], 2.5) == [2.5, -5.0, 7.5]


class TestVdist:
    def test_three_four_five(self):
        assert _vdist([0, 0, 0], [3, 4, 0]) == 5.0

    def test_includes_z(self):
        assert _vdist([1, 1, 1], [3, 3, 2]) == 3.0


class TestVnorm:
    def test_normalizes_to_unit_length(self):
        assert _vnorm([3.0, 4.0, 0.0]) == pytest.approx([0.6, 0.8, 0.0])


class TestVangle:
    def test_perpendicular_is_half_pi(self):
        assert _vangle([1, 0, 0], [0, 1, 0]) == pytest.approx(math.pi / 2)

    def test_same_direction_is_zero(self):
        assert _vangle([1, 0, 0], [2, 0, 0]) == pytest.approx(0.0)

    def test_opposite_direction_is_pi(self):
        assert _vangle([1, 0, 0], [-1, 0, 0]) == pytest.approx(math.pi)

    def test_uses_z_component(self):
        assert _vangle([1, 0, 0], [0, 0, 1]) == pytest.approx(math.pi / 2)


class TestBezierCurve:
    def test_two_points_are_start_and_end(self):
        curve = _bezier_curve([0, 0, 0], [5, 0, 0], [5, 5, 0], 2)
        assert curve == [[0, 0, 0], [5, 5, 0]]

    def test_midpoint_weights_are_quarter_half_quarter(self):
        curve = _bezier_curve([0, 0, 0], [8, 0, 4], [8, 8, 0], 3)
        # 0.25 * start + 0.5 * tip + 0.25 * end
        assert curve[1] == pytest.approx([6.0, 2.0, 2.0])

    def test_goes_from_start_to_end_in_order(self):
        curve = _bezier_curve([8, 0, 0], [10, 0, 0], [10, 2, 0], 4)
        assert len(curve) == 4
        assert curve[0] == pytest.approx([8, 0, 0])
        assert curve[1] == pytest.approx([82 / 9, 2 / 9, 0])
        assert curve[2] == pytest.approx([88 / 9, 8 / 9, 0])
        assert curve[3] == pytest.approx([10, 2, 0])


class TestRoundedPathInit:
    def test_default_resolution(self):
        assert _make_rounded_path().mm_per_arc_segment == 0.2

    def test_configured_resolution(self):
        assert _make_rounded_path({"resolution": 0.25}).mm_per_arc_segment == 0.25

    def test_registers_rounded_g0_command(self):
        rp = _make_rounded_path()
        assert rp.gcode._commands["ROUNDED_G0"] == rp.cmd_ROUNDED_G0

    def test_real_g0_is_gcode_move_g1(self):
        rp = _make_rounded_path()
        assert rp.real_G0 is rp.gcode_move.cmd_G1

    def test_creates_g0_command_backed_by_shared_params(self):
        printer = MockPrinter()
        printer._objects['gcode_move'] = _make_gcode_move()
        printer._gcode.create_gcode_command = MagicMock()
        rp = RoundedPath(MockConfig(printer=printer))
        printer._gcode.create_gcode_command.assert_called_once_with("G0", "G0", rp.G0_params)
        assert rp.G0_cmd is printer._gcode.create_gcode_command.return_value
        assert rp.G0_params == {}

    def test_starts_with_empty_buffer_and_no_last_move(self):
        rp = _make_rounded_path()
        assert rp.buffer == []
        assert rp.lastg0 is None

    def test_registers_command_error_handler(self):
        rp = _make_rounded_path()
        handlers = rp.printer._event_handlers["gcode:command_error"]
        assert handlers == [rp._handle_command_error]


class TestHandleCommandError:
    def test_clears_buffer(self):
        rp = _make_rounded_path()
        rp.buffer = [_pt(), _pt(1)]
        rp._handle_command_error()
        assert rp.buffer == []


class TestCmdRoundedG0:
    def test_zero_d_with_empty_buffer_passes_through_to_g1(self):
        rp = _make_rounded_path()
        gcmd = MockGCodeCommand({"X": 5})
        rp.cmd_ROUNDED_G0(gcmd)
        rp.real_G0.assert_called_once_with(gcmd)
        assert rp.buffer == []

    def test_zero_d_with_one_buffered_point_passes_through(self):
        rp = _make_rounded_path()
        rp.buffer = [_pt()]
        gcmd = MockGCodeCommand({"X": 5})
        rp.cmd_ROUNDED_G0(gcmd)
        rp.real_G0.assert_called_once_with(gcmd)
        assert len(rp.buffer) == 1

    def test_positive_d_with_empty_buffer_does_not_pass_through(self):
        rp = _make_rounded_path()
        rp.cmd_ROUNDED_G0(MockGCodeCommand({"X": 5, "D": 2}))
        rp.real_G0.assert_not_called()
        assert len(rp.buffer) == 2

    def test_zero_d_with_two_buffered_points_does_not_pass_through(self):
        rp = _make_rounded_path()
        rp.buffer = [_pt(), _pt(10, d=5)]
        rp.cmd_ROUNDED_G0(MockGCodeCommand({"X": 20, "D": 0}))
        # The final D=0 point flushed the chain instead of passing through as a plain G1
        assert rp.emitted[-1]["X"] == 20
        assert rp.buffer == []

    def test_relative_mode_raises(self):
        rp = _make_rounded_path(absolute=False)
        gcmd = MockGCodeCommand({"X": 5, "D": 2})
        with pytest.raises(CommandError):
            rp.cmd_ROUNDED_G0(gcmd)
        gcmd.error.assert_called_once_with("ROUNDED_G0 does not support relative move mode")
        assert rp.buffer == []

    def test_empty_buffer_starts_chain_at_current_position(self):
        rp = _make_rounded_path(position=[1.0, 2.0, 3.0, 0.0])
        rp.cmd_ROUNDED_G0(MockGCodeCommand({"X": 10, "D": 4, "F": 600}))
        assert [p.vec for p in rp.buffer] == [[1.0, 2.0, 3.0], [10.0, 2.0, 3.0]]
        assert rp.buffer[0].maxd == 0.0
        assert rp.buffer[1].maxd == 4.0
        assert rp.buffer[1].f == 600.0

    def test_omitted_axes_default_to_last_buffered_point(self):
        rp = _make_rounded_path(position=[1.0, 2.0, 3.0, 0.0])
        rp.cmd_ROUNDED_G0(MockGCodeCommand({"X": 10, "D": 4}))
        rp.cmd_ROUNDED_G0(MockGCodeCommand({"Y": 30, "D": 4}))
        assert rp.buffer[-1].vec == [10.0, 30.0, 3.0]

    def test_position_changed_since_chain_start_raises(self):
        rp = _make_rounded_path(position=[1.0, 2.0, 3.0, 0.0])
        rp.cmd_ROUNDED_G0(MockGCodeCommand({"X": 10, "D": 4}))
        rp.gcode_move.get_status.return_value['gcode_position'] = [9.0, 2.0, 3.0, 0.0]
        gcmd = MockGCodeCommand({"Y": 30, "D": 4})
        with pytest.raises(CommandError):
            rp.cmd_ROUNDED_G0(gcmd)
        gcmd.error.assert_called_once_with(
            "ROUNDED_G0 - current position changed since previous command, "
            "the last ROUNDED_G0 before other moves needs to be with D=0")

    def test_unchanged_position_within_epsilon_is_accepted(self):
        rp = _make_rounded_path(position=[1.0, 2.0, 3.0, 0.0])
        rp.cmd_ROUNDED_G0(MockGCodeCommand({"X": 10, "D": 4}))
        rp.gcode_move.get_status.return_value['gcode_position'] = [1.0 + 1e-12, 2.0, 3.0, 0.0]
        rp.cmd_ROUNDED_G0(MockGCodeCommand({"Y": 30, "D": 4}))
        assert len(rp.buffer) == 3


class TestLineto:
    def test_two_points_with_positive_d_only_buffers(self):
        rp = _make_rounded_path()
        rp.buffer = [_pt()]
        rp._lineto(_pt(10, d=5))
        assert len(rp.buffer) == 2
        assert rp.emitted == []

    def test_third_point_computes_corner_of_middle_point(self):
        rp = _make_rounded_path()
        rp.buffer = [_pt(), _pt(10, d=1)]
        rp._lineto(_pt(10, 10, d=1))
        corner = rp.buffer[1]
        assert corner.angle == pytest.approx(math.pi / 2)
        assert corner.len == pytest.approx(10.0)
        assert corner.lin_d > 0.0
        assert rp.emitted == []

    def test_zero_d_flushes_chain_and_clears_buffer(self):
        rp = _make_rounded_path()
        rp.buffer = [_pt()]
        rp._lineto(_pt(10, d=0))
        assert rp.emitted == [{"X": 10, "Y": 0, "Z": 0}]
        assert rp.buffer == []

    def test_single_point_buffer_with_zero_d_does_not_flush(self):
        rp = _make_rounded_path()
        rp.buffer = []
        rp._lineto(_pt(10, d=0))
        assert rp.emitted == []
        assert len(rp.buffer) == 1

    def test_non_overlapping_offsets_flush_all_but_last_segments(self):
        rp = _make_rounded_path()
        rp.buffer = [_pt()]
        for point in (_pt(100, d=1), _pt(100, 100, d=1), _pt(200, 100, d=1)):
            rp._lineto(point)
        # Corner at (100, 0, 0) was emitted as a curve ending 2.414 along the next edge
        last = rp.emitted[-1]
        radius_offset = 1 * math.sin(math.pi / 4) / (1 - math.sin(math.pi / 4))
        assert last["X"] == pytest.approx(100.0)
        assert last["Y"] == pytest.approx(radius_offset)
        assert len(rp.buffer) == 3
        assert rp.buffer[0].vec == [last["X"], last["Y"], last["Z"]]

    def test_overlapping_offsets_keep_everything_buffered(self):
        rp = _make_rounded_path()
        rp.buffer = [_pt()]
        for point in (_pt(100, d=50), _pt(100, 1, d=50), _pt(200, 1, d=50)):
            rp._lineto(point)
        # Each corner's offset alone is longer than the 1mm segment between them
        assert rp.buffer[1].lin_d > rp.buffer[2].len
        assert rp.buffer[2].lin_d > rp.buffer[2].len
        assert rp.emitted == []
        assert len(rp.buffer) == 4

    def test_three_points_never_flush_even_when_not_overlapping(self):
        rp = _make_rounded_path()
        rp.buffer = [_pt(), _pt(100, d=1)]
        rp._lineto(_pt(100, 100, d=1))
        assert rp.emitted == []
        assert len(rp.buffer) == 3


class TestCalculateCorner:
    def test_right_angle_sets_len_angle_and_offsets(self):
        rp = _make_rounded_path()
        prev, corner, nxt = _pt(0, 0), _pt(10, 0, d=2), _pt(10, 10)
        rp._calculate_corner(corner, prev, nxt)
        sin45 = math.sqrt(2) / 2
        expected_radius = 2 * sin45 / (1 - sin45)
        assert corner.len == pytest.approx(10.0)
        assert corner.angle == pytest.approx(math.pi / 2)
        assert corner.lin_d_to_r == pytest.approx(1.0)
        assert corner.lin_d == pytest.approx(expected_radius)

    def test_acute_angle_uses_tangent_of_half_angle(self):
        rp = _make_rounded_path()
        prev, corner, nxt = _pt(10, 0), _pt(0, 0, d=3), _pt(10, 10)
        rp._calculate_corner(corner, prev, nxt)
        # 45 degree corner
        sin_half = math.sin(math.pi / 8)
        tan_half = math.tan(math.pi / 8)
        radius = 3 * sin_half / (1 - sin_half)
        assert corner.angle == pytest.approx(math.pi / 4)
        assert corner.lin_d_to_r == pytest.approx(tan_half)
        assert corner.lin_d == pytest.approx(radius / tan_half)

    def test_reversal_is_not_rounded(self):
        rp = _make_rounded_path()
        prev, corner, nxt = _pt(10, 0), _pt(0, 0, d=3), _pt(20, 0)
        rp._calculate_corner(corner, prev, nxt)
        assert corner.len == pytest.approx(10.0)
        assert corner.angle == pytest.approx(0.0)
        assert corner.lin_d == 0.0
        assert corner.lin_d_to_r == 0.0

    def test_straight_line_is_not_rounded(self):
        rp = _make_rounded_path()
        prev, corner, nxt = _pt(0, 0), _pt(10, 0, d=3), _pt(20, 0)
        rp._calculate_corner(corner, prev, nxt)
        assert corner.angle == pytest.approx(math.pi)
        assert corner.lin_d == 0.0
        assert corner.lin_d_to_r == 0.0


class TestCalculateZeroCorner:
    def test_sets_len_to_previous_and_clears_angle(self):
        rp = _make_rounded_path()
        corner = _pt(6, 8)
        corner.angle = 1.2
        rp._calculate_zero_corner(corner, _pt(0, 0))
        assert corner.len == pytest.approx(10.0)
        assert corner.angle == 0


class TestFlushBuffer:
    def test_zero_segments_does_nothing(self):
        rp = _make_rounded_path()
        rp.buffer = [_pt(), _pt(10), _pt(20)]
        rp._flush_buffer(0)
        assert len(rp.buffer) == 3
        assert rp.emitted == []

    def test_negative_segments_does_nothing(self):
        rp = _make_rounded_path()
        rp.buffer = [_pt(), _pt(10), _pt(20)]
        rp._flush_buffer(-1)
        assert len(rp.buffer) == 3
        assert rp.emitted == []

    def test_single_point_buffer_is_cleared_without_moves(self):
        rp = _make_rounded_path()
        rp.buffer = [_pt()]
        rp._flush_buffer(1)
        assert rp.buffer == []
        assert rp.emitted == []

    def test_two_point_buffer_moves_to_last_point_and_clears(self):
        rp = _make_rounded_path()
        rp.buffer = [_pt(), _pt(10, 5, 2)]
        rp._flush_buffer(1)
        assert rp.emitted == [{"X": 10, "Y": 5, "Z": 2}]
        assert rp.buffer == []

    def test_longer_buffer_emits_arcs_and_drops_flushed_points(self):
        rp = _make_rounded_path()
        first, corner, last = _pt(0, 0), _pt(10, 0, d=1), _pt(10, 10)
        rp.buffer = [first, corner, last]
        rp._calculate_corner(corner, first, last)
        # The final point of a chain always has its segment length computed before a flush
        rp._calculate_zero_corner(last, corner)
        rp._flush_buffer(1)
        assert rp.buffer == [corner, last]
        assert corner.vec == rp.lastg0
        radius_offset = 1 * math.sin(math.pi / 4) / (1 - math.sin(math.pi / 4))
        assert rp.emitted[-1]["X"] == pytest.approx(10.0)
        assert rp.emitted[-1]["Y"] == pytest.approx(radius_offset)


class TestDeconflictLinD:
    def _buffer(self, rp, specs, lens):
        """specs is a list of (lin_d, lin_d_to_r); lens[i] is the len of buffer[i]."""
        rp.buffer = []
        for (lin_d, to_r), seg_len in zip(specs, lens):
            point = _pt()
            point.lin_d = lin_d
            point.lin_d_to_r = to_r
            point.len = seg_len
            rp.buffer.append(point)

    def test_non_overlapping_offsets_are_unchanged(self):
        rp = _make_rounded_path()
        self._buffer(rp, [(1, 1), (1, 1)], [0, 10])
        rp._deconflict_lin_d(1)
        assert [p.lin_d for p in rp.buffer] == [1, 1]

    def test_reduces_bigger_previous_radius_when_that_is_enough(self):
        rp = _make_rounded_path()
        self._buffer(rp, [(6, 1), (2, 1)], [0, 7])
        rp._deconflict_lin_d(1)
        assert rp.buffer[0].lin_d == pytest.approx(5.0, abs=1e-6)
        assert rp.buffer[0].lin_d < 5.0
        assert rp.buffer[1].lin_d == 2

    def test_reduces_bigger_next_radius_when_that_is_enough(self):
        rp = _make_rounded_path()
        self._buffer(rp, [(2, 1), (6, 1)], [0, 7])
        rp._deconflict_lin_d(1)
        assert rp.buffer[1].lin_d == pytest.approx(5.0, abs=1e-6)
        assert rp.buffer[1].lin_d < 5.0
        assert rp.buffer[0].lin_d == 2

    def test_equal_radii_are_reduced_proportionally(self):
        rp = _make_rounded_path()
        self._buffer(rp, [(5, 1), (5, 1)], [0, 8])
        rp._deconflict_lin_d(1)
        assert rp.buffer[0].lin_d == pytest.approx(4.0)
        assert rp.buffer[1].lin_d == pytest.approx(4.0)

    def test_biggest_radius_clamped_to_smaller_then_both_reduced(self):
        rp = _make_rounded_path()
        self._buffer(rp, [(10, 1), (4, 1)], [0, 6])
        rp._deconflict_lin_d(1)
        assert rp.buffer[0].lin_d == pytest.approx(3.0)
        assert rp.buffer[1].lin_d == pytest.approx(3.0)

    def test_zero_previous_ratio_zeroes_both_offsets(self):
        rp = _make_rounded_path()
        self._buffer(rp, [(5, 0), (5, 1)], [0, 3])
        rp._deconflict_lin_d(1)
        assert [p.lin_d for p in rp.buffer] == [0, 0]

    def test_zero_next_ratio_zeroes_both_offsets(self):
        rp = _make_rounded_path()
        self._buffer(rp, [(5, 1), (5, 0)], [0, 3])
        rp._deconflict_lin_d(1)
        assert [p.lin_d for p in rp.buffer] == [0, 0]

    def test_shortest_segment_is_resolved_first(self):
        rp = _make_rounded_path()
        self._buffer(rp, [(5, 1), (5, 1), (5, 1)], [0, 8, 6])
        rp._deconflict_lin_d(2)
        # The 6 long segment shrinks buffer[1] and buffer[2] to 3 first, which also leaves
        # the 8 long segment (5 + 3) free of conflict
        assert [p.lin_d for p in rp.buffer] == pytest.approx([5.0, 3.0, 3.0])


class TestArc:
    def _corner(self, rp, lin_d, angle=math.pi / 2, f=0.0):
        corner = _pt(10, 0, f=f)
        corner.lin_d = lin_d
        corner.lin_d_to_r = 1.0
        corner.angle = angle
        return corner

    def test_tiny_radius_emits_single_move_to_corner(self):
        rp = _make_rounded_path()
        rp._arc(self._corner(rp, 0.1), _pt(0, 0), _pt(10, 10))
        assert rp.emitted == [{"X": 10, "Y": 0, "Z": 0}]

    def test_emits_bezier_points_between_edge_offsets(self):
        rp = _make_rounded_path({"resolution": 1.0})
        rp._arc(self._corner(rp, 2.0, f=900), _pt(0, 0), _pt(10, 10))
        points = [(m["X"], m["Y"]) for m in rp.emitted]
        assert points == pytest.approx([(8, 0), (82 / 9, 2 / 9), (88 / 9, 8 / 9), (10, 2)])
        assert all(m["F"] == 900 for m in rp.emitted)

    def test_finer_resolution_emits_more_segments(self):
        rp = _make_rounded_path({"resolution": 0.5})
        rp._arc(self._corner(rp, 2.0), _pt(0, 0), _pt(10, 10))
        # floor(2 * pi / 2 / 0.5) = 6 segments, 7 points
        assert len(rp.emitted) == 7


class TestG0:
    def test_moves_to_point_with_its_feedrate(self):
        rp = _make_rounded_path()
        rp._g0(_pt(1, 2, 3, f=500))
        assert rp.emitted == [{"X": 1, "Y": 2, "Z": 3, "F": 500}]


class TestG0p:
    def test_first_move_sets_axes_feedrate_and_last_position(self):
        rp = _make_rounded_path()
        rp._g0p(_pt(f=1200), [4.0, 5.0, 6.0])
        assert rp.emitted == [{"X": 4.0, "Y": 5.0, "Z": 6.0, "F": 1200}]
        assert rp.lastg0 == [4.0, 5.0, 6.0]
        rp.real_G0.assert_called_once_with(rp.G0_cmd)

    def test_zero_feedrate_removes_previous_feedrate(self):
        rp = _make_rounded_path()
        rp.G0_params['F'] = 999
        rp._g0p(_pt(f=0.0), [4.0, 5.0, 6.0])
        assert rp.emitted == [{"X": 4.0, "Y": 5.0, "Z": 6.0}]

    def test_skips_move_closer_than_one_micron_to_last_move(self):
        rp = _make_rounded_path()
        rp.lastg0 = [1.0, 1.0, 1.0]
        rp._g0p(_pt(), [1.0005, 1.0, 1.0])
        assert rp.emitted == []
        assert rp.lastg0 == [1.0, 1.0, 1.0]

    def test_moves_when_farther_than_one_micron_from_last_move(self):
        rp = _make_rounded_path()
        rp.lastg0 = [1.0, 1.0, 1.0]
        rp._g0p(_pt(), [1.002, 1.0, 1.0])
        assert rp.emitted == [{"X": 1.002, "Y": 1.0, "Z": 1.0}]
        assert rp.lastg0 == [1.002, 1.0, 1.0]

    def test_no_last_move_never_skips_even_at_origin(self):
        rp = _make_rounded_path()
        rp._g0p(_pt(), [0.0, 0.0, 0.0])
        assert rp.emitted == [{"X": 0.0, "Y": 0.0, "Z": 0.0}]


class TestEndToEndPath:
    def test_chain_ending_in_zero_d_ends_exactly_on_final_point(self):
        rp = _make_rounded_path()
        for params in ({"Y": 30, "D": 5, "F": 1000}, {"X": 100, "D": 30}, {"Y": 100, "D": 30},
                       {"X": 200, "Y": 120, "Z": 10, "D": 0}):
            rp.cmd_ROUNDED_G0(MockGCodeCommand(params))
        assert rp.buffer == []
        assert (rp.emitted[-1]["X"], rp.emitted[-1]["Y"], rp.emitted[-1]["Z"]) == (200, 120, 10)
        assert len(rp.emitted) > 4


class TestLoadConfig:
    def test_returns_rounded_path_instance(self):
        printer = MockPrinter()
        printer._objects['gcode_move'] = _make_gcode_move()
        assert isinstance(load_config(MockConfig(printer=printer)), RoundedPath)
