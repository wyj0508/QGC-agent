"""AI 对话 → 校验后的计划 → 统一控制服务串行执行。"""

from __future__ import annotations

import re
import threading
import time
from typing import Callable, Dict, Optional

from ..config import ControlLimits
from ..control import ControlError, ControlRequest
from ..control.service import ControlService
from qgc_agent.algorithms.geometry import plan_geometry
from qgc_agent.control.qgc_ops import plan_qgc_operation, plan_qgc_operations
from .intent.classifier import classify_intent, requested_status_fields
from .conversation.chat import general_chat
from qgc_agent.perception.telemetry import TelemetryStore, VehicleKey
from .conversation.api import ApiError, OpenAICompatibleClient
from .planning.planner import PlanError, build_messages, extract_json, parse_plan, required_capabilities
from .planning.mission import (
    MissionPlan, catalog_from_manager, make_mission, missing_static_capabilities,
    normalize_lifecycle, parse_mission, provider_for, required_goal_capability,
)

EventFn = Callable[[str, dict], None]

_STATUS_LABELS = {
    "battery_percent": "剩余电量", "mode": "飞行模式", "altitude_m": "本地相对高度",
    "armed": "解锁状态", "position_ned_m": "本地位置", "amsl_m": "海拔",
}


def _is_smalltalk(text: str) -> bool:
    import re

    normalized = re.sub(r"[\s!！。,.，?？~～]", "", text).lower()
    greetings = {
        "你好", "您好", "hi", "hello", "嗨", "在吗", "早上好", "晚上好",
        "谢谢", "你是谁", "你能做什么", "介绍一下你自己",
    }
    return normalized in greetings


def classify_preview_command(text: str) -> Optional[str]:
    """只识别直接、肯定的预览确认/取消命令；讨论和引用不产生预览副作用。"""
    import re

    value = str(text or "").strip().lower()
    if not value:
        return None
    # 引号或转述标记表示内容是被提及的命令，不是给 Agent 的命令。
    if any(mark in value for mark in ('"', "'", "“", "”", "‘", "’", "「", "」", "『", "』")):
        return None
    if any(marker in value for marker in ("如果", "假设", "万一", "会怎样", "怎么取消", "如何取消",
                                          "他说", "她说", "别人说", "引用", "原话是", "消息说")):
        return None
    normalized = re.sub(r"[\s，,。.!！?？；;:：~～]+", "", value)
    # 这是产品约定的简写取消语句；其他带否定的句子不视为取消命令。
    if normalized == "取消不执行":
        return "cancel_preview"
    cancel = re.fullmatch(
        r"(?:请|现在|立即)?(?:取消|撤销)(?:一下)?"
        r"(?:(?:刚才|这个|该|新|当前|上一个))?(?:的)?预览(?:不执行)?(?:吧)?", normalized,
    )
    if cancel:
        return "cancel_preview"
    if any(marker in normalized for marker in ("不要", "别", "不执行", "不用执行", "不取消")):
        return None
    confirm = re.fullmatch(
        r"(?:请|现在|立即)?(?:确认)?(?:执行|开始)"
        r"(?:(?:刚才|这个|该|上一个))?(?:的)?预览(?:吧)?", normalized,
    )
    return "confirm_preview" if confirm else None


class AgentOrchestrator:
    def __init__(
        self,
        api: OpenAICompatibleClient,
        control: ControlService,
        telemetry: TelemetryStore,
        limits: ControlLimits,
        on_event: Optional[EventFn] = None,
        clock: Callable[[], float] = time.monotonic,
        skill_manager=None,
    ) -> None:
        self.api = api
        self.control = control
        self.telemetry = telemetry
        self.limits = limits
        self.on_event = on_event or (lambda kind, payload: None)
        self.clock = clock
        self.skill_manager = skill_manager

    def ask(
        self,
        text: str,
        vehicle: VehicleKey,
        cancel_event: Optional[threading.Event] = None,
        expected_generation: Optional[int] = None,
    ) -> dict:
        """完整的一次对话控制。调用方应在后台线程执行。"""
        text = str(text).strip()
        if not text:
            return {"state": "failed", "error": {"code": "empty_input", "message": "输入为空"}}
        intent = classify_intent(text)
        now = self.clock()
        generation = (getattr(self.control, 'intent_generation', 0)
                      if expected_generation is None else expected_generation)
        snapshot = self.telemetry.snapshot(vehicle, now=now)
        if intent == "status":
            return self._status_result(text, vehicle, snapshot, now)
        if intent == "chat":
            self.on_event("ai_request", {"text": text, "vehicle": vehicle.to_dict(), "intent": intent})
            return general_chat(self.api, text)
        if intent == "ambiguous":
            return {"state": "completed", "intent": intent, "chat": True,
                    "message": "请明确是要了解操作方式，还是要执行该操作。", "sent_controls": 0}
        if intent == "preview":
            return self._preview_result(text, vehicle, snapshot)
        if (getattr(self.control, "intent_generation", 0) != generation or
                (cancel_event is not None and cancel_event.is_set())):
            return {"state": "cancelled", "sent_controls": 0,
                    "message": "请求已取消或控制代次已变化"}
        if snapshot is None or not snapshot.heartbeat_fresh(now, self.limits.heartbeat_stale_s):
            return {
                "state": "failed",
                "error": {"code": "stale_telemetry", "message": "目标遥测不可用，未发送任何控制"},
            }

        catalog = catalog_from_manager(self.skill_manager)
        goal_capability = required_goal_capability(text)
        if goal_capability and provider_for(catalog, goal_capability) is None:
            return {
                "state": "failed", "sent_controls": 0,
                "error": {
                    "code": "capability_missing",
                    "message": f"任务需要未部署或不唯一的能力：{goal_capability}；未发送任何控制",
                },
                "plan": {"schema_version": 2, "vehicle": vehicle.to_dict(),
                         "steps": [], "unresolved": [goal_capability],
                         "total_duration_s": 0.0},
            }

        geometry_instruction = re.fullmatch(
            r"(.*(?:圆形|圆|圈|方形|方))\s*[，,]?\s*(?:然后|之后|后|再)\s*(返航|回家)[。！!]?",
            text,
        )
        if geometry_instruction:
            instruction, return_instruction = geometry_instruction.groups()
            try:
                plan_geometry(instruction, self.limits)
                mission = make_mission(
                    vehicle, [("geometry", {"instruction": instruction}),
                              ("qgc_ops", {"instruction": return_instruction})],
                    catalog, self.limits.max_plan_steps,
                )
            except (ControlError, PlanError) as exc:
                return {"state": "failed", "error": exc.to_dict(), "sent_controls": 0}
            return {"state": "preview", "intent": "execute", "confirmation_required": True,
                    "plan": mission.to_dict(), "sent_controls": 0}

        is_geometry = any(token in text for token in ("画", "半径", "边长", "圆", "方形", "正方形", "绕"))
        if not is_geometry and any(token in text.lower() for token in (
            "起飞", "降落", "着陆", "返航", "回家", "飞到", "飞往", "前往",
            "解锁", "上锁", "加锁",
            "takeoff", "land", "rtl", "goto", "arm", "disarm",
        )):
            try:
                intents = plan_qgc_operations(text, self.limits)
            except ControlError as exc:
                self.on_event("ai_plan_rejected", exc.to_dict())
                return {"state": "failed", "error": exc.to_dict(), "sent_controls": 0}
            return {"state": "preview", "intent": "execute", "confirmation_required": True,
                    "plan": {"kind": "qgc_ops", "operations": intents,
                             "vehicle": vehicle.to_dict(), "instruction": text}, "sent_controls": 0}

        if is_geometry:
            try:
                geometry = plan_geometry(text, self.limits)
            except ControlError as exc:
                self.on_event("ai_plan_rejected", exc.to_dict())
                return {"state": "failed", "error": exc.to_dict(), "sent_controls": 0}
            return {"state": "preview", "intent": "execute", "confirmation_required": True,
                    "plan": {"kind": "geometry", "geometry": geometry,
                             "instruction": text, "vehicle": vehicle.to_dict()},
                    "sent_controls": 0}

        if _is_smalltalk(text):
            self.on_event("ai_request", {"text": text, "vehicle": vehicle.to_dict()})
            return general_chat(self.api, text)

        self.on_event("ai_request", {"text": text, "vehicle": vehicle.to_dict()})
        try:
            content = self.api.chat(build_messages(
                text, snapshot, vehicle, self.limits, skill_catalog=catalog,
            ))
        except ApiError as exc:
            self.on_event("ai_error", exc.to_dict())
            return {"state": "failed", "error": exc.to_dict(), "sent_controls": 0}
        except Exception as exc:  # noqa: BLE001
            return {
                "state": "failed",
                "error": {"code": "api_error", "message": str(exc)},
                "sent_controls": 0,
            }

        try:
            raw = extract_json(content)
            if int(raw.get("schema_version", 0)) == 2:
                mission = parse_mission(raw, vehicle, catalog, self.limits.max_plan_steps)
                mission = normalize_lifecycle(
                    mission, snapshot, catalog, self.limits.max_plan_steps,
                )
                current = self.telemetry.snapshot(vehicle, now=self.clock())
                available = set(current.capabilities(
                    self.clock(), self.limits.stale_control_s, self.limits.heartbeat_stale_s,
                )) if current is not None else set()
                missing = missing_static_capabilities(mission, catalog, available)
                if missing:
                    return {"state": "failed", "sent_controls": 0,
                            "plan": mission.to_dict(),
                            "error": {"code": "capability_missing",
                                      "message": "目标缺少能力：" + ", ".join(missing) + "；未发送任何控制"}}
                return {"state": "preview", "intent": "execute", "confirmation_required": True,
                        "plan": mission.to_dict(), "sent_controls": 0,
                        "message": "模型已提供计划，提交前仍需产品确认。"}
            plan = parse_plan(content, vehicle, self.limits)
        except PlanError as exc:
            if exc.code == "invalid_json" and content.strip() and goal_capability is None:
                # 普通对话/解释：模型没有返回运动计划，原样作为回复显示，不发送控制。
                return {
                    "state": "completed", "message": content.strip(),
                    "chat": True, "sent_controls": 0,
                }
            self.on_event("ai_plan_rejected", exc.to_dict())
            return {
                "state": "failed", "error": exc.to_dict(),
                "model_response": content[:500], "sent_controls": 0,
            }

        # 计划级能力预检：任何缺口都不执行任何一段。
        snapshot = self.telemetry.snapshot(vehicle, now=self.clock())
        now = self.clock()
        if (getattr(self.control, 'intent_generation', 0) != generation or
                (cancel_event is not None and cancel_event.is_set())):
            return {'state': 'cancelled', 'sent_controls': 0, 'message': '请求已取消或被QGC接管'}
        if snapshot is None or not snapshot.heartbeat_fresh(now, self.limits.heartbeat_stale_s):
            return {'state': 'failed', 'sent_controls': 0,
                    'error': {'code': 'stale_telemetry', 'message': '模型返回时目标状态已过期'}}
        caps = set(snapshot.capabilities(
            now, self.limits.stale_control_s, self.limits.heartbeat_stale_s
        ))
        missing = [cap for cap in required_capabilities(plan.requests) if cap not in caps]
        if missing:
            return {
                "state": "failed",
                "error": {
                    "code": "capability_missing",
                    "message": f"目标缺少能力：{', '.join(missing)}；未发送任何控制",
                },
                "plan": plan.to_dict(), "sent_controls": 0,
            }

        self.on_event("ai_plan", plan.to_dict())
        # 模型只提供计划数据；自然语言中出现执行意图也不能代替产品确认。
        # Runtime 确认/提交绑定由后续确认流程负责。
        return {"state": "preview", "intent": "execute", "confirmation_required": True,
                "plan": plan.to_dict(), "sent_controls": 0,
                "message": "模型已提供计划，提交前仍需产品确认。"}

    def _status_result(self, text: str, vehicle: VehicleKey, snapshot, now: float) -> dict:
        """从只读遥测快照答复状态问题；缺失和陈旧字段保持显式。"""
        requested = requested_status_fields(text.lower())
        if snapshot is None:
            return {"state": "completed", "intent": "status", "chat": True,
                    "message": "未收到所选飞控的遥测。",
                    "vehicle": vehicle.to_dict(), "fields": {
                        name: {"value": None, "status": "unknown"}
                        for name in requested
                    }, "sent_controls": 0}

        def read(value, max_age, transform=lambda x: x):
            if value is None:
                return {"value": None, "status": "unknown", "age_s": None, "source": None}
            age = round(value.age(now), 3)
            if not value.fresh(now, max_age):
                return {"value": None, "status": "stale", "age_s": age, "source": value.source}
            reading = transform(value.value)
            return {"value": reading, "status": "fresh" if reading is not None else "unknown",
                    "age_s": age, "source": value.source}

        heartbeat_age = None if snapshot.last_heartbeat is None else max(0.0, now - snapshot.last_heartbeat)
        fresh_hb = snapshot.heartbeat_fresh(now, self.limits.heartbeat_stale_s)
        heartbeat = {
            "status": "fresh" if fresh_hb else ("stale" if heartbeat_age is not None else "unknown"),
            "age_s": round(heartbeat_age, 3) if heartbeat_age is not None else None,
            "source": "heartbeat",
        }
        available = {
            "battery_percent": read(snapshot.battery, 5.0,
                                     lambda v: v.get("remaining_pct") if isinstance(v, dict) else None),
            "mode": dict(heartbeat, value=snapshot.mode if fresh_hb else None),
            "armed": dict(heartbeat, value=snapshot.armed if fresh_hb else None),
            "altitude_m": read(snapshot.position_ned, self.limits.stale_control_s,
                               lambda v: round(-float(v[2]), 3)),
            "position_ned_m": read(snapshot.position_ned, self.limits.stale_control_s),
            "amsl_m": read(snapshot.global_position, 1.0, lambda v: v.get("alt_m")),
        }
        fields = {name: available[name] for name in requested}
        messages = []
        for name, field in fields.items():
            label = _STATUS_LABELS[name]
            value = field["value"]
            if value is None:
                messages.append(f"{label}数据已过期" if field["status"] == "stale"
                                else f"暂未收到{label}数据")
            elif name == "armed":
                messages.append("飞控已解锁" if value else "飞控未解锁")
            elif name == "battery_percent":
                messages.append(f"{label}为 {value:g}%")
            elif name in ("altitude_m", "amsl_m"):
                messages.append(f"{label}为 {value:g} 米")
            elif name == "position_ned_m":
                north, east, down = value
                messages.append(f"{label}为北 {north:g} 米、东 {east:g} 米、下 {down:g} 米")
            else:
                messages.append(f"{label}为 {value}")
        return {"state": "completed", "intent": "status", "chat": True,
                "vehicle": vehicle.to_dict(), "fields": fields, "sent_controls": 0,
                "message": "，".join(messages) + "。"}

    def _preview_result(self, text: str, vehicle: VehicleKey, snapshot) -> dict:
        """解析本地受限计划但不启动 Skill 或提交控制。"""
        import re
        clean = text
        for phrase in ("给我预览", "预览一下", "预览", "只规划", "规划", "计划一下",
                       "不要飞", "不执行", "请先", "先看看"):
            clean = clean.replace(phrase, "")
        clean = clean.strip(" ，,。！？!?；;")
        try:
            if any(token in clean.lower() for token in ("起飞", "降落", "着陆", "返航", "回家", "飞到", "解锁", "上锁", "takeoff", "land", "rtl")):
                operations = plan_qgc_operations(clean, self.limits)
                plan_view = {"kind": "qgc_ops", "operations": operations, "vehicle": vehicle.to_dict()}
            elif any(token in clean for token in ("画", "半径", "边长", "圆", "方形", "正方形", "方")):
                geometry = plan_geometry(clean, self.limits)
                plan_view = {"kind": "geometry", "geometry": geometry,
                             "instruction": clean, "vehicle": vehicle.to_dict()}
            else:
                raise ControlError("ambiguous_intent", "预览请求需包含明确尺寸或具体操作")
        except ControlError as exc:
            return {"state": "failed", "intent": "preview", "error": exc.to_dict(), "sent_controls": 0}
        return {"state": "preview", "intent": "preview", "plan": plan_view, "sent_controls": 0,
                "target_available": snapshot is not None}

    @staticmethod
    def _qgc_clauses(text: str) -> list:
        import re
        return [
            part.strip(" ，,。;；") for part in re.split(
                r"(?:，|,|。|;|；)?\s*(?:然后|接着|随后|之后|再)\s*", text,
            ) if part.strip(" ，,。;；")
        ]

    def _run_mission(self, mission: MissionPlan, catalog: dict, vehicle: VehicleKey,
                     generation: int, cancel_event: Optional[threading.Event]) -> dict:
        plan_view = mission.to_dict()
        if mission.unresolved:
            return {"state": "failed", "plan": plan_view, "sent_controls": 0,
                    "error": {"code": "capability_missing",
                              "message": "缺少能力：" + ", ".join(mission.unresolved)}}
        now = self.clock()
        snapshot = self.telemetry.snapshot(vehicle, now=now)
        if snapshot is None or not snapshot.heartbeat_fresh(now, self.limits.heartbeat_stale_s):
            return {"state": "failed", "plan": plan_view, "sent_controls": 0,
                    "error": {"code": "stale_telemetry", "message": "目标遥测不可用"}}
        available = set(snapshot.capabilities(
            now, self.limits.stale_control_s, self.limits.heartbeat_stale_s,
        ))
        missing = missing_static_capabilities(mission, catalog, available)
        if missing:
            return {"state": "failed", "plan": plan_view, "sent_controls": 0,
                    "error": {"code": "capability_missing",
                              "message": "目标缺少能力：" + ", ".join(missing) + "；未发送任何控制"}}
        if self.skill_manager is None:
            return {"state": "failed", "plan": plan_view, "sent_controls": 0,
                    "error": {"code": "skill_unavailable", "message": "SkillManager 不可用"}}

        self.on_event("ai_mission_plan", plan_view)
        executed = []
        for index, step in enumerate(mission.steps):
            if (getattr(self.control, "intent_generation", 0) != generation or
                    (cancel_event is not None and cancel_event.is_set())):
                return {"state": "cancelled", "plan": plan_view, "steps": executed,
                        "sent_controls": len(executed), "message": "请求已取消或被 QGC 接管"}
            current = self.telemetry.snapshot(vehicle, now=self.clock())
            if current is None or not current.heartbeat_fresh(
                    self.clock(), self.limits.heartbeat_stale_s):
                return {"state": "failed", "plan": plan_view, "steps": executed,
                        "sent_controls": len(executed),
                        "error": {"code": "stale_telemetry", "message": "步骤执行前遥测已过期"}}
            if "armed" in step.preconditions and not current.armed:
                return {"state": "failed", "plan": plan_view, "steps": executed,
                        "sent_controls": len(executed),
                        "error": {"code": "not_armed", "message": f"Skill {step.skill_id} 要求已解锁"}}
            if "airborne" in step.preconditions:
                landed = getattr(current, "landed_state", None)
                if not current.armed or landed is None or landed.value != "IN_AIR":
                    return {"state": "failed", "plan": plan_view, "steps": executed,
                            "sent_controls": len(executed),
                            "error": {"code": "not_airborne",
                                      "message": f"Skill {step.skill_id} 要求新鲜空中状态"}}
            try:
                self.skill_manager.start(step.skill_id, vehicle, step.parameters)
            except Exception as exc:  # noqa: BLE001
                code = getattr(exc, "code", "skill_unavailable")
                return {"state": "failed", "plan": plan_view, "steps": executed,
                        "sent_controls": len(executed),
                        "error": {"code": code, "message": str(exc)}}
            action_id = None
            deadline = self.clock() + 6.0
            while self.clock() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    break
                status = self.skill_manager.status(step.skill_id)
                action_id = status.get("action_id")
                if action_id or status.get("status") == "error":
                    break
                time.sleep(0.05)
            if not action_id:
                try:
                    self.skill_manager.stop(step.skill_id)
                except Exception:
                    pass
                return {"state": "cancelled" if cancel_event and cancel_event.is_set() else "failed",
                        "plan": plan_view, "steps": executed, "sent_controls": len(executed),
                        "error": {"code": "skill_unavailable",
                                  "message": f"Skill {step.skill_id} 未提交动作"}}
            final = self._wait(
                action_id, max(35.0, self.limits.max_plan_duration_s + 15.0), cancel_event,
            )
            try:
                self.skill_manager.stop(step.skill_id)
            except Exception:
                pass
            record = {"index": index, "skill_id": step.skill_id, "action": final}
            executed.append(record)
            if final.get("state") != "completed":
                return {"state": "cancelled" if final.get("state") in ("cancelled", "preempted") else "failed",
                        "plan": plan_view, "steps": executed, "sent_controls": len(executed),
                        "error": {"code": final.get("reason_code") or "action_failed",
                                  "message": final.get("message") or final.get("state", "")}}
        return {"state": "completed", "plan": plan_view, "steps": executed,
                "sent_controls": len(executed), "message": "多 Skill 任务执行完成"}

    def _run_geometry(self, geometry: dict, vehicle: VehicleKey, snapshot,
                      generation: int, cancel_event: Optional[threading.Event],
                      instruction: str = "") -> dict:
        now = self.clock()
        if (getattr(self.control, "intent_generation", 0) != generation or
                (cancel_event is not None and cancel_event.is_set())):
            return {"state": "cancelled", "sent_controls": 0, "message": "请求已取消或被 QGC 接管"}
        caps = set(snapshot.capabilities(
            now, self.limits.stale_control_s, self.limits.heartbeat_stale_s
        ))
        if "control.velocity" not in caps:
            return {"state": "failed", "sent_controls": 0, "geometry": geometry,
                    "error": {"code": "capability_missing",
                              "message": "目标缺少 control.velocity；未发送任何控制"}}
        intent = geometry["intent"]
        try:
            request = ControlRequest.from_dict(intent, default_source="ai", vehicle=vehicle)
            request.source = "ai"
            if hasattr(self.control, "preflight"):
                self.control.preflight(request)
        except ControlError as exc:
            return {"state": "failed", "sent_controls": 0, "geometry": geometry,
                    "error": exc.to_dict()}
        plan_view = {
            "schema_version": 1,
            "vehicle": vehicle.to_dict(),
            "steps": [{"kind": "trajectory", "frame": intent["frame"],
                       "path_points": len(intent["path"]),
                       "duration_s": intent["duration_s"],
                       "speed_mps": intent["speed_mps"]}],
            "total_duration_s": intent["duration_s"],
        }
        self.on_event("ai_geometry_plan", geometry)
        timeout = float(intent["duration_s"]) + 15.0
        if self.skill_manager is not None:
            # 几何路径是 Skill：通过 SkillManager 启动，由 Skill 返回 trajectory 意图。
            status = self.skill_manager.status("geometry")
            if status.get("enabled") is False:
                return {"state": "failed", "sent_controls": 0, "geometry": geometry,
                        "plan": plan_view,
                        "error": {"code": "skill_disabled", "message": "几何 Skill 未启用"}}
            try:
                self.skill_manager.start(
                    "geometry", vehicle, {"instruction": instruction},
                )
            except Exception as exc:  # noqa: BLE001
                return {"state": "failed", "sent_controls": 0, "geometry": geometry,
                        "plan": plan_view,
                        "error": {"code": "skill_unavailable", "message": str(exc)}}
            action_id = None
            deadline = self.clock() + 6.0
            while self.clock() < deadline:
                status = self.skill_manager.status("geometry")
                if status.get("error") == "not_found":
                    break
                action_id = status.get("action_id")
                if action_id or status.get("status") == "error":
                    break
                time.sleep(0.05)
            if not action_id:
                try:
                    self.skill_manager.stop("geometry")
                except Exception:
                    pass
                return {"state": "failed", "sent_controls": 0, "geometry": geometry,
                        "plan": plan_view,
                        "error": {"code": "skill_unavailable",
                                  "message": "几何 Skill 未提交动作"}}
            final = self._wait(action_id, timeout, cancel_event)
            try:
                self.skill_manager.stop("geometry")
            except Exception:
                pass
        else:
            try:
                result = self.control.submit(request)
            except ControlError as exc:
                return {"state": "failed", "sent_controls": 0, "geometry": geometry,
                        "plan": plan_view, "error": exc.to_dict()}
            final = self._wait(result.action_id, timeout, cancel_event)
        state = "completed" if final.get("state") == "completed" else (
            "cancelled" if final.get("state") in ("cancelled", "preempted") else "failed")
        response = {
            "state": state,
            "geometry": geometry,
            "plan": plan_view,
            "steps": [final],
            "sent_controls": 1,
            "message": final.get("message") or (
                "几何路径完成" if state == "completed" else "几何路径未完成"),
        }
        if state != "completed":
            response["error"] = {
                "code": final.get("reason_code") or "action_failed",
                "message": final.get("message") or final.get("state", ""),
            }
        return response

    def _run_qgc_operation(self, intent: dict, vehicle: VehicleKey, snapshot,
                           generation: int, cancel_event: Optional[threading.Event],
                           instruction: str) -> dict:
        now = self.clock()
        plan_view = {
            "schema_version": 1,
            "vehicle": vehicle.to_dict(),
            "steps": [{"kind": intent["kind"],
                       "operation": intent.get("operation", intent["kind"]),
                       "altitude_m": intent.get("altitude_m", intent.get("flight_altitude_m")),
                       "latitude_deg": intent.get("latitude_deg"),
                       "longitude_deg": intent.get("longitude_deg")}],
        }
        payload = {key: value for key, value in intent.items() if key != "operation"}
        if "flight_altitude_m" in payload and "altitude_m" not in payload:
            payload["altitude_m"] = payload.pop("flight_altitude_m")
        try:
            request = ControlRequest.from_dict(payload, default_source="ai", vehicle=vehicle)
            request.source = "ai"
            if hasattr(self.control, "preflight"):
                self.control.preflight(request)
        except ControlError as exc:
            return {"state": "failed", "sent_controls": 0, "plan": plan_view,
                    "error": exc.to_dict()}
        if (getattr(self.control, "intent_generation", 0) != generation or
                (cancel_event is not None and cancel_event.is_set())):
            return {"state": "cancelled", "sent_controls": 0,
                    "message": "请求已取消或被 QGC 接管"}
        self.on_event("ai_qgc_operation", intent)
        final = None
        if self.skill_manager is not None:
            status = self.skill_manager.status("qgc_ops")
            if status.get("enabled") is False:
                return {"state": "failed", "sent_controls": 0, "plan": plan_view,
                        "error": {"code": "skill_disabled", "message": "QGC 基础操作 Skill 未启用"}}
            try:
                self.skill_manager.start("qgc_ops", vehicle, {"instruction": instruction})
            except Exception as exc:  # noqa: BLE001
                return {"state": "failed", "sent_controls": 0, "plan": plan_view,
                        "error": {"code": getattr(exc, "code", "skill_unavailable"), "message": str(exc)}}
            action_id = None
            deadline = self.clock() + 6.0
            while self.clock() < deadline:
                current = self.skill_manager.status("qgc_ops")
                action_id = current.get("action_id")
                if action_id or current.get("status") == "error":
                    break
                time.sleep(0.05)
            if not action_id:
                try:
                    self.skill_manager.stop("qgc_ops")
                except Exception:
                    pass
                return {"state": "failed", "sent_controls": 0, "plan": plan_view,
                        "error": {"code": "skill_unavailable",
                                  "message": "QGC 操作 Skill 未提交动作"}}
            final = self._wait(action_id, 35.0, cancel_event)
            try:
                self.skill_manager.stop("qgc_ops")
            except Exception:
                pass
        else:
            try:
                result = self.control.submit(request)
            except ControlError as exc:
                return {"state": "failed", "sent_controls": 0, "plan": plan_view,
                        "error": exc.to_dict()}
            final = self._wait(result.action_id, 35.0, cancel_event)
        state = "completed" if final.get("state") == "completed" else (
            "cancelled" if final.get("state") in ("cancelled", "preempted") else "failed")
        response = {
            "state": state, "plan": plan_view, "steps": [final],
            "sent_controls": 1,
            "message": final.get("message") or ("命令完成" if state == "completed" else "命令未完成"),
        }
        if state != "completed":
            response["error"] = {
                "code": final.get("reason_code") or "action_failed",
                "message": final.get("message") or final.get("state", ""),
            }
        return response

    def _wait(self, action_id: str, timeout: float,
              cancel_event: Optional[threading.Event]) -> dict:
        deadline = self.clock() + timeout
        while self.clock() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                self.control.cancel(action_id)
            status = self.control.status(action_id)
            if status.get("error") == "action_not_found":
                return {"state": "failed", "reason_code": "action_not_found",
                        "message": "找不到动作状态"}
            if status.get("terminal"):
                return status
            time.sleep(0.05)
        self.control.cancel(action_id)
        return {
            "state": "failed", "reason_code": "timeout",
            "message": "等待动作完成超时，已请求取消",
        }
