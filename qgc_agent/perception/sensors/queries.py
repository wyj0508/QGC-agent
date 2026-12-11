"""Operator queries about the health of a single named input."""

import re

from .profiles import PROFILES

ALIASES = {
    "陀螺仪": "imu", "光流计": "optical_flow", "光流": "optical_flow",
    "地面测距": "ground_range", "下视测距": "ground_range",
    "激光雷达": "lidar", "雷达": "lidar", "深度相机": "front_depth",
    "前视深度相机": "front_depth", "前视相机": "front_rgb", "下视相机": "down_rgb",
    "飞控定位": "fc_position", "飞控姿态": "fc_attitude", "飞控电池": "fc_battery",
}
REASONS = {
    "fresh": "已收到有效数据", "low_quality": "数据质量偏低",
    "never_received": "尚未收到数据", "stream_timeout": "数据流已超时",
    "sample_expired": "最近的样本已过期",
}


def health_query(text):
    value = re.sub(r"\s+", "", text).strip("。？！!?").lower()
    match = re.fullmatch(
        r"(?:请问|请)?(?:查询|查看|看看)?(?:当前)?(.+?)(?:的)?"
        r"(?:状态|是否在线|在线吗|有数据吗|是否有数据|数据年龄|频率(?:是多少|多少)?)", value)
    if match:
        name = match[1]
        sensor_id = ALIASES.get(name, name)
        if sensor_id in PROFILES:
            return name, sensor_id
    return None


def health_message(name, frame):
    message = f"{name}（{frame['id']}）{REASONS[frame['reason']]}。"
    if frame["age_s"] is not None:
        message += f"最近样本距今 {frame['age_s']:.2f} 秒。"
    if frame["health"] in ("OK", "DEGRADED") and frame.get("rate_hz") is not None:
        message += f"估计更新频率 {frame['rate_hz']:g} Hz。"
    else:
        message += "当前更新频率未知。"
    return message
