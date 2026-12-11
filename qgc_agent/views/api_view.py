"""API 配置页：填写 URL 与 Key，自动检测模型列表并选择。"""

from __future__ import annotations

from PyQt5.QtCore import pyqtSignal
from PyQt5.QtWidgets import (
    QComboBox, QDoubleSpinBox, QFormLayout, QFrame, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget,
)

from ..config import ApiConfig, ConfigError


class ApiView(QWidget):
    save_requested = pyqtSignal()
    test_requested = pyqtSignal()
    models_requested = pyqtSignal()

    def __init__(self, config: ApiConfig) -> None:
        super().__init__()
        self._secret_ref = config.secret_ref
        self._fallback_model = config.model
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(12)

        title = QLabel("API 配置")
        title.setObjectName("SectionTitle")
        root.addWidget(title)

        card = QFrame()
        card.setObjectName("Card")
        form = QFormLayout(card)
        form.setContentsMargins(18, 18, 18, 18)
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(12)

        self.base_url = QLineEdit(config.base_url)
        self.base_url.editingFinished.connect(self._request_models)
        self.api_key = QLineEdit()
        self.api_key.setEchoMode(QLineEdit.Password)
        self.api_key.setPlaceholderText("输入 API Key")
        self.api_key.editingFinished.connect(self._request_models)
        self.key_state = QLabel("未配置")
        self.key_state.setObjectName("Muted")

        self.models = QComboBox()
        self.models.addItem(config.model)
        self.models.setMinimumWidth(280)
        fetch = QPushButton("获取模型")
        fetch.clicked.connect(self.models_requested.emit)
        model_row = QHBoxLayout()
        model_row.addWidget(self.models, 1)
        model_row.addWidget(fetch)

        self.timeout = QDoubleSpinBox()
        self.timeout.setRange(1.0, 300.0)
        self.timeout.setValue(config.timeout_s)
        self.timeout.setSuffix(" s")

        form.addRow("Base URL", self.base_url)
        form.addRow("API Key", self.api_key)
        form.addRow("模型", model_row)
        form.addRow("超时", self.timeout)
        form.addRow("密钥状态", self.key_state)
        root.addWidget(card)

        buttons = QHBoxLayout()
        save = QPushButton("保存")
        save.setObjectName("Primary")
        save.clicked.connect(self.save_requested.emit)
        test = QPushButton("测试连接")
        test.clicked.connect(self.test_requested.emit)
        buttons.addWidget(save)
        buttons.addWidget(test)
        buttons.addStretch(1)
        root.addLayout(buttons)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setObjectName("Muted")
        root.addWidget(self.status_label)
        root.addStretch(1)

    # ------------------------------------------------------------------ 数据
    def key_value(self) -> str:
        return self.api_key.text().strip()

    def set_key_configured(self, configured: bool) -> None:
        self.key_state.setText("已配置" if configured else "未配置")
        self.api_key.clear()

    def set_secret_ref(self, secret_ref: str) -> None:
        self._secret_ref = secret_ref

    def model_value(self) -> str:
        return self.models.currentText().strip()

    def set_models(self, models: list) -> None:
        current = self.model_value() or self._fallback_model
        self.models.blockSignals(True)
        self.models.clear()
        for name in models:
            self.models.addItem(name)
        if current and current in models:
            self.models.setCurrentText(current)
        elif models:
            self.models.setCurrentIndex(0)
        self.models.blockSignals(False)

    def set_models_result(self, result: object) -> None:
        models, error = result if isinstance(result, tuple) and len(result) == 2 else ([], "未知错误")
        if error:
            self.set_status(str(error), ok=False)
            return
        self.set_models(list(models))
        self.set_status(f"已获取 {len(models)} 个模型", ok=True)

    def api_config(self) -> ApiConfig:
        model = self.model_value() or self._fallback_model
        if not model:
            raise ConfigError("请先获取并选择模型")
        config = ApiConfig(
            enabled=True,
            base_url=self.base_url.text().strip(),
            model=model,
            timeout_s=float(self.timeout.value()),
            secret_ref=self._secret_ref,
        )
        config.validate()
        self._fallback_model = config.model
        return config

    def update_config(self, config: ApiConfig) -> None:
        self.base_url.setText(config.base_url)
        self.timeout.setValue(config.timeout_s)
        self._secret_ref = config.secret_ref
        self._fallback_model = config.model
        self.models.clear()
        self.models.addItem(config.model)
        self.api_key.clear()

    def set_status(self, text: str, ok: bool = False) -> None:
        self.status_label.setText(text)
        self.status_label.setStyleSheet(
            f"color:{'#1f9d55' if ok else '#c53030'};"
        )

    # ------------------------------------------------------------------ 自动检测
    def _request_models(self) -> None:
        if self.base_url.text().strip():
            self.models_requested.emit()
