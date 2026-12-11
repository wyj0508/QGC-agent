"""任务权限范围的数据结构。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PermissionScope:
    vehicle_id: str
    action_ids: tuple[str, ...]
    expires_at_s: float
