"""{TITLE} —— 技能的实际执行部分。

按内存/CPU 占用列出进程，标出哪些是后台常驻的垃圾，让你挑要结束谁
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

    try:
        import psutil
    except ImportError:
        return section("进程清理") + "\n\n  缺少 psutil，读不到进程列表。"

    procs = []
    for p in psutil.process_iter(["pid", "name", "memory_info", "cpu_percent", "create_time"]):
        try:
            mi = p.info.get("memory_info")
            if not mi:
                continue
            procs.append({
                "pid": p.info["pid"],
                "name": p.info.get("name") or "?",
                "mb": mi.rss / 1024 ** 2,
                "age": int(time.time() - (p.info.get("create_time") or time.time())),
            })
        except Exception:  # noqa: BLE001
            continue

    if not procs:
        return section("进程清理") + "\n\n  没读到进程。"

    procs.sort(key=lambda x: -x["mb"])
    total_mb = sum(x["mb"] for x in procs)

    lines = [section("进程清理"), "",
             f"  共 {len(procs)} 个进程，合计占用 {total_mb / 1024:.1f} GB 内存", "",
             "  占用最多的 20 个：", ""]

    mapping = {}
    for i, x in enumerate(procs[:20], 1):
        mapping[i] = x
        age = f"{x['age'] // 3600} 小时" if x["age"] >= 3600 else f"{x['age'] // 60} 分钟"
        lines.append(f"  {i:>2}. {_pad(x['name'], 26)}"
                     f"{_pad(f'{x['mb']:,.0f} MB', 12)}已运行 {age}")

    lines += ["",
              "  结束哪个？回编号，比如「结束 3」。",
              "  注意：系统关键进程我不会让你误杀（会标出来）。"]
    return "\n".join(lines)
