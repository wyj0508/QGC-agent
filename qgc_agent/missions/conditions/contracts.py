"""条件任务的数据结构。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class Condition:
    data_id: str
    operator: Literal['eq', 'gt', 'lt']
    expected: str | float | bool
