"""Recognize configured goals and compile dependency-ordered mission steps."""

import hashlib
import json
import math
import re

from qgc_agent.agent.mission import catalog_from_manager
from qgc_agent.control import ControlError
from qgc_agent.control.qgc_ops import plan_qgc_operation
from qgc_agent.perception.coordinates import heading_goal, select_position_source
from .matching import select_guards


def match_front_goal(text):
    return re.fullmatch(
        r"(?:(?P<prefix>避障)\s*[，,]?\s*)?"
        r"(?:向(?:机头)?前方飞|目标点?(?:在)?(?:机头)?前方|直行|前进|前行)"
        r"\s*(?P<distance>\d+(?:\.\d+)?)\s*(?:米|m)"
        r"(?:\s*[，,、]?\s*(?:并且|并)?\s*(?P<suffix>注意避障|深度避障|避障|绕开墙))?[。！!\s]*",
        text.strip().lstrip(",，、 "), re.IGNORECASE,
    )


def match_return_land_goal(text):
    parts = [part.strip() for part in re.split(r"[，,；;]", text.strip().rstrip("。！!"))]
    if len(parts) != 5 or parts[0] != "解锁":
        return None
    takeoff = re.fullmatch(r"起飞(?:到|至)?\s*(\d+(?:\.\d+)?)\s*(?:m|米)", parts[1], re.I)
    outbound = match_front_goal(parts[2])
    orbit = re.fullmatch(
        r"避障\s*(?:返回|回到)\s*起点上空\s*(\d+(?:\.\d+)?)\s*(?:m|米)\s*"
        r"(?:盘旋|环绕)\s*(\d+(?:\.\d+)?)\s*(?:m|米)\s*半径(?:的)?圆", parts[3], re.I,
    )
    marker = re.fullmatch(r"(?:寻找|搜索)\s*ArUco\s*(\d+)\s*(?:找到(?:识别)?后|识别后)\s*精准降落", parts[4], re.I)
    if (takeoff and outbound and orbit and marker and outbound["suffix"] != "深度避障"
            and (outbound["prefix"] or outbound["suffix"])):
        return takeoff[1], outbound["distance"], orbit[1], orbit[2], marker[1]
    return None


def match_flight_phase(text):
    text = text.strip().rstrip("。！!")
    circle = r"(?:盘旋|环绕)\s*(?P<radius>\d+(?:\.\d+)?)\s*(?:m|米)\s*半径(?:的)?圆"
    marker = (r"(?:找|寻找|搜索)\s*ArUco\s*(?P<marker>\d+)\s*[，,]?\s*"
              r"(?:找到(?:识别)?后|识别(?:成功)?后)\s*精准降落")
    return (re.fullmatch(r"(?:避障\s*)?(?:返回|回到)\s*起点上空"
                         r"(?:\s*(?P<height>\d+(?:\.\d+)?)\s*(?:m|米))?"
                         rf"(?:\s*{circle})?", text, re.I)
            or re.fullmatch(rf"{circle}(?:\s*[，,]?\s*同时\s*{marker})?", text, re.I)
            or re.fullmatch(marker, text, re.I))


def profile_revision(profile):
    return hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()


def _named(profile, table, name):
    data = profile.get(table, {}).get(name.upper()) if table in ("waypoints", "regions") else profile.get(table, {}).get(name)
    if data is None:
        raise ControlError("mission_configuration_missing", f"任务配置缺少 {table}.{name}")
    return data


def _region(profile, name):
    region = _named(profile, "regions", name)
    if (not isinstance(region, list) or len(region) != 2
            or any(not isinstance(point, list) or len(point) != 2 or any(
                type(axis) not in (int, float) or not math.isfinite(axis) or abs(axis) > 1000
                for axis in point
            ) for point in region)
            or any(a >= b for a, b in zip(*region))
            or region[1][1] - region[0][1] > 64):
        raise ControlError("invalid_region", "区域须为本地 N/E 的两组递增坐标，东西宽度至多 64 米")
    return region


def compile_goal(runtime, text, vehicle, profile, checkpoint=None):
    preview_text = re.sub(r"[，,；;。\s]*(?:先给计划|先预览坐标|先给预览|先预览)[。！!\s]*$", "", text.strip())
    if re.search(r"不要执行|怎么|如何|假设|他说|引用", preview_text):
        return None
    front = match_front_goal(preview_text)
    return_land = match_return_land_goal(preview_text)
    phase = match_flight_phase(preview_text)
    transit = re.fullmatch(r"(?:飞到|前往)\s*(P\d+)(?:[，,]绕开墙(?:[，,]别进入无感知覆盖的方向)?)?",
                           preview_text, re.IGNORECASE)
    survey = re.fullmatch(r"(?:巡检|覆盖)\s*(R\d+)(?:[，,]完成后保持)?", preview_text, re.IGNORECASE)
    visual = re.fullmatch(
        r"先检查状态[；;，,]\s*满足条件就起飞(?:到|至)\s*(\d+(?:\.\d+)?)\s*(?:米|m)"
        r"[，,]\s*在\s*(R\d+)\s*找\s*([\w-]+)[；;，,]\s*找到后保持\s*"
        r"(\d+(?:\.\d+)?)\s*米间距跟随\s*(\d+(?:\.\d+)?)\s*秒[；;，,]\s*"
        r"最后在\s*ID\s*(\d+)\s*标记处降落", preview_text, re.IGNORECASE)
    resume = preview_text == "继续剩余区域"
    if not any((front, transit, survey, visual, resume, return_land, phase)):
        return None
    now = runtime.clock()
    limits = runtime.config.limits
    snap = runtime.telemetry.snapshot(vehicle, now=now)
    if snap is None or not snap.heartbeat_fresh(now, limits.heartbeat_stale_s):
        raise ControlError("stale_telemetry", "任务规划需要新鲜飞控心跳")
    catalog = catalog_from_manager(runtime.skills)
    sensors = runtime.sensors.snapshot(vehicle)["inputs"]
    obstacle = bool(visual or return_land or phase or (transit and "绕开墙" in text)
                    or (front and (front["prefix"] or front["suffix"])))
    heading_deg = 0
    steps = []

    def add(skill_id, parameters=None, **conditions):
        if not catalog.get(skill_id, {}).get("enabled"):
            raise ControlError("skill_unavailable", f"{skill_id} 未部署或已停用")
        step_id = f"step_{len(steps) + 1}"
        steps.append({"id": step_id, "skill_id": skill_id, "parameters": parameters or {},
                      "depends_on": [steps[-1]["id"]] if steps else [], **conditions})
        return step_id

    add("flight_check")
    region = None
    return_home = None

    def cruise_to(target, phase, speed=1.0):
        add("path_cruise", {"waypoints_ned": json.dumps([target]), "require_avoidance": True,
                           "speed_mps": speed}, phase=phase)

    def land_at_marker(marker_id):
        marker = _named(profile, "markers", marker_id)
        size = marker.get("size_m") if isinstance(marker, dict) else None
        if type(size) not in (int, float) or not .02 <= size <= 2:
            raise ControlError("invalid_parameters", "需要匹配的 ArUco 标记尺寸")
        return add("aruco_land", {"target_id": marker_id, "marker_size_m": size,
                                  "calibration_id": _named(profile, "calibration", "down_rgb")},
                   wait_for_marker=True, phase="识别标记并精准降落")

    if return_land:
        takeoff, distance, return_height, radius, marker_id = return_land
        altitude = plan_qgc_operation(f"起飞 {takeoff}m", limits)["flight_altitude_m"]
        return_height, radius = float(return_height), float(radius)
        if not 1 <= return_height <= 8 or not 1 <= radius <= 12:
            raise ControlError("invalid_parameters", "返场高度须为 1–8 米，盘旋半径须为 1–12 米")
        if not all(snap.field_fresh(field, now, limits.stale_control_s)
                   for field in (snap.position_ned, snap.attitude)):
            raise ControlError("stale_telemetry", "记录起点需要新鲜的本地位置和机头朝向")
        home = snap.position_ned.value
        try:
            outbound = heading_goal((home[0], home[1], home[2] - altitude), snap.attitude.value[2], float(distance))
        except ValueError as exc:
            raise ControlError("invalid_parameters", str(exc)) from exc
        add("qgc_ops", {"instruction": "解锁"}, skip_if_armed=True)
        add("qgc_ops", {"instruction": f"起飞 {altitude}m"}, takeoff_settle=True, origin_ned=home)
        origin_at_takeoff = (home[0], home[1], outbound[2])
        orbit_center = (home[0], home[1], home[2] - return_height)
        cruise_to(origin_at_takeoff, "起飞定高", .2)
        cruise_to(outbound, "前进避障")
        cruise_to((*outbound[:2], orbit_center[2]), "到达返场高度", .2)
        cruise_to(orbit_center, "避障返场")
        add("orbit_poi", {"poi_ne": json.dumps(home[:2]), "radius_m": radius, "laps": 1}, phase="绕起点盘旋")
        orbit_step = steps[-1]
        cruise_to(orbit_center, "盘旋未找到标记时回到起点上空")
        orbit_step["marker_landing_id"] = land_at_marker(marker_id)
    elif phase:
        fields = phase.groupdict()
        if fields.get("marker") and not fields.get("radius"):
            land_at_marker(fields["marker"])
        else:
            if not snap.field_fresh(snap.position_ned, now, limits.stale_control_s):
                raise ControlError("stale_telemetry", "任务需要新鲜的本地位置")
            position = snap.position_ned.value
            center = position[:2]
            if "height" in fields:
                if not snap.field_fresh(snap.home_ned, now, 6):
                    raise ControlError("home_unavailable", "正在等待 PX4 的起飞点坐标（HOME_POSITION），收到后可重新预览")
                return_home = snap.home_ned.value
                center = return_home[:2]
                down = travel_down = position[2]
                if fields["height"] is not None:
                    height = float(fields["height"])
                    if not 1 <= height <= 8:
                        raise ControlError("invalid_parameters", "返场高度须为 1–8 米")
                    down = return_home[2] - height
                    if down < position[2] - .3:
                        cruise_to((*position[:2], down), "升至返场高度", .2)
                        travel_down = down
                cruise_to((*center, travel_down), "避障返场")
                if down > position[2] + .3:
                    cruise_to((*center, down), "下降至指定高度", .2)
            if fields.get("radius") is not None:
                radius = float(fields["radius"])
                if not 1 <= radius <= 12:
                    raise ControlError("invalid_parameters", "盘旋半径须为 1–12 米")
                add("orbit_poi", {"poi_ne": json.dumps(center), "radius_m": radius, "laps": 1}, phase="盘旋一圈")
                if fields.get("marker"):
                    orbit_step = steps[-1]
                    orbit_step["marker_landing_id"] = land_at_marker(fields["marker"])
    elif visual:
        altitude, region, target, distance, duration, marker_id = visual.groups()
        takeoff = plan_qgc_operation(f"起飞 {altitude}m", limits)
        distance, duration = float(distance), float(duration)
        if not 2 <= distance <= 15 or not 1 <= duration <= 30:
            raise ControlError("invalid_parameters", "跟随距离须为 2–15 米，时长须为 1–30 秒")
        add("qgc_ops", {"instruction": "解锁"}, skip_if_armed=True)
        add("qgc_ops", {"instruction": f"起飞 {altitude}m"},
            altitude_m=takeoff["flight_altitude_m"])
        front_id = _named(profile, "calibration", "front_rgb")
        marker = _named(profile, "markers", marker_id)
        down_id = _named(profile, "calibration", "down_rgb")
        sources = {sensor["id"]: sensor for sensor in sensors}
        for sensor_id, calibration_id in (("front_rgb", front_id), ("down_rgb", down_id)):
            source = sources.get(sensor_id, {})
            if source.get("health") != "OK" or source.get("calibration_id") != calibration_id:
                raise ControlError("sensor_unavailable", f"{sensor_id} 尚未就绪或相机标定不匹配")
        if not isinstance(marker, dict) or type(marker.get("size_m")) not in (int, float) or not .02 <= marker["size_m"] <= 2:
            raise ControlError("invalid_parameters", "ArUco 标记物理尺寸须为 0.02–2 米")
        search = add("search_target", {"region_ne": json.dumps(_region(profile, region)),
                                      "target_id": target, "calibration_id": front_id})
        add("visual_follow", {"target_id": target, "calibration_id": front_id,
                             "distance_m": distance, "duration_s": duration}, target_from=search)
        add("aruco_land", {"target_id": marker_id, "marker_size_m": marker["size_m"],
                          "calibration_id": down_id})
    elif survey or resume:
        if resume and (not checkpoint or not checkpoint.get("region") or checkpoint.get("state") != "paused"):
            raise ControlError("checkpoint_missing", "当前飞行器没有可继续的区域检查点")
        region = survey[1].upper() if survey else checkpoint["region"]
        region_value = json.dumps(_region(profile, region))
        if resume and (region_value != checkpoint.get("region_ne")
                       or profile_revision(profile) != checkpoint.get("profile_revision")):
            raise ControlError("checkpoint_changed", "区域配置已改变，请重新规划")
        add("area_survey", {"region_ne": region_value,
                            "resume_waypoints": checkpoint["waypoints"] if resume else 0})
    else:
        try:
            source, position = select_position_source(snap, sensors, profile, now, limits.stale_control_s)
        except ValueError as exc:
            raise ControlError("pose_unavailable", str(exc)) from exc
        if transit:
            target = _named(profile, "waypoints", transit[1])
        else:
            if (not snap.field_fresh(snap.position_ned, now, limits.stale_control_s)
                    or not snap.field_fresh(snap.attitude, now, limits.stale_control_s)):
                raise ControlError("stale_telemetry", "预览前方坐标需要新鲜的本地位置和机头朝向")
            try:
                target = heading_goal(position, snap.attitude.value[2], float(front["distance"]))
            except ValueError as exc:
                raise ControlError("invalid_parameters", str(exc)) from exc
        if (not isinstance(target, (tuple, list)) or len(target) != 3 or
                any(type(axis) not in (int, float) or not math.isfinite(axis) or abs(axis) > 1000 for axis in target)):
            raise ControlError("invalid_parameters", "航点必须是有限本地 NED 三轴米坐标")
        if snap.field_fresh(snap.attitude, now, limits.stale_control_s):
            north, east = target[0] - position[0], target[1] - position[1]
            if math.hypot(north, east) > .1:
                heading_deg = math.degrees(math.atan2(east, north) - snap.attitude.value[2])
        add("path_cruise", {"waypoints_ned": json.dumps([target]), "position_source": source,
                           "pose_origin_id": profile.get("pose_origin_id", ""),
                           "require_avoidance": False})
    range_only = bool(front and runtime.gazebo_lidar.matches(vehicle))
    obstacle = obstacle or range_only
    preferred = "lidar_avoid" if return_land or phase else (
        "depth_avoid" if front and front["suffix"] == "深度避障" else None)
    guards, trace = select_guards(catalog, sensors, profile, obstacle=obstacle,
                                  heading_deg=heading_deg, range_only=range_only, preferred=preferred)
    try:
        runtime.skills.validate_guard_configuration(guards, range_only=range_only)
    except ValueError as exc:
        raise ControlError(getattr(exc, "code", "invalid_guard"), str(exc)) from exc
    if transit or front:
        steps[-1]["parameters"]["require_avoidance"] = bool(guards.keys() & {"lidar_avoid", "depth_avoid"})
        trace.append({"need": "position", "skill": "path_cruise", "sensor": source,
                      "decision": "selected", "reason": f"采用已就绪的定位来源 {source}"})
    if len(steps) > limits.max_plan_steps:
        raise ControlError("invalid_plan", "任务展开后超过配置步骤上限")
    return {"kind": "profile_mission", "vehicle": vehicle.to_dict(), "steps": steps, "guards": guards,
            "selection_trace": trace, "region": region if survey or resume else None,
            "total_duration_s": profile["mission_timeout_s"],
            "min_battery_percent": profile["min_battery_percent"],
            "resume_waypoints": checkpoint["waypoints"] if resume else 0,
            "resume_from": checkpoint["mission_id"] if resume else None,
            "profile_revision": profile_revision(profile),
            "preferred_guard": preferred,
            "return_home_ned": return_home,
            "range_only_simulation": range_only and "geofence_guard" not in guards,
            "obstacle": obstacle,
            "heading_deg": heading_deg,
            "skill_versions": {name: catalog[name]["version"]
                               for name in {step["skill_id"] for step in steps} | set(guards)},
            "reference_frame": "LOCAL_NED"}
