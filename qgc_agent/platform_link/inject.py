"""受限 raw IPv4/UDP 注入：复用已观测的 QGC→PX4 五元组。

- 只在已经观测到 QGC 本地端点后才允许注入（否则 peer_unresolved）。
- 源地址必须是本机地址，且与观测值一致；不提供“任意 IP 包”接口。
- 使用 SO_MARK 标记，nftables 在 OUTPUT 首条规则 ACCEPT，避免再次入队形成回环。
- 需要 CAP_NET_RAW；正式部署由特权 helper 持有，普通 Runtime 只通过受控接口调用。
"""

from __future__ import annotations

import os
import socket
import threading
from typing import Callable, Optional, Tuple

from qgc_agent.platform_link.nfqueue import build_udp_packet

LogFn = Callable[[str, str], None]
Endpoint = Tuple[str, int]


class InjectionError(RuntimeError):
    pass


class RawInjector:
    def __init__(self, mark: int, on_log: Optional[LogFn] = None) -> None:
        self.mark = int(mark)
        self.on_log = on_log or (lambda level, text: None)
        self._sock: Optional[socket.socket] = None
        self._lock = threading.Lock()
        self._ident = 0
        self.stats = {"sent": 0, "errors": 0}

    def open(self) -> None:
        if self._sock is not None:
            return
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_RAW)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_HDRINCL, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_MARK, self.mark)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        except OSError as exc:
            if sock is not None:
                sock.close()
            raise InjectionError(
                f"创建 raw 注入 socket 失败（需要 CAP_NET_RAW/root）：{exc}"
            ) from exc
        self._sock = sock

    def close(self) -> None:
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    @property
    def available(self) -> bool:
        return self._sock is not None

    def send(self, payload: bytes, source: Endpoint, destination: Endpoint) -> bool:
        """按已观测元组发送一个 MAVLink 载荷。"""
        if not payload:
            raise InjectionError("空载荷")
        if len(payload) > 65000 or not ensure_local_source(source[0]):
            raise InjectionError("注入载荷过大或源地址不是本机地址")
        self.open()
        assert self._sock is not None
        with self._lock:
            self._ident = (self._ident + 1) & 0xFFFF
            ident = self._ident
            packet = build_udp_packet(
                source[0], int(source[1]), destination[0], int(destination[1]),
                payload, ident=ident,
            )
            try:
                self._sock.sendto(packet, (destination[0], int(destination[1])))
            except OSError as exc:
                self.stats["errors"] += 1
                raise InjectionError(f"raw 注入失败：{exc}") from exc
            self.stats["sent"] += 1
            return True


def ensure_local_source(address: str) -> bool:
    """保守检查：源地址必须是本机地址（回环或本机接口）。"""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind((address, 0))
            return True
        finally:
            sock.close()
    except OSError:
        return False
