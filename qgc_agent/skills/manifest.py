"""Skill manifest v1 校验。

目录结构：
    skill_dir/
      manifest.json
      plugin.py        # entrypoint，例如 plugin.py:Skill

拒绝：未知字段、绝对路径/路径穿越、符号链接逃逸、过大文件、非法 ID/版本。
只校验与部署，绝不运行 pip/shell 安装脚本。
"""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List

MANIFEST_NAME = "manifest.json"
MAX_MANIFEST_BYTES = 64 * 1024
MAX_SKILL_FILES = 200
MAX_SKILL_BYTES = 8 * 1024 * 1024

ALLOWED_FIELDS = {
    "schema_version", "id", "name", "version", "entrypoint", "requires",
    "provides", "parameters", "example_only", "description",
    "preconditions", "completion",
}
REQUIRED_FIELDS = {"schema_version", "id", "name", "version", "entrypoint"}


class SkillManifestError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _check_token(value: Any, label: str, pattern: str = r"[a-z0-9_.-]{1,64}") -> str:
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise SkillManifestError("invalid_manifest", f"{label} 不合法：{value!r}")
    return value


@dataclass
class SkillManifest:
    schema_version: int
    id: str
    name: str
    version: str
    entrypoint: str
    requires: List[str] = field(default_factory=list)
    provides: List[str] = field(default_factory=list)
    parameters: Dict[str, Any] = field(default_factory=dict)
    example_only: bool = False
    description: str = ""
    preconditions: List[str] = field(default_factory=list)
    completion: str = "none"
    role: str = "primary"
    directory: str = ""

    @property
    def module_path(self) -> str:
        return os.path.join(self.directory, self.entrypoint.split(":", 1)[0])

    @property
    def class_name(self) -> str:
        parts = self.entrypoint.split(":", 1)
        return parts[1] if len(parts) == 2 else "Skill"

    def to_dict(self) -> dict:
        data = {
            "schema_version": self.schema_version,
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "entrypoint": self.entrypoint,
            "requires": list(self.requires),
            "provides": list(self.provides),
            "parameters": dict(self.parameters),
            "example_only": self.example_only,
            "description": self.description,
            "preconditions": list(self.preconditions),
            "completion": self.completion,
        }
        if self.schema_version == 2:
            data["role"] = self.role
        return data


def _safe_relative(path: str) -> str:
    if not isinstance(path, str) or not path or os.path.isabs(path):
        raise SkillManifestError("invalid_manifest", "entrypoint 必须是相对路径")
    normalized = os.path.normpath(path)
    if normalized.startswith("..") or normalized in (".", ""):
        raise SkillManifestError("invalid_manifest", "entrypoint 不能越出 Skill 目录")
    return normalized


def load_manifest(directory: str) -> SkillManifest:
    directory = os.path.abspath(os.path.expanduser(directory))
    path = os.path.join(directory, MANIFEST_NAME)
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        raise SkillManifestError("manifest_missing", f"缺少 {MANIFEST_NAME}：{exc}") from exc
    if size > MAX_MANIFEST_BYTES:
        raise SkillManifestError("manifest_too_large", "manifest 超过 64 KiB")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        raise SkillManifestError("invalid_manifest", f"manifest 解析失败：{exc}") from exc
    if not isinstance(data, dict):
        raise SkillManifestError("invalid_manifest", "manifest 根节点必须是对象")
    schema_version = data.get("schema_version")
    if type(schema_version) is not int or schema_version not in (1, 2):
        raise SkillManifestError("unsupported_schema", "仅支持 manifest schema_version=1 或 2")
    unknown = set(data) - (ALLOWED_FIELDS | ({"role"} if schema_version == 2 else set()))
    if unknown:
        raise SkillManifestError("invalid_manifest", f"未知字段：{sorted(unknown)}")
    missing = REQUIRED_FIELDS - set(data)
    if missing:
        raise SkillManifestError("invalid_manifest", f"缺少字段：{sorted(missing)}")
    role = data.get("role", "primary")
    if role not in ("primary", "guard", "diagnostic"):
        raise SkillManifestError("invalid_manifest", "role 仅支持 primary、guard、diagnostic")

    skill_id = _check_token(data["id"], "id", r"[a-z][a-z0-9_]{0,31}")
    version = _check_token(data["version"], "version", r"[0-9A-Za-z_.-]{1,32}")
    name = data["name"]
    if not isinstance(name, str) or not name.strip() or len(name) > 80:
        raise SkillManifestError("invalid_manifest", "name 不合法")

    entrypoint = data["entrypoint"]
    if not isinstance(entrypoint, str):
        raise SkillManifestError("invalid_manifest", "entrypoint 必须是字符串")
    module_part, _, class_part = entrypoint.partition(":")
    module_part = _safe_relative(module_part)
    if not module_part.endswith(".py"):
        raise SkillManifestError("invalid_manifest", "entrypoint 必须是 .py 文件")
    class_name = class_part or "Skill"
    _check_token(class_name, "entrypoint 类名", r"[A-Za-z_][A-Za-z0-9_]{0,63}")
    module_path = os.path.join(directory, module_part)
    real_dir = os.path.realpath(directory)
    real_module = os.path.realpath(module_path)
    if not real_module.startswith(real_dir + os.sep):
        raise SkillManifestError("path_escape", "entrypoint 越出 Skill 目录")
    if not os.path.isfile(real_module):
        raise SkillManifestError("entrypoint_missing", f"找不到入口文件：{module_part}")
    if os.path.islink(module_path):
        raise SkillManifestError("symlink_not_allowed", "入口文件不能是符号链接")

    requires = data.get("requires", [])
    provides = data.get("provides", [])
    for label, values in (("requires", requires), ("provides", provides)):
        if not isinstance(values, list) or len(values) > 32:
            raise SkillManifestError("invalid_manifest", f"{label} 必须是字符串数组")
        for item in values:
            _check_token(item, label, r"[a-z][a-z0-9_.-]{0,63}")

    parameters = data.get("parameters", {})
    if not isinstance(parameters, dict) or len(parameters) > 32:
        raise SkillManifestError("invalid_manifest", "parameters 必须是对象")
    for key, value in parameters.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", str(key)):
            raise SkillManifestError("invalid_manifest", f"参数名不合法：{key!r}")
        if isinstance(value, float) and not math.isfinite(value):
            raise SkillManifestError("invalid_manifest", f"参数 {key} 不是有限数值")
        if not isinstance(value, (int, float, bool, str)) or (
            isinstance(value, str) and len(value) > 256
        ):
            raise SkillManifestError("invalid_manifest", f"参数 {key} 类型不合法")

    if not isinstance(data.get("example_only", False), bool):
        raise SkillManifestError("invalid_manifest", "example_only 必须是布尔值")
    description = data.get("description", "")
    if not isinstance(description, str) or len(description) > 500:
        raise SkillManifestError("invalid_manifest", "description 过长")

    preconditions = data.get("preconditions", [])
    if not isinstance(preconditions, list) or len(preconditions) > 2:
        raise SkillManifestError("invalid_manifest", "preconditions 必须是字符串数组")
    allowed_preconditions = {"armed", "airborne"}
    if (any(item not in allowed_preconditions for item in preconditions)
            or len(set(preconditions)) != len(preconditions)):
        raise SkillManifestError(
            "invalid_manifest", "preconditions 仅支持 armed/airborne 且不能重复",
        )
    completion = data.get("completion", "none")
    if completion not in ("none", "rtl", "land"):
        raise SkillManifestError("invalid_manifest", "completion 仅支持 none/rtl/land")

    return SkillManifest(
        schema_version=schema_version,
        id=skill_id,
        name=name.strip(),
        version=version,
        entrypoint=f"{module_part}:{class_name}",
        requires=list(requires),
        provides=list(provides),
        parameters=dict(parameters),
        example_only=bool(data.get("example_only", False)),
        description=description,
        preconditions=list(preconditions),
        completion=completion,
        role=role,
        directory=directory,
    )


def validate_tree(directory: str) -> None:
    """部署前检查文件数量/大小/符号链接。"""
    directory = os.path.realpath(directory)
    total = 0
    files = 0
    for root, dirs, names in os.walk(directory, followlinks=False):
        for dirname in dirs:
            full = os.path.join(root, dirname)
            if os.path.islink(full):
                raise SkillManifestError("symlink_not_allowed", f"不允许符号链接目录：{full}")
        for filename in names:
            full = os.path.join(root, filename)
            if os.path.islink(full):
                raise SkillManifestError("symlink_not_allowed", f"不允许符号链接：{full}")
            files += 1
            if files > MAX_SKILL_FILES:
                raise SkillManifestError("skill_too_large", "文件数量超过 200")
            try:
                total += os.path.getsize(full)
            except OSError as exc:
                raise SkillManifestError("skill_unreadable", str(exc)) from exc
            if total > MAX_SKILL_BYTES:
                raise SkillManifestError("skill_too_large", "Skill 总大小超过 8 MiB")
