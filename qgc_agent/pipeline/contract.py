"""Stable public contract of a composable pipeline module."""

from dataclasses import dataclass

from .branch import PipelineError


@dataclass(frozen=True)
class Module:
    group: str
    method: str | None
    description: str
    required: tuple[str, ...] = ()
    result_type: str = "object"
    outputs: tuple[str, ...] = ()

    def check_result(self, value):
        if self.result_type == "array":
            if not isinstance(value, list):
                raise PipelineError("模块应返回数组")
            return
        if not isinstance(value, dict):
            raise PipelineError("模块应返回对象")
        missing = set(self.outputs) - value.keys()
        if missing:
            raise PipelineError("模块输出缺少字段：" + "、".join(sorted(missing)))
