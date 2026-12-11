"""Skill 部署、启停与运动意图桥接。"""

from __future__ import annotations

import math
import multiprocessing
import os
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from ..control import ControlError, ControlRequest
from qgc_agent.perception.telemetry import VehicleKey
from .manifest import SkillManifest, SkillManifestError, load_manifest, validate_tree
from .runtime import motion_intent_to_request, worker_main

LogFn = Callable[[str, str], None]


@dataclass
class SkillRecord:
    manifest: SkillManifest
    status: str = "deployed"   # deployed/running/error
    error: str = ""
    action_id: Optional[str] = None
    started_monotonic: Optional[float] = None
    enabled: bool = True
    result: Optional[dict] = None
    checkpoint: Optional[dict] = None

    def to_dict(self) -> dict:
        return {
            "manifest": self.manifest.to_dict(),
            "status": self.status,
            "error": self.error,
            "action_id": self.action_id,
            "enabled": self.enabled,
            "result": self.result,
            "checkpoint": self.checkpoint,
        }


@dataclass
class _Running:
    record: SkillRecord
    vehicle: VehicleKey
    process: object
    conn: object
    thread: threading.Thread
    stop_event: threading.Event = field(default_factory=threading.Event)
    last_action: Optional[str] = None
    guard: Optional[Callable] = None
    generation: Optional[int] = None
    observed_action: Optional[str] = None
    external_cancel: Optional[threading.Event] = None

    def cancelled(self):
        return self.stop_event.is_set() or (self.external_cancel is not None and self.external_cancel.is_set())

    def is_set(self):
        return self.cancelled()


class SkillManager:
    def __init__(
        self,
        root: str,
        control,
        telemetry,
        limits,
        on_event: Optional[Callable[[str, dict], None]] = None,
        on_log: Optional[LogFn] = None,
        clock: Callable[[], float] = time.monotonic,
        use_process: bool = True,
        sensors=None,
        local_simulator=None,
    ) -> None:
        self.root = os.path.abspath(os.path.expanduser(root))
        self.control = control
        self.telemetry = telemetry
        self.limits = limits
        self.on_event = on_event or (lambda kind, payload: None)
        self.on_log = on_log or (lambda level, text: None)
        self.clock = clock
        self.use_process = use_process
        self.sensors = sensors
        self.local_simulator = local_simulator
        self._lock = threading.RLock()
        self._records: Dict[str, SkillRecord] = {}
        self._running: Dict[str, _Running] = {}
        self._state_path = os.path.join(self.root, ".state.json")
        os.makedirs(self.root, mode=0o700, exist_ok=True)
        self._enabled = self._load_enabled()
        self.reload()

    # ------------------------------------------------------------------ 部署
    def reload(self) -> None:
        with self._lock:
            self._records.clear()
            try:
                entries = sorted(os.listdir(self.root))
            except OSError:
                entries = []
            for entry in entries:
                path = os.path.join(self.root, entry)
                if not os.path.isdir(path):
                    continue
                try:
                    manifest = load_manifest(path)
                    self._records[manifest.id] = SkillRecord(
                        manifest=manifest,
                        enabled=bool(self._enabled.get(manifest.id, True)),
                    )
                except SkillManifestError as exc:
                    self.on_log("warn", f"Skill 目录 {entry} 校验失败：{exc.message}")

    def deploy(self, source_dir: str) -> dict:
        source = os.path.abspath(os.path.expanduser(source_dir))
        if not os.path.isdir(source):
            raise SkillManifestError("source_missing", f"目录不存在：{source}")
        manifest = load_manifest(source)
        validate_tree(source)
        with self._lock:
            if manifest.id in self._running:
                raise SkillManifestError("skill_running", "运行中的 Skill 不能覆盖部署")
            target = os.path.join(self.root, manifest.id)
            if os.path.exists(target):
                raise SkillManifestError("already_deployed", f"Skill 已部署：{manifest.id}")
            tmp = os.path.join(self.root, f".deploy-{uuid.uuid4().hex}")
            try:
                shutil.copytree(source, tmp, symlinks=False)
                validate_tree(tmp)
                copied = load_manifest(tmp)
                if copied.id != manifest.id:
                    raise SkillManifestError("invalid_manifest", "部署副本 ID 不一致")
                os.replace(tmp, target)
            except Exception:
                shutil.rmtree(tmp, ignore_errors=True)
                raise
            installed = load_manifest(target)
            self._enabled[installed.id] = True
            self._save_enabled()
            self._records[installed.id] = SkillRecord(
                manifest=installed, status="deployed", enabled=True,
            )
        self.on_event("skill_deployed", installed.to_dict())
        self.on_log("ok", f"Skill 已部署：{installed.name}（{installed.id} {installed.version}）")
        return installed.to_dict()

    def ensure_bundled_skill(self, source_dir: str) -> dict:
        """部署或升级随程序提供的 Skill，保留用户的启用状态。"""
        manifest = load_manifest(source_dir)
        validate_tree(source_dir)
        with self._lock:
            record = self._records.get(manifest.id)
            if record is None:
                return self.deploy(source_dir)
            if record.manifest.version == manifest.version:
                return record.to_dict()
            if manifest.id in self._running:
                raise SkillManifestError("skill_running", "运行中的内置 Skill 不能升级")
            target = os.path.join(self.root, manifest.id)
            token = uuid.uuid4().hex
            staged = os.path.join(self.root, ".upgrade-" + token)
            backup = os.path.join(self.root, ".backup-" + token)
            try:
                shutil.copytree(source_dir, staged)
                validate_tree(staged)
                replacement = load_manifest(staged)
                if replacement.id != manifest.id:
                    raise SkillManifestError("invalid_manifest", "升级副本 ID 不一致")
                os.replace(target, backup)
                try:
                    os.replace(staged, target)
                except OSError:
                    os.replace(backup, target)
                    raise
                replacement.directory = target
                self._records[manifest.id] = SkillRecord(replacement, enabled=record.enabled)
                record.enabled = False
            finally:
                shutil.rmtree(staged, ignore_errors=True)
            shutil.rmtree(backup, ignore_errors=True)
            return self._records[manifest.id].to_dict()

    def remove(self, skill_id: str) -> dict:
        with self._lock:
            if skill_id in self._running:
                raise SkillManifestError("skill_running", "请先停止 Skill")
            record = self._records.get(skill_id)
            if record is None:
                raise SkillManifestError("not_found", f"未部署：{skill_id}")
            path = os.path.join(self.root, skill_id)
            record.enabled = False
            shutil.rmtree(path, ignore_errors=True)
            self._records.pop(skill_id, None)
            self._enabled.pop(skill_id, None)
            self._save_enabled()
        self.on_event("skill_removed", {"id": skill_id})
        return {"id": skill_id, "removed": True}

    # ------------------------------------------------------------------ 查询
    def list_skills(self) -> List[dict]:
        with self._lock:
            items = []
            for skill_id, record in sorted(self._records.items()):
                data = record.to_dict()
                data["running"] = skill_id in self._running
                items.append(data)
            # 启用的排前面；同组按 ID 稳定排序。
            items.sort(key=lambda item: (not item.get("enabled", True),
                                         item["manifest"]["id"]))
            return items

    def set_enabled(self, skill_id: str, enabled: bool) -> dict:
        with self._lock:
            record = self._records.get(skill_id)
            if record is None:
                raise SkillManifestError("not_found", f"未部署：{skill_id}")
            record.enabled = bool(enabled)
            self._enabled[skill_id] = bool(enabled)
            self._save_enabled()
        self.on_event("skill_enabled", {"id": skill_id, "enabled": bool(enabled)})
        return record.to_dict()

    def deployed_provides(self) -> List[str]:
        with self._lock:
            values = set()
            for record in self._records.values():
                if record.enabled:
                    values.update(record.manifest.provides)
            return sorted(values)

    def planning_catalog(self) -> List[dict]:
        """供规划器只读使用；不加载或启动 Skill。"""
        return self.list_skills()

    def _load_enabled(self) -> Dict[str, bool]:
        try:
            import json

            with open(self._state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return {str(k): bool(v) for k, v in data.items()}
        except (OSError, ValueError):
            pass
        return {}

    def _save_enabled(self) -> None:
        import json
        import tempfile

        try:
            fd, tmp = tempfile.mkstemp(prefix=".skills-", dir=self.root)
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._enabled, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self._state_path)
        except OSError as exc:
            self.on_log("warn", f"保存 Skill 启用状态失败：{exc}")

    def status(self, skill_id: str) -> dict:
        with self._lock:
            record = self._records.get(skill_id)
            if record is None:
                return {"error": "not_found"}
            data = record.to_dict()
            data["running"] = skill_id in self._running
            return data

    # ------------------------------------------------------------------ 启停
    def start(self, skill_id: str, vehicle: VehicleKey, parameters: Optional[dict] = None,
              *, guards=None, expected_generation=None, cancel_event=None) -> dict:
        with self._lock:
            record = self._records.get(skill_id)
            if record is None:
                raise SkillManifestError("not_found", f"未部署：{skill_id}")
            if skill_id in self._running:
                raise SkillManifestError("already_running", "Skill 已在运行")
            if not record.enabled:
                raise SkillManifestError("skill_disabled", "该 Skill 未启用，请先勾选启用")
            if record.manifest.role == "guard":
                raise SkillManifestError("invalid_skill_role", "护航必须与主任务一起启动")
            overrides = {} if parameters is None else parameters
            if not isinstance(overrides, dict) or set(overrides) - set(record.manifest.parameters):
                raise SkillManifestError("invalid_parameters", "Skill 参数含未知字段")
            if record.manifest.schema_version == 2:
                self._validate_overrides(record, overrides)
            if record.manifest.role == "diagnostic" and guards:
                raise SkillManifestError("invalid_skill_role", "只读诊断不能附带主动护航")
            range_only = (skill_id == "path_cruise" and self.local_simulator is not None
                          and self.local_simulator(vehicle))
            guard = self._build_guard(guards, range_only=range_only)
            if range_only and guard and "geofence_guard" not in guards:
                guard.local_simulator = self.local_simulator
            vision = skill_id in ("search_target", "visual_follow", "aruco_land")
            if (vision or skill_id in ("path_cruise", "orbit_poi", "area_survey")) and not guard:
                raise SkillManifestError("guard_required", "请显式配置围栏护航")
            if vision or (skill_id == "path_cruise" and overrides.get("require_avoidance")):
                if not {"lidar_avoid", "depth_avoid"} & set(guards or {}):
                    raise SkillManifestError("guard_required", "请显式配置已就绪的避障护航")
            if skill_id == "geometry":
                from qgc_agent.algorithms.geometry import plan_geometry
                from ..control.types import ControlError
                try:
                    plan_geometry(overrides.get("instruction", record.manifest.parameters.get("instruction", "")), self.limits)
                except ControlError as exc:
                    raise SkillManifestError(exc.code, exc.message) from exc
            snap = self.telemetry.snapshot(vehicle)
            if snap is None:
                raise SkillManifestError("target_not_found", "目标飞行器不存在或未发现")
            caps = set(snap.capabilities(
                self.clock(), self.limits.stale_control_s, self.limits.heartbeat_stale_s
            ))
            if self.sensors:
                caps.update(cap for source in self.sensors.snapshot(vehicle)["inputs"]
                            for cap in source["capabilities"])
            missing = [item for item in record.manifest.requires if item not in caps]
            if missing:
                raise SkillManifestError(
                    "capability_missing",
                    f"目标缺少能力：{', '.join(missing)}（能力来自新鲜遥测与已验证固件 profile）",
                )
            if record.manifest.role != "diagnostic" and (
                self.control.active_action_id() is not None
                or any(item.record.manifest.role == "primary" for item in self._running.values())
            ):
                raise SkillManifestError("control_busy", "已有动作在执行，不能启动 Skill")

            ctx = multiprocessing.get_context("spawn")
            parent_conn, child_conn = ctx.Pipe(duplex=True)
            manifest = record.manifest
            merged_parameters = dict(manifest.parameters)
            merged_parameters.update(overrides)
            position_source = merged_parameters.get("position_source", "fc") if skill_id == "path_cruise" else "fc"
            if position_source not in ("fc", "vio", "lio"):
                raise SkillManifestError("invalid_parameters", "位置源仅支持 fc、vio 或 lio")
            if position_source != "fc":
                if self.sensors is None or not merged_parameters["pose_origin_id"]:
                    raise SkillManifestError("invalid_parameters", "外部定位需要传感器注册表和参考原点")
                guard = self._guard_pose(guard, position_source, merged_parameters["pose_origin_id"])
            if vision:
                guard = self._guard_vision(guard, skill_id, merged_parameters)
            if skill_id == "geometry" or manifest.schema_version == 2:
                merged_parameters["control_max_speed_mps"] = self.limits.max_speed_mps
                merged_parameters["control_max_duration_s"] = self.limits.max_plan_duration_s
            process = ctx.Process(
                target=worker_main,
                args=(
                    manifest.module_path, manifest.class_name, merged_parameters,
                    vehicle.to_dict(), sorted(caps), child_conn,
                ),
                name=f"qgc-skill-{skill_id}",
                daemon=True,
            )
            generation = getattr(self.control, "intent_generation", None)
            if ((expected_generation is not None and generation != expected_generation)
                    or (cancel_event is not None and cancel_event.is_set())):
                parent_conn.close()
                child_conn.close()
                raise SkillManifestError("intent_cancelled", "任务已取消或被接管")
            process.start()
            child_conn.close()
            try:
                if not parent_conn.poll(5.0):
                    raise SkillManifestError("skill_start_timeout", "Skill 启动超时")
                reply = parent_conn.recv()
                if not reply.get("ok"):
                    raise SkillManifestError("skill_start_failed", reply.get("error", "未知错误"))
            except Exception:
                try:
                    process.terminate()
                except Exception:
                    pass
                parent_conn.close()
                raise
            running = _Running(
                record=record, vehicle=vehicle, process=process, conn=parent_conn,
                thread=threading.Thread(
                    target=self._loop, args=(skill_id,),
                    name=f"qgc-skill-loop-{skill_id}", daemon=True,
                ),
                guard=guard,
                generation=generation,
                external_cancel=cancel_event,
            )
            self._running[skill_id] = running
            record.status = "running"
            record.error = ""
            record.action_id = None
            record.result = None
            record.checkpoint = None
            record.started_monotonic = self.clock()
            running.thread.start()
        self.on_event("skill_started", {"id": skill_id, "vehicle": vehicle.to_dict()})
        self.on_log("ok", f"Skill 已启动：{skill_id}")
        return self.status(skill_id)

    @staticmethod
    def _validate_overrides(record, overrides):
        for key, value in overrides.items():
            default = record.manifest.parameters[key]
            types = (int, float) if type(default) in (float, int) else (type(default),)
            if (type(value) not in types or (isinstance(value, str) and len(value) > 256)
                    or (isinstance(value, float) and not math.isfinite(value))):
                raise SkillManifestError("invalid_parameters", f"参数 {key} 类型或范围不合法")

    def _build_guard(self, guards, *, range_only=False):
        from .guards import Geofence, RangeGuard, TrajectoryGuard

        if guards is None:
            return None
        if not isinstance(guards, dict) or not set(guards) <= {
            "geofence_guard", "lidar_avoid", "depth_avoid"
        } or not guards or ("geofence_guard" not in guards and not range_only):
            raise SkillManifestError("invalid_guard", "护航配置须包含 geofence_guard")
        if {"lidar_avoid", "depth_avoid"} <= set(guards):
            raise SkillManifestError("invalid_guard", "请显式选择一种避障输入")
        if "geofence_guard" not in guards and set(guards) not in ({"lidar_avoid"}, {"depth_avoid"}):
            raise SkillManifestError("invalid_guard", "仿真无围栏巡航需要一种 Gazebo 测距护航")
        providers = []
        for skill_id, overrides in guards.items():
            record = self._records.get(skill_id)
            if record is None or not record.enabled or record.manifest.role != "guard":
                raise SkillManifestError("guard_unavailable", f"护航未部署或未启用：{skill_id}")
            if not isinstance(overrides, dict) or set(overrides) - set(record.manifest.parameters):
                raise SkillManifestError("invalid_parameters", f"{skill_id} 护航参数不合法")
            self._validate_overrides(record, overrides)
            parameters = dict(record.manifest.parameters, **overrides)
            try:
                if skill_id == "geofence_guard":
                    provider = Geofence(parameters)
                elif self.sensors:
                    source = "lidar" if skill_id == "lidar_avoid" else "front_depth"
                    provider = RangeGuard(self.sensors, source, parameters)
                else:
                    raise ValueError("传感器注册表不可用")
            except (KeyError, ValueError, TypeError) as exc:
                raise SkillManifestError("invalid_guard", str(exc)) from exc
            providers.append((record, provider))

        return TrajectoryGuard(providers, self.limits)

    def validate_guard_configuration(self, guards, *, range_only=False):
        with self._lock:
            self._build_guard(guards, range_only=range_only)

    def _guard_vision(self, guard, skill_id, parameters):
        import math
        from .vision import marker_handoff_height, selected_detection

        source = "down_rgb" if skill_id == "aruco_land" else "front_rgb"
        kind = "aruco" if skill_id == "aruco_land" else parameters.get("target_kind", "object")

        def check(snap, request, now, desired):
            guard(snap, request, now, desired)
            frame = self.sensors.read(request.vehicle, source, skill_id)
            if frame["health"] != "OK" or frame.get("calibration_id") != parameters["calibration_id"]:
                raise ControlError("guard_unavailable", "视觉传感器过期或标定不匹配")
            if skill_id == "search_target":
                return
            target = selected_detection({"sensors": {"inputs": [frame]}}, source, parameters, kind)
            if not target or "position_ned" not in target:
                raise ControlError("target_lost", "指定的视觉目标已丢失")
            if skill_id == "visual_follow" and "distance_m" not in target:
                raise ControlError("target_scale_unknown", "视觉目标缺少可用尺度")
            if skill_id == "aruco_land" and abs(target.get("marker_size_m", 0) - parameters["marker_size_m"]) > .005:
                raise ControlError("marker_scale_mismatch", "标记尺寸与配置不一致")
            if request.kind == "land":
                delta = [b - a for a, b in zip(snap.position_ned.value, target["position_ned"])]
                height = marker_handoff_height(parameters) if skill_id == "aruco_land" else .8
                if math.hypot(*delta[:2]) > .25 or not .1 <= delta[2] <= height:
                    raise ControlError("marker_alignment_lost", "降落交接前尚未对中或高度超出范围")

        check.propose = guard.propose
        return check

    def _guard_pose(self, guard, source, origin):
        def check(snap, request, now, desired):
            guard(snap, request, now, desired)
            frame = self.sensors.read(request.vehicle, source, "path_cruise")
            if (frame["health"] != "OK" or frame["summary"]["origin_id"] != origin
                    or math.dist(snap.position_ned.value, frame["summary"]["position"]) > .5):
                raise ControlError("pose_unavailable", "外部定位断流或偏离飞控参考系")

        check.propose = guard.propose
        return check

    def stop(self, skill_id: str, reason: str = "user_stop", *, handoff_generation=None) -> dict:
        with self._lock:
            running = self._running.get(skill_id)
            if running is None:
                record = self._records.get(skill_id)
                if record is not None and record.status in ("running", "error"):
                    record.status = "enabled"
                return {"id": skill_id, "running": False}
            record = running.record
            if handoff_generation is not None:
                self.control.stop_for_handoff(record.action_id, handoff_generation)
            running.stop_event.set()
            self._running.pop(skill_id)
            record.status = "completed" if reason == "skill_completed" else "enabled"
        try:
            if (handoff_generation is None and record.action_id
                    and self.control.active_action_id() == record.action_id):
                self.control.cancel(running.record.action_id)
        except Exception:
            pass
        if running.thread is not threading.current_thread():
            running.thread.join(timeout=1.0)
        try:
            running.conn.send({"cmd": "stop", "reason": reason})
        except Exception:
            pass
        running.process.join(timeout=.2)
        if running.process.is_alive():
            running.process.terminate()
            running.process.join(timeout=1.0)
        try:
            running.conn.close()
        except Exception:
            pass
        self.on_event("skill_stopped", {"id": skill_id, "reason": reason})
        self.on_log("info", f"Skill 已停止：{skill_id}")
        return self.status(skill_id)

    def stop_all(self) -> None:
        for skill_id in list(self._running):
            try:
                self.stop(skill_id, "runtime_stop")
            except Exception:
                pass

    # ------------------------------------------------------------------ 运行循环
    def _loop(self, skill_id: str) -> None:
        interval = 0.05
        while True:
            with self._lock:
                running = self._running.get(skill_id)
                if running is None or running.stop_event.is_set():
                    return
                snap = self.telemetry.snapshot(running.vehicle, now=self.clock())
                if snap is None:
                    self._mark_error(skill_id, "目标遥测消失")
                    return
                active = self.control.active_action_id()
                previous_result = None
                if running.record.action_id:
                    result = self.control.status(running.record.action_id)
                    if result.get('terminal') and result.get('state') != 'completed':
                        self._mark_error(skill_id, '前序动作失败或被抢占，停止Skill')
                        return
                    if result.get("terminal") and skill_id == "qgc_ops":
                        self.stop(skill_id, "action_completed")
                        return
                    if result.get("terminal") and running.observed_action != running.record.action_id:
                        running.observed_action = running.record.action_id
                        previous_result = result
                if active is not None and running.record.manifest.role != "diagnostic":
                    # 等待当前动作结束；Skill 只在控制空闲时产生下一个 intent。
                    if running.record.action_id != active:
                        running.last_action = active
                    running.stop_event.wait(interval)
                    continue
                snapshot = snap.to_dict(
                    now=self.clock(),
                    heartbeat_stale_s=self.limits.heartbeat_stale_s,
                    stale_control_s=self.limits.stale_control_s,
                )
                if self.sensors and running.record.manifest.schema_version == 2:
                    snapshot["sensors"] = self.sensors.snapshot(running.vehicle, skill_id)
                if previous_result and running.record.manifest.schema_version == 2:
                    snapshot["previous_action"] = previous_result
            try:
                running.conn.send({"cmd": "tick", "snapshot": snapshot, "dt": interval})
                if not running.conn.poll(0.05):
                    self._mark_error(skill_id, "Skill tick 超时（预算 50 ms）")
                    return
                reply = running.conn.recv()
            except (EOFError, OSError, ValueError) as exc:
                self._mark_error(skill_id, f"Skill 进程通信失败：{exc}")
                return
            if not reply.get("ok"):
                self._mark_error(skill_id, str(reply.get("error", "Skill tick 失败")))
                return
            intent = reply.get("intent")
            if isinstance(reply.get("checkpoint"), dict):
                running.record.checkpoint = reply["checkpoint"]
            if running.cancelled():
                return
            if intent is None:
                running.stop_event.wait(interval)
                continue
            if running.record.manifest.schema_version == 2 and isinstance(intent, dict) and "done" in intent:
                if intent["done"] is not True or not isinstance(intent.get("result", {}), dict):
                    self._mark_error(skill_id, "Skill 结果格式不合法")
                    return
                running.record.result = intent.get("result", {})
                self.stop(skill_id, "skill_completed")
                return
            if running.record.manifest.role == "diagnostic":
                self._mark_error(skill_id, "只读 Skill 返回了飞控动作")
                return
            try:
                payload = motion_intent_to_request(intent, running.vehicle)
                request = ControlRequest.from_dict(
                    {k: v for k, v in payload.items() if k != "vehicle"},
                    default_source="skill", vehicle=running.vehicle,
                )
                request.source = "skill"
                if running.guard and skill_id == "aruco_land" and request.kind == "disarm":
                    prior = self.control.status(running.record.action_id)
                    if not prior.get("landed_confirmed"):
                        raise ControlError("not_on_ground", "缺少本次降落的落地确认")
                    result = self.control.submit(request, expected_generation=running.generation,
                                                 cancel_event=running, require_on_ground=True)
                elif running.guard:
                    def guard(snap, request, now, desired):
                        if running.cancelled() or not running.process.is_alive():
                            raise ControlError("primary_unavailable", "主任务进程不可用")
                        running.guard(snap, request, now, desired)
                    guard.propose = running.guard.propose
                    result = self.control.submit(request, guard=guard, expected_generation=running.generation,
                                                 cancel_event=running)
                elif running.external_cancel is not None:
                    result = self.control.submit(request, expected_generation=running.generation,
                                                 cancel_event=running, require_on_ground=request.kind == "arm")
                else:
                    result = self.control.submit(request)
                running.record.action_id = result.action_id
            except (ControlError, ValueError) as exc:
                self._mark_error(skill_id, f"Skill 动作被拒绝：{exc}")
                return
            running.stop_event.wait(interval)

    def _mark_error(self, skill_id: str, message: str) -> None:
        with self._lock:
            record = self._records.get(skill_id)
            running = self._running.get(skill_id)
            if record is not None:
                record.status = "error"
                record.error = message
            if running is not None:
                running.stop_event.set()
                self._running.pop(skill_id, None)
        self.on_event("skill_error", {"id": skill_id, "error": message})
        self.on_log("error", f"Skill {skill_id} 错误：{message}")
        if running is not None:
            try:
                if record.action_id and self.control.active_action_id() == record.action_id:
                    self.control.cancel(record.action_id)
                running.process.terminate()
                running.process.join(timeout=1)
                running.conn.close()
            except Exception:
                pass
