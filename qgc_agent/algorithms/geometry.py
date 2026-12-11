"""受限中文几何指令 → 相对 LOCAL_NED 水平路径。仅供演示。"""

from __future__ import annotations

import math
import re

from qgc_agent.config import ControlLimits
from qgc_agent.control.types import ControlError, ControlRequest
from qgc_agent.perception.telemetry import VehicleKey


def plan_geometry(instruction: str, limits: ControlLimits | None = None) -> dict:
    if not isinstance(instruction, str) or len(instruction) > 256:
        raise ControlError("invalid_geometry", "几何指令必须是短文本")
    phrase = re.sub(r"\s+", "", instruction.lower())
    direction = "counterclockwise" if "逆时针" in phrase else "clockwise"
    if "顺时针" in phrase and "逆时针" in phrase:
        raise ControlError("invalid_geometry", "不能同时指定顺时针和逆时针")
    phrase = phrase.replace("逆时针", "").replace("顺时针", "")
    circle = re.fullmatch(
        r"(?:画|飞|绕)?(?:一?个)?(?:(?:半径|r=)(\d+(?:\.\d+)?)(?:m|米)的?(?:圆|圆形|圆圈|圈)|"
        r"(?:圆|圆形|圆圈|圈)(?:的)?(?:半径|r=)(\d+(?:\.\d+)?)(?:m|米)|"
        r"(\d+(?:\.\d+)?)(?:m|米)半径的?(?:圆|圆形|圆圈|圈))",
        phrase,
    )
    square = re.fullmatch(r"(?:画|飞)?(?:一个)?(?:边长|边)(\d+(?:\.\d+)?)(?:m|米)的?(?:正方形|方形|方)", phrase)
    if bool(circle) == bool(square):
        raise ControlError("invalid_geometry", "仅支持“画 r=10m 的圆”或“画边长 5m 的方”等明确尺寸的指令")
    size_text = next((value for value in (circle.groups() if circle else square.groups()) if value), None)
    size = float(size_text)
    if not math.isfinite(size) or size <= 0:
        raise ControlError("invalid_geometry", "尺寸必须是正数")
    if circle:
        if not 1 <= size <= 12:
            raise ControlError("invalid_geometry", "圆半径须在 1..12 m")
        direction_sign = -1.0 if direction == "counterclockwise" else 1.0
        path = [
            [size * math.sin(2 * math.pi * i / 16),
             direction_sign * size * (1 - math.cos(2 * math.pi * i / 16)), 0.0]
            for i in range(1, 17)
        ]
        shape = "circle"
    else:
        if not 1 <= size <= 20:
            raise ControlError("invalid_geometry", "方形边长须在 1..20 m")
        corners = [(0.0, 0.0), (size, 0.0), (size, size), (0.0, size), (0.0, 0.0)]
        path = []
        for a, b in zip(corners, corners[1:]):
            for i in range(1, 5):
                f = i / 4
                path.append([a[0] + (b[0] - a[0]) * f,
                             a[1] + (b[1] - a[1]) * f, 0.0])
        shape = "square"
    limits = limits or ControlLimits()
    speed = min(2.0, limits.max_speed_mps)
    intent = {"kind": "trajectory", "frame": "LOCAL_NED", "path": path,
              "speed_mps": speed, "tolerance_m": 0.75,
              "duration_s": limits.max_plan_duration_s}
    ControlRequest.from_dict(intent, vehicle=VehicleKey("primary", 1, 1)).validate(limits)
    return {"shape": shape, "size_m": size, "direction": direction, "intent": intent,
            "path_length_m": 2 * math.pi * size if circle else 4 * size,
            "example_only": True}
