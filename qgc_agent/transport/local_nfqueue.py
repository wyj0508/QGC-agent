"""正式透明后端：两方向各一个 NFQUEUE，原包 ACCEPT。

数据流（同机）：
    QGC --OUTPUT--> [queue down] --ACCEPT--> PX4        （观察下行命令）
    PX4 --INPUT---> [queue up]   --ACCEPT--> QGC        （观察遥测/ACK）
    Agent --raw(标记 mark)--> OUTPUT --ACCEPT--> PX4    （复用 QGC 元组）

普通报文不会被复制、改地址或改端口；只有显式演示改写才替换 MAVLink 载荷，
并在本层重算 UDP/IP 校验和。默认关闭演示改写。
"""

from __future__ import annotations

import socket
import struct
import threading
from typing import Callable, Optional, Tuple

from ..config import LinkConfig
from qgc_agent.protocol.events import DIRECTION_DOWN, DIRECTION_UP, PacketEvent
from qgc_agent.platform_link.inject import InjectionError, RawInjector
from qgc_agent.platform_link.nfqueue import NFQueue, NFQueueError, checksum16, parse_udp_packet

LogFn = Callable[[str, str], None]
PacketHandler = Callable[[PacketEvent], Optional[bytes]]
Endpoint = Tuple[str, int]


class LocalNFQueueTransport:
    backend_name = "nfqueue-transparent"

    def __init__(
        self,
        link: LinkConfig,
        on_packet: PacketHandler,
        on_log: Optional[LogFn] = None,
    ) -> None:
        self.link = link
        self.on_packet = on_packet
        self.on_log = on_log or (lambda level, text: None)
        self._down: Optional[NFQueue] = None
        self._up: Optional[NFQueue] = None
        self._injector = RawInjector(link.injection_mark, self.on_log)
        self._lock = threading.RLock()
        self._last_qgc_endpoint: Optional[Endpoint] = None
        self._last_px4_endpoint: Optional[Endpoint] = None
        self._running = False
        self._started_at = 0.0
        self.stats = {"packets": 0, "errors": 0, "injected": 0, "replaced": 0}

    # ------------------------------------------------------------------ 生命周期
    def start(self) -> None:
        if self._running:
            return
        self.link.validate()
        down = NFQueue(self.link.queue_num, self._handle_down, self.on_log)
        up = NFQueue(self.link.input_queue_num, self._handle_up, self.on_log)
        try:
            down.start()
            up.start()
            self._injector.open()
        except Exception:
            try:
                down.stop()
            finally:
                up.stop()
                self._injector.close()
            raise
        self._down, self._up = down, up
        self._running = True
        self.on_log(
            "ok",
            f"透明后端已启动：OUTPUT queue {self.link.queue_num} / "
            f"INPUT queue {self.link.input_queue_num}（原包 ACCEPT，不改端口）",
        )

    def stop(self) -> None:
        self._running = False
        for queue in (self._down, self._up):
            if queue is not None:
                try:
                    queue.stop()
                except Exception:
                    pass
        self._down = None
        self._up = None
        self._injector.close()

    @property
    def running(self) -> bool:
        return self._running and bool(self._down and self._down.running and self._up and self._up.running)

    # ------------------------------------------------------------------ 回调
    def _handle_down(self, packet: bytes, _hook: int) -> Optional[bytes]:
        parsed = parse_udp_packet(packet)
        if parsed is None:
            return None
        src_ip, src_port, dst_ip, dst_port, payload = parsed
        with self._lock:
            self._last_qgc_endpoint = (src_ip, src_port)
            self._last_px4_endpoint = (dst_ip, dst_port)
        event = PacketEvent(
            link_id=self.link.link_id,
            direction=DIRECTION_DOWN,
            source=(src_ip, src_port),
            destination=(dst_ip, dst_port),
            received_monotonic=__import__("time").monotonic(),
            raw=payload,
            origin="qgc",
        )
        self.stats["packets"] += 1
        replacement = self.on_packet(event)
        if replacement is None or replacement == payload:
            return None
        self.stats["replaced"] += 1
        return replace_payload(packet, replacement)

    def _handle_up(self, packet: bytes, _hook: int) -> Optional[bytes]:
        parsed = parse_udp_packet(packet)
        if parsed is None:
            return None
        src_ip, src_port, dst_ip, dst_port, payload = parsed
        with self._lock:
            self._last_px4_endpoint = (src_ip, src_port)
            self._last_qgc_endpoint = (dst_ip, dst_port)
        event = PacketEvent(
            link_id=self.link.link_id,
            direction=DIRECTION_UP,
            source=(src_ip, src_port),
            destination=(dst_ip, dst_port),
            received_monotonic=__import__("time").monotonic(),
            raw=payload,
            origin="px4",
        )
        self.stats["packets"] += 1
        replacement = self.on_packet(event)
        if replacement is None or replacement == payload:
            return None
        self.stats["replaced"] += 1
        return replace_payload(packet, replacement)

    # ------------------------------------------------------------------ 注入
    @property
    def last_endpoints(self) -> Tuple[Optional[Endpoint], Optional[Endpoint]]:
        with self._lock:
            return self._last_qgc_endpoint, self._last_px4_endpoint

    def send_agent(self, payload: bytes) -> bool:
        qgc, px4 = self.last_endpoints
        if qgc is None or px4 is None:
            raise InjectionError("peer_unresolved：尚未观测到完整的 QGC→PX4 元组")
        if not self._running:
            raise InjectionError("链路未启动")
        ok = self._injector.send(payload, qgc, px4)
        if ok:
            self.stats["injected"] += 1
        return ok


# --------------------------------------------------------------------------- 工具
def replace_payload(packet: bytes, new_payload: bytes) -> bytes:
    """替换完整 IPv4/UDP 报文的 UDP 载荷并重算校验和。"""
    ihl = (packet[0] & 0x0F) * 4
    if packet[0] >> 4 != 4 or ihl < 20 or packet[9] != socket.IPPROTO_UDP:
        raise ValueError("不是完整 IPv4/UDP 报文")
    src_port, dst_port = struct.unpack("!HH", packet[ihl:ihl + 4])
    src_ip = socket.inet_ntoa(packet[12:16])
    dst_ip = socket.inet_ntoa(packet[16:20])
    udp_len = 8 + len(new_payload)
    udp = struct.pack("!HHHH", src_port, dst_port, udp_len, 0) + new_payload
    pseudo = (
        socket.inet_aton(src_ip) + socket.inet_aton(dst_ip)
        + struct.pack("!BBH", 0, socket.IPPROTO_UDP, udp_len)
    )
    udp_crc = checksum16(pseudo + udp) or 0xFFFF
    udp = struct.pack("!HHHH", src_port, dst_port, udp_len, udp_crc) + new_payload

    header = bytearray(packet[:ihl])
    total_len = ihl + udp_len
    struct.pack_into("!H", header, 2, total_len)
    struct.pack_into("!H", header, 10, 0)
    ip_crc = checksum16(bytes(header))
    struct.pack_into("!H", header, 10, ip_crc)
    return bytes(header) + udp
