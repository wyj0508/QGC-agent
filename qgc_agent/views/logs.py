"""运行日志与链路诊断。"""

from __future__ import annotations

import html
from datetime import datetime

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QTextCursor
from PyQt5.QtWidgets import (
    QHBoxLayout, QLabel, QPushButton, QTextEdit, QVBoxLayout, QWidget,
)

from qgc_agent.operations.diagnostics import log_event

LEVEL_COLORS = {
    "info": "#3b6fa8",
    "ok": "#1f7a4d",
    "modify": "#8a6d1d",
    "warn": "#b7791f",
    "error": "#c53030",
    "sim": "#3b6fa8",
}


class LogView(QWidget):
    def __init__(self) -> None:
        super().__init__()
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        row = QHBoxLayout()
        title = QLabel("运行日志")
        title.setObjectName("SectionTitle")
        row.addWidget(title)
        self.diag_label = QLabel("")
        self.diag_label.setObjectName("Muted")
        row.addWidget(self.diag_label)
        row.addStretch(1)
        clear = QPushButton("清空")
        clear.clicked.connect(lambda: self.text.clear())
        row.addWidget(clear)
        root.addLayout(row)

        self.text = QTextEdit()
        self.text.setReadOnly(True)
        self.text.setStyleSheet(
            "QTextEdit { background: #fbfdff; border: 1px solid #d7e7f7; "
            "border-radius: 8px; padding: 8px; font-size: 12px; }"
        )
        root.addWidget(self.text, 1)

    def append_log(self, level: str, message: str) -> None:
        log_event(level, message)
        timestamp = datetime.now().strftime("%H:%M:%S")
        color = LEVEL_COLORS.get(level, "#1f2d3d")
        body = html.escape(str(message)).replace("\n", "<br>")
        self.text.append(
            f'<span style="color:#8fa3b8">[{timestamp}]</span> '
            f'<span style="color:{color}">{body}</span>'
        )
        self.text.moveCursor(QTextCursor.End)
        doc = self.text.document()
        if doc.blockCount() > 3000:
            cursor = QTextCursor(doc)
            cursor.movePosition(QTextCursor.Start)
            cursor.movePosition(QTextCursor.Down, QTextCursor.KeepAnchor, 500)
            cursor.removeSelectedText()

    def set_diagnostics(self, text: str) -> None:
        self.diag_label.setText(text)
