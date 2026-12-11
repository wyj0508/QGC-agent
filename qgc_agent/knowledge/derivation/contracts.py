"""数据依赖与推导图的数据结构。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class DerivationEdge:
    provider_id: str
    input_ids: tuple[str, ...]
    output_ids: tuple[str, ...]
