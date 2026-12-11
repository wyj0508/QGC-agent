#!/usr/bin/env bash
# 卸载 QGC-Agent 的桌面安装（保留源码目录）。
set -euo pipefail

INSTALL_PREFIX="${QGC_AGENT_INSTALL_PREFIX:-$HOME/.local}"
APP_DIR="$INSTALL_PREFIX/share/qgc-agent"
BIN_DIR="$INSTALL_PREFIX/bin"
APPS_DIR="$INSTALL_PREFIX/share/applications"
ICON_DIR="$INSTALL_PREFIX/share/icons/hicolor/scalable/apps"

echo "==> 清理可能残留的 nftables 规则"
if [ -f "$APP_DIR/tools/cleanup_rules.sh" ]; then
    # Abort rather than deleting the recovery helper while a live link owns rules.
    bash "$APP_DIR/tools/cleanup_rules.sh"
fi

rm -rf "$APP_DIR"
rm -f "$BIN_DIR/qgc-agent" "$BIN_DIR/qgc-agent-mcp" "$BIN_DIR/qgc-agent-cleanup"
rm -f "$APPS_DIR/qgc-agent.desktop" "$APPS_DIR/qgc-agent-cleanup.desktop" \
      "$APPS_DIR/qgc-agent-app.desktop"
rm -f "$ICON_DIR/qgc-agent.svg"

DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || true)"
if [ "${QGC_AGENT_SKIP_DESKTOP:-0}" != 1 ] && [ -n "${DESKTOP_DIR}" ] && [ -d "${DESKTOP_DIR}" ]; then
    rm -f "${DESKTOP_DIR}/qgc-agent.desktop" "${DESKTOP_DIR}/QGC-Agent.desktop"
fi

update-desktop-database "$APPS_DIR" >/dev/null 2>&1 || true
gtk-update-icon-cache -f -t "$INSTALL_PREFIX/share/icons/hicolor" >/dev/null 2>&1 || true

echo "已卸载 ✅"
