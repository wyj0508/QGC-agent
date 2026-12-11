"""标准 stdio MCP 适配器。

- 使用 newline-delimited JSON-RPC（MCP stdio transport）；
- stdout 只输出协议消息，诊断写 stderr；
- 所有工具通过用户私有 Unix socket 调用已有 Runtime，不另起中继、不抢占链路；
- 不开放 raw_send / execute_code / 任意文件路径。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional

from .ipc import RuntimeClient, default_runtime_socket

PROTOCOL_VERSIONS = ["2024-11-05", "2025-03-26", "2024-10-07"]
SERVER_INFO = {"name": "qgc-agent", "version": "0.2.0"}

VEHICLE_SCHEMA = {
    "type": "object",
    "properties": {
        "link_id": {"type": "string"},
        "sysid": {"type": "integer", "minimum": 1, "maximum": 255},
        "compid": {"type": "integer", "minimum": 1, "maximum": 255},
    },
    "required": ["sysid", "compid"],
    "additionalProperties": False,
}

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "vehicle.list",
        "description": "列出 Runtime 已发现的飞行器（来自新鲜/已缓存的遥测）。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "vehicle.status",
        "description": "查询单个飞行器的遥测快照与能力。",
        "inputSchema": {
            "type": "object",
            "properties": {"vehicle": VEHICLE_SCHEMA},
            "required": ["vehicle"],
            "additionalProperties": False,
        },
    },
    {
        "name": "sensor.status",
        "description": "查询指定飞行器的传感器健康、数据年龄和断流原因，可按传感器 ID 过滤。",
        "inputSchema": {
            "type": "object",
            "properties": {"vehicle": VEHICLE_SCHEMA, "sensor_id": {"type": "string"}},
            "required": ["vehicle"],
            "additionalProperties": False,
        },
    },
    {
        "name": "flight_check.describe",
        "description": "描述 flight_check 只读诊断字段及启用状态。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "flight_check.run",
        "description": "只读查询指定飞行器的电量、模式、高度、定位、GPS、落地状态和飞控健康；不会启动动作。",
        "inputSchema": {
            "type": "object",
            "properties": {"vehicle": VEHICLE_SCHEMA},
            "required": ["vehicle"],
            "additionalProperties": False,
        },
    },
    {
        "name": "chat.ask",
        "description": "通过 Runtime 查询或预览。知识图谱问题可省略 vehicle 查询静态目录，其余问题需要 vehicle。",
        "inputSchema": {"type": "object", "properties": {
            "text": {"type": "string"}, "vehicle": VEHICLE_SCHEMA,
            "session_id": {"type": "string"}, "skill_id": {"type": "string",
                "description": "问题中“这个 Skill”所指的部署 ID"}},
            "required": ["text"], "additionalProperties": False},
    },
    {
        "name": "preview.status",
        "description": "查询当前会话预览状态与已提交结果。",
        "inputSchema": {"type": "object", "properties": {
            "preview_id": {"type": "string"}, "session_id": {"type": "string"}},
            "required": ["preview_id"], "additionalProperties": False},
    },
    {
        "name": "preview.confirm",
        "description": "显式确认指定预览；Runtime 会在提交前重新检查前提。",
        "inputSchema": {"type": "object", "properties": {
            "preview_id": {"type": "string"}, "session_id": {"type": "string"},
            "request_id": {"type": "string"}, "vehicle": VEHICLE_SCHEMA},
            "required": ["preview_id", "request_id"], "additionalProperties": False},
    },
    {
        "name": "preview.cancel",
        "description": "取消指定预览，不会取消其他预览或活动动作。",
        "inputSchema": {"type": "object", "properties": {
            "preview_id": {"type": "string"}, "session_id": {"type": "string"}},
            "required": ["preview_id"], "additionalProperties": False},
    },
    {
        "name": "mission.status",
        "description": "按当前会话和飞控查询规划任务、步骤和区域检查点。",
        "inputSchema": {"type": "object", "properties": {
            "vehicle": VEHICLE_SCHEMA, "session_id": {"type": "string"}},
            "required": ["vehicle"], "additionalProperties": False},
    },
    {
        "name": "mission.pause",
        "description": "暂停当前会话的规划任务。",
        "inputSchema": {"type": "object", "properties": {
            "vehicle": VEHICLE_SCHEMA, "session_id": {"type": "string"}},
            "required": ["vehicle"], "additionalProperties": False},
    },
    {
        "name": "capture.start",
        "description": "等待指定 RGB 相机请求之后的新帧并保存原图。不占用飞控。",
        "inputSchema": {"type": "object", "properties": {
            "vehicle": VEHICLE_SCHEMA, "session_id": {"type": "string"},
            "sensor_id": {"type": "string", "enum": ["front_rgb", "down_rgb"]},
            "wait_s": {"type": "number", "minimum": 0.5, "maximum": 30},
            "calibration_id": {"type": "string"}},
            "required": ["vehicle"], "additionalProperties": False},
    },
    {
        "name": "capture.list",
        "description": "查询当前会话的拍摄状态和已保存照片。",
        "inputSchema": {"type": "object", "properties": {
            "vehicle": VEHICLE_SCHEMA, "session_id": {"type": "string"}},
            "required": ["vehicle"], "additionalProperties": False},
    },
    {
        "name": "capture.cancel",
        "description": "取消当前会话的一个拍摄任务。",
        "inputSchema": {"type": "object", "properties": {
            "vehicle": VEHICLE_SCHEMA, "session_id": {"type": "string"},
            "capture_id": {"type": "string"}},
            "required": ["vehicle", "capture_id"], "additionalProperties": False},
    },
    {
        "name": "control.submit",
        "description": "提交有界速度/加速度/保持动作，立即返回 action_id。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["velocity", "acceleration", "hold"]},
                "frame": {"type": "string", "enum": ["LOCAL_NED", "BODY_NED"]},
                "vector": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3},
                "duration_s": {"type": "number", "exclusiveMinimum": 0},
                "vehicle": VEHICLE_SCHEMA,
            },
            "required": ["kind", "vehicle"],
            "additionalProperties": False,
        },
    },
    {
        "name": "control.status",
        "description": "查询动作状态；不给 action_id 时返回当前活动动作与最近动作。",
        "inputSchema": {
            "type": "object",
            "properties": {"action_id": {"type": "string"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "control.cancel",
        "description": "取消当前或指定动作；走中性流 + HOLD 退出流程。",
        "inputSchema": {
            "type": "object",
            "properties": {"action_id": {"type": "string"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "control.stop",
        "description": "停止当前 Agent 动作（不发送降落）。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "control.land",
        "description": "发送受限降落命令；是否已落地需查询状态确认。",
        "inputSchema": {
            "type": "object",
            "properties": {"vehicle": VEHICLE_SCHEMA},
            "required": ["vehicle"],
            "additionalProperties": False,
        },
    },
    {
        "name": "knowledge.explain",
        "description": "按 Skill、数据或能力查询上游依赖和观测缺口。",
        "inputSchema": {"type": "object", "properties": {
            "kind": {"enum": ["skill", "data", "capability"]}, "id": {"type": "string"},
            "max_depth": {"type": "integer", "minimum": 0, "maximum": 8},
            "vehicle": VEHICLE_SCHEMA}, "required": ["kind", "id"], "additionalProperties": False},
    },
    {
        "name": "knowledge.describe",
        "description": "查询数据定义、Skill 输入输出契约、数据连接及可选飞行器快照。",
        "inputSchema": {
            "type": "object",
            "properties": {"skill_id": {"type": "string"}, "vehicle": {"type": "object"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "skill.list",
        "description": "列出已部署 Skill 与运行状态。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "skill.start",
        "description": "启动已部署 Skill（需要目标满足其能力要求）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "skill_id": {"type": "string"},
                "vehicle": VEHICLE_SCHEMA,
                "parameters": {"type": "object", "additionalProperties": True},
                "guards": {"type": "object", "additionalProperties": {"type": "object"}},
            },
            "required": ["skill_id", "vehicle"],
            "additionalProperties": False,
        },
    },
    {
        "name": "skill.stop",
        "description": "停止运行中的 Skill。",
        "inputSchema": {
            "type": "object",
            "properties": {"skill_id": {"type": "string"}},
            "required": ["skill_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "agent.match",
        "description": "按真实遥测/Skill 能力匹配 Agent profile，返回候选与缺口。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "geometry.plan",
        "description": "将明确尺寸的圆/正方形指令转换为有界 LOCAL_NED 相对路径；不发送控制。",
        "inputSchema": {"type": "object", "properties": {"instruction": {"type": "string"}},
                        "required": ["instruction"], "additionalProperties": False},
    },
    {
        "name": "geometry.start",
        "description": "部署并启动几何演示 Skill；需已解锁且在空中，返回 Skill 状态及路径计划。",
        "inputSchema": {"type": "object", "properties": {
            "instruction": {"type": "string"}, "vehicle": VEHICLE_SCHEMA},
            "required": ["instruction", "vehicle"], "additionalProperties": False},
    },
]

# 工具名 → Runtime 方法 + 参数转换
TOOL_METHODS = {
    "vehicle.list": ("vehicle.list", lambda args: {}),
    "vehicle.status": ("vehicle.status", lambda args: {"vehicle": args["vehicle"]}),
    "flight_check.describe": ("flight_check.describe", lambda args: {}),
    "sensor.status": ("sensor.status", lambda args: args),
    "flight_check.run": ("flight_check.run", lambda args: {"vehicle": args["vehicle"]}),
    "chat.ask": ("chat.ask", lambda args: {"text": args["text"],
        "vehicle": args.get("vehicle"), "skill_id": args.get("skill_id"),
        "session_id": args.get("session_id", "default")}),
    "preview.status": ("preview.status", lambda args: {
        "preview_id": args["preview_id"], "session_id": args.get("session_id", "default")}),
    "preview.confirm": ("preview.confirm", lambda args: {
        "preview_id": args["preview_id"], "session_id": args.get("session_id", "default"),
        "request_id": args["request_id"], "vehicle": args.get("vehicle")}),
    "preview.cancel": ("preview.cancel", lambda args: {
        "preview_id": args["preview_id"], "session_id": args.get("session_id", "default")}),
    "mission.status": ("mission.status", lambda args: dict(args)),
    "mission.pause": ("mission.pause", lambda args: dict(args)),
    "capture.start": ("capture.start", lambda args: dict(args)),
    "capture.list": ("capture.list", lambda args: dict(args)),
    "capture.cancel": ("capture.cancel", lambda args: dict(args)),
    "control.submit": ("control.submit", lambda args: dict(args)),
    "control.status": ("control.status", lambda args: {"action_id": args.get("action_id")}),
    "control.cancel": ("control.cancel", lambda args: {"action_id": args.get("action_id")}),
    "control.stop": ("control.stop", lambda args: {"vehicle": args.get("vehicle")}),
    "control.land": ("control.land", lambda args: {"vehicle": args["vehicle"], "source": "mcp"}),
    "skill.list": ("skill.list", lambda args: {}),
    "knowledge.explain": ("knowledge.explain", lambda args: args),
    "knowledge.describe": ("knowledge.describe", lambda args: args),
    "skill.start": ("skill.start", lambda args: {
        "skill_id": args["skill_id"], "vehicle": args["vehicle"],
        "parameters": args.get("parameters") or {}, "guards": args.get("guards")}),
    "skill.stop": ("skill.stop", lambda args: {"skill_id": args["skill_id"]}),
    "agent.match": ("agent.match", lambda args: {}),
    "geometry.plan": ("geometry.plan", lambda args: {"instruction": args["instruction"]}),
    "geometry.start": ("geometry.start", lambda args: {
        "instruction": args["instruction"], "vehicle": args["vehicle"]}),
}


class McpServer:
    def __init__(self, client: RuntimeClient, stdin=None, stdout=None, stderr=None) -> None:
        self.client = client
        self.stdin = stdin or sys.stdin
        self.stdout = stdout or sys.stdout
        self.stderr = stderr or sys.stderr
        self._request_id = 0

    # ------------------------------------------------------------------ 协议
    def serve(self) -> None:
        for line in self.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError as exc:
                self._write({"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32700, "message": f"Parse error: {exc}"}})
                continue
            self._handle(message)

    def _handle(self, message: Dict[str, Any]) -> None:
        method = message.get("method")
        request_id = message.get("id")
        if request_id is None and method and method.startswith("notifications/"):
            return
        try:
            if method == "initialize":
                result = self._initialize(message.get("params") or {})
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                result = self._tools_call(message.get("params") or {})
            elif method == "ping":
                result = {}
            else:
                self._write({"jsonrpc": "2.0", "id": request_id,
                             "error": {"code": -32601, "message": f"Unknown method: {method}"}})
                return
            self._write({"jsonrpc": "2.0", "id": request_id, "result": result})
        except Exception as exc:  # noqa: BLE001
            self._write({"jsonrpc": "2.0", "id": request_id,
                         "error": {"code": -32603, "message": str(exc)}})

    def _initialize(self, params: Dict[str, Any]) -> dict:
        requested = params.get("protocolVersion")
        version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
            "instructions": (
                "QGC-Agent MCP：通过 Runtime 查询遥测并提交受限运动。"
                "控制工具立即返回 action_id，请用 control.status 获取结果。"
            ),
        }

    def _tools_call(self, params: Dict[str, Any]) -> dict:
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if name not in TOOL_METHODS:
            return {
                "content": [{"type": "text", "text": json.dumps(
                    {"error": {"code": "unknown_tool", "message": f"未知工具：{name}"}},
                    ensure_ascii=False)}],
                "isError": True,
            }
        method, build = TOOL_METHODS[name]
        try:
            args = build(arguments)
        except (KeyError, TypeError) as exc:
            return self._tool_error("invalid_arguments", f"参数错误：{exc}")
        self._request_id += 1
        response = self.client.call(method, args, request_id=self._request_id)
        if not response.get("ok"):
            error = response.get("error") or {"code": "runtime_error", "message": "未知错误"}
            return self._tool_error(error.get("code", "runtime_error"), error.get("message", ""))
        return {
            "content": [{"type": "text", "text": json.dumps(
                response.get("result"), ensure_ascii=False)}],
            "isError": False,
        }

    @staticmethod
    def _tool_error(code: str, message: str) -> dict:
        return {
            "content": [{"type": "text", "text": json.dumps(
                {"error": {"code": code, "message": message}}, ensure_ascii=False)}],
            "isError": True,
        }

    def _write(self, payload: dict) -> None:
        self.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.stdout.flush()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="qgc-agent-mcp", description="QGC-Agent stdio MCP")
    parser.add_argument("--socket", default=os.environ.get("QGC_AGENT_RUNTIME_SOCK")
                        or default_runtime_socket())
    parser.add_argument("--timeout", type=float, default=120.0)
    args = parser.parse_args(argv)
    print(f"[mcp] runtime socket: {args.socket}", file=sys.stderr)
    server = McpServer(RuntimeClient(args.socket, timeout=args.timeout))
    try:
        server.serve()
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
