"""内部 UDP 转发后端（迁移/测试用，不是透明链路证据）。

测试时假 QGC 把下行报文发到 ``relay_port``，本后端转发给 PX4；
PX4 把遥测/ACK 发到 ``upstream_port``，本后端转发给学到的 QGC 端点。
正式部署应使用 ``nfqueue`` 后端；界面会明确标注“测试后端，未接管原链路”。
"""

from __future__ import annotations

import select
import socket
import threading
import time
from typing import Callable, Optional, Tuple

from ..config import LinkConfig
from qgc_agent.protocol.events import DIRECTION_DOWN, DIRECTION_UP, PacketEvent

LogFn = Callable[[str, str], None]
PacketHandler = Callable[[PacketEvent], Optional[bytes]]
Endpoint = Tuple[str, int]


class UdpTransport:
    backend_name = "udp-test"

    def __init__(
        self,
        link: LinkConfig,
        relay_port: int,
        upstream_port: int,
        on_packet: PacketHandler,
        on_log: Optional[LogFn] = None,
    ) -> None:
        self.link = link
        self.relay_port = int(relay_port)
        self.upstream_port = int(upstream_port)
        self.on_packet = on_packet
        self.on_log = on_log or (lambda level, text: None)
        self._down: Optional[socket.socket] = None
        self._up: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._qgc_endpoint: Optional[Endpoint] = None
        self._px4_endpoint: Optional[Endpoint] = None
        self._running = False
        self._lease: Optional[dict] = None
        self._epoch = 0
        self.stats = {"packets": 0, "errors": 0, "injected": 0}

    # ------------------------------------------------------------------ 生命周期
    def start(self) -> None:
        if self._running:
            return
        try:
            self._down = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._down.bind(("127.0.0.1", self.relay_port))
            self._down.settimeout(0.2)
            self._up = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._up.bind(("127.0.0.1", self.upstream_port))
            self._up.settimeout(0.2)
        except OSError:
            self.stop()
            raise

        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="qgc-udp-relay", daemon=True)
        self._running = True
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        for sock in (self._down, self._up):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        self._down = None
        self._up = None
        self._running = False

    @property
    def running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    # ------------------------------------------------------------------ 主循环
    def _run(self) -> None:
        assert self._down is not None and self._up is not None
        while not self._stop.is_set():
            try:
                readable, _, _ = select.select([self._down, self._up], [], [], 0.2)
            except (OSError, ValueError):
                break
            for sock in readable:
                try:
                    data, addr = sock.recvfrom(65535)
                except socket.timeout:
                    continue
                except OSError:
                    return
                if sock is self._down:
                    self._handle_down(data, addr)
                else:
                    self._handle_up(data, addr)

    def _handle_down(self, data: bytes, addr: Endpoint) -> None:
        with self._lock:
            self._qgc_endpoint = (addr[0], addr[1])
            self._px4_endpoint = (self.link.px4_addresses[0], int(self.link.px4_port))
        event = PacketEvent(
            link_id=self.link.link_id,
            direction=DIRECTION_DOWN,
            source=(addr[0], addr[1]),
            destination=(self.link.px4_addresses[0], int(self.link.px4_port)),
            received_monotonic=time.monotonic(),
            raw=data,
            origin="qgc",
        )
        self.stats["packets"] += 1
        out = self.on_packet(event) or data
        try:
            assert self._up is not None
            self._up.sendto(out, (self.link.px4_addresses[0], int(self.link.px4_port)))
        except OSError as exc:
            self.stats["errors"] += 1
            self.on_log("error", f"转发到 PX4 失败：{exc}")

    def _handle_up(self, data: bytes, addr: Endpoint) -> None:
        with self._lock:
            self._px4_endpoint = (addr[0], addr[1])
            qgc = self._qgc_endpoint
        event = PacketEvent(
            link_id=self.link.link_id,
            direction=DIRECTION_UP,
            source=(addr[0], addr[1]),
            destination=qgc or ("0.0.0.0", 0),
            received_monotonic=time.monotonic(),
            raw=data,
            origin="px4",
        )
        self.stats["packets"] += 1
        out = self.on_packet(event) or data
        if qgc is None:
            self.on_log("warn", "收到 PX4 上行报文，但尚未学习到 QGC 端点，暂不转发")
            return
        try:
            assert self._up is not None
            self._up.sendto(out, qgc)
        except OSError as exc:
            self.stats["errors"] += 1
            self.on_log("error", f"转发遥测到 QGC 失败：{exc}")

    # ------------------------------------------------------------------ 注入
    @property
    def last_endpoints(self):
        with self._lock:
            return self._qgc_endpoint, self._px4_endpoint

    def acquire_lease(self, vehicle: dict, action_id: str) -> dict:
        """测试后端的租约只是本地记录，不提供特权仲裁。

        参数与正式 helper 保持一致，便于 ControlService 用同一路径验证；
        但只有正式 nfqueue 后端的租约能防止无特权进程绕过。
        """
        from qgc_agent.platform_link.inject import InjectionError

        with self._lock:
            if self._qgc_endpoint is None:
                raise InjectionError("peer_unresolved：尚未观测到 QGC 端点")
            if vehicle.get("link_id") != self.link.link_id:
                raise InjectionError("target_not_found")
            if not isinstance(action_id, str) or not 1 <= len(action_id) <= 64:
                raise InjectionError("invalid_action_id")
            now = time.monotonic()
            if self._lease is not None and self._lease["expires_at"] > now:
                raise InjectionError("control_busy")
            self._epoch += 1
            self._lease = dict(epoch=self._epoch, action_id=action_id,
                               sysid=int(vehicle["sysid"]),
                               compid=int(vehicle["compid"]),
                               expires_at=now + 0.5)
            return dict(self._lease)

    def revoke_lease(self):
        with self._lock:
            self._epoch += 1
            self._lease = None

    def send_agent(self, payload: bytes, *, epoch=None, action_id=None,
                   expires_at=None) -> bool:
        """与正式后端相同的租约/身份/目标校验；仅用于本地测试。"""
        import math

        from qgc_agent.platform_link.inject import InjectionError
        from qgc_agent.protocol.mavlink_codec import decode_message, parse_frames

        if epoch is None or action_id is None or expires_at is None:
            raise InjectionError("lease_required：acquire_lease 后携带 epoch/action_id/expires_at")
        with self._lock:
            lease = self._lease
            if (lease is None or epoch != lease["epoch"] or action_id != lease["action_id"]):
                raise InjectionError("lease_revoked")
            now = time.monotonic()
            if not isinstance(expires_at, (int, float)) or not math.isfinite(expires_at) \
                    or not now < expires_at <= now + 0.5:
                raise InjectionError("expired_envelope")
            if now > lease["expires_at"]:
                self.revoke_lease()
                raise InjectionError("lease_expired")
            frames, trailing = parse_frames(payload)
            if len(frames) != 1 or trailing or frames[0].signed:
                raise InjectionError("invalid_injection_frame")
            frame = frames[0]
            if (frame.sysid, frame.compid) != (self.link.agent_sysid, self.link.agent_compid):
                raise InjectionError("invalid_agent_identity")
            msg = decode_message(frame)
            if (getattr(msg, "target_system", None),
                    getattr(msg, "target_component", None)) != (lease["sysid"], lease["compid"]):
                raise InjectionError("invalid_target")
            lease["expires_at"] = expires_at
            try:
                assert self._up is not None
                self._up.sendto(payload, (self.link.px4_addresses[0], int(self.link.px4_port)))
            except OSError as exc:
                raise InjectionError(f"测试后端注入失败：{exc}") from exc
            self.stats["injected"] += 1
            return True
