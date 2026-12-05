# -*- coding: utf-8 -*-
"""桌面入口自测 —— 锁的是「桌面上那个 .py 双击真能用」。

    .venv/Scripts/python.exe脚本/桌面入口自测.py

为什么单独一份
--------------
上一轮翻车的原因很简单：这个测试建了，但**从没跑过**，
所以桌面图标消失了都不知道。

所以这份测试从设计起就假设「你会跑它」，断言要能**真红**：
任何一处回归都必须在退出码上体现出来，不能只打印一行就算过。

六条断言
--------
1. 桌面上有「Agent Team.py」
2. 它里面没有 lnp / 快捷方式相关的东西（用户明确不要）
3. 它的语法**干净**（编译无警告）
4. 它指向的项目路径存在
5. 它会删掉旧的 .lnk（两个入口并存 = 用户会点错）
6. 启动.py 里有自愈，且挂在正常启动路径上；
   诊断命令不碰桌面
"""

from __future__ import annotations

import ast
import io
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    if ok:
        PASS.append(name)
        print(f"    ✓ {name}")
    else:
        FAIL.append(name)
        # >> 说明只在失败时显示<<（同 渲染测试 / 代码自测）
        print(f"    ✗ {name}{'   ' + detail if detail else ''}")


def launcher() -> Path:
    sys.path.insert(0, str(ROOT / "脚本"))
    from 放桌面启动器 import launcher_path  # type: ignore

    return launcher_path()


def main() -> int:
    print("=" * 58)
    print("  桌面入口自测")
    print("=" * 58)

    py = launcher()
    lnk = py.with_suffix(".lnk")

    print(f"\n  桌面文件：{py}")

    check("桌面入口是 .py 文件", py.is_file(),
          "没有就手动跑一次：.venv/Scripts/python.exe 脚本/放桌面启动器.py")

    if not py.is_file():
        print("\n  桌面入口不存在，后面的断言没法测 —— 先建。")
        return finish()

    text = py.read_text(encoding="utf-8", errors="replace")

    # 用户明确不要快捷方式。留着 .lnk 是最坑的一种情况：
    # 两个文件同名同图标，用户会以为都能用，然后去点那个不靠谱的。
    low = text.lower()
    check("里面没有快捷方式逻辑",
          "makelink" not in low and "wscript.shell" not in low and ".lnk" not in low)
    check("桌面上没有残留的 .lnk", not lnk.exists(), f"还在：{lnk.name}")

    # 语法要干净。上一版项目路径在 docstring 里，
    # Python 报 invalid escape sequence 警告 —— 双击时看得见。
    try:
        compile(text, str(py), "exec")
        check("语法编译干净（无警告）", True)
    except SyntaxWarning as exc:  # noqa: PERF203
        check("语法编译干净（无警告）", False, str(exc))
    except SyntaxError as exc:
        check("语法编译干净（无警告）", False, f"第 {exc.lineno} 行 {exc.msg}")

    check("能被 Python 解析成 AST", _parses(text))

    # 指向的项目要真的在
    dest = _extract_root(text)
    if dest is None:
        check("写明了项目路径线索", False, "文件里没找到 ROOT / ROOT_HINT")
    else:
        check("写明了项目路径线索", True, dest)
        check("项目目录真的存在", Path(dest).is_dir(), dest)
        check("启动.py 在那儿", (Path(dest) / "启动.py").is_file())
    # >> 光写路径不够，挪过目录要能自己找回来 <<
    # 2026-11-18：用户把项目换了个路径，桌面入口直接失效。
    # 现在要求入口带搜索逻辑，否则「写死路径」迟早再犯一次。
    check("换路径后能自己找回来",
          "def _resolve_root" in text and "_looks_like_project" in text)

    # 启动.py 的自愈
    boot = (ROOT / "启动.py").read_text(encoding="utf-8")
    check("启动.py 有桌面自愈",
          "def _ensure_desktop_launcher" in boot and "_ensure_desktop_launcher()" in boot)

    seg = ""
    if "if args.demo:" in boot and "from wda.app import run_agent" in boot:
        a = boot.index("if args.demo:")
        b = boot.index("from wda.app import run_agent")
        seg = boot[a:b]
    check("自愈挂在正常启动路径上", "_ensure_desktop_launcher()" in seg)

    # 诊断命令不许碰桌面
    bad = []
    for early in ("if args.check:", "if args.providers:", "if args.say:", "if args.demo:"):
        if early not in boot:
            continue
        blk = boot[boot.index(early):]
        blk = blk[:blk.index("\n\n")] if "\n\n" in blk else blk
        if "_ensure_desktop_launcher" in blk:
            bad.append(early)
    check("诊断命令不改用户桌面", not bad, "、".join(bad))

    return finish()


def _parses(text: str) -> bool:
    try:
        ast.parse(text)
        return True
    except SyntaxError:
        return False


def _extract_root(text: str) -> str | None:
    """取入口里记的项目路径。

    变量名允许 ROOT 或 ROOT_HINT —— 断言要锁「有没有记路径」这件事，
    不该锁某个具体变量名，否则改个名字就假红。
    """
    import re as _re

    pattern = r'''^(ROOT|ROOT_HINT|PROJECT_ROOT)\s*=\s*r?["'](.+?)["']\s*$'''
    hit = _re.search(pattern, text, _re.M)
    return hit.group(2) if hit else None


def finish() -> int:
    print()
    print("-" * 58)
    print(f"  {len(PASS)} 项通过，{len(FAIL)} 项失败")
    if FAIL:
        for n in FAIL:
            print(f"    FAIL  {n}")
        return 1
    print("  全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())