"""Compile declarative steps and pass JSON results by explicit references."""

from dataclasses import dataclass
from typing import Any

from .branch import PipelineError, When, condition_state
from .registry import DEFAULT_REGISTRY


@dataclass(frozen=True)
class Step:
    id: str
    module: str
    args: dict
    when: When | None = None
    dependencies: tuple[str, ...] = ()
    provider: str = "runtime"


def resolve(value: Any, context: dict, *, validate=False, dependencies=None):
    if isinstance(value, dict):
        if "$ref" not in value:
            return {key: resolve(item, context, validate=validate, dependencies=dependencies) for key, item in value.items()}
        reference = value["$ref"]
        if set(value) != {"$ref"} or not isinstance(reference, str):
            raise PipelineError("引用必须只包含字符串 $ref")
        parts = reference.split(".")
        if not all(parts) or parts[0] not in context:
            raise PipelineError(f"未知引用或引用了后续步骤：{reference}")
        if dependencies is not None and parts[0] != "inputs":
            dependencies.add(parts[0])
        if validate and parts[0] != "inputs":
            return None
        result = context[parts[0]]
        for part in parts[1:]:
            if isinstance(result, dict) and part in result:
                result = result[part]
            elif (isinstance(result, list) and part.isascii() and part.isdecimal()
                  and len(part) <= 10 and int(part) < len(result)):
                result = result[int(part)]
            else:
                raise PipelineError(f"引用路径不存在：{reference}")
        return result
    if isinstance(value, list):
        return [resolve(item, context, validate=validate, dependencies=dependencies) for item in value]
    return value


def compile_pipeline(spec, *, registry=DEFAULT_REGISTRY):
    if not isinstance(spec, dict) or set(spec) - {"version", "inputs", "steps", "providers"}:
        raise PipelineError("流程必须是包含 version、inputs、steps 的对象")
    inputs, raw = spec.get("inputs", {}), spec.get("steps")
    if type(spec.get("version")) is not int or spec["version"] != 1:
        raise PipelineError("流程 version 必须为 1")
    if not isinstance(inputs, dict) or not isinstance(raw, list) or not raw:
        raise PipelineError("需要对象类型 inputs 和非空 steps")
    providers = spec.get("providers", {})
    if not isinstance(providers, dict):
        raise PipelineError("providers 必须是模块名到实现名的对象")
    for module_id, provider in providers.items():
        if module_id not in registry.modules or provider not in registry.choices(module_id):
            raise PipelineError(f"未注册的模块实现：{module_id}/{provider}")
    names = {"inputs": inputs}
    steps = []
    previous = {}
    for item in raw:
        if not isinstance(item, dict) or set(item) - {"id", "module", "args", "when"}:
            raise PipelineError("每步仅支持 id、module、args、when")
        name, module, args = item.get("id"), item.get("module"), item.get("args", {})
        if not isinstance(name, str) or not name.isidentifier() or name in names:
            raise PipelineError(f"步骤 ID 无效或重复：{name}")
        if not isinstance(module, str) or module not in registry.modules:
            raise PipelineError(f"未注册模块：{module}")
        if not isinstance(args, dict):
            raise PipelineError(f"{name} 的 args 必须是对象")
        missing = set(registry.modules[module].required) - args.keys()
        if missing and "$ref" not in args:
            raise PipelineError(f"{name} 缺少参数：{', '.join(sorted(missing))}")
        try:
            when = When.parse(item["when"], previous) if "when" in item else None
            dependencies = {when.step} if when else set()
            resolved = resolve(args, names, validate=True, dependencies=dependencies)
        except PipelineError as exc:
            raise PipelineError(f"{name}：{exc}") from exc
        if "$ref" in args and args["$ref"].split(".")[0] == "inputs":
            if not isinstance(resolved, dict) or set(registry.modules[module].required) - resolved.keys():
                raise PipelineError(f"{name} 引用的参数对象不符合模块要求")
        names[name] = None
        previous[name] = module
        steps.append(Step(name, module, args, when, tuple(sorted(dependencies)),
                          providers.get(module, "runtime")))
    return inputs, steps


def run_pipeline(spec, call=None, *, registry=DEFAULT_REGISTRY):
    inputs, steps = compile_pipeline(spec, registry=registry)
    pending = [step.module for step in steps if step.provider not in registry.choices(step.module)]
    if pending:
        raise PipelineError("流程包含预留模块：" + "、".join(pending))
    if call is None and any(step.provider == "runtime" for step in steps):
        raise PipelineError("流程包含 Runtime 步骤，需要提供 IPC 调用函数")
    context = {"inputs": inputs}
    skipped = {}
    for step in steps:
        missing = [source for source in step.dependencies if source in skipped]
        if missing:
            skipped[step.id] = {"state": "skipped", "reason": "dependency_skipped",
                                "dependencies": missing}
            continue
        try:
            if step.when:
                state = condition_state(context[step.when.step])
                if state != step.when.state:
                    skipped[step.id] = {"state": "skipped", "reason": "condition_mismatch",
                                        "condition": step.when.step, "observed": state,
                                        "expected": step.when.state}
                    continue
            module = registry.modules[step.module]
            arguments = resolve(step.args, context)
            if not isinstance(arguments, dict) or set(module.required) - arguments.keys():
                raise PipelineError("解析后的参数对象不符合模块要求")
            if step.provider == "runtime":
                result = _runtime_result(call(module.method, arguments))
            else:
                result = registry.handler(step.module, step.provider)(arguments)
            module.check_result(result)
            if step.module == "task_conditions":
                condition_state(result)
            context[step.id] = result
        except (ValueError, OSError, TypeError, KeyError) as exc:
            raise PipelineError(f"{step.id}（{step.module}/{step.provider}）：{exc}") from exc
    return {step.id: skipped[step.id] if step.id in skipped else context[step.id] for step in steps}


def _runtime_result(response):
    if not isinstance(response, dict) or type(response.get("ok")) is not bool:
        raise PipelineError(f"Runtime 返回了无效的响应")
    if response.get("ok") is not True:
        error = response.get("error")
        if not isinstance(error, dict):
            raise PipelineError(f"Runtime 调用失败，缺少错误详情")
        raise PipelineError(f'[{error.get("code", "runtime_error")}] {error.get("message", "调用失败")}')
    return response.get("result")
