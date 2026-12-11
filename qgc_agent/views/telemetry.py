"""主页右侧实时状态栏。"""

from __future__ import annotations

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from .theme import ACCENT, BORDER, MUTED


def _fmt_vec(value, unit="", digits=2) -> str:
    if not value:
        return "—"
    return " / ".join(f"{float(v):.{digits}f}" for v in value) + (f" {unit}" if unit else "")


def _field(snapshot: dict, name: str):
    item = snapshot.get(name) or {}
    return item.get("value"), item.get("fresh", False), item.get("age_s")


class _VehicleCard(QFrame):
    def __init__(self, snapshot: dict, selected: bool, on_select) -> None:
        super().__init__()
        self._key = snapshot.get("key") or {}
        self._on_select = on_select
        self.setObjectName("Card")
        self.setCursor(Qt.PointingHandCursor)
        self.setStyleSheet(
            f"QFrame#Card {{ background: #ffffff; border: 1px solid "
            f"{'#3b82f6' if selected else BORDER}; border-radius: 10px; }}"
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(6)

        header = QHBoxLayout()
        key = self._key
        name = QLabel(f"S{key.get('sysid', '?')} · C{key.get('compid', '?')}")
        name.setStyleSheet("font-weight: 600; font-size: 14px;")
        header.addWidget(name)
        header.addStretch(1)
        mode = QLabel(str(snapshot.get("mode") or "—"))
        mode.setObjectName("Badge")
        header.addWidget(mode)
        layout.addLayout(header)

        status = QHBoxLayout()
        armed = QLabel("已解锁" if snapshot.get("armed") else "未解锁")
        armed.setStyleSheet(
            f"color: {'#1f9d55' if snapshot.get('armed') else '#8a6d3b'}; font-weight: 600;"
        )
        status.addWidget(armed)
        status.addStretch(1)
        age = snapshot.get("heartbeat_age_s")
        fresh = QLabel(f"心跳 {age:.1f}s" if age is not None else "心跳 —")
        fresh.setStyleSheet(f"color: {MUTED};")
        status.addWidget(fresh)
        layout.addLayout(status)

        position, pos_fresh, _ = _field(snapshot, "position_ned")
        velocity, vel_fresh, _ = _field(snapshot, "velocity_ned")
        attitude, att_fresh, _ = _field(snapshot, "attitude")
        battery, _, _ = _field(snapshot, "battery")
        gps, _, _ = _field(snapshot, "gps")

        for label, value, fresh_flag in (
            ("位置 N/E/D", _fmt_vec(position, "m"), pos_fresh),
            ("速度 N/E/D", _fmt_vec(velocity, "m/s"), vel_fresh),
            ("姿态 R/P/Y", _fmt_vec(attitude, "rad"), att_fresh),
        ):
            row = QHBoxLayout()
            key_label = QLabel(label)
            key_label.setStyleSheet(f"color: {MUTED};")
            value_label = QLabel(value)
            value_label.setStyleSheet(
                f"color: {'#1f2d3d' if fresh_flag else '#9aabbd'};"
            )
            row.addWidget(key_label)
            row.addStretch(1)
            row.addWidget(value_label)
            layout.addLayout(row)

        extras = []
        if battery:
            remaining = battery.get("remaining_pct")
            voltage = battery.get("voltage_v")
            extras.append(
                "电量 " + (f"{remaining}%" if remaining is not None else "—")
                + (f" / {voltage:.1f}V" if voltage else "")
            )
        if gps:
            extras.append(f"GPS {gps.get('fix_type', 0)} · {gps.get('satellites', 0)} 星")
        if extras:
            label = QLabel(" ｜ ".join(extras))
            label.setStyleSheet(f"color: {MUTED};")
            layout.addWidget(label)

        caps = snapshot.get("capabilities") or []
        if caps:
            caps_label = QLabel("能力 " + ", ".join(caps))
            caps_label.setWordWrap(True)
            caps_label.setStyleSheet(f"color: {MUTED}; font-size: 11px;")
            layout.addWidget(caps_label)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        self._on_select(self._key)
        super().mousePressEvent(event)


class TelemetryView(QWidget):
    selection_changed = pyqtSignal(dict)
    def __init__(self) -> None:
        super().__init__()
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("实时状态")
        title.setObjectName("SectionTitle")
        header.addWidget(title)
        header.addStretch(1)
        refresh = QPushButton("刷新")
        refresh.clicked.connect(self.refresh_requested)
        header.addWidget(refresh)
        root.addLayout(header)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self._container = QWidget()
        self._cards_layout = QVBoxLayout(self._container)
        self._cards_layout.setContentsMargins(0, 0, 0, 0)
        self._cards_layout.setSpacing(10)
        self._cards_layout.addStretch(1)
        self.scroll.setWidget(self._container)
        root.addWidget(self.scroll, 1)

        self._empty = QLabel("暂无目标")
        self._empty.setObjectName("Muted")
        self._cards_layout.insertWidget(0, self._empty)
        self._snapshots = []
        self._selected = None
        self._cards = []
        self.refresh_callback = None

    def refresh_requested(self) -> None:
        if self.refresh_callback:
            self.refresh_callback()

    def count(self) -> int:
        return len(self._snapshots)

    def update_snapshots(self, snapshots: list) -> None:
        self._snapshots = snapshots
        for card in self._cards:
            self._cards_layout.removeWidget(card)
            card.deleteLater()
        self._cards = []
        self._empty.setVisible(not snapshots)
        for snapshot in snapshots:
            key = snapshot.get("key") or {}
            card = _VehicleCard(snapshot, key == self._selected, self._select)
            self._cards_layout.insertWidget(self._cards_layout.count() - 1, card)
            self._cards.append(card)
        if snapshots and self._selected is None:
            self._selected = snapshots[0].get("key")

    def _select(self, key: dict) -> None:
        changed = key != self.selected_vehicle()
        self._selected = key
        self.update_snapshots(self._snapshots)
        if changed:
            self.selection_changed.emit(dict(key))

    def selected_vehicle(self) -> dict:
        if self._selected:
            return dict(self._selected)
        if self._snapshots:
            return dict(self._snapshots[0].get("key") or {})
        return {}
