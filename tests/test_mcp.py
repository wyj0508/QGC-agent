"""stdio MCP 集成测试：真实子进程 + 真实 Unix socket IPC + 标准 JSON-RPC。"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pymavlink.dialects.v20 import common as m2  # noqa: E402

from qgc_agent.config import AppConfig  # noqa: E402
from qgc_agent.events import DIRECTION_UP, PacketEvent  # noqa: E402
from qgc_agent.runtime import Runtime, RuntimeClient  # noqa: E402
from qgc_agent.telemetry import TelemetryStore  # noqa: E402

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FakeRelay:
    backend_name = "fake-test"

    def __init__(self) -> None:
        self.sent = []
        self.observers = []

    def start(self):
        return None

    def stop(self):
        return None

    @property
    def running(self):
        return True

    def observe(self, callback):
        self.observers.append(callback)

    def remove_observer(self, callback):
        if callback in self.observers:
            self.observers.remove(callback)

    def send_agent_message(self, msg):
        self.sent.append(msg)
        return b""

    def status(self):
        return {"running": True, "backend": self.backend_name, "stats": {}}


def build(msg, seq=1, sysid=1, compid=1) -> bytes:
    mav = m2.MAVLink(None)
    mav.seq = seq
    mav.srcSystem = sysid
    mav.srcComponent = compid
    return bytes(msg.pack(mav))


def refresh(store: TelemetryStore, now: float) -> None:
    raws = [
        build(m2.MAVLink_heartbeat_message(
            type=2, autopilot=12, base_mode=129, custom_mode=3 << 16,
            system_status=4, mavlink_version=3,
        )),
        build(m2.MAVLink_local_position_ned_message(
            time_boot_ms=round(now * 1000) & 0xFFFFFFFF, x=0, y=0, z=-2, vx=0, vy=0, vz=0,
        )),
    ]
    for raw in raws:
        store.ingest(PacketEvent(
            link_id="primary", direction=DIRECTION_UP,
            source=("127.0.0.2", 18570), destination=("127.0.0.1", 14550),
            received_monotonic=now, raw=raw, origin="px4",
        ))


class McpProc:
    def __init__(self, socket_path: str) -> None:
        env = os.environ.copy()
        env["PYTHONPATH"] = PROJECT + os.pathsep + env.get("PYTHONPATH", "")
        self.proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "qgc_agent.mcp_server", "--socket", socket_path],
            cwd=PROJECT, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1,
        )
        self.queue: queue.Queue = queue.Queue()
        self.stderr_lines = []
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()
        self.next_id = 0

    def _read(self) -> None:
        for line in self.proc.stdout:
            self.queue.put(line)

    def _read_err(self) -> None:
        for line in self.proc.stderr:
            self.stderr_lines.append(line.rstrip())

    def send(self, payload: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

    def recv(self, timeout: float = 8.0) -> dict:
        line = self.queue.get(timeout=timeout)
        return json.loads(line)

    def request(self, method: str, params=None) -> dict:
        self.next_id += 1
        self.send({"jsonrpc": "2.0", "id": self.next_id, "method": method,
                   "params": params or {}})
        response = self.recv()
        assert response.get("id") == self.next_id, response
        return response

    def close(self) -> None:
        try:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        socket_path = os.path.join(tmp, "runtime.sock")
        now = time.monotonic()

        def clock():
            return now

        store = TelemetryStore(link_id="primary", clock=clock)
        refresh(store, now)
        relay = FakeRelay()
        config = AppConfig()
        config.skills_root = os.path.join(tmp, "skills")
        config.api.enabled = False
        runtime = Runtime(
            config, relay=relay, telemetry=store, manage_link=False,
            socket_path=socket_path, clock=clock,
        )
        # This suite exercises routing and read-only checks without advancing flight control.
        runtime.control._auto_thread = False
        runtime.start(start_ipc=True)
        try:
            mcp = McpProc(socket_path)
            try:
                init = mcp.request("initialize", {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "test-client", "version": "1.0"},
                })
                result = init["result"]
                assert result["protocolVersion"] == "2024-11-05"
                assert result["serverInfo"]["name"] == "qgc-agent"
                print("  initialize 握手 ✅")
                mcp.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

                listed = mcp.request("tools/list")["result"]["tools"]
                names = {tool["name"] for tool in listed}
                required = {
                    "vehicle.list", "vehicle.status", "control.submit", "control.status",
                    "control.cancel", "control.stop", "control.land",
                    "skill.list", "skill.start", "skill.stop", "agent.match",
                    "geometry.plan", "geometry.start",
                    "flight_check.describe", "flight_check.run",
                    "chat.ask", "preview.status", "preview.confirm", "preview.cancel",
                }
                assert required <= names, required - names
                assert all("inputSchema" in tool for tool in listed)
                print(f"  tools/list 返回 {len(listed)} 个固定工具 ✅")

                generation_before_chat = runtime.control.intent_generation
                status_chat = mcp.request("tools/call", {"name": "chat.ask",
                    "arguments": {"text": "现在电量、模式和高度是多少？",
                                  "vehicle": {"sysid": 1, "compid": 1},
                                  "session_id": "mcp-test"}})["result"]
                assert not status_chat["isError"]
                status_result = json.loads(status_chat["content"][0]["text"])
                assert status_result["intent"] == "status"
                assert runtime.control.intent_generation == generation_before_chat
                preview_chat = mcp.request("tools/call", {"name": "chat.ask",
                    "arguments": {"text": "给我预览一个边长3米的方形，不要飞。",
                                  "vehicle": {"sysid": 1, "compid": 1},
                                  "session_id": "mcp-test"}})["result"]
                assert not preview_chat["isError"]
                preview_result = json.loads(preview_chat["content"][0]["text"])
                assert preview_result["state"] == "preview" and preview_result["preview_id"]
                confirm_prompt = mcp.request("tools/call", {"name": "chat.ask",
                    "arguments": {"text": "执行刚才预览",
                                  "vehicle": {"sysid": 1, "compid": 1},
                                  "session_id": "mcp-test"}})["result"]
                assert json.loads(confirm_prompt["content"][0]["text"])["state"] == "confirmation_required"
                cancelled_preview = mcp.request("tools/call", {"name": "preview.cancel",
                    "arguments": {"preview_id": preview_result["preview_id"],
                                  "session_id": "mcp-test"}})["result"]
                assert json.loads(cancelled_preview["content"][0]["text"])["state"] == "cancelled"
                preview_status = mcp.request("tools/call", {"name": "preview.status",
                    "arguments": {"preview_id": preview_result["preview_id"],
                                  "session_id": "mcp-test"}})["result"]
                assert json.loads(preview_status["content"][0]["text"])["state"] == "cancelled"
                rejected_confirm = mcp.request("tools/call", {"name": "preview.confirm",
                    "arguments": {"preview_id": preview_result["preview_id"],
                                  "session_id": "mcp-test", "request_id": "cancelled-mcp-confirm"}})["result"]
                assert rejected_confirm["isError"]
                assert not relay.sent and runtime.control.intent_generation == generation_before_chat
                print("  MCP chat.ask 共用状态/预览路由；取消预览无控制副作用 ✅")

                described = mcp.request("tools/call", {
                    "name": "flight_check.describe", "arguments": {},
                })["result"]
                assert not described["isError"]
                assert json.loads(described["content"][0]["text"])["enabled"] is True
                before_generation = runtime.control.intent_generation
                before_sent = list(relay.sent)
                active_id = "fixture-active-action"
                fixture = SimpleNamespace(result=SimpleNamespace(action_id=active_id))
                with patch.object(runtime.control, "_active", fixture):
                    diagnosis = mcp.request("tools/call", {
                        "name": "flight_check.run",
                        "arguments": {"vehicle": {"sysid": 1, "compid": 1}},
                    })["result"]
                    assert not diagnosis["isError"]
                    fields = json.loads(diagnosis["content"][0]["text"])["fields"]
                    assert fields["mode"]["value"] == "POSCTL"
                    assert fields["altitude_m"]["value"] == 2.0
                    assert fields["battery_percent"]["status"] == "unknown"
                    assert runtime.control.intent_generation == before_generation
                    assert runtime.control.active_action_id() == active_id
                    assert relay.sent == before_sent
                    now += 10.0
                    stale_diagnosis = mcp.request("tools/call", {
                        "name": "flight_check.run",
                        "arguments": {"vehicle": {"sysid": 1, "compid": 1}},
                    })["result"]
                    assert not stale_diagnosis["isError"]
                    stale_fields = json.loads(stale_diagnosis["content"][0]["text"])["fields"]
                    assert stale_fields["mode"]["status"] == "stale"
                    assert stale_fields["mode"]["value"] is None
                    assert stale_fields["altitude_m"]["status"] == "stale"
                    assert stale_fields["altitude_m"]["value"] is None
                    assert stale_fields["global_position"]["status"] == "unknown"
                    assert runtime.control.intent_generation == before_generation
                    assert runtime.control.active_action_id() == active_id
                    assert relay.sent == before_sent
                print("  flight_check 只读返回新鲜/过期/未知字段且零控制副作用 ✅")

                planned = mcp.request("tools/call", {"name": "geometry.plan",
                    "arguments": {"instruction": "画边长 5m 的方"}})["result"]
                assert not planned["isError"]
                geometry = json.loads(planned["content"][0]["text"])
                assert geometry["shape"] == "square" and len(geometry["intent"]["path"]) == 16
                rejected = mcp.request("tools/call", {"name": "geometry.start",
                    "arguments": {"instruction": "画半径 30m 的圆",
                                  "vehicle": {"sysid": 1, "compid": 1}}})["result"]
                assert rejected["isError"] and not relay.sent
                unavailable = mcp.request("tools/call", {"name": "geometry.start",
                    "arguments": {"instruction": "画边长 5m 的方",
                                  "vehicle": {"sysid": 1, "compid": 1}}})["result"]
                assert unavailable["isError"]
                unavailable_error = json.loads(unavailable["content"][0]["text"])["error"]
                assert unavailable_error["code"] in ("not_armed", "not_airborne", "stale_telemetry")
                assert not relay.sent
                print("  geometry.plan 可调用；非法 geometry.start 零控制 ✅")

                vehicles = mcp.request("tools/call", {
                    "name": "vehicle.list", "arguments": {},
                })["result"]
                assert vehicles["isError"] is False, vehicles
                payload = json.loads(vehicles["content"][0]["text"])
                assert len(payload) == 1 and payload[0]["key"]["sysid"] == 1
                print("  vehicle.list 经真实 IPC 返回遥测 ✅")

                bad = mcp.request("tools/call", {
                    "name": "control.submit",
                    "arguments": {
                        "kind": "velocity", "frame": "LOCAL_NED",
                        "vector": [9.0, 0.0, 0.0], "duration_s": 1.0,
                        "vehicle": {"link_id": "primary", "sysid": 1, "compid": 1},
                    },
                })["result"]
                assert bad["isError"] is True
                error = json.loads(bad["content"][0]["text"])["error"]
                assert error["code"] == "invalid_request", error
                assert not relay.sent, "非法动作不得注入任何控制"
                print("  非法 control.submit 返回结构化错误且零注入 ✅")

                status = mcp.request("tools/call", {
                    "name": "control.status", "arguments": {},
                })["result"]
                status_payload = json.loads(status["content"][0]["text"])
                assert status_payload["active"] is None

                # 刷新遥测后做能力匹配
                refresh(store, now)
                matched = mcp.request("tools/call", {
                    "name": "agent.match", "arguments": {},
                })["result"]
                profiles = json.loads(matched["content"][0]["text"])
                by_id = {item["profile"]["id"]: item for item in profiles}
                assert by_id["motion_basic"]["matched"] is True
                assert by_id["vision_avoidance_example"]["matched"] is False
                assert "sensor.vision" in by_id["vision_avoidance_example"]["gap"]
                print("  agent.match 显示真实能力/缺口，不宣称避障 ✅")

                skills = mcp.request("tools/call", {
                    "name": "skill.list", "arguments": {},
                })["result"]
                skill_items = json.loads(skills["content"][0]["text"])
                assert any(item["manifest"]["id"] == "geometry" for item in skill_items), skill_items
                print("  skill.list 含内置几何 Skill ✅")

                unknown = mcp.request("tools/call", {
                    "name": "no.such.tool", "arguments": {},
                })["result"]
                assert unknown["isError"] is True
                print("  未知工具返回 MCP 工具错误 ✅")
            finally:
                mcp.close()
        finally:
            runtime.stop()

    # Runtime 不可用
    client = RuntimeClient("/tmp/qgc-agent-does-not-exist.sock", timeout=2.0)
    response = client.call("vehicle.list", {})
    assert response["ok"] is False
    assert response["error"]["code"] == "runtime_unavailable"
    print("  Runtime 不可用返回 runtime_unavailable ✅")
    print("MCP 测试全部通过 ✅")


if __name__ == "__main__":
    main()
