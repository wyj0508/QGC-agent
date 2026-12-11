"""Deterministic coordinate and source adapters."""

import math


def local_position(point, frame, unit):
    scale = {"m": 1, "cm": .01}.get(unit)
    if scale is None or frame not in ("LOCAL_NED", "LOCAL_ENU"):
        raise ValueError("位置只支持米或厘米及 LOCAL_NED 或 LOCAL_ENU")
    a, b, c = (axis * scale for axis in point)
    return [a, b, c] if frame == "LOCAL_NED" else [b, a, -c]


def heading_goal(position, yaw, distance):
    if not all(math.isfinite(value) for value in (*position, yaw, distance)) or not 0 < distance <= 25:
        raise ValueError("前向距离须大于零且不超过 25 米")
    north, east, down = position
    return [north + distance * math.cos(yaw), east + distance * math.sin(yaw), down]


def orientation_wxyz(values, frame):
    """Normalize BODY_FRD-to-world orientation and express the world in NED."""
    if len(values) != 4 or not all(math.isfinite(value) for value in values):
        raise ValueError("姿态四元数须包含四个有限的 wxyz 分量")
    norm = math.hypot(*values)
    if not .95 <= norm <= 1.05:
        raise ValueError("姿态四元数模长偏离 1")
    w, x, y, z = (value / norm for value in values)
    if frame == "LOCAL_NED":
        return [w, x, y, z]
    if frame != "LOCAL_ENU":
        raise ValueError("未知的姿态参考系")
    scale = math.sqrt(.5)
    return [-(x + y) * scale, (w + z) * scale, (w - z) * scale, (y - x) * scale]


def mapped_sample_time(sample, offset_s, rate=1.0):
    """Map a sensor clock with calibration supplied by its producer."""
    if not all(math.isfinite(value) for value in (sample, offset_s, rate)) or not .999 <= rate <= 1.001:
        raise ValueError("采样时钟映射参数无效")
    return sample * rate + offset_s


def select_position_source(snapshot, inputs, profile, now, stale_s):
    """Select an explicit source in order, only if it shares the control reference."""
    if not snapshot.field_fresh(snapshot.position_ned, now, stale_s):
        raise ValueError("缺少飞控本地参考位置")
    estimates = {sample["id"]: sample for sample in inputs}
    sources = [profile.get("position_source", "fc"), *profile.get("position_fallbacks", [])]
    origin = profile.get("pose_origin_id", "")
    for source in sources:
        if source == "fc":
            return source, snapshot.position_ned.value
        entry = estimates.get(source, {})
        value = entry.get("summary") or {}
        if (origin and entry.get("health") == "OK" and value.get("origin_id") == origin
                and math.dist(snapshot.position_ned.value, value["position"]) <= .5):
            return source, value["position"]
    raise ValueError("配置的定位来源均不可用，或参考原点与飞控不一致")
