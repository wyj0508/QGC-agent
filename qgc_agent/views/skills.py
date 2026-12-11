"""Skill 部署、启用勾选与启停页（设置窗口内使用）。"""

from __future__ import annotations

import json

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)


class SkillsView(QWidget):
    deploy_requested = pyqtSignal()
    start_requested = pyqtSignal()
    stop_requested = pyqtSignal()
    remove_requested = pyqtSignal()
    refresh_requested = pyqtSignal()
    enabled_changed = pyqtSignal(str, bool)

    def __init__(self) -> None:
        super().__init__()
        self._updating = False
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(10)

        title = QLabel("Skill 部署")
        title.setObjectName("SectionTitle")
        root.addWidget(title)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["启用", "ID", "名称", "版本", "状态", "错误"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.verticalHeader().setVisible(False)
        self.table.itemChanged.connect(self._on_item_changed)
        root.addWidget(self.table, 1)

        params_row = QHBoxLayout()
        params_row.addWidget(QLabel("启动参数"))
        self.parameter_input = QLineEdit()
        self.parameter_input.setPlaceholderText("如：起飞 5m / 飞到 47.3977,8.5456,20")
        params_row.addWidget(self.parameter_input, 1)
        params_row.addWidget(QLabel("护航"))
        self.guards_input = QLineEdit()
        self.guards_input.setPlaceholderText("护航配置 JSON")
        params_row.addWidget(self.guards_input, 1)
        root.addLayout(params_row)

        buttons = QHBoxLayout()
        deploy = QPushButton("部署…")
        deploy.setObjectName("Primary")
        start = QPushButton("启动")
        stop = QPushButton("停止")
        remove = QPushButton("移除")
        refresh = QPushButton("刷新")
        deploy.clicked.connect(self.deploy_requested.emit)
        start.clicked.connect(self.start_requested.emit)
        stop.clicked.connect(self.stop_requested.emit)
        remove.clicked.connect(self.remove_requested.emit)
        refresh.clicked.connect(self.refresh_requested.emit)
        for button in (deploy, start, stop, remove, refresh):
            buttons.addWidget(button)
        buttons.addStretch(1)
        root.addLayout(buttons)

        self.status_label = QLabel("")
        self.status_label.setObjectName("Muted")
        root.addWidget(self.status_label)

    def update_skills(self, items: list) -> None:
        items = sorted(items, key=lambda item: (
            not item.get("enabled", True),
            (item.get("manifest") or {}).get("id", ""),
        ))
        self._updating = True
        self.table.setRowCount(len(items))
        for row, item in enumerate(items):
            manifest = item.get("manifest") or {}
            enabled = bool(item.get("enabled", True))
            check = QTableWidgetItem()
            check.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            check.setCheckState(Qt.Checked if enabled else Qt.Unchecked)
            check.setData(Qt.UserRole, manifest.get("id", ""))
            self.table.setItem(row, 0, check)
            status = "running" if item.get("running") else item.get("status", "")
            values = [
                manifest.get("id", ""),
                manifest.get("name", ""),
                manifest.get("version", ""),
                status,
                item.get("error") or "",
            ]
            for column, value in enumerate(values, start=1):
                cell = QTableWidgetItem(str(value))
                if not enabled:
                    cell.setForeground(Qt.gray)
                self.table.setItem(row, column, cell)
        if items:
            self.table.selectRow(0)
        self._updating = False

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._updating or item.column() != 0:
            return
        skill_id = item.data(Qt.UserRole) or ""
        if skill_id:
            self.enabled_changed.emit(skill_id, item.checkState() == Qt.Checked)

    def selected_skill_id(self) -> str:
        row = self.table.currentRow()
        if row < 0:
            return ""
        item = self.table.item(row, 1)
        return item.text() if item else ""

    def selected_parameters(self) -> dict:
        text = self.parameter_input.text().strip()
        if text.startswith("{"):
            return json.loads(text)
        return {"instruction": text} if text else {}

    def selected_guards(self):
        text = self.guards_input.text().strip()
        return json.loads(text) if text else None

    def set_status(self, text: str) -> None:
        self.status_label.setText(text)
