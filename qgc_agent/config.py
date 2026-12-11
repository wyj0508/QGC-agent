"""配置服务：统一 GUI / CLI / MCP 的配置来源与迁移。

- 配置文件：``$XDG_CONFIG_HOME/qgc-agent/config.json``（缺省 ``~/.config``），0600。
- schema_version=2。
- 首次从旧 QSettings（QGC-Agent/qgc-agent）迁移时：
  * 保留端口、仿真脚本等；
  * **强制** demo.modify=false、demo.offset=0，绝不继承旧的“高度 +10 m”；
  * 写入一次迁移说明，之后只有用户显式打开演示开关才改变行为。
- 不保存 API 密钥，只保存 secret_ref（env:NAME 或 file:/path）。
"""

from __future__ import annotations

import copy
import json
import ipaddress
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional

SCHEMA_VERSION = 2


class ConfigError(ValueError):
    """配置内容不合法。"""


def _xdg_config_home() -> str:
    return os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")


def default_config_path() -> str:
    return os.path.join(_xdg_config_home(), "qgc-agent", "config.json")


def _valid_ipv4(value: str) -> bool:
    try:
        return isinstance(value, str) and str(ipaddress.IPv4Address(value)) == value
    except ipaddress.AddressValueError:
        return False


def _valid_port(value: Any) -> bool:
    if not isinstance(value, int) or isinstance(value, bool):
        return False
    try:
        port = int(value)
    except (TypeError, ValueError):
        return False
    return 1 <= port <= 65535


# --------------------------------------------------------------------------- LinkConfig
@dataclass
class LinkConfig:
    """一条被接管的 MAVLink UDP 链路。两端地址/端口均保持原值。"""

    link_id: str = "primary"
    px4_addresses: List[str] = field(default_factory=lambda: ["127.0.0.1"])
    px4_port: int = 18570
    qgc_addresses: List[str] = field(default_factory=lambda: ["127.0.0.1"])
    qgc_port: int = 14550
    queue_num: int = 110
    agent_sysid: int = 254
    agent_compid: int = 191
    injection_mark: int = 0x5151

    @property
    def input_queue_num(self) -> int:
        return self.queue_num + 1

    def validate(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", str(self.link_id)):
            raise ConfigError("link_id 只能包含字母、数字、_ . -，长度 1..32")
        if not self.px4_addresses or not self.qgc_addresses:
            raise ConfigError("PX4/QGC 地址列表不能为空")
        for addr in list(self.px4_addresses) + list(self.qgc_addresses):
            if not _valid_ipv4(addr):
                raise ConfigError(f"不是合法的 IPv4 地址：{addr!r}")
        for port in (self.px4_port, self.qgc_port):
            if not _valid_port(port):
                raise ConfigError(f"端口不合法：{port!r}")
        # 同机部署时两端地址通常都是 127.0.0.1，这是允许的；
        # 只有“地址+端口”完全相同的元组才会造成链路歧义。
        px4_tuples = {(addr, int(self.px4_port)) for addr in self.px4_addresses}
        qgc_tuples = {(addr, int(self.qgc_port)) for addr in self.qgc_addresses}
        if px4_tuples & qgc_tuples:
            raise ConfigError("PX4 与 QGC 的地址+端口不能相同")
        if not isinstance(self.queue_num, int) or isinstance(self.queue_num, bool) or not 1 <= self.queue_num <= 65534:
            raise ConfigError("queue_num 必须在 1..65534")
        if not isinstance(self.agent_sysid, int) or isinstance(self.agent_sysid, bool) or not 1 <= self.agent_sysid <= 255:
            raise ConfigError("agent_sysid 必须在 1..255")
        if not isinstance(self.agent_compid, int) or isinstance(self.agent_compid, bool) or not 1 <= self.agent_compid <= 255:
            raise ConfigError("agent_compid 必须在 1..255")
        # MAVLink 身份冲突：不能与已知飞控/QGC 完全相同（1/1 是常见飞控身份）
        if self.agent_sysid == 1 and self.agent_compid == 1:
            raise ConfigError("Agent 身份不能与常见飞控身份 1/1 相同")
        if not isinstance(self.injection_mark, int) or isinstance(self.injection_mark, bool) or not 1 <= self.injection_mark <= 0xFFFFFFFF:
            raise ConfigError("injection_mark 不合法")

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "LinkConfig":
        known = {k: data[k] for k in cls.__dataclass_fields__ if k in data}
        if "px4_addresses" in known and isinstance(known["px4_addresses"], str):
            known["px4_addresses"] = [known["px4_addresses"]]
        if "qgc_addresses" in known and isinstance(known["qgc_addresses"], str):
            known["qgc_addresses"] = [known["qgc_addresses"]]
        cfg = cls(**known)
        cfg.validate()
        return cfg


# --------------------------------------------------------------------------- API 配置
@dataclass
class ApiConfig:
    enabled: bool = False
    base_url: str = "https://api.openai.com/v1"
    model: str = "gpt-4o-mini"
    timeout_s: float = 30.0
    secret_ref: str = "env:QGC_AGENT_API_KEY"

    def validate(self) -> None:
        if not str(self.base_url).startswith(("http://", "https://")):
            raise ConfigError("API base_url 必须以 http:// 或 https:// 开头")
        if not str(self.model).strip():
            raise ConfigError("API model 不能为空")
        if not 1.0 <= float(self.timeout_s) <= 300.0:
            raise ConfigError("API timeout_s 必须在 1..300 秒")
        ref = str(self.secret_ref).strip()
        if ref and not (ref.startswith("env:") or ref.startswith("file:")):
            raise ConfigError("secret_ref 只支持 env:NAME 或 file:/path")

    def resolve_key(self) -> Optional[str]:
        ref = str(self.secret_ref).strip()
        if not ref:
            return None
        kind, _, target = ref.partition(":")
        if kind == "env":
            value = os.environ.get(target, "").strip()
            return value or None
        if kind == "file":
            path = os.path.expanduser(target)
            try:
                import stat
                st = os.stat(path)
                if st.st_uid != os.getuid() or st.st_mode & 0o077 or not stat.S_ISREG(st.st_mode):
                    return None
                with open(path, "r", encoding="utf-8") as fh:
                    value = fh.read().strip()
                return value or None
            except OSError:
                return None
        return None


# --------------------------------------------------------------------------- 控制限额
@dataclass
class ControlLimits:
    max_speed_mps: float = 3.0
    max_accel_mps2: float = 2.0
    max_duration_s: float = 30.0
    max_plan_duration_s: float = 60.0
    max_plan_steps: int = 20
    stale_control_s: float = 0.5
    heartbeat_stale_s: float = 3.0
    prestream_s: float = 1.2
    mode_timeout_s: float = 3.0
    send_hz: float = 20.0

    def validate(self) -> None:
        if not 0.1 <= self.max_speed_mps <= 3.0:
            raise ConfigError("max_speed_mps 必须在 0.1..3（helper上限）")
        if not 0.1 <= self.max_accel_mps2 <= 2.0:
            raise ConfigError("max_accel_mps2 必须在 0.1..2（helper上限）")
        if not 1.0 <= self.max_duration_s <= 30.0:
            raise ConfigError("max_duration_s 必须在 1..30")
        if not 1.0 <= self.max_plan_duration_s <= 60.0:
            raise ConfigError("max_plan_duration_s 必须在 1..60")
        if not 1 <= self.max_plan_steps <= 100:
            raise ConfigError("max_plan_steps 必须在 1..100")
        if not 0.05 <= self.stale_control_s <= 5.0:
            raise ConfigError("stale_control_s 必须在 0.05..5")
        if not 1 <= self.send_hz <= 100:
            raise ConfigError("send_hz 必须在 1..100")


@dataclass
class DemoConfig:
    """历史“高度 +10 m”演示。默认关闭；只有显式打开才生效。"""

    modify: bool = False
    offset: float = 0.0


@dataclass
class AppConfig:
    schema_version: int = SCHEMA_VERSION
    link: LinkConfig = field(default_factory=LinkConfig)
    demo: DemoConfig = field(default_factory=DemoConfig)
    api: ApiConfig = field(default_factory=ApiConfig)
    limits: ControlLimits = field(default_factory=ControlLimits)
    sim_script: str = "/home/wyj/px4/PX4-Autopilot-1.14.4/start_gazebo.sh"
    skills_root: str = "~/.local/share/qgc-agent-skills"
    mission_profile: str = ""
    capture_source_dir: str = ""
    capture_output_dir: str = "~/.local/share/qgc-agent/captures"
    verbose: bool = False
    backend: str = "nfqueue"
    migrated_from_qsettings: bool = False
    migration_message: str = ""

    def validate(self) -> None:
        self.link.validate()
        self.api.validate()
        self.limits.validate()
        if self.backend not in ("nfqueue", "udp"):
            raise ConfigError("backend 只能是 nfqueue 或 udp")
        if not (-500.0 <= float(self.demo.offset) <= 500.0):
            raise ConfigError("演示偏置超出范围")
        if self.demo.modify and not self.demo.offset:
            raise ConfigError("启用演示改写时偏置不能为 0（不修改请关闭）")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "link": self.link.to_dict(),
            "demo": asdict(self.demo),
            "api": asdict(self.api),
            "limits": asdict(self.limits),
            "sim_script": self.sim_script,
            "skills_root": self.skills_root,
            "mission_profile": self.mission_profile,
            "capture_source_dir": self.capture_source_dir,
            "capture_output_dir": self.capture_output_dir,
            "verbose": self.verbose,
            "backend": self.backend,
            "migrated_from_qsettings": self.migrated_from_qsettings,
            "migration_message": self.migration_message,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AppConfig":
        if not isinstance(data, dict):
            raise ConfigError("配置根节点必须是对象")
        link = LinkConfig.from_dict(data.get("link") or {})
        demo = DemoConfig(**(data.get("demo") or {}))
        api = ApiConfig(**(data.get("api") or {}))
        limits = ControlLimits(**(data.get("limits") or {}))
        cfg = cls(
            schema_version=int(data.get("schema_version", SCHEMA_VERSION)),
            link=link,
            demo=demo,
            api=api,
            limits=limits,
            sim_script=str(data.get("sim_script", cls.__dataclass_fields__["sim_script"].default)),
            skills_root=str(data.get("skills_root", cls.__dataclass_fields__["skills_root"].default)),
            mission_profile=str(data.get("mission_profile") or ""),
            capture_source_dir=str(data.get("capture_source_dir") or ""),
            capture_output_dir=str(data.get("capture_output_dir") or cls.__dataclass_fields__["capture_output_dir"].default),
            verbose=bool(data.get("verbose", False)),
            backend=str(data.get("backend", "nfqueue")),
            migrated_from_qsettings=bool(data.get("migrated_from_qsettings", False)),
            migration_message=str(data.get("migration_message", "")),
        )
        cfg.validate()
        return cfg


LegacyReader = Callable[[], Optional[Dict[str, Any]]]


def _default_legacy_reader() -> Optional[Dict[str, Any]]:
    """读取旧 QSettings（不需要 QApplication）。不存在则返回 None。"""
    try:
        from PyQt5.QtCore import QSettings
    except Exception:
        return None
    try:
        s = QSettings("QGC-Agent", "qgc-agent")
        keys = s.allKeys()
        if not keys:
            return None
        return {key: s.value(key) for key in keys}
    except Exception:
        return None


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).lower() in ("1", "true", "yes", "on")


class ConfigService:
    """配置加载、迁移、原子保存。"""

    def __init__(
        self,
        path: Optional[str] = None,
        legacy_reader: Optional[LegacyReader] = None,
    ) -> None:
        self.path = os.path.expanduser(path or default_config_path())
        self._legacy_reader = legacy_reader or _default_legacy_reader
        self._config: Optional[AppConfig] = None

    # ------------------------------------------------------------------ 读取
    def load(self) -> AppConfig:
        if self._config is not None:
            return copy.deepcopy(self._config)
        if os.path.isfile(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                cfg = AppConfig.from_dict(data)
                if self._migrate_skills_root(cfg):
                    self._config = cfg
                    self.save(cfg)
                else:
                    self._config = cfg
                return copy.deepcopy(cfg)
            except (OSError, json.JSONDecodeError, ConfigError, TypeError, ValueError) as exc:
                raise ConfigError(f"读取配置失败：{self.path}：{exc}") from exc

        cfg = self._migrate_legacy()
        cfg.validate()
        self._config = cfg
        self.save(cfg)
        return copy.deepcopy(cfg)

    @staticmethod
    def _migrate_skills_root(cfg: AppConfig) -> bool:
        """旧版把用户 Skill 放在安装目录内，升级/卸载会删除；迁移到独立目录。"""
        import shutil

        new_root = os.path.expanduser(AppConfig.__dataclass_fields__["skills_root"].default)
        current = os.path.expanduser(cfg.skills_root)
        if current != os.path.expanduser("~/.local/share/qgc-agent/skills"):
            return False
        cfg.skills_root = new_root
        if os.path.isdir(current):
            try:
                os.makedirs(new_root, mode=0o700, exist_ok=True)
                shutil.copytree(current, new_root, dirs_exist_ok=True)
            except OSError:
                pass
        return True

    def _migrate_legacy(self) -> AppConfig:
        cfg = AppConfig()
        legacy = None
        try:
            legacy = self._legacy_reader()
        except Exception:
            legacy = None
        if not legacy:
            cfg.migration_message = "新建配置：演示高度改写默认关闭，端口为 127.0.0.1:18570 / 14550。"
            cfg.migrated_from_qsettings = True
            return cfg

        cfg.link.px4_addresses = [str(legacy.get("px4/ip", "127.0.0.1"))]
        cfg.link.px4_port = _as_int(legacy.get("px4/port"), 18570)
        cfg.link.qgc_port = _as_int(legacy.get("qgc/port"), 14550)
        cfg.sim_script = str(legacy.get("sim/script", cfg.sim_script))
        cfg.verbose = _as_bool(legacy.get("log/verbose"), False)
        # 关键迁移：旧值 rule/modify=true、rule/offset=10 不再继承。
        old_modify = _as_bool(legacy.get("rule/modify"), False)
        old_offset = _as_float(legacy.get("rule/offset"), 0.0)
        cfg.demo.modify = False
        cfg.demo.offset = 0.0
        cfg.migrated_from_qsettings = True
        cfg.migration_message = (
            "已从旧 QSettings 迁移端口与仿真路径；"
            f"旧演示设置 modify={old_modify} offset={old_offset:+.2f}m 已强制关闭并归零。"
            "如需演示，请在界面显式启用“高度改写演示”。"
        )
        return cfg

    # ------------------------------------------------------------------ 写入
    def save(self, config: Optional[AppConfig] = None) -> None:
        cfg = config or self._config
        if cfg is None:
            raise ConfigError("没有可保存的配置")
        cfg.schema_version = SCHEMA_VERSION
        cfg.validate()
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="qgc-agent-config-", dir=os.path.dirname(self.path))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(cfg.to_dict(), fh, ensure_ascii=False, indent=2)
                fh.write("\n")
            os.replace(tmp, self.path)
            self._config = cfg
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


    # ------------------------------------------------------------------ API 密钥
    def api_key_path(self) -> str:
        return os.path.join(os.path.dirname(self.path), "api_key")

    def store_api_key(self, key: str) -> str:
        """把 API Key 写入用户私有 0600 文件，返回 secret_ref。"""
        key = str(key).strip()
        if not key:
            raise ConfigError("API Key 不能为空")
        directory = os.path.dirname(self.path)
        os.makedirs(directory, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
        path = self.api_key_path()
        fd, tmp = tempfile.mkstemp(prefix="qgc-agent-key-", dir=directory)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(key + "\n")
            os.replace(tmp, path)
            os.chmod(path, 0o600)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return f"file:{path}"

    def has_api_key(self, api: Optional[ApiConfig] = None) -> bool:
        api = api or (self._config.api if self._config is not None else None)
        if api is None:
            return False
        try:
            return bool(api.resolve_key())
        except Exception:
            return False

    def update(self, config: AppConfig) -> None:
        self.save(config)

    def clear_cache(self) -> None:
        self._config = None
