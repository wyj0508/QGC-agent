"""PX4 ↔ Agent ↔ QGC 双向链路门面。

兼容旧 ``Relay(px4_ip, px4_port, relay_port, upstream_port, offset, on_log, modify, verbose)``
参数顺序；正式透明链路通过关键字参数 ``config=LinkConfig`` 与
``backend="nfqueue"`` 选择。``backend="udp"`` 只是迁移/测试用内部端口后端，
界面与统计会明确标注。

职责边界：
- 观察两个方向、统计、端点发现、实时遥测入库；
- 默认原字节透传（未知消息、签名帧、坏 CRC、混合帧都一样）；
- 只有显式启用“高度改写演示”时才改写完整未签名帧并重算 CRC；
- 不实现控制调度、模型调用或 Skill 生命周期。
"""

from __future__ import annotations

import threading
import time
from typing import Callable, Dict, List, Optional

from qgc_agent.config import LinkConfig
from qgc_agent.protocol.events import DIRECTION_DOWN, DIRECTION_UP, PacketEvent
from qgc_agent.protocol.mavlink_codec import AgentEncoder, parse_frames
from qgc_agent.protocol.rules import apply_altitude_offset
from qgc_agent.perception.telemetry import TelemetryStore

LogFn = Callable[[str, str], None]
Observer = Callable[[PacketEvent], None]


class Relay:
    def __init__(
        self,
        px4_ip: str = "127.0.0.1",
        px4_port: int = 18570,
        relay_port: int = 14560,
        upstream_port: int = 14562,
        offset: float = 0.0,
        on_log: Optional[LogFn] = None,
        modify: bool = False,
        verbose: bool = False,
        *,
        config: Optional[LinkConfig] = None,
        backend: str = "udp",
        telemetry: Optional[TelemetryStore] = None,
        on_packet: Optional[Observer] = None,
    ) -> None:
        self.on_log = on_log or (lambda level, text: None)
        self.verbose = verbose
        self.relay_port = int(relay_port)
        self.upstream_port = int(upstream_port)
        self.backend = backend

        if config is None:
            config = LinkConfig(
                px4_addresses=[px4_ip],
                px4_port=int(px4_port),
                qgc_addresses=["127.0.0.1"],
                qgc_port=14550,
            )
        self.link = config
        self.px4_ip = config.px4_addresses[0]
        self.px4_port = int(config.px4_port)

        # 演示改写：显式开关 + 非零偏置。默认完全关闭。
        self.modify = bool(modify)
        self.offset = float(offset) if self.modify else 0.0

        self.telemetry = telemetry or TelemetryStore(
            link_id=config.link_id,
            heartbeat_stale_s=3.0,
            stale_control_s=0.5,
        )
        self._encoder = AgentEncoder(config.agent_sysid, config.agent_compid)
        self.telemetry.agent_identity = (config.agent_sysid, config.agent_compid)
        self._observers: List[Observer] = []
        self._extra_observer = on_packet
        self._lock = threading.RLock()
        self._transport = None
        self._started_at: Optional[float] = None
        self._saw_qgc = False
        self._saw_px4 = False
        self._signed_warned = False
        self._unparsed_warned = False
        self._last_verbose_log = 0.0

        # 旧界面/旧测试使用的统计键保留；新增方向与注入计数。
        self.stats: Dict[str, int] = {
            "packets": 0,
            "modified": 0,
            "passthrough": 0,
            "signed": 0,
            "unparsed": 0,
            "selftest": 0,
            "bytes_in": 0,
            "bytes_out": 0,
            "errors": 0,
            "qgc_to_px4": 0,
            "px4_to_qgc": 0,
            "bytes_qgc_to_px4": 0,
            "bytes_px4_to_qgc": 0,
            "injected": 0,
            "queue_drops": 0,
            "telemetry_messages": 0,
        }
        self.qgc_addr = None
        self.px4_addr = None

    # ------------------------------------------------------------------ 生命周期
    def start(self) -> None:
        if self.running:
            return
        self.link.validate()
        from qgc_agent.transport import NFQueueTransport, UdpTransport

        if self.backend == "nfqueue":
            transport = NFQueueTransport(self.link, self._handle_packet, self.on_log,
                                         demo=self.modify, offset=self.offset)
        elif self.backend == "udp":
            transport = UdpTransport(
                self.link, self.relay_port, self.upstream_port,
                self._handle_packet, self.on_log,
            )
        else:
            raise ValueError(f"未知后端：{self.backend}")
        transport.start()
        self._transport = transport
        self._started_at = time.monotonic()
        if self.backend == "udp":
            self.on_log(
                "warn",
                "当前为内部 UDP 测试后端：未接管 PX4/QGC 原链路，仅用于测试。",
            )

    def stop(self) -> None:
        transport = self._transport
        if transport is not None:
            try:
                transport.stop()
            except Exception as exc:  # noqa: BLE001
                self.stats["errors"] += 1
                self.on_log("error", f"停止链路后端失败，未确认规则清理：{exc}")
                raise
        self._transport = None
        self._started_at = None

    @property
    def running(self) -> bool:
        transport = self._transport
        return transport is not None and transport.running

    @property
    def backend_name(self) -> str:
        return getattr(self._transport, "backend_name", self.backend)

    @property
    def transport_stats(self) -> dict:
        return dict(getattr(self._transport, "stats", {}))

    # ------------------------------------------------------------------ 观察者
    def observe(self, callback: Observer) -> None:
        with self._lock:
            if callback not in self._observers:
                self._observers.append(callback)

    def remove_observer(self, callback: Observer) -> None:
        with self._lock:
            try:
                self._observers.remove(callback)
            except ValueError:
                pass

    # ------------------------------------------------------------------ 包处理
    def _handle_packet(self, event: PacketEvent) -> Optional[bytes]:
        """在普通用户观察线程/测试线程中处理一条报文。

        - 先更新统计与遥测；
        - 通知观察者；正式后端的 ACCEPT 前抢占由 helper fence 独立完成；
        - 默认返回 None 表示原包不变；
        - 显式演示改写时返回新的 MAVLink 载荷。
        """
        signed = False
        unparsed = 0
        qgc_msg = None
        with self._lock:
            self.stats["packets"] += 1
            if event.from_qgc:
                self.stats["qgc_to_px4"] += 1
                self.stats["bytes_qgc_to_px4"] += len(event.raw)
                self.stats["bytes_in"] += len(event.raw)
                if not self._saw_qgc:
                    self._saw_qgc = True
                    self.qgc_addr = (event.source[0], event.source[1])
                    self.on_log(
                        "ok",
                        f"已观察 QGC 下行：{event.source[0]}:{event.source[1]} → "
                        f"{event.destination[0]}:{event.destination[1]}",
                    )
            else:
                self.stats["px4_to_qgc"] += 1
                self.stats["bytes_px4_to_qgc"] += len(event.raw)
                self.stats["bytes_out"] += len(event.raw)
                self.px4_addr = (event.source[0], event.source[1])
                if not self._saw_px4:
                    self._saw_px4 = True
                    self.on_log(
                        "ok",
                        f"已观察 PX4 上行：{event.source[0]}:{event.source[1]} → "
                        f"{event.destination[0]}:{event.destination[1]}",
                    )

        frames, _trailing = parse_frames(event.raw)
        for frame in frames:
            if frame.signed:
                signed = True
        if signed:
            with self._lock:
                self.stats["signed"] += 1
            if not self._signed_warned:
                self._signed_warned = True
                self.on_log(
                    "warn",
                    "检测到 MAVLink2 签名帧：透明转发并按 signed/unverified 标注，"
                    "不会改写或发起主动控制。",
                )

        try:
            self.stats["telemetry_messages"] += self.telemetry.ingest(event)
        except Exception as exc:  # noqa: BLE001
            unparsed += 1
            if not self._unparsed_warned:
                self._unparsed_warned = True
                self.on_log("warn", f"遥测解析失败（已忽略，不影响转发）：{exc}")

        if self.verbose and frames:
            now = time.monotonic()
            if now - self._last_verbose_log >= 0.25:
                self._last_verbose_log = now
                names = []
                for frame in frames[:4]:
                    names.append(f"msgid={frame.msgid}")
                self.on_log("info", f"{event.direction}: {', '.join(names)}")

        # Helper has already fenced QGC takeover before ACCEPT. User observers
        # may update their action status here without blocking packet forwarding.
        with self._lock:
            observers = list(self._observers)
        for observer in observers:
            try:
                observer(event)
            except Exception as exc:  # noqa: BLE001
                self.stats["errors"] += 1
                self.on_log("warn", f"观察者处理失败（不影响透传）：{exc}")

        if self.modify and self.offset and event.from_qgc:
            modified = self._apply_demo(event.raw)
            if modified is not None:
                with self._lock:
                    self.stats["modified"] += 1
                return modified

        with self._lock:
            if unparsed:
                self.stats["unparsed"] += unparsed
            else:
                self.stats["passthrough"] += 1
        return None

    def _apply_demo(self, data: bytes) -> Optional[bytes]:
        """显式高度演示：只改完整未签名帧；任何异常都保守原样。"""
        from qgc_agent.protocol.mavlink_codec import decode_message, encode_message

        frames, trailing = parse_frames(data)
        if not frames:
            return None
        out = bytearray()
        changed_any = False
        for frame in frames:
            if frame.signed:
                out += frame.raw
                continue
            try:
                msg = decode_message(frame)
                changes = apply_altitude_offset(msg, self.offset)
                if changes:
                    out += encode_message(msg, frame)
                    changed_any = True
                    for change in changes:
                        command = f" {change.command}" if change.command else ""
                        self.on_log(
                            "modify",
                            f"演示改写 {change.msg_type}{command}：{change.detail}",
                        )
                else:
                    out += frame.raw
            except Exception:
                out += frame.raw
        out += trailing
        return bytes(out) if changed_any else None

    # ------------------------------------------------------------------ Agent 发送
    def send_agent(self, payload: bytes, **envelope) -> bool:
        transport = self._transport
        if transport is None:
            raise RuntimeError("链路未启动")
        ok = bool(transport.send_agent(payload, **envelope))
        if ok:
            with self._lock:
                self.stats["injected"] += 1
        return ok

    def acquire_lease(self, vehicle: dict, action_id: str) -> dict:
        if self._transport is None:
            raise RuntimeError("链路未启动")
        return self._transport.acquire_lease(vehicle, action_id)

    def revoke_lease(self):
        if self._transport is not None:
            return self._transport.revoke_lease()

    def encode_agent(self, msg) -> bytes:
        return self._encoder.encode(msg)

    def send_agent_message(self, msg, **envelope) -> bytes:
        raw = self._encoder.encode(msg)
        self.send_agent(raw, **envelope)
        return raw

    @property
    def agent_identity(self):
        return self.link.agent_sysid, self.link.agent_compid

    # ------------------------------------------------------------------ 其他
    @property
    def qgc_endpoint(self):
        qgc, _ = getattr(self._transport, "last_endpoints", (None, None))
        return qgc or self.qgc_addr

    @property
    def px4_endpoint(self):
        _, px4 = getattr(self._transport, "last_endpoints", (None, None))
        return px4 or self.px4_addr

    def status(self) -> dict:
        with self._lock:
            stats = dict(self.stats)
        transport_stats = self.transport_stats
        if self.backend == 'nfqueue':
            stats['queue_drops'] = transport_stats.get('queue_drops')
        return {
            "schema_version": 1,
            "running": self.running,
            "backend": self.backend_name,
            "link": self.link.to_dict(),
            "agent_identity": {"sysid": self.link.agent_sysid, "compid": self.link.agent_compid},
            "qgc_endpoint": list(self.qgc_endpoint) if self.qgc_endpoint else None,
            "px4_endpoint": list(self.px4_endpoint) if self.px4_endpoint else None,
            "stats": stats,
            "transport_stats": transport_stats,
            "helper_error": getattr(self._transport, 'error', ''),
            "demo_modify": self.modify,
            "demo_offset": self.offset,
            "uptime_s": round(time.monotonic() - self._started_at, 1) if self._started_at else 0.0,
        }

    # 兼容旧接口：直接处理一个数据报（测试/诊断）
    def _process(self, data: bytes) -> bytes:
        if self.modify and self.offset:
            out = self._apply_demo(data)
            return data if out is None else out
        return data
