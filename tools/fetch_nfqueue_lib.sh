#!/usr/bin/env bash
# 无 root 时把发行版的 libnetfilter_queue 解包到项目 .vendor/lib，仅用于本地验证。
# 正式部署仍建议安装系统依赖：
#   Debian/Ubuntu: sudo apt install libnetfilter-queue1
#
# 本脚本不安装任何系统包、不修改 ldconfig；只下载 .deb 并解包到项目目录。
set -euo pipefail

SRC="$(cd "$(dirname "$0")/.." && pwd)"
DEST="$SRC/.vendor/lib"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

mkdir -p "$DEST"
if ls "$DEST"/libnetfilter_queue.so.1 >/dev/null 2>&1; then
    echo "已存在：$DEST/libnetfilter_queue.so.1"
    exit 0
fi

command -v apt-get >/dev/null || { echo "需要 apt-get 或者手工安装 libnetfilter-queue1" >&2; exit 1; }
command -v dpkg-deb >/dev/null || { echo "需要 dpkg-deb" >&2; exit 1; }

cd "$TMP"
apt-get download libnetfilter-queue1 >/dev/null
DEB="$(ls libnetfilter-queue1_*.deb | head -1)"
dpkg-deb -x "$DEB" extract
find extract -name 'libnetfilter_queue.so.1*' -exec cp -a {} "$DEST/" \;

ls -l "$DEST"
echo "完成：NFQUEUE 库已解包到 $DEST（仅供本地验证；正式部署请安装系统包）"
