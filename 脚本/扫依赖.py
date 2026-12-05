"""扫出项目真正依赖哪些第三方包 —— 以代码里实际的 import 为准

## 为什么不能信现成的清单

项目里有两份依赖清单：`依赖.txt`（83 行，老的）和 `requirements.txt`（我新写的，10 行）。
两份都能"看起来对"，但只有代码知道真相：

- 写多了 -> 对方装一堆用不上的东西（pandas 就 67M）
- 写少了 -> 装完 `ModuleNotFoundError`，还得一个个补

**这个脚本用 ast 扫全部 .py 的顶层 import，减去标准库和项目自己的模块，
剩下的就是真依赖。** 不靠记忆，不靠清单。

## 用法

    .venv\\Scripts\\python 脚本\\扫依赖.py
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def 标准库名单() -> set[str]:
    """当前 Python 的标准库模块名集合。"""
    import sysconfig

    名 = set(sys.stdlib_module_names)  # 3.10+
    # 少数不在 stdlib_module_names 里但确实内置的
    名 |= {"__future__", "typing_extensions"}
    # 项目自己的模块（wda / 脚本），不算第三方
    名 |= {"wda", "scripts"}

    # >> 根目录下每个 .py 都是一个自建模块 <<
    # `启动.py` 里有 `from 放桌面启动器 import ...`，
    # 而 `放桌面启动器.py` 就在根目录 —— 它是项目自己的文件，
    # **不排掉的话 requirements.txt 里会多一行「放桌面启动器」**，
    # 对方 pip install 时直接报「找不到这个包」。
    # >> 排除范围 = sys.path 里的目录 <<
    # 这个项目只把两处放进 sys.path（见 `启动.py:117` 和 `:235`）：
    #   · 项目根
    #   · 项目根/脚本
    # 只有这两处的 .py 才是「项目自己的模块」。
    #
    # 踩过两次：
    #   1. 只扫根目录 -> `脚本/放桌面启动器.py` 没被排除，
    #      requirements 里多一行「放桌面启动器」，对方装不上。
    #   2. 改成扫全项目 -> `wda/mcp.py` 的文件名 `mcp` 被排除，
    #      而 `from mcp import ClientSession` 要找的**是 Anthropic 那个第三方包**。
    #      **同名文件把真依赖挤掉了**，对方跑 MCP 时才炸。
    根 = Path(__file__).resolve().parent.parent
    for 目录 in (根, 根 / "脚本"):
        if not 目录.is_dir():
            continue
        for f in 目录.glob("*.py"):
            if f.parent == 根 and f.name == "扫依赖.py":
                continue
            名.add(f.stem)
    # 项目根下的目录（wda / 桥接 / 技能 …）也可能是可导入的包
    for d in 根.iterdir():
        if d.is_dir() and d.name not in (".venv", "数据", "备份", "工具", "outputs"):
            名.add(d.name)
    return 名


def 扫() -> dict[str, set[str]]:
    """返回 {包名: {出现在哪些文件}}。"""
    标准 = 标准库名单()
    结果: dict[str, set[str]] = {}

    for py in ROOT.rglob("*.py"):
        相对 = py.relative_to(ROOT)
        # 跳过不该看的
        if any(p in 相对.parts for p in
               (".venv", "__pycache__", "备份", "工具", "outputs", "数据")):
            continue
        try:
            源码 = py.read_text(encoding="utf-8")
            tree = ast.parse(源码)
        except (SyntaxError, UnicodeDecodeError, OSError):
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                模块们 = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                # level > 0 是相对导入（from . import x），不是第三方
                if node.level:
                    continue
                模块们 = [node.module or ""]
            else:
                continue
            for m in 模块们:
                顶层 = m.split(".")[0]
                if not 顶层 or 顶层 in 标准:
                    continue
                # 项目内的相对导入常写成 from wda.xxx
                if 顶层 in ("wda",):
                    continue
                结果.setdefault(顶层, set()).add(str(相对))
    return 结果


#: import 名 -> pip 包名（不一致的那几个，其余同名）
别名 = {
    "yaml": "PyYAML",
    "PIL": "Pillow",
    "pptx": "python-pptx",
    "docx": "python-docx",
    "websockets": "websockets",
    "win32com": "pywin32",
    "win32gui": "pywin32",
    "win32api": "pywin32",
    "win32con": "pywin32",
    "openpyxl": "openpyxl",
    "calamine": "python-calamine",
    "dotenv": "python-dotenv",
    "pydantic_settings": "pydantic-settings",
    "XlsxWriter": "XlsxWriter",
    "xlsxwriter": "XlsxWriter",
    "pyautogui": "pyautogui",
    "webview": "pywebview",
    # win32* 全是 pywin32 一个包
    "win32process": "pywin32",
    "win32event": "pywin32",
    "win32clipboard": "pywin32",
    "win32com": "pywin32",
    "python_calamine": "python-calamine",
}


def main() -> int:
    依赖 = 扫()
    if not 依赖:
        print("一个第三方 import 都没扫到 —— 路径可能不对：", ROOT)
        return 2

    print("=" * 60)
    print(f"扫到 {len(依赖)} 个第三方 import")
    print("=" * 60)

    pip名: dict[str, list[str]] = {}
    for 模块, 文件 in sorted(依赖.items()):
        包 = 别名.get(模块, 模块)
        pip名.setdefault(包, []).append(模块)

    for 包 in sorted(pip名):
        模块们 = "、".join(pip名[包])
        用到 = 依赖[pip名[包][0]]
        示例 = sorted(用到)[0] if 用到 else ""
        print(f"  {包:<20} (import {模块们})  例如 {示例}")

    print()
    print("=" * 60)
    print("可以直接贴进 requirements.txt 的：")
    print("=" * 60)
    for 包 in sorted(pip名):
        print(包)
    return 0


if __name__ == "__main__":
    sys.exit(main())
