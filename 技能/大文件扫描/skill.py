"""{TITLE} —— 技能的实际执行部分。

按大小排序列出指定目录里的大文件，告诉你哪些占地方、能不能删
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

def _resolve_root(args: dict, query: str) -> tuple[Path, float, int]:
    """从话里解析：扫哪个目录、多小算大、最多列几个。"""
    from wda.config import OUTBOX_DIR

    m = re.search(r"([A-Za-z]:[\\/][^\s，。]+)", query)
    root = Path(m.group(1).rstrip("\\/")) if m else OUTBOX_DIR
    min_mb = 100.0
    m2 = re.search(r"(\d+)\s*(MB|兆|G|GB)", query, re.I)
    if m2:
        v = float(m2.group(1))
        min_mb = v * 1024 if m2.group(2).upper().startswith("G") else v
    return root, min_mb, 30


def _scan(root: Path, min_mb: float, limit: int) -> list[tuple[Path, float]]:
    # 有大目录时先交给 Go 加速器：并发 stat、只回最大那几条。
    # 拿不到就退回下面这段原有的 os.walk —— 功能不能因为没编译就消失。
    try:
        from wda import accel

        if accel.available():
            data = accel.fs_scan(str(root), min_bytes=int(min_mb * 1024 ** 2), limit=limit)
            return [(Path(item["path"]), item["bytes"] / 1024 ** 2) for item in data["items"]]
    except Exception:  # noqa: BLE001
        pass
    out: list[tuple[Path, float]] = []
    try:
        for cur, _dirs, files in os.walk(root):
            for f in files:
                p = Path(cur) / f
                try:
                    sz = p.stat().st_size / 1024 ** 2
                except OSError:
                    continue
                if sz >= min_mb:
                    out.append((p, sz))
    except OSError:
        pass
    out.sort(key=lambda kv: -kv[1])
    return out[:limit]


def _folder_size(p: Path, depth: int = 0) -> float:
    if p.is_file():
        try:
            return p.stat().st_size / 1024 ** 3
        except OSError:
            return 0.0
    total = 0.0
    try:
        for f in p.iterdir():
            if depth < 3:
                total += _folder_size(f, depth + 1)
    except OSError:
        pass
    return total


async def run(args: dict) -> str:
    from wda.textfmt import section

    query = (args.get("query") or args.get("text") or "").strip()
    root, min_mb, limit = _resolve_root(args, query)

    if not root.is_dir():
        return (section("大文件扫描") + "\n\n"
                f"  {root} 不存在或不是目录。\n\n"
                "  给我一个真实路径，比如「大文件扫描 D:\\下载」。")

    files = _scan(root, min_mb, limit)
    if not files:
        return (section("大文件扫描") + "\n\n"
                f"  扫完 {root}，没有超过 {min_mb:.0f} MB 的文件。")

    total = sum(sz for _p, sz in files)

    lines = [section("大文件扫描"), "",
             f"  {root}", "",
             f"  找到 {len(files)} 个大文件，合计 {total:.1f} GB", ""]

    for p, sz in files[:20]:
        lines.append(f"  {_pad(str(Path(p).name), 34)}{_pad(f'{sz:,.0f} MB', 12)}{p.parent}")

    # 按目录汇总：用户真正想知道的是"哪个文件夹最占地"
    by_dir: dict[str, float] = {}
    for p, sz in files:
        by_dir[str(p.parent)] = by_dir.get(str(p.parent), 0.0) + sz
    top = sorted(by_dir.items(), key=lambda kv: -kv[1])[:5]
    if top:
        lines += ["", "  按目录汇总（最占地的地方）"]
        for d, sz in top:
            lines.append(f"  {_pad(d, 46)}{_pad(f'{sz:.1f} GB', 10)}")

    lines += ["", "  要删哪些？告诉我文件名或目录，我先给你确认。"]
    return "\n".join(lines)
