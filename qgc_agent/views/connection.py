"""端口与链路配置页（设置窗口内使用）。"""

from __future__ import annotations

from PyQt5.QtCore import pyqtSignal
from PyQt5.QtWidgets import (
    QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QSpinBox, QVBoxLayout, QWidget,
)

from ..config import AppConfig, ConfigError, LinkConfig


def _addr_text(values) -> str:
    return ", ".join(values)


def _parse_addrs(text: str) -> list:
    return [item.strip() for item in text.replace(";", ",").split(",") if item.strip()]


class ConnectionView(QWidget):
    detect_requested = pyqtSignal()
    cleanup_requested = pyqtSignal()
    save_requested = pyqtSignal()

    def __init__(self, config: AppConfig) -> None:
        super().__init__()
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(12)

        title = QLabel("端口配置")
        title.setObjectName("SectionTitle")
        root.addWidget(title)

        card = QFrame()
        card.setObjectName("Card")
        form = QFormLayout(card)
        form.setContentsMargins(18, 18, 18, 18)
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(12)

        self.px4_addresses = QLineEdit(_addr_text(config.link.px4_addresses))
        self.px4_port = QSpinBox(); self.px4_port.setRange(1, 65535)
        self.px4_port.setValue(config.link.px4_port)
        self.qgc_addresses = QLineEdit(_addr_text(config.link.qgc_addresses))
        self.qgc_port = QSpinBox(); self.qgc_port.setRange(1, 65535)
        self.qgc_port.setValue(config.link.qgc_port)
        self.queue_num = QSpinBox(); self.queue_num.setRange(1, 65534)
        self.queue_num.setValue(config.link.queue_num)
        self.agent_sysid = QSpinBox(); self.agent_sysid.setRange(1, 255)
        self.agent_sysid.setValue(config.link.agent_sysid)
        self.agent_compid = QSpinBox(); self.agent_compid.setRange(1, 255)
        self.agent_compid.setValue(config.link.agent_compid)

        detect = QPushButton("自动检测")
        detect.clicked.connect(self.detect_requested.emit)
        port_row = QHBoxLayout()
        port_row.addWidget(self.px4_port)
        port_row.addWidget(detect)
        port_row.addStretch(1)

        form.addRow("PX4 地址", self.px4_addresses)
        form.addRow("PX4 端口", port_row)
        form.addRow("QGC 地址", self.qgc_addresses)
        form.addRow("QGC 端口", self.qgc_port)
        form.addRow("NFQUEUE 编号", self.queue_num)
        form.addRow("Agent sysid", self.agent_sysid)
        form.addRow("Agent compid", self.agent_compid)
        self.candidate_label = QLabel("未检测")
        self.candidate_label.setObjectName("Muted")
        self.candidate_label.setWordWrap(True)
        form.addRow("候选", self.candidate_label)
        root.addWidget(card)

        buttons = QHBoxLayout()
        save = QPushButton("保存")
        save.setObjectName("Primary")
        save.clicked.connect(self.save_requested.emit)
        cleanup = QPushButton("清理残留规则")
        cleanup.clicked.connect(self.cleanup_requested.emit)
        buttons.addWidget(save)
        buttons.addWidget(cleanup)
        buttons.addStretch(1)
        root.addLayout(buttons)
        root.addStretch(1)

    def link_config(self) -> LinkConfig:
        config = LinkConfig(
            px4_addresses=_parse_addrs(self.px4_addresses.text()),
            px4_port=self.px4_port.value(),
            qgc_addresses=_parse_addrs(self.qgc_addresses.text()),
            qgc_port=self.qgc_port.value(),
            queue_num=self.queue_num.value(),
            agent_sysid=self.agent_sysid.value(),
            agent_compid=self.agent_compid.value(),
        )
        if not config.px4_addresses or not config.qgc_addresses:
            raise ConfigError("PX4/QGC 地址不能为空")
        config.validate()
        return config

    def update_config(self, config: AppConfig) -> None:
        self.px4_addresses.setText(_addr_text(config.link.px4_addresses))
        self.px4_port.setValue(config.link.px4_port)
        self.qgc_addresses.setText(_addr_text(config.link.qgc_addresses))
        self.qgc_port.setValue(config.link.qgc_port)
        self.queue_num.setValue(config.link.queue_num)
        self.agent_sysid.setValue(config.link.agent_sysid)
        self.agent_compid.setValue(config.link.agent_compid)

    def set_candidates(self, candidates: list) -> None:
        if not candidates:
            self.candidate_label.setText("未找到 PX4/QGC 监听进程")
            return
        self.candidate_label.setText(
            "；".join(f"{c['role']} {c['address']}:{c['port']}" for c in candidates)
        )
