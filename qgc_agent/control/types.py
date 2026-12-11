"""控制请求与结果的数据契约（schema_version=1）。"""

from __future__ import annotations

import math
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Optional, Tuple

from ..config import ControlLimits
from qgc_agent.perception.telemetry import VehicleKey

ALLOWED_KINDS = {"velocity", "acceleration", "hold", "land", "trajectory",
                 "takeoff", "rtl", "goto", "arm", "disarm"}
ALLOWED_FRAMES = {"LOCAL_NED", "BODY_NED"}
ALLOWED_SOURCES = {"ui", "ai", "skill", "mcp", "cli", "test"}
_REQUEST_FIELDS = {
    "request_id", "source", "vehicle", "kind", "frame", "vector", "duration_s", "policy",
    "path", "speed_mps", "tolerance_m",
    "latitude_deg", "longitude_deg", "altitude_m",
}


class ControlError(ValueError):
    """带稳定错误码的控制错误。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message}


def _finite_vector(vector: Any) -> Optional[Tuple[float, float, float]]:
    if not isinstance(vector, (list, tuple)) or len(vector) != 3:
        return None
    values = []
    for item in vector:
        try:
            value = float(item)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(value):
            return None
        values.append(value)
    return values[0], values[1], values[2]


@dataclass
class ControlRequest:
    vehicle: VehicleKey
    kind: str
    source: str = "ui"
    frame: str = "LOCAL_NED"
    vector: Optional[Tuple[float, float, float]] = None
    duration_s: Optional[float] = None
    policy: Dict[str, Any] = field(default_factory=dict)
    path: Optional[list] = None
    speed_mps: Optional[float] = None
    tolerance_m: Optional[float] = None
    latitude_deg: Optional[float] = None
    longitude_deg: Optional[float] = None
    altitude_m: Optional[float] = None
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    @classmethod
    def from_dict(
        cls,
        data: Dict[str, Any],
        default_source: str = "ai",
        vehicle: Optional[VehicleKey] = None,
    ) -> "ControlRequest":
        """严格解析外部（AI/MCP）输入；未知字段直接拒绝。"""
        if not isinstance(data, dict):
            raise ControlError("invalid_request", "请求必须是对象")
        unknown = set(data) - _REQUEST_FIELDS
        if unknown:
            raise ControlError("invalid_request", f"未知字段：{sorted(unknown)}")
        veh = vehicle
        if "vehicle" in data and data["vehicle"] is not None:
            v = data["vehicle"]
            if not isinstance(v, dict):
                raise ControlError("invalid_request", "vehicle 必须是对象")
            unknown_v = set(v) - {"link_id", "sysid", "compid"}
            if unknown_v:
                raise ControlError("invalid_request", f"vehicle 含未知字段：{sorted(unknown_v)}")
            try:
                veh = VehicleKey(
                    str(v.get("link_id", "")), int(v["sysid"]), int(v["compid"])
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise ControlError("invalid_request", f"vehicle 身份不完整：{exc}") from exc
        if veh is None:
            raise ControlError("invalid_request", "缺少目标飞行器")
        if veh.link_id != "primary" and not veh.link_id:
            raise ControlError("invalid_request", "link_id 不能为空")
        request = cls(
            vehicle=veh,
            kind=str(data.get("kind", "")),
            source=str(data.get("source", default_source)),
            frame=str(data.get("frame", "LOCAL_NED")),
            vector=_finite_vector(data.get("vector")) if "vector" in data else None,
            duration_s=data.get("duration_s"),
            policy=dict(data.get("policy") or {}),
            path=data.get("path"),
            speed_mps=data.get("speed_mps"),
            tolerance_m=data.get("tolerance_m"),
            latitude_deg=data.get("latitude_deg"),
            longitude_deg=data.get("longitude_deg"),
            altitude_m=data.get("altitude_m"),
            request_id=str(data.get("request_id") or uuid.uuid4().hex),
        )
        return request

    # ------------------------------------------------------------------ 校验
    def validate(self, limits: ControlLimits) -> None:
        if self.kind not in ALLOWED_KINDS:
            raise ControlError("invalid_request", f"不支持的动作类型：{self.kind!r}")
        if self.source not in ALLOWED_SOURCES:
            raise ControlError("invalid_request", f"未知来源：{self.source!r}")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", str(self.request_id)):
            raise ControlError("invalid_request", "request_id 不合法")
        if self.kind in ("velocity", "acceleration"):
            if self.frame not in ALLOWED_FRAMES:
                raise ControlError("invalid_request", f"不支持的坐标系：{self.frame!r}")
            if self.vector is None:
                raise ControlError("invalid_request", "速度/加速度动作必须提供 vector")
            if len(self.vector) != 3 or not all(
                isinstance(v, (int, float)) and math.isfinite(float(v)) for v in self.vector
            ):
                raise ControlError("invalid_request", "vector 必须是 3 个有限数值")
            magnitude = math.sqrt(sum(v * v for v in self.vector))
            limit = (
                limits.max_speed_mps if self.kind == "velocity" else limits.max_accel_mps2
            )
            if magnitude > limit + 1e-9:
                raise ControlError(
                    "invalid_request",
                    f"{self.kind} 范数 {magnitude:.3f} 超过上限 {limit:.3f}",
                )
        else:
            if self.vector is not None:
                raise ControlError("invalid_request", f"{self.kind} 不接受 vector")
        if self.kind == "trajectory":
            if self.frame != "LOCAL_NED":
                raise ControlError("invalid_request", "trajectory 仅支持 LOCAL_NED")
            if not isinstance(self.path, list) or not 1 <= len(self.path) <= 64:
                raise ControlError("invalid_request", "path 必须包含 1..64 个相对航点")
            points = []
            length = 0.0
            previous = (0.0, 0.0, 0.0)
            for raw in self.path:
                point = _finite_vector(raw)
                if point is None or any(abs(axis) > 25 for axis in point):
                    raise ControlError("invalid_request", "航点必须是 LOCAL_NED 米坐标，各轴范围 ±25 m")
                length += math.dist(previous, point)
                points.append(point)
                previous = point
            if length < 0.25 or length > 100:
                raise ControlError("invalid_request", "路径总长须在 0.25..100 m")
            try:
                speed = float(self.speed_mps if self.speed_mps is not None else 1.5)
                tolerance = float(self.tolerance_m if self.tolerance_m is not None else 0.75)
            except (TypeError, ValueError) as exc:
                raise ControlError("invalid_request", "速度与容差必须是数字") from exc
            if not math.isfinite(speed) or not 0.2 <= speed <= min(2.0, limits.max_speed_mps):
                raise ControlError("invalid_request", "路径速度须在 0.2..2.0 m/s 且不超过控制上限")
            if not math.isfinite(tolerance) or not 0.2 <= tolerance <= 1.0:
                raise ControlError("invalid_request", "路径容差须在 0.2..1.0 m")
            self.path, self.speed_mps, self.tolerance_m = points, speed, tolerance
        elif self.path is not None or self.speed_mps is not None or self.tolerance_m is not None:
            raise ControlError("invalid_request", "仅 trajectory 接受 path/speed_mps/tolerance_m")
        if self.kind in ("land", "takeoff", "rtl", "goto", "arm", "disarm"):
            if self.duration_s is not None:
                raise ControlError("invalid_request", f"{self.kind} 不接受 duration_s")
            if self.kind == "takeoff":
                try:
                    altitude = float(self.altitude_m if self.altitude_m is not None else 5.0)
                except (TypeError, ValueError) as exc:
                    raise ControlError("invalid_request", "起飞高度必须是数字") from exc
                if not math.isfinite(altitude) or not 1.0 <= altitude <= 30.0:
                    raise ControlError("invalid_request", "起飞高度须在 1..30 m")
                self.altitude_m = altitude
                self.latitude_deg = self.longitude_deg = None
            elif self.kind == "rtl":
                if any(v is not None for v in (self.altitude_m, self.latitude_deg, self.longitude_deg)):
                    raise ControlError("invalid_request", "rtl 不接受坐标或高度参数")
            elif self.kind in ("arm", "disarm"):
                if any(v is not None for v in (self.altitude_m, self.latitude_deg, self.longitude_deg)):
                    raise ControlError("invalid_request", f"{self.kind} 不接受坐标或高度参数")
            elif self.kind == "goto":
                if self.frame != "GLOBAL_RELATIVE_ALT":
                    raise ControlError("invalid_request", "goto 仅支持 GLOBAL_RELATIVE_ALT")
                try:
                    lat = float(self.latitude_deg)
                    lon = float(self.longitude_deg)
                    alt = float(self.altitude_m if self.altitude_m is not None else 10.0)
                except (TypeError, ValueError) as exc:
                    raise ControlError("invalid_request", "goto 需要有效纬度、经度和高度") from exc
                if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
                    raise ControlError("invalid_request", "经纬度超出范围")
                if not math.isfinite(alt) or not 0.0 <= alt <= 100.0:
                    raise ControlError("invalid_request", "目标高度须在 0..100 m")
                self.latitude_deg, self.longitude_deg, self.altitude_m = lat, lon, alt
            else:
                if any(v is not None for v in (self.altitude_m, self.latitude_deg, self.longitude_deg)):
                    raise ControlError("invalid_request", "land 不接受坐标或高度参数")
        else:
            duration = 5.0 if self.duration_s is None and self.kind == "hold" else self.duration_s
            try:
                duration = float(duration)
            except (TypeError, ValueError):
                raise ControlError("invalid_request", "duration_s 必须是数字")
            if not math.isfinite(duration) or duration <= 0:
                raise ControlError("invalid_request", "duration_s 必须大于 0")
            maximum = limits.max_plan_duration_s if self.kind == "trajectory" else limits.max_duration_s
            if duration > maximum + 1e-9:
                raise ControlError(
                    "invalid_request",
                    f"duration_s {duration:.2f} 超过上限 {maximum:.2f}",
                )
            self.duration_s = duration
        if not isinstance(self.policy, dict):
            raise ControlError("invalid_request", "policy 必须是对象")
        if "yaw_poi" in self.policy:
            poi = _finite_vector(self.policy["yaw_poi"])
            if self.kind != "trajectory" or poi is None or any(abs(axis) > 1000 for axis in poi):
                raise ControlError("invalid_request", "yaw_poi 需要轨迹及有限的本地 NED 兴趣点")
        if "lookahead_m" in self.policy:
            lookahead = self.policy["lookahead_m"]
            if (self.kind != "trajectory" or type(lookahead) not in (int, float)
                    or not .25 <= lookahead <= 3):
                raise ControlError("invalid_request", "轨迹前视距离须在 0.25 至 3 米")

    def to_dict(self) -> dict:
        return {
            "schema_version": 1,
            "request_id": self.request_id,
            "source": self.source,
            "vehicle": self.vehicle.to_dict(),
            "kind": self.kind,
            "frame": self.frame,
            "vector": list(self.vector) if self.vector is not None else None,
            "duration_s": self.duration_s,
            "policy": dict(self.policy),
            "path": [list(point) for point in self.path] if self.path is not None else None,
            "speed_mps": self.speed_mps,
            "tolerance_m": self.tolerance_m,
            "latitude_deg": self.latitude_deg,
            "longitude_deg": self.longitude_deg,
            "altitude_m": self.altitude_m,
        }


@dataclass
class ActionResult:
    action_id: str
    request_id: str
    source: str
    vehicle: Dict[str, Any]
    kind: str
    state: str = "queued"
    reason_code: str = ""
    message: str = ""
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    started_monotonic: Optional[float] = None
    finished_monotonic: Optional[float] = None
    ack_command: Optional[int] = None
    ack_result: Optional[int] = None
    mode: str = ""
    progress: float = 0.0
    capabilities: list = field(default_factory=list)
    stop_confirmed: bool = False
    landed_confirmed: bool = False
    trajectory_samples: list = field(default_factory=list)
    trajectory_quality: Optional[dict] = None

    @property
    def terminal(self) -> bool:
        return self.state in ("completed", "cancelled", "preempted", "failed")

    def to_dict(self) -> dict:
        data = asdict(self)
        data["schema_version"] = 1
        data["terminal"] = self.terminal
        return data
