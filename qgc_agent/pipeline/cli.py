"""Runtime IPC pipeline command."""

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from .registry import DEFAULT_REGISTRY
from .runner import compile_pipeline, run_pipeline


def main(argv):
    parser = argparse.ArgumentParser(prog="python -m qgc_agent pipeline")
    parser.add_argument("config", nargs="?", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--list", action="store_true")
    mode.add_argument("--plan", action="store_true")
    parser.add_argument("--socket", help="Runtime IPC socket 路径")
    args = parser.parse_args(argv)
    try:
        if args.list:
            result = {key: {**asdict(value), "providers": DEFAULT_REGISTRY.choices(key)}
                      for key, value in DEFAULT_REGISTRY.modules.items()}
        else:
            if args.config is None:
                parser.error("需要流程 JSON 或 --list")
            spec = json.loads(args.config.read_text(encoding="utf-8"))
            if args.plan:
                _, steps = compile_pipeline(spec)
                result = [{"id": step.id, "module": step.module,
                           "dependencies": list(step.dependencies),
                           "when": {"step": step.when.step, "is": step.when.state} if step.when else None,
                           "provider": step.provider,
                           "ready": step.provider in DEFAULT_REGISTRY.choices(step.module)} for step in steps]
            else:
                def runtime_call(method, arguments):
                    from ..interfaces.ipc import RuntimeClient
                    return RuntimeClient(socket_path=args.socket).call(method, arguments)

                result = run_pipeline(spec, runtime_call)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, OSError) as exc:
        print(f"流程失败：{exc}", file=sys.stderr)
        return 1
    return 0
