"""Versioned data definitions shared by storage and dependency queries."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class DataDefinition:
    id: str
    version: int
    unit: str
    frame_id: str
    description: str
    source_kind: str = ""
    source_ref: str = ""
    capability: str | None = None


class DataCatalog(Protocol):
    def lookup(self, data_id: str, version: int) -> DataDefinition | None:
        """Resolve a declared data type by its stable ID and version."""
        ...
