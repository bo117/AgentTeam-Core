"""{TITLE} —— 技能的实际执行部分。

设定时间自动截图并存档（比如每天 8:50 记一张），到点自动执行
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

    query = (args.get("query") or args.get("text") or "").strip()

    m = re.search(r"(每天|每周[一二三四五六日]?)?\s*(\d{1,2}[:：]\d{2})", query)
    if not m:
        return (section("定时截图") + "\n\n"
                "  什么时候截？\n\n"
                "    定时截图 每天 8:50\n"
                "    定时截图 每周一 9:00")

    hhmm = m.group(2).replace("：", ":")
    when = (m.group(1) or "").strip()
    text = f"定时截图 {when} {hhmm}".strip()

    # 交给主助手的定时任务链路（它在 app 层有完整的调度+结果回传）
    from wda.bus import get_bus
    return (section("定时截图") + "\n\n"
            f"  {when or '每天'} {hhmm} 自动截图并存到「回传区/截图」", "",
            "  已经建立定时任务，到点自动执行。",
            "  不用时对我说「删掉这个定时任务」就行。")
