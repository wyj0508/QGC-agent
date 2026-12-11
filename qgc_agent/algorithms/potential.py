"""Potential field terms adapted from PythonRobotics (MIT).

Upstream PathPlanning/PotentialFieldPlanning/potential_field_planning.py,
Atsushi Sakai, commit ef64608ceb0012f2a0b3d532fddc80243e807cfa.
"""

import math


def potential(position, goal, obstacles, influence):
    attractive = 2.5 * math.dist(position, goal)
    distance = min((math.dist(position, obstacle) for obstacle in obstacles), default=math.inf)
    if distance >= influence:
        return attractive
    repulsive = 50 * (1 / max(.1, distance) - 1 / influence) ** 2
    return attractive + repulsive
