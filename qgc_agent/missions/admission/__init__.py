"""Flight and camera task readiness conditions."""

from dataclasses import dataclass
import math

from ..conditions.contracts import Condition
from ..conditions.evaluate import evaluate


@dataclass(frozen=True)
class Decision:
    state: str
    code: str
    message: str


READY = Decision("ready", "", "条件已满足")


def flight_readiness(runtime, vehicle, plan):
    now = runtime.clock()
    limits = runtime.config.limits
    snap = runtime.telemetry.snapshot(vehicle, now=now)
    if snap is None or not snap.heartbeat_fresh(now, limits.heartbeat_stale_s):
        return Decision("waiting", "heartbeat_pending", "等待目标飞控心跳")
    if snap.signed_seen:
        return Decision("rejected", "signed_link", "当前签名链路不支持主动控制")
    if not plan.get("orbit_handoff") and (runtime.control.active_action_id() or snap.mode == "OFFBOARD"):
        return Decision("waiting", "flight_resource_busy", "等待当前飞控动作退出")
    if not snap.field_fresh(snap.battery, now, 5):
        return Decision("waiting", "battery_pending", "等待电量遥测")
    remaining = snap.battery.value.get("remaining_pct")
    if remaining is None:
        return Decision("waiting", "battery_pending", "等待有效的电量百分比")
    if evaluate(Condition("battery", "lt", plan["min_battery_percent"]),
                {"battery": remaining}) is True:
        return Decision("rejected", "battery_low", "飞控电量低于任务下限")
    if not snap.field_fresh(snap.landed_state, now, 3):
        return Decision("waiting", "landed_pending", "等待飞控报告地面或空中状态")
    takeoff = any("altitude_m" in step or step.get("takeoff_settle") for step in plan["steps"])
    expected = "ON_GROUND" if takeoff else "IN_AIR"
    if snap.landed_state.value != expected or (not takeoff and not snap.armed):
        return Decision("rejected", "flight_state_incompatible",
                        "起飞任务须确认在地面" if takeoff else "此任务要求飞控已解锁且在空中")
    if (not snap.field_fresh(snap.position_ned, now, limits.stale_control_s)
            or not snap.field_fresh(snap.velocity_ned, now, limits.stale_control_s)):
        return Decision("waiting", "local_pose_pending", "等待本地位置及速度有效")
    for step in plan["steps"]:
        if step.get("origin_ned") and math.dist(snap.position_ned.value, step["origin_ned"]) > .5:
            return Decision("rejected", "origin_changed", "飞行器已经离开预览起点，请重新规划")
    if "control.velocity" not in snap.capabilities(now, limits.stale_control_s, limits.heartbeat_stale_s):
        return Decision("rejected", "control_unsupported", "当前飞控未提供任务所需的运动控制能力")
    return READY


def camera_readiness(frame, *, submitted_at, calibration_id):
    if frame["health"] != "OK":
        return Decision("waiting", "camera_pending", "等待相机新鲜帧")
    if calibration_id and frame.get("calibration_id") != calibration_id:
        return Decision("rejected", "camera_calibration_mismatch", "相机标定与拍摄配置不匹配")
    if frame["sample_time"] < submitted_at:
        return Decision("waiting", "new_frame_pending", "等待拍摄请求之后的新帧")
    return READY
