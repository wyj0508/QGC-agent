"""QGC 基础操作语义 → 受限控制意图（起飞/降落/返航/飞到坐标）。"""

from __future__ import annotations

import math
import re

from qgc_agent.config import ControlLimits
from qgc_agent.control.types import ControlError, ControlRequest
from qgc_agent.perception.telemetry import VehicleKey


def _num(value):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


_TAKEOFF = re.compile(r"(?:起飞|takeoff)(?:.*?(\d+(?:\.\d+)?)\s*(?:m|米))?")
_ARM_THEN_TAKEOFF = re.compile(
    r"^\s*(?:请|帮我)?\s*(?:先\s*)?(?:解锁|arm)\s*"
    r"(?:(?:后|之后|然后|再)\s*)?(?:起飞|takeoff)(.*)$", re.IGNORECASE,
)
_GOTO = re.compile(
    r"(?:飞到|飞往|前往|去|到)(?:坐标)?\s*"
    r"([+-]?\d+(?:\.\d+)?)\s*[,，\s]\s*"
    r"([+-]?\d+(?:\.\d+)?)"
    r"(?:\s*[,，\s]\s*([+-]?\d+(?:\.\d+)?))?\s*(?:m|米)?"
)


def plan_qgc_operation(instruction: str, limits: ControlLimits | None = None) -> dict:
    if not isinstance(instruction, str) or not instruction.strip() or len(instruction) > 256:
        raise ControlError("invalid_operation", "操作指令必须是短文本")
    text = instruction.strip().lower()
    limits = limits or ControlLimits()
    intent = None
    operation = None

    if any(word in text for word in ("起飞", "takeoff")):
        match = _TAKEOFF.search(text)
        altitude = _num(match.group(1)) if match and match.group(1) else 5.0
        if altitude is None:
            raise ControlError("invalid_operation", "起飞高度无法识别")
        operation = "takeoff"
        intent = {"kind": "takeoff", "flight_altitude_m": altitude}
    elif any(word in text for word in ("解锁", "arm", "上锁", "加锁", "disarm")):
        operation = "disarm" if any(word in text for word in ("上锁", "加锁", "disarm")) else "arm"
        intent = {"kind": operation}
    elif any(word in text for word in ("降落", "着陆", "land")):
        operation = "land"
        intent = {"kind": "land"}
    elif any(word in text for word in ("返航", "回家", "rtl", "return to launch")):
        operation = "rtl"
        intent = {"kind": "rtl"}
    else:
        match = _GOTO.search(text)
        if match:
            lat = _num(match.group(1))
            lon = _num(match.group(2))
            alt = _num(match.group(3)) if match.group(3) else 10.0
            if lat is None or lon is None or alt is None:
                raise ControlError("invalid_operation", "坐标或高度无法识别")
            operation = "goto"
            intent = {
                "kind": "goto",
                "frame": "GLOBAL_RELATIVE_ALT",
                "latitude_deg": lat,
                "longitude_deg": lon,
                "altitude_m": alt,
            }
    if intent is None:
        raise ControlError(
            "invalid_operation",
            "仅支持起飞、降落、返航，或“飞到 纬度,经度,高度”",
        )
    # 与 ControlService 使用同一校验（字段名转换在下面处理）。
    check = dict(intent)
    if "flight_altitude_m" in check:
        check["altitude_m"] = check.pop("flight_altitude_m")
    ControlRequest.from_dict(check, vehicle=VehicleKey("primary", 1, 1)).validate(limits)
    intent["operation"] = operation
    return intent


def plan_qgc_operations(instruction: str, limits: ControlLimits | None = None) -> list:
    """按自然语言连接词拆分复合操作，保持原始顺序。

    单操作仍委托给 plan_qgc_operation，以保持原有接口和校验行为。
    """
    if not isinstance(instruction, str) or not instruction.strip() or len(instruction) > 256:
        raise ControlError("invalid_operation", "操作指令必须是短文本")
    # 这些常见说法本身就表达了明确的顺序；不能因为“后”不在普通
    # 连接词列表里，或单句解析优先命中“起飞”，而退化成单步 takeoff。
    clauses = [
        part.strip(" ，,。;；") for part in re.split(
            r"(?:，|,|。|;|；)?\s*(?:然后|接着|随后|之后|再)\s*", instruction,
        ) if part.strip(" ，,。;；")
    ]
    if not clauses:
        raise ControlError("invalid_operation", "没有可执行的操作")
    operations = []
    for clause in clauses:
        compound = _ARM_THEN_TAKEOFF.match(clause)
        if compound:
            operations.append(plan_qgc_operation("解锁", limits))
            clause = "起飞" + compound.group(1)
        operations.append(plan_qgc_operation(clause, limits))
    return operations
