"""将明确的升降、定时悬停与落地顺序转换为控制请求。"""

import re

from qgc_agent.control import ControlError, ControlRequest
from .planner import extract_json


def is_motion_analogy(text):
    return bool(re.search(r"那么|这么|一样|相当于|差不多|类似|像.+(?:高|快)|层楼", text))


_DIRECTIONS = {
    "forward": (1, 0, 0), "backward": (-1, 0, 0),
    "left": (0, -1, 0), "right": (0, 1, 0),
    "up": (0, 0, -1), "down": (0, 0, 1),
}


def interpret_motion_analogy(api, text):
    data = extract_json(api.chat([
        {"role": "system", "content": (
            "把用户的飞行类比转换为一个物理量。用常识估算参考物的典型值，输出 JSON。"
            "绝对本地相对高度：{\"kind\":\"altitude\",\"value\":数字}，单位米。"
            "速度：{\"kind\":\"speed\",\"value\":数字,\"direction\":方向或null,\"duration_s\":秒数或null}，单位米/秒。"
            "方向只允许 forward、backward、left、right、up、down。方向和时长必须是用户明确给出的，"
            "缺少就填 null。保留真实估算值，不因设备限制调小。"
            "没有明确动作、包含多项动作、无法可靠估算或无法归入以上动作时，只输出 {\"kind\":\"unclear\"}。"
        )},
        {"role": "user", "content": text},
    ]))
    kind = data.get("kind")
    if data == {"kind": "unclear"}:
        return data
    fields = {"kind", "value"} if kind == "altitude" else {"kind", "value", "direction", "duration_s"}
    value = data.get("value")
    if (kind not in ("altitude", "speed") or set(data) != fields
            or type(value) not in (int, float) or not 0 < value <= 1000):
        raise ControlError("invalid_estimate", "模型没有返回可用的高度或速度估算。")
    if kind == "speed":
        direction, duration = data["direction"], data["duration_s"]
        if ((direction is not None and (not isinstance(direction, str) or direction not in _DIRECTIONS))
                or (duration is not None and (type(duration) not in (int, float)
                                              or not 0 < duration <= 3600))):
            raise ControlError("invalid_estimate", "模型返回的飞行方向或时长无法使用。")
    return data


def estimated_speed_request(vehicle, speed, direction, duration):
    return ControlRequest(vehicle, "velocity", source="ai", frame="BODY_NED",
                          vector=tuple(axis * speed for axis in _DIRECTIONS[direction]),
                          duration_s=duration)


def vertical_position_request(vehicle, down, limits):
    request = ControlRequest(vehicle, "trajectory", source="ai", path=[[0, 0, down]],
                             speed_mps=min(1.0, limits.max_speed_mps), tolerance_m=0.3,
                             duration_s=limits.max_plan_duration_s)
    request.validate(limits)
    return request


def parse_basic_motion(text, vehicle, limits):
    phrase = re.sub(r"\s", "", text.lower()).rstrip("。！!")
    number = r"(\d+(?:\.\d+)?)"
    if re.fullmatch(r'(?:如果|若|如)(?:仍|还)?在空中[，,]?再?["“「]?降落["”」]?[，,]?(?:确认)?落地后(?:上锁|加锁)', phrase):
        return [ControlRequest(vehicle, kind, source="ai") for kind in ("land", "disarm")], []

    condition = r"(?:如果|若|如)(?:还)?(?:没有|没|未)解锁[，,]?(?:就)?先解锁[，,]?(?:再|然后)"
    takeoff = (
        re.fullmatch(rf"起飞(?:到|至)?{number}(?:m|米)[，,]{condition}起飞", phrase)
        or re.fullmatch(rf"{condition}起飞(?:到|至)?(?:{number}(?:m|米))?", phrase)
    )
    if takeoff:
        arm = ControlRequest(vehicle, "arm", source="ai")
        request = ControlRequest(vehicle, "takeoff", source="ai",
                                 altitude_m=float(takeoff[1]) if takeoff[1] else 5.0)
        request.validate(limits)
        return [arm, request], []

    if not re.match(r"^(?:再|先)?(?:升高|降低|上升|下降|向上|向下|停留|悬停|以)", phrase):
        return None
    clauses = re.split(r"[，,]?(?:然后|接着|随后|再)|[，,]|后(?=悬停)", phrase.lstrip("再先"))
    if len(clauses) > limits.max_plan_steps:
        raise ControlError("invalid_plan", "动作步骤超过上限")
    requests = []
    notes = []
    seconds = r"(?:秒|s)"
    for clause in filter(None, clauses):
        position = re.fullmatch(rf"(升高|降低|上升|下降){number}(?:米|m)", clause)
        hold = re.fullmatch(rf"(?:停留|悬停)(?:{number}{seconds})?", clause)
        motion = re.fullmatch(
            rf"以{number}(米/秒平方|m/s²|m/s\^2|m/s2|米/秒|m/s|米|m)?的?(加速度|速度)?"
            rf"(上升|下降)(?:持续)?{number}{seconds}", clause,
        )
        if position:
            direction, distance = position.groups()
            down = float(distance) * (-1 if direction in ("升高", "上升") else 1)
            requests.append(vertical_position_request(vehicle, down, limits))
            continue
        elif hold:
            request = ControlRequest(vehicle, "hold", source="ai",
                                     duration_s=float(hold[1]) if hold[1] else None)
        elif motion:
            value, unit, label, direction, duration = motion.groups()
            squared = unit in ("米/秒平方", "m/s²", "m/s^2", "m/s2")
            if unit in (None, "m", "米") and label is None:
                raise ControlError("invalid_unit", "请说明数值表示速度还是加速度。")
            if label == "速度" and squared:
                raise ControlError("invalid_unit", "「速度」和 m/s² 表示不同量，请确认是速度还是加速度。")
            if label == "加速度" and not squared:
                stated = f"{value} {unit}" if unit else value
                notes.append(f"已按「加速度」将 {stated} 理解为 {value} m/s²。")
                squared = True
            elif label == "速度" and unit in (None, "m", "米"):
                notes.append(f"已按「速度」理解为 {value} m/s。")
            down = float(value) * (-1 if direction == "上升" else 1)
            request = ControlRequest(vehicle, "acceleration" if squared else "velocity",
                                     source="ai", vector=(0, 0, down), duration_s=float(duration))
        else:
            raise ControlError("invalid_instruction", f"无法识别动作「{clause}」。请明确动作、数值和单位。")
        request.validate(limits)
        requests.append(request)
    return requests, notes
