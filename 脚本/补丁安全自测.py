#!/usr/bin/env python
"""补丁安全离线回归：真实 SecurityGate、临时项目、真实验证子进程，无外部 API。"""
from __future__ import annotations

import asyncio
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wda.coding.engine import CodingEngine
from wda.coding.tools import ToolBox, ToolCall
from wda.coding.workspace import MAX_FILE_BYTES, Workspace
from wda.config import AppConfig
from wda.security import BlockedError, NeedConfirmError, SecurityGate


def bundle(*sections):
    return "*** Begin Patch\n" + "\n".join(sections) + "\n*** End Patch"


def update(name="a.py", old="x = 1", new="x = 2"):
    return f"*** Update File: {name}\n@@\n-{old}\n+{new}"


def add(name="new.py", content="x = 3"):
    return f"*** Add File: {name}\n+{content}"


class Fixture:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wda-patch-check-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "中文 项目"
        self.root.mkdir()
        self.cfg = AppConfig()
        self.cfg.security.delete_allow_roots = [str(self.root)]
        self.config_patch = patch("wda.security.get_config", return_value=self.cfg)
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)
        self.profile_patch = patch("wda.preamble.denied_keywords", return_value=[])
        self.profile = self.profile_patch.start()
        self.addCleanup(self.profile_patch.stop)
        self.gate = SecurityGate()
        self.box = ToolBox(Workspace(self.root), authorize=self.authorize)
        self.put("a.py", "x = 1\n")
        self.put("b.py", "y = 1\n")

    def put(self, name, content):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)

    def authorize(self, action, params):
        self.gate.authorize_coding("离线用户", action, params,
                                   session_key="补丁会话", operation_id="补丁任务")

    def call(self, text):
        return self.box._t_apply_patch(ToolCall("apply_patch", {"patch": text}))

    def approve(self, pending=None):
        pending = pending or self.gate.peek_pending("补丁会话")
        self.assertIsNotNone(pending)
        self.assertTrue(self.gate.confirm_pending("补丁会话", pending.action, pending.params,
                                                operation_id="补丁任务"))
        return pending

    def apply(self, text):
        with self.assertRaises(NeedConfirmError) as raised:
            self.call(text)
        self.approve(raised.exception.pending)
        return self.call(text)

    def unchanged(self):
        self.assertEqual((self.root / "a.py").read_bytes(), b"x = 1\n")
        self.assertEqual((self.root / "b.py").read_bytes(), b"y = 1\n")
        self.assertEqual(self.box.touched, [])
        self.assertEqual(self.box.history.records(), [])


class PatchSafety(Fixture, unittest.TestCase):
    def test_duplicate_case_alias_and_parent_conflict(self):
        for name in ("a.py", "A.py", "./a.py", "folder/../a.py", "a.py/child.py",
                     "folder//b.py", "folder\\b.py", "a.py.", '"a.py"', "A~1.py",
                     "C:/a.py", "NUL.py", "a.py:stream", "/a.py"):
            with self.subTest(name=name):
                result = self.call(bundle(update(), add(name)))
                self.assertFalse(result.ok)
                self.unchanged()
                self.assertIsNone(self.gate.peek_pending("补丁会话"))

    def test_new_directory_case_alias_rejected(self):
        result = self.call(bundle(add("Folder/a.py"), add("folder/b.py")))
        self.assertFalse(result.ok)
        self.assertFalse((self.root / "Folder").exists())
        self.unchanged()

    def test_existing_case_alias_and_hardlink(self):
        result = self.call(bundle(update("A.py")))
        self.assertFalse(result.ok)
        alias = self.root / "alias.py"
        os.link(self.root / "a.py", alias)
        result = self.call(bundle(update(), update("alias.py")))
        self.assertFalse(result.ok)
        self.unchanged()

    def test_add_existing_including_empty(self):
        self.put("empty.py", "")
        for name in ("empty.py", "a.py"):
            result = self.call(bundle(update("b.py", "y = 1", "y = 2"), add(name)))
            self.assertFalse(result.ok)
            self.unchanged()
        self.assertEqual((self.root / "empty.py").read_bytes(), b"")

    def test_full_preflight_bad_later_file(self):
        for bad in (update("b.py", "missing", "y = 2"), update("absent.py"),
                    update("b.py", "y = 1", "y = " + "2" * MAX_FILE_BYTES),
                    add("binary.py", "x\x00y"), add("surrogate.py", "\ud800"), add("unreadable.exe"),
                    add("a.py/child.py")):
            result = self.call(bundle(update(), bad))
            self.assertFalse(result.ok)
            self.unchanged()
            self.assertIsNone(self.gate.peek_pending("补丁会话"))

    def test_old_size_and_history_limit_pre_authorization(self):
        self.put("large.py", "z" * (MAX_FILE_BYTES + 1))
        with self.assertRaises(ValueError):
            self.call(bundle(update(), "*** Delete File: large.py"))
        self.unchanged()
        self.box.history.max_bytes = 4
        result = self.call(bundle(update(), add("small.py")))
        self.assertFalse(result.ok)
        self.unchanged()
        self.assertIsNone(self.gate.peek_pending("补丁会话"))

    def test_sensitive_add_no_stdout_no_snapshot(self):
        value = "FAKE_PRIVATE_PAYLOAD_DO_NOT_PRINT"
        for name in (".env", "config.json", "nested/secret.py", ".workbuddy/a.py", "key.pem"):
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                result = asyncio.run(self.box.run(ToolCall("apply_patch", {
                    "patch": bundle(update(), add(name, value))})))
            self.assertFalse(result.ok)
            self.assertNotIn(value, result.text + stdout.getvalue())
            self.assertFalse((self.root / name).is_file())
            self.unchanged()
            self.assertEqual(list(self.box.history.objects.iterdir()), [])
        malformed = bundle("*** Add File: new.py\n" + value)
        result = self.call(malformed)
        self.assertFalse(result.ok)
        self.assertNotIn(value, result.text)

    def test_ambiguous_context_and_contextless_insert(self):
        self.put("repeat.py", "same\nsame\n")
        for body in (update("repeat.py", "same", "changed"),
                     "*** Update File: a.py\n@@\n+x = 0"):
            result = self.call(bundle(update("b.py", "y = 1", "y = 2"), body))
            self.assertFalse(result.ok)
            self.unchanged()
        result = self.apply(bundle("*** Update File: repeat.py\n@@\n-same\n-same\n+unique"))
        self.assertTrue(result.ok)
        self.assertEqual((self.root / "repeat.py").read_bytes(), b"unique\n")

    def test_crlf_and_no_trailing_newline(self):
        self.put("a.py", "x = 1\r\n# tail\r\n")
        result = self.apply(bundle(update()))
        self.assertTrue(result.ok)
        self.assertEqual((self.root / "a.py").read_bytes(), b"x = 2\r\n# tail\r\n")
        self.put("b.py", "y = 1")
        result = self.apply(bundle(update("b.py", "y = 1", "y = 2")))
        self.assertTrue(result.ok)
        self.assertEqual((self.root / "b.py").read_bytes(), b"y = 2")

    def test_no_newline_marker_both_sides_and_add(self):
        self.put("a.py", "x = 1")
        body = "*** Update File: a.py\n@@\n-x = 1\n\\ No newline at end of file\n+x = 2\n\\ No newline at end of file"
        result = self.apply(bundle(body, add("new.py") + "\n\\ No newline at end of file"))
        self.assertTrue(result.ok)
        self.assertEqual((self.root / "a.py").read_bytes(), b"x = 2")
        self.assertEqual((self.root / "new.py").read_bytes(), b"x = 3")

    def test_marker_invalid_and_move_explicit(self):
        for body in ("*** Update File: a.py\n*** Move to: moved.py\n@@\n-x = 1\n+x = 2",
                     "*** Add File: new.py\n\\ No newline at end of file",
                     "*** Add File: new.py\n+x\n\\ No newline at end of file\n+y"):
            result = self.call(bundle(body))
            self.assertFalse(result.ok)
            if "Move to" in body:
                self.assertIn("不支持 Move", result.text)
            self.unchanged()

    def test_delete_allowlist_per_file(self):
        self.gate.cfg.delete_allow_roots = [str(self.root / "allowed")]
        self.put("allowed/one.py", "x = 1\n")
        with self.assertRaises(BlockedError):
            self.call(bundle(update(), "*** Delete File: allowed/one.py", "*** Delete File: b.py"))
        self.unchanged()
        self.assertTrue((self.root / "allowed/one.py").exists())
        self.assertIsNone(self.gate.peek_pending("补丁会话"))

    def test_profile_for_each_subaction_and_recheck_after_approval(self):
        for deny, body in (("删除文件", "*** Delete File: b.py"),
                           ("覆盖文件", update("b.py", "y = 1", "y = 2")),
                           ("新增文件", add())):
            self.profile.return_value = [deny]
            with self.assertRaises(BlockedError):
                self.call(bundle(body))
            self.unchanged()
        self.profile.return_value = []
        text = bundle(update(), "*** Delete File: b.py")
        with self.assertRaises(NeedConfirmError):
            self.call(text)
        self.approve()
        self.profile.return_value = ["删除文件"]
        with self.assertRaises(BlockedError):
            self.call(text)
        self.unchanged()

    def test_authorization_once_and_full_prompt(self):
        text = bundle(update(), add(), "*** Delete File: b.py")
        with self.assertRaises(NeedConfirmError) as raised:
            self.call(text)
        pending = raised.exception.pending
        self.assertEqual(pending.action, "fs.patch")
        prompt = pending.prompt()
        for item in pending.params["files"]:
            self.assertIn(item["path"], prompt)
            self.assertIn(item["operation"], prompt)
            for key in ("current_sha256", "new_sha256"):
                self.assertIn(item[key] or "不存在", prompt)
        self.assertNotIn("x = 2", prompt)
        long_path = str(self.root / ("p" * 230 + ".py"))
        original_path = pending.params["files"][0]["path"]
        pending.params["files"][0]["path"] = long_path
        self.assertIn(long_path, pending.prompt())
        pending.params["files"][0]["path"] = original_path
        self.approve(pending)
        result = self.call(text)
        self.assertTrue(result.ok)
        self.assertEqual(len(self.box.history.records()), 3)
        self.assertNotIn("补丁会话", self.gate._approved)
        self.assertIsNone(self.gate.peek_pending("补丁会话"))
        with self.assertRaises(NeedConfirmError):
            self.call(bundle(update("a.py", "x = 2", "x = 4")))

    def test_external_change_waiting_rejects_whole_bundle(self):
        text = bundle(update(), update("b.py", "y = 1", "y = 2"))
        with self.assertRaises(NeedConfirmError):
            self.call(text)
        self.approve()
        self.put("b.py", "y = 1\n# external\n")
        with self.assertRaises(BlockedError):
            self.call(text)
        self.assertEqual((self.root / "a.py").read_bytes(), b"x = 1\n")
        self.assertEqual(self.box.history.records(), [])

    def test_preflight_rechecks_after_authorization_and_snapshots(self):
        text = bundle(update(), update("b.py", "y = 1", "y = 2"))
        def changing_authorizer(action, params):
            self.put("b.py", "external\n")
        self.box.authorize = changing_authorizer
        with self.assertRaises(ValueError):
            self.call(text)
        self.assertEqual((self.root / "a.py").read_bytes(), b"x = 1\n")
        self.assertEqual(list(self.box.history.objects.iterdir()), [])
        self.put("b.py", "y = 1\n")
        self.box.authorize = lambda *_: None
        original = self.box._snapshot_before
        def snapshot(rel, old):
            obj = original(rel, old)
            if rel == "b.py":
                self.put("b.py", "external\n")
            return obj
        with patch.object(self.box, "_snapshot_before", side_effect=snapshot):
            with self.assertRaises(ValueError):
                self.call(text)
        self.assertEqual((self.root / "a.py").read_bytes(), b"x = 1\n")
        self.assertEqual(self.box.history.records(), [])

    def test_all_snapshots_before_any_target_write(self):
        self.box.authorize = lambda *_: None
        events = []
        snapshot, write = self.box._snapshot_before, self.box.ws.write_atomic
        def snap(rel, old):
            events.append("snapshot:" + rel)
            return snapshot(rel, old)
        def writing(rel, new, *, expected):
            events.append("write:" + rel)
            self.assertEqual(events[:2], ["snapshot:a.py", "snapshot:b.py"])
            return write(rel, new, expected=expected)
        with patch.object(self.box, "_snapshot_before", side_effect=snap), patch.object(self.box.ws, "write_atomic", side_effect=writing):
            result = self.call(bundle(update(), update("b.py", "y = 1", "y = 2")))
        self.assertTrue(result.ok)

    def test_snapshot_failure_no_target_partial(self):
        self.box.authorize = lambda *_: None
        snapshot = self.box._snapshot_before
        def snap(rel, old):
            if rel == "b.py":
                raise OSError("离线快照失败")
            return snapshot(rel, old)
        with patch.object(self.box, "_snapshot_before", side_effect=snap):
            with self.assertRaises(OSError):
                self.call(bundle(update(), update("b.py", "y = 1", "y = 2")))
        self.unchanged()

    def test_delete_recheck_after_earlier_write(self):
        self.box.authorize = lambda *_: None
        write = self.box.ws.write_atomic
        def writing(rel, new, *, expected):
            write(rel, new, expected=expected)
            if rel == "a.py" and new == "x = 2\n":
                self.put("b.py", "external\n")
        with patch.object(self.box.ws, "write_atomic", side_effect=writing):
            result = self.call(bundle(update(), "*** Delete File: b.py"))
        self.assertFalse(result.ok)
        self.assertEqual(result.touched, [])
        self.assertEqual((self.root / "a.py").read_bytes(), b"x = 1\n")
        self.assertEqual((self.root / "b.py").read_bytes(), b"external\n")
        self.assertEqual(self.box.history.records(), [])

    def test_write_readback_detects_external_change(self):
        self.box.authorize = lambda *_: None
        write = self.box.ws.write_atomic
        def writing(rel, new, *, expected):
            write(rel, new, expected=expected)
            self.put(rel, "external\n")
        with patch.object(self.box.ws, "write_atomic", side_effect=writing):
            result = self.call(bundle(update(), update("b.py", "y = 1", "y = 2")))
        self.assertFalse(result.ok)
        self.assertEqual(result.touched, ["a.py"])
        self.assertEqual(self.box.touched, ["a.py"])
        self.assertEqual((self.root / "a.py").read_bytes(), b"external\n")
        self.assertEqual((self.root / "b.py").read_bytes(), b"y = 1\n")
        records = self.box.history.records()
        self.assertEqual(len(records), 1)
        self.assertIn("interrupted", records[0]["operation"])
        self.assertEqual(self.box.history.read_object(records[0]["after_sha256"]), b"x = 2\n")

    def test_runtime_failure_clean_rollback_only_new_expected(self):
        self.box.authorize = lambda *_: None
        write = self.box.ws.write_atomic
        calls = []
        def writing(rel, new, *, expected):
            calls.append((rel, new, expected))
            if rel == "b.py":
                raise OSError("离线落盘失败")
            return write(rel, new, expected=expected)
        with patch.object(self.box.ws, "write_atomic", side_effect=writing):
            result = self.call(bundle(update(), update("b.py", "y = 1", "y = 2")))
        self.assertFalse(result.ok)
        self.assertEqual(result.touched, [])
        self.assertEqual(calls[-1], ("a.py", "x = 1\n", "x = 2\n"))
        self.unchanged()

    def test_add_and_delete_clean_rollback(self):
        self.box.authorize = lambda *_: None
        write = self.box.ws.write_atomic
        def writing(rel, new, *, expected):
            if rel == "b.py":
                raise OSError("离线后续写入失败")
            return write(rel, new, expected=expected)
        for first in (add("added.py"), "*** Delete File: a.py"):
            with patch.object(self.box.ws, "write_atomic", side_effect=writing):
                result = self.call(bundle(first, update("b.py", "y = 1", "y = 2")))
            self.assertFalse(result.ok)
            self.assertEqual(result.touched, [])
            self.unchanged()
            self.assertFalse((self.root / "added.py").exists())

    def test_add_and_delete_rollback_preserves_external_file(self):
        self.box.authorize = lambda *_: None
        write = self.box.ws.write_atomic
        for first, name in ((add("added.py"), "added.py"), ("*** Delete File: a.py", "a.py")):
            def writing(rel, new, *, expected):
                if rel == "b.py":
                    self.put(name, "external\n")
                    raise OSError("离线后续文件失败")
                return write(rel, new, expected=expected)
            with patch.object(self.box.ws, "write_atomic", side_effect=writing):
                result = self.call(bundle(first, update("b.py", "y = 1", "y = 2")))
            self.assertFalse(result.ok)
            self.assertEqual(result.touched, [name])
            self.assertEqual((self.root / name).read_bytes(), b"external\n")
            self.assertIn("回滚失败", result.text)
        self.assertEqual([r["path"] for r in self.box.history.records()], ["added.py", "a.py"])

    def test_rollback_io_failure_tracks_residual_and_history_error(self):
        self.box.authorize = lambda *_: None
        write = self.box.ws.write_atomic
        def writing(rel, new, *, expected):
            if rel == "b.py" or (rel == "a.py" and new == "x = 1\n"):
                raise OSError("离线落盘或回滚失败")
            return write(rel, new, expected=expected)
        with patch.object(self.box.ws, "write_atomic", side_effect=writing), patch.object(self.box.history, "commit", side_effect=OSError("离线历史失败")):
            result = self.call(bundle(update(), update("b.py", "y = 1", "y = 2")))
        self.assertFalse(result.ok)
        self.assertEqual(result.touched, ["a.py"])
        self.assertEqual(self.box.touched, ["a.py"])
        self.assertEqual((self.root / "a.py").read_bytes(), b"x = 2\n")
        self.assertEqual((self.root / "b.py").read_bytes(), b"y = 1\n")
        self.assertEqual(self.box.history.records(), [])
        self.assertIn("本补丁历史失败", result.text)

    def test_exact_gate_rejects_changed_task_or_params(self):
        text = bundle(update(), add())
        with self.assertRaises(NeedConfirmError) as raised:
            self.call(text)
        item = raised.exception.pending
        self.assertFalse(self.gate.confirm_pending("补丁会话", "fs.delete", item.params, operation_id="补丁任务"))
        self.assertFalse(self.gate.confirm_pending("补丁会话", item.action, item.params, operation_id="别的任务"))
        self.assertFalse(self.gate.confirm_pending("补丁会话", item.action, {**item.params, "patch": "changed"}, operation_id="补丁任务"))
        self.approve(item)
        with self.assertRaises(BlockedError):
            self.gate.authorize_coding("离线用户", item.action, item.params,
                                      session_key="补丁会话", operation_id="别的任务")
        self.unchanged()

    def test_history_failure_does_not_skip_other_written_files(self):
        self.box.authorize = lambda *_: None
        commit = self.box.history.commit
        attempted = []
        def committing(rel, *args, **kwargs):
            attempted.append(rel)
            if rel == "a.py":
                raise OSError("离线索引失败")
            return commit(rel, *args, **kwargs)
        with patch.object(self.box.history, "commit", side_effect=committing):
            result = self.call(bundle(update(), update("b.py", "y = 1", "y = 2")))
        self.assertFalse(result.ok)
        self.assertEqual(attempted, ["a.py", "b.py"])
        self.assertEqual(result.touched, ["a.py", "b.py"])
        self.assertEqual([r["path"] for r in self.box.history.records()], ["b.py"])
        self.assertIn("a.py", result.text)


class EngineResume(Fixture, unittest.IsolatedAsyncioTestCase):
    def engine(self):
        self.executions = []
        def real_exec(command, cwd):
            self.assertEqual(Path(cwd).resolve(), self.root.resolve())
            self.assertIn("compileall", command)
            self.executions.append(command)
            proc = subprocess.run(command, shell=True, cwd=cwd, capture_output=True, timeout=30)
            return proc.returncode, (proc.stdout + proc.stderr).decode("utf-8", "replace")
        return CodingEngine(self.root, ai=None, effort="fast", authorize=self.authorize, executor=real_exec)

    async def test_real_gate_multifile_resume_verification_approval_passed(self):
        engine = self.engine()
        text = bundle(update(), add("new.py"), "*** Delete File: b.py")
        first = await engine.run_tool(ToolCall("apply_patch", {"patch": text}))
        self.assertEqual(first.pending.action, "fs.patch")
        workflow = engine._workflow
        self.assertEqual(engine.box.history.records(), [])
        self.assertEqual(self.executions, [])
        self.approve(first.pending)
        second = await engine.resume_confirmed()
        self.assertIs(engine._workflow, workflow)
        self.assertEqual(second.pending.action, "cmd.run")
        self.assertEqual(len(engine.box.history.records()), 3)
        self.assertEqual((self.root / "a.py").read_bytes(), b"x = 2\n")
        self.assertFalse((self.root / "b.py").exists())
        self.assertEqual(self.executions, [])
        while second.pending is not None:
            self.assertEqual(second.pending.action, "cmd.run")
            self.approve(second.pending)
            second = await engine.resume_confirmed()
        self.assertTrue(second.ok)
        self.assertTrue(second.verified)
        self.assertEqual(second.verify_status, "passed")
        self.assertEqual(len(self.executions), 2)
        self.assertEqual(len(engine.box.history.records()), 3)
        self.assertIsNone(engine._workflow)
        self.assertIsNone(self.gate.peek_pending("补丁会话"))
        self.assertNotIn("补丁会话", self.gate._approved)
        print("真实证据：fs.patch多文件批准 -> 同栈resume -> 两条真实compileall分别批准 -> passed；历史3条、命令各执行一次")

    async def test_cancel_pending_and_approved(self):
        for approved in (False, True):
            engine = self.engine()
            first = await engine.run_tool(ToolCall("apply_patch", {"patch": bundle(update(), add())}))
            if approved:
                self.approve(first.pending)
            self.gate.clear_coding("补丁会话", "补丁任务")
            await engine.discard()
            result = await engine.resume_confirmed()
            self.assertFalse(result.ok)
            self.assertEqual((self.root / "a.py").read_bytes(), b"x = 1\n")
            self.assertFalse((self.root / "new.py").exists())
            self.assertEqual(engine.box.history.records(), [])
            self.assertEqual(self.executions, [])

    async def test_expired_no_write(self):
        engine = self.engine()
        first = await engine.run_tool(ToolCall("apply_patch", {"patch": bundle(update(), add())}))
        first.pending.created_at -= first.pending.ttl + 1
        self.assertFalse(self.gate.confirm_pending("补丁会话", first.pending.action, first.pending.params, operation_id="补丁任务"))
        result = await engine.resume_confirmed()
        self.assertFalse(result.ok)
        self.assertEqual(engine.box.history.records(), [])
        self.assertEqual((self.root / "a.py").read_bytes(), b"x = 1\n")
        self.assertEqual(self.executions, [])

    async def test_external_change_approved_engine_no_partial(self):
        engine = self.engine()
        text = bundle(update(), update("b.py", "y = 1", "y = 2"))
        first = await engine.run_tool(ToolCall("apply_patch", {"patch": text}))
        self.approve(first.pending)
        self.put("b.py", "y = 1\n# external\n")
        result = await engine.resume_confirmed()
        self.assertFalse(result.ok)
        self.assertEqual((self.root / "a.py").read_bytes(), b"x = 1\n")
        self.assertEqual(engine.box.history.records(), [])
        self.assertEqual(self.executions, [])

    async def test_bad_later_file_engine_no_partial_or_pending(self):
        engine = self.engine()
        result = await engine.run_tool(ToolCall("apply_patch", {"patch": bundle(update(), update("b.py", "missing", "y = 2"))}))
        self.assertFalse(result.ok)
        self.assertIsNone(result.pending)
        self.assertEqual(engine.box.history.records(), [])
        self.assertEqual((self.root / "a.py").read_bytes(), b"x = 1\n")
        self.assertEqual(self.executions, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
