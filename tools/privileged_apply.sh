#!/usr/bin/env bash
# Fixed cleanup entry. Arbitrary nft scripts are intentionally not accepted.
# Normal startup invokes python -m qgc_agent.link_helper over authenticated local IPC.
set -euo pipefail
project_dir="$(cd "$(dirname "$0")/.." && pwd)"
cd "$project_dir"
export PYTHONPATH="${project_dir}:${PYTHONPATH:-}"
case "${1:-}" in
remove|cleanup)
    shift
    exec python3 -B -m qgc_agent.link_helper --cleanup "$@"
    ;;
*)
    echo '仅支持 remove/cleanup；正常启动由固定 link_helper 生成并管理规则' >&2
    exit 64
    ;;
esac
