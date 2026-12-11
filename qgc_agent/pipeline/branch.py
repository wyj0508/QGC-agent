"""Conditional execution based on a previous condition.evaluate result."""

from dataclasses import dataclass


class PipelineError(ValueError):
    """Invalid pipeline definition, result reference or Runtime response."""


@dataclass(frozen=True)
class When:
    step: str
    state: str

    @classmethod
    def parse(cls, raw, previous):
        if not isinstance(raw, dict) or set(raw) != {"step", "is"}:
            raise PipelineError("when 需要 step 和 is 两个字段")
        source, state = raw["step"], raw["is"]
        if not isinstance(source, str) or previous.get(source) != "task_conditions":
            raise PipelineError("when.step 必须指向已声明的 task_conditions 步骤")
        if state not in ("met", "unmet", "unknown"):
            raise PipelineError("when.is 只支持 met、unmet 或 unknown")
        return cls(source, state)


def condition_state(result):
    if not isinstance(result, dict) or "value" not in result:
        raise PipelineError("条件结果缺少 state 或 value")
    state = result.get("state")
    for allowed, expected in (("met", True), ("unmet", False), ("unknown", None)):
        if state == allowed and result["value"] is expected:
            return allowed
    raise PipelineError("条件结果 state 与 value 不匹配")
