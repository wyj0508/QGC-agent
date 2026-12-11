"""机体与外设目录的数据结构。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class VehicleInventory:
    vehicle_id: str
    sensor_ids: tuple[str, ...]
    link_ids: tuple[str, ...]
    constraint_ids: tuple[str, ...]
