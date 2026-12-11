"""内部 UDP 测试后端的端到端控制链路。

验证 ``--no-nft`` 模式并非只有转发：ControlService 的租约、注入、ACK、
OFFBOARD→HOLD 生命周期与该后端一致工作。该后端不提供内核级仲裁，
因此这里只证明测试/迁移路径可用，不能替代 nfqueue 的透明链路验证。
"""

from __future__ import annotations

import os
import socket
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pymavlink.dialects.v20 import common as m2  # noqa: E402

from qgc_agent.config import ControlLimits, LinkConfig  # noqa: E402
from qgc_agent.control import ControlRequest, ControlService  # noqa: E402
from qgc_agent.events import DIRECTION_DOWN, DIRECTION_UP, PacketEvent  # noqa: E402
from qgc_agent.mavlink_codec import decode_frames_safe  # noqa: E402
from qgc_agent.relay import Relay  # noqa: E402
from qgc_agent.telemetry import TelemetryStore, VehicleKey  # noqa: E402

KEY = VehicleKey("primary", 1, 1)
POSCTL = 3 << 16
OFFBOARD = 6 << 16


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def build(msg, sysid=1, compid=1) -> bytes:
    mav = m2.MAVLink(None)
    mav.seq = 0
    mav.srcSystem = sysid
    mav.srcComponent = compid
    return bytes(msg.pack(mav))


def heartbeat(mode: int) -> bytes:
    return build(m2.MAVLink_heartbeat_message(
        type=2, autopilot=12, base_mode=129, custom_mode=mode,
        system_status=4, mavlink_version=3,
    ))


def local_position() -> bytes:
    return build(m2.MAVLink_local_position_ned_message(
        time_boot_ms=1, x=0.0, y=0.0, z=-2.0, vx=0.0, vy=0.0, vz=0.0,
    ))


def in_air() -> bytes:
    return build(m2.MAVLink_extended_sys_state_message(vtol_state=0, landed_state=2))


def wait_for(condition, message: str, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError(message)


def main() -> None:
    qgc_port, px4_port, relay_port, upstream_port = (free_port() for _ in range(4))
    link = LinkConfig(link_id="primary", px4_addresses=["127.0.0.1"],
                      px4_port=px4_port, qgc_addresses=["127.0.0.1"],
                      qgc_port=qgc_port)
    store = TelemetryStore(link_id="primary", heartbeat_stale_s=3.0, stale_control_s=0.5)
    relay = Relay(config=link, backend="udp", telemetry=store,
                  relay_port=relay_port, upstream_port=upstream_port)
    qgc = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    qgc.bind(("127.0.0.1", qgc_port))
    qgc.settimeout(2.0)
    px4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    px4.bind(("127.0.0.1", px4_port))
    px4.settimeout(0.1)
    stop = threading.Event()
    received = []
    mode = POSCTL

    def px4_loop() -> None:
        nonlocal mode
        while not stop.is_set():
            for data in (heartbeat(mode), local_position(), in_air()):
                try:
                    px4.sendto(data, ("127.0.0.1", upstream_port))
                except OSError:
                    pass
            time.sleep(0.05)

    service = None
    try:
        relay.start()
        # QGC 下行只用于学习端点；随后发送遥测让 ControlService 认可目标。
        qgc.sendto(build(m2.MAVLink_heartbeat_message(
            type=6, autopilot=8, base_mode=0, custom_mode=0,
            system_status=4, mavlink_version=3), sysid=255, compid=190),
            ("127.0.0.1", relay_port))
        worker = threading.Thread(target=px4_loop, name="fake-px4", daemon=True)
        worker.start()
        wait_for(lambda: store.snapshot(KEY) is not None
                 and store.snapshot(KEY).heartbeat_fresh(time.monotonic(), 3.0),
                 "遥测未进入缓存")
        service = ControlService(relay=relay, telemetry=store, limits=ControlLimits())
        service.start()
        result = service.submit(ControlRequest(
            vehicle=KEY, kind="velocity", source="test",
            frame="LOCAL_NED", vector=(0.5, 0.0, 0.0), duration_s=0.4,
        ))
        wait_for(lambda: service.status()["active"] is not None, "动作未提交")

        deadline = time.monotonic() + 8.0
        saw_mode = saw_motion = saw_hold = False
        agent_frames = 0
        while time.monotonic() < deadline and service.status()["recent"][-1]["terminal"] is False:
            try:
                raw = px4.recvfrom(65535)[0]
            except socket.timeout:
                continue
            frames, _ = decode_frames_safe(raw)
            for frame, msg in frames:
                if msg is None or frame.sysid != link.agent_sysid:
                    continue
                if (frame.compid != link.agent_compid
                        or msg.target_system != 1 or msg.target_component != 1):
                    raise AssertionError("注入帧身份或目标错误")
                agent_frames += 1
                if msg.get_type() == "COMMAND_LONG" and int(msg.command) == 176:
                    if (int(msg.param2), int(msg.param3)) == (6, 0):
                        saw_mode = True
                    if (int(msg.param2), int(msg.param3)) == (4, 3):
                        saw_hold = True
                    px4.sendto(build(m2.MAVLink_command_ack_message(176, 0)),
                               ("127.0.0.1", upstream_port))
                    if int(msg.param2) == 6:
                        mode = OFFBOARD
                    elif int(msg.param2) == 4:
                        mode = (4 << 16) | (3 << 24)
                elif msg.get_type() == "SET_POSITION_TARGET_LOCAL_NED":
                    if int(msg.type_mask) != 0x0DC7:
                        raise AssertionError("速度掩码错误")
                    if abs(float(msg.vx) - 0.5) < 1e-6:
                        saw_motion = True
        assert service.status()["recent"][-1]["state"] == "completed", service.status()
        assert saw_mode, "未收到 OFFBOARD(6,0) 模式请求"
        assert saw_hold, "未收到 HOLD(4,3) 模式请求"
        assert saw_motion, "未收到有界速度 setpoint"
        assert agent_frames > 0
        count = relay.transport_stats["injected"]
        time.sleep(0.3)
        assert relay.transport_stats["injected"] == count, "完成后仍在注入"
        # 无租约注入仍被拒绝（测试后端也遵守同一门面契约）。
        try:
            relay.send_agent(build(m2.MAVLink_command_long_message(
                1, 1, 21, 0, 0, 0, 0, 0, 0, 0, 0)))
        except Exception as exc:
            assert "lease_required" in str(exc), str(exc)
        else:
            raise AssertionError("无租约注入应被拒绝")
        print("UDP 测试后端: 租约注入、OFFBOARD/HOLD、速度 setpoint、目标身份、完成后零注入 ✅")
    finally:
        stop.set()
        if service is not None:
            service.shutdown()
        try:
            relay.stop()
        finally:
            qgc.close()
            px4.close()


if __name__ == "__main__":
    main()
