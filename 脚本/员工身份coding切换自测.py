# -*- coding: utf-8 -*-
"""coding 引擎在员工身份切换时的清理边界自测。"""
from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wda.app import Agent
from wda.modes.coding.handler import CodingMode
from wda.schemas import InboundMessage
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


async def main() -> int:
    agent = object.__new__(Agent)
    agent._employee_switches = set()
    agent.gate = SimpleNamespace(
        clear_session=lambda _key: None,
        clear_coding=AsyncMock(),
    )
    mode = CodingMode()
    agent.modes = {"coding": mode}

    session = SessionState("local:coder")
    session.employee_id = "code_engineer"
    old_engine = SimpleNamespace(
        _driving=False,
        discard=AsyncMock(),
        release=AsyncMock(),
        employee_id="code_engineer",
    )
    mode._engines[session.key] = (old_engine, "old-operation")

    switched = InboundMessage(
        channel="local", sender="coder", text="切换身份",
        raw={"meta": {"employee_id": "desktop_operator"}},
    )
    with patch("wda.ask.get_inbox") as inbox_get:
        inbox_get.return_value.drop = lambda _key: None
        current = agent._employee_for_message(switched, session)
        check("coding 切换消息更新会话员工", current == "desktop_operator")
        check("coding 切换标记延迟清理", session.key in agent._employee_switches)

    # 身份切换后由 App 在下一处理点调用相同的 cancel 路径；这里直接
    # 运行真实 CodingMode.cancel，确认旧引擎不会继续留在会话映射中。
    await mode.cancel(session.key, preserve_checkpoint=True, reason="身份切换")
    check("coding cancel 释放旧引擎", old_engine.discard.await_count == 1)
    check("coding cancel 删除旧引擎入口", session.key not in mode._engines)

    replacement = SimpleNamespace(
        _driving=False,
        discard=AsyncMock(),
        release=AsyncMock(),
        employee_id="desktop_operator",
    )
    mode._engines[session.key] = (replacement, "new-operation")
    await mode._cleanup_entry(session.key, mode._engines[session.key])
    check("新引擎正常清理不影响其他会话", session.key not in mode._engines)
    check("新引擎释放一次", replacement.release.await_count == 1)

    print()
    print(f"结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
