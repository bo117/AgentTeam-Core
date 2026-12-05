"""工具插件 —— 把「能干什么」也变成插件。

改造前工具是散的
----------------
- ``desktop_ops.ACTIONS`` —— 一个 dict
- ``excel_ops`` / ``ppt_ops`` —— 模块里的函数
- ``gui_ops.ACTIONS`` —— 另一个 dict
- ``toolkit.py`` —— 把上面几处拼成给模型看的清单

也就是说**「有哪些工具」这件事散在四个地方**，
而「有哪些工具」是模型能不能做对事的直接决定因素
（那个教训叫「能力要能被模型看见才算存在」）。

改造后
------
每个工具域一个插件，挂进 ``slot="tool", multi=True``。
`ToolRegistryPlugin` 负责把它们聚成一份清单给模型。

新工具域的加法：写一个插件，``tools()`` 返回清单，挂上去。**不改别的地方。**
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, Callable

from ..kernel import Plugin
from ..logging_setup import get_logger

log = get_logger("plugin.tool")


def _call_filtered(fn: Callable, args: dict[str, Any]) -> Any:
    """按函数签名过滤参数再调用。

    工具 schema 里的参数名和动作函数的参数名不总是一一对应，
    多传一个就是 TypeError。这里只保留函数认识的键 ——
    比在每处手写一遍映射少一份真相。
    """
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return fn(**args)
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(**args)
    kwargs = {k: v for k, v in (args or {}).items() if k in params}
    return fn(**kwargs)


def _action_runner(table: dict, action: str, args: dict[str, Any]) -> tuple[bool, str]:
    entry = table.get(action)
    if entry is None:
        return False, f"没有名为 {action} 的动作。"
    fn = entry[0] if isinstance(entry, tuple) else entry
    r = _call_filtered(fn, args or {})
    ok = bool(getattr(r, "ok", True))
    text = r.as_message() if hasattr(r, "as_message") else str(r)
    return ok, text


def _action_table(name: str):
    if name.startswith(("fs.", "cmd.", "app.", "recycle.", "sys.", "proc.")):
        from ..modes.system import desktop_ops

        return desktop_ops.ACTIONS
    if name.startswith("excel."):
        from ..modes.office import excel_ops

        return excel_ops.ACTIONS
    if name.startswith("ppt."):
        from ..modes.office import ppt_ops

        return ppt_ops.ACTIONS
    return {}


class ToolPlugin(Plugin):
    """工具域插件基类。

    子类实现 :meth:`tools`（有哪些工具）和可选的
    :meth:`call`（真调）。返回值统一用 ``ToolResult`` 那种
    ``(ok, summary)`` 形状 —— 模型只看这个。
    """

    slot = "tool"
    name = "工具域"
    version = "1.0.0"
    description = ""

    def tools(self) -> list[dict[str, Any]]:
        """返回工具清单。每项：``{name, label, desc, args}``。

        ``label`` 是**给人看的**（界面上显示「读取文件」而不是 ``fs.read``）——
        项目铁律：过程必须说人话。
        """
        return []

    # >> 这里**故意不写** ``call``<<
    # 早先这里放着一个只 ``raise NotImplementedError`` 的抽象实现，
    # 后果很具体：派发那一层用「有没有 call」判断一个工具域能不能执行，
    # 而继承来的空壳方法**长得和真实现一模一样** ——
    # 于是 ``fs.read``、``excel.inspect``、``mem.add`` 这些
    # 从来没有执行路径的名字，全被当成可用能力塞进了发给模型的 schema 清单，
    # 模型一调就拿到一句「xxx 执行出错」。这就是用户说的「只是空壳」的成因之一。
    # 「没实现」应该表现为**这个方法不存在**，而不是存在但必然抛。
    # 子类真接了执行路径就自己写 ``async def call(self, name, args)``。

    def to_dict(self) -> dict[str, Any]:
        d = super().to_dict()
        d["tool_count"] = len(self.tools())
        return d


# ---------------------------------------------------------------- 三个工具域

class FileToolPlugin(ToolPlugin):
    """文件与目录：找、读、列目录、建目录、移动、改名。

    注意**删除不在这里** —— 它的权限模型和别的不一样
    （限死工作区 + 回收站），单独一个插件更清楚。
    """

    name = "文件"
    description = "查找、读取、列目录、建目录、移动、重命名"

    def tools(self) -> list[dict[str, Any]]:
        return [
            {"name": "fs.find", "label": "找文件",
             "desc": "按名字或内容特征找文件",
             "props": {"root": {"type": "string", "description": "从哪个目录开始找"},
                       "pattern": {"type": "string", "description": "如 *.xlsx"}},
             "required": ["pattern"]},
            {"name": "fs.read", "label": "读文件",
             "desc": "读文本文件前几行",
             "props": {"path": {"type": "string", "description": "文件路径"},
                       "lines": {"type": "integer", "description": "读多少行，默认 60"}},
             "required": ["path"]},
            {"name": "fs.list", "label": "列目录",
             "desc": "看某个目录里有什么",
             "props": {"path": {"type": "string", "description": "目录路径"}},
             "required": []},
            {"name": "fs.mkdir", "label": "建目录",
             "desc": "新建一个文件夹",
             "props": {"path": {"type": "string", "description": "要建的目录"}},
             "required": ["path"]},
            {"name": "fs.move", "label": "移动/改名",
             "desc": "移动文件或给它改个名",
             "props": {"src": {"type": "string", "description": "原路径"},
                       "dst": {"type": "string", "description": "目标路径"},
                       "overwrite": {"type": "boolean", "description": "覆盖同名，默认 false"}},
             "required": ["src", "dst"]},
        ]

    async def call(self, name: str, args: dict[str, Any]) -> tuple[bool, str]:
        # 名字和 desktop_ops.ACTIONS 的键逐字一致，直接转。
        # fs.stat 没有对应动作，已从清单里删掉 —— 不留「报了名没实现」。
        return await asyncio.to_thread(_action_runner, _action_table(name), name, args)


class ShellToolPlugin(ToolPlugin):
    """跑命令。**权限最敏感的一个** —— 所以它自带闸门。

    为什么这里只声明清单、不实现 ``call``：
    真正的执行要走 ``coding/engine.py`` 那条路（它有审批、快照、超时）。
    **在这里另写一份 = 造第二套命令执行逻辑**，
    而两套一定会有不一致的时候。
    """

    name = "命令"
    description = "在这台电脑上执行命令（高危动作会先问你）"

    def tools(self) -> list[dict[str, Any]]:
        # >> 这一域故意报空 <<
        # cmd.run / cmd.powershell 必须走 security.py 的确认闸门，
        # 而插件这条派发路径**不经过**那道闸门（闸门认的是 fs.*/cmd.* 动作名，
        # 插件在 `_exec_local` 里是闸门之前派发的）。
        # 在这里另写一份执行 = 造第二套命令执行逻辑，且绕开确认 ——
        # 所以不提供插件工具；要用命令走系统模式或代码模式，那条路有确认。
        return []


class ScreenToolPlugin(ToolPlugin):
    """截图与电脑操控。**默认关闭** —— 它能看见你屏幕上的一切。"""

    name = "屏幕"
    description = "截图、点击、输入、滚动（需要在设置里开启）"

    def tools(self) -> list[dict[str, Any]]:
        return [
            {"name": "screen.capture", "label": "截图",
             "desc": "把当前屏幕或某个窗口截下来",
             "props": {}, "required": []},
            {"name": "gui.click", "label": "点击",
             "desc": "按控件名字点，比按坐标稳",
             "props": {"title": {"type": "string", "description": "窗口标题"},
                       "name": {"type": "string", "description": "控件名"}},
             "required": ["name"]},
            {"name": "gui.type", "label": "输入文字",
             "desc": "往当前焦点位置打字",
             "props": {"title": {"type": "string", "description": "窗口标题"},
                       "text": {"type": "string", "description": "要输入的文字"}},
             "required": ["text"]},
            {"name": "gui.key", "label": "按键",
             "desc": "按组合键",
             "props": {"key": {"type": "string", "description": "如 enter / ctrl+s"}},
             "required": ["key"]},
            {"name": "gui.windows", "label": "看窗口",
             "desc": "列出当前打开的窗口",
             "props": {}, "required": []},
        ]

    #: 插件里的名字 → toolkit 里那套本地工具名（参数映射在 toolkit 里）
    _GUI_BY_PLUGIN = {
        "gui.click": "click_control",
        "gui.type": "type_text",
        "gui.key": "press_keys",
        "gui.windows": "list_windows",
        "gui.controls": "list_controls",
    }

    async def call(self, name: str, args: dict[str, Any]) -> tuple[bool, str]:
        if name == "screen.capture":
            from ..modes.system import desktop_ops

            return await asyncio.to_thread(
                _action_runner, desktop_ops.ACTIONS, "screenshot", args)
        local = self._GUI_BY_PLUGIN.get(name)
        if not local:
            return False, f"没有名为 {name} 的屏幕工具。"
        from ..modes.system import gui_ops
        from ..toolkit import _GUI_PARAM_MAP, _GUI_TO_ACTION

        fn = getattr(gui_ops, _GUI_TO_ACTION.get(local, ""), None)
        if fn is None:
            return False, f"电脑操控能力不可用（缺 {local}）。"
        pmap = _GUI_PARAM_MAP.get(local, {})
        kwargs = {pmap.get(k, k): v for k, v in (args or {}).items()
                  if v is not None}
        r = await asyncio.to_thread(_call_filtered, fn, kwargs)
        ok = bool(getattr(r, "ok", True))
        text = r.as_message() if hasattr(r, "as_message") else str(r)
        return ok, text


class OfficeToolPlugin(ToolPlugin):
    """Excel / PPT。**全部在本地处理**，不上传文件。"""

    name = "办公"
    description = "Excel / PPT 的读写、生成、分析、转换"

    def tools(self) -> list[dict[str, Any]]:
        return [
            {"name": "excel.inspect", "label": "看表格结构",
             "desc": "读 sheet 名、行列数、表头样例",
             "props": {"file": {"type": "string", "description": "xlsx 路径"}},
             "required": ["file"]},
            {"name": "excel.preview", "label": "预览数据",
             "desc": "看前几行，不用读完整个文件",
             "props": {"file": {"type": "string", "description": "xlsx 路径"},
                       "sheet": {"type": "string", "description": "工作表名，留空第一张"},
                       "rows": {"type": "integer", "description": "预览几行，默认 15"}},
             "required": ["file"]},
            {"name": "excel.write_cells", "label": "写单元格",
             "desc": "往指定位置写值",
             "props": {"file": {"type": "string", "description": "xlsx 路径"},
                       "sheet": {"type": "string", "description": "工作表名"},
                       "start": {"type": "string", "description": "起始单元格，如 A1"},
                       "values": {"type": "array", "items": {"type": "array"},
                                  "description": "二维数组，一行一项"}},
             "required": ["file", "values"]},
            {"name": "excel.pivot", "label": "做透视表",
             "desc": "按维度汇总",
             "props": {"file": {"type": "string", "description": "源 xlsx"},
                       "out": {"type": "string", "description": "输出 xlsx"},
                       "index": {"type": "array", "items": {"type": "string"}},
                       "columns": {"type": "array", "items": {"type": "string"}},
                       "values": {"type": "array", "items": {"type": "string"}},
                       "aggfunc": {"type": "string", "description": "sum/mean/count…"}},
             "required": ["file", "out", "index", "values"]},
            {"name": "excel.chart", "label": "画图",
             "desc": "在表格里插柱状图/折线图/饼图",
             "props": {"file": {"type": "string", "description": "xlsx 路径"},
                       "sheet": {"type": "string", "description": "工作表名"},
                       "kind": {"type": "string", "description": "bar/line/pie"},
                       "cats": {"type": "string", "description": "分类区域，如 A2:A10"},
                       "vals": {"type": "string", "description": "数值区域，如 B2:B10"},
                       "title": {"type": "string", "description": "图表标题"}},
             "required": ["file", "cats", "vals"]},
            {"name": "ppt.export_pdf", "label": "PPT 转 PDF",
             "desc": "导出 PDF",
             "props": {"file": {"type": "string", "description": "pptx 路径"},
                       "out": {"type": "string", "description": "输出 pdf，留空同目录同名"}},
             "required": ["file"]},
        ]

    async def call(self, name: str, args: dict[str, Any]) -> tuple[bool, str]:
        table = _action_table(name)
        if name not in table:
            return False, f"没有名为 {name} 的办公动作。"
        return await asyncio.to_thread(_action_runner, table, name, args)


class MemoryToolPlugin(ToolPlugin):
    """记忆：记一条、查一查。"""

    name = "记忆"
    description = "长期记住关于你的事（偏好、习惯、边界）"

    def tools(self) -> list[dict[str, Any]]:
        # 记忆的写入与召回是**自动**的（档案 + 每轮 top-k），
        # 不存在「手动记一条」的动作实现。报两个调不通的名字
        # 就是用户说的空壳 —— 宁可不显示。
        return []


# ---------------------------------------------------------------- 注册表

class ToolRegistryPlugin(Plugin):
    """把所有工具域聚成一份清单给模型。

    为什么不是「工具清单直接写在提示词里」：
    那样每加一个工具域就要改提示词，而提示词是最容易漏改的地方。
    **清单从插槽来，加插件即生效。**
    """

    slot = "registry"
    name = "工具清单"
    version = "1.0.0"
    description = "把各工具域聚成模型能看见的清单"

    def tools_prompt(self) -> str:
        try:
            from ..kernel import get_kernel

            domains = get_kernel().all("tool")
        except Exception as exc:  # noqa: BLE001
            log.warning("工具清单生成失败：%s", exc)
            return ""

        # >> 只列「派发得到的那些」，判据和派发同一处<<
        # 原来这里把每个域的 ``tools()`` 照单全收，而派发只认
        # ``toolkit._plugin_tool_index()`` 那张表 —— 两份清单各写各的，
        # 模型在提示词里看见 ``image.generate``、``fs.read`` 这类调不通的名字。
        # **能力不告诉模型 = 不存在；告诉模型一个不存在的能力 = 更糟。**
        # 现在两边读同一张表：这里不写判据，只问「这个名字在不在表里」。
        try:
            from ..toolkit import _plugin_tool_index

            dispatchable = set(_plugin_tool_index())
        except Exception as exc:  # noqa: BLE001
            log.warning("读不到派发索引，本轮不列工具域清单：%s", exc)
            return ""

        # >> 逐个列出工具名 + 人话说明<<
        lines = ["## 现在能用的工具", ""]
        by_domain: dict[str, list[dict]] = {}
        for d in domains:
            try:
                by_domain[d.name] = d.tools() or []
            except Exception as exc:  # noqa: BLE001
                # >> 一个插件坏了不能让它那份清单消失得无声无息<<
                log.warning("工具域 %s 的清单没生成：%s", d.name, exc)
                by_domain[d.name] = []

        n = 0
        for dn, ts in by_domain.items():
            keep = [t for t in ts if str(t.get("name") or "") in dispatchable]
            if len(keep) != len(ts):
                log.info("工具域 %s 有 %d 个工具没有执行路径，未写进提示词（%s）",
                         dn, len(ts) - len(keep),
                         "、".join(str(t.get("name")) for t in ts
                                  if t not in keep)[:120])
            if not keep:
                continue
            lines.append(f"### {dn}")
            for t in keep:
                n += 1
                desc = (t.get("desc") or "").strip()
                lines.append(f"- `{t['name']}`（{t.get('label', '')}）"
                             + (f" —— {desc}" if desc else ""))
            lines.append("")

        if not n:
            return ""
        lines += [f"共 {n} 个工具。",
                  "**有对应的就直接调，不要先说自己做不到。**",
                  "不确定某个能力属于哪一类时，看上面的说明判断；"
                  "仍然拿不准就问用户。"]
        return "\n".join(lines)


def default_tool_plugins() -> list[ToolPlugin]:
    """默认工具域。**按需装**——GUI 那组默认不装（要看用户是否授权）。"""
    return [
        FileToolPlugin(),
        ShellToolPlugin(),
        OfficeToolPlugin(),
        MemoryToolPlugin(),
        #>> 屏幕/操控默认不挂<<
        # 它能看见用户屏幕上的一切。授权之前不该出现在模型能看见的清单里。
        # 用户在设置里开了之后由内核那边挂上来。
    ]


__all__ = [
    "FileToolPlugin",
    "MemoryToolPlugin",
    "OfficeToolPlugin",
    "ScreenToolPlugin",
    "ShellToolPlugin",
    "ToolPlugin",
    "ToolRegistryPlugin",
    "default_tool_plugins",
]
