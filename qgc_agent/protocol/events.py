"""跨模块事件模型（schema_version=1）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

SCHEMA_VERSION = 1

DIRECTION_DOWN = "qgc_to_px4"     # QGC → PX4（下行）
DIRECTION_UP = "px4_to_qgc"       # PX4 → QGC（上行）


@dataclass(frozen=True)
class PacketEvent:
    """一条被观察到的 MAVLink UDP 载荷。

    raw 仅用于内部转发/解析，不进入普通日志或状态导出。
    """

    link_id: str
    direction: str
    source: tuple[str, int]
    destination: tuple[str, int]
    received_monotonic: float
    raw: bytes
    origin: str = "unknown"          # qgc / px4 / agent
    signed: bool = False
    schema_version: int = SCHEMA_VERSION

    @property
    def from_qgc(self) -> bool:
        return self.direction == DIRECTION_DOWN

    @property
    def from_px4(self) -> bool:
        return self.direction == DIRECTION_UP


@dataclass(frozen=True)
class LinkStats:
    qgc_to_px4: int = 0
    px4_to_qgc: int = 0
    bytes_qgc_to_px4: int = 0
    bytes_px4_to_qgc: int = 0
    modified: int = 0
    passthrough: int = 0
    signed: int = 0
    unparsed: int = 0
    injected: int = 0
    errors: int = 0
    queue_drops: int = 0

    def to_dict(self) -> dict:
        return {
            "qgc_to_px4": self.qgc_to_px4,
            "px4_to_qgc": self.px4_to_qgc,
            "bytes_qgc_to_px4": self.bytes_qgc_to_px4,
            "bytes_px4_to_qgc": self.bytes_px4_to_qgc,
            "modified": self.modified,
            "passthrough": self.passthrough,
            "signed": self.signed,
            "unparsed": self.unparsed,
            "injected": self.injected,
            "errors": self.errors,
            "queue_drops": self.queue_drops,
        }
