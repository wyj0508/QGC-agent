"""仿真进程管理：从界面启动/停止 PX4 SITL + Gazebo 脚本。

脚本（例如 PX4 的 start_gazebo.sh）会 `exec make px4_sitl gazebo-classic`，
派生出 make / cmake / px4 / gzserver / gzclient 一整棵进程树。
因此这里用 start_new_session=True 把子进程放进独立进程组，
停止时对**整个进程组**发 SIGINT，避免只杀掉 bash 而把 Gazebo 留在后台。
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from typing import Callable, Optional

LogFn = Callable[[str, str], None]
StateFn = Callable[[bool, str], None]


class Simulation:
    def __init__(self, on_log: LogFn, on_state: StateFn) -> None:
        self.on_log = on_log
        self.on_state = on_state
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()

    @property
    def running(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    # ------------------------------------------------------------------ 启动
    def start(self, script_path: str) -> bool:
        with self._lock:
            if self.running:
                self.on_log("warn", "仿真已经在运行中。")
                return False
            script_path = os.path.expanduser(script_path.strip())
            if not os.path.isfile(script_path):
                self.on_log("error", f"找不到仿真脚本：{script_path}")
                return False

            env = os.environ.copy()
            try:
                self._proc = subprocess.Popen(
                    ["bash", script_path],
                    cwd=os.path.dirname(os.path.abspath(script_path)) or None,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    text=True,
                    bufsize=1,
                    start_new_session=True,   # 独立进程组，便于整组停止
                    env=env,
                )
            except OSError as exc:
                self.on_log("error", f"启动仿真失败：{exc}")
                return False

            proc = self._proc
            self.on_log("ok", f"仿真启动中：{script_path}")
            self.on_state(True, "仿真启动中…")
            threading.Thread(
                target=self._pump, args=(proc,), name="qgc-sim", daemon=True
            ).start()
            return True

    # ------------------------------------------------------------------ 输出泵
    def _pump(self, proc: subprocess.Popen) -> None:
        buffer: list[str] = []
        last_flush = time.time()
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                buffer.append(line.rstrip("\n"))
                now = time.time()
                if now - last_flush >= 0.1 or len(buffer) >= 40:
                    self.on_log("sim", "\n".join(buffer))
                    buffer.clear()
                    last_flush = now
        except Exception as exc:  # noqa: BLE001
            self.on_log("warn", f"读取仿真输出出错：{exc}")
        finally:
            if buffer:
                self.on_log("sim", "\n".join(buffer))
            rc = proc.wait()
            with self._lock:
                if self._proc is proc:
                    self._proc = None
            self.on_state(False, f"仿真已退出（返回码 {rc}）")

    # ------------------------------------------------------------------ 停止
    def stop(self, grace: float = 6.0) -> None:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            self.on_state(False, "仿真未运行")
            return

        self.on_log("info", "正在停止仿真（向整个进程组发送 SIGINT）…")
        self._signal_group(proc, signal.SIGINT)

        deadline = time.time() + grace
        while time.time() < deadline and proc.poll() is None:
            time.sleep(0.1)

        if proc.poll() is None:
            self.on_log("warn", "仿真未按时退出，发送 SIGTERM…")
            self._signal_group(proc, signal.SIGTERM)
            time.sleep(2.0)

        if proc.poll() is None:
            self.on_log("warn", "强制结束仿真进程组（SIGKILL）")
            self._signal_group(proc, signal.SIGKILL)

    @staticmethod
    def _signal_group(proc: subprocess.Popen, sig: int) -> None:
        try:
            os.killpg(os.getpgid(proc.pid), sig)
        except ProcessLookupError:
            pass
        except PermissionError:
            try:
                proc.send_signal(sig)
            except ProcessLookupError:
                pass
