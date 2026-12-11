"""Fixed privileged link helper. No GUI, model or Skill code runs here.

A supervisor owns nft rules and a namespace lock. A separate worker owns NFQUEUE
and raw sockets. If its queue threads stop making progress, the supervisor removes
rules before terminating it. User IPC never accepts nft text or arbitrary commands.
"""
import argparse
import base64
import fcntl
import json
import multiprocessing
import os
import select
import signal
import socket
import struct
import time

from qgc_agent.config import LinkConfig
from qgc_agent.platform_link.link_policy import LinkPolicy
from qgc_agent.platform_link.netctl import NetCtl

MAX_IPC = 200000


def helper_pythonpath():
    """Root helper 需要用户环境里的 pymavlink 与项目包路径。

    pkexec 会清空 PYTHONPATH，因此父进程显式传入；只包含当前解释器已加载的
    真实目录，避免相对路径注入。
    """
    import pathlib
    import sys
    paths = [p for p in sys.path if p and os.path.isdir(p)]
    package_parent = str(pathlib.Path(__file__).resolve().parents[2])
    if package_parent not in paths:
        paths.insert(0, package_parent)
    return os.pathsep.join(dict.fromkeys(paths))


def queue_counters(queue_ids):
    drops, depth = 0, 0
    try:
        with open('/proc/net/netfilter/nfnetlink_queue') as stream:
            for row in stream:
                fields = row.split()
                if len(fields) >= 8 and int(fields[0]) in queue_ids:
                    depth += int(fields[2])
                    drops += int(fields[5]) + int(fields[6])
    except OSError:
        return None, None
    return drops, depth


def send_message(sock, message):
    data = json.dumps(message, allow_nan=False, separators=(',', ':')).encode()
    if len(data) > MAX_IPC:
        raise ValueError('ipc_message_too_large')
    try:
        return sock.send(data) == len(data)
    except BlockingIOError:
        return False


def receive_message(sock):
    data, _anc, flags, _addr = sock.recvmsg(MAX_IPC)
    if not data:
        raise EOFError('peer_disconnected')
    if flags & socket.MSG_TRUNC:
        raise ValueError('ipc_message_too_large')
    obj = json.loads(data)
    if not isinstance(obj, dict):
        raise ValueError('invalid_ipc_object')
    return obj


def owner_lock():
    inode = os.stat('/proc/self/ns/net').st_ino
    path = f'/tmp/qgc-agent-net-{inode}.lock'
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        if os.fstat(fd).st_uid != os.getuid():
            raise ValueError('invalid_lock_owner')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        os.close(fd)
        raise RuntimeError('link_busy: namespace 已有链路实例或锁不可用')
    return fd


def _worker(sock, outside_fd, internal_fd, lock_fd, parent_pid, link_dict, demo):
    # fork happens before any threads. Do not retain supervisor's ownership FDs.
    os.close(outside_fd)
    os.close(internal_fd)
    os.close(lock_fd)
    # If supervisor is SIGKILLed, close queue FDs so nft bypass can work.
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0 or os.getppid() != parent_pid:
        os._exit(1)
    from qgc_agent.transport.local_nfqueue import LocalNFQueueTransport
    link = LinkConfig.from_dict(link_dict)
    policy = LinkPolicy(link, **demo)
    sock.setblocking(False)
    import threading
    send_lock = threading.Lock()
    drops = 0

    def emit(message):
        with send_lock:
            return send_message(sock, message)

    def on_packet(event):
        nonlocal drops
        replacement = policy.observe(event)
        message = dict(type='packet', link_id=event.link_id, direction=event.direction,
                       source=event.source, destination=event.destination,
                       received_monotonic=event.received_monotonic,
                       raw=base64.b64encode(event.raw).decode(), origin=event.origin)
        if not emit(message):
            drops += 1
            policy.degraded = True
            policy.revoke()
        return replacement

    transport = LocalNFQueueTransport(link, on_packet)
    try:
        transport.start()
        emit(dict(type='worker_ready'))
        while True:
            readable, _, _ = select.select([sock], [], [], .05)
            if readable:
                request = receive_message(sock)
                op = request.get('op')
                try:
                    if op == 'stop':
                        break
                    if op == 'revoke':
                        policy.revoke()
                        result = True
                    elif op == 'degrade':
                        policy.degraded = True
                        policy.revoke()
                        result = True
                    elif op == 'acquire':
                        result = policy.acquire(request['vehicle'], request['action_id'])
                    elif op == 'send':
                        raw = base64.b64decode(request['payload'], validate=True)
                        with policy.lock:
                            policy.validate_send(raw, request)
                            # Only policy-approved learned endpoints; never use caller IPs.
                            qgc, px4 = policy.peer
                            result = transport._injector.send(raw, qgc, px4)
                            transport.stats['injected'] += 1
                    else:
                        raise ValueError('unsupported_helper_operation')
                    if not emit(dict(type='reply', id=request.get('id'), result=result)):
                        raise RuntimeError('ipc_reply_backpressure')
                except (ValueError, KeyError, TypeError, OSError) as exc:
                    if not emit(dict(type='reply', id=request.get('id'), error=str(exc))):
                        raise RuntimeError('ipc_reply_backpressure')
            now = time.monotonic()
            queues = [transport._down, transport._up]
            kernel_drops, queue_depth = queue_counters({link.queue_num, link.input_queue_num})
            health = dict(type='health', running=transport.running,
                          queue_ages=[now-q.last_progress for q in queues],
                          queue_errors=sum(q.stats['errors'] for q in queues),
                          overflows=sum(q.stats['overflows'] for q in queues),
                          queue_drops=kernel_drops, queue_depth=queue_depth,
                          event_drops=drops, epoch=policy.epoch,
                          preemptions=policy.preemptions, stats=dict(transport.stats),
                          endpoints=policy.peer, worker_pid=os.getpid(),
                          degraded=policy.degraded)
            if health['queue_errors'] or health['overflows'] or health['queue_drops']:
                policy.degraded = True
                policy.revoke()
            if not emit(health):
                policy.degraded = True
                policy.revoke()
    except BaseException as exc:
        try:
            emit(dict(type='worker_error', error=str(exc)))
        except Exception:
            pass
    finally:
        transport.stop()
        sock.close()


def cleanup(net):
    current = net._list_table()
    # Unknown table contents are not ours to delete.
    if current.returncode == 0:
        text = current.stdout
        if 'chain output' not in text or ('queue' not in text and 'redirect' not in text):
            raise RuntimeError('表内容无法识别，拒绝删除非本程序规则')
        if 'type nat' in text:
            import shutil, subprocess
            binary = shutil.which('conntrack')
            if not binary:
                raise RuntimeError('legacy NAT: 请安装 conntrack 后用原配置清理旧链路')
            # Only the configured endpoints, both possible original directions.
            for qgc in net.link.qgc_addresses:
                for px4 in net.link.px4_addresses:
                    for src, sport, dst, dport in [(qgc, net.link.qgc_port, px4, net.link.px4_port),
                                                  (px4, net.link.px4_port, qgc, net.link.qgc_port)]:
                        subprocess.run([binary, '-D', '-p', 'udp', '-s', src, '-d', dst,
                                        '--sport', str(sport), '--dport', str(dport)],
                                       capture_output=True, timeout=3)
    elif 'No such file' not in current.stderr and 'does not exist' not in current.stderr:
        raise RuntimeError(current.stderr.strip())
    ok, detail = net.remove()
    if not ok:
        raise RuntimeError(detail)


def serve(address, uid):
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    conn.settimeout(5)
    conn.connect(address)
    _pid, peer_uid, _gid = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if peer_uid != uid:
        raise RuntimeError('invalid_runtime_peer')
    boot = receive_message(conn)
    link = LinkConfig.from_dict(boot['link'])
    if set(boot) != {'link', 'demo'}:
        raise ValueError('invalid_boot_fields')
    demo = boot['demo']
    if set(demo) != {'demo', 'offset'} or not isinstance(demo['demo'], bool):
        raise ValueError('invalid_demo_config')
    LinkPolicy(link, **demo)  # validate before any resources are changed
    lock_fd = None
    net = NetCtl(link)
    worker = None
    internal = None
    error = None
    stop_id = None
    ready_sent = False
    try:
        lock_fd = owner_lock()
        # Never overwrite an existing table on startup; cleanup is an explicit action.
        if net.installed()[0]:
            raise RuntimeError('已有残留规则；请先使用清理入口（旧NAT使用原端口配置）')
        internal, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        worker = multiprocessing.get_context('fork').Process(
            target=_worker, args=(child, conn.fileno(), internal.fileno(), lock_fd,
                                  os.getpid(), link.to_dict(), demo))
        worker.start()
        child.close()
        internal.setblocking(False)
        conn.setblocking(False)
        started = last_health = last_parent = time.monotonic()
        while True:
            readable, _, _ = select.select([conn, internal], [], [], .05)
            for source in readable:
                message = receive_message(source)
                if source is conn:
                    last_parent = time.monotonic()
                    if message.get('op') == 'ping':
                        continue
                    if message.get('op') == 'stop':
                        stop_id = message.get('id')
                        break
                    if not ready_sent:
                        raise RuntimeError('helper_not_ready')
                    if not send_message(internal, message):
                        raise RuntimeError('worker_backpressure')
                elif message.get('type') == 'worker_ready':
                    ok, detail = net.apply()
                    if not ok:
                        raise RuntimeError(detail)
                    send_message(conn, dict(type='ready', worker_pid=worker.pid,
                                            supervisor_pid=os.getpid()))
                    ready_sent = True
                    last_health = time.monotonic()
                elif message.get('type') == 'worker_error':
                    raise RuntimeError(message.get('error', 'worker_error'))
                else:
                    if message.get('type') == 'health':
                        last_health = time.monotonic()
                        if not message['running'] or max(message['queue_ages']) > .5:
                            raise RuntimeError('queue_watchdog: NFQUEUE线程停止推进')
                    if not send_message(conn, message):
                        if message.get('type') == 'reply':
                            raise RuntimeError('runtime_reply_backpressure')
                        if not send_message(internal, dict(op='degrade', id=0)):
                            raise RuntimeError('observation_backpressure')
            if stop_id is not None:
                break
            now = time.monotonic()
            if not worker.is_alive():
                raise RuntimeError('queue_worker_exited')
            if not ready_sent and now - started > 5:
                raise RuntimeError('queue_start_timeout')
            if ready_sent and now - last_health > .5:
                raise RuntimeError('worker_watchdog: worker停止推进')
            if ready_sent and now - last_parent > 1:
                raise RuntimeError('runtime_watchdog: Runtime失联')
    except BaseException as exc:
        error = str(exc)
    finally:
        # Remove interception BEFORE terminating a hung worker/closing its queues.
        if net._owned:
            ok, detail = net.remove()
            if not ok:
                error = '规则撤销失败：' + detail
        if worker is not None:
            try:
                if internal is not None:
                    try:
                        send_message(internal, dict(op='stop'))
                    except OSError:
                        pass
                worker.join(timeout=1)
                if worker.is_alive():
                    worker.kill()
                    worker.join(timeout=1)
            finally:
                if internal is not None:
                    internal.close()
        if lock_fd is not None:
            os.close(lock_fd)
        try:
            conn.setblocking(True)
            conn.settimeout(.5)
            if error:
                send_message(conn, dict(type='fatal', error=error))
            elif stop_id is not None:
                send_message(conn, dict(type='reply', id=stop_id, result=True))
        except OSError:
            pass
        conn.close()
    return 1 if error else 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--socket')
    parser.add_argument('--uid', type=int)
    parser.add_argument('--cleanup', action='store_true')
    parser.add_argument('--link-json', default=None)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error('helper requires CAP_NET_ADMIN/CAP_NET_RAW via pkexec/root')
    if args.cleanup:
        fd = owner_lock()
        try:
            link = LinkConfig.from_dict(json.loads(args.link_json)) if args.link_json else LinkConfig()
            cleanup(NetCtl(link))
        finally:
            os.close(fd)
        return 0
    if not args.socket or args.uid is None:
        parser.error('--socket and --uid required')
    # Leave the CLI's foreground process group after authorization. Ctrl+C
    # should reach Runtime first so it can request and confirm helper cleanup.
    if os.getpgrp() != os.getpid():
        os.setpgrp()
    # Normal termination follows the same cleanup path as IPC disconnect.
    def terminate(_sig, _frame):
        raise SystemExit('helper_terminated')
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    return serve(args.socket, args.uid)


if __name__ == '__main__':
    raise SystemExit(main())
