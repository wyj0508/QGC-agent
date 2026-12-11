"""Evaluation of typed task observations without implicit coercion."""

import math

from .contracts import Condition


def evaluate(condition: Condition, observations: dict) -> bool | None:
    """Return None while the observation is missing or unusable."""
    actual = observations.get(condition.data_id)
    expected = condition.expected
    if (type(actual) not in (bool, str, int, float)
            or (type(actual) is float and not math.isfinite(actual))
            or (type(expected) is float and not math.isfinite(expected))):
        return None
    if condition.operator == "eq":
        if type(actual) != type(expected) and not (
                type(actual) in (int, float) and type(expected) in (int, float)):
            return None
        return actual == expected
    if type(actual) not in (int, float) or type(expected) not in (int, float):
        return None
    if condition.operator == "gt":
        return actual > expected
    if condition.operator == "lt":
        return actual < expected
    return None


def condition_report(params):
    """Evaluate a JSON request locally or through the Runtime adapter."""

    raw = params.get("condition")
    observations = params.get("observations")
    if not isinstance(observations, dict) or not isinstance(raw, dict):
        raise ValueError("需要 condition 和 observations 对象")
    if set(raw) != {"data_id", "operator", "expected"}:
        raise ValueError("条件需要 data_id、operator 和 expected")
    condition = Condition(**raw)
    if (not isinstance(condition.data_id, str) or not condition.data_id.strip()
            or condition.operator not in ("eq", "gt", "lt")
            or type(condition.expected) not in (str, bool, int, float)
            or (condition.operator != "eq" and type(condition.expected) not in (int, float))):
        raise ValueError("条件字段、比较符或预期值类型无效")
    result = evaluate(condition, observations)
    state = "unknown" if result is None else ("met" if result else "unmet")
    return {"state": state, "value": result, "data_id": condition.data_id}


def describe_condition(params):
    from ...control import ControlError

    try:
        return condition_report(params)
    except ValueError as exc:
        raise ControlError("invalid_request", str(exc)) from exc
