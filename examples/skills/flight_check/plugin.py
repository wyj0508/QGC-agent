"""占位兼容入口；诊断通过 Runtime flight_check.run 执行，不启动此 Skill。"""


class Skill:
    def tick(self, snapshot, dt):
        return None
