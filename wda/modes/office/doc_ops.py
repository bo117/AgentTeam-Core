"""Word 文档引擎 —— python-docx 后台生成与读取 .docx。

背景
----
AgentTeam此前只有 Excel / PPT 两项能力，「写周报 / 写总结 / 写通知」这类
最常见的办公需求反而没有出口 —— 用户建了「写周报」任务却拿不到文件。
本模块补齐这一块，规则不变：**AI 只组织内容，排版全部由本地代码完成**。

能力
----
- create_doc    从结构化内容生成完整 Word（标题页信息 / 分节 / 段落 /
                项目符号 / 编号列表 / 表格）
- inspect_doc   读结构：段落数、标题层级、字数

排版约定（对齐 文档/05-输出风格.md）
-----------------------------------
- 中文正文用**微软雅黑**（Windows 必装）；西文字体不单设，避免
  「Segoe UI 套到中文上、无字形回退、各机器长相不同」的老问题。
- 标题用深色（1F2937），正文 333333，辅助信息 6B7280。
- 每条 run 都要写 `w:eastAsia`，否则中文字形不跟随字体设置。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from ...logging_setup import get_logger
from ...textfmt import human_size, notice
from ..system.desktop_ops import OpResult
from .excel_ops import out_path, resolve_path

log = get_logger("office.doc")

#: 正文字体。中文文档一律雅黑，不做花式搭配。
FONT = "微软雅黑"

#: 颜色（不带 #，hex 字符串）
INK = "1F2937"        # 标题深灰
BODY = "333333"       # 正文
MUTED = "6B7280"      # 辅助信息

#: 字号（磅）
SIZE_TITLE = 22
SIZE_SUBTITLE = 12
SIZE_H1 = 15
SIZE_BODY = 10.5
SIZE_TABLE = 9.5


def _set_run(run, *, size: float = SIZE_BODY, bold: bool = False,
             color: str = BODY, font: str = FONT) -> None:
    """给一个 run 统一设置中西文字体、字号、颜色。"""
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor

    run.font.name = font
    run.font.size = Pt(size)
    run.font.bold = bold
    try:
        run.font.color.rgb = RGBColor.from_string(color)
    except Exception:  # noqa: BLE001 - 颜色异常不该毁掉整份文档
        pass
    # 中文字形单独走 eastAsia，不写这一处设置对中文完全无效
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        from docx.oxml import OxmlElement

        rfonts = OxmlElement("w:rFonts")
        rpr.append(rfonts)
    rfonts.set(qn("w:eastAsia"), font)
    rfonts.set(qn("w:ascii"), font)
    rfonts.set(qn("w:hAnsi"), font)


def _para(doc, text: str, *, size: float = SIZE_BODY, bold: bool = False,
          color: str = BODY, space_after: float = 6, space_before: float = 0,
          indent: float = 0, line: float = 1.35):
    from docx.shared import Pt

    p = doc.add_paragraph()
    run = p.add_run(text)
    _set_run(run, size=size, bold=bold, color=color)
    pf = p.paragraph_format
    pf.space_after = Pt(space_after)
    pf.space_before = Pt(space_before)
    if indent:
        pf.left_indent = Pt(indent)
    pf.line_spacing = line
    return p


def _bullet(doc, text: str, *, numbered: bool = False, level: int = 0):
    """用「· / 1.」手工前缀，不用 Word 内置列表样式。

    内置列表样式要求模板里带 numbering 定义，缺了就退化成乱格式；
    手工前缀在任何 Word / WPS 里长相一致。
    """
    from docx.shared import Pt

    mark = "" if numbered else "· "
    p = doc.add_paragraph()
    run = p.add_run(mark + text)
    _set_run(run)
    pf = p.paragraph_format
    pf.left_indent = Pt(14 + level * 16)
    pf.first_line_indent = Pt(-11)
    pf.space_after = Pt(3)
    pf.line_spacing = 1.32
    return p


def _table(doc, header: list[str], rows: list[list[str]]):
    t = doc.add_table(rows=1 + len(rows), cols=len(header))
    t.style = "Table Grid"
    for j, h in enumerate(header):
        cell = t.rows[0].cells[j]
        cell.text = ""
        run = cell.paragraphs[0].add_run(str(h))
        _set_run(run, size=SIZE_TABLE, bold=True, color=INK)
    for i, row in enumerate(rows, start=1):
        for j in range(len(header)):
            cell = t.rows[i].cells[j]
            cell.text = ""
            val = str(row[j]) if j < len(row) else ""
            run = cell.paragraphs[0].add_run(val)
            _set_run(run, size=SIZE_TABLE)
    return t


# ------------------------------------------------------------------ 生成


def create_doc(
    out: str = "",
    title: str = "",
    subtitle: str = "",
    meta: list[str] | None = None,
    sections: list[dict] | None = None,
    footer: str = "",
) -> OpResult:
    """从结构化内容生成一份 Word 文档。

    sections 结构（字段都可选，按需出现）::

        [{"heading": "一、本周完成",
          "paragraphs": ["正文段落…"],
          "bullets":    ["要点…"],
          "numbered":   ["编号项…"],
          "table":      {"header": ["项目", "本周"],
                         "rows":   [["自检通过", "74/74"]]}}]

    meta 是标题下的信息行（周期、作者等），居中显示。
    """
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Cm, Pt

    sections = sections or []
    name = out.strip() or f"{title or '文档'}_{datetime.now():%m%d_%H%M}.docx"
    target = out_path(name)
    if target.suffix.lower() != ".docx":
        target = target.with_suffix(".docx")
    target.parent.mkdir(parents=True, exist_ok=True)

    doc = Document()

    # 页边距收窄一点，中文文档合适
    for sec in doc.sections:
        sec.top_margin = Cm(2.2)
        sec.bottom_margin = Cm(2.2)
        sec.left_margin = Cm(2.6)
        sec.right_margin = Cm(2.6)

    # ---- 标题区
    if title:
        p = doc.add_paragraph()
        run = p.add_run(title)
        _set_run(run, size=SIZE_TITLE, bold=True, color=INK)
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_after = Pt(4)

    if subtitle:
        p = doc.add_paragraph()
        run = p.add_run(subtitle)
        _set_run(run, size=SIZE_SUBTITLE, color=MUTED)
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_after = Pt(2)

    for line in (meta or []):
        p = doc.add_paragraph()
        run = p.add_run(line)
        _set_run(run, size=9.5, color=MUTED)
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_after = Pt(1)

    if title or subtitle or meta:
        _hr(doc)

    # ---- 各节
    for item in sections:
        if not isinstance(item, dict):
            continue
        heading = str(item.get("heading", "")).strip()
        if heading:
            _para(doc, heading, size=SIZE_H1, bold=True, color=INK,
                  space_before=10, space_after=6)
        for text in item.get("paragraphs") or []:
            _para(doc, str(text))
        for text in item.get("numbered") or []:
            _bullet(doc, str(text), numbered=True)
        for text in item.get("bullets") or []:
            _bullet(doc, str(text))
        tbl = item.get("table")
        if isinstance(tbl, dict):
            header = [str(h) for h in (tbl.get("header") or [])]
            rows = [[str(c) for c in r] for r in (tbl.get("rows") or [])]
            if header:
                _para(doc, "", space_after=2)
                _table(doc, header, rows)
        if item.get("spacer"):
            _para(doc, "", space_after=2)

    # ---- 页脚信息
    if footer:
        _hr(doc)
        _para(doc, footer, size=9, color=MUTED, space_after=0)

    doc.save(str(target))
    size = target.stat().st_size
    n_sections = sum(1 for s in sections if isinstance(s, dict))
    return OpResult(
        True,
        f"已生成文档：{target.name}\n"
        f"    共 {n_sections} 节   {human_size(size)}",
        files=[str(target)],
        data={"path": str(target), "sections": n_sections},
    )


def _hr(doc) -> None:
    """一条细横线。用底边框段落实现，兼容性最好。"""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt

    p = doc.add_paragraph()
    p.paragraph_format.space_after = Pt(6)
    p.paragraph_format.space_before = Pt(2)
    ppr = p._element.get_or_add_pPr()
    pbdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "6")
    bottom.set(qn("w:color"), "D1D5DB")
    bottom.set(qn("w:space"), "1")
    pbdr.append(bottom)
    ppr.append(pbdr)


# ------------------------------------------------------------------ 读取


def inspect_doc(file: str) -> OpResult:
    from docx import Document

    path = resolve_path(file)
    size = path.stat().st_size
    try:
        doc = Document(str(path))
    except Exception as exc:  # noqa: BLE001
        return OpResult(False, f"打不开这个文档：{exc}")

    paras = [p for p in doc.paragraphs if p.text.strip()]
    words = sum(len(p.text) for p in paras)
    heads: list[str] = []
    for p in paras:
        txt = p.text.strip()
        big = any(
            (r.font.size and r.font.size.pt >= 14) or r.font.bold
            for r in p.runs
        )
        if big and len(txt) < 40:
            heads.append(txt)

    lines = [f"{path.name}    {human_size(size)}"]
    lines.append(f"{len(paras)} 个段落    {len(doc.tables)} 个表格    {words} 字")
    if heads:
        lines.append("")
        lines.append("结构")
        for h in heads[:14]:
            lines.append(f"  {h}")
        if len(heads) > 14:
            lines.append(f"  …还有 {len(heads) - 14} 个标题")
    else:
        lines.append("")
        lines.append(notice("没有识别到明显的标题"))

    return OpResult(
        True,
        "\n".join(lines),
        files=[str(path)],
        data={"path": str(path), "paragraphs": len(paras), "chars": words},
    )


__all__ = ["create_doc", "inspect_doc",
           "SIZE_TITLE", "SIZE_H1", "SIZE_BODY"]
