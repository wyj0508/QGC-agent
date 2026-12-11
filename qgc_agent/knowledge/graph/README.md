# 知识图谱与依赖解释

[explain.py](explain.py) 读取知识库的一个快照，根据目标反向遍历上游。遍历按节点去重并保留关系方向，环形依赖可以显示为边。接口返回所访问的节点、边及深度截断标志。

## 如何查

Runtime 启动后，可在 GUI 的聊天框点 **查询**，也可在 MCP 中用 `chat.ask` 提交相同文字。问法与显示内容如下。

| 输入 | 看到的结果 |
| --- | --- |
| `visual_follow 缺哪些输入？` | 已部署 Skill 的必需、可选输入。指定飞行器后，列出过期、离线、尚无观测或不可用的必需项。 |
| `这个 Skill 需要哪些传感器？` | GUI 使用 Skill 列表的当前选项；MCP 用可选参数 `skill_id` 传递同一上下文。也可以直接写完整的 Skill 显示名称。 |
| `偏航角从哪里来？` | 外部定位偏航角的候选输入字段，以及实际采用的 VIO 或 LIO 转换。 |
| `sensor.depth 由谁提供？` | 支撑该能力的数据 ID，以及选定飞行器上该输入的健康状态。 |
| `图谱查询 数据 link.configuration` | 链路配置的来源和配置状态。 |

Runtime IPC 与 MCP 的方法名为 `knowledge.explain`，流程模块名为 `knowledge_explain`。必填 `kind` 和 `id`，可选 `vehicle` 与 `max_depth`。深度默认 4，范围 0 到 8。未知目标返回 `knowledge_not_found`。

| 查询目标 | 查询示例 | 能读到什么 |
| --- | --- | --- |
| 数据 | `{"kind":"data","id":"yaw_rad"}` | 由 VIO 或 LIO 提供姿态，再用四元数推导偏航的两条候选路径 |
| 能力 | `{"kind":"capability","id":"sensor.depth"}` | 支撑能力的数据源；提供 vehicle 后可同时看到健康和数据年龄 |
| 已部署 Skill | `{"kind":"skill","id":"visual_follow"}` | 所需输入、可选目标交接、上游生产者和必需输入的缺口 |

带 `vehicle` 的查询刷新指定目标的观测记录，结果中的 `vehicle` 标明该目标。省略时输出静态拓扑，`inputs_evaluated` 为假，输入的实时可用性尚未评估。`input_gaps` 只列必需输入及尚未登记的需求。Skill 的 `enabled` 或 `disabled` 来自部署记录。实际启动条件由任务准入模块检查。

数据节点的 `source_kind` 和 `source_ref` 来自类型定义。`observed` 表示查询时有对应证据，`configured` 表示已读取运行配置。样本可带 `age_s`、`sample_time` 和 `raw_ref`。转换节点的 `selected` 标明本次结果实际采用哪条规则；`missing_field` 表示输入健康但没有所需字段。聊天解释在 [queries.py](queries.py)，结构化遍历在 [explain.py](explain.py)。

## 如何扩展

传感器的能力来自 [数据目录绑定](../storage/bindings.py)。Skill 的输入输出与启用状态来自部署清单及其绑定。每条转换规则包含独立 ID、算法名、输入数据 ID、输入字段和输出数据 ID。现有的 [偏航规则](../derivation/service.py) 引用已规范化的 VIO/LIO 四元数。只有摘要健康且含姿态字段时该转换才有可用证据。带 vehicle 的知识库查询将实际推导值和来源保存到 yaw_rad。该字段专指外部定位姿态推导的偏航角。

数据库的 derivation 表用外键关联输入输出数据类型。新增规则时同时维护实际计算和单独的规则描述。图查询本身只读，不会启动提供者或切换定位源。
