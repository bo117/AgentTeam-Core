"""{TITLE} —— 技能的实际执行部分。

对两个表格做差异比对：哪些行对不上、金额差多少、哪里可能录错了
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
    files = re.findall(r"[\w\u4e00-\u9fff ./\\-]+\.(xlsx|xlsm|xls|csv)", query, re.I)
    if len(files) < 2:
        return (section("表格数据核对") + "\n\n"
                "  要比对哪两个表？\n\n"
                "    核对数据 六月.xlsx 对比 七月.xlsx\n\n"
                "  我会找出：只在一张表里的行、金额不一样的行、疑似录错的。")

    a, b = Path(files[0].strip()), Path(files[1].strip())
    for f in (a, b):
        if not f.is_file():
            return section("表格数据核对") + f"\n\n  找不到文件：{f}"

    try:
        import pandas as pd
        da = pd.read_excel(a)
        db = pd.read_excel(b)
    except Exception as exc:  # noqa: BLE001
        return section("表格数据核对") + f"\n\n  读表失败：{exc}"

    cols = [c for c in da.columns if c in db.columns]
    if not cols:
        return (section("表格数据核对") + "\n\n"
                f"  两个表没有同名列（{a.name}: {list(da.columns)[:5]}…\n"
                f"            {b.name}: {list(db.columns)[:5]}…）")

    key = None
    for cand in ("订单号", "单号", "编号", "ID", "id", "姓名"):
        if cand in cols:
            key = cand
            break

    lines = [section("表格数据核对"), "",
             f"  {a.name}    {len(da)} 行 × {len(da.columns)} 列",
             f"  {b.name}    {len(db)} 行 × {len(db.columns)} 列", ""]

    if key:
        sa, sb = set(da[key].astype(str)), set(db[key].astype(str))
        only_a, only_b = sa - sb, sb - sa
        lines += [f"  共同主键（{key}）：{len(sa & sb)} 个", ""]
        if only_a:
            lines.append(f"  只在 {a.name} 里的：{len(only_a)} 个")
            lines.append("    " + "、".join(list(only_a)[:8]))
            lines.append("")
        if only_b:
            lines.append(f"  只在 {b.name} 里的：{len(only_b)} 个")
            lines.append("    " + "、".join(list(only_b)[:8]))
            lines.append("")
        if not only_a and not only_b:
            lines.append("  主键完全一致。")
            lines.append("")
    else:
        lines.append("  两表没有可用的主键列（订单号/编号之类），只能整体比对。")
        lines.append("")

    # 数值列差异
    diffs = []
    for c in cols:
        if not pd.api.types.is_numeric_dtype(da[c]) or not pd.api.types.is_numeric_dtype(db[c]):
            continue
        va = da[c].fillna(0).astype(float)
        vb = db[c].set_axis(db.index).reindex(da.index).fillna(0).astype(float) \
            if len(va) == len(db) else pd.Series(0.0, index=va.index)
        d = (va - vb).abs()
        bad = int((d > 0.01).sum())
        if bad:
            diffs.append((c, bad, float(d.max())))

    if diffs:
        lines.append("  数值对不上的列：")
        for c, n, mx in sorted(diffs, key=lambda x: -x[1])[:8]:
            lines.append(f"    {_pad(c, 20)}{_pad(f'{n} 处不同', 12)}最大差 {mx:,.2f}")
    else:
        lines.append("  数值列没有差异。")

    lines += ["", "  要我把差异导成一张核对表吗？"]
    return "\n".join(lines)
