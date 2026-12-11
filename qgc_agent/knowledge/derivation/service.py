"""Deterministic derivation of read-only observation fields."""

import math

from .contracts import DerivationEdge

YAW_EDGE = DerivationEdge("quaternion_yaw", ("orientation_wxyz",), ("yaw_rad",))
YAW_SOURCES = ("vio", "lio")


def yaw_rules():
    """Each source is an alternative path to the same normalized yaw."""
    return [{"id": f"{YAW_EDGE.provider_id}.{source}", "operation": YAW_EDGE.provider_id,
             "input_id": source, "field": YAW_EDGE.input_ids[0], "output_id": YAW_EDGE.output_ids[0]}
            for source in YAW_SOURCES]


def derive_yaw(inputs):
    """Return yaw from the first healthy normalized orientation source."""
    by_id = {item["id"]: item for item in inputs}
    for source in YAW_SOURCES:
        item = by_id.get(source)
        if item is None or item["health"] != "OK":
            continue
        quaternion = item.get("summary", {}).get("orientation_wxyz")
        if quaternion is None:
            continue
        w, x, y, z = quaternion
        return {
            "value": math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z)),
            "unit": "rad",
            "source": source,
            "age_s": item["age_s"],
            "provider": YAW_EDGE.provider_id,
            "derivation_id": f"{YAW_EDGE.provider_id}.{source}",
            **{key: item[key] for key in ("sample_time", "raw_ref", "calibration_id") if key in item},
        }
    return None
