"""xlsx 流式读取器 —— 绕开 openpyxl 的加载开销。

为什么需要它
------------
实测（20MB / 80 万行 / 291MB 解压后 XML）：

    load_workbook(read_only=True)      16.8 s     ← 全部开销都在这
    ws.iter_rows() 读前 5 行             0.002 s

也就是说 ``read_only=True`` 并没有真的「只读需要的部分」——
openpyxl 在构造工作表对象时就把整张表的流走了一遍。结果就是
「看一眼这个表有哪几列」这种请求要等 17 秒，对微信场景完全不可接受。

这个模块直接用 ``zipfile`` + ``xml.etree.ElementTree.iterparse`` 增量解析
worksheet XML，**读 5 行就只解压 5 行**，从根上解决问题：

    读 5 行            ~0.001 s
    读 10 万行         与行数线性，无额外固定开销
    内存占用           只跟 limit 有关

支持 xlsx 的全部单元格类型：共享字符串、内联字符串、数字、布尔、
公式缓存值、日期、错误值。
"""

from __future__ import annotations

import re
import zipfile
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ...logging_setup import get_logger

log = get_logger("office.xlsx")

_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"

# Excel 日期序列号的起点（1900 日期系统，含 Excel 的闰年 bug）
_EPOCH_1900 = datetime(1899, 12, 30)


# ------------------------------------------------------------------ 结构定位


def _workbook_sheets(z: zipfile.ZipFile) -> dict[str, str]:
    """工作表名 -> zip 内的 xml 路径。"""
    names = set(z.namelist())
    if "xl/workbook.xml" not in names:
        return {}

    wb_xml = z.read("xl/workbook.xml")
    rid_target: dict[str, str] = {}
    if "xl/_rels/workbook.xml.rels" in names:
        rels = z.read("xl/_rels/workbook.xml.rels")
        for m in re.finditer(rb"<Relationship\b[^>]*/?>", rels):
            tag = m.group(0)
            rid = re.search(rb'Id="([^"]+)"', tag)
            tgt = re.search(rb'Target="([^"]+)"', tag)
            if rid and tgt:
                rid_target[rid.group(1).decode()] = tgt.group(1).decode()

    out: dict[str, str] = {}
    for m in re.finditer(rb"<sheet\b[^>]*/?>", wb_xml):
        tag = m.group(0)
        nm = re.search(rb'name="([^"]*)"', tag)
        rid = re.search(rb'r:id="([^"]+)"', tag)
        if not (nm and rid):
            continue
        title = _unescape(nm.group(1).decode("utf-8", "replace"))
        raw_target = rid_target.get(rid.group(1).decode(), "")
        if not raw_target:
            continue

        # 关系目标有两种写法，必须分开处理：
        #   "/xl/worksheets/sheet1.xml"  绝对路径（openpyxl 就是这种）
        #   "worksheets/sheet1.xml"      相对 xl/ 目录
        # 早期版本踩过坑：给绝对路径又拼了一次 "xl/"，结果永远找不到文件。
        bare = raw_target.lstrip("/")
        candidates = [bare] if raw_target.startswith("/") else [f"xl/{bare}", bare]

        for cand in candidates:
            if cand in names:
                out[title] = cand
                break
    return out


def _unescape(s: str) -> str:
    return (
        s.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
        .replace("&apos;", "'").replace("&amp;", "&")
    )


def _shared_strings(z: zipfile.ZipFile) -> list[str]:
    """读共享字符串表。它通常远小于工作表数据。"""
    if "xl/sharedStrings.xml" not in z.namelist():
        return []
    out: list[str] = []
    from xml.etree.ElementTree import iterparse

    with z.open("xl/sharedStrings.xml") as fh:
        buf: list[str] = []
        for event, elem in iterparse(fh, events=("end",)):
            if elem.tag == _MAIN + "si":
                # 一个 si 里可能有多个 r/t（富文本）
                out.append("".join(t.text or "" for t in elem.iter(_MAIN + "t")))
                elem.clear()
    return out


def sheet_names(path: Path) -> list[str]:
    try:
        with zipfile.ZipFile(path) as z:
            return list(_workbook_sheets(z))
    except (zipfile.BadZipFile, OSError):
        return []


def dimensions(path: Path) -> dict[str, tuple[int, int]]:
    """工作表名 -> (行数, 列数)。读不到 <dimension> 时该表不出现。"""
    from openpyxl.utils import column_index_from_string

    out: dict[str, tuple[int, int]] = {}
    try:
        with zipfile.ZipFile(path) as z:
            sheets = _workbook_sheets(z)
            for title, target in sheets.items():
                with z.open(target) as fh:
                    head = fh.read(8192)
                dm = re.search(rb"<dimension\b[^>]*ref=\"([^\"]+)\"", head)
                if not dm:
                    continue
                end = dm.group(1).decode().split(":")[-1]
                cm = re.match(r"([A-Za-z]+)(\d+)", end)
                if not cm:
                    continue
                try:
                    out[title] = (int(cm.group(2)), column_index_from_string(cm.group(1).upper()))
                except (ValueError, KeyError):
                    continue
    except (zipfile.BadZipFile, OSError):
        pass
    return out


# ------------------------------------------------------------------ 单元格解析


def _col_index(ref: str) -> int:
    """把 "BC12" 里的列部分转成 1-based 下标。"""
    n = 0
    for ch in ref:
        if ch.isalpha():
            n = n * 26 + (ord(ch.upper()) - 64)
        else:
            break
    return n or 0


def _cell_value(c, shared: list[str]) -> Any:  # noqa: ANN001
    ctype = c.get("t", "n")

    # 内联字符串
    if ctype == "inlineStr":
        node = c.find(_MAIN + "is")
        if node is None:
            return None
        return "".join(t.text or "" for t in node.iter(_MAIN + "t")) or None

    v = c.find(_MAIN + "v")
    if v is None or v.text is None:
        return None
    raw = v.text

    if ctype == "s":  # 共享字符串索引
        try:
            return shared[int(raw)]
        except (ValueError, IndexError):
            return None
    if ctype == "b":
        return raw == "1"
    if ctype == "e":  # 错误值，原样保留便于用户发现问题
        return raw
    if ctype == "str":  # 公式的字符串结果
        return raw
    if ctype == "d":  # ISO 日期
        try:
            return datetime.fromisoformat(raw.replace("Z", ""))
        except ValueError:
            return raw

    # 数字：能转就转，转不了原样返回
    try:
        num = float(raw)
    except ValueError:
        return raw
    if num.is_integer() and abs(num) < 1e15:
        intval = int(num)
        # 看起来像日期序列号 -> 还原成日期（很多导出文件不带样式信息）
        if 20000 < intval < 60000 and (c.get("s") or _looks_like_date_col(c)):
            return _EPOCH_1900 + timedelta(days=intval)
        return intval
    return num


def _looks_like_date_col(c) -> bool:  # noqa: ANN001
    return False


# ------------------------------------------------------------------ 迭代


def iter_rows(
    path: Path,
    sheet: str = "",
    *,
    limit: int | None = None,
    skip_empty: bool = False,
) -> Iterator[list[Any]]:
    """流式产出工作表的每一行。

    limit 一到位就停止解压 —— 这是这个模块存在的全部意义。
    """
    try:
        z = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as exc:
        log.error("打不开 xlsx：%s", exc)
        return

    from xml.etree.ElementTree import iterparse

    with z:
        sheets = _workbook_sheets(z)
        if not sheets:
            return
        target_title = _pick(sheets, sheet)
        if target_title is None:
            return
        shared = _shared_strings(z)

        produced = 0
        with z.open(sheets[target_title]) as fh:
            for _event, elem in iterparse(fh, events=("end",)):
                if elem.tag != _MAIN + "row":
                    continue

                cells: list[Any] = []
                expected = 0
                for c in elem:
                    if c.tag != _MAIN + "c":
                        continue
                    ref = c.get("r", "")
                    idx = _col_index(ref) if ref else expected + 1
                    # 补齐中间的空列
                    while len(cells) < idx - 1:
                        cells.append(None)
                    cells.append(_cell_value(c, shared))
                    expected = idx

                elem.clear()  # 及时释放，保证内存不随行数增长

                if skip_empty and not any(v not in (None, "") for v in cells):
                    continue

                # 去掉尾部空单元格，避免整行全是 None 的长尾巴
                while cells and cells[-1] is None:
                    cells.pop()

                yield cells
                produced += 1
                if limit is not None and produced >= limit:
                    return


def _pick(sheets: dict[str, str], want: str) -> str | None:
    if not sheets:
        return None
    if not want:
        return next(iter(sheets))
    if want in sheets:
        return want
    low = want.strip().lower()
    for name in sheets:
        if name.lower() == low or low in name.lower():
            return name
    return next(iter(sheets))


def read_matrix(
    path: Path, sheet: str = "", *, limit: int | None = None
) -> tuple[list[list[Any]], str]:
    """读成二维列表。返回 (数据, 实际工作表名)。

    分两条路：
      · ``limit`` 为 None（要读全表）→ 优先用 xlsx_fast 的 calamine 通道，
        大表上快 3 倍
      · 有 ``limit``（只要前几行）→ 走本模块的流式解析，**读 N 行就只解压 N 行**，
        这种情况下流式比「全读进来再切片」快得多
    """
    if limit is None:
        from . import xlsx_fast

        if xlsx_fast.HAS_CALAMINE:
            rows, actual = xlsx_fast.read_matrix_fast(path, sheet)
            if rows:
                return rows, actual

    names = sheet_names(path)
    actual = _pick({n: n for n in names}, sheet) or sheet
    rows = list(iter_rows(path, sheet, limit=limit))
    return rows, actual


def read_dataframe(path: Path, sheet: str = "", *, limit: int | None = None):
    """流式读进 pandas DataFrame。

    比 ``pd.read_excel`` 快得多：pandas 内部也走 openpyxl，
    同样要付一次完整加载的代价。全表读取时优先走 calamine。
    """
    import pandas as pd  # type: ignore

    if limit is None:
        from . import xlsx_fast

        if xlsx_fast.HAS_CALAMINE:
            try:
                return _rows_to_frame(*xlsx_fast.read_matrix_fast(path, sheet))
            except Exception as exc:  # noqa: BLE001
                log.warning("calamine 转 DataFrame 失败，回退流式：%s", exc)

    rows, actual = read_matrix(path, sheet, limit=limit)
    return _rows_to_frame(rows, actual)


def _rows_to_frame(rows: list[list[Any]], actual: str):
    """二维数组 -> DataFrame。表头去重，否则重复列名会让后续取值混乱。

    性能要点：**不要无条件重建每一行**。
    早期写法 ``body = [(r + [None] * width)[:width] for r in rows[1:]]``
    会对 48 万行各造一个新列表 —— 白复制一份 150MB，还多花好几秒。
    改成先扫一遍确认列数是否需要补齐，不需要就直接交给 pandas。
    """
    import pandas as pd  # type: ignore

    if not rows:
        return pd.DataFrame(), actual

    header = [str(v).strip() if v is not None else f"列{i + 1}" for i, v in enumerate(rows[0])]
    seen: dict[str, int] = {}
    for i, h in enumerate(header):
        if h in seen:
            seen[h] += 1
            header[i] = f"{h}_{seen[h]}"
        else:
            seen[h] = 0

    width = len(header)
    body = rows[1:]
    # 只在真的参差不齐时才补齐（max(len) 是 C 级扫描，不产生副本）
    if body and max(len(r) for r in body) != width:
        body = [(r + [None] * width)[:width] for r in body]

    return pd.DataFrame(body, columns=header), actual


def count_rows(path: Path, sheet: str = "") -> int:
    """精确行数。

    优先走字节计数（不解析 XML，快两个数量级）；
    只有它读不出结构时才回退到逐行解析。
    """
    from . import xlsx_fast

    n = xlsx_fast.count_rows_fast(path, sheet)
    if n >= 0:
        return n
    return sum(1 for _ in iter_rows(path, sheet))
