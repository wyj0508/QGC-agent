"""Runtime mission boundary for profile loading, progress and resumable state."""

from copy import deepcopy
from dataclasses import asdict
import json
import math
from pathlib import Path
import re
from threading import RLock, Thread
import uuid

from ..agent.mission import catalog_from_manager
from ..control import ControlError
from ..skills.guards import Geofence
from .admission import Decision, flight_readiness
from .execution import execute
from .matching import select_guards
from .planning import compile_goal, profile_revision
from .planning.planning import match_flight_phase, match_return_land_goal


class MissionService:
    def __init__(self, runtime):
        self.runtime = runtime
        self._lock = RLock()
        self._records = {}
        self._latest = {}
        self._active = None
        self._cancel = None
        self._orbit_landing = None
        self._session_fences = {}

    def configure_fence(self, vehicle, session_id, bounds):
        fence = {"bounds_ned": bounds, "margin_m": .5}
        try:
            if len(bounds) > 256:
                raise ValueError("围栏参数超过长度限制")
            Geofence(fence)
        except (TypeError, ValueError) as exc:
            raise ControlError("invalid_fence", str(exc)) from exc
        with self._lock:
            key = (vehicle, session_id)
            self._session_fences.pop(key, None)
            self._session_fences[key] = fence
            if len(self._session_fences) > 32:
                del self._session_fences[next(iter(self._session_fences))]

    def _session_profile(self, vehicle, session_id, scene_profile=None):
        profile = self._profile(scene_profile)
        with self._lock:
            fence = self._session_fences.get((vehicle, session_id))
        if fence:
            profile.setdefault("guards", {})["geofence_guard"] = fence
        return profile

    def _profile(self, scene_profile=None):
        configured = self.runtime.config.mission_profile or scene_profile
        if not configured:
            return {"mission_timeout_s": 180, "min_battery_percent": 25}
        try:
            path = Path(configured).expanduser()
            if path.stat().st_size > 65536:
                raise ValueError("任务配置超过 64 KiB")
            profile = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(profile, dict):
                raise ValueError("任务配置须为对象")
            for key in ("waypoints", "regions", "calibration", "markers", "guards"):
                if not isinstance(profile.get(key, {}), dict):
                    raise ValueError(f"{key} 须为对象")
            timeout = profile.setdefault("mission_timeout_s", 180)
            battery = profile.setdefault("min_battery_percent", 25)
            if type(timeout) not in (int, float) or not 10 <= timeout <= 900:
                raise ValueError("mission_timeout_s 须在 10–900 秒内")
            if type(battery) not in (int, float) or not 10 <= battery <= 100:
                raise ValueError("min_battery_percent 须在 10–100 内")
            if profile.get("position_source", "fc") not in ("fc", "vio", "lio"):
                raise ValueError("position_source 须为 fc、vio 或 lio")
            fallbacks = profile.get("position_fallbacks", [])
            if not isinstance(fallbacks, list) or len(fallbacks) > 3 or any(
                source not in ("fc", "vio", "lio") for source in fallbacks
            ):
                raise ValueError("position_fallbacks 须为 fc、vio 或 lio 组成的列表")
            return profile
        except (OSError, ValueError) as exc:
            raise ControlError("invalid_mission_profile", str(exc)) from exc

    def preview(self, text, vehicle, session_id):
        checkpoint = self.status(vehicle, session_id)
        scene_profile = None
        if not self.runtime.config.mission_profile and (match_return_land_goal(text) or match_flight_phase(text) or re.match(
            r"\s*(?:(?:飞到|前往)\s*P\d|(?:巡检|覆盖)\s*R\d|继续剩余区域)", text, re.IGNORECASE,
        )):
            scene_profile = self.runtime.gazebo_lidar.mission_profile_path(vehicle)
        profile = self._session_profile(vehicle, session_id, scene_profile)
        plan = compile_goal(self.runtime, text, vehicle, profile, checkpoint)
        if plan is not None and scene_profile is not None:
            plan["scene_profile"] = str(scene_profile)
        return plan

    def status(self, vehicle, session_id):
        with self._lock:
            mission_id = self._latest.get((vehicle, session_id))
            return deepcopy(self._records.get(mission_id, {}))

    @property
    def active(self):
        with self._lock:
            return self._active is not None

    def ensure_available(self, vehicle, session_id):
        with self._lock:
            if self._active is None:
                return
            record = self._records[self._active]
            current = next((step for step in record["steps"] if step["state"] == "running"), None)
            if self._cancel.is_set():
                detail = "上一条任务正在暂停"
            elif record["state"] == "waiting":
                detail = (record.get("condition") or {}).get("message") or "上一条任务正在等待开始"
            elif current:
                detail = f"正在执行「{current.get('phase') or current['skill_id']}」"
            else:
                detail = "上一条任务正在占用飞控通道"
            same_session = self._latest.get((vehicle, session_id)) == self._active
        pause = "，或输入「暂停任务」并等状态变为已暂停" if same_session else "，或回原会话暂停任务"
        raise ControlError("mission_busy", f"{detail}。请等任务结束{pause}，再重新提交。")

    def _open_orbit(self, vehicle, session_id):
        if (self._active is None or self._latest.get((vehicle, session_id)) != self._active
                or self._cancel.is_set() or self._orbit_landing is not None):
            return None
        record = self._records[self._active]
        return next((step for step in record["steps"] if step["state"] == "running"
                     and step.get("accepts_marker_handoff")
                     and step["id"] != record.get("closed_orbit_step")), None)

    def prepare_submission(self, plan, vehicle, session_id):
        with self._lock:
            if [step["skill_id"] for step in plan["steps"]] == ["flight_check", "aruco_land"]:
                orbit = self._open_orbit(vehicle, session_id)
                if orbit:
                    active = self._records[self._active]
                    if plan["guards"] != active["guards"] or plan["profile_revision"] != active["profile_revision"]:
                        raise ControlError("handoff_configuration_changed", "盘旋期间任务配置已变化，请重新规划。")
                    plan["orbit_handoff"] = {"mission_id": self._active, "step_id": orbit["id"]}
                    return
            self.ensure_available(vehicle, session_id)

    def _attach_orbit_landing(self, plan, vehicle, generation, cancel, session_id):
        admission = self._readiness(plan, vehicle, session_id)
        if admission.state == "rejected" or (admission.state == "waiting" and admission.code != "camera_pending"):
            raise ControlError(admission.code, admission.message)
        handoff = plan["orbit_handoff"]
        with self._lock:
            if cancel.is_set() or not self.runtime.started or self.runtime.control.intent_generation != generation:
                raise ControlError("intent_cancelled", "任务已取消或被接管")
            orbit = self._open_orbit(vehicle, session_id)
            if orbit is None or self._active != handoff["mission_id"] or orbit["id"] != handoff["step_id"]:
                raise ControlError("orbit_handoff_unavailable", "准备交接的盘旋已结束或已接受降落任务，请重新提交。")
            self._orbit_landing = dict(deepcopy(plan["steps"][-1]), id="orbit_landing", depends_on=[orbit["id"]])
        return {"state": "running", "mission_id": handoff["mission_id"], "sent_controls": 0,
                "message": "盘旋中已开始搜索指定标记，识别后交接给精准降落。"}

    def _orbit_landing_step(self, mission_id, step_id, *, close=False):
        with self._lock:
            if self._active != mission_id:
                return None
            step = deepcopy(self._orbit_landing)
            if close:
                self._records[mission_id]["closed_orbit_step"] = step_id
                self._orbit_landing = None
            return step

    def start(self, plan, vehicle, generation, cancel, session_id):
        if cancel.is_set() or not self.runtime.started or self.runtime.control.intent_generation != generation:
            raise ControlError("intent_cancelled", "任务已取消或被接管")
        if plan.get("orbit_handoff"):
            return self._attach_orbit_landing(plan, vehicle, generation, cancel, session_id)
        self.ensure_available(vehicle, session_id)
        admission = self._readiness(plan, vehicle, session_id)
        if admission.state == "rejected":
            raise ControlError(admission.code, admission.message)
        mission_id = uuid.uuid4().hex
        with self._lock:
            self.ensure_available(vehicle, session_id)
            key = vehicle, session_id
            previous = self._latest.get(key)
            if plan["resume_from"] and (plan["resume_from"] != previous
                                       or self._records[previous]["state"] != "paused"):
                raise ControlError("checkpoint_changed", "待恢复的任务已改变，请重新预览")
            self._active = mission_id
            self._cancel = cancel
            if previous:
                self._records.pop(previous, None)
            if len(self._records) >= 32:
                oldest = next(iter(self._records))
                self._records.pop(oldest)
                self._latest = {key: value for key, value in self._latest.items() if value != oldest}
            self._latest[key] = mission_id
            survey = next((step["parameters"] for step in plan["steps"] if step["skill_id"] == "area_survey"), {})
            self._records[mission_id] = {
                "mission_id": mission_id, "vehicle": vehicle.to_dict(), "region": plan["region"],
                "region_ne": survey.get("region_ne"), "waypoints": plan["resume_waypoints"],
                "steps": [], "state": "waiting" if admission.state == "waiting" else "running",
                "condition": asdict(admission), "profile_revision": plan["profile_revision"],
                "guards": deepcopy(plan["guards"]),
            }
        Thread(target=self._run, args=(mission_id, plan, vehicle, generation, cancel, session_id),
               name="qgc-profile-mission", daemon=True).start()
        return {"state": "running", "mission_id": mission_id, "sent_controls": 0,
                "task_state": "waiting" if admission.state == "waiting" else "running",
                "condition": asdict(admission),
                "message": admission.message if admission.state == "waiting" else "任务已开始。"}

    def _readiness(self, plan, vehicle, session_id):
        scene_profile = plan.get("scene_profile")
        if scene_profile:
            current_scene = self.runtime.gazebo_lidar.mission_profile_path(vehicle)
            if current_scene is None or str(current_scene) != scene_profile:
                return Decision("rejected", "simulation_changed", "Gazebo 场景已切换，请重新预览。")
        profile = self._session_profile(vehicle, session_id, scene_profile)
        if profile_revision(profile) != plan["profile_revision"]:
            return Decision("rejected", "mission_profile_changed", "任务配置已改变，请重新预览")
        catalog = catalog_from_manager(self.runtime.skills)
        for name, version in plan["skill_versions"].items():
            skill = catalog.get(name, {})
            if not skill.get("enabled"):
                return Decision("rejected", "skill_unavailable", f"{name} 未部署或已停用")
            if skill.get("version") != version:
                return Decision("rejected", "skill_version_changed", f"{name} 已升级，请重新预览")
        range_only = plan.get("range_only_simulation", False)
        if range_only and not self.runtime.gazebo_lidar.matches(vehicle):
            return Decision("rejected", "simulation_unavailable", "本机 Gazebo 仿真会话已断开，请重新预览。")
        self.runtime.skills.validate_guard_configuration(plan["guards"], range_only=range_only)
        flight = flight_readiness(self.runtime, vehicle, plan)
        if flight.state != "ready":
            return flight
        if plan.get("return_home_ned") is not None:
            now = self.runtime.clock()
            snap = self.runtime.telemetry.snapshot(vehicle, now=now)
            if snap is None or not snap.field_fresh(snap.home_ned, now, 6):
                return Decision("waiting", "home_pending", "等待 PX4 更新起飞点坐标")
            if math.dist(snap.home_ned.value, plan["return_home_ned"]) > .5:
                return Decision("rejected", "home_changed", "PX4 的起飞点已改变，请重新预览")
        sensors = self.runtime.sensors.snapshot(vehicle)["inputs"]
        try:
            guards, _ = select_guards(catalog, sensors, profile, obstacle=plan["obstacle"],
                                      heading_deg=plan["heading_deg"], range_only=range_only,
                                      preferred=plan.get("preferred_guard"))
        except ControlError as exc:
            if exc.code != "guard_required":
                raise
            return Decision("waiting", "guard_sensor_pending", str(exc))
        if guards != plan["guards"]:
            return Decision("rejected", "guard_selection_changed", "护航选择已变化，请重新预览")
        frames = {frame["id"]: frame for frame in sensors}
        sources = {"search_target": "front_rgb", "visual_follow": "front_rgb", "aruco_land": "down_rgb"}
        for step in plan["steps"]:
            source = sources.get(step["skill_id"])
            if source:
                frame = frames.get(source, {})
                if frame.get("health") != "OK":
                    return Decision("waiting", "camera_pending", f"等待 {source} 新帧")
                if frame.get("calibration_id") != step["parameters"]["calibration_id"]:
                    return Decision("rejected", "camera_calibration_mismatch", f"{source} 标定不匹配")
        return flight

    def _run(self, mission_id, plan, vehicle, generation, cancel, session_id):
        deadline = self.runtime.clock() + 15
        try:
            while True:
                if (cancel.is_set() or not self.runtime.started
                        or self.runtime.control.intent_generation != generation):
                    with self._lock:
                        self._records[mission_id].update(state="paused", condition={
                            "state": "rejected", "code": "mission_paused", "message": "任务开始前已暂停或被接管",
                        })
                    return
                admission = self._readiness(plan, vehicle, session_id)
                with self._lock:
                    self._records[mission_id]["condition"] = asdict(admission)
                if admission.state == "ready":
                    break
                if admission.state == "rejected":
                    raise ControlError(admission.code, admission.message)
                if self.runtime.clock() >= deadline:
                    raise ControlError("admission_timeout", f"等待任务条件超时。{admission.message}")
                cancel.wait(.1)
            result = execute(self.runtime, mission_id, plan, vehicle, generation, cancel, self._progress,
                             self._orbit_landing_step)
            with self._lock:
                self._records[mission_id]["result"] = result
        except Exception as exc:
            with self._lock:
                self._records[mission_id].update(state="failed", error={
                    "code": getattr(exc, "code", "mission_error"), "message": str(exc),
                })
        finally:
            with self._lock:
                self._active = None
                self._cancel = None
                self._orbit_landing = None
                record = deepcopy(self._records[mission_id])
            self.runtime._on_event("mission_finished", record)

    def stop_all(self):
        with self._lock:
            if self._cancel is not None:
                self._cancel.set()

    def pause(self, vehicle, session_id):
        with self._lock:
            if self._active is None or self._latest.get((vehicle, session_id)) != self._active:
                raise ControlError("mission_not_running", "当前会话没有运行中的任务")
            self._cancel.set()
            return {"state": "pausing", "mission_id": self._active}

    def _progress(self, mission_id, state, records, waypoint):
        with self._lock:
            result = self._records[mission_id]
            result.update(state=state, steps=deepcopy(records), waypoints=waypoint)
