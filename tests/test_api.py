"""模型列表检测与 API 错误分类测试（本地 HTTP 服务，不访问外网）。"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import queue
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from qgc_agent.agent.api import ApiError, OpenAICompatibleClient  # noqa: E402
from qgc_agent.config import ApiConfig  # noqa: E402

SEEN = {"auth": None, "path": None}


class LocalFakeApi:
    """可脚本化的回环 chat.completions API，供 E0 固定覆盖模型分支。"""
    def __init__(self):
        self.responses = queue.Queue()
        self.requests = []
        owner = self

        class FakeHandler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                request = json.loads(self.rfile.read(length).decode("utf-8"))
                owner.requests.append(request)
                content, delay = owner.responses.get(timeout=2)
                if delay:
                    time.sleep(delay)
                body = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = HTTPServer(("127.0.0.1", 0), FakeHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}/v1"

    def enqueue(self, content: str, delay_s: float = 0.0) -> None:
        self.responses.put((content, delay_s))

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        return

    def do_POST(self):  # noqa: N802
        SEEN["auth"] = self.headers.get("Authorization")
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)
        body = json.dumps({"choices": [{"message": {"content": "OK"}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        SEEN["auth"] = self.headers.get("Authorization")
        SEEN["path"] = self.path
        if self.path.startswith("/unauth"):
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b'{"error":"bad key"}')
            return
        if not self.path.endswith("/models"):
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps({"object": "list", "data": [
            {"id": "vendor-model-b", "object": "model"},
            {"id": "vendor-model-a", "object": "model"},
            {"id": "vendor-model-b", "object": "model"},
        ]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> None:
    scripted = LocalFakeApi()
    try:
        scripted.enqueue("ordinary reply")
        scripted_config = ApiConfig(enabled=True, base_url=scripted.base_url,
                                    model="fake-model", timeout_s=1.0,
                                    secret_ref="env:QGC_AGENT_NOT_SET")
        scripted_client = OpenAICompatibleClient(scripted_config, api_key="local-test-key")
        assert scripted_client.chat([{"role": "user", "content": "ordinary"}]) == "ordinary reply"
        scripted.enqueue('{"schema_version":99,"steps":[]}')
        assert scripted_client.chat([{"role": "user", "content": "malformed plan"}]).startswith("{")
        scripted.enqueue("late reply", delay_s=1.25)
        try:
            scripted_client.chat([{"role": "user", "content": "timeout"}])
        except ApiError as exc:
            assert exc.code == "timeout", exc.code
        else:
            raise AssertionError("scripted API delay should trigger timeout")
        assert [item["messages"][-1]["content"] for item in scripted.requests] == [
            "ordinary", "malformed plan", "timeout"]
        print("  本地假 API 可重复覆盖普通文本、畸形计划及受控超时 ✅")
    finally:
        scripted.close()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}/v1"
    try:
        config = ApiConfig(enabled=True, base_url=base, model="vendor-model-a",
                           secret_ref="env:QGC_AGENT_NOT_SET")
        client = OpenAICompatibleClient(config, api_key="sk-ui-input")
        models = client.list_models()
        assert models == ["vendor-model-a", "vendor-model-b"], models
        assert SEEN["auth"] == "Bearer sk-ui-input"
        assert SEEN["path"] == "/v1/models"
        print("  GET /models 使用界面输入的 Key，解析并排序模型 ✅")

        try:
            OpenAICompatibleClient(config).list_models()
        except ApiError as exc:
            assert exc.code == "auth_missing", exc.code
        else:
            raise AssertionError("缺少 Key 应报 auth_missing")
        print("  未填写 Key 时明确报 auth_missing ✅")

        # 即使配置里的 enabled 为 false，测试连接也应只验证 URL/Key，而不是提示“未启用”
        disabled = ApiConfig(enabled=False, base_url=base, model="vendor-model-a",
                             secret_ref="env:QGC_AGENT_NOT_SET")
        result = OpenAICompatibleClient(disabled, api_key="sk-ui-input").test_connection()
        assert result["ok"] is True, result
        assert disabled.enabled is False
        reply = OpenAICompatibleClient(disabled, api_key="sk-ui-input").chat([
            {"role": "user", "content": "hi"}])
        assert reply == "OK"
        print("  测试连接与对话不依赖“启用”开关 ✅")

        bad = ApiConfig(enabled=True, base_url=f"http://127.0.0.1:{server.server_port}/unauth", model="m",
                        secret_ref="env:QGC_AGENT_NOT_SET")
        try:
            OpenAICompatibleClient(bad, api_key="sk-bad").list_models()
        except ApiError as exc:
            assert exc.code == "auth_error", exc.code
            assert "sk-bad" not in exc.message
        else:
            raise AssertionError("401 应报 auth_error")
        print("  认证失败分类为 auth_error 且不回显 Key ✅")

        from qgc_agent.agent.chat import general_chat
        chat_result = general_chat(
            OpenAICompatibleClient(config, api_key="sk-ui-input"), "你好"
        )
        assert chat_result["state"] == "completed" and chat_result["message"] == "OK"
        assert chat_result["sent_controls"] == 0
        print("  普通对话返回文本且零控制 ✅")

        unreachable = ApiConfig(enabled=True, base_url="http://127.0.0.1:1/v1",
                                model="m", secret_ref="env:QGC_AGENT_NOT_SET")
        try:
            OpenAICompatibleClient(unreachable, api_key="sk-x").list_models()
        except ApiError as exc:
            assert exc.code == "connection_error", exc.code
        else:
            raise AssertionError("不可达地址应报 connection_error")
        print("  连接失败分类为 connection_error ✅")
    finally:
        server.shutdown()
    print("API 模型检测测试全部通过 ✅")


if __name__ == "__main__":
    main()
