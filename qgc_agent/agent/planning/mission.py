"""严格的多 Skill 任务计划与生命周期归一化。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from qgc_agent.perception.telemetry import VehicleKey
from .planner import PlanError


@dataclass
class MissionStep:
    id: str
    skill_id: str
    parameters: dict
    depends_on: List[str] = field(default_factory=list)
    preconditions: List[str] = field(default_factory=list)
    completion: str = "none"

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "skill_id": self.skill_id,
            "parameters": dict(self.parameters),
            "depends_on": list(self.depends_on),
            "preconditions": list(self.preconditions),
            "completion": self.completion,
        }


@dataclass
class MissionPlan:
    vehicle: VehicleKey
    steps: List[MissionStep]
    unresolved: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "schema_version": 2,
            "vehicle": self.vehicle.to_dict(),
            "steps": [step.to_dict() for step in self.steps],
            "unresolved": list(self.unresolved),
            "total_duration_s": 0.0,
        }


def catalog_from_manager(manager) -> Dict[str, dict]:
    if manager is None or not hasattr(manager, "list_skills"):
        return {}
    result = {}
    for item in manager.list_skills():
        manifest = item.get("manifest") or {}
        skill_id = manifest.get("id")
        if skill_id:
            result[str(skill_id)] = {
                "id": str(skill_id),
                "version": manifest.get("version", ""),
                "role": manifest.get("role", "primary"),
                "enabled": bool(item.get("enabled", True)),
                "requires": list(manifest.get("requires") or []),
                "provides": list(manifest.get("provides") or []),
                "parameters": dict(manifest.get("parameters") or {}),
                "preconditions": list(manifest.get("preconditions") or []),
                "completion": str(manifest.get("completion", "none")),
                "description": str(manifest.get("description", "")),
            }
    return result


def _vehicle(data: dict, expected: VehicleKey) -> None:
    raw = data.get("vehicle")
    if raw is None:
        return
    if not isinstance(raw, dict) or set(raw) - {"link_id", "sysid", "compid"}:
        raise PlanError("invalid_plan", "vehicle 必须是合法目标对象")
    try:
        actual = VehicleKey(str(raw.get("link_id", "")), int(raw["sysid"]), int(raw["compid"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise PlanError("invalid_plan", f"vehicle 身份不完整：{exc}") from exc
    if actual != expected:
        raise PlanError("target_mismatch", "任务计划目标与当前选择不一致")


def parse_mission(data: dict, vehicle: VehicleKey, catalog: Dict[str, dict], max_steps: int) -> MissionPlan:
    if not isinstance(data, dict) or int(data.get("schema_version", 0)) != 2:
        raise PlanError("invalid_plan", "仅支持 MissionPlan schema_version=2")
    unknown = set(data) - {"schema_version", "vehicle", "steps", "unresolved"}
    if unknown:
        raise PlanError("invalid_plan", f"任务计划含未知字段：{sorted(unknown)}")
    _vehicle(data, vehicle)
    unresolved = data.get("unresolved", [])
    if not isinstance(unresolved, list) or len(unresolved) > 16 or any(
        not isinstance(item, str) or not item or len(item) > 64 for item in unresolved
    ):
        raise PlanError("invalid_plan", "unresolved 必须是短能力名数组")
    raw_steps = data.get("steps", [])
    if not isinstance(raw_steps, list) or len(raw_steps) > max_steps:
        raise PlanError("invalid_plan", f"steps 必须是不超过 {max_steps} 项的数组")
    if not raw_steps and not unresolved:
        raise PlanError("invalid_plan", "任务计划不能同时缺少步骤和能力缺口")

    steps: List[MissionStep] = []
    seen = set()
    for index, raw in enumerate(raw_steps):
        if not isinstance(raw, dict):
            raise PlanError("invalid_plan", f"第 {index + 1} 步必须是对象")
        if set(raw) - {"id", "skill_id", "parameters", "depends_on"}:
            raise PlanError("invalid_plan", f"第 {index + 1} 步含未知字段")
        step_id = str(raw.get("id", f"step_{index + 1}"))
        if not step_id or len(step_id) > 64 or step_id in seen:
            raise PlanError("invalid_plan", f"第 {index + 1} 步 id 非法或重复")
        skill_id = str(raw.get("skill_id", ""))
        skill = catalog.get(skill_id)
        if skill is None:
            raise PlanError("skill_missing", f"未部署 Skill：{skill_id}")
        if not skill.get("enabled", True):
            raise PlanError("skill_disabled", f"Skill 未启用：{skill_id}")
        if skill.get("role", "primary") != "primary":
            raise PlanError("invalid_skill_role", f"Skill {skill_id} 不能作为主动任务步骤")
        params = raw.get("parameters", {})
        if not isinstance(params, dict):
            raise PlanError("invalid_plan", f"第 {index + 1} 步 parameters 必须是对象")
        extra = set(params) - set(skill.get("parameters") or {})
        if extra:
            raise PlanError("invalid_parameters", f"Skill {skill_id} 参数未知：{sorted(extra)}")
        dependencies = raw.get("depends_on", [])
        if not isinstance(dependencies, list) or any(dep not in seen for dep in dependencies):
            raise PlanError("invalid_dependency", f"第 {index + 1} 步依赖必须指向先前步骤")
        seen.add(step_id)
        steps.append(MissionStep(
            id=step_id, skill_id=skill_id, parameters=dict(params),
            depends_on=list(dependencies),
            preconditions=list(skill.get("preconditions") or []),
            completion=str(skill.get("completion", "none")),
        ))
    return MissionPlan(vehicle=vehicle, steps=steps, unresolved=list(dict.fromkeys(unresolved)))


def make_mission(vehicle: VehicleKey, calls: List[tuple], catalog: Dict[str, dict], max_steps: int) -> MissionPlan:
    data = {
        "schema_version": 2,
        "vehicle": vehicle.to_dict(),
        "steps": [
            {"id": f"step_{index}", "skill_id": skill_id, "parameters": parameters,
             "depends_on": [] if index == 1 else [f"step_{index - 1}"]}
            for index, (skill_id, parameters) in enumerate(calls, 1)
        ],
        "unresolved": [],
    }
    return parse_mission(data, vehicle, catalog, max_steps)


def normalize_lifecycle(plan: MissionPlan, snapshot, catalog: Dict[str, dict], max_steps: int) -> MissionPlan:
    """根据声明式状态契约补齐 arm/takeoff/收尾；只生成 Skill 调用，不发送控制。"""
    calls = []
    armed = bool(getattr(snapshot, "armed", False))
    landed = getattr(snapshot, "landed_state", None)
    airborne = bool(armed and landed is not None and getattr(landed, "value", None) == "IN_AIR")

    def add_qgc(instruction: str) -> None:
        if "qgc_ops" not in catalog:
            raise PlanError("skill_missing", "生命周期需要 qgc_ops Skill")
        calls.append(("qgc_ops", {"instruction": instruction}))

    for index, step in enumerate(plan.steps):
        if "armed" in step.preconditions and not armed:
            add_qgc("解锁")
            armed = True
        if "airborne" in step.preconditions and not airborne:
            if not armed:
                add_qgc("解锁")
                armed = True
            add_qgc("起飞 5m")
            airborne = True
        calls.append((step.skill_id, step.parameters))
        if step.skill_id == "qgc_ops":
            instruction = str(step.parameters.get("instruction", ""))
            lowered = instruction.lower()
            if "解锁" in lowered or ("arm" in lowered and "disarm" not in lowered):
                armed = True
            elif any(word in lowered for word in ("上锁", "加锁", "disarm")):
                armed = False
                airborne = False
            elif "起飞" in lowered or "takeoff" in lowered:
                airborne = True
            elif any(word in lowered for word in ("降落", "着陆", "land")):
                airborne = False
        if step.completion in ("rtl", "land"):
            next_step = plan.steps[index + 1] if index + 1 < len(plan.steps) else None
            next_instruction = (
                str(next_step.parameters.get("instruction", "")).lower()
                if next_step is not None and next_step.skill_id == "qgc_ops" else ""
            )
            already = (step.completion == "rtl" and any(
                word in next_instruction for word in ("返航", "rtl", "回家")
            )) or (step.completion == "land" and any(
                word in next_instruction for word in ("降落", "着陆", "land")
            ))
            if not already:
                add_qgc("返航" if step.completion == "rtl" else "降落")
    if len(calls) > max_steps:
        raise PlanError("invalid_plan", f"生命周期展开后超过 {max_steps} 步")
    return make_mission(plan.vehicle, calls, catalog, max_steps)


def required_goal_capability(text: str) -> Optional[str]:
    lowered = text.lower()
    if any(word in lowered for word in ("巡视", "巡逻", "巡检", "patrol")):
        return "navigation.area_patrol"
    if ("森林" in lowered and any(word in lowered for word in ("穿越", "穿过"))) or any(
        word in lowered for word in ("避障", "obstacle")
    ):
        return "navigation.obstacle_avoidance"
    return None


def provider_for(catalog: Dict[str, dict], capability: str) -> Optional[str]:
    candidates = sorted(
        skill_id for skill_id, item in catalog.items()
        if item.get("enabled", True) and capability in item.get("provides", [])
    )
    return candidates[0] if len(candidates) == 1 else None


def missing_static_capabilities(plan: MissionPlan, catalog: Dict[str, dict], available: set) -> List[str]:
    missing = set(plan.unresolved)
    for step in plan.steps:
        skill = catalog[step.skill_id]
        missing.update(cap for cap in skill.get("requires", []) if cap not in available)
    return sorted(missing)
