"""并行资源调度。"""

from ...contract import Module


MODULES = {
    "parallel_tasks": Module('agent', None, '流程并行调度待接入', (), 'object', ()),
}
