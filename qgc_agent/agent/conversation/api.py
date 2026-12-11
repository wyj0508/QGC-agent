"""OpenAI-compatible 模型 API 适配器。

- 密钥只从环境变量或 0600 私密文件读取（config.secret_ref），不进入日志/状态。
- 网络请求只在后台线程调用；本模块不创建线程，也不接触 Qt。
- 错误区分：connection_error / auth_error / response_error / timeout。
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from typing import Callable, Dict, List, Optional

from qgc_agent.config import ApiConfig


class ApiError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message}


class OpenAICompatibleClient:
    def __init__(
        self,
        config: ApiConfig,
        on_log: Optional[Callable[[str, str], None]] = None,
        opener: Optional[Callable] = None,
        api_key: Optional[str] = None,
    ) -> None:
        self.config = config
        self.on_log = on_log or (lambda level, text: None)
        self._opener = opener or urllib.request.urlopen
        self._api_key = (api_key or "").strip() or None

    @property
    def endpoint(self) -> str:
        return self.config.base_url.rstrip("/") + "/chat/completions"

    @property
    def models_endpoint(self) -> str:
        return self.config.base_url.rstrip("/") + "/models"

    def _key(self) -> str:
        if self._api_key:
            return self._api_key
        key = self.config.resolve_key()
        if not key:
            raise ApiError(
                "auth_missing",
                f"未找到 API 密钥；请设置 {self.config.secret_ref} 指向的环境变量或私密文件",
            )
        return key

    def chat(self, messages: List[Dict[str, str]], temperature: float = 0.1) -> str:
        # 是否启用不再单独拦截：用户在对话中主动发送即表示使用；只需有有效 Key。
        key = self._key()
        body = json.dumps({
            "model": self.config.model,
            "messages": messages,
            "temperature": temperature,
        }).encode("utf-8")
        request = urllib.request.Request(
            self.endpoint,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {key}",
                "Accept": "application/json",
            },
        )
        try:
            with self._opener(request, timeout=float(self.config.timeout_s)) as response:
                raw = response.read(1_000_001)
                if len(raw) > 1_000_000:
                    raise ApiError('response_error', 'API响应超过1MiB')
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(300).decode("utf-8", "replace").replace(key, '[REDACTED]')
            except Exception:
                pass
            if exc.code in (401, 403):
                raise ApiError("auth_error", f"API 认证失败（HTTP {exc.code}）") from exc
            raise ApiError(
                "response_error", f"API 返回 HTTP {exc.code}：{detail}"
            ) from exc
        except (socket.timeout, TimeoutError) as exc:
            raise ApiError("timeout", "API 请求超时（不会自动重放已执行控制）") from exc
        except urllib.error.URLError as exc:
            raise ApiError("connection_error", f"无法连接 API：{exc.reason}") from exc
        except OSError as exc:
            raise ApiError("connection_error", f"API 网络错误：{exc}") from exc

        try:
            data = json.loads(raw.decode("utf-8"))
            content = data["choices"][0]["message"]["content"]
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
            raise ApiError("response_error", "API 响应格式不是 OpenAI-compatible chat.completions") from exc
        if isinstance(content, list):
            # 部分兼容服务返回 content parts
            content = "".join(
                part.get("text", "") for part in content if isinstance(part, dict)
            )
        if not isinstance(content, str) or not content.strip():
            raise ApiError("response_error", "API 返回空内容")
        return content


    def list_models(self) -> List[str]:
        """GET /models，返回模型 ID 列表（OpenAI-compatible）。"""
        key = self._key()
        request = urllib.request.Request(
            self.models_endpoint,
            method="GET",
            headers={
                "Authorization": f"Bearer {key}",
                "Accept": "application/json",
            },
        )
        try:
            with self._opener(request, timeout=float(self.config.timeout_s)) as response:
                raw = response.read(1_000_001)
                if len(raw) > 1_000_000:
                    raise ApiError("response_error", "模型列表响应超过 1MiB")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(300).decode("utf-8", "replace").replace(key, "[REDACTED]")
            except Exception:
                pass
            if exc.code in (401, 403):
                raise ApiError("auth_error", f"API 认证失败（HTTP {exc.code}）") from exc
            raise ApiError("response_error", f"模型列表返回 HTTP {exc.code}：{detail}") from exc
        except (socket.timeout, TimeoutError) as exc:
            raise ApiError("timeout", "获取模型列表超时") from exc
        except urllib.error.URLError as exc:
            raise ApiError("connection_error", f"无法连接 API：{exc.reason}") from exc
        except OSError as exc:
            raise ApiError("connection_error", f"API 网络错误：{exc}") from exc
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError("response_error", "模型列表不是有效 JSON") from exc
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            items = data.get("models") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise ApiError("response_error", "响应缺少 data/models 模型列表")
        models = []
        for item in items:
            if isinstance(item, str):
                models.append(item)
            elif isinstance(item, dict) and isinstance(item.get("id"), str):
                models.append(item["id"])
        models = sorted({m for m in models if m.strip()}, key=str.lower)
        if not models:
            raise ApiError("response_error", "模型列表为空")
        return models

    def test_connection(self) -> dict:
        try:
            # 测试连接只验证 URL/Key/模型是否可用，不要求先打开“启用”开关。
            config = self.config
            if not config.enabled:
                import copy
                config = copy.copy(config)
                config.enabled = True
                client = OpenAICompatibleClient(
                    config, on_log=self.on_log, opener=self._opener,
                    api_key=self._api_key,
                )
            else:
                client = self
            content = client.chat([
                {"role": "system", "content": "Reply with the single word OK."},
                {"role": "user", "content": "ping"},
            ], temperature=0.0)
        except ApiError as exc:
            return {"ok": False, "error": exc.to_dict()}
        return {"ok": True, "message": "API 连接成功", "reply": content[:80]}
