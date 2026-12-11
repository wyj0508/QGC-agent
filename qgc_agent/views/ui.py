"""QGC-Agent 主窗口：侧栏状态 + 底部对话 + 居中设置窗口。"""

from __future__ import annotations

import fcntl
import os
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

from pymavlink.dialects.v20 import common as _mav


def _ensure_qt_plugin_path() -> None:
    if os.environ.get("QT_QPA_PLATFORM_PLUGIN_PATH"):
        return
    try:
        from PyQt5.QtCore import QLibraryInfo

        base = QLibraryInfo.location(QLibraryInfo.PluginsPath)
    except Exception:
        return
    platforms = os.path.join(base, "platforms")
    if os.path.isdir(platforms):
        os.environ.setdefault("QT_QPA_PLATFORM_PLUGIN_PATH", platforms)
        os.environ.setdefault("QT_PLUGIN_PATH", base)


_ensure_qt_plugin_path()

from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QIcon
from PyQt5.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QMainWindow, QMessageBox,
    QPushButton, QVBoxLayout, QWidget,
)

from qgc_agent.config import AppConfig, ConfigError, ConfigService
from qgc_agent.knowledge.graph.queries import graph_question
from qgc_agent.operations.diagnostics import write_status
from qgc_agent.platform_link.netctl import NetCtl, detect_candidates, environment_diagnostics
from qgc_agent.runtime import Runtime
from qgc_agent.skills.manager import SkillManager
from qgc_agent.perception.telemetry import VehicleKey
from qgc_agent.views import (
    ApiView, ChatView, ConnectionView, LogView, SettingsDialog, SkillsView,
    TelemetryView,
)
from qgc_agent.views.theme import STYLESHEET

_ICON_PATH = str(Path(__file__).resolve().parents[1] / "assets" / "qgc-agent.svg")


def _acquire_instance_lock():
    path = os.path.join(tempfile.gettempdir(), f"qgc-agent-ui-{os.getuid()}.lock")
    handle = open(path, "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


class MainWindow(QMainWindow):
    log_signal = pyqtSignal(str, str)
    event_signal = pyqtSignal(str, object)
    link_state_signal = pyqtSignal(bool, str)
    skill_state_signal = pyqtSignal(str, str)
    api_state_signal = pyqtSignal(str, bool)
    chat_result_signal = pyqtSignal(object)
    candidate_signal = pyqtSignal(object)
    models_signal = pyqtSignal(object)

    def __init__(self, config_service: Optional[ConfigService] = None) -> None:
        super().__init__()
        self.setWindowTitle("QGC-Agent")
        self.resize(1280, 860)
        self.setMinimumSize(1040, 720)
        self.setStyleSheet(STYLESHEET)
        if os.path.exists(_ICON_PATH):
            self.setWindowIcon(QIcon(_ICON_PATH))

        self.config_service = config_service or ConfigService()
        startup_error = ""
        try:
            self.config = self.config_service.load()
        except ConfigError as exc:
            startup_error = str(exc)
            self.config = AppConfig()
        self.config_service.save(self.config)

        self.runtime: Optional[Runtime] = None
        self.skills_catalog = SkillManager(
            self.config.skills_root,
            control=None,
            telemetry=None,
            limits=self.config.limits,
            on_log=lambda level, text: self.log_signal.emit(level, text),
        )
        self._ensure_bundled_skills()
        self._runtime_starting = False
        self._chat_cancel: Optional[threading.Event] = None
        self._chat_requests = {}
        self._preview_confirm_requests = {}
        self._consumed_preview_ids = set()
        self._latest_chat_request_id: Optional[str] = None
        self._execution_request_id: Optional[str] = None
        self._chat_session_id = uuid.uuid4().hex
        self._pending_preview_id = None
        self._last_skill_refresh = 0.0
        self.settings_dialog: Optional[SettingsDialog] = None

        self._build_ui()
        self._connect_signals()
        self._restore_views()
        self._ensure_settings()

        if startup_error:
            self.log_signal.emit("error", f"配置加载失败，已使用默认值：{startup_error}")
        self.log_signal.emit("info", "就绪")
        diagnostics = environment_diagnostics()
        self.logs.set_diagnostics(
            f"NFQUEUE {'可用' if diagnostics['nfqueue_available'] else '缺失'}"
        )
        if not diagnostics["nfqueue_available"]:
            self.log_signal.emit("warn", str(diagnostics["details"]))

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._refresh)
        self.timer.start(500)

    # ------------------------------------------------------------------ 构建
    def _build_ui(self) -> None:
        central = QWidget(self)
        root = QVBoxLayout(central)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(14)

        # 顶栏
        header = QHBoxLayout()
        header.setSpacing(12)
        self.settings_btn = QPushButton("⚙")
        self.settings_btn.setObjectName("Gear")
        self.settings_btn.setFixedSize(42, 36)
        self.settings_btn.setToolTip("设置")
        self.settings_btn.clicked.connect(self._open_settings)
        header.addWidget(self.settings_btn)

        title = QLabel("QGC-Agent")
        title.setObjectName("Title")
        header.addWidget(title)

        self.summary_label = QLabel("")
        self.summary_label.setObjectName("Muted")
        header.addWidget(self.summary_label)
        header.addStretch(1)

        self.status_label = QLabel("● 未启动")
        self.status_label.setStyleSheet("font-weight:600; color:#6b7d90;")
        header.addWidget(self.status_label)

        self.start_btn = QPushButton("启动链路")
        self.start_btn.setObjectName("Primary")
        self.stop_btn = QPushButton("停止")
        self.stop_btn.setEnabled(False)
        self.start_btn.clicked.connect(self._on_start_link)
        self.stop_btn.clicked.connect(self._on_stop_link)
        header.addWidget(self.start_btn)
        header.addWidget(self.stop_btn)
        root.addLayout(header)

        # 主体：日志/状态 + 右侧遥测
        body = QHBoxLayout()
        body.setSpacing(14)

        left = QVBoxLayout()
        left.setSpacing(12)

        status_card = QFrame()
        status_card.setObjectName("Card")
        card_layout = QVBoxLayout(status_card)
        card_layout.setContentsMargins(16, 12, 16, 12)
        card_layout.setSpacing(8)
        card_title = QLabel("链路与控制")
        card_title.setObjectName("SectionTitle")
        card_layout.addWidget(card_title)

        metrics = QHBoxLayout()
        self.metric_link = self._metric("双向", "0 / 0")
        self.metric_inject = self._metric("注入", "0")
        self.metric_action = self._metric("当前动作", "—")
        self.metric_backend = self._metric("后端", "—")
        for widget in (self.metric_link, self.metric_inject, self.metric_action, self.metric_backend):
            metrics.addWidget(widget)
        metrics.addStretch(1)
        card_layout.addLayout(metrics)
        left.addWidget(status_card)

        self.logs = LogView()
        left.addWidget(self.logs, 1)
        body.addLayout(left, 1)

        telemetry_box = QWidget()
        telemetry_box.setFixedWidth(380)
        telemetry_layout = QVBoxLayout(telemetry_box)
        telemetry_layout.setContentsMargins(0, 0, 0, 0)
        self.telemetry = TelemetryView()
        self.telemetry.selection_changed.connect(self._on_vehicle_selection_changed)
        telemetry_layout.addWidget(self.telemetry)
        body.addWidget(telemetry_box)
        root.addLayout(body, 1)

        # 底部对话
        self.chat = ChatView()
        root.addWidget(self.chat, 0)

        self.setCentralWidget(central)

    def _metric(self, name: str, value: str) -> QWidget:
        box = QWidget()
        box.setObjectName("Metric")
        layout = QVBoxLayout(box)
        layout.setContentsMargins(0, 0, 18, 0)
        layout.setSpacing(2)
        label = QLabel(name)
        label.setObjectName("Muted")
        value_label = QLabel(value)
        value_label.setStyleSheet("font-size: 16px; font-weight: 600;")
        layout.addWidget(label)
        layout.addWidget(value_label)
        box.value_label = value_label  # type: ignore[attr-defined]
        return box

    # 设置页
    def _build_settings(self) -> SettingsDialog:
        self.connection = ConnectionView(self.config)
        self.api_view = ApiView(self.config.api)
        self.skills = SkillsView()
        dialog = SettingsDialog(self.connection, self.api_view, self.skills, self)
        dialog.setStyleSheet(STYLESHEET)
        self.connection.detect_requested.connect(self._on_detect)
        self.connection.cleanup_requested.connect(self._on_cleanup)
        self.connection.save_requested.connect(self._on_settings_save)
        self.skills.deploy_requested.connect(self._on_skill_deploy)
        self.skills.start_requested.connect(self._on_skill_start)
        self.skills.stop_requested.connect(self._on_skill_stop)
        self.skills.remove_requested.connect(self._on_skill_remove)
        self.skills.refresh_requested.connect(self._refresh_skills)
        self.skills.enabled_changed.connect(self._on_skill_enabled)
        self.api_view.save_requested.connect(self._on_api_save)
        self.api_view.test_requested.connect(self._on_api_test)
        self.api_view.models_requested.connect(self._on_api_models)
        self.models_signal.connect(self.api_view.set_models_result)
        self.candidate_signal.connect(self.connection.set_candidates)
        self.api_state_signal.connect(self.api_view.set_status)
        return dialog

    def _ensure_bundled_skills(self) -> None:
        base = Path(__file__).resolve().parents[2] / "examples" / "skills"
        for name in ("geometry", "qgc_ops"):
            source = os.path.join(base, name)
            if not os.path.isdir(source):
                continue
            try:
                self.skills_catalog.ensure_bundled_skill(source)
            except Exception as exc:  # noqa: BLE001
                self.log_signal.emit("warn", f"内置 Skill {name} 部署失败：{exc}")

    def _ensure_settings(self) -> SettingsDialog:
        if self.settings_dialog is None:
            self.settings_dialog = self._build_settings()
            self.connection.update_config(self.config)
            self.api_view.update_config(self.config.api)
            self.api_view.set_key_configured(self.config_service.has_api_key(self.config.api))
            self._refresh_skills()
        return self.settings_dialog

    def _open_settings(self) -> None:
        dialog = self._ensure_settings()
        dialog._center_on_parent(self)
        dialog.exec_()
        self._save_current_config(silent=True)

    def _connect_signals(self) -> None:
        self.log_signal.connect(self.logs.append_log)
        self.event_signal.connect(self._on_runtime_event)
        self.link_state_signal.connect(self._on_link_state)
        self.skill_state_signal.connect(self._on_skill_state)
        self.chat_result_signal.connect(self._on_chat_result)
        self.chat.send_requested.connect(self._on_chat_send)
        self.chat.cancel_requested.connect(self._on_chat_cancel)
        self.chat.confirm_preview_requested.connect(self._on_preview_confirm)
        self.chat.cancel_preview_requested.connect(self._on_preview_cancel)
        self.chat.stop_action_requested.connect(self._on_explicit_stop)

    def _restore_views(self) -> None:
        self.summary_label.setText(self._summary_text())

    def _summary_text(self) -> str:
        link = self.config.link
        return f"QGC :{link.qgc_port}  ↔  PX4 :{link.px4_port}"

    # ------------------------------------------------------------------ 线程桥
    def _runtime_log(self, level: str, text: str) -> None:
        self.log_signal.emit(level, text)

    def _runtime_event(self, kind: str, payload: dict) -> None:
        self.event_signal.emit(kind, payload)

    # ------------------------------------------------------------------ 配置
    def _save_current_config(self, silent: bool = False) -> Optional[AppConfig]:
        connection = self.connection
        try:
            link = connection.link_config()
        except ConfigError as exc:
            if not silent:
                QMessageBox.warning(self, "配置错误", str(exc))
            return None
        self.config.link = link
        try:
            self.config.validate()
            self.config_service.save(self.config)
        except ConfigError as exc:
            if not silent:
                QMessageBox.warning(self, "配置错误", str(exc))
            return None
        self.summary_label.setText(self._summary_text())
        return self.config

    def _on_settings_save(self) -> None:
        if self._save_current_config() is not None:
            self.log_signal.emit("ok", "端口配置已保存")

    # ------------------------------------------------------------------ 链路
    def _on_start_link(self) -> None:
        if self._runtime_starting or self.runtime is not None:
            return
        if self._save_current_config() is None:
            return
        self._runtime_starting = True
        self.status_label.setText("● 正在启动")
        self.status_label.setStyleSheet("font-weight:600; color:#b7791f;")
        self.start_btn.setEnabled(False)

        def work() -> None:
            runtime = None
            try:
                runtime = Runtime(
                    self.config,
                    on_event=self._runtime_event,
                    on_log=self._runtime_log,
                    manage_link=True,
                )
                runtime.start(start_ipc=True)
                self.runtime = runtime
                self.link_state_signal.emit(True, "运行中")
            except Exception as exc:  # noqa: BLE001
                if runtime is not None and runtime.started:
                    self.runtime = runtime
                    self.link_state_signal.emit(True, f"启动失败，清理待重试：{exc}")
                else:
                    self.runtime = None
                    self.link_state_signal.emit(False, f"启动失败：{exc}")

        threading.Thread(target=work, name="qgc-ui-start", daemon=True).start()

    def _invalidate_chat(self) -> None:
        if self._chat_cancel is not None:
            self._chat_cancel.set()
        for cancel in self._chat_requests.values():
            cancel.set()
        self._chat_requests.clear()
        self._execution_request_id = None
        self._chat_cancel = None
        self.chat.set_busy(False)

    def _on_stop_link(self) -> None:
        self._invalidate_chat()
        runtime = self.runtime
        if runtime is None:
            self._on_link_state(False, "未启动")
            return
        self.stop_btn.setEnabled(False)

        def work() -> None:
            try:
                runtime.stop()
            except Exception as exc:  # noqa: BLE001
                self.log_signal.emit("error", f"停止失败：{exc}")
                # Runtime remains attached and occupies the UI until a retry
                # confirms that every resource, including Relay rules, stopped.
                self.link_state_signal.emit(True, f"停止失败，可重试：{exc}")
            else:
                self.runtime = None
                self.link_state_signal.emit(False, "已停止")

        threading.Thread(target=work, name="qgc-ui-stop", daemon=True).start()

    def _on_link_state(self, running: bool, text: str) -> None:
        self._runtime_starting = False
        self.start_btn.setEnabled(not running)
        self.stop_btn.setEnabled(running)
        self.status_label.setText("● " + ("运行中" if running else "未启动"))
        self.status_label.setStyleSheet(
            f"font-weight:600; color:{'#1f9d55' if running else '#6b7d90'};"
        )
        self.log_signal.emit("ok" if running else "info", text)
        if running:
            self._refresh_skills()

    def _on_cleanup(self) -> None:
        try:
            link = self.connection.link_config()
        except ConfigError as exc:
            QMessageBox.warning(self, "配置错误", str(exc))
            return

        def work() -> None:
            ok, err = NetCtl(link).cleanup()
            self.log_signal.emit(
                "ok" if ok else "warn",
                "规则已清理" if ok else f"清理失败：{err}",
            )

        threading.Thread(target=work, name="qgc-ui-clean", daemon=True).start()

    def _on_detect(self) -> None:
        def work() -> None:
            candidates = detect_candidates()
            self.candidate_signal.emit(candidates)
            self.log_signal.emit("info", "已刷新端口候选")

        threading.Thread(target=work, name="qgc-ui-detect", daemon=True).start()

    # ------------------------------------------------------------------ Skill
    def _require_runtime(self) -> Optional[Runtime]:
        if self.runtime is None or not self.runtime.started:
            self.log_signal.emit("warn", "请先启动链路")
            return None
        return self.runtime

    def _skill_manager(self):
        return self.runtime.skills if self.runtime is not None else self.skills_catalog

    def _refresh_skills(self) -> None:
        if self.settings_dialog is None:
            return
        manager = self._skill_manager()
        try:
            self.skills.update_skills(manager.list_skills())
        except Exception as exc:  # noqa: BLE001
            self.log_signal.emit("warn", f"刷新 Skill 失败：{exc}")

    def _on_skill_deploy(self) -> None:
        from PyQt5.QtWidgets import QFileDialog

        source = QFileDialog.getExistingDirectory(self, "选择 Skill 目录")
        if not source:
            return
        manager = self._skill_manager()
        self.skills.set_status("正在部署…")

        def work() -> None:
            try:
                result = manager.deploy(source)
                self.skill_state_signal.emit("ok", f"已部署 {result['name']}")
            except Exception as exc:  # noqa: BLE001
                self.skill_state_signal.emit("error", f"部署失败：{exc}")

        threading.Thread(target=work, name="qgc-ui-skilldeploy", daemon=True).start()

    def _selected_vehicle_key(self):
        vehicle = self.telemetry.selected_vehicle()
        if not vehicle and self.runtime:
            snapshots = self.runtime.vehicle_list()
            if snapshots:
                vehicle = snapshots[0]["key"]
        if not vehicle:
            self.log_signal.emit("warn", "未发现目标飞行器")
            return None
        return VehicleKey(str(vehicle["link_id"]), int(vehicle["sysid"]), int(vehicle["compid"]))

    def _on_skill_start(self) -> None:
        runtime = self._require_runtime()
        if runtime is None:
            return
        skill_id = self.skills.selected_skill_id()
        if not skill_id:
            return
        vehicle = self._selected_vehicle_key()
        if vehicle is None:
            return
        try:
            parameters = self.skills.selected_parameters()
            guards = self.skills.selected_guards()
        except ValueError as exc:
            self.skills.set_status(f"配置格式错误：{exc}")
            return
        self.skills.set_status("正在启动…")

        def work() -> None:
            try:
                runtime.skill_start({"skill_id": skill_id, "vehicle": vehicle.to_dict(),
                                     "parameters": parameters, "guards": guards})
                self.skill_state_signal.emit("ok", f"已启动 {skill_id}")
            except Exception as exc:  # noqa: BLE001
                self.skill_state_signal.emit("error", f"启动失败：{exc}")

        threading.Thread(target=work, name="qgc-ui-skillstart", daemon=True).start()

    def _on_skill_stop(self) -> None:
        runtime = self._require_runtime()
        if runtime is None:
            return
        skill_id = self.skills.selected_skill_id()
        if not skill_id:
            return

        def work() -> None:
            try:
                runtime.skills.stop(skill_id)
                self.skill_state_signal.emit("ok", f"已停止 {skill_id}")
            except Exception as exc:  # noqa: BLE001
                self.skill_state_signal.emit("error", f"停止失败：{exc}")

        threading.Thread(target=work, name="qgc-ui-skillstop", daemon=True).start()

    def _on_skill_remove(self) -> None:
        skill_id = self.skills.selected_skill_id()
        if not skill_id:
            return
        if QMessageBox.question(self, "移除 Skill", f"移除 {skill_id}？") != QMessageBox.Yes:
            return
        manager = self._skill_manager()

        def work() -> None:
            try:
                manager.remove(skill_id)
                self.skill_state_signal.emit("ok", f"已移除 {skill_id}")
            except Exception as exc:  # noqa: BLE001
                self.skill_state_signal.emit("error", f"移除失败：{exc}")

        threading.Thread(target=work, name="qgc-ui-skillremove", daemon=True).start()

    def _on_skill_enabled(self, skill_id: str, enabled: bool) -> None:
        manager = self._skill_manager()
        try:
            manager.set_enabled(skill_id, enabled)
        except Exception as exc:  # noqa: BLE001
            self.log_signal.emit("warn", f"设置 Skill 启用状态失败：{exc}")
        self._refresh_skills()
        self.log_signal.emit(
            "ok" if enabled else "info",
            f"Skill {skill_id} 已{'启用' if enabled else '停用'}",
        )

    def _on_skill_state(self, level: str, text: str) -> None:
        self.skills.set_status(text)
        self.log_signal.emit(level, text)
        self._refresh_skills()

    # ------------------------------------------------------------------ AI 对话
    def _on_chat_send(self, text: str, mode: Optional[str] = None) -> None:
        from qgc_agent.agent.orchestrator import classify_intent
        from qgc_agent.perception.capture import capture_sensor

        question = graph_question(text)
        knowledge_query = question is not None
        selected_skill = self.skills.selected_skill_id() if question == ("skill", "") else None
        if knowledge_query:
            mode = "query"
        capture = mode == "execute" and capture_sensor(text) is not None
        if mode == "execute" and self._execution_request_id is not None and not capture:
            self.chat.append("system", "已有飞行指令正在处理。拍摄和查询可同时提交。")
            return
        self.chat.append("user", text)
        active = None
        if self.runtime is not None:
            try:
                active = self.runtime.control.status().get("active")
            except Exception:
                active = None
        if not knowledge_query or not (self._pending_preview_id or self._chat_requests):
            self.chat.set_state("飞行进行中" if active else "请求处理中…")
        cancel = threading.Event()
        request_id = uuid.uuid4().hex
        self._chat_requests[request_id] = cancel
        if mode == "execute" and not capture:
            self._execution_request_id = request_id
            self._pending_preview_id = None
            self.chat.clear_preview_confirmation()
            self.chat.set_busy(True)
        if not knowledge_query:
            self._latest_chat_request_id = request_id
        self._chat_cancel = cancel
        runtime = self.runtime
        vehicle = None
        if runtime is not None:
            selected = self.telemetry.selected_vehicle()
            if not selected and not knowledge_query:
                snapshots = runtime.vehicle_list()
                if snapshots:
                    selected = snapshots[0]["key"]
            if selected:
                vehicle = VehicleKey(
                    str(selected["link_id"]), int(selected["sysid"]), int(selected["compid"])
                )

        def work() -> None:
            try:
                if runtime is not None and (vehicle is not None or knowledge_query):
                    result = runtime.chat_ask({"text": text, "vehicle": vehicle.to_dict() if vehicle else None,
                                               "session_id": self._chat_session_id, "skill_id": selected_skill,
                                               "mode": mode,
                                               "_cancel_event": cancel})
                elif knowledge_query:
                    result = {"state": "failed", "intent": "status", "sent_controls": 0,
                              "error": {"code": "runtime_unavailable",
                                        "message": "请先启动 Runtime，以读取本机部署的知识目录。"}}
                elif mode == "execute":
                    result = {"state": "failed", "error": {"code": "target_not_found",
                              "message": "未发现飞控目标，无法执行操作。"}}
                elif classify_intent(text) == "status":
                    result = {"state": "completed", "intent": "status",
                              "message": "未发现飞控目标，暂时无法读取遥测。"}
                elif runtime is not None:
                    result = runtime.chat_only(text)
                else:
                    from qgc_agent.agent.api import OpenAICompatibleClient
                    from qgc_agent.agent.chat import general_chat

                    result = general_chat(OpenAICompatibleClient(self.config.api), text)
            except Exception as exc:  # noqa: BLE001
                result = {"state": "failed", "error": {"code": "agent_error", "message": str(exc)}}
            if capture:
                result["task_kind"] = "capture"
            elif knowledge_query:
                result["task_kind"] = "knowledge"
            self.chat_result_signal.emit((runtime, request_id, cancel, result))

        threading.Thread(target=work, name="qgc-ui-chat", daemon=True).start()

    def _on_chat_cancel(self) -> None:
        cancel = self._chat_requests.get(self._execution_request_id) or self._chat_cancel
        if cancel is not None:
            cancel.set()
        self.chat.set_state("正在取消当前请求…")

    def _on_vehicle_selection_changed(self, _vehicle: dict) -> None:
        runtime, preview_id = self.runtime, self._pending_preview_id
        if runtime is None or preview_id is None or preview_id in self._consumed_preview_ids:
            return
        self.chat.clear_preview_confirmation(preview_id)
        self._pending_preview_id = None
        runtime.cancel_preview({"preview_id": preview_id, "session_id": self._chat_session_id})
        self.chat.set_preview_state("飞控已切换，请重新预览", preview_id)

    def _on_preview_confirm(self, preview_id: str) -> None:
        runtime = self.runtime
        if runtime is None or preview_id != self._pending_preview_id:
            return
        if (str(self.chat.confirm_preview_btn.property("preview_id") or "") != preview_id
                or not self.chat.confirm_preview_btn.isEnabled()):
            return
        vehicle = self._selected_vehicle_key()
        # 立即封存该预览，防止更早发出的文本确认响应在提交后重开按钮。
        self._consumed_preview_ids.add(preview_id)
        self.chat.set_state("正在复检并提交…")
        request_id = uuid.uuid4().hex
        self._preview_confirm_requests[request_id] = preview_id
        cancel = threading.Event()
        self._chat_requests[request_id] = cancel
        self._latest_chat_request_id = request_id
        self._chat_cancel = cancel
        if str(self.chat.confirm_preview_btn.property("preview_id") or "") == preview_id:
            self.chat.confirm_preview_btn.setEnabled(False)
            self.chat.cancel_preview_btn.setEnabled(False)
        self.chat.set_preview_state("正在复检并提交", preview_id)

        def work() -> None:
            try:
                result = runtime.confirm_preview({"preview_id": preview_id,
                    "session_id": self._chat_session_id, "request_id": request_id,
                    "vehicle": vehicle.to_dict() if vehicle else None, "_cancel_event": cancel})
            except Exception as exc:  # noqa: BLE001
                result = {"state": "failed", "error": {"code": "confirm_failed", "message": str(exc)}}
            self.chat_result_signal.emit((runtime, request_id, cancel, result))
        threading.Thread(target=work, name="qgc-ui-preview-confirm", daemon=True).start()

    def _on_preview_cancel(self, preview_id: str) -> None:
        runtime = self.runtime
        if runtime is None:
            return
        self._latest_chat_request_id = None
        try:
            result = runtime.cancel_preview({"preview_id": preview_id,
                                             "session_id": self._chat_session_id})
            if result.get("state") == "cancelled":
                self.chat.append("system", "预览已取消；未启动动作。")
                if self.chat.clear_preview_confirmation(preview_id):
                    self._pending_preview_id = None
                self.chat.set_preview_state("已取消", preview_id)
                self._restore_activity_state("预览已取消")
            else:
                self.chat.append("system", f"预览未取消（{result.get('state', '未知状态')}）。")
        except Exception as exc:  # noqa: BLE001
            self.chat.append("system", f"取消预览失败：{exc}")

    def _active_action(self):
        runtime = self.runtime
        if runtime is None:
            return None
        try:
            return runtime.control.status().get("active")
        except Exception:
            return None

    def _restore_activity_state(self, fallback: str) -> None:
        active = self._active_action()
        if active:
            action_id = str(active.get("action_id") or "")
            action_state = str(active.get("state") or "active")
            self.chat.set_action_state(action_state, action_id, active=True)
            self.chat.set_state("飞行进行中")
        else:
            self.chat.set_state(fallback)

    def _action_status(self, action_id: str) -> dict:
        if not action_id or self.runtime is None:
            return {}
        try:
            result = self.runtime.control.status(str(action_id))
        except Exception:
            return {}
        return result if isinstance(result, dict) else {}

    def _action_completed(self, data: dict) -> bool:
        status = self._action_status(str(data.get("action_id") or ""))
        return bool(status.get("terminal") and status.get("state") == "completed")

    def _on_explicit_stop(self) -> None:
        runtime = self.runtime
        if runtime is None:
            return
        try:
            result = runtime.stop_control({})
            self.chat.set_state("正在停止当前动作…" if result.get("ok") else "停止请求未完成")
        except Exception as exc:  # noqa: BLE001
            self.chat.append("system", f"停止动作失败：{exc}")

    def _on_chat_result(self, result: object) -> None:
        request_id = None
        stale_confirm = False
        execution_result = False
        if isinstance(result, tuple):
            if len(result) == 4:
                runtime, request_id, cancel, result = result
                if runtime is not self.runtime or self._chat_requests.get(request_id) is not cancel:
                    return
                execution_result = request_id == self._execution_request_id
                if execution_result:
                    self._execution_request_id = None
                    self.chat.set_busy(False)
                self._chat_requests.pop(request_id, None)
                if self._chat_cancel is cancel:
                    self._chat_cancel = next(reversed(self._chat_requests.values()), None) if self._chat_requests else None
                confirm_preview_id = self._preview_confirm_requests.pop(request_id, None)
                if confirm_preview_id:
                    result = dict(result) if isinstance(result, dict) else {}
                    result["preview_id"] = confirm_preview_id
                task_kind = result.get("task_kind") if isinstance(result, dict) else None
                if task_kind in ("capture", "knowledge"):
                    if result.get("state") == "failed":
                        self.chat.append_error(result["error"])
                    else:
                        self.chat.append("agent", result["message"])
                    if task_kind == "knowledge" and not (self._chat_requests or self._pending_preview_id):
                        self._restore_activity_state("知识查询失败" if result.get("error") else "知识查询完成")
                    return
                if request_id != self._latest_chat_request_id and not execution_result:
                    if (confirm_preview_id is not None
                            and confirm_preview_id == self._pending_preview_id):
                        # 只读查询可以更新聊天状态，但不能丢弃当前预览的提交结果。
                        # 收尾控件后保留较新的查询/对话状态。
                        stale_confirm = True
                    else:
                        stale = result if isinstance(result, dict) else {}
                        preview_id = stale.get("preview_id")
                        if (preview_id and preview_id != self._pending_preview_id
                                and stale.get("state") in ("preview", "confirmation_required")):
                            try:
                                runtime.cancel_preview({"preview_id": preview_id,
                                                        "session_id": self._chat_session_id})
                            except Exception:
                                pass
                        return
            else:
                runtime, cancel, result = result
                if runtime is not self.runtime or cancel is not self._chat_cancel:
                    return
        data = result if isinstance(result, dict) else {}
        state = data.get("state")
        plan = data.get("plan")
        preview_id = str(data.get("preview_id") or "")
        if (preview_id and state in ("preview", "confirmation_required") and isinstance(plan, dict)
                and plan.get("vehicle") and self.telemetry.selected_vehicle()
                and plan["vehicle"] != self.telemetry.selected_vehicle()):
            if self.runtime is not None:
                self.runtime.cancel_preview({"preview_id": preview_id, "session_id": self._chat_session_id})
            self.chat.append("system", "飞控已切换，请重新预览。")
            return
        if state == "confirmation_required" and preview_id in self._consumed_preview_ids:
            return
        if stale_confirm:
            if self.chat.clear_preview_confirmation(preview_id):
                self._pending_preview_id = None
                state = data.get("state")
                if state == "cancelled":
                    self.chat.set_preview_state("已取消", preview_id)
                elif state == "failed":
                    self.chat.set_preview_state("提交失败或已失效", preview_id)
                else:
                    self.chat.set_preview_state("已提交", preview_id)
            return
        is_new_preview = bool(preview_id and preview_id != self._pending_preview_id)
        if data.get("interpretation"):
            self.chat.append("system", data["interpretation"])
        if plan and (not execution_result or state == "confirmation_required") and (not preview_id or is_new_preview):
            if plan.get("kind") == "geometry":
                self.chat.append_geometry(plan["geometry"])
            elif plan.get("schema_version") == 1 or plan.get("schema_version") == 2:
                self.chat.append_plan(plan)
            elif plan.get("kind") == "profile_mission":
                self.chat.append_plan(plan)
                self.chat.append("system", "护航 " + "、".join(plan["guards"]))
                for candidate in plan["selection_trace"]:
                    if candidate.get("reason"):
                        self.chat.append("system", f"{candidate['skill']} · {candidate['reason']}")
            elif plan.get("kind") == "qgc_ops":
                operations = plan.get("operations", [])
                labels = []
                for op in operations:
                    operation = str(op.get("operation", "动作"))
                    if operation == "takeoff":
                        altitude = op.get("flight_altitude_m", op.get("altitude_m"))
                        labels.append(f"起飞至 {altitude:g} m" if isinstance(altitude, (int, float))
                                      else "起飞")
                    else:
                        labels.append({"arm": "解锁", "disarm": "上锁", "land": "降落",
                                       "rtl": "返航", "goto": "飞往目标"}.get(operation, operation))
                self.chat.append("agent", "操作预览 · " + "，然后".join(labels))
        if preview_id and state in ("preview", "confirmation_required"):
            if is_new_preview:
                self.chat.clear_preview_confirmation()
            self._pending_preview_id = preview_id
        if state == "confirmation_required":
            self.chat.set_preview_confirmation(preview_id)
            self.chat.append("system", data.get("message") or "请确认是否执行此预览。")
            self._restore_activity_state("等待确认")
            if self._active_action() is None:
                self.chat.set_state("等待确认")
        elif state == "preview":
            self.chat.append("system", "预览就绪；尚未提交控制动作。")
            direct_confirm = bool(preview_id and data.get("intent") == "execute"
                                  and isinstance(plan, dict) and plan.get("kind") == "qgc_ops")
            if direct_confirm:
                self.chat.set_preview_confirmation(preview_id)
                self.chat.append("system", "可直接点击“确认预览”提交，或点击取消。")
            self.chat.set_preview_state("就绪；等待确认" if direct_confirm else "就绪；等待文本确认",
                                        preview_id)
            self._restore_activity_state("预览就绪")
            if self._active_action() is None:
                self.chat.set_state("预览就绪")
        elif state in ("started", "queued", "prestream", "active", "running"):
            if self.chat.clear_preview_confirmation(preview_id):
                self._pending_preview_id = None
            action_id = str(data.get("action_id") or "")
            if data.get("mission_id") and not action_id:
                message = data.get("message") or "规划任务已提交。"
                self.chat.append("system", message)
                self._restore_activity_state("任务等待中" if data.get("task_state") == "waiting" else "任务进行中")
                return
            status = self._action_status(action_id)
            if status.get("terminal"):
                terminal_label = "飞行完成" if status.get("state") == "completed" else "飞行结束"
                self.chat.set_action_state(terminal_label, action_id, active=False)
                self.chat.set_state(terminal_label)
            else:
                self.chat.set_action_state("飞行进行中", action_id, active=True)
                self.chat.append("system", f"动作已启动：{action_id or '等待动作状态'}。")
                self.chat.set_state("飞行进行中")
        if state == "completed":
            if preview_id and self.chat.clear_preview_confirmation(preview_id):
                self._pending_preview_id = None
                self.chat.set_preview_state("已完成", preview_id)
            self.chat.append("agent", data.get("message") or "完成")
            if self._action_completed(data):
                self.chat.set_action_state("飞行完成", str(data.get("action_id") or ""), active=False)
                self.chat.set_state("飞行完成")
            else:
                self._restore_activity_state(
                    "状态查询完成" if data.get("intent") == "status" else "聊天已完成")
        elif state == "cancelled":
            self.chat.append("system", data.get("message") or "已取消")
            if preview_id:
                if self.chat.clear_preview_confirmation(preview_id):
                    self._pending_preview_id = None
                self.chat.set_preview_state("已取消", preview_id)
            self._restore_activity_state("已取消")
        elif state == "failed":
            error = data.get("error") or {"code": "unknown", "message": "未知错误"}
            self.chat.append_error(error)
            if preview_id:
                if self.chat.clear_preview_confirmation(preview_id):
                    self._pending_preview_id = None
                self.chat.set_preview_state("提交失败或已失效", preview_id)
            elif error.get("code") == "preview_not_found":
                self.chat.clear_preview_confirmation()
                self._pending_preview_id = None
                self.chat.set_preview_state("已失效")
            self._restore_activity_state("失败")

    # ------------------------------------------------------------------ API
    def _apply_api_key(self, api) -> None:
        key = self.api_view.key_value()
        if key:
            ref = self.config_service.store_api_key(key)
            api.secret_ref = ref
            self.api_view.set_secret_ref(ref)
            self.config.api = api
            self.api_view.set_key_configured(True)

    def _on_api_save(self) -> None:
        try:
            api = self.api_view.api_config()
        except ConfigError as exc:
            QMessageBox.warning(self, "配置错误", str(exc))
            return
        self._apply_api_key(api)
        self.config.api = api
        try:
            self.config_service.save(self.config)
        except ConfigError as exc:
            QMessageBox.warning(self, "配置错误", str(exc))
            return
        if self.runtime is not None:
            self.runtime.config.api = api
            self.runtime.api.config = api
        self.api_view.set_status("已保存", ok=True)

    def _on_api_models(self) -> None:
        try:
            api = self.api_view.api_config()
        except (ConfigError, ValueError) as exc:
            self.api_view.set_status(str(exc), ok=False)
            return
        key = self.api_view.key_value()
        if not key and not self.config_service.has_api_key(api):
            self.api_view.set_status("请填写 API Key", ok=False)
            return
        self.api_view.set_status("正在获取模型…", ok=True)

        def work() -> None:
            from qgc_agent.agent.api import ApiError, OpenAICompatibleClient

            client = OpenAICompatibleClient(api, api_key=key or None)
            try:
                models = client.list_models()
            except ApiError as exc:
                self.models_signal.emit(([], f"[{exc.code}] {exc.message}"))
            except Exception as exc:  # noqa: BLE001
                self.models_signal.emit(([], str(exc)))
            else:
                self.models_signal.emit((models, None))

        threading.Thread(target=work, name="qgc-ui-models", daemon=True).start()

    def _on_api_test(self) -> None:
        try:
            api = self.api_view.api_config()
        except ConfigError as exc:
            self.api_view.set_status(str(exc), ok=False)
            return
        if self.api_view.key_value():
            self._apply_api_key(api)
            self.config.api = api
            try:
                self.config_service.save(self.config)
            except ConfigError:
                pass
        if self.runtime is not None:
            self.runtime.config.api = api
            self.runtime.api.config = api
        self.api_view.set_status("测试中…", ok=True)

        def work() -> None:
            from qgc_agent.agent.api import OpenAICompatibleClient

            client = OpenAICompatibleClient(api, api_key=self.api_view.key_value() or None)
            result = client.test_connection()
            if result.get("ok"):
                self.api_state_signal.emit(result.get("message", "连接成功"), True)
            else:
                error = result.get("error") or {}
                self.api_state_signal.emit(
                    f"失败 [{error.get('code')}] {error.get('message')}", False
                )

        threading.Thread(target=work, name="qgc-ui-apitest", daemon=True).start()

    # ------------------------------------------------------------------ 刷新
    def _refresh(self) -> None:
        runtime = self.runtime
        if runtime is None:
            self.telemetry.update_snapshots([])
            for metric, value in (
                (self.metric_link, "0 / 0"), (self.metric_inject, "0"),
                (self.metric_action, "—"), (self.metric_backend, "—"),
            ):
                metric.value_label.setText(value)  # type: ignore[attr-defined]
            return
        try:
            vehicles = runtime.vehicle_list()
            self.telemetry.update_snapshots(vehicles)
            status = runtime.relay.status()
            stats = status.get("stats") or {}
            control = runtime.control.status()
            active = control.get("active")
            write_status({
                "schema_version": 1, "link": status,
                "vehicles": vehicles, "control": control,
            })
            self.metric_link.value_label.setText(  # type: ignore[attr-defined]
                f"{stats.get('qgc_to_px4', 0)} / {stats.get('px4_to_qgc', 0)}"
            )
            self.metric_inject.value_label.setText(str(stats.get("injected", 0)))  # type: ignore[attr-defined]
            self.metric_action.value_label.setText(  # type: ignore[attr-defined]
                f"{active['kind']} · {active['state']}" if active else "—"
            )
            if active:
                self.chat.set_action_state(str(active.get("state") or "飞行进行中"),
                                           str(active.get("action_id") or ""), active=True)
            else:
                self.chat.set_action_active(False)
            self.metric_backend.value_label.setText(str(status.get("backend") or "—"))  # type: ignore[attr-defined]
            self.logs.set_diagnostics(
                f"{'已接管' if runtime.relay.running else '未接管'} ｜ "
                f"错误 {stats.get('errors', 0)} ｜ 队列丢包 {stats.get('queue_drops', 0)}"
            )
            now = time.monotonic()
            if now - self._last_skill_refresh > 1.5:
                self._last_skill_refresh = now
                self._refresh_skills()
        except Exception as exc:  # noqa: BLE001
            self.log_signal.emit("warn", f"刷新状态失败：{exc}")

    def _refresh_telemetry(self) -> None:
        if self.runtime is not None:
            self.telemetry.update_snapshots(self.runtime.vehicle_list())

    def _on_runtime_event(self, kind: str, payload: object) -> None:
        data = payload if isinstance(payload, dict) else {}
        if kind == "capture_finished":
            self.chat.append("agent" if data.get("state") == "completed" else "system",
                             data.get("message") or "拍摄任务结束。")
        elif kind == "mission_finished":
            result = data.get("result") or {}
            error = result.get("error") or data.get("error") or {}
            message = error.get("message") or result.get("message") or "飞行任务已结束。"
            self.chat.append("agent" if data.get("state") == "completed" else "system", message)
            self._restore_activity_state(message)
        elif kind == "control_submitted":
            self.chat.set_state(f"动作已提交：{data.get('kind')}")
            self.chat.set_action_state("命令已接受", str(data.get("action_id") or ""), active=True)
        elif kind == "control_finished":
            state = data.get("state")
            message = data.get("message") or ""
            if data.get("reason_code") == "skill_handoff" and data.get("stop_confirmed") and data.get("mode") == "AUTO.LOITER":
                self.chat.append("agent", "盘旋已进入 HOLD，重新确认标记后开始精准降落。")
                self.chat.set_action_active(False)
                self.chat.set_state("任务交接中")
                return
            if not (self._execution_request_id and state == "completed"
                    and message.startswith("已退出 OFFBOARD")):
                self.chat.append("agent", f"{state} · {message}")
            terminal_label = "飞行完成" if state == "completed" else "飞行结束"
            self.chat.set_action_state(terminal_label, str(data.get("action_id") or ""), active=False)
            self.chat.set_state(terminal_label if data.get("action_id") else
                                ("完成" if state == "completed" else "结束"))
            self.log_signal.emit(
                "ok" if state == "completed" else "warn",
                f"动作 {state} {message}",
            )
        elif kind == "skill_error":
            self.log_signal.emit("error", f"Skill 错误：{data.get('error')}")
        elif kind == "control_command":
            self.log_signal.emit(
                "info",
                f"已注入 {data.get('kind')} · command={data.get('command')}",
            )
        elif kind == "control_ack":
            self.log_signal.emit(
                "info",
                f"飞控 ACK：command={data.get('command')} result={data.get('result')}",
            )
        elif kind == "ai_qgc_operation":
            self.log_signal.emit("info", f"QGC 操作：{data.get('operation') or data.get('kind')}")

    # ------------------------------------------------------------------ 关闭
    def closeEvent(self, event) -> None:  # noqa: N802
        self._invalidate_chat()
        runtime = self.runtime
        if runtime is not None:
            try:
                runtime.stop()
            except Exception as exc:  # noqa: BLE001
                self.log_signal.emit("error", f"清理未确认：{exc}")
                QMessageBox.warning(self, "停止失败", str(exc))
                event.ignore()
                return
            self.runtime = None
        try:
            self._save_current_config(silent=True)
        except Exception:
            pass
        event.accept()


def main(config_service=None) -> None:
    app = QApplication(sys.argv)
    app.setApplicationName("QGC-Agent")
    app.setDesktopFileName("qgc-agent")
    app.setStyleSheet(STYLESHEET)
    lock = _acquire_instance_lock()
    if lock is None:
        QMessageBox.information(None, "QGC-Agent", "已经有一个界面实例在运行。")
        return
    window = MainWindow(config_service=config_service)
    window.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
