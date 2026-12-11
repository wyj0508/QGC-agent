"""Preview-target and speed planning adapted from PythonRobotics (MIT).

Upstream PathTracking/pure_pursuit/pure_pursuit.py, Atsushi Sakai and
Guillaume Jacquenot, commit ef64608ceb0012f2a0b3d532fddc80243e807cfa.
The UAV follows a local NED target, with no steering-angle output.
"""

import math


def pursuit_target(position, start, end, velocity, minimum):
    direction = tuple(b - a for a, b in zip(start, end))
    length = math.hypot(*direction)
    if length < 1e-6:
        return end
    unit = tuple(axis / length for axis in direction)
    projection = sum((p - a) * axis for p, a, axis in zip(position, start, unit))
    lookahead = minimum + .1 * math.hypot(*velocity)
    distance = min(length, max(0.0, projection) + lookahead)
    return tuple(a + distance * axis for a, axis in zip(start, unit))


def arrival_speed(distance, max_accel):
    return math.sqrt(2 * max_accel * max(0, distance))
