"""语义分类。"""

from ...contract import Module


MODULES = {
    "intent": Module('agent', 'agent.intent', '只读分类及查询字段', ('text',), 'object', ('kind', 'route', 'fields')),
}
