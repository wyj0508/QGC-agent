"""Deterministic interpretation of operator text for routing and inspection."""

import re

_STATUS_FIELDS = {
    "剩余电量": "battery_percent", "电池电量": "battery_percent",
    "电量": "battery_percent", "电池": "battery_percent",
    "飞行模式": "mode", "模式": "mode",
    "相对高度": "altitude_m", "飞行高度": "altitude_m", "高度": "altitude_m",
    "解锁状态": "armed", "上锁状态": "armed", "武装状态": "armed",
    "位置": "position_ned_m", "海拔": "amsl_m",
}
def requested_status_fields(text: str) -> tuple[str, ...]:
    value = re.sub(r"\s+", "", text).rstrip("?？。!！")
    value = re.sub(r"^(?:请问|请|帮我)?(?:(?:查询|查看|看看)(?:一下)?)?", "", value)
    value = re.sub(r"^(?:飞控|无人机|飞行器)(?:的)?", "", value)
    value = re.sub(r"^(?:现在|当前|目前)(?:的)?", "", value)
    value = re.sub(r"^(?:飞控|无人机|飞行器)(?:的)?", "", value)
    if re.fullmatch(
        r"(?:是否|有没有|是不是)(?:已经)?(?:解锁|上锁)(?:了)?|"
        r"(?:已经)?(?:解锁|上锁)(?:了)?(?:吗|么|没|没有)",
        value,
    ):
        return ("armed",)
    if value in ("状态", "飞控状态", "飞行状态"):
        return ("battery_percent", "mode", "altitude_m", "armed")
    if value == "多高":
        return ("altitude_m",)
    value = re.sub(r"^(?:是)?(?:什么|哪个)", "", value)
    value = re.sub(r"(?:是|还有|还剩|剩|有)?(?:多少(?:米|%|百分比)?|几米|什么|哪个|多高|在哪里|在哪|怎么样)$", "", value)
    names = re.split(r"[、，,]|以及|和|及", value)
    if all(name in _STATUS_FIELDS for name in names):
        return tuple(dict.fromkeys(_STATUS_FIELDS[name] for name in names))
    return ()


def classify_intent(text: str) -> str:
    """在解析动作关键词之前分流自然语言；返回 chat/status/preview/execute/ambiguous。"""
    value = str(text or "").strip().lower()
    if not value:
        return "ambiguous"
    # 引述、假设、解释和否定中的动作词不能授权控制。
    quoted_only = re.search(r'[“‘「『"]\s*(?:起飞|降落|着陆|返航|解锁|上锁|飞到)[^”’」』"]*[”’」』"]', value)
    non_execution = (
        "只解释", "解释一下", "说明一下", "会怎么", "会如何", "怎么操作", "如何操作",
        "如果", "假设", "万一", "不要飞", "不飞", "不执行", "不要执行", "别执行",
        "取消", "撤销", "不用执行", "他说", "她说", "别人说", "引用",
        "指令是", "原话是", "消息说", "朋友说", "同事说", "未起飞", "未执行",
    )
    if quoted_only:
        return "chat"
    preview_request = re.match(
        r"^(?:请|现在|立即|帮我)?\s*(?:给我)?\s*(?:预览|预览一下|规划|规划一下|只规划|计划一下|先看看|生成路线)",
        value,
    )
    # 对预览的否定/假设/引用属于普通对话。显式“预览……不要飞”仍是只读预览。
    if preview_request:
        return "preview"
    if any(marker in value for marker in non_execution):
        return "chat"
    if requested_status_fields(value):
        return "status"
    if re.search(r"[?？]|(?:吗|么|没|没有)\s*[。！!]*$|是否|是不是|能不能|能否|怎么|如何", value):
        return "chat"
    # 控制动词须处在直接祈使语境；仅出现关键词的问句默认不执行。
    if re.match(r"^(?:请|现在|立即|执行|开始|帮我)?\s*(?:起飞|降落|着陆|返航|回家|解锁|上锁|加锁|飞到|飞往|前往|向前|向后|向左|向右|向上|向下|画|绕|巡视|巡逻|穿越|takeoff|land|rtl|arm|disarm)", value):
        return "execute"
    if any(marker in value for marker in ("起飞", "降落", "着陆", "返航", "解锁", "上锁", "飞到", "飞往", "飞行", "飞")):
        return "ambiguous"
    return "chat"


def describe_intent(text):
    from ...control import ControlError

    if not isinstance(text, str) or not text.strip():
        raise ControlError("invalid_request", "意图查询需要非空 text")
    route = classify_intent(text)
    fields = requested_status_fields(text.lower()) if route == "status" else ()
    if route == "status":
        kind = "query"
    elif route == "chat" and re.match(r"^\s*(?:假设|如果|万一)", text):
        kind = "hypothetical"
    else:
        kind = route
    return {"kind": kind, "route": route, "fields": list(fields)}
