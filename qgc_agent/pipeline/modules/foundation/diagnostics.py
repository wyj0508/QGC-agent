"""机身自检。"""

from ...contract import Module


MODULES = {
    "self_check": Module('foundation', 'flight_check.run', '飞行器体检', ('vehicle',), 'object', ('vehicle', 'fields', 'sensors')),
}
