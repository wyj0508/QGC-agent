"""E0 六步协议：同一 Runtime 路由分别由 UI 适配器与 MCP 工具调用。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qgc_agent.config import AppConfig, ApiConfig, ConfigService  # noqa: E402
from qgc_agent.control import ControlRequest  # noqa: E402
from qgc_agent.runtime import Runtime  # noqa: E402
from qgc_agent.telemetry import TelemetryStore, VehicleKey  # noqa: E402
from test_api import LocalFakeApi  # noqa: E402
from test_mcp import FakeRelay, refresh  # noqa: E402
from qgc_agent.mcp_server import McpServer  # noqa: E402

KEY = VehicleKey("primary", 1, 1)


class FakeControl:
    def __init__(self):
        self.intent_generation = 0
        self.submitted = []
        self.cancelled = []
        self.active = None
        self.fail_code = None

    def preflight(self, request):
        if self.fail_code:
            from qgc_agent.control import ControlError
            raise ControlError(self.fail_code, "模拟前提不满足")
        assert request.vehicle == KEY

    def submit(self, request, **_kwargs):
        self.submitted.append(request)
        action_id = f"action-{len(self.submitted)}"
        self.active = {"action_id": action_id, "kind": request.kind, "state": "active"}
        return type("Result", (), {"to_dict": lambda _self: dict(self.active)})()

    def active_action_id(self):
        return self.active["action_id"] if self.active else None

    def status(self, _action_id=None):
        return {"active": self.active, "recent": []}

    def cancel(self, action_id=None):
        self.cancelled.append(action_id)
        self.active = None
        return {"ok": True}


class FakeSkills:
    def __init__(self, control):
        self.control = control
        self.started = []

    def status(self, _skill_id):
        return {"enabled": True, "status": "enabled"}

    def start(self, skill_id, vehicle, parameters=None):
        self.started.append((skill_id, vehicle.to_dict(), parameters))
        plan = __import__("qgc_agent.geometry", fromlist=["plan_geometry"]).plan_geometry(
            parameters["instruction"])
        request = ControlRequest.from_dict(plan["intent"], vehicle=vehicle)
        result = self.control.submit(request)
        return {"state": "running", "action_id": result.to_dict()["action_id"]}


class DirectRuntimeClient:
    def __init__(self, runtime):
        self.runtime = runtime

    def call(self, method, params, request_id=None):
        try:
            return {"ok": True, "result": self.runtime.dispatch(method, params)}
        except Exception as exc:
            return {"ok": False, "error": getattr(exc, "to_dict", lambda: {
                "code": "runtime_error", "message": str(exc)})()}


def mcp_call(server, name, args):
    result = server._tools_call({"name": name, "arguments": args})
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


def run_flow(adapter: str) -> dict:
    api = LocalFakeApi()
    store = TelemetryStore(link_id="primary")
    refresh(store)
    config = AppConfig()
    with tempfile.TemporaryDirectory() as tmp:
        config.skills_root = os.path.join(tmp, "skills")
        config.api = ApiConfig(enabled=True, base_url=api.base_url, model="fake-model",
                               timeout_s=1.0, secret_ref="env:QGC_AGENT_TEST_FAKE_KEY")
        runtime = Runtime(config, relay=FakeRelay(), telemetry=store,
                          manage_link=False, socket_path=os.path.join(tmp, "runtime.sock"))
        runtime.api = __import__("qgc_agent.agent.api", fromlist=["OpenAICompatibleClient"]).OpenAICompatibleClient(
            config.api, api_key="local-fake-key")
        runtime.agent.api = runtime.api
        runtime.control = FakeControl()
        runtime.agent.control = runtime.control
        runtime.skills = FakeSkills(runtime.control)
        runtime.agent.skill_manager = runtime.skills
        runtime._started = True
        session = f"e0-{adapter}"
        vehicle = KEY.to_dict()
        ui_window = None
        ui_app = None
        ui_results = []
        if adapter == "mcp":
            server = McpServer(DirectRuntimeClient(runtime))
            confirm_counter = [0]

            def ask(text):
                return mcp_call(server, "chat.ask", {"text": text, "vehicle": vehicle,
                                                        "session_id": session})
            def confirm(preview_id):
                confirm_counter[0] += 1
                return mcp_call(server, "preview.confirm", {"preview_id": preview_id,
                    "session_id": session, "request_id": f"confirm-{adapter}-{confirm_counter[0]}"})
            def cancel(preview_id):
                return mcp_call(server, "preview.cancel", {"preview_id": preview_id,
                                                              "session_id": session})
        elif adapter == "ui":
            from PyQt5.QtWidgets import QApplication
            from qgc_agent.ui import MainWindow

            ui_app = QApplication.instance() or QApplication([])
            service = ConfigService(os.path.join(tmp, "ui-config.json"),
                                   legacy_reader=lambda: None)
            service.save(config)
            ui_window = MainWindow(service)
            ui_window.runtime = runtime
            ui_window._chat_session_id = session
            ui_window.telemetry.update_snapshots(runtime.vehicle_list())
            ui_window.chat_result_signal.connect(ui_results.append)
            ui_window.show()
            ui_app.processEvents()

            def wait_ui_result(index):
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline:
                    ui_app.processEvents()
                    if len(ui_results) > index:
                        event = ui_results[index]
                        return event[3] if isinstance(event, tuple) and len(event) == 4 else event
                    time.sleep(0.005)
                raise AssertionError("Qt UI chat request timed out")

            def ask(text):
                before = len(ui_results)
                ui_window._on_chat_send(text)
                return wait_ui_result(before)

            def confirm(preview_id):
                assert str(ui_window.chat.confirm_preview_btn.property("preview_id")) == preview_id
                before = len(ui_results)
                ui_window.chat.confirm_preview_btn.click()
                return wait_ui_result(before)

            def cancel(preview_id):
                return runtime.cancel_preview({"preview_id": preview_id, "session_id": session})

        else:
            confirm_counter = [0]
            def ask(text):
                return runtime.chat_ask({"text": text, "vehicle": vehicle, "session_id": session})
            def confirm(preview_id):
                confirm_counter[0] += 1
                return runtime.confirm_preview({"preview_id": preview_id, "session_id": session,
                                                "request_id": f"confirm-{adapter}-{confirm_counter[0]}"})
            def cancel(preview_id):
                return runtime.cancel_preview({"preview_id": preview_id, "session_id": session})

        try:
            generation0 = runtime.control.intent_generation
            one = ask("现在电量、模式和高度是多少？")
            assert one["intent"] == "status" and not runtime.control.submitted
            if adapter == "ui":
                assert ui_window.chat.state_label.text() == "状态查询完成"

            api.enqueue("只解释起飞5米的一般操作步骤，不发送控制。")
            two = ask("起飞5米会怎么操作？只解释，不执行。")
            assert two["state"] == "completed" and two["sent_controls"] == 0
            assert not runtime.control.submitted
            if adapter == "ui":
                assert ui_window.chat.state_label.text() == "聊天已完成"
            model_plan = '{"schema_version":99,"steps":[]}'
            for safe_text in ("不要起飞5米。", "他说‘起飞5米’，我只是引用。"):
                if "引用" in safe_text:
                    api.enqueue(model_plan)
                safe_result = ask(safe_text)
                assert safe_result["state"] == "completed" and safe_result["sent_controls"] == 0
                assert not runtime.control.submitted

            three = ask("给我预览一个边长3米的方形，不要飞。")
            assert three["state"] == "preview" and three["preview_id"]
            assert not runtime.control.submitted
            if adapter == "ui":
                assert three["preview_id"] == ui_window._pending_preview_id
                assert "就绪" in ui_window.chat.preview_state_label.text()

            for safe_text in (
                "不要执行刚才预览。",
                "如果取消预览会怎样？",
                "他说‘执行刚才预览’，我只是在引用。",
            ):
                api.enqueue("这是关于预览的普通说明，不会改变预览状态。")
                safe = ask(safe_text)
                assert safe["state"] == "completed" and safe.get("chat") is True, (safe_text, safe)
                assert not runtime.control.submitted and not runtime.control.cancelled
                assert runtime.control.active_action_id() is None
                assert runtime.control.intent_generation == generation0
                assert runtime.preview_status({"preview_id": three["preview_id"],
                                               "session_id": session})["state"] == "ready"

            prompt = ask("执行刚才预览")
            assert prompt["state"] == "confirmation_required"
            assert not runtime.control.submitted and not runtime.skills.started
            if adapter == "ui":
                assert ui_window.chat.confirm_preview_btn.isVisible()
                assert ui_window.chat.confirm_preview_btn.property("preview_id") == three["preview_id"]
            committed = confirm(three["preview_id"])
            assert committed["state"] == "running" and len(runtime.control.submitted) == 1
            action_id = runtime.control.active_action_id()
            generation_during = runtime.control.intent_generation

            five = ask("现在是什么模式？")
            assert five["intent"] == "status" and five["fields"]["mode"]["value"] == "POSCTL"
            assert runtime.control.active_action_id() == action_id
            assert runtime.control.intent_generation == generation_during
            if adapter == "ui":
                assert ui_window.chat.state_label.text() == "飞行进行中"
                assert "action-1" in ui_window.chat.action_state_label.text()

            six_preview = ask("给我预览一个边长2米的方形，不要飞。")
            six = ask("取消，不执行")
            assert six["state"] == "cancelled" and not runtime.control.cancelled
            assert runtime.preview_status({"preview_id": six_preview["preview_id"],
                                           "session_id": session})["state"] == "cancelled"
            assert len(runtime.control.submitted) == 1
            if adapter == "ui":
                assert not ui_window.chat.confirm_preview_btn.isVisible()
                assert ui_window.chat.state_label.text() == "飞行进行中"
                assert "已取消" in ui_window.chat.preview_state_label.text()

            blocked_preview = ask("给我预览一个边长2米的方形，不要飞。")
            runtime.control.fail_code = "not_airborne"
            blocked_prompt = ask("执行刚才预览")
            assert blocked_prompt["state"] == "confirmation_required"
            blocked = confirm(blocked_preview["preview_id"])
            assert blocked["state"] == "failed" and len(runtime.control.submitted) == 1
            runtime.control.fail_code = None

            # 固定假响应的畸形计划与超时分支均必须零控制。
            api.enqueue('{"schema_version":99,"steps":[]}')
            malformed = ask("向前")
            assert malformed["state"] == "failed" and malformed["error"]["code"] == "invalid_plan"
            assert malformed.get("sent_controls", 0) == 0 and len(runtime.control.submitted) == 1
            api.enqueue("late", delay_s=1.25)
            timeout = ask("向前")
            assert timeout["state"] == "failed" and timeout["error"]["code"] == "timeout", (timeout, api.requests)
            assert len(runtime.control.submitted) == 1
            assert runtime.control.intent_generation == generation0

            return {"adapter": adapter, "one": one, "two": two, "three": three,
                    "prompt": prompt, "committed": committed, "five": five,
                    "six": six, "action_id": action_id,
                    "preview_id": three["preview_id"],
                    "cancelled_preview_id": six_preview["preview_id"],
                    "generation_before": generation0, "generation_during": generation_during,
                    "submissions": len(runtime.control.submitted),
                    "cancel_calls": len(runtime.control.cancelled),
                    "control_send_count": len(runtime.control.submitted),
                    "api_request_count": len(api.requests)}
        finally:
            if ui_window is not None:
                ui_window.runtime = None
                ui_window.close()
                ui_app.processEvents()
            api.close()


def main():
    ui = run_flow("ui")
    mcp = run_flow("mcp")
    for result in (ui, mcp):
        assert result["submissions"] == 1 and result["cancel_calls"] == 0
        assert result["generation_before"] == result["generation_during"]
        assert result["one"]["intent"] == result["five"]["intent"] == "status"
        assert result["three"]["plan"]["geometry"]["shape"] == "square"
    assert ui["action_id"] and mcp["action_id"]
    evidence = [{key: result[key] for key in (
        "adapter", "preview_id", "cancelled_preview_id", "action_id",
        "generation_before", "generation_during", "control_send_count", "api_request_count")}
        for result in (ui, mcp)]
    print("  E0 逐步副作用证据：" + json.dumps(evidence, ensure_ascii=False))
    print("  E0 UI/MCP 六步意图一致：①②③⑤⑥零动作，④确认后恰好一次 ✅")
    print("  否定/引用/畸形计划/模型超时/提交前提拒绝均零新增提交 ✅")


if __name__ == "__main__":
    main()
