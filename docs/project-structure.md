# QGC-Agent 项目结构与维护指南

本页说明当前代码放在哪里、数据如何流动，以及改某类功能时应从哪里入手。飞行能力和启动参数见 [Skill 使用手册](skill-guide.md)。早期设计决策和验证证据分别见 [架构契约](architecture.md) 和 [验证记录](validation.md)。

## 总目录

下图列出项目的源码、文档和运行支撑目录。Python 缓存和根包中的旧导入兼容文件省略。

```text
QGC-agent/
├── qgc_agent/
│   ├── __main__.py          GUI、无界面服务、CLI 和 MCP 入口
│   ├── config.py            配置模型、校验与迁移
│   ├── runtime.py           服务装配、生命周期、业务请求分派
│   ├── interfaces/         Unix IPC 客户端与服务端、MCP 工具
│   ├── views/              PyQt 主窗口、设置、聊天、遥测、Skill 面板
│   ├── agent/              意图判定、模型调用、任务计划与编排
│   ├── missions/           配置化目标、能力匹配、任务状态和检查点
│   ├── skills/             包校验、部署、工作进程、护航和任务适配
│   ├── algorithms/         几何路径、前视跟踪、覆盖、势场和 ArUco
│   ├── control/            控制请求、动作状态机及基础 QGC 指令解析
│   ├── perception/         飞控遥测缓存和外部传感器摘要注册
│   │   └── coordinates/    单位、参考系、姿态和定位候选
│   ├── protocol/           MAVLink 拆帧与编解码、包事件、演示改写
│   ├── transport/          Relay、透明 NFQUEUE 后端、测试 UDP 后端
│   ├── platform_link/      Linux 规则、队列、受限注入及特权 helper
│   ├── operations/         日志、状态报告和仿真进程管理
│   └── assets/             应用图标
├── examples/
│   ├── skills/             12 个产品 Skill 包及一个定时运动示例
│   └── mission_profiles/   配置化任务的场地模板
├── tools/                  独立部署、诊断、感知输入等运维工具
├── tests/                  离线测试、隔离网络测试和仿真脚本
├── simulation/             可独立启动的 PX4 Iris 和 Gazebo 传感器场景
├── third_party/            上游源码、许可证、版本和本地修改说明
├── docs/                   当前手册、设计、改进计划与验证记录
│   └── deliverables/      已归档的交付文档
├── packaging/              打包相关配置目录
├── artifacts/              回放、仿真和其他验证产物
├── 计划报告/                已归档的计划与汇报材料
└── run.sh、install.sh、uninstall.sh、requirements.txt
```

## 模块职责与调用边界

| 要改的功能 | 从哪里入手 | 需检查的接口 |
| --- | --- | --- |
| 桌面交互和外部工具 | `views/ui.py`、`views/`、`interfaces/mcp_server.py` | 参数整理后经 Runtime 分派。GUI 不直接发飞控包 |
| CLI 与 Unix IPC | `__main__.py`、`interfaces/ipc.py` | GUI、CLI、MCP 共用 Runtime 接口。Unix socket 保留当前用户校验及单实例锁 |
| 自然语言和任务拆解 | `agent/orchestrator.py`、`planner.py`、`mission.py` | 输出声明式动作或 Skill 步骤。目标、参数、能力和取消状态在执行前校验 |
| Skill 部署和调度 | `skills/manifest.py`、`manager.py`、`runtime.py` | 包定义在 `examples/skills/`。子进程读取快照并返回运动意图或结构化结果 |
| 航迹、区域覆盖及视觉算法 | `algorithms/`、`skills/navigation.py`、`skills/vision.py` | 算法模块处理数值和观测，Skill 负责把结果转换为任务动作 |
| 控制和退出 | `control/types.py`、`service.py`、`mavlink.py` | 同一控制服务负责限额、租约、飞控确认及接管处理。护航只返回约束或候选 |
| 传感器和遥测 | `perception/telemetry.py`、`sensors.py` | 飞控消息进入遥测缓存，外部设备通过 `sensor.ingest` 提交标定摘要。控制读取新鲜数据 |
| 链路与系统交互 | `protocol/`、`transport/`、`platform_link/` | 协议模块负责帧和事件。Relay 负责收发调度。特权 helper 负责系统队列和受限注入 |
| 日志、诊断与仿真进程 | `operations/`、`tools/`、`tests/` | 仿真与回放证据放入 `artifacts/`，可复现的运行说明写入 `docs/` |

主调用路径是「GUI、CLI 或 MCP → Runtime → Agent 或 SkillManager → ControlService → Relay → 传输后端」。飞控遥测经协议解码进入缓存，外部设备摘要进入 SensorRegistry。两条数据路径由控制服务、护航和诊断分别读取。视频和点云的原始数据保留在外部感知进程。

## 兼容入口

`python3 -m qgc_agent`、`python3 -m qgc_agent mcp` 和原有 Unix IPC 方法名继续可用。部署脚本仍可用原来的 `python3 -m qgc_agent.link_helper` 启动 helper。原根包路径如 `qgc_agent.geometry`、`qgc_agent.qgc_ops` 和 `qgc_agent.telemetry` 指向新模块，同一进程不会并行维护两份实现。`qgc_agent.runtime.RuntimeClient` 也保留导入，新增调用方可使用 `qgc_agent.interfaces.ipc.RuntimeClient`。

## 优先改进

| 优先级 | 改进 | 完成依据 |
| --- | --- | --- |
| 1 | 把 Runtime 中的预览、自然语言执行和状态查询继续拆成应用服务 | 保留 IPC 方法和请求语义，取消、幂等和目标绑定覆盖同一套验证 |
| 2 | 为外部感知接入补驱动桥、标定和时间同步配置 | 每路输入能独立复现正常、断流、重复帧、错误坐标和恢复场景 |
| 3 | 把护航状态与故障监测从主任务循环独立出来 | 主任务或护航异常时有独立的退出记录，QGC 接管后旧动作停止输出 |
| 4 | 补充轨迹、净空和视觉阶段的验收证据 | 记录位置和偏航误差、最小净空、覆盖比例、定距误差和实际落地确认 |
| 5 | 支持桌面连接已由 CLI 启动的 Runtime | GUI、AI 和 MCP 查询到同一目标、动作 ID 及终态 |

新增模块优先放入上述职责目录。新增或修改 Skill 时一起更新包版本、启动参数和 [Skill 使用手册](skill-guide.md)。引入上游算法时记录固定版本、许可证、本地修改和依赖，见 [上游算法说明](../third_party/README.md)。
