"""真实 PX4 1.14.4 SIH SITL + 透明中继 + 统一控制服务。

在隔离网络命名空间运行（不改宿主规则，也不连接宿主上已有的 SITL）：

    unshare -Urn --map-root-user bash -c 'ip link set lo up; \\
        PX4_DIR=/home/wyj/px4/PX4-Autopilot-1.14.4 python3 -B tests/sitl_firmware.py'

假 GCS 走原端口 14550，PX4 走 18570；中继为正式 nfqueue 后端。覆盖：
Arm/Takeoff（QGC 命令透传）、Agent OFFBOARD 速度动作与 HOLD 退出、
QGC 抢占、QGC 降落、参数读取、任务上传/下载。不是 QGC 图形界面测试。
"""

from __future__ import annotations

import os
import json
import hashlib
import tempfile
import shutil
import signal
import socket
import struct
import subprocess
import threading
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pymavlink.dialects.v20 import common as m  # noqa: E402

from qgc_agent.config import AppConfig, LinkConfig  # noqa: E402
from qgc_agent.control import ControlRequest  # noqa: E402
from qgc_agent.events import DIRECTION_DOWN, DIRECTION_UP, PacketEvent  # noqa: E402
from qgc_agent.mavlink_codec import decode_frames_safe  # noqa: E402
from qgc_agent.relay import Relay  # noqa: E402
from qgc_agent.runtime import Runtime  # noqa: E402
from qgc_agent.telemetry import TelemetryStore, VehicleKey  # noqa: E402
from test_mcp import McpProc  # noqa: E402

QGC = ("127.0.0.1", 14550)
PX4 = ("127.0.0.1", 18570)
KEY = VehicleKey("primary", 1, 1)
AUTO_LOITER = (4 << 16) | (3 << 24)


def build(msg, sysid=255, compid=190) -> bytes:
    enc = m.MAVLink(None, srcSystem=sysid, srcComponent=compid)
    return bytes(msg.pack(enc))


def command(cmd: int, p1=0.0, p2=0.0, p3=0.0, p4=0.0, p5=0.0, p6=0.0, p7=0.0) -> bytes:
    return build(m.MAVLink_command_long_message(
        1, 1, cmd, 0, p1, p2, p3, p4, p5, p6, p7))


def wait_for(condition, message: str, timeout: float = 30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError(message)


class Gcs:
    """持续接收/发心跳的后台 GCS；避免长等待时 UDP 缓冲溢出丢失响应。"""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(QGC)
        self.sock.settimeout(0.1)
        self.messages = []
        self.raws = []
        self.running = True
        self.thread = threading.Thread(target=self._loop, name="fake-gcs", daemon=True)
        self.thread.start()

    def send(self, raw: bytes) -> None:
        self.sock.sendto(raw, PX4)

    def _loop(self) -> None:
        last_heartbeat = 0.0
        while self.running:
            now = time.monotonic()
            if now - last_heartbeat >= 0.5:
                last_heartbeat = now
                try:
                    self.send(build(m.MAVLink_heartbeat_message(
                        6, 8, 0, 0, 4, 3), 255, 190))
                except OSError:
                    return
            try:
                data = self.sock.recvfrom(65535)[0]
            except socket.timeout:
                continue
            except OSError:
                return
            self.raws.append(data)
            for _frame, msg in decode_frames_safe(data)[0]:
                if msg is not None:
                    self.messages.append((time.monotonic(), msg))

    def wait_msg(self, predicate, message: str, timeout: float = 10.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            for ts, msg in list(self.messages):
                if predicate(msg):
                    return msg
            time.sleep(0.02)
        raise AssertionError(message)

    def command_ack(self, cmd: int) -> int:
        msg = self.wait_msg(
            lambda x: x.get_type() == "COMMAND_ACK" and int(x.command) == cmd,
            f"未收到 command {cmd} 的 ACK", 10)
        return int(msg.result)

    def close(self) -> None:
        self.running = False
        self.thread.join(timeout=1)
        self.sock.close()


def start_px4(px4_dir: Path, log_path: Path):
    build_dir = px4_dir / "build/px4_sitl_default"
    binary = build_dir / "bin/px4"
    if not binary.exists():
        raise RuntimeError(f"未找到 SITL 二进制：{binary}")
    env = dict(os.environ, PX4_SIM_MODEL="sihsim_quadx", PX4_SIMULATOR="sihsim",
               PX4_HOME_LAT="47.397742", PX4_HOME_LON="8.545594",
               PX4_HOME_ALT="488")
    run_dir = log_path.parent / "px4-runtime"
    run_dir.mkdir()
    shutil.copytree(build_dir / "etc", run_dir / "etc")
    # Runtime state is private; use only immutable executables from the build.
    env["PATH"] = str(build_dir / "bin") + os.pathsep + env.get("PATH", "")
    metadata = {"binary": str(binary), "sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
                "cwd": str(run_dir), "argv": [str(binary), "-s", "etc/init.d-posix/rcS"]}
    (log_path.parent / "px4-launch.json").write_text(json.dumps(metadata, indent=2))
    log = open(log_path, "w")
    # stdin 保持打开的管道，避免 pxh 在 EOF 后刷屏。
    process = subprocess.Popen(
        [str(binary), "-s", "etc/init.d-posix/rcS"], cwd=run_dir, env=env,
        stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
        start_new_session=True)
    return process, log


def px4_main_mode(store: TelemetryStore) -> str:
    snap = store.snapshot(KEY)
    return snap.mode if snap else ""


def main() -> None:
    if os.geteuid() != 0 or Path("/proc/self/uid_map").read_text().split() == ["0", "0", "4294967295"]:
        raise RuntimeError("只在 unshare -Urn 内运行")
    px4_dir = Path(os.environ.get("PX4_DIR", "/home/wyj/px4/PX4-Autopilot-1.14.4"))
    artifact_dir = Path(tempfile.mkdtemp(prefix="qgc-agent-firmware-"))
    print(f"Evidence: {artifact_dir}", flush=True)
    log_path = artifact_dir / "px4.log"
    gcs = Gcs()
    store = TelemetryStore(link_id="primary", heartbeat_stale_s=3.0, stale_control_s=0.5)
    link = LinkConfig(px4_addresses=[PX4[0]], px4_port=PX4[1],
                      qgc_addresses=[QGC[0]], qgc_port=QGC[1])
    relay = Relay(config=link, backend="nfqueue", telemetry=store)
    runtime = service = mcp_client = None
    process = log = None
    try:
        relay.start()
        process, log = start_px4(px4_dir, log_path)

        def heard_px4() -> bool:
            return store.snapshot(KEY) is not None

        def wait_px4(timeout=30):
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if heard_px4():
                    return
                time.sleep(0.05)
            raise AssertionError("未收到 PX4 心跳")

        wait_px4()
        # 请求 EXTENDED_SYS_STATE，用于 IN_AIR/ON_GROUND 判断。
        gcs.send(command(511, 245, 200000))
        wait_for(lambda: store.snapshot(KEY).landed_state is not None,
                 "未收到 EXTENDED_SYS_STATE", 10)
        wait_for(lambda: relay.stats["qgc_to_px4"] > 0 and relay.stats["px4_to_qgc"] > 0,
                 "双向计数未增长", 5)
        wait_for(lambda: store.snapshot(KEY).position_ned is not None
                 and store.snapshot(KEY).velocity_ned is not None,
                 "未收到本地位置/速度", 10)
        time.sleep(8.0)  # SIH/EKF 与 preflight checks 需要约 10 s 才接受解锁

        # 1) QGC 原始命令：解锁 + 起飞。
        for attempt in range(25):
            gcs.messages.clear()
            gcs.send(command(400, 1))
            try:
                result = gcs.command_ack(400)
            except AssertionError as exc:
                print("arm ack timeout", attempt)
                continue
            for _ts, msg in list(gcs.messages):
                if msg.get_type() == "STATUSTEXT":
                    print("PX4:", str(msg.text).strip())
            snap = store.snapshot(KEY)
            print(f"arm attempt {attempt}: result={result} armed={snap.armed} "
                  f"mode={snap.mode} status={snap.system_status} "
                  f"pos={snap.position_ned.value if snap.position_ned else None}")
            if result == 0:
                break
            time.sleep(1.0)
        wait_for(lambda: store.snapshot(KEY).armed, "遥测未确认解锁", 10)
        gcs.send(command(22, 0, 0, 0, 0, 0, 0, 5))
        assert gcs.command_ack(22) == 0
        wait_for(lambda: (store.snapshot(KEY).landed_state.value == "IN_AIR"
                          and store.snapshot(KEY).position_ned.value[2] < -1.5),
                 "未起飞/未达到 1.5m", 40)
        wait_for(lambda: px4_main_mode(store) in ("AUTO.LOITER", "AUTO_LOITER"), "未进入悬停", 20)
        print("PASS SITL: QGC 原端口 Arm/Takeoff 透传，PX4 进入 AUTO_LOITER，双向遥测正常")

        # 2) Agent 复杂控制：OFFBOARD 速度 → HOLD。
        runtime = Runtime(AppConfig(link=link, skills_root=str(artifact_dir / "skills")),
                          relay=relay, telemetry=store, manage_link=False,
                          socket_path=str(artifact_dir / "runtime.sock"))
        runtime.start()
        service = runtime.control
        start = store.snapshot(KEY).position_ned.value
        result = service.submit(ControlRequest(
            vehicle=KEY, kind="velocity", source="test", frame="LOCAL_NED",
            vector=(0.6, 0.0, 0.0), duration_s=2.0))
        wait_for(lambda: service.status()["active"] is not None, "动作未登记", 3)
        wait_for(lambda: service.status()["recent"][-1]["state"] == "active", "未进入 OFFBOARD", 15)
        assert px4_main_mode(store) == "OFFBOARD"
        wait_for(lambda: service.status()["recent"][-1]["terminal"], "动作未结束", 20)
        last = service.status()["recent"][-1]
        assert last["state"] == "completed", last
        assert last["stop_confirmed"], last
        end = store.snapshot(KEY).position_ned.value
        # LOCAL_NED vx commands north (x), not east (y).
        delta = tuple(b - a for a, b in zip(start, end))
        print(f"Motion evidence: start_ned={start} end_ned={end} delta_ned={delta} "
              f"velocity_ned={store.snapshot(KEY).velocity_ned.value} action={last}")
        moved = delta[0]
        assert moved > 0.25, f"PX4 实际位移不足：{moved:.3f} m"
        print(f"PASS SITL: Agent OFFBOARD 速度动作实际向北移动 {moved:.2f} m，HOLD 退出确认")

        # 通过真实 stdio MCP → Runtime IPC → 子进程 Skill → ControlService 画几何路径。
        mcp_client = McpProc(runtime.socket_path)
        tools = mcp_client.request("tools/list")["result"]["tools"]
        assert {"geometry.plan", "geometry.start"} <= {item["name"] for item in tools}
        geometries = (("画 r=10m 的圆", "circle", 12.0),
                      ("画边长 5m 的方", "square", 3.0))
        only_shape = os.environ.get("QGC_AGENT_GEOMETRY_SHAPE")
        for instruction, shape, min_span in geometries:
            if only_shape and shape != only_shape:
                continue
            planned = mcp_client.request("tools/call", {"name": "geometry.plan",
                "arguments": {"instruction": instruction}})["result"]
            assert planned["isError"] is False, planned
            initial = store.snapshot(KEY).position_ned.value
            started = mcp_client.request("tools/call", {"name": "geometry.start",
                "arguments": {"instruction": instruction, "vehicle": KEY.to_dict()}})["result"]
            assert started["isError"] is False, started
            wait_for(lambda: service.active_action_id() is not None,
                     f"{shape} Skill 未提交动作", 10)
            action_id = service.active_action_id()
            samples = []
            deadline = time.monotonic() + 85
            while time.monotonic() < deadline:
                snap = store.snapshot(KEY)
                if snap and snap.position_ned:
                    samples.append([round(time.monotonic(), 3), *snap.position_ned.value])
                result = service.status(action_id)
                if result.get("terminal"):
                    break
                time.sleep(.1)
            else:
                raise AssertionError(f"{shape} 动作超时")
            final = store.snapshot(KEY).position_ned.value
            relative = [[p[1] - initial[0], p[2] - initial[1]] for p in samples]
            spans = [max(p[i] for p in relative) - min(p[i] for p in relative) for i in (0, 1)]
            closure = ((final[0] - initial[0]) ** 2 + (final[1] - initial[1]) ** 2) ** .5
            (artifact_dir / f"geometry-{shape}.json").write_text(json.dumps({
                "instruction": instruction, "action": result, "start_ned": initial,
                "end_ned": final, "span_xy_m": spans, "closure_m": closure,
                "samples_ned": samples}, ensure_ascii=False))
            print(f"Geometry evidence {shape}: action={result['state']} spans={spans} "
                  f"closure={closure:.2f}m samples={len(samples)}", flush=True)
            assert result["state"] == "completed" and result["stop_confirmed"], result
            assert min(spans) >= min_span and closure < 2.5, (shape, spans, closure)
            print(f"PASS SITL: MCP→Skill→ControlService {shape} 实际轨迹、闭合与 HOLD 确认")
            stopped = mcp_client.request("tools/call", {"name": "skill.stop",
                "arguments": {"skill_id": "geometry"}})["result"]
            assert stopped["isError"] is False, stopped
        mcp_client.close()
        mcp_client = None

        # 3) QGC 抢占：动作执行中由 QGC 切回 AUTO_LOITER。
        service.submit(ControlRequest(
            vehicle=KEY, kind="velocity", source="test", frame="LOCAL_NED",
            vector=(0.3, 0.0, 0.0), duration_s=10.0))
        wait_for(lambda: service.status()["recent"][-1]["state"] == "active", "第二次未进入 OFFBOARD", 15)
        time.sleep(0.5)
        gcs.send(build(m.MAVLink_set_mode_message(1, 1, AUTO_LOITER)))
        wait_for(lambda: service.status()["recent"][-1]["state"] == "preempted",
                 "QGC 抢占未生效", 5)
        count = relay.stats["injected"]
        time.sleep(0.8)
        assert relay.stats["injected"] == count, "抢占后仍有 Agent 注入"
        wait_for(lambda: px4_main_mode(store) in ("AUTO.LOITER", "AUTO_LOITER"),
                 "PX4 未退出 OFFBOARD", 10)
        print("PASS SITL: QGC SET_MODE 抢占，Agent 停止注入，PX4 离开 OFFBOARD")

        # 4) QGC 降落命令透传与落地确认。
        service.cancel()
        gcs.send(command(21))
        assert gcs.command_ack(21) == 0
        wait_for(lambda: (store.snapshot(KEY).landed_state is not None
                          and store.snapshot(KEY).landed_state.value == "ON_GROUND"),
                 "未确认落地", 40)
        wait_for(lambda: not store.snapshot(KEY).armed, "落地后未自动上锁", 15)
        print("PASS SITL: QGC LAND 透传，落地状态确认并自动上锁")

        # 5) 参数读取。
        gcs.send(build(m.MAVLink_param_request_read_message(
            1, 1, b"SYS_AUTOSTART", -1)))
        try:
            value = gcs.wait_msg(
                lambda x: x.get_type() == "PARAM_VALUE"
                and str(getattr(x, "param_id", "")).rstrip("\x00") == "SYS_AUTOSTART",
                "未收到 SYS_AUTOSTART 参数", 10)
        except AssertionError:
            print("received types:", sorted({str(mm.get_type()) for _t, mm in gcs.messages}))
            for _t, mm in gcs.messages[-30:]:
                print("MSG", mm.get_type(), getattr(mm, "param_id", ""), getattr(mm, "text", ""))
            raise
        raw_value = float(value.param_value)
        bytewise = struct.unpack("<i", struct.pack("<f", raw_value))[0]
        assert abs(raw_value - 10040) < 1e-3 or bytewise == 10040, (
            raw_value, bytewise)
        print(f"  SYS_AUTOSTART 值编码：float={raw_value} bytewise={bytewise}")
        print("PASS SITL: QGC 参数读取经中继返回 SYS_AUTOSTART=10040")

        # 6) 任务上传 + 下载（QGC 任务协议）。
        gcs.messages.clear()
        gcs.send(build(m.MAVLink_mission_count_message(1, 1, 1, 0)))
        req = gcs.wait_msg(lambda x: x.get_type() in ("MISSION_REQUEST_INT", "MISSION_REQUEST"),
                           "未收到 MISSION_REQUEST", 10)
        gcs.send(build(m.MAVLink_mission_item_int_message(
            1, 1, 0, 6, 16, 0, 0, 0.0, 0.0, 0.0, 0.0,
            int(47.3980000 * 1e7), int(8.5455000 * 1e7), 20.0, 0)))
        ack = gcs.wait_msg(lambda x: x.get_type() == "MISSION_ACK", "未收到 MISSION_ACK", 10)
        assert int(ack.type) == 0, int(ack.type)
        gcs.messages.clear()
        gcs.send(build(m.MAVLink_mission_request_list_message(1, 1, 0)))
        count = gcs.wait_msg(lambda x: x.get_type() == "MISSION_COUNT", "未收到 MISSION_COUNT", 10)
        assert int(count.count) >= 1
        gcs.send(build(m.MAVLink_mission_request_int_message(1, 1, 0, 0)))
        item = gcs.wait_msg(lambda x: x.get_type() in ("MISSION_ITEM_INT", "MISSION_ITEM"),
                            "未下载到任务项", 10)
        assert int(item.command) == 16
        gcs.send(build(m.MAVLink_mission_ack_message(1, 1, 0, 0)))
        print("PASS SITL: 任务上传/下载经中继往返，任务项命令 16 保留")

        assert relay.stats["errors"] == 0
        print("SITL firmware checks passed (SIH, nfqueue transparent relay, fake GCS)")
    finally:
        if mcp_client is not None:
            mcp_client.close()
        if runtime is not None:
            try:
                runtime.stop()
            except Exception:
                pass
        try:
            relay.stop()
        except Exception as exc:
            print("relay stop error:", exc, file=sys.stderr)
        if process is not None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=8)
            except Exception:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=5)
                except Exception:
                    pass
        if log is not None:
            log.close()
        gcs.close()


if __name__ == "__main__":
    main()
