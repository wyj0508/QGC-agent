"""Canonical data IDs, units, frames and sources for knowledge consumers."""

from ..contracts import DataDefinition
from ...perception.sensors.profiles import PROFILES, TELEMETRY_FIELDS


# Sensor data comes from PROFILES. These additional ports use the same lookup.
RUNTIME_DATA = {
    "yaw_rad": ("rad", "LOCAL_NED", "derived", "quaternion_yaw"),
    "telemetry.heartbeat": ("enum", "NONE", "telemetry", "HEARTBEAT"),
    "telemetry.gps": ("fix_type/satellites", "NONE", "telemetry", "GPS_RAW_INT"),
    "telemetry.global_position": ("lat/lon/alt_m", "WGS84", "telemetry", "GLOBAL_POSITION_INT"),
    "telemetry.landed_state": ("enum", "NONE", "telemetry", "EXTENDED_SYS_STATE"),
    "telemetry.velocity": ("m/s", "LOCAL_NED", "telemetry", "LOCAL_POSITION_NED"),
    "control.velocity": ("capability", "NONE", "runtime_capability", "telemetry.capabilities"),
    "control.command": ("enum", "NONE", "skill_output", ""),
    "control.setpoint": ("structured", "varies", "skill_output", ""),
    "guard.constraint": ("structured", "varies", "skill_output", ""),
    "target.observation": ("structured", "NONE", "skill_output", ""),
    "diagnostic.report": ("structured", "NONE", "skill_output", ""),
    "vehicle.identity": ("structured", "NONE", "telemetry", "HEARTBEAT"),
    "link.configuration": ("structured", "NONE", "configuration", "config.link"),
    "control.limits": ("structured", "NONE", "configuration", "config.limits"),
}


class ProfileCatalog:
    def lookup(self, data_id: str, version: int) -> DataDefinition | None:
        if version != 1:
            return None
        profile = PROFILES.get(data_id)
        if profile is not None:
            source = TELEMETRY_FIELDS.get(data_id)
            return DataDefinition(data_id, version, profile.unit, profile.frame, profile.capability,
                                  "telemetry" if source else "sensor_ingest",
                                  source or "sensor.ingest", profile.capability)
        spec = RUNTIME_DATA.get(data_id)
        if spec is None:
            return None
        unit, frame, kind, source = spec
        capability = data_id if data_id in {
            "telemetry.gps", "telemetry.global_position", "telemetry.heartbeat", "control.velocity",
        } else None
        return DataDefinition(data_id, version, unit, frame, data_id, kind, source, capability)

    def definitions(self):
        return [self.lookup(data_id, 1) for data_id in sorted(PROFILES.keys() | RUNTIME_DATA.keys())]
