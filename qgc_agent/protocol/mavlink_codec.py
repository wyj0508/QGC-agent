"""MAVLink v1/v2 帧级解析与重打包。

设计目标：只做“最小侵入”的帧处理。
- 解析出一个 UDP 数据报里所有完整的 MAVLink 帧；
- 已识别的消息可以解码成 pymavlink 消息对象、改字段、再按**原始 header**
  （seq / sysid / compid / flags）重新打包，并重算 CRC；
- 未识别/带签名/解析失败的帧一律原样透传。

注意：带 MAVLink2 签名的帧无法在不持有密钥的情况下改写，因此直接透传，
由上层记录告警。
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import List, Tuple

from pymavlink.dialects.v20 import common as _m2
from pymavlink.dialects.v10 import common as _m1

STX_V1 = 0xFE
STX_V2 = 0xFD

# msgid -> crc_extra，用于重算校验和
CRC_EXTRA = {mid: cls.crc_extra for mid, cls in _m2.mavlink_map.items()}


def x25_crc(data: bytes, crc: int = 0xFFFF) -> int:
    """MAVLink 使用的 X.25 / CRC-16-CCITT 变种。"""
    for b in data:
        tmp = (b ^ (crc & 0xFF)) & 0xFF
        tmp = (tmp ^ (tmp << 4)) & 0xFF
        crc = ((crc >> 8) ^ (tmp << 8) ^ (tmp << 3) ^ (tmp >> 4)) & 0xFFFF
    return crc


@dataclass
class Frame:
    raw: bytes
    version: int          # 1 或 2
    seq: int
    sysid: int
    compid: int
    msgid: int
    payload: bytes
    incompat_flags: int = 0
    compat_flags: int = 0
    signed: bool = False


def parse_frames(data: bytes) -> Tuple[List[Frame], bytes]:
    """把数据报拆成完整帧列表。

    返回 (frames, trailing)。trailing 是尾部不完整的字节或非 MAVLink 数据，
    调用方应原样转发。
    """
    frames: List[Frame] = []
    i = 0
    n = len(data)

    while i < n:
        stx = data[i]

        if stx == STX_V2:
            if i + 10 > n:
                break
            plen = data[i + 1]
            incompat = data[i + 2]
            compat = data[i + 3]
            seq = data[i + 4]
            sysid = data[i + 5]
            compid = data[i + 6]
            msgid = data[i + 7] | (data[i + 8] << 8) | (data[i + 9] << 16)
            signed = bool(incompat & 0x01)
            total = 10 + plen + 2 + (13 if signed else 0)
            if i + total > n:
                break
            frames.append(
                Frame(
                    raw=data[i : i + total],
                    version=2,
                    seq=seq,
                    sysid=sysid,
                    compid=compid,
                    msgid=msgid,
                    payload=data[i + 10 : i + 10 + plen],
                    incompat_flags=incompat,
                    compat_flags=compat,
                    signed=signed,
                )
            )
            i += total

        elif stx == STX_V1:
            if i + 6 > n:
                break
            plen = data[i + 1]
            seq = data[i + 2]
            sysid = data[i + 3]
            compid = data[i + 4]
            msgid = data[i + 5]
            total = 8 + plen
            if i + total > n:
                break
            frames.append(
                Frame(
                    raw=data[i : i + total],
                    version=1,
                    seq=seq,
                    sysid=sysid,
                    compid=compid,
                    msgid=msgid,
                    payload=data[i + 6 : i + 6 + plen],
                )
            )
            i += total

        else:
            # 不是帧起始：整段当作未知数据透传
            break

    return frames, data[i:]


def _payload_from_packed(packed: bytes, version: int) -> bytes:
    plen = packed[1]
    if version == 2:
        return packed[10 : 10 + plen]
    return packed[6 : 6 + plen]


def decode_message(frame: Frame):
    """解码为 pymavlink 消息对象；失败会抛异常。"""
    parser = _m1.MAVLink(None) if frame.version == 1 else _m2.MAVLink(None)
    return parser.decode(bytearray(frame.raw))


def rebuild_frame(frame: Frame, payload: bytes) -> bytes:
    """用新的 payload 重建帧，保留原始 seq/sysid/compid/flags 并重算 CRC。"""
    if frame.signed:
        raise ValueError("带签名的帧无法改写")
    if len(payload) != len(frame.payload):
        raise ValueError("payload 长度与消息定义不符")
    crc_extra = CRC_EXTRA.get(frame.msgid)
    if crc_extra is None:
        raise ValueError(f"未知 msgid {frame.msgid}，无 crc_extra")

    if frame.version == 2:
        header = (
            bytes([len(payload), frame.incompat_flags, frame.compat_flags,
                   frame.seq, frame.sysid, frame.compid])
            + frame.msgid.to_bytes(3, "little")
        )
        crc = x25_crc(header + payload + bytes([crc_extra]))
        return b"\xfd" + header + payload + struct.pack("<H", crc)

    header = bytes([len(payload), frame.seq, frame.sysid, frame.compid, frame.msgid & 0xFF])
    crc = x25_crc(header + payload + bytes([crc_extra]))
    return b"\xfe" + header + payload + struct.pack("<H", crc)


def encode_message(msg, frame: Frame) -> bytes:
    """把改过字段的消息对象重新编码成帧，header 沿用原始帧。"""
    parser = _m1.MAVLink(None) if frame.version == 1 else _m2.MAVLink(None)
    parser.seq = frame.seq
    parser.srcSystem = frame.sysid
    parser.srcComponent = frame.compid
    packed = bytes(msg.pack(parser, force_mavlink1=(frame.version == 1)))
    payload = _payload_from_packed(packed, frame.version)
    return rebuild_frame(frame, payload)


# --------------------------------------------------------------------------- Agent 身份编码
class AgentEncoder:
    """使用独立 MAVLink 身份编码 Agent 消息。

    - 序号独立递增，不与 QGC 复用；
    - 不修改任何被转发的帧；
    - 默认 MAVLink2。
    """

    def __init__(self, sysid: int = 254, compid: int = 191) -> None:
        self.sysid = int(sysid) & 0xFF
        self.compid = int(compid) & 0xFF
        self.seq = 0

    def encode(self, msg, force_mavlink1: bool = False) -> bytes:
        parser = _m2.MAVLink(None)
        parser.seq = self.seq
        parser.srcSystem = self.sysid
        parser.srcComponent = self.compid
        self.seq = (self.seq + 1) & 0xFF
        return bytes(msg.pack(parser, force_mavlink1=force_mavlink1))


def decode_frames_safe(data: bytes):
    """拆帧并逐帧解码；坏 CRC/未知消息不会抛到调用方。

    返回 [(frame, message_or_None)] 和 trailing。
    """
    frames, trailing = parse_frames(data)
    out = []
    for frame in frames:
        try:
            out.append((frame, decode_message(frame)))
        except Exception:
            out.append((frame, None))
    return out, trailing
