"""Fast helper-side endpoint learning, injection validation and QGC priority fence.

This module imports no runtime, Skill or model code. Packet observers in the user
process are asynchronous; this fence runs before the original QGC packet verdict.
"""
import math
import threading
import time

from qgc_agent.protocol.mavlink_codec import decode_message, encode_message, parse_frames
from qgc_agent.protocol.rules import apply_altitude_offset

READ_ONLY_COMMANDS = {511, 512, 520, 519}
CONTROL_TYPES = {'SET_MODE', 'MANUAL_CONTROL', 'RC_CHANNELS_OVERRIDE',
                 'SET_POSITION_TARGET_LOCAL_NED', 'SET_POSITION_TARGET_GLOBAL_INT',
                 'SET_ATTITUDE_TARGET', 'MISSION_SET_CURRENT', 'MISSION_CLEAR_ALL'}


class LinkPolicy:
    def __init__(self, link, demo=False, offset=0.0):
        self.link = link
        self.demo, self.offset = bool(demo), float(offset)
        if not math.isfinite(self.offset) or abs(self.offset) > 500:
            raise ValueError('invalid_demo_offset')
        self.lock = threading.RLock()
        self.epoch = 0
        self.lease = None
        self.peer = None
        self.vehicles = {}
        self.signed = False
        self.conflict = False
        self.degraded = False
        self.preemptions = 0

    def revoke(self):
        with self.lock:
            self.epoch += 1
            self.lease = None

    def observe(self, event):
        frames, trailing = parse_frames(event.raw)
        with self.lock:
            out = bytearray()
            changed = False
            for frame in frames:
                if frame.signed:
                    self.signed = True
                    self.revoke()
                try:
                    msg = decode_message(frame)
                except Exception:
                    out += frame.raw
                    continue
                identity = (frame.sysid, frame.compid)
                if identity == (self.link.agent_sysid, self.link.agent_compid):
                    self.conflict = True
                    self.revoke()
                if event.from_qgc:
                    peer = (event.source, event.destination)
                    if self.peer is not None and peer != self.peer:
                        self.conflict = True
                        self.revoke()
                    self.peer = peer
                    command = getattr(msg, 'command', None)
                    is_control = msg.get_type() in CONTROL_TYPES or (
                        msg.get_type() in {'COMMAND_LONG', 'COMMAND_INT'} and
                        command not in READ_ONLY_COMMANDS)
                    target = getattr(msg, 'target_system', 0)
                    if is_control and (self.lease is None or target in (0, self.lease['sysid'])):
                        self.preemptions += 1
                        self.revoke()
                elif msg.get_type() == 'HEARTBEAT' and msg.autopilot != 8:
                    endpoint = (event.destination, event.source)
                    previous = self.vehicles.get(identity)
                    if previous and previous[1] != endpoint:
                        self.conflict = True
                        self.revoke()
                    self.vehicles[identity] = (time.monotonic(), endpoint)
                if self.demo and event.from_qgc and not frame.signed:
                    changes = apply_altitude_offset(msg, self.offset)
                    if changes:
                        out += encode_message(msg, frame)
                        changed = True
                        continue
                out += frame.raw
            return bytes(out) + trailing if changed else None

    def acquire(self, vehicle, action_id):
        with self.lock:
            if self.demo or self.signed or self.conflict or self.degraded:
                raise ValueError('capability_missing: demo/signed/conflicting/degraded link')
            if vehicle.get('link_id') != self.link.link_id:
                raise ValueError('target_not_found')
            sysid, compid = vehicle.get('sysid'), vehicle.get('compid')
            observed = self.vehicles.get((sysid, compid))
            if self.peer is None or observed is None or observed[1] != self.peer:
                raise ValueError('peer_unresolved')
            if time.monotonic() - observed[0] > 3:
                raise ValueError('stale_telemetry')
            now = time.monotonic()
            if self.lease and self.lease['expires_at'] > now:
                raise ValueError('control_busy')
            if not isinstance(action_id, str) or not 1 <= len(action_id) <= 64:
                raise ValueError('invalid_action_id')
            self.epoch += 1
            self.lease = dict(epoch=self.epoch, action_id=action_id, sysid=sysid,
                              compid=compid, expires_at=now + .5)
            return dict(self.lease)

    def validate_send(self, payload, envelope):
        """Called with lock held through the actual raw send syscall."""
        now = time.monotonic()
        lease = self.lease
        if not lease or any(envelope.get(k) != lease[k] for k in ('epoch', 'action_id')):
            raise ValueError('lease_revoked')
        expiry = envelope.get('expires_at')
        if not isinstance(expiry, (float, int)) or not math.isfinite(expiry) or not now < expiry <= now + .5:
            raise ValueError('expired_envelope')
        if now > lease['expires_at']:
            self.revoke()
            raise ValueError('lease_expired')
        if self.signed or self.conflict or self.degraded:
            raise ValueError('capability_missing')
        observed = self.vehicles.get((lease['sysid'], lease['compid']))
        if not observed or now - observed[0] > 3:
            raise ValueError('stale_telemetry')
        frames, trailing = parse_frames(payload)
        if len(frames) != 1 or trailing or frames[0].signed:
            raise ValueError('invalid_injection_frame')
        frame = frames[0]
        if (frame.sysid, frame.compid) != (self.link.agent_sysid, self.link.agent_compid):
            raise ValueError('invalid_agent_identity')
        msg = decode_message(frame)
        if (getattr(msg, 'target_system', None), getattr(msg, 'target_component', None)) != (lease['sysid'], lease['compid']):
            raise ValueError('invalid_target')
        kind = msg.get_type()
        if kind == 'COMMAND_LONG':
            params = [getattr(msg, f'param{i}') for i in range(1, 8)]
            # 未使用字段允许 NaN（与 QGC 一致）；具体命令只校验实际使用的字段。
            if msg.command == 176:
                if params[0] != 1 or params[1:3] not in ([6, 0], [4, 3]) or any(params[3:]):
                    raise ValueError('unsupported_mode')
            elif msg.command == 21:
                pass
            elif msg.command == 400:
                if params[0] not in (0.0, 1.0):
                    raise ValueError('unsupported_arm')
            elif msg.command == 22:
                if not math.isfinite(params[6]) or not 1.0 <= params[6]:
                    raise ValueError('unsupported_takeoff')
                if params[2] not in (0.0,):  # param3 保留为 0
                    raise ValueError('unsupported_takeoff')
            elif msg.command == 20:
                pass
            elif msg.command == 192:
                if (not math.isfinite(params[4]) or not math.isfinite(params[5])
                        or not math.isfinite(params[6])):
                    raise ValueError('unsupported_goto')
                if not (-90.0 <= params[4] <= 90.0 and -180.0 <= params[5] <= 180.0
                        and 0.0 <= params[6] <= 100.0):
                    raise ValueError('unsupported_goto')
            else:
                raise ValueError('unsupported_command')
        elif kind == 'SET_POSITION_TARGET_LOCAL_NED':
            if msg.coordinate_frame not in (1, 8):
                raise ValueError('unsupported_frame')
            if msg.type_mask == 0xDC7:
                values, limit = [msg.vx, msg.vy, msg.vz], 3.0
            elif msg.type_mask == 0x9C7 and msg.coordinate_frame == 1:
                if not math.isfinite(msg.yaw) or abs(msg.yaw) > math.pi + 1e-6:
                    raise ValueError('unsupported_yaw')
                values, limit = [msg.vx, msg.vy, msg.vz], 3.0
            elif msg.type_mask == 0xC3F:
                values, limit = [msg.afx, msg.afy, msg.afz], 2.0
            else:
                raise ValueError('unsupported_mask')
            if not all(math.isfinite(v) for v in values) or sum(v*v for v in values) > limit*limit + 1e-6:
                raise ValueError('motion_limit_exceeded')
        else:
            raise ValueError('unsupported_message')
        lease['expires_at'] = expiry
