"""SITL: Agent 以用户原句执行解锁起飞和逆时针圆轨迹。

    unshare -Urn --map-root-user bash -c 'ip link set lo up; \
      PX4_DIR=/home/wyj/px4/PX4-Autopilot-1.14.4 python3 -B tests/sitl_qgc_ops.py'
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from qgc_agent.config import AppConfig, LinkConfig  # noqa: E402
from qgc_agent.relay import Relay  # noqa: E402
from qgc_agent.runtime import Runtime  # noqa: E402
from qgc_agent.telemetry import TelemetryStore  # noqa: E402
from sitl_firmware import (  # noqa: E402
    Gcs, PX4, QGC, command, start_px4, wait_for,
)
from qgc_agent.telemetry import VehicleKey  # noqa: E402

KEY = VehicleKey("primary", 1, 1)


def main():
    if os.geteuid() != 0 or Path("/proc/self/uid_map").read_text().split() == ["0", "0", "4294967295"]:
        raise RuntimeError("run only inside unshare -Urn")
    px4_dir = Path(os.environ.get("PX4_DIR", "/home/wyj/px4/PX4-Autopilot-1.14.4"))
    root = Path(tempfile.mkdtemp(prefix="qgc-agent-qgcops-"))
    print("Evidence:", root, flush=True)
    gcs = Gcs()
    store = TelemetryStore(link_id="primary", heartbeat_stale_s=3.0, stale_control_s=0.5)
    link = LinkConfig(px4_addresses=[PX4[0]], px4_port=PX4[1],
                      qgc_addresses=[QGC[0]], qgc_port=QGC[1])
    relay = Relay(config=link, backend="nfqueue", telemetry=store)
    process = log = runtime = None
    try:
        relay.start()
        process, log = start_px4(px4_dir, root / "px4.log")
        wait_for(lambda: store.snapshot(KEY) is not None, "no PX4 heartbeat", 30)
        gcs.send(command(511, 245, 200000))
        wait_for(lambda: store.snapshot(KEY).landed_state is not None, "no landed state", 10)
        wait_for(lambda: store.snapshot(KEY).position_ned is not None, "no local position", 10)
        time.sleep(9.0)
        config = AppConfig(link=link, skills_root=str(root / "skills"))
        runtime = Runtime(
            config, relay=relay, telemetry=store, manage_link=False,
            socket_path=str(root / "runtime.sock"),
        )
        runtime.start(start_ipc=False)
        snap = store.snapshot(KEY)
        print("initial:", snap.armed, snap.mode, snap.landed_state.value)

        session_id = "sitl-qgc-ops"
        takeoff_preview = runtime.chat_ask({
            "text": "解锁，然后起飞10m", "vehicle": KEY.to_dict(),
            "session_id": session_id,
        })
        assert takeoff_preview["state"] == "preview", takeoff_preview
        assert takeoff_preview.get("preview_id"), takeoff_preview
        assert takeoff_preview["sent_controls"] == 0, takeoff_preview
        assert [item["kind"] for item in takeoff_preview["plan"]["operations"]] == ["arm", "takeoff"]
        takeoff = runtime.confirm_preview({
            "session_id": session_id,
            "preview_id": takeoff_preview["preview_id"],
            "request_id": "sitl-qgc-ops-takeoff-1",
        })
        assert takeoff["state"] == "completed", takeoff
        assert [step["skill_id"] for step in takeoff["steps"]] == ["qgc_ops", "qgc_ops"]
        assert takeoff["plan"]["steps"][1]["depends_on"] == ["step_1"]
        wait_for(lambda: store.snapshot(KEY).landed_state.value == "IN_AIR", "not airborne", 20)
        altitude = store.snapshot(KEY).global_position.value["relative_alt_m"]
        assert altitude >= 8.0, altitude
        print("PASS exact phrase: 解锁，然后起飞10m -> arm then takeoff at 10m")

        geometry = runtime.chat_ask({
            "text": "逆时针画一个圆半径10m", "vehicle": KEY.to_dict(),
            "session_id": session_id,
        })
        assert geometry["state"] == "preview", geometry
        assert geometry.get("preview_id") and geometry["sent_controls"] == 0, geometry
        assert geometry["plan"]["geometry"]["shape"] == "circle"
        assert geometry["plan"]["geometry"]["size_m"] == 10.0
        assert geometry["plan"]["geometry"]["direction"] == "counterclockwise"
        print("PASS exact phrase: 逆时针画一个圆半径10m -> preview, zero controls")

        rtl = runtime.chat_ask({
            "text": "返航", "vehicle": KEY.to_dict(),
            "session_id": session_id,
        })
        assert rtl["state"] == "preview", rtl
        assert rtl.get("preview_id") and rtl["sent_controls"] == 0, rtl
        assert rtl["plan"]["operations"][0]["kind"] == "rtl"
        print("PASS isolated SITL qgc_ops confirmation and geometry/RTL previews")
    finally:
        if runtime is not None:
            try:
                runtime.stop()
            except Exception:
                pass
        try:
            relay.stop()
        except Exception as exc:
            print("relay stop:", exc, file=sys.stderr)
        if process is not None:
            import signal
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=8)
            except Exception:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except Exception:
                    pass
        if log is not None:
            log.close()
        gcs.close()


if __name__ == "__main__":
    main()
