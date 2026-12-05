from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wda.config import WebConfig
from wda.webapp import MiniApp, Response

TOKEN = "test-only-" + "7" * 40


async def http(app, path, method="GET", body=None, headers=None, scheme="http"):
    messages = []

    async def receive():
        return {"type": "http.request", "body": json.dumps(body or {}).encode(), "more_body": False}

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http", "path": path, "method": method, "scheme": scheme,
        "query_string": b"", "client": ("203.0.113.9", 12345),
        "headers": [(b"host", b"agent.example")] + [
            (key.lower().encode(), value.encode()) for key, value in (headers or {}).items()
        ],
    }
    await app(scope, receive, send)
    start = next(message for message in messages if message["type"] == "http.response.start")
    raw = b"".join(message.get("body", b"") for message in messages
                   if message["type"] == "http.response.body")
    response_headers = {key.decode(): value.decode() for key, value in start["headers"]}
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        payload = raw
    return start["status"], payload, response_headers


async def websocket(app, cookie=""):
    messages = []

    replies = iter([
        {"type": "websocket.connect"},
        {"type": "websocket.disconnect"},
    ])

    async def receive():
        return next(replies)

    async def send(message):
        messages.append(message)

    headers = [(b"host", b"agent.example")]
    if cookie:
        headers.append((b"cookie", cookie.encode()))
    scope = {"type": "websocket", "path": "/ws", "scheme": "wss", "headers": headers,
             "client": ("203.0.113.9", 12345), "query_string": b""}
    await app(scope, receive, send)
    return messages


async def main():
    checks = 0

    def check(condition, label):
        nonlocal checks
        assert condition, label
        checks += 1
        print(f"PASS {label}")

    os.environ.pop("WDA_SERVER_MODE", None)
    os.environ.pop("WDA_WEB_TOKEN", None)
    local = MiniApp()

    @local.get("/api/private")
    async def private(query):
        return Response.json({"ok": True})

    status, _, _ = await http(local, "/api/private", headers={"host": "127.0.0.1"})
    check(status == 200, "桌面本机模式保持无需登录")

    os.environ["WDA_SERVER_MODE"] = "1"
    app = MiniApp(server_token=TOKEN)

    @app.get("/api/private")
    async def server_private(query):
        return Response.json({"ok": True})

    @app.websocket("/ws")
    async def socket(ws):
        await ws.accept()

    status, payload, _ = await http(app, "/api/auth/status")
    check(status == 200 and payload["server_mode"] and not payload["authenticated"], "匿名状态接口")
    status, _, _ = await http(app, "/api/private")
    check(status == 401, "业务接口默认拒绝匿名")
    status, _, _ = await http(app, "/server-auth.js")
    check(status == 200, "登录脚本允许匿名加载")
    status, _, _ = await http(app, "/avatar.svg")
    check(status == 200, "公开头像允许匿名加载")
    status, _, _ = await http(app, "/agentteam.png")
    check(status == 200, "公开图片允许匿名加载")
    status, _, _ = await http(app, "/api/private", "POST", {"action": "test"})
    check(status == 401, "写接口默认拒绝匿名")
    status, _, _ = await http(app, "/api/auth", "POST", {"token": "wrong"})
    check(status == 401, "错误令牌拒绝登录")
    status, payload, headers = await http(app, "/api/auth", "POST", {"token": TOKEN}, scheme="https")
    check(status == 200 and payload["ok"], "正确令牌登录成功")
    cookie_header = headers.get("set-cookie", "")
    check("HttpOnly" in cookie_header and "SameSite=Strict" in cookie_header and "Secure" in cookie_header,
          "会话 Cookie 安全属性")
    cookie = cookie_header.split(";", 1)[0]
    status, payload, _ = await http(app, "/api/auth/status", headers={"cookie": cookie})
    check(payload["authenticated"], "登录状态可恢复")
    status, payload, _ = await http(app, "/api/private", headers={"cookie": cookie})
    check(status == 200 and payload["ok"], "登录后可访问业务接口")
    status, _, _ = await http(app, "/api/private", headers={"cookie": cookie + "x"})
    check(status == 401, "伪造 Cookie 被拒绝")
    status, _, _ = await http(app, "/api/auth", "POST", {"token": TOKEN},
                              headers={"origin": "https://evil.example"})
    check(status == 403, "跨站登录被来源校验拒绝")
    status, _, _ = await http(app, "/api/private", headers={"cookie": cookie,
                                                               "origin": "https://evil.example"})
    check(status == 403, "跨站业务请求被拒绝")
    status, _, _ = await http(app, "/api/private", headers={"cookie": cookie,
                                                               "sec-fetch-site": "cross-site"})
    check(status == 403, "跨站 Fetch 元数据被拒绝")
    anonymous_ws = await websocket(app)
    check(any(message.get("code") == 1008 for message in anonymous_ws), "匿名 WebSocket 被拒绝")
    authenticated_ws = await websocket(app, cookie)
    check(any(message.get("type") == "websocket.accept" for message in authenticated_ws),
          "登录 WebSocket 可握手")
    status, _, headers = await http(app, "/api/auth/logout", "POST", headers={"cookie": cookie})
    check(status == 200 and "Max-Age=0" in headers.get("set-cookie", ""), "退出登录清除 Cookie")
    status, payload, _ = await http(app, "/api/auth/status", headers={"cookie": cookie})
    check(not payload["authenticated"], "退出后会话失效")

    try:
        WebConfig(host="0.0.0.0", allow_lan=True, token="short")
    except ValueError:
        check(True, "配置层拒绝短令牌")
    else:
        check(False, "配置层拒绝短令牌")

    os.environ.pop("WDA_SERVER_MODE", None)
    try:
        WebConfig(host="0.0.0.0", allow_lan=True, token=TOKEN)
    except ValueError:
        check(True, "未启用服务器模式时禁止公网监听")
    else:
        check(False, "未启用服务器模式时禁止公网监听")

    os.environ["WDA_SERVER_MODE"] = "1"
    os.environ["WDA_WEB_TOKEN"] = TOKEN
    cfg = WebConfig(host="0.0.0.0", allow_lan=True)
    check(cfg.host == "0.0.0.0", "服务器模式环境变量令牌可开放监听")

    print(f"\nLinux 鉴权自测：{checks}/{checks} 通过")


if __name__ == "__main__":
    asyncio.run(main())
