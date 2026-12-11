"""Sensor IDs, units, coordinate frames and freshness limits."""

from dataclasses import dataclass


@dataclass(frozen=True)
class InputProfile:
    capability: str
    stale_s: float
    frame: str
    unit: str


PROFILES = {
    "imu": InputProfile("sensor.imu", .5, "BODY_FRD", "SI"),
    "optical_flow": InputProfile("sensor.optical_flow", .5, "BODY_FRD", "rad"),
    "ground_range": InputProfile("sensor.ground_range", .5, "BODY_FRD", "m"),
    "fc_position": InputProfile("telemetry.local_position", 1, "LOCAL_NED", "m"),
    "fc_attitude": InputProfile("telemetry.attitude", 1, "BODY_FRD", "rad"),
    "fc_battery": InputProfile("telemetry.battery", 5, "NONE", "%"),
    "lidar": InputProfile("sensor.lidar", .5, "BODY_FRD", "m"),
    "front_depth": InputProfile("sensor.depth", .5, "BODY_FRD", "m"),
    "front_rgb": InputProfile("sensor.front_rgb", .5, "CAMERA_OPTICAL", "pixel"),
    "down_rgb": InputProfile("sensor.down_rgb", .5, "CAMERA_OPTICAL", "pixel"),
    "vio": InputProfile("sensor.vio", .5, "LOCAL_NED", "m"),
    "lio": InputProfile("sensor.lio", .5, "LOCAL_NED", "m"),
}
TELEMETRY_FIELDS = {"fc_position": "position_ned", "fc_attitude": "attitude", "fc_battery": "battery"}
