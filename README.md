# QGC-Agent · PX4 / QGC 双向中继与控制 Agent

产品资料：[功能结构与模块技术手册](docs/product-manual.md) · [功能演进与分阶段检验计划](docs/development-plan.md)。
项目汇报：[功能建设与研发进展汇报](docs/project-report.md)。
执行清单：[功能改进与行为检验计划](docs/feature-improvement-plan.md)，按“功能补齐 → 能力优化 → 体验与安全”逐项列出模块、能力、地图、Skill、指令流程与通过条件。
行为检验清单：[功能改进与行为检验计划](docs/feature-improvement-plan.md)，按“功能完整 → 能力优化 → 体验与安全”列出模块改进、地图、Skill、指令流程及预期结果。
可编辑 Word 版本位于 [docs/deliverables](docs/deliverables/)。文档按“实现 → 好用 → 完善 → 落地安全”描述模块技术、独立优化契约，以及各阶段增加或优化的功能和对应检验；规划能力与现有实现分别标注。

目标是在保持 PX4、QGroundControl 原有 MAVLink 端口和连接配置的情况下，
在连接链路中加入 Agent：读取飞控状态、向飞控发指令，并双向转交原有通信。
QGC 的可视化、降落、遥测、参数与任务功能应继续可用。

**产品目标不是让无人机每次多上升。** 历史“高度 +10 m”只是可选演示规则，默认关闭；
Agent 的核心价值是双向中继、读取状态、注入速度/加速度/路径等复杂控制，
以及通过 Skill/MCP/AI 部署算法与编排动作。

Agent 的扩展方向是速度/加速度等复杂运动控制，以及雷达避障、视觉避障、目标追踪算法的
Skill 部署与 MCP 调用；通过 AI 对话和 API 配置，用简单描述编排复杂动作。
主界面为淡蓝白配色：顶部齿轮设置、中心日志与链路状态、右侧实时遥测、底部 AI 对话；端口、API、Skill 部署集中在居中的设置窗口。
完整需求与接口见 [架构契约](docs/architecture.md)。

实现范围已覆盖双向透明链路、统一运动控制、Skill/AI/MCP 编排与模块化界面。
自动测试和隔离 namespace 全栈测试均已通过（见[验证记录](docs/validation.md)）；
2026-11-24 已用真实 PX4 1.14.4 SIH SITL 与假 GCS 在隔离网络中验证控制和协议往返。
真实 QGC 图形交互与真实飞行尚未验证，不能据此宣称真实飞行兼容性。
示例 Skill 仅演示接口，不包含真实避障或追踪算法。

`examples/skills/geometry/` 提供几何路径演示。MCP 的 `geometry.plan` 可把
“画 r=10m 的圆”或“画边长 5m 的方”转换为水平 LOCAL_NED 相对路径而不发送控制；
`geometry.start` 在已解锁、在空中且具备新鲜本地位置估计的目标上部署并启动该 Skill。
几何路径以 Skill 形式在应用启动时自动部署到 `~/.local/share/qgc-agent-skills/geometry`，
打开“设置 → Skill 部署”即可看到，无需先启动链路；MCP 同时提供 `geometry.plan` 与 `geometry.start` 工具。

`qgc_ops`（QGC 基础操作）同样为内置 Skill，提供解锁/上锁、起飞、降落、返航和“飞到坐标”：
- 解锁/上锁：`解锁` / `上锁`（与 QGC 的 Arm/Disarm 相同，需地面状态允许）；
- 起飞：`起飞 5m`（先解锁；目标需在地面）；
- 降落：`降落`；
- 返航：`返航`；
- 飞到坐标：`飞到 47.3977, 8.5456, 20`（纬度、经度、相对高度米）。
这些操作复用 QGC 同款 MAVLink 命令（COMPONENT_ARM_DISARM / NAV_TAKEOFF / NAV_LAND / NAV_RTL / DO_REPOSITION），
仍经统一控制服务校验、独立身份注入和飞控 ACK 确认。在桌面 AI 对话中输入完整指令后点击「执行」即可提交。
「查询」和输入框回车用于查询遥测或普通聊天。

Skill 列表每行第一列有“启用”勾选框：勾选表示允许 Agent 自动匹配/启动，启用的 Skill 始终排在前面；
状态保存在 `skills/.state.json`，重启后保持。停用的 Skill 仍可见，但启动会被拒绝。
路径由同一 ControlService 在单个 OFFBOARD 动作内按位置反馈跟踪，
结束后经中性流和 HOLD 退出。AI 对话输入“画 r=10m 的圆”等几何语义时，
Agent 会自动匹配并启动该 Skill；不需要模型 API 即可测试该链路。
Skill 不具备避障能力，也不自动解锁、起飞或降落。

## 链路如何工作

正式后端使用 Linux nftables filter hook + NFQUEUE，原包在用户态经过有界处理后由内核继续交付：

```text
QGC:14550 ─ OUTPUT queue ─ PX4:18570
QGC:14550 ─ INPUT  queue ─ PX4:18570（反方向遥测/ACK）
             ↑ 特权 helper 原位 ACCEPT，地址/端口不变
Agent ─ 受限 raw UDP 注入，复用已观察 QGC→PX4 元组，独立 MAVLink 身份
```

14550/18570 是示例，按实际端口配置；不会新增 PX4/QGC 的 MAVLink 端口。
规则匹配双方明确配置的 IP、源端口及目标端口。loopback 别名或本机 LAN 地址须列入配置，
不会只按 PX4 目标端口截获其他程序。默认逐字节透传，包含未知消息、签名帧、坏 CRC 和尾部数据。
坏 CRC 不更新遥测。签名链路首版仅观察和透传，不开启主动控制。

普通 GUI/CLI 进程不持有网络特权；固定 helper 经 pkexec 申请 CAP_NET_ADMIN/CAP_NET_RAW 所需权限。
helper 不加载用户 Skill、模型或 API 密钥。它先创建队列和 raw socket，再安装规则；正常停止先撤规则，
再关闭队列。独立 supervisor 监控 worker/队列进度，卡住时撤规则并终止 worker。
无监听队列使用 bypass；队列满使用 FAIL_OPEN。突发故障可能丢失已入队数据，不承诺零丢包。

Agent 注入须显式获取目标 lease，并携带 action_id、epoch、expires_at；helper 校验独立身份、
目标、命令白名单、掩码和限值。QGC 控制包在 ACCEPT 前撤销旧 lease，过期/旧代次注入被拒绝。
ControlService 已按该契约携带 epoch/action_id/expires_at；界面、AI、Skill、MCP 均经
同一服务提交，不直接调用无租约的 raw_send。

## 依赖与启动

Linux、Python 3.10+、pymavlink、PyQt5、nftables、libnetfilter_queue；普通用户启动还需要
pkexec 及可用的 polkit 授权代理。只支持 IPv4 UDP，Agent 与 QGC 位于同一网络命名空间。

```bash
pip install -r requirements.txt
# Debian/Ubuntu 的系统依赖：
sudo apt install nftables libnetfilter-queue1 policykit-1
python3 -B -m qgc_agent doctor
./run.sh
```

无法安装系统库时，可显式运行 `bash tools/fetch_nfqueue_lib.sh`，将发行版动态库解包到
`.vendor/lib` 做本地验证；脚本不安装系统包。安装脚本会保留该目录。系统库或本地库缺失、
队列占用、授权拒绝均会在接管前报错，不会静默改用另一种链路。

```bash
# 当前用户桌面安装，应用名为 QGC-Agent
./install.sh
# 无界面，默认同机示例地址
python3 -B -m qgc_agent --headless --px4-ip 127.0.0.1 --px4-port 18570 --qgc-port 14550
# 明确指定 QGC 学到的多个 PX4 地址
python3 -B -m qgc_agent --headless --px4-ip 127.0.0.1,127.0.0.2 --px4-port 18570
# 查看配置路径选项、Agent 身份和内部队列编号等
python3 -B -m qgc_agent --help
```

GUI 与 CLI 共用 `$XDG_CONFIG_HOME/qgc-agent/config.json`（默认 `~/.config/...`，0600）。
API Key 可直接在设置窗口输入，写入同目录 0600 的 `api_key` 文件，`config.json` 只保存 `file:` 引用。
填写 Base URL 与 Key 后会自动请求 `GET {base_url}/models`，把可用模型填入下拉框，无需手填模型名。
API 测试连接不再需要额外的“启用”开关。
`--config PATH` 和端口参数均适用于两个入口。候选探测展示地址、端口、进程与证据，
不自动把数值最大的 PX4 端口当作控制目标。仿真进程管理模块保留在代码中，
但新界面不再显示仿真功能。

`--no-nft` 使用旧内部端口 14560/14562 的双向 UDP **测试后端**，明确表示未接管原链路。
该后端限制绑定到 loopback，用于假端点测试，不能作为保持两端配置不变的部署方式。
正式后端不使用这两个 UDP 端口；NFQUEUE 编号也不是网络端口。

## 高度改写与旧配置迁移

默认不改变飞行高度。首次迁移旧 QSettings 时保留原端口、仿真路径，强制关闭 `rule/modify`
并把偏置归零，旧的默认 +10m 不再生效。只有用户之后显式启用演示才会改写。

```bash
# 显式演示，改变可支持消息中的高度字段
python3 -B -m qgc_agent --headless --demo-altitude-offset 3
# 强制透明透传
python3 -B -m qgc_agent --headless --no-modify
```

`--offset N` 单独使用不启用改写。演示会保留 MAVLink 身份/序号并重算协议与 IP/UDP 校验和，
签名帧仍保持原字节。启用演示时 helper 禁止 Agent 主动控制，避免两种操作叠加。

## 日志与恢复

轮转日志：`$XDG_CACHE_HOME/qgc-agent/qgc-agent.log`（默认 `~/.cache/...`）。
`status.json` 原子更新链路、双向计数、遥测及控制摘要；不包含 API 密钥。
正常关闭、Ctrl+C/SIGTERM 会撤销本实例的规则。每网络命名空间仅允许一个正式 helper；
第二实例失败不能清理第一实例的规则。清理入口也拒绝删除仍被运行实例持有的表。

```bash
# 实例已经退出后清理遗留规则（非 root 时申请系统授权）
./tools/cleanup_rules.sh
# 卸载前会清理；若有运行实例会中止卸载
./uninstall.sh
```

旧 NAT 版本升级时先停止旧程序，再清理旧规则。清理旧 NAT 需要 conntrack，
并应传入原链路配置；只清相应地址/端口的旧记录，不全局 flush：

```bash
./tools/cleanup_rules.sh --link-json '{"px4_addresses":["127.0.0.1"],"px4_port":18570,"qgc_addresses":["127.0.0.1"],"qgc_port":14550}'
```

新后端正常启动不暂停遥测，不重建连接，不清 conntrack。supervisor 被强杀时 worker 会随之退出，
遗留队列规则因 bypass 继续放行；使用上述清理入口删除残表。

## 验证

```bash
for t in tests/test_codec.py tests/test_config.py tests/test_telemetry.py \
         tests/test_control.py tests/test_udp_backend.py tests/test_skills.py \
         tests/test_agent.py tests/test_mcp.py tests/test_api.py tests/test_ui.py \
         tests/test_e0.py tests/loopback_test.py; do
  python3 -B "$t" || break
done
# 仅在隔离网络命名空间运行真实规则测试，不触及宿主 PX4/QGC
for t in ns_e2e ns_integration ns_ui_link ns_install; do
  unshare -Urn --map-root-user bash -c "ip link set lo up; python3 -B tests/$t.py" || break
done
```

namespace 测试覆盖原端口/源身份、双方先发的已有连接、遥测发现、双向未知/签名/坏CRC透传、
无双包、受限注入与 ACK、QGC 抢占、同目标端口的无关流量、显式演示、队列占用、规则失败、
重复实例、worker 卡死、supervisor SIGKILL 恢复、完整 CLI 启停，以及
HTTP 模型→计划→控制→helper→假飞控的全栈路径和官方 MCP SDK 调用。
`ns_integration` 的 MCP 段需要临时安装官方 SDK（例如
`pip install --target /tmp/qgc-agent-validation-sdk mcp`）；SDK 仅用于测试，不是运行依赖。
实际通过项、环境与未验证边界见 [验证记录](docs/validation.md)。

## 项目目录与模块边界

- [源码分层入口](qgc_agent/README.md) 和 [示例目录](examples/README.md) 逐级介绍各功能目录及其组合方式。
- [项目结构与维护指南](docs/project-structure.md) 包含总目录、模块职责、兼容入口和改进清单。
- [阶段二任务手册](docs/phase-two.md) 介绍配置化任务、自动护航、定位选择和区域恢复。
- [飞行与拍摄任务调度](docs/task-execution.md) 说明准入、等待、完成条件和相机配置。
- [四旋翼 Gazebo 仿真](simulation/gazebo_classic/README.md) 提供 PX4 Iris 场景、七路传感器开关和话题说明。
- [Skill 使用手册](docs/skill-guide.md) 列出各 Skill 的功能、传感器、启动输入和结果。
- [知识库与图谱查询](qgc_agent/knowledge/graph/README.md) 说明如何在聊天框中查看某个 Skill 缺哪些输入，以及数据来自哪个传感器或转换器。
- [传感器与组合 Skill 接口](docs/sensor-skill-integration.md) 说明数据摘要和护航配置。
- [上游算法说明](third_party/README.md) 记录来源、许可证和集成方式。

## 目录清单

[项目目录清单](目录清单.md)列出根目录、各实现子目录、文件职责和维护入口。

## 配置化模块流程

用 JSON 组合遥测、体检、知识库与其他模块。格式、示例和可用状态见 [流程入口](qgc_agent/pipeline/README.md)。

按 [汇报模块索引](qgc_agent/pipeline/modules/README.md) 找到功能契约，再参照 [替换和组合说明](qgc_agent/pipeline/README.md) 配置流程。
