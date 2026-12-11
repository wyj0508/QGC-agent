"""主页底部 AI 对话栏。"""

from __future__ import annotations

import html

from PyQt5.QtCore import pyqtSignal
from PyQt5.QtGui import QTextCursor
from PyQt5.QtWidgets import (
    QHBoxLayout, QLabel, QLineEdit, QPushButton, QTextEdit, QVBoxLayout, QWidget,
)


class ChatView(QWidget):
    send_requested = pyqtSignal(str, str)
    cancel_requested = pyqtSignal()
    confirm_preview_requested = pyqtSignal(str)
    cancel_preview_requested = pyqtSignal(str)
    stop_action_requested = pyqtSignal()

    def __init__(self) -> None:
        super().__init__()
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("AI 对话")
        title.setObjectName("SectionTitle")
        header.addWidget(title)
        self.state_label = QLabel("")
        self.state_label.setObjectName("Muted")
        header.addWidget(self.state_label)
        self.preview_state_label = QLabel("预览：无")
        self.preview_state_label.setObjectName("Muted")
        header.addWidget(self.preview_state_label)
        self.action_state_label = QLabel("动作：无")
        self.action_state_label.setObjectName("Muted")
        header.addWidget(self.action_state_label)
        header.addStretch(1)
        root.addLayout(header)

        self.transcript = QTextEdit()
        self.transcript.setReadOnly(True)
        self.transcript.setMinimumHeight(120)
        self.transcript.setMaximumHeight(180)
        root.addWidget(self.transcript, 1)

        row = QHBoxLayout()
        self.input = QLineEdit()
        self.input.setPlaceholderText("描述任务，例如：向前飞 2 秒，然后悬停 1 秒；或：画 r=10m 的圆")
        self.execute_btn = QPushButton("执行")
        self.execute_btn.setObjectName("Primary")
        self.query_btn = QPushButton("查询")
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.setEnabled(False)
        self.confirm_preview_btn = QPushButton("确认执行预览")
        self.confirm_preview_btn.setVisible(False)
        self.cancel_preview_btn = QPushButton("取消预览")
        self.cancel_preview_btn.setVisible(False)
        self.stop_action_btn = QPushButton("停止动作")
        self.stop_action_btn.setEnabled(False)
        self.execute_btn.clicked.connect(lambda: self._on_send("execute"))
        self.query_btn.clicked.connect(lambda: self._on_send("query"))
        self.input.returnPressed.connect(lambda: self._on_send("query"))
        self.cancel_btn.clicked.connect(self.cancel_requested.emit)
        self.confirm_preview_btn.clicked.connect(self._confirm_preview)
        self.cancel_preview_btn.clicked.connect(self._cancel_preview)
        self.stop_action_btn.clicked.connect(self.stop_action_requested.emit)
        row.addWidget(self.input, 1)
        row.addWidget(self.execute_btn)
        row.addWidget(self.query_btn)
        row.addWidget(self.cancel_btn)
        row.addWidget(self.confirm_preview_btn)
        row.addWidget(self.cancel_preview_btn)
        row.addWidget(self.stop_action_btn)
        root.addLayout(row)

    def _on_send(self, mode: str) -> None:
        text = self.input.text().strip()
        if not text:
            return
        self.input.clear()
        self.send_requested.emit(text, mode)

    def append(self, role: str, text: str) -> None:
        label = {"user": "你", "agent": "Agent", "system": "系统"}.get(role, role)
        color = {"user": "#2563eb", "agent": "#1f7a4d", "system": "#b7791f"}.get(role, "#1f2d3d")
        body = html.escape(str(text)).replace("\n", "<br>")
        self.transcript.append(f'<b style="color:{color}">{label}：</b> {body}')
        self.transcript.moveCursor(QTextCursor.End)

    def append_plan(self, plan: dict) -> None:
        steps = plan.get("steps") or []
        steps_by_id = {step.get("id"): step for step in steps}
        lines = [f"计划 · 总时长 {plan.get('total_duration_s', 0):.1f}s"]
        for index, step in enumerate(steps, 1):
            if step.get("skill_id"):
                dependencies = step.get("depends_on") or []
                suffix = f" · 依赖 {', '.join(dependencies)}" if dependencies else ""
                landing = steps_by_id.get(step.get("marker_landing_id")) if step.get("marker_landing_id") else None
                if landing:
                    target = landing["parameters"]["target_id"]
                    suffix += f" · 同时搜索 ArUco {target}，识别后交接给精准降落"
                phase = f"{step['phase']} · " if step.get("phase") else ""
                lines.append(
                    f"{index}. {phase}Skill {step.get('skill_id')} {step.get('parameters') or {}}{suffix}"
                )
                continue
            vector = step.get("vector")
            lines.append(
                f"{index}. {step.get('kind')} {step.get('frame', '')} "
                f"{vector if vector else ''} {step.get('duration_s') or ''}".rstrip()
            )
        self.append("agent", "\n".join(lines))

    def append_geometry(self, geometry: dict) -> None:
        shape = "圆" if geometry.get("shape") == "circle" else "正方形"
        intent = geometry.get("intent") or {}
        self.append(
            "agent",
            f"几何路径 · {shape} · {geometry.get('size_m')} m · "
            f"{len(intent.get('path') or [])} 个航点 · "
            f"{intent.get('speed_mps')} m/s",
        )

    def append_error(self, error: dict) -> None:
        self.append("system", f"失败 [{error.get('code', '')}] {error.get('message', '')}")

    def set_busy(self, busy: bool) -> None:
        # 自然语言只读查询可在其他请求/动作运行时继续提交。
        self.execute_btn.setEnabled(True)
        self.cancel_btn.setEnabled(busy)
        self.input.setEnabled(True)

    def set_preview_confirmation(self, preview_id: str) -> None:
        self.confirm_preview_btn.setProperty("preview_id", preview_id)
        self.cancel_preview_btn.setProperty("preview_id", preview_id)
        self.confirm_preview_btn.setVisible(bool(preview_id))
        self.cancel_preview_btn.setVisible(bool(preview_id))
        self.set_preview_state("等待确认" if preview_id else "无有效预览", preview_id)

    def clear_preview_confirmation(self, preview_id: str = "") -> bool:
        current_id = str(self.confirm_preview_btn.property("preview_id") or "")
        if preview_id and current_id and preview_id != current_id:
            return False
        self.confirm_preview_btn.setEnabled(True)
        self.cancel_preview_btn.setEnabled(True)
        self.set_preview_confirmation("")
        return True

    def set_preview_state(self, state: str, preview_id: str = "") -> None:
        self.preview_state_label.setText(f"预览：{state}" if state else "预览：无")
        if preview_id:
            self.preview_state_label.setToolTip(f"预览 ID：{preview_id}")
        else:
            self.preview_state_label.setToolTip("")

    def set_action_state(self, state: str, action_id: str = "", active: bool = False) -> None:
        label = f"动作：{state}" if state else "动作：无"
        if action_id:
            label += f" · {action_id}"
        self.action_state_label.setText(label)
        self.action_state_label.setToolTip(f"动作 ID：{action_id}" if action_id else "")
        self.stop_action_btn.setEnabled(active)

    def set_action_active(self, active: bool) -> None:
        self.stop_action_btn.setEnabled(active)
        if active and self.action_state_label.text() == "动作：无":
            self.set_action_state("飞行进行中", active=True)

    def _confirm_preview(self) -> None:
        preview_id = self.confirm_preview_btn.property("preview_id")
        if preview_id:
            self.confirm_preview_requested.emit(str(preview_id))

    def _cancel_preview(self) -> None:
        preview_id = self.cancel_preview_btn.property("preview_id")
        if preview_id:
            self.cancel_preview_requested.emit(str(preview_id))

    def set_state(self, text: str) -> None:
        self.state_label.setText(text)
