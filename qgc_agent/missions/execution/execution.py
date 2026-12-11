"""Execute a frozen plan without reusing an interrupted control epoch."""

import time
from copy import deepcopy

from qgc_agent.control import ControlError
from qgc_agent.skills.vision import landing_detection


def _check_live(runtime, vehicle, generation, cancel, deadline, minimum_battery):
    if cancel.is_set() or runtime.control.intent_generation != generation:
        raise ControlError("mission_paused", "任务已取消或被 QGC 接管")
    now = runtime.clock()
    if now >= deadline:
        raise ControlError("mission_timeout", "任务总时长达到上限")
    snap = runtime.telemetry.snapshot(vehicle, now=now)
    if snap is None or not snap.heartbeat_fresh(now, runtime.config.limits.heartbeat_stale_s):
        raise ControlError("stale_telemetry", "飞控心跳过期")
    remaining = snap.battery.value.get("remaining_pct") if snap.field_fresh(snap.battery, now, 5) else None
    if remaining is None or remaining < minimum_battery:
        raise ControlError("energy_unavailable", "电量未知、过期或低于任务下限")
    return snap


def _wait_altitude(runtime, vehicle, step, check, deadline):
    altitude = float(step["altitude_m"])
    settled_since = None
    while runtime.clock() < deadline:
        snap = check()
        now = runtime.clock()
        if (snap.field_fresh(snap.global_position, now, 1)
                and snap.field_fresh(snap.velocity_ned, now, runtime.config.limits.stale_control_s)
                and abs(snap.global_position.value["relative_alt_m"] - altitude) <= .5
                and abs(snap.velocity_ned.value[2]) <= .3):
            if settled_since is None:
                settled_since = now
            elif now - settled_since >= .5:
                return {"altitude_m": snap.global_position.value["relative_alt_m"], "altitude_confirmed": True}
        else:
            settled_since = None
        time.sleep(.1)
    raise ControlError("altitude_not_reached", "飞控确认离地后未达到指定高度")


def _resolve_target(runtime, vehicle, parameters, prior):
    target = prior.get("target") or {}
    sample = target.get("sample_time")
    if (not prior.get("found") or target.get("id") != parameters["target_id"]
            or target.get("calibration_id") != parameters["calibration_id"]
            or not isinstance(sample, (int, float)) or not 0 <= runtime.clock() - sample <= .5):
        raise ControlError("target_reference_expired", "搜索没有返回新鲜且匹配的目标，须重新搜索")
    source = runtime.sensors.read(vehicle, "front_rgb", "profile_mission")
    current = (source.get("summary") or {}).get("detections", [])
    if source["health"] != "OK" or source.get("calibration_id") != target["calibration_id"] or not any(
        item["id"] == target["id"] and item["kind"] == target["kind"]
        and item["confidence"] >= parameters.get("min_confidence", .8)
        and "distance_m" in item and "position_ned" in item for item in current
    ):
        raise ControlError("target_scale_unknown", "当前观测缺少目标位置、置信度或定距尺度")
    parameters.update(target_id=target["id"], target_kind=target["kind"])


def _wait_takeoff_settle(runtime, check, deadline):
    settled_since = None
    while runtime.clock() < deadline:
        snap = check()
        now = runtime.clock()
        if (snap.field_fresh(snap.velocity_ned, now, runtime.config.limits.stale_control_s)
                and snap.field_fresh(snap.landed_state, now, 3)
                and snap.landed_state.value == "IN_AIR" and snap.mode != "AUTO.TAKEOFF"
                and abs(snap.velocity_ned.value[2]) <= .2):
            if settled_since is None:
                settled_since = now
            elif now - settled_since >= .5:
                return
        else:
            settled_since = None
        time.sleep(.1)
    raise ControlError("takeoff_not_settled", "离地后尚未稳定，未开始避障航段")


def _read_marker(runtime, vehicle, parameters):
    frame = runtime.sensors.read(vehicle, "down_rgb", "profile_mission")
    return landing_detection({"sensors": {"inputs": [frame]}}, {"min_confidence": .8, **parameters})


def _wait_marker(runtime, vehicle, parameters, check, deadline):
    while runtime.clock() < deadline:
        check()
        if _read_marker(runtime, vehicle, parameters):
            return
        time.sleep(.1)
    raise ControlError("marker_not_found", f"等待期间未识别到 ArUco {parameters['target_id']}")


def _wait_orbit_stop(runtime, action_id, check):
    while True:
        snap = check()
        action = runtime.control.status(action_id) if action_id else {}
        if not action or action.get("error") or action.get("terminal"):
            break
        time.sleep(.1)
    handed_off = action.get("state") == "cancelled" and action.get("reason_code") == "skill_handoff"
    if (not action.get("stop_confirmed") or snap.mode != "AUTO.LOITER"
            or runtime.control.active_action_id() is not None
            or (action.get("state") != "completed" and not handed_off)):
        raise ControlError("orbit_stop_unconfirmed", "飞控未确认盘旋已交接到 HOLD，精准降落未启动。")


def execute(runtime, mission_id, plan, vehicle, generation, cancel, progress, orbit_landing_step=None):
    deadline = runtime.clock() + plan["total_duration_s"]
    def check():
        return _check_live(runtime, vehicle, generation, cancel, deadline, plan["min_battery_percent"])
    results = {}
    records = []
    actions = set()
    checkpoint = plan.get("resume_waypoints", 0)
    pending = list(plan["steps"])
    planned_steps = {step["id"]: step for step in pending}
    try:
        while pending:
            step = pending.pop(0)
            snap = check()
            skill_id = step["skill_id"]
            parameters = dict(step["parameters"])
            if any(dependency not in results for dependency in step["depends_on"]):
                raise ControlError("dependency_failed", "任务前序条件未满足")
            record = {"id": step["id"], "skill_id": skill_id, "state": "running"}
            if step.get("phase"):
                record["phase"] = step["phase"]
            landing = planned_steps.get(step.get("marker_landing_id"))
            accepts_handoff = (skill_id == "orbit_poi" and landing is None and not pending
                               and orbit_landing_step is not None)
            if accepts_handoff:
                record["accepts_marker_handoff"] = True
            records.append(record)
            progress(mission_id, "running", records, checkpoint)
            if skill_id == "flight_check":
                result = runtime.flight_check_run({"vehicle": vehicle.to_dict()})
            elif step.get("skip_if_armed") and snap.armed:
                result = {"already_armed": True}
            else:
                if step.get("skip_if_armed"):
                    if not snap.field_fresh(snap.landed_state, runtime.clock(), 3) or snap.landed_state.value != "ON_GROUND":
                        raise ControlError("not_on_ground", "任务解锁须确认飞控在地面")
                if step.get("target_from"):
                    _resolve_target(runtime, vehicle, parameters, results[step["target_from"]])
                if step.get("wait_for_marker"):
                    _wait_marker(runtime, vehicle, parameters, check, min(deadline, runtime.clock() + 12))
                guards = plan["guards"] if skill_id != "qgc_ops" else None
                runtime.skills.start(skill_id, vehicle, parameters, guards=guards,
                                     expected_generation=generation, cancel_event=cancel)
                try:
                    def observe(action):
                        target = orbit_landing_step(mission_id, step["id"]) if accepts_handoff else landing
                        if target is None:
                            return None
                        marker_parameters = target["parameters"]
                        record["marker_search"] = {"state": "searching", "target_id": marker_parameters["target_id"]}
                        if action.get("state") == "active" and _read_marker(runtime, vehicle, marker_parameters):
                            return target
                        return None

                    result, detected = _wait_skill(
                        runtime, mission_id, step, records, checkpoint, actions, check, progress,
                        observe if landing or accepts_handoff else None,
                    )
                    if accepts_handoff:
                        landing = orbit_landing_step(mission_id, step["id"], close=True)
                    if detected:
                        record["marker_search"]["state"] = "detected"
                        progress(mission_id, "running", records, checkpoint)
                        runtime.skills.stop(skill_id, "marker_handoff", handoff_generation=generation)
                        result = {"ended_by": "marker_detected"}
                    if landing:
                        _wait_orbit_stop(runtime, record.get("action_id"), check)
                        if detected:
                            # Drop only the fallback steps between this orbit and its planned landing.
                            if not accepts_handoff:
                                index = pending.index(landing)
                                del pending[:index + 1]
                            pending.insert(0, dict(landing, depends_on=[step["id"]]))
                        elif accepts_handoff:
                            pending.append(landing)
                    checkpoint = max(checkpoint, result.get("waypoints_reached", 0)) if skill_id == "area_survey" else checkpoint
                finally:
                    if skill_id == "area_survey":
                        saved = runtime.skills.status(skill_id).get("checkpoint") or {}
                        checkpoint = max(checkpoint, saved.get("waypoints", 0))
                        record["checkpoint"] = saved
                    if runtime.skills.status(skill_id).get("running"):
                        runtime.skills.stop(skill_id, "mission_exit")
                if "altitude_m" in step:
                    result = {**result, **_wait_altitude(runtime, vehicle, step, check,
                                                         min(deadline, runtime.clock() + 25))}
                if step.get("takeoff_settle"):
                    _wait_takeoff_settle(runtime, check, min(deadline, runtime.clock() + 25))
            results[step["id"]] = result
            record.update(state="completed", result=result)
            progress(mission_id, "running", records, checkpoint)
    except (ControlError, ValueError, TypeError) as exc:
        code = getattr(exc, "code", "mission_failed")
        state = "paused" if code == "mission_paused" else "failed"
        if records and records[-1]["state"] == "running":
            records[-1].update(state=state, error={"code": code, "message": str(exc)})
        progress(mission_id, state, records, checkpoint)
        return {"state": "cancelled" if state == "paused" else "failed", "mission_id": mission_id,
                "sent_controls": len(actions), "steps": records, "error": {"code": code, "message": str(exc)}}
    progress(mission_id, "completed", records, checkpoint)
    return {"state": "completed", "mission_id": mission_id, "sent_controls": len(actions),
            "steps": records, "flight_completed": len(actions) > 0, "message": "计划中的任务步骤已完成。"}


def _wait_skill(runtime, mission_id, step, records, checkpoint, actions, check, progress, observe=None):
    skill_id = step["skill_id"]
    while True:
        status = runtime.skills.status(skill_id)
        action_id = status.get("action_id")
        action = runtime.control.status(action_id) if action_id else {}
        if action_id:
            actions.add(action_id)
        check()
        record = records[-1]
        record["action_id"] = action_id
        record["action_progress"] = action.get("progress")
        if skill_id == "area_survey":
            saved = status.get("checkpoint") or {}
            checkpoint = max(checkpoint, saved.get("waypoints", 0))
            record["checkpoint"] = saved
        progress(mission_id, "running", records, checkpoint)
        if status.get("status") == "error":
            raise ControlError(action.get("reason_code") or "skill_failed", status.get("error") or "Skill 执行失败")
        if skill_id == "qgc_ops" and action.get("terminal"):
            if action.get("state") != "completed":
                raise ControlError(action.get("reason_code") or "action_failed", action.get("message") or "动作失败")
            return action, None
        if status.get("status") == "completed":
            return deepcopy(status.get("result") or {}), None
        if not status.get("running"):
            raise ControlError("mission_paused", "Skill 已停止")
        if observe:
            detected = observe(action)
            if detected:
                return {}, detected
        time.sleep(.1)
