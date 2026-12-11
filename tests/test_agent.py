"""AI 计划校验与离线编排测试（模拟 API，不发送任何真实控制）。"""

from __future__ import annotations

import json
import os
import sys
import time
import threading
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pymavlink.dialects.v20 import common as m2  # noqa: E402

from qgc_agent.agent.api import ApiError  # noqa: E402
from qgc_agent.agent.orchestrator import AgentOrchestrator  # noqa: E402
from qgc_agent.agent.planner import PlanError, parse_plan  # noqa: E402
from qgc_agent.agent.mission import (  # noqa: E402
    normalize_lifecycle, parse_mission,
)
from qgc_agent.config import AppConfig, ControlLimits  # noqa: E402
from qgc_agent.control.types import ActionResult, ControlError  # noqa: E402
from qgc_agent.events import DIRECTION_UP, PacketEvent  # noqa: E402
from qgc_agent.qgc_ops import plan_qgc_operation, plan_qgc_operations  # noqa: E402
from qgc_agent.geometry import plan_geometry  # noqa: E402
from qgc_agent.telemetry import TelemetryStore, VehicleKey  # noqa: E402
from qgc_agent.runtime import Runtime  # noqa: E402
from qgc_agent.missions.admission import Decision, READY  # noqa: E402
from qgc_agent.missions.execution import execute  # noqa: E402
from qgc_agent.perception.bridges.gazebo_classic import CALIBRATION_ID, DEPTH_CALIBRATION_ID  # noqa: E402

KEY = VehicleKey("primary", 1, 1)


class FakeApi:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = 0

    def chat(self, messages):
        self.calls += 1
        if self.error:
            raise self.error
        return self.response


class FakeControl:
    def __init__(self):
        self.submitted = []
        self.cancelled = []
        self._counter = 0

    def submit(self, request, **guards):
        self._counter += 1
        self.submitted.append(request)
        return ActionResult(
            action_id=f"a{self._counter}", request_id=request.request_id,
            source=request.source, vehicle=request.vehicle.to_dict(), kind=request.kind,
            state="completed",
        )

    def status(self, action_id):
        return {"action_id": action_id, "state": "completed", "terminal": True,
                "reason_code": "", "message": "ok"}

    def cancel(self, action_id=None):
        self.cancelled.append(action_id)
        return {"ok": True}

    def active_action_id(self):
        return None


def build(msg, seq=1, sysid=1, compid=1) -> bytes:
    mav = m2.MAVLink(None)
    mav.seq = seq
    mav.srcSystem = sysid
    mav.srcComponent = compid
    return bytes(msg.pack(mav))


def heartbeat(vehicle_type=2, armed=True) -> bytes:
    return build(m2.MAVLink_heartbeat_message(
        type=vehicle_type, autopilot=12, base_mode=129 if armed else 1, custom_mode=3 << 16,
        system_status=4, mavlink_version=3,
    ))


def local_position() -> bytes:
    return build(m2.MAVLink_local_position_ned_message(
        time_boot_ms=1, x=0.0, y=0.0, z=-2.0, vx=0.0, vy=0.0, vz=0.0,
    ))


def telemetry_store(vehicle_type=2) -> TelemetryStore:
    store = TelemetryStore(link_id="primary")
    now = time.monotonic()
    for raw in (heartbeat(vehicle_type), local_position()):
        store.ingest(PacketEvent(
            link_id="primary", direction=DIRECTION_UP,
            source=("127.0.0.2", 18570), destination=("127.0.0.1", 14550),
            received_monotonic=now, raw=raw, origin="px4",
        ))
    return store


def plan(steps) -> str:
    return json.dumps({"schema_version": 1, "vehicle": KEY.to_dict(), "steps": steps})


def main() -> None:
    test_forward_goal_aliases()
    test_marker_landing_handoff()
    limits = ControlLimits()
    valid = plan([
        {"kind": "velocity", "frame": "LOCAL_NED", "vector": [1.0, 0.0, 0.0], "duration_s": 2.0},
        {"kind": "hold", "duration_s": 1.0},
    ])
    parsed = parse_plan(valid, KEY, limits)
    assert len(parsed.requests) == 2 and parsed.total_duration_s == 3.0
    print("  合法计划解析 ✅")

    invalid_cases = [
        ("not json", "invalid_json"),
        (json.dumps({"schema_version": 2, "steps": []}), "invalid_plan"),
        (json.dumps({"schema_version": 1, "steps": [
            {"kind": "velocity", "vector": [9.0, 0, 0], "duration_s": 1}]}), "invalid_request"),
        (json.dumps({"schema_version": 1, "steps": [
            {"kind": "velocity", "vector": [1, 0, 0], "duration_s": 1, "extra": 1}]}), "invalid_plan"),
        (json.dumps({"schema_version": 1, "steps": [
            {"kind": "land"}, {"kind": "velocity", "vector": [1, 0, 0], "duration_s": 1}]}),
         "invalid_plan"),
        (json.dumps({"schema_version": 1, "vehicle": {"link_id": "primary", "sysid": 2, "compid": 1},
                     "steps": [{"kind": "hold", "duration_s": 1}]}), "target_mismatch"),
        (json.dumps({"schema_version": 1, "steps": [
            {"kind": "velocity", "vector": [1, 0, 0], "duration_s": 31}]}), "invalid_request"),
    ]
    for text, code in invalid_cases:
        try:
            parse_plan(text, KEY, limits)
        except PlanError as exc:
            assert exc.code == code, (exc.code, code)
        else:
            raise AssertionError(f"应拒绝：{text}")
    print("  非法 JSON/越界/未知字段/目标不一致/land 位置错误被拒绝 ✅")

    # 完整离线编排
    store = telemetry_store()
    control = FakeControl()
    api = FakeApi(valid)
    orchestrator = AgentOrchestrator(api, control, store, limits)
    result = orchestrator.ask("向前飞两秒再悬停一秒", KEY)
    assert result["state"] == "preview" and result["confirmation_required"] is True, result
    assert result["sent_controls"] == 0 and not control.submitted
    assert len(result["plan"]["steps"]) == 2
    print("  模型运动计划仅生成待确认预览、零控制 ✅")

    # 非法计划零发送
    control = FakeControl()
    orchestrator = AgentOrchestrator(FakeApi(plan([{"kind": "velocity", "vector": [99, 0, 0],
                                                    "duration_s": 1}])), control, store, limits)
    result = orchestrator.ask("乱飞", KEY)
    assert result["intent"] == "ambiguous" and not control.submitted
    print("  歧义动作请求要求澄清且零发送 ✅")

    # API 故障零发送
    control = FakeControl()
    orchestrator = AgentOrchestrator(
        FakeApi(error=ApiError("connection_error", "网络不可用")), control, store, limits,
    )
    result = orchestrator.ask("向前", KEY)
    assert result["state"] == "failed" and result["error"]["code"] == "connection_error"
    assert not control.submitted and api.calls == 1
    print("  API 故障可解释且零发送 ✅")

    # 缺少能力（固定翼无 control.velocity）
    fixed_store = telemetry_store(vehicle_type=1)
    control = FakeControl()
    orchestrator = AgentOrchestrator(FakeApi(valid), control, fixed_store, limits)
    result = orchestrator.ask("向前", KEY)
    assert result["state"] == "failed" and result["error"]["code"] == "capability_missing"
    assert not control.submitted
    print("  缺少能力时计划级拒绝、零发送 ✅")

    # 本地几何语义 → trajectory 计划（不调用模型）
    control = FakeControl()
    api = FakeApi(error=ApiError("should_not_call", "不应调用模型"))
    orchestrator = AgentOrchestrator(api, control, store, limits)
    result = orchestrator.ask("画 r=10m 的圆", KEY)
    assert result["state"] == "preview" and result["confirmation_required"] is True, result
    assert result["plan"]["geometry"]["shape"] == "circle"
    assert len(result["plan"]["geometry"]["intent"]["path"]) == 16
    assert not control.submitted
    assert api.calls == 0, "几何语义不应调用模型"
    print("  几何语义 → 本地 trajectory 路径，不调用模型 ✅")

    control = FakeControl()
    orchestrator = AgentOrchestrator(FakeApi(valid), control, store, limits)
    result = orchestrator.ask("画半径 30m 的圆", KEY)
    assert result["state"] == "failed" and result["error"]["code"] == "invalid_geometry"
    assert not control.submitted
    print("  越界几何语义可解释且零发送 ✅")

    # 普通问候：模型返回非 JSON 文本，作为对话回复而非计划错误
    control = FakeControl()
    orchestrator = AgentOrchestrator(FakeApi("你好！我是 QGC-Agent，可以帮你规划有界运动。"),
                                     control, store, limits)
    result = orchestrator.ask("你好", KEY)
    assert result["state"] == "completed" and result.get("chat") is True, result
    assert "你好" in result["message"]
    assert not control.submitted, "普通对话不应发送控制"
    print("  普通问候返回对话文本、零控制 ✅")

    # T2 意图门控：关键词在假设/否定/引述中不能触发操作；查询与预览无副作用。
    safe_prompts = [
        "起飞5米会怎么操作？只解释，不执行。",
        "不要起飞5米。",
        "他说‘起飞5米’，我只是引用。",
    ]
    for prompt in safe_prompts:
        safe_control = FakeControl()
        safe_api = FakeApi(valid)  # 即使模型返回动作计划，也只能作为对话文本
        safe = AgentOrchestrator(safe_api, safe_control, store, limits)
        safe_result = safe.ask(prompt, KEY)
        assert safe_result["state"] == "completed" and safe_result.get("chat") is True
        assert safe_result.get("sent_controls") == 0 and not safe_control.submitted, (prompt, safe_result)

    status_control = FakeControl()
    status_api = FakeApi(valid)
    status_agent = AgentOrchestrator(status_api, status_control, store, limits)
    status_result = status_agent.ask(
        "现在电量、模式和高度是多少？", KEY)
    assert status_result["intent"] == "status" and status_result["fields"]["mode"]["value"] == "POSCTL"
    assert status_result["fields"]["altitude_m"]["value"] == 2.0
    altitude = status_agent.ask("高度多少", KEY)
    assert altitude["intent"] == "status"
    assert list(altitude["fields"]) == ["altitude_m"]
    assert altitude["message"] == "本地相对高度为 2 米。"

    missing_battery = status_agent.ask("电量多少", KEY)
    assert missing_battery["fields"]["battery_percent"]["status"] == "unknown"
    assert missing_battery["message"] == "暂未收到剩余电量数据。"
    now = time.monotonic()
    store.ingest(PacketEvent(
        link_id="primary", direction=DIRECTION_UP,
        source=("127.0.0.2", 18570), destination=("127.0.0.1", 14550),
        received_monotonic=now, origin="px4",
        raw=build(m2.MAVLink_sys_status_message(0, 0, 0, 0, 12000, 0, 66, 0, 0, 0, 0, 0, 0)),
    ))
    battery = status_agent.ask("电量多少", KEY)
    assert list(battery["fields"]) == ["battery_percent"]
    assert battery["message"] == "剩余电量为 66%。"
    stale_agent = AgentOrchestrator(status_api, status_control, store, limits, clock=lambda: now + 10)
    assert stale_agent.ask("电量多少", KEY)["message"] == "剩余电量数据已过期。"
    assert stale_agent.ask("解锁了吗？", KEY)["fields"]["armed"]["value"] is None

    armed = status_agent.ask("解锁了吗？", KEY)
    assert armed["intent"] == "status" and armed["fields"]["armed"]["value"] is True
    assert armed["message"] == "飞控已解锁。" and "plan" not in armed
    arm_preview = status_agent.ask("解锁", KEY)
    assert arm_preview["state"] == "preview" and arm_preview["plan"]["operations"][0]["kind"] == "arm"
    assert status_api.calls == 0 and not status_control.submitted

    preview_control = FakeControl()
    preview = AgentOrchestrator(FakeApi(valid), preview_control, store, limits).ask(
        "给我预览一个边长3米的方形，不要飞。", KEY)
    assert preview["state"] == "preview" and preview["plan"]["geometry"]["shape"] == "square"
    assert not preview_control.submitted

    no_vehicle_control = FakeControl()
    no_vehicle = AgentOrchestrator(FakeApi("可以帮你解释操作。"), no_vehicle_control,
                                   TelemetryStore(), limits).ask("你好", KEY)
    assert no_vehicle["state"] == "completed" and not no_vehicle_control.submitted
    print("  假设/否定/引述、状态查询、几何预览及无飞控聊天均零控制 ✅")

    # Runtime 绑定预览、会话隔离、并发幂等确认和只取消该预览。
    class RuntimeControl:
        def __init__(self):
            self.intent_generation = 7
            self.submitted = []
            self.cancelled = []
            self.fail_code = None
        def preflight(self, request):
            if self.fail_code:
                raise ControlError(self.fail_code, "fixture preflight rejection")
            assert request.vehicle == KEY
        def submit(self, request, expected_generation=None):
            time.sleep(0.05)
            self.submitted.append(request)
            return type("Submitted", (), {"to_dict": lambda self: {
                "state": "queued", "action_id": "runtime-action-1"}})()
        def cancel(self, action_id=None):
            self.cancelled.append(action_id)

    with tempfile.TemporaryDirectory() as tmp:
        runtime_config = AppConfig(skills_root=os.path.join(tmp, "skills"))
        runtime = Runtime(runtime_config, telemetry=store, manage_link=False)
        runtime.control = RuntimeControl()
        class RuntimeSkills:
            def __init__(self): self.started = []
            def status(self, skill_id): return {"enabled": True, "status": "enabled"}
            def start(self, skill_id, vehicle, parameters=None):
                self.started.append((skill_id, vehicle, parameters))
                return {"status": "running", "action_id": "runtime-action-1"}
        runtime.skills = RuntimeSkills()
        runtime._started = True
        class PreviewAgent:
            def ask(self, text, *args, **kwargs):
                if "模式" in text:
                    return {"state": "completed", "intent": "status", "sent_controls": 0}
                return {"state": "preview", "intent": "execute", "sent_controls": 0,
                        "plan": {"kind": "geometry", "geometry": {
                            "intent": {"kind": "hold", "duration_s": 1.0}},
                            "instruction": "画边长2米的方形", "vehicle": KEY.to_dict()}}
        runtime.agent = PreviewAgent()
        runtime._chat_lock.acquire()
        try:
            status_during_lock = runtime.chat_ask({"text": "现在是什么模式？",
                                                   "vehicle": KEY.to_dict(),
                                                   "session_id": "session-a"})
            assert status_during_lock["intent"] == "status"
        finally:
            runtime._chat_lock.release()
        preview = runtime.chat_ask({"text": "起飞 5m", "vehicle": KEY.to_dict(),
                                    "session_id": "session-a"})
        assert preview["preview_id"]
        # 按提示执行只呈现产品确认，不会直接提交。
        confirmation = runtime.chat_ask({"text": "执行刚才预览", "vehicle": KEY.to_dict(),
                                         "session_id": "session-a"})
        assert confirmation["state"] == "confirmation_required"
        assert not runtime.skills.started
        wrong_session = False
        try:
            runtime.confirm_preview({"preview_id": preview["preview_id"],
                                     "session_id": "session-b", "request_id": "bad-session"})
        except ControlError as exc:
            wrong_session = exc.code == "preview_session_mismatch"
        assert wrong_session and not runtime.control.submitted
        responses = []
        threads = [threading.Thread(target=lambda: responses.append(runtime.confirm_preview({
            "preview_id": preview["preview_id"], "session_id": "session-a",
            "request_id": "confirm-once"}))) for _ in range(2)]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        assert len(runtime.skills.started) == 1 and not runtime.control.submitted, responses
        assert runtime.preview_status({"preview_id": preview["preview_id"],
                                       "session_id": "session-a"})["state"] == "submitted"
        replay = runtime.confirm_preview({"preview_id": preview["preview_id"],
                                          "session_id": "session-a",
                                          "request_id": "confirm-once"})
        assert replay == responses[0], (replay, responses)
        cross_session_replay = False
        try:
            runtime.confirm_preview({"preview_id": preview["preview_id"],
                                     "session_id": "session-b",
                                     "request_id": "confirm-once"})
        except ControlError as exc:
            cross_session_replay = exc.code == "preview_session_mismatch"
        assert cross_session_replay and len(runtime.skills.started) == 1
        other = runtime.chat_ask({"text": "起飞 3m", "vehicle": KEY.to_dict(),
                                  "session_id": "session-a"})
        cancelled = runtime.chat_ask({"text": "取消，不执行", "vehicle": KEY.to_dict(),
                                      "session_id": "session-a"})
        assert cancelled["state"] == "cancelled" and runtime.control.cancelled == []
        cancelled_confirmed = False
        try:
            runtime.confirm_preview({"preview_id": other["preview_id"],
                                     "session_id": "session-a", "request_id": "cancelled-submit"})
        except ControlError as exc:
            cancelled_confirmed = exc.code == "preview_not_ready"
        assert cancelled_confirmed and len(runtime.skills.started) == 1

        generation_preview = runtime.chat_ask({"text": "起飞 3m", "vehicle": KEY.to_dict(),
                                               "session_id": "session-a"})
        runtime.control.intent_generation += 1
        generation_rejected = False
        try:
            runtime.confirm_preview({"preview_id": generation_preview["preview_id"],
                                     "session_id": "session-a", "request_id": "stale-generation"})
        except ControlError as exc:
            generation_rejected = exc.code == "preview_generation_changed"
        assert generation_rejected and len(runtime.skills.started) == 1
        generation_prompt = runtime.chat_ask({"text": "执行刚才预览", "vehicle": KEY.to_dict(),
                                              "session_id": "session-a"})
        generation_cancel = runtime.chat_ask({"text": "取消，不执行", "vehicle": KEY.to_dict(),
                                              "session_id": "session-a"})
        assert generation_prompt["state"] == "failed"
        assert generation_cancel["state"] == "failed"

        for fail_code in ("stale_telemetry", "control_busy", "capability_missing"):
            blocked_preview = runtime.chat_ask({"text": "起飞 3m", "vehicle": KEY.to_dict(),
                                                "session_id": "session-a"})
            runtime.control.fail_code = fail_code
            blocked_result = runtime.confirm_preview({
                "preview_id": blocked_preview["preview_id"], "session_id": "session-a",
                "request_id": "blocked-" + fail_code})
            assert blocked_result["state"] == "failed" and len(runtime.skills.started) == 1
        runtime.control.fail_code = None

        now = [100.0]
        runtime.clock = lambda: now[0]
        expired_preview = runtime.chat_ask({"text": "起飞 3m", "vehicle": KEY.to_dict(),
                                            "session_id": "session-a"})
        now[0] += runtime.preview_ttl_s + 1
        expired_rejected = False
        try:
            runtime.confirm_preview({"preview_id": expired_preview["preview_id"],
                                     "session_id": "session-a", "request_id": "expired"})
        except ControlError as exc:
            expired_rejected = exc.code == "preview_expired"
        assert expired_rejected and len(runtime.skills.started) == 1
        expired_prompt = runtime.chat_ask({"text": "执行刚才预览", "vehicle": KEY.to_dict(),
                                           "session_id": "session-a"})
        expired_cancel = runtime.chat_ask({"text": "取消，不执行", "vehicle": KEY.to_dict(),
                                           "session_id": "session-a"})
        assert expired_prompt["state"] == "failed"
        assert expired_cancel["state"] == "failed"
    print("  Runtime 查询绕过聊天锁；预览会话绑定、幂等确认、过期/代次校验和局部取消 ✅")

    # UI 单步 QGC 预览确认必须走带 Skill 收尾的执行器，避免 qgc_ops
    # 在 ACK 后残留 running 并阻塞下一条操作。
    class ConfirmControl:
        intent_generation = 0
        def preflight(self, request):
            assert request.kind == "takeoff" and request.vehicle == KEY
        def status(self, action_id):
            return {"action_id": action_id, "state": "completed", "terminal": True,
                    "reason_code": "", "message": "起飞命令已确认"}
        def cancel(self, action_id=None):
            return {"ok": True}

    class ConfirmSkills:
        def __init__(self):
            self.started = []
            self.stopped = []
            self.action_id = None
        def list_skills(self):
            return [{"manifest": {"id": "qgc_ops", "requires": ["telemetry.heartbeat"],
                                   "provides": ["motion.takeoff"],
                                   "parameters": {"instruction": ""}}, "enabled": True}]
        def status(self, _skill_id):
            return {"enabled": True, "action_id": self.action_id}
        def start(self, skill_id, _vehicle, parameters=None):
            self.started.append((skill_id, parameters["instruction"]))
            self.action_id = "takeoff-preview-action"
            return {"status": "running", "action_id": self.action_id}
        def stop(self, skill_id):
            self.stopped.append(skill_id)
            self.action_id = None

    with tempfile.TemporaryDirectory() as tmp:
        confirm_control = ConfirmControl()
        confirm_skills = ConfirmSkills()
        confirm_agent = AgentOrchestrator(
            FakeApi(error=ApiError("unexpected", "本地 QGC 操作不应调用模型")),
            confirm_control, store, limits, skill_manager=confirm_skills,
        )
        confirm_runtime = Runtime(
            AppConfig(skills_root=os.path.join(tmp, "skills")),
            telemetry=store, manage_link=False,
        )
        confirm_runtime.control = confirm_control
        confirm_runtime.skills = confirm_skills
        confirm_runtime.agent = confirm_agent
        confirm_runtime._started = True
        takeoff_preview = confirm_runtime.chat_ask({
            "text": "起飞 5m", "vehicle": KEY.to_dict(), "session_id": "takeoff-confirm",
        })
        takeoff_result = confirm_runtime.confirm_preview({
            "preview_id": takeoff_preview["preview_id"], "session_id": "takeoff-confirm",
            "request_id": "takeoff-confirm-once",
        })
        assert takeoff_result["state"] == "completed", takeoff_result
        assert confirm_skills.started == [("qgc_ops", "起飞 5.0m")]
        assert confirm_skills.stopped == ["qgc_ops"]
        assert confirm_skills.action_id is None
    print("  确认 QGC 单步预览后等待结果并停止 qgc_ops，避免 Skill 残留 ✅")

    # 迟到的 Agent 预览结果若跨越了控制代次，不得登记为可确认预览。
    late_runtime = Runtime(AppConfig(skills_root=os.path.join(tempfile.gettempdir(), "qgc-agent-late")),
                           telemetry=store, manage_link=False)
    late_runtime.control = RuntimeControl()
    late_runtime._started = True
    class LatePreviewAgent:
        def ask(self, text, *args, **kwargs):
            late_runtime.control.intent_generation += 1
            return {"state": "preview", "plan": {"kind": "geometry", "instruction": text},
                    "sent_controls": 0}
    late_runtime.agent = LatePreviewAgent()
    late_result = late_runtime.chat_ask({"text": "给我预览一个边长3米的方形，不要飞。",
                                         "vehicle": KEY.to_dict(), "session_id": "late-session"})
    assert late_result["state"] == "cancelled" and "preview_id" not in late_result
    late_confirmation = late_runtime.chat_ask({"text": "执行刚才预览", "vehicle": KEY.to_dict(),
                                               "session_id": "late-session"})
    assert late_confirmation["state"] == "failed"
    assert not late_runtime._previews
    print("  控制代次变化后的迟到预览结果不入库、不允许确认 ✅")

    # 复合动作在未解锁时只生成 arm → takeoff 预览；确认沿用已确认步骤，
    # 每一步都重新检查遥测，拒绝/失败/代次变化时不启动后续步骤。
    def unarmed_store():
        target = TelemetryStore(link_id="primary")
        now = time.monotonic()
        for raw in (heartbeat(armed=False), local_position()):
            target.ingest(PacketEvent(
                link_id="primary", direction=DIRECTION_UP,
                source=("127.0.0.2", 18570), destination=("127.0.0.1", 14550),
                received_monotonic=now, raw=raw, origin="px4",
            ))
        return target

    class CompoundControl:
        def __init__(self):
            self.intent_generation = 0
            self.results = {}
        def status(self, action_id):
            return self.results[action_id]
        def cancel(self, action_id=None):
            return {"ok": True}

    class CompoundSkills:
        def __init__(self, target_store, control, outcomes=()):
            self.target_store = target_store
            self.control = control
            self.outcomes = list(outcomes)
            self.started = []
            self.stopped = []
            self.current_action_id = None
        def list_skills(self):
            return [{"manifest": {"id": "qgc_ops", "requires": ["telemetry.heartbeat"],
                                   "provides": ["motion.arm", "motion.takeoff"],
                                   "parameters": {"instruction": ""}}, "enabled": True}]
        def status(self, skill_id):
            return {"enabled": True, "status": "running" if self.current_action_id else "enabled",
                    "action_id": self.current_action_id}
        def start(self, skill_id, vehicle, parameters=None):
            instruction = parameters["instruction"]
            self.started.append(instruction)
            outcome = self.outcomes.pop(0) if self.outcomes else "completed"
            action_id = f"compound-{len(self.started)}"
            self.current_action_id = action_id
            state = "completed" if outcome in (
                "completed", "cancel_after_arm", "no_armed_telemetry",
            ) else "failed"
            self.control.results[action_id] = {
                "action_id": action_id, "state": state, "terminal": True,
                "reason_code": "ack_rejected" if outcome == "rejected" else "arm_failed",
                "message": outcome,
            }
            if instruction == "解锁" and outcome == "completed":
                now = time.monotonic()
                self.target_store.ingest(PacketEvent(
                    link_id="primary", direction=DIRECTION_UP,
                    source=("127.0.0.2", 18570), destination=("127.0.0.1", 14550),
                    received_monotonic=now, raw=heartbeat(armed=True), origin="px4",
                ))
            if instruction == "解锁" and outcome == "cancel_after_arm":
                self.control.intent_generation += 1
            return {"status": "running", "action_id": action_id}
        def stop(self, skill_id):
            self.stopped.append(skill_id)

    for wording in ("解锁起飞", "解锁后起飞"):
        target = unarmed_store()
        control = CompoundControl()
        skills = CompoundSkills(target, control)
        agent = AgentOrchestrator(FakeApi(error=ApiError("unexpected", "不应调用模型")),
                                  control, target, limits, skill_manager=skills)
        preview_result = agent.ask(wording, KEY)
        assert preview_result["state"] == "preview"
        assert [item["kind"] for item in preview_result["plan"]["operations"]] == ["arm", "takeoff"]
        assert not skills.started and not control.results

        with tempfile.TemporaryDirectory() as tmp:
            runtime = Runtime(AppConfig(skills_root=os.path.join(tmp, "skills")),
                              telemetry=target, manage_link=False)
            runtime.control, runtime.skills, runtime.agent = control, skills, agent
            runtime._started = True
            ready = runtime.chat_ask({"text": wording, "vehicle": KEY.to_dict(),
                                      "session_id": "compound-session"})
            assert [item["kind"] for item in ready["plan"]["operations"]] == ["arm", "takeoff"]
            assert not skills.started
            first = runtime.confirm_preview({"preview_id": ready["preview_id"],
                                             "session_id": "compound-session",
                                             "request_id": "compound-success"})
            second = runtime.confirm_preview({"preview_id": ready["preview_id"],
                                              "session_id": "compound-session",
                                              "request_id": "compound-success"})
            assert first == second and first["state"] == "completed", first
            assert skills.started == ["解锁", "起飞 5.0m"], skills.started

    for outcome, expected_state in (("rejected", "failed"),
                                    ("failed", "failed"),
                                    ("no_armed_telemetry", "failed"),
                                    ("cancel_after_arm", "cancelled")):
        target = unarmed_store()
        control = CompoundControl()
        skills = CompoundSkills(target, control, (outcome,))
        agent = AgentOrchestrator(FakeApi(error=ApiError("unexpected", "不应调用模型")),
                                  control, target, limits, skill_manager=skills)
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Runtime(AppConfig(skills_root=os.path.join(tmp, "skills")),
                              telemetry=target, manage_link=False)
            runtime.control, runtime.skills, runtime.agent = control, skills, agent
            runtime._started = True
            ready = runtime.chat_ask({"text": "解锁后起飞", "vehicle": KEY.to_dict(),
                                      "session_id": "compound-session"})
            result = runtime.confirm_preview({"preview_id": ready["preview_id"],
                                              "session_id": "compound-session",
                                              "request_id": "compound-" + outcome})
            assert result["state"] == expected_state, (outcome, result)
            assert skills.started == ["解锁"], (outcome, skills.started)
    print("  解锁后起飞预览按已确认步骤提交；成功后复检解锁遥测，拒绝/失败/取消均停止 ✅")

    class CircleSkills(CompoundSkills):
        def list_skills(self):
            return super().list_skills() + [
                {"manifest": {"id": "geometry", "requires": ["telemetry.local_position", "control.velocity"],
                              "parameters": {"instruction": ""}}, "enabled": True},
            ]

    for outcome in ("completed", "rejected"):
        target = telemetry_store()
        control = CompoundControl()
        skills = CircleSkills(target, control, (outcome,))
        api = FakeApi(error=ApiError("unexpected", "不应调用模型"))
        agent = AgentOrchestrator(api, control, target, limits, skill_manager=skills)
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Runtime(AppConfig(skills_root=os.path.join(tmp, "skills")),
                              telemetry=target, manage_link=False)
            runtime.control, runtime.skills, runtime.agent = control, skills, agent
            runtime._started = True
            request = {"text": "绕个5m半径的圈然后返航", "vehicle": KEY.to_dict()}
            query = runtime.chat_ask(dict(request, mode="query"))
            assert query["sent_controls"] == 0 and not skills.started
            vague = runtime.chat_ask(dict(request, mode="execute", text="我要执行该操作"))
            assert vague["error"]["code"] == "instruction_required" and not skills.started
            result = runtime.chat_ask(dict(request, mode="execute"))
            assert "preview_id" not in result and not runtime._previews and api.calls == 0
            assert skills.started[0] == "绕个5m半径的圈"
            if outcome == "completed":
                assert result["state"] == "completed" and skills.started[1:] == ["返航"]
            else:
                assert result["state"] == "failed" and len(skills.started) == 1

    class FakeSkillManager:
        def __init__(self):
            self.started = []
            self.stopped = []

        def start(self, skill_id, vehicle, parameters=None):
            self.started.append((skill_id, vehicle, parameters))
            return {"status": "running", "action_id": "s1"}

        def status(self, skill_id):
            return {"manifest": {"id": skill_id}, "status": "running",
                    "action_id": "s1", "error": ""}

        def stop(self, skill_id):
            self.stopped.append(skill_id)
            return {}

    # QGC 基础操作语义解析
    takeoff = plan_qgc_operation("起飞 6m")
    assert takeoff["kind"] == "takeoff" and takeoff["flight_altitude_m"] == 6.0
    assert plan_qgc_operation("解锁")["kind"] == "arm"
    assert plan_qgc_operation("上锁")["kind"] == "disarm"
    assert plan_qgc_operation("返航")["kind"] == "rtl"
    assert plan_qgc_operation("降落")["kind"] == "land"
    goto = plan_qgc_operation("飞到 47.397742, 8.545594, 20m")
    assert goto["kind"] == "goto" and abs(goto["latitude_deg"] - 47.397742) < 1e-6
    assert abs(goto["longitude_deg"] - 8.545594) < 1e-6 and goto["altitude_m"] == 20.0
    try:
        plan_qgc_operation("随便动一下")
    except ControlError as exc:
        assert exc.code == "invalid_operation"
    else:
        raise AssertionError("未知操作应拒绝")
    print("  QGC 基础操作语义解析 ✅")

    compound = plan_qgc_operations("解锁，然后起飞10m")
    assert [item["kind"] for item in compound] == ["arm", "takeoff"]
    assert compound[1]["flight_altitude_m"] == 10.0
    for wording in ("解锁起飞", "解锁后起飞", "解锁后起飞5米", "解锁后起飞 7m"):
        operations = plan_qgc_operations(wording)
        assert [item["kind"] for item in operations] == ["arm", "takeoff"], (wording, operations)
    assert plan_qgc_operations("解锁后起飞5米")[1]["flight_altitude_m"] == 5.0
    clockwise = plan_geometry("画 r=10m 的圆")
    counterclockwise = plan_geometry("逆时针画一个圆半径10m")
    assert counterclockwise["direction"] == "counterclockwise"
    assert clockwise["intent"]["path"][0][1] == -counterclockwise["intent"]["path"][0][1]
    assert abs(counterclockwise["intent"]["path"][-1][0]) < 1e-6
    assert abs(counterclockwise["intent"]["path"][-1][1]) < 1e-6
    print("  复合 QGC 指令与顺/逆时针几何语义解析 ✅")

    mission_catalog = {
        "qgc_ops": {"id": "qgc_ops", "enabled": True,
                    "requires": ["telemetry.heartbeat"],
                    "provides": ["motion.arm", "motion.takeoff", "motion.rtl"],
                    "parameters": {"instruction": ""}, "preconditions": [],
                    "completion": "none", "description": ""},
        "patrol": {"id": "patrol", "enabled": True,
                   "requires": ["telemetry.local_position", "control.velocity"],
                   "provides": ["navigation.area_patrol"],
                   "parameters": {"radius_m": 100}, "preconditions": ["airborne"],
                   "completion": "rtl", "description": ""},
    }
    raw_mission = {
        "schema_version": 2, "vehicle": KEY.to_dict(),
        "steps": [{"id": "patrol", "skill_id": "patrol",
                   "parameters": {"radius_m": 100}, "depends_on": []}],
        "unresolved": [],
    }
    mission = parse_mission(raw_mission, KEY, mission_catalog, 8)
    class GroundSnapshot:
        armed = False
        landed_state = None
    expanded = normalize_lifecycle(mission, GroundSnapshot(), mission_catalog, 8)
    assert [step.skill_id for step in expanded.steps] == [
        "qgc_ops", "qgc_ops", "patrol", "qgc_ops",
    ]
    assert [expanded.steps[i].parameters.get("instruction") for i in (0, 1, 3)] == [
        "解锁", "起飞 5m", "返航",
    ]
    for mutated, code in (
        ({**raw_mission, "steps": [{"skill_id": "missing", "parameters": {}}]}, "skill_missing"),
        ({**raw_mission, "steps": [{"skill_id": "patrol", "parameters": {"bad": 1}}]}, "invalid_parameters"),
        ({**raw_mission, "steps": [{"id": "x", "skill_id": "patrol", "parameters": {},
                                     "depends_on": ["future"]}]}, "invalid_dependency"),
    ):
        try:
            parse_mission(mutated, KEY, mission_catalog, 8)
        except PlanError as exc:
            assert exc.code == code, (exc.code, code)
        else:
            raise AssertionError(f"MissionPlan 应拒绝：{code}")
    disabled_catalog = {key: dict(value) for key, value in mission_catalog.items()}
    disabled_catalog["patrol"] = dict(disabled_catalog["patrol"], enabled=False)
    try:
        parse_mission(raw_mission, KEY, disabled_catalog, 8)
    except PlanError as exc:
        assert exc.code == "skill_disabled"
    else:
        raise AssertionError("停用 Skill 应在计划阶段被拒绝")
    print("  MissionPlan 目录白名单、参数、依赖与生命周期归一化 ✅")

    # QGC 操作经 SkillManager 路由
    class QgcSkillManager(FakeSkillManager):
        def list_skills(self):
            return [{"manifest": mission_catalog["qgc_ops"], "enabled": True}]

        def status(self, skill_id):
            return {"manifest": {"id": skill_id}, "status": "running",
                    "action_id": "s1", "error": "", "enabled": True}

    qgc_skills = QgcSkillManager()
    control = FakeControl()
    orchestrator = AgentOrchestrator(
        FakeApi(error=ApiError("should_not_call", "不应调用模型")),
        control, store, limits, skill_manager=qgc_skills,
    )
    result = orchestrator.ask("起飞 6m", KEY)
    assert result["state"] == "preview" and result["plan"]["kind"] == "qgc_ops"
    assert not qgc_skills.started
    assert not control.submitted
    print("  QGC 自然语言自动路由到 qgc_ops Skill ✅")

    qgc_skills = QgcSkillManager()
    control = FakeControl()
    orchestrator = AgentOrchestrator(
        FakeApi(error=ApiError("should_not_call", "不应调用模型")),
        control, store, limits, skill_manager=qgc_skills,
    )
    result = orchestrator.ask("解锁，然后起飞10m", KEY)
    assert result["state"] == "preview" and len(result["plan"]["operations"]) == 2
    assert not qgc_skills.started and not control.submitted
    print("  复合 QGC 指令经两个串行 Skill 步骤执行 ✅")

    class StepSkillManager(QgcSkillManager):
        def status(self, skill_id):
            number = max(1, len(self.started))
            return {"manifest": {"id": skill_id}, "status": "running",
                    "action_id": f"step-action-{number}", "error": "", "enabled": True}

    class FailSecondControl(FakeControl):
        def status(self, action_id):
            if action_id == "step-action-2":
                return {"action_id": action_id, "state": "failed", "terminal": True,
                        "reason_code": "simulated_failure", "message": "second failed"}
            return super().status(action_id)

    step_skills = StepSkillManager()
    control = FailSecondControl()
    orchestrator = AgentOrchestrator(
        FakeApi(error=ApiError("should_not_call", "不应调用模型")),
        control, store, limits, skill_manager=step_skills,
    )
    result = orchestrator.ask("解锁，然后起飞10m，然后返航", KEY)
    assert result["state"] == "preview" and len(result["plan"]["operations"]) == 3
    assert not step_skills.started, "确认前不得启动任何步骤"
    print("  多 Skill 任务中途失败后停止后续步骤 ✅")

    control = FakeControl()
    orchestrator = AgentOrchestrator(FakeApi(valid), control, store, limits)
    result = orchestrator.ask("巡视附近100m的地区", KEY)
    assert result["state"] == "failed" and result["sent_controls"] == 0
    assert result["error"]["code"] == "capability_missing" and not control.submitted
    result = orchestrator.ask("穿越这片森林到达目标", KEY)
    assert result["state"] == "failed" and result["sent_controls"] == 0
    assert "navigation.obstacle_avoidance" in result["error"]["message"]
    print("  未部署巡视/避障能力在首个控制前明确拒绝 ✅")

    class MissionSkillManager(QgcSkillManager):
        def __init__(self, extra):
            super().__init__()
            self.extra = extra

        def list_skills(self):
            return super().list_skills() + [
                {"manifest": self.extra, "enabled": True},
            ]

    patrol_manifest = dict(mission_catalog["patrol"], preconditions=[], completion="none")
    patrol_manager = MissionSkillManager(patrol_manifest)
    model_mission = json.dumps(raw_mission, ensure_ascii=False)
    control = FakeControl()
    orchestrator = AgentOrchestrator(
        FakeApi(model_mission), control, store, limits, skill_manager=patrol_manager,
    )
    result = orchestrator.ask("巡视附近100m的地区", KEY)
    assert result["state"] == "preview" and result["confirmation_required"] is True, result
    assert not patrol_manager.started and not control.submitted

    obstacle_manifest = {
        "id": "avoidance", "enabled": True, "requires": ["sensor.vision"],
        "provides": ["navigation.obstacle_avoidance"], "parameters": {"target": ""},
        "preconditions": [], "completion": "none", "description": "",
    }
    obstacle_manager = MissionSkillManager(obstacle_manifest)
    obstacle_plan = json.dumps({
        "schema_version": 2, "vehicle": KEY.to_dict(),
        "steps": [{"id": "avoid", "skill_id": "avoidance",
                   "parameters": {"target": "目标"}, "depends_on": []}],
        "unresolved": [],
    }, ensure_ascii=False)
    control = FakeControl()
    orchestrator = AgentOrchestrator(
        FakeApi(obstacle_plan), control, store, limits, skill_manager=obstacle_manager,
    )
    result = orchestrator.ask("穿越这片森林到达目标", KEY)
    assert result["state"] == "failed" and result["sent_controls"] == 0
    assert result["error"]["code"] == "capability_missing"
    assert not obstacle_manager.started and not control.submitted
    print("  模型 MissionPlan 动态 Skill 选择及静态能力全计划预检 ✅")

    # 几何语义经已部署 Skill 路由（有 SkillManager 时不直接提交 trajectory）
    skills = FakeSkillManager()
    control = FakeControl()
    orchestrator = AgentOrchestrator(
        FakeApi(error=ApiError("should_not_call", "不应调用模型")),
        control, store, limits, skill_manager=skills,
    )
    result = orchestrator.ask("画 r=10m 的圆", KEY)
    assert result["state"] == "preview" and result["plan"]["kind"] == "geometry"
    assert not skills.started and not control.submitted
    print("  几何请求确认前保持只读预览 ✅")

    control = FakeControl()
    # 取消
    control = FakeControl()
    cancel = threading.Event()
    cancel.set()
    orchestrator = AgentOrchestrator(FakeApi(valid), control, store, limits)
    result = orchestrator.ask("向前", KEY, cancel_event=cancel)
    assert result["state"] == "cancelled" and not control.submitted
    print("  已取消的对话不会启动控制 ✅")
    print("AI 编排测试全部通过 ✅")


def test_forward_goal_aliases():
    store = telemetry_store()
    attitude = build(m2.MAVLink_attitude_message(1, 0, 0, 0, 0, 0, 0))
    store.ingest(PacketEvent(
        link_id="primary", direction=DIRECTION_UP,
        source=("127.0.0.2", 18570), destination=("127.0.0.1", 14550),
        received_monotonic=time.monotonic(), raw=attitude, origin="px4",
    ))
    with tempfile.TemporaryDirectory() as tmp:
        profile = Path(tmp) / "mission.json"
        profile.write_text(json.dumps({
            "environment": "open_sim", "allow_open_sim": True,
            "guards": {"geofence_guard": {"bounds_ned": "[[-30,30],[-30,30],[-10,1]]"}},
        }))
        runtime = Runtime(AppConfig(skills_root=str(Path(tmp) / "skills"), mission_profile=str(profile)),
                          telemetry=store, manage_link=False)
        runtime.start(start_ipc=False)
        try:
            request = {"mode": "execute", "vehicle": KEY.to_dict()}
            for text, distance in (("直行20m", 20), ("目标前方20m", 20),
                                   ("前进10m", 10), ("前行10m", 10)):
                result = runtime.chat_ask(dict(request, text=text))
                assert result["state"] == "confirmation_required", result
                assert result["sent_controls"] == 0
                assert json.loads(result["plan"]["steps"][-1]["parameters"]["waypoints_ned"]) == [[distance, 0, -2]]
            for text in ("避障直行20m", "直行20m并且避障"):
                result = runtime.chat_ask(dict(request, text=text))
                assert result["error"]["code"] == "guard_required", result
                assert "没有可用的避障护航" in result["error"]["message"], result
                assert result["sent_controls"] == 0 and "preview_id" not in result
            runtime.config.mission_profile = ""
            request.update(text="直行20m并且避障", session_id="fence-dialogue")
            missing = runtime.chat_ask(request)
            assert missing["error"]["code"] == "fence_configuration_required", missing
            configured = runtime.chat_ask(dict(request, text="设置围栏 [[-30,30],[-30,30],[-10,1]]"))
            assert configured["state"] == "completed" and configured["sent_controls"] == 0
            assert runtime.chat_ask(request)["error"]["code"] == "guard_required"
            assert runtime.chat_ask(dict(request, session_id="elsewhere"))["error"]["code"] == "fence_configuration_required"

            runtime.sensors.ingest(KEY, "lidar", {
                "calibration_id": CALIBRATION_ID, "raw_ref": "sim-test:1", "sequence": 1,
                "clock_domain": "host_monotonic", "sample_time": time.monotonic(),
                "frame_id": "BODY_FRD", "unit": "m", "summary": {"sectors": [[-180, 180, 8]]},
            })
            runtime.gazebo_lidar.matches = lambda vehicle: vehicle == KEY
            for text in (request["text"], "前进10m", "前行10m"):
                sim = runtime.chat_ask(dict(request, text=text, session_id="local-simulation"))
                assert sim["state"] == "confirmation_required" and sim["sent_controls"] == 0, sim
                assert sim["plan"]["guards"] == {"lidar_avoid": {}}
                assert sim["plan"]["steps"][-1]["parameters"]["require_avoidance"] is True
            runtime.sensors.ingest(KEY, "front_depth", {
                "calibration_id": DEPTH_CALIBRATION_ID, "raw_ref": "sim-depth:1", "sequence": 1,
                "clock_domain": "host_monotonic", "sample_time": time.monotonic(),
                "frame_id": "BODY_FRD", "unit": "m", "summary": {"sectors": [[-34, 34, 7]]},
            })
            depth = runtime.chat_ask(dict(request, text="前进10米，深度避障", session_id="local-simulation"))
            assert depth["state"] == "confirmation_required" and depth["sent_controls"] == 0, depth
            assert depth["plan"]["guards"] == {"depth_avoid": {}}

            scene_profile = Path(__file__).resolve().parents[1] / "simulation/gazebo_classic/mission_profile.json"
            runtime.gazebo_lidar.mission_profile_path = lambda vehicle: scene_profile if vehicle == KEY else None
            waypoint = runtime.chat_ask(dict(request, text="飞到P1", session_id="map-course"))
            survey = runtime.chat_ask(dict(request, text="巡检R1", session_id="map-course"))
            for result in (waypoint, survey):
                assert result["state"] == "confirmation_required" and result["sent_controls"] == 0, result
                assert result["plan"]["scene_profile"] == str(scene_profile)
            assert json.loads(waypoint["plan"]["steps"][-1]["parameters"]["waypoints_ned"]) == [[0, -6, -3]]
            assert json.loads(survey["plan"]["steps"][-1]["parameters"]["region_ne"]) == [[6, -6], [14, -2]]
            sequence = runtime.chat_ask(dict(request, session_id="return-and-land", text=(
                "解锁，起飞2.5m,前进10m避障，避障返回起点上空4m盘旋3m半径圆，"
                "寻找ArUco 7 找到识别后精准降落"
            )))
            assert sequence["state"] == "confirmation_required" and sequence["sent_controls"] == 0, sequence
            plan = sequence["plan"]
            assert set(plan["guards"]) == {"geofence_guard", "lidar_avoid"}
            by_phase = {step.get("phase"): step for step in plan["steps"]}
            assert json.loads(by_phase["前进避障"]["parameters"]["waypoints_ned"]) == [[10, 0, -4.5]]
            assert json.loads(by_phase["到达返场高度"]["parameters"]["waypoints_ned"]) == [[10, 0, -6]]
            assert json.loads(by_phase["避障返场"]["parameters"]["waypoints_ned"]) == [[0, 0, -6]]
            assert by_phase["绕起点盘旋"]["parameters"]["radius_m"] == 3
            assert by_phase["识别标记并精准降落"]["parameters"]["target_id"] == "7"
            assert by_phase["识别标记并精准降落"]["wait_for_marker"]
            assert by_phase["绕起点盘旋"]["marker_landing_id"] == by_phase["识别标记并精准降落"]["id"]
            standalone = dict(request, session_id="standalone")
            front_with_comma = runtime.chat_ask(dict(standalone, text=",前进10m避障"))
            assert front_with_comma["state"] == "confirmation_required", front_with_comma
            missing_home = runtime.chat_ask(dict(standalone, text="返回起点上空"))
            assert missing_home["error"]["code"] == "home_unavailable", missing_home
            store.ingest(PacketEvent(
                link_id="primary", direction=DIRECTION_UP, source=("127.0.0.2", 18570),
                destination=("127.0.0.1", 14550), received_monotonic=time.monotonic(), origin="px4",
                raw=build(m2.MAVLink_home_position_message(0, 0, 0, 2, 3, .25, [1, 0, 0, 0], 0, 0, 0)),
            ))
            for text in ("返回起点上空", "避障返回起点上空"):
                result = runtime.chat_ask(dict(standalone, text=text))
                assert result["state"] == "confirmation_required" and result["sent_controls"] == 0, result
                assert json.loads(result["plan"]["steps"][-1]["parameters"]["waypoints_ned"]) == [[2, 3, -2]]
            for text, center in (("盘旋3m半径圆", [0, 0]), ("避障返回起点上空4m盘旋3m半径圆", [2, 3])):
                result = runtime.chat_ask(dict(standalone, text=text))
                assert result["state"] == "confirmation_required" and result["sent_controls"] == 0, result
                steps = result["plan"]["steps"]
                assert json.loads(steps[-1]["parameters"]["poi_ne"]) == center
                assert steps[-1]["parameters"]["radius_m"] == 3
                if len(steps) > 2:
                    assert json.loads(steps[-2]["parameters"]["waypoints_ned"]) == [[2, 3, -3.75]]
            landing = runtime.chat_ask(dict(standalone, text="找ArUco 7 找到识别后精准降落"))
            assert landing["state"] == "confirmation_required" and landing["sent_controls"] == 0, landing
            assert landing["plan"]["steps"][-1]["wait_for_marker"]
            parallel = runtime.chat_ask(dict(standalone, text="盘旋 3 米半径圆，同时寻找 ArUco 7，识别成功后精准降落"))
            steps = parallel["plan"]["steps"]
            assert [step["skill_id"] for step in steps] == ["flight_check", "orbit_poi", "aruco_land"]
            assert steps[1]["marker_landing_id"] == steps[2]["id"]
            waiting = Decision("waiting", "battery_pending", "等待电量遥测")
            with patch.object(runtime.missions, "_readiness", return_value=waiting):
                runtime.missions.start(waypoint["plan"], KEY, runtime.control.intent_generation,
                                       threading.Event(), "standalone")
                busy = runtime.chat_ask(dict(standalone, text="找ArUco 7 找到识别后精准降落"))
                assert busy["error"]["code"] == "mission_busy" and "preview_id" not in busy, busy
                assert "等待电量遥测" in busy["error"]["message"] and "暂停任务" in busy["error"]["message"]
                claimed = runtime.confirm_preview({"preview_id": landing["preview_id"], "request_id": "busy-landing",
                                                   "vehicle": KEY.to_dict(), "session_id": "standalone"})
                assert claimed["error"]["code"] == "mission_busy", claimed
                assert runtime.chat_ask(dict(standalone, text="暂停任务"))["state"] == "completed"
                deadline = time.monotonic() + 2
                while runtime.missions.active and time.monotonic() < deadline:
                    time.sleep(.01)
                assert runtime.mission_status(standalone)["mission"]["state"] == "paused"
                retry = runtime.chat_ask(dict(standalone, text="找ArUco 7 找到识别后精准降落"))
                assert retry["state"] == "confirmation_required" and retry["sent_controls"] == 0, retry
            _check_orbit_submission(runtime, standalone)
            runtime.gazebo_lidar.mission_profile_path = lambda vehicle: None
            assert runtime.missions._readiness(waypoint["plan"], KEY, "map-course").code == "simulation_changed"
        finally:
            runtime.stop()


def _check_orbit_submission(runtime, request):
    session_id = request["session_id"]
    orbit_plan = runtime.chat_ask(dict(request, text="盘旋3m半径圆"))["plan"]
    search = dict(request, text="寻找 ArUco 7，找到后精准降落")
    orbit_ready = threading.Event()
    orbit_release = threading.Event()
    orbit_id = orbit_plan["steps"][-1]["id"]

    def run(runtime, mission_id, plan, vehicle, generation, cancel, progress, orbit_landing_step):
        progress(mission_id, "running", [{"id": orbit_id, "skill_id": "orbit_poi", "state": "running",
                                          "accepts_marker_handoff": True}], 0)
        orbit_ready.set()
        orbit_release.wait(2)
        return {"state": "completed"}

    with (patch("qgc_agent.missions.service.execute", side_effect=run) as execute,
          patch.object(runtime.missions, "_readiness", return_value=READY)):
        try:
            started = runtime.missions.start(orbit_plan, KEY, runtime.control.intent_generation,
                                             threading.Event(), session_id)
            mission_id = started["mission_id"]
            assert orbit_ready.wait(1)
            assert runtime.chat_ask(dict(search, session_id="elsewhere"))["error"]["code"] == "mission_busy"
            first = runtime.chat_ask(search)
            second = runtime.chat_ask(search)
            assert first["state"] == "confirmation_required" and first["sent_controls"] == 0
            assert first["plan"]["orbit_handoff"] == {"mission_id": mission_id, "step_id": orbit_id}
            assert runtime.missions._orbit_landing_step(mission_id, orbit_id) is None
            params = {"vehicle": KEY.to_dict(), "session_id": session_id}
            accepted = runtime.confirm_preview(dict(params, preview_id=first["preview_id"], request_id="orbit-first"))
            assert accepted["state"] == "running" and accepted["mission_id"] == mission_id
            assert accepted["sent_controls"] == 0 and execute.call_count == 1
            attached = runtime.missions._orbit_landing_step(mission_id, orbit_id, close=True)
            assert attached["parameters"]["target_id"] == "7" and attached["depends_on"] == [orbit_id]
            stale = runtime.confirm_preview(dict(params, preview_id=second["preview_id"], request_id="orbit-second"))
            assert stale["error"]["code"] == "orbit_handoff_unavailable", stale
        finally:
            orbit_release.set()
            deadline = time.monotonic() + 2
            while runtime.missions.active and time.monotonic() < deadline:
                time.sleep(.01)


def test_marker_landing_handoff():
    plan = {"total_duration_s": 30, "min_battery_percent": 25, "guards": {}, "steps": [
        {"id": "orbit", "skill_id": "orbit_poi", "parameters": {}, "depends_on": [], "marker_landing_id": "land"},
        {"id": "fallback", "skill_id": "path_cruise", "parameters": {}, "depends_on": ["orbit"]},
        {"id": "land", "skill_id": "aruco_land", "depends_on": ["fallback"], "wait_for_marker": True,
         "parameters": {"target_id": "7", "marker_size_m": .8, "calibration_id": "down-test"}},
    ]}
    detection = {"id": "7", "kind": "aruco", "confidence": .95, "position_ned": [0, 0, 0], "marker_size_m": .8}
    for mode, early, expected in (("AUTO.LOITER", True, ["orbit_poi", "aruco_land"]),
                                  ("AUTO.LOITER", False, ["orbit_poi", "path_cruise", "aruco_land"]),
                                  ("MANUAL", True, ["orbit_poi"])):
        runtime = Mock(clock=lambda: 100)
        orbit_status = iter([{"status": "running", "running": True, "action_id": "orbit-action"}])
        runtime.skills.status.side_effect = lambda skill: (
            next(orbit_status, {"status": "completed", "action_id": "orbit-action"}) if skill == "orbit_poi" else
            {"status": "completed", "result": {"landed_confirmed": skill == "aruco_land"}}
        )
        running_action = {"state": "active"}
        stopped_action = {"state": "cancelled" if early else "completed", "terminal": True,
                          "stop_confirmed": True, "reason_code": "skill_handoff" if early else ""}
        runtime.control.status.side_effect = [running_action, stopped_action, stopped_action]
        runtime.control.active_action_id.return_value = None
        frame = {"id": "down_rgb", "health": "OK", "calibration_id": "down-test", "sample_time": 100}
        runtime.sensors.read.side_effect = [dict(frame, summary={"detections": [detection] if early else [
            dict(detection, id="8")]}), dict(frame, summary={"detections": [detection]})]
        with (patch("qgc_agent.missions.execution.execution._check_live", return_value=SimpleNamespace(mode=mode)),
              patch("qgc_agent.missions.execution.execution.time.sleep")):
            result = execute(runtime, "mission", plan, KEY, 0, threading.Event(), Mock())
        assert [call.args[0] for call in runtime.skills.start.call_args_list] == expected, result
        if mode == "MANUAL":
            assert result["error"]["code"] == "orbit_stop_unconfirmed"
        else:
            assert result["steps"][-1]["result"]["landed_confirmed"], result
            if early:
                assert result["steps"][0]["result"]["ended_by"] == "marker_detected"
    print("  盘旋同时识别，HOLD 后交接；未识别走回中心，人工模式不接管 ✅")


if __name__ == "__main__":
    main()
