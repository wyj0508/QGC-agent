"""Agent profile 与飞行器/Skill 能力匹配。

匹配只使用真实能力来源：新鲜遥测、已验证固件 profile、已部署 Skill 的 provides。
已注册名字不等于具备传感器；首版没有雷达/视觉传感器适配器，
相关 profile 会明确显示能力缺口，不会宣称可避障或追踪。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from qgc_agent.config import ControlLimits
from qgc_agent.perception.telemetry import TelemetryStore, VehicleKey


@dataclass
class AgentProfile:
    id: str
    name: str
    required_capabilities: List[str]
    allowed_skill_ids: List[str] = field(default_factory=list)
    preferred_vehicle_key: Optional[VehicleKey] = None
    description: str = ""
    example_only: bool = False

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "required_capabilities": list(self.required_capabilities),
            "allowed_skill_ids": list(self.allowed_skill_ids),
            "preferred_vehicle_key": (
                self.preferred_vehicle_key.to_dict() if self.preferred_vehicle_key else None
            ),
            "description": self.description,
            "example_only": self.example_only,
        }


DEFAULT_PROFILES = [
    AgentProfile(
        id="motion_basic",
        name="基础运动 Agent",
        required_capabilities=["telemetry.heartbeat", "telemetry.local_position", "control.velocity"],
        allowed_skill_ids=["timed_motion"],
        description="组合有界速度/加速度/保持；需要新鲜本地位置估计。",
    ),
    AgentProfile(
        id="vision_avoidance_example",
        name="视觉避障（示例，未实现）",
        required_capabilities=["sensor.vision", "telemetry.local_position", "control.velocity"],
        description="需要视觉传感器适配器；首版未提供，仅展示能力缺口与扩展入口。",
        example_only=True,
    ),
    AgentProfile(
        id="target_tracking_example",
        name="目标追踪（示例，未实现）",
        required_capabilities=["sensor.vision", "telemetry.local_position", "control.velocity"],
        description="需要目标检测与视觉适配器；首版仅展示扩展入口。",
        example_only=True,
    ),
]


def match_profiles(
    profiles: List[AgentProfile],
    telemetry: TelemetryStore,
    limits: ControlLimits,
    now: float,
    deployed_skill_ids: Optional[List[str]] = None,
    skill_provides: Optional[List[str]] = None,
    clock=None,
) -> List[dict]:
    now = clock() if clock is not None else now
    snapshots = telemetry.list_vehicles()
    deployed_skill_ids = deployed_skill_ids or []
    skill_provides = skill_provides or []
    results = []
    for profile in profiles:
        candidates = []
        gap_sets = []
        for snap in snapshots:
            caps = set(snap.capabilities(
                now, limits.stale_control_s, limits.heartbeat_stale_s
            ))
            caps.update(skill_provides)
            missing = [cap for cap in profile.required_capabilities if cap not in caps]
            served_skills = [s for s in profile.allowed_skill_ids if s in deployed_skill_ids]
            candidates.append({
                "vehicle": snap.key.to_dict(),
                "mode": snap.mode,
                "armed": snap.armed,
                "capabilities": sorted(caps),
                "missing": missing,
                "compatible": not missing,
                "skills": served_skills,
            })
            gap_sets.append(missing)
        compatible = [c for c in candidates if c["compatible"]]
        selected = None
        if profile.preferred_vehicle_key is not None:
            for candidate in compatible:
                if candidate["vehicle"] == profile.preferred_vehicle_key.to_dict():
                    selected = candidate
                    break
        if selected is None and len(compatible) == 1:
            selected = compatible[0]
        results.append({
            "profile": profile.to_dict(),
            "candidates": candidates,
            "selected": selected,
            "gap": sorted(set(gap_sets[0]) if gap_sets else profile.required_capabilities),
            "matched": selected is not None,
            "auto_start": False,
        })
    return results
