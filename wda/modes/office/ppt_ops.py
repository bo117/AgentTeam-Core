"""PPT 处理引擎 —— python-pptx 后台生成与修改。

能力
----
- 读结构：页数、每页版式、标题、正文要点
- 从大纲生成完整演示文稿（带标题页、目录逻辑、讲者备注）
- 增删改：加页、改文本、批量换字体
- 换主题：内置几套配色方案，一键刷全局字体与主色
- 导出 PDF：优先 PowerPoint COM，其次 LibreOffice 无头模式
"""

from __future__ import annotations

import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from ...logging_setup import get_logger
from ...textfmt import failure, human_size, notice
from ..system.desktop_ops import OpResult
from .excel_ops import backup, out_path, resolve_path

log = get_logger("office.ppt")

# ------------------------------------------------------------------ 主题

#: 内置配色。(主色, 辅色, 正文色, 强调色)
PALETTES: dict[str, tuple[str, str, str, str]] = {
    "business_blue": ("1F4E79", "2E75B6", "333333", "C00000"),
    "warm": ("8C3B24", "D97742", "3F3A36", "F2B441"),
    "cool": ("134E4A", "0F766E", "334155", "38BDF8"),
    "mono": ("111827", "6B7280", "1F2937", "9CA3AF"),
    "forest": ("14532D", "15803D", "292524", "FACC15"),
}

LAYOUT_TITLE = 0
LAYOUT_TITLE_CONTENT = 1
LAYOUT_TWO_CONTENT = 3
LAYOUT_BLANK = 6


# ------------------------------------------------------------------ 读取


def inspect_ppt(file: str) -> OpResult:
    from pptx import Presentation

    path = resolve_path(file)
    size = path.stat().st_size
    try:
        prs = Presentation(str(path))
    except Exception as exc:  # noqa: BLE001
        return OpResult(False, f"打不开这个 PPT：{exc}")

    lines = [f"{path.name}    {human_size(size)}"]
    lines.append(
        f"{prs.slide_width.inches:.1f} × {prs.slide_height.inches:.1f} 英寸"
        f"    {len(prs.slides)} 页"
    )

    slides_meta: list[dict[str, Any]] = []
    for i, slide in enumerate(prs.slides, 1):
        title = ""
        bullets: list[str] = []
        has_pic = has_table = has_chart = False
        for shape in slide.shapes:
            if shape.shape_type == 13:  # PICTURE
                has_pic = True
            if getattr(shape, "has_table", False) and shape.has_table:
                has_table = True
            if getattr(shape, "has_chart", False) and shape.has_chart:
                has_chart = True
            if not shape.has_text_frame:
                continue
            txt = shape.text_frame.text.strip()
            if not txt:
                continue
            if not title and (shape.is_placeholder and shape.name.lower().startswith(("title", "标题"))):
                title = txt.splitlines()[0][:60]
            else:
                for ln in txt.splitlines():
                    ln = ln.strip()
                    if ln and len(bullets) < 6:
                        bullets.append(ln[:60])

        if not title:
            for shape in slide.shapes:
                if shape.has_text_frame and shape.text_frame.text.strip():
                    title = shape.text_frame.text.strip().splitlines()[0][:60]
                    break

        tags = "  ".join(
            t for t in (
                "图片" if has_pic else "",
                "表格" if has_table else "",
                "图表" if has_chart else "",
            ) if t
        )
        lines.append("")
        lines.append(f"  {i:>2}  {title or '(无标题)'}" + (f"    {tags}" if tags else ""))
        for b in bullets[:3]:
            lines.append(f"        {b}")
        if len(bullets) > 3:
            lines.append(f"        …还有 {len(bullets) - 3} 条")

        slides_meta.append({"index": i, "title": title, "bullets": bullets})

    if not slides_meta:
        lines.append("")
        lines.append(notice("这是一个空演示文稿"))

    return OpResult(
        True,
        "\n".join(lines),
        files=[str(path)],
        data={"path": str(path), "count": len(slides_meta), "slides": slides_meta},
    )


# ------------------------------------------------------------------ 生成


def create_ppt(
    out: str = "",
    title: str = "",
    subtitle: str = "",
    slides: list[dict] | None = None,
    palette: str = "business_blue",
) -> OpResult:
    """从大纲生成演示文稿。

    slides 结构：[{"title": "...", "bullets": ["...", "..."], "notes": "..."}]
    """
    from pptx import Presentation
    from pptx.util import Pt

    slides = slides or []
    target = out_path(out or f"{title or '演示文稿'}_{datetime.now():%m%d_%H%M}.pptx")
    if target.suffix.lower() != ".pptx":
        target = target.with_suffix(".pptx")

    prs = Presentation()
    colors = PALETTES.get(palette, PALETTES["business_blue"])
    primary, secondary, body_color, accent = colors

    # ---- 封面
    cover = prs.slides.add_slide(prs.slide_layouts[LAYOUT_TITLE])
    if cover.shapes.title:
        cover.shapes.title.text = title or "演示文稿"
        _style_run(cover.shapes.title.text_frame, color=primary, size=40, bold=True)
    if subtitle and len(cover.placeholders) > 1:
        try:
            cover.placeholders[1].text = subtitle
            _style_run(cover.placeholders[1].text_frame, color=secondary, size=18)
        except (KeyError, IndexError):
            pass

    # ---- 正文页
    for item in slides:
        if not isinstance(item, dict):
            continue
        stitle = str(item.get("title", "")).strip()
        bullets = [str(b).strip() for b in (item.get("bullets") or []) if str(b).strip()]
        notes = str(item.get("notes", "")).strip()

        slide = prs.slides.add_slide(prs.slide_layouts[LAYOUT_TITLE_CONTENT])
        if slide.shapes.title:
            slide.shapes.title.text = stitle or " "
            _style_run(slide.shapes.title.text_frame, color=primary, size=28, bold=True)

        body = _find_body_placeholder(slide)
        if body is not None:
            tf = body.text_frame
            tf.clear()
            for i, b in enumerate(bullets):
                para = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
                para.text = b
                para.level = 0
                _style_para(para, color=body_color, size=18)
        if notes and slide.has_notes_slide:
            slide.notes_slide.notes_text_frame.text = notes

    # ---- 结尾页
    if slides:
        end = prs.slides.add_slide(prs.slide_layouts[LAYOUT_TITLE])
        if end.shapes.title:
            end.shapes.title.text = "谢谢"
            _style_run(end.shapes.title.text_frame, color=secondary, size=36, bold=True)

    prs.save(str(target))
    n = len(prs.slides)
    return OpResult(
        True,
        f"已生成演示文稿：{target.name}\n共 {n} 页（封面 + {len(slides)} 页正文 + 结尾）",
        files=[str(target)],
        data={"path": str(target), "slides": n},
    )


def add_slide(
    file: str, title: str = "", bullets: list[str] | None = None,
    layout: str = "bullets", notes: str = "",
) -> OpResult:
    from pptx import Presentation

    path = resolve_path(file)
    backup(path)
    prs = Presentation(str(path))

    layout_map = {
        "bullets": LAYOUT_TITLE_CONTENT,
        "title": LAYOUT_TITLE,
        "two_content": LAYOUT_TWO_CONTENT,
        "blank": LAYOUT_BLANK,
    }
    idx = layout_map.get(layout, LAYOUT_TITLE_CONTENT)
    idx = min(idx, len(prs.slide_layouts) - 1)
    slide = prs.slides.add_slide(prs.slide_layouts[idx])

    if title and slide.shapes.title:
        slide.shapes.title.text = title

    bl = [str(b).strip() for b in (bullets or []) if str(b).strip()]
    body = _find_body_placeholder(slide)
    if bl and body is not None:
        tf = body.text_frame
        tf.clear()
        for i, b in enumerate(bl):
            para = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
            para.text = b
    if notes and slide.has_notes_slide:
        slide.notes_slide.notes_text_frame.text = notes

    prs.save(str(path))
    return OpResult(
        True,
        f"已新增 1 页（第 {len(prs.slides)} 页）：{title or '(无标题)'}",
        files=[str(path)],
        data={"path": str(path), "count": len(prs.slides)},
    )


# ------------------------------------------------------------------ 修改


def replace_text(file: str, find: str = "", replace: str = "") -> OpResult:
    from pptx import Presentation

    if not find:
        return OpResult(False, "要替换什么？")

    path = resolve_path(file)
    backup(path)
    prs = Presentation(str(path))
    hits = 0

    for slide in prs.slides:
        for shape in slide.shapes:
            if not shape.has_text_frame:
                continue
            for para in shape.text_frame.paragraphs:
                for run in para.runs:
                    if find in run.text:
                        run.text = run.text.replace(find, replace)
                        hits += 1
            # 表格里的文字
            if getattr(shape, "has_table", False) and shape.has_table:
                for row in shape.table.rows:
                    for cell in row.cells:
                        for para in cell.text_frame.paragraphs:
                            for run in para.runs:
                                if find in run.text:
                                    run.text = run.text.replace(find, replace)
                                    hits += 1

    prs.save(str(path))
    return OpResult(
        hits > 0,
        f"替换了 {hits} 处「{find}」->「{replace}」。"
        + ("" if hits else "\n没找到这个文本，注意要完全匹配（含标点）。"),
        files=[str(path)],
        data={"replacements": hits},
    )


def set_font(
    file: str, font: str = "", size: int | None = None,
    apply_to: str = "all", color: str = "",
) -> OpResult:
    """批量改字体。apply_to: all | title | body"""
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.util import Pt

    if not font and not size and not color:
        return OpResult(False, "没说要改什么（字体/字号/颜色）。")

    path = resolve_path(file)
    backup(path)
    prs = Presentation(str(path))
    changed = 0

    for slide in prs.slides:
        for shape in slide.shapes:
            if not shape.has_text_frame:
                continue
            is_title = bool(shape.is_placeholder and shape.name.lower().startswith(("title", "标题")))
            if apply_to == "title" and not is_title:
                continue
            if apply_to == "body" and is_title:
                continue
            for para in shape.text_frame.paragraphs:
                for run in para.runs:
                    _apply_run_style(run, font=font, size=size, color=color)
                    changed += 1

    prs.save(str(path))
    return OpResult(
        True,
        f"已更新 {changed} 段文字（字体={font or '不变'}，字号={size or '不变'}）。",
        files=[str(path)],
        data={"runs": changed},
    )


def set_theme(file: str, palette: str = "business_blue", font: str = "") -> OpResult:
    """换主题：主色刷标题、正文字色统一、可选统一字体。"""
    from pptx import Presentation
    from pptx.dml.color import RGBColor

    colors = PALETTES.get(palette)
    if colors is None:
        return OpResult(
            False,
            f"没有这套配色「{palette}」。可选：{'、'.join(PALETTES)}",
        )

    path = resolve_path(file)
    backup(path)
    prs = Presentation(str(path))
    primary, secondary, body_color, _accent = colors
    touched = 0

    for i, slide in enumerate(prs.slides):
        for shape in slide.shapes:
            if not shape.has_text_frame:
                continue
            is_title = bool(shape.is_placeholder and shape.name.lower().startswith(("title", "标题")))
            target_color = primary if is_title else body_color
            for para in shape.text_frame.paragraphs:
                for run in para.runs:
                    try:
                        run.font.color.rgb = RGBColor.from_string(target_color)
                        if font:
                            run.font.name = font
                        touched += 1
                    except Exception:  # noqa: BLE001
                        continue

    prs.save(str(path))
    return OpResult(
        True,
        f"已应用主题「{palette}」：主色 #{primary}，正文 #{body_color}"
        + (f"，字体 {font}" if font else "")
        + f"\n影响 {touched} 段文字。",
        files=[str(path)],
        data={"palette": palette, "runs": touched},
    )


def export_pdf(file: str, out: str = "") -> OpResult:
    """导出 PDF。PowerPoint COM -> LibreOffice 依次尝试。"""
    path = resolve_path(file)
    target = out_path(out) if out else path.with_suffix(".pdf")
    if target.suffix.lower() != ".pdf":
        target = target.with_suffix(".pdf")

    # ---- 方案 1：本机 PowerPoint（画质最保真）
    try:
        import win32com.client  # type: ignore

        app = win32com.client.Dispatch("PowerPoint.Application")
        pres = app.Presentations.Open(str(path), WithWindow=False)
        pres.SaveAs(str(target), 32)  # 32 = ppSaveAsPDF
        pres.Close()
        try:
            app.Quit()
        except Exception:  # noqa: BLE001
            pass
        if target.exists():
            return OpResult(
                True,
                f"已导出 PDF（PowerPoint）：{target.name} ({human_size(target.stat().st_size)})",
                files=[str(target)],
                data={"path": str(target)},
            )
    except Exception as exc:  # noqa: BLE001
        log.info("PowerPoint COM 导出不可用：%s", exc)

    # ---- 方案 2：LibreOffice 无头模式
    soffice = shutil.which("soffice") or shutil.which("soffice.exe")
    if not soffice:
        for cand in (
            r"C:\Program Files\LibreOffice\program\soffice.exe",
            r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
        ):
            if Path(cand).exists():
                soffice = cand
                break

    if soffice:
        try:
            subprocess.run(
                [soffice, "--headless", "--convert-to", "pdf", "--outdir",
                 str(target.parent), str(path)],
                capture_output=True, timeout=180,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            produced = target.parent / (path.stem + ".pdf")
            if produced.exists() and produced != target:
                produced.replace(target)
            if target.exists():
                return OpResult(
                    True,
                    f"已导出 PDF（LibreOffice）：{target.name}",
                    files=[str(target)],
                    data={"path": str(target)},
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("LibreOffice 导出失败：%s", exc)

    return OpResult(
        False,
        "导出 PDF 失败：这台电脑没装 PowerPoint，也没找到 LibreOffice。\n"
        "两个办法：\n"
        "  1) 装个 LibreOffice（免费，装完自动可用）\n"
        "  2) 用 WPS/Office 打开后手动另存为 PDF\n"
        "文件本身已经处理好了，在 workspace 里。",
    )


# ------------------------------------------------------------------ 内部工具


def _style_run(text_frame, *, color: str = "", size: int | None = None, bold: bool | None = None) -> None:
    from pptx.dml.color import RGBColor

    for para in text_frame.paragraphs:
        for run in para.runs:
            if color:
                run.font.color.rgb = RGBColor.from_string(color)
            if size:
                from pptx.util import Pt

                run.font.size = Pt(size)
            if bold is not None:
                run.font.bold = bold


def _style_para(para, *, color: str = "", size: int | None = None) -> None:
    from pptx.dml.color import RGBColor
    from pptx.util import Pt

    for run in para.runs:
        if color:
            run.font.color.rgb = RGBColor.from_string(color)
        if size:
            run.font.size = Pt(size)


def _apply_run_style(run, *, font: str = "", size: int | None = None, color: str = "") -> None:
    from pptx.dml.color import RGBColor
    from pptx.util import Pt

    if font:
        run.font.name = font
    if size:
        run.font.size = Pt(size)
    if color:
        run.font.color.rgb = RGBColor.from_string(color.replace("#", ""))


def _find_body_placeholder(slide):
    for shape in slide.placeholders:
        if shape.placeholder_format.idx != 0 and shape.has_text_frame:
            return shape
    for shape in slide.placeholders:
        if shape.placeholder_format.idx == 0:
            continue
    return None


# ------------------------------------------------------------------ 注册表

ACTIONS = {
    "ppt.inspect": inspect_ppt,
    "ppt.create": create_ppt,
    "ppt.add_slide": add_slide,
    "ppt.replace_text": replace_text,
    "ppt.set_font": set_font,
    "ppt.set_theme": set_theme,
    "ppt.export_pdf": export_pdf,
}



def _fit_kwargs(fn, params: dict) -> dict:
    """只保留函数签名接受的参数，多出来的丢掉（记一条 debug）。

    >> 为什么要这么宽容 <<
    2026-10-21 实测：模型给的计划里多了一个 `args` 字段，
    这里 `fn(**params)` 直接 TypeError：「create_workbook() got an
    unexpected keyword argument 'args'」—— 用户看到的就是
    「注意：这次没有全部做成」，一个 Excel 都没生成出来。
    规划和执行是**两个组件**，参数约定天然会漂移；执行器必须按
    自己的签名自己收口，而不是指望模型不多写一个字段。
    """
    import inspect

    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return params
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return params
    allowed = set(sig.parameters)
    return {k: v for k, v in params.items() if k in allowed}


def dispatch(action: str, params: dict) -> OpResult:
    fn = ACTIONS.get(action)
    if fn is None:
        return OpResult(False, f"不支持的 PPT 操作：{action}")
    t0 = time.perf_counter()
    try:
        res = fn(**_fit_kwargs(fn, params))
    except FileNotFoundError as exc:
        return OpResult(False, str(exc))
    except ValueError as exc:
        return OpResult(False, str(exc))
    except Exception as exc:  # noqa: BLE001
        log.error("PPT 操作 %s 失败：%s", action, exc, exc_info=True)
        return OpResult(False, f"{action} 执行失败：{exc}")
    log.info("ppt %s 完成，耗时 %.0fms", action, (time.perf_counter() - t0) * 1000)
    return res
