"""Load the pinned PythonRobotics grid sweep in a Skill worker."""

import importlib
import math
from pathlib import Path
import sys


def grid_sweep(corners, spacing):
    (n0, e0), (n1, e1) = corners
    if (n1 - n0) * (e1 - e0) / (spacing * spacing) > 512:
        raise ValueError("网格扫掠超过 512 格，请缩小区域或增大间距")
    upstream = Path(__file__).resolve().parents[2] / "third_party" / "PythonRobotics"
    if not upstream.is_dir():
        raise ValueError("找不到随程序部署的 PythonRobotics 源码")
    sys.path.insert(0, str(upstream))
    try:
        try:
            planner = importlib.import_module(
                "PathPlanning.GridBasedSweepCPP.grid_based_sweep_coverage_path_planner"
            )
        except ImportError as exc:
            raise ValueError("网格扫掠需要 NumPy") from exc
        planner.do_animation = False
        north, east = planner.planning(
            [n0, n1, n1, n0, n0], [e0, e0, e1, e1, e0], spacing,
        )
    finally:
        sys.path.remove(str(upstream))
    route = [(float(n), float(e)) for n, e in zip(north, east)]
    if not route or len(route) > 512 or any(
        not math.isfinite(n) or not math.isfinite(e)
        or not n0 <= n <= n1 or not e0 <= e <= e1 for n, e in route
    ):
        raise ValueError("上游扫掠结果为空或超出任务区域")
    return route
