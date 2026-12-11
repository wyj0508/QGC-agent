"""Real transparent helper integration; MUST run in an isolated network namespace.

unshare -Urn --map-root-user bash -c 'ip link set lo up; python3 -B tests/ns_e2e.py'
No host network rules are changed. Includes normal CLI lifecycle and fault injection.
"""
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pymavlink.dialects.v20 import common as m
from qgc_agent.config import LinkConfig
from qgc_agent.inject import InjectionError
from qgc_agent.mavlink_codec import decode_message, parse_frames
from qgc_agent.netctl import NetCtl, build_rules
from qgc_agent.nfqueue import NFQueue
from qgc_agent.relay import Relay
from qgc_agent.transport import nfqueue_backend

QGC = ('127.0.0.1', 14550)
PX4 = ('127.0.0.2', 18570)
LINK = LinkConfig(link_id='ns-test', qgc_addresses=[QGC[0]], qgc_port=QGC[1],
                  px4_addresses=[PX4[0]], px4_port=PX4[1])


def build(msg, sysid=255, compid=190, signed=False):
    encoder = m.MAVLink(None, srcSystem=sysid, srcComponent=compid)
    if signed:
        encoder.signing.secret_key = b'x' * 32
        encoder.signing.sign_outgoing = True
    return bytes(msg.pack(encoder))


def command(cmd=22, height=5, agent=False):
    return build(m.MAVLink_command_long_message(1, 1, cmd, 0, 0, 0, 0, 0, 0, 0, height),
                 sysid=LINK.agent_sysid if agent else 255,
                 compid=LINK.agent_compid if agent else 190)


def heartbeat():
    return build(m.MAVLink_heartbeat_message(2, 12, 129, 6 << 16, 4, 3), 1, 1)


def wait_for(condition, message='timeout', timeout=3):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return
        time.sleep(.01)
    raise AssertionError(message)


def recv(sock, expected, endpoint):
    got, source = sock.recvfrom(65535)
    assert got == expected, (got, expected)
    assert source == endpoint, (source, endpoint)


def no_packet(sock):
    sock.settimeout(.1)
    try:
        data = sock.recvfrom(65535)
    except socket.timeout:
        return
    finally:
        sock.settimeout(2)
    raise AssertionError(f'unexpected duplicate/invalid injection: {data}')


def rejects(fn, text=None):
    try:
        fn()
    except (InjectionError, RuntimeError) as exc:
        if text:
            assert text in str(exc), str(exc)
    else:
        raise AssertionError('expected rejection')


def make_relay(**kwargs):
    return Relay(config=LINK, backend='nfqueue', **kwargs)


def main():
    uid_map = Path('/proc/self/uid_map').read_text().split()
    if os.geteuid() != 0 or uid_map == ['0', '0', '4294967295']:
        raise RuntimeError('Run only with unshare -Urn, not host root')
    net = NetCtl(LINK)
    qgc, px4, unrelated = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(3)]
    qgc.bind(QGC)
    px4.bind(PX4)
    unrelated.bind(('127.0.0.1', 19999))
    for sock in (qgc, px4, unrelated):
        sock.settimeout(2)
    relay = None
    try:
        # Existing conntrack in both initiating directions, never flush it.
        for first in ('px4', 'qgc'):
            if first == 'px4':
                px4.sendto(heartbeat(), QGC)
                recv(qgc, heartbeat(), PX4)
            qgc.sendto(command(), PX4)
            recv(px4, command(), QGC)
            if first == 'qgc':
                px4.sendto(heartbeat(), QGC)
                recv(qgc, heartbeat(), PX4)
            relay = make_relay()
            relay.start()  # owns queue+rules; no manual netctl.apply
            assert net.installed()[0], 'normal Relay.start did not install rules'
            qgc.sendto(command(), PX4)
            recv(px4, command(), QGC)
            px4.sendto(heartbeat(), QGC)
            recv(qgc, heartbeat(), PX4)
            wait_for(lambda: relay.stats['qgc_to_px4'] == 1 and relay.stats['px4_to_qgc'] == 1)
            no_packet(qgc)
            no_packet(px4)
            assert relay.telemetry.list_vehicles()
            relay.stop()
            relay = None
            assert not net.installed()[0]
        print('PASS original endpoints/ports, PX4-first and QGC-first established flows, telemetry discovery, one copy')

        relay = make_relay()
        relay.start()
        # Unrelated source port to the SAME PX4 destination must remain unaffected.
        count = relay.stats['packets']
        unrelated.sendto(b'unrelated-same-destination', PX4)
        recv(px4, b'unrelated-same-destination', unrelated.getsockname())
        px4.sendto(b'unrelated-same-source', unrelated.getsockname())
        recv(unrelated, b'unrelated-same-source', PX4)
        time.sleep(.1)
        assert relay.stats['packets'] == count
        # Existing foreign tables survive our lifecycle.
        subprocess.run(['nft', 'add', 'table', 'ip', 'unrelated'], check=True)
        qgc.sendto(command(), PX4)
        recv(px4, command(), QGC)
        px4.sendto(heartbeat(), QGC)
        recv(qgc, heartbeat(), PX4)
        wait_for(lambda: relay.telemetry.list_vehicles())
        vehicle = dict(link_id=LINK.link_id, sysid=1, compid=1)
        rejects(lambda: relay.send_agent(command(21, agent=True)), 'lease_required')
        lease = relay.acquire_lease(vehicle, 'network-test')
        envelope = dict(epoch=lease['epoch'], action_id=lease['action_id'],
                        expires_at=time.monotonic()+.4)
        rejects(lambda: relay.send_agent(command(999, agent=True), **envelope), 'unsupported_command')
        rejects(lambda: relay.send_agent(command(21), **envelope), 'invalid_agent_identity')
        no_packet(px4)
        envelope['expires_at'] = time.monotonic()+.4
        before = relay.stats['qgc_to_px4']
        raw = command(21, agent=True)
        relay.send_agent(raw, **envelope)
        recv(px4, raw, QGC)
        ack = build(m.MAVLink_command_ack_message(21, 0), 1, 1)
        # Reply to exactly the peer PX4 sees, as a real autopilot would.
        px4.sendto(ack, QGC)
        recv(qgc, ack, PX4)
        time.sleep(.05)
        assert relay.stats['qgc_to_px4'] == before, 'raw injection re-entered queue'
        no_packet(px4)
        no_packet(qgc)
        print('PASS restricted independent-identity raw injection, no recursion/duplicates, ACK to QGC, unrelated traffic')

        time.sleep(.55)
        envelope['expires_at'] = time.monotonic()+.4
        rejects(lambda: relay.send_agent(raw, **envelope), 'lease_expired')
        no_packet(px4)
        lease = relay.acquire_lease(vehicle, 'fresh-network-test')
        envelope = dict(epoch=lease['epoch'], action_id=lease['action_id'],
                        expires_at=time.monotonic()+.4)

        # User observer deliberately blocks: kernel verdict/fence must stay independent.
        release = threading.Event()
        land = command(21)
        relay.observe(lambda event: release.wait(2) if event.raw == land else None)
        qgc.sendto(land, PX4)
        recv(px4, land, QGC)
        envelope['expires_at'] = time.monotonic()+.4
        rejects(lambda: relay.send_agent(raw, **envelope), 'lease_revoked')
        release.set()
        no_packet(px4)
        print('PASS QGC LAND fences stale Agent injection before ACCEPT even with blocked user observer')

        # Actual signed frame, bad CRC, unknown data and trailing bytes, both directions.
        signed = build(m.MAVLink_heartbeat_message(6, 8, 0, 0, 4, 3), signed=True)
        bad = bytearray(command())
        bad[-1] ^= 0xff
        for data in (b'unknown\x00\xff', bytes(bad), signed, command()+b'trailing'):
            qgc.sendto(data, PX4)
            recv(px4, data, QGC)
            px4.sendto(data, QGC)
            recv(qgc, data, PX4)
        no_packet(px4)
        no_packet(qgc)
        rejects(lambda: relay.acquire_lease(vehicle, 'signed-link'), 'capability_missing')
        relay.stop()
        relay = None
        assert not net.installed()[0]
        subprocess.run(['nft', 'list', 'table', 'ip', 'unrelated'], check=True, stdout=subprocess.DEVNULL)
        print('PASS signed/unknown/bad-CRC/mixed datagrams unchanged, signed injection disabled, foreign table preserved')

        # Demonstration is opt-in; checksum and original endpoint remain correct.
        relay = make_relay(modify=True, offset=3)
        relay.start()
        qgc.sendto(command(), PX4)
        changed, endpoint = px4.recvfrom(65535)
        assert endpoint == QGC
        frames, _ = parse_frames(changed)
        assert decode_message(frames[0]).param7 == 8
        relay.stop()
        relay = None
        print('PASS opt-in demo rewrite and valid kernel UDP/IP + MAVLink checksums')

        # A wrong configured PX4 address must not match/steal the original tuple.
        wrong_link = LinkConfig(link_id='ns-wrong-address',
                                qgc_addresses=[QGC[0]], qgc_port=QGC[1],
                                px4_addresses=['127.0.0.3'], px4_port=PX4[1])
        wrong = Relay(config=wrong_link, backend='nfqueue')
        wrong.start()
        qgc.sendto(command(), PX4)
        recv(px4, command(), QGC)
        px4.sendto(heartbeat(), QGC)
        recv(qgc, heartbeat(), PX4)
        assert wrong.stats['qgc_to_px4'] == wrong.stats['px4_to_qgc'] == 0
        wrong.stop()
        assert not net.installed()[0]
        print('PASS wrong configured address leaves the original bidirectional tuple direct')

        # A queue owned by another process is not unbound or damaged on failed start.
        occupied = NFQueue(LINK.queue_num, lambda raw, hook: None)
        occupied.start()
        try:
            candidate = make_relay()
            rejects(candidate.start)
            candidate.stop()
            assert occupied.running and not net.installed()[0]
            qgc.sendto(command(), PX4)
            recv(px4, command(), QGC)
            px4.sendto(heartbeat(), QGC)
            recv(qgc, heartbeat(), PX4)
            assert occupied.running and not net.installed()[0]
        finally:
            occupied.stop()

        # Force the unprivileged helper path and emulate a closed polkit prompt.
        # This remains deterministic inside the namespace regardless of host pkexec.
        class DeniedProcess:
            def poll(self): return 126
            def wait(self, timeout=None): return 126
        denied = Relay(config=LINK, backend='nfqueue')
        with mock.patch.object(nfqueue_backend.os, 'geteuid', return_value=1000), \
             mock.patch.object(nfqueue_backend.shutil, 'which',
                               side_effect=lambda name: '/usr/bin/fake' if name in ('pkexec', 'env') else None), \
             mock.patch.object(nfqueue_backend.subprocess, 'Popen',
                               return_value=DeniedProcess()):
            rejects(denied.start, '授权被拒绝')
        assert not net.installed()[0]
        qgc.sendto(command(), PX4)
        recv(px4, command(), QGC)
        px4.sendto(heartbeat(), QGC)
        recv(qgc, heartbeat(), PX4)
        print('PASS simulated authorization denial leaves original bidirectional traffic direct')

        class Broken(NetCtl):
            def rules_text(self):
                return build_rules(self.link) + '\ninvalid-nft-syntax\n'
        assert not Broken(LINK).apply()[0]
        assert not net.installed()[0]
        qgc.sendto(command(), PX4)
        recv(px4, command(), QGC)
        print('PASS occupied queue and invalid nft batch fail without residual rules or broken direct link')

        # A second instance must never remove the first instance's table/queue.
        relay = make_relay()
        relay.start()
        other = make_relay()
        rejects(other.start, 'link_busy')
        assert not net.cleanup()[0], 'cleanup deleted a live instance'
        assert net.installed()[0] and relay.running
        qgc.sendto(command(), PX4)
        recv(px4, command(), QGC)
        # Freeze the whole queue worker: supervisor is independent of that process.
        worker_pid = relay.transport_stats['worker_pid']
        os.kill(worker_pid, signal.SIGSTOP)
        wait_for(lambda: not net.installed()[0], 'watchdog did not remove rules')
        qgc.sendto(command(), PX4)
        recv(px4, command(), QGC)
        wait_for(lambda: not relay.running)
        relay.stop()
        relay = None
        print('PASS duplicate-instance protection and independent hung-worker watchdog restores direct traffic')

        # Abrupt supervisor death closes worker queues via parent-death signal.
        relay = make_relay()
        relay.start()
        os.kill(relay.transport_stats['supervisor_pid'], signal.SIGKILL)
        wait_for(lambda: not relay.running)
        time.sleep(.1)
        qgc.sendto(command(), PX4)
        recv(px4, command(), QGC)
        assert net.installed()[0], 'test must exercise residual bypass rules'
        relay.stop()
        relay = None
        ok, detail = net.cleanup()
        assert ok, detail
        assert not net.installed()[0]
        print('PASS supervisor SIGKILL: worker closes, residual queue bypass works, fixed cleanup removes rules')

        # Exercise normal CLI startup, not just low-level Relay.
        with tempfile.TemporaryDirectory() as tmp:
            argv = [sys.executable, '-B', '-m', 'qgc_agent', '--headless', '--config', tmp+'/config.json',
                    '--px4-ip', PX4[0], '--px4-port', str(PX4[1]), '--qgc-port', str(QGC[1])]
            with open(tmp+'/cli.log', 'w+') as log:
                process = subprocess.Popen(argv, stdout=log, stderr=log,
                                           start_new_session=True,
                                           env=dict(os.environ, XDG_RUNTIME_DIR=tmp, XDG_CACHE_HOME=tmp+'/cache'))
                try:
                    wait_for(lambda: net.installed()[0] or process.poll() is not None, timeout=6)
                    assert process.poll() is None, 'CLI failed before ready'
                    qgc.sendto(command(), PX4)
                    recv(px4, command(), QGC)
                    px4.sendto(heartbeat(), QGC)
                    recv(qgc, heartbeat(), PX4)
                    status_file = Path(tmp) / 'cache/qgc-agent/status.json'
                    wait_for(status_file.exists, 'CLI status missing')
                    helper_pid = json.loads(status_file.read_text())['link']['transport_stats']['supervisor_pid']
                    # Ctrl+C on a foreground command signals its process group.
                    assert os.getpgid(helper_pid) != process.pid
                    os.killpg(process.pid, signal.SIGINT)
                    assert process.wait(timeout=5) == 0
                    assert not net.installed()[0]
                    assert (Path(tmp)/'cache/qgc-agent/qgc-agent.log').exists()
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait()
                    log.seek(0)
                    print(log.read())
        print('PASS CLI full lifecycle installs rules, moves real traffic and cleans on group SIGINT')
        print('All transparent helper namespace checks passed')
    finally:
        if relay:
            relay.stop()
        net.cleanup()
        for sock in (qgc, px4, unrelated):
            sock.close()


if __name__ == '__main__':
    main()
