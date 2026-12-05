"""{TITLE} —— 技能的实际执行部分。

扫项目里所有 TODO/FIXME/HACK/XXX，按文件和行号列出来，顺便告诉你哪些是真债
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


_PAT = re.compile(r"\b(TODO|FIXME|HACK|XXX|BUG|DEPRECATED)\b[:：]?\s*(.*)$", re.I)
_SKIP = {"node_modules", ".git", ".venv", "venv", "__pycache__", "dist", "build",
         ".next", "site-packages", ".idea", ".vscode"}


async def run(args: dict) -> str:
    from wda.textfmt import section

    from wda.coding.workspace import Workspace

    query = (args.get("query") or args.get("text") or "").strip()
    m = re.search(r"([A-Za-z]:[\\/][^\s，。]+)", query)
    root = Path(m.group(1).rstrip("\\/")) if m else Path(__file__).resolve().parents[2]
    root = root if root.is_dir() else Path(__file__).resolve().parents[2]

    hits: list[tuple[str, int, str, str]] = []
    for cur, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _SKIP and not d.startswith(".")]
        for f in files:
            if Path(f).suffix.lower() not in (".py", ".js", ".ts", ".tsx", ".jsx",
                                             ".java", ".go", ".rs", ".c", ".cpp", ".md"):
                continue
            p = Path(cur) / f
            try:
                lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for i, ln in enumerate(lines, 1):
                mm = _PAT.search(ln)
                if mm:
                    hits.append((str(p.relative_to(root)), i, mm.group(1).upper(),
                                 mm.group(2).strip()[:80]))

    if not hits:
        return (section("TODO 收集") + "\n\n"
                f"  扫完 {root}，没找到 TODO / FIXME / HACK。\n\n"
                "  挺干净的。")

    by_kind: dict[str, int] = {}
    for _f, _i, kind, _t in hits:
        by_kind[kind] = by_kind.get(kind, 0) + 1

    lines = [section("TODO 收集"), "",
             f"  {root}", "",
             f"  共 {len(hits)} 处　" + "　".join(f"{k} {v}" for k, v in sorted(by_kind.items())), ""]
    for f, i, kind, text in hits[:40]:
        lines.append(f"  {_pad(f, 40)}{_pad(f':{i}', 8)}{_pad(kind, 8)}{text}")
    if len(hits) > 40:
        lines.append(f"  …… 还有 {len(hits) - 40} 处")

    lines += ["", "  要我列一个待办清单文档吗？或者挑几条真该做的开始做。"]
    return "\n".join(lines)
