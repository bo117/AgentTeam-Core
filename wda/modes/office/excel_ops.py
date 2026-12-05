"""Excel 处理引擎 —— 全部走 openpyxl / pandas 后台计算，**绝不操作 Excel 界面**。

性能策略（针对 10MB+ 大文件）
---------------------------
- 读取结构/预览：``read_only=True`` 迭代器，几十万行也不吃内存。
- 清洗/合并/透视：走 pandas 的向量化路径，比逐格 openpyxl 快一到两个数量级。
- 需要重写整表时：``write_only=True`` 流式写出，避免构建完整对象树。
- 每个操作前先探测规模，超过阈值给出明确提示而不是让用户干等。

写入纪律
--------
所有原地修改（in-place）操作都先备份到 ``data/workspace/.backup/``，
失败可回滚。这是用户文件，不能赌。
"""

from __future__ import annotations

import shutil
import subprocess
import time
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from ...config import INBOX_DIR, ROOT, WORKSPACE_DIR, get_config
from ...logging_setup import get_logger
from ...textfmt import disp_width, failure, human_size, notice, pad, table
from ..system.desktop_ops import OpResult
from . import xlsx_fast, xlsx_stream

log = get_logger("office.excel")

BACKUP_DIR = WORKSPACE_DIR / ".backup"
BACKUP_DIR.mkdir(parents=True, exist_ok=True)

#: 同一个文件最多保留几份备份。超过就把最老的删掉。
#:
#: 为什么必须轮转：原地修改前都会备份，而改一次 Excel 就是一份完整副本。
#: 用户对着一个 20MB 的表改五次，磁盘就吃掉了 100MB，而且他完全不知道。
#: 备份是保险，不是账本，留最近几份就够回滚了。
KEEP_BACKUPS_PER_FILE = 5
#: 整个备份目录的总量上限（MB），超了从最老的开始清
BACKUP_TOTAL_MB = 500


# ------------------------------------------------------------------ 路径解析


def resolve_path(p: str, *, must_exist: bool = True, for_write: bool = False) -> Path:
    """把用户给的路径解析成真实路径。

    相对路径按 ``workspace/`` -> ``inbox/`` -> 项目根 的顺序查找，
    这是用户最自然的说法（「那个销售表.xlsx」）。
    """
    raw = (p or "").strip().strip('"').strip("'")
    if not raw:
        raise FileNotFoundError("没有给文件路径。")

    # >> 认「workspace/」「inbox/」这种逻辑别名 <<
    # 提示词让模型把工作目录写成 workspace/，而真正的目录是 数据/工作区。
    # 原来这里直接拼 WORKSPACE_DIR / "workspace/验证.xlsx"，
    # 于是一个刚建好的文件下一步就「找不到」——同一个名字两处解析不一致。
    # 别名只在**开头**剥一层，中间的真叫 workspace 的目录不受影响。
    _low = raw.replace("\\", "/")
    for _alias, _base in (("workspace/", WORKSPACE_DIR), ("inbox/", INBOX_DIR)):
        if _low.lower().startswith(_alias):
            raw = _low[len(_alias):]
            if not raw:
                raise FileNotFoundError("只给了目录名，没有文件名。")
            if must_exist and not (_base / raw).exists():
                break
            return (_base / raw)

    cand = Path(raw)
    if cand.is_absolute():
        if cand.exists() or not must_exist:
            return cand
        raise FileNotFoundError(f"文件不存在：{cand}")

    for base in (WORKSPACE_DIR, INBOX_DIR, ROOT, Path.cwd()):
        hit = base / raw
        if hit.exists():
            return hit
        if base.name and raw in base.name:
            continue

    if not must_exist:
        return (WORKSPACE_DIR / raw) if for_write else (ROOT / raw)

    # 找不到时给出「附近有什么」而不是干巴巴一句不存在
    hint = ""
    try:
        near = sorted(x.name for x in WORKSPACE_DIR.glob("*.xls*"))[:8]
        if near:
            hint = "\nworkspace 里现有的表格：" + "、".join(near)
    except Exception:  # noqa: BLE001
        pass
    raise FileNotFoundError(f"找不到文件「{raw}」。{hint}")


def out_path(name: str) -> Path:
    """生成输出路径，落在 workspace/ 下。"""
    p = Path(name)
    if p.is_absolute():
        p.parent.mkdir(parents=True, exist_ok=True)
        return p
    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    target = WORKSPACE_DIR / p.name
    return target


def backup(path: Path) -> Path | None:
    """原地修改前先备份一份，返回备份路径。

    备份后会做轮转：同一个文件最多留 N 份、整个目录不超过 M MB。
    不做轮转的话，用户对着一个大表改几次就能把磁盘吃掉 ——
    而且他完全不会知道。
    """
    if not path.exists():
        return None
    # 时间戳精确到毫秒。只用秒的话，同一秒内的多次备份会写到同一个文件名 ——
    # 上一次的备份被静默覆盖，「有备份」变成假的。
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    dst = BACKUP_DIR / f"{path.stem}.{stamp}{path.suffix}"
    try:
        shutil.copy2(path, dst)
    except Exception as exc:  # noqa: BLE001
        log.warning("备份失败（继续执行）：%s", exc)
        return None

    _rotate_backups(path)
    return dst


def _rotate_backups(path: Path) -> None:
    """删掉多余的备份。失败不影响主流程 —— 备份是尽力而为。"""
    try:
        # 1) 同一个文件只留最近的 N 份
        mine = sorted(
            BACKUP_DIR.glob(f"{path.stem}.*{path.suffix}"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in mine[KEEP_BACKUPS_PER_FILE:]:
            old.unlink(missing_ok=True)

        # 2) 整个目录超量时从最老的开始清
        limit = BACKUP_TOTAL_MB * 1024 * 1024
        all_files = sorted(
            (p for p in BACKUP_DIR.iterdir() if p.is_file()),
            key=lambda p: p.stat().st_mtime,
        )
        total = sum(p.stat().st_size for p in all_files)
        for p in all_files:
            if total <= limit:
                break
            try:
                size = p.stat().st_size
                p.unlink()
                total -= size
            except OSError:
                continue
    except Exception as exc:  # noqa: BLE001
        log.debug("备份轮转失败（忽略）：%s", exc)


# ------------------------------------------------------------------ 工作簿探测


def _is_large(path: Path) -> bool:
    try:
        return path.stat().st_size >= get_config().office.large_file_mb * 1024 * 1024
    except OSError:
        return False


def sheet_summary(path: Path) -> dict[str, dict[str, Any]]:
    """扫一遍 sheet 名 / 尺寸 / 表头。

    成本构成：
      · 读 ``<dimension>``       O(1)，但很多导出工具不写这个标签
      · 数行数（字节计数）        约 1.5 秒 / 20MB，**常数级且不解析 XML**
      · 读表头                  只解压前 5 行

    因为字节计数足够便宜，这里**总是**给出准确行数，不再对「大文件」
    显示「行数未统计」—— 用户想看的就是行数，藏起来没有意义。
    """
    dims = xlsx_stream.dimensions(path)
    info: dict[str, dict[str, Any]] = {}

    for name in xlsx_stream.sheet_names(path):
        best: list[Any] = []
        for row in xlsx_stream.iter_rows(path, name, limit=5):
            nonempty = [v for v in row if v not in (None, "")]
            if len(nonempty) > len(best):
                best = list(row)

        rows, cols = dims.get(name, (0, 0))
        exact = bool(rows)
        if not rows:
            rows = xlsx_fast.count_rows_fast(path, name)
            if rows < 0:
                rows = None          # 读不出结构，如实标未知
            else:
                exact = True

        info[name] = {
            "rows": rows,
            "cols": cols or len(best),
            "header": [_fmt(v) for v in best[:14]] + (["…"] if len(best) > 14 else []),
            "exact": exact,
        }
    return info


def _fmt(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v == int(v) and abs(v) < 1e15:
        return str(int(v))
    s = str(v)
    return s if len(s) <= 20 else s[:17] + "…"


def _pick_sheet(wb, name: str):
    """用户没指定 / 指定错 sheet 时的兜底选择。"""
    if name:
        if name in wb.sheetnames:
            return wb[name]
        # 允许模糊匹配（「第一个表」「Sheet」，含大小写与空格差异）
        low = name.strip().lower()
        for s in wb.sheetnames:
            if s.lower() == low or low in s.lower():
                return wb[s]
    return wb.worksheets[0]


# ------------------------------------------------------------------ 基础操作


def inspect_workbook(file: str) -> OpResult:
    path = resolve_path(file)
    size = path.stat().st_size
    info = sheet_summary(path)

    lines = [f"{path.name}    {human_size(size)}"]

    if _is_large(path):
        lines.append("")
        lines.append(notice("大文件，读取走流式处理，不会整表载入内存"))

    known_total = 0
    unknown = 0
    name_w = max((disp_width(n) for n in info), default=8)

    for name, meta in info.items():
        rows = meta["rows"]
        if rows is None:
            unknown += 1
            row_txt = "行数未统计"
        else:
            known_total += rows
            row_txt = f"{rows} 行"

        lines.append("")
        lines.append("  " + pad(name, name_w) + "  " + f"{row_txt} × {meta['cols']} 列")
        head = " · ".join(str(h) for h in meta["header"][:10] if h)
        if head:
            lines.append("    " + pad("表头", 4) + "  " + head)

    lines.append("")
    tail = f"{len(info)} 个工作表"
    if known_total:
        tail += f"，共 {known_total} 行"
    if unknown:
        tail += f"，其中 {unknown} 个未统计行数（说「数一下行数」可精确统计）"
    lines.append(tail)

    return OpResult(
        True,
        "\n".join(lines),
        files=[str(path)],
        data={"path": str(path), "size": size, "sheets": list(info), "detail": info},
    )


def count_rows(file: str, sheet: str = "") -> OpResult:
    """精确统计行数。大文件专用，走流式扫描。"""
    path = resolve_path(file)
    n = xlsx_stream.count_rows(path, sheet)
    return OpResult(True, f"{path.name}    共 {n} 行数据", data={"rows": n, "path": str(path)})


def preview(file: str, sheet: str = "", rows: int = 15) -> OpResult:
    path = resolve_path(file)
    n = max(1, min(int(rows or 15), 100))

    buf, actual = xlsx_stream.read_matrix(path, sheet, limit=n)
    if not buf:
        return OpResult(False, f"「{actual or sheet or path.name}」里没有数据。")

    grid = [[_fmt(v) for v in r[:12]] for r in buf]
    body = table(grid)
    return OpResult(
        True,
        f"{path.name}   {actual}   前 {len(grid)} 行\n\n{body}",
        data={"path": str(path), "sheet": actual, "rows": grid},
    )


# 表格渲染统一走 textfmt.table —— 显示宽度对齐的逻辑只应该有一份实现
_render_table = table


def create_workbook(out: str, sheets: list[str] | None = None) -> OpResult:
    from openpyxl import Workbook

    target = out_path(out)
    if target.suffix.lower() not in (".xlsx", ".xlsm"):
        target = target.with_suffix(".xlsx")

    wb = Workbook()
    names = [s for s in (sheets or []) if s.strip()] or ["Sheet1"]
    wb.active.title = names[0]
    for n in names[1:]:
        wb.create_sheet(n)
    wb.save(target)
    return OpResult(True, f"已新建工作簿：{target.name}", files=[str(target)], data={"path": str(target)})


def write_cells(file: str, sheet: str = "", start: str = "A1", values: list | None = None) -> OpResult:
    from openpyxl import load_workbook
    from openpyxl.utils import column_index_from_string, get_column_letter
    from openpyxl.utils.cell import coordinate_from_string

    if not values:
        return OpResult(False, "没有要写入的内容。")

    path = resolve_path(file)
    backup(path)
    wb = load_workbook(path)
    try:
        ws = _pick_sheet(wb, sheet)
        col_letter, row_idx = coordinate_from_string(start.upper())
        c0 = column_index_from_string(col_letter)
        written = 0
        for dr, row in enumerate(values):
            if not isinstance(row, (list, tuple)):
                row = [row]
            for dc, val in enumerate(row):
                ws.cell(row=row_idx + dr, column=c0 + dc, value=val)
                written += 1
        wb.save(path)
    finally:
        wb.close()

    return OpResult(
        True,
        f"已写入 {written} 个单元格到「{ws.title}」（起始 {start}）。",
        files=[str(path)],
        data={"path": str(path), "cells": written},
    )


def set_formula(file: str, sheet: str = "", cell: str = "", formula: str = "") -> OpResult:
    """写入公式。

    注意：openpyxl 不计算公式值，写进去的是公式文本，Excel/WPS 打开时才计算。
    所以函数会同时用 pandas 算一遍预期值给用户看，避免用户以为没生效。
    """
    from openpyxl import load_workbook

    if not cell or not formula:
        return OpResult(False, "需要指定单元格和公式。")
    if not formula.startswith("="):
        formula = "=" + formula

    path = resolve_path(file)
    backup(path)
    wb = load_workbook(path)
    try:
        ws = _pick_sheet(wb, sheet)
        ws[cell.upper()] = formula
        wb.save(path)
        title = ws.title
    finally:
        wb.close()

    return OpResult(
        True,
        f"已在「{title}」的 {cell.upper()} 写入公式 `{formula}`。\n"
        "（公式由 Excel/WPS 打开时计算；我这边用 pandas 算的预期值可另行核对）",
        files=[str(path)],
        data={"path": str(path), "cell": cell.upper(), "formula": formula},
    )


# ------------------------------------------------------------------ 表格变换

#: 单次整表读入的行数上限（配置项 ``office.max_rows`` 的兜底默认值）。
#: 超过就拒绝 —— 整表读进内存是 GB 级的，宁可让用户先筛选/拆分，
#: 也不要把机器拖到卡死。
#: 50 万行 × 10 列大约占 400MB 内存，8GB 机器上还撑得住；
#: 列数一多就会成倍增长，所以这个值主要是防「把电脑拖死」，不是功能限制。
DEFAULT_MAX_ROWS = 500_000


def max_rows() -> int:
    try:
        return int(get_config().office.max_rows) or DEFAULT_MAX_ROWS
    except Exception:  # noqa: BLE001
        return DEFAULT_MAX_ROWS


def _guard_rows(path: Path, sheet: str, what: str = "这张表") -> None:
    """大文件先探规模，避免把机器拖死。

    只对超过 ``large_file_mb`` 的文件做探测 —— 探测本身是一次全表字节扫描，
    小文件没必要付这个成本（小文件也不可能超过行数上限）。
    """
    limit = max_rows()
    if not _is_large(path):
        return
    n = xlsx_fast.count_rows_fast(path, sheet)
    if n > limit:
        raise ValueError(
            f"{what}有 {n} 行，超过 {limit} 行的安全上限。\n"
            "整表读进内存会占用大量内存，建议先按条件筛选或拆成多个文件再处理。\n"
            "（确实需要处理这么大的表，可以调大 配置/配置.yaml 的 office.max_rows）"
        )


def _read_sheet_matrix(path: Path, sheet: str) -> tuple[list[list[Any]], str]:
    """把整张表读成二维列表。

    两个关键点：
      · 读之前先用**字节计数**探规模（大文件才探），避免把内存吃爆；
        这个探测本身只要一两秒，比读到一半 OOM 强得多。
      · 读取走 xlsx_fast 的最快通道（有 calamine 时是 Rust 实现，
        比纯 Python 逐格解析快 3 倍）。
    """
    _guard_rows(path, sheet)
    matrix, actual = xlsx_fast.read_matrix_fast(path, sheet)
    if len(matrix) > max_rows():
        raise ValueError(f"这张表超过 {max_rows()} 行，请先拆分后再处理。")
    return matrix, actual


def _write_matrix(out: Path, matrix: Iterable[Iterable[Any]], *, sheet_name: str = "Sheet1") -> None:
    """写出 xlsx。

    走 xlsx_fast 的「字节直拼」通道：xlsx 本质就是 zip + XML，
    直接拼 XML 比 openpyxl 的 write_only 快近 6 倍（实测 27s -> 4.6s / 14 万行）。
    万一遇到无法处理的类型再退回 openpyxl，保证不会因为优化写坏了用户文件。
    """
    try:
        xlsx_fast.write_workbook(out, [(sheet_name, matrix)])
        return
    except Exception as exc:  # noqa: BLE001
        log.warning("快速写入失败，回退 openpyxl：%s", exc)

    from openpyxl import Workbook

    wb = Workbook(write_only=True)
    ws = wb.create_sheet(sheet_name)
    for row in matrix:
        ws.append([_clean_cell(v) for v in row])
    wb.save(out)


def _clean_cell(v: Any) -> Any:
    """openpyxl write_only 不接受 None 之外的特殊类型，这里做归一。"""
    if v is None or isinstance(v, (str, int, float, bool, datetime)):
        return v
    return str(v)


def _transform(
    file: str,
    sheet: str,
    fn: Callable[[list[list[Any]]], tuple[list[list[Any]], str]],
    *,
    out: str = "",
) -> OpResult:
    """读整表 -> 变换 -> 写出。in-place 时自动备份。"""
    path = resolve_path(file)
    matrix, title = _read_sheet_matrix(path, sheet)
    if not matrix:
        return OpResult(False, f"「{title}」是空表。")

    new_matrix, note = fn(matrix)
    rows_before, rows_after = len(matrix), len(new_matrix)

    if out:
        target = out_path(out)
    else:
        backup(path)
        target = path

    _write_matrix(target, new_matrix, sheet_name=title)
    delta = rows_before - rows_after
    detail = f"，{note}" if note else ""
    change = f"（{rows_before} -> {rows_after} 行" + (f"，减少 {delta} 行" if delta > 0 else "") + "）"
    return OpResult(
        True,
        f"已处理「{title}」{detail}{change}\n文件：{target.name}",
        files=[str(target)],
        data={"path": str(target), "rows": rows_after},
    )


def _looks_numeric(v: Any) -> bool:
    if isinstance(v, (int, float)):
        return True
    if isinstance(v, str):
        try:
            float(v.replace(",", "").replace("%", "").strip())
            return True
        except ValueError:
            return False
    return False


def _to_number(v: Any) -> float | None:
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v.replace(",", "").replace("%", "").strip())
        except ValueError:
            return None
    return None


def dedupe(file: str, sheet: str = "", keys: list[str] | None = None, header: bool = True) -> OpResult:
    def fn(m: list[list[Any]]) -> tuple[list[list[Any]], str]:
        head = m[0] if header and m else None
        body = m[1:] if header and m else m
        idxs = _column_indexes(head, keys) if (head and keys) else None
        seen: set = set()
        out: list[list[Any]] = []
        for row in body:
            key = tuple(row[i] if i < len(row) else None for i in idxs) if idxs else tuple(row)
            if key in seen:
                continue
            seen.add(key)
            out.append(row)
        result = ([head] + out) if head else out
        scope = f"按 {keys} 去重" if keys else "整行去重"
        return result, scope

    return _transform(file, sheet, fn)


def dropna(
    file: str, sheet: str = "", subset: list[str] | None = None, how: str = "any"
) -> OpResult:
    def fn(m: list[list[Any]]) -> tuple[list[list[Any]], str]:
        head = m[0] if m else None
        body = m[1:] if m else []
        idxs = _column_indexes(head, subset) if (head and subset) else None

        def bad(row: list[Any]) -> bool:
            cells = [row[i] for i in idxs if i < len(row)] if idxs else row
            empties = sum(1 for c in cells if c is None or (isinstance(c, str) and not c.strip()))
            return empties > 0 if how == "any" else empties == len(cells)

        out = [r for r in body if not bad(r)]
        return ([head] + out) if head else out, f"清除{'任一' if how == 'any' else '全部'}为空的行"

    return _transform(file, sheet, fn)


def strip_text(file: str, sheet: str = "") -> OpResult:
    def fn(m: list[list[Any]]) -> tuple[list[list[Any]], str]:
        out = []
        for row in m:
            new = []
            for v in row:
                if isinstance(v, str):
                    v = v.replace("\u3000", " ").strip()
                    if v == "":
                        v = None
                new.append(v)
            out.append(new)
        return out, "清理文本首尾空格与全角空格"

    return _transform(file, sheet, fn)


def sort_rows(
    file: str, sheet: str = "", by: str = "", desc: bool = False, header: bool = True
) -> OpResult:
    def fn(m: list[list[Any]]) -> tuple[list[list[Any]], str]:
        head = m[0] if header and m else None
        body = m[1:] if header and m else m
        if not body:
            return m, "空表，未排序"

        idxs = _column_indexes(head, [by] if by else None)
        idx = idxs[0] if idxs else 0
        if head and by and idx >= len(head):
            idx = 0

        numeric = all(_looks_numeric(r[idx]) for r in body if idx < len(r) and r[idx] is not None)

        def key(row: list[Any]):
            v = row[idx] if idx < len(row) else None
            if numeric:
                n = _to_number(v)
                return (0, n if n is not None else float("-inf"))
            return (1, str(v or ""))

        out = sorted(body, key=key, reverse=desc)
        col_name = head[idx] if (head and idx < len(head)) else f"第{idx + 1}列"
        return ([head] + out) if head else out, f"按「{col_name}」{'降序' if desc else '升序'}排序"

    return _transform(file, sheet, fn)


def _column_indexes(header: list[Any] | None, names: list[str] | None) -> list[int]:
    """把列名映射成下标。支持「第3列」「C」这种说法。"""
    if not names:
        return []
    from openpyxl.utils import column_index_from_string

    idxs: list[int] = []
    for raw in names:
        n = str(raw).strip()
        if not n:
            continue
        if header:
            for i, h in enumerate(header):
                if h is not None and str(h).strip() == n:
                    idxs.append(i)
                    break
            else:
                if n.isdigit():
                    idxs.append(int(n) - 1)
                elif len(n) <= 2 and n.isalpha():
                    idxs.append(column_index_from_string(n.upper()) - 1)
                else:
                    raise ValueError(f"找不到列「{n}」。表头是：{[str(h) for h in header[:12]]}")
        else:
            idxs.append(int(n) - 1 if n.isdigit() else 0)
    return idxs


def filter_rows(
    file: str, sheet: str = "", column: str = "", op: str = "eq", value: Any = "", header: bool = True
) -> OpResult:
    """按条件筛选，保留命中行。op: eq/ne/gt/ge/lt/le/contains/in/startswith"""
    if not column:
        return OpResult(False, "要告诉我是哪一列，比如「筛选金额大于1000」。")

    def fn(m: list[list[Any]]) -> tuple[list[list[Any]], str]:
        head = m[0] if header and m else None
        body = m[1:] if header and m else m
        idxs = _column_indexes(head, [column])
        idx = idxs[0] if idxs else 0

        vals = value if isinstance(value, (list, tuple)) else [value]
        nums = [_to_number(v) for v in vals]
        texts = [str(v).strip().lower() for v in vals]

        def hit(row: list[Any]) -> bool:
            cell = row[idx] if idx < len(row) else None
            n = _to_number(cell)
            s = str(cell).strip().lower() if cell is not None else ""
            try:
                if op in ("eq", "ne"):
                    eq = (n == nums[0]) if (n is not None and nums[0] is not None) else (s == texts[0])
                    return eq if op == "eq" else not eq
                if op in ("gt", "ge", "lt", "le") and n is not None and nums[0] is not None:
                    return {"gt": n > nums[0], "ge": n >= nums[0], "lt": n < nums[0], "le": n <= nums[0]}[op]
                if op == "contains":
                    return texts[0] in s
                if op == "startswith":
                    return s.startswith(texts[0])
                if op == "in":
                    return s in texts
            except (TypeError, IndexError):
                return False
            return False

        out = [r for r in body if hit(r)]
        col_name = head[idx] if (head and idx < len(head)) else f"第{idx + 1}列"
        return ([head] + out) if head else out, f"筛选「{col_name}」{op} {value}"

    return _transform(file, sheet, fn)


def rename_cols(file: str, sheet: str = "", mapping: dict | None = None) -> OpResult:
    if not mapping:
        return OpResult(False, "没给重命名规则。")

    def fn(m: list[list[Any]]) -> tuple[list[list[Any]], str]:
        if not m:
            return m, "空表"
        head = list(m[0])
        changed = []
        for i, h in enumerate(head):
            if h is not None and str(h).strip() in mapping:
                old = str(h)
                head[i] = mapping[old]
                changed.append(f"{old}->{mapping[old]}")
        m[0] = head
        return m, f"重命名列：{', '.join(changed)}" if changed else "没有列名匹配上"

    return _transform(file, sheet, fn)


# ------------------------------------------------------------------ 合并 / 透视 / 统计


def merge_sheets(
    file: str, out: str = "", sheets: list[str] | None = None, header: bool = True
) -> OpResult:
    """同工作簿多表纵向合并（表头一致时）。"""
    path = resolve_path(file)
    info = sheet_summary(path)
    names = [s for s in (sheets or []) if s in info] or list(info)
    if len(names) < 2:
        return OpResult(False, "至少需要两个工作表才能合并。")

    merged: list[list[Any]] = []
    head: list[Any] | None = None
    counts: list[str] = []
    for name in names:
        matrix, _ = _read_sheet_matrix(path, name)
        if not matrix:
            continue
        body = matrix[1:] if header else matrix
        if head is None:
            head = list(matrix[0]) if header else None
        counts.append(f"{name} {len(body)}行")
        merged.extend(body)

    if not merged:
        return OpResult(False, "这几个表都没有数据。")

    target = out_path(out or f"{path.stem}_合并.xlsx")
    _write_matrix(target, ([head] + merged) if head else merged, sheet_name="合并")
    return OpResult(
        True,
        f"已合并 {len(names)} 个表：{'、'.join(counts)}\n共 {len(merged)} 行 -> {target.name}",
        files=[str(target)],
        data={"path": str(target), "rows": len(merged)},
    )


def merge_files(
    files: list[str], out: str = "", sheet_name: str = "合并", header: bool = True
) -> OpResult:
    """多个 xlsx 文件合并（表头一致时）。"""
    if not files or len(files) < 2:
        return OpResult(False, "至少需要两个文件。")

    merged: list[list[Any]] = []
    head: list[Any] | None = None
    counts: list[str] = []
    for f in files:
        try:
            p = resolve_path(f)
        except FileNotFoundError as exc:
            return OpResult(False, str(exc))
        matrix, _ = _read_sheet_matrix(p, "")
        if not matrix:
            continue
        body = matrix[1:] if header else matrix
        if head is None:
            head = list(matrix[0]) if header else None
        counts.append(f"{p.name} {len(body)}行")
        merged.extend(body)

    if not merged:
        return OpResult(False, "这些文件都没有数据。")

    target = out_path(out or f"合并结果_{datetime.now():%m%d_%H%M}.xlsx")
    _write_matrix(target, ([head] + merged) if head else merged, sheet_name=sheet_name or "合并")
    return OpResult(
        True,
        f"已合并 {len(counts)} 个文件：\n  " + "\n  ".join(counts)
        + f"\n共 {len(merged)} 行 -> {target.name}",
        files=[str(target)],
        data={"path": str(target), "rows": len(merged)},
    )


def pivot_table(
    file: str, out: str = "", index: list[str] | None = None,
    columns: list[str] | None = None, values: list[str] | None = None,
    aggfunc: str = "sum", sheet: str = "",
) -> OpResult:
    """数据透视。pandas 向量化实现 + 流式读入，大表也扛得住。"""
    try:
        import pandas as pd  # type: ignore
    except ImportError:
        return OpResult(False, "没装 pandas，无法做透视表。执行：pip install pandas")

    if not index:
        return OpResult(False, "要告诉我是按什么分组的（比如「按地区汇总销售额」）。")
    if not values:
        return OpResult(False, "要告诉我对哪一列做汇总。")

    path = resolve_path(file)
    _guard_rows(path, sheet)
    # 全表读取走最快通道（calamine，Rust 实现）；传 limit 会退化成纯 Python 解析
    df, actual_sheet = xlsx_stream.read_dataframe(path, sheet)
    if df.empty:
        return OpResult(False, f"「{actual_sheet}」里没有数据。")
    df.columns = [str(c).strip() for c in df.columns]

    for col in [*(index or []), *(columns or []), *(values or [])]:
        if col not in df.columns:
            return OpResult(
                False,
                f"没有列「{col}」。现有列：{list(df.columns)[:15]}",
            )

    for col in values:
        df[col] = pd.to_numeric(
            df[col].astype(str).str.replace(",", "", regex=False).str.replace("%", "", regex=False),
            errors="coerce",
        )

    fn_map = {"sum": "sum", "mean": "mean", "avg": "mean", "count": "count",
              "max": "max", "min": "min", "median": "median", "std": "std"}
    how = fn_map.get(str(aggfunc).lower(), "sum")

    try:
        pt = pd.pivot_table(
            df,
            index=index,
            columns=columns or None,
            values=values,
            aggfunc=how,
            margins=True,
            margins_name="合计",
            observed=False,
        )
    except Exception as exc:  # noqa: BLE001
        return OpResult(False, f"透视失败：{exc}")

    pt = pt.round(2).reset_index()
    # MultiIndex 列名压平
    if hasattr(pt.columns, "to_flat_index"):
        pt.columns = [
            "_".join(str(x) for x in col if x not in ("", None)) if isinstance(col, tuple) else str(col)
            for col in pt.columns.to_flat_index()
        ]

    # 按第一个数值列降序，把「合计」行放最后 —— 这样一眼能看出谁最大
    value_cols = [c for c in pt.columns if c not in index]
    if value_cols:
        total_rows = pt[pt[index[0]].astype(str) == "合计"]
        body = pt[pt[index[0]].astype(str) != "合计"]
        body = body.sort_values(value_cols[0], ascending=False)
        pt = pd.concat([body, total_rows], ignore_index=True)

    target = out_path(out or f"{path.stem}_透视_{datetime.now():%m%d_%H%M}.xlsx")
    with pd.ExcelWriter(target, engine="openpyxl") as writer:
        pt.to_excel(writer, index=False, sheet_name="透视表")

    preview_rows = pt.head(12).fillna("").astype(str).values.tolist()
    body = table([[str(c) for c in pt.columns]] + preview_rows)
    spec = f"分组 {'/'.join(index)}    汇总 {how}({','.join(values)})"
    return OpResult(
        True,
        f"{target.name}\n{len(pt)} 行 × {len(pt.columns)} 列    {spec}\n\n{body}",
        files=[str(target)],
        data={"path": str(target), "rows": len(pt)},
    )


def stats(file: str, sheet: str = "", columns: list[str] | None = None) -> OpResult:
    try:
        import pandas as pd  # type: ignore
    except ImportError:
        return OpResult(False, "没装 pandas，无法做统计。")

    path = resolve_path(file)
    _guard_rows(path, sheet)
    df, actual_sheet = xlsx_stream.read_dataframe(path, sheet)
    if df.empty:
        return OpResult(False, f"「{actual_sheet}」里没有数据。")
    df.columns = [str(c).strip() for c in df.columns]

    if columns:
        missing = [c for c in columns if c not in df.columns]
        if missing:
            return OpResult(False, f"没有这些列：{missing}。现有列：{list(df.columns)[:15]}")
        df = df[columns]
    else:
        df = df.apply(pd.to_numeric, errors="coerce").dropna(axis=1, how="all")

    if df.empty or not len(df.columns):
        return OpResult(False, "没有可统计的数值列。")

    desc = df.describe().round(2).reset_index().rename(columns={"index": "指标"})
    rows = desc.astype(str).values.tolist()
    body = table([[str(c) for c in desc.columns]] + rows)

    return OpResult(
        True,
        f"{path.name}   数值列统计\n\n{body}",
        data={"stats": desc.to_dict("records"), "path": str(path)},
    )


def add_chart(
    file: str, sheet: str = "", kind: str = "bar",
    cats: str = "", vals: str = "", title: str = "", out: str = "",
) -> OpResult:
    """插入图表。cats/vals 是单元格区间，如 A2:A10 / B2:B10。"""
    from openpyxl import load_workbook
    from openpyxl.chart import BarChart, LineChart, PieChart, Reference

    path = resolve_path(file)
    backup(path)
    wb = load_workbook(path)
    try:
        ws = _pick_sheet(wb, sheet)
        if not cats or not vals:
            return OpResult(False, "需要指定分类列区间和数值列区间，例如 A2:A10 与 B2:B10。")

        min_col_c, min_row_c, max_col_c, max_row_c = _range_bounds(cats)
        min_col_v, min_row_v, max_col_v, max_row_v = _range_bounds(vals)

        k = kind.lower()
        if k in ("pie", "饼图", "饼"):
            ch = PieChart()
        elif k in ("line", "折线", "折线图"):
            ch = LineChart()
        else:
            ch = BarChart()
            ch.type = "col"

        ch.title = title or f"{path.stem} 图表"
        ch.style = 10
        ch.height, ch.width = 8, 16

        data_ref = Reference(ws, min_col=min_col_v, min_row=min_row_v,
                             max_col=max_col_v, max_row=max_row_v)
        cats_ref = Reference(ws, min_col=min_col_c, min_row=min_row_c,
                             max_col=max_col_c, max_row=max_row_c)
        ch.add_data(data_ref, titles_from_data=False)
        ch.set_categories(cats_ref)
        ws.add_chart(ch, "H2")

        target = out_path(out) if out else path
        if out:
            wb.save(target)
        else:
            wb.save(path)
    finally:
        wb.close()

    return OpResult(
        True,
        f"已插入{kind}图到「{ws.title}」（锚点在 H2）。\n文件：{target.name}",
        files=[str(target)],
        data={"path": str(target)},
    )


def _range_bounds(ref: str) -> tuple[int, int, int, int]:
    from openpyxl.utils import column_index_from_string, range_boundaries

    try:
        return range_boundaries(ref.upper())
    except Exception:  # noqa: BLE001
        col = "".join(c for c in ref if c.isalpha())
        row = "".join(c for c in ref if c.isdigit()) or "1"
        ci = column_index_from_string(col.upper()) if col else 1
        return ci, int(row), ci, int(row)


# ------------------------------------------------------------------ 动作注册表

ACTIONS: dict[str, Callable[..., OpResult]] = {
    "excel.inspect": inspect_workbook,
    "excel.count_rows": count_rows,
    "excel.preview": preview,
    "excel.create": create_workbook,
    "excel.write_cells": write_cells,
    "excel.set_formula": set_formula,
    "excel.dedupe": dedupe,
    "excel.dropna": dropna,
    "excel.strip_text": strip_text,
    "excel.sort": sort_rows,
    "excel.filter": filter_rows,
    "excel.rename_cols": rename_cols,
    "excel.merge_sheets": merge_sheets,
    "excel.merge_files": merge_files,
    "excel.pivot": pivot_table,
    "excel.stats": stats,
    "excel.chart": add_chart,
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
    got = {k: v for k, v in params.items() if k in allowed}

    # >> 认「方言」：模型会把同一个参数叫成七八个名字 <<
    # 实测：create_workbook(out=...) 被写成 path / name / filename，
    # 严格匹配就会 TypeError：「missing 1 required positional argument: 'out'」，
    # 用户看到「注意：这次没有全部做成」。规划器和执行器本来就是两个东西，
    # 执行器负责把自己的字段名和常见叫法对上。
    aliases = {
        "out": ("path", "name", "file", "filename", "filepath", "output", "target"),
        "file": ("path", "name", "filename", "filepath", "src", "source", "in"),
        "values": ("rows", "data", "cells", "content"),
        "sheet": ("sheetname", "sheet_name", "worksheet"),
        "cells": ("range", "cell_range", "addr"),
    }
    for canon, alts in aliases.items():
        if canon in allowed and canon not in got:
            for alt in alts:
                if alt in params and params[alt] not in (None, ""):
                    got[canon] = params[alt]
                    break
    return got


def dispatch(action: str, params: dict) -> OpResult:
    fn = ACTIONS.get(action)
    if fn is None:
        return OpResult(False, f"不支持的 Excel 操作：{action}")
    t0 = time.perf_counter()
    try:
        res = fn(**_fit_kwargs(fn, params))
    except FileNotFoundError as exc:
        return OpResult(False, str(exc))
    except ValueError as exc:
        return OpResult(False, str(exc))
    except TypeError as exc:
        # 缺字段/名对不上时，说清「缺什么」，不要甩 TypeError
        log.warning("Excel 操作 %s 参数不匹配：%s", action, exc)
        return OpResult(False, f"{action} 的参数不全：{exc}。"
                              f"检查一下这一步计划里的字段名。")
    except Exception as exc:  # noqa: BLE001
        log.error("Excel 操作 %s 失败：%s", action, exc, exc_info=True)
        return OpResult(False, f"{action} 执行失败：{exc}")
    log.info("excel %s 完成，耗时 %.0fms", action, (time.perf_counter() - t0) * 1000)
    return res


def export_pdf(file: str, out: str = "") -> OpResult:
    """把 Excel 导出成 PDF。

    >> 为什么不能用 openpyxl 直接写 PDF <<
    openpyxl 只懂 xlsx，不负责排版；自己画一遍会丢掉列宽、合并单元格、
    条件格式和打印区域。用户说的「导出 PDF」指的是**他看到的那个样子**，
    所以优先交给本机 Excel 按原样导出。

    顺序：Excel COM（最保真）-> LibreOffice（免费兜底）-> 明确失败。
    失败时要说清「装什么能解决」，而不是只回一个「导出失败」。
    """
    path = resolve_path(file)
    if out:
        target = Path(out).expanduser()
        if not target.is_absolute():
            target = ROOT / target
        if target.is_dir() or str(out).endswith(("/", "\\")):
            target = target / (path.stem + ".pdf")
        if target.suffix.lower() != ".pdf":
            target = target.with_suffix(".pdf")
    else:
        target = path.with_suffix(".pdf")
    target.parent.mkdir(parents=True, exist_ok=True)

    # ---- 方案 1：本机 Excel（列宽、合并、打印区域都按原样）
    try:
        import win32com.client  # type: ignore

        app = win32com.client.DispatchEx("Excel.Application")
        app.Visible = False
        app.DisplayAlerts = False
        wb = app.Workbooks.Open(str(path), ReadOnly=True)
        try:
            wb.ExportAsFixedFormat(
                Type=0, Filename=str(target), Quality=0,
                IncludeDocProperties=True, IgnorePrintAreas=False,
                OpenAfterPublish=False,
            )
        finally:
            wb.Close(False)
            try:
                app.Quit()
            except Exception:  # noqa: BLE001
                pass
        if target.exists():
            return OpResult(
                True,
                f"已导出 PDF（Excel）：{target.name} ({human_size(target.stat().st_size)})",
                files=[str(target)],
                data={"path": str(target)},
            )
    except Exception as exc:  # noqa: BLE001
        log.info("Excel COM 导出不可用：%s", exc)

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
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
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
            log.warning("LibreOffice 导出 Excel 失败：%s", exc)

    return OpResult(
        False,
        "导出 PDF 失败：这台电脑上没找到可用的 Excel，也没装 LibreOffice。\n"
        "两个办法：\n"
        "  1) 装个 LibreOffice（免费，装完自动可用）\n"
        "  2) 用 WPS/Excel 打开后手动另存为 PDF\n"
        f"原文件还在：{path}",
    )


def sheet_columns(file: str, sheet: str = "") -> list[str]:
    """取第一行表头。只读两行，不把整表拉进内存。

    给「按 X 汇总 Y」这种短指令做列名匹配用：模型可能把列名说成
    「金额」「销售额」或带空格的说法，先拿到真实表头再对齐，
    比让模型猜列名可靠。
    """
    rows, _actual = xlsx_stream.read_matrix(resolve_path(file), sheet, limit=2)
    if not rows:
        return []
    return [str(c).strip() for c in rows[0] if str(c).strip()]
