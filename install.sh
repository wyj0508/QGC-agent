#!/usr/bin/env bash
# 把 QGC-Agent 安装为当前用户的桌面软件（无需 root）。
#   - 程序        ~/.local/share/qgc-agent
#   - 命令        ~/.local/bin/qgc-agent, qgc-agent-mcp, qgc-agent-cleanup
#   - 应用菜单    QGC-Agent（双向中继与无人机控制 Agent）
# 卸载：./uninstall.sh
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
INSTALL_PREFIX="${QGC_AGENT_INSTALL_PREFIX:-$HOME/.local}"
APP_DIR="$INSTALL_PREFIX/share/qgc-agent"
BIN_DIR="$INSTALL_PREFIX/bin"
APPS_DIR="$INSTALL_PREFIX/share/applications"
ICON_DIR="$INSTALL_PREFIX/share/icons/hicolor/scalable/apps"

echo "==> 检查依赖"
python3 - <<'PY'
import sys
missing = []
try:
    import PyQt5  # noqa: F401
except Exception:
    missing.append("PyQt5（sudo apt install python3-pyqt5）")
try:
    import pymavlink  # noqa: F401
except Exception:
    missing.append("pymavlink（pip install pymavlink）")
if missing:
    print("缺少依赖：")
    for m in missing:
        print("  -", m)
    sys.exit(1)
print("  Python 依赖正常")
PY
command -v nft >/dev/null || echo "  [警告] 未找到 nft，透明链路无法工作"
command -v pkexec >/dev/null || echo "  [警告] 未找到 pkexec，可能无法申请系统授权"
if ! ldconfig -p 2>/dev/null | grep libnetfilter_queue >/dev/null; then
    if [ -e "$SRC/.vendor/lib/libnetfilter_queue.so.1" ]; then
        echo "  [提示] 使用项目内 .vendor/lib 的 NFQUEUE 库（本地验证路径）"
    else
        echo "  [警告] 未找到 libnetfilter_queue；安装 libnetfilter-queue1 或运行 tools/fetch_nfqueue_lib.sh"
    fi
fi

echo "==> 安装程序到 $APP_DIR"
rm -rf "$APP_DIR"
mkdir -p "$APP_DIR"
cp -r "$SRC/qgc_agent" "$APP_DIR/"
cp -r "$SRC/tools" "$APP_DIR/"
cp -r "$SRC/third_party" "$APP_DIR/"
if [ -d "$SRC/.vendor/lib" ]; then
    mkdir -p "$APP_DIR/.vendor"
    cp -a "$SRC/.vendor/lib" "$APP_DIR/.vendor/"
fi
cp -r "$SRC/examples" "$APP_DIR/" 2>/dev/null || true
cp -r "$SRC/docs" "$APP_DIR/" 2>/dev/null || true
cp "$SRC/README.md" "$APP_DIR/" 2>/dev/null || true
cp "$SRC/requirements.txt" "$APP_DIR/" 2>/dev/null || true
find "$APP_DIR" -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
chmod +x "$APP_DIR/tools/"*.sh 2>/dev/null || true

echo "==> 写入启动命令 $BIN_DIR/qgc-agent"
mkdir -p "$BIN_DIR"
cat > "$BIN_DIR/qgc-agent" <<'WRAPPER'
#!/usr/bin/env bash
set -euo pipefail
APP_DIR="${QGC_AGENT_HOME:-$HOME/.local/share/qgc-agent}"
QT_PLUGINS="$(python3 - <<'PY' 2>/dev/null || true
from PyQt5.QtCore import QLibraryInfo
print(QLibraryInfo.location(QLibraryInfo.PluginsPath))
PY
)"
if [ -n "${QT_PLUGINS}" ] && [ -d "${QT_PLUGINS}/platforms" ]; then
    export QT_QPA_PLATFORM_PLUGIN_PATH="${QT_QPA_PLATFORM_PLUGIN_PATH:-${QT_PLUGINS}/platforms}"
    export QT_PLUGIN_PATH="${QT_PLUGIN_PATH:-${QT_PLUGINS}}"
fi
if [ -d "$APP_DIR/.vendor/lib" ]; then
    export LD_LIBRARY_PATH="$APP_DIR/.vendor/lib:${LD_LIBRARY_PATH:-}"
fi
cd "$APP_DIR"
exec python3 -m qgc_agent "$@"
WRAPPER
chmod +x "$BIN_DIR/qgc-agent"

cat > "$BIN_DIR/qgc-agent-mcp" <<'WRAPPER'
#!/usr/bin/env bash
set -euo pipefail
APP_DIR="${QGC_AGENT_HOME:-$HOME/.local/share/qgc-agent}"
if [ -d "$APP_DIR/.vendor/lib" ]; then
    export LD_LIBRARY_PATH="$APP_DIR/.vendor/lib:${LD_LIBRARY_PATH:-}"
fi
cd "$APP_DIR"
exec python3 -m qgc_agent mcp "$@"
WRAPPER
chmod +x "$BIN_DIR/qgc-agent-mcp"

cat > "$BIN_DIR/qgc-agent-cleanup" <<'WRAPPER'
#!/usr/bin/env bash
set -uo pipefail
APP_DIR="${QGC_AGENT_HOME:-$HOME/.local/share/qgc-agent}"
if bash "$APP_DIR/tools/cleanup_rules.sh"; then
    rc=0
else
    rc=$?
fi
if [ "$rc" -eq 0 ]; then
    msg="已清理 QGC-Agent 残留规则"
else
    msg="清理失败：实例仍在运行、授权被取消或规则未清理；请查看终端"
fi
command -v notify-send >/dev/null && notify-send "QGC-Agent" "$msg" || echo "$msg"
WRAPPER
chmod +x "$BIN_DIR/qgc-agent-cleanup"

echo "==> 安装图标与应用菜单入口"
mkdir -p "$ICON_DIR" "$APPS_DIR"
cp "$SRC/qgc_agent/assets/qgc-agent.svg" "$ICON_DIR/qgc-agent.svg"

# 只保留一个 QGC-Agent 菜单项；清理功能仍可通过 qgc-agent-cleanup 命令使用。
rm -f "$APPS_DIR/qgc-agent.desktop" "$APPS_DIR/qgc-agent-cleanup.desktop"
cat > "$APPS_DIR/qgc-agent-app.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Version=1.0
Name=QGC-Agent
Name[zh_CN]=QGC-Agent 无人机控制
GenericName=UAV Relay and Control Agent
Comment=PX4/QGC 双向 MAVLink 中继、遥测与复杂运动控制 Agent
Comment[zh_CN]=保持 PX4/QGC 原端口，提供双向中继、遥测、复杂运动控制、Skill/MCP 与 AI 对话
Exec=$SRC/run.sh
Icon=$ICON_DIR/qgc-agent.svg
Terminal=false
Categories=Utility;
Keywords=qgc;qgroundcontrol;px4;mavlink;drone;uav;agent;
StartupNotify=true
StartupWMClass=QGC-Agent
DESKTOP
chmod +x "$APPS_DIR/qgc-agent-app.desktop"

DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || true)"
if [ "${QGC_AGENT_SKIP_DESKTOP:-0}" != 1 ] && [ -n "${DESKTOP_DIR}" ] && [ -d "${DESKTOP_DIR}" ]; then
    cp "$APPS_DIR/qgc-agent-app.desktop" "${DESKTOP_DIR}/QGC-Agent.desktop"
    chmod +x "${DESKTOP_DIR}/QGC-Agent.desktop"
    gio set "${DESKTOP_DIR}/QGC-Agent.desktop" metadata::trusted true >/dev/null 2>&1 || true
    echo "  - 桌面图标：${DESKTOP_DIR}/QGC-Agent.desktop"
fi
update-desktop-database "$APPS_DIR" >/dev/null 2>&1 || true
gtk-update-icon-cache -f -t "$INSTALL_PREFIX/share/icons/hicolor" >/dev/null 2>&1 || true

echo
echo "安装完成 ✅"
echo "  - 应用菜单搜索 “QGC-Agent”"
echo "  - GUI：qgc-agent    无界面：qgc-agent --headless    MCP：qgc-agent-mcp"
echo "  - 卸载：$SRC/uninstall.sh"
