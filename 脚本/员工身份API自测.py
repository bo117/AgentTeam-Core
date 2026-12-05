# -*- coding: utf-8 -*-
"""员工身份 Ask HTTP/ASGI 后端自测，不启动前端、不修改 UI。"""
from __future__ import annotations

import asyncio
import json
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wda.ask import AskInbox, parse_ask
from wda.adapters.local_ws import LocalWSAdapter
from wda.bus import MessageBus
from wda.config import AppConfig
from wda.session import SessionState


PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print("PASS " + name)
    else:
        FAIL += 1
        print("FAIL " + name + ("  ← " + detail if detail else ""))


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def post_json(url: str, payload: dict) -> tuple[int, dict]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class Sessions:
    def __init__(self) -> None:
        self.items: dict[str, SessionState] = {}

    def get(self, key: str) -> SessionState:
        if key not in self.items:
            self.items[key] = SessionState(key)
        return self.items[key]


async def main() -> int:
    cfg = AppConfig()
    cfg.web.host = "127.0.0.1"
    cfg.web.port = free_port()
    cfg.web.allow_lan = False

    sessions = Sessions()
    bound = sessions.get("local:api-user")
    bound.employee_id = "code_engineer"
    ordinary = sessions.get("local:ordinary-user")
    pushed: list[tuple[str, str, str]] = []

    async def push_user(text: str, uid: str = "", channel: str = "local", employee_id: str = "") -> None:
        pushed.append((text, uid, employee_id))

    agent = SimpleNamespace(sessions=sessions, push_user=push_user)
    adapter = LocalWSAdapter(MessageBus(), cfg)
    adapter._agent_ref = agent
    inbox = AskInbox()

    bound_ask = parse_ask(
        {"question": "绑定员工的问题", "options": ["A", "B"]},
        "local:api-user",
        employee_id="code_engineer",
    )
    ordinary_ask = parse_ask(
        {"question": "普通用户的问题", "options": ["A", "B"]},
        "local:ordinary-user",
        employee_id="",
    )
    assert bound_ask is not None and ordinary_ask is not None
    inbox.put(bound_ask)

    base = f"http://127.0.0.1:{cfg.web.port}/api/ask/answer?uid=api-user"
    ordinary_url = f"http://127.0.0.1:{cfg.web.port}/api/ask/answer?uid=ordinary-user"

    try:
        with patch("wda.ask.get_inbox", return_value=inbox):
            await adapter.start()

            status, body = await asyncio.to_thread(
                post_json,
                base,
                {"ask_id": bound_ask.id, "picked": "A", "employee_id": "desktop_operator"},
            )
            check("错误员工回答 API 返回 403", status == 403 and body.get("ok") is False)
            check("错误员工不能消费 Ask", inbox.get_by_id("local:api-user", bound_ask.id, "code_engineer") is not None)
            check("错误员工不触发回填", not pushed)

            status, body = await asyncio.to_thread(
                post_json,
                base,
                {"ask_id": bound_ask.id, "picked": "", "employee_id": "code_engineer"},
            )
            check("空选项回答 API 返回 400", status == 400 and body.get("ok") is False)
            check("空选项不会吞 Ask", inbox.get_by_id("local:api-user", bound_ask.id, "code_engineer") is not None)

            status, body = await asyncio.to_thread(
                post_json,
                base,
                {"ask_id": bound_ask.id, "picked": "A"},
            )
            check("缺少 employee_id 时恢复会话员工并成功", status == 200 and body.get("ok") is True)
            check("正确员工回填携带原身份", pushed == [("【已确认】绑定员工的问题\n\n你的回答：\n✓ A\n  B", "api-user", "code_engineer")])
            check("正确回答后 Ask 被消费", inbox.get_by_id("local:api-user", bound_ask.id, "code_engineer") is None)

            status, body = await asyncio.to_thread(
                post_json,
                base,
                {"ask_id": "missing-ask", "picked": "A"},
            )
            check("不存在的 Ask 返回 404", status == 404 and body.get("ok") is False)

            inbox.put(ordinary_ask)
            status, body = await asyncio.to_thread(
                post_json,
                ordinary_url,
                {"ask_id": ordinary_ask.id, "picked": "B"},
            )
            check("普通用户空身份回答仍成功", status == 200 and body.get("ok") is True)
            check("普通用户回填保持空身份", pushed[-1][1:] == ("ordinary-user", ""))
            check("普通用户 Ask 被消费", inbox.get_by_id("local:ordinary-user", ordinary_ask.id, "") is None)
    finally:
        await adapter.stop()

    print()
    print(f"结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
