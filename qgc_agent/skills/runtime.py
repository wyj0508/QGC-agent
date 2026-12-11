"""Skill 子进程入口。

Skill 在普通用户子进程中运行，只通过管道接收只读快照、返回 MotionIntent；
它不能访问 socket、网络规则或 ControlService 的内部对象。
本模块只提供故障隔离，不宣称安全沙箱。
"""

from __future__ import annotations

import importlib.util
import os
import sys
import traceback
from typing import Any, Dict, Optional


def _load_skill_class(module_path: str, class_name: str):
    module_dir = os.path.dirname(os.path.abspath(module_path))
    if module_dir not in sys.path:
        sys.path.insert(0, module_dir)
    name = f"qgc_skill_{abs(hash((module_path, class_name)))}"
    spec = importlib.util.spec_from_file_location(name, module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载 {module_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    cls = getattr(module, class_name, None)
    if cls is None:
        raise ImportError(f"{module_path} 中没有 {class_name}")
    return cls


def worker_main(
    module_path: str,
    class_name: str,
    parameters: Dict[str, Any],
    vehicle: Dict[str, Any],
    capabilities: list,
    conn,
) -> None:
    """子进程主函数。消息：start/tick/stop → 回复 {ok, intent}。"""
    try:
        # 普通用户子进程：stdout 不作为协议/日志通道
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    except OSError:
        pass
    skill = None
    try:
        cls = _load_skill_class(module_path, class_name)
        skill = cls()
        context = {
            "vehicle": vehicle,
            "parameters": dict(parameters),
            "capabilities": list(capabilities),
            "example_only": True,
        }
        on_start = getattr(skill, "on_start", None)
        if callable(on_start):
            on_start(context)
        conn.send({"ok": True, "event": "started"})
        while True:
            try:
                message = conn.recv()
            except EOFError:
                break
            except Exception:
                break
            command = message.get("cmd")
            if command == "stop":
                on_stop = getattr(skill, "on_stop", None)
                if callable(on_stop):
                    try:
                        on_stop(str(message.get("reason", "stopped")))
                    except Exception:
                        pass
                break
            if command == "tick":
                try:
                    intent = skill.tick(
                        message.get("snapshot") or {}, float(message.get("dt", 0.05))
                    )
                    checkpoint = getattr(skill, "checkpoint", None)
                    conn.send({"ok": True, "intent": intent,
                               "checkpoint": checkpoint() if callable(checkpoint) else None})
                except Exception as exc:  # noqa: BLE001
                    conn.send({
                        "ok": False,
                        "error": f"tick 异常：{exc}",
                        "traceback": traceback.format_exc(limit=3),
                    })
                    break
    except Exception as exc:  # noqa: BLE001
        try:
            conn.send({"ok": False, "error": f"启动失败：{exc}",
                       "traceback": traceback.format_exc(limit=3)})
        except Exception:
            pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def motion_intent_to_request(intent: dict, vehicle) -> dict:
    """父进程校验前的浅转换（严格校验仍在 ControlRequest）。"""
    if not isinstance(intent, dict):
        raise ValueError("intent 必须是对象")
    allowed = {
        "kind", "frame", "vector", "duration_s", "path", "speed_mps",
        "tolerance_m", "latitude_deg", "longitude_deg", "altitude_m",
        "flight_altitude_m", "operation", "policy",
    }
    unknown = set(intent) - allowed
    if unknown:
        raise ValueError(f"intent 含未知字段：{sorted(unknown)}")
    return {
        "kind": intent.get("kind"),
        "frame": intent.get("frame", "LOCAL_NED"),
        "policy": intent.get("policy", {}),
        "vector": intent.get("vector"),
        "duration_s": intent.get("duration_s"),
        "path": intent.get("path"),
        "speed_mps": intent.get("speed_mps"),
        "tolerance_m": intent.get("tolerance_m"),
        "latitude_deg": intent.get("latitude_deg"),
        "longitude_deg": intent.get("longitude_deg"),
        "altitude_m": intent.get("altitude_m", intent.get("flight_altitude_m")),
        "vehicle": vehicle.to_dict() if hasattr(vehicle, "to_dict") else vehicle,
    }
