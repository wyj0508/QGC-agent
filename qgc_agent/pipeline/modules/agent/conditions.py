"""条件与结果交接。"""

from ...contract import Module


MODULES = {
    "task_conditions": Module('agent', 'condition.evaluate', '对传入观测求值，返回满足、未满足或未知', ('condition', 'observations'), 'object', ('state', 'value', 'data_id')),
}


def local_condition(arguments):
    from ....missions.conditions.evaluate import condition_report

    return condition_report(arguments)


PROVIDERS = {("task_conditions", "local"): local_condition}
