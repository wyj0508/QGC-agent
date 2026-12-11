"""GUI 冒烟测试（offscreen）：主页布局、设置窗口、API Key、假遥测与对话。"""

from __future__ import annotations

import os
import sys
import threading
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PyQt5.QtWidgets import QApplication  # noqa: E402

from qgc_agent.config import AppConfig, ConfigService  # noqa: E402
from qgc_agent.ui import MainWindow  # noqa: E402

SNAPSHOT = {
    "schema_version": 1,
    "key": {"link_id": "primary", "sysid": 1, "compid": 1},
    "mode": "POSCTL",
    "armed": True,
    "vehicle_type": 2,
    "heartbeat_age_s": 0.1,
    "heartbeat_fresh": True,
    "position_ned": {"value": [1.0, 2.0, -3.0], "fresh": True, "age_s": 0.1},
    "velocity_ned": {"value": [0.0, 0.0, 0.0], "fresh": True, "age_s": 0.1},
    "attitude": {"value": [0.0, 0.0, 0.0], "fresh": True, "age_s": 0.1},
    "battery": {"value": {"remaining_pct": 88}, "fresh": True, "age_s": 0.5},
    "gps": {"value": {"fix_type": 3, "satellites": 12}, "fresh": True, "age_s": 0.5},
    "capabilities": ["telemetry.heartbeat", "telemetry.local_position",
                     "control.velocity", "control.acceleration"],
}


class _Relay:
    backend_name = "fake"
    running = True

    def status(self):
        return {"backend": "fake", "stats": {
            "qgc_to_px4": 3, "px4_to_qgc": 5, "injected": 1, "errors": 0, "queue_drops": 0,
        }, "agent_identity": {"sysid": 254, "compid": 191}}


class _Control:
    active = None
    def __init__(self):
        self.cancelled = []
        self.results = {}
    def status(self, action_id=None):
        if action_id:
            return self.results.get(action_id, {})
        return {"active": self.active, "recent": []}

    def cancel(self, _action_id=None):
        self.cancelled.append(_action_id)
        return {"ok": True}


class _Skills:
    def list_skills(self):
        return [
            {"manifest": {"id": "geometry", "name": "几何路径", "version": "0.1.0",
                          "example_only": True},
             "status": "deployed", "error": "", "running": False, "enabled": True},
            {"manifest": {"id": "qgc_ops", "name": "QGC 基础操作", "version": "0.1.0"},
             "status": "deployed", "error": "", "running": False, "enabled": True},
        ]

    def deploy(self, _path):
        return {"id": "geometry", "name": "几何路径"}

    def start(self, _id, _vehicle, _params=None):
        return {}

    def stop(self, _id):
        return {}

    def remove(self, _id):
        return {}


class _Agent:
    def ask(self, text, vehicle, cancel_event=None):
        if "你好" in text:
            return {"state": "completed", "message": "你好！我是 QGC-Agent。", "chat": True,
                    "sent_controls": 0}
        if "画" in text:
            from qgc_agent.geometry import plan_geometry
            geometry = plan_geometry(text)
            return {
                "state": "completed",
                "geometry": geometry,
                "message": "几何路径完成",
            }
        return {
            "state": "completed",
            "message": "计划执行完成",
            "plan": {"steps": [
                {"kind": "velocity", "frame": "LOCAL_NED", "vector": [1, 0, 0],
                 "duration_s": 2.0},
                {"kind": "hold", "duration_s": 1.0},
            ], "total_duration_s": 3.0},
            "steps": [],
        }


class FakeRuntime:
    started = True
    backend_name = "fake"

    def __init__(self) -> None:
        self.config = AppConfig()
        self.relay = _Relay()
        self.control = _Control()
        self.skills = _Skills()
        self.agent = _Agent()
        self.stopped = False
        self.chat_calls = []
        self.confirm_calls = []
        self.cancel_preview_calls = []
        self.cancel_state = "cancelled"

    def chat_ask(self, params):
        self.chat_calls.append(params)
        text = params["text"]
        if params.get("mode") == "execute":
            return {"state": "completed", "message": "绕圈并返航已完成。", "sent_controls": 2}
        if text in ("解锁", "起飞", "解锁后起飞10m"):
            operations = ([{"operation": "arm", "kind": "arm"}] if text == "解锁" else
                          ([{"operation": "takeoff", "kind": "takeoff",
                             "flight_altitude_m": 10.0}] if text == "起飞" else
                          [{"operation": "arm", "kind": "arm"},
                           {"operation": "takeoff", "kind": "takeoff",
                            "flight_altitude_m": 10.0}]))
            preview_id = ("preview-seq-arm-1" if text == "解锁" and
                          sum(call["text"] == "解锁" for call in self.chat_calls) == 1 else
                          "preview-seq-arm-2" if text == "解锁" else
                          "preview-seq-takeoff" if text == "起飞" else "preview-ui-1")
            return {"state": "preview", "intent": "execute", "preview_id": preview_id,
                    "plan": {"kind": "qgc_ops", "operations": operations}, "sent_controls": 0}
        if "你好" in text:
            return {"state": "completed", "message": "你好！我是 QGC-Agent。",
                    "chat": True, "sent_controls": 0}
        if "模式" in text:
            return {"state": "completed", "intent": "status", "fields": {"mode": {
                "value": "POSCTL", "status": "fresh"}}, "sent_controls": 0,
                    "message": "飞行模式为 POSCTL。"}
        if any(marker in text for marker in ("不要执行刚才预览", "如果取消预览", "引用")):
            return {"state": "completed", "chat": True,
                    "message": "这是普通说明，预览状态未改变。", "sent_controls": 0}
        if "取消，不执行" in text:
            return {"state": "cancelled", "intent": "cancel_preview",
                    "preview_id": "preview-ui-1", "sent_controls": 0}
        if "执行刚才预览" in text:
            return {"state": "confirmation_required", "preview_id": "preview-ui-1",
                    "plan": {"schema_version": 1, "steps": [{"kind": "velocity",
                        "vector": [1, 0, 0], "duration_s": 2}], "total_duration_s": 2}}
        if "画" in text:
            from qgc_agent.geometry import plan_geometry
            return {"state": "preview", "preview_id": "preview-ui-1", "plan": {
                "kind": "geometry", "geometry": plan_geometry(text),
                "instruction": text}}
        return {"state": "preview", "preview_id": "preview-ui-1", "plan": {
            "schema_version": 1, "steps": [{"kind": "velocity", "vector": [1, 0, 0],
                "duration_s": 2}], "total_duration_s": 2}}

    def confirm_preview(self, params):
        self.confirm_calls.append(params)
        self.control.active = {"action_id": "action-ui-1", "kind": "trajectory", "state": "active"}
        return {"state": "started", "action_id": "action-ui-1"}

    def cancel_preview(self, params):
        self.cancel_preview_calls.append(params)
        return {"state": self.cancel_state, "preview_id": params["preview_id"]}

    def stop_control(self, _params):
        self.control.active = None
        return {"ok": True}

    def vehicle_list(self):
        return [SNAPSHOT]

    def stop(self):
        self.stopped = True


def pump(app, seconds=1.5, condition=None):
    deadline = time.time() + seconds
    while time.time() < deadline:
        app.processEvents()
        if condition is not None and condition():
            return True
        time.sleep(0.02)
    return condition() if condition is not None else True


def main() -> None:
    app = QApplication.instance() or QApplication([])
    with tempfile.TemporaryDirectory() as tmp:
        service = ConfigService(os.path.join(tmp, "config.json"), legacy_reader=lambda: None)
        initial = AppConfig()
        initial.skills_root = os.path.join(tmp, "skills")
        service.save(initial)
        window = MainWindow(service)
        window.show()

        # 首页结构：齿轮 + 状态 + 底部对话，没有仿真/匹配/几何/API 标签页
        assert window.settings_btn.text() == "⚙"
        assert window.chat is not None and window.telemetry is not None
        assert not hasattr(window, "sim")
        assert not hasattr(window, "match_view")
        assert not hasattr(window, "geometry_view")
        assert window.chat.parent() is not None
        print("  主页布局与无冗余页面 ✅")

        # 设置窗口：左侧三栏
        dialog = window._ensure_settings()
        dialog.show()
        assert dialog.nav.count() == 3
        names = [dialog.nav.item(i).text() for i in range(3)]
        assert names == ["端口配置", "API 配置", "Skill 部署"], names
        dialog.select_page("API 配置")
        assert dialog.stack.currentWidget() is window.api_view
        dialog.select_page("Skill 部署")
        assert dialog.stack.currentWidget() is window.skills
        # 未启动链路时也应显示已打包的几何与 QGC 基础操作 Skill
        window._refresh_skills()
        assert window.skills.table.rowCount() >= 2
        skill_ids = [window.skills.table.item(r, 1).text()
                     for r in range(window.skills.table.rowCount())]
        assert "geometry" in skill_ids and "qgc_ops" in skill_ids, skill_ids
        assert window.skills.table.columnCount() == 6
        assert window.skills.table.horizontalHeaderItem(0).text() == "启用"
        print("  未启动链路时 geometry/qgc_ops 均可见且有启用勾选框 ✅")

        # 取消启用后自动排到后面，并持久化
        window._on_skill_enabled("geometry", False)
        window._refresh_skills()
        rows = [window.skills.table.item(r, 1).text()
                for r in range(window.skills.table.rowCount())]
        assert rows[-1] == "geometry", rows
        assert window.skills.table.item(window.skills.table.rowCount() - 1, 0).checkState() == 0
        assert os.path.exists(os.path.join(tmp, "skills", ".state.json"))
        window._on_skill_enabled("geometry", True)
        window._refresh_skills()
        print("  启用项排在前面，停用状态持久化 ✅")

        dialog.hide()
        print("  设置窗口左侧栏目切换 ✅")

        # 端口配置
        assert window.connection.px4_port.value() == 18570
        window.connection.px4_port.setValue(18620)
        window._on_settings_save()
        assert window.config.link.px4_port == 18620
        window.connection.px4_port.setValue(18570)
        window._on_settings_save()
        print("  端口配置保存 ✅")

        # 模型检测结果填充下拉框；用户只需填写 URL/Key
        window.api_view.set_models_result((["model-a", "model-b"], None))
        assert window.api_view.models.count() == 2
        assert window.api_view.model_value() == "model-a"
        window.api_view.models.setCurrentText("model-b")

        # API Key 直接输入：写入 0600 文件，不进入 config.json
        window.api_view.api_key.setText("sk-test-123456")
        window._on_api_save()
        key_file = Path(tmp) / "api_key"
        assert key_file.exists()
        assert key_file.read_text().strip() == "sk-test-123456"
        assert (key_file.stat().st_mode & 0o777) == 0o600
        assert window.config.api.secret_ref == f"file:{key_file}"
        assert window.config_service.has_api_key(window.config.api)
        assert "sk-test-123456" not in Path(service.path).read_text()
        assert window.api_view.key_value() == ""
        assert window.api_view.key_state.text() == "已配置"
        assert window.config.api.model == "model-b"
        assert window.config.api.enabled is True
        print("  API Key 界面输入、私有保存、不落配置明文；模型来自检测结果 ✅")

        # 假遥测进入右侧状态栏
        window.runtime = FakeRuntime()
        window._refresh()
        app.processEvents()
        assert window.telemetry.count() == 1
        selected = window.telemetry.selected_vehicle()
        assert selected["sysid"] == 1
        assert "3 / 5" in window.metric_link.value_label.text()
        assert window.metric_backend.value_label.text() == "fake"
        print("  右侧实时状态与链路计数 ✅")

        # Skill 列表
        window._refresh_skills()
        app.processEvents()
        assert window.skills.table.rowCount() >= 2
        ids = [window.skills.table.item(r, 1).text()
               for r in range(window.skills.table.rowCount())]
        assert "geometry" in ids and "qgc_ops" in ids, ids
        print("  几何与 QGC 基础操作 Skill 出现在部署列表 ✅")

        # 底部对话
        window._on_chat_send("向前飞两秒再悬停")
        ok = pump(app, 3.0, lambda: "预览就绪" in window.chat.transcript.toPlainText())
        assert ok, window.chat.transcript.toPlainText()
        assert "计划" in window.chat.transcript.toPlainText()
        assert window.chat.input.isEnabled() and window.chat.execute_btn.isEnabled()
        window._on_chat_send("不要执行刚才预览。")
        assert pump(app, 3.0, lambda: "普通说明" in window.chat.transcript.toPlainText())
        assert window.chat.state_label.text() == "聊天已完成"
        assert not window.chat.confirm_preview_btn.isVisible()
        window._on_chat_send("执行刚才预览")
        ok = pump(app, 3.0, lambda: window.chat.state_label.text() == "等待确认")
        assert ok
        assert window.chat.confirm_preview_btn.isVisible()
        assert window.chat.confirm_preview_btn.property("preview_id") == "preview-ui-1"
        assert "等待确认" in window.chat.preview_state_label.text()
        window.chat.confirm_preview_btn.click()
        ok = pump(app, 3.0, lambda: "飞行进行中" in window.chat.state_label.text())
        assert ok and window.chat.stop_action_btn.isEnabled()
        assert window.runtime.confirm_calls[-1]["preview_id"] == "preview-ui-1"
        assert window.runtime.confirm_calls[-1]["session_id"] == window._chat_session_id
        window.chat.append_plan({
            "schema_version": 2, "steps": [
                {"skill_id": "patrol", "parameters": {"radius_m": 100},
                 "depends_on": ["takeoff"]},
            ], "total_duration_s": 0.0,
        })
        assert "Skill patrol" in window.chat.transcript.toPlainText()
        assert "radius_m" in window.chat.transcript.toPlainText()
        print("  UI 显示预览/待确认/飞行中并提供独立确认和停止 ✅")

        # QGC 基础操作的 preview 状态直接提供确认/取消入口，初次预览不提交。
        calls_before = len(window.runtime.confirm_calls)
        window._on_chat_send("解锁")
        assert pump(app, 3.0, lambda: "解锁" in window.chat.transcript.toPlainText()
                    and window.chat.confirm_preview_btn.isVisible())
        assert len(window.runtime.confirm_calls) == calls_before
        assert "可直接点击“确认预览”" in window.chat.transcript.toPlainText()
        window.chat.cancel_preview_btn.click()
        assert not window.chat.confirm_preview_btn.isVisible()
        window._on_chat_send("解锁后起飞10m")
        assert pump(app, 3.0, lambda: "起飞至 10 m" in window.chat.transcript.toPlainText()
                    and window.chat.confirm_preview_btn.isVisible())
        assert len(window.runtime.confirm_calls) == calls_before
        window.chat.confirm_preview_btn.click()
        assert pump(app, 3.0, lambda: not window.chat.confirm_preview_btn.isVisible())
        assert len(window.runtime.confirm_calls) == calls_before + 1
        assert window.runtime.confirm_calls[-1]["preview_id"] == "preview-ui-1"
        assert window.runtime.confirm_calls[-1]["session_id"] == window._chat_session_id
        print("  QGC 单步/复合预览直接确认、取消与首次零提交 ✅")

        # 用户报告的桌面序列：每条输入都等待同一窗口完成回复，最新动作替换旧预览。
        previous_runtime = window.runtime
        sequence_runtime = FakeRuntime()
        window.runtime = sequence_runtime
        sequence = [("解锁", "解锁", "preview-seq-arm-1"),
                    ("起飞", "起飞", "preview-seq-takeoff"),
                    ("解锁", "解锁", "preview-seq-arm-2")]
        sequence_submit_count = len(sequence_runtime.confirm_calls)
        for utterance, displayed_action, expected_id in sequence:
            prior_calls = len(sequence_runtime.chat_calls)
            window._on_chat_send(utterance)
            assert pump(app, 3.0, lambda: (len(sequence_runtime.chat_calls) > prior_calls
                        and window.chat.confirm_preview_btn.property("preview_id") == expected_id
                        and window.chat.confirm_preview_btn.isVisible()
                        and window.chat.confirm_preview_btn.isEnabled()
                        and window.chat.cancel_preview_btn.isVisible()
                        and window.chat.cancel_preview_btn.isEnabled()))
            assert sequence_runtime.chat_calls[-1]["text"] == utterance
            assert window.chat.confirm_preview_btn.property("preview_id") == expected_id
            assert window.chat.cancel_preview_btn.property("preview_id") == expected_id
            transcript = window.chat.transcript.toPlainText()
            assert displayed_action in transcript
            assert "预览就绪" in transcript
            assert len(sequence_runtime.confirm_calls) == sequence_submit_count
        print("  解锁→起飞→解锁逐条预览替换、按钮可用且零提交 ✅")
        window.chat.clear_preview_confirmation()
        window._pending_preview_id = None
        window.runtime = previous_runtime

        # 已提交后，迟到的“执行刚才预览”回复不能重开同一个预览。
        previous_chat_calls = len(window.runtime.chat_calls)
        window._on_chat_send("执行刚才预览")
        delayed_text_request = window._latest_chat_request_id
        assert pump(app, 3.0, lambda: (len(window.runtime.chat_calls) > previous_chat_calls
                    and delayed_text_request not in window._chat_requests))
        assert not window.chat.confirm_preview_btn.isVisible()
        assert window._pending_preview_id is None
        assert len(window.runtime.confirm_calls) == calls_before + 1
        # FakeRuntime 复用固定 ID；清理夹具状态以模拟真实 Runtime 的新预览 ID。
        window._consumed_preview_ids.discard("preview-ui-1")
        print("  提交完成后迟到的文本确认回复不会重开预览 ✅")

        # 确认完成及 Runtime 过期失败即使未返回 preview_id，也须清除对应入口。
        for terminal in (
            {"state": "completed", "message": "复合动作完成", "intent": "execute"},
            {"state": "failed", "error": {"code": "preview_expired", "message": "已过期"}},
        ):
            preview_id = "preview-terminal-" + terminal["state"]
            request_id = "confirm-terminal-" + terminal["state"]
            cancel = threading.Event()
            window._pending_preview_id = preview_id
            window.chat.set_preview_confirmation(preview_id)
            window.chat.confirm_preview_btn.setEnabled(False)
            window.chat.cancel_preview_btn.setEnabled(False)
            window._chat_requests[request_id] = cancel
            window._preview_confirm_requests[request_id] = preview_id
            window._latest_chat_request_id = request_id
            window._on_chat_result((window.runtime, request_id, cancel, terminal))
            assert not window.chat.confirm_preview_btn.isVisible()
            assert window._pending_preview_id is None
        print("  复合动作完成与预览过期均清理确认入口 ✅")

        # 后发状态查询成为最新请求时，迟到的确认结果仍清理预览但不改写查询状态。
        preview_id = "preview-query-race"
        confirm_id, query_id = "confirm-query-race", "query-after-confirm"
        confirm_cancel, query_cancel = threading.Event(), threading.Event()
        window._pending_preview_id = preview_id
        window.chat.set_preview_confirmation(preview_id)
        window.chat.confirm_preview_btn.setEnabled(False)
        window.chat.cancel_preview_btn.setEnabled(False)
        window._chat_requests[confirm_id] = confirm_cancel
        window._preview_confirm_requests[confirm_id] = preview_id
        window._chat_requests[query_id] = query_cancel
        window._latest_chat_request_id = query_id
        window.chat.set_state("状态查询完成")
        window._on_chat_result((window.runtime, confirm_id, confirm_cancel,
                                {"state": "failed", "error": {
                                    "code": "preview_expired", "message": "已过期"}}))
        assert not window.chat.confirm_preview_btn.isVisible()
        assert window._pending_preview_id is None
        assert window.chat.state_label.text() == "状态查询完成"
        window._chat_requests.pop(query_id)
        window._latest_chat_request_id = None
        print("  状态查询与迟到确认结果并发时预览控件正确收尾 ✅")

        window._on_chat_send("你好")
        ok = pump(app, 3.0, lambda: "你好！我是 QGC-Agent" in window.chat.transcript.toPlainText())
        assert ok, window.chat.transcript.toPlainText()
        print("  普通对话获得回复 ✅")

        window._on_chat_send("画 r=10m 的圆")
        ok = pump(app, 3.0, lambda: "几何路径 · 圆" in window.chat.transcript.toPlainText())
        assert ok, window.chat.transcript.toPlainText()
        window._on_chat_send("执行刚才预览")
        assert pump(app, 3.0, lambda: window.chat.confirm_preview_btn.isVisible())
        assert window.chat.confirm_preview_btn.isVisible()
        window.chat.cancel_preview_btn.click()
        assert window.runtime.cancel_preview_calls[-1]["preview_id"] == "preview-ui-1"
        assert window.runtime.control.active is not None and not window.runtime.control.cancelled
        assert window.chat.state_label.text() == "飞行进行中"
        assert "已取消" in window.chat.preview_state_label.text()
        assert "action-ui-1" in window.chat.action_state_label.text()

        window._on_chat_send("画 r=10m 的圆")
        assert pump(app, 3.0, lambda: "就绪" in window.chat.preview_state_label.text())
        window._on_chat_send("执行刚才预览")
        assert pump(app, 3.0, lambda: window.chat.confirm_preview_btn.isVisible())
        window._on_chat_send("取消，不执行")
        assert pump(app, 3.0, lambda: "已取消" in window.chat.preview_state_label.text())
        assert not window.chat.confirm_preview_btn.isVisible()
        assert window.chat.state_label.text() == "飞行进行中"
        assert window.chat.stop_action_btn.isEnabled()
        print("  几何预览可单独取消且不影响活动动作 ✅")

        # 旧异步预览回复不能覆盖新预览的 ID 或确认控件。
        window.chat.set_preview_confirmation("preview-new")
        window._pending_preview_id = "preview-new"
        window._latest_chat_request_id = "request-new"
        old_cancel = threading.Event()
        window._chat_requests["request-old"] = old_cancel
        window._on_chat_result((window.runtime, "request-old", old_cancel, {
            "state": "preview", "preview_id": "preview-old", "plan": {
                "schema_version": 1, "steps": [], "total_duration_s": 0},
        }))
        assert window.chat.confirm_preview_btn.property("preview_id") == "preview-new"
        assert window._pending_preview_id == "preview-new"
        assert window.runtime.cancel_preview_calls[-1]["preview_id"] == "preview-old"

        # 旧预览的过期取消结果不能清理新预览控件。
        window.runtime.cancel_state = "expired"
        window._on_preview_cancel("preview-old")
        assert window.chat.confirm_preview_btn.property("preview_id") == "preview-new"
        assert window.chat.confirm_preview_btn.isVisible()
        window.runtime.cancel_state = "cancelled"
        print("  旧异步结果与旧预览取消不会覆盖当前预览 ✅")

        # 运动中只读查询可并发提交，结果不覆盖飞行进行中状态。
        window.chat.set_state("飞行进行中")
        window.chat.input.setText("现在是什么模式？")
        window.chat.query_btn.click()
        ok = pump(app, 3.0, lambda: "飞行模式为 POSCTL。" in window.chat.transcript.toPlainText())
        assert ok and window.chat.input.isEnabled()
        assert window.runtime.chat_calls[-1]["mode"] == "query"
        assert '"mode":' not in window.chat.transcript.toPlainText()
        assert window.chat.state_label.text() == "飞行进行中"
        assert "action-ui-1" in window.chat.action_state_label.text()
        print("  动作期间可查询状态且查询不覆盖飞行状态 ✅")

        window.chat.input.setText("绕个5m半径的圈然后返航")
        window.chat.execute_btn.click()
        assert pump(app, 3.0, lambda: "绕圈并返航已完成。" in window.chat.transcript.toPlainText())
        assert window.runtime.chat_calls[-1]["mode"] == "execute"
        assert not window.chat.confirm_preview_btn.isVisible()

        # 只有控制服务报告终态完成，UI 才展示飞行完成。
        window.runtime.control.active = None
        window._on_chat_result({"state": "completed", "flight_completed": True,
                                "action_id": "action-ui-1", "message": "模型响应完成"})
        assert window.chat.state_label.text() == "聊天已完成"
        window.runtime.control.results["action-ui-1"] = {
            "action_id": "action-ui-1", "state": "completed", "terminal": True,
        }
        window._on_chat_result({"state": "completed", "flight_completed": True,
                                "action_id": "action-ui-1", "message": "飞行已结束"})
        assert window.chat.state_label.text() == "飞行完成"
        assert "飞行完成" in window.chat.action_state_label.text()
        window._on_chat_result({"state": "started", "action_id": "action-ui-1"})
        assert window.chat.state_label.text() == "飞行完成"
        assert not window.chat.stop_action_btn.isEnabled()
        print("  飞行完成状态由控制服务终态确认 ✅")

        # 对话忙闲与过期结果
        current = threading.Event()
        window._chat_cancel = current
        window.chat.set_busy(True)
        window._on_chat_result((window.runtime, threading.Event(), {"state": "completed"}))
        assert window._chat_cancel is current and window.chat.cancel_btn.isEnabled()
        window._invalidate_chat()
        assert current.is_set() and window._chat_cancel is None
        print("  对话取消与过期结果隔离 ✅")

        # 日志与链路状态
        window.log_signal.emit("warn", "测试日志")
        app.processEvents()
        assert "测试日志" in window.logs.text.toPlainText()
        window._on_link_state(True, "运行中")
        assert window.stop_btn.isEnabled()
        window._on_link_state(False, "已停止")
        assert window.start_btn.isEnabled()
        print("  日志与启动/停止状态 ✅")

        class RetryStopRuntime(FakeRuntime):
            def __init__(self):
                super().__init__()
                self.stop_calls = 0
            def stop(self):
                self.stop_calls += 1
                if self.stop_calls == 1:
                    raise RuntimeError("注入首次停止失败")
                self.started = False

        retry_runtime = RetryStopRuntime()
        window.runtime = retry_runtime
        window._on_link_state(True, "运行中")
        window._on_stop_link()
        assert pump(app, 2.0, lambda: window.stop_btn.isEnabled())
        assert window.runtime is retry_runtime
        assert not window.start_btn.isEnabled()
        assert "运行中" in window.status_label.text()
        assert "可重试" in window.logs.text.toPlainText()
        window._on_stop_link()
        assert pump(app, 2.0, lambda: window.runtime is None)
        assert window.start_btn.isEnabled() and not window.stop_btn.isEnabled()
        print("  首次停止失败保留 Runtime 与重试入口，成功后恢复启动控制 ✅")

        # 配置重启恢复
        window.runtime = None
        window.close()
        reloaded = ConfigService(service.path).load()
        assert reloaded.link.px4_port == 18570
        assert reloaded.api.secret_ref == f"file:{key_file}"
    print("GUI 冒烟测试全部通过 ✅")


if __name__ == "__main__":
    main()
