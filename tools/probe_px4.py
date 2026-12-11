"""诊断工具：临时扮演一个 PX4，监听 18570，验证 QGC-Agent 中继链路是否在工作。

用途（在 QGC-Agent 已启动、真实 PX4 未运行时）：
    python3 tools/probe_px4.py

它会：
1. 绑定 0.0.0.0:18570（如果真实 PX4 在跑会绑定失败）；
2. 每秒给 QGC(127.0.0.1:14550) 发一个心跳，让 QGC 把目标学到 18570；
3. 打印收到的所有 MAVLink 报文（经过 QGC-Agent 转发过来的 QGC 报文就能看到）；
4. 2 秒后自己发一条 NAV_TAKEOFF(param7=5)，看收到的是不是被改成了 8。
"""

from __future__ import annotations

import os
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pymavlink.dialects.v20 import common as m2  # noqa: E402

from qgc_agent.protocol.mavlink_codec import decode_message, parse_frames  # noqa: E402

DURATION = 20.0


def main() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("0.0.0.0", 18570))
    except OSError as exc:
        print(f"绑定 18570 失败（真实 PX4 可能在跑）：{exc}")
        return 1
    sock.settimeout(0.5)

    def heartbeat_seq(seq: int) -> bytes:
        mav = m2.MAVLink(None)
        mav.seq = seq
        mav.srcSystem = 1
        mav.srcComponent = 1
        return bytes(
            m2.MAVLink_heartbeat_message(
                type=2, autopilot=12, base_mode=0, custom_mode=0,
                system_status=4, mavlink_version=3,
            ).pack(mav)
        )

    # 给 QGC 发心跳，让 QGC 学会目标地址 127.0.0.1:18570
    for seq in range(3):
        sock.sendto(heartbeat_seq(seq), ("127.0.0.1", 14550))
        time.sleep(0.2)

    # 2 秒后伪造一条“QGC 起飞 param7=5”的指令，看看经过中继后是否变成 8
    test_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    test_sock.bind(("127.0.0.1", 0))
    mav = m2.MAVLink(None)
    mav.seq = 42
    mav.srcSystem = 255
    mav.srcComponent = 190
    takeoff = bytes(
        m2.MAVLink_command_long_message(
            target_system=1, target_component=1, command=22, confirmation=0,
            param1=0, param2=0, param3=0, param4=0, param5=0, param6=0, param7=5.0,
        ).pack(mav)
    )

    start = time.time()
    sent_test = False
    seen = 0
    try:
        while time.time() - start < DURATION:
            if not sent_test and time.time() - start > 2.0:
                test_sock.sendto(takeoff, ("127.0.0.1", 18570))
                sent_test = True
                print("[probe] 已发送测试起飞指令 param7=5.00 → 127.0.0.1:18570")

            # 持续给 QGC 发心跳
            sock.sendto(heartbeat_seq(int(time.time()) & 0xFF), ("127.0.0.1", 14550))

            try:
                data, addr = sock.recvfrom(65535)
            except socket.timeout:
                continue

            frames, _ = parse_frames(data)
            for frame in frames:
                try:
                    msg = decode_message(frame)
                except Exception as exc:  # noqa: BLE001
                    print(f"[probe] 收到无法解析的帧 from {addr}: {exc}")
                    continue
                extra = ""
                if msg.get_type() == "COMMAND_LONG":
                    extra = f" command={msg.command} param7={msg.param7:.2f}"
                elif msg.get_type() == "COMMAND_INT":
                    extra = f" command={msg.command} z={msg.z:.2f}"
                print(f"[probe] 收到 {msg.get_type()}{extra}  from {addr}")
                seen += 1
    finally:
        sock.close()
        test_sock.close()

    print(f"[probe] 结束，共收到 {seen} 条报文")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
