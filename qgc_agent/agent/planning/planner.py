"""自然语言 → 结构化计划 → 严格校验。

模型不生成 Python/shell/nft/MAVLink ID/目标地址；只返回固定 JSON schema。
整份计划全部校验通过后才会执行第一段。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from qgc_agent.config import ControlLimits
from qgc_agent.control import ControlError, ControlRequest
from qgc_agent.perception.telemetry import VehicleKey, VehicleSnapshot

SYSTEM_PROMPT = """你是无人机运动计划生成器。若用户只是问候、提问或请求无法形成运动计划，直接用简洁中文回答，不要输出 JSON。若用户要求运动控制，只输出一个 JSON 对象，不要 Markdown。
JSON schema:
{
  "schema_version": 1,
  "vehicle": {"link_id": "primary", "sysid": 1, "compid": 1},
  "steps": [
    {"kind": "velocity|acceleration|hold|land",
     "frame": "LOCAL_NED|BODY_NED",           // velocity/acceleration 必填
     "vector": [vx, vy, vz],                   // velocity(m/s)/acceleration(m/s^2) 必填，NED 或 body 坐标
     "duration_s": 1.0}                        // velocity/acceleration/hold 必填且有界
  ]
}
规则：
- 起飞、解锁/上锁、降落、返航、飞到坐标由本地 qgc_ops Skill 处理；不要为这些操作编造 JSON 计划。
- 不允许参数写入、原始 MAVLink、shell 或代码。
- 坐标系只用 LOCAL_NED 或 BODY_NED；BODY 的 x 前、y 右、z 下。
- velocity 范数不得超过 {max_speed} m/s；acceleration 范数不得超过 {max_accel} m/s^2。
- 单段 duration 1..{max_duration} 秒；整个计划不超过 {max_plan_duration} 秒、{max_steps} 段。
- land 只能出现在最后一段，且不带 vector/duration_s。
- 当前目标由用户界面绑定；vehicle 必须与给定目标一致。
只输出 JSON。"""


class PlanError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message}


@dataclass
class Plan:
    requests: List[ControlRequest]
    raw: dict
    total_duration_s: float

    def to_dict(self) -> dict:
        return {
            "schema_version": 1,
            "vehicle": self.requests[0].vehicle.to_dict() if self.requests else None,
            "steps": [r.to_dict() for r in self.requests],
            "total_duration_s": self.total_duration_s,
        }


def system_prompt(limits: ControlLimits) -> str:
    # 不能使用 str.format：提示词里含大量 JSON 花括号。
    prompt = SYSTEM_PROMPT
    replacements = {
        "{max_speed}": f"{limits.max_speed_mps:g}",
        "{max_accel}": f"{limits.max_accel_mps2:g}",
        "{max_duration}": f"{limits.max_duration_s:g}",
        "{max_plan_duration}": f"{limits.max_plan_duration_s:g}",
        "{max_steps}": str(limits.max_plan_steps),
    }
    for key, value in replacements.items():
        prompt = prompt.replace(key, value)
    return prompt


def snapshot_prompt(snapshot: Optional[VehicleSnapshot], key: VehicleKey) -> str:
    if snapshot is None:
        return f"当前目标：{key.to_dict()}（无遥测）"
    pos = snapshot.position_ned.value if snapshot.position_ned else None
    vel = snapshot.velocity_ned.value if snapshot.velocity_ned else None
    return (
        f"当前目标：{key.to_dict()}；模式={snapshot.mode}；armed={snapshot.armed}；"
        f"类型={snapshot.vehicle_type}；位置NED={pos}；速度NED={vel}；"
        f"能力={snapshot.capabilities(snapshot.last_seen or 0, 0.5, 3.0)}"
    )


def build_messages(user_text: str, snapshot: Optional[VehicleSnapshot],
                   key: VehicleKey, limits: ControlLimits,
                   skill_catalog: Optional[Dict[str, dict]] = None) -> List[Dict[str, str]]:
    messages = [
        {"role": "system", "content": system_prompt(limits)},
    ]
    if skill_catalog:
        safe_catalog = [
            {
                "id": item["id"], "enabled": item["enabled"],
                "requires": item["requires"], "provides": item["provides"],
                "parameters": item["parameters"],
                "preconditions": item["preconditions"], "completion": item["completion"],
                "description": item["description"],
            }
            for item in skill_catalog.values()
        ]
        messages.append({"role": "system", "content": (
            "复杂任务可输出 MissionPlan schema_version=2，且只能使用下列 Skill。格式："
            '{"schema_version":2,"vehicle":{...},"steps":['
            '{"id":"step_1","skill_id":"目录中的id","parameters":{},"depends_on":[]}],'
            '"unresolved":[]}。步骤依赖只能指向前序步骤。若任务所需能力未部署，steps 置空并在 '
            "unresolved 中写能力名；禁止用普通速度动作冒充路径规划或避障。Skill目录："
            + json.dumps(safe_catalog, ensure_ascii=False, separators=(",", ":"))
        )})
    messages.append({"role": "user", "content": f"{snapshot_prompt(snapshot, key)}\n\n用户请求：{user_text}"})
    return messages


def extract_json(text: str) -> dict:
    if not isinstance(text, str) or not text.strip():
        raise PlanError("empty_response", "模型返回为空")
    decoder = json.JSONDecoder()
    positions = [i for i, ch in enumerate(text) if ch == "{"]
    for position in positions:
        try:
            data, _end = decoder.raw_decode(text[position:])
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    raise PlanError("invalid_json", "模型返回不是有效 JSON 对象")


def parse_plan(
    text: str,
    vehicle: VehicleKey,
    limits: ControlLimits,
) -> Plan:
    data = extract_json(text)
    unknown = set(data) - {"schema_version", "vehicle", "steps"}
    if unknown:
        raise PlanError("invalid_plan", f"计划含未知字段：{sorted(unknown)}")
    if int(data.get("schema_version", 0)) != 1:
        raise PlanError("invalid_plan", "仅支持 schema_version=1")
    if "vehicle" in data:
        v = data["vehicle"]
        if not isinstance(v, dict):
            raise PlanError("invalid_plan", "vehicle 必须是对象")
        try:
            planned = VehicleKey(str(v.get("link_id", "")), int(v["sysid"]), int(v["compid"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise PlanError("invalid_plan", f"vehicle 身份不完整：{exc}") from exc
        if planned != vehicle:
            raise PlanError(
                "target_mismatch",
                f"模型计划的目标 {planned.to_dict()} 与当前选择 {vehicle.to_dict()} 不一致",
            )
    steps = data.get("steps")
    if not isinstance(steps, list) or not steps:
        raise PlanError("invalid_plan", "steps 必须是非空数组")
    if len(steps) > limits.max_plan_steps:
        raise PlanError("invalid_plan", f"计划超过 {limits.max_plan_steps} 段")

    requests: List[ControlRequest] = []
    total = 0.0
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            raise PlanError("invalid_plan", f"第 {index + 1} 段必须是对象")
        unknown_step = set(step) - {"kind", "frame", "vector", "duration_s"}
        if unknown_step:
            raise PlanError("invalid_plan", f"第 {index + 1} 段含未知字段：{sorted(unknown_step)}")
        try:
            request = ControlRequest.from_dict(step, default_source="ai", vehicle=vehicle)
        except ControlError as exc:
            raise PlanError("invalid_request", f"第 {index + 1} 段：{exc.message}") from exc
        request.source = "ai"
        try:
            request.validate(limits)
        except ControlError as exc:
            raise PlanError("invalid_request", f"第 {index + 1} 段：{exc.message}") from exc
        if request.kind == "land" and index != len(steps) - 1:
            raise PlanError("invalid_plan", "land 只能是最后一段")
        if request.kind != "land":
            total += float(request.duration_s or 0)
        requests.append(request)

    if total > limits.max_plan_duration_s + 1e-9:
        raise PlanError(
            "invalid_plan",
            f"计划总时长 {total:.1f}s 超过 {limits.max_plan_duration_s:.1f}s",
        )
    return Plan(requests=requests, raw=data, total_duration_s=total)


def required_capabilities(requests: List[ControlRequest]) -> List[str]:
    caps = set()
    for request in requests:
        if request.kind == "velocity" or request.kind == "hold":
            caps.add("control.velocity")
        elif request.kind == "acceleration":
            caps.add("control.acceleration")
        elif request.kind == "land":
            caps.add("telemetry.heartbeat")
    return sorted(caps)
