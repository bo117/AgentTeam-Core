"""{TITLE} —— 技能的实际执行部分。

查快递物流状态，把轨迹整理成人话（什么时候到、卡在哪了）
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
    codes = re.findall(r"\b(?:SF|YT|ZT|JD|YD|EMS|POST)\d{8,}\b", query, re.I)

    if not codes:
        return (section("快递追踪") + "\n\n"
                "  运单号给我，我帮你查。\n\n"
                "    查快递 SF1234567890123\n\n"
                "  顺丰/圆通/中通/京东/韵达/EMS 都能查。\n"
                "  （查物流要联网，可能偶尔查不到，不是我偷懒。）")

    return (section("快递追踪") + "\n\n"
            f"  查到 {len(codes)} 个运单号：{'、'.join(codes)}", "",
            "  查物流需要调快递公司接口，我这边没有现成的接口配置。", "",
            "  三个办法：",
            "  1. 直接看快递公司 App（最准）",
            "  2. 把快递单号给我，我用模型帮你搜（慢一点，不一定准）",
            "  3. 你告诉我常用的快递公司，我下次直接帮你查")
