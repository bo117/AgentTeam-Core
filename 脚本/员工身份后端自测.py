# -*- coding: utf-8 -*-
"""员工身份后端闭环自测，不启动前端、不修改 UI。"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wda.ask import AskInbox, parse_ask
from wda.app import Agent
from wda.plugins.subagent import SubTask, employee_scope
from wda.schemas import AgentResult, InboundMessage, Mode
from wda.security import SecurityGate
from wda.session import SessionManager, SessionState
from wda.schedules import Schedule, ScheduleStore
from wda.toolkit import _employee_tool_policy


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


def test_session_identity(tmp: Path) -> None:
    import wda.session as session_module

    with patch.object(session_module, "_persist_dir", return_value=tmp):
        first = SessionManager()
        state = first.get("local:identity")
        state.employee_id = "desktop_operator"
        state.context_file = "D:/项目/当前.xlsx"
        first.save("local:identity")
        raw = json.loads((tmp / "local_identity.json").read_text(encoding="utf-8"))
        check("会话落盘员工身份", raw["employee_id"] == "desktop_operator")

        restored = SessionManager().get("local:identity")
        check("重启恢复员工身份", restored.employee_id == "desktop_operator")
        check("重启恢复上下文文件", restored.context_file == "D:/项目/当前.xlsx")

        ordinary = SessionManager().get("local:ordinary")
        check("普通用户新会话保持空身份", ordinary.employee_id == "")


def test_employee_binding() -> None:
    agent = object.__new__(Agent)
    cleared: list[str] = []
    agent.gate = SimpleNamespace(clear_session=lambda key: cleared.append(key))
    agent._employee_switches = set()

    ordinary = SessionState("local:ordinary")
    ordinary_msg = InboundMessage(channel="local", sender="ordinary", text="你好")
    check("普通用户无元信息仍为空身份", agent._employee_for_message(ordinary_msg, ordinary) == "")

    bound = SessionState("local:bound")
    bound.employee_id = "code_engineer"
    missing_meta = InboundMessage(channel="local", sender="bound", text="继续")
    check("已绑定会话缺元信息仍恢复员工", agent._employee_for_message(missing_meta, bound) == "code_engineer")

    switched = InboundMessage(
        channel="local", sender="bound", text="切换",
        raw={"meta": {"employee_id": "desktop_operator"}},
    )
    check("显式切换员工会更新绑定", agent._employee_for_message(switched, bound) == "desktop_operator")
    check("显式切换会清理确认状态", cleared == ["local:bound"])
    check("显式切换会标记代码引擎待清理", "local:bound" in agent._employee_switches)


def test_ask_identity(tmp: Path) -> None:
    inbox = AskInbox(tmp)
    ask = parse_ask(
        {"question": "选哪个目录？", "options": ["A", "B"]},
        "local:ask-user",
        employee_id="code_engineer",
    )
    assert ask is not None
    inbox.put(ask)
    restored = AskInbox(tmp)
    check("Ask 员工身份持久化", restored.get_by_id("local:ask-user", ask.id, "code_engineer") is not None)
    check("Ask 错误员工身份拒绝", restored.get_by_id("local:ask-user", ask.id, "desktop_operator") is None)
    check("Ask 正确员工身份可取", restored.peek("local:ask-user", "code_engineer") is ask or
          restored.peek("local:ask-user", "code_engineer") is not None)
    restored.remove("local:ask-user", ask.id, "code_engineer")
    check("Ask 正确身份删除成功", restored.peek("local:ask-user", "code_engineer") is None)

    complex_key = "local:sender_with_under_score/and-slash"
    complex_ask = parse_ask(
        {"question": "复杂会话键的问题", "options": ["A", "B"]},
        complex_key,
        employee_id="code_engineer",
    )
    assert complex_ask is not None
    inbox.put(complex_ask)
    scanned = AskInbox(tmp)
    check("Ask count 扫描复杂会话键", scanned.count() == 1)
    check("Ask count 保留原始会话键", scanned.get_by_id(complex_key, complex_ask.id, "code_engineer") is not None)
    broken = tmp / "local_legacy.json"
    broken.write_text("{not-json", encoding="utf-8")
    check("Ask count 跳过损坏持久化文件", scanned.count() == 1)


def test_security_identity() -> None:
    gate = SecurityGate()
    pending = gate.require_confirm(
        "local:confirm-user", "overwrite_file", {"path": "x"}, "覆盖文件",
        employee_id="desktop_operator",
    )
    check("确认快照保存员工身份", pending.employee_id == "desktop_operator")
    check("错误员工不能确认", not gate.confirm_pending(
        pending.session_key, pending.action, pending.params,
        employee_id="code_engineer",
    ))
    check("正确员工可以确认", gate.confirm_pending(
        pending.session_key, pending.action, pending.params,
        employee_id="desktop_operator",
    ))
    check("确认后旧状态已消费", gate.peek_pending(pending.session_key) is None)


def test_schedule_identity(tmp: Path) -> None:
    import wda.schedules as schedules_module

    tmp.mkdir(parents=True, exist_ok=True)
    with patch.object(schedules_module, "TASKS_DIR", tmp):
        store = ScheduleStore("schedule-user")
        item, err = store.add(
            "每天 09:00 检查工作区",
            channel="local",
            employee_id="desktop_operator",
            sender="schedule-sender",
        )
        check("定时任务创建保存员工身份", not err and item is not None and item.employee_id == "desktop_operator")
        check("定时任务保存原始发送者", item is not None and item.sender == "schedule-sender")
        reloaded = ScheduleStore("schedule-user")
        check("定时任务重启恢复员工身份", reloaded.items[0].employee_id == "desktop_operator")
        check("定时任务重启恢复发送者", reloaded.items[0].sender == "schedule-sender")


def test_schedule_scan(tmp: Path) -> None:
    import wda.schedules as schedules_module

    tmp.mkdir(parents=True, exist_ok=True)
    schedules_module._stores.clear()
    with patch.object(schedules_module, "TASKS_DIR", tmp):
        first = ScheduleStore("scan-user-a")
        second = ScheduleStore("scan-user-b")
        first.add("每天 09:00 A 任务", employee_id="code_engineer", sender="a")
        second.add("每天 09:01 B 任务", employee_id="desktop_operator", sender="b")
        (tmp / "定时任务-损坏.json").write_text("{not-json", encoding="utf-8")
        (tmp / "定时任务-无uid.json").write_text("{\"items\": []}", encoding="utf-8")
        schedules_module._stores.clear()
        stores = schedules_module.all_schedules()
        by_uid = {store.uid: store for store in stores}
        check("定时任务扫描多个用户仓库", {"scan-user-a", "scan-user-b"}.issubset(by_uid))
        check("定时任务扫描恢复员工身份", by_uid["scan-user-a"].items[0].employee_id == "code_engineer")
        check("定时任务扫描恢复不同用户发送者", by_uid["scan-user-b"].items[0].sender == "b")
        check("定时任务扫描跳过损坏和无 uid 文件", "损坏" not in by_uid and "无uid" not in by_uid)


def test_schedule_trigger() -> None:
    now = __import__("datetime").datetime.now()
    schedule = Schedule(
        id=7,
        text="检查工作区",
        kind="daily",
        hour=now.hour,
        minute=now.minute,
        channel="local",
        employee_id="desktop_operator",
        sender="schedule-sender",
        last_run=0,
    )
    published: list[InboundMessage] = []

    class Bus:
        async def publish_inbound(self, msg):
            published.append(msg)

    agent = object.__new__(Agent)
    agent.bus = Bus()
    fake_store = SimpleNamespace(uid="schedule-user", due=lambda: [schedule], mark_run=lambda sid: None)
    with patch("wda.schedules.all_schedules", return_value=[fake_store]):
        count = asyncio.run(agent._schedule_tick())
    msg = published[0] if published else None
    check("定时任务触发一次消息", count == 1 and msg is not None)
    check("定时消息恢复发送者", msg is not None and msg.sender == "schedule-sender")
    check("定时消息传递员工身份", msg is not None and msg.raw["meta"]["employee_id"] == "desktop_operator")


def test_subagent_runner_identity() -> None:
    agent = object.__new__(Agent)
    seen: list[tuple[str, str, str]] = []

    class Bus:
        def __init__(self) -> None:
            self.published = 0

        async def publish_inbound(self, _msg) -> None:
            self.published += 1

    agent.bus = Bus()

    class Handler:
        async def handle(self, ctx):
            from wda.plugins.subagent import current_employee_id
            seen.append((ctx.employee_id, current_employee_id(), ctx.msg.session_key))
            return AgentResult(text="子任务完成", mode=Mode.CHAT)

    async def run(task: SubTask) -> str:
        return await agent._run_subtask(task)

    agent.modes = {Mode.CHAT: Handler()}
    with patch("wda.app.route", return_value=SimpleNamespace(mode=Mode.CHAT, source="test")), \
            patch("wda.device_skills.employee_context", return_value={"id": "code_engineer"}):
        async def exercise() -> None:
            with employee_scope("code_engineer"):
                await run(SubTask(goal="岗位任务", employee_id=""))
            try:
                with employee_scope("code_engineer"):
                    await run(SubTask(goal="越权换岗", employee_id="desktop_operator"))
            except PermissionError:
                pass
            else:
                raise AssertionError("子任务不应允许切换父会话岗位")

        asyncio.run(exercise())

    check("子任务继承父会话员工身份", seen and seen[0][0] == "code_engineer")
    check("子任务 handler 看到同一员工上下文", seen and seen[0][1] == "code_engineer")
    check("子任务使用独立 session", seen and seen[0][2].startswith("local:subagent:"))
    check("runner 不回灌主 bus 入站队列", agent.bus.published == 0)
    source = (ROOT / "wda" / "app.py").read_text(encoding="utf-8")
    subtask = source.split("async def _subtask_chat", 1)[1].split("async def _ui_sink", 1)[0]
    check("员工子任务把用户正文放进消息列表",
          "st.add_user(text)" in subtask
          and subtask.index("st.add_user(text)") < subtask.index("run_tool_loop("))


def test_tool_policy() -> None:
    ordinary_name, ordinary_local, ordinary_mcp = _employee_tool_policy("")
    named_name, named_local, named_mcp = _employee_tool_policy("code_engineer")
    check("普通用户工具箱不受岗位过滤", ordinary_name == "普通对话" and ordinary_local is None and ordinary_mcp is None)
    check("员工工具箱启用岗位过滤", named_name != "普通对话" and named_local is not None and named_mcp is not None)


def main() -> int:
    print("=" * 64)
    print("  员工身份后端闭环自测")
    print("=" * 64)
    with tempfile.TemporaryDirectory(prefix="员工身份-") as td:
        tmp = Path(td)
        test_session_identity(tmp / "会话")
        test_ask_identity(tmp / "询问")
        test_schedule_identity(tmp / "任务")
        test_schedule_scan(tmp / "任务扫描")
    test_employee_binding()
    test_security_identity()
    test_schedule_trigger()
    test_subagent_runner_identity()
    test_tool_policy()
    print()
    print(f"结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
