"""输出排版 —— Agent 说话的「字体」。

为什么要有这个模块
------------------
早期版本里，各个模块各自往文本里塞 emoji（📊 📄 📸 ✅ ⛔ …）。结果是：
一个能结束进程、执行命令行、处理 20 万行表格的工具，读起来像演示程序。
而且风格无法统一 —— 同一件事在不同模块里长得不一样。

这里定一套**克制的视觉词汇**，靠三样东西建立层次，不靠符号装饰：

    · 对齐    标签左对齐成列，数值右对齐，一眼能扫
    · 缩进    两空格一级，层级靠位置表达而不是靠图标
    · 留白    段落之间空行，信息分组而不是堆叠

面向用户的文本**一律从这里出**。新增输出格式前先看这里有没有现成的。

禁用清单：emoji、彩色符号、装饰性图形。
允许的几何字形只有这几个，各有明确语义：
    ▸  列表项（层级内的条目）
    ·  行内分隔
    —  占位/空值
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable, Sequence

# ------------------------------------------------------------------ 常量

MISSING = "—"

#: 缩进单位（空格数）
INDENT = 2

#: 键值块里标签的默认对齐宽度
LABEL_WIDTH = 8


# ------------------------------------------------------------------ 宽度


def disp_width(s: object) -> int:
    """显示宽度。中日韩字符占两格 —— 等宽字体下不按这个算，表格必然歪。"""
    w = 0
    for ch in str(s):
        w += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return w


def truncate(s: object, width: int) -> str:
    """按显示宽度截断，超长补省略号。"""
    text = str(s)
    if disp_width(text) <= width:
        return text
    out, cur = "", 0
    for ch in text:
        cw = disp_width(ch)
        if cur + cw > width - 1:
            return out + "…"
        out += ch
        cur += cw
    return out


def pad(s: object, width: int, align: str = "left") -> str:
    """按显示宽度补齐到指定宽度。"""
    text = truncate(s, width)
    fill = " " * max(0, width - disp_width(text))
    if align == "right":
        return fill + text
    if align == "center":
        left = len(fill) // 2
        return fill[:left] + text + fill[left:]
    return text + fill


def human_size(n: float) -> str:
    """字节数转人类可读。1023 以下不显示小数，避免 '1.0KB' 这种噪音。"""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{int(n)}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024.0
    return f"{n:.1f}PB"


# ------------------------------------------------------------------ 结构


def indent(text: str, level: int = 1) -> str:
    """给整段文本加缩进（空行不加）。"""
    prefix = " " * (INDENT * level)
    return "\n".join(prefix + ln if ln.strip() else ln for ln in text.splitlines())


def section(title: str, level: int = 0) -> str:
    """小节标题。不加装饰，靠空行和位置区分。"""
    return " " * (INDENT * level) + title


def bullet(text: str, level: int = 1) -> str:
    """列表项。"""
    return " " * (INDENT * level) + "▸ " + text


def kv_block(pairs: Sequence[tuple[str, object]], *, level: int = 1,
             label_width: int = LABEL_WIDTH) -> str:
    """对齐的键值块。用于系统状态、统计摘要这类「一列标签一列值」的输出。

        CPU      12%   (16 核)
        内存     63%   10.1 GB / 16.0 GB
    """
    width = max((disp_width(k) for k, _ in pairs), default=label_width)
    width = max(width, label_width)
    prefix = " " * (INDENT * level)
    return "\n".join(f"{prefix}{pad(k, width)}  {v}" for k, v in pairs)


def table(rows: Iterable[Sequence[object]], *, indent_level: int = 0,
          max_col: int | Sequence[int] = 20) -> str:
    """等宽表格。第一行当表头，第二行是分隔线。

    按**显示宽度**对齐 —— 这是中文表格不歪的唯一前提。

    ``max_col`` 可以是单个上限，也可以按列给不同上限
    （比如「路径」列需要 60，而「大小」列 8 就够）。
    """
    grid = [list(r) for r in rows]
    if not grid:
        return ""
    ncol = max(len(r) for r in grid)
    grid = [r + [""] * (ncol - len(r)) for r in grid]

    if isinstance(max_col, int):
        caps = [max_col] * ncol
    else:
        caps = list(max_col) + [20] * max(0, ncol - len(max_col))

    widths = []
    for c in range(ncol):
        w = max(disp_width(grid[r][c]) for r in range(len(grid)))
        widths.append(min(caps[c], max(3, w)))

    prefix = " " * (INDENT * indent_level)

    def line(cells: Sequence[object]) -> str:
        return prefix + "  ".join(pad(v, w) for v, w in zip(cells, widths))

    out = [line(grid[0]), prefix + "  ".join("-" * w for w in widths)]
    for r in grid[1:]:
        out.append(line(r))
    # 逐行去尾空格：对齐靠的是前面的补位，尾部留白只会污染复制粘贴
    return "\n".join(ln.rstrip() for ln in out)


def file_listing(base: str, dirs: Sequence[str], files: Sequence[tuple[str, int]],
                 *, total: int, extra: int = 0) -> str:
    """目录清单。目录带尾斜杠，文件右侧对齐大小。"""
    lines: list[str] = []
    head = f"{base}    {total} 项"
    if extra:
        head += f"（还有 {extra} 项未列出）"
    lines.append(head)

    if dirs:
        lines.append("")
        lines.append(section("目录", 1))
        for name in dirs:
            lines.append(" " * (INDENT * 2) + name + "/")

    if files:
        lines.append("")
        lines.append(section("文件", 1))
        name_w = max((disp_width(n) for n, _ in files), default=8)
        for name, size in files:
            lines.append(
                " " * (INDENT * 2) + pad(name, name_w) + "  " + pad(human_size(size), 10, "right")
            )

    return "\n".join(lines)


def notice(text: str) -> str:
    """需要用户注意的提示（不用警告符号，靠词）。"""
    return f"注意：{text}"


def failure(text: str) -> str:
    """失败说明。"""
    return f"失败：{text}"


def rejected(text: str) -> str:
    """被安全策略拒绝。"""
    return f"已拒绝：{text}"
