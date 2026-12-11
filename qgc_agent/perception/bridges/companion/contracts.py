"""机载感知接入的数据结构。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CompanionFrame:
    vehicle_id: str
    sensor_id: str
    source_time_s: float
    sequence: int
