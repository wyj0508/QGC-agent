"""统一控制服务测试：假时钟 + 假传输，不依赖 PX4。

覆盖：预发送、OFFBOARD 进入/拒绝、速度/加速度掩码与坐标系、持续发送、
有界期限、完成退出、取消、失联、QGC 抢占、降落 ACK/落地确认、错误码。
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pymavlink.dialects.v20 import common as m2  # noqa: E402

from qgc_agent.config import ControlLimits  # noqa: E402
from qgc_agent.control import ControlError, ControlRequest, ControlService  # noqa: E402
from qgc_agent.control import mavlink  # noqa: E402
from qgc_agent.events import DIRECTION_DOWN, DIRECTION_UP, PacketEvent  # noqa: E402
from qgc_agent.geometry import plan_geometry  # noqa: E402
from qgc_agent.config import LinkConfig  # noqa: E402
from qgc_agent.link_policy import LinkPolicy  # noqa: E402
from qgc_agent.mavlink_codec import AgentEncoder  # noqa: E402
from qgc_agent.telemetry import TelemetryStore, VehicleKey  # noqa: E402

PX4 = ("127.0.0.2", 18570)
QGC = ("127.0.0.1", 14550)
KEY = VehicleKey("primary", 1, 1)
POSCTL = 3 << 16
OFFBOARD = 6 << 16
AUTO_LOITER = (4 << 16) | (3 << 24)
MANUAL = 1 << 16


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


class FakeRelay:
    def __init__(self) -> None:
        self.sent = []
        self.observers = []
        self.lease_epoch = 0

    def observe(self, callback) -> None:
        self.observers.append(callback)

    def remove_observer(self, callback) -> None:
        if callback in self.observers:
            self.observers.remove(callback)

    def acquire_lease(self, vehicle, action_id):
        self.lease_epoch += 1
        return dict(epoch=self.lease_epoch, action_id=action_id)

    def revoke_lease(self):
        self.lease_epoch += 1

    def send_agent_message(self, msg, **envelope) -> bytes:
        assert envelope['epoch'] == self.lease_epoch
        self.sent.append(msg)
        return b""

    def count(self, msg_type: str) -> int:
        return sum(1 for msg in self.sent if msg.get_type() == msg_type)


def build(msg, seq=1, sysid=1, compid=1) -> bytes:
    mav = m2.MAVLink(None)
    mav.seq = seq
    mav.srcSystem = sysid
    mav.srcComponent = compid
    return bytes(msg.pack(mav))


def heartbeat(custom_mode=POSCTL, armed=True) -> bytes:
    return build(m2.MAVLink_heartbeat_message(
        type=2, autopilot=12, base_mode=(129 if armed else 1),
        custom_mode=custom_mode, system_status=4, mavlink_version=3,
    ))


def local_position(boot_ms: int) -> bytes:
    return build(m2.MAVLink_local_position_ned_message(
        time_boot_ms=boot_ms, x=0.0, y=0.0, z=-2.0, vx=0.0, vy=0.0, vz=0.0,
    ))


def landed_state(state=2) -> bytes:
    return build(m2.MAVLink_extended_sys_state_message(vtol_state=0, landed_state=state))


def command_ack(command=176, result=0) -> bytes:
    return build(m2.MAVLink_command_ack_message(command=command, result=result))


def global_position(lat=47.397742, lon=8.545594, alt=488.0, rel=20.0) -> bytes:
    return build(m2.MAVLink_global_position_int_message(
        time_boot_ms=1, lat=int(lat * 1e7), lon=int(lon * 1e7),
        alt=int(alt * 1000), relative_alt=int(rel * 1000),
        vx=0, vy=0, vz=0, hdg=0,
    ))


def inject(store: TelemetryStore, raw: bytes, now: float, direction=DIRECTION_UP) -> None:
    store.ingest(PacketEvent(
        link_id="primary", direction=direction,
        source=PX4 if direction == DIRECTION_UP else QGC,
        destination=QGC if direction == DIRECTION_UP else PX4,
        received_monotonic=now, raw=raw,
        origin="px4" if direction == DIRECTION_UP else "qgc",
    ))


def refresh(store, clock: FakeClock, mode=POSCTL, armed=True, position=True) -> None:
    inject(store, heartbeat(mode, armed), clock.t)
    if position:
        inject(store, local_position(round(clock.t * 1000)), clock.t)
    snap = store.snapshot(KEY)
    state = 1 if snap and snap.landed_state and snap.landed_state.value == 'ON_GROUND' else 2
    inject(store, landed_state(state), clock.t)


def make_service(clock, store, relay, limits=None, auto_thread=False):
    limits = limits or ControlLimits()
    return ControlService(
        relay=relay, telemetry=store, limits=limits, clock=clock, auto_thread=auto_thread,
    )


def tick(service, clock, store, mode=OFFBOARD, dt=0.05, armed=True, position=True):
    clock.advance(dt)
    refresh(store, clock, mode, armed, position)
    service._tick(clock.t)


def request(kind="velocity", vector=(1.0, 0.0, 0.0), duration=1.0, frame="LOCAL_NED"):
    return ControlRequest(
        vehicle=KEY, kind=kind, source="test", frame=frame,
        vector=vector, duration_s=duration,
    )


def run_to_active(service, clock, store, req):
    refresh(store, clock, POSCTL)
    result = service.submit(req)
    assert result.state == "prestream", result.state
    for _ in range(26):
        tick(service, clock, store, POSCTL)
    assert any(m.get_type() == "COMMAND_LONG" and int(m.command) == mavlink.MAV_CMD_DO_SET_MODE
               for m in service.relay.sent), "未发送 OFFBOARD 模式请求"
    assert service.status()["active"]["state"] == "entering"
    inject(store, command_ack(), clock.t)
    tick(service, clock, store, OFFBOARD)
    assert service.status()["active"]["state"] == "active"
    return result


def test_velocity_cycle() -> None:
    clock, store, relay = FakeClock(), None, FakeRelay()
    store = TelemetryStore(link_id="primary", clock=clock, heartbeat_stale_s=3.0, stale_control_s=0.5)
    service = make_service(clock, store, relay)
    run_to_active(service, clock, store, request("velocity", (1.0, 0.0, 0.0), 1.0))

    relay.sent.clear()
    for _ in range(24):
        tick(service, clock, store, OFFBOARD)
    setpoints = [m for m in relay.sent if m.get_type() == "SET_POSITION_TARGET_LOCAL_NED"]
    motion = [m for m in setpoints if abs(float(m.vx) - 1.0) < 1e-6]
    assert 15 <= len(motion) <= 25, f"发送频率异常：{len(motion)}"
    for msg in setpoints:
        assert int(msg.target_system) == 1 and int(msg.target_component) == 1
        assert int(msg.coordinate_frame) == mavlink.MAV_FRAME_LOCAL_NED
        assert int(msg.type_mask) == mavlink.VELOCITY_ONLY_MASK
        assert float(msg.afx) == 0.0
    assert all(0 <= int(m.time_boot_ms) <= 0xFFFFFFFF for m in setpoints)
    print(f"  速度动作：{len(motion)} 个运动 setpoint，掩码/坐标系/目标正确 ✅")

    # 到期后进入退出流程
    assert service.status()["active"]["state"] == "stopping"
    hold_requests = [m for m in relay.sent
                     if m.get_type() == "COMMAND_LONG" and int(m.command) == 176]
    assert hold_requests and int(hold_requests[-1].param2) == 4 and int(hold_requests[-1].param3) == 3
    tick(service, clock, store, AUTO_LOITER)
    status = service.status()
    assert status["active"] is None
    last = status["recent"][-1]
    assert last["state"] == "completed" and last["stop_confirmed"] is True, last

    count = len(relay.sent)
    for _ in range(10):
        tick(service, clock, store, AUTO_LOITER)
    assert len(relay.sent) == count, "完成后仍在发送 setpoint"
    print("  有界结束、HOLD 确认、完成后停止发送 ✅")
    service.shutdown()


def test_acceleration_body_frame() -> None:
    clock, store, relay = FakeClock(), None, FakeRelay()
    store = TelemetryStore(link_id="primary", clock=clock)
    service = make_service(clock, store, relay)
    run_to_active(service, clock, store,
                  request("acceleration", (0.5, 0.0, -0.2), 0.5, frame="BODY_NED"))
    relay.sent.clear()
    for _ in range(12):
        tick(service, clock, store, OFFBOARD)
    msgs = [m for m in relay.sent if m.get_type() == "SET_POSITION_TARGET_LOCAL_NED"
            and int(m.type_mask) == mavlink.ACCELERATION_ONLY_MASK]
    assert msgs
    for msg in msgs:
        assert int(msg.coordinate_frame) == mavlink.MAV_FRAME_BODY_NED
        assert int(msg.type_mask) == mavlink.ACCELERATION_ONLY_MASK
        assert abs(float(msg.afx) - 0.5) < 1e-6
        assert abs(float(msg.afz) - (-0.2)) < 1e-6
        assert float(msg.vx) == 0.0
    print("  加速度动作：0x0C3F 掩码、BODY_NED、afx/afz 正确 ✅")
    service.cancel()
    tick(service, clock, store, AUTO_LOITER)
    service.shutdown()


def test_validation_errors() -> None:
    clock = FakeClock()
    store = TelemetryStore(link_id="primary", clock=clock)
    relay = FakeRelay()
    service = make_service(clock, store, relay)
    refresh(store, clock, POSCTL)

    cases = [
        (request("velocity", (3.5, 0.0, 0.0), 1.0), "invalid_request"),
        (request("velocity", (1.0, 0.0, 0.0), 0.0), "invalid_request"),
        (request("velocity", (1.0, 0.0, 0.0), 999.0), "invalid_request"),
        (request("velocity", (1.0, 0.0), 1.0), "invalid_request"),
        (ControlRequest(vehicle=KEY, kind="land", vector=(1, 0, 0)), "invalid_request"),
        (ControlRequest(vehicle=KEY, kind="velocity", vector=(1, 0, 0), duration_s=1,
                        frame="GLOBAL"), "invalid_request"),
        (ControlRequest(vehicle=VehicleKey("primary", 9, 1), kind="velocity",
                        vector=(1, 0, 0), duration_s=1), "target_not_found"),
    ]
    for req, code in cases:
        try:
            service.submit(req)
        except ControlError as exc:
            assert exc.code == code, (exc.code, code)
        else:
            raise AssertionError(f"应当拒绝：{req}")
    print("  非法向量/时长/坐标系/目标均被拒绝 ✅")

    # 位置过期
    clock.advance(1.0)
    inject(store, heartbeat(POSCTL), clock.t)
    try:
        service.submit(request("velocity", (1, 0, 0), 1.0))
    except ControlError as exc:
        assert exc.code == "stale_telemetry", exc.code
    else:
        raise AssertionError("过期位置应被拒绝")

    # 未解锁
    refresh(store, clock, POSCTL, armed=False)
    try:
        service.submit(request("velocity", (1, 0, 0), 1.0))
    except ControlError as exc:
        assert exc.code == "not_armed", exc.code
    else:
        raise AssertionError("未解锁应被拒绝")

    # 已处于 OFFBOARD（外部控制）
    refresh(store, clock, OFFBOARD)
    try:
        service.submit(request("velocity", (1, 0, 0), 1.0))
    except ControlError as exc:
        assert exc.code == "control_busy", exc.code
    else:
        raise AssertionError("外部 OFFBOARD 应被拒绝")
    print("  过期遥测 / 未解锁 / 外部 OFFBOARD 均给出明确错误码 ✅")
    service.shutdown()


def test_mode_rejected() -> None:
    clock = FakeClock()
    store = TelemetryStore(link_id="primary", clock=clock)
    relay = FakeRelay()
    service = make_service(clock, store, relay)
    refresh(store, clock, POSCTL)
    service.submit(request("velocity", (1.0, 0.0, 0.0), 1.0))
    for _ in range(26):
        tick(service, clock, store, POSCTL)
    assert service.status()["active"]["state"] == "entering"
    inject(store, command_ack(176, 1), clock.t)
    tick(service, clock, store, POSCTL)
    status = service.status()
    assert status["active"] is None
    last = status["recent"][-1]
    assert last["state"] == "failed" and last["reason_code"] == "mode_rejected", last
    count = len(relay.sent)
    for _ in range(10):
        tick(service, clock, store, POSCTL)
    assert len(relay.sent) == count, "模式拒绝后仍在发送"
    print("  模式拒绝 → failed/mode_rejected，无持续发送 ✅")
    service.shutdown()


def test_qgc_preemption() -> None:
    clock = FakeClock()
    store = TelemetryStore(link_id="primary", clock=clock)
    relay = FakeRelay()
    service = make_service(clock, store, relay)
    run_to_active(service, clock, store, request("velocity", (1.0, 0.0, 0.0), 4.0))
    for _ in range(5):
        tick(service, clock, store, OFFBOARD)

    # 只读命令不抢占
    read_only = build(m2.MAVLink_command_long_message(
        target_system=1, target_component=1, command=mavlink.MAV_CMD_REQUEST_MESSAGE,
        confirmation=0, param1=0, param2=0, param3=0, param4=0, param5=0, param6=0, param7=0,
    ))
    service.notify_link_event(PacketEvent(
        link_id="primary", direction=DIRECTION_DOWN, source=QGC, destination=PX4,
        received_monotonic=clock.t, raw=read_only, origin="qgc",
    ))
    assert service.status()["active"] is not None

    qgc_mode = build(m2.MAVLink_set_mode_message(
        target_system=1, base_mode=1, custom_mode=MANUAL,
    ), sysid=255, compid=190)
    service.notify_link_event(PacketEvent(
        link_id="primary", direction=DIRECTION_DOWN, source=QGC, destination=PX4,
        received_monotonic=clock.t, raw=qgc_mode, origin="qgc",
    ))
    status = service.status()
    assert status["active"] is None
    last = status["recent"][-1]
    assert last["state"] == "preempted" and last["reason_code"] == "qgc_preempted", last
    count = len(relay.sent)
    for _ in range(10):
        tick(service, clock, store, MANUAL)
    assert len(relay.sent) == count, "抢占后仍发送 Agent setpoint"
    print("  QGC SET_MODE 抢占；只读命令不抢占；抢占后零发送 ✅")
    service.shutdown()


def test_cancel_and_link_loss() -> None:
    clock = FakeClock()
    store = TelemetryStore(link_id="primary", clock=clock)
    relay = FakeRelay()
    service = make_service(clock, store, relay)
    run_to_active(service, clock, store, request("velocity", (1.0, 0.0, 0.0), 5.0))
    for _ in range(4):
        tick(service, clock, store, OFFBOARD)
    reply = service.cancel()
    assert reply["ok"]
    assert service.status()["active"]["state"] == "stopping"
    tick(service, clock, store, AUTO_LOITER)
    last = service.status()["recent"][-1]
    assert last["state"] == "cancelled", last
    count = len(relay.sent)
    for _ in range(5):
        tick(service, clock, store, AUTO_LOITER)
    assert len(relay.sent) == count
    print("  取消 → STOPPING → cancelled，无遗留发送 ✅")

    # 失联
    run_to_active(service, clock, store, request("velocity", (0.5, 0.0, 0.0), 5.0))
    for _ in range(3):
        tick(service, clock, store, OFFBOARD)
    clock.advance(4.0)
    service._tick(clock.t)   # 不刷新心跳
    last = service.status()["recent"][-1]
    assert last["state"] == "failed" and last["reason_code"] == "stale_telemetry", last
    count = len(relay.sent)
    for _ in range(5):
        tick(service, clock, store, OFFBOARD)
    assert len(relay.sent) == count, "失联后仍在发送"
    print("  失联 → failed/stale_telemetry，撤销租约 ✅")
    service.shutdown()


def test_land() -> None:
    clock = FakeClock()
    store = TelemetryStore(link_id="primary", clock=clock)
    relay = FakeRelay()
    service = make_service(clock, store, relay)
    refresh(store, clock, POSCTL)
    result = service.submit(ControlRequest(vehicle=KEY, kind="land", source="test"))
    assert result.state == "active"
    lands = [m for m in relay.sent if m.get_type() == "COMMAND_LONG"
             and int(m.command) == mavlink.MAV_CMD_NAV_LAND]
    assert len(lands) == 1, relay.sent
    inject(store, command_ack(mavlink.MAV_CMD_NAV_LAND, 0), clock.t)
    inject(store, landed_state(1), clock.t)
    tick(service, clock, store, POSCTL)
    last = service.status()["recent"][-1]
    assert last["state"] == "completed" and last["landed_confirmed"] is True, last
    print("  降落命令发送、ACK + ON_GROUND → completed/landed_confirmed ✅")

    # 只有 ACK 接受但未落地：不得报告已降落
    refresh(store, clock, POSCTL)
    inject(store, landed_state(2), clock.t)
    result = service.submit(ControlRequest(vehicle=KEY, kind="land", source="test"))
    inject(store, command_ack(mavlink.MAV_CMD_NAV_LAND, 0), clock.t)
    tick(service, clock, store, POSCTL)
    last = service.status()["recent"][-1]
    assert last["state"] == "active" and last["landed_confirmed"] is False, last
    # 超时
    clock.advance(31.0)
    inject(store, heartbeat(POSCTL), clock.t)
    service._tick(clock.t)
    last = service.status()["recent"][-1]
    assert last["state"] == "failed" and last["reason_code"] == "ack_timeout", last
    print("  仅 ACK 不宣称落地；监控超时 → failed/ack_timeout ✅")
    service.shutdown()


def test_qgc_operations() -> None:
    clock = FakeClock()
    store = TelemetryStore(link_id="primary", clock=clock)
    relay = FakeRelay()
    service = make_service(clock, store, relay)

    # 起飞：已解锁、在地面
    refresh(store, clock, POSCTL, armed=True)
    inject(store, landed_state(1), clock.t)
    result = service.submit(ControlRequest(vehicle=KEY, kind="takeoff",
                                           source="test", altitude_m=6.0))
    assert result.state == "active"
    takeoff = [m for m in relay.sent if m.get_type() == "COMMAND_LONG"
               and int(m.command) == mavlink.MAV_CMD_NAV_TAKEOFF]
    assert takeoff and abs(float(takeoff[-1].param7) - 6.0) < 1e-6, relay.sent
    inject(store, command_ack(mavlink.MAV_CMD_NAV_TAKEOFF, 0), clock.t)
    clock.advance(0.1)
    refresh(store, clock, POSCTL, armed=True)
    inject(store, landed_state(2), clock.t)
    service._tick(clock.t)
    last = service.status()["recent"][-1]
    assert last["state"] == "completed", last
    print("  QGC 起飞：COMMAND_LONG 22 + ACK + IN_AIR 确认 ✅")

    # 已在空中再起飞 → already_airborne
    refresh(store, clock, POSCTL, armed=True)
    try:
        service.submit(ControlRequest(vehicle=KEY, kind="takeoff", source="test",
                                      altitude_m=5.0))
    except ControlError as exc:
        assert exc.code == "already_airborne", exc.code
    else:
        raise AssertionError("空中起飞应被拒绝")
    print("  空中起飞被拒绝 ✅")

    # 解锁 / 上锁
    refresh(store, clock, POSCTL, armed=False)
    service.submit(ControlRequest(vehicle=KEY, kind="arm", source="test"))
    arm = [m for m in relay.sent if m.get_type() == "COMMAND_LONG"
           and int(m.command) == mavlink.MAV_CMD_COMPONENT_ARM_DISARM]
    assert arm and float(arm[-1].param1) == 1.0, relay.sent
    inject(store, command_ack(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0), clock.t)
    clock.advance(0.1)
    refresh(store, clock, POSCTL, armed=True)
    inject(store, landed_state(2), clock.t)
    service._tick(clock.t)
    assert service.status()["recent"][-1]["state"] == "completed"
    print("  QGC 解锁：COMMAND_LONG 400 + ACK + armed 确认 ✅")

    service.submit(ControlRequest(vehicle=KEY, kind="disarm", source="test"))
    disarm = [m for m in relay.sent if m.get_type() == "COMMAND_LONG"
              and int(m.command) == mavlink.MAV_CMD_COMPONENT_ARM_DISARM][-1]
    assert float(disarm.param1) == 0.0
    inject(store, command_ack(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0), clock.t)
    clock.advance(0.1)
    refresh(store, clock, POSCTL, armed=False)
    inject(store, landed_state(1), clock.t)
    service._tick(clock.t)
    assert service.status()["recent"][-1]["state"] == "completed"
    print("  QGC 上锁：COMMAND_LONG 400 param1=0 + ACK ✅")

    # 重新解锁后测试返航
    refresh(store, clock, POSCTL, armed=False)
    service.submit(ControlRequest(vehicle=KEY, kind="arm", source="test"))
    inject(store, command_ack(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0), clock.t)
    clock.advance(0.1)
    refresh(store, clock, POSCTL, armed=True)
    inject(store, landed_state(2), clock.t)
    service._tick(clock.t)
    assert service.status()["recent"][-1]["state"] == "completed"

    # 返航
    service.submit(ControlRequest(vehicle=KEY, kind="rtl", source="test"))
    rtl = [m for m in relay.sent if m.get_type() == "COMMAND_LONG"
           and int(m.command) == mavlink.MAV_CMD_NAV_RETURN_TO_LAUNCH]
    assert rtl, relay.sent
    inject(store, command_ack(mavlink.MAV_CMD_NAV_RETURN_TO_LAUNCH, 0), clock.t)
    service._tick(clock.t)
    assert service.status()["recent"][-1]["state"] == "completed"
    print("  QGC 返航：COMMAND_LONG 20 + ACK ✅")

    # 飞到坐标：需要 IN_AIR 与新鲜全球位置
    refresh(store, clock, POSCTL, armed=True)
    inject(store, landed_state(2), clock.t)
    try:
        service.submit(ControlRequest(vehicle=KEY, kind="goto", source="test",
                                      frame="GLOBAL_RELATIVE_ALT", latitude_deg=47.4,
                                      longitude_deg=8.5, altitude_m=20.0))
    except ControlError as exc:
        assert exc.code == "stale_telemetry", exc.code
    else:
        raise AssertionError("无全球位置应拒绝 goto")

    inject(store, global_position(), clock.t)
    service.submit(ControlRequest(vehicle=KEY, kind="goto", source="test",
                                  frame="GLOBAL_RELATIVE_ALT", latitude_deg=47.397742,
                                  longitude_deg=8.545594, altitude_m=25.0))
    goto = [m for m in relay.sent if m.get_type() == "COMMAND_LONG"
            and int(m.command) == mavlink.MAV_CMD_DO_REPOSITION]
    assert goto, relay.sent
    assert abs(float(goto[-1].param5) - 47.397742) < 1e-5
    assert abs(float(goto[-1].param6) - 8.545594) < 1e-5
    assert abs(float(goto[-1].param7) - 25.0) < 1e-5
    inject(store, command_ack(mavlink.MAV_CMD_DO_REPOSITION, 0), clock.t)
    service._tick(clock.t)
    assert service.status()["recent"][-1]["state"] == "completed"
    print("  QGC 飞到坐标：DO_REPOSITION + ACK ✅")

    # 拒绝目标
    refresh(store, clock, POSCTL, armed=True)
    service.submit(ControlRequest(vehicle=KEY, kind="rtl", source="test"))
    inject(store, command_ack(mavlink.MAV_CMD_NAV_RETURN_TO_LAUNCH, 1), clock.t)
    service._tick(clock.t)
    last = service.status()["recent"][-1]
    assert last["state"] == "failed" and last["reason_code"] == "ack_rejected", last
    print("  QGC 命令拒绝 → failed/ack_rejected ✅")
    service.shutdown()


def test_helper_policy_qgc_commands() -> None:
    import time as _time
    link = LinkConfig(px4_addresses=["127.0.0.2"], qgc_addresses=["127.0.0.1"],
                      agent_sysid=254, agent_compid=191)
    policy = LinkPolicy(link)
    now = _time.monotonic()
    policy.peer = (("127.0.0.1", 14550), ("127.0.0.2", 18570))
    policy.vehicles[(1, 1)] = (now, ("127.0.0.2", 18570))
    policy.lease = dict(epoch=1, action_id="a1", sysid=1, compid=1,
                        expires_at=now + 0.4)
    encoder = AgentEncoder(254, 191)

    def raw_for(msg):
        msg.target_system = 1
        msg.target_component = 1
        return encoder.encode(msg)

    for msg in (
        mavlink.arm_command(True),
        mavlink.arm_command(False),
        mavlink.takeoff_command(6.0),
        mavlink.rtl_command(),
        mavlink.goto_command(47.397742, 8.545594, 20.0),
    ):
        policy.validate_send(raw_for(msg), dict(
            epoch=1, action_id="a1", expires_at=now + 0.4))
    print("  helper 策略允许起飞/返航/飞到坐标注入 ✅")

    arm = m2.MAVLink_command_long_message(
        target_system=1, target_component=1, command=183, confirmation=0,
        param1=1, param2=0, param3=0, param4=0, param5=0, param6=0, param7=0,
    )
    try:
        policy.validate_send(raw_for(arm), dict(
            epoch=1, action_id="a1", expires_at=now + 0.4))
    except ValueError as exc:
        assert "unsupported_command" in str(exc), exc
    else:
        raise AssertionError("任意舵机命令不应被 helper 放行")
    print("  helper 仍拒绝舵机/任意命令 ✅")


def main() -> None:
    print("test_control:")
    test_velocity_cycle()
    test_acceleration_body_frame()
    test_validation_errors()
    test_mode_rejected()
    test_qgc_preemption()
    test_cancel_and_link_loss()
    test_land()
    test_trajectory_feedback()
    test_trajectory_handoff()
    test_qgc_operations()
    test_helper_policy_qgc_commands()
    print("控制服务测试全部通过 ✅")


def test_trajectory_feedback() -> None:
    clock, store, relay = FakeClock(), TelemetryStore(link_id="primary"), FakeRelay()
    service = make_service(clock, store, relay)
    try:
        refresh(store, clock)
        bad = ControlRequest(vehicle=KEY, kind="trajectory", source="test",
                             path=[[30.0, 0.0, 0.0]], duration_s=60)
        try:
            service.submit(bad)
        except ControlError as exc:
            assert exc.code == "invalid_request"
        else:
            raise AssertionError("超界航点应拒绝")
        assert not relay.sent
        for instruction in ("画 r=10m 的圆", "画边长 5m 的方"):
            plan = plan_geometry(instruction)
            req = ControlRequest.from_dict(plan["intent"], default_source="test", vehicle=KEY)
            run_to_active(service, clock, store, req)
            position = [0.0, 0.0, -2.0]
            velocity = [0.0, 0.0, 0.0]
            seen = set()
            for _ in range(1400):
                clock.advance(0.05)
                for axis in range(3):
                    position[axis] += velocity[axis] * 0.05
                state = service.status()["active"]["state"]
                mode = AUTO_LOITER if state == "stopping" else OFFBOARD
                refresh(store, clock, mode, position=False)
                inject(store, build(m2.MAVLink_local_position_ned_message(
                    round(clock.t * 1000), *position, *velocity)), clock.t)
                service._tick(clock.t)
                current = service.status()["active"]
                if current is None:
                    break
                if current["state"] == "active":
                    msg = relay.sent[-1]
                    if msg.get_type() == "SET_POSITION_TARGET_LOCAL_NED":
                        velocity = [msg.vx, msg.vy, msg.vz]
                        seen.add((round(msg.vx, 2), round(msg.vy, 2)))
                else:
                    velocity = [0.0, 0.0, 0.0]
            result = service.status()["recent"][-1]
            assert result["state"] == "completed" and result["stop_confirmed"], result
            assert len(seen) > 10 and abs(position[0]) < 1.0 and abs(position[1]) < 1.0
            assert service.active_action_id() is None
            print(f"  {plan['shape']} 单租约连续反馈路径闭合，HOLD 确认 ✅")
        # 路径超时进入中性流 + HOLD，最终保留 failed/path_timeout。
        req = ControlRequest.from_dict(plan_geometry("画边长 5m 的方")["intent"],
                                       default_source="test", vehicle=KEY)
        req.duration_s = 1.0
        run_to_active(service, clock, store, req)
        for _ in range(22):
            tick(service, clock, store, OFFBOARD)
        assert service.status()["active"]["state"] == "stopping"
        tick(service, clock, store, AUTO_LOITER)
        result = service.status()["recent"][-1]
        assert result["state"] == "failed" and result["reason_code"] == "path_timeout", result
        req = ControlRequest.from_dict(plan_geometry("画边长 5m 的方")["intent"],
                                       default_source="test", vehicle=KEY)
        run_to_active(service, clock, store, req)
        qgc_mode = build(m2.MAVLink_set_mode_message(
            target_system=1, base_mode=1, custom_mode=MANUAL,
        ), sysid=255, compid=190)
        service.notify_link_event(PacketEvent(
            link_id="primary", direction=DIRECTION_DOWN, source=QGC, destination=PX4,
            received_monotonic=clock.t, raw=qgc_mode, origin="qgc",
        ))
        assert service.status()["recent"][-1]["state"] == "preempted"
        count = len(relay.sent)
        for _ in range(5):
            tick(service, clock, store, MANUAL)
        assert len(relay.sent) == count
        print("  trajectory 超时 HOLD/failed；QGC 抢占后零发送 ✅")
    finally:
        service.shutdown()


def test_trajectory_handoff() -> None:
    clock, store, relay = FakeClock(), TelemetryStore(link_id="primary"), FakeRelay()
    service = make_service(clock, store, relay)
    try:
        req = ControlRequest.from_dict(plan_geometry("画边长 5m 的方")["intent"],
                                       default_source="test", vehicle=KEY)
        result = run_to_active(service, clock, store, req)
        generation = service.intent_generation
        service.stop_for_handoff(result.action_id, generation)
        tick(service, clock, store, OFFBOARD)
        assert service.status(result.action_id)["state"] == "stopping"
        tick(service, clock, store, AUTO_LOITER)
        stopped = service.status(result.action_id)
        assert stopped["terminal"] and stopped["stop_confirmed"] and stopped["reason_code"] == "skill_handoff"
        assert service.active_action_id() is None and service.intent_generation == generation

        result = run_to_active(service, clock, store, req)
        service.preempt("qgc_preempted")
        try:
            service.stop_for_handoff(result.action_id, generation)
        except ControlError as exc:
            assert exc.code == "intent_cancelled"
        else:
            raise AssertionError("旧控制代次不能交接")
    finally:
        service.shutdown()


if __name__ == "__main__":
    main()
