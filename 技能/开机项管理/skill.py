"""{TITLE} —— 技能的实际执行部分。

列出所有开机自动启动的程序，标明来源和大小，让你决定留哪些
"""

from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path


def _pad(s: str, w: int) -> str:
    n = sum(2 if ord(c) > 0x2E80 else 1 for c in s)
    return s + " " * max(0, w - n)


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"

def _items() -> list[tuple[str, str, str]]:
    """(名字, 来源, 位置)。两个 Run 键 + 启动文件夹。"""
    out: list[tuple[str, str, str]] = []
    if sys.platform != "win32":
        return out
    import winreg

    for root, label, path in (
        (winreg.HKEY_CURRENT_USER, "当前用户",
         r"Software\Microsoft\Windows\CurrentVersion\Run"),
        (winreg.HKEY_LOCAL_MACHINE, "所有用户",
         r"Software\Microsoft\Windows\CurrentVersion\Run"),
    ):
        try:
            with winreg.OpenKey(root, path) as k:
                i = 0
                while True:
                    try:
                        name, val, _t = winreg.EnumValue(k, i)
                        i += 1
                    except OSError:
                        break
                    exe = val.split('"')[1] if '"' in val else val.split()[0]
                    out.append((name, label, exe))
        except OSError:
            pass

    startup = os.path.expandvars(r"%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup")
    if os.path.isdir(startup):
        for f in os.listdir(startup):
            if f.lower().endswith(".lnk"):
                out.append((f[:-4], "启动文件夹", startup))
    return out


async def run(args: dict) -> str:
    from wda.textfmt import section

    items = _items()
    if not items:
        return (section("开机项管理") + "\n\n"
                "  没查到开机自启项 —— 要么系统很干净，要么这个功能在别的系统上。")

    # 分组：启动文件夹的通常是用户自己放的（更该问），Run 键的很多是软件装的
    lines = [section("开机项管理"), "",
             f"  开机自动启动的程序：{len(items)} 个", ""]

    by_src: dict[str, list] = {}
    for n, src, exe in items:
        by_src.setdefault(src, []).append((n, exe))

    idx = 0
    mapping: dict[int, tuple[str, str]] = {}
    for src, group in by_src.items():
        lines.append(f"  【{src}】{len(group)} 个")
        for n, exe in group:
            idx += 1
            mapping[idx] = (n, exe)
            size = ""
            p = Path(exe)
            if p.is_file():
                try:
                    size = f"  {p.stat().st_size / 1024 / 1024:.0f} MB"
                except OSError:
                    size = ""
            lines.append(f"  {idx:>2}. {_pad(n, 26)}{size}")
        lines.append("")

    lines.append("  关掉哪些？回编号，比如「关掉 3 和 7」——只关这一个开机启动，")
    lines.append("  不影响你正常打开它（要不要完全卸载另说）。")
    return "\n".join(lines)
