"""无控制意图的普通对话。"""

from __future__ import annotations

from typing import Optional

from .api import ApiError, OpenAICompatibleClient

SYSTEM_PROMPT = (
    "你是 QGC-Agent，一个无人机控制助手。回答简洁、直接。"
    "当前如果没有已连接的飞控/目标，不要假装已经执行飞行动作；"
    "涉及飞行控制时提示用户先启动链路并在界面选择目标。"
)


def general_chat(api: OpenAICompatibleClient, text: str) -> dict:
    try:
        reply = api.chat([
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": text},
        ])
    except ApiError as exc:
        return {"state": "failed", "error": exc.to_dict()}
    except Exception as exc:  # noqa: BLE001
        return {"state": "failed", "error": {"code": "api_error", "message": str(exc)}}
    return {"state": "completed", "message": reply, "chat": True, "sent_controls": 0}
