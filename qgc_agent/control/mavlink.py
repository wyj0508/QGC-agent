"""PX4 控制相关 MAVLink 消息构造与抢占分类。"""

from __future__ import annotations

from typing import Optional

from pymavlink.dialects.v20 import common as m2

from qgc_agent.protocol.mavlink_codec import decode_frames_safe

# SET_POSITION_TARGET_LOCAL_NED type_mask：置位的字段被忽略
# 只控制速度：忽略位置(1|2|4)、加速度(64|128|256)、yaw(1024)、yaw_rate(2048)
VELOCITY_ONLY_MASK = 0x0DC7
# 只控制加速度：忽略位置(7)、速度(8|16|32)、yaw/yaw_rate(1024|2048)
ACCELERATION_ONLY_MASK = 0x0C3F
FORCE_BIT = 0x0200

MAV_FRAME_LOCAL_NED = 1
MAV_FRAME_BODY_NED = 8

MAV_CMD_NAV_LAND = 21
MAV_CMD_DO_SET_MODE = 176
MAV_CMD_REQUEST_MESSAGE = 512
MAV_CMD_REQUEST_AUTOPILOT_CAPABILITIES = 520
MAV_CMD_GET_HOME_POSITION = 410
MAV_CMD_SET_MESSAGE_INTERVAL = 511

MAV_MODE_FLAG_CUSTOM_MODE_ENABLED = 1

# PX4 custom_mode 打包
PX4_CUSTOM_MAIN_OFFBOARD = 6
PX4_CUSTOM_MAIN_AUTO = 4
PX4_CUSTOM_AUTO_LOITER = 3
OFFBOARD_CUSTOM_MODE = PX4_CUSTOM_MAIN_OFFBOARD << 16
HOLD_CUSTOM_MODE = (PX4_CUSTOM_MAIN_AUTO << 16) | (PX4_CUSTOM_AUTO_LOITER << 24)

MAV_RESULT_ACCEPTED = 0

# QGC 只读/链路配置命令：不触发抢占
READ_ONLY_COMMANDS = {
    MAV_CMD_REQUEST_MESSAGE,
    MAV_CMD_REQUEST_AUTOPILOT_CAPABILITIES,
    MAV_CMD_GET_HOME_POSITION,
    MAV_CMD_SET_MESSAGE_INTERVAL,
}

# 这些消息类型表示 QGC 在直接控制或切换任务，保守抢占
PREEMPT_MESSAGE_TYPES = {
    "SET_MODE",
    "SET_POSITION_TARGET_LOCAL_NED",
    "SET_POSITION_TARGET_GLOBAL_INT",
    "SET_ATTITUDE_TARGET",
    "MANUAL_CONTROL",
    "RC_CHANNELS_OVERRIDE",
    "MISSION_SET_CURRENT",
    "MISSION_START",
    "COMMAND_ACK",  # 不由 QGC 发往 PX4 的 ACK，仅防御性列出
}


def set_position_target_velocity(frame: str, vx: float, vy: float, vz: float, time_boot_ms: int,
                                 *, yaw=None):
    coordinate_frame = MAV_FRAME_BODY_NED if frame == "BODY_NED" else MAV_FRAME_LOCAL_NED
    return m2.MAVLink_set_position_target_local_ned_message(
        time_boot_ms=int(time_boot_ms) & 0xFFFFFFFF,
        target_system=1, target_component=1,
        coordinate_frame=coordinate_frame,
        type_mask=VELOCITY_ONLY_MASK if yaw is None else VELOCITY_ONLY_MASK & ~1024,
        x=0.0, y=0.0, z=0.0,
        vx=float(vx), vy=float(vy), vz=float(vz),
        afx=0.0, afy=0.0, afz=0.0,
        yaw=0.0 if yaw is None else yaw, yaw_rate=0.0,
    )


def set_position_target_acceleration(
    frame: str, ax: float, ay: float, az: float, time_boot_ms: int
):
    coordinate_frame = MAV_FRAME_BODY_NED if frame == "BODY_NED" else MAV_FRAME_LOCAL_NED
    return m2.MAVLink_set_position_target_local_ned_message(
        time_boot_ms=int(time_boot_ms) & 0xFFFFFFFF,
        target_system=1, target_component=1,
        coordinate_frame=coordinate_frame,
        type_mask=ACCELERATION_ONLY_MASK,
        x=0.0, y=0.0, z=0.0,
        vx=0.0, vy=0.0, vz=0.0,
        afx=float(ax), afy=float(ay), afz=float(az),
        yaw=0.0, yaw_rate=0.0,
    )


def set_mode(main: int, sub: int = 0):
    return m2.MAVLink_command_long_message(
        target_system=1, target_component=1,
        command=MAV_CMD_DO_SET_MODE, confirmation=0,
        param1=float(MAV_MODE_FLAG_CUSTOM_MODE_ENABLED),
        param2=float(main),
        param3=float(sub), param4=0.0, param5=0.0, param6=0.0, param7=0.0,
    )


def request_offboard():
    return set_mode(PX4_CUSTOM_MAIN_OFFBOARD)


def request_hold():
    return set_mode(PX4_CUSTOM_MAIN_AUTO, PX4_CUSTOM_AUTO_LOITER)


def land_command():
    return m2.MAVLink_command_long_message(
        target_system=1, target_component=1,
        command=MAV_CMD_NAV_LAND, confirmation=0,
        param1=0.0, param2=0.0, param3=0.0, param4=0.0,
        param5=0.0, param6=0.0, param7=0.0,
    )


def classify_qgc_preemption(raw: bytes, target_system=None) -> Optional[str]:
    """判断一条 QGC 下行载荷是否会抢占 Agent 控制权。

    返回原因字符串或 None。解析失败时 conservative：视为抢占。
    """
    decoded, _ = decode_frames_safe(raw)
    if not decoded:
        return None
    for _frame, msg in decoded:
        if msg is None:
            continue
        msg_type = msg.get_type()
        if target_system is not None and getattr(msg, 'target_system', 0) not in (0, target_system):
            continue
        if msg_type in ("COMMAND_LONG", "COMMAND_INT"):
            command = int(getattr(msg, "command", -1))
            if command in READ_ONLY_COMMANDS:
                continue
            return f"qgc_command_{command}"
        if msg_type in PREEMPT_MESSAGE_TYPES:
            return msg_type.lower()
        if msg_type.startswith("MISSION_"):
            # 任务上传/下载不抢占；启动/切换任务已在集合中
            continue
        if msg_type == "PARAM_SET":
            continue
        if msg_type in ("HEARTBEAT", "PING", "REQUEST_DATA_STREAM", "PARAM_REQUEST_LIST",
                        "PARAM_REQUEST_READ", "MISSION_REQUEST_LIST", "MISSION_REQUEST_INT",
                        "MISSION_REQUEST", "MISSION_ACK", "MISSION_COUNT", "MISSION_ITEM_INT",
                        "MISSION_ITEM"):
            continue
    return None


# --------------------------------------------------------------------------- QGC 基础操作
MAV_CMD_NAV_RETURN_TO_LAUNCH = 20
MAV_CMD_COMPONENT_ARM_DISARM = 400
MAV_CMD_NAV_TAKEOFF = 22
MAV_CMD_DO_REPOSITION = 192


def arm_command(arm: bool = True):
    return m2.MAVLink_command_long_message(
        target_system=1, target_component=1,
        command=MAV_CMD_COMPONENT_ARM_DISARM, confirmation=0,
        param1=1.0 if arm else 0.0, param2=0.0, param3=0.0, param4=0.0,
        param5=0.0, param6=0.0, param7=0.0,
    )


def takeoff_command(altitude_m: float):
    """QGC 同款起飞指令。

    未使用的 param1/2/4/5/6 必须为 NaN；特别是 param5/6 若为 0，PX4 会把
    经纬度目标设成 (0,0)，导致 AUTO.TAKEOFF 不爬升。param7 使用绝对高度。
    """
    nan = float("nan")
    return m2.MAVLink_command_long_message(
        target_system=1, target_component=1,
        command=MAV_CMD_NAV_TAKEOFF, confirmation=0,
        param1=nan, param2=nan, param3=0.0, param4=nan,
        param5=nan, param6=nan, param7=float(altitude_m),
    )


def rtl_command():
    return m2.MAVLink_command_long_message(
        target_system=1, target_component=1,
        command=MAV_CMD_NAV_RETURN_TO_LAUNCH, confirmation=0,
        param1=0.0, param2=0.0, param3=0.0, param4=0.0,
        param5=0.0, param6=0.0, param7=0.0,
    )


def goto_command(latitude_deg: float, longitude_deg: float, altitude_m: float):
    """QGC 的“飞到坐标”：DO_REPOSITION，全局相对高度。"""
    return m2.MAVLink_command_long_message(
        target_system=1, target_component=1,
        command=MAV_CMD_DO_REPOSITION, confirmation=0,
        param1=0.0, param2=0.0, param3=0.0, param4=0.0,
        param5=float(latitude_deg), param6=float(longitude_deg),
        param7=float(altitude_m),
    )
