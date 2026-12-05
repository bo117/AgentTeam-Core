"""{TITLE} —— 技能的实际执行部分。

读日志找异常和错误模式，统计高频报错，给出最可能的原因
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


_ERR = re.compile(r"(Traceback|ERROR|Exception|FATAL|panic:|错误|失败|异常)", re.I)
_WARN = re.compile(r"(WARN|WARNING|警告)", re.I)


async def run(args: dict) -> str:
    from wda.textfmt import section

    from wda.config import LOG_DIR

    query = (args.get("query") or args.get("text") or "").strip()

    m = re.search(r"([\w\u4e00-\u9fff ./\\-]+\.(log|txt|out))", query)
    if m:
        target = Path(m.group(1).strip())
    else:
        logs = sorted(LOG_DIR.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not logs:
            return section("日志分析") + "\n\n  没找到日志文件。"
        target = logs[0]

    if not target.is_file():
        return section("日志分析") + f"\n\n  找不到日志：{target}"

    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return section("日志分析") + f"\n\n  读不了：{exc}"

    errs: list[tuple[int, str]] = []
    warns = 0
    for i, ln in enumerate(lines, 1):
        if _ERR.search(ln):
            errs.append((i, ln))
        elif _WARN.search(ln):
            warns += 1

    lines_out = [section("日志分析"), "",
                 f"  {target.name}　{target.stat().st_size / 1024:.0f} KB　"
                 f"{len(lines)} 行", ""]

    if not errs:
        lines_out += [f"  没有报错（{warns} 条警告）。", "",
                      "  日志是干净的。"]
        return "\n".join(lines_out)

    # 按错误模式聚类：同一类错误出现多少次
    patterns: dict[str, int] = {}
    samples: dict[str, str] = {}
    for _i, ln in errs:
        key = _norm(ln)
        patterns[key] = patterns.get(key, 0) + 1
        samples.setdefault(key, ln[:160])

    top = sorted(patterns.items(), key=lambda kv: -kv[1])[:8]
    lines_out += [f"  {len(errs)} 处报错，{warns} 条警告。"
                  f" 归成 {len(patterns)} 类：", ""]
    for key, n in top:
        lines_out.append(f"  {_pad(str(n) + ' 次', 10)}{samples[key]}")

    lines_out += ["", "  最后 3 处报错："]
    for i, ln in errs[-3:]:
        lines_out.append(f"    第 {i} 行　{ln[:180]}")

    lines_out += ["", "  把完整报错贴给我，我能直接看出问题在哪。"]
    return "\n".join(lines_out)


def _norm(ln: str) -> str:
    """把一行错误归一成模式：去掉数字、时间戳、引号内容。"""
    s = _ERR.sub("", ln)
    s = re.sub(r"\d{2}:\d{2}:\d{2}(\.\d+)?", "", s)
    s = re.sub(r"\d+", "#", s)
    s = re.sub(r"'[^']*'", "'X'", s)
    s = re.sub(r'"[^"]*"', '"X"', s)
    return s.strip()[:120] or "(空)"
