"""环境事件与策略评估的数据结构。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class StrategyReview:
    reason: str
    changed_data_ids: tuple[str, ...]
    priority: Literal['safety', 'speed', 'endurance']
