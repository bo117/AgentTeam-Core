"""工具箱 —— 把「本地能力」和「MCP」统一成模型能直接调用的工具。

## 为什么有这个文件

2026-10-13 查出的真因：**MCP 一直是「能连不能用」**。

- `脚本/MCP验收.py` 跑出来全绿：3 个 server、41 个工具、浏览器真能开网页截图
- 但普通对话里模型**一个工具都看不到**

原因不是配置，也不是 MCP 实现有问题，而是：

1. MCP 工具只接进了 coding 引擎（`wda/coding/engine.py:_load_mcp_tools`）
2. 普通对话路径（`app.py:_handle_chat`）只发纯文本
3. 模型看不到工具清单，自然不会调用 —— 它只能靠「输出 JSON 让你猜」那套土办法

`wda/ai/client.py` 其实**早就支持原生 function calling**
（`chat(..., tools=)`、`ChatResult.tool_calls`、端点不支持时自动降级），
基础设施齐全，只是没人在这条路上用它。

>> 这类 bug 最贵的形态：底层全绿、上层没接线。
>> 验收脚本测的是「链路通不通」，没测「模型用不用得上」。

## 这个文件解决什么

给普通对话一条真正的工具通路：

    用户的自然语言
        ↓
    模型看到工具清单（本地能力 + MCP）
        ↓
    模型直接返回 tool_calls（不是文本里猜 JSON）
        ↓
    本模块分发执行 → 结果作为 tool 消息回灌
        ↓
    模型基于真实结果给最终答复

## 设计上的几条硬规矩

1. **重活必须 asyncio.to_thread**
   项目铁律：`async def` 里出现同步阻塞调用会让整个 Agent 假死。
   截屏、列目录、跑命令全是同步的，一律走 `to_thread`。

2. **超时必须有**
   MCP server 是第三方进程，卡住不能拖死对话。

3. **工具失败要回灌，不能抛**
   失败是**业务结果**：把「失败了，为什么」当 tool 消息回给模型，
   它才能换个思路。抛异常会让整轮对话崩掉。

4. **高危动作仍走安全闸门**
   工具层不重复实现安全判定，但**必须调用** `security.py` 的检查，
   否则模型原生调用就是绕过二次确认的后门。
"""

from __future__ import annotations

import asyncio
import csv
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("wda.toolkit")

#: 单个工具的执行上限。截图、跑命令、MCP 探活用 180 秒。
TOOL_TIMEOUT = 180.0

#: 一轮对话最多允许几次「模型调工具 → 回灌 → 再问」的循环。
#: 不设上限的话，模型可能陷入「调工具 → 看到结果 → 再调」的死循环。
#: 真实员工探针中 6 轮不足以完成“汇总 → 复算 → 总结”，因此保留死循环保护的同时提高到 12 轮。
MAX_ROUNDS = 12

#: 数字员工子任务默认只读；需要写文件或操作桌面时，主管必须在任务 tools 里明确授权。
SUBTASK_READ_ONLY_TOOLS = frozenset({
    "read_text_file", "list_dir", "find_files", "system_info", "list_processes",
    "data.csv_summary", "research.search_papers", "research.fetch_page", "knowledge.search",
    "domain.list", "fs.read", "fs.list", "fs.find", "excel.inspect", "excel.preview",
})


class ToolBudgetExceeded(RuntimeError):
    """工具轮数用尽且无法生成最终总结，任务不得按成功收尾。"""


@dataclass
class ToolBox:
    """一次对话里可用的工具集合。

    只在一次对话的生命周期内存在 —— 不做全局缓存。
    理由：MCP server 可能被用户关掉/重启，缓存会拿到过期的工具清单，
    模型调一个已经不存在的工具，报错还很难懂。

    ``allowed_local`` / ``allowed_mcp`` 不只是展示过滤，还会在执行处再次检查。
    这样即使模型手写一个没有出现在清单里的工具名，也不能绕过数字员工的
    岗位权限。没有指定集合时保持旧行为，兼容普通对话和已有测试。
    """

    local: list[dict[str, Any]] = field(default_factory=list)
    mcp: list[Any] = field(default_factory=list)
    #: MCP 不可用或被岗位限制时的说明，注入提示词让模型知道「不是所有能力都在」
    note: str = ""
    #: None = 不做岗位限制（普通聊天）；集合 = 只允许集合中的工具名。
    allowed_local: set[str] | None = None
    allowed_mcp: set[str] | None = None
    #: 子任务级白名单。岗位权限决定「最多能给什么」，
    #: 这里决定「这一次只给什么」。两者是交集，谁都不能单独放宽。
    allowed_tools: set[str] | None = None
    #: 边界策略（``sandbox`` 插槽那个插件）。None = 这一层不额外挡。
    #: 岗位权限管「这个员工该会什么」，边界策略管「这台机器现在不许干什么」，
    #: 两件事必须分开，但检查点放在一起 —— 少一处就是「清单里没有、调用却放行」。
    boundary: Any = None

    def allows(self, name: str) -> bool:
        if self.boundary is not None and not self.boundary.allows(name):
            return False
        if self.allowed_tools is not None and name not in self.allowed_tools:
            return False
        if name.startswith("mcp__"):
            return self.allowed_mcp is None or name in self.allowed_mcp
        return self.allowed_local is None or name in self.allowed_local

    def schemas(self) -> list[dict[str, Any]]:
        out = list(self.local)
        for t in self.mcp:
            try:
                # >> 这里原来写成 `t.to_schema`，少了括号 <<
                # 属性拿到的是 **bound method 对象**，不是 dict。
                # 症状：拼进请求体后 httpx 序列化时抛
                # 「Object of type method is not JSON serializable」，
                # 整轮 AI 调用失败 —— 而安全闸门正好靠这轮调用来问确认，
                # 于是表现为「高危命令不弹确认」「取消没反应」，
                # 症状离真因隔了三层，极难定位。
                #
                # 属性和方法同名是这个坑的前提：写 `t.to_schema` 完全合法，
                # Python 不会报错，编辑器也不会提示。
                schema = t.to_schema() if callable(t.to_schema) else t.to_schema
                if not isinstance(schema, dict):
                    log.warning("MCP 工具 %s 的 schema 不是 dict（%s），跳过",
                                getattr(t, "name", "?"), type(schema).__name__)
                    continue
                out.append(schema)
            except Exception as exc:  # noqa: BLE001
                # 单个工具 schema 生成失败不该拖垮整轮 —— 少一个工具能用，
                # 比一个都调不了强。但必须留痕，否则少了工具没人知道。
                log.warning("MCP 工具 %s 的 schema 生成失败：%s", getattr(t, "name", "?"), exc)
        return out

    @property
    def empty(self) -> bool:
        return not self.local and not self.mcp


# ---------------------------------------------------------------- 本地工具规格

#: 参数名 -> 简短说明。让模型知道该传什么，而不是瞎试。
_LOCAL_SPECS: list[tuple[str, str, str, dict]] = [
    (
        "screenshot", "截取屏幕画面",
        "看用户当前屏幕上是什么。不带参数截整屏；"
        "带 region 只截某块，格式 \"左,上,右,下\"（像素）。",
        {"region": {"type": "string", "description": "可选，格式 左,上,右,下"}},
    ),
    (
        "list_dir", "列出某个目录下的文件",
        "用户说「看看 D 盘有什么」「这个文件夹里有哪些文件」时用。"
        "默认只列前 60 项，目录很大时要调大 limit。",
        {"path": {"type": "string", "description": "目录路径，空字符串表示当前目录"},
         "limit": {"type": "integer", "description": "最多列几项，默认 60，最大 500"}},
    ),
    (
        "read_text_file", "读取文本文件内容",
        "看文件里到底写了什么。只能读文本，二进制不行。",
        {"path": {"type": "string"}, "lines": {"type": "integer", "description": "最多读多少行，默认 60"}},
    ),
    (
        "data.csv_summary", "只读汇总 CSV 数据",
        "读取 CSV 并一次返回行数、列、数值列统计、负数行和分组求和；不修改文件。处理 CSV 优先用本工具，group_by 传 month 等列名即可直接得到各月合计，不要反复 read_text_file 或调用 excel.pivot。",
        {"path": {"type": "string", "description": "CSV 绝对路径"},
         "group_by": {"type": "string", "description": "可选，按该列分组并对数值列求和"}},
    ),
    (
        "find_files", "按文件名搜索",
        "用户说「找个叫 xxx 的文件」时用。",
        {"root": {"type": "string", "description": "从哪开始找，空=当前目录"},
         "pattern": {"type": "string", "description": "文件名里包含的字"}},
    ),
    (
        "open_app", "打开软件或文件",
        "用户说「打开微信」「打开某个文档」时用。",
        {"target": {"type": "string", "description": "软件名、文件路径或网址"}},
    ),
    (
        "system_info", "查看系统状态",
        "内存、CPU、开机时间。用户问「电脑卡不卡」时用。",
        {},
    ),
    (
        "team.decide", "拍板并写入团队决策",
        "方向已经定了、而且后面几个板块都要照这个做时用。"
        "只有主对话（主管）能写；员工只能提请示，不能拍板。"
        "写进去的决策会以「已批准」状态出现在协作白板，"
        "下一次按 approved 档派活时带给执行者。",
        {
            "decision": {"type": "string", "description": "定了什么，一句话说清"},
            "key": {"type": "string", "description": "可选，同一件事用同一个键，后面改主意时能覆盖"},
            "why": {"type": "string", "description": "可选，依据或用户原话摘要"},
            "for_boards": {
                "type": "array", "items": {"type": "string"},
                "description": "可选，只给这些板块看（domain.list 的 id）；"
                               "填 supervisor 表示只给主管看；留空表示所有执行者都看",
            },
        },
    ),
    (
        "list_processes", "查看进程占用排行",
        "哪个程序在吃 CPU / 内存。",
        {"top": {"type": "integer", "description": "返回前几个，默认 10"}},
    ),
    (
        "research.search_papers", "检索公开 arXiv 论文",
        "需要论文素材、文献综述或核对学术出处时用。只读公开接口，不需要 API Key。",
        {"query": {"type": "string", "description": "论文题目或关键词"},
         "count": {"type": "integer", "description": "返回篇数，1–10，默认 5"}},
    ),
    (
        "research.fetch_page", "读取公开网页正文",
        "读取给定 HTTPS 公开网页的正文；禁止本机、内网和保留地址。",
        {"url": {"type": "string", "description": "不含凭据的 HTTPS 地址"}},
    ),
    (
        "knowledge.search", "检索当前空间资料库",
        "在已刷新的本地知识索引里做关键词/向量混合检索，结果带来源文件和片段。",
        {"query": {"type": "string", "description": "要查的资料内容"},
         "limit": {"type": "integer", "description": "返回条数，1–20，默认 5"}},
    ),
    # ---- 电脑操控（2026-10-13 加）----
    # 用户原话：「MCP 加上了，但是只能操控浏览器，不能操控微信和其他软件」。
    # 真因是本地能力里根本没有鼠标/键盘/窗口这一套 ——
    # 浏览器能操控是因为 MCP 那条路自带，本地这条路是空的。
    (
        "list_windows", "列出电脑上打开的窗口",
        "想知道「现在开着哪些软件」时用。操控任何软件之前都要先知道窗口叫什么。",
        {"keyword": {"type": "string", "description": "可选，只列标题含这个词的窗口"}},
    ),
    (
        "focus_window", "把某个窗口切到前台",
        "标题写片段就行，不用全名（比如「微信」）。",
        {"title": {"type": "string", "description": "窗口标题里的一段字"}},
    ),
    (
        "list_controls", "看某个窗口里有哪些能点的东西",
        "不知道该点哪个控件时先调这个，能看到控件名字、类型和位置。",
        {"title": {"type": "string", "description": "窗口标题里的一段字"}},
    ),
    (
        "click_control", "按名字点击窗口里的某个控件",
        "比 click_at 可靠得多 —— 窗口移动了它照样点对。"
        "点之前最好先 list_controls 看看有哪些。"
        "要打开控件的右键菜单就把 button 设成 right。",
        {"title": {"type": "string", "description": "窗口标题里的一段字"},
         "control": {"type": "string", "description": "控件名字"},
         "button": {"type": "string", "enum": ["left", "right"],
                    "description": "鼠标键，默认 left；右键菜单用 right"}},
    ),
    (
        "type_text", "往当前焦点输入文字",
        "窗口要先 focus 到前台。不会动用户的剪贴板。",
        {"text": {"type": "string", "description": "要输入的内容"}},
    ),
    (
        "press_keys", "按键",
        "写法如 enter / ctrl+v / alt+tab / f5。"
        "**不要用它去按对话框里的「确定」** —— 那是替用户做决定。",
        {"keys": {"type": "string", "description": "按键名，可用 + 组合"}},
    ),
    (
        "click_at", "按坐标点击（兜底手段）",
        "只有控件树读不到时才用。窗口一移动、分辨率一变就点错，"
        "而且它不知道自己点错了。要打开右键菜单就把 button 设成 right。",
        {"x": {"type": "integer"}, "y": {"type": "integer"},
         "button": {"type": "string", "enum": ["left", "right", "middle"],
                    "description": "鼠标键，默认 left；右键菜单用 right"},
         "double": {"type": "boolean", "description": "可选，是否双击"}},
    ),
    (
        "scroll_screen", "滚动屏幕（翻页 / 往下看）",
        "方向用 direction 指定 down 或 up，格数用 times（默认 3，最多 30）。"
        "滚动作用于当前鼠标位置所在的窗口 —— 所以先把鼠标移到那个窗口上。",
        {"direction": {"type": "string", "description": "down 或 up，默认 down"},
         "times": {"type": "integer", "description": "几格，默认 3，最多 30"}},
    ),
    (
        # >> gui.drag 原来漏了 <<
        # gui_ops.ACTIONS 里有 9 个，工具箱只给了 8 个 ——
        # `drag_to` 没进 `_GUI_TO_ACTION`，所以模型**永远调不到拖拽**。
        # 不是设计上的取舍：其余 8 个同类动作都给了。
        # 这就是「同组里漏一个」型缺陷的样本 ——
        # 只靠肉眼扫 `_GUI_TO_ACTION` 很难发现，
        # 得拿真调用追踪去比对（见 脚本/查能力断链.py）。
        "drag_to", "拖拽到某个坐标",
        "把鼠标按住拖到某个位置。拖文件、调窗口大小用这个。"
        "**拖拽需要先按住再移动**，只有终点没起点；"
        "模型应该配合 press_keys 或 click_control 一起用。",
        {"x": {"type": "integer", "description": "目标横坐标（像素）"},
         "y": {"type": "integer", "description": "目标纵坐标（像素）"}},
    ),
    # ------------------------------------------------------------------
    # 回收站（2026-10-15 加）
    #
    # 原来只能「删」，**删了就找不回来**（用户那边的视角）。
    # 实际上 delete_path 是移到回收站的，可恢复 ——
    # 但**模型不知道**，所以它从来不敢建议删，也不敢应「恢复那个文件」。
    # 有了这两个，「删错了」才能真的补救。
    (
        "list_recycle", "看回收站里有什么",
        "用户问「我刚才删的东西能恢复吗」「回收站里有啥」时用。"
        "配合 restore_recycle 使用。",
        {},
    ),
    (
        "restore_recycle", "把回收站里的东西恢复回来",
        "用户说「把刚才删的那个恢复」「撤销删除」时用。"
        "name 传回收站里看到的名字，写片段就行。",
        {"name": {"type": "string", "description": "回收站里那项的名字（片段即可）"}},
    ),
    (
        "delete_path", "删除文件或目录",
        "**默认移到回收站，可以恢复** —— 所以别把它说成「永久删除」。"
        "真要永久删，会让用户明确说「永久删除」再走命令。"
        "删目录时非空需要 recursive=true。",
        {"path": {"type": "string", "description": "要删的东西"},
         "recursive": {"type": "boolean", "description": "目录非空时需要 true"}},
    ),
    (
        # >> app.close 原来模型够不到 <<
        # 「把那个程序关掉」是高频诉求。系统模式能走（SYSTEM_INTENT
        # 里有 app.close），但普通对话没有 ——
        # 于是用户在聊天里说「关掉 chrome」，模型只能答「做不到」
        # 或者去拼 `taskkill`（要弹确认框）。
        # >> 关进程属不可逆操作 <<
        # 强杀会丢未保存内容。所以这一档永远要问，
        # 不能因为加了工具就变成随手可做。
        "close_app", "关掉一个正在运行的程序",
        "用户说「关掉 chrome」「把记事本关了」时用。"
        "target 写程序名或进程名（如 chrome.exe / chrome 都行）。"
        "**会丢未保存的内容**，所以执行前会先问用户。",
        {"target": {"type": "string",
                    "description": "程序名或进程名，如 chrome、notepad.exe"}},
    ),
    # ------------------------------------------------------------------
    # 写入类（2026-10-15 加）
    #
    # >> 为什么以前没有<<
    # 用户原话：「我让它在桌面上创建文件夹也做不到。」
    # 查下来是真的**没有这个工具** —— 15 个本地工具里
    # 只有看/找/读/删，**没有创建**。
    # 于是模型只有两条路：
    #   · 调 `cmd.run` 跑 mkdir —— 要走命令闸门，弹确认框，
    #     而且工具清单里没有任何提示说「这事儿可以用 cmd.run 干」
    #   · 或者干脆回答「我做不到」
    #
    # 不是权限拦的，是**能力缺口**。
    # 所以：能用专用工具做的，就不要逼模型去拼命令。
    (
        "make_dir", "创建文件夹",
        "在指定位置新建文件夹。用户说「在桌面建个文件夹」"
        "「建一个叫 xxx 的目录」时用。"
        "中间目录不存在会自动一起建好。"
        "已经存在同名文件夹时不会报错，只会说「已经存在」。",
        {"path": {"type": "string",
                "description": "要建的位置。桌面写 C:/Users/<你>/Desktop/xxx"}},
    ),
    (
        # >> fs.write 原来模型够不到 <<
        # 动作表里有 write_text_file，但这里没有对应工具，
        # 用户说「建个 test.txt 写 hello」，模型只能去拼 cmd.run。
        # >> 只新建 / 追加，不覆盖 <<
        # 本模块没有确认流程，覆盖已有文件（security.py 判为高危）
        # 在这里直接拒绝，让模型先问用户 —— 不能变成绕过确认的后门。
        "write_file", "写文本文件",
        "新建一个文本文件并写入内容，父目录不存在会自动建。"
        "用户说「建个 test.txt 写 hello」「把这段话存成文件」时用。"
        "append=true 时追加到末尾。目标文件已存在且不是追加时会被拒绝，"
        "这时要先问用户是否覆盖，或者换个文件名。",
        {"path": {"type": "string",
                  "description": "文件位置，如 C:/Users/<你>/Desktop/test.txt"},
         "content": {"type": "string", "description": "要写的文本"},
         "append": {"type": "boolean", "description": "追加到末尾时为 true"}},
    ),
    (
        "move_path", "移动 / 重命名文件",
        "把文件或文件夹移到别处，或者换个名字。"
        "重命名就是「目标只写新名字」—— 两种需求共用这一个工具。",
        {"src": {"type": "string", "description": "现在在哪"},
         "dst": {"type": "string",
                "description": "要去哪。重命名时只写新名字，如「D:/a.txt」"}},
    ),
]


_DELEGATION_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "domain.list": {
        "type": "function",
        "function": {
            "name": "domain.list",
            "description": "列出各板块、由哪个员工负责、当前权限和是否可用。派活前先调它，别照记忆猜板块名。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    "domain.dispatch": {
        "type": "function",
        "function": {
            "name": "domain.dispatch",
            "description": (
                "按板块派活：把活交给负责该板块的员工，可以只派一个板块，不必一次全派。"
                "每个板块交回来都会独立审阅一次，未通过的自动打回去重做（最多 2 轮），"
                "只有每块都通过审阅才算做完；用满还没过会带着原因回来找用户。"
                "板块名照 domain.list 返回的 id 写，自己编的板块名会被拒绝。"
                "涉及文件的板块必须传绝对 cwd，并把所需数据或文件路径写进 goal。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "brief": {"type": "string",
                              "description": "这一轮用户到底要什么，原样递给审阅者"},
                    "boards": {
                        "type": "array",
                        "description": "要派的板块，一个板块一条；同一板块一次只能出现一条。",
                        "items": {
                            "type": "object",
                            "properties": {
                                "board": {"type": "string", "description": "板块 id（domain.list 方括号里的）"},
                                "goal": {"type": "string", "description": "这个板块具体做哪件事"},
                                "done_when": {"type": "string",
                                              "description": "做到什么才算完成；至少和 acceptance 二选一"},
                                "acceptance": {
                                    "type": "array", "items": {"type": "string"},
                                    "description": "必须：3-6 条能逐条打勾的验收标准（数字、文件、字段、来源）。"
                                                   "审阅逐条判，少一条都不算完成；"
                                                   "不写 acceptance 也没 done_when 会被服务端拒派",
                                },
                                "not_do": {"type": "string",
                                           "description": "可选，明确不要做什么（边界），防止越界或跟别的板块重复劳动"},
                                "output_format": {"type": "string",
                                                  "description": "可选，交付格式：表格/清单/几段话/文件路径，先说清楚"},
                                "depends_on": {"type": "array", "items": {"type": "string"},
                                               "description": "必须先通过审阅的板块 ID；服务端会阻止提前派活"},
                                "cwd": {"type": "string", "description": "绝对路径工作目录，没有就别填"},
                                "tools": {"type": "array", "items": {"type": "string"},
                                          "description": "这次只允许该板块用的工具，只能在负责人权限内收窄，不能扩权"},
                            },
                            "required": ["board", "goal"],
                        },
                    },
                    "batch": {"type": "string",
                              "description": "可选。返工或追问同一批活时，把上次返回的批次号带上"},
                    "share": {
                        "type": "string",
                        "enum": ["approved", "brief", "none"],
                        "description": (
                            "共享档位，主管定：approved=只共享已批准事实/决策/已审结论/产物（默认）；"
                            "brief=只给总目标和验收标准，不看团队白板；"
                            "none=互不共享，结果只回你。推理过程、工具原始输出、草稿、"
                            "未审结论在任何档位下都不共享。"
                        ),
                    },
                },
                "required": ["brief", "boards"],
            },
        },
    },
    "domain.rework": {
        "type": "function",
        "function": {
            "name": "domain.rework",
            "description": (
                "只让一个板块按审阅意见重做，接着它自己那条会话，不惊动其他板块。"
                "必须带 must_fix（审阅意见原话）和 batch（上次 domain.dispatch 返回的批次号），"
                "否则接不上该板块已有的上下文。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "board": {"type": "string", "description": "要返工的板块 id"},
                    "must_fix": {"type": "string", "description": "这一轮必须改掉什么，写具体"},
                    "batch": {"type": "string", "description": "上次派发的批次号"},
                    "goal": {"type": "string", "description": "可选，需求本身有变化时才重写目标"},
                    "cwd": {"type": "string", "description": "绝对路径工作目录"},
                    "not_do": {"type": "string", "description": "可选，明确不要做什么"},
                    "output_format": {"type": "string", "description": "可选，交付格式"},
                    "acceptance": {"type": "array", "items": {"type": "string"},
                                   "description": "可选，重写验收清单；不写就沿用上一轮并加上 must_fix"},
                    "tools": {"type": "array", "items": {"type": "string"}},
                    "share": {"type": "string", "enum": ["approved", "brief", "none"],
                              "description": "共享档位，默认 approved；none 表示这一块不进白板"},
                },
                "required": ["board", "must_fix", "batch"],
            },
        },
    },
    "domain.audit": {
        "type": "function",
        "function": {
            "name": "domain.audit",
            "description": (
                "任务完成后对指定批次的板块逐块做事后复审，沿用原验收标准。"
                "只重新检查已提交内容，不重新执行员工、不自动返工；"
                "需要修复时再按返回的 must_fix 调 domain.rework。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "batch": {"type": "string", "description": "domain.dispatch 返回的批次号"},
                    "boards": {"type": "array", "items": {"type": "string"},
                               "description": "可选，只复审这些板块；留空复审整批"},
                    "brief": {"type": "string", "description": "可选，补充事后复审的总目标"},
                },
                "required": ["batch"],
            },
        },
    },
    "subagent.run": {
        "type": "function",
        "function": {
            "name": "subagent.run",
            "description": (
                "不分板块地并发跑几件同构的活（比如同一个问题分几路查）。"
                "这条**没有审阅闸门**，也不会指派板块负责人，所以要做「各板块交活、审完再汇报」"
                "请用 domain.dispatch。子任务不继承父会话的隐式历史，只接收明确目标。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tasks": {
                        "type": "array",
                        "description": "子任务列表，每项包含 goal、可选 cwd、done_when 和岗位内工具名列表 tools。",
                        "items": {
                            "type": "object",
                            "properties": {
                                "goal": {"type": "string"},
                                "cwd": {"type": "string"},
                                "done_when": {"type": "string"},
                                "tools": {"type": "array", "items": {"type": "string"}},
                            },
                            "required": ["goal"],
                        },
                    },
                },
                "required": ["tasks"],
            },
        },
    },
    "research.multi": {
        "type": "function",
        "function": {
            "name": "research.multi",
            "description": "从多个角度并行检索同一个问题，再把各路结果汇总；缺失或冲突的结论必须明确标注。",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "angles": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["question"],
            },
        },
    },
}


def _delegation_tools() -> set[str]:
    """返回当前内核真正挂载的委派工具，避免能力清单与运行时脱节。"""
    try:
        from .kernel import get_kernel

        plugin = get_kernel().get("subagent")
        names = plugin.tools() if plugin is not None else []
        return {
            str(item.get("name") or "") for item in names
            if isinstance(item, dict) and str(item.get("name") or "") in _DELEGATION_TOOL_SCHEMAS
        }
    except Exception as exc:  # noqa: BLE001
        log.warning("读取子 Agent 工具清单失败：%s", exc)
        return set()


#: 聊天室工具的规格从插件里拿（**不在这里再抄一遍**）。
#: 委派工具那套是 toolkit 里手写一份静态表 + 插件报名字，
#: 两边错一个字母就是「清单里有、调用时报没挂载」。这里避开那个结构：
#: 规格只有一个来源，插件没挂上就当没有。
_FORUM_SCHEMA_CACHE: dict[str, dict[str, Any]] | None = None


def _forum_schemas() -> dict[str, dict[str, Any]]:
    global _FORUM_SCHEMA_CACHE
    if _FORUM_SCHEMA_CACHE is None:
        try:
            from .plugins.forum import FORUM_TOOL_SCHEMAS

            _FORUM_SCHEMA_CACHE = dict(FORUM_TOOL_SCHEMAS)
        except Exception as exc:  # noqa: BLE001
            log.warning("聊天室工具规格读不了（论坛功能当没挂载）：%s", exc)
            _FORUM_SCHEMA_CACHE = {}
    return _FORUM_SCHEMA_CACHE


def _forum_tools() -> set[str]:
    """当前内核真挂着的聊天室工具名。没挂上返回空集 —— 清单里就不出现。"""
    try:
        from .kernel import get_kernel

        plugin = get_kernel().get("forum")
        names = plugin.tools() if plugin is not None else []
        schemas = _forum_schemas()
        return {
            str(item.get("name") or "") for item in names
            if isinstance(item, dict) and str(item.get("name") or "") in schemas
        }
    except Exception as exc:  # noqa: BLE001
        log.warning("读取聊天室工具清单失败：%s", exc)
        return set()


#: 工具域插件自己报名的工具。名字 -> ``(插件, 规格)``。
#:
#: >> 为什么这张表必须存在 <<
#: :class:`ToolRegistryPlugin` 早就把每个工具域插件的 ``tools()``
#: **写进提示词**了（「### 绘图 —— image.generate 生成图片」），
#: 但 ``local_schemas()`` 和派发那一行都只认 ``_LOCAL_SPECS`` + 委派 + 聊天室。
#: 结果模型在提示词里看见一项**调不到**的能力：
#: 要么回一句「我没这个能力」，要么硬调一次拿回「没有名为 image.generate 的工具」。
#: 这正是用户说的「插件市场什么的都有，但就是都用不了」里最难发现的一类 ——
#: **清单和派发各写各的，谁也没报错。**
#:
#: 现在只有一份来源：能进这张表的才能被调用，进了这张表的就出现在清单里。
#: 插件自己负责 ``ready()``：没配 Key 的 ``tools()`` 返回空，
#: 这张表里也就没有它 —— 不会出现「看得见、点不动」。
def _plugin_tool_index() -> dict[str, tuple[Any, dict[str, Any]]]:
    try:
        from .kernel import get_kernel

        domains = get_kernel().all("tool")
    except Exception as exc:  # noqa: BLE001
        # 内核还没装好就会被调到（启动路上、单测里）。这里当没有，
        # 但不能不留痕：留不了痕就变成「绘图能力莫名其妙不见了」。
        log.debug("读工具域插件清单失败，按无插件处理：%s", exc)
        return {}
    taken = {name for name, _s, _d, _p in _LOCAL_SPECS}
    taken |= _delegation_tools() | _forum_tools()
    out: dict[str, tuple[Any, dict[str, Any]]] = {}
    for domain in domains:
        try:
            items = domain.tools() or []
        except Exception as exc:  # noqa: BLE001
            log.warning("工具域 %s 的清单读不出来：%s", getattr(domain, "name", "?"), exc)
            continue
        if items and not callable(getattr(domain, "call", None)):
            # 报了工具却没有 call —— 那就是「清单里有、调用时没实现」，
            # 本项目最难查的一类故障。宁可整个域不出现在清单里，
            # 也不给模型一个点了必失败的按钮。
            log.warning("工具域 %s 报名了 %d 个工具但没有 call 实现，本域暂不开放；"
                        "要开就在这个插件里实现 call(name, args)",
                        getattr(domain, "name", "?"), len(items))
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            if name in taken:
                # 撞名不是小事：派发只会走先认的那一份，插件那份永远进不来。
                log.warning("工具域 %s 报名的 %s 与已有工具重名，已忽略插件那份",
                            getattr(domain, "name", "?"), name)
                continue
            props = item.get("props") if isinstance(item.get("props"), dict) else {}
            required = item.get("required") if isinstance(item.get("required"), list) else []
            out[name] = (domain, {
                "type": "function",
                "function": {
                    "name": name,
                    "description": (str(item.get("label") or "") + "。"
                                    + str(item.get("desc") or "")).strip("。"),
                    "parameters": {"type": "object", "properties": props,
                                   "required": [str(r) for r in required]},
                },
            })
    return out


def local_schemas() -> list[dict[str, Any]]:
    out = []
    for name, short, detail, props in _LOCAL_SPECS:
        out.append({
            "type": "function",
            "function": {
                "name": name,
                "description": f"{short}。{detail}",
                "parameters": {
                    "type": "object",
                    "properties": props,
                    "required": [k for k in props if k in ("path", "target", "pattern")],
                },
            },
        })
    out.extend(_DELEGATION_TOOL_SCHEMAS[name] for name in sorted(_delegation_tools()))
    out.extend(_forum_schemas()[name] for name in sorted(_forum_tools()))
    out.extend(schema for _plugin, schema in _plugin_tool_index().values())
    return out


#: 工具名 -> gui_ops 里的函数名。
#: 为什么不直接同名：JSON schema 里的名字要短（模型少打几个字、少错几个字），
#: 而 gui_ops 那边用 list_windows / click_control 这种更清楚的名字。
#: 两边名字不一样就最容易搞错，所以**只有这一张表**，别在别处再写一遍。
_GUI_TO_ACTION = {
    "list_windows": "list_windows",
    "focus_window": "focus_window",
    "list_controls": "list_controls",
    "click_control": "click_control",
    "type_text": "type_text",
    "press_keys": "press_keys",
    "click_at": "click_at",
    "scroll_screen": "scroll",
    "drag_to": "drag_to",
}

#: schema 里的参数名 -> gui_ops 的参数名。
#: >> 为什么需要这张表 <<
#: 第一版 schema 写 `title`，gui_ops 的函数签名是 `title_part`，
#: 结果每个带窗口的工具一调就报
#: 「unexpected keyword argument 'title'」。
#: 而报错在 try 里 → 界面只看到「工具执行出错」。
#:
#: 两边名字统一最省事，但 schema 是**给模型看的**，
#: `title` 比 `title_part` 短、更好猜；
#: 而 gui_ops 是给人读的代码，参数名长一点更清楚。
#: 各有道理，就用映射表隔开 —— 别为了省一张表去改任何一边的语义。
_GUI_PARAM_MAP = {
    "list_windows": {},
    "focus_window": {"title": "title_part"},
    "list_controls": {"title": "title_part"},
    "click_control": {"title": "title_part", "control": "control_name"},
    "type_text": {},
    "press_keys": {},
    "click_at": {},
    "scroll_screen": {},
    "drag_to": {},
}


#: 自绘界面的软件：控件树读不到里面的东西。
#:
#: >> 这是 2026-10-13 实测出来的，不是猜的 <<
#: 对微信窗口调 list_controls，返回的是：
#:     [Pane] MMUIRenderSubWindow  1920x1008 @(0,0)
#: 只有一个自绘容器，**里面没有按钮、没有输入框** ——
#: 微信是自绘的（MMUI），控件树对它无效。
#:
#: 对 Office、Chrome 这类标准控件的应用，控件树是能读到的，
#: 那时优先用 click_control（稳）。
#: 对微信这类，走坐标点击 + 截图确认。
#:
#: 为什么要记下来：不知道这件事，模型会一路
#: list_controls -> click_control 然后反复失败，
#: 而它还以为「这个软件不支持」。
GUI_APPS = ("微信", "WeChat", "QQ", "TIM")

#: 控件树读不到时给模型的话 —— **要如实说，别让它反复试**。
GUI_HINT_SELF_DRAWN = (
    "（这个界面是自绘的，控件树读不到里面的按钮 —— "
    "微信、QQ 这类都这样。请改用：先 screenshot 看清楚界面在哪，"
    "再 click_at 点坐标。点之前先截屏确认位置，别盲点。）"
)


def _csv_summary(args: dict[str, Any]) -> tuple[bool, str]:
    from pathlib import Path

    from .security import BlockedError, get_gate

    raw = str(args.get("path") or "").strip()
    if not raw:
        return False, "没有给 CSV 路径。"
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    try:
        path = get_gate().screen_read_path(str(path))
    except BlockedError as exc:
        return False, str(exc)
    if not path.is_file():
        return False, f"CSV 文件不存在：{path}"
    if path.suffix.lower() != ".csv":
        return False, "这个工具只接受 .csv 文件。"
    group_by = str(args.get("group_by") or "").strip()
    size = path.stat().st_size
    if size > BIG_CSV_BYTES:
        # >> 超过 5MB 交给 Go 加速器 <<
        # 纯 Python 这条路要 read_text 整份读进内存再逐行建 dict，
        # 500MB 的表会直接把进程撑爆，所以原来干脆拒绝。
        # 加速器是流式的：内存只和列数有关，行数再大也只是多读几秒。
        # 拿不到加速器就如实说清楚怎么补，不假装成功。
        from . import accel

        try:
            report = accel.csv_summary(str(path), group_by)
        except accel.AccelError as exc:
            return False, str(exc)
        except accel.AccelUnavailable as exc:
            log.warning("大 CSV 没有可用加速器：%s", exc)
            return False, (f"CSV 超过 {BIG_CSV_BYTES // (1024 * 1024)}MB，"
                           f"本地加速器不可用（{exc}）。"
                           "先运行 脚本/构建加速器.py，或把文件拆小。")
        return True, json.dumps(report, ensure_ascii=False)
    try:
        report = _csv_report_python(path, group_by)
    except ValueError as exc:
        return False, str(exc)
    return True, json.dumps(report, ensure_ascii=False)


#: 超过这个体积就走加速器。低于它的文件继续用纯 Python：
#: 这一档本来就只要几十毫秒，为它起进程反而更慢。
BIG_CSV_BYTES = 5 * 1024 * 1024

#: 纯 Python 路径最多看这么多行；超过就标 truncated。
CSV_SAMPLE_ROWS = 10_000


def _csv_report_python(path, group_by: str = "", limit_rows: int = CSV_SAMPLE_ROWS) -> dict[str, Any]:
    """纯 Python 汇总。返回 report 字典；group_by 不合法时抛 ValueError。

    抽成独立函数是为了让加速器能拿同一份实现做等价性对照：
    两条路径喂同一个文件，字段和取整必须完全一致。
    """
    text = ""
    for encoding in ("utf-8-sig", "gbk", "cp936"):
        try:
            text = path.read_text(encoding=encoding)
            break
        except (UnicodeDecodeError, LookupError):
            continue
    if not text:
        raise ValueError("CSV 为空或编码无法识别。")
    reader = csv.DictReader(text.splitlines())
    fields = list(reader.fieldnames or [])
    if not fields:
        raise ValueError("CSV 没有表头。")
    rows = []
    for row in reader:
        rows.append(row)
        if len(rows) >= limit_rows:
            break
    numeric: dict[str, list[float]] = {name: [] for name in fields}
    for row in rows:
        for name in fields:
            value = str(row.get(name) or "").strip()
            if not value:
                continue
            try:
                numeric[name].append(float(value))
            except ValueError:
                pass
    numeric = {
        name: values for name, values in numeric.items()
        if values and len(values) == sum(bool(str(r.get(name) or "").strip()) for r in rows)
    }
    stats = {
        name: {
            "sum": round(sum(values), 6), "min": min(values), "max": max(values),
            "mean": round(sum(values) / len(values), 6), "count": len(values),
        }
        for name, values in numeric.items()
    }
    negatives = []
    for line_no, row in enumerate(rows, 2):
        if any(float(str(row.get(name) or "0")) < 0 for name in numeric):
            negatives.append({"line": line_no, **{k: row.get(k) for k in fields}})
        if len(negatives) >= 20:
            break
    report: dict[str, Any] = {
        "path": str(path), "columns": fields, "rows": len(rows), "numeric": stats,
        "negative_rows": negatives, "truncated": len(rows) >= limit_rows,
    }
    if group_by:
        if group_by not in fields:
            raise ValueError("group_by 不在 CSV 列中：" + "、".join(fields))
        groups: dict[str, dict[str, float]] = {}
        for row in rows:
            key = str(row.get(group_by) or "")
            bucket = groups.setdefault(key, {name: 0.0 for name in numeric})
            for name in numeric:
                try:
                    bucket[name] += float(str(row.get(name) or "0"))
                except ValueError:
                    pass
        report["group_by"] = group_by
        report["groups"] = {key: {name: round(value, 6) for name, value in sums.items()}
                            for key, sums in list(groups.items())[:200]}
    return report


def _run_local(name: str, args: dict[str, Any]) -> tuple[bool, str]:
    """同步执行一个本地动作。**只能**在 to_thread 里调用。

    返回 (是否成功, 给模型看的文本)。
    异常一律转成失败结果 —— 工具失败是业务结果，不是程序崩溃。
    """
    from .modes.system import desktop_ops as D

    try:
        if name == "team.decide":
            # 正常的调用在 _exec_local 里带着会话上下文拦下了；
            # 走到这儿说明没有上下文 —— 不能猜一个空间写进去。
            return False, ("team.decide 只能在主对话里调用（当前调用没有会话上下文）。"
                           "员工要改方向请把请示写进汇报。")
        if name == "screenshot":
            region = (args.get("region") or "").strip()
            reg = None
            if region:
                try:
                    reg = tuple(int(x) for x in region.replace("，", ",").split(",")[:4])  # type: ignore[assignment]
                    if len(reg) != 4:
                        reg = None
                except (TypeError, ValueError):
                    reg = None
            r = D.screenshot(region=reg)
        elif name == "list_dir":
            # limit 夹在 1~500：模型可能传 0 或传 10 万。
            # 0 会让结果为空（模型以为自己看到的是空目录），
            # 10 万会把整个 C 盘读一遍 —— 两个都得在入口挡住。
            try:
                lim = max(1, min(int(args.get("limit") or 60), 500))
            except (TypeError, ValueError):
                lim = 60
            r = D.list_dir(path=(args.get("path") or "").strip(), limit=lim)
        elif name == "read_text_file":
            try:
                lines = max(1, min(5000, int(args.get("lines") or 60)))
            except (TypeError, ValueError):
                lines = 60
            r = D.read_text_file(path=(args.get("path") or "").strip(), lines=lines)
        elif name == "data.csv_summary":
            return _csv_summary(args)
        elif name == "find_files":
            r = D.find_files(
                root=(args.get("root") or "").strip(),
                pattern=(args.get("pattern") or "").strip() or "*",
            )
        elif name == "open_app":
            r = D.open_app(target=(args.get("target") or "").strip())
        elif name == "system_info":
            r = D.system_info()
        elif name == "list_processes":
            r = D.list_processes(top=int(args.get("top") or 10))
        elif name in {"research.search_papers", "research.fetch_page"}:
            from . import research

            if name == "research.search_papers":
                ok, text = research.search_papers(str(args.get("query") or ""), args.get("count") or 5)
            else:
                ok, text = research.fetch_page(str(args.get("url") or ""))
            return ok, text
        elif name == "make_dir":
            r = D.make_dir(path=(args.get("path") or "").strip())
        elif name == "write_file":
            wpath = (args.get("path") or "").strip()
            append = bool(args.get("append"))
            if not append:
                try:
                    target = D.get_gate().screen_write_path(wpath)
                except Exception:  # noqa: BLE001 - 交给 write_text_file 报闸门拒绝
                    target = None
                if target is not None and target.exists():
                    return False, (f"{target} 已经存在。覆盖会丢掉原内容，"
                                   "请先问用户是否覆盖，或者换个文件名 / 用 append 追加。")
            r = D.write_text_file(path=wpath,
                                  content=str(args.get("content") or ""),
                                  append=append)
        elif name == "move_path":
            r = D.move_path(
                src=(args.get("src") or "").strip(),
                dst=(args.get("dst") or "").strip(),
                overwrite=bool(args.get("overwrite")),
            )
        elif name == "list_recycle":
            r = D.list_recycle()
        elif name == "restore_recycle":
            r = D.restore_recycle(name=(args.get("name") or "").strip())
        elif name == "delete_path":
            r = D.delete_path(path=(args.get("path") or "").strip(),
                              recursive=bool(args.get("recursive")))
        elif name == "close_app":
            r = D.close_app(target=(args.get("target") or "").strip())
        # ---- 电脑操控：全部转给 gui_ops，复用同一份实现 ----
        elif name in _GUI_TO_ACTION:
            # >> 相对层级要对 <<
            # 本文件在 wda/，gui_ops 在 wda/modes/system/ ——
            # 所以是 `..modes.system`（上跳一层到 wda，再往下）。
            # 写成一层的 `.modes.system` 会报
            # 「attempted relative import beyond top-level package」，
            # 而这行在 try 里，表现只是「这个工具一直失败」。
            from .modes.system import gui_ops

            fn_name = _GUI_TO_ACTION[name]
            fn = getattr(gui_ops, fn_name, None)
            if fn is None:
                return False, f"电脑操控能力不可用（缺 {fn_name}）。"
            # 参数名要从 schema 的说法换成函数签名的说法
            pmap = _GUI_PARAM_MAP.get(name, {})
            call_args = {pmap.get(k, k): v for k, v in args.items() if v is not None}
            # 直接调 gui_ops 的函数，绕开 desktop_ops 的参数归一化 ——
            # 这里参数名已经由 JSON schema 约束过了，不需要再收敛一次。
            r = fn(**call_args)
        else:
            return False, f"没有名为 {name} 的本地工具。"
    except Exception as exc:  # noqa: BLE001
        # >> 这里必须留痕 <<
        # 静默 return 会让「工具永远失败」变成一个查不到原因的灵异事件。
        log.warning("本地工具 %s 执行出错：%s", name, exc)
        return False, f"{name} 执行出错：{exc}"

    return bool(getattr(r, "ok", True)), (r.as_message() if hasattr(r, "as_message") else str(r))


#: 工具名 -> 安全闸门里的动作名。
#: 两套名字不一致，映射只能有一份；映射漏一个，那个工具就绕过确认。
#:
#: >> write_file 故意不在表里 <<
#: 它自己的实现已经拒绝覆盖（只新建/追加）。再映射到 fs.write 只会
#: 让「这个文件已存在」变成一句「需要确认，但没有确认入口」——
#: 拒绝是对的，但拒绝完没路可走。能力缺口不该由闸门来兜。
_TOOL_SECURITY_ACTION = {
    "delete_path": "fs.delete",
    "close_app": "app.close",
    "open_app": "app.open",
    "restore_recycle": "recycle.restore",
    "move_path": "fs.move",
    "make_dir": "fs.mkdir",
}

#: 这些动作能由系统模式在用户确认后真正执行（动作名和参数都对得上）。
#: 其余高危工具即使挂起也没有执行入口，只能拒绝 —— 不能造一个
#: 「确认了却执行不了」的死胡同。
_CONFIRMABLE_VIA_SYSTEM = frozenset({"app.close", "fs.delete", "app.open"})


def _security_refusal(name: str, args: dict[str, Any],
                      context: dict[str, Any] | None) -> str:
    """返回拒绝理由；空串表示可以执行。

    >> 为什么要在这里做 <<
    工具层的注释一直写着「高危动作仍走安全闸门」，但实现里**没有**。
    模型通过原生 function calling 调 ``delete_path`` / ``close_app``
    就直接执行了 —— 界面上看不到确认、审计里没有记录。
    这类「文档说了、代码没做」的缺口比不写更危险：读代码的人会以为已经拦住。

    子任务（session 里带 ``:subagent:``）**不挂起**：
    它的会话没有人能看见，挂起等于制造一个永远等不到回答的确认。
    这种情况直接拒绝，让父任务如实转述「需要你确认」。
    """
    action = _TOOL_SECURITY_ACTION.get(name)
    if not action:
        return ""
    try:
        from .security import BlockedError, Risk, get_gate

        gate = get_gate()
        risk = gate.classify(action, dict(args or {}))
        if risk is Risk.BLOCKED:
            return "该操作被安全策略拒绝，不能执行。"
        if risk is not Risk.HIGH:
            return ""
        ctx = context or {}
        session_key = str(ctx.get("session_key") or "")
        if not session_key or ":subagent:" in session_key:
            return ("这个操作不可逆，子任务无权自行执行。"
                    "请把要做的事和影响告诉用户，由用户在主对话里确认。")
        if action not in _CONFIRMABLE_VIA_SYSTEM:
            return "这个操作不可逆，当前工具通道没有对应的确认流程，已拒绝执行。"
        try:
            pending = gate.require_confirm(
                session_key, action, dict(args or {}),
                description=f"模型请求执行 {action}",
                operation_id=str(ctx.get("operation_id") or ""),
                employee_id=str(ctx.get("employee_id") or ""),
            )
        except BlockedError as exc:
            return str(exc)
        return ("已经挂起等你确认，还**没有**执行。"
                "请把下面这段原样告诉用户，让他回复「确认执行」或「取消」：\n"
                + pending.prompt())
    except Exception as exc:  # noqa: BLE001
        log.warning("工具 %s 的安全判定失败，已拒绝：%s", name, exc, exc_info=True)
        return f"安全判定失败，已拒绝执行：{exc}"


def _team_decide(args: dict[str, Any], ctx: dict[str, Any]) -> tuple[bool, str]:
    """主管拍板：把方向写进当前空间的团队白板（approved）。

    为什么单独做成工具：共享上下文里「已批准决策」这一段，
    以前只有人工接口能写。结果就是模型嘴上说「按这个口径来」，
    白板上却没有这条，下一轮派活的员工各按各的理解做。
    方向必须落成一条可追溯、能覆盖、能读到的记录。
    """
    from .identity import effective_uid
    from .memory.bus import AUDIENCE_ALL, AUDIENCE_SUPERVISOR, STATUS_APPROVED, get_bus
    from .spaces import get_spaces

    session_key = str((ctx or {}).get("session_key") or "").strip()
    # 板块子会话是 ``<通道>:sub:<板块>:<批次>``，散装子任务是 ``:subagent:``。
    # 两种都不是主对话，不能拍板。
    if (not session_key or ":subagent:" in session_key or ":sub:" in session_key
            or (ctx or {}).get("employee_id")):
        return False, ("只有主对话（主管）能拍板写团队决策；"
                       "执行者请把「建议改方向」写进汇报或提问，由主管决定。")
    decision = str((args or {}).get("decision") or "").strip()
    if not decision:
        return False, "没写要定什么（decision 是空的）。"
    raw_boards = (args or {}).get("for_boards") or []
    if isinstance(raw_boards, str):
        raw_boards = [raw_boards]
    if not isinstance(raw_boards, list):
        return False, "for_boards 要是数组（板块 id），不填就是全部执行者都能看到。"
    boards = [str(x).strip() for x in raw_boards if str(x).strip()]
    try:
        from .device_skills import DOMAIN_IDS
    except Exception:  # noqa: BLE001
        DOMAIN_IDS = frozenset()  # type: ignore[assignment]
    unknown = [b for b in boards
               if b not in DOMAIN_IDS and b not in {AUDIENCE_ALL, AUDIENCE_SUPERVISOR}]
    if unknown:
        return False, ("这些板块不存在，没有替你猜：" + "、".join(unknown[:6])
                       + "。先 domain.list 看板块 id，或留空表示所有执行者。")
    audience = boards or [AUDIENCE_ALL]
    sender = session_key.split(":", 1)[1] if ":" in session_key else session_key
    uid = effective_uid(sender)
    spaces = get_spaces()
    # 用调用方所在的空间，别把项目 A 的决策写进默认空间。
    space = spaces.resolve(uid, str((ctx or {}).get("space_id") or ""))
    bus = get_bus(space.slug, spaces.dir(space.slug))
    key = str((args or {}).get("key") or "").strip()[:200]
    why = str((args or {}).get("why") or "").strip()[:500]
    bus.post(
        "decision", decision, key=key or f"决策:{decision[:40]}",
        value=decision, by="主管", evidence=why or "主管拍板",
        status=STATUS_APPROVED, approved_by="主管", audience=audience,
    )
    who = "全部执行者" if AUDIENCE_ALL in audience else "、".join(audience)
    return True, (f"已写进团队决策（{space.slug}）：{decision[:160]}"
                  f"\n可见范围：{who}。下一次按 approved 档派活时带给对应执行者；"
                  "要改就再用 team.decide 写同一个 key，旧决策会被覆盖。")


def _knowledge_search(args: dict[str, Any], ctx: dict[str, Any]) -> tuple[bool, str]:
    from .identity import effective_uid
    from .knowledge import get_index
    from .spaces import get_spaces

    query = str((args or {}).get("query") or "").strip()[:500]
    if not query:
        return False, "没有检索词，请先说要查资料库里的什么内容。"
    try:
        limit = max(1, min(int((args or {}).get("limit") or 5), 20))
    except (TypeError, ValueError):
        limit = 5
    session_key = str((ctx or {}).get("session_key") or "")
    sender = session_key.split(":", 1)[1] if ":" in session_key else session_key
    uid = effective_uid(str((ctx or {}).get("uid") or sender or "me"))
    spaces = get_spaces()
    space = spaces.resolve(uid, str((ctx or {}).get("space_id") or ""))
    index = get_index(space.slug, spaces.dir(space.slug))
    if not index.status().get("ready"):
        return False, "当前空间还没有知识索引，请先在资料库点「刷新索引」。"
    rows = index.search(query, limit=limit)
    if not rows:
        return True, f"当前空间「{space.title}」的资料索引里没有找到「{query}」。"
    blocks = [f"当前空间：{space.title}；检索：{query}；命中 {len(rows)} 条。"]
    used = sum(len(block) for block in blocks)
    for row in rows:
        source = row.get("source") or {}
        block = (f"\n来源：{source.get('rel') or source.get('name') or '未知文件'}"
                 f"｜片段：{row.get('chunk_id') or ''}｜相关度：{row.get('score')}\n"
                 f"{row.get('text') or ''}")
        if used + len(block) > 8000:
            blocks.append("\n（其余结果因长度限制未展开）")
            break
        blocks.append(block)
        used += len(block)
    return True, "".join(blocks)


async def _exec_local(name: str, args: dict[str, Any], *, context: dict[str, Any] | None = None) -> tuple[bool, str]:
    """跑本地工具。委派工具走内核插件，其余动作进线程池。"""
    if name == "knowledge.search":
        try:
            return await asyncio.to_thread(_knowledge_search, dict(args or {}), dict(context or {}))
        except Exception as exc:
            log.warning("知识检索执行出错：%s", exc, exc_info=True)
            return False, f"知识检索失败：{type(exc).__name__}"
    if name == "team.decide":
        try:
            return await asyncio.to_thread(_team_decide, dict(args or {}), dict(context or {}))
        except Exception as exc:  # noqa: BLE001
            log.warning("team.decide 执行出错：%s", exc, exc_info=True)
            return False, f"team.decide 出错：{type(exc).__name__}: {exc}"
    if name in _DELEGATION_TOOL_SCHEMAS:
        try:
            from .kernel import get_kernel

            plugin = get_kernel().get("subagent")
            if plugin is None or name not in _delegation_tools():
                return False, f"当前运行时没有挂载 {name}。"
            call_args = dict(args or {})
            ctx = context or {}
            ok, out = await plugin.call(
                name,
                call_args,
                employee_id=str(ctx.get("employee_id") or ""),
                task_id=str(ctx.get("task_id") or ""),
                session_key=str(ctx.get("session_key") or ""),
                channel=str(ctx.get("channel") or "local"),
                operation_id=str(ctx.get("operation_id") or ""),
                space_id=str(ctx.get("space_id") or ""),
            )
            return bool(ok), str(out or "")
        except Exception as exc:  # noqa: BLE001
            log.warning("委派工具 %s 执行出错：%s", name, exc, exc_info=True)
            return False, f"{name} 执行出错：{exc}"
    if name in _forum_schemas():
        # 和委派那条一样走内核插件，并且**同样在安全闸门之前返回** ——
        # 聊天室不碰文件、不碰鼠标，闸门对它没有可查的东西；
        # 真要有动作是结论出来之后由 domain.dispatch 再过闸门。
        try:
            from .kernel import get_kernel

            plugin = get_kernel().get("forum")
            if plugin is None or name not in _forum_tools():
                return False, f"当前运行时没有挂载 {name}（聊天室插件没挂上或被关掉）。"
            ctx = context or {}
            ok, out = await plugin.call(
                name,
                dict(args or {}),
                employee_id=str(ctx.get("employee_id") or ""),
                task_id=str(ctx.get("task_id") or ""),
                session_key=str(ctx.get("session_key") or ""),
                channel=str(ctx.get("channel") or "local"),
                operation_id=str(ctx.get("operation_id") or ""),
            )
            return bool(ok), str(out or "")
        except Exception as exc:  # noqa: BLE001
            log.warning("聊天室工具 %s 执行出错：%s", name, exc, exc_info=True)
            return False, f"{name} 执行出错：{exc}"
    if name in _plugin_tool_index():
        # >> 工具域插件在安全闸门之前派发 <<
        # 它们不是桌面动作（闸门认的是 fs.*/cmd.* 那一套名字），
        # 参数怎么解释、缺什么怎么说，由插件自己负责 ——
        # toolkit 不认识每个插件的业务参数，硬在这加 if 就是第二份真相。
        try:
            plugin, _schema = _plugin_tool_index()[name]
            ok_plugin, text = await plugin.call(name, args or {})
            return bool(ok_plugin), (text or "(空结果)")
        except Exception as exc:  # noqa: BLE001
            log.warning("插件工具 %s 执行出错：%s", name, exc, exc_info=True)
            return False, f"{name} 执行出错：{exc}"
    refusal = _security_refusal(name, args, context)
    if refusal:
        log.info("工具 %s 被安全闸门拦下：%s", name, refusal.splitlines()[0][:80])
        return False, refusal    # >> 本地工具也得有超时 <<
    # 原来只有 MCP 那条路设了 TOOL_TIMEOUT，这里裸等：
    # 桌面动作是同步的系统调用（截图、枚举回收站、关程序），
    # 碰上一个不响的窗口就能把整轮对话钉死在这儿 —— 而且线程池里
    # 那个线程收不回来，攒几次界面就整体发木。
    # 超时不等于线程结束，所以日志必须写清「线程未回收」，
    # 否则下次排查会以为它已经干净退出了。
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_run_local, name, args), timeout=TOOL_TIMEOUT)
    except asyncio.TimeoutError:
        log.warning("本地工具 %s 超时（%s 秒），后台线程仍在等系统返回",
                    name, TOOL_TIMEOUT)
        return False, (f"{name} 超过 {int(TOOL_TIMEOUT)} 秒没返回，已放弃这一步。"
                       "一般是它等的那个窗口/程序卡住了 —— "
                       "先看屏幕上有没有需要点的对话框，再决定要不要重试。")


# ---------------------------------------------------------------- MCP 工具


async def _exec_mcp(qualified: str, args: dict[str, Any]) -> tuple[bool, str]:
    """跑一个 MCP 工具。

    超时必须有：server 是第三方进程，卡住不能拖死整轮对话。
    """
    from .mcp import get_manager

    clean = {k: v for k, v in (args or {}).items() if not str(k).startswith("_")}
    try:
        ok, text = await asyncio.wait_for(
            get_manager().call(qualified, clean), timeout=TOOL_TIMEOUT)
    except asyncio.TimeoutError:
        log.warning("MCP 工具 %s 超时（%s 秒）", qualified, TOOL_TIMEOUT)
        return False, f"{qualified} 超时（超过 {int(TOOL_TIMEOUT)} 秒），已放弃。"
    except Exception as exc:  # noqa: BLE001
        log.warning("MCP 工具 %s 出错：%s", qualified, exc)
        return False, f"{qualified} 出错：{exc}"
    return bool(ok), (text or "(空结果)")


# ---------------------------------------------------------------- 组装


def _employee_tool_policy(employee_id: str) -> tuple[str, set[str] | None, set[str] | None]:
    """解析数字员工的工具权限。

    权限按岗位给默认集合，设备 Skill 目前只负责知识和资料，不会凭安装
    一个 Skill 就获得真实控制权限。后续接入厂商 SDK / ROS / MCP 时，
    可把明确授权的 MCP 全名写入员工配置的 ``mcp_tools``，仍然经过同一闸门。
    """
    eid = str(employee_id or "").strip()
    if not eid:
        return "普通对话", None, None
    try:
        from .device_skills import employee_context

        employee = employee_context(eid)
    except Exception as exc:  # noqa: BLE001
        log.warning("数字员工权限读取失败，按最小权限处理：%s", exc)
        return "未知员工", set(), set()
    if not employee:
        return "未知员工", set(), set()

    policy = str(employee.get("tool_policy") or "command").strip().lower()
    all_local = ({name for name, _, _, _ in _LOCAL_SPECS} | _delegation_tools()
                 | _forum_tools() | set(_plugin_tool_index()))
    #: 工具域插件报的名（绘图、邮箱……）。和委派、聊天室发给同一批岗位：
    #: 拿不到的岗位本来也不该看见 —— ``local_schemas`` 之后会按这张表过滤。
    plugin_tools = set(_plugin_tool_index())
    # >> 员工管理不给任何岗位 <<
    # 子任务如果能调 ``staff.set_tools``，就能把自己从只读升级成桌面操作 ——
    # 这叫提权，提示词拦不住，必须在这里拿掉。
    # 主对话那一路 employee_id 为空，走 ``return "普通对话", None, None``，
    # 不经过这张表，所以它仍然看得到 staff.*。
    plugin_tools = {t for t in plugin_tools
                    if not t.startswith(("staff.", "self."))}
    #: 委派工具只给「会拆活」的岗位。桌面操作和纯命令岗位不给，
    #: 否则一个只能看系统的岗位能靠子 Agent 绕回去干别的。
    #: ``domain.*`` 是委派的那一套（换成按板块寻址），漏进这张表就等于
    #: 新工具谁都调不到 —— 清单里有、调用时报「没挂载」，最难查的那种。
    delegation = _delegation_tools() & {
        "subagent.run", "research.multi",
        "domain.dispatch", "domain.rework", "domain.list",
    }
    #: 聊天室和委派同一批岗位：会规划的才知道要比较几种方案。
    #: 桌面操作员/快捷调度不给 —— 它们拿到 forum.start 只会把讨论
    #: 变成一段没人能落地的文本，还要多花几份钱。
    forum = _forum_tools() & {
        "forum.start", "forum.list", "forum.status", "forum.revote",
    }
    groups = {
        "coding": {
            "read_text_file", "data.csv_summary", "list_dir", "find_files", "system_info",
            "list_processes", "make_dir", "write_file", "move_path",
        } | delegation | forum | plugin_tools,
        "desktop": {
            "screenshot", "list_windows", "focus_window", "list_controls",
            "click_control", "type_text", "press_keys", "click_at",
            "scroll_screen", "drag_to", "open_app", "system_info",
            "list_processes", "close_app",
        },
        "office": {
            "screenshot", "list_dir", "read_text_file", "data.csv_summary", "find_files",
            "make_dir", "write_file", "move_path", "system_info",
        } | delegation | forum | plugin_tools,
        "skills": {"read_text_file", "data.csv_summary", "list_dir", "find_files", "system_info",
                   "research.search_papers", "research.fetch_page", "knowledge.search"}
                  | delegation | forum | plugin_tools,
        "command": {"system_info", "list_processes"},
    }
    allowed_local = groups.get(policy, groups["command"]) & all_local
    raw_mcp = employee.get("mcp_tools")
    # 数字员工默认不继承全部 MCP；只有员工配置里明确列出的全名才开放。
    # 否则「岗位过滤了本地工具」却把第三方工具全放进来，权限边界是假的。
    allowed_mcp = {
        str(x).strip() for x in (raw_mcp if isinstance(raw_mcp, list) else [])
        if str(x).strip()
    }
    return str(employee.get("name") or eid), allowed_local, allowed_mcp


def _mcp_wanted(employee_id: str, allowed_mcp: set[str] | None,
                want_mcp: bool | None) -> tuple[bool, str]:
    """这一次对话要不要**为了列工具而去起 MCP 子进程**。返回 ``(起不起, 原因)``。

    >> 为什么默认是「不起」 <<
    用户的要求记在 ``config.py`` 里：「在我明确没有要求 MCP 的情况下，
    他尽量不要开启 MCP」。原来这条只管得住启动和代码模式：
    ``mcp.auto_load`` 与 ``probe_on_start`` 都是 false，但对话主链路走
    ``build_toolbox``，它把 ``want_mcp`` 硬编码成 True，且三个调用点
    （``app.py`` 两处、``plugins/loop.py`` 一处）没有一个传过 False。
    结果每句话都给每个 enabled 的 server 起一次 ``list_tools``：
    npx 冷启动实测 10~20 秒，还顺带往 prompt 里塞四十多个工具 schema。
    「打个招呼也要等半天」就是这么来的。

    起进程的正当来源只有三个，按优先级：
    1. 调用方显式表态（``want_mcp=True/False``）—— 代码模式与子任务用；
    2. 这个岗位在自己的配置里点名要了某些 MCP 工具 —— 授权即需求；
    3. ``mcp.auto_load: true`` —— 老手主动打开的全量模式。

    都不满足时**不拦路**：工具清单仍从盘上缓存读（见 ``mcp.catalog``），
    模型照旧知道有哪些工具，真调用到某一个才懒连接起进程。
    这样「默认不开」不会变成「默认不能用」。
    """
    if want_mcp is not None:
        return (bool(want_mcp), "" if want_mcp else "调用方明确要求不开")
    if os.environ.get("WDA_SELFTEST"):
        # 自测跑的是假模型：真起子进程会挂住整套测试，还留下没人回收的进程。
        return False, "自测环境不拉外部进程"
    if allowed_mcp:
        return True, f"岗位授权了 {len(allowed_mcp)} 个 MCP 工具"
    if employee_id:
        # 有岗位但没授权任何 MCP：按最小权限，不因为「全局开着」就顺带起进程。
        return False, "该岗位未授权 MCP 工具"
    try:
        from .config import get_config

        if bool(getattr(get_config().mcp, "auto_load", False)):
            return True, "配置里 mcp.auto_load 已打开"
    except Exception as exc:  # noqa: BLE001
        # 读不出配置时按「不开」处理：多起十个进程比少起一个更糟。
        log.debug("读取 mcp.auto_load 失败，按不开启处理：%s", exc)
    return False, "用户没点名要 MCP，本次不为列工具起进程"


_MCP_TOOL_REFERENCE = re.compile(r"(?<![A-Za-z0-9_-])mcp__([\w-]+?)__([A-Za-z0-9_-]+)", re.I)
_MCP_CALL_PREFIX = re.compile(r"(?:用|调用|使用|通过|运行|执行|invoke|call|use)\s*(?:MCP\s*)?(?:工具\s*)?[`\"']?\s*$", re.I)
_MCP_CALL_NEGATED = re.compile(r"(?:(?:不要|别|禁止|无需|不必|do not|don't)\s*(?:直接\s*)?(?:用|调用|使用|通过|运行|执行|invoke|call|use)|不用)\s*(?:MCP\s*)?(?:工具\s*)?[`\"']?\s*$", re.I)


def requested_mcp_servers(text: str) -> frozenset[str]:
    """只识别带调用动词的工具引用，不把协议问答或否定指令当成连接请求。"""
    text = text or ""
    result = set()
    for match in _MCP_TOOL_REFERENCE.finditer(text):
        prefix = text[max(0, match.start() - 48):match.start()]
        if _MCP_CALL_PREFIX.search(prefix) and not _MCP_CALL_NEGATED.search(prefix):
            result.add(match[1])
    return frozenset(result)


async def build_toolbox(
    *, want_mcp: bool | None = None, employee_id: str = "",
    allowlist: set[str] | None = None, requested_servers: frozenset[str] = frozenset(),
) -> ToolBox:
    """准备一次对话的工具箱。

    刻意做成「每次现查」而不是缓存：MCP server 的启停是用户行为，
    缓存下来的清单一旦过期，报错会指向一个模型「明明见过」的工具，
    排查成本极高。多花几十毫秒换确定性，值得。
    （这里缓存的是**岗位与权限**，MCP 工具清单走盘上的清单缓存，两回事。）

    传入数字员工 ID 时按岗位过滤本地工具和已发现 MCP；不传则保持
    普通聊天的完整能力。岗位过滤发生在清单和执行两处。

    ``allowlist`` 是子任务自带的「这次只用这几个」，与岗位权限取交集：
    模型可以在 tasks 里写明它想用哪些工具，但**不能凭此扩权**。

    ``want_mcp`` 三态：``None`` 按 ``_mcp_wanted`` 自动判定（默认不为列
    工具起进程）；``True`` 强制起；``False`` 强制不起。
    """
    policy_name, allowed_local, allowed_mcp = _employee_tool_policy(employee_id)
    if allowlist is not None:
        narrowed = {str(name).strip() for name in allowlist if str(name).strip()}
        # 交集：岗位权限是上限，子任务白名单只能在上限内收窄。
        # 普通对话（岗位为 None）时直接以白名单为准。
        allowed_local = narrowed if allowed_local is None else (allowed_local & narrowed)
        allowed_mcp = narrowed if allowed_mcp is None else (allowed_mcp & narrowed)
    all_local = local_schemas()
    if allowed_local is not None:
        all_local = [
            schema for schema in all_local
            if (schema.get("function", schema) or {}).get("name") in allowed_local
        ]
    # --- 边界策略（配置里 ``slots.sandbox`` 挑的那个）
    # >> 这一段是补上的 <<
    # ``SandboxPlugin.filter_tools`` 写出来之后**没有任何调用点**，
    # 于是「只读模式」只在文档和配置示例里存在：用户以为演示机上改不了文件，
    # 其实一个都没挡。安全类的空壳比功能类的空壳更坏 ——
    # 它让人以为有一道墙。
    # 现在清单在这里收窄（模型看不见就不会试），派发处再兜一次（见 ToolBox.allows）。
    boundary = None
    try:
        from .kernel import get_kernel

        boundary = get_kernel().get("sandbox")
    except Exception as exc:  # noqa: BLE001
        # 内核没装好（脚本、单测）时按「无边界」继续，但要留痕：
        # 不留痕的表现是「设了只读却什么都干得了」，谁也说不清从哪层丢的。
        log.warning("读不到边界策略，这一轮按「不额外限制」处理：%s", exc)
    if boundary is not None:
        before = len(all_local)
        try:
            all_local = boundary.filter_tools(all_local)
        except Exception as exc:  # noqa: BLE001
            log.warning("边界策略过滤清单失败，本轮不额外限制：%s", exc)
            boundary = None
        if boundary is not None and before != len(all_local):
            log.info("边界策略「%s」本轮挡掉 %d 个工具",
                     getattr(boundary, "name", "?"), before - len(all_local))
    box = ToolBox(
        local=all_local,
        allowed_local=allowed_local,
        allowed_mcp=allowed_mcp,
        allowed_tools=allowlist,
        boundary=boundary,
    )
    if employee_id:
        box.note = f"当前岗位「{policy_name}」只开放已授权的岗位工具。"
    # 边界策略要**说给模型听**：清单被收窄过却不说明，模型会以为
    # 「这台机器上没有这些能力」，然后回答用户「做不到」——
    # 而真实原因是用户自己选了只读，换个设置就有。
    if boundary is not None:
        try:
            _nb = str(boundary.note() or "").strip()
        except Exception as exc:  # noqa: BLE001
            log.warning("边界策略的说明读不出来：%s", exc)
            _nb = ""
        if _nb:
            box.note = (box.note + " " if box.note else "") + f"本机边界策略：{_nb}"
    if allowlist is not None:
        note = "本次子任务只允许使用：{}。".format(
            "、".join(sorted(allowlist)) or "（无可调用工具）"
        )
        box.note = (box.note + " " if box.note else "") + note

    spawn, why = _mcp_wanted(employee_id, allowed_mcp, want_mcp)
    # 普通对话明确点名时只发现指定且已启用的服务，不扩大岗位权限。
    named = requested_servers if want_mcp is None and not employee_id and not os.environ.get('WDA_SELFTEST') else frozenset()
    if not spawn and not named:
        log.debug("本次不起 MCP 进程：%s", why)

    # 真去拉 MCP 子进程要几十秒，不能阻塞事件循环。
    def _load():
        from .mcp import get_manager

        mgr = get_manager()
        names = [c.name for c in mgr.active()]
        tools, notes, from_cache = [], [], 0
        for n in names:
            if spawn or n in named:
                found, err = asyncio.run(mgr.catalog(n))
            else:
                # 不起进程也要有清单：模型得知道工具存在，
                # 否则它只会说「我没有浏览器工具」，而进程本来能懒连接起来。
                found, err = mgr.cached(n), ""
                if not found:
                    err = "离线清单里还没有它"
                if found:
                    from_cache += 1
            if err:
                notes.append(f"{n}：{err}")
            else:
                tools.extend(found)
        return tools, notes, from_cache

    try:
        tools, notes, from_cache = await asyncio.to_thread(_load)
        if box.allowed_mcp is None:
            box.mcp = tools
        else:
            box.mcp = [t for t in tools if t.qualified_name in box.allowed_mcp]
            hidden = len(tools) - len(box.mcp)
            if hidden:
                notes.append(f"岗位权限隐藏 {hidden} 个未授权 MCP 工具")
        if from_cache and not spawn:
            notes.append(f"{from_cache} 个 MCP server 的工具来自离线清单，"
                         "真正调用时才会起进程")
        if notes:
            box.note = (box.note + " " if box.note else "") + "部分 MCP server 没连上或被岗位限制 —— " + "；".join(notes)
    except Exception as exc:  # noqa: BLE001
        log.warning("准备 MCP 工具失败（不影响本地能力）：%s", exc)
        box.note = f"MCP 没就绪：{exc}"

    return box


def tools_prompt(box: ToolBox) -> str:
    """给系统提示词用的工具说明段。

    >> 这里原来只列了 MCP，而且只给「每个 server 几个工具」<<
    用户原话（2026-10-15）：「让它在桌面上创建文件夹也做不到，
    操控我的电脑打开浏览器、输入一些网址也做不到。」

    查下来根因就在这个函数：**它从头到尾没提过本地工具**。
    提示词里写着「你可以调用这些工具」，然后只列出 MCP 的数量，
    接着话锋一转讲「用工具的原则」——
    模型据此以为本地那15 个能力**不存在**，
    于是要么答「做不到」，要么去拼 `cmd.run`（要弹确认框）。

    这就是为什么「能力明明在代码里，用户却用不了」：
    **能力要能被模型看见才算存在。**

    所以现在把本地工具**逐个列出来**（名字 + 人话说明）。
    不是罗列 schema 全文 —— 那个占上下文且没人读，
    只给「能干什么」和「什么时候用」。
    """
    if box.empty:
        return ""
    lines = ["## 你可以调用这些工具", "",
             "需要知道「屏幕上是什么」「文件夹里有什么」这类**你看不到的事实**时，"
             "直接调工具，不要猜。工具返回的是真实结果，比你的推测可靠。", ""]

    # ---- 本地工具：逐个列，这是最要紧的一段
    if box.local:
        lines.append(f"### 直接操作这台电脑（{len(box.local)} 个，不用问用户）")
        lines.append("")
        for s in box.local:
            fn = s.get("function", s) or {}
            name = str(fn.get("name") or "?")
            # 只取说明的**第一句** —— schema 里的完整描述是给模型
            # 试参数时看的，全抄进系统提示词会白占上下文。
            desc = str(fn.get("description") or "").strip()
            short = desc.split("。")[0] or desc[:24]
            lines.append(f"- `{name}` —— {short}")
        lines.append("")

    n_mcp = len(box.mcp)
    if n_mcp:
        by_server: dict[str, int] = {}
        for t in box.mcp:
            by_server[t.server] = by_server.get(t.server, 0) + 1
        lines.append(f"### MCP 工具 {n_mcp} 个（名字形如 `mcp__服务器__工具`）")
        for s, c in sorted(by_server.items()):
            lines.append(f"- {s}：{c} 个")
        lines.append("")

    if box.note:
        lines.append(f"注意：{box.note}")
        lines.append("")

    lines.append("用工具的原则：")
    lines.append("- **有对应工具就直接调，不要说自己做不到**，也不要绕道拼命令")
    lines.append("- 能自己查到的，不要问用户")
    lines.append("- 一次问清楚，别连着调五六个工具")
    lines.append("- 工具失败就把失败原因告诉用户，不要假装成功")
    return "\n".join(lines)


#: 工具名 -> 人话动词短语。
#:
#: 为什么必须这么写：模型调的是 `app.open`，但用户读到的是界面。
#: 直接把 `app.open {"target":"chrome"}` 甩给用户看，
#: 等于让他读内部实现 —— 那不是「看得见执行过程」，
#: 是「看得见代码」。看得见的意思是看得懂。
_VERBS: dict[str, str] = {
    "screenshot": "截屏",
    "list_dir": "看目录",
    "read_text_file": "读文件",
    "data.csv_summary": "汇总 CSV",
    "find_files": "找文件",
    "open_app": "打开",
    "system_info": "看电脑状态",
    "list_processes": "看进程",
    "research.search_papers": "检索论文",
    "research.fetch_page": "读取公开网页",
    "knowledge.search": "检索资料库",
    "list_windows": "看窗口",
    "focus_window": "切窗口",
    "list_controls": "看窗口里的控件",
    "click_control": "点击",
    "type_text": "输入文字",
    "press_keys": "按键",
    "click_at": "点击坐标",
    "scroll_screen": "滚动屏幕",
    # 委派类：不写进词表就会落到「用 xxx 查一下」那句兜底 ——
    # 派活是要花钱、花几分钟的动作，界面却说得像在查资料，
    # 用户看不出这轮到底在等什么。
    "domain.dispatch": "派活给板块",
    "team.decide": "拍板并记下方向",
    "domain.rework": "让板块返工",
    "domain.audit": "逐板块事后复审",
    "domain.list": "看板块清单",
    "subagent.run": "派子任务",
    "research.multi": "多路调研",
    # 聊天室：讨论是要花几份钱、等几十秒的动作，
    # 没有词表就显示成「用 forum.start 查一下」，用户以为在查资料。
    "forum.start": "开聊天室讨论",
    "forum.list": "看能请谁讨论",
    "forum.status": "回看讨论",
    "forum.revote": "带新约束重投",
}

#: 哪些参数的「值」值得摆到界面上
_ARG_SHOW: dict[str, tuple[str, ...]] = {
    "screenshot": ("region",),
    "list_dir": ("path",),
    "read_text_file": ("path",),
    "data.csv_summary": ("path", "group_by"),
    "find_files": ("pattern", "root"),
    "open_app": ("target",),
    "research.search_papers": ("query",),
    "research.fetch_page": ("url",),
    "knowledge.search": ("query",),
    "focus_window": ("title", "window"),
    "list_controls": ("window", "title"),
    "click_control": ("name", "control"),
    "type_text": ("text",),
    "press_keys": ("keys",),
    "click_at": ("x", "y"),
    "scroll_screen": ("direction",),
    "forum.status": ("room_id",),
    "forum.revote": ("room_id",),
}


def _tool_label(name: str, args: dict[str, Any]) -> str:
    """把一次工具调用翻成一句人话：「打开 Edge」。"""
    short = name.split("__")[-1] if name.startswith("mcp__") else name
    verb = _VERBS.get(short)
    if verb is None:
        # MCP 工具没有词表，退回「用 xxx 工具」
        return f"用 {short} 查一下"
    keys = _ARG_SHOW.get(short, ())
    if short == "click_at":
        return f"{verb} {args.get('x')},{args.get('y')}"
    if short == "domain.dispatch":
        # 板块是个数组，直接 str() 会变成一屏 JSON ——
        # 界面这一行只要说清「派给了哪几块」，细节在轨迹里看。
        names = [str(b.get("board") if isinstance(b, dict) else b).strip()
                 for b in (args.get("boards") or [])]
        return "派活给板块 " + ("、".join(n for n in names if n)[:60] or "（没写板块）")
    if short == "domain.rework":
        return f"让板块返工 {str(args.get('board') or '').strip()}"
    if short == "forum.start":
        # 议题 + 几位发言人。人数一定要显示出来：
        # 「6 位各自跑一遍」和「请了 2 位」花的钱差三倍，
        # 只显示议题用户看不出来这一轮要等多久。
        topic = str(args.get("topic") or "").strip()
        who = args.get("participants") or []
        tail = f"（{len(who)} 位）" if who else "（默认 6 位板块负责人）"
        return "开聊天室讨论 " + ((topic[:44] + "…") if len(topic) > 44 else (topic or "（没写议题）")) + tail
    for k in keys:
        v = args.get(k)
        if v not in (None, "", 0):
            s = str(v).strip()
            if len(s) > 40:
                s = s[:40] + "…"
            return f"{verb} {s}"
    return verb


def _tool_summary(name: str, args: dict, out: str, ok: bool) -> str:
    """一句话说清工具调完的结果。**不许把原始输出直接甩给用户。**"""
    if not ok:
        head = str(out or "").strip().splitlines()
        return ("失败：" + (head[0] if head else "没给出原因"))[:120]
    short = name.split("__")[-1] if name.startswith("mcp__") else name
    # 结果通常很长，界面上一行放不下；给个长度和开头就够了
    text = str(out or "").strip()
    first = text.splitlines()[0] if text else ""
    extra = f"（{len(text)} 字）" if len(text) > 60 else ""
    return (first[:60] + extra) if first else "完成"


def _written_artifact(path: str, *, append: bool, content: str) -> dict[str, Any]:
    """仅给已成功落盘的本地写入生成回执；不读取模型声称的路径。"""
    import hashlib

    from .collab import redact
    from .modes.system import desktop_ops
    from .security import BlockedError

    try:
        gate = desktop_ops.get_gate()
        target = gate.screen_read_path(str(gate.screen_write_path(path)))
        if not target.is_file():
            return {}
        receipt: dict[str, Any] = {"path": str(target), "bytes": target.stat().st_size,
                                   "operation": "append" if append else "write"}
        # 不把追加目标的原有内容或任意格式的文件传给审阅模型。
        if not append and target.suffix.lower() == ".json" and receipt["bytes"] <= 4096:
            with target.open("rb") as fh:
                raw = fh.read(4097)
            expected = content.encode("utf-8")
            if len(raw) <= 4096 and raw == expected:
                receipt["bytes"] = len(raw)
                receipt["verified"] = True
                receipt["sha256"] = hashlib.sha256(raw).hexdigest()
                receipt["json_valid"] = False
                try:
                    content = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeError):
                    pass
                else:
                    receipt["json_valid"] = True
                    receipt["json_preview"] = redact(json.dumps(content, ensure_ascii=False))
        return receipt
    except (OSError, ValueError, BlockedError):
        return {}


async def run_tool_loop(
    ai: Any,
    messages: list[Any],
    *,
    box: ToolBox,
    temperature: float = 0.7,
    on_progress: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    context: dict[str, Any] | None = None,
    sink: dict[str, Any] | None = None,
    max_rounds: int | None = None,
    max_tokens: int | None = None,
    receipts: list[dict[str, Any]] | None = None,
) -> tuple[str, list[str]]:
    """跑一轮「模型 ↔ 工具」的循环。

    返回 (最终文本, 工具调用记录)。

    >> on_progress 是给「看得见」这件事准备的<<
    以前这个循环是**全程静默**的：模型思考几十秒、调工具、
    拿结果再想一轮 —— 控制台上只有一行「正在思考…已用 55s」。
    用户不知道它到底在干什么，只能等。
    而一个会执行命令的 Agent 不交代它执行了什么，
    用户是不敢让它继续跑的。

    所以加了 progress 回调，每一步都往外报：
      ``{"kind": "thinking", "text": …}``      模型这一轮在想什么
      ``{"kind": "tool_start", …}``             准备调哪个工具、参数是什么
      ``{"kind": "tool_end", …}``               调完了、成功还是失败、多久
    回调是**可选的**：微信那条通道不需要，也就不该被它拖慢。

    为什么要循环而不是调一次就完：
    模型看到工具结果后经常会改主意（截图后发现不对 → 换个参数再截）。
    只跑一次等于把它按死在第一次猜测上。
    """
    schemas = box.schemas()
    trace: list[str] = []
    reasoning_parts: list[str] = []

    async def report(ev: dict[str, Any]) -> None:
        if on_progress is None:
            return
        try:
            await on_progress(ev)
        except Exception:  # noqa: BLE001
            # 汇报失败绝不能影响主流程 ——
            # 用户看不到进度只是体验差，任务做不完是功能坏。
            log.debug("progress 上报失败（忽略）：%s", ev.get("kind"), exc_info=True)

    def reasoning_pipe(round_no: int):
        """把流式思考转成**增量**事件。

        >> 为什么要增量 <<
        `on_reasoning` 每次推的是累计全文，而前端 `mergeSteps` 是把
        相邻 thinking 拼起来。直接推全文会让同一段思考重复 N 遍。
        这里记住上一次推过的长度，只发新增部分。
        非流式端点不会回调，最后再补一次完整内容（sent 为空才补）。
        """
        state = {"sent": ""}

        async def on_reason(full: str) -> None:
            now = str(full or "")
            prev = state["sent"]
            delta = now[len(prev):] if now.startswith(prev) else now
            state["sent"] = now
            if delta:
                await report({"kind": "thinking", "text": delta,
                              "round": round_no, "live": True})

        return state, on_reason

    def finish(reply_text: str, res: Any) -> tuple[str, list[str]]:
        if sink is not None:
            sink["reasoning"] = "\n\n".join(reasoning_parts)
        return _mark_truncated(reply_text, res), trace

    if box.empty:
        state, on_reason = reasoning_pipe(1)
        res = await ai.chat(messages, temperature=temperature, max_tokens=max_tokens,
                            on_reasoning=on_reason)
        full = getattr(res, "reasoning", "") or state["sent"] or ""
        if full:
            reasoning_parts.append(full)
        if full and not state["sent"]:
            await report({"kind": "thinking", "text": full})
        return finish(res.text, res)

    msgs = list(messages)
    text = ""
    rounds = max(1, int(max_rounds or MAX_ROUNDS))
    seen_calls: set[tuple[str, str]] = set()
    duplicate_streak = 0
    force_summary = False
    for rnd in range(rounds):
        state, on_reason = reasoning_pipe(rnd + 1)
        res = await ai.chat(msgs, temperature=temperature, tools=schemas,
                            max_tokens=max_tokens, on_reasoning=on_reason)
        text = res.text or ""

        # 模型的思考内容：流式时已经**边想边报**了；非流式才在这里补一次。
        full_reason = getattr(res, "reasoning", "") or state["sent"] or ""
        if full_reason:
            reasoning_parts.append(full_reason)
        if full_reason and not state["sent"]:
            await report({
                "kind": "thinking",
                "text": full_reason,
                "round": rnd + 1,
            })

        if not res.tool_calls:
            if _has_tool_call_markup(text):
                if rnd + 1 < rounds:
                    msgs.append({"role": "user", "content":
                                 "你刚才输出的是工具调用文本，不是可执行的工具结果。"
                                 "请直接给出最终文字总结；如果还需要工具，请使用原生 tool_calls。"})
                    continue
                force_summary = True
                break
            # >> 空回复不能原样丢给用户<<
            # 模型这一轮既没调工具、又说不出话（`text` 是空串）时，
            # 原来直接 `return text` —— 用户收到一条**空白消息**。
            # 看起来像「Agent 死了」，其实只是一次空转。
            #
            # 这种情况下**再给它一次机会**：把空回复明确指出来，
            # 让它重讲一次。它第二轮通常就正常了。
            if not text and rnd + 1 < rounds:
                log.info("模型空回复（第 %d 轮），让它重讲一次", rnd + 1)
                msgs.append({"role": "assistant", "content": "（这一轮没有输出内容）"})
                msgs.append({"role": "user", "content":
                             "你刚才没有输出任何内容，也没有调用工具。"
                             "请直接用文字回答用户，或调用合适的工具。"})
                continue
            return finish(
                text or "（这一轮没能说出内容，也没有执行任何操作。可以再说一次。）",
                res)

        # >> 模型没写 reasoning 时，拿它「动手前先说的话」当过程 <<
        # 上面这条栏的存在理由是让用户看见它在干什么。可一旦配置里换成
        # 不产 reasoning_content 的模型（例如 deepseek 的非推理档），
        # full_reason 永远是空，思考区就只剩一个标题 ——
        # 不是管道坏了，是这个模型本来就没有那条流。
        # 而它在调用工具之前那段文字本身就是计划，用它兜住：
        # 不多花一次调用、不假造内容，也只在「确实要调工具」这一支用，
        # 免得把最终答复又当过程重复播一遍。
        if text.strip():
            await report({"kind": "thinking", "text": text.strip()[:800],
                          "round": rnd + 1, "source": "plan"})

        # 原生 tool_calls 格式：{"id","name","args"}
        msgs.append({
            "role": "assistant",
            "content": text or None,
            "tool_calls": [
                {"id": c.get("id") or f"call_{rnd}_{i}",
                 "type": "function",
                 "function": {"name": c.get("name") or "",
                              "arguments": _dump(c.get("args") or {})}}
                for i, c in enumerate(res.tool_calls)
            ],
        })

        for i, c in enumerate(res.tool_calls):
            wire_id = c.get("id") or f"call_{rnd}_{i}"
            event_id = f"tool-{rnd}-{i}-{wire_id}"
            name = c.get("name") or ""
            args = c.get("args") or {}
            trace.append(name)
            # 先报「要调什么」，再报「调完没有」——
            # 用户要在执行**之前**就知道，而不是事后才知道。
            await report({
                "kind": "tool_start",
                "id": event_id,
                "name": name,
                "label": _tool_label(name, args),
                "args": args,
            })
            t0 = time.perf_counter()
            call_key = (name, json.dumps(args, ensure_ascii=False, sort_keys=True, default=str))
            status = ""
            if call_key in seen_calls:
                duplicate_streak += 1
                status = "duplicate"
                ok, out = False, "相同工具和参数已经执行过，请使用已有结果，不要重复调用。"
            else:
                duplicate_streak = 0
                seen_calls.add(call_key)
                if box.boundary is not None and not box.boundary.allows(name):
                    # >> 这句要说「是被谁关的」<<
                    # 清单已经过滤过，走到这里说明模型手写了一个被挡的名字
                    # （或清单是早先建的）。报「数字员工没权限」就是把用户的设置
                    # 说成权限问题 —— 用户会去查岗位，而真原因是他选了只读。
                    status = "blocked"
                    ok, out = False, (
                        f"本机现在是「{getattr(box.boundary, 'name', '?')}」模式，"
                        f"{name} 这类能力被关掉了。这是设置里的边界策略，不是出错；"
                        f"要放开就在设置里把边界换回「无限制」。")
                elif not box.allows(name):
                    status = "blocked"
                    ok, out = False, f"当前数字员工没有权限调用 {name}。请改用岗位已授权的工具。"
                elif name.startswith("mcp__"):
                    ok, out = await _exec_mcp(name, args)
                elif name in ({n for n, _, _, _ in _LOCAL_SPECS}
                              | _delegation_tools() | _forum_tools()
                              | set(_plugin_tool_index())):
                    ok, out = await _exec_local(name, args, context=context)
                else:
                    ok, out = False, f"没有名为 {name} 的工具。"
            if receipts is not None and ok and name == "write_file":
                receipt = _written_artifact(str(args.get("path") or "").strip(),
                                            append=bool(args.get("append")),
                                            content=str(args.get("content") or ""))
                if receipt:
                    receipts.append(receipt)
                    if receipt.get("verified"):
                        out += f"\n已从磁盘回读并确认写入一致：{receipt['bytes']} 字节。"
            dt = int((time.perf_counter() - t0) * 1000)
            log.info("工具 %s %s（%s ms）", name, "成功" if ok else "失败", dt)
            await report({
                "kind": "tool_end",
                "id": event_id,
                "name": name,
                "ok": ok,
                "status": status,
                "ms": dt,
                "summary": _tool_summary(name, args, out, ok),
            })
            msgs.append({
                "role": "tool",
                "tool_call_id": wire_id,
                "content": out[:8000],
            })
            if duplicate_streak >= 2:
                force_summary = True
                break
        if force_summary:
            break

    # 工具预算用尽时再给一次“禁工具”的总结机会；仍失败就显式抛错，
    # 不能把执行前那句计划当成最终交付。
    try:
        for attempt in range(2):
            summary_prompt = (
                "工具循环已停止（可能达到预算或出现重复调用）。不要再调用任何工具，"
                "请根据已有结果用文字说明完成了什么、还缺什么；没有有效结果就明确说任务未完成。"
            )
            if attempt:
                summary_prompt = (
                    "上一次回复仍包含工具调用文本，这是无效输出。现在只允许纯文字总结，"
                    "禁止输出 XML、JSON 工具调用或代码块；直接给出用户可读的结论。"
                )
            summary = await ai.chat(msgs + [{"role": "user", "content": summary_prompt}],
                                    temperature=temperature, max_tokens=max_tokens or 8192,
                                    thinking=False)
            if ((summary.text or "").strip()
                    and not getattr(summary, "tool_calls", None)
                    and not _has_tool_call_markup(summary.text)):
                return finish(summary.text, summary)
    except Exception as exc:
        log.warning("工具预算耗尽后的总结失败：%s", exc)
    raise ToolBudgetExceeded("工具调用次数已用完，且未能生成最终总结；任务未完成。")


def _mark_truncated(text: str, res: Any) -> str:
    """回复被流式掐断时，**明确告诉用户**，别把半截当结论。

    为什么必须加这一句：
    流式响应没收到 ``finish_reason`` 就结束（超时 / 连接断 / 服务端异常），
    收到的半截内容在协议层和「正常说完」长得一模一样。
    直接把半截交出去，用户会当成结论 —— 症状是
    「结论说一半没了」，或者被拼接的内容看着像乱码，
    排查方向会全跑到渲染层，而真因在传输层。
    """
    t = text or ""
    if not getattr(res, "truncated", False):
        return t
    why = getattr(res, "trunc_reason", "") or "连接在说完之前断了"
    got = getattr(res, "received_chars", 0)
    tail = (f"（收到 {got} 字）" if got else "")
    # 用分节而不是塞进正文 —— 用户一眼能看出这是系统说的，不是我说的
    return (t + "\n\n---\n\n"
            "这段回复没收完 —— " + why + tail + "。\n"
            "上面是已经收到的部分，结论可能不完整。要我接着说吗？")


def _has_tool_call_markup(text: str) -> bool:
    lowered = str(text or "").lower()
    return "<tool_call" in lowered or "<invoke" in lowered or "<function=" in lowered


def _dump(obj: Any) -> str:
    import json

    try:
        return json.dumps(obj, ensure_ascii=False)
    except (TypeError, ValueError):
        return "{}"