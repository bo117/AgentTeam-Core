"""{TITLE} —— 技能的实际执行部分。

从散落的工作记录/文件里整理出一份周报：做了什么、结果如何、下周计划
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

_WEEK_WORDS = ("本周", "这周", "上周", "总结", "做完", "完成", "提交", "上线",
               "发布", "修复", "优化", "讨论", "对接")


async def run(args: dict) -> str:
    from wda.textfmt import section

    from wda.ai import get_ai

    text = (args.get("text") or "").strip()
    query = (args.get("query") or "").strip()

    # 从消息里捞"做过什么"的线索
    facts = [w for w in re.split(r"[\n。；;，,]", text) if any(k in w for k in _WEEK_WORDS)]
    facts = [f.strip() for f in facts if len(f.strip()) > 4][:20]

    if not facts:
        return (section("周报生成") + "\n\n"
                "  这周做了哪些事？直接说，不用整理格式：\n\n"
                "    周报 我这周完成了登录接口、对接了支付、修了三个线上问题\n\n"
                "  我会按「做了什么 / 结果 / 下周计划」整理成周报。")

    ai = get_ai()
    if not ai.endpoint.ready:
        return (section("周报生成") + "\n\n"
                "  抓到这些记录，但没配 API Key，我没法写成通顺的周报。\n\n"
                + "  记录：" + "；".join(facts[:5]))

    prompt = (
        "把下面这些工作记录整理成一份周报。\n\n"
        "要求：\n"
        "1. 分三块：本周完成（按重要性排序）、遇到的问题、下周计划；\n"
        "2. 用中文，不空话，每条写清楚「做了什么 → 带来什么」；\n"
        "3. 不要编造记录里没有的事；\n"
        "4. 长度控制在 300 字内。\n\n"
        "工作记录：\n" + "\n".join(f"- {f}" for f in facts)
    )
    try:
        res = await ai.chat(
            [{"role": "system", "content": "你是写周报的下属，简洁、具体、不谄媚。"},
             {"role": "user", "content": prompt}],
            temperature=0.4, max_tokens=1200,
        )
    except Exception as exc:  # noqa: BLE001
        return section("周报生成") + f"\n\n  生成失败：{exc}"

    return (section("周报") + "\n\n" + (res.text or "").strip())
