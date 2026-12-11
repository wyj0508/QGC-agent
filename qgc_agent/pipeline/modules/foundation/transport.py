"""通信和机载输入。"""

from ...contract import Module


MODULES = {
    "relay": Module('foundation', 'status', '中转链路状态', (), 'object', ('started', 'link', 'vehicles')),
    "telemetry": Module('foundation', 'vehicle.status', '飞控遥测快照', ('vehicle',), 'object', ('key',)),
    "sensor_status": Module('foundation', 'sensor.status', '读取全部或单个传感器健康', ('vehicle',), 'object', ('vehicle', 'inputs')),
    "sensor_ingest": Module('foundation', 'sensor.ingest', '结构化传感器摘要入库', ('vehicle', 'sensor_id', 'frame'), 'object', ('id', 'health')),
    "companion_bridge": Module('foundation', None, '原始机载数据桥接待实现', (), 'object', ()),
}
