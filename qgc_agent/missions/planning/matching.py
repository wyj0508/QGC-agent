"""Resolve declared guard requirements against live inputs and frozen policy."""

from qgc_agent.control import ControlError
from qgc_agent.perception.bridges.gazebo_classic import CALIBRATION_ID, DEPTH_CALIBRATION_ID

_PROVIDERS = (
    ("lidar_avoid", "guard.lidar_clearance", "lidar"),
    ("depth_avoid", "guard.front_depth_clearance", "front_depth"),
)


def select_guards(catalog, sensors, profile, *, obstacle, heading_deg=0, range_only=False, preferred=None):
    settings = profile.get("guards", {})
    fence = catalog.get("geofence_guard", {})
    options, trace = {}, []
    if settings.get("geofence_guard") or not range_only:
        if not fence.get("enabled") or fence.get("role") != "guard" or "guard.geofence" not in fence.get("provides", []):
            raise ControlError("guard_required", "请在技能列表启用围栏护航，再重新提交任务。")
        if not settings.get("geofence_guard"):
            raise ControlError("fence_configuration_required", "这个任务的现场边界是多少？请按北、东、下三个轴给出米制最小值和最大值。提交格式为「设置围栏 [[北最小,北最大],[东最小,东最大],[下最小,下最大]]」。")
        options["geofence_guard"] = settings["geofence_guard"]
        trace.append({"need": "guard.geofence", "skill": "geofence_guard", "decision": "selected"})
    healthy = {sensor["id"]: sensor for sensor in sensors}
    if not obstacle and profile.get("environment") == "open_sim" and profile.get("allow_open_sim") is True:
        return options, trace
    candidates = []
    for skill_id, capability, sensor_id in _PROVIDERS:
        if preferred is not None and skill_id != preferred:
            continue
        skill = catalog.get(skill_id, {})
        sensor = healthy.get(sensor_id, {})
        sectors = (sensor.get("summary") or {}).get("sectors", [])
        def covered(angle):
            return any(left <= angle <= right for left, right, _ in sectors)
        directions = [(heading_deg + delta + 180) % 360 - 180 for delta in (-10, 0, 10)]
        forward = all(covered(angle) for angle in directions)
        if sensor_id == "front_depth":
            forward = forward and all(abs(angle) <= 35 for angle in directions)
        attitude = healthy.get("fc_attitude", {}).get("health")
        if not skill.get("enabled") or skill.get("role") != "guard" or capability not in skill.get("provides", []):
            reason = "未部署、停用或能力契约不匹配"
        elif sensor.get("health") != "OK" or attitude != "OK":
            reason = f"输入 {sensor_id}={sensor.get('health', 'OFFLINE')}，姿态={attitude or 'OFFLINE'}"
        elif range_only and not options and sensor.get("calibration_id") != (
                CALIBRATION_ID if sensor_id == "lidar" else DEPTH_CALIBRATION_ID):
            reason = "等待当前 Gazebo 场景的测距摘要"
        elif not forward:
            reason = "缺少计划运动方向的测距覆盖"
        else:
            reason = ""
        entry = {"need": "local_clearance", "skill": skill_id, "capability": capability,
                 "sensor": sensor_id, "version": skill.get("version"), "decision": "excluded" if reason else "eligible",
                 "reason": reason}
        trace.append(entry)
        if not reason:
            # 相同前向覆盖时，按明确的固定优先级选雷达。
            candidates.append(entry)
    if not candidates:
        raise ControlError("guard_required", "没有可用的避障护航。"
                           + "；".join(f"{entry['skill']} {entry['reason']}" for entry in trace
                                       if entry["need"] == "local_clearance"))
    chosen = candidates[0]
    chosen.update(decision="selected", reason="计划方向有覆盖，采用指定护航" if preferred else "计划方向有覆盖，固定策略优先雷达")
    options[chosen["skill"]] = settings.get(chosen["skill"], {})
    return options, trace
