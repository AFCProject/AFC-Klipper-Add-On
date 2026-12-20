# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.

# Rounded path code is based off the klipper-toolchanger project
# https://github.com/viesturz/klipper-toolchanger/blob/main/klipper/extras/rounded_path.py
# Originally authored by:
#   Copyright (C) 2025 Viesturs Zarins <viesturz@gmail.com>
#   Copyright (C) 2025 Ingo Donasch <ingo@donasch.net>
# and licensed under the GNU General Public License v3.0. This version replaces numpy with plain
# python for the bezier math so it runs on low powered printer boards.
#
# Full license text available at: https://www.gnu.org/licenses/gpl-3.0.html
#
# Optimizes travel paths by minimizing speed changes at sharp corners. Each corner is rounded to a
# maximum deviation distance of D. Since each corner depends on the next one, the chain needs to
# end with a D=0 command to flush pending moves. Coordinates created here become G0 commands.

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Dict, List, Optional, cast

if TYPE_CHECKING:
    from configfile import ConfigWrapper
    from gcode import GCodeCommand

EPSILON = 1e-9
EPSILON_ANGLE = 0.001


class ControlPoint:
    def __init__(self, x: float, y: float, z: float, d: float, f: float) -> None:
        """
        Point on a rounded path.

        :param x: X position
        :param y: Y position
        :param z: Z position
        :param d: Maximum deviation distance allowed from this corner
        :param f: Feedrate for the move to this point, 0 keeps the previous feedrate
        """
        self.vec: List[float] = [x, y, z]
        self.f: float = f
        self.maxd: float = d
        self.angle: float = 0.0
        # Distance to the previous point
        self.len: float = 0.0
        # Max distance of the rounding from the corner based on D and angle
        self.lin_d: float = 0.0
        self.lin_d_to_r: float = 0.0


def _vecto(f: ControlPoint, t: ControlPoint) -> List[float]:
    """
    Vector from one control point to another.

    :param f: Start point
    :param t: End point
    :return List[float]: Vector from `f` to `t`
    """
    return [t.vec[i] - f.vec[i] for i in range(3)]


def _vadd(f: List[float], t: List[float]) -> List[float]:
    """
    Add two vectors.

    :param f: First vector
    :param t: Second vector
    :return List[float]: Sum of the vectors
    """
    return [f[i] + t[i] for i in range(3)]


def _vmul(f: List[float], n: float) -> List[float]:
    """
    Scale a vector.

    :param f: Vector to scale
    :param n: Scale factor
    :return List[float]: Scaled vector
    """
    return [f[i] * n for i in range(3)]


def _vdist(v0: List[float], v1: List[float]) -> float:
    """
    Distance between two positions.

    :param v0: First position
    :param v1: Second position
    :return float: Euclidean distance
    """
    return math.hypot(v0[0] - v1[0], v0[1] - v1[1], v0[2] - v1[2])


def _vnorm(vec: List[float]) -> List[float]:
    """
    Normalize a vector.

    :param vec: Vector to normalize, must not be zero length
    :return List[float]: Unit vector
    """
    invlen = 1.0 / math.hypot(*vec)
    return [x * invlen for x in vec]


def _vangle(vec1: List[float], vec2: List[float]) -> float:
    """
    Angle between two vectors.

    :param vec1: First vector
    :param vec2: Second vector
    :return float: Angle in radians
    """
    crossx = vec1[1] * vec2[2] - vec1[2] * vec2[1]
    crossy = vec1[2] * vec2[0] - vec1[0] * vec2[2]
    crossz = vec1[0] * vec2[1] - vec1[1] * vec2[0]
    cross = math.hypot(crossx, crossy, crossz)
    dot = vec1[0] * vec2[0] + vec1[1] * vec2[1] + vec1[2] * vec2[2]
    return math.atan2(cross, dot)


def _bezier_curve(start: List[float], tip: List[float], end: List[float],
                  numpoints: int) -> List[List[float]]:
    """
    Quadratic bezier curve sampled at evenly spaced parameters.

    :param start: Curve start point
    :param tip: Control point, the corner being rounded
    :param end: Curve end point
    :param numpoints: Number of points to return, at least 2
    :return List[List[float]]: Points from `start` to `end`
    """
    points = []
    for k in range(numpoints):
        u = k / (numpoints - 1)
        w_start = (1 - u) ** 2
        w_tip = 2 * u * (1 - u)
        w_end = u ** 2
        points.append([w_start * start[d] + w_tip * tip[d] + w_end * end[d] for d in range(3)])
    return points


class RoundedPath:
    def __init__(self, config: ConfigWrapper) -> None:
        """
        Registers `ROUNDED_G0`.

        :param config: Config section the `resolution` option is read from
        """
        self.printer = config.get_printer()
        self.mm_per_arc_segment: float = config.getfloat('resolution', 0.2, above=0.0)

        self.gcode_move = self.printer.load_object(config, 'gcode_move')
        self.gcode = self.printer.lookup_object('gcode')
        self.G0_params: Dict[str, float] = {}
        self.G0_cmd = self.gcode.create_gcode_command("G0", "G0", self.G0_params)
        self.real_G0 = self.gcode_move.cmd_G1
        self.gcode.register_command("ROUNDED_G0", self.cmd_ROUNDED_G0)
        self.buffer: List[ControlPoint] = []
        self.lastg0: Optional[List[float]] = None

        self.printer.register_event_handler("gcode:command_error", self._handle_command_error)

    def _handle_command_error(self) -> None:
        """
        Drops any pending path so an error does not leak into the next chain.
        """
        self.buffer = []

    def cmd_ROUNDED_G0(self, gcmd: GCodeCommand) -> None:
        """
        Move the toolhead like G0, rounding the corner by up to D.

        The chain of ROUNDED_G0 commands must always end with D=0 to flush the final move.

        Usage
        -------
        `ROUNDED_G0 [X=<x>] [Y=<y>] [Z=<z>] [F=<f>] D=<distance>`

        Example
        -------
        ```
        ROUNDED_G0 Y=30 D=5 F=1000
        ROUNDED_G0 X=100 Y=100 D=0
        ```
        """
        d = gcmd.get_float("D", 0.0)
        if (d <= 0.0
            and len(self.buffer) < 2):
            self.real_G0(gcmd)
            return
        gcodestatus = self.gcode_move.get_status()
        if not gcodestatus['absolute_coordinates']:
            error_str = "ROUNDED_G0 does not support relative move mode"
            raise gcmd.error(error_str)
        current_pos = gcodestatus['gcode_position']
        if len(self.buffer) == 0:
            # Initialize with current position and radius = 0
            self.buffer.append(ControlPoint(current_pos[0], current_pos[1], current_pos[2],
                                            0.0, 0.0))
        else:
            origin = self.buffer[0].vec
            if _vdist(current_pos, origin) > EPSILON:
                error_str = ("ROUNDED_G0 - current position changed since previous command, "
                             "the last ROUNDED_G0 before other moves needs to be with D=0")
                raise gcmd.error(error_str)
            current_pos = self.buffer[-1].vec

        self._lineto(ControlPoint(gcmd.get_float("X", current_pos[0]),
                                  gcmd.get_float("Y", current_pos[1]),
                                  gcmd.get_float("Z", current_pos[2]),
                                  d, gcmd.get_float("F", 0.0)))

    def _lineto(self, pos: ControlPoint) -> None:
        """
        Add a point to the path and flush whatever can no longer change.

        :param pos: New control point
        """
        self.buffer.append(pos)
        if len(self.buffer) >= 3:
            self._calculate_corner(self.buffer[-2], self.buffer[-3], self.buffer[-1])

        if (len(self.buffer) >= 2
            and self.buffer[-1].maxd <= 0.0):
            self._calculate_zero_corner(self.buffer[-1], self.buffer[-2])
            self._flush_buffer(len(self.buffer) - 2)
            self._g0(self.buffer[-1])
            self.buffer.clear()
        elif (len(self.buffer) >= 4
              and self.buffer[-3].lin_d + self.buffer[-2].lin_d <= self.buffer[-2].len):
            # Max offsets don't overlap, flush everything but the last segment
            self._flush_buffer(len(self.buffer) - 3)

    def _calculate_corner(self, c: ControlPoint, v1: ControlPoint, v2: ControlPoint) -> None:
        """
        Compute the max curve start offset along the edge based on max distance.

        :param c: Corner point
        :param v1: Previous point
        :param v2: Next point
        """
        vec1 = _vecto(c, v1)
        vec2 = _vecto(c, v2)
        c.len = math.hypot(*vec1)
        c.angle = _vangle(vec1, vec2)
        if (abs(c.angle) < EPSILON_ANGLE
            or math.pi - abs(c.angle) < EPSILON_ANGLE):
            # Too close to straight, do not round
            return
        sina2 = math.sin(c.angle / 2)
        tana2 = math.tan(c.angle / 2)
        radius = c.maxd * sina2 / (1 - sina2)
        c.lin_d_to_r = tana2
        c.lin_d = radius / tana2

    def _calculate_zero_corner(self, c: ControlPoint, vp: ControlPoint) -> None:
        """
        Set length and angle for the final D=0 point of a chain.

        :param c: Final point
        :param vp: Previous point
        """
        vec1 = _vecto(c, vp)
        c.len = math.hypot(*vec1)
        c.angle = 0

    def _flush_buffer(self, num_segments: int) -> None:
        """
        Emit the first `num_segments` corners as arcs and drop them from the buffer.

        :param num_segments: Number of corners to emit
        """
        if num_segments <= 0:
            return
        if len(self.buffer) < 2:
            self.buffer.clear()
            return
        if len(self.buffer) == 2:
            self._g0(self.buffer[-1])
            self.buffer.clear()
            return

        self._deconflict_lin_d(num_segments + 1)

        for i in range(num_segments):
            self._arc(self.buffer[i + 1], self.buffer[i], self.buffer[i + 2])

        self.buffer = self.buffer[num_segments:]
        # Update where we finished, arcs above always emit at least one move
        self.buffer[0].vec = cast(List[float], self.lastg0)

    def _deconflict_lin_d(self, num_segments: int) -> None:
        """
        Shrink neighbouring corner offsets so they do not overlap on a shared segment.

        :param num_segments: Number of buffered segments to check
        """
        order = [i + 1 for i in range(num_segments)]
        order = sorted(order, key=lambda a: self.buffer[a].len)
        # Process segments, shortest first
        for i in order:
            p0 = self.buffer[i - 1]
            p1 = self.buffer[i]
            missingd = p1.lin_d + p0.lin_d - p1.len
            if missingd <= 0:
                continue

            # First try to reduce the biggest radius
            r0 = p0.lin_d * p0.lin_d_to_r
            r1 = p1.lin_d * p1.lin_d_to_r
            if r0 > r1:
                missingr0 = missingd * p0.lin_d_to_r + EPSILON
                r0 = max(r1, r0 - missingr0)
                p0.lin_d = r0 / p0.lin_d_to_r
            elif r1 > r0:
                missingr1 = missingd * p1.lin_d_to_r + EPSILON
                r1 = max(r0, r1 - missingr1)
                p1.lin_d = r1 / p1.lin_d_to_r
            missingd = p1.lin_d + p0.lin_d - p1.len
            if missingd <= 0:
                continue
            if (p0.lin_d_to_r <= 0.0
                or p1.lin_d_to_r <= 0.0):
                # Should never happen, just to be safe since floating points are tricky
                p0.lin_d = 0
                p1.lin_d = 0
                continue
            # That was not enough, reduce both proportionally
            missingr_shared = missingd / (1 / p0.lin_d_to_r + 1 / p1.lin_d_to_r)
            p0.lin_d = max(0.0, p0.lin_d - missingr_shared / p0.lin_d_to_r)
            p1.lin_d = max(0.0, p1.lin_d - missingr_shared / p1.lin_d_to_r)

    def _arc(self, c: ControlPoint, p: ControlPoint, n: ControlPoint) -> None:
        """
        Emit the rounded corner at `c` as short G0 moves along a bezier curve.

        :param c: Corner point
        :param p: Previous point
        :param n: Next point
        """
        radius = c.lin_d * c.lin_d_to_r
        num_segments = math.floor(radius * c.angle / self.mm_per_arc_segment)
        if num_segments < 1:
            self._g0(c)
            return
        normal_to_previous = _vnorm(_vecto(c, p))
        normal_to_next = _vnorm(_vecto(c, n))
        start = _vadd(c.vec, _vmul(normal_to_previous, c.lin_d))
        end = _vadd(c.vec, _vmul(normal_to_next, c.lin_d))
        for point in _bezier_curve(start, c.vec, end, num_segments + 1):
            self._g0p(c, point)

    def _g0(self, p: ControlPoint) -> None:
        """
        Emit a G0 move to a control point.

        :param p: Control point to move to
        """
        self._g0p(p, p.vec)

    def _g0p(self, p: ControlPoint, vec: List[float]) -> None:
        """
        Emit a G0 move to `vec` using the feedrate of `p`.

        :param p: Control point providing the feedrate
        :param vec: Position to move to
        """
        # Ignore extremely short residual misalignments that may collapse lookahead junction
        # velocity on otherwise smooth paths
        if (self.lastg0 is not None
            and _vdist(self.lastg0, vec) <= 0.001):
            return
        self.G0_params["X"] = vec[0]
        self.G0_params["Y"] = vec[1]
        self.G0_params["Z"] = vec[2]
        if p.f > 0.0:
            self.G0_params['F'] = p.f
        else:
            self.G0_params.pop('F', None)
        self.lastg0 = vec
        self.real_G0(self.G0_cmd)


def load_config(config: ConfigWrapper) -> RoundedPath:
    """
    Klipper entry point.

    :param config: Config section the object is loaded with
    :return RoundedPath: The rounded path object
    """
    return RoundedPath(config)
