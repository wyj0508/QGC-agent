"""运行探针。"""

from ...contract import Module


MODULES = {
    "probe": Module('assurance', 'flight_check.run', '读取传感器健康发现', ('vehicle',), 'object', ('fields', 'sensors')),
}
