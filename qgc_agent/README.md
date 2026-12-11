# QGC-Agent 源码

runtime.py 组装配置、感知、Agent、任务、Skill 和控制服务。__main__.py 是启动入口。

## 子目录与组合

- [interfaces](interfaces/README.md) 提供CLI 所用 Unix IPC 及 MCP 工具。
- [views](views/README.md) 提供桌面界面及信号接线。
- [agent](agent/README.md) 提供意图、模型和通用计划。
- [missions](missions/README.md) 提供配置化目标、能力筛选、任务执行与检查点。
- [skills](skills/README.md) 提供Skill 包与子进程生命周期。
- [algorithms](algorithms/README.md) 提供路径、控制数学与视觉算法。
- [control](control/README.md) 提供统一控制与飞控确认。
- [perception](perception/README.md) 提供遥测和传感器摘要。
- [protocol](protocol/README.md) 提供MAVLink 帧与包事件。
- [transport](transport/README.md) 提供Relay 和传输后端。
- [platform_link](platform_link/README.md) 提供Linux 队列、规则与特权 helper。
- [operations](operations/README.md) 提供诊断、日志和仿真进程。
- [assets](assets/README.md) 提供应用图标与资源。

- [knowledge](knowledge/README.md) 管理版本化数据目录、SQLite 观测、确定性推导和 Skill 依赖图谱。
- [assurance](assurance/README.md) 提供只读诊断探针接口。
- [需求与维护索引](../docs/module-roadmap.md) 对照《汇报.txt》定位现有代码和扩展点。
