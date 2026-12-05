from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wda.coding import CodingEngine
from wda.coding.tools import ToolCall
import os

os.environ.setdefault("WDA_SELFTEST", "1")  # 自测不拉 MCP 子进程
from wda.security import NeedConfirmError, PendingAction, Risk


class Gate:
    def __init__(self, *, allow=False, persistent=False):
        self.allow = allow
        self.persistent = persistent
        self.calls = []

    def approve_once(self):
        self.allow = True

    def authorize(self, action, params):
        self.calls.append((action, dict(params)))
        if not self.allow:
            raise NeedConfirmError(PendingAction("s", action, params, Risk.HIGH, "确认"))
        if not self.persistent:
            self.allow = False


class AI:
    def __init__(self, replies, reviews=None):
        self.replies = list(replies)
        self.i = 0
        self.reviews = list(reviews or [])

    async def chat(self, *_args, **_kwargs):
        text = self.replies[self.i]
        self.i += 1
        return SimpleNamespace(text=text)

    async def chat_json(self, *_args, **_kwargs):
        if self.reviews:
            return self.reviews.pop(0)
        return {"pass": True, "must_fix": "", "problems": []}


def tool(name, **kwargs):
    return json.dumps({"tool": name, **kwargs})


async def resume_after_approval(engine, gate):
    gate.approve_once()
    return await engine.resume_confirmed()


async def direct_commands():
    from wda.coding.history import VersionHistory
    from wda.coding.tools import ToolCall
    from wda.coding.workspace import Workspace
    from wda.config import AppConfig
    from wda.modes.base import ModeContext
    from wda.modes.coding.handler import CodingMode
    from wda.modes.system import desktop_ops
    from wda.schemas import InboundMessage
    from wda.security import SecurityGate
    from wda.session import SessionState

    reports = []
    with tempfile.TemporaryDirectory(prefix="版本直连-") as td:
        root = Path(td) / "中文 项目"
        root.mkdir()
        target = root / "示例 文件.py"
        target.write_bytes(b"x = 3\n")
        history = VersionHistory(Workspace(root))
        history.record(target.name, "x = 1\n", "x = 2\n")
        history.record(target.name, "x = 2\n", "x = 3\n")
        cfg = AppConfig()
        cfg.coding.effort = "max"
        cfg.security.delete_allow_roots = [str(root)]
        executions = []

        def real_command(command, cwd, timeout):
            executions.append((command, cwd))
            assert Path(cwd).resolve() == root.resolve()
            assert "compileall" in command or "py_compile" in command
            proc = subprocess.run(command, shell=True, cwd=cwd, capture_output=True, timeout=timeout)
            output = (proc.stdout + proc.stderr).decode("utf-8", "replace")
            return desktop_ops.OpResult(proc.returncode == 0, output, data={"returncode": proc.returncode})

        with (patch("wda.config.get_config", return_value=cfg),
              patch("wda.security.get_config", return_value=cfg),
              patch.object(SecurityGate, "check_profile", return_value=None),
              patch("wda.modes.coding.handler.get_ai", side_effect=AssertionError("版本指令禁止调用 get_ai")) as ai,
              patch("wda.modes.coding.handler.profile_block", side_effect=AssertionError("版本指令不读取档案")),
              patch.object(desktop_ops, "run_command", side_effect=real_command)):
            gate = SecurityGate()
            with patch("wda.security.get_gate", return_value=gate):
                mode = CodingMode()
                msg = InboundMessage(channel="test", sender="版本用户", text="")
                session = SessionState(msg.session_key, context_file=str(root))
                session.add_user("原任务上下文")
                ctx = ModeContext(msg=msg, session=session)
                assert not hasattr(ctx, "cfg")
                original_history = list(session.history)

                async def send(text):
                    ctx.text = text
                    msg.text = text
                    return await mode.handle(ctx)

                def pending(action):
                    item = gate.peek_pending(msg.session_key)
                    assert item is not None and item.action == action
                    assert mode._engines[msg.session_key][1] == item.operation_id
                    return item

                async def confirm(item):
                    assert gate.confirm_pending(msg.session_key, item.action, dict(item.params),
                                                operation_id=item.operation_id)
                    return await mode.resume(ctx, item)

                def clean():
                    assert not mode._engines and gate.peek_pending(msg.session_key) is None
                    assert msg.session_key not in gate._approved

                # 前端原始路径、中文空格、三种引号与无路径上下文都走原 pick_root。
                for prefix in (str(root), f'"{root}"', f"'{root}'", f"“{root}”", ""):
                    result = await send(prefix + " 代码历史")
                    assert result.ok and "v000001" in result.text and "v000002" in result.text
                    clean()
                result = await send(f"{root} 代码 diff")
                assert result.ok and "-x = 2" in result.text and "+x = 3" in result.text
                result = await send("代码 diff v000001")
                assert result.ok and "-x = 1" in result.text and "+x = 2" in result.text
                result = await send("代码 diff v000001 v000002")
                assert result.ok and "-x = 2" in result.text and "+x = 3" in result.text
                assert not executions and len(history.records()) == 2
                assert list(session.history) == original_history and session.context_file == str(root)
                reports.append("历史/最新diff/单版本/双版本/中文空格及引号/查询不验证不污染")

                # 未确认不落盘；动作、参数、operation_id 必须精确匹配。
                result = await send(f"{root} 代码恢复 v000001")
                first = pending("fs.overwrite")
                engine = mode._engines[msg.session_key][0]
                workflow = engine._workflow
                assert engine.ai is None and result.error == "coding-confirmation-required"
                assert target.read_bytes() == b"x = 3\n" and len(history.records()) == 2
                assert first.params["side"] == "after"
                assert first.params["version"] == "v000001"
                assert first.params["path"] == str(target.resolve())
                assert first.params["current_sha256"] == history.sha256(b"x = 3\n")
                assert first.params["restore_sha256"] == history.sha256(b"x = 2\n")
                assert not gate.confirm_pending(msg.session_key, first.action, first.params, operation_id="错误任务")
                assert not gate.confirm_pending(msg.session_key, "fs.delete", first.params, operation_id=first.operation_id)
                assert not gate.confirm_pending(msg.session_key, first.action, {**first.params, "side": "before"}, operation_id=first.operation_id)
                # 不批准就续跑会再次挂起，仍为同一调用栈；可多次确认。
                for _ in range(3):
                    result = await mode.resume(ctx, first)
                    first = pending("fs.overwrite")
                    assert engine._workflow is workflow and target.read_bytes() == b"x = 3\n"
                result = await confirm(first)
                verify = pending("cmd.run")
                assert target.read_bytes() == b"x = 2\n" and len(history.records()) == 3
                assert not executions and "恢复已执行，验证未完成" in result.text
                assert engine._workflow is workflow and verify.operation_id == first.operation_id
                assert verify.params["cwd"] == str(root.resolve())
                assert verify.params["timeout"] == cfg.coding.verify_timeout
                assert not gate.confirm_pending(msg.session_key, verify.action,
                                                {**verify.params, "command": "python other.py"},
                                                operation_id=verify.operation_id)
                for _ in range(2):
                    result = await mode.resume(ctx, verify)
                    verify = pending("cmd.run")
                    assert engine._workflow is workflow and len(history.records()) == 3
                    assert not executions and target.read_bytes() == b"x = 2\n"
                result = await confirm(verify)
                assert result.ok and "验证" in result.text and "通过" in result.text
                assert len(executions) == 1 and engine._workflow is None
                assert list(root.rglob("*.pyc"))
                clean()
                reports.append("真实Gate恢复after/精确授权/反复确认/同栈验证再确认/真实子进程语法检查")

                result = await send("代码撤销 v000001")
                undo = pending("fs.overwrite")
                assert undo.params["side"] == "before"
                result = await confirm(undo)
                assert target.read_bytes() == b"x = 1\n"
                result = await confirm(pending("cmd.run"))
                assert result.ok and len(history.records()) == 4
                clean()
                reports.append("撤销before真实落盘并验证")

                # 未确认写与已批准但尚未消费的授权均应取消；查询替换旧 entry。
                for query in ("代码历史", "代码 diff"):
                    await send("代码恢复 v000001")
                    old = pending("fs.overwrite")
                    old_engine = mode._engines[msg.session_key][0]
                    if query.endswith("diff"):
                        assert gate.confirm_pending(msg.session_key, old.action, old.params, operation_id=old.operation_id)
                    result = await send(query)
                    assert result.ok and old_engine._workflow is None
                    assert target.read_bytes() == b"x = 1\n" and len(history.records()) == 4
                    assert (await mode.resume(ctx, old)).error == "coding-expired"
                    clean()
                await send("代码恢复 v000001")
                await mode.cancel(msg.session_key)
                clean()
                # handler 无 pending 后仍调用 cancel，也必须清理游离授权。
                orphan = gate.require_confirm(msg.session_key, "fs.overwrite", {}, "取消测试",
                                              mode="coding", operation_id="游离任务")
                assert gate.confirm_pending(msg.session_key, orphan.action, orphan.params, operation_id=orphan.operation_id)
                await mode.cancel(msg.session_key)
                clean()
                reports.append("查询替换旧任务/取消待确认及未消费授权/无entry取消清理")

                await send("代码恢复 v000001")
                expired = pending("fs.overwrite")
                expired.created_at -= expired.ttl + 1
                assert not gate.confirm_pending(msg.session_key, expired.action, expired.params, operation_id=expired.operation_id)
                assert (await mode.resume(ctx, expired)).error == "coding-expired"
                clean()
                await send("代码恢复 v000001")
                changed = pending("fs.overwrite")
                target.write_bytes(b"x = 9\n")
                result = await confirm(changed)
                assert not result.ok and target.read_bytes() == b"x = 9\n"
                assert len(history.records()) == 4
                clean()
                reports.append("过期确认/等待期间外部修改拒绝恢复")

                empty = Path(td) / "空白 项目"
                empty.mkdir()
                for suffix in ("代码历史", "代码 diff"):
                    result = await send(f"{empty} {suffix}")
                    assert "暂无版本记录" in result.text
                    clean()
                for text in ("代码恢复", "代码 diff vbad", "代码撤销 v000001 v000002"):
                    assert (await send(text)).error == "coding-version-command-invalid"
                assert (await send("代码恢复 v999999")).error == "coding-not-done"
                clean()
                reports.append("空历史明确提示/非法格式及不存在版本不调模型")

                # 没有验证器的恢复：真实落盘，但不能报完成；仍不调用评审。
                plain = root / "说明.txt"
                plain.write_bytes(b"new\n")
                record = history.record(plain.name, "old\n", "new\n")
                result = await send("代码撤销 " + record["version"])
                result = await confirm(pending("fs.overwrite"))
                assert not result.ok and "恢复已执行，但验证未完成" in result.text
                assert "已完成" not in result.text and plain.read_bytes() == b"old\n"
                clean()
                reports.append("无验证器恢复已执行但验证未完成，不冒报完成")

                # 直接 engine.run_tool：缺失 executor 仍保留恢复状态并说明未验证。
                engine = CodingEngine(root, ai=None, effort="max", authorize=mode._make_authorizer(ctx, msg.session_key, "直连引擎"))
                result = await engine.run_tool(ToolCall("restore", {"version": "v000001"}))
                item = gate.peek_pending(msg.session_key)
                assert result.pending is item and item is not None
                assert gate.confirm_pending(msg.session_key, item.action, item.params, operation_id=item.operation_id)
                result = await engine.resume_confirmed()
                assert not result.ok and result.verify_status == "incomplete" and "没有命令执行器" in result.verify_output
                assert target.read_bytes() == b"x = 2\n" and engine._workflow is None
                gate.clear_coding(msg.session_key, "直连引擎")
                clean()
                ai.assert_not_called()
                reports.append("run_tool无执行器如实报告/get_ai全程零调用")

                # 真正语法错误必须由真实子进程判失败，不得靠模型或伪退出码。
                target.write_bytes(b"x = 2\n")
                broken = history.record(target.name, "x = 2\n", "x = (\n")
                result = await send("代码恢复 " + broken["version"])
                result = await confirm(pending("fs.overwrite"))
                before_exec = len(executions)
                result = await confirm(pending("cmd.run"))
                assert not result.ok and "验证未通过" in result.text
                assert "SyntaxError" in result.text and len(executions) == before_exec + 1
                clean()
                reports.append("真实subprocess语法失败不报完成")

                # 已落盘、验证仍待确认时取消，保留文件但彻底释放续跑与授权。
                result = await send("代码恢复 v000001")
                await confirm(pending("fs.overwrite"))
                verify = pending("cmd.run")
                cancel_engine = mode._engines[msg.session_key][0]
                before_exec = len(executions)
                await mode.cancel(msg.session_key)
                assert cancel_engine._workflow is None and target.read_bytes() == b"x = 2\n"
                assert not gate.confirm_pending(msg.session_key, verify.action, verify.params, operation_id=verify.operation_id)
                assert len(executions) == before_exec
                clean()
                ai.assert_not_called()
                reports.append("恢复落盘后取消待验证，不执行残留命令")
    print("版本直连真实安全Gate回归通过：")
    for report in reports:
        print("  PASS " + report)


async def main():
    # 多语言验证必须保留游标：两条不同命令各自只执行一次，逐次授权后自然完成。
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "a.py").write_text("x = 1\n", encoding="utf-8")
        (root / "b.js").write_text("const x = 1;\n", encoding="utf-8")
        gate = Gate()
        verify_ai = AI(["方案", tool("edit_file", path="a.py", find="x = 1", replace="x = 2"),
                        tool("done", summary="完成")])
        verify_execs = []

        def verify_executor(command, cwd):
            verify_execs.append(command)
            return (0, f"ok:{command}")

        verify_eng = CodingEngine(root, ai=verify_ai, executor=verify_executor,
                                 effort="fast")
        verify_eng.box.authorize = gate.authorize
        original_detect = verify_eng._detect_verify_cmds
        verify_eng._detect_verify_cmds = lambda: ["python -m compileall -q ./a.py",
                                                   "node --check ./b.js"]
        first = await verify_eng.run("修改并逐条验证")
        assert first.pending is not None and verify_execs == []
        second = await resume_after_approval(verify_eng, gate)
        assert second.pending is not None and len(verify_execs) == 0
        third = await resume_after_approval(verify_eng, gate)
        assert third.pending is not None and len(verify_execs) == 1
        assert "compileall" in verify_execs[0]
        final = await resume_after_approval(verify_eng, gate)
        assert final.ok and final.verified and len(verify_execs) == 2
        assert verify_eng._workflow is None and verify_ai.i == 3
        verify_eng._detect_verify_cmds = original_detect

        run_gate = Gate()
        run_execs = []

        def run_executor(command, cwd):
            run_execs.append((command, cwd))
            return (0, "run-ok")

        run_eng = CodingEngine(root, ai=None, executor=run_executor, effort="fast")
        run_eng.box.authorize = run_gate.authorize
        run_pending = await run_eng.run_tool(ToolCall("run", {"command": "echo run", "cwd": "."}))
        assert run_pending.pending is not None and run_execs == []
        run_done = await resume_after_approval(run_eng, run_gate)
        assert run_done.ok and run_done.pending is None and len(run_execs) == 1
        assert "退出码 0" in run_done.summary
        print("续跑回归通过：多语言两条验证命令逐次授权且各执行一次，工具run暂停不吞")

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        target = root / "a.py"
        target.write_text("x = 1\n", encoding="utf-8")

        # 两处修改、两次写确认，再对引擎强制验证作第三次确认；批准后不重生成模型调用。
        gate = Gate()
        ai = AI([
            "方案",
            tool("edit_file", path="a.py", find="x = 1", replace="x = 2"),
            tool("edit_file", path="a.py", find="x = 2", replace="x = 3"),
            tool("done", summary="完成"),
        ])
        eng = CodingEngine(root, ai=ai, executor=lambda _cmd, _cwd: (0, "ok"), effort="fast")
        eng.box.authorize = gate.authorize

        first = await eng.run("连续修改")
        assert first.pending is not None and target.read_text() == "x = 1\n"
        second = await resume_after_approval(eng, gate)
        assert second.pending is not None and target.read_text() == "x = 2\n"
        third = await resume_after_approval(eng, gate)
        assert third.pending is not None and target.read_text() == "x = 3\n"
        final = await resume_after_approval(eng, gate)
        assert final.pending is None and final.verified and target.read_text() == "x = 3\n"
        assert eng._workflow is None and ai.i == 4

        # max 档独立评审必须实际调用，且通过后才算完成。
        target.write_text("x = 3\n", encoding="utf-8")
        review_ai = AI(
            ["方案一", "方案二", "方案三", "采用方案三",
             tool("edit_file", path="a.py", find="x = 3", replace="x = 4"),
             tool("done", summary="评审完成")],
            reviews=[{"pass": True, "must_fix": "", "problems": []}],
        )
        review_gate = Gate(allow=True, persistent=True)
        review_eng = CodingEngine(root, ai=review_ai,
                                  executor=lambda _cmd, _cwd: (0, "ok"), effort="max")
        review_eng.box.authorize = review_gate.authorize
        reviewed = await review_eng.run("修改并评审")
        assert reviewed.ok and reviewed.verified and review_ai.reviews == []

        # 取消/丢弃释放生成器；未确认的写操作不能落盘，也不能续跑。
        target.write_text("x = 4\n", encoding="utf-8")
        cancel_gate = Gate()
        cancel_eng = CodingEngine(
            root, ai=AI(["方案", tool("edit_file", path="a.py", find="x = 4", replace="x = 5")]), effort="fast"
        )
        cancel_eng.box.authorize = cancel_gate.authorize
        pending = await cancel_eng.run("取消修改")
        assert pending.pending is not None and target.read_text() == "x = 4\n"
        await cancel_eng.discard()
        expired = await cancel_eng.resume_confirmed()
        assert not expired.ok and target.read_text() == "x = 4\n"

        # 确认对象失效后不得恢复。
        expire_gate = Gate()
        expire_eng = CodingEngine(
            root, ai=AI(["方案", tool("edit_file", path="a.py", find="x = 4", replace="x = 6")]), effort="fast"
        )
        expire_eng.box.authorize = expire_gate.authorize
        expired_pending = await expire_eng.run("过期修改")
        expired_pending.pending.created_at -= expired_pending.pending.ttl + 1
        result = await expire_eng.resume_confirmed()
        assert not result.ok and expire_eng._workflow is None and target.read_text() == "x = 4\n"

    print("续跑自测通过：多修改、多确认、验证再确认、独立评审、取消清理、过期不恢复")
    await direct_commands()


if __name__ == "__main__":
    asyncio.run(main())
