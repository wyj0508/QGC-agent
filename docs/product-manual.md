# QGC Agent 功能结构与模块技术手册

版本 2.0　2026 年 11 月 25 日　面向 产品设计 模块研发 接口集成

QGC-Agent 是围绕 PX4 与 QGC 原链路构建的模块化无人机能力平台。产品由通信底座、统一控制、算法 Skill、能力知识图谱、Agent 选择编排和交互接口构成。各模块通过版本化数据契约组合，使算法、传感器、匹配规则或界面可以分别升级，而无需重写整套系统。

本文以桌面《qgc-agent实施方案.txt》为功能蓝图，对照当前代码标明已有与规划能力，重点说明每个模块做什么、采用什么技术、输入输出是什么、如何独立替换。配套《功能演进与分阶段检验计划》说明这些模块在哪个阶段增加或优化。

## 1 产品结构与模块总图

### 1.1 三层产品结构

认知层 L3 负责理解意图、查询能力、选择 Skill 和编排任务；确定性执行层 L2 负责主任务、护航、状态机和连续控制；链路与仲裁层 L1 负责原包转发、受限注入和租约撤销，PX4 执行实际飞控闭环。L3 可使用模型，L2/L1 不等待模型响应。

主数据流：用户或 MCP → Agent → 能力查询与计划 → 主任务及护航组合 → ControlService → 特权 helper → PX4。遥测和传感器健康沿反向路径提供执行依据；QGC 控制报文触发优先接管。认知层事件驱动，控制层先以 20 Hz 为目标；Linux Python 进程不宣称硬实时。

### 1.2 模块总表

| 编号 | 功能模块 | 技术或实现位置 | 当前状态 |
| --- | --- | --- | --- |
| M01 | 端口中转站与透明链路 | nftables NFQUEUE raw UDP relay transport | 已有 |
| M02 | MAVLink 解析与遥测 | pymavlink 自有 codec TelemetryStore | 已有 |
| M03 | Skill 打包与运行 | JSON manifest Python 类 spawn 子进程 Pipe | 已有基础 待扩角色 |
| M04 | MCP 与本机服务接口 | JSON RPC 2.0 stdio Unix socket JSON Lines | 已有基础 待规范化 |
| M05 | Agent 意图与能力匹配 | 本地规则 能力集合筛选 模型结构化计划 | 已有基础 待排序解释 |
| M06 | 知识库与能力知识图谱 | 拟用 YAML 内存有向类型图 | 未实现 |
| M07 | 单位坐标与姿态转换 | 拟用白名单纯函数 Adapter Pipeline | 未形成统一模块 |
| M08 | 传感器注册与健康 | 拟用 SensorRegistry 外部数据适配器 | 仅有飞控遥测基础 |
| M09 | 多步骤任务编排 | MissionPlan v2 前序依赖 串行执行 | 已有基础 待结果传递 |
| M10 | 自动护航与输出仲裁 | 拟用 AutoGuardPolicy 约束过滤 单租约 | 未实现 |
| M11 | 统一控制服务 | ControlRequest 状态机 ACK OFFBOARD | 已有 |
| M12 | 安全探针与特权校验 | lease epoch supervisor 白名单 | 已有底座 待探针体系 |
| M13 | 工作台与可观测性 | PyQt5 Qt signals 日志 status.json | 已有基础 |
| M14 | 配置包与交付治理 | JSON 配置 私有密钥文件 安装脚本 | 已有基础 |

已有表示存在代码，不等同于实际飞行验收。历史证据覆盖自动测试、namespace 和 PX4 1.14.4 SIH SITL 配合假 GCS；真实 QGC 图形交互与实飞尚未完成。以下拟新增路径、字段和接口均为目标设计，不可当作当前可调用接口。

## 2 端口中转站与遥测底座

### 2.1 M01 端口中转站

用户感知的是 QGC 与 PX4 之间的通信站，正式实现为原位透明过滤，不是把两端改接到新的代理端口。Linux nftables filter hook 将明确元组的双向 IPv4 UDP 包送入 NFQUEUE，用户态处理后 ACCEPT，由内核继续交付，保留源地址、源端口及原连接。

主要代码为 relay.py、transport/nfqueue_backend.py、link_helper.py、link_policy.py、nfqueue.py、inject.py、netctl.py。Relay 提供兼容门面，普通进程通过 helper 客户端调用特权操作，helper 负责队列、raw 注入、快速抢占与规则生命周期。14550/18570 只是端口示例；NFQUEUE 编号不是网络端口。

输入为 LinkConfig 和原始 UDP 包；输出为原路径交付的包、PacketEvent、链路统计和受限注入结果。与上层的稳定边界是链路启停、观察事件、获取租约和受限注入，不向 Skill 公开 raw_send。队列 bypass 与 FAIL_OPEN 用于部分故障旁路，不能承诺故障时零丢包。

可独立优化方向：队列读取效率、观察者异步、规则诊断、延迟统计和恢复。替换后端必须保持字节、元组、双向 ACK、QGC 优先和无关流量不受影响。`--no-nft` 的 loopback UDP 后端只用于测试，不能作为透明部署证据。

### 2.2 M02 解析与遥测

自有 mavlink_codec.py 负责拆帧、CRC 和保守透传，pymavlink 提供消息编解码。TelemetryStore 按 VehicleKey 缓存飞行器，键为 link_id、sysid、compid；每个字段保留来源和单调更新时间，缺失值为 None。未知消息、坏 CRC 或未认证签名消息不作为可信状态更新依据。

VehicleSnapshot 输出心跳、模式、解锁状态、位置、速度、姿态、全球坐标、电池、GPS 与落地状态。capabilities 根据新鲜度和已识别飞控条件生成能力标签；当前不是完整传感器发现，也不能单凭 GPS 卫星数证明定位可用于控制。

可独立优化方向：新增 MAVLink 消息、字段质量、时间同步和固件 profile。保持旧字段类型与时间语义，新增字段可选；禁止将未收到的数据填为正常值。M01 转发快路径不因解析或可视化阻塞。

## 3 Skill 打包与执行技术

### 3.1 M03 当前包格式

当前 Skill 是目录包，由 manifest.json 与 Python 入口组成，不是聊天系统的 SKILL.md。入口格式为 `plugin.py:Skill`，实现 on_start(context)、tick(snapshot, dt)、on_stop(reason)。manager 校验后部署，以 multiprocessing 的 spawn 子进程加载，父子经 Pipe 通信；父进程将 MotionIntent 转成 ControlRequest。

当前有效示例的核心字段如下，完整字段与默认值以 skills/manifest.py 为准。

```json
{
  "schema_version": 1,
  "id": "geometry",
  "name": "几何路径演示",
  "version": "0.1.0",
  "entrypoint": "plugin.py:Skill",
  "requires": ["telemetry.local_position", "control.velocity"],
  "provides": ["motion.geometry"],
  "parameters": {"instruction": "画边长 5m 的方"},
  "example_only": true
}
```

当前还有可选 description、preconditions 和 completion；preconditions 仅支持 armed/airborne，completion 仅支持 none/rtl/land，不是通用任务完成表达式。manifest 拒绝未知字段，不能直接加入 role 或 sensor_requirements 后期待旧版加载成功。版本字段当前做格式检查，并未实现完整语义版本依赖求解。

部署校验包括相对入口、防路径逃逸、拒绝符号链接、manifest 大小、文件数量和包体积；不执行 pip 或 shell 安装脚本。启用状态持久化，停用不应被自动匹配。子进程是故障隔离，未限制全部文件或网络访问，不是安全沙箱。

### 3.2 从顺序动作扩展为三种角色

当前 manager 在已有活动控制动作时拒绝启动新 Skill，运行中的 Skill 也等待动作空闲才产生下一条 intent。因此不能直接用当前 tick 机制做实时雷达护航，更不能把 flight_check 当现有普通 Skill 并发启动。

目标 manifest v2 增加 role、parameter_schema、sensor_requirements、input_contract、output_contract、safety_profile、execution_budget 和兼容 API 版本。角色采用 primary、guard、diagnostic 三类：主任务给期望运动，护航给约束或过滤结果，只读诊断给报告。诊断不申请控制租约，护航不直接发控制包。

v1 通过兼容适配器保留“串行动作生产者”语义；v2 新增连续执行接口，不能静默改变旧 tick 行为。参数 schema 区分必填、默认值、单位、范围；输入输出通过 JSON 兼容数据传递，不将 Python 内部对象或特权句柄交给插件。

独立升级约束：包 id 与公开能力稳定，契约主版本变化须有适配器；运行中版本不原位覆盖；新依赖在独立环境准备，不在飞行时安装。大模型权重、视频和点云不塞入 manifest，使用带哈希的资源引用和受控数据句柄。

## 4 MCP 格式与模块接口

### 4.1 M04 当前协议

MCP adapter 位于 mcp_server.py，以标准 stdio 承载逐行 JSON RPC 2.0。客户端完成 initialize 和 initialized 通知后调用 tools/list、tools/call；stdout 不混日志，诊断写 stderr。实际服务通过 RuntimeClient 连接现有 Runtime，不另建链路实例。

当前初始化代码列出 2024-11-05、2025-03-26、2024-10-07 协议版本，尚未声明支持 2025-06-18。当前工具声明以 inputSchema 为主，结果为 content 中的 JSON 文本；不要假定已支持 outputSchema、structuredContent 和完整 annotations。目标规范升级必须同时升级协商与客户端兼容检验。[S1]

当前调用示例，vehicle 对象必须来自已选定目标；示例仅说明协议格式。

```json
{"jsonrpc":"2.0","id":10,"method":"tools/call",
 "params":{"name":"geometry.plan",
 "arguments":{"instruction":"画边长 5m 的方"}}}
```

```json
{"jsonrpc":"2.0","id":11,"method":"tools/call",
 "params":{"name":"control.status",
 "arguments":{"action_id":"从提交结果取得的动作标识"}}}
```

当前工具组为 vehicle.list/status，control.submit/status/cancel/stop/land，skill.list/start/stop，agent.match，geometry.plan/start。control.submit 当前公开速度、加速度和保持，不等于内部所有动作均可经此工具提交。

Runtime IPC 是另一个协议：本机 Unix socket 上的 JSON Lines，请求使用 id、method、params，回复使用 id、ok、result 或 error；它没有 JSON RPC 的外层包装。现有目录与 socket 权限以及 SO_PEERCRED 校验限制本机访问，两种协议由 adapter 转换，不能混用。

### 4.2 目标工具族与结构化结果

控制类 Skill 统一提供 describe、plan、start、status、stop 五个操作，属于“发现、规划、启动、运行管理”四段流程；只读 Skill 提供 describe/run。工具定义由注册契约生成，不能为每个算法手写不一致的字段。保留 skill.start 等通用入口作为兼容层。

describe/plan/status 为只读；start/stop 为有副作用操作，标记适当 annotations。annotations 只是客户端提示，不能替代服务端权限、参数校验或租约。业务错误以稳定 error.code 及 isError 表达；协议错误使用 JSON RPC 错误机制。[S1]

目标 plan 返回 plan_id、目标、归一化参数、候选 Skill 与 Guard、知识版本、配置版本、有效期及缺口。start 输入 plan_id 与 request_id；服务端重新核验就绪状态后才创建租约，模型不能自选 epoch 或租约期限。request_id 用于去重；超时后查询已有动作，不重复执行。

目标结果样例是业务对象，由适配器包装为 MCP structuredContent，并为旧客户端保留等价 content 文本。

```json
{
  "schema_version": 2,
  "request_id": "req_001",
  "plan_id": "plan_001",
  "state": "validated",
  "vehicle": {"link_id":"primary","sysid":1,"compid":1},
  "selected": {"primary":"path_cruise",
               "guards":["lidar_avoid","geofence_guard"]},
  "warnings": [],
  "missing": [],
  "knowledge_version": "kb_001"
}
```

独立升级 MCP 时只改协议适配与工具描述，不改动作语义；切换 HTTP 等远程入口需要另立权限与网络边界方案，不在当前本机 stdio 范围内。

## 5 Agent 选择与匹配算法

### 5.1 M05 当前到底用了什么算法

AgentProfile 是带 required_capabilities、allowed_skill_ids 和 preferred_vehicle_key 的配置对象，不是另一个拥有独立发包权的飞控进程。agent.match.py 对每个 profile 和目标快照计算“所需能力是否为可用能力子集”，优先选择已指定的兼容目标；否则只在兼容目标唯一时选择，多候选保留待选，auto_start=false。

当前近似判据为 missing = required − capabilities；兼容则 missing 为空。能力集合还可合并传入的 skill_provides，但允许 Skill 列表仅形成 served_skills，不能把 profile 匹配成功当成依赖算法已经就绪。当前 gap 取首个候选缺口，也不是对全部候选的最小缺口解释。

另外两条机制需分开理解：自然语言由 orchestrator 的关键词和本地解析器先处理 qgc_ops、geometry，其他任务可交模型输出 Plan v1 或 MissionPlan v2；mission.provider_for 对能力供应者要求唯一。这些不是向量检索或知识图谱推理，当前也没有学习型排序模型。

### 5.2 目标四级选择流程

1. 意图归一化：本地高确定性规则处理停止等明确意图，模型只提取目标、动作、约束与歧义，不指定 raw MAVLink。
2. 硬条件裁剪：目标、enabled、固件、角色、实际传感器健康、转换链、状态前提及策略任一不满足即排除，返回逐候选缺口。
3. 候选排序：仅在可行集内按策略优先级、传感覆盖、质量、延迟、资源和切换代价排序；保留具体得分依据、版本与拒绝原因。近似并列或目标不唯一时请求选择，不盲选。
4. 组合装配：知识图谱提供依赖，AutoGuardPolicy 补齐必需护航，任务执行器生成确定性计划，再经过预览及执行门禁。

初版可采用可解释字典序，如策略等级 → 覆盖满足 → 健康质量 → 低延迟 → 已验证偏好；以后再替换为加权排序。向量检索可帮助理解同义词，不能覆盖硬门禁。匹配器输出 SelectionDecision，包含 primary、guards、adapters、missing、alternatives 与 reasons，不直接 submit 控制。

可独立优化匹配算法或更换模型服务，只要 SelectionDecision 和任务契约不变，Skill、链路和控制无需修改。

## 6 知识库与知识图谱

### 6.1 M06 两者分别保存什么

知识库保存声明式事实和策略：传感器类型、能力需求、Skill 角色、单位量纲、坐标定义、转换函数标识、适用固件和默认策略。建议使用 YAML 配置，启动时安全加载并进行 schema 校验；当前项目尚无此模块，PyYAML、NumPy 或 networkx 均为拟选依赖，不是现有 requirements 的既有能力。

知识图谱是这些事实在内存中的有向类型图，加上 M08 实时健康快照形成“此刻能做什么”的推导。首版可用 Python dict/set 邻接表，不必部署 Neo4j；networkx 为可替换实现。说明书、经验文档可另做全文检索或 RAG，但文档检索结果不能直接成为控制权限或实时健康事实。

### 6.2 节点 关系与推理

| 节点 | 核心属性 | 关系或用途 |
| --- | --- | --- |
| Task | 任务类型与安全 profile | REQUIRES_CAP 指向能力 |
| Capability | 质量 频率 精度 作用范围 | 由 Skill 或经验证 provider 提供 |
| Skill | 角色 契约 版本 | PROVIDES_CAP 与 CONSUMES |
| Sensor 或 Topic | 数据源 协议 所属目标 | USES_FRAME 与 USES_UNIT |
| Frame 或 Attitude | 轴向 原点 四元数约定 | 经 CONVERTS_TO 连接 |
| Unit | 单位与物理量纲 | 同量纲换算边 |

推理从任务所需能力出发，反向寻找 provider，逐层检查已启用 Skill、传感器、质量、转换和版本。单位或坐标转换首版只在类型匹配的白名单边中 BFS 找可用链；存在精度损失或风险权重时改用有代价路径搜索，不能只选边最少的危险链。

循环依赖、不认识的函数标识、量纲不符或缺少标定数据时拒绝构图或拒绝该候选。注册一个名字不产生真实能力；图谱只引用 M08 的运行健康，不凭静态配置把 OFFLINE 变成 OK。

### 6.3 建议接口与文件

拟新增 knowledge/ 下 units.yaml、frames.yaml、sensors.yaml、capabilities.yaml、policies.yaml、graph_engine.py，以及独立的 converters 注册表。核心接口为 resolve_requirements(task, snapshot)、find_adapters(source, target)、explain(decision)。输出包含 graph_version 和依赖版本。

知识变更先验证再原子发布；正在运行的计划固定知识版本，禁止控制中途热换坐标定义。缓存以目标、健康代次、知识及配置版本为键，传感器断流立即使相关就绪结果失效。更换存储或图算法时保持查询接口，Agent 与 Skill 不依赖某个图库的内部对象。

## 7 单位坐标转换与传感器注册

### 7.1 M07 转换管线

知识图谱负责选转换链，经过测试的确定性函数负责运算；不能让 LLM 计算四元数或现场生成转换代码。字段名带单位，如 distance_m、speed_mps、accel_mps2、yaw_deg 或 yaw_rad，避免同名字段含义随 Skill 改变。

LOCAL_NED 为北东地，ROS 常用 ENU 为东北天；对同一已知原点的位置向量，ENU 到 NED 为 (E,N,U) → (N,E,−U)。FLU 与 FRD 的机体轴转换、世界参考系变换和四元数分量重排是不同操作；单把 xyzw 改成 wxyz 不能完成 ENU/NED 姿态转换。

当前控制只开放 LOCAL_NED/BODY_NED，helper 还限制坐标枚举和掩码。方案中的 BODY_FRD、GLOBAL_WGS84 和偏航控制属于语义扩展，必须经适配器映射到已验证 MAVLink 消息与固件支持范围，不能直接替换字符串。SET_POSITION_TARGET_LOCAL_NED 的 yaw/yaw_rate 使用弧度与弧度每秒；若外部接口用度，必须显式转换。[S2]

经纬度到局部位置还需要地理原点、投影或地理转换模型；姿态需要时间一致、主动被动旋转约定、世界系和机体系定义；转换边需携带 frame_id、origin_id、calibration_id、时效与误差模型。缺这些上下文时不能声称自动对齐。

纯函数验收覆盖轴向基向量、尺度、旋转顺序、四元数归一化、q 与 −q 等价、无效数值及往返误差。配置仅引用注册函数 id，不允许 YAML 提供任意 import 路径或 eval。

### 7.2 M08 SensorRegistry

统一接入飞控已有遥测和外部相机、雷达、VIO/LIO 摘要。首版先做本机适配器，再选 ROS 2 或其他桥接作为可选依赖；视频、点云和推理运行在感知进程，控制循环只接收必要摘要或受控数据引用。

建议 SensorSnapshot 字段包括 vehicle_key、sensor_id、type、sequence、sample_time、receive_monotonic、clock_domain、frame_id、unit、rate_hz、age_ms、quality、coverage 和 calibration_id。远端时间需时钟映射；仅收到新心跳不代表图像是新的，乱序与重复帧不能刷新采样年龄。

健康状态为 OK、DEGRADED、STALE、OFFLINE，阈值由 Skill 的最低需求和系统策略共同限定。输出只读不可变快照，向 M06/M10/M12 发布健康变化事件；诊断报告未知项保持 unknown，不把“未测风速”描述成“风不大”。

图谱选 GPS/VIO/LIO 输入源不等于切换 PX4 EKF。真正让飞控接受外部定位需要独立适配与 profile 验证；首版只选算法消费源。跨源切换需检查参考原点、时间、协方差、连续性与滞回，失效先进入适当停止策略，再显式重规划，不自动延续旧动作。

## 8 任务编排与自动护航组合

### 8.1 M09 任务和步骤

已有 MissionPlan schema_version=2 以 skill_id、parameters、depends_on 表达步骤，依赖必须指向前序步骤，实际执行串行。当前 normalize_lifecycle 可根据声明补入 qgc_ops 解锁、起飞及收尾；这说明已存在自动补步骤代码，不表示自动补出的任务已完成定高或现场安全验收。

目标新增 ResultRef 传递结构化结果，例如 search_target 输出 target_id、坐标、置信度、时间和参考系，visual_follow 按声明消费这些字段；不能解析上一段自然语言回复来接力。任务执行器支持前置条件、执行超时、成功判据、失败策略、显式取消和检查点。

暂停记录任务进度，不保留永久控制权；QGC 抢占后旧 epoch 彻底失效。继续任务必须形成新计划并重验位置、目标和传感器。长任务可超过单段时限，但应由有界子动作、总任务上限与短租约续期构成，不把 expires_at 改成几分钟长租约。

### 8.2 M10 单租约与组合执行

目标组合是一个 primary、零至多个 guard，加独立只读 diagnostic。整个主动组合只有一个有效输出通道与控制租约，guard 不是第二个飞行控制者。diagnostic 不占租约，也不能因查询状态取消当前运动。

建议控制流水线：主任务产生 MotionProposal → 护航计算约束与建议 → 仲裁器求共同可行输出 → 最终状态和限幅检查 → M11 编码并经 M12/helper 注入。传感器故障事件独立于主任务 tick 检查，不能复用当前“等动作完成再 tick”的调度。

避障优先检查感知覆盖与动态刹车距离，围栏限制可行空间；不能只把两个速度向量相加，也不能让后一个裁剪破坏前一个安全约束。固定顺序过滤后需要复验全部约束；无共同可行解时禁止继续巡航，进入明确的受阻或故障退出状态。

AutoGuardPolicy 在 plan/start 时按 safety_profile 自动装配已就绪且已启用的 guard。SAFE_TRANSIT 在障碍场景要求避障；EXPERIMENT_OPEN_AREA 只允许在明确配置的空旷仿真场景，经显式授权使用无避障运动；TERMINAL_PRECISION 使用专门降落约束。精准降落不应简单关闭所有水平保护，需确认着陆区、感知盲区与最低高度策略。

M10 独立优化点包括 Guard 选择、约束融合、覆盖角和可行速度搜索。稳定输出为 NormalizedSetpoint 或明确 NoFeasibleCommand 状态；对上层保留算法理由，对下层保留单个 action_id/epoch，不允许多个 Skill 各自续租。

## 9 统一控制与安全探针

### 9.1 M11 控制服务

已有 ControlService 串行处理有界速度、加速度、保持、降落、几何路径与基础操作，统一验证目标、能力、遥测、坐标和参数。OFFBOARD 通过预发送、模式请求和状态确认进入，结束时尝试中性速度流与 HOLD。当前速度/加速度掩码有明确白名单，新增偏航或位置前馈必须同步修改类型契约、编码、helper 与固件检验。

当前 completed 的语义不统一：goto/rtl 以命令 ACK 接受结束，takeoff 以 ACK 加离地结束，均不保证实际到点或定高。产品应分别展示 accepted、executing、goal_reached、landed_confirmed；命令状态、步骤状态和任务状态不可混为一谈。

现有默认速度上限 3 m/s、加速度上限 2 m/s²、单段 30 s、计划 60 s，控制频率 20 Hz。实施方案举出的 5 m/s 或 300 s 只是设想，不能绕过当前上限。新长任务与轨迹控制应通过版本化 profile 和分段策略扩展。

### 9.2 M12 探针及处置边界

已有 helper 对 action_id、epoch、expires_at、身份、目标、命令和掩码进行校验，QGC 相关控制包在 ACCEPT 前撤销旧租约。supervisor 负责 worker 与规则生命周期。新增探针分为事前门禁、事中健康、特权链路和人工接管四类，输出结构化 ProbeResult，由确定性策略处置。

事前检查目标、解锁及落地状态、传感健康、转换链、围栏和能源等；事中检查数据年龄、控制间隔、轨迹发散、剩余能源与约束可行性。探针只给出 pass/warn/fail、证据和建议等级，不自行发包；处置状态机统一执行，避免多个探针互相切模式。

QGC 抢占后不得再发送 Agent 的中性流、HOLD 或 RTL。仅当仍有租约、模式与位置条件允许时，尝试中性流或 HOLD；若定位失效、链路中断或停止未确认，应报告实际状态并交由飞控已配置失联机制与人工处置。低电不意味着在任意环境强制 RTL，需核验返航配置、航路与当前飞控策略。

helper 可做协议与数值硬限制，但没有可信定位就不能仅凭速度包证明最低高度或围栏成立。空间探针需明确可信状态、时效和参考原点；参考高度、相对高度和绝对海拔不能用同一个数值上下限。策略以版本化限额编译到 schema、控制服务和 helper 的适用检查点，保留各层能验证的差异。

方案里的“50 ms 稳住飞机”“包级零延迟”和“异常不断链”应改成可测的事件响应预算、模式确认时间、实际减速距离与故障丢包窗口，不能作为现有保证。

## 10 十二个产品 Skill 与算法路线

### 10.1 基础和运动组

| Skill | 角色与当前状态 | 技术路线 | 独立替换边界 |
| --- | --- | --- | --- |
| qgc_ops | primary 已有 | MAV_CMD 基础操作 ACK 遥测确认 | 保持动作参数和结果语义 |
| geometry | primary 已有演示 | 受限中文解析 相对路径 位置反馈跟踪 | 保持路径契约 更换跟踪器 |
| flight_check | diagnostic 待增 | Telemetry 与 SensorRegistry 规则体检 | 输出报告 不申请租约 |
| geofence_guard | guard 待增 | 多边形与高度包络 距边界减速 | 输出约束 不单独发包 |
| orbit_poi | primary 待增 | 圆轨迹 前馈 限加速度 兴趣点朝向 | 位置速度偏航契约 |
| path_cruise | primary 待增 | Pure Pursuit 路径跟随 速度规划 | 路径和局部目标接口 |
| area_survey | primary 待增 | 弓字覆盖 航带生成 检查点 | 区域与覆盖进度接口 |

path_cruise 是路径跟随，不等于全局寻路；绕 U 型障碍或穿越树林需要具备脱困和重规划能力的局部/全局规划器，不能以增加航点或 APF 名称宣称能处理所有环境。geometry 历史 5 m 方形跨度约 6.32 × 6.82 m，后续必须补连续误差和超调指标。

### 10.2 感知与终端组

| Skill | 角色与依赖 | 技术路线 | 独立替换边界 |
| --- | --- | --- | --- |
| lidar_avoid | guard 或独立 primary 雷达 | 扇区距离 VFH+ APF 基线 局部可行速度 | 统一障碍摘要和约束契约 |
| depth_avoid | guard 深度相机 | 深度分区 局部栅格 FOV约束 | 与雷达同能力不同覆盖 |
| search_target | primary RGB 相机 | 网格或螺旋搜索 目标检测 | TargetObservation 结果接口 |
| visual_follow | primary 前视RGB与定位 | ArUco或轻量检测 IBVS PID 丢失状态机 | 消费目标观测 输出期望运动 |
| aruco_land | 独占 primary 下视与标定 | ArUco位姿 水平对中 受控下降 落地确认 | LandingTarget 与降落阶段接口 |

这些均为候选算法，不是当前依赖或已验证性能。YOLO 等检测器可替换，先以颜色/ArUco等可控目标建立闭环。单目图像中心偏差不直接等于米级跟随距离，定距需要标定尺寸、测距或几何估计及质量检查。普通二维码不等同于 ArUco 字典标记，无法识别时需说明缺少目标类型。

雷达与深度同为避障供应者，但覆盖、延迟、量程和可靠性不同，不能按名称互换。以 OBSTACLE_DISTANCE 接入 PX4 原生防撞只作为另一个受限 profile 验证，PX4 1.14 文档描述的是多旋翼 Position 模式，不能假设其自动保护 Agent 的 OFFBOARD 控制。[S3]

aruco_land 的 0.05 m、视觉跟踪的 0.5 m 等是场景化目标，需经标定、地面真值与重复试验验证，不是传感器通用精度。落地上锁必须先有新鲜落地判据，禁止自动空中上锁。另有 timed_motion 开发示例，不纳入这 12 个产品 Skill 计数。

## 11 独立优化与组合契约

### 11.1 必须冻结的公共契约

| 契约 | 生产模块 → 消费模块 | 必备内容 |
| --- | --- | --- |
| VehicleSnapshot | M02 → M05 M08 M11 | 目标身份 字段来源 单调时间与新鲜度 |
| SensorSnapshot | M08 → M06 M10 M12 | 数据年龄 参考系 质量 覆盖 标定版本 |
| SkillDescriptor | M03 → M04 M05 M06 | 角色 能力 参数与依赖 契约版本 |
| SelectionDecision | M05 → M09 | 可行候选 主任务 护航 转换及原因 |
| CompiledPlan | M09 → M10 M11 | 目标 步骤 结果引用 策略与知识版本 |
| MotionProposal | primary → M10 | 规范化期望值 坐标 时间与有效性 |
| GuardConstraint | guard → M10 | 可行域 覆盖 原因 时效与约束版本 |
| ActionStatus | M11 → M04 M09 M13 | 命令与实际目标状态 退出确认 错误码 |
| ProbeResult | M12 → 处置状态机 M13 | 严重度 证据 建议与时间 |

除现有遥测与部分控制对象外，这些统一契约尚需建立。建议在 contracts/ 中维护 schema 和示例；使用 dataclass 或等效类型在内部表达，用 JSON 兼容结构跨进程。不是要求每个模块都拆成微服务，而是禁止跨模块读取私有变量或复制造控制逻辑。

### 11.2 替换实例与回归边界

替换雷达 VFH+ 为其他局部规划器，只要 GuardConstraint、覆盖和时效保持一致，path_cruise 与 MCP 无需变化；替换匹配排序算法，只改变 SelectionDecision 的形成；将 YAML 改为其他存储，只改变 M06 读取实现；优化 NFQUEUE，只回归链路契约并验证上层动作不变。

参数含义、坐标原点、角色或成功判据改变均是契约变更，不能只保留字段名就宣称兼容。次版本只加可选字段，主版本变化通过适配器或明确不兼容发布；计划绑定依赖版本、配置哈希与目标代次。算法升级先离线数据对照，再在仿真组合回归，不在运行中热换模块。

每个模块独立验收四类证据：输入输出契约、正常与错误样例、延迟和资源预算、组合回归。每个主任务新增时至少与一个 guard 和 flight_check 组合测试；每个 guard 升级时检查无障碍零干预、约束冲突和 QGC 抢占后零新注入。

### 11.3 建议目录与配置治理

保留现有 transport、control、skills、agent、views；拟新增 contracts、knowledge、adapters、sensors、composition、safety 模块。先在 Runtime 中用明确接口组合，不必一次移动所有文件。每次重构先保留旧门面，再迁移调用方，最后删除重复逻辑。

M14 统一配置和密钥引用，知识、策略、Skill 包及外部数据资源各自版本化。配置只影响明确接口，UI 不直接修改 helper 内部策略；目标要求用户 Key 不进入 Skill 子进程或特权 helper，需特别处理子进程继承环境变量的路径。平台自带 guard 与普通第三方插件使用不同可信级别，不能任意插件宣称 role=guard 就成为安全兜底。

## 12 工作台与资料索引

### 12.1 M13 工作台结构

已有界面为顶部设置与链路启停、中央日志、右侧遥测、底部 AI 对话；设置集中端口、API、Skill 部署。目标补充能力就绪图、选中组合、护航介入原因、计划预览、动作时间线和探针状态，保留主界面简洁，复杂配置进入模块详情。

UI 从 Runtime 事件和只读状态模型更新，经 Qt signals 切回主线程；不在按钮回调中另写 MAVLink 控制。诊断导出包含版本、目标、状态和动作关联，脱敏密钥。显示“命令已接受”和“已实际到达”的不同状态，不把模型回复当飞行结果。

### 12.2 方案取舍记录

实施方案中的 12 Skill、五操作工具族、声明式依赖、知识图谱、转换链、自动护航和四类探针纳入目标结构。无避障时“告警后直飞”与“拒绝盲飞”统一为 profile：障碍任务缺保护必须拒绝，只有明确空旷仿真例外可显式授权。两层楼的高度不自动换算，先询问米数或确认系统建议。

实施方案中的实时定位自动切换需独立验证 PX4 外部定位接口；50 ms 处置为预算而非飞机已稳住的保证；毫米厘米级容差为试验目标；CAP 与特权 helper 不等同于硬件接管；空间硬限制也不能只靠无状态 schema 保证。

### 12.3 代码与外部参考

需求来源为 `/home/wyj/桌面/qgc-agent实施方案.txt`，主要对照其 Skill 清单、四套联合任务、SensorRegistry、CapabilityGraph、AutoGuardPolicy、单位姿态图谱和安全探针章节。原始文件只读保留。

代码依据：qgc_agent/agent/match.py、mission.py、orchestrator.py；skills/manifest.py、manager.py、runtime.py；runtime.py、mcp_server.py；telemetry.py、control/types.py、control/service.py、link_policy.py；README、docs/architecture.md 与 validation.md，以及历史几何轨迹 metrics.json。本次为文档设计，不代表新增功能已实现或重跑飞行检验。

[S1] MCP Tools 2025-06-18 https://modelcontextprotocol.io/specification/2025-06-18/server/tools 。用于目标工具 schema、annotations 与结构化输出规范，不表示当前 adapter 已支持该版本。

[S2] MAVLink Common Messages https://mavlink.io/en/messages/common.html#SET_POSITION_TARGET_LOCAL_NED 。用于消息坐标及偏航单位核对。

[S3] PX4 1.14 Collision Prevention https://docs.px4.io/v1.14/en/computer_vision/collision_prevention 。用于明确原生防撞的模式适用范围。资料核对日期为 2026 年 11 月 25 日。
