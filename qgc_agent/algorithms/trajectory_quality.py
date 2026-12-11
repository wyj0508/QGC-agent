"""Track sampled position error and set an approach speed at route bends."""

import math


def corner_speed(previous, corner, following, distance, speed, acceleration):
    incoming = tuple(b - a for a, b in zip(previous, corner))
    outgoing = tuple(b - a for a, b in zip(corner, following))
    ilen, olen = math.hypot(*incoming), math.hypot(*outgoing)
    if min(ilen, olen) < 1e-6:
        return speed
    alignment = sum(a * b for a, b in zip(incoming, outgoing)) / (ilen * olen)
    ratio = max(.2, min(1, (1 + alignment) / 2))
    return min(speed, math.sqrt((speed * ratio) ** 2 + 2 * acceleration * distance))


def _distance_to_segment(point, start, end):
    direction = tuple(b - a for a, b in zip(start, end))
    span = sum(axis * axis for axis in direction)
    if span <= 1e-12:
        return math.dist(point, start)
    t = min(1, max(0, sum((p - a) * d for p, a, d in zip(point, start, direction)) / span))
    projected = tuple(a + t * d for a, d in zip(start, direction))
    return math.dist(point, projected)


def summarize_trajectory(origin, path, samples):
    if origin is None or not path or not samples:
        return None
    trace = [sample["position_ned"] for sample in samples]
    route = [tuple(origin)] + [tuple(a + b for a, b in zip(origin, point)) for point in path]
    segments = list(zip(route, route[1:]))
    errors = sorted(min(_distance_to_segment(sample[:2], a[:2], b[:2]) for a, b in segments)
                    for sample in trace)
    metrics = {
        "sample_count": len(trace),
        "horizontal_path_error_p95_m": errors[math.ceil(.95 * len(errors)) - 1],
        "horizontal_path_error_max_m": errors[-1],
        "north_span_m": max(p[0] for p in trace) - min(p[0] for p in trace),
        "east_span_m": max(p[1] for p in trace) - min(p[1] for p in trace),
    }
    if math.dist(route[0], route[-1]) < .01:
        metrics["closure_error_m"] = math.dist(trace[-1], route[0])
    return metrics
