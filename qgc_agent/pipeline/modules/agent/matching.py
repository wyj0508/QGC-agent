"""简单指令与能力匹配。"""

from ...contract import Module


MODULES = {
    "skill_match": Module('agent', 'agent.match', '能力配置匹配', (), 'array', ()),
}
