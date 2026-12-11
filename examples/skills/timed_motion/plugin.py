"""示例 Skill：定时运动。

明确说明：这不是雷达/视觉避障或目标追踪算法，只演示 Skill 生命周期与
“返回 MotionIntent → 统一控制服务执行”的扩展入口。

生命周期由 SkillManager 调用：
    on_start(context) -> None
    tick(snapshot, dt) -> MotionIntent | None
    on_stop(reason) -> None
"""


class Skill:
    def on_start(self, context):
        params = context.get("parameters") or {}
        self.speed = float(params.get("speed_mps", 0.5))
        self.duration = float(params.get("duration_s", 2.0))
        self.phase = "move"
        self.elapsed = 0.0

    def tick(self, snapshot, dt):
        self.elapsed += dt
        if self.phase == "move":
            self.phase = "wait"
            return {
                "kind": "velocity",
                "frame": "LOCAL_NED",
                "vector": [self.speed, 0.0, 0.0],
                "duration_s": self.duration,
            }
        if self.phase == "wait":
            self.phase = "hold"
            return {"kind": "hold", "duration_s": 1.0}
        return None

    def on_stop(self, reason):
        self.phase = "stopped"
