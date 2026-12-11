"""知识库版本存储的数据结构。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CatalogRevision:
    revision: str
    definition_ids: tuple[str, ...]
