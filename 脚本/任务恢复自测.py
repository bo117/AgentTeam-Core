#!/usr/bin/env python
"""代码任务检查点/恢复安全回归；仅使用临时工作区和可控模型。"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wda.coding.engine import CodingEngine
import os

os.environ.setdefault("WDA_SELFTEST", "1")  # 自测不拉 MCP 子进程
from wda.coding.tools import ToolCall


def reply(text: str):
    return SimpleNamespace(text=text)


def tool(name: str, **args) -> str:
    return json.dumps({"tool": name, **args}, ensure_ascii=False)


class ControlledAI:
    def __init__(self, answers, fail_at=None, default_done=True):
        self.answers = list(answers)
        self.index = 0
        self.fail_at = fail_at
        self.default_done = default_done

    async def chat(self, *_args, **_kwargs):
        if self.fail_at is not None and self.index == self.fail_at:
            self.index += 1
            raise RuntimeError("可控模型中断")
        if self.index >= len(self.answers):
            if self.default_done:
                return reply(tool("done", summary="完成"))
            return reply("继续分析")
        value = self.answers[self.index]
        self.index += 1
        return reply(value)

    async def chat_json(self, *_args, **_kwargs):
        return {"pass": True, "must_fix": "", "problems": []}


class TaskRecoveryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wda-task-recovery-")
        self.root = Path(self.tmp.name)
        (self.root / "main.py").write_text("x = 1\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def engine(self, ai, owner="owner", **kwargs):
        return CodingEngine(self.root, ai=ai, owner=owner, effort="fast",
                             authorize=lambda *_: None,
                             executor=lambda _cmd, _cwd: (0, "ok"), **kwargs)

    async def test_model_exception_then_new_engine_resumes(self):
        first = self.engine(ControlledAI(["方案", tool("edit_file", path="main.py", find="x = 1", replace="x = 2")], fail_at=2))
        failed = await first.run("把 x 改成 2")
        self.assertFalse(failed.ok)
        self.assertTrue(await first.has_resumable_checkpoint())
        second = self.engine(ControlledAI([tool("done", summary="恢复完成")]))
        result = await second.resume_saved()
        self.assertTrue(result.ok or "恢复完成" in result.summary)
        self.assertIn("恢复完成", result.summary)

    async def test_budget_gets_new_segment(self):
        # 这条测的是「轮数预算耗尽后，恢复段拿到的是**新预算**」，
        # 不是「恢复段可以什么都不做就宣布完成」。
        # >> 原来的第二段只喂了一个 done，于是被引擎的「说完成就完成」
        #    拦截连拦三次（它没改文件、没跑命令、没读文件）-> ok=False。
        #    那是引擎拦对了，不是恢复坏了：没干活就报完成，正是
        #    done 分支要防的事。改测试而不是放松引擎。
        # 现在第二段先读一个文件再 done —— 读文件算「有效动作」，
        # 于是能过 done 检查；而且它能跑好几轮才结束，
        # 恰好证明新预算确实给了（第一段 turns=1 就耗尽了）。
        first = self.engine(ControlledAI(["方案", "普通说明" ], default_done=False))
        first.cfg = {"plan": 1, "turns": 1, "review": False}
        result = await first.run("完成任务")
        self.assertFalse(result.ok)
        self.assertTrue(first.budget_exhausted)
        second = self.engine(ControlledAI([
            tool("read_file", path="main.py"),
            tool("done", summary="新预算完成"),
        ]))
        result = await second.resume_saved()
        self.assertTrue(result.ok)
        self.assertIn("新预算完成", result.summary)

    async def test_resume_still_blocks_bare_done(self):
        """恢复段也不能豁免「什么都没做就说完成」。

        这是上面那条的对照：预算恢复了不等于**门槛**也恢复了。
        没有这条，改测试时很容易把 done 拦截一起放松掉。
        """
        first = self.engine(ControlledAI(["方案", "普通说明"], default_done=False))
        first.cfg = {"plan": 1, "turns": 1, "review": False}
        await first.run("完成任务")
        second = self.engine(ControlledAI([], default_done=True))
        result = await second.resume_saved()
        self.assertFalse(result.ok)
        # 三次之后如实标记未完成，而不是默默放行
        self.assertFalse(second.completed_by_model)
        self.assertIn("不能凭猜测宣布完成", result.summary)

    async def test_cancelled_and_wrong_owner_do_not_resume(self):
        eng = self.engine(ControlledAI(["方案", tool("done", summary="x")]))
        await eng.run("取消任务")
        await eng.discard()
        self.assertFalse(await eng.has_resumable_checkpoint())
        other = self.engine(ControlledAI([]), owner="other")
        self.assertIsNone(await other.load_checkpoint())

    async def test_bad_state_is_rejected_and_task_not_truncated(self):
        eng = self.engine(ControlledAI([]))
        eng.task = "任务" * 5000
        eng.msgs = [{"role": "user", "content": eng.task}]
        eng.phase = "implement"
        await eng._save_checkpoint()
        state = await eng.load_checkpoint()
        self.assertEqual(state["task"], eng.task)
        payload = json.loads(eng.checkpoints.path.read_text(encoding="utf-8"))
        payload["state"]["unknown"] = True
        eng.checkpoints.path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(ValueError):
            await eng.load_checkpoint()

    async def test_verify_cursor_rebuild_and_dependency_change(self):
        eng = self.engine(ControlledAI([]))
        eng.box.touched = ["main.py"]
        commands = ["first", "second"]
        eng._detect_verify_cmds = lambda: commands
        calls = []
        eng.executor = lambda command, cwd: (calls.append(command) or (0, "ok"))
        original = eng._verify
        await original()
        self.assertEqual(calls, ["first", "second"])
        eng._verify_state = {"cmds": commands, "index": 1, "outputs": ["first"],
                             "environment_failed": False, "failed": False,
                             "fingerprint": await eng._fingerprint()}
        calls.clear()
        await original()
        self.assertEqual(calls, ["second"])
        old_fingerprint = await eng._fingerprint()
        (self.root / "main.py").write_text("x = 9\n", encoding="utf-8")
        eng._verify_state = {"cmds": commands, "index": 1, "outputs": ["first"],
                             "environment_failed": False, "failed": False,
                             "fingerprint": old_fingerprint}
        calls.clear()
        await original()
        self.assertEqual(calls, ["first", "second"])

    async def test_unknown_execution_never_replays(self):
        eng = self.engine(ControlledAI([]))
        eng.uncertain_execution = True
        eng.task = "未知执行"
        eng.phase = "verify"
        await eng._save_checkpoint("interrupted", "执行器中断")
        resumed = self.engine(ControlledAI([]))
        result = await resumed.resume_saved()
        self.assertFalse(result.ok)
        self.assertIn("不确定", result.summary)

    async def test_pending_requires_new_confirmation_and_diff_before(self):
        eng = self.engine(ControlledAI([]))
        call = ToolCall("edit_file", {"path": "main.py", "find": "x = 1", "replace": "x = 2"})
        eng.task = "待确认改动"
        eng._pending_call = call
        eng._pending_metadata = eng._pending_snapshot(call)
        await eng._save_checkpoint("paused", "等待确认", call)
        (self.root / "main.py").write_text("x = 7\n", encoding="utf-8")
        resumed = self.engine(ControlledAI([]))
        result = await resumed.resume_saved()
        self.assertFalse(result.ok)
        self.assertIn("文件已变化", result.summary)

    async def test_subprocess_real_file_and_unknown_not_run(self):
        script = self.root / "probe.py"
        script.write_text("print('ok')\n", encoding="utf-8")
        proc = subprocess.run([sys.executable, "-m", "py_compile", str(script)], capture_output=True)
        self.assertEqual(proc.returncode, 0)
        self.assertFalse((self.root / "unknown-ran").exists())


    async def test_mcp_written_survives_checkpoint(self):
        """MCP 产出必须进检查点 —— 2026-10-17 审查补的洞。

        原来 _mcp_written 不进 checkpoint：任务恢复后归零，
        MCP 写过三个文件的任务恢复后一句「做完了」直接空调 done，
        did_work 全空被误判「什么都没做」。
        """
        import tempfile as _tf
        first = self.engine(ControlledAI(["方案"]))
        with _tf.TemporaryDirectory() as td:
            fake = Path(td) / "out.html"
            fake.write_text("x", encoding="utf-8")
            first._mcp_written = [str(fake)]
            first.task = "任务"
            first.phase = "implement"
            first.msgs = [{"role": "user", "content": "任务"}]
            await first._save_checkpoint()
            second = self.engine(ControlledAI([]))
            state = await second.load_checkpoint()
            self.assertIsNotNone(state)
            self.assertEqual(state["mcp_written"], [str(fake)])

            # 拒载对照：mcp_written 混进工作区相对路径必须被校验拦住
            # （它是「工作区外绝对路径」专用账本，混进相对路径=账本被污染）
            bad = self.engine(ControlledAI([]))
            with self.assertRaises(ValueError):
                bad._validate_checkpoint(dict(state, mcp_written=["a/b.html"]))
            # 拒载对照 2：旧 schema（2）的检查点不许悄悄当新的读
            with self.assertRaises(ValueError):
                bad._validate_checkpoint(dict(state, schema=2))


if __name__ == "__main__":
    unittest.main(verbosity=2)
