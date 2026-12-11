"""数据依赖与推导。"""

from ...contract import Module


MODULES = {
    "derivation": Module('agent', 'flight_check.run', '查询确定性推导结果', ('vehicle',), 'object', ('fields', 'sensors')),
}
