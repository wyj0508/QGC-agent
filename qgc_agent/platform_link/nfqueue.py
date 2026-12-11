"""libnetfilter_queue 的集中 ctypes 适配层。

- 不依赖第三方 Python 绑定；通过发行版库 ``libnetfilter-queue1`` 调用公开 API。
- 队列创建成功后设置 ``NFQA_CFG_F_FAIL_OPEN``：队列满时放行原包，避免阻断链路；
  nft 规则里的 ``bypass`` 负责“无人监听时”放行。
- 回调只做有界工作；处理异常一律返回 ACCEPT，原包不受损。
- 本模块不安装系统包。库缺失时由调用方在接管链路之前明确报错。

搜索顺序：``QGC_AGENT_NFQUEUE_LIB`` → 项目 ``.vendor/lib`` → 系统动态库。
项目内 ``.vendor/lib`` 由 ``tools/fetch_nfqueue_lib.sh`` 以普通用户下载解包，
仅用于无法安装系统包时的本地验证；正式部署仍建议安装发行版依赖。
"""

from __future__ import annotations

import ctypes
import ctypes.util
import errno
import os
import select
import socket
import struct
import threading
import time
from pathlib import Path
from typing import Callable, Optional, Tuple

# netfilter queue constants
NFQNL_COPY_NONE = 0
NFQNL_COPY_META = 1
NFQNL_COPY_PACKET = 2
NFQA_CFG_F_FAIL_OPEN = 1 << 0
NFQA_CFG_F_CONNTRACK = 1 << 1
NFQA_CFG_F_GSO = 1 << 2

NF_ACCEPT = 1
NF_DROP = 0

_LIB_NAMES = ("libnetfilter_queue.so.1", "libnetfilter_queue.so")
_VENDOR_DIR = os.path.join(
    Path(__file__).resolve().parents[2], ".vendor", "lib"
)


class NFQueueError(RuntimeError):
    """libnetfilter_queue 不可用或队列操作失败。"""


def libnetfilter_queue_path() -> Optional[str]:
    explicit = os.environ.get("QGC_AGENT_NFQUEUE_LIB")
    if explicit and os.path.isfile(explicit):
        return explicit
    for name in _LIB_NAMES:
        candidate = os.path.join(_VENDOR_DIR, name)
        if os.path.exists(candidate):
            return candidate
    found = ctypes.util.find_library("netfilter_queue")
    if found:
        return found
    for name in _LIB_NAMES:
        try:
            ctypes.CDLL(name)
            return name
        except OSError:
            continue
    return None


class _PacketHdr(ctypes.Structure):
    _fields_ = [
        ("packet_id", ctypes.c_uint32),   # __be32
        ("hw_protocol", ctypes.c_uint16),
        ("hook", ctypes.c_uint8),
    ]


Callback = Callable[[bytes, int], Optional[bytes]]
LogFn = Callable[[str, str], None]


class NFQueue:
    """一个 NFQUEUE 队列。

    ``on_packet(payload, hook) -> bytes | None``：
    返回 ``None`` 表示原样 ACCEPT；返回 bytes 表示用新载荷替换后 ACCEPT
    （仅用于显式演示改写，正式透明链路默认不替换）。
    """

    _CALLBACK_TYPE = ctypes.CFUNCTYPE(
        ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p
    )

    def __init__(
        self,
        queue_num: int,
        on_packet: Callback,
        on_log: Optional[LogFn] = None,
        copy_range: int = 0xFFFF,
        fail_open: bool = True,
    ) -> None:
        self.queue_num = int(queue_num)
        self.on_packet = on_packet
        self.on_log = on_log or (lambda level, text: None)
        self.copy_range = int(copy_range)
        self.fail_open = fail_open
        self._lib = None
        self._handle = None
        self._queue = None
        self._fd = -1
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._cb_ref = None
        self._running = False
        self.last_progress = time.monotonic()
        self.stats = {
            "packets": 0,
            "accepted": 0,
            "replaced": 0,
            "errors": 0,
            "overflows": 0,
        }

    # ------------------------------------------------------------------ 加载
    def _load(self) -> None:
        path = libnetfilter_queue_path()
        if not path:
            raise NFQueueError(
                "未找到 libnetfilter_queue。请安装发行版依赖 libnetfilter-queue1"
                "（Debian/Ubuntu：sudo apt install libnetfilter-queue1），"
                "或运行 tools/fetch_nfqueue_lib.sh 将库解包到项目 .vendor/lib 用于本地验证。"
            )
        try:
            lib = ctypes.CDLL(path, use_errno=True)
        except OSError as exc:
            raise NFQueueError(f"加载 {path} 失败：{exc}") from exc

        lib.nfq_open.restype = ctypes.c_void_p
        lib.nfq_close.argtypes = [ctypes.c_void_p]
        lib.nfq_close.restype = ctypes.c_int
        lib.nfq_unbind_pf.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.nfq_unbind_pf.restype = ctypes.c_int
        lib.nfq_bind_pf.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.nfq_bind_pf.restype = ctypes.c_int
        lib.nfq_create_queue.restype = ctypes.c_void_p
        lib.nfq_create_queue.argtypes = [
            ctypes.c_void_p, ctypes.c_uint16, ctypes.c_void_p, ctypes.c_void_p
        ]
        lib.nfq_destroy_queue.argtypes = [ctypes.c_void_p]
        lib.nfq_destroy_queue.restype = ctypes.c_int
        lib.nfq_set_mode.argtypes = [ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint32]
        lib.nfq_set_mode.restype = ctypes.c_int
        lib.nfq_set_queue_flags.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32]
        lib.nfq_set_queue_flags.restype = ctypes.c_int
        lib.nfq_fd.argtypes = [ctypes.c_void_p]
        lib.nfq_fd.restype = ctypes.c_int
        lib.nfq_handle_packet.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        lib.nfq_handle_packet.restype = ctypes.c_int
        lib.nfq_get_msg_packet_hdr.argtypes = [ctypes.c_void_p]
        lib.nfq_get_msg_packet_hdr.restype = ctypes.c_void_p
        lib.nfq_get_payload.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte))
        ]
        lib.nfq_get_payload.restype = ctypes.c_int
        lib.nfq_set_verdict.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
            ctypes.c_uint32, ctypes.c_char_p,
        ]
        lib.nfq_set_verdict.restype = ctypes.c_int
        self._lib = lib

    # ------------------------------------------------------------------ 生命周期
    def start(self) -> None:
        if self._running:
            return
        if not 1 <= self.queue_num <= 65535:
            raise NFQueueError(f"队列编号不合法：{self.queue_num}")
        self._load()
        lib = self._lib
        assert lib is not None
        handle = lib.nfq_open()
        if not handle:
            raise NFQueueError(f"nfq_open 失败（权限或内核支持不足）：{os.strerror(ctypes.get_errno())}")
        self._handle = handle
        try:
            # Never globally unbind a protocol: another application may own queues.
            if lib.nfq_bind_pf(handle, socket.AF_INET) < 0:
                raise NFQueueError(
                    "nfq_bind_pf 失败：需要 CAP_NET_ADMIN（非 root 时通过 pkexec 或 sudo 运行 helper）"
                )
            self._cb_ref = self._CALLBACK_TYPE(self._dispatch)
            queue = lib.nfq_create_queue(handle, self.queue_num, self._cb_ref, None)
            if not queue:
                raise NFQueueError(
                    f"创建 NFQUEUE {self.queue_num} 失败：队列已被占用或权限不足"
                )
            self._queue = queue
            if lib.nfq_set_mode(queue, NFQNL_COPY_PACKET, self.copy_range) < 0:
                raise NFQueueError("nfq_set_mode 失败")
            # Let the kernel normalize GSO before handing packets to this adapter.
            flags = NFQA_CFG_F_FAIL_OPEN if self.fail_open else 0
            rc = lib.nfq_set_queue_flags(queue, NFQA_CFG_F_FAIL_OPEN | NFQA_CFG_F_GSO, flags)
            if rc < 0:
                raise NFQueueError("nfq_set_queue_flags 失败，不能保证队列满时放行")
            self._fd = lib.nfq_fd(handle)
            if self._fd < 0:
                raise NFQueueError("nfq_fd 失败")
        except Exception:
            self._teardown()
            raise

        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name=f"nfqueue-{self.queue_num}", daemon=True
        )
        self._running = True
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=1.5)
            if thread.is_alive():
                raise NFQueueError("队列线程未退出；由 supervisor 撤销规则并终止 worker")
            self._thread = None
        self._teardown()
        self._running = False

    @property
    def running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    def _teardown(self) -> None:
        lib = self._lib
        if lib is None:
            return
        if self._queue is not None:
            try:
                lib.nfq_destroy_queue(self._queue)
            except Exception:
                pass
            self._queue = None
        if self._handle is not None:
            try:
                lib.nfq_close(self._handle)
            except Exception:
                pass
            self._handle = None
        self._fd = -1

    # ------------------------------------------------------------------ 主循环
    def _run(self) -> None:
        assert self._lib is not None
        while not self._stop.is_set():
            self.last_progress = time.monotonic()
            try:
                readable, _, _ = select.select([self._fd], [], [], 0.2)
            except (OSError, ValueError):
                break
            if not readable:
                continue
            try:
                data = os.read(self._fd, 131072)
            except OSError as exc:
                if exc.errno in (errno.EINTR, errno.EAGAIN):
                    continue
                if exc.errno == errno.ENOBUFS:
                    self.stats["overflows"] += 1
                    self.on_log("warn", "NFQUEUE netlink 缓冲区溢出；观测不完整，暂停主动控制")
                    continue
                self.stats["errors"] += 1
                self.on_log("error", f"读取 NFQUEUE 失败：{exc}")
                break
            if not data:
                continue
            try:
                self._lib.nfq_handle_packet(self._handle, data, len(data))
            except Exception as exc:  # noqa: BLE001
                self.stats["errors"] += 1
                self.on_log("error", f"NFQUEUE 处理异常：{exc}")

    def _dispatch(self, qh, nfmsg, nfad, _data) -> int:
        """C 回调：解析、交给 Python，然后给出 verdict。异常时 ACCEPT。"""
        lib = self._lib
        assert lib is not None
        try:
            hdr_ptr = lib.nfq_get_msg_packet_hdr(nfad)
            if not hdr_ptr:
                return 0
            hdr = _PacketHdr.from_address(hdr_ptr)
            packet_id = socket.ntohl(int(hdr.packet_id))
            payload_ptr = ctypes.POINTER(ctypes.c_ubyte)()
            length = lib.nfq_get_payload(nfad, ctypes.byref(payload_ptr))
            payload = b""
            if length > 0 and payload_ptr:
                payload = bytes(bytearray(payload_ptr[:length]))
            self.stats["packets"] += 1
            replacement = self.on_packet(payload, int(hdr.hook))
            if replacement is None or replacement == payload:
                lib.nfq_set_verdict(qh, packet_id, NF_ACCEPT, 0, None)
                self.stats["accepted"] += 1
            else:
                lib.nfq_set_verdict(qh, packet_id, NF_ACCEPT, len(replacement), replacement)
                self.stats["replaced"] += 1
        except Exception as exc:  # noqa: BLE001
            self.stats["errors"] += 1
            self.on_log("error", f"NFQUEUE 回调异常，已放行原包：{exc}")
            try:
                hdr_ptr = lib.nfq_get_msg_packet_hdr(nfad)
                if hdr_ptr:
                    hdr = _PacketHdr.from_address(hdr_ptr)
                    lib.nfq_set_verdict(
                        qh, socket.ntohl(int(hdr.packet_id)), NF_ACCEPT, 0, None
                    )
            except Exception:
                pass
        return 0


# --------------------------------------------------------------------------- 工具
def parse_udp_packet(packet: bytes) -> Optional[Tuple[str, int, str, int, bytes]]:
    """解析完整 IPv4/UDP 报文，返回 (src_ip, src_port, dst_ip, dst_port, payload)。"""
    if len(packet) < 28:
        return None
    version_ihl = packet[0]
    if version_ihl >> 4 != 4:
        return None
    ihl = (version_ihl & 0x0F) * 4
    if ihl < 20 or len(packet) < ihl + 8:
        return None
    if packet[9] != socket.IPPROTO_UDP:
        return None
    total_len = struct.unpack("!H", packet[2:4])[0]
    if total_len < ihl + 8:
        return None
    end = min(len(packet), total_len)
    if total_len > len(packet):
        return None
    if struct.unpack("!H", packet[6:8])[0] & 0x3FFF:
        return None  # 分片保守不解析
    src_ip = socket.inet_ntoa(packet[12:16])
    dst_ip = socket.inet_ntoa(packet[16:20])
    src_port, dst_port, udp_len = struct.unpack("!HHH", packet[ihl:ihl + 6])
    if udp_len < 8 or ihl + udp_len > end:
        return None
    payload = packet[ihl + 8: ihl + udp_len]
    return src_ip, src_port, dst_ip, dst_port, payload


def checksum16(data: bytes) -> int:
    if len(data) % 2:
        data += b"\x00"
    total = 0
    for index in range(0, len(data), 2):
        total += (data[index] << 8) | data[index + 1]
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return (~total) & 0xFFFF


def build_udp_packet(
    src_ip: str,
    src_port: int,
    dst_ip: str,
    dst_port: int,
    payload: bytes,
    ident: int = 0,
    ttl: int = 64,
) -> bytes:
    """构造完整 IPv4/UDP 报文（含 IP/UDP 校验和），供受限 raw 注入使用。"""
    udp_len = 8 + len(payload)
    udp = struct.pack("!HHHH", src_port, dst_port, udp_len, 0) + payload
    pseudo = (
        socket.inet_aton(src_ip)
        + socket.inet_aton(dst_ip)
        + struct.pack("!BBH", 0, socket.IPPROTO_UDP, udp_len)
    )
    udp_crc = checksum16(pseudo + udp)
    if udp_crc == 0:
        udp_crc = 0xFFFF
    udp = struct.pack("!HHHH", src_port, dst_port, udp_len, udp_crc) + payload
    ip = struct.pack(
        "!BBHHHBBH4s4s",
        0x45, 0, 20 + udp_len, ident & 0xFFFF, 0x4000, ttl,
        socket.IPPROTO_UDP, 0, socket.inet_aton(src_ip), socket.inet_aton(dst_ip),
    )
    ip_crc = checksum16(ip)
    ip = struct.pack(
        "!BBHHHBBH4s4s",
        0x45, 0, 20 + udp_len, ident & 0xFFFF, 0x4000, ttl,
        socket.IPPROTO_UDP, ip_crc, socket.inet_aton(src_ip), socket.inet_aton(dst_ip),
    )
    return ip + udp
