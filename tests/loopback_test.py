"""双向回环测试：假 QGC ⇄ 测试后端 relay ⇄ 假 PX4。

覆盖（不需要 root / nftables）：
- QGC→PX4 命令与 PX4→QGC 遥测/ACK 双向转发；
- 默认原字节透传，不产生重复包；
- 未知数据和签名帧字节级保留；
- 默认不执行高度偏置；显式演示改写才生效；
- 停止后线程/套接字清理。

注意：这里使用的是内部 UDP 测试后端，**不能**作为透明链路证据；
透明性由 tests/ns_e2e.py 在隔离 network namespace 中验证。
"""

from __future__ import annotations

import os
import socket
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pymavlink.dialects.v20 import common as m2  # noqa: E402

from qgc_agent.config import LinkConfig  # noqa: E402
from qgc_agent.mavlink_codec import decode_message, parse_frames  # noqa: E402
from qgc_agent.relay import Relay  # noqa: E402

PX4_IP = "127.0.0.1"
PX4_PORT = 28570
QGC_IP = "127.0.0.1"
QGC_PORT = 28550
RELAY_PORT = 24560
UPSTREAM_PORT = 24562


def build(msg, seq=1, sysid=255, compid=190) -> bytes:
    mav = m2.MAVLink(None)
    mav.seq = seq
    mav.srcSystem = sysid
    mav.srcComponent = compid
    return bytes(msg.pack(mav))


def command_long(command=22, param7=5.0) -> bytes:
    return build(m2.MAVLink_command_long_message(
        target_system=1, target_component=1, command=command, confirmation=0,
        param1=0, param2=0, param3=0, param4=0, param5=0, param6=0, param7=param7,
    ))


def heartbeat() -> bytes:
    return build(m2.MAVLink_heartbeat_message(
        type=2, autopilot=12, base_mode=129, custom_mode=6 << 16,
        system_status=4, mavlink_version=3,
    ), seq=3, sysid=1, compid=1)


def command_ack(command=22, result=0) -> bytes:
    return build(m2.MAVLink_command_ack_message(
        command=command, result=result,
    ), seq=4, sysid=1, compid=1)


class FakePx4(threading.Thread):
    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((PX4_IP, PX4_PORT))
        self.sock.settimeout(0.2)
        self._stop = threading.Event()
        self.received: list[bytes] = []

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                data, _ = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            self.received.append(data)

    def send_to_agent(self, data: bytes) -> None:
        self.sock.sendto(data, ("127.0.0.1", UPSTREAM_PORT))

    def close(self) -> None:
        self._stop.set()
        self.sock.close()


def wait_for(condition, timeout=2.0, message="等待超时"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError(message)


def make_relay(modify: bool = False, offset: float = 0.0) -> Relay:
    config = LinkConfig(
        link_id="loopback",
        px4_addresses=[PX4_IP],
        px4_port=PX4_PORT,
        qgc_addresses=[QGC_IP],
        qgc_port=QGC_PORT,
        queue_num=110,
    )
    logs: list[tuple[str, str]] = []
    relay = Relay(
        0, 0, 0, 0,
        on_log=lambda level, text: logs.append((level, text)),
        modify=modify,
        offset=offset,
        verbose=True,
        config=config,
        backend="udp",
    )
    relay.relay_port = RELAY_PORT
    relay.upstream_port = UPSTREAM_PORT
    relay.logs = logs  # type: ignore[attr-defined]
    return relay


def test_bidirectional(default_relay: Relay, fake: FakePx4, qgc: socket.socket) -> None:
    fake.received.clear()
    raw = command_long(22, 5.0)
    qgc.sendto(raw, ("127.0.0.1", RELAY_PORT))
    wait_for(lambda: fake.received, message="PX4 未收到 QGC 命令")
    time.sleep(0.2)
    assert len(fake.received) == 1, f"下行出现重复包：{len(fake.received)}"
    assert fake.received[0] == raw, "默认模式必须原字节透传"
    frames, _ = parse_frames(fake.received[0])
    assert abs(decode_message(frames[0]).param7 - 5.0) < 1e-6
    assert default_relay.stats["qgc_to_px4"] >= 1
    print("  下行命令原字节透传、无重复 ✅")

    # ACK 和遥测上行
    qgc.settimeout(2.0)
    ack = command_ack(22, 0)
    fake.send_to_agent(ack)
    data, _ = qgc.recvfrom(65535)
    assert data == ack, "ACK 必须原字节到达 QGC"
    fake.send_to_agent(heartbeat())
    data, _ = qgc.recvfrom(65535)
    assert data == heartbeat(), "遥测必须原字节到达 QGC"
    assert default_relay.stats["px4_to_qgc"] >= 2
    print("  上行 ACK/遥测原字节到达 QGC ✅")

    # 实时状态
    wait_for(lambda: default_relay.telemetry.list_vehicles(), message="未发现飞行器")
    vehicles = default_relay.telemetry.list_vehicles()
    assert len(vehicles) == 1
    snap = vehicles[0]
    assert snap.key.sysid == 1 and snap.armed is True
    assert snap.mode == "OFFBOARD", snap.mode
    print(f"  遥测发现目标 sysid={snap.key.sysid} armed={snap.armed} mode={snap.mode} ✅")

    # 签名帧与未知数据原字节透传
    fake.received.clear()
    signed = bytearray(command_long(22, 5.0))
    signed[2] = 0x01
    signed.extend(b"\x11" * 13)
    qgc.sendto(bytes(signed), ("127.0.0.1", RELAY_PORT))
    wait_for(lambda: fake.received, message="签名帧未转发")
    assert fake.received[0] == bytes(signed), "签名帧必须字节级保留"

    fake.received.clear()
    unknown = b"\x00\x01not-a-mavlink-frame"
    qgc.sendto(unknown, ("127.0.0.1", RELAY_PORT))
    wait_for(lambda: fake.received, message="未知数据未转发")
    assert fake.received[0] == unknown, "未知数据必须字节级保留"
    print("  签名帧 / 未知数据字节级保留 ✅")

    # 默认无高度偏置
    fake.received.clear()
    qgc.sendto(command_long(22, 5.0), ("127.0.0.1", RELAY_PORT))
    wait_for(lambda: fake.received, message="命令未到达")
    frames, _ = parse_frames(fake.received[0])
    assert abs(decode_message(frames[0]).param7 - 5.0) < 1e-6, "默认配置不应改写高度"
    print("  默认配置不改写高度 ✅")


def test_explicit_demo(fake: FakePx4, qgc: socket.socket) -> None:
    relay = make_relay(modify=True, offset=5.0)
    relay.start()
    time.sleep(0.1)
    try:
        fake.received.clear()
        qgc.sendto(command_long(22, 5.0), ("127.0.0.1", RELAY_PORT))
        wait_for(lambda: fake.received, message="演示模式命令未到达")
        frames, _ = parse_frames(fake.received[0])
        value = decode_message(frames[0]).param7
        assert abs(value - 10.0) < 1e-6, value
        assert relay.stats["modified"] == 1, relay.stats
        print("  显式启用演示后高度 5 → 10 m（仅演示路径） ✅")
    finally:
        relay.stop()


def main() -> None:
    fake = FakePx4()
    fake.start()
    qgc = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    qgc.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    qgc.bind((QGC_IP, QGC_PORT))

    relay = make_relay()
    relay.start()
    time.sleep(0.1)
    try:
        test_bidirectional(relay, fake, qgc)
    finally:
        relay.stop()
        assert not relay.running, "停止后中继仍在运行"
        print("  停止后线程已清理 ✅")

    test_explicit_demo(fake, qgc)

    qgc.close()
    fake.close()
    print(f"  最终统计: {relay.stats}")
    print("双向回环测试全部通过 ✅")


if __name__ == "__main__":
    main()
