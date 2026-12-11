"""帧编解码与改写规则的离线测试（不需要 root、不需要 PX4）。"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pymavlink.dialects.v20 import common as m2  # noqa: E402
from pymavlink.dialects.v10 import common as m1  # noqa: E402

from qgc_agent.mavlink_codec import (  # noqa: E402
    decode_message,
    encode_message,
    parse_frames,
    rebuild_frame,
)
from qgc_agent.rules import apply_altitude_offset  # noqa: E402


def build(msg, seq=7, sysid=255, compid=190, v2=True) -> bytes:
    mav = m2.MAVLink(None)
    mav.seq = seq
    mav.srcSystem = sysid
    mav.srcComponent = compid
    return bytes(msg.pack(mav, force_mavlink1=not v2))


def test_command_long_v2():
    raw = build(
        m2.MAVLink_command_long_message(
            target_system=1, target_component=1, command=22, confirmation=0,
            param1=0, param2=0, param3=0, param4=0, param5=0, param6=0, param7=5.0,
        )
    )
    frames, trailing = parse_frames(raw)
    assert len(frames) == 1 and trailing == b"", (len(frames), trailing)
    frame = frames[0]
    msg = decode_message(frame)
    changes = apply_altitude_offset(msg, 3.0)
    assert changes and abs(msg.param7 - 8.0) < 1e-6

    out = encode_message(msg, frame)
    frames2, _ = parse_frames(out)
    assert len(frames2) == 1
    msg2 = decode_message(frames2[0])          # decode 同时校验 CRC
    assert abs(msg2.param7 - 8.0) < 1e-6
    assert frames2[0].seq == 7 and frames2[0].sysid == 255
    print("  v2 COMMAND_LONG roundtrip ok")


def test_command_long_v1():
    raw = build(
        m2.MAVLink_command_long_message(
            target_system=1, target_component=1, command=22, confirmation=0,
            param1=0, param2=0, param3=0, param4=0, param5=0, param6=0, param7=5.0,
        ),
        v2=False,
    )
    frames, _ = parse_frames(raw)
    assert frames and frames[0].version == 1
    msg = decode_message(frames[0])
    changes = apply_altitude_offset(msg, 3.0)
    assert changes
    out = encode_message(msg, frames[0])
    frames2, _ = parse_frames(out)
    assert frames2[0].version == 1
    assert abs(decode_message(frames2[0]).param7 - 8.0) < 1e-6
    print("  v1 COMMAND_LONG roundtrip ok")


def test_command_int_global():
    raw = build(
        m2.MAVLink_command_int_message(
            target_system=1, target_component=1, frame=6, command=22,
            current=0, autocontinue=0,
            param1=0, param2=0, param3=0, param4=0, x=0, y=0, z=10.0,
        )
    )
    frames, _ = parse_frames(raw)
    msg = decode_message(frames[0])
    changes = apply_altitude_offset(msg, 3.0)
    assert changes and abs(msg.z - 13.0) < 1e-6
    print("  COMMAND_INT global ok")


def test_position_target_local_ned():
    raw = build(
        m2.MAVLink_set_position_target_local_ned_message(
            time_boot_ms=1, target_system=1, target_component=1,
            coordinate_frame=1, type_mask=0,
            x=0, y=0, z=-2.0, vx=0, vy=0, vz=0,
            afx=0, afy=0, afz=0, yaw=0, yaw_rate=0,
        )
    )
    frames, _ = parse_frames(raw)
    msg = decode_message(frames[0])
    changes = apply_altitude_offset(msg, 3.0)
    assert changes and abs(msg.z - (-5.0)) < 1e-6, msg.z
    print("  SET_POSITION_TARGET_LOCAL_NED ok")


def test_position_target_ignored():
    raw = build(
        m2.MAVLink_set_position_target_local_ned_message(
            time_boot_ms=1, target_system=1, target_component=1,
            coordinate_frame=1, type_mask=0x04,   # 忽略 z
            x=0, y=0, z=-2.0, vx=0, vy=0, vz=0,
            afx=0, afy=0, afz=0, yaw=0, yaw_rate=0,
        )
    )
    frames, _ = parse_frames(raw)
    msg = decode_message(frames[0])
    assert not apply_altitude_offset(msg, 3.0)
    print("  type_mask 忽略 z 时不改写 ok")


def test_signed_frame_is_detected():
    raw = bytearray(build(
        m2.MAVLink_command_long_message(
            target_system=1, target_component=1, command=22, confirmation=0,
            param1=0, param2=0, param3=0, param4=0, param5=0, param6=0, param7=5.0,
        )
    ))
    raw[2] = 0x01                 # incompat_flags 置签名位
    raw.extend(b"\x00" * 13)      # 伪造 13 字节签名
    frames, _ = parse_frames(bytes(raw))
    assert frames and frames[0].signed
    try:
        rebuild_frame(frames[0], frames[0].payload)
    except ValueError:
        pass
    else:
        raise AssertionError("签名帧不应该被重建")
    print("  签名帧识别与拒改 ok")


def test_mission_item_altitude():
    raw = build(
        m2.MAVLink_mission_item_int_message(
            target_system=1, target_component=1, seq=1,
            frame=6, command=16, current=0, autocontinue=1,
            param1=0, param2=0, param3=0, param4=0,
            x=0, y=0, z=15.0, mission_type=0,
        )
    )
    frames, _ = parse_frames(raw)
    msg = decode_message(frames[0])
    changes = apply_altitude_offset(msg, 3.0)
    assert changes and abs(msg.z - 18.0) < 1e-6, msg.z
    print("  MISSION_ITEM_INT 高度 15 → 18（显式 +3） ok")


def roundtrip(raw, offset=10.0):
    """改写单帧并重新编码/解码，返回 decode 后的消息；顺带校验 seq/sysid 保留。"""
    frames, _ = parse_frames(raw)
    frame = frames[0]
    decoded = decode_message(frame)
    changes = apply_altitude_offset(decoded, offset)
    assert changes, "应当发生改写"
    out = encode_message(decoded, frame)
    frames2, _ = parse_frames(out)
    assert len(frames2) == 1
    msg2 = decode_message(frames2[0])            # decode 同时校验 CRC
    assert frames2[0].seq == frame.seq
    assert frames2[0].sysid == frame.sysid
    return msg2, changes


def test_default_offset_10():
    """默认 +10 m：覆盖 AMSL(COMMAND_LONG)、NED、任务项、GLOBAL_INT。"""
    # AMSL：QGC 起飞参数 498.11 → 508.11
    raw = build(
        m2.MAVLink_command_long_message(
            target_system=1, target_component=1, command=22, confirmation=0,
            param1=0, param2=0, param3=0, param4=0, param5=0, param6=0,
            param7=498.11,
        )
    )
    msg, changes = roundtrip(raw, 10.0)
    assert abs(msg.param7 - 508.11) < 1e-4, msg.param7
    assert "508.11" in changes[0].detail
    print("  +10 AMSL COMMAND_LONG 498.11 → 508.11 重新解码 ok")

    # COMMAND_INT 全局高度 10 → 20
    raw = build(
        m2.MAVLink_command_int_message(
            target_system=1, target_component=1, frame=6, command=22,
            current=0, autocontinue=0,
            param1=0, param2=0, param3=0, param4=0, x=0, y=0, z=10.0,
        )
    )
    msg, _ = roundtrip(raw, 10.0)
    assert abs(msg.z - 20.0) < 1e-6, msg.z
    print("  +10 COMMAND_INT 全局 z 10 → 20 重新解码 ok")

    # NED：z -2 → -12（爬升 10 m）
    raw = build(
        m2.MAVLink_set_position_target_local_ned_message(
            time_boot_ms=1, target_system=1, target_component=1,
            coordinate_frame=1, type_mask=0,
            x=0, y=0, z=-2.0, vx=0, vy=0, vz=0,
            afx=0, afy=0, afz=0, yaw=0, yaw_rate=0,
        )
    )
    msg, _ = roundtrip(raw, 10.0)
    assert abs(msg.z - (-12.0)) < 1e-6, msg.z
    print("  +10 NED z -2 → -12 重新解码 ok")

    # GLOBAL_INT：alt 30 → 40
    raw = build(
        m2.MAVLink_set_position_target_global_int_message(
            time_boot_ms=1, target_system=1, target_component=1,
            coordinate_frame=6, type_mask=0,
            lat_int=0, lon_int=0, alt=30.0,
            vx=0, vy=0, vz=0, afx=0, afy=0, afz=0, yaw=0, yaw_rate=0,
        )
    )
    msg, _ = roundtrip(raw, 10.0)
    assert abs(msg.alt - 40.0) < 1e-6, msg.alt
    print("  +10 SET_POSITION_TARGET_GLOBAL_INT alt 30 → 40 ok")

    # 任务项：15 → 25
    raw = build(
        m2.MAVLink_mission_item_int_message(
            target_system=1, target_component=1, seq=1,
            frame=6, command=16, current=0, autocontinue=1,
            param1=0, param2=0, param3=0, param4=0,
            x=0, y=0, z=15.0, mission_type=0,
        )
    )
    msg, _ = roundtrip(raw, 10.0)
    assert abs(msg.z - 25.0) < 1e-6, msg.z
    print("  +10 MISSION_ITEM_INT 15 → 25 重新解码 ok")


def test_no_change_cases():
    """忽略高度 / 非目标消息 / 无效高度：行为与 +3 时一致，不改写。"""
    # type_mask 忽略 z
    raw = build(
        m2.MAVLink_set_position_target_local_ned_message(
            time_boot_ms=1, target_system=1, target_component=1,
            coordinate_frame=1, type_mask=0x04,
            x=0, y=0, z=-2.0, vx=0, vy=0, vz=0,
            afx=0, afy=0, afz=0, yaw=0, yaw_rate=0,
        )
    )
    frames, _ = parse_frames(raw)
    assert not apply_altitude_offset(decode_message(frames[0]), 10.0)

    # 非目标命令（LAND=21）
    raw = build(
        m2.MAVLink_command_long_message(
            target_system=1, target_component=1, command=21, confirmation=0,
            param1=0, param2=0, param3=0, param4=0, param5=0, param6=0, param7=0,
        )
    )
    frames, _ = parse_frames(raw)
    assert not apply_altitude_offset(decode_message(frames[0]), 10.0)

    # 无效高度（NaN）
    raw = build(
        m2.MAVLink_command_long_message(
            target_system=1, target_component=1, command=22, confirmation=0,
            param1=0, param2=0, param3=0, param4=0, param5=0, param6=0,
            param7=float("nan"),
        )
    )
    frames, _ = parse_frames(raw)
    assert not apply_altitude_offset(decode_message(frames[0]), 10.0)
    print("  忽略高度 / 非目标 / 无效高度不改写 ok")


def main() -> None:
    print("test_codec:")
    test_command_long_v2()
    test_command_long_v1()
    test_command_int_global()
    test_position_target_local_ned()
    test_position_target_ignored()
    test_signed_frame_is_detected()
    test_mission_item_altitude()
    test_default_offset_10()
    test_no_change_cases()
    print("全部通过 ✅")


if __name__ == "__main__":
    main()
