# 验证记录

日期：2026-11-23（本地 Linux 6.8.0-149，Python 3.10，pymavlink 2.4.50，PyQt5 5.15.6）

本文只记录**实际执行过**的检查。未执行项在末尾明确列出，不能用本节结果推断
真实 PX4/QGC 飞行兼容性。

## 1. 单元与回环测试

```bash
python3 -B tests/test_codec.py        # 帧解析/重打包、CRC、签名透传
python3 -B tests/test_config.py       # 配置校验、旧 QSettings 迁移、密钥不落盘
python3 -B tests/test_telemetry.py    # 多飞行器缓存、新鲜度、签名帧不更新状态
python3 -B tests/test_control.py      # 预发送、模式确认、掩码、取消、失联、抢占、降落
python3 -B tests/test_udp_backend.py  # --no-nft 测试后端的租约+控制全流程
python3 -B tests/test_skills.py       # manifest 校验、路径逃逸、启停与控制调用
python3 -B tests/test_agent.py        # 结构化计划校验、几何语义本地路由、API 故障零发送、能力拒绝
python3 -B tests/test_mcp.py          # 工具映射、错误码、Runtime 不可用
python3 -B tests/test_api.py          # GET /models、认证/连接错误、Key 不回显
python3 -B tests/test_ui.py           # 离屏界面冒烟、模型下拉、配置重启恢复
python3 -B tests/loopback_test.py     # 旧 Relay 兼容入口双向回环
```

结果：全部退出码 0。`test_udp_backend.py` 额外证明测试后端下
ControlService 的租约注入、OFFBOARD(6,0)/HOLD(4,3)、速度掩码、目标身份、
完成后的零注入均成立。

## 2. 隔离网络命名空间（真实 nftables + NFQUEUE + raw 注入）

全部在 `unshare -Urn --map-root-user` 内运行，使用 loopback 与
`.vendor/lib/libnetfilter_queue.so.1`，不触碰宿主规则：

```bash
unshare -Urn --map-root-user bash -c 'ip link set lo up; python3 -B tests/ns_e2e.py'
unshare -Urn --map-root-user bash -c 'ip link set lo up; python3 -B tests/ns_integration.py'
unshare -Urn --map-root-user bash -c 'ip link set lo up; python3 -B tests/ns_ui_link.py'
unshare -Urn --map-root-user bash -c 'ip link set lo up; python3 -B tests/ns_install.py'
```

实际通过项：

- **ns_e2e**：PX4/QGC 原地址原端口双向通信；双方任一先发起的既有 UDP 流均被接管；
  遥测发现；未知数据、坏 CRC、真实签名帧、混合尾部数据逐字节透传且无重复；
  同目标端口的无关流量不被截获；受限独立身份注入、ACK 返回、无回环；
  QGC LAND 在 ACCEPT 前撤销租约，旧注入被拒绝（用户观察者阻塞时仍成立）；
  队列占用/非法规则启动失败无残留；重复实例保护；worker 卡死与 supervisor
  SIGKILL 后规则撤销/旁路恢复；正常 CLI 启停与日志落盘。
- **ns_integration**：真实 HTTP 模型 → 严格计划 → 速度/加速度 → ControlService
  → 租约 → 真实 helper 注入 → 假飞控 ACK → HOLD 完成；非法计划零发送；
  子进程 Skill 部署、启动、真实控制、停止取消；**官方 MCP Python SDK**
  （2.3.0，仅用于验证，临时目录）stdio initialize/list/call 经真实 IPC 与 helper
  查询状态并提交动作，状态最终 `completed`。
- **ns_ui_link**：离屏 GUI 启动链路、显示遥测、持久化诊断、停止后直连恢复。
- **ns_install**：临时前缀安装、桌面名称、vendored 库、安装后 doctor、卸载。

## 3. 诊断

```bash
unshare -Urn --map-root-user bash -c 'ip link set lo up; python3 -B tests/ns_conntrack_check.py'
```

确认旧 NAT redirect 对规则安装前已存在的流无效，这是改用 filter/NFQUEUE 的实测依据
（旧流仍直连 PX4，未被改写）。

## 4. 2026-11-24 真实 PX4 SITL 与几何 Skill/MCP

在 `unshare -Urn --map-root-user` 私有网络命名空间内运行 PX4 1.14.4 SIH SITL，
使用假 GCS 占用原 14550 端口，PX4 使用原 18570 端口，正式 nftables/NFQUEUE
后端保持双向链路。PX4 在私有运行目录启动，二进制哈希、命令、退出码和
轨迹数据保存在 [几何验证证据](../artifacts/geometry-20261124/evidence.json)。

新增 `trajectory` 路径动作、`examples/skills/geometry/` 和 MCP
`geometry.plan`/`geometry.start` 后，`test_control.py`、`test_skills.py`、
`test_mcp.py` 均退出 0。`test_agent.py` 另验证 AI 对话框中的“画 r=10m 的圆”
由本地受限解析器直接生成 trajectory 计划、不调用模型、越界尺寸零发送；
`test_ui.py` 验证主页布局、居中设置窗口三栏切换、API Key 私有保存、模型列表下拉、右侧遥测、Skill 启用勾选与排序、几何/QGC 操作 Skill 列表与自然语言自动匹配；`test_skills.py`/`test_control.py` 覆盖 QGC 基础操作 Skill、启停用持久化及起飞/返航/飞到坐标的 MAVLink 命令与 ACK；`test_api.py` 用本地 HTTP 服务验证模型检测与错误分类。`ns_integration.py` 退出 0；临时目录中的官方
MCP Python SDK 2.3.0 通过 stdio initialize/list/call，调用几何规划与启动，
经真实 Runtime IPC 和 helper 提交控制。该场景的飞行器是假端点。

真实 SITL 分两次隔离运行：首次圆形动作已完成，轨迹保存后，第二次
`geometry.start` 因 Skill 尚在运行而返回 `already_running`，该测试进程退出 1。
随后测试脚本增加明确 `skill.stop`，只重跑未完成的方形场景，进程退出 0。
两次运行的实际位置遥测由 `check_geometry_evidence.py` 检查并退出 0：

| 路径 | 样本数 | 水平跨度（m） | 闭合误差（m） | 最远航点偏差（m） | 动作 |
|---|---:|---:|---:|---:|---|
| r=10m 圆 | 497 | 21.09 × 20.92 | 0.20 | 0.62 | completed；HOLD 已确认 |
| 边长 5m 方 | 243 | 6.32 × 6.82 | 0.55 | 0.68 | completed；HOLD 已确认 |

原 SITL 场景中的 QGC 抢占、降落、参数和任务往返在方形运行后均通过。
这些数据证明此 SITL 环境中的演示轨迹完成，不推断真实飞行安全性；方形跨度
超过标称 5m，仍存在控制超调。真实 QGC 图形交互尚未执行。

## 5. 已实现但需目标环境确认的内容

### A01 现场元组采证入口

先以接管前抓包确认两端实际 IPv4/UDP 元组，再分别在接管前、接管中、停止后
运行以下命令；每次需保持 QGC 与 SITL 正在进行对应阶段的操作。命令只抓取指定
双向元组，不启动 QGC/SITL、不清除 QGC 设置，也不改写任一端口：

```bash
python3 -B tests/sitl_qgc.py --a01-capture --stage before \
  --qgc-ip <现场QGC地址> --qgc-port <现场QGC端口> \
  --px4-ip <现场PX4地址> --px4-port <现场PX4端口> \
  --evidence-dir artifacts/a01-<日期> --duration 60 \
  --agent-log <Agent日志路径> --qgc-evidence <QGC阶段记录路径>
```

将 `--stage` 依次设为 `before`、`during`、`after`；可选地附上当阶段 Agent 日志
和操作员保存的 QGC 截图/记录。各阶段 pcap 与元组、过滤器、时间、辅助文件路径
追加写入 `a01-evidence.json`。`during` 覆盖 Agent 启动和 QGC 操作，`after` 在
Agent 停止后采集直连恢复证据。不要用固定默认端口替代现场基线。

以下项代码路径与自动测试存在，但本机没有目标软件，不能宣称通过真实兼容性验收：

- **真实 QGC 图形交互**：可视化、参数页、任务上传/下载、图形界面的手动接管与降落
  尚未执行；上述真实 PX4 SITL 测试使用假 GCS，不能替代这些验收。
- **真实飞行器**：模式切换/失控保护/不同 PX4 版本对速度与加速度 setpoint 的支持差异。
  首次上机应在仿真、解锁前测试，并保持 QGC 手动接管可用。
- **雷达避障/视觉避障/目标追踪**：仅提供 Skill 接口、示例定时运动与匹配框架；
  没有传感器输入与真实算法，示例明确标记 `example_only`。
- **签名链路的主动控制**：按设计禁用（只观察/透传），未做签名密钥管理。
- **超载行为**：NFQUEUE 满时 FAIL_OPEN，可能丢包；未做吞吐/延迟压力测试。

## 6. 已知边界

- Linux IPv4 UDP；Agent 与 QGC 需在同一网络命名空间。
- 正式后端需要 root/pkexec 授权 helper；无授权时启动失败，不退化。
- 单一活动动作；QGC 控制报文优先，抢占后不自动恢复 Agent 动作。
- `--no-nft` UDP 测试后端只做本地租约校验，不具备内核级防绕过能力，
  不能作为部署方式或透明链路证据。
