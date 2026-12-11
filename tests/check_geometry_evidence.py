"""根据真实 SITL LOCAL_NED 轨迹文件检查几何覆盖与闭合。"""

import json
import math
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from qgc_agent.geometry import plan_geometry  # noqa: E402


def check(directory: Path) -> dict:
    results = {}
    for shape, instruction, min_span in (
        ("circle", "画 r=10m 的圆", 12.0),
        ("square", "画边长 5m 的方", 3.0),
    ):
        evidence = json.loads((directory / f"geometry-{shape}.json").read_text())
        samples = evidence["samples_ned"]
        assert len(samples) >= 50, shape
        start = evidence["start_ned"]
        relative = [(row[1] - start[0], row[2] - start[1]) for row in samples]
        waypoints = plan_geometry(instruction)["intent"]["path"]
        distances = [min(math.hypot(point[0] - x, point[1] - y)
                         for x, y in relative) for point in waypoints]
        span = evidence["span_xy_m"]
        closure = evidence["closure_m"]
        assert evidence["action"]["state"] == "completed"
        assert evidence["action"]["stop_confirmed"] is True
        assert min(span) >= min_span and closure < 2.5
        # 补充的轨迹质量指标；核心验收容差已写在 SITL 场景中。
        assert max(distances) < 1.0, (shape, distances)
        results[shape] = {"samples": len(samples), "span_xy_m": span,
                          "closure_m": closure,
                          "worst_waypoint_distance_m": max(distances)}
    return results


if __name__ == "__main__":
    print(json.dumps(check(Path(sys.argv[1])), ensure_ascii=False, indent=2))
