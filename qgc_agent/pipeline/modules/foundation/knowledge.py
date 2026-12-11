"""知识库与数据关联。"""

from ...contract import Module


MODULES = {
    "knowledge_explain": Module("foundation", "knowledge.explain", "跟踪数据和能力依赖",
                                ("kind", "id"), "object", ("root", "nodes", "edges", "truncated")),
    "knowledge": Module('foundation', 'knowledge.describe', '数据字典、Skill 端口和观测', (), 'object', ('definitions', 'skills', 'links', 'observations')),
}
