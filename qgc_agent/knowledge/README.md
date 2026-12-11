# 数据知识库与知识图谱

知识库把飞控遥测、外部传感器摘要、运行配置和 Skill 端口映射到稳定的数据 ID。图谱沿这些 ID 追溯来源，解释某个 Skill 需要什么，以及选定飞行器当前缺少什么。Runtime 启动后，在聊天框输入“偏航角从哪里来？”并点 **查询** 即可查看一条来源链。

| 子模块 | 负责什么 | 维护入口 |
| --- | --- | --- |
| 数据目录与存储 | 定义数据 ID、版本、单位、坐标系与来源，绑定 Skill 端口，按飞行器保存最新快照 | [storage](storage/README.md) |
| 数据推导 | 将规范化的外部定位四元数换算成偏航角，保留本次输入样本的引用 | [derivation](derivation/README.md) |
| 依赖图谱 | 根据部署清单、转换规则和快照构图，向聊天、IPC、MCP 和模块流程提供解释 | [graph](graph/README.md) |
| 机体与外设清单 | 定义机体、传感器、链路与约束的清单结构，目前为预留接口 | [inventory](inventory/README.md) |

**如何扩展。** 新增传感器时在[传感器注册表](../perception/sensors/README.md)定义输入和规范化方式。新增其他数据时在[数据目录](storage/catalog.py)登记，在[观测映射](storage/observations.py)绑定实际来源。Skill 的端口通过[清单绑定](storage/bindings.py)引用这些 ID。共享的数据定义和按版本查询的协议在 [contracts.py](contracts.py)。

**如何接入。** `knowledge.describe` 返回类型、Skill 契约、生产消费关系和观测，`knowledge.explain` 返回单个节点的上游图。两者均支持省略 `vehicle` 查静态目录。GUI 可选择飞行器，IPC 和 MCP 使用 `link_id`、`sysid`、`compid` 指定目标。完整问法及结果字段见[图谱查询说明](graph/README.md)。
