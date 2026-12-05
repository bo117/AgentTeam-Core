"""真实 CodingMode/SecurityGate/app 的离线恢复接线回归。"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wda.app import Agent
from wda.coding.checkpoint import CheckpointStore
from wda.coding.workspace import Workspace
from wda.config import AppConfig
from wda.modes.base import ModeContext
from wda.modes.coding.handler import CodingMode, _resume_command
from wda.modes.system import desktop_ops
from wda.router import route_by_rules
from wda.schemas import InboundMessage, Mode
from wda.security import SecurityGate
from wda.session import SessionManager, SessionState


def tool(name, **args):
    return json.dumps({"tool": name, **args})


class Model:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = 0

    async def chat(self, *_args, **_kwargs):
        self.calls += 1
        assert self.replies, "模型收到多余调用"
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return SimpleNamespace(text=reply)

    async def chat_json(self, *_args, **_kwargs):
        raise AssertionError("fast 模式不应请求评审")


async def main():
    reports = []
    executions = []
    cfg = AppConfig()
    cfg.ai.api_key = ""
    cfg.ai.first_reply_budget = 60
    cfg.coding.effort = "fast"
    sessions = SessionManager()

    def real_command(command, cwd, timeout):
        assert "compileall" in command or "py_compile" in command, command
        result = subprocess.run(command, shell=True, cwd=cwd, capture_output=True, timeout=timeout)
        executions.append((command, cwd, result.returncode))
        return desktop_ops.OpResult(result.returncode == 0,
                                    (result.stdout + result.stderr).decode("utf-8", "replace"),
                                    data={"returncode": result.returncode})

    with tempfile.TemporaryDirectory(prefix="恢复接线-") as td, ExitStack() as stack:
        root = Path(td) / "中文 项目"
        root.mkdir()
        target = root / "a.py"
        target.write_text("x = 1\n", encoding="utf-8")
        for name in ("wda.config.get_config", "wda.security.get_config", "wda.app.get_config"):
            stack.enter_context(patch(name, return_value=cfg))
        stack.enter_context(patch("wda.app.get_sessions", return_value=sessions))
        stack.enter_context(patch("wda.modes.coding.handler.profile_block", return_value=""))
        stack.enter_context(patch("wda.preamble.denied_keywords", return_value=None))
        stack.enter_context(patch.object(desktop_ops, "run_command", side_effect=real_command))
        stack.enter_context(patch("wda.app.get_ai", side_effect=AssertionError("app 不应调用模型")))
        stack.enter_context(patch("wda.router.get_ai", side_effect=AssertionError("路由不应调用模型")))
        getter = stack.enter_context(patch("wda.modes.coding.handler.get_ai"))
        gate = SecurityGate()
        stack.enter_context(patch("wda.security.get_gate", return_value=gate))
        stack.enter_context(patch("wda.app.get_gate", return_value=gate))

        msg = InboundMessage(channel="local", sender="恢复接线用户", text="")
        session = SessionState(msg.session_key)
        mode = CodingMode()
        store = CheckpointStore(Workspace(root), msg.session_key)

        async def send(text, current=None):
            msg.text = text
            return await (current or mode).handle(ModeContext(msg=msg, session=session, text=text))

        async def approve(current=None):
            item = gate.peek_pending(msg.session_key)
            assert item is not None
            assert gate.confirm_pending(msg.session_key, item.action, item.params,
                                        operation_id=item.operation_id)
            return await (current or mode).resume(ModeContext(msg=msg, session=session), item)

        def clean(current=None):
            assert not (current or mode)._engines
            assert gate.peek_pending(msg.session_key) is None
            assert msg.session_key not in gate._approved

        getter.return_value = Model("方案", ConnectionError("可控断网"))
        result = await send(f'"{root}" 修改代码')
        failed = store.load()
        assert not result.ok and failed["status"] == "failed"
        assert failed["task"] == f'"{root}" 修改代码'
        assert session.context_file == str(root.resolve())
        clean()
        reports.append("首次 model_fail 保留 failed，工作区在执行前已绑定")

        before = store.path.read_bytes()
        content = target.read_bytes()
        with patch("wda.modes.coding.handler.get_ai", side_effect=AssertionError("本地命令禁止 get_ai")):
            for text in ("代码任务状态", f'代码任务状态 "{root}"', f'“{root}” 代码任务状态'):
                result = await send(text)
                assert result.ok and "failed" in result.text and "累计轮" in result.text
                assert failed["task"] in result.text and "阶段" in result.text and "文件" in result.text
            assert (await send("代码历史")).ok
            diff_result = await send("代码 diff")
            # 该项目还没有任何版本记录；diff 必须明确报错而不是假装成功。
            assert not diff_result.ok and "暂无版本记录" in diff_result.text
        assert store.path.read_bytes() == before and target.read_bytes() == content
        reports.append("状态/历史/diff 零 get_ai、文件和失败快照逐字节不变")

        mode = CodingMode()
        getter.return_value = Model(tool("edit_file", path="a.py", find="x = 1", replace="x = 2"),
                                    tool("done", summary="恢复完成"))
        result = await send("代码继续")
        first = gate.peek_pending(msg.session_key)
        assert result.error == "coding-confirmation-required" and first is not None
        old_engine = mode._engines[msg.session_key][0]
        old_operation = first.operation_id
        # 暂停栈上接续：保存/释放旧栈，并重新请求同一写操作的确认。
        getter.return_value = Model(tool("edit_file", path="a.py", find="x = 1", replace="x = 2"),
                                    tool("done", summary="恢复完成"))
        result = await send(f'"{root}" 代码继续')
        second = gate.peek_pending(msg.session_key)
        assert result.error == "coding-confirmation-required" and second is not None
        assert second.operation_id != old_operation and second.confirmation_id != first.confirmation_id
        assert old_engine._workflow is None and store.load()["status"] == "paused"
        assert not gate.confirm_pending(msg.session_key, first.action, first.params, operation_id=old_operation)
        result = await approve()
        assert result.error == "coding-confirmation-required"
        assert target.read_text(encoding="utf-8") == "x = 2\n"
        result = await approve()
        assert result.ok and executions[-1][2] == 0
        assert store.load()["status"] == "completed"
        assert store.load()["turns"] > failed["turns"]
        clean()
        reports.append("mode 重建恢复真正成功；paused 接续换 operation/编号，真实 subprocess 验证，completed 未被取消")

        with patch("wda.modes.coding.handler.get_ai", side_effect=AssertionError("完成状态禁止模型")):
            assert "completed" in (await send("代码任务状态")).text
        getter.return_value = Model("方案", tool("edit_file", path="a.py", find="x = 2", replace="x = 2 # 保留改动"),
                                    ConnectionError("确认后断网"))
        assert (await send(f'"{root}" 修改代码')).error == "coding-confirmation-required"
        assert (await approve()).error == "coding-confirmation-required"
        result = await approve()
        assert not result.ok and store.load()["status"] == "failed"
        clean()
        failed_snapshot = store.path.read_bytes()
        with patch("wda.modes.coding.handler.get_ai", side_effect=AssertionError("直接恢复禁止模型")):
            assert (await send("代码恢复 v000001")).error == "coding-confirmation-required"
            assert mode._engines[msg.session_key][0].checkpoints is None
            assert (await approve()).error == "coding-confirmation-required"
            assert (await approve()).ok
        assert store.path.read_bytes() == failed_snapshot
        target.write_text("x = 2\n", encoding="utf-8")
        reports.append("resume 确认后 model_fail 仍释放 entry/gate，failed 不被覆盖；完成状态本地可查")
        reports.append("direct restore 不持久化任务状态，原 failed 快照逐字节保留")

        getter.return_value = Model("方案", ConnectionError("再次断网"))
        await send(f'"{root}" 修改代码')
        with patch("wda.modes.coding.handler.get_ai", side_effect=AssertionError("放弃禁止 get_ai")):
            assert (await send("代码放弃")).ok
        assert store.load()["status"] == "cancelled" and store.load()["reason"] == "abandoned"
        getter.return_value = Model()
        result = await send("代码继续", CodingMode())
        assert not result.ok and "不能恢复" in result.text and getter.return_value.calls == 0
        clean()
        reports.append("本地放弃写 cancelled/abandoned 终态，不能继续")

        store.path.write_bytes(b'{broken json')
        broken = store.path.read_bytes()
        for text in ("代码继续", "代码任务状态", "代码放弃"):
            result = await send(text)
            assert not result.ok and ("失败" in result.text or "无效" in result.text)
            assert store.path.read_bytes() == broken
            clean()
        reports.append("坏 JSON 的恢复/状态/放弃均明确报错，不覆盖旧数据")

        # 活跃栈防重入：实际在模型调用处挂起，而非伪造 _driving。
        started = asyncio.Event()
        blocker = asyncio.Event()

        class BlockingModel(Model):
            async def chat(self, *_args, **_kwargs):
                if not self.calls:
                    self.calls += 1
                    return SimpleNamespace(text="方案")
                started.set()
                await blocker.wait()
                return SimpleNamespace(text=tool("done", summary="完成"))

        getter.return_value = BlockingModel()
        running = asyncio.create_task(send(f'"{root}" 修改代码'))
        await asyncio.wait_for(started.wait(), 10)
        active_entry = mode._engines[msg.session_key]
        workflow = active_entry[0]._workflow
        result = await send("代码继续")
        assert result.error == "coding-busy"
        assert mode._engines[msg.session_key] is active_entry and active_entry[0]._workflow is workflow
        running.cancel()
        result = await running
        assert "已打断" in result.text and store.load()["status"] == "interrupted"
        clean()
        reports.append("真实 active 重入不关闭旧栈；CancelledError 仅释放，interrupted 保留")

        # 真实 app 链路：新消息接续不能把 pending 快照变成 cancelled。
        agent = Agent()
        outputs = []

        async def outbound(message):
            outputs.append(message)

        agent.bus.register_outbound("local", outbound)
        sender = "app恢复用户"
        app_key = f"local:{sender}"
        app_store = CheckpointStore(Workspace(root), app_key)

        async def app_send(text):
            await agent._handle(InboundMessage(channel="local", sender=sender, text=text))
            return outputs[-1]

        getter.return_value = Model("方案", tool("edit_file", path="a.py", find="x = 2", replace="x = 3"),
                                    tool("done", summary="完成"))
        await app_send(f'"{root}" 修改代码')
        old_pending = gate.peek_pending(app_key)
        assert old_pending is not None and app_store.load()["status"] == "paused"
        snapshot = app_store.path.read_bytes()
        with patch("wda.modes.coding.handler.get_ai", side_effect=AssertionError("app 状态禁止模型")):
            status = await app_send("代码任务状态")
        assert "paused" in status.text and gate.peek_pending(app_key) is old_pending
        assert app_store.path.read_bytes() == snapshot
        getter.return_value = Model(tool("edit_file", path="a.py", find="x = 2", replace="x = 3"),
                                    tool("done", summary="完成"))
        agent.sessions.get(app_key).switch_mode(Mode.SYSTEM)
        await app_send('代码继续')
        new_pending = gate.peek_pending(app_key)
        assert new_pending is not None and new_pending.operation_id != old_pending.operation_id
        assert new_pending.confirmation_id != old_pending.confirmation_id
        assert app_store.load()["status"] == "paused"
        await app_send(f"确认执行 {new_pending.confirmation_id}")
        verification = gate.peek_pending(app_key)
        assert verification is not None and verification.action == "cmd.run"
        done = await app_send(f"确认执行 {verification.confirmation_id}")
        assert "已完成" in done.text and app_store.load()["status"] == "completed"
        assert target.read_text(encoding="utf-8") == "x = 3\n"
        reports.append("app pending 状态只读；显式粘性下代码继续重新授权，经真实确认/验证 completed")

        for command in ("代码放弃", "取消"):
            getter.return_value = Model("方案", tool("edit_file", path="a.py", find="x = 3", replace="x = 4"))
            await app_send(f'"{root}" 修改代码')
            assert gate.peek_pending(app_key) is not None
            await app_send(command)
            assert gate.peek_pending(app_key) is None
            assert not agent.modes[Mode.CODING]._engines
            assert app_store.load()["reason"] == "abandoned"
            assert app_store.load()["status"] in {"cancelled", "abandoned"}
            assert target.read_text(encoding="utf-8") == "x = 3\n"
        reports.append("app pending 的代码放弃/明确取消均终态且不执行文件修改")

        for command in ("代码继续", "代码恢复任务", "继续上次代码任务", "恢复代码任务", "恢复任务"):
            for text in (command, f'{command} "{root}"', f"'{root}' {command}"):
                assert _resume_command(text) is not None
                assert route_by_rules(text).mode is Mode.CODING
        assert _resume_command("继续") is None and _resume_command("继续聊聊") is None
        decision = route_by_rules("继续")
        assert decision is None or decision.mode is not Mode.CODING
        reports.append("精确恢复命令及前/后置引号绝对路径；裸继续不强制 coding")

    print("恢复接线自测报告")
    for report in reports:
        print("  PASS " + report)
    print(f"全部通过；真实 subprocess 执行 {len(executions)} 次")


if __name__ == "__main__":
    asyncio.run(main())
