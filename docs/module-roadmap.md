# 需求与模块维护索引

需求来源为 [汇报.txt](../汇报.txt)。本页标出当前的代码归属和扩展入口。源码各层的组合关系见 [源码目录](../qgc_agent/README.md)。

| 需求 | 现有实现与维护入口 | 后续扩展 |
| --- | --- | --- |
| PX4 与 QGC 中转 | [transport](../qgc_agent/transport/README.md) 管理链路，[protocol](../qgc_agent/protocol/README.md) 解析 MAVLink | 独立维护 [机载感知桥](../qgc_agent/perception/bridges/README.md) |
| 统一数据 | [perception](../qgc_agent/perception/README.md) 提供遥测、坐标转换、摘要和健康；[sensors](../qgc_agent/perception/sensors/README.md) 将配置和运行状态分文件维护 | 陀螺仪、光流和测距适配 |
| Skill 输入、输出和生命周期 | [skills](../qgc_agent/skills/README.md) 管理包格式、运行及停止，[interfaces](../qgc_agent/interfaces/README.md) 提供 IPC 内部接口和 MCP 对外入口 | 按 Skill 补全参数、输出及结束条件 |
| 数据字典和知识图谱 | [knowledge](../qgc_agent/knowledge/README.md) 提供数据目录骨架；[matching.py](../qgc_agent/missions/matching.py) 负责候选匹配 | 数据字典持久化、转换关系和缺失数据推导 |
| 日志和机身自检 | [operations](../qgc_agent/operations/README.md) 负责运行诊断；[runtime.py](../qgc_agent/runtime.py) 汇总只读飞行体检 | 补机体、外设与性能自检报告 |
| 语义区分、简单指令、多步计划 | [agent](../qgc_agent/agent/README.md) 管理语义入口、对话、动作匹配和计划校验 | 细化假设、查询、执行和聊天的意图契约 |
| 任务开始、等待、拒绝和结束 | [missions](../qgc_agent/missions/README.md) 管理计划、结果和检查点，[admission](../qgc_agent/missions/admission/README.md) 管理开始判定 | 细化外设就绪、条件表达和结构化结果交接 |
| 飞行与拍摄并行 | [任务调度](task-execution.md) 说明飞行与拍摄的资源分配，[capture](../qgc_agent/perception/capture/README.md) 管理拍摄 | 扩展相机以外的独立任务资源 |
| 环境变化与策略重选 | [missions](../qgc_agent/missions/README.md) 负责计划与选择，[skills](../qgc_agent/skills/README.md) 提供护航 | 预留事件触发、重选解释和重新准入，策略切换待实现 |
| 探针、权限、异常和风险记录 | [control](../qgc_agent/control/README.md) 管理控制权限及限额，[assurance](../qgc_agent/assurance/README.md) 提供只读探针契约 | 探针调度、异常事件目录和持久化 |

## 模块之间的数据流

飞控遥测由传输层进入 TelemetryStore。机载电脑及仿真摘要由外部适配器送入现有的 `sensor.ingest`，再由 SensorRegistry 提供消费快照。Agent 提交结构化意图，任务层根据目标、可用数据及资源判断能否启动。Skill 通过运行服务读入数据，由统一控制服务处理飞控输出。拍摄与体检各自消费数据。

数据目录、探针和外部适配器契约是本次预留的开发边界。运行接线由 Runtime 负责。添加实际实现时应更新所属目录的 README，记录输入、输出、启动和结束条件及调用入口。

## 待实现功能的源码骨架

- [机载感知接入](../qgc_agent/perception/bridges/companion/README.md)
- [机体与外设目录](../qgc_agent/knowledge/inventory/README.md)
- [数据依赖与推导图](../qgc_agent/knowledge/derivation/README.md)
- [知识库版本存储](../qgc_agent/knowledge/storage/README.md)
- [Skill 数据契约](../qgc_agent/skills/contracts/README.md)
- [意图分类](../qgc_agent/agent/intent/README.md)
- [条件任务](../qgc_agent/missions/conditions/README.md)
- [环境事件与策略评估](../qgc_agent/missions/strategy/README.md)
- [探针调度](../qgc_agent/assurance/monitoring/README.md)
- [任务权限范围](../qgc_agent/assurance/permissions/README.md)
- [风险事件目录与存档](../qgc_agent/assurance/risk_log/README.md)
- [机身与外设自检](../qgc_agent/operations/self_check/README.md)

## 基础实现进度

- 传感器注册可接收机载 IMU、光流和地面测距摘要。原始设备桥接仍需适配器。
- Runtime IPC 的 `knowledge.catalog` 返回当前版本化传感器定义。
- `flight_check.run` 返回输入健康报告。飞控姿态过期或缺失时，可报告来自健康 VIO/LIO 四元数的偏航角。偏航报告用于查询。
- 任务准入使用条件求值器判断最低电量。任意条件配置、持久化和探针调度仍待实现。
- Agent 第七项环境策略切换保留接口。

## 知识库与 Skill 契约

[SQLite 知识库](../qgc_agent/knowledge/storage/README.md) 已接 Runtime 和 MCP。数据类型、已部署 Skill 契约、端口连线与按目标刷新的观测快照统一查询。现有 Skill 自身的读写与飞控请求仍由原运行时负责；全面改为按库读取和发布数据需要逐个迁移 Skill。
