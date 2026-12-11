"""Exercise Classic scan conversion and closed-loop lidar detour around the scene wall."""

import math
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from qgc_agent.perception.bridges.gazebo_classic import scan_sectors
from qgc_agent.config import ControlLimits
from qgc_agent.skills.guards import Geofence, RangeGuard, TrajectoryGuard
from qgc_agent.skills.navigation import Cruise


def wall_range(north, east, azimuth):
    """Ray/rectangle intersection for the wall 7 m along the test heading."""
    hits = []
    dn, de = math.cos(azimuth), math.sin(azimuth)
    if abs(dn) > 1e-8:
        for edge in (6.875, 7.125):
            distance = (edge - north) / dn
            if distance >= 0 and abs(east + distance * de) <= 2:
                hits.append(distance)
    if abs(de) > 1e-8:
        for edge in (-2, 2):
            distance = (edge - east) / de
            if distance >= 0 and 6.875 <= north + distance * dn <= 7.125:
                hits.append(distance)
    return min(hits, default=math.inf)


def test_wall_detour():
    fields = {
        "count": 360, "vertical_count": 2, "range_min": .08, "range_max": 30,
        "angle_min": -math.pi, "angle_step": math.tau / 359,
        "vertical_angle_min": -math.radians(1), "vertical_angle_step": math.radians(2),
    }
    entry = {"health": "OK", "summary": {}}
    record = SimpleNamespace(enabled=True)
    registry = SimpleNamespace(read=lambda *args: entry)
    guard = TrajectoryGuard([
        (record, Geofence({"bounds_ned": "[[-30,30],[-30,30],[-10,1]]", "margin_m": .5})),
        (record, RangeGuard(registry, "lidar", {"clearance_m": 1})),
    ], ControlLimits())
    snap = SimpleNamespace(
        position_ned=SimpleNamespace(value=(0., 0., -2.)),
        velocity_ned=SimpleNamespace(value=(0., 0., 0.)),
        attitude=SimpleNamespace(value=(0., 0., 0.)),
        field_fresh=lambda *args: True,
    )
    request = SimpleNamespace(vehicle=None)
    max_east = 0
    skill = Cruise()
    skill.on_start({"parameters": {
        "waypoints_ned": "[[20,0,-2]]", "speed_mps": 1.0,
        "control_max_duration_s": 30, "control_max_speed_mps": 2,
        "require_avoidance": True,
    }})
    segment_start = (0., 0., -2.)
    for segment in range(4):
        planned = skill.tick({"position_ned": {"value": list(segment_start), "fresh": True}}, .1)
        if planned.get("done"):
            break
        target = tuple(a + b for a, b in zip(segment_start, planned["path"][0]))
        for step in range(300):
            position = snap.position_ned.value
            north, east, _ = position
            max_east = max(max_east, abs(east))
            wall_distance = math.hypot(max(6.875 - north, 0, north - 7.125), max(abs(east) - 2, 0))
            assert wall_distance >= .9, position
            if math.dist(position, target) <= .3:
                break
            ring = [wall_range(north, east, math.pi - i * fields["angle_step"]) for i in range(360)]
            entry["summary"]["sectors"] = scan_sectors(fields, ring * 2)
            desired = tuple(1.5 * (a - b) for a, b in zip(target, position))
            desired = tuple(axis / max(1, math.hypot(*desired)) for axis in desired)
            velocity = snap.velocity_ned.value
            now = 1 + step * .1 + segment * 30
            proposed = guard.propose(snap, request, now, desired)
            delta = tuple(a - b for a, b in zip(proposed, velocity))
            scale = max(1, math.hypot(*delta) / (.1 * guard.limits.max_accel_mps2))
            velocity = tuple(a + b / scale for a, b in zip(velocity, delta))
            guard(snap, request, now, velocity)
            snap.velocity_ned.value = velocity
            snap.position_ned.value = tuple(a + .1 * b for a, b in zip(position, velocity))
        else:
            raise AssertionError(f"did not reach {target}: {snap.position_ned.value}")
        segment_start = snap.position_ned.value
    assert planned.get("done") and math.dist(segment_start, (20, 0, -2)) < .5
    assert max_east > 2.25


if __name__ == "__main__":
    test_wall_detour()
    print("Gazebo wall model: detoured with live sector checks and reached 20 m")
