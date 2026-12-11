"""Report format for passive runtime probes."""

from dataclasses import dataclass
from typing import Literal, Protocol


@dataclass(frozen=True)
class ProbeFinding:
    code: str
    severity: Literal["info", "warning", "error"]
    message: str


class Probe(Protocol):
    def inspect(self) -> tuple[ProbeFinding, ...]:
        """Report findings from a read-only snapshot."""
        ...
