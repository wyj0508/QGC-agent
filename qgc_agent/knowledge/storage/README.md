# SQLite 知识库

- [database.py](database.py) 管理数据类型、Skill 契约、输入输出端口及最新观测表。
- [bindings.py](bindings.py) 将配置、传感器定义和已部署 Skill 清单映射成标准数据 ID。内置 Skill 的输出与运行环境在这里维护。
- [catalog.py](catalog.py) 汇总传感器、遥测、推导数据、配置和 Skill 输出的数据定义，通过同一个 ID 和版本查询单位、坐标系与来源。
- [observations.py](observations.py) 将同一次读到的飞控遥测、传感器摘要和当前配置映射到目录 ID。GPS 定位质量与经纬度分别使用 `telemetry.gps` 和 `telemetry.global_position`。
- [contracts.py](contracts.py) 定义目录修订结构。

Runtime 首次处理知识库查询时创建 SQLite 文件。文件与 Runtime IPC socket 同目录，以 `.knowledge.sqlite3` 为后缀。端口通过 SQLite 外键引用数据字典，通过同一数据 ID 查询生产者和消费者。查询时更新已部署 Skill 清单，旧版 manifest 继续适用。未识别的外部 Skill 需求出现在 `unresolved_requirements`。

MCP 和 Runtime IPC 均可调用 `knowledge.describe`。可传 `skill_id` 查询某个 Skill，可传 `vehicle`（包含 `link_id`、`sysid`、`compid`）刷新并查询目标的最新观测。观测按飞行器和数据类型覆盖保存，包含传感器摘要、部分遥测、链路配置及控制约束。当前机体信息为 MAVLink 飞行器身份和类型，重量、尺寸等参数尚无数据源。

`links` 展示同一数据 ID 的供需关系。例如搜索结果可以由任务层交接给跟随步骤。实际执行仍由 Skill 运行服务处理，沿用原有新鲜度、护航与控制检查。数据库保存查询时的快照，不参与实时飞控循环。既有 Skill 调用使用 `skill.start`、`skill.stop`，只读体检使用 `flight_check.run`。

## 图谱快照

Runtime 使用一次 SQLite 事务更新当前目录、已部署 Skill、转换规则及指定飞行器的观测，并在同一事务内读取结果。写入失败会回滚该次刷新。`derivation` 的输入和输出均引用 `data_type`；`knowledge.describe` 的 `derivations` 返回规则明细。[图谱查询说明](../graph/README.md) 列出上游关系和状态语义。

### 增量刷新与旧观测

刷新按照类型 ID、Skill ID 和转换规则 ID 对照库内记录。只有变更的定义、契约和端口关系才更新。卸载 Skill 会移除其端口。飞行器完整快照会删除该机本次缺失的观测，`store` 仍可单独更新若干字段。观测的新鲜度、采样时间或值变化时，仍会更新对应记录。

数据类型的版本、单位或坐标系一旦改变，库会在同一事务内清除所有飞行器按旧定义保存的该项观测。重复 ID、重复端口或外键错误会使本次刷新回滚。并发刷新由 SQLite 写事务串行提交。
