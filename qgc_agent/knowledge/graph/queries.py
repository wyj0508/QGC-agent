"""Recognize read-only catalog questions and present a dependency graph in Chinese."""

import re

from ...perception.sensors.queries import ALIASES, REASONS
from .explain import UnknownGraphNode, explain


_NAME = r"[\w.-]{1,96}"
_SKILL_NAME = r"[\w.()（） -]{1,80}"
_INPUTS = r"(?:缺(?:少)?哪些输入|需要哪些(?:输入|数据|传感器)|依赖哪些(?:输入|数据|传感器))"
_KINDS = {"skill": "skill", "技能": "skill", "data": "data", "数据": "data",
          "capability": "capability", "能力": "capability"}
_ALIASES = {**ALIASES, "偏航角": "yaw_rad", "外部定位偏航角": "yaw_rad",
            "gps": "telemetry.gps", "全球定位": "telemetry.global_position"}
_STATES = {
    "observed": "已取得", "configured": "已配置", "unknown": "暂无观测",
    "stale": "样本已过期", "offline": "离线", "degraded": "质量偏低",
    "unavailable": "当前不可用", "missing_field": "缺少输入字段",
    "undefined": "尚未登记", "enabled": "已启用", "disabled": "已停用",
}
_ORIGINS = {"telemetry": "飞控遥测", "sensor_ingest": "外部传感器摘要接口",
            "configuration": "运行配置", "runtime_capability": "运行时能力检查",
            "derived": "数据转换"}


def graph_question(text: str) -> tuple[str | None, str] | None:
    """Return the requested kind and name. A provenance question can omit its kind."""
    value = text.strip().rstrip("。？！!?").strip()
    if re.fullmatch(rf"(?:请问\s*)?(?:这个|当前(?:选中)?的?)\s*(?:skill|技能)\s*{_INPUTS}",
                    value, re.IGNORECASE):
        return "skill", ""
    match = re.fullmatch(
        rf"(?:请问\s*)?(?:skill\s+|技能\s*)?({_SKILL_NAME}?)\s*(?:的)?{_INPUTS}",
        value, re.IGNORECASE)
    if match:
        return "skill", match[1].strip()
    match = re.fullmatch(
        rf"(?:请问\s*)?({_NAME}?)\s*(?:的数据)?(?:从哪(?:里|儿)?来|来自哪(?:里|儿)|由谁提供|的来源是什么)",
        value, re.IGNORECASE)
    if match:
        return None, match[1]
    match = re.fullmatch(
        rf"(?:请)?(?:查询图谱|图谱查询|查询|解释)\s*(skill|技能|data|数据|capability|能力)"
        r"(?:[\s:：]+|(?=[a-z]))([^\r\n]{1,96})", value, re.IGNORECASE)
    return (_KINDS[match[1].lower()], match[2].strip()) if match else None


def explain_question(catalog, question, selected_skill=None):
    kind, name = question
    if kind == "skill":
        if not name:
            if not selected_skill:
                return _reply("请先在 Skill 列表中选择一项，或直接问“visual_follow 缺哪些输入？”")
            name = selected_skill
        # Prefer the stable ID. Display names can be shared by installed packages.
        if any(item["id"] == name.lower() for item in catalog["skills"]):
            name = name.lower()
        else:
            matches = [item["id"] for item in catalog["skills"]
                       if item.get("name", "").casefold() == name.casefold()]
            if len(matches) > 1:
                return _reply("有多个同名 Skill，请用 ID 查询：" + "、".join(sorted(matches)) + "。")
            if matches:
                name = matches[0]
    elif kind in (None, "data"):
        name = _ALIASES.get(name.lower(), name.lower())
        if kind is None:
            kind = "data" if any(item["id"] == name for item in catalog["definitions"]) else "capability"
    elif kind == "capability":
        name = name.lower()
    try:
        graph = explain(catalog, kind, name, max_depth=4)
    except UnknownGraphNode:
        return {"state": "failed", "intent": "status", "sent_controls": 0,
                "error": {"code": "knowledge_not_found", "message": f"当前知识目录中没有「{name}」。"}}
    return dict(_reply(graph_message(graph)), graph=graph)


def _reply(message):
    return {"state": "completed", "intent": "status", "sent_controls": 0, "message": message}


def graph_message(graph):
    nodes = {node["id"]: node for node in graph["nodes"]}
    root = nodes[graph["root"]]
    upstream = [(edge["relation"], nodes[edge["from"]]) for edge in graph["edges"]
                if edge["to"] == graph["root"]]
    live = graph["vehicle_snapshot_requested"]

    def describe(node):
        if live or node["kind"] == "skill":
            return f"{node['name']}（{_STATES.get(node['status'], node['status'])}）"
        return node["name"]

    name = root["name"]
    if root["kind"] == "skill":
        required = [node["name"] for relation, node in upstream if relation == "requires"]
        lines = [f"{describe(root)}的必需输入有 " + "、".join(required) + "。" if required
                 else f"{describe(root)} 的契约没有列出必需输入。"]
        if root["optional_inputs"]:
            lines.append("可选输入有 " + "、".join(root["optional_inputs"]) + "。")
        if live and required:
            gaps = [f"{gap['data_id']}（{_STATES[gap['state']]}）" for gap in root["input_gaps"]]
            lines.append("当前缺少 " + "、".join(gaps) + "。" if gaps else "已取得全部必需输入。")
        elif not live:
            unknown = [gap["data_id"] for gap in root["input_gaps"] if gap["state"] == "undefined"]
            if unknown:
                lines.append("尚未登记的数据类型有 " + "、".join(unknown) + "。")
    elif root["kind"] == "capability":
        lines = [f"能力 {name} 的来源"]
        for relation, node in upstream:
            label = "数据" if relation == "supports" else "声明此能力的 Skill"
            lines.append(f"{label} · {describe(node)}")
    else:
        lines = [f"数据 {describe(root)}"]
        if root.get("reason") in REASONS:
            lines.append(REASONS[root["reason"]] + "。")
        origin = _ORIGINS.get(root["source_kind"])
        if origin:
            lines.append(f"{origin} · {root['source_ref']}")
        if root["source_kind"] == "skill_output" and not upstream:
            lines.append("当前部署目录中没有声明此输出的 Skill。")
        for relation, node in upstream:
            if relation == "derives":
                detail = "，本次采用" if node["selected"] else ""
                if live and node["status"] != "observed":
                    detail += "，" + _STATES[node["status"]]
                lines.append(f"候选输入 {node['input_id']}.{node['required_field']}{detail}。")
            elif relation == "declares_output":
                lines.append(f"声明此输出的 Skill · {describe(node)}")
        if root.get("age_s") is not None:
            lines.append(f"最近样本距快照时间 {root['age_s']:.2f} 秒。")
    if not live:
        lines.append("当前展示部署目录。选择飞行器后可查看输入的实时状态。")
    elif graph.get("vehicle"):
        key = graph["vehicle"]
        lines.append(f"飞行器 {key['link_id']} / {key['sysid']} / {key['compid']}")
    return "\n".join(lines)
