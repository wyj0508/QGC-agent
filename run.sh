#!/usr/bin/env bash
# 启动 QGC-Agent 图形界面
set -euo pipefail
cd "$(dirname "$0")"

# 某些系统的 PyQt5 没有把编译期插件路径带进来，导致
#   qt.qpa.plugin: Could not find the Qt platform plugin "xcb" in ""
# 这里自动探测 Qt 插件目录并显式导出。
QT_PLUGINS="$(python3 - <<'PY' 2>/dev/null || true
from PyQt5.QtCore import QLibraryInfo
print(QLibraryInfo.location(QLibraryInfo.PluginsPath))
PY
)"
if [ -n "${QT_PLUGINS}" ] && [ -d "${QT_PLUGINS}/platforms" ]; then
    export QT_QPA_PLATFORM_PLUGIN_PATH="${QT_QPA_PLATFORM_PLUGIN_PATH:-${QT_PLUGINS}/platforms}"
    export QT_PLUGIN_PATH="${QT_PLUGIN_PATH:-${QT_PLUGINS}}"
fi

exec python3 -m qgc_agent "$@"
