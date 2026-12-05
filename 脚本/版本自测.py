"""版本历史离线自测：只使用临时项目，不访问真实项目数据。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 直接加载目标模块，避免离线自测依赖整个应用的可选运行时包。
import importlib.util
import types

wda_pkg = types.ModuleType("wda")
wda_pkg.__path__ = [str(ROOT / "wda")]
coding_pkg = types.ModuleType("wda.coding")
coding_pkg.__path__ = [str(ROOT / "wda" / "coding")]
logging_pkg = types.ModuleType("wda.logging_setup")
logging_pkg.get_logger = lambda _name: __import__("logging").getLogger(_name)
sys.modules.update({"wda": wda_pkg, "wda.coding": coding_pkg, "wda.logging_setup": logging_pkg})

def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module

history_mod = load_module("wda.coding.history", ROOT / "wda" / "coding" / "history.py")
workspace_mod = load_module("wda.coding.workspace", ROOT / "wda" / "coding" / "workspace.py")
tools_mod = load_module("wda.coding.tools", ROOT / "wda" / "coding" / "tools.py")
HistoryError, VersionHistory = history_mod.HistoryError, history_mod.VersionHistory
ToolBox, ToolCall = tools_mod.ToolBox, tools_mod.ToolCall
Workspace = workspace_mod.Workspace
MAX_FILE_BYTES = workspace_mod.MAX_FILE_BYTES


def sha(value: str | None) -> str | None:
    return None if value is None else hashlib.sha256(value.encode()).hexdigest()


def allow(_action: str, _params: dict) -> None:
    return None


def run(coro):
    return asyncio.run(coro)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="版本自测-") as name:
        root = Path(name)
        (root / "a.py").write_text("one\n", encoding="utf-8")
        ws = Workspace(root)
        box = ToolBox(ws, authorize=allow)

        # 编辑、写入、删除均有前快照和后记录；重启后索引仍可读。
        assert box._t_edit_file(ToolCall("edit_file", {"path": "a.py", "find": "one", "replace": "two", "current_sha256": sha("one\r\n")})).ok
        assert box._t_write_file(ToolCall("write_file", {"path": "b.py", "content": "new\n", "current_sha256": None})).ok
        assert box._t_delete_file(ToolCall("delete_file", {"path": "b.py", "current_sha256": sha("new\n")})).ok
        records = VersionHistory(Workspace(root)).records()
        assert len(records) == 3 and records[-1]["after_exists"] is False
        assert "v000001" in VersionHistory(Workspace(root)).list_text()

        # diff 按记录比较，恢复支持 before/after 且会新增 restore 记录。
        box2 = ToolBox(Workspace(root), authorize=allow)
        assert box2._t_edit_file(ToolCall("edit_file", {"path": "a.py", "find": "two", "replace": "three", "current_sha256": sha("two\r\n")})).ok
        assert box2._t_restore(ToolCall("restore", {"version": "v000001", "path": "a.py", "side": "before", "current_sha256": sha("three\r\n")})).ok
        assert (root / "a.py").read_text(encoding="utf-8") == "one\n"
        assert box2._t_restore(ToolCall("restore", {"version": "v000001", "path": "a.py", "side": "after", "current_sha256": sha("one\r\n")})).ok
        assert (root / "a.py").read_text(encoding="utf-8") == "two\n"
        assert len(VersionHistory(Workspace(root)).records()) == 6
        assert "-one" in box2._t_diff(ToolCall("diff", {"version": "v000001"})).text
        assert "-two" in box2._t_diff(ToolCall("diff", {"version": "v000001", "other": "v000004"})).text

        # 确认参数包含当前 sha，且新内容大小在写前预检。
        seen = []
        def capture_and_reject(action, params):
            seen.append((action, params))
            raise RuntimeError("确认")
        checked = ToolBox(Workspace(root), authorize=capture_and_reject)
        try:
            checked._t_write_file(ToolCall("write_file", {"path": "a.py", "content": "four\n"}))
        except RuntimeError:
            pass
        assert seen[-1][1]["current_sha256"] == sha(ws.read_raw("a.py")[0])
        too_large = box._t_write_file(ToolCall("write_file", {"path": "large.py", "content": "x" * (MAX_FILE_BYTES + 1)}))
        assert not too_large.ok and not (root / "large.py").exists()

        # 未确认不改：授权异常在写入前发生，文件与索引均不变。
        before, before_err = ws.read_raw("a.py")
        assert not before_err
        count = len(VersionHistory(Workspace(root)).records())
        def reject(_action, _params):
            raise RuntimeError("需要确认")
        blocked = ToolBox(Workspace(root), authorize=reject)
        try:
            blocked._t_write_file(ToolCall("write_file", {"path": "a.py", "content": "blocked\n"}))
        except RuntimeError:
            pass
        else:
            raise AssertionError("未确认写入未被拒绝")
        assert ws.read_raw("a.py")[0] == before
        assert len(VersionHistory(Workspace(root)).records()) == count

        # 恢复竞态：恢复前文件被外部修改，expected 原子检查拒绝覆盖。
        race_box = ToolBox(Workspace(root), authorize=allow)
        original, original_err = race_box.ws.read_raw("a.py")
        assert not original_err
        old_authorize = race_box.authorize
        def race(action, params):
            if action == "fs.overwrite":
                (root / "a.py").write_text("outside\n", encoding="utf-8")
            old_authorize(action, params)
        race_box.authorize = race
        try:
            race_result = race_box._t_restore(ToolCall("restore", {"version": "v000004", "path": "a.py"}))
        except ValueError:
            race_result = None
        assert race_result is None and (root / "a.py").read_text(encoding="utf-8") == "outside\n", (race_result, (root / "a.py").read_text(encoding="utf-8"))
        assert original != "outside\n"

        # 敏感路径、大小写/./绕过、越界、损坏索引均拒绝且不静默落历史。
        for sensitive in (".env", "配置.txt", "凭据.txt", "密钥.txt", ".WORKBUDDY/越界.txt", "./.WorkBuddy/越界.txt"):
            try:
                box._t_write_file(ToolCall("write_file", {"path": sensitive, "content": "TOKEN=x", "current_sha256": None}))
                raise AssertionError(f"敏感文件未被拒绝：{sensitive}")
            except (ValueError, HistoryError):
                pass
        try:
            ws.resolve("../../outside")
            raise AssertionError("越界路径未被拒绝")
        except ValueError:
            pass
        # 索引锁竞争 fail-closed，且不会清掉别人的锁。
        lock = root / ".workbuddy" / "版本记录" / ".索引.lock"
        lock.write_text("other-process", encoding="utf-8")
        try:
            lock_box = ToolBox(Workspace(root), authorize=allow)
            result = lock_box._t_write_file(ToolCall("write_file", {"path": "c.py", "content": "c\n", "current_sha256": None}))
            assert not result.ok and lock.read_text(encoding="utf-8") == "other-process"
        finally:
            lock.unlink()

        index = root / ".workbuddy" / "版本记录" / "索引.json"
        index.write_text("{损坏", encoding="utf-8")
        try:
            VersionHistory(Workspace(root)).records()
            raise AssertionError("损坏索引未被拒绝")
        except HistoryError:
            pass

        # 目录隔离：另一个项目不能读取本项目记录。
        other = root.parent / (root.name + "-other")
        other.mkdir()
        try:
            (other / "a.py").write_text("other\n", encoding="utf-8")
            assert VersionHistory(Workspace(other)).records() == []
        finally:
            for p in sorted(other.rglob("*"), reverse=True):
                if p.is_file():
                    p.unlink()
                else:
                    p.rmdir()
            other.rmdir()
    print("版本历史自测通过")


if __name__ == "__main__":
    main()
