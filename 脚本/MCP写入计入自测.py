"""MCP 产出计入完成判定的自测。

修的 bug（实测撞出来的）：MCP server 是独立进程，它写出的文件
**不进 `ToolBox.touched`** —— 那是沙箱账本，只记本地工具。
而引擎三处判定全都只看沙箱账本：

    1. `did_work`（done 分支）    -> 模型用 MCP 干完活被判「什么都没做」
    2. `run_turns >= 6 and not touched`（防空转兜底）
                                 -> **第 6 轮把正在干活的流程掐了**
    3. 最终 `ok = bool(touched and ...)`
                                 -> 报 coding-not-done，而磁盘上文件真的在

所以「模型明明写成功了，引擎说它没干活」。

这个自测锁三件事：
    A. 该记的记下来（write_file/make_dir 成功且路径在磁盘上 -> 记）
    B. 不该记的**不能**记（read_file / list_dir / 路径不存在 -> 不记）
    C. 判定的门改了（源码里那三处必须带 _mcp_written）

反证：把 engine.py 里 `_mcp_written` 的引用改掉，B 类断言必须 FAIL。

跑法::

    .venv/Scripts/python.exe 脚本/MCP写入计入自测.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wda.coding.engine import _is_external_abs, _mcp_written_paths  # noqa: E402
from wda.coding.engine import CodingResult  # noqa: E402


class _Call:
    def __init__(self, tool: str, args: dict | None = None) -> None:
        self.tool = tool
        self.args = args or {}


_fails: list[str] = []
_section = ""


def sec(name: str) -> None:
    global _section
    _section = name
    print(f"\n{name}")


def ok(cond: bool, label: str) -> None:
    print(("  PASS  " if cond else "  FAIL  ") + label)
    if not cond:
        _fails.append(f"{_section} / {label}")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mcp写入自测_"))
    real = tmp / "index.html"
    real.write_text("<!doctype html>", encoding="utf-8")
    subdir = tmp / "assets"
    subdir.mkdir()
    ghost = tmp / "never_created.txt"  # 故意不创建

    sec("A. 该记的记下来")
    got = _mcp_written_paths(
        _Call("mcp__自检__write_file", {"path": str(real)}), "ok")
    ok(got == [str(real)], f"write_file 成功且文件在 -> 记下（得到 {got}）")
    got = _mcp_written_paths(
        _Call("mcp__自检__make_dir", {"path": str(subdir)}), "ok")
    ok(got == [str(subdir)], "make_dir 成功 -> 记下目录")
    got = _mcp_written_paths(
        _Call("mcp__自检__write_file",
              {"path": str(real), "content": "x"}), "ok")
    ok(got == [str(real)], "content 之类的额外参数不影响识别")

    sec("B. 不该记的坚决不记（防把读当写）")
    for tool, args, why in [
        ("mcp__自检__read_file", {"path": str(real)}, "read_file 是读"),
        ("mcp__自检__list_dir", {"path": str(tmp)}, "list_dir 是列目录"),
        ("mcp__自检__identify_path", {"path": str(real)}, "identify_path 只识别"),
        ("mcp__自检__write_file", {"path": str(ghost)}, "路径不存在（写失败）"),
        ("mcp__自检__write_file", {"path": "相对路径/不该算数.txt"}, "相对路径不是 MCP 外部产出"),
        ("mcp__自检__write_file", {}, "没有路径参数"),
    ]:
        got = _mcp_written_paths(_Call(tool, args), "ok")
        ok(got == [], f"{why} -> 不记（得到 {got}）")

    sec("C. 外部路径分流（不能混进沙箱账本）")
    ok(_is_external_abs(str(real)) is True, "Windows 绝对路径 -> 算外部")
    ok(_is_external_abs("index.html") is False, "工作区相对路径 -> 不算外部")
    ok(_is_external_abs("src/app.js") is False, "子目录相对路径 -> 不算外部")

    sec("D. CodingResult.external 不许插在位置参数中间")
    # 全项目大量用位置参数构造：ok, summary, steps, touched, turns, verified...
    r = CodingResult(True, "s", ["st"], ["a.py"], 7, True, "out", "max", "passed")
    ok(r.turns == 7, f"第 5 个位置参数仍是 turns（得到 {r.turns}）")
    ok(r.external == [], "不传 external 时默认为空")
    r2 = CodingResult(True, "s", external=[str(real)])
    ok(r2.external == [str(real)], "可以用关键字传 external")

    sec("E. 回执里必须说真话（MCP 产出未验证）")
    r3 = CodingResult(True, "已写出", external=[str(real), str(subdir)])
    txt = r3.render()
    ok("未验证" in txt, "回执写明「未验证」——不能给没验过的东西盖通过章")
    ok(str(real) in txt, "回执列出了写出的文件路径")
    ok("MCP 写出" in txt, "回执单列 MCP 写出，不混进「改动」")

    sec("F. 源码里的三处判定门必须带 _mcp_written")
    src = (ROOT / "wda" / "coding" / "engine.py").read_text(encoding="utf-8")
    ok("did_work = bool(self.box.touched) or bool(self._verify_state)" in src
       and "or bool(self._mcp_written)" in src,
       "done 分支的 did_work 已把 MCP 产出算作有效动作")
    ok("if run_turns >= 6 and not touched and not self._mcp_written:" in src,
       "6 轮防空转兜底不再掐掉正在用 MCP 干活的流程")
    ok("mcp_only = bool(mcp_written) and not touched" in src,
       "完成判定认「只有 MCP 产出」这种形态")

    print("\n" + "-" * 62)
    if _fails:
        print(f"结果：{len(_fails)} 项失败")
        for f in _fails:
            print(f"  · {f}")
        return 1
    print("结果：全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
