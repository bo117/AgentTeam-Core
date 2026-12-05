"""图像插件 —— 生图 / 改图，**走独立端点，不占对话模型**。

为什么它是个插件而不是内置功能
--------------------------------
它和「对话」「写代码」是完全不同的东西：

- 端点不同（``/v1/images/generations``，不是 ``/v1/chat/completions``）
- 模型不同（``sensenova-u1-fast``，**不能当对话模型用**）
- 协议不同（要 base64 或 url，不是 SSE 文本流）

把它做成插件的收益很直接：**换一家生图服务、或者加一个本地绘图后端，
其他能力一行不改。** 而且不给它授权，它就完全不出现。

对「万物皆插件」这件事
----------------------
它是这个主张最干净的证明 —— 因为它**是真的新加的能力**，
不是把已有的东西重新包装。加上它只用了一个插件文件。

安全提醒要写在明面上
--------------------
生图要把**提示词发给第三方**，而提示词里可能含人名、项目名、
甚至截图里读到的文字。这是新增的出网点，
已同步写进 ``文档/隐私.md``。
"""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any

from ..kernel import Plugin
from ..logging_setup import get_logger

log = get_logger("plugin.image")


class ImagePlugin(Plugin):
    """生图 / 改图。挂上才有这个能力，不挂模型就看不见。"""

    slot = "tool"
    name = "绘图"
    version = "1.0.0"
    description = "根据文字描述生成图片，或基于一张图改图"

    #: 出网目录。生出来的图在这。
    OUT_DIR = Path("数据") / "回传区"

    def __init__(self, base_url: str = "", api_key: str = "",
                 model: str = "sensenova-u1-fast") -> None:
        super().__init__()
        self._base_url = (base_url or "").rstrip("/")
        self._api_key = api_key
        self._model = model
        #: 图片生成很慢（几十秒到几分钟），
        #: 所以超时给得比对话大得多 —— 否则每次都在超时边缘。
        self.timeout = 180.0

    # ------------------------------------------------------------ 清单

    def tools(self) -> list[dict[str, Any]]:
        if not self.ready():
            return []          # >> 没配就不出现<<
        # ``props`` / ``required`` 是给 :func:`wda.toolkit._plugin_tool_index` 的：
        # 它据此生成 function calling 的参数规格。不写的话模型看到的是一个
        # 空对象 —— 工具能调，但它不知道该填什么，等于还是用不了。
        return [
            {"name": "image.generate", "label": "生成图片",
             "desc": "按一段文字描述画一张图。会把描述发给模型服务商",
             "props": {
                 "prompt": {"type": "string", "description": "要画什么，越具体越好"},
                 "size": {"type": "string",
                          "description": "可选，如 1024x1024、1536x1024"},
                 "n": {"type": "integer", "description": "画几张，1-4，默认 1"},
             },
             "required": ["prompt"]},
            {"name": "image.edit", "label": "改图片",
             "desc": "基于本机的一张图做修改",
             "props": {
                 "path": {"type": "string", "description": "本机的图片路径"},
                 "prompt": {"type": "string", "description": "要怎么改"},
             },
             "required": ["path", "prompt"]},
        ]

    def ready(self) -> bool:
        return bool(self._base_url and self._api_key)

    def to_dict(self) -> dict[str, Any]:
        d = super().to_dict()
        d["image_model"] = self._model
        d["ready"] = self.ready()
        return d

    # ------------------------------------------------------------ 调用

    async def call(self, name: str, args: dict[str, Any]) -> tuple[bool, str]:
        if not self.ready():
            return False, ("绘图能力没配好 —— 需要一个生图专用的端点和 Key。"
                           "设置里选那个「图像生成专用」的模型就行。")
        if name == "image.generate":
            return await self._generate(args)
        if name == "image.edit":
            return await self._edit(args)
        return False, f"没有名为 {name} 的绘图工具。"

    async def _post(self, path: str, payload: dict) -> tuple[bool, Any]:
        import httpx

        url = f"{self._base_url}{path}"
        body = {**payload, "model": payload.get("model") or self._model}
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as c:
                r = await c.post(url, json=body, headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                })
        except Exception as exc:  # noqa: BLE001
            # >> 出网失败要说清是哪一类<<
            # 「网络不太好」和「Key 不对」的处理完全不同
            log.error("生图请求失败：%s", exc, exc_info=True)
            return False, f"请求没发出去或没回来：{type(exc).__name__}: {exc}"
        if r.status_code != 200:
            return False, (f"生图服务返回 {r.status_code}："
                           f"{r.text[:200]}")
        try:
            return True, r.json()
        except ValueError as exc:
            return False, f"返回的不是 JSON：{exc}"

    async def _generate(self, args: dict[str, Any]) -> tuple[bool, str]:
        prompt = str(args.get("prompt") or "").strip()
        if not prompt:
            return False, "没给要画什么（prompt 是空的）。"
        payload: dict[str, Any] = {"prompt": prompt}
        if args.get("size"):
            payload["size"] = str(args["size"])
        if args.get("n"):
            try:
                payload["n"] = max(1, min(4, int(args["n"])))
            except (TypeError, ValueError):
                pass

        ok, data = await self._post("/v1/images/generations", payload)
        if not ok:
            return False, str(data)
        return True, await self._save_images(data, prompt)

    async def _edit(self, args: dict[str, Any]) -> tuple[bool, str]:
        src = str(args.get("path") or args.get("image") or "").strip()
        prompt = str(args.get("prompt") or "").strip()
        if not src:
            return False, "没给要改哪张图（path）。"
        if not prompt:
            return False, "没说要怎么改（prompt 是空的）。"
        p = Path(src)
        if not p.is_file():
            return False, f"找不到这张图：{src}"

        # >> 改图走 multipart，走 JSON 那条路不行<<
        # 所以这里自己发一次请求，不用 _post。
        import httpx

        try:
            data = p.read_bytes()
        except OSError as exc:
            return False, f"读不了这张图：{exc}"
        files = {"image": (p.name, data)}
        form = {"prompt": prompt, "model": self._model}
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as c:
                r = await c.post(
                    f"{self._base_url}/v1/images/edits",
                    files=files, data=form,
                    headers={"Authorization": f"Bearer {self._api_key}"})
        except Exception as exc:  # noqa: BLE001
            log.error("改图请求失败：%s", exc, exc_info=True)
            return False, f"请求没发出去或没回来：{type(exc).__name__}: {exc}"
        if r.status_code != 200:
            return False, f"生图服务返回 {r.status_code}：{r.text[:200]}"
        try:
            j = r.json()
        except ValueError as exc:
            return False, f"返回的不是 JSON：{exc}"
        return True, await self._save_images(j, prompt)

    async def _save_images(self, data: Any, prompt: str) -> str:
        """把返回的图片存到回传区。**返回给人看的话，不是路径。**"""
        items = (data or {}).get("data") or []
        if not isinstance(items, list) or not items:
            return "服务返回了结果，但里面没有图片。"
        from ..config import ROOT

        out_dir = ROOT / self.OUT_DIR
        out_dir.mkdir(parents=True, exist_ok=True)
        saved: list[str] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            b64 = it.get("b64_json") or it.get("image")
            url = it.get("url")
            dst = out_dir / f"图_{time.strftime('%Y%m%d_%H%M%S')}_{len(saved)}.png"
            try:
                if isinstance(b64, str) and b64:
                    # 有的服务返回 data:image/png;base64,... 要先剥前缀
                    if "," in b64[:64]:
                        b64 = b64.split(",", 1)[1]
                    dst.write_bytes(base64.b64decode(b64))
                elif isinstance(url, str) and url:
                    import httpx

                    async with httpx.AsyncClient(timeout=60) as c:
                        rr = await c.get(url)
                    dst.write_bytes(rr.content)
                else:
                    continue
                saved.append(str(dst))
            except Exception as exc:  # noqa: BLE001
                log.warning("存图失败（第 %d 张）：%s", len(saved) + 1, exc)
        if not saved:
            return "图生成了但没存下来（返回格式不认识）。"
        tail = f"画的是：{prompt[:60]}" if prompt else ""
        return (f"画好了，{len(saved)} 张："
                + "、".join(Path(s).name for s in saved)
                + (f"。{tail}" if tail else ""))


class ChartPlugin(Plugin):
    """图表插件 —— 在 Excel / PPT 里画图。

    和 :class:`ImagePlugin` 分开是因为性质完全不同：
    这个是**纯本地计算**，不出网、不调模型、结果确定。
    把它和「AI 生图」放一起会让人以为画图也是要发出去的。

    >> 早先它是个空壳，这次才补上实现<<
    第一版只写了 ``tools()``，两个工具报了名却没有 ``call``。
    表现就是用户说的那种：「界面上有，点了没反应 / 模型说有这个能力但做不到」。
    现在 :func:`wda.toolkit._plugin_tool_index` 会把「报名没实现」的域**整个跳过**，
    所以那种状态不再会漏到模型面前；但跳过只是止血，
    真正的解法是这里：实现走已有的 ``excel_ops`` 原语，不另起一套写文件的代码。
    """

    slot = "tool"
    name = "图表"
    version = "1.1.0"
    description = "给几组数画成图（生成带图表的 Excel），或把一张图插进 Excel/PPT（全本地，不出网）"

    #: 图表种类：配置里怎么称呼都行，模型经常用中文说。
    KINDS = {
        "bar": "柱状图", "column": "柱状图", "柱": "柱状图", "柱状图": "柱状图",
        "line": "折线图", "折线": "折线图", "折线图": "折线图",
        "pie": "饼图", "饼": "饼图", "饼图": "饼图",
    }

    def tools(self) -> list[dict[str, Any]]:
        return [
            {"name": "chart.from_data", "label": "给数据画图",
             "desc": "你给类别和数字，我生成一个带图表的 Excel 文件。"
                     "结果确定，不联网；数字也会写进表里，改数图跟着变",
             "props": {
                 "cats": {"type": "array", "items": {"type": "string"},
                          "description": "类别，如第一季度、第二季度"},
                 "vals": {"type": "array",
                          "description": "数值。一组数用 [1,2,3]；"
                                         "几组数并列对比用 [[1,2,3],[4,5,6]]，"
                                         "这时 labels 给出每组的名字"},
                 "labels": {"type": "array", "items": {"type": "string"},
                            "description": "多组数时每组叫什么"},
                 "kind": {"type": "string",
                          "description": "柱状图 bar / 折线图 line / 饼图 pie，默认柱状图"},
                 "title": {"type": "string", "description": "图标题"},
                 "file": {"type": "string",
                          "description": "存成什么名字，默认 图表_日期.xlsx"},
             },
             "required": ["cats", "vals"]},
            {"name": "chart.in_office", "label": "在文档里插图",
             "desc": "把本机已有的一张图片插进 Excel 的某个位置，或 PPT 的某一页",
             "props": {
                 "image": {"type": "string", "description": "图片文件路径"},
                 "file": {"type": "string", "description": "要插进的 .xlsx 或 .pptx"},
                 "at": {"type": "string",
                        "description": "Excel 里的锚点单元格，如 B2（默认 B2）"},
                 "slide": {"type": "integer",
                           "description": "PPT 第几页，从 1 开始（默认插到最后一页）"},
                 "width_cm": {"type": "number", "description": "图片宽度厘米，默认 12"},
             },
             "required": ["image", "file"]},
        ]

    # ------------------------------------------------------------ 调用

    async def call(self, name: str, args: dict[str, Any]) -> tuple[bool, str]:
        """两个工具都是**本地文件操作**，放线程池跑（openpyxl 写盘会阻塞）。"""
        import asyncio

        if name == "chart.from_data":
            return await asyncio.to_thread(self._from_data, args or {})
        if name == "chart.in_office":
            return await asyncio.to_thread(self._in_office, args or {})
        return False, f"没有名为 {name} 的图表工具。"

    # ------------------------------------------------------------ 给数据画图

    def _from_data(self, args: dict[str, Any]) -> tuple[bool, str]:
        from ..modes.office import excel_ops as X

        cats = _as_list(args.get("cats"))
        if not cats:
            return False, ("没给类别（cats 是空的）。"
                           "比如 cats=[\"一月\",\"二月\",\"三月\"]。")
        raw_vals = args.get("vals")
        if raw_vals is None:
            return False, "没给数值（vals 是空的）。比如 vals=[120, 180, 90]。"
        # 允许两种写法：一组数 [1,2,3]，或几组数并列 [[1,2,3],[4,5,6]]
        series: list[list[Any]] = []
        if isinstance(raw_vals, (list, tuple)) and raw_vals and all(
                isinstance(v, (list, tuple)) for v in raw_vals):
            series = [list(s) for s in raw_vals]
        else:
            series = [_as_list(raw_vals, keep_number=True)]
        if not series or not series[0]:
            return False, "数值是空的或读不成数字。给我 [1, 2, 3] 这种就行。"
        n = len(cats)
        for i, s in enumerate(series):
            if len(s) != n:
                return False, (f"第 {i + 1} 组数值有 {len(s)} 个，类别有 {n} 个，对不上。"
                               f"画图要一一对应，请补齐或删掉多余的。")
        nums: list[list[float]] = []
        for i, s in enumerate(series):
            row: list[float] = []
            for j, v in enumerate(s):
                got = _to_number(v)
                if got is None:
                    return False, (f"第 {i + 1} 组第 {j + 1} 个值「{v}」不是数字。"
                                   f"带单位的话把单位去掉（数字写进 vals，单位写进标题）。")
                row.append(got)
            nums.append(row)

        kind_key = str(args.get("kind") or "bar").strip().lower()
        kind = kind_key if kind_key in ("bar", "line", "pie") else None
        if kind is None:
            for key, cn in self.KINDS.items():
                if key == kind_key or cn == str(args.get("kind") or "").strip():
                    kind = key
                    break
        if kind is None:
            return False, (f"图表类型「{args.get('kind')}」不认识。"
                           f"支持柱状图 bar、折线图 line、饼图 pie。")

        labels = [str(x) for x in _as_list(args.get("labels"))]
        title = str(args.get("title") or "").strip()
        fname = str(args.get("file") or "").strip() or \
            f"图表_{time.strftime('%Y%m%d_%H%M%S')}"

        # >> 表和数据一起写<<
        # 只把数塞进图里、表上看不见，用户打开文件会以为是空表。
        # 写成「类别 + 每组一列」的正规表，改数之后图会跟着变 ——
        # 这才叫一个可用的图表文件。
        header = ["类别"] + (
            labels if len(labels) == len(nums) else
            [f"数据{i + 1}" for i in range(len(nums))])
        rows: list[list[Any]] = [header]
        for r in range(n):
            rows.append([cats[r]] + [nums[i][r] for i in range(len(nums))])

        ok, res = X.create_workbook(fname, sheets=["数据"])
        if not ok:
            return False, f"建表失败：{res}"
        path = str((res.data or {}).get("path") or "")
        if not path:
            return False, "建表返回里没有路径，没法继续写数据。"

        ok, res = X.write_cells(path, sheet="数据", start="A1", values=rows)
        if not ok:
            return False, f"数据写不进这张表：{res}"

        cats_ref = f"A2:A{n + 1}"
        last_col = _col_letter(1 + len(nums))
        vals_ref = f"B2:{last_col}{n + 1}"
        ok, res = X.add_chart(path, sheet="数据", kind=kind,
                              cats=cats_ref, vals=vals_ref, title=title)
        if not ok:
            return False, f"表建好了但图没插上：{res}"

        note = "、".join(header[1:]) if len(nums) > 1 else ""
        return True, (f"画好了（{self.KINDS.get(kind, kind)}，{n} 组数"
                      + (f"：{note}" if note else "") + f"）。\n{res}\n"
                      f"数字也在「数据」那张表里，改了图会跟着变。")

    # ------------------------------------------------------------ 往文档里插图

    def _in_office(self, args: dict[str, Any]) -> tuple[bool, str]:
        from ..modes.office import excel_ops as X

        img = Path(str(args.get("image") or "").strip())
        if not img.is_file():
            return False, f"找不到这张图片：{args.get('image')}"
        doc_arg = str(args.get("file") or "").strip()
        if not doc_arg:
            return False, "没给要插进哪个文档（file）。"
        try:
            doc = X.resolve_path(doc_arg)
        except FileNotFoundError as exc:
            # resolve_path 的报错里带「附近有哪些表格」，别把这句吃掉
            return False, f"找不到这个文档：{exc}"
        if not doc.is_file():
            return False, f"这个路径不是文件：{doc}。要往已有文件里插，先把它建出来。"

        suffix = doc.suffix.lower()
        if suffix == ".xlsx":
            return self._in_excel(img, doc, str(args.get("at") or "B2").strip() or "B2")
        if suffix == ".pptx":
            return self._in_pptx(img, doc, args.get("slide"), args.get("width_cm"))
        return False, (f"目前只能往 .xlsx 和 .pptx 里插图，"
                       f"给的是 {suffix or '没后缀'}。")

    def _in_excel(self, img, doc, at: str) -> tuple[bool, str]:
        try:
            from openpyxl import load_workbook
            from openpyxl.drawing.image import Image as XLImage
        except ImportError as exc:
            return False, f"缺 openpyxl 或 Pillow，插不了图：{exc}"

        _backup_user_file(doc)
        wb = load_workbook(doc)
        try:
            ws = wb.worksheets[0]
            pic = XLImage(str(img))
            ws.add_image(pic, at)
            wb.save(doc)
            sheet_title = ws.title
        except Exception as exc:  # noqa: BLE001
            return False, (f"插图失败：{type(exc).__name__}: {str(exc)[:160]}。"
                           f"（openpyxl 插图片要装 Pillow，没装就是这个错）")
        finally:
            wb.close()
        return True, f"把 {img.name} 插到了「{sheet_title}」的 {at}。\n文件：{doc.name}"

    def _in_pptx(self, img, doc, slide_no: Any, width_cm: Any) -> tuple[bool, str]:
        try:
            from pptx import Presentation
            from pptx.util import Cm
        except ImportError as exc:
            return False, f"缺 python-pptx，插不了图：{exc}"

        try:
            prs = Presentation(str(doc))
        except Exception as exc:  # noqa: BLE001
            return False, f"打不开这个 PPT：{type(exc).__name__}: {str(exc)[:160]}"
        if not len(prs.slides):
            return False, "这个 PPT 一页都没有，插图没有地方放。先加一页。"
        try:
            idx = int(slide_no) if slide_no not in (None, "") else len(prs.slides)
        except (TypeError, ValueError):
            return False, f"页码「{slide_no}」不是数字。"
        if not 1 <= idx <= len(prs.slides):
            return False, f"这个 PPT 只有 {len(prs.slides)} 页，第 {idx} 页不存在。"
        try:
            width = Cm(float(width_cm)) if width_cm not in (None, "") else Cm(12)
        except (TypeError, ValueError):
            width = Cm(12)
        slide = prs.slides[idx - 1]
        try:
            # 位置按页面对象区剩下的地方走：左边距一个格，靠上。
            # 精确排版是 PPT 的事，工具只保证「插得进去、看得见、不越界」。
            slide.shapes.add_picture(str(img), Cm(2), Cm(5), width=width)
            _backup_user_file(doc)
            prs.save(str(doc))
        except Exception as exc:  # noqa: BLE001
            return False, f"插图失败：{type(exc).__name__}: {str(exc)[:160]}"
        return True, f"把 {img.name} 插到了第 {idx} 页（共 {len(prs.slides)} 页）。\n文件：{doc.name}"


def _backup_user_file(path: Path) -> None:
    """写用户文件之前先备份 —— 和 excel_ops 里那套同一个规矩。

    单独包一层是因为它失败不该阻断操作：备份目录写不进（磁盘满）时，
    让用户等到操作做完再看错误，比在备份这步就放弃更没用。
    """
    from ..modes.office import excel_ops as X

    try:
        X.backup(path)
    except Exception as exc:  # noqa: BLE001
        log.warning("插图前备份 %s 没成功（继续操作）：%s", path, exc)


def _as_list(value: Any, *, keep_number: bool = False) -> list[Any]:
    """把「可能是单个值、可能是列表」的参数收成一列。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        items = list(value)
    else:
        items = [value]
    if keep_number:
        return [i for i in items if i is not None and str(i).strip() != ""]
    out = []
    for i in items:
        if i is None:
            continue
        text = str(i).strip()
        if text:
            out.append(text)
    return out


def _to_number(value: Any) -> float | None:
    """认数字，也认「1,200」「45%」「¥3.5」这种模型爱写的形式。

    直接 ``float(v)`` 会在千分位上炸，而报「不是数字」对用户毫无帮助。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").strip()
    if not text:
        return None
    pct = text.endswith("%")
    if pct:
        text = text[:-1]
    for ch in ("¥", "￥", "$", ",", "，", " ", "元"):
        text = text.replace(ch, "")
    try:
        n = float(text)
    except ValueError:
        return None
    return n / 100.0 if pct else n


def _col_letter(idx: int) -> str:
    """列号 → A/B/C…（openpyxl 的区间要字母）。"""
    from openpyxl.utils import get_column_letter

    return get_column_letter(max(1, int(idx)))


__all__ = ["ChartPlugin", "ImagePlugin"]
