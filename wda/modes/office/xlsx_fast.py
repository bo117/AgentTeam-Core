"""xlsx 快速读写内核 —— 把「慢得会卡死」的几处换成数量级更快的实现。

为什么需要它
------------
实测一个 9.5MB / 14 万行 / 12 列的普通业务表（解压后 127MB）：

    ┌────────────────────┬──────────┬──────────┬────────┐
    │ 操作                │ 原来的做法 │ 这里的做法 │ 提升    │
    ├────────────────────┼──────────┼──────────┼────────┤
    │ 统计行数            │ 12.6s    │ 0.65s    │ 19×    │
    │ 读全表              │ 12.7s    │ 4.0s     │ 3.2×   │
    │ 写回 xlsx           │ 27.3s    │ 4.6s     │ 5.9×   │
    │ 结构读取（含行数）    │ 12.9s    │ 0.7s     │ 18×    │
    └────────────────────┴──────────┴──────────┴────────┘

三个关键认识（都是实测出来的，不是猜的）：

1. **数行数不需要解析 XML。** ``<row`` 在 XML 里只能作为标签起始出现
   （文本内容里的 ``<`` 必须转义成 ``&lt;``），所以直接对解压后的字节流做
   ``bytes.count()`` 就是准确行数 —— 比 ElementTree 快 66 倍。

2. **逐格解析的瓶颈在 Python 对象创建，不在 XML 解析。**
   实测 ElementTree 与 lxml 都是 ~7-8s / 168 万格，正则方案也一样。
   所以这里改用 ``python-calamine``（Rust 实现）直接产出二维数组。

3. **写 xlsx 没必要经过对象模型。** xlsx 本质是个 zip 包着几段 XML。
   原生拼字节 + zlib 压缩，比 openpyxl 的 write_only 快近 6 倍。

可选依赖
--------
``python-calamine`` 让「读全表」快 3 倍。没装也能工作（回退到
``xlsx_stream`` 的纯 Python 解析），只是慢一些。
安装：``.venv\\Scripts\\pip install python-calamine``
"""

from __future__ import annotations

import re
import zipfile
from collections.abc import Iterable, Iterator, Sequence
from datetime import date, datetime, time as dtime
from pathlib import Path
from typing import Any

from ...logging_setup import get_logger

log = get_logger("office.xlsx_fast")

# ---------------------------------------------------------------- 可选依赖

try:
    from python_calamine import CalamineWorkbook  # type: ignore

    HAS_CALAMINE = True
except ImportError:  # pragma: no cover - 取决于运行环境
    CalamineWorkbook = None  # type: ignore
    HAS_CALAMINE = False


# ================================================================== 数行数

#: 行标签的写法。``<row r="1">`` 是 Excel/xlsxwriter/openpyxl 共同采用的唯一形式，
#: 另外两个只在极端情况下出现，所以先按主流形式扫一遍，扫不到再补扫。
_ROW_MAIN = b"<row "
_ROW_RARE = (b"<row>", b"<row/")

#: 分块大小。实测（291MB 解压数据）：
#:   1MB 块 × 3 种标签   1.98s
#:   8MB 块 × 1 种标签   1.40s   ← 采用
#:   整段读入 × 1 种标签  1.28s 但峰值多占 291MB 内存，不划算
#: 纯解压本身要 0.96s，所以 1.4s 已经接近理论下限。
_CHUNK = 8 << 20

#: 跨块重叠长度，取最长 token 减一。保证不会漏掉被切断的标签。
_OVERLAP = 6


def count_rows_fast(path: Path, sheet: str = "") -> int:
    """数行数。不解析 XML，只数字节 —— 大文件上快两个数量级。

    返回工作表的总行数（含表头），与 ``<dimension ref="A1:L139811"/>`` 的口径一致。
    读不出结构时返回 **-1**，调用方据此决定是否回退到慢路径。

    为什么可靠：``<`` 在 XML 的文本内容和属性值里都必须转义成 ``&lt;``，
    所以字节串 ``<row`` 不可能出现在单元格数据里，计数不会误判。
    """
    target = _sheet_part(path, sheet)
    if target is None:
        return -1

    try:
        total = _scan_rows(path, target, _ROW_MAIN)
        if total == 0:
            # 主流形式一个都没扫到 —— 可能是空表，也可能用了罕见写法。
            # 补扫一次，代价很小（只在疑似空表时才发生）。
            for tok in _ROW_RARE:
                total += _scan_rows(path, target, tok)
        return total
    except (zipfile.BadZipFile, OSError, KeyError) as exc:
        log.warning("数行数失败 %s：%s", path, exc)
        return -1


def _scan_rows(path: Path, target: str, token: bytes) -> int:
    """流式扫描 zip 内某个成员，统计 token 出现次数。内存恒定 8MB。"""
    total = 0
    carry = b""
    with zipfile.ZipFile(path) as z, z.open(target) as fh:
        while True:
            chunk = fh.read(_CHUNK)
            if not chunk:
                break
            # 把上一块的尾巴拼回来，跨块的行标签才不会漏
            total += (carry + chunk).count(token)
            carry = chunk[-_OVERLAP:]
            # 这块尾巴下一轮会被重复计入，先减掉
            total -= carry.count(token)
    # 循环结束时最后一段尾巴被减掉了，但它是真实存在的，补回来
    return total + carry.count(token)


def _sheet_part(path: Path, sheet: str = "") -> str | None:
    """找到工作表对应的 zip 内部路径。"""
    from . import xlsx_stream

    try:
        with zipfile.ZipFile(path) as z:
            sheets = xlsx_stream._workbook_sheets(z)
    except (zipfile.BadZipFile, OSError):
        return None
    if not sheets:
        return None
    return sheets.get(xlsx_stream._pick(sheets, sheet) or "")


# ================================================================== 读


def _norm_value(v: Any) -> Any:
    """把 calamine 的返回值归一到与 openpyxl 一致的形状。

    calamine 用空字符串表示空单元格，openpyxl 用 None —— 统一成 None，
    否则下游的「去空行」「统计缺失值」会全部判错。
    """
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day)
    return v


def read_matrix_fast(path: Path, sheet: str = "", *, limit: int | None = None
                     ) -> tuple[list[list[Any]], str]:
    """读成二维数组。优先走 calamine，不可用时回退到纯 Python 解析。"""
    if HAS_CALAMINE:
        try:
            wb = CalamineWorkbook.from_path(str(path))  # type: ignore[union-attr]
            names = wb.sheet_names
            actual = _pick_name(names, sheet)
            if actual is None:
                return [], sheet
            raw = wb.get_sheet_by_name(actual).to_python()
            rows = [
                [_norm_value(v) for v in row]
                for row in (raw[:limit] if limit else raw)
            ]
            # 去掉尾部整行为空的记录（calamine 有时会多给几行）
            while rows and not any(v is not None for v in rows[-1]):
                rows.pop()
            return rows, actual
        except Exception as exc:  # noqa: BLE001 - 任何异常都退回纯 Python 路径
            log.warning("calamine 读取失败，回退纯 Python 解析：%s", exc)

    from . import xlsx_stream

    return xlsx_stream.read_matrix(path, sheet, limit=limit)


def _pick_name(names: Sequence[str], want: str) -> str | None:
    if not names:
        return None
    if not want:
        return names[0]
    if want in names:
        return want
    low = want.strip().lower()
    for n in names:
        if n.lower() == low or low in n.lower():
            return n
    return names[0]


def sheet_names_fast(path: Path) -> list[str]:
    if HAS_CALAMINE:
        try:
            return list(CalamineWorkbook.from_path(str(path)).sheet_names)  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001
            pass
    from . import xlsx_stream

    return xlsx_stream.sheet_names(path)


# ================================================================== 写

#: 列字母缓存。xlsx 最多 16384 列，一次算好省掉每格的 divmod。
_COL_LETTERS: list[str] = []


def _col_letter(idx: int) -> str:
    """0-based 列号 -> 字母（0->A, 26->AA）。"""
    while len(_COL_LETTERS) <= idx:
        i = len(_COL_LETTERS)
        s, n = "", i + 1
        while n:
            n, rem = divmod(n - 1, 26)
            s = chr(65 + rem) + s
        _COL_LETTERS.append(s)
    return _COL_LETTERS[idx]


#: XML 非法控制字符。留着会让 Excel 拒绝打开文件（"发现不可读取的内容"）。
_ILLEGAL = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")

_ESCAPES = ((b"&", b"&amp;"), (b"<", b"&lt;"), (b">", b"&gt;"))


def _esc_xml(raw: bytes) -> bytes:
    for a, b in _ESCAPES:
        if a in raw:
            raw = raw.replace(a, b)
    if _ILLEGAL.search(raw):
        raw = _ILLEGAL.sub(b"", raw)
    return raw


#: 日期序列号原点（1900 日期系统，含 Excel 的闰年 bug）
_EPOCH = datetime(1899, 12, 30)

_CT = b"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\
<Default Extension="xml" ContentType="application/xml"/>\
<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>\
{sheet_overrides}\
<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>\
</Types>"""

_RELS = b"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>\
</Relationships>"""

_STYLES = b"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">\
<numFmts count="2">\
<numFmt numFmtId="164" formatCode="yyyy\\-mm\\-dd"/>\
<numFmt numFmtId="165" formatCode="yyyy\\-mm\\-dd\\ hh:mm:ss"/>\
</numFmts>\
<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>\
<fills count="2"><fill><patternFill patternType="none"/></fill>\
<fill><patternFill patternType="gray125"/></fill></fills>\
<borders count="1"><border/></borders>\
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>\
<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>\
<cellXfs count="3">\
<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>\
<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>\
<xf numFmtId="165" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>\
</cellXfs>\
</styleSheet>"""

_MAX_COLS = 16384
_MAX_ROWS = 1_048_576


class _SheetWriter:
    """把二维数据拼成 worksheet XML 的字节流。

    刻意不走对象模型：xlsx 就是 zip + XML，直接拼字节比建单元格对象快一个量级。
    """

    __slots__ = ("parts", "rows_written", "max_cols")

    def __init__(self) -> None:
        self.parts: list[bytes] = []
        self.rows_written = 0
        self.max_cols = 0

    def run(self, sheet_name: str, rows: Iterable[Sequence[Any]]) -> bytes:
        self.parts.append(
            b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        )
        # 预留 dimension 的位置：自己写的文件也带上它，
        # 下次读的时候就能走 O(1) 路径，不用扫全表
        dim_at = len(self.parts)
        self.parts.append(b"")

        self.parts.append(b"<sheetData>")
        add = self.parts.append
        for r, row in enumerate(rows, 1):
            if r > _MAX_ROWS:
                raise ValueError(f"超过 xlsx 上限 {_MAX_ROWS} 行")
            cells: list[bytes] = []
            for c, v in enumerate(row):
                if c >= _MAX_COLS:
                    break
                if v is None:
                    continue
                ref = (_col_letter(c) + str(r)).encode()
                if isinstance(v, bool):
                    cells.append(b'<c r="' + ref + b'" t="b"><v>' + (b"1" if v else b"0") + b"</v></c>")
                elif isinstance(v, (int, float)):
                    if v != v:  # NaN
                        continue
                    cells.append(b'<c r="' + ref + b'"><v>' + _num(v) + b"</v></c>")
                elif isinstance(v, datetime):
                    serial = (v - _EPOCH).total_seconds() / 86400.0
                    style = b' s="2"' if (v.hour or v.minute or v.second) else b' s="1"'
                    cells.append(
                        b'<c r="' + ref + b'"' + style + b"><v>" + _num(serial) + b"</v></c>"
                    )
                elif isinstance(v, dtime):
                    serial = (v.hour * 3600 + v.minute * 60 + v.second) / 86400.0
                    cells.append(b'<c r="' + ref + b'" s="2"><v>' + _num(serial) + b"</v></c>")
                else:
                    text = _esc_xml(str(v).encode("utf-8", "replace"))
                    cells.append(
                        b'<c r="' + ref + b'" t="inlineStr"><is>'
                        b'<t xml:space="preserve">' + text + b"</t></is></c>"
                    )
            if not cells:
                continue
            self.max_cols = max(self.max_cols, len(row))
            self.rows_written = r
            add(b'<row r="' + str(r).encode() + b'">')
            add(b"".join(cells))
            add(b"</row>")

        self.parts.append(b"</sheetData></worksheet>")

        end = _col_letter(max(0, min(self.max_cols, _MAX_COLS) - 1))
        self.parts[dim_at] = (
            b'<dimension ref="A1:' + end.encode() + str(max(1, self.rows_written)).encode() + b'"/>'
        )
        return b"".join(self.parts)


def _num(v: float) -> bytes:
    """数字转字节。整数不写小数点 —— 否则 Excel 里会显示成 121.0。"""
    if isinstance(v, int) or (isinstance(v, float) and v.is_integer()):
        return str(int(v)).encode()
    return repr(round(v, 10)).encode()


def write_workbook(path: Path, sheets: Sequence[tuple[str, Iterable[Sequence[Any]]]]) -> int:
    """把若干工作表写成 xlsx。返回写入的总行数。

    生成的包是完整合法的 xlsx：[Content_Types] / rels / workbook /
    styles / worksheets 一个不少，并且写了 ``<dimension>``。
    """
    if not sheets:
        raise ValueError("至少要有一个工作表")

    path.parent.mkdir(parents=True, exist_ok=True)
    writers: list[tuple[str, bytes]] = []
    total = 0

    for name, rows in sheets:
        w = _SheetWriter()
        xml = w.run(name, rows)
        writers.append((_safe_sheet_name(name), xml))
        total += w.rows_written

    ct_overrides = b"".join(
        b'<Override PartName="/xl/worksheets/sheet%d.xml" '
        b'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        % (i + 1)
        for i in range(len(writers))
    )
    wb_sheets = b"".join(
        b'<sheet name="' + _esc_xml(n.encode("utf-8")) + b'" sheetId="'
        + str(i + 1).encode() + b'" r:id="rId' + str(i + 1).encode() + b'"/>'
        for i, (n, _) in enumerate(writers)
    )
    wb_rels = b"".join(
        b'<Relationship Id="rId' + str(i + 1).encode()
        + b'" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"'
        + b' Target="worksheets/sheet' + str(i + 1).encode() + b'.xml"/>'
        for i in range(len(writers))
    )
    wb_rels += (
        b'<Relationship Id="rId' + str(len(writers) + 1).encode()
        + b'" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles"'
        + b' Target="styles.xml"/>'
    )

    workbook = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        b'<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        b'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        b"<sheets>" + wb_sheets + b"</sheets></workbook>"
    )
    wb_rels_doc = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + wb_rels + b"</Relationships>"
    )

    tmp = path.with_suffix(path.suffix + ".tmp")
    # 压缩级别 1：写入速度优先。XML 冗余度高，级别 1 已经能压到 1/10 左右。
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
        z.writestr("[Content_Types].xml", _CT.replace(b"{sheet_overrides}", ct_overrides))
        z.writestr("_rels/.rels", _RELS)
        z.writestr("xl/workbook.xml", workbook)
        z.writestr("xl/_rels/workbook.xml.rels", wb_rels_doc)
        z.writestr("xl/styles.xml", _STYLES)
        for i, (_n, xml) in enumerate(writers, 1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", xml)

    tmp.replace(path)
    return total


def _safe_sheet_name(name: str) -> str:
    """工作表名不能超过 31 字符，也不能含 : \\ / ? * [ ]"""
    cleaned = re.sub(r"[:\\/?*\[\]]", "_", (name or "Sheet1").strip())
    return (cleaned or "Sheet1")[:31]


# ================================================================== 诊断

def capabilities() -> dict[str, Any]:
    """供自检/文档使用：当前环境启用了哪些加速。"""
    return {
        "calamine": HAS_CALAMINE,
        "fast_writer": True,
        "byte_counter": True,
    }
