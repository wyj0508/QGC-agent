"""Skill 数据契约的数据结构。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SkillContract:
    skill_id: str
    input_ids: tuple[str, ...]
    output_ids: tuple[str, ...]
    start_conditions: tuple[str, ...]
    finish_conditions: tuple[str, ...]
