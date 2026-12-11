"""Unprivileged proxy for the fixed privileged link helper.

Packet observations are dispatched outside the IPC reader. A slow user observer
cannot delay a kernel verdict or deadlock an injection RPC. Only link_helper owns
rules, queues and raw sockets; stop returns after rule removal.
"""
import base64
import itertools
import os
import queue
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from qgc_agent.protocol.events import PacketEvent
from qgc_agent.platform_link.inject import InjectionError
from qgc_agent.platform_link.link_helper import helper_pythonpath, send_message, receive_message
from qgc_agent.platform_link.nfqueue import NFQueueError, libnetfilter_queue_path
from .local_nfqueue import replace_payload  # compatibility for packet utility callers


class NFQueueTransport:
    backend_name = 'nfqueue-transparent'

    def __init__(self, link, on_packet, on_log=None, *, demo=False, offset=0.0):
        self.link, self.on_packet = link, on_packet
        self.on_log = on_log or (lambda level, text: None)
        self.demo, self.offset = demo, offset
        self._running = False
        self._conn = None
        self._process = None
        self._directory = None
        self._threads = []
        self._stop = threading.Event()
        self._closing = threading.Event()
        self._pending = {}
        self._pending_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._ids = itertools.count(1)
        self._packets = queue.Queue(maxsize=1024)
        self._last_endpoints = (None, None)
        self.stats = {'packets': 0, 'errors': 0, 'injected': 0, 'replaced': 0,
                      'event_drops': 0, 'degraded': False}
        self.error = ''

    def start(self):
        if self.running:
            return
        self.link.validate()
        if not libnetfilter_queue_path():
            raise NFQueueError('缺少 libnetfilter_queue；透明链路未接管')
        # mkdtemp is private to this user. No TCP/UDP listener is created.
        self._directory = tempfile.mkdtemp(prefix='qgc-agent-link-')
        address = os.path.join(self._directory, 'helper.sock')
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        listener.bind(address)
        os.chmod(address, 0o600)
        listener.listen(1)
        listener.settimeout(180 if os.geteuid() != 0 else 8)
        root = str(Path(__file__).resolve().parents[2])
        argv = [sys.executable, '-B', '-m', 'qgc_agent.link_helper',
                '--socket', address, '--uid', str(os.getuid())]
        if os.geteuid() != 0:
            pkexec = shutil.which('pkexec')
            env_bin = shutil.which('env') or '/usr/bin/env'
            if not pkexec:
                listener.close()
                shutil.rmtree(self._directory)
                raise NFQueueError('找不到 pkexec；无法启动固定特权 helper')
            argv = [pkexec, env_bin, f'PYTHONPATH={helper_pythonpath()}'] + argv
        self._helper_stderr = tempfile.TemporaryFile(mode='w+')
        try:
            self._process = subprocess.Popen(argv, cwd=root, stdin=subprocess.DEVNULL,
                                             stdout=subprocess.DEVNULL,
                                             stderr=self._helper_stderr)
            # Poll so a denied authorization doesn't stall for the whole timeout.
            deadline = time.monotonic() + listener.gettimeout()
            listener.settimeout(.1)
            while True:
                try:
                    self._conn, _ = listener.accept()
                    break
                except socket.timeout:
                    if self._process.poll() is not None:
                        detail = ''
                        try:
                            self._helper_stderr.seek(0)
                            detail = self._helper_stderr.read().strip()[-800:]
                        except Exception:
                            pass
                        raise NFQueueError(
                            'helper 启动失败或系统授权被拒绝'
                            + (f'：{detail}' if detail else '')
                        )
                    if time.monotonic() >= deadline:
                        raise NFQueueError('helper 授权/连接超时')
            _pid, uid, _gid = struct.unpack('3i', self._conn.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != 0:
                raise NFQueueError('特权 helper 身份校验失败')
            self._conn.settimeout(8)
            send_message(self._conn, dict(link=self.link.to_dict(),
                                         demo=dict(demo=self.demo, offset=self.offset)))
            message = receive_message(self._conn)
            if message.get('type') != 'ready':
                raise NFQueueError(message.get('error', 'helper_start_failed'))
            self.stats.update(worker_pid=message['worker_pid'],
                              supervisor_pid=message['supervisor_pid'])
            self._conn.settimeout(.2)
            self._running = True
            self._stop.clear()
            self._closing.clear()
            self._threads = [threading.Thread(target=target, daemon=True, name=name)
                             for target, name in [(self._read, 'qgc-helper-ipc'),
                                                  (self._dispatch, 'qgc-observers'),
                                                  (self._heartbeat, 'qgc-helper-heartbeat')]]
            for thread in self._threads:
                thread.start()
        except (OSError, EOFError) as exc:
            self.stop()
            raise NFQueueError(f'helper 启动失败：{exc}') from exc
        except Exception:
            self.stop()
            raise
        finally:
            listener.close()
            try:
                if getattr(self, '_helper_stderr', None) is not None:
                    self._helper_stderr.close()
                    self._helper_stderr = None
            except Exception:
                pass

    @property
    def running(self):
        return self._running and self._process is not None and self._process.poll() is None

    @property
    def last_endpoints(self):
        return self._last_endpoints

    def _send(self, message):
        with self._write_lock:
            if self._conn is None or not send_message(self._conn, message):
                raise InjectionError('helper_ipc_unavailable')

    def _rpc(self, op, **kwargs):
        if not self.running:
            raise InjectionError(self.error or 'helper_unavailable')
        request_id = next(self._ids)
        response = queue.Queue(maxsize=1)
        with self._pending_lock:
            self._pending[request_id] = response
        try:
            self._send(dict(op=op, id=request_id, **kwargs))
            try:
                result = response.get(timeout=2)
            except queue.Empty as exc:
                raise InjectionError('helper_rpc_timeout') from exc
            if result.get('error'):
                raise InjectionError(result['error'])
            return result.get('result')
        finally:
            with self._pending_lock:
                self._pending.pop(request_id, None)

    def _read(self):
        try:
            while not self._stop.is_set():
                try:
                    message = receive_message(self._conn)
                except socket.timeout:
                    continue
                kind = message.get('type')
                if kind == 'reply':
                    with self._pending_lock:
                        target = self._pending.get(message.get('id'))
                    if target is not None:
                        target.put_nowait(message)
                elif kind == 'packet':
                    try:
                        self._packets.put_nowait(message)
                    except queue.Full:
                        self.stats['event_drops'] += 1
                        self.stats['degraded'] = True
                        self._send(dict(op='degrade', id=0))
                elif kind == 'health':
                    self.stats.update(message.get('stats', {}))
                    for key in ('epoch', 'preemptions', 'queue_errors', 'overflows',
                                'degraded', 'worker_pid', 'queue_drops', 'queue_depth'):
                        self.stats[key] = message[key]
                    self.stats['helper_event_drops'] = message['event_drops']
                    if message.get('endpoints'):
                        self._last_endpoints = tuple(tuple(p) for p in message['endpoints'])
                elif kind == 'fatal':
                    raise InjectionError(message['error'])
        except (OSError, EOFError, ValueError, InjectionError) as exc:
            if self._closing.is_set() and isinstance(exc, EOFError):
                return
            self.error = str(exc)
            self._running = False
            self.stats['errors'] += 1
            self.stats['degraded'] = True
            with self._pending_lock:
                for target in self._pending.values():
                    try:
                        target.put_nowait(dict(error=self.error))
                    except queue.Full:
                        pass

    def _dispatch(self):
        while not self._stop.is_set():
            try:
                message = self._packets.get(timeout=.1)
            except queue.Empty:
                continue
            try:
                event = PacketEvent(link_id=message['link_id'], direction=message['direction'],
                                    source=tuple(message['source']), destination=tuple(message['destination']),
                                    received_monotonic=message['received_monotonic'],
                                    raw=base64.b64decode(message['raw'], validate=True),
                                    origin=message['origin'])
                # Return value is observational only. Demo is applied inside helper.
                self.on_packet(event)
            except Exception:
                self.stats['errors'] += 1

    def _heartbeat(self):
        while not self._stop.wait(.1):
            if not self.running or self._closing.is_set():
                return
            try:
                self._send(dict(op='ping'))
            except (OSError, InjectionError):
                return

    def acquire_lease(self, vehicle, action_id):
        return self._rpc('acquire', vehicle=vehicle, action_id=action_id)

    def revoke_lease(self):
        return self._rpc('revoke')

    def send_agent(self, payload, *, epoch=None, action_id=None, expires_at=None):
        # No implicit lease acquisition: a stale scheduler cannot resurrect itself.
        if epoch is None or action_id is None or expires_at is None:
            raise InjectionError('lease_required: acquire_lease后携带epoch/action_id/expires_at')
        return bool(self._rpc('send', payload=base64.b64encode(payload).decode(),
                              epoch=epoch, action_id=action_id, expires_at=expires_at))

    def stop(self):
        error = None
        self._closing.set()
        for thread in self._threads:
            if thread.name == 'qgc-helper-heartbeat':
                thread.join(timeout=.5)
        if self.running:
            try:
                self._rpc('stop')
            except Exception as exc:
                error = exc
        self._running = False
        self._stop.set()
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        if self._process is not None:
            try:
                self._process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                # SIGTERM lets supervisor's finally remove rules before killing worker.
                self._process.terminate()
                try:
                    self._process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    # Do not hide failed cleanup with a false success status.
                    error = NFQueueError('helper 未退出，请使用清理入口检查残留规则')
            if self._process.poll() is not None:
                self._process = None
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(timeout=.5)
        self._threads = []
        if self._directory:
            shutil.rmtree(self._directory, ignore_errors=True)
            self._directory = None
        if error:
            raise error
