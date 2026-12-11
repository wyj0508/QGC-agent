#!/usr/bin/env python3
"""Create the public GitHub repository and push the current main branch."""

import getpass
import json
import subprocess
import sys
import urllib.error
import urllib.request


API_URL = "https://api.github.com/user/repos"
REPO_NAME = "QGC-agent"
DESCRIPTION = "QGC-Agent · PX4 / QGC 双向中继与控制 Agent"


def main() -> int:
    try:
        token = getpass.getpass("GitHub Personal Access Token（输入不回显）: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("未读取到令牌，未执行发布。", file=sys.stderr)
        return 2
    if not token:
        print("未输入令牌，未执行发布。", file=sys.stderr)
        return 2

    payload = json.dumps(
        {"name": REPO_NAME, "private": False, "description": DESCRIPTION}
    ).encode("utf-8")
    request = urllib.request.Request(
        API_URL,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "qgc-agent-publisher",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            repository = json.load(response)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        try:
            message = json.loads(detail).get("message", detail)
        except json.JSONDecodeError:
            message = detail
        print(f"GitHub 创建仓库失败（HTTP {exc.code}）：{message}", file=sys.stderr)
        return 1
    except urllib.error.URLError as exc:
        print(f"连接 GitHub 失败：{exc.reason}", file=sys.stderr)
        return 1

    clone_url = repository.get("clone_url")
    full_name = repository.get("full_name")
    if not clone_url or not full_name:
        print("GitHub 响应缺少仓库地址，停止推送。", file=sys.stderr)
        return 1

    existing = subprocess.run(
        ["git", "remote", "get-url", "origin"], capture_output=True, text=True
    )
    if existing.returncode == 0:
        print("已存在 origin 远程，停止以避免覆盖：" + existing.stdout.strip(), file=sys.stderr)
        return 1

    subprocess.run(["git", "remote", "add", "origin", clone_url], check=True)
    print(f"已创建 https://github.com/{full_name}，正在推送 main…", flush=True)
    result = subprocess.run(["git", "push", "-u", "origin", "main"])
    if result.returncode:
        print(
            "仓库已创建，但推送失败。令牌未保存在 Git 配置中；可检查授权后重试 git push -u origin main。",
            file=sys.stderr,
        )
        return result.returncode

    print(f"发布完成：https://github.com/{full_name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
