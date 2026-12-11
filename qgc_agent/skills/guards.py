"""Conservative constraints for an explicitly protected local trajectory."""

import json
import math

from ..algorithms.potential import potential
from ..control import ControlError
from ..perception.bridges.gazebo_classic import CALIBRATION_ID, DEPTH_CALIBRATION_ID


class Geofence:
    def __init__(self, parameters):
        self.bounds = json.loads(parameters["bounds_ned"])
        self.margin = parameters["margin_m"]
        if (not isinstance(self.bounds, list) or len(self.bounds) != 3
                or not math.isfinite(self.margin) or self.margin < 0
                or any(not isinstance(axis, list) or len(axis) != 2
                       or any(type(x) not in (int, float) or not math.isfinite(x) for x in axis)
                       or axis[1] - axis[0] <= 2 * self.margin for axis in self.bounds)):
            raise ValueError("围栏须提供三个 NED 轴的 [最小值, 最大值]")
        self.polygon = None
        vertices = json.loads(parameters.get("polygon_ne", "[]"))
        if vertices:
            if (not isinstance(vertices, list) or not 3 <= len(vertices) <= 32
                    or any(not isinstance(point, list) or len(point) != 2
                           or any(type(axis) not in (int, float) or not math.isfinite(axis)
                                  for axis in point) for point in vertices)):
                raise ValueError("水平围栏多边形须提供 3 至 32 个有限 N/E 顶点")
            try:
                from shapely.geometry import LineString, Point, Polygon
            except ImportError as exc:
                raise ValueError("多边形围栏需要 Shapely") from exc
            polygon = Polygon(vertices)
            if not polygon.is_valid or polygon.area <= 0:
                raise ValueError("水平围栏多边形无效")
            self.polygon = polygon.buffer(-self.margin)
            if self.polygon.is_empty:
                raise ValueError("围栏余量超过多边形可用空间")
            self.point = Point
            self.line = LineString

    def _inside(self, point):
        return (all(lo + self.margin <= coord <= hi - self.margin
                    for coord, (lo, hi) in zip(point, self.bounds))
                and (self.polygon is None or self.polygon.covers(self.point(*point[:2]))))

    def _segment_inside(self, start, end):
        return self._inside(end) and (self.polygon is None or start[:2] == end[:2]
                                      or self.polygon.covers(self.line([start[:2], end[:2]])))

    def check(self, snap, request, now, desired, limits):
        if not snap.field_fresh(snap.position_ned, now, limits.stale_control_s):
            raise ControlError("guard_unavailable", "围栏需要新鲜的本地位置")
        here = snap.position_ned.value
        if not self._inside(here):
            raise ControlError("geofence_blocked", "当前位置不在围栏余量内")
        if desired is None:
            previous = tuple(here)
            for offset in request.path or []:
                target = tuple(a + b for a, b in zip(here, offset))
                if not self._segment_inside(previous, target):
                    raise ControlError("geofence_blocked", "计划路径超出围栏")
                previous = target
            return
        for vector in (desired, snap.velocity_ned.value):
            projected = tuple(p + v * .25 + math.copysign(v * v / (2 * limits.max_accel_mps2), v)
                              for p, v in zip(here, vector))
            if not self._segment_inside(tuple(here), projected):
                raise ControlError("geofence_blocked", "预测制动位置超出围栏")


class RangeGuard:
    def __init__(self, registry, sensor_id, parameters):
        self.registry = registry
        self.sensor_id = sensor_id
        self.clearance = parameters["clearance_m"]
        self._read_at = None
        self._entry = None
        if not math.isfinite(self.clearance) or self.clearance <= 0:
            raise ValueError("净空必须为正数")

    def check(self, snap, request, now, desired, limits, *, turning_reserve=0.0):
        if self._read_at != now:
            self._entry = self.registry.read(request.vehicle, self.sensor_id, self.sensor_id + "_guard")
            self._read_at = now
        entry = self._entry
        if entry["health"] != "OK" or not snap.field_fresh(snap.attitude, now, limits.stale_control_s):
            raise ControlError("guard_unavailable", "避障测距或姿态不可用")
        if desired is None:
            return
        yaw = snap.attitude.value[2]
        sectors = entry["summary"]["sectors"]
        for vector, reserve in ((desired, turning_reserve), (snap.velocity_ned.value, 0.0)):
            north, east, down = vector
            speed = math.hypot(north, east)
            if abs(down) > .25:
                raise ControlError("guard_coverage", "选定的避障源只验证水平净空")
            if speed < .05:
                continue
            heading = (math.degrees(math.atan2(east, north) - yaw) + 180) % 360 - 180
            if self.sensor_id == "front_depth" and abs(heading) > 35:
                raise ControlError("guard_coverage", "前视深度没有该方向的净空覆盖")
            ranges = [distance for left, right, distance in sectors if left <= heading <= right]
            stopping = speed * .25 + speed * speed / (2 * limits.max_accel_mps2) + reserve
            required = self.clearance + stopping
            if not ranges or min(ranges) < required:
                raise ControlError("obstacle_blocked", "运动方向没有足够的已测净空")
            if self.sensor_id == "lidar" and _swept_obstacle(sectors, heading, stopping, self.clearance):
                raise ControlError("obstacle_blocked", "制动路径两侧没有足够的已测净空")


def _swept_obstacle(sectors, heading, stopping, clearance):
    for left, right, distance in sectors:
        if distance >= stopping + clearance:
            continue
        midpoint = (left + right) / 2
        separation = max(0.0, abs(math.remainder(heading - midpoint, 360)) - (right - left) / 2)
        angle = math.radians(separation)
        along = distance * math.cos(angle)
        side = distance * math.sin(angle)
        if math.hypot(along - min(stopping, max(0.0, along)), side) < clearance:
            return True
    return False


class TrajectoryGuard:
    """Select a bounded, fully checked local detour while preserving the primary goal."""

    def __init__(self, providers, limits):
        self.providers = providers
        self.limits = limits
        self.range_guard = any(isinstance(provider, RangeGuard) for _, provider in providers)
        self.lidar = next((provider for _, provider in providers
                           if isinstance(provider, RangeGuard) and provider.sensor_id == "lidar"), None)
        self.turn_side = 0
        self.detour_heading = None
        self.detour_origin = None
        self.detour_distance = 0.0
        self.detour_anchor = None
        self.detour_since = None
        self.local_simulator = None

    def __call__(self, snap, request, now, desired, *, turning_reserve=0.0):
        if self.local_simulator is not None and not self.local_simulator(request.vehicle):
            raise ControlError("guard_unavailable", "本机 Gazebo 仿真会话已断开")
        for record, provider in self.providers:
            if not record.enabled:
                raise ControlError("guard_unavailable", f"{record.manifest.id} 已停用")
            if isinstance(provider, RangeGuard):
                provider.check(snap, request, now, desired, self.limits, turning_reserve=turning_reserve)
                calibration = CALIBRATION_ID if provider.sensor_id == "lidar" else DEPTH_CALIBRATION_ID
                if self.local_simulator is not None and provider._entry.get("calibration_id") != calibration:
                    raise ControlError("guard_unavailable", "当前测距来源与 Gazebo 仿真不匹配")
            else:
                provider.check(snap, request, now, desired, self.limits)

    def propose(self, snap, request, now, desired):
        north, east, down = desired
        here = snap.position_ned.value[:2]
        speed = math.hypot(north, east)
        # Start redirecting before acceleration-limited commands consume the braking margin.
        reserve = 1.5 * speed if self.lidar is not None else 0.0
        if self.detour_heading is not None:
            forward = (math.cos(self.detour_heading), math.sin(self.detour_heading))
            passed = sum((point - start) * axis for point, start, axis in zip(here, self.detour_origin, forward))
            if passed < self.detour_distance:
                return self._detour(snap, request, now, desired, reserve, self.detour_distance - passed)
            self.detour_heading = None
            self.turn_side = 0
        try:
            self(snap, request, now, desired, turning_reserve=reserve)
            self.turn_side = 0
            self.detour_anchor = None
            self.detour_since = None
            return desired
        except ControlError as exc:
            if not self.range_guard or exc.code not in ("obstacle_blocked", "guard_coverage"):
                raise
            if speed < .05 or abs(down) > .25:
                raise
        if self.lidar is not None:
            self.detour_heading = math.atan2(east, north)
            self.detour_origin = here
            yaw = snap.attitude.value[2]
            azimuth = math.remainder(math.degrees(self.detour_heading - yaw), 360)
            sectors = self.lidar._entry["summary"]["sectors"]
            obstacle = min((distance for left, right, distance in sectors if left <= azimuth <= right), default=3.0)
            self.detour_distance = min(5.0, max(2.0, obstacle + self.lidar.clearance))
        return self._detour(snap, request, now, desired, reserve, self.detour_distance)

    def _detour(self, snap, request, now, desired, reserve, forward_remaining):
        north, east, down = desired
        here = snap.position_ned.value[:2]
        if self.detour_anchor is None or math.dist(here, self.detour_anchor) >= .35:
            self.detour_anchor, self.detour_since = here, now
        elif now - self.detour_since >= 5:
            raise ControlError("detour_stalled", "绕行时没有足够位置进展，退出等待重新规划")
        speed = math.hypot(north, east)
        if speed < .05 or abs(down) > .25:
            raise ControlError("guard_coverage", "无法为当前运动生成水平绕行")
        heading = math.atan2(east, north)
        if self.lidar is not None:
            heading = self.detour_heading
            # Clear the obstacle on a parallel track before aiming back at the waypoint.
            forward = (speed * math.cos(heading), speed * math.sin(heading), down)
            try:
                self(snap, request, now, forward, turning_reserve=max(reserve, forward_remaining))
                return forward
            except ControlError as exc:
                if exc.code not in ("obstacle_blocked", "guard_coverage", "geofence_blocked"):
                    raise
        sides = (self.turn_side, -self.turn_side) if self.turn_side else (1, -1)
        feasible = []
        for offset in (15, 30, 45, 60, 75, 90):
            for side in sides:
                angle = heading + math.radians(side * offset)
                bounded = min(speed, .6)
                candidate = (bounded * math.cos(angle), bounded * math.sin(angle), down if self.lidar else 0.0)
                try:
                    self(snap, request, now, candidate, turning_reserve=reserve)
                except ControlError as exc:
                    if exc.code not in ("obstacle_blocked", "guard_coverage", "geofence_blocked"):
                        raise
                    continue
                if self.lidar is None:
                    self.turn_side = side
                    return candidate
                feasible.append((candidate, side))
        if feasible:
            yaw = snap.attitude.value[2]
            sectors = self.lidar._entry["summary"]["sectors"]
            obstacles = []
            for left, right, distance in sectors:
                angle = yaw + math.radians((left + right) / 2)
                obstacles.append((distance * math.cos(angle), distance * math.sin(angle)))
            goal = (north / speed, east / speed)
            if not any(side == self.turn_side for _, side in feasible):
                _, self.turn_side = min(
                    feasible, key=lambda option: potential(option[0][:2], goal, obstacles, self.lidar.clearance + 1),
                )
            lateral = (-math.sin(heading) * self.turn_side, math.cos(heading) * self.turn_side)
            candidate, _ = max(
                (option for option in feasible if option[1] == self.turn_side),
                key=lambda option: sum(component * axis for component, axis in zip(option[0][:2], lateral)),
            )
            return candidate
        raise ControlError("obstacle_blocked", "当前测距覆盖内没有可行绕行方向")
