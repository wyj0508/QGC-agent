"""诊断：验证 NAT redirect 对“规则生效前已存在的 UDP 流”是否失效（conntrack 行为）。

在隔离 netns 中运行：
    unshare -Urn --map-root-user bash -c 'ip link set lo up; python3 tests/ns_conntrack_check.py'

预期输出：
    旧流第二次发送时，假 PX4 直接收到 param7=5（未被改写）→ 说明 redirect 对旧流无效。
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pymavlink.dialects.v20 import common as m2  # noqa: E402

from qgc_agent.mavlink_codec import decode_message, parse_frames  # noqa: E402
from qgc_agent.relay import Relay  # noqa: E402

PX4_PORT = 18570
QGC_PORT = 14550
RELAY_PORT = 14560
UPSTREAM_PORT = 14562

RULES = f"""table ip qgcagent
delete table ip qgcagent
table ip qgcagent {{
    chain output {{
        type nat hook output priority -100; policy accept;
        udp sport {UPSTREAM_PORT} return
        ip daddr 127.0.0.1 udp dport {PX4_PORT} redirect to :{RELAY_PORT}
    }}
}}
"""


class FakePx4(threading.Thread):
    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("0.0.0.0", PX4_PORT))
        self.sock.settimeout(0.2)
        self.stop = threading.Event()
        self.received: list[bytes] = []

    def run(self) -> None:
        replied = False
        while not self.stop.is_set():
            try:
                data, addr = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            self.received.append(data)
            if not replied:
                # 回一个心跳，让这条 UDP 流进入 ESTABLISHED（模拟真实 PX4 的双向通信）
                reply = m2.MAVLink(None)
                reply.seq = 1
                reply.srcSystem = 1
                reply.srcComponent = 1
                hb = bytes(m2.MAVLink_heartbeat_message(
                    type=2, autopilot=12, base_mode=0, custom_mode=0,
                    system_status=4, mavlink_version=3,
                ).pack(reply))
                self.sock.sendto(hb, addr)
                replied = True


def takeoff(param7: float) -> bytes:
    mav = m2.MAVLink(None)
    mav.seq = 1
    mav.srcSystem = 255
    mav.srcComponent = 190
    return bytes(m2.MAVLink_command_long_message(
        target_system=1, target_component=1, command=22, confirmation=0,
        param1=0, param2=0, param3=0, param4=0, param5=0, param6=0, param7=param7,
    ).pack(mav))


def main() -> int:
    if os.geteuid() != 0:
        print("请在 user namespace 内以 root 运行")
        return 2

    fake = FakePx4()
    fake.start()

    qgc = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    qgc.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    qgc.bind(("127.0.0.1", QGC_PORT))

    # 1) 规则生效前建立“旧流”
    qgc.sendto(takeoff(1.0), ("127.0.0.1", PX4_PORT))
    qgc.settimeout(1.0)
    try:
        qgc.recvfrom(65535)  # 收下 PX4 的回包，让 conntrack 进入双向 ESTABLISHED
    except socket.timeout:
        pass
    time.sleep(0.2)
    assert fake.received, "旧流直连失败"
    msg = decode_message(parse_frames(fake.received[-1])[0][0])
    print(f"旧流第一次发送：PX4 收到 param7={msg.param7:.2f}（直连，符合预期）")

    # 2) 下发 redirect 规则，启动中继
    with open("/tmp/ct_check.nft", "w") as fh:
        fh.write(RULES)
    r = subprocess.run(["nft", "-f", "/tmp/ct_check.nft"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    relay = Relay("127.0.0.1", PX4_PORT, RELAY_PORT, UPSTREAM_PORT, 3.0,
                  on_log=lambda l, t: None)
    relay.start()
    time.sleep(0.2)

    # 3) 同一条旧流再发一次
    fake.received.clear()
    qgc.sendto(takeoff(5.0), ("127.0.0.1", PX4_PORT))
    time.sleep(0.5)

    msg = decode_message(parse_frames(fake.received[-1])[0][0])
    print(f"旧流第二次发送：PX4 收到 param7={msg.param7:.2f}")
    print(f"中继统计：{relay.stats}")

    relay.stop()
    subprocess.run(["nft", "delete", "table", "ip", "qgcagent"], capture_output=True)
    if abs(msg.param7 - 8.0) < 1e-6:
        print("结论：旧流也被正确重定向（conntrack 不是问题）")
    else:
        print("结论：旧流绕过了 redirect（说明 conntrack 旧条目导致 NAT 失效）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
