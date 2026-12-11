"""Project one vehicle's sensor, telemetry and configuration snapshot onto data IDs."""

from dataclasses import asdict

from ..derivation.service import derive_yaw


def vehicle_observations(key, sensors, config):
    now, snapshot, report = sensors.snapshot_with_telemetry(key)
    inputs = report["inputs"]
    values = {item["id"]: item for item in inputs}
    values.update({
        "yaw_rad": derive_yaw(inputs),
        "link.configuration": asdict(config.link) if key.link_id == config.link.link_id else None,
        "control.limits": asdict(config.limits),
    })
    limits = config.limits
    telemetry = snapshot.to_dict(now=now, heartbeat_stale_s=limits.heartbeat_stale_s,
                                 stale_control_s=limits.stale_control_s) if snapshot is not None else {}
    heartbeat = None
    identity = None
    if snapshot is not None and snapshot.last_heartbeat is not None:
        evidence = {"fresh": telemetry["heartbeat_fresh"], "source": "HEARTBEAT",
                    "sample_time": snapshot.last_heartbeat, "age_s": telemetry["heartbeat_age_s"]}
        heartbeat = dict(evidence, mode=snapshot.mode, armed=snapshot.armed)
        identity = dict(evidence, **key.to_dict(), vehicle_type=snapshot.vehicle_type,
                        autopilot=snapshot.autopilot)
    values.update({
        "vehicle.identity": identity,
        "telemetry.heartbeat": heartbeat,
        "telemetry.gps": telemetry.get("gps"),
        "telemetry.global_position": telemetry.get("global_position"),
        "telemetry.landed_state": telemetry.get("landed_state"),
        "telemetry.velocity": telemetry.get("velocity_ned"),
        "control.velocity": ({"available": "control.velocity" in telemetry["capabilities"]}
                             if telemetry else None),
    })
    return values
