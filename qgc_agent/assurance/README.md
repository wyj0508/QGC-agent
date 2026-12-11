# 诊断探针与风险记录

[contracts.py](contracts.py) 预留只读探针及诊断结果。输入由具体探针绑定，例如数据快照、耗时记录或任务状态。输出为诊断代码、级别和说明。

现有控制约束与权限归 [control](../control/README.md)，任务启动判定归 [admission](../missions/admission/README.md)，Skill 护航归 [skills](../skills/README.md)。探针调度、异常事件目录和持久化待实现。

- [探针调度](monitoring/README.md) · 接口骨架

- [任务权限范围](permissions/README.md) · 接口骨架

- [风险事件目录与存档](risk_log/README.md) · 接口骨架
