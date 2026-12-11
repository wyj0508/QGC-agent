"""QGC-Agent：PX4 ↔ Agent ↔ QGC 双向 MAVLink 中继与无人机控制 Agent。

保持 PX4 与 QGroundControl 原有地址/端口和连接配置不变：
- 透明观察双向 MAVLink，QGC 的可视化、遥测、参数、任务和降落继续可用；
- Agent 读取飞控状态，并以独立 MAVLink 身份注入复杂运动/路径控制；
- 算法以 Skill 部署，能力通过 MCP 工具与 AI 自然语言编排调用。
"""

__version__ = "0.2.0"
