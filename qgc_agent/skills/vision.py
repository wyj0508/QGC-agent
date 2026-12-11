"""Vision tasks consume calibrated detections supplied by a perception process."""

import math
import time

from .navigation import Survey
from ..perception.bridges.gazebo_classic import DOWN_RGB_CALIBRATION_ID


def marker_handoff_height(parameters):
    return 1.1 if parameters["calibration_id"] == DOWN_RGB_CALIBRATION_ID else .8


def selected_detection(snapshot, sensor_id, parameters, kind):
    for frame in (snapshot.get("sensors") or {}).get("inputs", []):
        if frame["id"] != sensor_id or frame["health"] != "OK":
            continue
        if frame.get("calibration_id") != parameters["calibration_id"]:
            continue
        for target in frame["summary"]["detections"]:
            if (target["id"] == parameters["target_id"] and target["kind"] == kind
                    and target["confidence"] >= parameters["min_confidence"]):
                return {**target, "sample_time": frame["sample_time"],
                        "calibration_id": frame["calibration_id"], "frame_id": "LOCAL_NED"}
    return None


def landing_detection(snapshot, parameters):
    marker = selected_detection(snapshot, "down_rgb", parameters, "aruco")
    if (marker and "position_ned" in marker and "marker_size_m" in marker
            and abs(marker["marker_size_m"] - parameters["marker_size_m"]) <= .005):
        return marker
    return None


class Search(Survey):
    def on_start(self, context):
        super().on_start(context)
        if not self.parameters["calibration_id"] or not self.parameters["target_id"]:
            raise ValueError("需要目标 ID 和相机标定标识")
        self.target_kind = self.parameters.get("target_kind", "object")
        if self.target_kind not in ("aruco", "object"):
            raise ValueError("target_kind 须为 object 或 aruco")

    def tick(self, snapshot, dt):
        target = selected_detection(snapshot, "front_rgb", self.parameters, self.target_kind)
        if target and "position_ned" in target:
            if self.remaining is None:
                self.route(snapshot["position_ned"]["value"])
            north, east, _ = target["position_ned"]
            if self.bounds[0][0] <= north <= self.bounds[1][0] and self.bounds[0][1] <= east <= self.bounds[1][1]:
                return {"done": True, "result": {"found": True, "target": target}}
        result = super().tick(snapshot, dt)
        if result and result.get("done"):
            result["result"]["found"] = False
        return result


class Follow:
    def on_start(self, context):
        self.parameters = context["parameters"]
        self.target_kind = self.parameters.get("target_kind", "object")
        if self.target_kind not in ("aruco", "object"):
            raise ValueError("target_kind 须为 object 或 aruco")
        self.duration = self.parameters["duration_s"]
        self.distance = self.parameters["distance_m"]
        self.speed = min(self.parameters["control_max_speed_mps"], .75)
        if not 1 <= self.duration <= 30 or not 2 <= self.distance <= 15 or self.speed < .2:
            raise ValueError("跟随时长、间距或限速超出支持范围")
        if not self.parameters["calibration_id"] or not self.parameters["target_id"]:
            raise ValueError("需要目标 ID 和相机标定标识")
        self.started = None

    def tick(self, snapshot, dt):
        now = time.monotonic()
        if self.started is None:
            self.started = now
        remaining = self.duration - (now - self.started)
        target = selected_detection(snapshot, "front_rgb", self.parameters, self.target_kind)
        if not target or "distance_m" not in target or "position_ned" not in target:
            raise ValueError("指定目标丢失或缺少经标定的距离与位置")
        if remaining < 4:
            return {"done": True, "result": {"target": target, "target_distance_m": self.distance,
                                              "last_distance_m": target["distance_m"]}}
        here = snapshot["position_ned"]["value"]
        north, east = [target["position_ned"][i] - here[i] for i in range(2)]
        horizontal = math.hypot(north, east)
        if horizontal < .1:
            raise ValueError("目标水平方位不可用")
        error = target["distance_m"] - self.distance
        if abs(error) < .5:
            return None
        travel = math.copysign(min(abs(error), .75), error)
        return {"kind": "trajectory", "path": [[north * travel / horizontal, east * travel / horizontal, 0]],
                "speed_mps": self.speed, "tolerance_m": .25, "duration_s": min(4, remaining)}


class MarkerApproach:
    def on_start(self, context):
        self.parameters = context["parameters"]
        self.ticks = 0
        self.landing = False
        self.lock_sent = False
        self.last_target = None
        if (not self.parameters["calibration_id"] or not self.parameters["target_id"].isdigit()
                or not .02 <= self.parameters["marker_size_m"] <= 2
                or self.parameters["control_max_speed_mps"] < .2):
            raise ValueError("需要 ArUco ID、合理的标记尺寸和有效相机标定")

    def tick(self, snapshot, dt):
        if self.landing:
            if self.parameters["disarm_on_land"] and snapshot.get("armed") and not self.lock_sent:
                landed = (snapshot.get("previous_action") or {}).get("landed_confirmed")
                if not landed:
                    raise ValueError("上锁前没有收到落地确认")
                self.lock_sent = True
                return {"kind": "disarm"}
            return {"done": True, "result": {"landed_confirmed": True, "target": self.last_target}}
        marker = landing_detection(snapshot, self.parameters)
        if not marker:
            raise ValueError("没有检测到指定尺寸的 ArUco 标记")
        self.last_target = marker
        here = snapshot["position_ned"]["value"]
        north, east, height = [marker["position_ned"][i] - here[i] for i in range(3)]
        horizontal = math.hypot(north, east)
        if not .1 <= height <= 10:
            raise ValueError("标记不在可靠的下视降落范围内")
        self.ticks += 1
        if self.ticks > 40:
            raise ValueError("对中与下降未在有界步骤内完成")
        handoff_height = marker_handoff_height(self.parameters)
        if horizontal <= .25 and height <= handoff_height:
            self.landing = True
            return {"kind": "land"}
        if horizontal > .25:
            scale = min(1, .75 / horizontal)
            offset = [north * scale, east * scale, 0]
        else:
            floor = .85 if handoff_height > .8 else .2
            offset = [0, 0, min(.65, height - floor)]
        return {"kind": "trajectory", "path": [offset], "speed_mps": .2,
                "duration_s": 10, "tolerance_m": .2}
