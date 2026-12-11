"""nftables 透明链路规则与端点候选发现。

正式后端使用 **filter hook + NFQUEUE**，在原地观察/放行报文：
- QGC→PX4 仅在 OUTPUT 入队；
- PX4→QGC 仅在 INPUT 入队；
- Agent 注入包带专用 skb mark，在两条链首先 ACCEPT，避免递归；
- 规则只匹配配置文件里明确列出的地址/端口组合，不按单个端口误伤无关流量。

不修改 PX4/QGC 的地址、端口或连接配置；不新增对外 MAVLink 端口。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from qgc_agent.config import LinkConfig
from qgc_agent.platform_link.nfqueue import libnetfilter_queue_path

TABLE = "qgcagent"
LEGACY_SEED_TABLE = "qgcagent_seed"
_PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _helper_path() -> Optional[str]:
    path = _PROJECT_ROOT / "tools" / "privileged_apply.sh"
    return str(path) if path.is_file() else None


# --------------------------------------------------------------------------- 规则
def _ipv4_list(addresses: List[str]) -> str:
    return " ".join(addresses)


def build_rules(link: LinkConfig) -> str:
    """生成接管链路的最小 filter hook 规则。"""
    link.validate()
    mark = int(link.injection_mark)
    down = []
    for qgc in link.qgc_addresses:
        for px4 in link.px4_addresses:
            down.append(
                f"        ip saddr {qgc} ip daddr {px4} "
                f"udp sport {int(link.qgc_port)} udp dport {int(link.px4_port)} "
                f"counter queue num {int(link.queue_num)} bypass"
            )
    up = []
    for px4 in link.px4_addresses:
        for qgc in link.qgc_addresses:
            up.append(
                f"        ip saddr {px4} ip daddr {qgc} "
                f"udp sport {int(link.px4_port)} udp dport {int(link.qgc_port)} "
                f"counter queue num {int(link.input_queue_num)} bypass"
            )

    return (
        f"table ip {TABLE}\n"
        f"delete table ip {TABLE}\n"
        f"table ip {TABLE} {{\n"
        "    chain output {\n"
        "        type filter hook output priority 0; policy accept;\n"
        f"        meta mark {mark} accept\n"
        + "\n".join(down) + "\n"
        "    }\n"
        "    chain input {\n"
        "        type filter hook input priority 0; policy accept;\n"
        f"        meta mark {mark} accept\n"
        + "\n".join(up) + "\n"
        "    }\n"
        "}\n"
    )


# --------------------------------------------------------------------------- 执行
class NetCtl:
    """Low-level root-only rule operations; production ownership is in link_helper.

    No user-provided nft script is ever passed through pkexec. nft batches are atomic.
    A failed transaction must never delete an existing table owned by someone else.
    """

    def __init__(self, link: LinkConfig, on_log=None) -> None:
        self.link = link
        self.on_log = on_log or (lambda level, text: None)
        self._owned = False

    def rules_text(self) -> str:
        return build_rules(self.link)

    @staticmethod
    def _nft_binary() -> str:
        return shutil.which("nft") or "/usr/sbin/nft"

    def _run_nft_file(self, text: str) -> subprocess.CompletedProcess:
        if os.geteuid() != 0:
            return subprocess.CompletedProcess([], 77, "", "规则仅由固定特权 link_helper 安装")
        try:
            return subprocess.run([self._nft_binary(), "-f", "-"], input=text,
                                  capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return subprocess.CompletedProcess([], 1, "", str(exc))

    def apply(self) -> Tuple[bool, str]:
        self.link.validate()
        current = self._list_table()
        if current.returncode == 0:
            return False, "qgcagent 表已存在；先停止已有实例或使用清理入口"
        # Do not treat a permissions/tool error as a missing table.
        if "No such file" not in current.stderr and "does not exist" not in current.stderr:
            return False, current.stderr.strip() or "无法检查已有规则"
        result = self._run_nft_file(self.rules_text())
        if result.returncode != 0:
            return False, (result.stderr or result.stdout).strip()
        self._owned = True
        ok, detail = self.installed()
        if not ok:
            self.remove()
            return False, "规则安装后检查失败：" + detail
        return True, ""

    def remove(self) -> Tuple[bool, str]:
        """Explicit cleanup; production caller must hold the namespace owner lock."""
        script = (f"table ip {TABLE}\ndelete table ip {TABLE}\n"
                  f"table ip {LEGACY_SEED_TABLE}\ndelete table ip {LEGACY_SEED_TABLE}\n")
        result = self._run_nft_file(script)
        if result.returncode != 0:
            return False, (result.stderr or result.stdout).strip()
        self._owned = False
        return True, ""

    def _list_table(self) -> subprocess.CompletedProcess:
        try:
            return subprocess.run([self._nft_binary(), "list", "table", "ip", TABLE],
                                  capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return subprocess.CompletedProcess([], 1, "", str(exc))

    def installed(self) -> Tuple[bool, str]:
        result = self._list_table()
        return result.returncode == 0, result.stderr.strip()

    def list_rules(self) -> str:
        result = self._list_table()
        return result.stdout if result.returncode == 0 else result.stderr.strip()

    def cleanup(self) -> Tuple[bool, str]:
        """Invoke fixed helper with locking, including from an unprivileged UI."""
        import sys
        import json
        from qgc_agent.platform_link.link_helper import helper_pythonpath
        argv = [sys.executable, "-B", "-m", "qgc_agent.link_helper", "--cleanup",
                "--link-json", json.dumps(self.link.to_dict())]
        if os.geteuid() != 0:
            pkexec = shutil.which("pkexec")
            env_bin = shutil.which("env") or "/usr/bin/env"
            if not pkexec:
                return False, "找不到 pkexec"
            argv = [pkexec, env_bin, f"PYTHONPATH={helper_pythonpath()}"] + argv
        try:
            result = subprocess.run(argv, cwd=_PROJECT_ROOT,
                                    capture_output=True, text=True, timeout=180)
            return result.returncode == 0, (result.stderr or result.stdout).strip()
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, str(exc)


# --------------------------------------------------------------------------- 环境诊断
def environment_diagnostics() -> Dict[str, object]:
    """检查正式后端所需的环境，不修改系统。"""
    lib = libnetfilter_queue_path()
    nft = shutil.which("nft")
    return {
        "nft": nft,
        "nft_available": bool(nft),
        "nfqueue_lib": lib,
        "nfqueue_available": bool(lib),
        "pkexec": shutil.which("pkexec"),
        "is_root": os.geteuid() == 0,
        "details": (
            "NFQUEUE 库可用" if lib
            else "缺少 libnetfilter_queue；安装 libnetfilter-queue1 或运行 tools/fetch_nfqueue_lib.sh"
        ),
    }


# --------------------------------------------------------------------------- 候选发现
def _run(argv: List[str], timeout: float = 5.0) -> str:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def local_ipv4_addresses() -> List[str]:
    """返回本机 IPv4 地址（通配绑定展开用）。"""
    addresses: List[str] = []
    out = _run(["ip", "-o", "-4", "addr", "show"])
    for line in out.splitlines():
        match = re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+)", line)
        if match:
            addresses.append(match.group(1))
    for fallback in ("127.0.0.1",):
        if fallback not in addresses:
            addresses.append(fallback)
    return addresses


def _udp_listeners() -> List[Dict[str, object]]:
    # Include both unconnected listeners and connected UDP sockets. `ss -lunp`
    # omits the latter, even though those sockets can be the active QGC/PX4
    # endpoints we need to show as candidates.
    out = _run(["ss", "-u4anp"])
    listeners: List[Dict[str, object]] = []
    for line in out.splitlines():
        match_addr = re.match(
            r"^(UNCONN|ESTAB|CONNECTED)\s+\d+\s+\d+\s+(\S+):(\d+)\s+\S+",
            line,
        )
        if not match_addr:
            continue
        match_proc = re.search(r'users:\(\("([^"]+)"', line)
        state, address, port_text = match_addr.groups()
        port = int(port_text)
        process = match_proc.group(1) if match_proc else "unknown"
        listeners.append({
            "address": address,
            "port": port,
            "process": process,
            "state": state,
        })
    return listeners


def detect_candidates() -> List[Dict[str, object]]:
    """返回端口/进程候选及可信度；不会自动决定控制目标。"""
    candidates: List[Dict[str, object]] = []
    for item in _udp_listeners():
        name = str(item["process"]).lower()
        if "px4" in name:
            role, confidence = "px4", "high"
        elif "qground" in name:
            role, confidence = "qgc", "high"
        else:
            continue
        candidates.append(
            {
                "role": role,
                "address": item["address"],
                "port": item["port"],
                "process": item["process"],
                "confidence": confidence,
                "evidence": f"ss -u4anp {item['state']} 项",
            }
        )
    return candidates


def detect_px4_gcs_port() -> Optional[int]:
    """兼容旧接口：仅作为候选提示，不应用来直接选定控制目标。"""
    ports = sorted(
        {int(item["port"]) for item in detect_candidates() if item["role"] == "px4"}
    )
    return max(ports) if ports else None


def detect_qgc_port() -> Optional[int]:
    ports = sorted(
        {int(item["port"]) for item in detect_candidates() if item["role"] == "qgc"}
    )
    return max(ports) if ports else None


# 兼容旧类型别名
@dataclass
class LegacyNetCtlSpec:
    px4_ip: str
    px4_port: int
    relay_port: int
    upstream_port: int
    qgc_port: int = 14550
