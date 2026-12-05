"""{TITLE} —— 技能的实际执行部分。

对比两个文件/两段配置的差异，按行告诉你哪里不一样（忽略顺序和空白）
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path


def _pad(s: str, w: int) -> str:
    n = sum(2 if ord(c) > 0x2E80 else 1 for c in s)
    return s + " " * max(0, w - n)


async def run(args: dict) -> str:
    from wda.textfmt import section

    query = (args.get("query") or args.get("text") or "").strip()
    files = re.findall(r"[\w\u4e00-\u9fff ./\\-]+\.[\w]{1,6}", query)
    if len(files) < 2:
        return (section("配置对比") + "\n\n"
                "  对比哪两个文件？\n\n"
                "    对比配置 a.yaml 对比 b.yaml\n\n"
                "  支持任何文本文件（yaml/json/py/ini/txt）。")

    a, b = Path(files[0].strip()), Path(files[1].strip())
    for f in (a, b):
        if not f.is_file():
            return section("配置对比") + f"\n\n  找不到文件：{f}"

    try:
        la = a.read_text(encoding="utf-8", errors="replace").splitlines()
        lb = b.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return section("配置对比") + f"\n\n  读不了：{exc}"

    import difflib
    diff = list(difflib.unified_diff(
        [_pad(s, 0) or "" for s in la], [_pad(s, 0) or "" for s in lb],
        fromfile=a.name, tofile=b.name, lineterm="", n=1))

    adds = sum(1 for d in diff if d.startswith("+") and not d.startswith("+++"))
    dels = sum(1 for d in diff if d.startswith("-") and not d.startswith("---"))

    if not diff:
        return (section("配置对比") + "\n\n"
                f"  {a.name} 和 {b.name} **完全一样**。")

    lines = [section("配置对比"), "",
             f"  {a.name}  →  {b.name}", "",
             f"  +{adds} 行　-{dels} 行", ""]
    lines += diff[:60]
    if len(diff) > 60:
        lines.append(f"  …… 还有 {len(diff) - 60} 行")
    lines += ["", "  要我把差异写成一个新文件吗？"]
    return "\n".join(lines)
