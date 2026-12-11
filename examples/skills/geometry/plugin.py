"""几何 Skill：只返回 MotionIntent，不接触控制服务或网络。"""

from qgc_agent.algorithms.geometry import plan_geometry
from qgc_agent.config import ControlLimits


class Skill:
    def on_start(self, context):
        params = context.get("parameters") or {}
        self.instruction = params.get("instruction", "")
        self.limits = ControlLimits(max_speed_mps=params.get("control_max_speed_mps", 3.0),
                                    max_plan_duration_s=params.get("control_max_duration_s", 60.0))
        self.sent = False

    def tick(self, snapshot, dt):
        if self.sent:
            return None
        self.sent = True
        return plan_geometry(self.instruction, self.limits)["intent"]

    def on_stop(self, reason):
        self.sent = True
