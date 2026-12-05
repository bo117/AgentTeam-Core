# -*- coding: utf-8 -*-
"""在桌面上放一个「Agent Team.py」，双击就能启动。

为什么不是快捷方式
----------------
用户明确要求过：**桌面上放一个 .py，双击就能跑，不要快捷方式。**
（2026-10-14。原话：「你就改成一个点 py 在桌面上不就好了吗？
非要改你那个老破标志」。）

快捷方式这条路走过两次回头路：
  - 图标路径写错过，静默回退成 Python 默认图标（长得像「此电脑」那种）
  - 指向错解释器，双击「什么反应都没有」
图标本身还会被清理、被换用户、被重装系统搞掉。

**桌面上的 .py 什么都不需要**：没有图标要写、没有 COM 要调、
没有注册表要改。代价只是不能用自定义图标 —— 而这正是用户想要的。

双击会发生什么
--------------
1. Windows 用系统 Python 打开它（就是 `python.exe`）
   → 会闪一下黑窗口，**这是 .py 的固有行为**，躲不掉
2. 它立刻换成项目 `.venv` 里的 `pythonw.exe`（无控制台）
   → 之后全程**没有黑窗口**，窗口由程序自己开
3. 它自己会因为闪一下黑窗被误认为失败 → 所以弹出后立刻自杀

所以桌面上这个文件很薄，只做三件事：找项目、用 pythonw 起、自己退掉。

    .venv/Scripts/python.exe 脚本/放桌面启动器.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: 桌面上那个文件的内容。项目路径写在里面，但它**会自己找** ——
#: 用户挪过目录之后，写死的那一行就失效了（2026-11-18 的实际投诉：
#: 「我换了个什么路径啊，他就直接搞不了了」）。
#: 所以这里留一份线索，再加一条兜底搜索路径。
TEMPLATE = r'''# -*- coding: utf-8 -*-
# AgentTeam —— 双击运行。
#
# 这是自动生成的，不用改。改了下次启动会被覆盖回去。
# 想改行为，去改下面 ROOT 指向的那个目录里的代码。
#（这行注释不用 docstring：项目路径里有反斜杠，
#  放 docstring 里 Python 会报 invalid escape sequence 警告。）

import os
import subprocess
import sys

#: 打包时记下的项目位置。它不是唯一依据 —— 项目被挪走时下面会自己找。
ROOT_HINT = r"{root}"

#: 找到之后把新位置记在这里，下次直接命中，不用再扫盘。
MARKER_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "Agent Team")
MARKER = os.path.join(MARKER_DIR, "项目位置.txt")


def _looks_like_project(path):
    """认项目只看两个标志文件，不看目录名 —— 用户可能把文件夹改成别的名字。"""
    if not path:
        return False
    return (os.path.isfile(os.path.join(path, "启动.py"))
            and os.path.isdir(os.path.join(path, "wda")))


def _candidates():
    yield ROOT_HINT
    try:
        if os.path.isfile(MARKER):
            with open(MARKER, "r", encoding="utf-8") as fh:
                yield fh.read().strip()
    except OSError:
        pass
    home = os.path.expanduser("~")
    for base in (os.path.join(home, "Desktop"), os.path.dirname(ROOT_HINT),
                 os.path.join(home, "Documents")):
        if not base:
            continue
        try:
            for name in os.listdir(base):
                yield os.path.join(base, name)
        except OSError:
            continue
    # 最后一招：常见盘符下扫两层。只扫两层是刻意的 ——
    # 全盘递归会让双击之后等十几秒，用户以为程序没反应。
    skip = ("Windows", "Program Files", "Program Files (x86)", "ProgramData",
            "$Recycle.Bin", "System Volume Information", "AppData")
    for drive in ("C:", "D:", "E:", "F:"):
        root = drive + os.sep
        try:
            names = os.listdir(root)
        except OSError:
            continue
        for name in names:
            if name in skip:
                continue
            first = os.path.join(root, name)
            yield first
            try:
                for sub in os.listdir(first):
                    yield os.path.join(first, sub)
            except OSError:
                continue


def _resolve_root():
    seen = set()
    for path in _candidates():
        if not path:
            continue
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            continue
        seen.add(key)
        if _looks_like_project(path):
            return os.path.abspath(path)
    return ""


def _remember(path):
    try:
        os.makedirs(MARKER_DIR, exist_ok=True)
        with open(MARKER, "w", encoding="utf-8") as fh:
            fh.write(path)
    except OSError:
        pass


def main():
    root = _resolve_root()
    if not root:
        # >> 不许静默退出 <<
        # 双击了没反应，用户分不清是「没装好」还是「点错了」。
        raise SystemExit(
            "找不到AgentTeam的项目目录。\n"
            "它原先在：%s\n"
            "如果项目挪过位置，把桌面上这个文件里的 ROOT_HINT 改成新路径即可。"
            % ROOT_HINT
        )
    _remember(root)
    pythonw = os.path.join(root, ".venv", "Scripts", "pythonw.exe")
    if not os.path.isfile(pythonw):
        raise SystemExit(
            "找到了项目：%s\n"
            "但缺少运行环境：%s\n"
            "请在该目录用 python.exe 跑一次 启动.py，它会自己装好。"
            % (root, pythonw)
        )
    start = os.path.join(root, "启动.py")
    # 把自己换掉再退：这个窗口是 python.exe 拉的，
    # 留着一个黑框在桌面上会让人以为程序出错了。
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen([pythonw, start], cwd=root, creationflags=flags)


if __name__ == "__main__":
    main()
    # Popen 之后就结束这个进程，桌面上的黑窗口立刻消失。
    sys.exit(0)
'''


def desktop_dir() -> Path | None:
    for cand in (Path.home() / "Desktop", Path.home() / "OneDrive" / "Desktop"):
        if cand.is_dir():
            return cand
    return None


def launcher_path() -> Path:
    d = desktop_dir() or (Path.home() / "Desktop")
    return d / "Agent Team.py"


def content() -> str:
    return TEMPLATE.format(root=str(ROOT))


def create() -> tuple[bool, str]:
    """放文件，返回 (成功, 说明)。

    抽成函数是因为 `启动.py` 的自愈逻辑要**安静地**调它 ——
    手动跑时打印一堆提示，自动补的时候一个字都不该说。
    """
    if desktop_dir() is None:
        return False, "找不到桌面目录"
    p = launcher_path()
    try:
        # 编码写死 utf-8：桌面上的中文文件名 + 中文内容，
        # 靠系统默认编码写会踩 CP936 的坑。
        p.write_text(content(), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        return False, f"写不进去：{exc}"
    return True, str(p)


def remove_lnk() -> tuple[bool, str]:
    """把旧的快捷方式删掉。

    留着的害处不只是多一个图标：用户会以为**两个都能用**，
    然后去点那个不靠谱的（图标一样、名字一样）。
    """
    p = launcher_path().with_suffix(".lnk")
    if not p.is_file():
        return True, ""
    try:
        p.unlink()
    except OSError as exc:
        return False, f"旧的快捷方式删不掉（{p}）：{exc}"
    return True, str(p)


def main() -> int:
    ok, note = remove_lnk()
    if not ok:
        print(f"  {note}")
        print("  桌面上会同时出现 .py 和 .lnk 两个入口，删掉一个再试。")
        return 1

    ok, note = create()
    if not ok:
        print(f"  {note}")
        return 1

    print("=" * 56)
    print("  桌面启动器已就位")
    print("=" * 56)
    print(f"  {note}")
    print()
    print("  以后双击桌面上那个「Agent Team.py」就行。")
    print("  不需要图标，不需要自己配任何东西。")
    print()
    print("  一点说明：双击后会闪一下黑窗口，这是 .py 本身的限制")
    print("  （Windows 用带控制台的 python 打开 .py）。")
    print("  闪完就没了，程序自己的界面照常弹出。")
    print("  想连这一下都不要，就得用快捷方式 —— 你说过不要，那就这样。")
    return 0


if __name__ == "__main__":
    sys.exit(main())