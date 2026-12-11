"""Local Unix socket framing, access checks, and client for Runtime."""

from __future__ import annotations

import fcntl
import json
import os
import socket
import stat
import struct
import threading
from typing import TYPE_CHECKING, Optional

from ..control import ControlError

if TYPE_CHECKING:
    from ..runtime import Runtime


MAX_REQUEST_BYTES = 1_000_000


def default_runtime_socket() -> str:
    if override := os.environ.get("QGC_AGENT_RUNTIME_SOCKET"):
        return os.path.abspath(os.path.expanduser(override))
    base = os.environ.get("XDG_RUNTIME_DIR")
    if base and os.path.isdir(base):
        return os.path.join(base, "qgc-agent", "runtime.sock")
    return os.path.join(f"/tmp/qgc-agent-{os.getuid()}", "runtime.sock")


class RuntimeServer:
    def __init__(self, runtime: Runtime, socket_path: str) -> None:
        self.runtime = runtime
        self.socket_path = socket_path
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._owner_fd = None

    def start(self) -> None:
        directory = os.path.dirname(self.socket_path)
        os.makedirs(directory, mode=0o700, exist_ok=True)
        st = os.lstat(directory)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise RuntimeError('Runtime目录不是当前用户拥有的真实目录')
        os.chmod(directory, 0o700)
        fd = os.open(os.path.join(directory, 'runtime.lock'),
                     os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise RuntimeError('Runtime已运行，不能覆盖IPC端点') from exc
        self._owner_fd = fd
        try:
            os.unlink(self.socket_path)
        except OSError:
            pass
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(self.socket_path)
        os.chmod(self.socket_path, 0o600)
        sock.listen(16)
        sock.settimeout(0.3)
        self._sock = sock
        self._stop.clear()
        self._thread = threading.Thread(target=self._accept_loop, name="qgc-runtime-ipc", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        if self._owner_fd is not None:
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass
            os.close(self._owner_fd)
            self._owner_fd = None

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _peer_ok(self, conn: socket.socket) -> bool:
        try:
            raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            _pid, uid, _gid = struct.unpack("3i", raw)
            return uid == os.getuid()
        except OSError:
            return False

    def _handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(120.0)
            if not self._peer_ok(conn):
                return
            buffer = b""
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(65536)
                except socket.timeout:
                    break
                if not chunk:
                    break
                buffer += chunk
                if len(buffer) > MAX_REQUEST_BYTES:
                    self._send(conn, {"id": None, "ok": False, "error": {
                        "code": "request_too_large", "message": "请求超过 1 MiB"}})
                    break
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    if not line.strip():
                        continue
                    self._process_line(conn, line)
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _process_line(self, conn: socket.socket, line: bytes) -> None:
        request_id = None
        try:
            request = json.loads(line.decode("utf-8"))
            request_id = request.get("id")
            method = str(request.get("method", ""))
            params = request.get("params") or {}
            result = self.runtime.dispatch(method, params)
            self._send(conn, {"id": request_id, "ok": True, "result": result})
        except ControlError as exc:
            self._send(conn, {"id": request_id, "ok": False, "error": exc.to_dict()})
        except ValueError as exc:
            self._send(conn, {"id": request_id, "ok": False, "error": {
                "code": getattr(exc, "code", "invalid_request"), "message": str(exc)}})
        except Exception as exc:  # noqa: BLE001
            self._send(conn, {"id": request_id, "ok": False, "error": {
                "code": "runtime_error", "message": str(exc)}})

    @staticmethod
    def _send(conn: socket.socket, payload: dict) -> None:
        try:
            conn.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        except OSError:
            pass


class RuntimeClient:
    """普通用户 IPC 客户端（MCP/CLI 使用）。"""

    def __init__(self, socket_path: Optional[str] = None, timeout: float = 120.0) -> None:
        self.socket_path = socket_path or default_runtime_socket()
        self.timeout = timeout

    def call(self, method: str, params: Optional[dict] = None, request_id: int = 1) -> dict:
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(self.timeout)
            sock.connect(self.socket_path)
        except (OSError, FileNotFoundError) as exc:
            return {
                "ok": False,
                "error": {"code": "runtime_unavailable", "message": f"Runtime 不可用：{exc}"},
            }
        try:
            payload = {"id": request_id, "method": method, "params": params or {}}
            sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            buffer = b""
            while b"\n" not in buffer:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buffer += chunk
                if len(buffer) > MAX_REQUEST_BYTES:
                    break
            line = buffer.split(b"\n", 1)[0]
            return json.loads(line.decode("utf-8"))
        except (OSError, ValueError) as exc:
            return {
                "ok": False,
                "error": {"code": "runtime_error", "message": str(exc)},
            }
        finally:
            try:
                sock.close()
            except OSError:
                pass
