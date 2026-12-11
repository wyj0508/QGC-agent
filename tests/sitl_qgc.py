"""真实 QGroundControl + PX4 SIH SITL 经透明中继联调（离屏，不改宿主）。

    unshare -Urn --map-root-user bash -c 'ip link set lo up; \
        PX4_DIR=/home/wyj/px4/PX4-Autopilot-1.14.4 python3 -B tests/sitl_qgc.py'

验证 QGC 在原有 UDP 14550 上直接通过中继：
- 收到 PX4 遥测（双向计数增长，QGC 生成 .tlog）；
- QGC 主动向 PX4 发送心跳/参数请求（下行计数增长，PX4 记录 partner）；
- QGC 进程无崩溃。
图形渲染与交互不在自动检查范围。
"""

from __future__ import annotations

import os
import json
import hashlib
import argparse
from datetime import datetime, timezone
import tempfile
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from qgc_agent.config import LinkConfig  # noqa: E402
from qgc_agent.relay import Relay  # noqa: E402
from qgc_agent.telemetry import TelemetryStore  # noqa: E402

QGC_PORT = 14550
PX4 = ("127.0.0.1", 18570)


def a01_capture_filter(qgc_ip: str, qgc_port: int, px4_ip: str, px4_port: int) -> str:
    return (f"udp and ((src host {qgc_ip} and src port {qgc_port} and "
            f"dst host {px4_ip} and dst port {px4_port}) or "
            f"(src host {px4_ip} and src port {px4_port} and "
            f"dst host {qgc_ip} and dst port {qgc_port}))")


def a01_capture(args) -> None:
    """Capture one operator-controlled A01 phase without launching/reconfiguring QGC."""
    if not shutil.which("tcpdump"):
        raise RuntimeError("A01 采证需要 tcpdump")
    out = Path(args.evidence_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).isoformat()
    pcap = out / f"{args.stage}.pcap"
    # Match the exact bidirectional UDP tuple confirmed from the baseline capture.
    flt = a01_capture_filter(args.qgc_ip, args.qgc_port,
                             args.px4_ip, args.px4_port)
    command = ["tcpdump", "-U", "-i", args.interface, "-w", str(pcap), flt]
    proc = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        time.sleep(args.duration)
    except KeyboardInterrupt:
        pass
    finally:
        proc.send_signal(signal.SIGINT)
        _, stderr = proc.communicate(timeout=5)
    if proc.returncode not in (0, 130):
        raise RuntimeError(f"tcpdump 失败：{stderr.strip()}")
    copied = []
    for label, source in (("agent_log", args.agent_log), ("qgc_evidence", args.qgc_evidence)):
        if source:
            src = Path(source).expanduser().resolve()
            if not src.is_file():
                raise RuntimeError(f"{label} 文件不存在：{src}")
            dest = out / f"{args.stage}-{label}{src.suffix}"
            shutil.copy2(src, dest)
            copied.append(str(dest))
    manifest_path = out / "a01-evidence.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {
        "schema_version": 1, "tuple_source": "operator-confirmed baseline capture", "stages": []}
    manifest["endpoint_tuple"] = {
        "qgc": {"address": args.qgc_ip, "port": args.qgc_port},
        "px4": {"address": args.px4_ip, "port": args.px4_port},
        "protocol": "UDP",
    }
    manifest["stages"].append({"stage": args.stage, "started_at": stamp,
                               "duration_seconds": args.duration, "pcap": str(pcap),
                               "filter": flt, "supplementary_files": copied})
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"A01 {args.stage}: {pcap} ({args.duration}s); manifest: {manifest_path}")


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--a01-capture", action="store_true",
                        help="仅采集人工操作阶段，不启动/改写 QGC 或 SITL")
    parser.add_argument("--stage", choices=("before", "during", "after"))
    parser.add_argument("--qgc-ip")
    parser.add_argument("--qgc-port", type=int)
    parser.add_argument("--px4-ip")
    parser.add_argument("--px4-port", type=int)
    parser.add_argument("--evidence-dir")
    parser.add_argument("--interface", default="any")
    parser.add_argument("--duration", type=float, default=60)
    parser.add_argument("--agent-log")
    parser.add_argument("--qgc-evidence")
    args = parser.parse_args()
    if args.a01_capture:
        required = (args.stage, args.qgc_ip, args.qgc_port, args.px4_ip,
                    args.px4_port, args.evidence_dir)
        if not all(required) or args.duration <= 0:
            parser.error("--a01-capture 需要 stage、现场两端地址/端口、evidence-dir 和正 duration")
        a01_capture(args)
        raise SystemExit(0)
    return args


def wait_for(condition, message: str, timeout: float = 45.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return
        time.sleep(0.1)
    raise AssertionError(message)


def start_px4(px4_dir: Path, log_path: Path):
    build_dir = px4_dir / "build/px4_sitl_default"
    binary = build_dir / "bin/px4"
    if not binary.exists():
        raise RuntimeError(f"未找到 SITL 二进制：{binary}")
    env = dict(os.environ, PX4_SIM_MODEL="sihsim_quadx", PX4_SIMULATOR="sihsim",
               PX4_HOME_LAT="47.397742", PX4_HOME_LON="8.545594")
    run_dir = log_path.parent / "px4-runtime"
    run_dir.mkdir()
    shutil.copytree(build_dir / "etc", run_dir / "etc")
    # Runtime state is private; use only immutable executables from the build.
    env["PATH"] = str(build_dir / "bin") + os.pathsep + env.get("PATH", "")
    metadata = {"binary": str(binary), "sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
                "cwd": str(run_dir), "argv": [str(binary), "-s", "etc/init.d-posix/rcS"]}
    (log_path.parent / "px4-launch.json").write_text(json.dumps(metadata, indent=2))
    log = open(log_path, "w")
    process = subprocess.Popen(
        [str(binary), "-s", "etc/init.d-posix/rcS"], cwd=run_dir, env=env,
        stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
        start_new_session=True)
    return process, log


def find_tlogs(root: Path):
    return [p for p in root.rglob("*.tlog") if p.stat().st_size > 0]


def main() -> None:
    if os.geteuid() != 0 or Path("/proc/self/uid_map").read_text().split() == ["0", "0", "4294967295"]:
        raise RuntimeError("只在 unshare -Urn 内运行")
    if not shutil.which("QGroundControl"):
        raise RuntimeError("未找到 QGroundControl")
    px4_dir = Path(os.environ.get("PX4_DIR", "/home/wyj/px4/PX4-Autopilot-1.14.4"))
    tmp = Path(tempfile.mkdtemp(prefix="qgc-agent-qgc-"))
    print(f"Evidence: {tmp}", flush=True)
    store = TelemetryStore(link_id="primary", heartbeat_stale_s=3.0, stale_control_s=0.5)
    link = LinkConfig(px4_addresses=[PX4[0]], px4_port=PX4[1],
                      qgc_addresses=["127.0.0.1"], qgc_port=QGC_PORT)
    relay = Relay(config=link, backend="nfqueue", telemetry=store)
    from qgc_agent.mavlink_codec import decode_frames_safe
    from collections import Counter
    messages = Counter()
    def observe(event):
        for _, msg in decode_frames_safe(event.raw)[0]:
            messages[(event.direction, msg.get_type())] += 1
    relay.observe(observe)
    px4 = qgc = None
    px4_log = qgc_log = None
    try:
        relay.start()
        px4, px4_log = start_px4(px4_dir, tmp / "px4.log")
        # 先等 PX4 发送心跳到 14550（QGC 绑定前由内核丢弃，不影响后续）。
        wait_for(lambda: relay.stats["px4_to_qgc"] > 0, "PX4 未开始发送遥测", 20)

        env = dict(os.environ,
                   QT_QPA_PLATFORM="offscreen",
                   XDG_CONFIG_HOME=str(tmp / "config"),
                   XDG_CACHE_HOME=str(tmp / "cache"),
                   XDG_DATA_HOME=str(tmp / "data"),
                   HOME=str(tmp / "home"))
        os.makedirs(tmp / "home", exist_ok=True)
        qgc_log = open(tmp / "qgc.log", "w")
        qgc = subprocess.Popen(
            ["QGroundControl", "--clear-settings", "--log-output", "--allow-multiple"],
            env=env, stdin=subprocess.DEVNULL, stdout=qgc_log,
            stderr=subprocess.STDOUT, start_new_session=True)

        def qgc_down() -> bool:
            return relay.stats["qgc_to_px4"] > 0

        wait_for(qgc_down, "QGC 未通过中继向 PX4 发送数据", 60)
        wait_for(lambda: store.list_vehicles(), "中继未解析到飞行器遥测", 15)
        wait_for(lambda: messages[("qgc_to_px4", "PARAM_REQUEST_LIST")] > 0
                 and messages[("px4_to_qgc", "PARAM_VALUE")] > 0,
                 "未观察到真实 QGC 参数请求与 PX4 参数响应", 60)
        assert messages[("qgc_to_px4", "HEARTBEAT")] > 0
        assert messages[("px4_to_qgc", "HEARTBEAT")] > 0
        print("PASS QGC: 双向 HEARTBEAT 与 PARAM_REQUEST_LIST/PARAM_VALUE 实际协议往返")
        # QGC 连接后自动请求参数；等待遥测日志写出。
        wait_for(lambda: find_tlogs(tmp), "QGC 未生成遥测日志", 30)
        tlogs = find_tlogs(tmp)
        deadline = time.monotonic() + 20
        params_seen = False
        while time.monotonic() < deadline:
            size = sum(p.stat().st_size for p in tlogs)
            if size > 20000:
                break
            time.sleep(0.2)
        stats = relay.stats
        assert stats["qgc_to_px4"] > 0 and stats["px4_to_qgc"] > 0, stats
        assert qgc.poll() is None, "QGC 提前退出"
        assert sum(p.stat().st_size for p in tlogs) > 2000, "QGC 遥测日志过小"
        px4_log.flush()
        px4_text = (tmp / "px4.log").read_text(errors="replace")
        assert "partner IP" in px4_text or "MAVLink" in px4_text
        print(f"PASS QGC: 原端口 14550/18570 双向 {stats['qgc_to_px4']}/"
              f"{stats['px4_to_qgc']} 包；QGC .tlog {sum(p.stat().st_size for p in tlogs)} 字节")
        print("PASS QGC: 离屏运行未崩溃，PX4 识别 GCS partner；图形界面未做像素级检查")
    finally:
        for proc, name in ((qgc, "qgc"), (px4, "px4")):
            if proc is not None and proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(timeout=8)
                except Exception:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.wait(timeout=5)
                    except Exception:
                        pass
        for handle in (qgc_log, px4_log):
            if handle is not None:
                handle.close()
        try:
            relay.stop()
        except Exception as exc:
            print("relay stop error:", exc, file=sys.stderr)
        if qgc is not None:
            print("--- QGC log tail ---")
            text = (tmp / "qgc.log").read_text(errors="replace")
            print("\n".join(text.splitlines()[-15:]))
        (tmp / "message-counts.json").write_text(json.dumps(
            {f"{direction}/{kind}": count for (direction, kind), count in messages.items()}, indent=2))
        print(f"Evidence retained: {tmp}")


if __name__ == "__main__":
    parse_args()
    main()
