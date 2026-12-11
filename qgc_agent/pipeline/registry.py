"""Compose the built-in report modules with named, explicitly installed providers."""

from collections.abc import Callable, Mapping
from types import MappingProxyType

from .branch import PipelineError
from .contract import Module
from .modules import agent, assurance, foundation


def _collect():
    modules = {}
    for group in (*foundation.GROUPS, *agent.GROUPS, *assurance.GROUPS):
        duplicates = modules.keys() & group.keys()
        if duplicates:
            raise ValueError(f"模块 ID 冲突：{sorted(duplicates)}")
        modules.update(group)
    return MappingProxyType(modules)


MODULES = _collect()
Handler = Callable[[dict], object]


class Registry:
    """Each registry owns a snapshot of the available contracts and implementations."""

    def __init__(self, modules: Mapping[str, Module] = MODULES, providers=None):
        self.modules = MappingProxyType(dict(modules))
        self._providers = dict(providers or {})
        for (module, name), handler in self._providers.items():
            if module not in self.modules or not isinstance(name, str) or not name or name == "runtime":
                raise PipelineError(f"无效的模块实现：{module}/{name}")
            if not callable(handler):
                raise PipelineError(f"{module}/{name} 需要可调用的实现")

    def with_module(self, module: str, contract: Module):
        if not isinstance(module, str) or not module.isidentifier() or module in self.modules:
            raise PipelineError(f"模块 ID 无效或已注册：{module}")
        return Registry({**self.modules, module: contract}, self._providers)

    def with_provider(self, module: str, name: str, handler: Handler):
        key = (module, name)
        if key in self._providers:
            raise PipelineError(f"模块实现已存在：{module}/{name}")
        return Registry(self.modules, {**self._providers, key: handler})

    def choices(self, module):
        names = sorted(name for owner, name in self._providers if owner == module)
        return (["runtime"] if self.modules[module].method is not None else []) + names

    def handler(self, module, provider):
        return self._providers[module, provider]


DEFAULT_REGISTRY = Registry(providers=agent.CONDITION_PROVIDERS)
