"""入口：默认 GUI；``--headless`` 运行无界面 Runtime；``mcp`` 启动 stdio MCP。

CLI 与 GUI 共用 ConfigService / Runtime / 控制服务，不另建一套飞行控制。
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time
from typing import List, Optional

from .config import AppConfig, ConfigError, ConfigService, LinkConfig
from qgc_agent.platform_link.netctl import NetCtl, environment_diagnostics
from qgc_agent.operations.diagnostics import log_event, write_status


def _log(level: str, text: str) -> None:
    log_event(level, text)
    print(f"[{level}] {text}", flush=True)


def _apply_cli_overrides(args: argparse.Namespace, config: AppConfig) -> AppConfig:
    link = config.link
    if args.px4_ip:
        link.px4_addresses = [item.strip() for item in args.px4_ip.split(",") if item.strip()]
    if args.px4_port is not None:
        link.px4_port = args.px4_port
    if args.qgc_ip:
        link.qgc_addresses = [item.strip() for item in args.qgc_ip.split(",") if item.strip()]
    if args.qgc_port is not None:
        link.qgc_port = args.qgc_port
    if args.queue_num is not None:
        link.queue_num = args.queue_num
    if args.agent_sysid is not None:
        link.agent_sysid = args.agent_sysid
    if args.agent_compid is not None:
        link.agent_compid = args.agent_compid
    if args.demo_altitude_offset is not None:
        config.demo.modify = True
        config.demo.offset = float(args.demo_altitude_offset)
    elif args.offset is not None:
        config.demo.offset = float(args.offset)
        if not config.demo.modify:
            _log("warn", "--offset 不再隐式启用改写；需要演示请用 --demo-altitude-offset N")
    if args.no_modify:
        config.demo.modify = False
        config.demo.offset = 0.0
    if args.verbose:
        config.verbose = True
    config.backend = "udp" if args.no_nft else "nfqueue"
    config.validate()
    return config


def _run_headless(args: argparse.Namespace) -> int:
    from .runtime import Runtime

    service = ConfigService(args.config)
    try:
        config = service.load()
    except ConfigError as exc:
        _log("error", f"配置加载失败：{exc}")
        return 1
    try:
        config = _apply_cli_overrides(args, config)
        service.save(config)
    except ConfigError as exc:
        _log("error", f"配置不合法：{exc}")
        return 1

    diagnostics = environment_diagnostics()
    _log("info", f"NFQUEUE：{'可用' if diagnostics['nfqueue_available'] else '缺失'}；{diagnostics['details']}")
    if config.backend == "nfqueue" and not diagnostics["nfqueue_available"]:
        _log("error", "正式透明后端缺少 libnetfilter_queue；不会静默退化为测试后端。")
        return 1

    from qgc_agent.perception.telemetry import TelemetryStore

    telemetry = TelemetryStore(
        link_id=config.link.link_id,
        heartbeat_stale_s=config.limits.heartbeat_stale_s,
        stale_control_s=config.limits.stale_control_s,
    )
    relay = None
    if config.backend == "udp":
        from qgc_agent.transport.relay import Relay

        relay = Relay(
            config=config.link,
            backend="udp",
            telemetry=telemetry,
            on_log=_log,
            modify=config.demo.modify,
            offset=config.demo.offset,
            verbose=config.verbose,
        )
        relay.relay_port = args.relay_port
        relay.upstream_port = args.upstream_port
        _log("warn", "使用内部 UDP 测试后端：未接管原链路，仅供测试/迁移。")

    runtime = Runtime(
        config, on_log=_log, relay=relay, telemetry=telemetry, manage_link=True,
    )
    try:
        runtime.start(start_ipc=True)
        _log("ok", f"Runtime 已启动；后端 {runtime.relay.backend_name}；IPC {runtime.socket_path}")
        if config.demo.modify:
            _log("warn", f"高度改写演示已显式启用：{config.demo.offset:+.2f} m")
        else:
            _log("info", "高度改写演示关闭；默认原字节透传。")
        _log("info", "按 Ctrl+C 停止。")
    except Exception as exc:  # noqa: BLE001
        _log("error", f"启动失败：{exc}")
        try:
            runtime.stop()
        except Exception:
            pass
        return 1

    stopping = False

    def handle_signal(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    last_print = 0.0
    try:
        while not stopping:
            time.sleep(0.3)
            if not runtime.relay.running:
                _log("error", "链路 helper 已退出：" + runtime.relay.status().get('helper_error', ''))
                return 1
            now = time.monotonic()
            if now - last_print >= 2.0:
                last_print = now
                status = runtime.relay.status()
                stats = status["stats"]
                vehicles = runtime.vehicle_list()
                write_status({'schema_version': 1, 'link': status,
                              'vehicles': vehicles, 'control': runtime.control.status()})
                _log(
                    "info",
                    f"QGC→PX4 {stats.get('qgc_to_px4', 0)} ｜ PX4→QGC {stats.get('px4_to_qgc', 0)} "
                    f"｜ 注入 {stats.get('injected', 0)} ｜ 目标 {len(vehicles)} ｜ "
                    f"错误 {stats.get('errors', 0)}",
                )
    finally:
        runtime.stop()
        _log("info", "已停止；规则与后台线程已清理。")
    return 0


def _doctor() -> int:
    diagnostics = environment_diagnostics()
    print(json.dumps(diagnostics, ensure_ascii=False, indent=2))
    return 0 if diagnostics["nfqueue_available"] and diagnostics["nft_available"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qgc_agent",
        description="PX4 ↔ Agent ↔ QGC 双向 MAVLink 中继与运动控制 Agent",
    )
    parser.add_argument("--headless", action="store_true", help="不启动界面，直接运行 Runtime")
    parser.add_argument("--config", default=None, help="配置文件路径（默认 XDG 配置目录）")
    parser.add_argument("--px4-ip", default=None, help="PX4 地址，多个用逗号分隔")
    parser.add_argument("--px4-port", type=int, default=None)
    parser.add_argument("--qgc-ip", default=None, help="QGC 地址，多个用逗号分隔")
    parser.add_argument("--qgc-port", type=int, default=None)
    parser.add_argument("--queue-num", type=int, default=None, help="NFQUEUE 起始编号（内部）")
    parser.add_argument("--agent-sysid", type=int, default=None)
    parser.add_argument("--agent-compid", type=int, default=None)
    parser.add_argument("--offset", type=float, default=None,
                        help="演示偏置值（单独使用不会启用改写）")
    parser.add_argument("--demo-altitude-offset", type=float, default=None,
                        help="显式启用历史高度改写演示，并设置偏置（米）")
    parser.add_argument("--no-modify", action="store_true", help="强制关闭演示改写")
    parser.add_argument("--no-nft", action="store_true",
                        help="不修改 nftables；使用内部 UDP 测试后端（明确不等于透明链路）")
    parser.add_argument("--relay-port", type=int, default=14560, help="测试后端监听端口")
    parser.add_argument("--upstream-port", type=int, default=14562, help="测试后端上行端口")
    parser.add_argument("--verbose", action="store_true")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "pipeline":
        from .pipeline.cli import main as pipeline_main

        return pipeline_main(argv[1:])
    if argv and argv[0] == "mcp":
        from qgc_agent.interfaces.mcp_server import main as mcp_main

        return mcp_main(argv[1:])
    if argv and argv[0] == "doctor":
        return _doctor()
    if argv and argv[0] == "runtime-call":
        from .interfaces.ipc import RuntimeClient

        parser = argparse.ArgumentParser(prog="qgc-agent runtime-call")
        parser.add_argument("method")
        parser.add_argument("parameters", nargs="?", default="{}")
        parser.add_argument("--socket")
        args = parser.parse_args(argv[1:])
        try:
            params = json.loads(args.parameters)
        except json.JSONDecodeError as exc:
            parser.error(f"参数不是有效 JSON：{exc}")
        if not isinstance(params, dict):
            parser.error("参数必须是 JSON 对象")
        result = RuntimeClient(args.socket).call(args.method, params)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    parser = build_parser()
    args = parser.parse_args(argv)
    if args.headless:
        return _run_headless(args)

    from qgc_agent.views.ui import main as ui_main

    service = ConfigService(args.config)
    try:
        config = _apply_cli_overrides(args, service.load())
        service.save(config)
    except ConfigError as exc:
        _log("error", str(exc))
        return 1
    ui_main(config_service=service)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
