"""探针调度的数据结构。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ProbeSchedule:
    probe_id: str
    interval_s: float
    timeout_s: float
