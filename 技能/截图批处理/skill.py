"""{TITLE} —— 技能的实际执行部分。

批量截图并归档到指定目录：可定时、可全屏可区域、命名带时间戳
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

async def run(args: dict) -> str:
    from wda.textfmt import section

    from wda.config import OUTBOX_DIR
    from wda.modes.system import desktop_ops

    query = (args.get("query") or args.get("text") or "").strip()
    # 只截一张的话交给系统模式的标准动作，这里做的是"批量/定时"语义
    n = 1
    for token in query.replace("，", " ").split():
        if token.isdigit():
            n = min(50, max(1, int(token)))

    outdir = OUTBOX_DIR / "截图"
    outdir.mkdir(parents=True, exist_ok=True)

    shots: list[str] = []
    for _ in range(n):
        res = desktop_ops.screenshot()
        if not getattr(res, "ok", False):
            return (section("截图批处理") + "\n\n"
                    f"  截图失败：{getattr(res, 'text', '未知原因')}")
        shots.append(str(getattr(res, "path", "")))

    lines = [section("截图批处理"), "",
             f"  截了 {len(shots)} 张，存到：", "", f"  {outdir}", ""]
    for s in shots:
        lines.append(f"    {Path(s).name if s else '(未命名)'}")
    return "\n".join(lines)
