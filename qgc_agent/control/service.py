"""统一运动控制服务：单调度器、租约、ACK、超时与 QGC 抢占。

所有运动（界面、AI、Skill、MCP）都通过本服务提交；发送循环只有这一份。
- 有界：速度/加速度/保持都带 duration；
- 目标与状态：提交和每个 tick 都检查心跳/位置新鲜度；
- 进入 OFFBOARD：预发送中性 setpoint → 请求模式 → ACK/心跳确认；
- QGC 最高优先：观察到 QGC 控制类报文时，在原包 ACCEPT 之前递增 epoch、
  撤销租约，之后不再发送任何 Agent setpoint（不做“零速度补偿”）；
- 退出：中性流 + HOLD 模式确认；未确认返回 stop_unconfirmed；
- 失联/取消/失败都不遗留持续发送任务。
"""

from __future__ import annotations

import math
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional
from ..algorithms.tracking import arrival_speed, pursuit_target
from ..algorithms.trajectory_quality import corner_speed, summarize_trajectory

from ..config import ControlLimits
from qgc_agent.protocol.events import PacketEvent
from qgc_agent.perception.telemetry import TelemetryStore, VehicleKey, VehicleSnapshot
from . import mavlink
from .types import ActionResult, ControlError, ControlRequest

EventFn = Callable[[str, dict], None]
_COMMAND_KINDS = {"land", "takeoff", "rtl", "goto", "arm", "disarm"}


@dataclass
class _Active:
    request: ControlRequest
    result: ActionResult
    epoch: int
    state: str = "prestream"
    state_since: float = 0.0
    last_send: float = -1e9
    sent_mode: bool = False
    mode_ack: Optional[int] = None
    mode_ack_command: Optional[int] = None
    cancel_requested: bool = False
    stop_since: float = 0.0
    stop_mode_sent: bool = False
    land_deadline: float = 0.0
    lease: dict = field(default_factory=dict)
    ack_since: float = 0.0
    path_origin: Optional[tuple] = None
    path_index: int = 0
    last_velocity_cmd: tuple = (0.0, 0.0, 0.0)
    last_velocity_time: float = 0.0
    path_settle_since: float = 0.0
    stop_failure_code: str = ""
    guard: Optional[Callable] = None


class ControlService:
    def __init__(
        self,
        relay,
        telemetry: TelemetryStore,
        limits: ControlLimits,
        clock: Callable[[], float] = time.monotonic,
        on_event: Optional[EventFn] = None,
        auto_thread: bool = True,
    ) -> None:
        self.relay = relay
        self.telemetry = telemetry
        self.limits = limits
        self.clock = clock
        self.on_event = on_event or (lambda kind, payload: None)
        self._lock = threading.RLock()
        self._active: Optional[_Active] = None
        self._results: Dict[str, ActionResult] = {}
        self._recent: List[str] = []
        self._epoch = 0
        self.intent_generation = 0
        self._stopping = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._auto_thread = auto_thread
        self._closed = False
        self._listeners_attached = True
        self._lifecycle_lock = threading.RLock()
        self._t0 = clock()

        self.telemetry.add_ack_listener(self._on_ack)
        self.relay.observe(self.notify_link_event)

    # ------------------------------------------------------------------ 生命周期
    def start(self) -> None:
        with self._lifecycle_lock, self._lock:
            self._closed = False
            if not self._listeners_attached:
                self.telemetry.add_ack_listener(self._on_ack)
                self.relay.observe(self.notify_link_event)
                self._listeners_attached = True
            self._start_thread()

    def _start_thread(self) -> None:
        if not self._auto_thread or (self._thread is not None and self._thread.is_alive()):
            return
        self._stopping.clear()
        self._thread = threading.Thread(target=self._run, name="qgc-control", daemon=True)
        self._thread.start()

    def shutdown(self) -> None:
        with self._lifecycle_lock:
            with self._lock:
                self._closed = True
                self.cancel()  # Invalidate pending plans even when no action exists.
            if self._auto_thread:
                deadline = time.monotonic() + 2.2
                while self._active is not None and time.monotonic() < deadline:
                    time.sleep(.02)
            self._stopping.set()
            with self._lock:
                active = self._active
                if active is not None:
                    self._epoch += 1
                    self._finish(active, "failed", "service_stopped", "控制服务已停止")
            thread = self._thread
            if thread is not None:
                thread.join(timeout=1.5)
                if thread.is_alive():
                    raise RuntimeError("控制线程未停止")
            self._thread = None
            if self._listeners_attached:
                self.telemetry.remove_ack_listener(self._on_ack)
                self.relay.remove_observer(self.notify_link_event)
                self._listeners_attached = False

    def _run(self) -> None:
        interval = max(0.005, 0.5 / max(1.0, self.limits.send_hz))
        while not self._stopping.is_set():
            try:
                self._tick(self.clock())
            except Exception as exc:  # noqa: BLE001
                self.on_event("control_error", {"message": str(exc)})
            self._stopping.wait(interval)

    # ------------------------------------------------------------------ 提交
    def preflight(self, request: ControlRequest) -> None:
        """只读校验；提交时仍会重新校验，防止遥测/控制权竞态。"""
        request.validate(self.limits)
        now = self.clock()
        with self._lock:
            if self._closed:
                raise ControlError("service_stopped", "控制服务已停止")
            if self._active is not None:
                raise ControlError("control_busy", "已有动作在执行或退出")
            self._validate_target(request, self.telemetry.snapshot(request.vehicle, now=now), now)

    def submit(self, request: ControlRequest, *, expected_generation: Optional[int] = None,
               cancel_event: Optional[threading.Event] = None,
               require_on_ground: bool = False, guard=None) -> ActionResult:
        now = self.clock()
        request.validate(self.limits)
        with self._lock:
            if self._closed:
                raise ControlError("service_stopped", "控制服务已停止")
            if ((expected_generation is not None and expected_generation != self.intent_generation)
                    or (cancel_event is not None and cancel_event.is_set())):
                raise ControlError("intent_cancelled", "控制意图已取消或被抢占")
            if self._active is not None:
                raise ControlError("control_busy", "已有动作在执行或退出，请先取消")
            snap = self.telemetry.snapshot(request.vehicle, now=now)
            self._validate_target(request, snap, now)
            if guard:
                if request.kind not in ("trajectory", "land"):
                    raise ControlError("unsupported_guard_motion", "护航仅支持本地轨迹与降落交接")
                guard(snap, request, now, None)
            if require_on_ground and (not snap.field_fresh(snap.landed_state, now, 3.0)
                                      or snap.landed_state.value != "ON_GROUND"):
                raise ControlError("not_on_ground", "提交前未确认飞行器处于地面")
            action_id = uuid.uuid4().hex
            try:
                lease = self.relay.acquire_lease(request.vehicle.to_dict(), action_id)
            except Exception as exc:
                raise ControlError('helper_unavailable', f'控制租约获取失败：{exc}') from exc
            result = ActionResult(
                action_id=action_id,
                request_id=request.request_id,
                source=request.source,
                vehicle=request.vehicle.to_dict(),
                kind=request.kind,
                state="queued",
                started_monotonic=now,
                capabilities=snap.capabilities(
                    now, self.limits.stale_control_s, self.limits.heartbeat_stale_s
                ) if snap else [],
                mode=snap.mode if snap else "",
            )
            self._results[action_id] = result
            self._recent.append(action_id)
            if len(self._recent) > 200:
                old = self._recent.pop(0)
                self._results.pop(old, None)
            self._epoch += 1
            epoch = self._epoch
            active = _Active(request=request, result=result, epoch=epoch, state_since=now,
                             lease=lease, ack_since=now, guard=guard)
            if request.kind in _COMMAND_KINDS:
                message, command_id = self._command_message(request, snap)
                active.state = "active"
                active.land_deadline = now + 30.0
                active.result.state = "active"
                active.result.ack_command = command_id
                self._active = active
                self.on_event("control_command", {
                    "kind": request.kind, "command": command_id,
                    "action_id": result.action_id,
                })
                if not self._send_message(active, message, now):
                    # 注入失败已在 _finish 中结束动作；不要再复活。
                    return active.result
                active.last_send = now
            else:
                active.result.state = "prestream"
                self._active = active
            self.on_event("control_submitted", result.to_dict())
            self._start_thread()
        return result

    @staticmethod
    def _command_message(request: ControlRequest, snap: Optional[VehicleSnapshot] = None):
        if request.kind == "land":
            return mavlink.land_command(), mavlink.MAV_CMD_NAV_LAND
        if request.kind == "arm":
            return mavlink.arm_command(True), mavlink.MAV_CMD_COMPONENT_ARM_DISARM
        if request.kind == "disarm":
            return mavlink.arm_command(False), mavlink.MAV_CMD_COMPONENT_ARM_DISARM
        if request.kind == "takeoff":
            relative = float(request.altitude_m or 5.0)
            absolute = relative
            if (snap is not None and snap.field_fresh(snap.global_position, time.monotonic(), 3.0)
                    and isinstance(snap.global_position.value, dict)
                    and snap.global_position.value.get("alt_m") is not None):
                absolute = float(snap.global_position.value["alt_m"]) + relative
            return (mavlink.takeoff_command(absolute), mavlink.MAV_CMD_NAV_TAKEOFF)
        if request.kind == "rtl":
            return mavlink.rtl_command(), mavlink.MAV_CMD_NAV_RETURN_TO_LAUNCH
        if request.kind == "goto":
            return (mavlink.goto_command(float(request.latitude_deg),
                                         float(request.longitude_deg),
                                         float(request.altitude_m or 10.0)),
                    mavlink.MAV_CMD_DO_REPOSITION)
        raise ControlError("invalid_request", f"未知命令动作：{request.kind}")

    def _validate_target(
        self, request: ControlRequest, snap: Optional[VehicleSnapshot], now: float
    ) -> None:
        if snap is None:
            raise ControlError("target_not_found", "没有找到目标飞行器")
        if not snap.heartbeat_fresh(now, self.limits.heartbeat_stale_s):
            raise ControlError("stale_telemetry", "目标心跳已过期")
        if snap.signed_seen:
            raise ControlError('capability_missing', '签名链路不支持主动控制')
        if request.kind == "land":
            return
        if request.kind == "arm":
            if snap.armed:
                raise ControlError("already_armed", "目标已经解锁")
            return
        if request.kind == "disarm":
            if not snap.armed:
                raise ControlError("already_disarmed", "目标已经上锁")
            return
        if request.kind == "takeoff":
            if snap.vehicle_type not in (2, 4, 13, 14, 15, 29):
                raise ControlError("capability_missing", "起飞仅对已验证的多旋翼机型开放")
            if not snap.armed:
                raise ControlError("not_armed", "目标未解锁；请先在 QGC 解锁")
            if (snap.field_fresh(snap.landed_state, now, 3.0)
                    and snap.landed_state.value == "IN_AIR"):
                raise ControlError("already_airborne", "目标已在空中，无需起飞")
            return
        if request.kind == "rtl":
            if not snap.armed:
                raise ControlError("not_armed", "目标未解锁，无法返航")
            return
        if request.kind == "goto":
            if snap.vehicle_type not in (2, 4, 13, 14, 15, 29):
                raise ControlError("capability_missing", "goto 仅对已验证的多旋翼机型开放")
            if not snap.armed:
                raise ControlError("not_armed", "目标未解锁")
            if (not snap.field_fresh(snap.landed_state, now, 3.0)
                    or snap.landed_state.value != "IN_AIR"):
                raise ControlError("not_airborne", "需要新鲜 IN_AIR 状态")
            if not snap.field_fresh(snap.global_position, now, 3.0):
                raise ControlError("stale_telemetry", "全球位置/GPS 信息过期")
            return
        if snap.vehicle_type not in (2, 4, 13, 14, 15, 29):
            raise ControlError("capability_missing", "仅对已验证的多旋翼机型开放运动控制")
        caps = snap.capabilities(now, self.limits.stale_control_s, self.limits.heartbeat_stale_s)
        needed = "control.acceleration" if request.kind == "acceleration" else "control.velocity"
        if needed not in caps:
            if not snap.field_fresh(snap.position_ned, now, self.limits.stale_control_s):
                raise ControlError("stale_telemetry", "本地位置估计过期")
            raise ControlError("capability_missing", f"目标缺少能力 {needed}")
        if not snap.armed:
            raise ControlError("not_armed", "目标未解锁；首版不自动解锁/起飞")
        if (not snap.field_fresh(snap.landed_state, now, 3.0) or
                snap.landed_state.value != 'IN_AIR'):
            raise ControlError('not_airborne', '需要新鲜 IN_AIR 状态；首版不自动起飞')
        if snap.mode == "OFFBOARD":
            raise ControlError("control_busy", "目标已处于 OFFBOARD 且不属于本 Agent")

    # ------------------------------------------------------------------ 取消/抢占
    def stop_for_handoff(self, action_id, expected_generation):
        """Stop one trajectory without invalidating the confirmed mission that owns it."""
        with self._lock:
            if self.intent_generation != expected_generation:
                raise ControlError("intent_cancelled", "任务已取消或被接管")
            active = self._active
            if active is None:
                return
            if active.result.action_id != action_id or active.request.kind != "trajectory":
                raise ControlError("handoff_conflict", "待交接的轨迹已变更")
            if active.state != "stopping":
                snap = self.telemetry.snapshot(active.request.vehicle, now=self.clock())
                if active.state != "active" or snap is None or snap.mode != "OFFBOARD":
                    raise ControlError("handoff_conflict", "盘旋已失去飞控通道，不能交接给降落")
                active.cancel_requested = True
                active.result.reason_code = "skill_handoff"
                self._begin_stop(active, self.clock())

    def cancel(self, action_id: Optional[str] = None) -> dict:
        with self._lock:
            self.intent_generation += 1
            active = self._active
            if active is None:
                return {"ok": False, "reason_code": "no_active_action"}
            if action_id is not None and active.result.action_id != action_id:
                return {"ok": False, "reason_code": "action_mismatch"}
            active.cancel_requested = True
            if active.request.kind in _COMMAND_KINDS:
                self._finish(
                    active, "cancelled", "cancelled",
                    f"{active.request.kind} 监控已取消（命令可能已发出）",
                )
                return {"ok": True, "action": active.result.to_dict()}
            if active.state not in ("stopping",):
                active.state = "stopping"
                active.stop_since = self.clock()
                active.last_send = -1e9
                active.result.state = "stopping"
                active.result.reason_code = "cancelled"
            self.on_event("control_cancel", active.result.to_dict())
            return {"ok": True, "action": active.result.to_dict()}

    def stop(self, vehicle: Optional[VehicleKey] = None) -> dict:
        with self._lock:
            active = self._active
            if active is not None and vehicle is not None and active.request.vehicle != vehicle:
                return {"ok": False, "reason_code": "action_mismatch"}
        return self.cancel()

    def preempt(self, reason: str = "qgc_preempted") -> None:
        with self._lock:
            self.intent_generation += 1
            active = self._active
            if active is None:
                return
            self._epoch += 1
            self._finish(active, "preempted", reason, f"被 QGC 抢占：{reason}")

    def notify_link_event(self, event: PacketEvent) -> None:
        """由 Relay 在 ACCEPT 前同步调用；必须快速返回。"""
        if not event.from_qgc:
            return
        with self._lock:
            target = self._active.request.vehicle.sysid if self._active else None
        reason = mavlink.classify_qgc_preemption(event.raw, target)
        if reason:
            self.preempt("qgc_preempted")

    # ------------------------------------------------------------------ ACK
    def _on_ack(self, key: VehicleKey, command: int, result: int, now: float) -> None:
        with self._lock:
            active = self._active
            if active is None or active.request.vehicle != key:
                return
            if now < active.ack_since:
                return
            if getattr(active.result, "ack_command", None) is not None:
                if command == active.result.ack_command:
                    active.result.ack_result = result
                    self.on_event("control_ack", {
                        "command": command, "result": result,
                        "action_id": active.result.action_id,
                    })
            if active.state == "entering" and command == mavlink.MAV_CMD_DO_SET_MODE:
                active.mode_ack = result
                active.result.ack_command = command
                active.result.ack_result = result

    # ------------------------------------------------------------------ tick
    def _tick(self, now: float) -> None:
        with self._lock:
            active = self._active
            if active is None:
                return
            if (active.cancel_requested and active.state != "stopping"
                    and active.request.kind not in _COMMAND_KINDS):
                active.state = "stopping"
                active.stop_since = now
                active.last_send = -1e9
                active.result.state = "stopping"

            snap = self.telemetry.snapshot(active.request.vehicle, now=now)
            if snap is None or not snap.heartbeat_fresh(now, self.limits.heartbeat_stale_s):
                active.result.mode = snap.mode if snap else ""
                self._finish(active, "failed", "stale_telemetry", "链路/心跳丢失，已停止发送")
                return
            active.result.mode = snap.mode

            if active.request.kind in _COMMAND_KINDS:
                if active.request.kind == "land":
                    self._tick_land(active, snap, now)
                else:
                    self._tick_command(active, snap, now)
                return

            if active.request.kind != 'land':
                if (not snap.field_fresh(snap.position_ned, now, self.limits.stale_control_s) or
                        not snap.field_fresh(snap.velocity_ned, now, self.limits.stale_control_s) or
                        snap.signed_seen or not snap.armed):
                    self._finish(active, 'failed', 'stale_telemetry', '控制状态失效，已停止发送')
                    return
                if active.last_send > -1e8 and now - active.last_send > .25:
                    self._finish(active, 'failed', 'scheduler_timeout', '发送调度超时，禁止补发旧动作')
                    return
                if active.state == 'active' and snap.mode != 'OFFBOARD':
                    self._finish(active, 'preempted', 'mode_changed', '飞控已退出 OFFBOARD')
                    return

            if (active.guard and active.state in ("prestream", "entering")
                    and not self._check_guard(active, snap, now, None)):
                return
            if active.state == "prestream":
                self._send_neutral(active, now)
                if self._active is not active:
                    return
                if now - active.state_since >= self.limits.prestream_s:
                    if not self._send_mode(active, mavlink.request_offboard(), now):
                        return
                    active.state = "entering"
                    active.state_since = now
                    active.sent_mode = True
                    active.result.state = "entering"
            elif active.state == "entering":
                self._send_neutral(active, now)
                if self._active is not active:
                    return
                if active.mode_ack is not None and active.mode_ack != mavlink.MAV_RESULT_ACCEPTED:
                    self._finish(
                        active, "failed", "mode_rejected",
                        f"飞控拒绝 OFFBOARD 模式（ACK result={active.mode_ack}）",
                    )
                    return
                if (snap.mode == "OFFBOARD" and active.mode_ack == mavlink.MAV_RESULT_ACCEPTED
                        and snap.last_heartbeat >= active.state_since):
                    active.state = "active"
                    active.state_since = now
                    active.last_send = -1e9
                    if active.request.kind == "trajectory":
                        active.path_origin = tuple(snap.position_ned.value)
                        active.path_index = 0
                        active.last_velocity_cmd = (0.0, 0.0, 0.0)
                        active.last_velocity_time = now
                    active.result.state = "active"
                    self.on_event("control_active", active.result.to_dict())
                elif now - active.state_since > self.limits.mode_timeout_s:
                    self._finish(
                        active, "failed", "mode_rejected",
                        f"模式未进入 OFFBOARD（当前 {snap.mode}）",
                    )
            elif active.state == "active":
                if True:
                    elapsed = now - active.state_since
                    duration = float(active.request.duration_s or 0)
                    if elapsed >= duration:
                        if active.request.kind == "trajectory":
                            active.stop_failure_code = "path_timeout"
                            self._begin_stop(active, now)
                        else:
                            self._begin_stop(active, now)
                    else:
                        if active.request.kind == "trajectory":
                            self._tick_trajectory(active, snap, now)
                        else:
                            self._send_motion(active, now)
                            active.result.progress = min(1.0, elapsed / duration) if duration else 1.0
            elif active.state == "stopping":
                self._send_neutral(active, now)
                if self._active is not active:
                    return
                if not active.stop_mode_sent:
                    active.stop_mode_sent = True
                    self._send_mode(active, mavlink.request_hold(), now)
                if (snap.mode in ("AUTO.LOITER", "POSCTL", "ALTCTL", "MANUAL", "STABILIZED")
                        and snap.last_heartbeat > active.stop_since):
                    active.result.stop_confirmed = True
                    state = ("failed" if active.stop_failure_code else
                             "cancelled" if active.cancel_requested else "completed")
                    self._finish(
                        active, state, active.stop_failure_code or active.result.reason_code,
                        f"已退出 OFFBOARD（{snap.mode}）",
                    )
                elif now - active.stop_since > 2.0:
                    self._finish(
                        active, "failed", "stop_unconfirmed",
                        f"退出模式未确认（当前 {snap.mode}），已停止发送",
                    )

    def _tick_land(self, active: _Active, snap: VehicleSnapshot, now: float) -> None:
        if active.result.ack_result not in (None, mavlink.MAV_RESULT_ACCEPTED):
            self._finish(
                active, "failed", "ack_rejected",
                f"降落命令被拒绝（result={active.result.ack_result}）",
            )
            return
        landed = (snap.field_fresh(snap.landed_state, now, 3.0) and
                  snap.landed_state.value == "ON_GROUND" and
                  snap.landed_state.updated >= active.state_since)
        if landed:
            active.result.landed_confirmed = True
            self._finish(active, "completed", "", "已确认落地")
            return
        if now > active.land_deadline:
            self._finish(
                active, "failed", "ack_timeout",
                "降落命令已发出但未确认落地（不宣称已降落）",
            )

    def _tick_command(self, active: _Active, snap: VehicleSnapshot, now: float) -> None:
        if active.result.ack_result not in (None, mavlink.MAV_RESULT_ACCEPTED):
            self._finish(
                active, "failed", "ack_rejected",
                f"命令被飞控拒绝（result={active.result.ack_result}）",
            )
            return
        if active.request.kind == "takeoff":
            landed_air = (snap.field_fresh(snap.landed_state, now, 3.0)
                          and snap.landed_state.value == "IN_AIR"
                          and snap.landed_state.updated >= active.state_since)
            altitude = (snap.global_position.value.get("relative_alt_m")
                        if snap.field_fresh(snap.global_position, now, 3.0)
                        and isinstance(snap.global_position.value, dict) else None)
            airborne = landed_air or (altitude is not None and altitude > 0.5)
            if airborne and active.result.ack_result == mavlink.MAV_RESULT_ACCEPTED:
                self._finish(active, "completed", "", "起飞已确认")
                return
        elif active.request.kind == "arm":
            if (snap.armed and active.result.ack_result == mavlink.MAV_RESULT_ACCEPTED
                    and snap.last_heartbeat >= active.state_since):
                self._finish(active, "completed", "", "已解锁")
                return
        elif active.request.kind == "disarm":
            if (not snap.armed and active.result.ack_result == mavlink.MAV_RESULT_ACCEPTED
                    and snap.last_heartbeat >= active.state_since):
                self._finish(active, "completed", "", "已上锁")
                return
        elif active.result.ack_result == mavlink.MAV_RESULT_ACCEPTED:
            label = "返航" if active.request.kind == "rtl" else "飞到坐标"
            self._finish(active, "completed", "", f"{label}命令已接受")
            return
        if now > active.land_deadline:
            if active.result.ack_result is None:
                self._finish(active, "failed", "ack_timeout",
                             f"命令未被飞控确认（ACK 超时，mode={snap.mode}）")
            elif active.request.kind == "takeoff":
                self._finish(
                    active, "failed", "takeoff_unconfirmed",
                    f"飞控已接受起飞命令，但未确认离地（mode={snap.mode}）",
                )
            else:
                self._finish(active, "failed", "ack_timeout",
                             f"命令未完成（mode={snap.mode}）")

    def _begin_stop(self, active: _Active, now: float) -> None:
        active.state = "stopping"
        active.stop_since = now
        active.stop_mode_sent = False
        active.last_send = -1e9
        active.result.state = "stopping"

    # ------------------------------------------------------------------ 发送
    def _time_boot_ms(self) -> int:
        return int((self.clock() - self._t0) * 1000.0) & 0xFFFFFFFF

    def _send_message(self, active: _Active, msg, now: float) -> bool:
        try:
            msg.target_system = active.request.vehicle.sysid
            msg.target_component = active.request.vehicle.compid
            self.relay.send_agent_message(msg, epoch=active.lease['epoch'],
                action_id=active.lease['action_id'], expires_at=time.monotonic()+.4)
            return True
        except Exception as exc:  # noqa: BLE001
            self._finish(active, "failed", "helper_unavailable", f"注入失败：{exc}")
            return False

    def _rate_ok(self, active: _Active, now: float) -> bool:
        interval = 1.0 / max(1.0, self.limits.send_hz)
        if now - active.last_send < interval - 1e-6:
            return False
        active.last_send = now
        return True

    def _send_neutral(self, active: _Active, now: float) -> None:
        if not self._rate_ok(active, now):
            return
        msg = mavlink.set_position_target_velocity(
            active.request.frame, 0.0, 0.0, 0.0, self._time_boot_ms()
        )
        self._send_message(active, msg, now)

    def _send_motion(self, active: _Active, now: float) -> None:
        if not self._rate_ok(active, now):
            return
        if active.request.kind == "velocity":
            vx, vy, vz = active.request.vector or (0.0, 0.0, 0.0)
            msg = mavlink.set_position_target_velocity(
                active.request.frame, vx, vy, vz, self._time_boot_ms()
            )
        elif active.request.kind == "acceleration":
            ax, ay, az = active.request.vector or (0.0, 0.0, 0.0)
            msg = mavlink.set_position_target_acceleration(
                active.request.frame, ax, ay, az, self._time_boot_ms()
            )
        else:  # hold
            msg = mavlink.set_position_target_velocity(
                active.request.frame, 0.0, 0.0, 0.0, self._time_boot_ms()
            )
        self._send_message(active, msg, now)

    def _tick_trajectory(self, active: _Active, snap: VehicleSnapshot, now: float) -> None:
        """位置反馈转有界速度；路径在同一动作、同一租约中连续执行。"""
        if not self._rate_ok(active, now):
            return
        origin = active.path_origin
        path = active.request.path or []
        if origin is None or not path:
            self._finish(active, "failed", "invalid_path", "路径起点不可用")
            return
        position = tuple(snap.position_ned.value)
        poi = active.request.policy.get("yaw_poi")
        yaw = math.atan2(poi[1] - position[1], poi[0] - position[0]) if poi is not None else None
        attitude_fresh = snap.field_fresh(snap.attitude, now, self.limits.stale_control_s)
        if yaw is not None and not attitude_fresh:
            self._guard_failed(active, now, ControlError("stale_attitude", "兴趣点环绕需要新鲜偏航遥测"))
            return
        samples = active.result.trajectory_samples
        if not samples or now - samples[-1]["time"] >= .5:
            yaw_sample = snap.attitude.value[2] if attitude_fresh else None
            samples.append({"time": now, "position_ned": position, "yaw_rad": yaw_sample})
        index = active.path_index
        target = tuple(origin[i] + path[index][i] for i in range(3))
        error = tuple(target[i] - position[i] for i in range(3))
        distance = math.sqrt(sum(v * v for v in error))
        if distance <= float(active.request.tolerance_m or 0.75):
            if index == len(path) - 1:
                speed = math.sqrt(sum(v * v for v in snap.velocity_ned.value))
                yaw_aligned = yaw is None or abs(math.remainder(yaw - snap.attitude.value[2], 2 * math.pi)) <= math.radians(12)
                if speed <= 0.4 and yaw_aligned:
                    if not active.path_settle_since:
                        active.path_settle_since = now
                    elif now - active.path_settle_since >= 0.3:
                        if active.guard and not self._check_guard(active, snap, now, (0.0, 0.0, 0.0)):
                            return
                        active.result.progress = 1.0
                        self._begin_stop(active, now)
                        return
                else:
                    active.path_settle_since = 0.0
            else:
                active.path_index += 1
                index = active.path_index
                target = tuple(origin[i] + path[index][i] for i in range(3))
                error = tuple(target[i] - position[i] for i in range(3))
                distance = math.sqrt(sum(v * v for v in error))
        active.result.progress = index / len(path)
        gain = 1.5
        lookahead = active.request.policy.get("lookahead_m")
        lidar_guard = getattr(active.guard, "lidar", None)
        start = origin if index == 0 else tuple(origin[i] + path[index - 1][i] for i in range(3))
        # During lidar detours, steer toward the waypoint instead of back across the obstacle to the original line.
        if lookahead is not None and lidar_guard is None:
            tracking_target = pursuit_target(position, start, target, snap.velocity_ned.value, lookahead)
            error = tuple(tracking_target[i] - position[i] for i in range(3))
        desired = tuple(gain * v for v in error)
        if lidar_guard is not None and abs(target[2] - start[2]) < .05:
            # Keep altitude correction for a level route within horizontal lidar's coverage policy.
            desired = (*desired[:2], max(-.15, min(.15, desired[2])))
        norm = math.sqrt(sum(v * v for v in desired))
        max_speed = float(active.request.speed_mps or 1.5)
        if lookahead is not None and index == len(path) - 1:
            max_speed = min(max_speed, arrival_speed(distance, self.limits.max_accel_mps2))
        elif index < len(path) - 1:
            previous = origin if index == 0 else tuple(a + b for a, b in zip(origin, path[index - 1]))
            following = tuple(a + b for a, b in zip(origin, path[index + 1]))
            max_speed = corner_speed(previous, target, following, distance,
                                     max_speed, self.limits.max_accel_mps2 * .6)
        if norm > max_speed:
            desired = tuple(v * max_speed / norm for v in desired)
        if active.guard and hasattr(active.guard, "propose"):
            try:
                desired = active.guard.propose(snap, active.request, now, desired)
            except Exception as exc:
                self._guard_failed(active, now, exc)
                return
        dt = min(0.2, max(0.0, now - active.last_velocity_time))
        dv = tuple(desired[i] - active.last_velocity_cmd[i] for i in range(3))
        dv_norm = math.sqrt(sum(v * v for v in dv))
        max_dv = self.limits.max_accel_mps2 * dt
        if dv_norm > max_dv and dv_norm > 0:
            desired = tuple(active.last_velocity_cmd[i] + dv[i] * max_dv / dv_norm for i in range(3))
        if active.guard and not self._check_guard(active, snap, now, desired):
            return
        active.last_velocity_cmd = desired
        active.last_velocity_time = now
        self._send_message(active, mavlink.set_position_target_velocity(
            "LOCAL_NED", *desired, self._time_boot_ms(), yaw=yaw), now)

    def _check_guard(self, active, snap, now, desired):
        try:
            active.guard(snap, active.request, now, desired)
            return True
        except Exception as exc:
            self._guard_failed(active, now, exc)
            return False

    def _guard_failed(self, active, now, exc):
        reason = getattr(exc, "code", "guard_failed")
        self.on_event("guard_blocked", {"action_id": active.result.action_id,
                                         "reason": reason, "message": str(exc)})
        if active.state == "prestream":
            self._finish(active, "failed", reason, str(exc))
        else:
            active.stop_failure_code = reason
            self._begin_stop(active, now)

    def _send_mode(self, active: _Active, msg, now: float) -> bool:
        active.ack_since = now
        active.result.ack_command = mavlink.MAV_CMD_DO_SET_MODE
        active.result.ack_result = None
        return self._send_message(active, msg, now)

    # ------------------------------------------------------------------ 结果
    def _finish(self, active: _Active, state: str, reason: str, message: str) -> None:
        if self._active is not active:
            return
        self._active = None
        try:
            self.relay.revoke_lease()
        except Exception:
            pass  # helper leases expire independently if the link has gone away
        now = self.clock()
        active.result.state = state
        active.result.reason_code = reason
        active.result.message = message
        active.result.finished_monotonic = now
        if active.request.kind == "trajectory" and state == "completed":
            active.result.trajectory_quality = summarize_trajectory(
                active.path_origin, active.request.path, active.result.trajectory_samples,
            )
        active.result.updated = time.time()
        if active.result.terminal:
            pass
        self.on_event("control_finished", active.result.to_dict())

    def status(self, action_id: Optional[str] = None) -> dict:
        with self._lock:
            if action_id:
                result = self._results.get(action_id)
                return result.to_dict() if result else {"error": "action_not_found"}
            active = self._active
            return {
                "schema_version": 1,
                "epoch": self._epoch,
                "active": active.result.to_dict() if active else None,
                "recent": [self._results[aid].to_dict() for aid in self._recent[-20:]],
                "limits": {
                    "max_speed_mps": self.limits.max_speed_mps,
                    "max_accel_mps2": self.limits.max_accel_mps2,
                    "max_duration_s": self.limits.max_duration_s,
                    "send_hz": self.limits.send_hz,
                },
            }

    def active_action_id(self) -> Optional[str]:
        with self._lock:
            return self._active.result.action_id if self._active else None
