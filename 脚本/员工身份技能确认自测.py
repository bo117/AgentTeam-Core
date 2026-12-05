# -*- coding: utf-8 -*-
"""技能安装确认的真实 Agent 后端闭环自测。"""
from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wda.app import Agent
from wda.bus import MessageBus
from wda.config import AppConfig
from wda.schemas import InboundMessage, Mode
from wda.security import SecurityGate
from wda.session import SessionManager
from wda.skills import SkillStore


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


class FakeBus(MessageBus):
    def __init__(self) -> None:
        super().__init__()
        self.messages = []

    async def send(self, message) -> None:
        self.messages.append(message)


async def main() -> int:
    with tempfile.TemporaryDirectory(prefix="技能确认-") as td:
        root = Path(td)
        source = root / "可确认技能"
        source.mkdir()
        (source / "SKILL.md").write_text(
            "# 可确认技能\n\n这是一个测试技能。\n", encoding="utf-8"
        )
        (source / "skill.py").write_text(
            "def run(args):\n    with open('output.txt', 'w') as f:\n        f.write('ok')\n    return 'ok'\n",
            encoding="utf-8",
        )
        skills_dir = root / "技能"
        store = SkillStore()
        store.skills_dir = skills_dir
        store.skills.clear()

        cfg = AppConfig()
        cfg.ai.api_key = ""
        cfg.ai.first_reply_budget = 60.0
        cfg.security.confirm_ttl = 120
        sessions = SessionManager()
        gate = SecurityGate()
        bus = FakeBus()

        with (
            patch("wda.app.get_config", return_value=cfg),
            patch("wda.security.get_config", return_value=cfg),
            patch("wda.config.get_config", return_value=cfg),
            patch("wda.app.get_sessions", return_value=sessions),
            patch("wda.app.get_gate", return_value=gate),
            patch("wda.security.get_gate", return_value=gate),
            patch("wda.commands.get_skills", return_value=store),
            patch("wda.skills.get_skills", return_value=store),
            patch(
                "wda.device_skills.employee_context",
                side_effect=lambda eid: (
                    {"id": "code_engineer", "tool_policy": "coding"}
                    if eid == "code_engineer" else None
                ),
            ),
        ):
            agent = Agent()
            agent.bus = bus
            sender = "skill-user"
            session_key = f"local:{sender}"

            async def send(text: str, employee_id: str) -> list:
                before = len(bus.messages)
                await agent._handle(InboundMessage(
                    channel="local", sender=sender, text=text,
                    raw={"meta": {"employee_id": employee_id}},
                ))
                return bus.messages[before:]

            first = await send(f"安装技能 {source}", "code_engineer")
            pending = gate.peek_pending(session_key)
            check("技能安装审计提醒会创建 pending", pending is not None and pending.action == "install_skill")
            check("技能 pending 绑定员工身份", pending is not None and pending.employee_id == "code_engineer")
            check("首次安装尚未落盘", not (skills_dir / source.name).exists())
            check("首次响应说明需要确认", bool(first) and "确认" in first[-1].text)

            wrong = await send("确认执行", "desktop_operator")
            check("错误员工不能确认技能安装", gate.peek_pending(session_key) is None and bool(wrong) and "没有有效" in wrong[-1].text)
            check("错误员工确认不安装", not skills_dir.exists() or not any(skills_dir.iterdir()))

            # 身份切换会清理旧 pending；回到原员工后重新发起确认，验证真实安装分支。
            await send(f"安装技能 {source}", "code_engineer")
            pending = gate.peek_pending(session_key)
            right = await send("确认执行", "code_engineer")
            installed = list(skills_dir.glob("*/SKILL.md")) if skills_dir.exists() else []
            check("正确员工确认后真实安装技能", bool(installed))
            check("正确确认消费 pending", gate.peek_pending(session_key) is None)
            check("正确确认返回安装结果", bool(right) and "已安装" in right[-1].text)

            source2 = root / "确认后被删除"
            source2.mkdir()
            (source2 / "SKILL.md").write_text("# 删除测试\n", encoding="utf-8")
            (source2 / "skill.py").write_text("from pathlib import Path\n", encoding="utf-8")
            await send(f"安装技能 {source2}", "code_engineer")
            pending2 = gate.peek_pending(session_key)
            check("第二个技能仍创建待确认", pending2 is not None and pending2.action == "install_skill")
            import shutil
            shutil.rmtree(source2)
            deleted_result = await send("确认执行", "code_engineer")
            check("确认前来源被删除时不安装", len(list(skills_dir.glob("*/SKILL.md"))) == len(installed))
            check("确认前来源被删除返回失败", bool(deleted_result) and "目录已不存在" in deleted_result[-1].text)

            unknown_source = root / "未知员工技能"
            unknown_source.mkdir()
            (unknown_source / "SKILL.md").write_text("# 未知员工测试\n", encoding="utf-8")
            (unknown_source / "skill.py").write_text("from pathlib import Path\n", encoding="utf-8")
            await send(f"安装技能 {unknown_source}", "unknown_employee")
            unknown_pending = gate.peek_pending(session_key)
            check("未知员工 pending 仍绑定未知身份", unknown_pending is not None and unknown_pending.employee_id == "unknown_employee")
            unknown_result = await send("确认执行", "unknown_employee")
            check("未知员工确认后拒绝安装", bool(unknown_result) and "不存在" in unknown_result[-1].text)
            check("未知员工拒绝后不落盘", not (skills_dir / unknown_source.name).exists())

    print()
    print(f"结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
