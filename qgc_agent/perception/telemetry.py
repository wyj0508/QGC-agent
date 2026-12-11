"""按飞行器身份缓存的只读遥测快照。

- 身份：``VehicleKey(link_id, sysid, autopilot_compid)``，来自有效 HEARTBEAT。
- 每个字段记录值、来源、单调更新时间；缺失为 None，绝不伪造 0。
- 坏 CRC / 未知消息 / 签名未认证的消息不会更新状态。
- 线程安全：写操作在一把锁内构造新的不可变快照，读者拿到的是快照引用。
"""

from __future__ import annotations

import math
import hashlib
from collections import deque
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, List, Optional, Tuple

from qgc_agent.protocol.events import DIRECTION_DOWN, DIRECTION_UP, PacketEvent
from qgc_agent.protocol.mavlink_codec import decode_frames_safe

MAV_AUTOPILOT_INVALID = 8
MULTIROTOR_TYPES = {2, 4, 13, 14, 15, 29}  # quad/hexa/octo/tri/dodeca/helicopter-like

# PX4 custom_mode 主模式（custom_mode >> 16 & 0xFF）
PX4_MAIN_MODES = {
    1: "MANUAL",
    2: "ALTCTL",
    3: "POSCTL",
    4: "AUTO",
    5: "ACRO",
    6: "OFFBOARD",
    7: "STABILIZED",
    8: "RATTITUDE",
    9: "SIMPLE",
    10: "TERMINATION",
}
PX4_AUTO_SUBMODES = {
    1: "READY",
    2: "TAKEOFF",
    3: "LOITER",
    4: "MISSION",
    5: "RTL",
    6: "LAND",
    7: "RTGS",
    8: "FOLLOW_TARGET",
    9: "PRECLAND",
    10: "VTOL_TAKEOFF",
    21: "EXTERNAL1",
    22: "EXTERNAL2",
    23: "EXTERNAL3",
    24: "EXTERNAL4",
    25: "EXTERNAL5",
    26: "EXTERNAL6",
    27: "EXTERNAL7",
    28: "EXTERNAL8",
}

LANDED_STATES = {0: "UNDEFINED", 1: "ON_GROUND", 2: "IN_AIR", 3: "TAKEOFF", 4: "LANDING"}


def px4_mode_name(custom_mode: int) -> str:
    main = (int(custom_mode) >> 16) & 0xFF
    sub = (int(custom_mode) >> 24) & 0xFF
    name = PX4_MAIN_MODES.get(main, f"MODE{main}")
    if main == 4 and sub:
        return f"{name}.{PX4_AUTO_SUBMODES.get(sub, sub)}"
    return name


@dataclass(frozen=True, order=True)
class VehicleKey:
    link_id: str
    sysid: int
    compid: int

    def to_dict(self) -> dict:
        return {"link_id": self.link_id, "sysid": self.sysid, "compid": self.compid}


@dataclass(frozen=True)
class Value:
    """带来源和时间的字段值。"""

    value: Any
    updated: float
    source: str = "px4"
    raw_ref: Optional[str] = None

    def fresh(self, now: float, max_age: float) -> bool:
        return now - self.updated <= max_age

    def age(self, now: float) -> float:
        return max(0.0, now - self.updated)


Endpoint = Tuple[str, int]


@dataclass(frozen=True)
class VehicleSnapshot:
    key: VehicleKey
    endpoint_px4: Optional[Endpoint] = None
    endpoint_qgc: Optional[Endpoint] = None
    autopilot: int = 0
    vehicle_type: int = 0
    armed: bool = False
    mode: str = "UNKNOWN"
    custom_mode: int = 0
    system_status: int = 0
    last_heartbeat: Optional[float] = None
    last_seen: Optional[float] = None
    last_direction: str = ""
    signed_seen: bool = False
    position_ned: Optional[Value] = None       # (x, y, z) m, NED
    home_ned: Optional[Value] = None           # PX4 HOME_POSITION in the local frame
    velocity_ned: Optional[Value] = None       # (vx, vy, vz) m/s, NED
    attitude: Optional[Value] = None           # (roll, pitch, yaw) rad
    global_position: Optional[Value] = None    # dict(lat, lon, alt_m, relative_alt_m, heading_deg)
    battery: Optional[Value] = None            # dict(voltage_v, remaining_pct)
    gps: Optional[Value] = None                # dict(fix_type, satellites)
    landed_state: Optional[Value] = None       # str
    message_counts: Dict[str, int] = field(default_factory=dict)

    # ------------------------------------------------------------------ 新鲜度
    def heartbeat_fresh(self, now: float, max_age: float) -> bool:
        return self.last_heartbeat is not None and now - self.last_heartbeat <= max_age

    def field_fresh(self, value: Optional[Value], now: float, max_age: float) -> bool:
        return value is not None and value.fresh(now, max_age)

    def capabilities(self, now: float, stale_control_s: float, heartbeat_stale_s: float) -> List[str]:
        caps: List[str] = []
        if self.heartbeat_fresh(now, heartbeat_stale_s):
            caps.append("telemetry.heartbeat")
        if self.field_fresh(self.position_ned, now, stale_control_s):
            caps.append("telemetry.local_position")
        if self.field_fresh(self.attitude, now, stale_control_s):
            caps.append("telemetry.attitude")
        if self.field_fresh(self.global_position, now, 1.0):
            caps.append("telemetry.global_position")
        if self.field_fresh(self.battery, now, 5.0):
            caps.append("telemetry.battery")
        if self.field_fresh(self.gps, now, 5.0):
            caps.append("telemetry.gps")
        if (self.autopilot == 12 and not self.signed_seen and
                self.vehicle_type in MULTIROTOR_TYPES and "telemetry.heartbeat" in caps and
                "telemetry.local_position" in caps and
                self.field_fresh(self.velocity_ned, now, stale_control_s)):
            caps.extend(["control.velocity", "control.acceleration", "control.hold"])
            if self.armed:
                caps.append("control.armed_motion")
        return sorted(set(caps))

    def to_dict(self, now: Optional[float] = None, heartbeat_stale_s: float = 3.0,
                stale_control_s: float = 0.5) -> dict:
        now = time.monotonic() if now is None else now

        def val(item: Optional[Value], age: float = stale_control_s):
            if item is None:
                return None
            return {
                "value": list(item.value) if isinstance(item.value, tuple) else item.value,
                "age_s": round(item.age(now), 3),
                "fresh": item.fresh(now, age),
                "source": item.source,
            }

        return {
            "schema_version": 1,
            "key": self.key.to_dict(),
            "endpoint_px4": list(self.endpoint_px4) if self.endpoint_px4 else None,
            "endpoint_qgc": list(self.endpoint_qgc) if self.endpoint_qgc else None,
            "autopilot": self.autopilot,
            "vehicle_type": self.vehicle_type,
            "armed": self.armed,
            "mode": self.mode,
            "custom_mode": self.custom_mode,
            "system_status": self.system_status,
            "heartbeat_age_s": (
                round(now - self.last_heartbeat, 3) if self.last_heartbeat is not None else None
            ),
            "heartbeat_fresh": self.heartbeat_fresh(now, heartbeat_stale_s),
            "last_seen_age_s": round(now - self.last_seen, 3) if self.last_seen else None,
            "signed_seen": self.signed_seen,
            "position_ned": val(self.position_ned),
            "velocity_ned": val(self.velocity_ned),
            "attitude": val(self.attitude),
            "global_position": val(self.global_position, 1.0),
            "battery": val(self.battery, 5.0),
            "gps": val(self.gps, 5.0),
            "landed_state": val(self.landed_state, 5.0),
            "capabilities": self.capabilities(now, stale_control_s, heartbeat_stale_s),
        }


AckListener = Callable[[VehicleKey, int, int, float], None]
EventListener = Callable[[str, dict], None]


class TelemetryStore:
    def __init__(
        self,
        link_id: str = "primary",
        clock: Callable[[], float] = time.monotonic,
        heartbeat_stale_s: float = 3.0,
        stale_control_s: float = 0.5,
    ) -> None:
        self.link_id = link_id
        self.clock = clock
        self.heartbeat_stale_s = heartbeat_stale_s
        self.stale_control_s = stale_control_s
        self._lock = threading.RLock()
        self._vehicles: Dict[VehicleKey, VehicleSnapshot] = {}
        self._sample_history = {}
        self._sample_boot_ms = {}
        self._last_px4_endpoint: Optional[Endpoint] = None
        self._last_qgc_endpoint: Optional[Endpoint] = None
        self._ack_listeners: List[AckListener] = []
        self._event_listeners: List[EventListener] = []
        self.stats = {"packets": 0, "messages": 0, "bad_crc": 0, "signed": 0}

    # ------------------------------------------------------------------ 监听
    def add_ack_listener(self, listener: AckListener) -> None:
        with self._lock:
            self._ack_listeners.append(listener)

    def remove_ack_listener(self, listener: AckListener) -> None:
        with self._lock:
            try:
                self._ack_listeners.remove(listener)
            except ValueError:
                pass

    def add_event_listener(self, listener: EventListener) -> None:
        with self._lock:
            self._event_listeners.append(listener)

    def _notify(self, kind: str, payload: dict) -> None:
        with self._lock:
            listeners = list(self._event_listeners)
        for listener in listeners:
            try:
                listener(kind, payload)
            except Exception:
                pass

    # ------------------------------------------------------------------ 查询
    def list_vehicles(self) -> List[VehicleSnapshot]:
        with self._lock:
            return sorted(self._vehicles.values(), key=lambda v: (v.key.link_id, v.key.sysid))

    def snapshot(self, key: Optional[VehicleKey] = None, now: Optional[float] = None) -> Optional[VehicleSnapshot]:
        now = self.clock() if now is None else now
        with self._lock:
            if key is None:
                if len(self._vehicles) == 1:
                    return next(iter(self._vehicles.values()))
                # 优先选择心跳最新的目标
                best = None
                best_time = -1.0
                for snap in self._vehicles.values():
                    if snap.last_heartbeat is not None and snap.last_heartbeat > best_time:
                        best, best_time = snap, snap.last_heartbeat
                return best
            return self._vehicles.get(key)

    def endpoints(self) -> Tuple[Optional[Endpoint], Optional[Endpoint]]:
        with self._lock:
            return self._last_qgc_endpoint, self._last_px4_endpoint

    def stale_reason(self, snap: Optional[VehicleSnapshot], now: Optional[float] = None) -> Optional[str]:
        now = self.clock() if now is None else now
        if snap is None:
            return "target_not_found"
        if not snap.heartbeat_fresh(now, self.heartbeat_stale_s):
            return "stale_heartbeat"
        if not snap.field_fresh(snap.position_ned, now, self.stale_control_s):
            return "stale_position"
        if not snap.field_fresh(snap.velocity_ned, now, self.stale_control_s):
            return "stale_velocity"
        return None

    # ------------------------------------------------------------------ 写入
    def ingest(self, event: PacketEvent) -> int:
        """解析一条载荷并更新状态；返回成功解码的消息数量。"""
        now = event.received_monotonic
        with self._lock:
            self.stats["packets"] += 1
            if event.from_qgc:
                self._last_qgc_endpoint = (event.source[0], event.source[1])
                self._last_px4_endpoint = (event.destination[0], event.destination[1])
            else:
                self._last_px4_endpoint = (event.source[0], event.source[1])
                self._last_qgc_endpoint = (event.destination[0], event.destination[1])

        decoded, _ = decode_frames_safe(event.raw)
        changed = 0
        pending_acks = []
        pending_events = []
        for frame, msg in decoded:
            if frame.signed:
                with self._lock:
                    self.stats["signed"] += 1
                    if event.from_px4:
                        for key, snap in list(self._vehicles.items()):
                            if key.sysid == frame.sysid:
                                self._vehicles[key] = replace(snap, signed_seen=True)
                continue
            if msg is None:
                continue
            changed += self._ingest_message(frame, msg, event, now, pending_acks, pending_events)
        # 监听器在锁外调用，避免与控制服务（持控制锁再读遥测）形成锁反转。
        if pending_acks:
            with self._lock:
                listeners = list(self._ack_listeners)
            for key, command, result, ts in pending_acks:
                for listener in listeners:
                    try:
                        listener(key, command, result, ts)
                    except Exception:
                        pass
        for kind, payload in pending_events:
            self._notify(kind, payload)
        return changed

    def _ingest_message(self, frame, msg, event: PacketEvent, now: float,
                        pending_acks: list, pending_events: list) -> int:
        msg_type = msg.get_type()
        if event.from_qgc:
            return 0  # A ground station must never populate aircraft state/ACKs.
        fields = {'LOCAL_POSITION_NED': ('x', 'y', 'z', 'vx', 'vy', 'vz'),
                  'HOME_POSITION': ('x', 'y', 'z'),
                  'ATTITUDE': ('roll', 'pitch', 'yaw')}.get(msg_type, ())
        if any(not math.isfinite(float(getattr(msg, name))) for name in fields):
            return 0
        if msg_type == "BAD_DATA":
            return 0
        with self._lock:
            self.stats["messages"] += 1

            key = self._key_for_frame(frame, msg, event)
            if key is None:
                return 0
            raw_ref = None
            if msg_type in ("LOCAL_POSITION_NED", "GLOBAL_POSITION_INT", "ATTITUDE", "SYS_STATUS", "BATTERY_STATUS"):
                stream = key, msg_type
                raw_ref = hashlib.sha256(frame.raw).hexdigest()
                recent = self._sample_history.setdefault(stream, deque(maxlen=32))
                if raw_ref in recent:
                    return 0
                boot_ms = getattr(msg, "time_boot_ms", None)
                previous = self._sample_boot_ms.get(stream)
                if boot_ms is not None and previous is not None:
                    period = (boot_ms - previous) & 0xffffffff
                    if period == 0 or period >= 0x80000000:
                        return 0
                if boot_ms is not None:
                    self._sample_boot_ms[stream] = boot_ms
                recent.append(raw_ref)
            snap = self._vehicles.get(key) or VehicleSnapshot(key=key)
            source = "px4" if event.from_px4 else "qgc"
            changed = False

            if event.from_qgc:
                snap = replace(snap, endpoint_qgc=(event.source[0], event.source[1]))
            else:
                snap = replace(snap, endpoint_px4=(event.source[0], event.source[1]),
                               endpoint_qgc=(event.destination[0], event.destination[1]))

            if msg_type == "HEARTBEAT":
                autopilot = int(getattr(msg, "autopilot", 0))
                if autopilot == MAV_AUTOPILOT_INVALID:
                    return 0
                custom_mode = int(getattr(msg, "custom_mode", 0))
                mode = px4_mode_name(custom_mode) if autopilot == 12 else str(custom_mode)
                base_mode = int(getattr(msg, "base_mode", 0))
                counts = dict(snap.message_counts)
                counts[msg_type] = counts.get(msg_type, 0) + 1
                snap = replace(
                    snap,
                    autopilot=autopilot,
                    vehicle_type=int(getattr(msg, "type", snap.vehicle_type)),
                    armed=bool(base_mode & 128),
                    mode=mode,
                    custom_mode=custom_mode,
                    system_status=int(getattr(msg, "system_status", 0)),
                    last_heartbeat=now,
                    last_seen=now,
                    last_direction=event.direction,
                    signed_seen=snap.signed_seen or event.signed,
                    message_counts=counts,
                )
                changed = True
            elif msg_type == "EXTENDED_SYS_STATE":
                landed = LANDED_STATES.get(int(getattr(msg, "landed_state", 0)), "UNDEFINED")
                snap = replace(snap, landed_state=Value(landed, now, source), last_seen=now)
                changed = True
            elif msg_type == "LOCAL_POSITION_NED":
                snap = replace(
                    snap,
                    position_ned=Value(
                        (float(msg.x), float(msg.y), float(msg.z)), now, source, raw_ref
                    ),
                    velocity_ned=Value(
                        (float(msg.vx), float(msg.vy), float(msg.vz)), now, source
                    ),
                    last_seen=now,
                )
                changed = True
            elif msg_type == "HOME_POSITION":
                snap = replace(snap, home_ned=Value((float(msg.x), float(msg.y), float(msg.z)), now, source), last_seen=now)
                changed = True
            elif msg_type == "GLOBAL_POSITION_INT":
                snap = replace(
                    snap,
                    global_position=Value(
                        {
                            "lat": msg.lat / 1e7,
                            "lon": msg.lon / 1e7,
                            "alt_m": msg.alt / 1000.0,
                            "relative_alt_m": msg.relative_alt / 1000.0,
                            "heading_deg": msg.hdg / 100.0 if msg.hdg != 65535 else None,
                        },
                        now, source,
                    ),
                    last_seen=now,
                )
                changed = True
            elif msg_type == "ATTITUDE":
                snap = replace(
                    snap,
                    attitude=Value((float(msg.roll), float(msg.pitch), float(msg.yaw)), now, source, raw_ref),
                    last_seen=now,
                )
                changed = True
            elif msg_type == "SYS_STATUS":
                remaining = int(getattr(msg, "battery_remaining", -1))
                snap = replace(
                    snap,
                    battery=Value(
                        {
                            "voltage_v": msg.voltage_battery / 1000.0 if msg.voltage_battery != 65535 else None,
                            "remaining_pct": remaining if remaining >= 0 else None,
                        },
                        now, source, raw_ref,
                    ),
                    last_seen=now,
                )
                changed = True
            elif msg_type == "BATTERY_STATUS":
                remaining = int(getattr(msg, "battery_remaining", -1))
                snap = replace(
                    snap,
                    battery=Value(
                        {"voltage_v": None, "remaining_pct": remaining if remaining >= 0 else None},
                        now, source, raw_ref,
                    ),
                    last_seen=now,
                )
                changed = True
            elif msg_type == "GPS_RAW_INT":
                snap = replace(
                    snap,
                    gps=Value(
                        {
                            "fix_type": int(getattr(msg, "fix_type", 0)),
                            "satellites": int(getattr(msg, "satellites_visible", 0)),
                        },
                        now, source,
                    ),
                    last_seen=now,
                )
                changed = True
            elif msg_type == "COMMAND_ACK":
                agent = getattr(self, 'agent_identity', (254, 191))
                if (frame.compid != key.compid or
                        getattr(msg, 'target_system', 0) not in (0, agent[0]) or
                        getattr(msg, 'target_component', 0) not in (0, agent[1])):
                    return 0
                command = int(getattr(msg, "command", -1))
                result = int(getattr(msg, "result", -1))
                snap = replace(snap, last_seen=now)
                changed = True
            else:
                counts = dict(snap.message_counts)
                counts[msg_type] = counts.get(msg_type, 0) + 1
                snap = replace(snap, message_counts=counts, last_seen=now)

            self._vehicles[key] = snap
            if msg_type == "COMMAND_ACK":
                pending_acks.append((key, command, result, now))
                pending_events.append(("command_ack", {
                    "vehicle": key.to_dict(), "command": command, "result": result,
                }))
            elif msg_type == "HEARTBEAT":
                pending_events.append((
                    "heartbeat",
                    snap.to_dict(now, self.heartbeat_stale_s, self.stale_control_s),
                ))
            return 1 if changed else 0

    def _key_for_frame(self, frame, msg, event: PacketEvent) -> Optional[VehicleKey]:
        autopilot = int(getattr(msg, "autopilot", 0)) if msg.get_type() == "HEARTBEAT" else 0
        if msg.get_type() == "HEARTBEAT" and autopilot not in (0, MAV_AUTOPILOT_INVALID):
            return VehicleKey(self.link_id, int(frame.sysid), int(frame.compid))
        # 非心跳消息归到同 sysid 已发现的目标；不凭消息内容猜新目标。
        for key in self._vehicles:
            if key.sysid == int(frame.sysid):
                return key
        return None
