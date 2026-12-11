# 传感器注册

[profiles.py](profiles.py) 管理已支持的传感器 ID、单位、坐标系和失效时间。[registry.py](registry.py) 校验摘要、去重、计算新鲜度并记录消费者。Runtime 仍通过 `qgc_agent.perception.sensors` 导入公共接口。

输入为指定飞行器的遥测或外部摘要。输出为带来源、时间、频率、健康和能力的快照。新增传感器需要同时定义配置、摘要校验及消费方。

## 查询实时健康

Runtime IPC 和 MCP 均提供 `sensor.status`。必填参数 `vehicle` 指定目标，例如 `{"link_id":"primary","sysid":1,"compid":1}`。可选参数 `sensor_id` 过滤单个传感器。两种查询均返回 `inputs` 数组。飞控定位、姿态、电池会读取当前遥测快照，首次调用即可返回已有样本。

| health | reason | 判断依据 |
| --- | --- | --- |
| OK | fresh | 样本在有效期内，质量达到 0.8 |
| DEGRADED | low_quality | 样本在有效期内，质量低于 0.8 |
| STALE | sample_expired | 样本年龄达到 stale_after_s |
| OFFLINE | stream_timeout | 最后一次接受的样本年龄达到 offline_after_s |
| OFFLINE | never_received | 该飞行器的该传感器尚未接受过样本 |

这里的 OFFLINE 描述 Agent 的观测情况。未配置的外设也可能显示 never_received。断流后返回的摘要是最后一次接受的值，需结合 health 和 age_s 使用。飞控字段的 rate_hz 是基于注册表见到的两次更新的估计值。

外部生产者应给每一份原始样本分配唯一 raw_ref，转发同一样本时保留该引用。注册表按飞行器和传感器隔离记录，保留最近 64 个已接受引用。采样时间必须严格递增；重发、过期帧或复用近期 raw_ref 均不会推进健康时间。

在对话框输入“深度相机在线吗？”、“光流计有数据吗？”或“IMU 频率多少？”，可直接查询指定输入。[queries.py](queries.py) 负责中文名称和状态描述。这些问题查询注册表当前观测，独立于飞控控制租约。
