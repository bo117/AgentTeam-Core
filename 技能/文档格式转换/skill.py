"""{TITLE} —— 技能的实际执行部分。

在 docx / md / txt / html 之间互转，保留基本格式（标题、列表、表格会简化）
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

    m = re.search(r"([\w\u4e00-\u9fff ./\\-]+\.(docx|md|txt|html|htm))", query, re.I)
    if not m:
        return (section("文档格式转换") + "\n\n"
                "  转哪个文件？\n\n"
                "    格式转换 报告.docx 转成 markdown\n\n"
                "  支持 docx / md / txt / html 互转。")

    src = Path(m.group(1).strip())
    if not src.is_file():
        return section("文档格式转换") + f"\n\n  找不到文件：{src}"

    m2 = re.search(r"转成?\s*(docx|markdown|md|txt|html|htm|文字)", query, re.I)
    if not m2:
        return (section("文档格式转换") + "\n\n"
                f"  找到 {src.name}。转成什么？\n\n"
                "    格式转换 报告.docx 转成 markdown")

    dst_kind = m2.group(1).lower()
    dst_kind = "md" if dst_kind == "markdown" else ("txt" if dst_kind == "文字" else dst_kind)
    dst = src.with_suffix("." + dst_kind)

    # ---- 读
    try:
        if src.suffix.lower() in (".docx",):
            from docx import Document
            doc = Document(str(src))
            parts = [p.text for p in doc.paragraphs]
            for t in doc.tables:
                for row in t.rows:
                    parts.append(" | ".join(c.text for c in row.cells))
            body = "\n".join(parts)
        else:
            body = src.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        return section("文档格式转换") + f"\n\n  读不了 {src.name}：{exc}"

    # ---- 写
    try:
        if dst_kind == "docx":
            from docx import Document
            doc = Document()
            for line in body.splitlines():
                line = line.rstrip()
                if line.startswith("### "):
                    doc.add_heading(line[4:], level=3)
                elif line.startswith("## "):
                    doc.add_heading(line[3:], level=2)
                elif line.startswith("# "):
                    doc.add_heading(line[2:], level=1)
                elif line.strip():
                    doc.add_paragraph(line)
                else:
                    doc.add_paragraph("")
            doc.save(str(dst))
        elif dst_kind == "md" and src.suffix.lower() != ".md":
            # 纯文本 → markdown 只是加结构，最诚实的做法是原样写
            dst.write_text(body, encoding="utf-8")
        else:
            dst.write_text(body, encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        return section("文档格式转换") + f"\n\n  写不了：{exc}"

    return (section("文档格式转换") + "\n\n"
            f"  {src.name} → {dst.name}", "",
            f"  存到：{dst}", "",
            f"  {dst.stat().st_size / 1024:.0f} KB")
