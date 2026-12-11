"""意图分类的数据结构。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class Intent:
    kind: Literal['query', 'execute', 'hypothetical', 'chat', 'preview', 'ambiguous']
    text: str
