"""Per-vehicle sensor summaries exchanged with external perception workers."""

from __future__ import annotations

from collections import deque
from copy import deepcopy
import json
import math
from threading import RLock

from qgc_agent.control import ControlError
from ..coordinates import local_position, orientation_wxyz
from .profiles import PROFILES, TELEMETRY_FIELDS

RECENT_FRAME_LIMIT = 64

def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _vector(value, size):
    return isinstance(value, list) and len(value) == size and all(map(_number, value))


class SensorRegistry:
    def __init__(self, clock, telemetry):
        self.clock = clock
        self.telemetry = telemetry
        self._lock = RLock()
        self._frames = {}
        self._recent_refs = {}
        self._telemetry_frames = {}
        self._consumption = {}

    def ingest(self, vehicle, sensor_id, data):
        profile = PROFILES.get(sensor_id)
        if profile is None or sensor_id in TELEMETRY_FIELDS:
            raise ControlError("invalid_sensor", "外部源不在注册表中")
        now = self.clock()
        sample, sequence = data.get("sample_time"), data.get("sequence")
        if (data.get("clock_domain") != "host_monotonic" or not _number(sample)
                or not 0 < sample <= now or type(sequence) is not int or sequence < 0):
            raise ControlError("invalid_sensor_time", "需要已映射到本机单调时钟的采样时间和有效序号")
        if now - sample >= profile.stale_s:
            raise ControlError("stale_sensor_frame", "采样时间已经过期")
        if not all(isinstance(data.get(key), str) and 0 < len(data[key]) <= 256
                   for key in ("calibration_id", "raw_ref")):
            raise ControlError("invalid_sensor", "需要标定标识和原始样本引用")
        summary = self._normalize(sensor_id, profile, data)
        with self._lock:
            key = vehicle, sensor_id
            prior = self._frames.get(key)
            now = self.clock()
            if now - sample >= profile.stale_s:
                raise ControlError("stale_sensor_frame", "摘要处理期间采样已经过期")
            recent = self._recent_refs.get(key)
            if (prior and (sample <= prior["sample_time"] or sequence == prior["sequence"])) or (
                    recent is not None and data["raw_ref"] in recent):
                raise ControlError("duplicate_sensor_frame", "重复或乱序采样")
            self._frames[key] = {
                "sample_time": sample, "sequence": sequence, "receive_monotonic": now,
                "calibration_id": data["calibration_id"], "raw_ref": data["raw_ref"],
                "summary": summary, "rate_hz": self._rate(sample, prior),
                "quality": data.get("quality", 1),
            }
            if recent is None:
                recent = self._recent_refs[key] = deque(maxlen=RECENT_FRAME_LIMIT)
            recent.append(data["raw_ref"])
            return self._describe(vehicle, sensor_id, now, None)

    @staticmethod
    def _rate(sample, prior):
        if prior and sample > prior["sample_time"]:
            return round(1 / (sample - prior["sample_time"]), 2)
        return None

    @staticmethod
    def _normalize(sensor_id, profile, data):
        frame, unit = data.get("frame_id"), data.get("unit")
        summary = data.get("summary")
        quality = data.get("quality", 1)
        if (not isinstance(summary, dict) or not _number(quality) or not 0 <= quality <= 1):
            raise ControlError("invalid_sensor", "摘要或质量无效")
        if frame != profile.frame and not (sensor_id in ("vio", "lio") and frame == "LOCAL_ENU"):
            raise ControlError("invalid_sensor_frame", "缺少该坐标系的转换")
        if unit != profile.unit and not (unit == "cm" and profile.unit == "m"):
            raise ControlError("invalid_sensor_unit", "缺少该量纲的转换")
        scale = .01 if unit == "cm" else 1
        if sensor_id in ("vio", "lio"):
            point = summary.get("position")
            if not _vector(point, 3) or not isinstance(summary.get("origin_id"), str) or not summary["origin_id"]:
                raise ControlError("invalid_sensor", "外部定位需要位置和参考原点")
            normalized = {"position": local_position(point, frame, unit), "origin_id": summary["origin_id"]}
            if "orientation_wxyz" in summary:
                orientation = summary["orientation_wxyz"]
                if not _vector(orientation, 4):
                    raise ControlError("invalid_sensor", "需要四个有限的姿态分量")
                try:
                    normalized["orientation_wxyz"] = orientation_wxyz(orientation, frame)
                except ValueError as exc:
                    raise ControlError("invalid_sensor", str(exc)) from exc
            return normalized
        if sensor_id == "imu":
            angular = summary.get("angular_velocity_rad_s")
            acceleration = summary.get("acceleration_m_s2")
            if not _vector(angular, 3) or not _vector(acceleration, 3):
                raise ControlError("invalid_sensor", "IMU 需要三轴角速度及加速度")
            return {"angular_velocity_rad_s": list(angular),
                    "acceleration_m_s2": list(acceleration)}
        if sensor_id == "optical_flow":
            flow = summary.get("integrated_flow_rad")
            duration = summary.get("integration_s")
            if not _vector(flow, 2) or not _number(duration) or duration <= 0:
                raise ControlError("invalid_sensor", "光流需要两轴积分值和正积分时长")
            return {"integrated_flow_rad": list(flow), "integration_s": duration}
        if sensor_id == "ground_range":
            distance = summary.get("distance")
            if not _number(distance) or distance <= 0:
                raise ControlError("invalid_sensor", "测距需要正距离")
            return {"distance_m": distance * scale}
        if sensor_id in ("lidar", "front_depth"):
            sectors = summary.get("sectors")
            if (not isinstance(sectors, list) or not 1 <= len(sectors) <= 72
                    or any(not _vector(sector, 3) or not -180 <= sector[0] < sector[1] <= 180
                           or sector[2] <= 0 for sector in sectors)):
                raise ControlError("invalid_sensor", "距离摘要需要有界方位扇区和最小距离")
            return {"sectors": [[left, right, distance * scale] for left, right, distance in sectors]}
        # 图像处理留在独立进程，这条接口仅接收目标检测元数据。
        detections = summary.get("detections")
        if not isinstance(detections, list) or len(detections) > 32:
            raise ControlError("invalid_sensor", "图像摘要需要有界检测列表")
        allowed = {"id", "kind", "confidence", "center", "position_ned", "distance_m", "marker_size_m"}
        for item in detections:
            if (not isinstance(item, dict) or set(item) - allowed or not isinstance(item.get("id"), str)
                    or not 0 < len(item["id"]) <= 80 or item.get("kind") not in ("object", "aruco")
                    or not _number(item.get("confidence")) or not 0 <= item["confidence"] <= 1
                    or not _vector(item.get("center"), 2) or not all(0 <= coord <= 1 for coord in item["center"])
                    or ("position_ned" in item and not _vector(item["position_ned"], 3))
                    or any(key in item and (not _number(item[key]) or item[key] <= 0)
                           for key in ("distance_m", "marker_size_m"))):
                raise ControlError("invalid_sensor", "检测元数据不合法")
        if len(json.dumps(detections, ensure_ascii=False)) > 16384:
            raise ControlError("invalid_sensor", "图像摘要超过大小限制")
        return {"detections": deepcopy(detections)}

    def _describe(self, vehicle, sensor_id, now, snapshot):
        profile = PROFILES[sensor_id]
        key = vehicle, sensor_id
        if sensor_id in TELEMETRY_FIELDS:
            value = getattr(snapshot, TELEMETRY_FIELDS[sensor_id], None)
            prior = self._telemetry_frames.get(key)
            frame = prior
            if value is not None and (prior is None or value.updated > prior["sample_time"]):
                frame = {"sample_time": value.updated, "receive_monotonic": value.updated,
                         "rate_hz": self._rate(value.updated, prior), "summary": value.value,
                         "raw_ref": value.raw_ref, "source": value.source, "quality": 1}
                self._telemetry_frames[key] = frame
        else:
            frame = self._frames.get(key)
        age = max(0, now - frame["sample_time"]) if frame else None
        if age is None:
            health, reason = "OFFLINE", "never_received"
        elif age >= profile.stale_s * 5:
            health, reason = "OFFLINE", "stream_timeout"
        elif age >= profile.stale_s:
            health, reason = "STALE", "sample_expired"
        elif frame["quality"] < .8:
            health, reason = "DEGRADED", "low_quality"
        else:
            health, reason = "OK", "fresh"
        return {"id": sensor_id, "health": health, "reason": reason,
                "stale_after_s": profile.stale_s, "offline_after_s": profile.stale_s * 5,
                "age_s": age, "frame_id": profile.frame,
                "unit": profile.unit, "capabilities": [profile.capability] if health == "OK" else [],
                **deepcopy(frame or {})}

    def snapshot(self, vehicle, consumer=None):
        _, _, report = self.snapshot_with_telemetry(vehicle, consumer)
        return report

    def snapshot_with_telemetry(self, vehicle, consumer=None):
        """Read the sensor summaries and the underlying vehicle snapshot together."""
        with self._lock:
            snapshot = self.telemetry.snapshot(vehicle)
            now = self.clock()
            frames = [self._describe(vehicle, sensor_id, now, snapshot) for sensor_id in PROFILES]
            if consumer:
                for frame in frames:
                    self._record_read(vehicle, frame, consumer, now)
        return now, snapshot, {"inputs": frames, "consumer": consumer, "wind_speed_mps": None}

    def _record_read(self, vehicle, frame, consumer, now):
        key = vehicle, frame["id"]
        consumers = self._consumption.setdefault(key, {})
        consumers[consumer] = {"read_at": now, "sample_time": frame.get("sample_time"),
                               "health": frame["health"]}
        frame["consumption"] = deepcopy(consumers)

    def read(self, vehicle, sensor_id, consumer):
        if not isinstance(sensor_id, str) or sensor_id not in PROFILES:
            raise ControlError("invalid_sensor", "传感器 ID 未注册")
        with self._lock:
            snapshot = self.telemetry.snapshot(vehicle) if sensor_id in TELEMETRY_FIELDS else None
            now = self.clock()
            frame = self._describe(vehicle, sensor_id, now, snapshot)
            self._record_read(vehicle, frame, consumer, now)
            return frame
