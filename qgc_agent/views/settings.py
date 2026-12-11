"""居中的设置窗口：左侧栏目切换端口、API、Skill 配置。"""

from __future__ import annotations

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPushButton,
    QStackedWidget, QVBoxLayout, QWidget,
)


class SettingsDialog(QDialog):
    def __init__(self, connection, api_view, skills_view, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("设置")
        self.setModal(True)
        self.setFixedSize(920, 620)
        self.setStyleSheet(
            "QDialog { background: #eef6ff; }"
        )
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        header = QHBoxLayout()
        title = QLabel("设置")
        title.setObjectName("Title")
        header.addWidget(title)
        header.addStretch(1)
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        header.addWidget(close)
        root.addLayout(header)

        body = QHBoxLayout()
        body.setSpacing(16)

        side = QWidget()
        side_layout = QVBoxLayout(side)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.setSpacing(8)
        self.nav = QListWidget()
        self.nav.setFixedWidth(180)
        for text in ("端口配置", "API 配置", "Skill 部署"):
            self.nav.addItem(QListWidgetItem(text))
        self.nav.currentRowChanged.connect(self._switch)
        side_layout.addWidget(self.nav, 1)
        body.addWidget(side)

        self.stack = QStackedWidget()
        self.stack.addWidget(connection)
        self.stack.addWidget(api_view)
        self.stack.addWidget(skills_view)
        body.addWidget(self.stack, 1)
        root.addLayout(body, 1)

        self.nav.setCurrentRow(0)
        self._center_on_parent(parent)

    def _center_on_parent(self, parent) -> None:
        if parent is None:
            return
        geometry = parent.frameGeometry()
        self.move(
            geometry.center().x() - self.width() // 2,
            geometry.center().y() - self.height() // 2,
        )

    def _switch(self, row: int) -> None:
        if 0 <= row < self.stack.count():
            self.stack.setCurrentIndex(row)

    def select_page(self, name: str) -> None:
        mapping = {"端口配置": 0, "API 配置": 1, "Skill 部署": 2}
        if name in mapping:
            self.nav.setCurrentRow(mapping[name])
