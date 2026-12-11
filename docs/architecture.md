# QGC-Agent 产品定位与架构契约 v1

状态：设计契约。T2–T6 的代码路径已实现，自动测试与隔离 namespace 全栈测试结果见
[验证记录](validation.md)；真实 PX4 SITL 与假 GCS 已在隔离环境测试，真实 QGC 图形交互及真实飞行尚未执行。本文描述架构，
不代表真实飞行兼容性已验收。
日期：2026-11-23。适用范围：Linux、IPv4 UDP、Agent 与 QGC 位于同一网络命名空间；首个控制验收环境为 PX4 1.14.4 多旋翼 SITL，端口从实际环境读取，不按版本猜测。

## 1. 用户目标与交付边界

当前 Runtime 的任务、感知、Skill 和飞控职责以及并行调度见[飞行与拍摄任务调度](task-execution.md)。

制作 PX4 ↔ Agent ↔ QGC 双向中继与控制平台，保持 PX4/QGC 原有端口、连接配置和功能，包括可视化、降落、遥测、参数与任务传输。Agent 既读取状态，又可代替 QGC 发送复杂运动指令。历史“每次增加上升高度”仅为可选演示，不是产品目标。

主界面包含顶部设置入口、中心日志与链路状态、右侧实时遥测和底部 AI 对话；端口配置、API 配置、Skill 部署集中在居中的设置窗口，不显示仿真、Agent 匹配或几何独立功能页。算法以可部署 Skill、可调用 MCP 工具接入统一控制服务，扩展到雷达避障、视觉避障、目标追踪。首版提供算法接口和可运行运动示例；真实传感器算法需要后续实现和验证。自然语言入口支持组合有界速度、加速度、保持与降落，并自动匹配已部署 Skill（例如几何路径）；起飞、解锁可先继续使用 QGC。

代码模块分明，GUI、CLI、MCP、Skill、AI 不分别实现飞行控制。仿真进程管理模块保留，但主界面不再提供仿真页。共享历史只读；Claude/Codex 插件格式不互相复制。

## 2. 已核实的磁盘基线

- `relay.py` 仅在 `_down` 接收 QGC，再用 `_up` 发给 PX4；不读取 `_up` 回复，也不接收 PX4 遥测。
- `netctl.py` 按目标端口 redirect，INPUT 广泛丢弃非 upstream 来源；`privileged_apply.sh` 临时阻断遥测并清 conntrack。
- `__main__.py` 和 GUI 默认改写且偏置 10 m；QSettings 的旧值会延续。
- `mavlink_codec.py` 可复用拆帧/CRC/编码能力；签名帧、未知帧和解析失败保守透传。
- 现有 namespace 测试主要验证单向高度改写，没有双向身份、ACK、遥测或接管证据。项目无 `.git`。
- 本机有 `nft`、`ip`、`unshare`、pymavlink、PyQt5；未找到 `libnetfilter_queue` 或 Python `netfilterqueue`。T1 不安装依赖或修改网络规则。

## 3. 网络决定 ADR-001：原位双向队列

### 3.1 选择与接口兼容

正式透明后端采用 nftables **filter hook + NFQUEUE**。用户态决定 ACCEPT 原包或显式演示改写后的包，内核继续原路径交付。禁止 NAT redirect、dup 后 drop、全端口 INPUT drop、以清 conntrack/暂停遥测作为正常启动步骤。原因是保留端点和已建立连接，比使两个方向的 NAT/学习地址相互配合更直接。

这是 T1 对旧传输实现的替换决定；不改变产品端口约束。NFQUEUE 编号不是 UDP/TCP 端口。两端均不新增 socket 或连接配置，内部 IPC 使用 Unix socket/socketpair。旧 `relay_port=14560`、`upstream_port=14562` 参数和配置保留供迁移/测试，不用于正式透明链路；GUI 明示当前后端，不能把测试后端标成透明模式。

`Relay` 保留现有参数顺序、`start/stop/running/stats` 与 `_process` 的兼容门面，新增配置用关键字参数。默认 `modify=False`；`--no-nft` 保留为不修改系统规则的显式测试模式，必须显示“未接管原链路”，不能静默退化后报告已连接。测试传输可用内部 UDP 端口并真正接收回程，但不作为正式透明性证据。

新增依赖为发行版 `libnetfilter-queue1`（名称按发行版说明）；通过一个集中 ctypes 适配层调用公开 libnetfilter_queue API，包括 queue flags。不要求另一个 Python NFQUEUE 绑定，也不在运行时自动安装。缺少库、队列占用、权限或内核支持时，在接管之前报出具体诊断，保持直连。

### 3.2 配置、匹配与数据流

`LinkConfig` 必含 `link_id, px4_addresses[], px4_port, qgc_addresses[], qgc_port, queue_num, agent_sysid, agent_compid`。地址必须为有效 IPv4；端口 1..65535；两端元组、队列编号和 Agent 身份冲突在启动前拒绝。允许明确列出 loopback 别名、本机 LAN 地址，不把所有流向 PX4 端口的进程纳入中继。

自动检测只返回候选绑定地址/端口、进程证据和可信度，不能用“最大端口”直接决定控制目标。用户选定或已持久化的链路范围才能安装规则。通配绑定展开为明确的本机地址集合；远端地址需显式配置。非已配置地址、其他 UDP 端口、TCP/串口均不受影响。广播、多播、IPv6、路由网关模式不属于首版支持范围。

正式 hook 位置：

| 方向 | 唯一入队 hook | 匹配条件 | 交付 |
|---|---|---|---|
| QGC→PX4 | OUTPUT filter，priority 0 | qgc 地址+源端口 → px4 地址+目标端口 | ACCEPT 同一包，原始来源不变 |
| PX4→QGC | INPUT filter，priority 0 | px4 地址+源端口 → qgc 地址+目标端口 | 复制观测数据后 ACCEPT 同一包 |
| Agent→PX4 | 原始 IPv4 UDP 注入，经 OUTPUT | 与选定 QGC→PX4 相同 IP/UDP 元组，带 helper 专用 skb mark | OUTPUT 首条按专用 mark 豁免队列 |

同机上行只在 INPUT 入队；同机下行只在 OUTPUT 入队，不能在两个 hook 对同一方向再排一次。远端 PX4 上行仍在 QGC 所在主机 INPUT；源地址不是本机的注入禁止。所有包继续经过系统其他防火墙；本程序不覆盖其他表、不承诺绕过宿主防火墙。

默认转发整个原始数据报，包括未知消息、签名、坏 CRC、混合帧、尾部字节。解析失败不阻断转发；坏 CRC 不更新状态或触发控制。只有显式启用旧演示规则时，才对确认可改写的完整未签名帧改写，并重算 MAVLink、UDP、IPv4 校验和及长度。GSO/校验和卸载元数据须由适配层处理；不支持的包形态、分片或异常 IP 头保守原样 ACCEPT 并计数，不能误判坏 UDP 校验和就丢包。CRC 通过不等于签名已认证，状态中区分 `signed/unverified`。首版未实现签名密钥管理，因此检测到签名链路只做透明转发和标注状态，主动控制返回 capability_missing，不假定未签名注入会被飞控接受。

### 3.3 学习目标、注入与 ACK

从配置范围内 PX4→QGC 的有效 autopilot HEARTBEAT 建立候选 `VehicleKey=(link_id, sysid, autopilot_compid)`；同系统的其他组件归到同一车辆。记录实际双向 IP/UDP 元组，不以 MAVLink sysid 当地址。只见上行、未见有效 QGC 下行对应元组时，可显示遥测，主动控制返回 `peer_unresolved`。多个目标、同身份不同端点或地址变化时需重新匹配，不能偷偷切换正在执行的目标。

Agent 通过特权 helper 的 raw IPv4 UDP socket，在**已观测的 QGC 本地源地址/端口→PX4 地址/端口**发送，避免 PX4 学习成内部中继端口。使用 `IP_HDRINCL` 和 `SO_MARK`，构造合法长度、IP/UDP 校验和；不绑定/争抢 QGC UDP socket。不得开放“任意 IP 包注入”接口。只允许统一控制服务编码的白名单 MAVLink 消息，helper 复核链路、目标、身份、限值、租约和代次。

Agent 的 MAVLink 源身份独立，默认 sysid=254、compid=191，可配置；冲突禁止主动控制。发送序号独立递增，不复用 QGC 的 seq/sysid/compid。转发帧绝不改身份。Agent 存活信号和 setpoint 是不同概念，不能用 HEARTBEAT 代替 OFFBOARD setpoint。

PX4 的遥测、QGC 命令 ACK、任务/参数协议回复以及 Agent 命令 ACK 都经原始上行 INPUT 被观测后原样交给 QGC。Agent ACK 额外投递控制服务，匹配发送方、command、接收方扩展字段和发送时间窗。v1 ACK 无目标扩展时，每目标同一 command 只允许一个待处理请求，且 QGC 发出该 command 时先取消 Agent 请求，避免认领 QGC ACK。不丢弃“不属于 Agent”的回复。setpoint 无 ACK，不以“已发包”代表执行完成。

### 3.4 生命周期与故障恢复

普通用户 Runtime 负责 GUI、模型与 Skill；特权 supervisor/helper 只负责队列、受限注入、快速抢占和规则生命周期。通过 pkexec 启动项目固定 helper，不接收任意命令或任意 nft 脚本。helper 检查 Unix peer 身份和 schema；不得在 root 进程加载用户 Skill、模型 SDK 或 API 密钥。

启动顺序：校验配置/依赖 → 获取单 Runtime/链路锁 → 建立受保护 IPC → helper 创建 raw socket 并绑定队列 → 设置队列满时 FAIL_OPEN → 原子安装本程序专用 filter 表 → 回报 ready → 观测/匹配目标。规则使用 `queue ... bypass`；未绑定队列时继续原始链路。队列回调只做有界解析、抢占及非阻塞事件投递，不能等待 GUI、LLM、Skill 或磁盘日志。

`bypass` 解决无人监听，`NFQA_CFG_F_FAIL_OPEN` 解决队列满，均不解决“消费者活着但卡住”。supervisor 通过独立 IPC 监控 queue worker 的事件循环进度，默认连续 500 ms 无进度则撤销本程序规则、关闭/终止 worker 和注入租约；空闲循环也须报告进度。正常回调异常在 finally 给出原包 ACCEPT。发生观测丢失、队列溢出或 helper 失联时撤销 Agent 控制租约，UI 标为 degraded，不报告完整监控。异常关闭可能损失已入队包，不能承诺绝对零丢包。

启动任一步失败：撤销本次拥有的表、队列、IPC、进程和锁，返回失败；未改变的直连保持可用。停止：拒绝新动作 → 执行有界控制退出（见第 5 节）→ 原子撤销专用规则 → 释放队列/raw socket → 退出 helper。清理需幂等并清除旧 `qgcagent_seed` 表；没有主动规则时不删除其他实例资源。迁移旧 NAT 前检查旧表是否属本程序；如有旧 NAT conntrack，只对已确认链路定向清理并明确报告迁移事件，不能全局 flush。正常新后端启动不依赖 conntrack 清理。

**T2 放行门槛**：先在独立 namespace 用原端口完成双方先发/已有连接、源端点、ACK、签名及未知包、注入、无双包、防回环、不相关流量、启动失败与停止恢复测试，再实现依赖真实链路的上层功能。依赖未安装时 T2 应报 blocked，不能用旧单向后端替代通过。

## 4. 模块与公共接口

| 模块 | 责任及接口 |
|---|---|
| `runtime.py`（新增） | 唯一服务容器、锁、生命周期；组合下列服务，不在视图中创建第二中继 |
| `relay.py` + `transport/`（新增） | Relay 兼容门面；`start(config) / stop() / observe(callback) / send_agent(envelope)`；不调用模型 |
| `netctl.py` + 固定特权 helper | 验证配置、原子规则、队列 flags、原位 verdict、受限 raw 注入、租约 fence、恢复 |
| `mavlink_codec.py` | 无副作用的拆帧/CRC/编码；独立 Agent 编码器；不能把 decode 异常传播到转发 verdict |
| `telemetry.py`（新增） | `ingest(event), list_vehicles(), snapshot(vehicle)`，线程安全不可变快照 |
| `control/`（新增） | `submit(request), cancel(action_id), stop(vehicle), land(vehicle), status(action_id)`；唯一运动调度器与模式适配器 |
| `skills/`（新增） | manifest 校验、部署、能力注册、隔离生命周期，输出 MotionIntent，不访问 socket |
| `agent/`（新增） | API 适配、结构化计划校验、匹配和串行编排；不实现发送循环 |
| `mcp_server.py`（新增） | 标准 stdio MCP adapter，通过本地 IPC 调用现有 Runtime；stdout 只输出协议 |
| `config.py`、`views/`（新增） | 共用配置/迁移、0600 API Key 文件；主页、右侧遥测与居中设置窗口，通过 signals 订阅事件 |
| `sim.py` | 保留现有仿真启动/进程组停止，不与网络规则所有权耦合 |

跨模块数据均带 `schema_version=1`。`PacketEvent` 包含 `link_id, direction, source, destination, received_monotonic, raw, origin(qgc/px4/agent)`；原始 bytes 仅内部传输，日志不无界存储。单调时钟用于超时，UTC 用于展示，二者不混算。

遥测 `VehicleSnapshot` 包含 key、endpoint、固件/机型证据、armed、mode、landed、position_local_ned_m、velocity_ned_mps、attitude_rad、battery、gps、link 状态和能力。每字段保留值、来源和 `updated_monotonic`；缺失为 null，不能伪造 0。默认 heartbeat stale=3 s，控制必需位置/速度 stale=0.5 s（可配置并随验证环境记录）；控制定时器再次检查，不只提交时检查。mode、armed、landed 与位置估计分别要求有效，heartbeat 新鲜不代表位置新鲜。

`ControlRequest` 字段为 `request_id, source(ui/ai/skill/mcp), vehicle, kind, frame, vector, duration_s, policy`，以及路径/坐标扩展字段。kind 为 `velocity/acceleration/hold/land/trajectory/takeoff/rtl/goto`；`takeoff/rtl/goto` 复用 QGC 基础命令（NAV_TAKEOFF/NAV_RTL/DO_REPOSITION）并需要 ACK 确认；速度 m/s，加速度 m/s²，frame 仅 `LOCAL_NED/BODY_NED`，BODY 的 x 前、y 右、z 下。hold/land 不携带 vector。所有浮点必须有限，拒绝未知字段、无目标、错误单位和越界值。默认单段运动 0<duration≤30 s、速度范数≤3 m/s、加速度范数≤2 m/s²；整体计划≤60 s、≤20段。配置改变须同时更新 helper 的限制，不能由模型提高上限。

兼容扩展 `kind=trajectory` 增加 `path`（1..64 个相对于进入 OFFBOARD 时本地位置的水平 `[north,east,down]` 米坐标）、`speed_mps` 与 `tolerance_m`；仅接受 `LOCAL_NED`，每点水平范围 ±25 m、总长 0.5..100 m、垂直偏移 0，速度 0.2..2.0 m/s 且不超过配置上限，容差 0.2..1.0 m，总时限不超过 60 s。ControlService 在一个动作和租约内根据新鲜位置反馈连续输出速度设定值，限制相邻设定值的加速度；超时先走中性流与 HOLD，再报告 `failed/path_timeout`。该能力只表示有界路径跟踪，不具备障碍感知。

`ActionResult` 包含 action_id、状态、reason_code、时间、目标、最后有效遥测与 ACK/模式证据；状态为 `queued/prestream/entering/active/stopping/completed/cancelled/preempted/failed`。错误统一 `invalid_request/peer_unresolved/target_ambiguous/stale_telemetry/capability_missing/control_busy/qgc_preempted/mode_rejected/ack_timeout/helper_unavailable/stop_unconfirmed` 等，不把异常字符串当协议。运动 completed 表示有界调度结束且退出模式已确认，不保证精准轨迹到达；界面同时显示实际状态。降落命令被接受和已降落分别表示，只有新鲜 landed 状态才能报告已降落；监控超时返回失败并显示飞控实际模式，不自动重新起飞或重发旧计划。

GUI/headless 是 Runtime 两种宿主，互斥拥有同一链路。MCP CLI 只连接 Runtime 的 `$XDG_RUNTIME_DIR/qgc-agent/runtime.sock`（缺省用户私有运行目录），目录0700/socket0600，校验 peer uid，带长度上限和请求 ID；不可用则返回 `runtime_unavailable`，不能另起中继抢占。stdio MCP 本身不监听网络端口。

## 5. 控制状态机与 QGC 仲裁

默认 Agent 处于观测状态。用户明确提交动作后，只有目标已匹配、能力满足且遥测有效才能获取每车辆唯一 lease。同一 Agent 动作之间返回 busy，或通过显式 cancel 再提交替换；不暗中覆盖。首版一次只激活一个飞行器，发现多架可展示但不能广播执行。

状态流：`IDLE → PRESTREAM → ENTERING → ACTIVE → STOPPING → IDLE`。PRESTREAM 使用中性速度目标默认20 Hz持续1.2 s，然后请求 OFFBOARD，ACK 和新 HEARTBEAT 模式共同确认后才发送计划运动；mode 进入默认3 s超时。已在 OFFBOARD 却没有本 Agent lease 的目标返回 control_busy，避免抢占另一外部控制器。首版运动要求已解锁、已起飞和有效本地估计，不自动起飞或解锁。

使用 `SET_POSITION_TARGET_LOCAL_NED`，按 pymavlink 枚举组合 mask：velocity 忽略位置、加速度、yaw、yaw_rate（0x0DC7）；acceleration 忽略位置、速度、yaw、yaw_rate（0x0C3F），force bit 清零。默认不控制 yaw。未使用字段设为0并由 mask 忽略。`time_boot_ms` 为发送端会话单调运行毫秒、uint32回绕；不得拿 UTC epoch 毫秒直塞。PX4 模式编码集中到版本 profile，不散落数字常量。只对已验证的多旋翼 profile 开启速度/加速度；固定翼等仍透明转发和显示状态，不盲目套用同一控制能力。

helper 与控制层共享 `control_epoch` fence：每个注入消息携带 epoch、action_id、有效期，默认每200 ms续租、最长500 ms有效。发送前和 QGC 抢占同一串行 fence 检查。定时器暂停后不能补发过期运动；默认发送间隔超过250 ms终止本动作。延迟到达的模式请求、LLM响应、Skill输出均按 epoch 拒绝。

QGC 最高优先且始终原样转发。对当前目标的 `SET_MODE`、飞行类 `COMMAND_LONG/INT`、手动/RC覆盖、位置/速度/姿态目标、任务启动/切换立即触发抢占；未识别的有效 COMMAND 保守抢占，明确只读/链路配置命令白名单（如 REQUEST_MESSAGE、REQUEST_AUTOPILOT_CAPABILITIES、SET_MESSAGE_INTERVAL）不抢占。任务下载、参数读取和普通 heartbeat 不抢占。维护单一分类器，测试 LAND、RTL、模式切换、摇杆及未知 COMMAND。

抢占处理必须在原 QGC 包 ACCEPT 前，helper 先递增 epoch 并撤销 lease，然后透传；之后禁止发送 Agent 的 setpoint、模式恢复、自动重试或“零速度停止包”，避免抵消 QGC 降落/手动动作。已交内核的包不能撤回，验收检查 fence 之后没有新注入。恢复 Agent 需要新的明确动作，不随 QGC 心跳自动重获控制。PX4 自身退出 OFFBOARD、失去解锁状态或触发 failsafe同样使本动作终止。

正常完成/取消且仍拥有控制权：先切中性速度目标（零加速度不等于停车），请求已验证的 HOLD 模式，在最多2 s内保持中性流并等新遥测确认；确认后释放租约。若 QGC 抢占，立即中断此退出流程。退出失败返回 stop_unconfirmed并停止发送，暴露实际模式，由 PX4 配置的 OFFBOARD 失联行为处理，不宣称已悬停。链路丢失时不能依赖模式请求成功；撤销 lease，报告失败，不在重连后续跑旧动作。land 动作先取消运动流，再发送受限降落命令，不再自动返回 OFFBOARD。

## 6. Skill 与 Agent 匹配契约

部署目录每个 Skill 包包含 manifest 和本地 entrypoint；示例目录 `examples/skills/timed_motion/`。manifest 例：

```json
{
  "schema_version": 1,
  "id": "timed_motion",
  "name": "定时运动示例",
  "version": "0.1.0",
  "entrypoint": "plugin.py:Skill",
  "requires": ["telemetry.local_position", "control.velocity"],
  "provides": ["motion.timed_sequence"],
  "parameters": {"speed_mps": 1.0, "duration_s": 2.0},
  "example_only": true
}
```

Skill 生命周期 `deployed/disabled/enabled/running/error`；部署与启用不自动控制。校验 ID、版本、相对路径、文件大小和 schema；拒绝路径穿越与符号链接逃逸，先校验再原子部署，不运行 pip/shell安装脚本。用户部署的 Python 算法在普通用户子进程运行，绝不进入特权 helper；这只是故障隔离，不宣称安全沙箱。

接口 `on_start(context)`、`tick(snapshot, dt) -> MotionIntent|null`、`on_stop(reason)`；context 包含目标、参数、能力和 example_only 标记。SkillManager 仅在当前动作结束后以约 50 ms 间隔调用 tick，单次等待预算 50 ms；超时/崩溃撤销动作并标记错误，不能阻塞转发或控制循环。MotionIntent 是受限请求子集，由父进程转为 ControlRequest；action_id、epoch 和有效期由 ControlService 与 helper 管理，Skill 不接触 socket 或控制服务内部对象。真实视觉/雷达输入后续通过独立传感器适配器提供，新传感器不要求 PX4/QGC 新增 MAVLink 端口。

Agent profile 首版包含 `id, name, allowed_skill_ids, required_capabilities, preferred_vehicle_key`。匹配规则是所选目标有效且所需能力为可用能力的子集；能力来自遥测新鲜度、选定并验证的固件 profile、已部署 Skill 和实际传感器可用性，不能因注册了名字就声称具备传感器。无目标、多个候选、缺少能力时返回候选/缺口供界面选择，不让 LLM 猜 sysid。匹配成功不会自动启动算法。传感器断流使相关能力撤销并停止依赖动作。

## 7. AI 计划与 MCP 契约

模型 API 首版实现一个可配置的 OpenAI-compatible HTTP 适配器，配置 base_url、model、timeout、secret_ref；HTTP请求和重试不在 Qt/转发线程。界面填写 Base URL 与 Key 后调用 `GET {base_url}/models` 检测并填充模型下拉框，用户无需手填模型名。密钥从环境或用户私有0600秘密文件读取，普通配置只存引用；日志/状态导出不得含 Authorization 或密钥，UI 使用掩码。API 检测区分连接、认证、响应格式和空模型列表错误。

自然语言 → 模型结构化计划 → 严格校验 → 能力匹配 → ControlService 串行执行。模型不生成 Python、shell、nft、任意 MAVLink ID 或目标地址；不执行模型文本中的工具名称。使用固定 action schema并在服务端验证，不依赖模型是否支持 JSON mode。整份计划校验成功前不执行任何一段。

计划例（目标由用户当前选择绑定）：

```json
{
  "schema_version": 1,
  "vehicle": {"link_id": "primary", "sysid": 1, "compid": 1},
  "steps": [
    {"kind": "velocity", "frame": "LOCAL_NED", "vector": [1.0, 0.0, 0.0], "duration_s": 2.0},
    {"kind": "velocity", "frame": "LOCAL_NED", "vector": [0.0, 1.0, 0.0], "duration_s": 2.0},
    {"kind": "hold"}
  ]
}
```

步骤失败、取消、抢占或能力失效立即取消整个后续计划。模型响应到达时重新核对对话请求、当前目标与epoch；不能让用户已取消的回答启动控制。对话显示结构化动作、实际进度和错误；不把模型的完成文字当成飞行完成。API 超时不得自动重放已执行控制。

MCP 采用标准 stdio transport，需 initialize、tools/list、tools/call 和标准错误响应；保留工具名 `vehicle.list`、`vehicle.status`、`control.submit`、`control.status`、`control.cancel`、`control.stop`、`control.land`、`skill.list`、`skill.start`、`skill.stop`、`agent.match`，新增 `geometry.plan` 与 `geometry.start`。`geometry.plan` 只返回经校验的路径；`geometry.start` 仅可自动部署项目内置 geometry Skill，随后经 Runtime IPC 和 ControlService 控制，不接受任意文件路径。Skill 启动立即返回运行状态；通过 `skill.list` 找到 action_id，再由 `control.status` 查询终态。MCP adapter 是普通用户 IPC 客户端，协议 stdout 不能混入日志，stderr 用于诊断。

## 8. 配置、界面和日志迁移

共用 ConfigService，schema_version=2。首次从旧 QSettings 迁移时保留端口/仿真路径，强制 demo.modify=false、offset=0，并记录一次迁移消息；不能继承旧 rule/modify=true。之后只有显式打开“演示高度改写”才启用，普通AI/Skill控制禁止叠加高度改写。CLI保留 --no-modify，新增明确 --demo-altitude-offset才启用演示；单独 --offset不隐式开启。

界面布局：顶栏齿轮设置与链路启停、中心日志/链路状态、右侧实时遥测、底部 AI 对话；设置窗口左侧栏目为端口配置、API 配置、Skill 部署。Agent 匹配保留为内部/MCP 能力，不再占用界面栏目；几何路径与 `qgc_ops` 作为内置 Skill 在应用启动时部署并显示在 Skill 列表，由自然语言自动匹配；`qgc_ops` 提供起飞、降落、返航、飞到坐标，MCP 暴露 `geometry.plan`/`geometry.start` 并可通过通用 `skill.start` 调用。Skill 列表提供启用勾选框，启用状态持久化在 `skills/.state.json`，启用项排前，停用项拒绝启动和自动匹配。API Key 可直接在设置内输入，写入 0600 私有文件，不进入普通配置导出。GUI/CLI/MCP共享同一Runtime事件和错误码；Qt signals进入主线程更新，耗时操作后台执行。已存在的日志轮转继续保留；status.json增加schema、遥测摘要、控制状态、helper健康和双向计数，不输出秘密或无限原始包。

## 9. 分任务验收映射

| 用户需求/契约 | 实现任务 | 必要证据 |
|---|---|---|
| 记录产品目标、取消默认加高、配置迁移 | T2 | README更新、新旧配置均不改写、显式演示可用 |
| 原端口、双向透明、主动注入 | T2 | namespace 原元组/字节/ACK/双向先发/注入/无关流量/故障恢复 |
| 实时状态、速度/加速度、降落与接管 | T3 | 假时钟/假传输生命周期测试 + 指定PX4多旋翼SITL |
| 算法部署和能力匹配 | T4 | manifest有效/无效包、示例真实执行、超时退出、缺能力拒绝 |
| stdio MCP、AI API与自然语言组合运动 | T4 | 标准MCP客户端集成、模拟API完整编排、非法计划零发包 |
| 全部基础界面 | T5 | 主页/设置窗口、配置往返、可见真实遥测/错误/动作取消 |
| QGC 可视化、任务、参数、降落 | T6 | QGC+PX4 SITL实际回归记录；模拟测试不可替代 |
| 完整需求与接口一致 | T7 | 逐项核对实现入口、自动测试及SITL证据 |

T1 仅核实磁盘与协议资料、审查设计自洽性，不将后续运行测试标为已通过。T2以后失败即停，不能以旁路观测、单向透传、伪MCP或UI空壳满足验收。

## 10. 设计依据

- [nftables 官方手册：queue/verdict/bypass](https://netfilter.org/projects/nftables/manpage.html)。本文选择双向原位队列和具体hook布局属于项目架构决定，须在T2验证。
- [libnetfilter_queue 官方 API：queue flags](https://netfilter.org/projects/libnetfilter_queue/doxygen/html/group__Queue.html)：区分无人监听 bypass 和队列满 FAIL_OPEN；卡住消费者另设watchdog。
- [PX4 1.14 OFFBOARD 文档](https://docs.px4.io/v1.14/en/flight_modes/offboard)：setpoint持续发送、进入前预发送、失联退出和机型支持约束。20 Hz、1.2 s及状态机时间限额为本项目默认设计值。
- [MAVLink common 消息定义](https://mavlink.io/en/messages/common.html#SET_POSITION_TARGET_LOCAL_NED)：字段、单位、坐标系、mask与COMMAND_ACK。仅有协议定义不构成具体固件能力的证明。
