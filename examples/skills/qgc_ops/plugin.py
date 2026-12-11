"""QGC 基础操作 Skill：返回起飞/降落/返航/飞到坐标的受限意图。"""

from qgc_agent.config import ControlLimits
from qgc_agent.control.qgc_ops import plan_qgc_operation


class Skill:
    def on_start(self, context):
        params = context.get("parameters") or {}
        self.instruction = str(params.get("instruction", "")).strip()
        if not self.instruction:
            raise ValueError("需要启动参数：解锁 / 起飞 5m / 降落 / 返航 / 飞到 纬度,经度,高度")
        self.limits = ControlLimits(
            max_speed_mps=params.get("control_max_speed_mps", 3.0),
            max_plan_duration_s=params.get("control_max_duration_s", 60.0),
        )
        self.sent = False

    def tick(self, snapshot, dt):
        if self.sent:
            return None
        self.sent = True
        return plan_qgc_operation(self.instruction, self.limits)

    def on_stop(self, reason):
        self.sent = True
