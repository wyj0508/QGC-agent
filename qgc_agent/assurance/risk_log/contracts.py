"""风险事件目录与存档的数据结构。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RiskEvent:
    code: str
    vehicle_id: str
    observed_at_s: float
    evidence_refs: tuple[str, ...]
