"""Read-only health findings from the current sensor snapshot."""

from ..contracts import ProbeFinding


def inspect_inputs(inputs):
    for item in inputs:
        health = item["health"]
        if health != "OK":
            yield ProbeFinding(
                f'{item["id"]}.{health.lower()}',
                "warning" if health in ("DEGRADED", "STALE") else "info",
                f'{item["id"]} 状态为 {health}',
            )
