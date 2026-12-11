"""下行指令改写规则。

当前只实现一条最简单的规则：
    凡是“带高度”的上升类指令，目标高度整体抬升 offset 米（默认 +10 m）。

覆盖的消息：
- COMMAND_LONG / COMMAND_INT：
    * NAV_TAKEOFF(22) / NAV_VTOL_TAKEOFF(84) / NAV_WAYPOINT(16)
    * DO_REPOSITION(192) —— QGC 的“飞到某点”
    * DO_CHANGE_ALTITUDE(186)
- SET_POSITION_TARGET_LOCAL_NED：z 为 NED 向下为正，因此 z -= offset
- SET_POSITION_TARGET_GLOBAL_INT：alt += offset

坐标系判断：
- COMMAND_INT 的高度在 z 字段；若 frame 是 LOCAL_*，z 是“向下为正”，
  所以用 z -= offset；GLOBAL_* 则 z 是海拔，用 z += offset。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from pymavlink.dialects.v20 import common as _m2

# MAV_FRAME 中“本地坐标”的取值（z 向下为正）
LOCAL_FRAMES = {1, 7, 8, 9, 20, 21}  # LOCAL_NED, LOCAL_OFFSET_NED, BODY_*, LOCAL_FRD/FLU

# MAV_FRAME 中的全局高度（z 向上为正）
GLOBAL_FRAMES = {0, 3, 5, 6, 10, 11}

# NAV_TAKEOFF / NAV_VTOL_TAKEOFF / NAV_WAYPOINT / DO_REPOSITION（QGC“飞到某点”）
TAKEOFF_OR_WAYPOINT = {22, 84, 16, 192}
DO_CHANGE_ALTITUDE = 186

# 任务项（MISSION_ITEM_INT / MISSION_ITEM）里带高度的命令
MISSION_ALTITUDE_CMDS = {
    16,   # NAV_WAYPOINT
    17, 18, 19,      # NAV_LOITER_*
    22, 84,          # NAV_TAKEOFF / NAV_VTOL_TAKEOFF
    23,              # NAV_LAND（仅当高度>0时才改）
    85,              # NAV_VTOL_LAND
    192,             # DO_REPOSITION
}

# 位置目标消息里 “忽略 z / alt” 的掩码位
POSITION_TARGET_Z_IGNORE = 0x04

_CMD_NAMES: dict[int, str] = {}
try:
    for _key, _entry in _m2.enums.get("MAV_CMD", {}).items():
        _CMD_NAMES[int(_key)] = _entry.name
except Exception:  # pragma: no cover - 依赖 pymavlink 版本
    pass


def command_name(cmd: int) -> str:
    return _CMD_NAMES.get(int(cmd), f"CMD_{cmd}")


def _finite(value) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


@dataclass
class Change:
    """一条被改写的记录，用于界面日志。"""
    msg_type: str
    command: str
    detail: str


def apply_altitude_offset(msg, offset: float) -> list[Change]:
    """就地修改消息字段，返回改写说明；没有改动则返回空列表。"""
    changes: list[Change] = []
    msg_type = msg.get_type()

    if msg_type == "COMMAND_LONG":
        cmd = int(getattr(msg, "command", -1))
        name = command_name(cmd)
        if cmd in TAKEOFF_OR_WAYPOINT:
            before = float(getattr(msg, "param7", float("nan")))
            if _finite(before):
                msg.param7 = before + offset
                changes.append(
                    Change(msg_type, name,
                           f"param7 高度 {before:.2f} m → {msg.param7:.2f} m")
                )
        elif cmd == DO_CHANGE_ALTITUDE:
            before = float(getattr(msg, "param1", float("nan")))
            if _finite(before):
                msg.param1 = before + offset
                changes.append(
                    Change(msg_type, name,
                           f"param1 高度 {before:.2f} m → {msg.param1:.2f} m")
                )

    elif msg_type == "COMMAND_INT":
        cmd = int(getattr(msg, "command", -1))
        name = command_name(cmd)
        frame = int(getattr(msg, "frame", 0))
        if cmd in TAKEOFF_OR_WAYPOINT:
            before = float(getattr(msg, "z", float("nan")))
            if _finite(before):
                if frame in LOCAL_FRAMES:
                    msg.z = before - offset
                    detail = f"z(NED) {before:.2f} m → {msg.z:.2f} m"
                else:
                    msg.z = before + offset
                    detail = f"z 高度 {before:.2f} m → {msg.z:.2f} m"
                changes.append(Change(msg_type, name, detail))
        elif cmd == DO_CHANGE_ALTITUDE:
            before = float(getattr(msg, "param1", float("nan")))
            if _finite(before):
                msg.param1 = before + offset
                changes.append(
                    Change(msg_type, name,
                           f"param1 高度 {before:.2f} m → {msg.param1:.2f} m")
                )

    elif msg_type == "SET_POSITION_TARGET_LOCAL_NED":
        mask = int(getattr(msg, "type_mask", 0))
        if not (mask & POSITION_TARGET_Z_IGNORE):
            before = float(getattr(msg, "z", float("nan")))
            if _finite(before):
                msg.z = before - offset
                changes.append(
                    Change(msg_type, "",
                           f"z(NED) {before:.2f} m → {msg.z:.2f} m（高度 +{offset:.2f} m）")
                )

    elif msg_type == "SET_POSITION_TARGET_GLOBAL_INT":
        mask = int(getattr(msg, "type_mask", 0))
        if not (mask & POSITION_TARGET_Z_IGNORE):
            before = float(getattr(msg, "alt", float("nan")))
            if _finite(before):
                msg.alt = before + offset
                changes.append(
                    Change(msg_type, "",
                           f"alt {before:.2f} m → {msg.alt:.2f} m")
                )

    elif msg_type in ("MISSION_ITEM_INT", "MISSION_ITEM"):
        # QGC 上传任务时逐条发这些消息，改写后 PX4 下载到的航线就是 +offset m 的
        cmd = int(getattr(msg, "command", -1))
        frame = int(getattr(msg, "frame", 0))
        before = float(getattr(msg, "z", float("nan")))
        if (
            cmd in MISSION_ALTITUDE_CMDS
            and frame in GLOBAL_FRAMES
            and _finite(before)
            and not (cmd in (23, 85) and abs(before) < 1e-3)  # 着陆点高度 0 不动
        ):
            msg.z = before + offset
            changes.append(
                Change(msg_type, command_name(cmd),
                       f"z 高度 {before:.2f} m → {msg.z:.2f} m（任务项）")
            )

    return changes
