"""唯一服务容器：链路、遥测、控制、Skill、AI 与本地 IPC。"""

from __future__ import annotations

import json
import re
from pathlib import Path
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

from .agent.api import ApiError, OpenAICompatibleClient
from .agent.intent.classifier import describe_intent
from .missions.conditions.evaluate import describe_condition
from .agent.match import DEFAULT_PROFILES, AgentProfile, match_profiles
from .agent.orchestrator import AgentOrchestrator
from .config import AppConfig
from .interfaces.ipc import RuntimeClient as RuntimeClient
from .interfaces.ipc import RuntimeServer, default_runtime_socket
from .missions.planning.planning import match_flight_phase, match_front_goal, match_return_land_goal
from .missions.service import MissionService
from .perception.capture import CaptureService, capture_sensor
from .control import ControlError, ControlRequest, ControlService
from qgc_agent.algorithms.geometry import plan_geometry
from qgc_agent.transport.relay import Relay
from dataclasses import asdict

from qgc_agent.assurance.monitoring.service import inspect_inputs
from qgc_agent.knowledge.graph.explain import UnknownGraphNode, explain
from qgc_agent.knowledge.graph.queries import explain_question, graph_question
from qgc_agent.knowledge.derivation.service import derive_yaw, yaw_rules
from qgc_agent.knowledge.storage.bindings import build_catalog
from qgc_agent.knowledge.storage.database import KnowledgeDatabase
from qgc_agent.knowledge.storage.observations import vehicle_observations
from qgc_agent.perception.sensors import SensorRegistry
from qgc_agent.perception.bridges.gazebo_classic import (
    DOWN_RGB_CALIBRATION_ID, FRONT_RGB_CALIBRATION_ID, MARKER_SIZE, GazeboClassicLidar,
)
from qgc_agent.perception.sensors.queries import health_message, health_query
from .skills import BUNDLED_SKILLS
from .skills.manager import SkillManager
from qgc_agent.perception.telemetry import TelemetryStore, VehicleKey

LogFn = Callable[[str, str], None]
EventFn = Callable[[str, dict], None]

def redacted_config(config: AppConfig) -> dict:
    data = config.to_dict()
    data["api"] = dict(data["api"])
    data["api"]["secret_configured"] = bool(config.api.resolve_key())
    return data


class Runtime:
    def __init__(
        self,
        config: AppConfig,
        on_event: Optional[EventFn] = None,
        on_log: Optional[LogFn] = None,
        clock: Callable[[], float] = time.monotonic,
        relay: Optional[Relay] = None,
        telemetry: Optional[TelemetryStore] = None,
        manage_link: bool = True,
        socket_path: Optional[str] = None,
    ) -> None:
        self.config = config
        self.clock = clock
        self.on_log = on_log or (lambda level, text: None)
        self._event_callback = on_event or (lambda kind, payload: None)
        self.manage_link = manage_link
        self.telemetry = telemetry or TelemetryStore(
            link_id=config.link.link_id,
            clock=clock,
            heartbeat_stale_s=config.limits.heartbeat_stale_s,
            stale_control_s=config.limits.stale_control_s,
        )
        self.sensors = SensorRegistry(clock, self.telemetry)
        self.gazebo_lidar = GazeboClassicLidar(self.sensors, self.telemetry, config.link.link_id, clock)
        self.relay = relay or Relay(
            config=config.link,
            backend=config.backend,
            telemetry=self.telemetry,
            on_log=self._on_log,
            modify=config.demo.modify,
            offset=config.demo.offset,
            verbose=config.verbose,
        )
        self.control = ControlService(
            relay=self.relay,
            telemetry=self.telemetry,
            limits=config.limits,
            clock=clock,
            on_event=self._on_event,
        )
        self.skills = SkillManager(
            root=config.skills_root,
            control=self.control,
            telemetry=self.telemetry,
            limits=config.limits,
            on_event=self._on_event,
            on_log=self._on_log,
            clock=clock,
            sensors=self.sensors,
            local_simulator=self.gazebo_lidar.matches,
        )
        self.api = OpenAICompatibleClient(config.api, on_log=self._on_log)
        self.agent = AgentOrchestrator(
            api=self.api,
            control=self.control,
            telemetry=self.telemetry,
            limits=config.limits,
            on_event=self._on_event,
            clock=clock,
            skill_manager=self.skills,
        )
        self.profiles: List[AgentProfile] = list(DEFAULT_PROFILES)
        self.socket_path = socket_path or default_runtime_socket()
        self.knowledge = KnowledgeDatabase(Path(self.socket_path).with_suffix(".knowledge.sqlite3"))
        self._knowledge_lock = threading.Lock()
        self._server: Optional[RuntimeServer] = None
        self._lock = threading.RLock()
        self._started = False
        self._chat_lock = threading.Lock()
        self._preview_lock = threading.RLock()
        self._previews: Dict[str, dict] = {}
        self.missions = MissionService(self)
        self.captures = CaptureService(self)
        self._preview_requests: Dict[str, dict] = {}
        self.preview_ttl_s = 60.0
        self._recent_events: List[dict] = []

    # ------------------------------------------------------------------ 生命周期
    def start(self, start_ipc: bool = True) -> None:
        with self._lock:
            if self._started:
                return
            link_started = False
            try:
                if self.manage_link:
                    self.relay.start()
                    link_started = True
                self.control.start()
                bundled_root = Path(__file__).resolve().parent.parent / "examples" / "skills"
                for name in BUNDLED_SKILLS:
                    bundled = bundled_root / name
                    if not bundled.is_dir():
                        continue
                    try:
                        self.skills.ensure_bundled_skill(str(bundled))
                    except Exception as exc:  # noqa: BLE001
                        self._on_log("warn", f"内置 Skill {name} 部署失败：{exc}")
                if start_ipc:
                    self.start_ipc()
            except Exception as start_error:
                cleanup_errors = []
                if self._server is not None:
                    try:
                        self._server.stop()
                    except Exception as exc:  # noqa: BLE001
                        cleanup_errors.append(f"IPC 清理失败：{exc}")
                    else:
                        self._server = None
                try:
                    self.control.shutdown()
                except Exception as exc:  # noqa: BLE001
                    cleanup_errors.append(f"控制服务清理失败：{exc}")
                if link_started and self.manage_link:
                    try:
                        self.relay.stop()
                    except Exception as exc:  # noqa: BLE001
                        cleanup_errors.append(f"Relay 清理失败：{exc}")
                # If rollback itself was incomplete, keep this Runtime occupied so
                # callers can retry stop instead of silently starting over it.
                self._started = bool(cleanup_errors)
                if cleanup_errors:
                    raise RuntimeError(
                        f"启动失败：{start_error}；回滚未完成：{'；'.join(cleanup_errors)}"
                    ) from start_error
                raise
            self._started = True
            if self.manage_link:
                self.gazebo_lidar.start()
        self._on_event("runtime_started", {"backend": self.relay.backend_name})

    def start_ipc(self) -> None:
        if self._server is not None:
            return
        self._server = RuntimeServer(self, self.socket_path)
        self._server.start()

    def stop(self) -> None:
        with self._lock:
            if not self._started and self._server is None:
                return
        errors = []
        self.missions.stop_all()
        self.captures.stop_all()
        self.gazebo_lidar.stop()
        if self._server is not None:
            try:
                self._server.stop()
            except Exception as exc:  # noqa: BLE001
                errors.append(f"IPC 清理失败：{exc}")
            else:
                self._server = None
        try:
            self.skills.stop_all()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"Skill 清理失败：{exc}")
        try:
            self.control.shutdown()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"控制服务清理失败：{exc}")
        if self.manage_link:
            try:
                self.relay.stop()
            except Exception as exc:  # noqa: BLE001
                errors.append(f"Relay 清理失败：{exc}")
        if errors:
            # Keep the Runtime occupied and retryable until every cleanup step
            # has completed successfully.
            self._started = True
            raise RuntimeError("；".join(errors))
        self._started = False
        self._on_event("runtime_stopped", {})

    @property
    def started(self) -> bool:
        return self._started

    # ------------------------------------------------------------------ 事件/日志
    def _on_log(self, level: str, text: str) -> None:
        self.on_log(level, text)

    def _on_event(self, kind: str, payload: dict) -> None:
        entry = {"time": time.time(), "kind": kind, "payload": payload}
        with self._lock:
            self._recent_events.append(entry)
            if len(self._recent_events) > 200:
                self._recent_events.pop(0)
        try:
            self._event_callback(kind, payload)
        except Exception:
            pass

    def recent_events(self, limit: int = 50) -> list:
        with self._lock:
            return list(self._recent_events[-limit:])

    # ------------------------------------------------------------------ 查询
    def status(self) -> dict:
        snapshots = [
            snap.to_dict(
                now=self.clock(),
                heartbeat_stale_s=self.config.limits.heartbeat_stale_s,
                stale_control_s=self.config.limits.stale_control_s,
            )
            for snap in self.telemetry.list_vehicles()
        ]
        return {
            "schema_version": 1,
            "started": self._started,
            "backend": self.relay.backend_name,
            "link": self.relay.status(),
            "vehicles": snapshots,
            "control": self.control.status(),
            "skills": self.skills.list_skills(),
            "api": {"enabled": self.config.api.enabled, "model": self.config.api.model},
            "ipc": self.socket_path,
            "demo": {"modify": self.config.demo.modify, "offset": self.config.demo.offset},
        }

    def vehicle_list(self) -> list:
        now = self.clock()
        return [
            snap.to_dict(
                now=now,
                heartbeat_stale_s=self.config.limits.heartbeat_stale_s,
                stale_control_s=self.config.limits.stale_control_s,
            )
            for snap in self.telemetry.list_vehicles()
        ]

    def vehicle_status(self, vehicle: dict) -> dict:
        key = self._key(vehicle)
        snap = self.telemetry.snapshot(key, now=self.clock())
        if snap is None:
            raise ControlError("target_not_found", "目标不存在")
        return snap.to_dict(
            now=self.clock(),
            heartbeat_stale_s=self.config.limits.heartbeat_stale_s,
            stale_control_s=self.config.limits.stale_control_s,
        )

    def _key(self, vehicle: Any) -> VehicleKey:
        if not isinstance(vehicle, dict):
            raise ControlError("invalid_request", "vehicle 必须是对象")
        try:
            return VehicleKey(str(vehicle.get("link_id", self.config.link.link_id)),
                              int(vehicle["sysid"]), int(vehicle["compid"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise ControlError("invalid_request", f"vehicle 身份不完整：{exc}") from exc

    # ------------------------------------------------------------------ 控制
    def submit_control(self, params: dict) -> dict:
        if self.missions.active:
            raise ControlError("flight_resource_busy", "规划任务占用飞控通道，请先暂停该任务")
        if not isinstance(params, dict):
            raise ControlError("invalid_request", "参数必须是对象")
        source = str(params.get("source", "mcp"))
        request_data = params.get("request", params)
        vehicle = None
        if "vehicle" in request_data:
            vehicle = self._key(request_data.get("vehicle"))
        request = ControlRequest.from_dict(request_data, default_source=source, vehicle=vehicle)
        request.source = source if source in ("ui", "ai", "skill", "mcp", "cli") else "mcp"
        return self.control.submit(request).to_dict()

    def cancel_control(self, params: dict) -> dict:
        return self.control.cancel(params.get("action_id"))

    def stop_control(self, params: dict) -> dict:
        vehicle = None
        if params.get("vehicle"):
            vehicle = self._key(params["vehicle"])
        return self.control.stop(vehicle)

    def land(self, params: dict) -> dict:
        vehicle = self._key(params.get("vehicle"))
        request = ControlRequest(vehicle=vehicle, kind="land", source=str(params.get("source", "ui")))
        return self.control.submit(request).to_dict()

    # ------------------------------------------------------------------ Skill/匹配/AI
    def skill_list(self) -> list:
        return self.skills.list_skills()

    def knowledge_describe(self, params: dict) -> dict:
        skill_id = params.get("skill_id")
        if skill_id is not None and not isinstance(skill_id, str):
            raise ControlError("invalid_request", "skill_id 必须为字符串")
        vehicle = params.get("vehicle")
        key = self._key(vehicle) if vehicle is not None else None
        # Keep sampling and publication in order across concurrent knowledge queries.
        with self._knowledge_lock:
            definitions, contracts = build_catalog(self.skills.list_skills())
            values = vehicle_observations(key, self.sensors, self.config) if key is not None else None
            return self.knowledge.refresh(definitions, contracts, yaw_rules(), skill_id,
                                          key.to_dict() if key is not None else None, values)

    def knowledge_explain(self, params):
        kind, name = params.get("kind"), params.get("id")
        depth = params.get("max_depth", 4)
        if (kind not in ("skill", "data", "capability") or not isinstance(name, str)
                or not name or type(depth) is not int or not 0 <= depth <= 8):
            raise ControlError("invalid_request", "需要 kind、id 及 0 到 8 的整数 max_depth")
        catalog = self.knowledge_describe({"vehicle": params.get("vehicle")})
        try:
            return explain(catalog, kind, name, depth)
        except UnknownGraphNode as exc:
            raise ControlError("knowledge_not_found", f"目录中没有 {kind} {name}") from exc

    def flight_check_describe(self) -> dict:
        """描述只读飞行状态诊断通道；不启动 Skill 子进程。"""
        status = self.skills.status("flight_check")
        return {
            "id": "flight_check",
            "enabled": bool(status.get("enabled", False)),
            "read_only": True,
            "fields": {
                "battery_percent": {"unit": "%", "source": "battery.remaining_pct"},
                "mode": {"unit": "enum", "source": "heartbeat.custom_mode"},
                "altitude_m": {"unit": "m", "source": "local_position_ned.z"},
                "position_ned_m": {"unit": "m", "source": "local_position_ned"},
                "global_position": {"unit": "lat/lon/alt_m", "source": "global_position_int"},
                "gps": {"unit": "fix_type/satellites", "source": "gps_raw_int"},
                "landed_state": {"unit": "enum", "source": "extended_sys_state"},
                "flight_health": {"unit": "enum", "source": "heartbeat.system_status"},
            },
        }

    def flight_check_run(self, params: dict) -> dict:
        """只从 TelemetryStore 快照派生诊断字段；不触碰控制服务。"""
        if not isinstance(params, dict):
            raise ControlError("invalid_request", "参数必须是对象")
        if not self.skills.status("flight_check").get("enabled", False):
            raise ControlError("skill_disabled", "flight_check 未部署或未启用")
        key = self._key(params.get("vehicle"))
        now, snap, sensors = self.sensors.snapshot_with_telemetry(key, "flight_check")
        limits = self.config.limits
        inputs = sensors["inputs"]
        report = {
            "vehicle": key.to_dict(), "read_only": True, "sensors": sensors,
            "findings": [asdict(finding) for finding in inspect_inputs(inputs)],
            "derived": {"yaw_rad": derive_yaw(inputs)
                        if snap is None or not snap.field_fresh(snap.attitude, now, limits.stale_control_s)
                        else None},
        }

        def field(value, unit, source, max_age, *, transform=lambda x: x):
            if value is None:
                return {"value": None, "status": "unknown", "source": source,
                        "unit": unit, "age_s": None}
            age = value.age(now)
            fresh = value.fresh(now, max_age)
            return {"value": transform(value.value) if fresh else None,
                    "status": "fresh" if fresh else "stale", "source": value.source or source,
                    "unit": unit, "age_s": round(age, 3)}

        if snap is None:
            unknown = {name: {"value": None, "status": "unknown", "source": source,
                              "unit": unit, "age_s": None}
                       for name, (unit, source) in {
                           "battery_percent": ("%", "battery.remaining_pct"),
                           "mode": ("enum", "heartbeat.custom_mode"),
                           "altitude_m": ("m", "local_position_ned.z"),
                           "position_ned_m": ("m", "local_position_ned"),
                           "global_position": ("lat/lon/alt_m", "global_position_int"),
                           "gps": ("fix_type/satellites", "gps_raw_int"),
                           "landed_state": ("enum", "extended_sys_state"),
                           "flight_health": ("enum", "heartbeat.system_status"),
                       }.items()}
            return dict(report, fields=unknown)

        heartbeat_age = None if snap.last_heartbeat is None else max(0.0, now - snap.last_heartbeat)
        hb_fresh = snap.heartbeat_fresh(now, limits.heartbeat_stale_s)
        fields = {
            "battery_percent": field(snap.battery, "%", "battery.remaining_pct", 5.0,
                                      transform=lambda v: v.get("remaining_pct") if isinstance(v, dict) else None),
            "mode": {"value": snap.mode if hb_fresh else None,
                     "status": "fresh" if hb_fresh else ("stale" if heartbeat_age is not None else "unknown"),
                     "source": "heartbeat.custom_mode", "unit": "enum",
                     "age_s": round(heartbeat_age, 3) if heartbeat_age is not None else None},
            "altitude_m": field(snap.position_ned, "m", "local_position_ned.z",
                                limits.stale_control_s,
                                transform=lambda v: round(-float(v[2]), 3)),
            "position_ned_m": field(snap.position_ned, "m", "local_position_ned",
                                    limits.stale_control_s,
                                    transform=lambda v: list(v)),
            "global_position": field(snap.global_position, "lat/lon/alt_m",
                                     "global_position_int", 1.0),
            "gps": field(snap.gps, "fix_type/satellites", "gps_raw_int", 5.0),
            "landed_state": field(snap.landed_state, "enum", "extended_sys_state", 5.0),
            "flight_health": {"value": snap.system_status if hb_fresh else None,
                              "status": "fresh" if hb_fresh else ("stale" if heartbeat_age is not None else "unknown"),
                              "source": "heartbeat.system_status", "unit": "mav_state",
                              "age_s": round(heartbeat_age, 3) if heartbeat_age is not None else None},
        }
        return dict(report, fields=fields)

    def sensor_status(self, params: dict) -> dict:
        key = self._key(params.get("vehicle"))
        if "sensor_id" in params:
            inputs = [self.sensors.read(key, params["sensor_id"], "sensor.status")]
        else:
            inputs = self.sensors.snapshot(key, "sensor.status")["inputs"]
        return {"vehicle": key.to_dict(), "read_only": True, "inputs": inputs}

    def sensor_ingest(self, params: dict) -> dict:
        key = self._key(params.get("vehicle"))
        frame = params.get("frame")
        if not isinstance(frame, dict):
            raise ControlError("invalid_sensor", "外部感知进程须提供摘要帧")
        return self.sensors.ingest(key, str(params.get("sensor_id", "")), frame)

    def skill_start(self, params: dict) -> dict:
        vehicle = self._key(params.get("vehicle"))
        skill_id = str(params.get("skill_id", ""))
        if skill_id == "flight_check":
            if params.get("guards") or params.get("parameters"):
                raise ControlError("invalid_parameters", "flight_check 不接受主动护航或启动参数")
            return self.flight_check_run({"vehicle": vehicle.to_dict()})
        if self.missions.active:
            raise ControlError("flight_resource_busy", "规划任务占用飞控通道，请先暂停该任务")
        parameters, guards = params.get("parameters"), params.get("guards")
        if skill_id in {"search_target", "visual_follow", "aruco_land"} and self.gazebo_lidar.matches(vehicle):
            if parameters is not None and not isinstance(parameters, dict):
                raise ControlError("invalid_parameters", "Skill 启动参数须为对象")
            if skill_id == "aruco_land":
                defaults = {"target_id": "7", "calibration_id": DOWN_RGB_CALIBRATION_ID, "marker_size_m": MARKER_SIZE}
            else:
                defaults = {"target_id": "23", "target_kind": "aruco", "calibration_id": FRONT_RGB_CALIBRATION_ID}
                if skill_id == "search_target":
                    defaults["region_ne"] = "[[-6,-3],[6,8]]"
                else:
                    defaults["distance_m"] = 3.0
            parameters = dict(defaults, **(parameters or {}))
            if guards is None:
                guards = {"geofence_guard": {"bounds_ned": "[[-12,12],[-12,12],[-10,1]]"}, "lidar_avoid": {}}
        return self.skills.start(skill_id, vehicle, parameters, guards=guards)

    def geometry_plan(self, params: dict) -> dict:
        return plan_geometry(params.get("instruction"), self.config.limits)

    def geometry_start(self, params: dict) -> dict:
        plan = self.geometry_plan(params)
        vehicle = self._key(params.get("vehicle"))
        request = ControlRequest.from_dict(plan["intent"], default_source="skill", vehicle=vehicle)
        self.control.preflight(request)
        if self.skills.status("geometry").get("error") == "not_found":
            bundled = Path(__file__).resolve().parent.parent / "examples" / "skills" / "geometry"
            self.skills.deploy(str(bundled))
        return {"plan": plan, "skill": self.skills.start(
            "geometry", vehicle, {"instruction": params["instruction"]})}

    def skill_stop(self, params: dict) -> dict:
        return self.skills.stop(str(params.get("skill_id", "")))

    def agent_match(self) -> list:
        return match_profiles(
            self.profiles,
            self.telemetry,
            self.config.limits,
            now=self.clock(),
            deployed_skill_ids=[
                item["manifest"]["id"] for item in self.skills.list_skills()
                if item.get("enabled", True)
            ],
            skill_provides=self.skills.deployed_provides(),
        )

    def api_test(self) -> dict:
        return self.api.test_connection()

    def chat_only(self, text: str) -> dict:
        from .agent.chat import general_chat

        return general_chat(self.api, str(text))

    def chat_ask(self, params: dict) -> dict:
        from .agent.basic_motion import parse_basic_motion, is_motion_analogy
        from .agent.orchestrator import classify_intent, classify_preview_command
        from .agent.planner import PlanError

        text = str(params.get("text", ""))
        question = graph_question(text)
        if question is not None:
            selected_skill = params.get("skill_id")
            if selected_skill is not None and not isinstance(selected_skill, str):
                raise ControlError("invalid_request", "skill_id 必须为字符串")
            catalog = self.knowledge_describe({"vehicle": params.get("vehicle")})
            return explain_question(catalog, question, selected_skill)
        vehicle = self._key(params.get("vehicle"))
        session_id = str(params.get("session_id") or "default")
        mode = params.get("mode")
        if mode == "execute" and (fence := re.fullmatch(r"\s*设置围栏\s+(\[.*\])\s*", text)):
            try:
                self.missions.configure_fence(vehicle, session_id, fence[1])
            except ControlError as exc:
                return {"state": "failed", "error": exc.to_dict(), "sent_controls": 0}
            return {"state": "completed", "sent_controls": 0,
                    "message": "围栏已配置到当前会话。请重新提交航线，系统会按新边界生成预览。"}
        requested_sensor = health_query(text)
        if requested_sensor:
            name, sensor_id = requested_sensor
            report = self.sensor_status({"vehicle": vehicle.to_dict(), "sensor_id": sensor_id})
            return {"state": "completed", "intent": "status", "sent_controls": 0,
                    "message": health_message(name, report["inputs"][0]), "sensors": report}
        camera = capture_sensor(text)
        if camera:
            if mode != "execute":
                return {"state": "completed", "sent_controls": 0, "message": "点「执行」提交拍摄任务。"}
            try:
                capture = self.capture_start({"vehicle": vehicle.to_dict(), "session_id": session_id,
                                              "sensor_id": camera})
            except ControlError as exc:
                return {"state": "failed", "task_kind": "capture", "sent_controls": 0, "error": exc.to_dict()}
            return {"state": "completed", "task_kind": "capture", "sent_controls": 0, "capture": capture,
                    "message": "拍摄已提交，等待相机新帧。"}
        if mode != "execute" and text.strip().rstrip("。！？?") in ("任务状态", "查看任务状态", "拍摄状态"):
            mission = self.mission_status(params)
            captures = self.capture_list(params)
            lines = [mission["message"]]
            lines.extend(f"{item['sensor_id']} · {item['state']} · {item['message']}" for item in captures[:5])
            return dict(mission, captures=captures, message="\n".join(lines))
        if mode != "execute" and text.strip().rstrip("。！？?") == "已经完成哪里":
            return self.mission_status(params)
        if mode == "execute" and text.strip().rstrip("。！!") == "暂停任务":
            try:
                return dict(self.missions.pause(vehicle, session_id), state="completed",
                            message="已请求暂停任务，将保留已确认的区域进度。")
            except ControlError as exc:
                return {"state": "failed", "error": exc.to_dict(), "sent_controls": 0}
        if match_front_goal(text) or match_return_land_goal(text) or match_flight_phase(text) or re.match(
            r"\s*(?:先检查状态|继续剩余区域|(?:飞到|前往)\s*P\d|(?:巡检|覆盖)\s*R\d|向(?:机头)?前方飞)",
            text, re.IGNORECASE,
        ):
            try:
                generation = self.control.intent_generation
                plan = self.missions.preview(text, vehicle, session_id)
                if plan is not None:
                    self.missions.prepare_submission(plan, vehicle, session_id)
                    return self._store_mission_preview(plan, vehicle, session_id, generation,
                                                       params.get("_cancel_event"))
            except ControlError as exc:
                return {"state": "failed", "error": exc.to_dict(), "sent_controls": 0}
        explicit_skill = re.fullmatch(r"执行\s*skill\s+([a-z][a-z0-9_]{0,31})(?:\s+(\{.*\}))?",
                                      text.strip(), flags=re.IGNORECASE | re.DOTALL)
        if mode == "execute" and explicit_skill:
            try:
                options = json.loads(explicit_skill[2]) if explicit_skill[2] else {}
                if set(options) - {"parameters", "guards"}:
                    raise ValueError("仅接受 parameters 和 guards")
                started = self.skill_start(dict(options, skill_id=explicit_skill[1].lower(),
                                                vehicle=vehicle.to_dict()))
            except (ValueError, TypeError) as exc:
                return {"state": "failed", "sent_controls": 0,
                        "error": {"code": getattr(exc, "code", "invalid_parameters"), "message": str(exc)}}
            return {"state": "completed", "message": f"已启动 {explicit_skill[1]}。", "skill": started}
        intent = classify_intent(text)
        if mode != "execute" and ("传感器" in text and any(word in text for word in ("列出", "状态", "频率", "数据年龄"))
                                  or "风速" in text and mode == "query"):
            sensors = self.flight_check_run({"vehicle": vehicle.to_dict()})["sensors"]
            lines = []
            for item in sensors["inputs"]:
                rate = f"{item['rate_hz']:g} Hz" if item.get("rate_hz") is not None else "频率未知"
                age = f"{item['age_s']:.2f} 秒" if item["age_s"] is not None else "尚无采样"
                caps = "、".join(item["capabilities"]) or "暂无可用能力"
                lines.append(f"{item['id']} · {item['health']} · {rate} · {age} · {caps}")
            lines.append("风速未知，当前没有风速来源。")
            return {"state": "completed", "intent": "status", "sent_controls": 0,
                    "message": "\n".join(lines), "sensors": sensors}
        # 只读状态请求绕过贯穿动作生命周期的聊天互斥锁。
        if intent == "status":
            return self.agent.ask(text, vehicle)
        if mode == "query":
            if intent == "execute":
                return {"state": "completed", "sent_controls": 0,
                        "message": "这是一条操作指令。要提交该操作，请输入指令后点击「执行」。"}
            return self.chat_only(text)
        if mode == "execute" and self.missions.active:
            return {"state": "failed", "sent_controls": 0,
                    "error": {"code": "flight_resource_busy", "message": "规划任务正占用飞控通道，拍摄和查询仍可提交。"}}
        try:
            analogy = mode == "execute" and intent in ("execute", "ambiguous") and is_motion_analogy(text)
            basic = parse_basic_motion(text, vehicle, self.config.limits) if mode == "execute" and not analogy else None
        except ControlError as exc:
            return {"state": "failed", "error": exc.to_dict(), "sent_controls": 0}
        if mode == "execute" and intent != "execute" and basic is None and not analogy:
            return {"state": "failed", "sent_controls": 0,
                    "error": {"code": "instruction_required",
                              "message": "请输入完整的操作指令，例如「绕个 5 m 半径的圈然后返航」。"}}
        preview_command = classify_preview_command(text)
        if preview_command == "confirm_preview":
            with self._preview_lock:
                candidates = self._ready_previews(session_id, vehicle)
                if candidates:
                    chosen = candidates[-1]
                    return {"state": "confirmation_required", "intent": "execute",
                            "preview_id": chosen["preview_id"], "plan": chosen["plan"],
                            "sent_controls": 0,
                            "message": "请确认执行此预览；确认前不会启动动作。"}
            return {"state": "failed", "sent_controls": 0,
                    "error": {"code": "preview_not_found", "message": "当前会话没有可执行的有效预览"}}
        if preview_command == "cancel_preview":
            with self._preview_lock:
                candidates = self._ready_previews(session_id, vehicle)
                if candidates:
                    chosen = candidates[-1]
                    chosen["state"] = "cancelled"
                    return {"state": "cancelled", "intent": "cancel_preview",
                            "preview_id": chosen["preview_id"], "action_id": None,
                            "sent_controls": 0}
            return {"state": "failed", "sent_controls": 0,
                    "error": {"code": "preview_not_found",
                              "message": "当前会话没有可取消的有效预览"}}
        cancel = params.get("_cancel_event")
        if not isinstance(cancel, threading.Event):
            cancel = threading.Event()
        generation = self.control.intent_generation
        with self._chat_lock:
            if not self._started or generation != self.control.intent_generation:
                return {"state": "cancelled", "sent_controls": 0}
            if analogy:
                return self._execute_motion_analogy(text, vehicle, generation, cancel)
            if basic is not None:
                requests, notes = basic
                result = self._execute_basic_motion(requests, generation, cancel)
                if notes:
                    result["interpretation"] = " ".join(notes)
                return result
            result = self.agent.ask(text, vehicle, cancel_event=cancel,
                                    expected_generation=generation)
            if result.get("state") == "preview" and result.get("plan"):
                # A slow model (or a generation switch during local parsing) must
                # not leave a preview that can be confirmed after its request was
                # cancelled or the target moved to a new control generation.
                if cancel.is_set() or generation != self.control.intent_generation:
                    return {"state": "cancelled", "sent_controls": 0,
                            "message": "请求已取消或控制代次已变化，未保留预览。"}
                preview_id = uuid.uuid4().hex
                now = self.clock()
                preview = {
                    "preview_id": preview_id, "session_id": session_id,
                    "vehicle": vehicle.to_dict(), "plan": result["plan"],
                    "created_at": now, "expires_at": now + self.preview_ttl_s,
                    "generation": generation, "state": "ready",
                }
                if mode == "execute":
                    try:
                        return self._submit_preview(preview, uuid.uuid4().hex, cancel_event=cancel)
                    except (ControlError, PlanError) as exc:
                        return {"state": "failed", "error": exc.to_dict(), "sent_controls": 0}
                with self._preview_lock:
                    if cancel.is_set() or generation != self.control.intent_generation:
                        return {"state": "cancelled", "sent_controls": 0,
                                "message": "请求已取消或控制代次已变化，未保留预览。"}
                    self._previews[preview_id] = preview
                result = dict(result, preview_id=preview_id,
                              expires_in_s=self.preview_ttl_s, state="preview")
            return result

    def _store_mission_preview(self, plan, vehicle, session_id, generation, cancel):
        with self._preview_lock:
            if (not self._started or self.control.intent_generation != generation
                    or (isinstance(cancel, threading.Event) and cancel.is_set())):
                return {"state": "cancelled", "sent_controls": 0}
            preview_id = uuid.uuid4().hex
            now = self.clock()
            self._previews[preview_id] = {
                "preview_id": preview_id, "session_id": session_id, "vehicle": vehicle.to_dict(),
                "plan": plan, "created_at": now, "expires_at": now + self.preview_ttl_s,
                "generation": generation, "state": "ready",
            }
        message = ("确认后会在当前盘旋中搜索标记，识别后交接给精准降落。" if plan.get("orbit_handoff") else
                   "已按当前飞控和传感器生成计划。确认后才会执行。")
        return {"state": "confirmation_required", "intent": "execute",
                "preview_id": preview_id, "plan": plan, "sent_controls": 0,
                "message": message}

    def mission_status(self, params):
        vehicle = self._key(params.get("vehicle"))
        status = self.missions.status(vehicle, str(params.get("session_id") or "default"))
        message = ("当前会话还没有任务。" if not status else
                   f"任务状态 {status['state']}，已确认区域航点 {status['waypoints']} 个。")
        if status:
            current = next((step for step in status["steps"] if step["state"] == "running"), None)
            if current:
                message += f" 当前阶段为「{current.get('phase') or current['skill_id']}」。"
                observer = current.get("marker_search")
                if observer:
                    detail = "正在搜索" if observer["state"] == "searching" else "已识别，等待飞控交接"
                    message += f" ArUco {observer['target_id']} {detail}。"
            condition = status.get("condition") or {}
            outcome = status.get("result") or {}
            error = status.get("error") or outcome.get("error") or {}
            details = error.get("message") or (condition.get("message") if status["state"] in ("waiting", "paused") else None)
            if details:
                message += f" {details}"
            checkpoint = next((step.get("checkpoint", {}) for step in status["steps"]
                               if step["skill_id"] == "area_survey"), {})
            last = checkpoint.get("last_waypoint_ned")
            following = checkpoint.get("next_waypoint_ned")
            if last:
                message += f"上一个已确认航点 NED {list(last)} 米。"
            if following:
                message += f"下一个未完成航点 NED {list(following)} 米。"
        return {"state": "completed", "intent": "status", "mission": status,
                "message": message, "sent_controls": 0}

    def capture_start(self, params):
        vehicle = self._key(params.get("vehicle"))
        return self.captures.start(vehicle, str(params.get("session_id") or "default"),
                                   params.get("sensor_id", "front_rgb"),
                                   wait_s=params.get("wait_s", 8), calibration_id=params.get("calibration_id", ""))

    def capture_list(self, params):
        return self.captures.list(self._key(params.get("vehicle")), str(params.get("session_id") or "default"))

    def _execute_motion_analogy(self, text, vehicle, generation, cancel):
        from .agent.basic_motion import (
            estimated_speed_request, interpret_motion_analogy, vertical_position_request,
        )
        from .agent.planner import PlanError

        limits = self.config.limits
        interpretation = ""
        try:
            estimate = interpret_motion_analogy(self.api, text)
            if cancel.is_set() or generation != self.control.intent_generation:
                return {"state": "cancelled", "sent_controls": 0}
            kind = estimate["kind"]
            if kind == "unclear":
                return {"state": "completed", "sent_controls": 0,
                        "message": "暂时无法从这个类比估出单一目标。请补充目标高度或速度。"}
            value = estimate["value"]
            if kind == "speed":
                interpretation = f"按类比估算，目标速度约为 {value:g} 米/秒。"
                if value > limits.max_speed_mps:
                    raise ControlError("speed_limit", f"估算速度超过 {limits.max_speed_mps:g} 米/秒的控制上限。")
                direction, duration = estimate["direction"], estimate["duration_s"]
                if direction is None or duration is None:
                    missing = "飞行方向和持续时间" if direction is None and duration is None else (
                        "飞行方向" if direction is None else "持续时间")
                    return {"state": "completed", "sent_controls": 0, "interpretation": interpretation,
                            "message": f"请带上{missing}重新提交这条指令。"}
                request = estimated_speed_request(vehicle, value, direction, duration)
            else:
                interpretation = f"按类比估算，目标本地相对高度约为 {value:g} 米。"
                if value > 25:
                    raise ControlError("invalid_altitude", "估算高度超过本地相对高度 25 米的上限。")
                now = self.clock()
                snap = self.telemetry.snapshot(vehicle, now=now)
                if (snap is None or not snap.heartbeat_fresh(now, limits.heartbeat_stale_s)
                        or not snap.field_fresh(snap.position_ned, now, limits.stale_control_s)):
                    raise ControlError("stale_telemetry", "需要新鲜的飞控心跳和本地位置才能换算目标高度。")
                down = -value - snap.position_ned.value[2]
                if abs(down) < 0.5:
                    return {"state": "completed", "sent_controls": 0, "interpretation": interpretation,
                            "message": "当前高度已在目标高度 0.5 米以内。"}
                request = vertical_position_request(vehicle, down, limits)
            result = self._execute_basic_motion([request], generation, cancel)
        except (ApiError, ControlError, PlanError) as exc:
            result = {"state": "failed", "sent_controls": 0, "error": exc.to_dict()}
        if interpretation:
            result["interpretation"] = interpretation
        return result

    def _execute_basic_motion(self, requests, generation, cancel):
        steps = []
        conditional_land = requests[0].kind == "land"
        conditional_arm = requests[0].kind == "arm"
        try:
            if not conditional_land and not conditional_arm:
                for request in requests:
                    self.control.preflight(request)
            for request in requests:
                if cancel.is_set() or generation != self.control.intent_generation:
                    return {"state": "cancelled", "steps": steps, "sent_controls": len(steps)}
                if conditional_arm and request.kind == "arm":
                    now = self.clock()
                    snap = self.telemetry.snapshot(request.vehicle, now=now)
                    if snap is None or not snap.heartbeat_fresh(now, self.config.limits.heartbeat_stale_s):
                        raise ControlError("stale_telemetry", "需要新鲜的飞控心跳来判断解锁状态")
                    if snap.armed:
                        continue
                if conditional_land:
                    now = self.clock()
                    snap = self.telemetry.snapshot(request.vehicle, now=now)
                    if (snap is None or not snap.heartbeat_fresh(now, self.config.limits.heartbeat_stale_s)
                            or not snap.field_fresh(snap.landed_state, now, 3.0)):
                        raise ControlError("stale_telemetry", "需要新鲜的飞控心跳和落地状态")
                    landed = snap.landed_state.value
                    if request.kind == "land" and landed == "ON_GROUND":
                        continue
                    if request.kind == "land" and landed != "IN_AIR":
                        raise ControlError("unknown_landed_state", "当前未确认在空中或已落地")
                    if request.kind == "disarm":
                        if landed != "ON_GROUND":
                            raise ControlError("not_on_ground", "确认落地后才能上锁")
                        if not snap.armed:
                            continue
                action = self.control.submit(request, expected_generation=generation, cancel_event=cancel,
                                             require_on_ground=(conditional_arm and request.kind == "arm")
                                             or (conditional_land and request.kind == "disarm"))
                result = self.agent._wait(action.action_id, max(45.0, (request.duration_s or 0) + 15), cancel)
                steps.append(result)
                if result.get("state") != "completed":
                    if result.get("state") in ("cancelled", "preempted"):
                        return {"state": "cancelled", "steps": steps, "sent_controls": len(steps)}
                    raise ControlError(result.get("reason_code") or "action_failed",
                                       result.get("message") or "动作未完成")
        except ControlError as exc:
            return {"state": "failed", "error": exc.to_dict(), "steps": steps, "sent_controls": len(steps)}
        message = "动作序列已完成。"
        if conditional_land:
            message = "已确认落地并上锁。"
        elif conditional_arm:
            message = f"已确认起飞，目标高度 {requests[-1].altitude_m:g} 米。"
        return {"state": "completed", "steps": steps, "sent_controls": len(steps), "message": message}

    def _ready_previews(self, session_id: str, vehicle: VehicleKey) -> list:
        """Return only current, unexpired previews for one session and target."""
        now = self.clock()
        generation = self.control.intent_generation
        candidates = []
        for preview in self._previews.values():
            if preview["state"] != "ready":
                continue
            if now > preview["expires_at"]:
                preview["state"] = "expired"
                continue
            if preview["generation"] != generation:
                preview["state"] = "stale"
                continue
            if preview["session_id"] == session_id and preview["vehicle"] == vehicle.to_dict():
                candidates.append(preview)
        return candidates

    def preview_status(self, params: dict) -> dict:
        preview_id = str(params.get("preview_id", ""))
        with self._preview_lock:
            preview = self._previews.get(preview_id)
            if preview is None:
                return {"state": "not_found", "preview_id": preview_id}
            if params.get("session_id", "default") != preview["session_id"]:
                raise ControlError("preview_session_mismatch", "预览属于另一个会话")
            return {"preview_id": preview_id, "state": preview["state"],
                    "vehicle": preview["vehicle"], "plan": preview["plan"],
                    "expires_at": preview["expires_at"],
                    "request_id": preview.get("request_id"),
                    "result": preview.get("result")}

    def cancel_preview(self, params: dict) -> dict:
        preview_id = str(params.get("preview_id", ""))
        with self._preview_lock:
            preview = self._previews.get(preview_id)
            if preview is None:
                return {"preview_id": preview_id, "state": "not_found"}
            if params.get("session_id", "default") != preview["session_id"]:
                raise ControlError("preview_session_mismatch", "预览属于另一个会话")
            if preview["state"] == "ready":
                preview["state"] = "cancelled"
            return {"preview_id": preview_id, "state": preview["state"],
                    "action_id": None}

    def confirm_preview(self, params: dict) -> dict:
        preview_id = str(params.get("preview_id", ""))
        session_id = str(params.get("session_id") or "default")
        request_id = str(params.get("request_id", ""))
        if not request_id:
            raise ControlError("invalid_request", "确认请求必须包含 request_id")
        with self._preview_lock:
            previous = self._preview_requests.get(request_id)
            if previous is not None:
                # Validate the caller's session before revealing an idempotent
                # response, and bind each request id to both preview and session.
                if previous.get("session_id") != session_id:
                    raise ControlError("preview_session_mismatch", "预览属于另一个会话")
                if previous.get("preview_id") != preview_id:
                    raise ControlError("request_id_conflict", "request_id 已绑定到其他预览")
                return dict(previous.get("response") or {
                    "state": previous.get("state", "submitting"),
                    "preview_id": preview_id, "request_id": request_id,
                })
            preview = self._previews.get(preview_id)
            if preview is None:
                raise ControlError("preview_not_found", "预览不存在")
            if session_id != preview["session_id"]:
                raise ControlError("preview_session_mismatch", "预览属于另一个会话")
            if preview["state"] != "ready":
                raise ControlError("preview_not_ready", f"预览状态为 {preview['state']}，无法提交")
            selected = params.get("vehicle")
            if preview["plan"].get("kind") == "profile_mission" and selected is None:
                raise ControlError("target_required", "确认任务须提供当前选中飞控")
            if selected is not None and self._key(selected).to_dict() != preview["vehicle"]:
                preview["state"] = "stale"
                raise ControlError("target_mismatch", "已切换飞控，请重新预览")
            if self.clock() > preview["expires_at"]:
                preview["state"] = "expired"
                raise ControlError("preview_expired", "预览已过期，请重新预览")
            if self.control.intent_generation != preview["generation"]:
                preview["state"] = "stale"
                raise ControlError("preview_generation_changed", "控制代次已变化，请重新预览")
            preview["state"] = "submitting"
            preview["request_id"] = request_id
            self._preview_requests[request_id] = {
                "state": "submitting", "preview_id": preview_id,
                "request_id": request_id, "session_id": session_id,
                "response": {"state": "submitting", "preview_id": preview_id,
                             "request_id": request_id},
            }

        try:
            cancel = params.get("_cancel_event")
            if isinstance(cancel, threading.Event):
                result = self._submit_preview(preview, request_id, cancel_event=cancel)
            else:
                result = self._submit_preview(preview, request_id)
            if preview["plan"].get("schema_version") == 2 and result.get("state") == "completed":
                result["flight_completed"] = True
            result = dict(result, preview_id=preview_id, request_id=request_id)
            with self._preview_lock:
                preview["state"] = "submitted" if result.get("state") not in ("failed", "cancelled") else "failed"
                preview["result"] = result
                self._preview_requests[request_id] = {
                    "state": preview["state"], "preview_id": preview_id,
                    "request_id": request_id, "session_id": session_id,
                    "response": result,
                }
            return result
        except Exception as exc:
            with self._preview_lock:
                preview["state"] = "failed"
                result = {"state": "failed", "preview_id": preview_id,
                          "request_id": request_id,
                          "error": getattr(exc, "to_dict", lambda: {"code": "submit_failed", "message": str(exc)})()}
                preview["result"] = result
                self._preview_requests[request_id] = {
                    "state": "failed", "preview_id": preview_id,
                    "request_id": request_id, "session_id": session_id,
                    "response": result,
                }
            return result

    def _submit_preview(self, preview: dict, request_id: str,
                        cancel_event: Optional[threading.Event] = None) -> dict:
        plan = preview["plan"]
        vehicle = self._key(preview["vehicle"])
        if self.control.intent_generation != preview["generation"]:
            raise ControlError("preview_generation_changed", "控制代次已变化")
        if cancel_event is not None and cancel_event.is_set():
            return {"state": "cancelled", "sent_controls": 0}
        if plan.get("kind") == "profile_mission":
            return self.missions.start(plan, vehicle, preview["generation"],
                                       cancel_event or threading.Event(), preview["session_id"])
        if plan.get("kind") == "geometry":
            if cancel_event is not None:
                return self.agent._run_geometry(
                    plan["geometry"], vehicle, self.telemetry.snapshot(vehicle),
                    preview["generation"], cancel_event, plan["instruction"],
                )
            data = plan["geometry"]["intent"]
            req = ControlRequest.from_dict(dict(data, request_id=request_id),
                                           default_source="ai", vehicle=vehicle)
            self.control.preflight(req)
            status = self.skills.status("geometry")
            if status.get("error") == "not_found":
                bundled = Path(__file__).resolve().parent.parent / "examples" / "skills" / "geometry"
                self.skills.deploy(str(bundled))
            if not self.skills.status("geometry").get("enabled", False):
                raise ControlError("skill_disabled", "geometry Skill 未启用")
            return self.skills.start("geometry", vehicle,
                                     {"instruction": plan.get("instruction", "")})
        if plan.get("kind") == "qgc_ops":
            operations = plan.get("operations") or []
            if len(operations) != 1:
                from .agent.mission import catalog_from_manager, make_mission
                # 确认必须执行预览时已校验并展示的步骤。重新拆分原始自然语言
                # 会让“解锁后起飞”再次退化成单步 takeoff。
                calls = [(
                    "qgc_ops", {"instruction": _qgc_instruction_for_operation(operation)}
                ) for operation in operations]
                mission = make_mission(
                    vehicle,
                    calls,
                    catalog_from_manager(self.skills), self.config.limits.max_plan_steps)
                for operation, step in zip(operations, mission.steps):
                    if operation.get("kind") == "takeoff" and "armed" not in step.preconditions:
                        step.preconditions.append("armed")
                return self.agent._run_mission(
                    mission, catalog_from_manager(self.skills), vehicle,
                    preview["generation"], cancel_event or threading.Event())
            data = dict(operations[0])
            data.pop("operation", None)
            if "flight_altitude_m" in data:
                data["altitude_m"] = data.pop("flight_altitude_m")
            instruction = _qgc_instruction_for_operation(operations[0])
            # The UI confirm path must wait for the command result and stop the
            # one-shot qgc_ops worker, just like natural-language execution.
            # Returning immediately after Skill.start left qgc_ops marked as
            # running after its command completed, blocking the next operation.
            return self.agent._run_qgc_operation(
                data, vehicle, self.telemetry.snapshot(vehicle),
                preview["generation"], cancel_event, instruction,
            )
        steps = plan.get("steps") or []
        if plan.get("schema_version") == 1:
            if len(steps) != 1:
                raise ControlError("multi_step_confirmation_unsupported", "多步骤模型计划暂不支持单次确认提交")
            req = ControlRequest.from_dict(dict(steps[0], request_id=request_id),
                                           default_source="ai", vehicle=vehicle)
            self.control.preflight(req)
            return self.control.submit(req, expected_generation=preview["generation"]).to_dict()
        if plan.get("schema_version") == 2:
            from .agent.mission import catalog_from_manager, parse_mission
            catalog = catalog_from_manager(self.skills)
            mission_data = {key: value for key, value in plan.items() if key != "total_duration_s"}
            mission_data["steps"] = [
                {key: value for key, value in step.items() if key not in ("preconditions", "completion")}
                for step in steps
            ]
            mission = parse_mission(mission_data, vehicle, catalog, self.config.limits.max_plan_steps)
            current = self.telemetry.snapshot(vehicle, now=self.clock())
            if current is None or not current.heartbeat_fresh(
                    self.clock(), self.config.limits.heartbeat_stale_s):
                raise ControlError("stale_telemetry", "确认前目标遥测已过期")
            available = set(current.capabilities(
                self.clock(), self.config.limits.stale_control_s,
                self.config.limits.heartbeat_stale_s))
            from .agent.mission import missing_static_capabilities
            missing = missing_static_capabilities(mission, catalog, available)
            if missing:
                raise ControlError("capability_missing", "确认前能力校验失败：" + ", ".join(missing))
            return self.agent._run_mission(
                mission, catalog, vehicle, preview["generation"], cancel_event or threading.Event())
        raise ControlError("invalid_preview", "预览计划类型不支持提交")


    def dispatch(self, method: str, params: dict):
        table = {
            "status": lambda: self.status(),
            "vehicle.list": self.vehicle_list,
            "vehicle.status": lambda: self.vehicle_status(params.get("vehicle")),
            "control.submit": lambda: self.submit_control(params),
            "control.status": lambda: self.control.status(params.get("action_id")),
            "control.cancel": lambda: self.cancel_control(params),
            "control.stop": lambda: self.stop_control(params),
            "control.land": lambda: self.land(params),
            "skill.list": self.skill_list,
            "flight_check.describe": self.flight_check_describe,
            "flight_check.run": lambda: self.flight_check_run(params),
            "knowledge.catalog": lambda: self.knowledge_describe({})["definitions"],
            "knowledge.explain": lambda: self.knowledge_explain(params),
            "knowledge.describe": lambda: self.knowledge_describe(params),
            "sensor.status": lambda: self.sensor_status(params),
            "sensor.ingest": lambda: self.sensor_ingest(params),
            "skill.start": lambda: self.skill_start(params),
            "skill.stop": lambda: self.skill_stop(params),
            "mission.status": lambda: self.mission_status(params),
            "mission.pause": lambda: self.missions.pause(
                self._key(params.get("vehicle")), str(params.get("session_id") or "default")),
            "capture.start": lambda: self.capture_start(params),
            "capture.list": lambda: self.capture_list(params),
            "capture.cancel": lambda: self.captures.cancel(
                self._key(params.get("vehicle")), str(params.get("session_id") or "default"),
                str(params.get("capture_id") or "")),
            "geometry.plan": lambda: self.geometry_plan(params),
            "geometry.start": lambda: self.geometry_start(params),
            "agent.match": self.agent_match,
            "agent.intent": lambda: describe_intent(params.get("text")),
            "condition.evaluate": lambda: describe_condition(params),
            "api.test": self.api_test,
            "chat.ask": lambda: self.chat_ask(params),
            "preview.status": lambda: self.preview_status(params),
            "preview.confirm": lambda: self.confirm_preview(params),
            "preview.cancel": lambda: self.cancel_preview(params),
            "events.recent": lambda: self.recent_events(int(params.get("limit", 50))),
            "config.get": lambda: redacted_config(self.config),
        }
        if method not in table:
            raise ControlError("unknown_method", f"未知方法：{method}")
        return table[method]()


def _qgc_instruction_for_operation(operation: dict) -> str:
    """把已校验的 QGC 操作还原成 qgc_ops Skill 接受的单步指令。"""
    kind = str(operation.get("kind", ""))
    if kind == "arm":
        return "解锁"
    if kind == "disarm":
        return "上锁"
    if kind == "takeoff":
        altitude = operation.get("flight_altitude_m", 5.0)
        return f"起飞 {altitude}m"
    if kind == "land":
        return "降落"
    if kind == "rtl":
        return "返航"
    if kind == "goto":
        return "飞到 {latitude_deg},{longitude_deg},{altitude_m}m".format(**operation)
    raise ControlError("invalid_preview", f"预览包含未知 QGC 操作：{kind or 'unknown'}")
