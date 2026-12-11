"""任务拆解与规划。"""

from ...contract import Module


MODULES = {
    "geometry_plan": Module('agent', 'geometry.plan', '几何任务规划', ('instruction',), 'object', ('shape', 'intent')),
    "task_plan": Module('agent', None, '通用独立计划入口待接入', (), 'object', ()),
    "task_status": Module('agent', 'mission.status', '任务状态和进度', ('vehicle',), 'object', ('mission', 'state')),
}
