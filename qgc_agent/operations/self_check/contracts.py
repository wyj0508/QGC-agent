"""机身与外设自检的数据结构。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class CheckResult:
    component_id: str
    status: Literal['ready', 'unavailable', 'unknown']
    finding_codes: tuple[str, ...]
