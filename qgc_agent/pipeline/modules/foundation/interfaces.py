"""Skill 输入输出接口。"""

from ...contract import Module


MODULES = {
    "skill_contract": Module('foundation', 'knowledge.describe', '按 skill_id 查询接口与启停条件', ('skill_id',), 'object', ('definitions', 'skills', 'links', 'observations')),
}
