"""Explicit, bounded local NED route generators shared by motion skills."""

import json
import math


def point(value, size):
    if (not isinstance(value, list) or len(value) != size
            or any(type(axis) not in (int, float) or not math.isfinite(axis) or abs(axis) > 1000
                   for axis in value)):
        raise ValueError("坐标须为有限的本地米坐标")
    return tuple(value)


class RouteSkill:
    def on_start(self, context):
        self.parameters = context["parameters"]
        self.speed = self.parameters["speed_mps"]
        self.duration = self.parameters["control_max_duration_s"]
        if not .2 <= self.speed <= min(2, self.parameters["control_max_speed_mps"]):
            raise ValueError("路径速度超过控制范围")
        self.remaining = None
        self.reached = 0
        self.confirmed_waypoints = 0
        self.route_points = []
        self.segments = 0
        self.yaw_poi = None
        self.details = {}

    def route(self, initial):
        raise NotImplementedError

    def tick(self, snapshot, dt):
        position = snapshot.get("position_ned")
        if not position or not position["fresh"]:
            raise ValueError("路径需要新鲜本地位置")
        here = point(position["value"], 3)
        source = self.parameters.get("position_source", "fc")
        if source != "fc":
            origin = self.parameters.get("pose_origin_id", "")
            inputs = (snapshot.get("sensors") or {}).get("inputs", [])
            estimate = next((item["summary"] for item in inputs
                             if item["id"] == source and item["health"] == "OK"), None)
            if (not origin or estimate is None or estimate["origin_id"] != origin
                    or math.dist(here, estimate["position"]) > .5):
                raise ValueError("外部定位未就绪或与飞控本地位置不连续")
            here = point(estimate["position"], 3)
        if self.remaining is None:
            self.remaining = list(self.route(here))
            self.route_points = list(self.remaining)
            resume = self.parameters.get("resume_waypoints", 0)
            if type(resume) is not int or not 0 <= resume <= len(self.remaining):
                raise ValueError("区域检查点航点索引无效")
            self.remaining = self.remaining[resume:]
            self.reached = resume
        while self.remaining and math.dist(here, self.remaining[0]) < .5:
            self.remaining.pop(0)
            self.reached += 1
        self.confirmed_waypoints = self.reached
        if not self.remaining:
            return {"done": True, "result": {
                "waypoints_reached": self.reached, "control_segments": self.segments, **self.details,
            }}
        if self.segments >= 128:
            raise ValueError("路径分段数超过上限")
        # Leave time inside each bounded control action for a slower local detour.
        progress_share = .4 if self.parameters.get("require_avoidance") else .65
        budget = min(20, self.speed * (self.duration - 5) * progress_share)
        if budget < .5:
            raise ValueError("当前限额无法容纳一个有界分段")
        path = []
        previous = here
        for target in self.remaining:
            distance = math.dist(previous, target)
            if distance > budget:
                if not path:
                    path.append(tuple((target[i] - here[i]) * budget / distance for i in range(3)))
                break
            path.append(tuple(target[i] - here[i] for i in range(3)))
            budget -= distance
            previous = target
            if budget < .5 or len(path) == 16:
                break
        if len(path) > 1:
            self.remaining = self.remaining[len(path) - 1:]
            self.reached += len(path) - 1
        self.segments += 1
        policy = {}
        if self.yaw_poi is not None:
            policy["yaw_poi"] = self.yaw_poi
        if "lookahead_m" in self.parameters:
            policy["lookahead_m"] = self.parameters["lookahead_m"]
        return {"kind": "trajectory", "path": path, "frame": "LOCAL_NED",
                "speed_mps": self.speed, "duration_s": self.duration, "tolerance_m": .3,
                "policy": policy}

    def checkpoint(self):
        index = self.confirmed_waypoints
        return {"waypoints": index, "total_waypoints": len(self.route_points),
                "last_waypoint_ned": self.route_points[index - 1] if index else None,
                "next_waypoint_ned": self.route_points[index] if index < len(self.route_points) else None}


class Cruise(RouteSkill):
    def route(self, initial):
        coordinates = json.loads(self.parameters["waypoints_ned"])
        if not isinstance(coordinates, list) or not 1 <= len(coordinates) <= 64:
            raise ValueError("巡航须提供 1 至 64 个航点")
        return [point(coordinate, 3) for coordinate in coordinates]


class Orbit(RouteSkill):
    def route(self, initial):
        north, east = point(json.loads(self.parameters["poi_ne"]), 2)
        radius = self.parameters["radius_m"]
        laps = self.parameters.get("laps", 1)
        if not 1 <= radius <= 12 or type(laps) is not int or not 1 <= laps <= 3:
            raise ValueError("环绕半径须在 1 至 12 米，圈数须为 1 至 3 的整数")
        self.yaw_poi = [north, east, initial[2]]
        start = math.atan2(initial[1] - east, initial[0] - north)
        return [(north + radius * math.cos(start + 2 * math.pi * index / 32),
                 east + radius * math.sin(start + 2 * math.pi * index / 32), initial[2])
                for index in range(32 * laps + 1)]


class Survey(RouteSkill):
    def on_start(self, context):
        super().on_start(context)
        self.grid_route = None
        planner = self.parameters.get("planner", "lanes")
        if planner not in ("lanes", "grid_sweep"):
            raise ValueError("覆盖规划器须为 lanes 或 grid_sweep")
        if planner == "grid_sweep":
            from ..algorithms.coverage import grid_sweep

            corners, spacing = self._region()
            self.grid_route = grid_sweep(corners, spacing)

    def _region(self):
        bounds = json.loads(self.parameters["region_ne"])
        if not isinstance(bounds, list) or len(bounds) != 2:
            raise ValueError("测区需要两个 N/E 对角点")
        n0, e0 = point(bounds[0], 2)
        n1, e1 = point(bounds[1], 2)
        spacing = self.parameters["spacing_m"]
        if not (n0 < n1 and e0 < e1 and .5 <= spacing <= 20):
            raise ValueError("测区范围或航带间距无效")
        return ((n0, e0), (n1, e1)), spacing

    def tick(self, snapshot, dt):
        previous = snapshot.get("previous_action")
        if previous and getattr(self, "coverage_points", None):
            radius = self.parameters["footprint_width_m"] / 2
            rows, columns, dn, de = self.coverage_grid
            n0, e0 = self.bounds[0]
            for sample in previous.get("trajectory_samples", []):
                north, east, _ = sample["position_ned"]
                top = max(0, math.floor((north - radius - n0) / dn))
                bottom = min(rows - 1, math.floor((north + radius - n0) / dn))
                left = max(0, math.floor((east - radius - e0) / de))
                right = min(columns - 1, math.floor((east + radius - e0) / de))
                for row in range(top, bottom + 1):
                    for column in range(left, right + 1):
                        index = row * columns + column
                        if math.dist((north, east), self.coverage_points[index]) <= radius:
                            self.uncovered.discard(index)
            self.details["estimated_coverage_fraction"] = 1 - len(self.uncovered) / len(self.coverage_points)
        return super().tick(snapshot, dt)

    def route(self, initial):
        self.bounds, spacing = self._region()
        (n0, e0), (n1, e1) = self.bounds
        lane_count = math.ceil((e1 - e0) / spacing)
        if lane_count > 32:
            raise ValueError("测区需要超过 32 条航带")
        step = (e1 - e0) / lane_count
        self.details = {"planned_lane_count": lane_count, "lane_spacing_m": step}
        footprint = self.parameters.get("footprint_width_m", 0)
        if footprint:
            if not .25 <= footprint <= 20:
                raise ValueError("观测足迹宽度须在 0.25 至 20 米")
            rows = max(1, min(64, math.ceil(2 * (n1 - n0) / footprint)))
            columns = max(1, min(64, math.ceil(2 * (e1 - e0) / footprint)))
            self.coverage_grid = rows, columns, (n1 - n0) / rows, (e1 - e0) / columns
            self.coverage_points = [
                (n0 + (row + .5) * (n1 - n0) / rows, e0 + (col + .5) * (e1 - e0) / columns)
                for row in range(rows) for col in range(columns)
            ]
            self.uncovered = set(range(len(self.coverage_points)))
            self.details.update(footprint_width_m=footprint, estimated_coverage_fraction=0.0)
        if self.grid_route is not None:
            self.details.pop("planned_lane_count", None)
            self.details.update(planner="grid_sweep", planned_grid_points=len(self.grid_route))
            return [(north, east, initial[2]) for north, east in self.grid_route]
        route = []
        for lane in range(lane_count):
            east = e0 + (lane + .5) * step
            first, last = (n1, n0) if lane % 2 else (n0, n1)
            route.extend(((first, east, initial[2]), (last, east, initial[2])))
        return route
