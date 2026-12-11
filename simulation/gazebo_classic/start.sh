#!/usr/bin/env bash
set -euo pipefail

# 每项设为 0 或 1，也可通过同名环境变量覆盖。
: "${IMU:=1}"
: "${LIDAR_3D:=1}"
: "${GROUND_RANGE:=1}"
: "${DEPTH_CAMERA:=1}"
: "${FRONT_RGB:=1}"
: "${DOWN_RGB:=1}"
: "${GPS:=1}"
: "${HEADLESS:=0}"
export IMU LIDAR_3D GROUND_RANGE DEPTH_CAMERA FRONT_RGB DOWN_RGB GPS HEADLESS

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
: "${PX4_DIR:=$HOME/px4/PX4-Autopilot-1.14.4}"
: "${PX4_BUILD:=$PX4_DIR/build/px4_sitl_default}"
: "${GAZEBO_MASTER_URI:=http://127.0.0.1:11346}"
export GAZEBO_MASTER_URI
export GAZEBO_IP="${GAZEBO_IP:-127.0.0.1}"
export GAZEBO_MODEL_DATABASE_URI=""

usage() {
    printf '%s\n' '用法： [传感器=0/1 ...] ./start.sh [--generate-only|--help]' \
        '开关：IMU LIDAR_3D GROUND_RANGE DEPTH_CAMERA FRONT_RGB DOWN_RGB GPS HEADLESS' \
        '路径覆盖：PX4_DIR PX4_BUILD GAZEBO_MASTER_URI'
}
case "${1:-}" in
    --help|-h) usage; exit 0 ;;
    --generate-only|"") ;;
    *) usage >&2; exit 2 ;;
esac
if (( $# > 1 )); then
    usage >&2
    exit 2
fi

for name in IMU LIDAR_3D GROUND_RANGE DEPTH_CAMERA FRONT_RGB DOWN_RGB GPS HEADLESS; do
    if [[ "${!name}" != 0 && "${!name}" != 1 ]]; then
        printf '%s 只接受 0 或 1。\n' "$name" >&2
        exit 2
    fi
done

models="$PX4_DIR/Tools/simulation/gazebo-classic/sitl_gazebo-classic/models"
plugin_dir="$PX4_BUILD/build_gazebo-classic"
iris="$models/iris/iris.sdf"
if [[ ! -r "$iris" ]]; then
    printf '找不到 %s。请先在 PX4 源码中运行 make px4_sitl gazebo-classic_iris 完成构建。\n' "$iris" >&2
    exit 1
fi

if [[ "${1:-}" != --generate-only ]]; then
    for program in gzserver python3; do
        command -v "$program" >/dev/null || { printf '缺少 %s。\n' "$program" >&2; exit 1; }
    done
    if [[ ! -x "$PX4_BUILD/bin/px4" || ! -d "$PX4_BUILD/etc" || ! -r "$plugin_dir/libgazebo_mavlink_interface.so" ]]; then
        printf 'PX4 SITL 或 Gazebo Classic 插件未构建。请检查 %s。\n' "$PX4_BUILD" >&2
        exit 1
    fi
    if [[ -z "${DISPLAY:-}" ]]; then
        export HEADLESS=1
        if [[ "$FRONT_RGB" == 1 || "$DOWN_RGB" == 1 || "$DEPTH_CAMERA" == 1 ]]; then
            command -v xvfb-run >/dev/null || { printf '启用相机时需要 DISPLAY 或 xvfb-run。\n' >&2; exit 1; }
            exec xvfb-run -a bash "$here/start.sh"
        fi
    fi
fi

run_dir="$(mktemp -d "${TMPDIR:-/tmp}/qgc-gazebo-classic.XXXXXX")"
world="$run_dir/sensor_lab.world"
python3 "$here/models/generate_world.py" "$iris" "$here/worlds/sensor_lab.world" "$world"
cp "$here/mission_profile.json" "$run_dir/mission_profile.json"
printf '生成的场景和日志目录：%s\n' "$run_dir"
[[ "${1:-}" != --generate-only ]] || exit 0

export GAZEBO_MODEL_PATH="$models${GAZEBO_MODEL_PATH:+:$GAZEBO_MODEL_PATH}"
export GAZEBO_PLUGIN_PATH="$plugin_dir${GAZEBO_PLUGIN_PATH:+:$GAZEBO_PLUGIN_PATH}"
export LD_LIBRARY_PATH="$plugin_dir${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
if [[ "$DEPTH_CAMERA" == 1 || "$FRONT_RGB" == 1 || "$DOWN_RGB" == 1 ]]; then
    printf '正在构建相机插件，进度见 %s/plugin-build.log。\n' "$run_dir"
    cmake -S "$here/plugins" -B "$run_dir/plugins" >"$run_dir/plugin-build.log" 2>&1 &&
        cmake --build "$run_dir/plugins" --parallel 2 >>"$run_dir/plugin-build.log" 2>&1 || {
        cat "$run_dir/plugin-build.log" >&2
        printf '相机插件构建失败。需要 CMake、编译器及 Gazebo Classic 开发包。\n' >&2
        exit 1
    }
    export GAZEBO_PLUGIN_PATH="$run_dir/plugins:$GAZEBO_PLUGIN_PATH"
fi

export PX4_SIM_MODEL=gazebo-classic_iris
export PX4_SIM_WORLD=sensor_lab
export PX4_SIM_HOST_ADDR="${PX4_SIM_HOST_ADDR:-127.0.0.1}"

gz_pid=""
px4_pid=""
gui_pid=""
cleanup() {
    local pid
    for pid in "$gui_pid" "$px4_pid" "$gz_pid"; do
        if [[ -n "$pid" ]]; then
            kill -TERM "$pid" 2>/dev/null || true
        fi
    done
    for pid in "$gui_pid" "$px4_pid" "$gz_pid"; do
        if [[ -n "$pid" ]]; then
            wait "$pid" 2>/dev/null || true
        fi
    done
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

gzserver "$world" >"$run_dir/gzserver.log" 2>&1 &
gz_pid=$!
mkdir -p "$run_dir/rootfs"
(
    cd "$run_dir/rootfs"
    exec "$PX4_BUILD/bin/px4" -d "$PX4_BUILD/etc"
) >"$run_dir/px4.log" 2>&1 &
px4_pid=$!
if [[ "$PX4_SIM_HOST_ADDR" == 127.0.0.1 ]]; then
    printf '%s\n%s\n' "$GAZEBO_MASTER_URI" "$px4_pid" >"$run_dir/lidar.session"
fi

if [[ "$HEADLESS" == 0 ]]; then
    command -v gzclient >/dev/null || { printf '缺少 gzclient，请使用 HEADLESS=1。\n' >&2; exit 1; }
    (
        # A system-wide qt.conf can redirect the client's default plugin search path.
        if qt_plugins=$(qmake -qt=5 -query QT_INSTALL_PLUGINS 2>/dev/null) &&
            [[ -r "$qt_plugins/platforms/libqxcb.so" ]]; then
            export QT_PLUGIN_PATH="$qt_plugins${QT_PLUGIN_PATH:+:$QT_PLUGIN_PATH}"
        fi
        exec gzclient
    ) >"$run_dir/gzclient.log" 2>&1 &
    gui_pid=$!
fi

printf 'Gazebo Transport Master：%s（供 gzclient 和 gz topic 使用）\n' "${GAZEBO_MASTER_URI#http://}"
printf '本机 QGC 遥测默认使用 UDP 14550。退出时按 Ctrl+C。\n'

finished_pid=""
status=0
wait -n -p finished_pid "$gz_pid" "$px4_pid" || status=$?
case "${finished_pid:-}" in
    "$gz_pid") log=gzserver.log ;;
    "$px4_pid") log=px4.log ;;
    *) printf '仿真进程已退出，详情见 %s。\n' "$run_dir" >&2; exit "$status" ;;
esac
printf '%s 对应进程已退出（状态 %s）。日志：%s/%s\n' "$log" "$status" "$run_dir" "$log" >&2
tail -n 15 "$run_dir/$log" >&2
exit "$status"
