#!/usr/bin/env bash
# Refuse cleanup while a live helper owns the namespace lock.
set -euo pipefail
project_dir="$(cd "$(dirname "$0")/.." && pwd)"
cd "$project_dir"
if [ "$(id -u)" -eq 0 ]; then
    exec python3 -B -m qgc_agent.link_helper --cleanup "$@"
fi
# pkexec 会清空 PYTHONPATH；显式传递当前用户解释器的模块路径（含 pymavlink）。
pythonpath="$(python3 - <<'PY'
import os, sys
print(os.pathsep.join(p for p in sys.path if p and os.path.isdir(p)))
PY
)"
exec pkexec env PYTHONPATH="${project_dir}:${pythonpath}" \
    python3 -B -m qgc_agent.link_helper --cleanup "$@"
