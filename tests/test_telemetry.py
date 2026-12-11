"""遥测缓存单元测试：身份、字段新鲜度、坏 CRC/签名不更新、ACK 监听。"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pymavlink.dialects.v20 import common as m2  # noqa: E402

from qgc_agent.events import DIRECTION_DOWN, DIRECTION_UP, PacketEvent  # noqa: E402
from qgc_agent.telemetry import TelemetryStore, VehicleKey  # noqa: E402

PX4 = ("127.0.0.2", 18570)
QGC = ("127.0.0.1", 14550)


def build(msg, seq=1, sysid=1, compid=1) -> bytes:
    mav = m2.MAVLink(None)
    mav.seq = seq
    mav.srcSystem = sysid
    mav.srcComponent = compid
    return bytes(msg.pack(mav))


def heartbeat(mode_offboard=True, armed=True) -> bytes:
    return build(m2.MAVLink_heartbeat_message(
        type=2, autopilot=12,
        base_mode=(129 if armed else 1),
        custom_mode=(6 << 16) if mode_offboard else (3 << 16),
        system_status=4, mavlink_version=3,
    ))


def local_position(x=1.0, y=2.0, z=-3.0) -> bytes:
    return build(m2.MAVLink_local_position_ned_message(
        time_boot_ms=1, x=x, y=y, z=z, vx=0.1, vy=0.2, vz=0.3,
    ))


def extended_state(landed=2) -> bytes:
    return build(m2.MAVLink_extended_sys_state_message(
        vtol_state=0, landed_state=landed,
    ))


def command_ack(command=176, result=0) -> bytes:
    return build(m2.MAVLink_command_ack_message(command=command, result=result))


def event(raw: bytes, direction=DIRECTION_UP, now=0.0, source=PX4, destination=QGC) -> PacketEvent:
    return PacketEvent(
        link_id="primary", direction=direction, source=source,
        destination=destination, received_monotonic=now, raw=raw,
        origin="px4" if direction == DIRECTION_UP else "qgc",
    )


def main() -> None:
    store = TelemetryStore(link_id="primary", heartbeat_stale_s=3.0, stale_control_s=0.5)
    key = VehicleKey("primary", 1, 1)

    assert store.ingest(event(heartbeat(), now=10.0)) == 1
    assert store.ingest(event(local_position(), now=10.0)) == 1
    snap = store.snapshot(key, now=10.1)
    assert snap is not None
    assert snap.armed and snap.mode == "OFFBOARD"
    assert snap.position_ned.value == (1.0, 2.0, -3.0)
    vx, vy, vz = snap.velocity_ned.value
    assert abs(vx - 0.1) < 1e-6 and abs(vy - 0.2) < 1e-6 and abs(vz - 0.3) < 1e-6, snap.velocity_ned.value
    assert snap.endpoint_px4 == PX4 and snap.endpoint_qgc == QGC
    caps = snap.capabilities(10.1, 0.5, 3.0)
    assert "control.velocity" in caps and "control.acceleration" in caps, caps
    print("  心跳/位置入库、身份与能力 ✅")

    # 新鲜度过期
    assert snap.capabilities(10.8, 0.5, 3.0).count("control.velocity") == 0
    assert store.stale_reason(snap, now=10.8) is not None
    store.ingest(event(heartbeat(), now=13.2))
    snap = store.snapshot(key, now=13.2)
    assert store.stale_reason(snap, now=13.2) == "stale_position"
    print("  位置/心跳分别判定新鲜度 ✅")

    # 坏 CRC 不更新
    bad = bytearray(local_position(9.0, 9.0, 9.0))
    bad[-1] ^= 0xFF
    store.ingest(event(bytes(bad), now=13.2))
    assert store.snapshot(key, now=13.2).position_ned.value == (1.0, 2.0, -3.0)
    print("  坏 CRC 不更新状态 ✅")

    # 签名帧（未认证）不更新
    signed = bytearray(heartbeat(mode_offboard=False))
    signed[2] = 0x01
    signed.extend(b"\x22" * 13)
    store.ingest(event(bytes(signed), now=13.2))
    assert store.snapshot(key, now=13.2).mode == "OFFBOARD"
    print("  签名未认证帧不更新状态 ✅")

    # 落地状态与 ACK
    store.ingest(event(extended_state(1), now=13.2))
    assert store.snapshot(key, now=13.2).landed_state.value == "ON_GROUND"

    acks = []
    store.add_ack_listener(lambda k, c, r, t: acks.append((k, c, r, t)))
    store.ingest(event(command_ack(176, 0), now=13.3))
    assert acks and acks[0][1:] == (176, 0, 13.3), acks
    print("  落地状态与 COMMAND_ACK 监听 ✅")

    # 第二个飞行器单独缓存
    store.ingest(event(heartbeat(), now=13.4, source=("127.0.0.3", 18570)))
    # 注意：同一 sysid/compid 身份会合并；用不同 sysid 才能区分
    raw = bytearray(heartbeat())
    mav = m2.MAVLink(None)
    mav.seq = 9
    mav.srcSystem = 2
    mav.srcComponent = 1
    raw = bytes(m2.MAVLink_heartbeat_message(
        type=2, autopilot=12, base_mode=129, custom_mode=6 << 16,
        system_status=4, mavlink_version=3,
    ).pack(mav))
    store.ingest(event(raw, now=13.4))
    assert len(store.list_vehicles()) == 2, [v.key for v in store.list_vehicles()]
    print("  多飞行器按 sysid 分离缓存 ✅")

    # 状态导出不含原始字节/秘密
    data = store.snapshot(key, now=13.2).to_dict(now=13.2)
    assert "raw" not in data and "endpoint_px4" in data
    print("  状态导出字段完整且不含原始包 ✅")
    print("遥测缓存测试全部通过 ✅")


if __name__ == "__main__":
    main()
