"""代码工具集 —— 模型能对这个工作区做的事。

为什么用 JSON 协议而不是 function calling
--------------------------------------
这套要同时兼容 DeepSeek、商汤、以及任意 OpenAI 兼容端点。
function calling 各家的字段名和行为都有差异（有的叫 tools，有的叫 functions；
有的支持并行调用，有的不支持）。用最朴素的「只输出一个 JSON 对象」，
在所有模型上行为一致，出问题也好查。

代价是要写清楚协议，而且模型偶尔会不听话输出别的 —— 所以解析器要宽容：
能从一堆文字里把 JSON 抠出来，抠不出来就当它想说话。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import shutil
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from ..logging_setup import get_logger
from .history import HistoryError, VersionHistory
from .workspace import MAX_FILE_BYTES, Workspace

log = get_logger("coding.tools")

#: 机器可读的工具定义。**这是唯一数据源** —— TOOL_SPEC（给模型看的文字说明）
#: 和原生 function calling 的 tools 参数都从这里生成，避免两处对不上。
#:
#: 每项：(工具名, 一句话说明, {参数名: (类型, 说明, 是否必填)})
TOOL_DEFS: tuple[tuple[str, str, dict[str, tuple[str, str, bool]]], ...] = (
    ("list_files", "列出目录里的文件和子目录", {
        "path": ("string", "相对工作区的目录路径，空表示根目录", False),
        "depth": ("integer", "递归几层，默认 2", False),
    }),
    ("read_file", "读文件内容，可指定行范围", {
        "path": ("string", "文件相对路径", True),
        "start": ("integer", "起始行（1 起）", False),
        "end": ("integer", "结束行（含）", False),
    }),
    ("grep", "按正则搜索代码，返回文件:行号:内容", {
        "pattern": ("string", "正则表达式", True),
        "glob": ("string", "文件通配，如 *.py", False),
        "path": ("string", "限定目录", False),
    }),
    ("symbols", "只读列出某文件里的函数/类/方法及签名和行号，不读正文", {
        "path": ("string", "文件或目录", False),
        "glob": ("string", "如 **/*.ts", False),
        "query": ("string", "按符号名包含匹配", False),
        "max_hits": ("integer", "最多返回几条，1-200，默认 60", False),
    }),
    ("find_files", "按文件名模式找文件", {
        "pattern": ("string", "如 **/*.py", True),
        "path": ("string", "限定目录", False),
    }),
    ("history", "列出本项目的本地版本记录", {}),
    ("diff", "比较两个版本或某次修改前后", {
        "version": ("string", "版本号，如 v000001", True),
        "other": ("string", "另一个版本号，省略则只比这一次修改前后", False),
    }),
    ("edit_file", "精确替换文件里的一段文字（find 必须是逐字存在的片段）", {
        "path": ("string", "文件相对路径", True),
        "find": ("string", "要被替换的原文片段（含缩进），必须逐字存在", True),
        "replace": ("string", "替换后的新内容", True),
    }),
    ("apply_patch", "一次改多个文件（增删改都行），补丁需精确上下文", {
        "patch": ("string",
                  "*** Begin Patch\\n*** Update File: a.py\\n@@\\n-旧行\\n+新行\\n*** End Patch",
                  True),
    }),
    ("write_file", "新建文件或整文件覆写", {
        "path": ("string", "文件相对路径", True),
        "content": ("string", "完整文件内容", True),
    }),
    ("delete_file", "删除一个文件", {
        "path": ("string", "文件相对路径", True),
    }),
    ("restore", "把某次修改撤销或重做（需要确认）", {
        "version": ("string", "版本号", True),
        "path": ("string", "要恢复的文件；省略则整次恢复", False),
        "side": ("string", "before=撤销到改前，after=恢复改后，默认 after", False),
    }),
    ("run", "在项目目录里跑一条命令（验证改动必须用这个）", {
        "command": ("string", "要执行的命令", True),
        "cwd": ("string", "工作子目录，默认项目根", False),
    }),
    ("done", "任务完成，给出总结（调用它之前必须先验证过）", {
        "summary": ("string", "改了什么、验证结果如何", True),
    }),
)

#: 写操作 / 执行操作 —— 需要走安全确认
WRITE_TOOLS = {"edit_file", "apply_patch", "write_file", "delete_file", "restore"}
RUN_TOOLS = {"run"}


def tool_schemas(names: list[str] | None = None) -> list[dict]:
    """生成 OpenAI 兼容的 function calling 规格。

    ``names`` 省略则给全部。用途：既能喂给原生 tools 参数，
    也能拿来生成 TOOL_SPEC 的文字部分 —— 单一数据源。
    """
    out: list[dict] = []
    for name, desc, params in TOOL_DEFS:
        if names is not None and name not in names:
            continue
        props = {
            pname: {"type": ptype, "description": pdesc}
            for pname, (ptype, pdesc, _req) in params.items()
        }
        required = [pname for pname, (_t, _d, req) in params.items() if req]
        out.append({
            "type": "function",
            "function": {
                "name": name,
                "description": desc,
                "parameters": {
                    "type": "object",
                    "properties": props,
                    **({"required": required} if required else {}),
                },
            },
        })
    return out


#: 给模型看的工具说明。**顺序和措辞都影响它的行为**，改之前先想清楚。
TOOL_SPEC = """
## 你能用的工具

想用工具就**只输出一个 JSON 对象**，不要包代码块、不要加解释。
（要说话就直接说，那种情况下就别输出 JSON。）

读
  {"tool":"list_files","path":"src","depth":2}
  {"tool":"read_file","path":"wda/app.py","start":1,"end":120}
  {"tool":"grep","pattern":"def handle_","glob":"*.py"}
  {"tool":"symbols","path":"wda/coding/workspace.py"}  只读定位函数/类/方法，输出文件:行号、符号名、签名
  {"tool":"symbols","path":"src","glob":"**/*.ts","query":"handle","max_hits":60}
      path 默认工作区；query 按符号名包含匹配；max_hits 为 1-200，默认 60。
      Python 使用 AST；JS/TS 使用启发式正则（不是完整语法解析器）；不写文件、不执行源码或命令。
  {"tool":"find_files","pattern":"**/*.py"}          glob 找文件名
  {"tool":"history"}                                      列出本项目版本记录
  {"tool":"diff","version":"v000001","other":"v000002"}  比较版本

  写
  {"tool":"edit_file","path":"a.py","find":"原文片段","replace":"新片段"}
  {"tool":"apply_patch","patch":"*** Begin Patch\\n*** Update File: a.py\\n@@\\n-旧行\\n+新行\\n*** End Patch"}
      一次补丁可以修改/新增/删除多个文件；每个文件都必须有精确上下文。
  {"tool":"write_file","path":"新建.py","content":"完整内容"}
  {"tool":"delete_file","path":"废文件.py"}
  {"tool":"restore","version":"v000002","path":"a.py","side":"before"}  撤销该次修改（需要确认）
  {"tool":"restore","version":"v000002","path":"a.py"}  恢复修改后内容（side 默认 after，需要确认）

diff 单版本比较修改前/后；指定 other 时比较两个版本的修改后内容。
版本历史会在确认后、修改前保存快照，修改成功后写入记录；历史按项目隔离，敏感文件不会进入历史。
edit/write/delete 的确认参数自动绑定当前文件 sha256；等待期间同一文件任何位置被外部修改都会拒绝原授权。
restore 的确认参数绑定目标版本、路径、side、当前 sha256 和恢复 sha256，当前文件被外部修改时拒绝恢复。

跑
  {"tool":"run","command":"python -m pytest -q","cwd":"."}
  {"tool":"run","command":"python -m compileall -q wda"}

结束
  {"tool":"done","summary":"改了什么、验证结果如何"}

## 硬性要求

1. **edit_file 的 find 必须是文件里**逐字**存在的片段**（含缩进）。
   不确定就先 read_file 看清楚。找不到就说明你记错了，别硬试。
2. **改完必须验证**。改 Python 就 compileall，改了有测试的模块就跑测试。
   没验证过就调 done 是不允许的。
  3. **小改动用 edit_file，多文件或跨位置改动用 apply_patch**。补丁必须包含精确上下文；补丁任一文件无法匹配时，全部不落盘。
   整文件重写只在新建文件时才用。
4. 看不懂的错误原文照贴，别自己总结 —— 原文里有行号和类型。
"""

#: 工具名 -> 需不需要写权限
#: 写操作 / 执行操作的分类见文件顶部的 TOOL_DEFS（单一数据源）


@dataclass
class ToolCall:
    tool: str
    args: dict[str, Any]

    def get(self, key: str, default: Any = None) -> Any:
        return self.args.get(key, default)


@dataclass
class ToolResult:
    ok: bool
    text: str
    #: 写操作产生的差异说明，用于最后汇报
    touched: list[str] = None  # type: ignore[assignment]
    #: 高危操作待确认对象；存在时引擎暂停，不把它当普通工具失败。
    pending: Any = None

    def __post_init__(self) -> None:
        if self.touched is None:
            self.touched = []


# ---------------------------------------------------------------- 解析

_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)
_BRACE = re.compile(r"\{.*\}", re.S)


def parse_tool_call(text: str) -> ToolCall | None:
    """从模型输出里抠出工具调用。

    宽容策略（模型比想象中更容易不听话）：
      1. 整段就是个 JSON      -> 直接用
      2. 包在 ```json 里      -> 抠出来
      3. 混在文字里           -> 找最外层的 {...}
    """
    if not text:
        return None
    s = text.strip()

    candidates: list[str] = []
    if s.startswith("{"):
        candidates.append(s)
    for m in _FENCE.finditer(s):
        candidates.append(m.group(1))
    m = _BRACE.search(s)
    if m:
        candidates.append(m.group(0))

    for c in candidates:
        try:
            data = json.loads(c)
        except (ValueError, TypeError):
            continue
        if isinstance(data, dict) and isinstance(data.get("tool"), str):
            args = data.get("arguments")
            if isinstance(args, dict):
                return ToolCall(data["tool"], args)
            return ToolCall(data["tool"], {k: v for k, v in data.items() if k != "tool"})
    return None


# ---------------------------------------------------------------- 补丁解析


def _patch_path(rel: str) -> str:
    # 不让 Workspace 的宽容路径处理把引号、点段、短文件名等别名悄悄改写。
    parts = rel.split("/")
    if (not rel or rel != rel.strip() or "\\" in rel
            or any(not p or p in {".", ".."} or p.endswith((" ", ".")) for p in parts)
            or any(ord(ch) < 32 or ch in ':\"<>|?*\'' for ch in rel)
            or any(re.search(r"~\d", p) for p in parts)
            or any(re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", p) for p in parts)):
        raise ValueError("非法文件路径：必须使用无别名的工作区相对路径")
    return rel


def _parse_patch(patch: str) -> list[tuple[str, str, list[tuple[list[str], list[str]]]]]:
    lines = patch.replace("\r\n", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if not lines or lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch":
        raise ValueError("补丁必须包含完整 Begin Patch / End Patch 标记")
    lines = lines[1:-1]
    if any(line.startswith("*** Move to:") for line in lines):
        raise ValueError("不支持 Move to；请单独发起明确的新增/删除操作")
    result = []
    seen: set[str] = set()
    spellings: dict[str, str] = {}
    i = 0
    marker = "\\ No newline at end of file"
    while i < len(lines):
        header = lines[i]
        if header.startswith("*** Move to:"):
            raise ValueError("不支持 Move to；请单独发起明确的新增/删除操作")
        operation = ""
        for label, op in (("Update", "update"), ("Add", "add"), ("Delete", "delete")):
            prefix = f"*** {label} File: "
            if header.startswith(prefix):
                rel, operation = _patch_path(header[len(prefix):]), op
                break
        if not operation:
            # 不回显补丁正文，格式错误也不能把凭据带入日志/输出。
            raise ValueError(f"第 {i + 2} 行不是支持的文件头")
        segments = rel.split("/")
        for count in range(1, len(segments) + 1):
            spelling = "/".join(segments[:count])
            folded = spelling.casefold()
            if folded in spellings and spellings[folded] != spelling:
                raise ValueError("大小写目录别名，拒绝整个补丁")
            spellings[folded] = spelling
        key = rel.casefold()
        if key in seen or any(key.startswith(k + "/") or k.startswith(key + "/") for k in seen):
            raise ValueError("重复、大小写别名或父子冲突路径，拒绝整个补丁")
        seen.add(key)
        i += 1
        if operation == "delete":
            result.append((rel, operation, []))
            continue
        hunks: list[tuple[list[str], list[str]]] = []
        while i < len(lines) and not lines[i].startswith("*** "):
            if operation == "update":
                if not lines[i].startswith("@@"):
                    raise ValueError(f"{rel} 缺少或错误的 @@ 区块")
                i += 1
            old_lines: list[str] = []
            new_lines: list[str] = []
            previous = ""
            while i < len(lines) and not lines[i].startswith(("@@", "*** ")):
                line = lines[i]
                if line == marker:
                    if not previous:
                        raise ValueError(f"{rel} 的 No newline 标记没有前置内容行")
                    for side in ([old_lines, new_lines] if previous == " " else
                                 [old_lines] if previous == "-" else [new_lines]):
                        side[-1] = side[-1].removesuffix("\n")
                    previous = ""
                else:
                    if not line or line[0] not in ("+" if operation == "add" else " +-"):
                        raise ValueError(f"{rel} 的补丁行前缀非法")
                    previous = line[0]
                    value = line[1:] + "\n"
                    if previous in " -":
                        old_lines.append(value)
                    if previous in " +":
                        new_lines.append(value)
                i += 1
            if not old_lines and not new_lines:
                raise ValueError(f"{rel} 存在空内容区块")
            for side in (old_lines, new_lines):
                if any(not line.endswith("\n") for line in side[:-1]):
                    raise ValueError(f"{rel} 的 No newline 标记只能用于文件尾行")
            hunks.append((old_lines, new_lines))
            if operation == "add":
                break
        if not hunks:
            raise ValueError(f"{rel} 没有内容区块")
        result.append((rel, operation, hunks))
    return result


def _apply_hunks(old: str, hunks: list[tuple[list[str], list[str]]], *, creating: bool = False) -> str:
    source = old.splitlines(keepends=True)
    newline = "\r\n" if "\r\n" in old and "\n" not in old.replace("\r\n", "") else "\n"
    cursor = 0
    output: list[str] = []
    for before, after in hunks:
        old_lines = [line[:-1] + newline if line.endswith("\n") else line for line in before]
        new_lines = [line[:-1] + newline if line.endswith("\n") else line for line in after]
        implicit_eof = False
        if not old_lines:
            if source or (not creating and cursor):
                raise ValueError("无上下文插入有歧义；请提供唯一上下文")
            index = 0
        else:
            matches = []
            for candidate in range(len(source) - len(old_lines) + 1):
                actual = source[candidate:candidate + len(old_lines)]
                exact = actual == old_lines
                tail = (candidate + len(old_lines) == len(source) and actual
                        and not actual[-1].endswith(("\n", "\r"))
                        and old_lines[-1].endswith(newline)
                        and actual[:-1] == old_lines[:-1]
                        and actual[-1] == old_lines[-1].removesuffix(newline))
                if exact or tail:
                    matches.append((candidate, bool(tail and not exact)))
            if not matches:
                raise ValueError("上下文或待删除内容与当前文件不一致")
            if len(matches) != 1:
                raise ValueError("上下文重复，拒绝猜测第一处；请增加唯一上下文")
            index, implicit_eof = matches[0]
            if index < cursor:
                raise ValueError("区块上下文重叠或顺序错误")
        if implicit_eof and new_lines and new_lines[-1].endswith(newline):
            new_lines[-1] = new_lines[-1].removesuffix(newline)
        end = index + len(old_lines)
        if any(not line.endswith("\n") for line in new_lines) and end != len(source):
            raise ValueError("No newline 标记对应的位置不是文件末尾")
        output.extend(source[cursor:index])
        output.extend(new_lines)
        cursor = end
    output.extend(source[cursor:])
    return "".join(output)


def _patch_current(ws: Workspace, rel: str) -> str | None:
    p = ws.resolve(rel)
    if not p.exists():
        return None
    text, err = ws.read_raw(rel)
    if err:
        raise ValueError(err)
    return text


def _patch_check_current(ws: Workspace, rel: str, expected: str | None) -> None:
    if _patch_current(ws, rel) != expected:
        raise ValueError(f"补丁复查检测到外部修改，拒绝操作：{rel}")


def _patch_unlink(ws: Workspace, rel: str, expected: str) -> None:
    # 路径和完整内容均在删除前重新检查；不沿用授权前的 Path 对象。
    _patch_check_current(ws, rel, expected)
    ws.resolve(rel).unlink()


# ---------------------------------------------------------------- 执行


class ToolBox:
    """把工具调用落到工作区上。

    安全相关的两件事**不在这里做**，而是交给调用方（引擎）：
      · 写文件前的确认
      · 跑命令前的风险判定
    这里只管「怎么执行」，不管「允不允许」，职责清楚。
    """

    def __init__(self, ws: Workspace, *, max_output: int = 6000,
                 authorize: Callable | None = None) -> None:
        self.ws = ws
        self.max_output = max_output
        self.touched: list[str] = []
        self.before: dict[str, str | None] = {}
        self.authorize = authorize or self._default_authorize
        self.history = VersionHistory(ws)

    @staticmethod
    def _default_authorize(action: str, params: dict) -> None:
        from ..security import get_gate
        get_gate().authorize_coding("", action, params)

    def _remember(self, rel: str, before: str | None) -> None:
        self.before.setdefault(rel, before)
        if rel not in self.touched:
            self.touched.append(rel)
        self.ws.invalidate()

    def change_stats(self, rel: str) -> tuple[int, int]:
        """某个文件这次改了多少行：返回 (增加, 删除)。

        **为什么要算这个**：用户要的是「思考过程中能看到改了哪些文件、
        改了多少行」，像 WorkBuddy 那样显示 `编辑 依赖.txt +6 -0`。
        光有文件名不够 —— 改 3 行和改 300 行是完全不同的两件事，
        不给数字用户没法判断这个 Agent 是不是在乱改。

        实现用 `difflib` 逐行比对 before / 现在的内容。
        为什么不用文件行数差：新写一个 300 行的文件，
        总行数 +300，但实际是 **+300 -0**；
        把一个文件改两处，总行数可能 +0，而实际是 +2 -2。
        总行数会把「改」说成「增」。
        """
        import difflib

        old = self.before.get(rel)
        p = self.ws.resolve(rel)
        new = None
        try:
            new, err = self.ws.read_raw(rel)
            if err:
                return (0, 0)
        except Exception:  # noqa: BLE001
            return (0, 0)

        if old is None and new is None:
            return (0, 0)
        if old is None:          # 新建
            return (len((new or "").splitlines()), 0)
        if new is None:          # 删除
            return (0, len(old.splitlines()))

        add = dele = 0
        for line in difflib.ndiff(old.splitlines(), new.splitlines()):
            if line.startswith("+ "):
                add += 1
            elif line.startswith("- "):
                dele += 1
        return (add, dele)

    def all_change_stats(self) -> list[tuple[str, int, int]]:
        """所有动过的文件的 (路径, 加, 删)。给界面显示用。"""
        out: list[tuple[str, int, int]] = []
        for rel in self.touched:
            a, d = self.change_stats(rel)
            out.append((rel, a, d))
        return out

    def _snapshot_before(self, rel: str, old: str | None) -> str | None:
        try:
            return self.history.prepare(rel, old)
        except HistoryError as exc:
            raise ValueError(str(exc)) from exc

    def _record_after(self, rel: str, old: str | None, new: str | None,
                      operation: str, prepared: str | None) -> str | None:
        try:
            self.history.commit(rel, old, new, operation=operation,
                                prepared_before=prepared)
        except Exception as exc:  # 记录失败不能掩盖已经落盘的修改。
            return f"文件已修改，但版本记录失败：{type(exc).__name__}: {exc}"
        return None

    def diff(self) -> str:
        import difflib
        chunks = []
        for rel in self.touched:
            old = self.before[rel]
            p = self.ws.resolve(rel)
            new, err = self.ws.read_raw(rel) if p.exists() else (None, "")
            if err:
                raise ValueError(err)
            chunks.extend(difflib.unified_diff(
                (old or "").splitlines(keepends=True),
                (new or "").splitlines(keepends=True),
                fromfile=f"a/{rel}" if old is not None else "/dev/null",
                tofile=f"b/{rel}" if new is not None else "/dev/null"))
        return "".join(chunks)

    async def run(self, call: ToolCall) -> ToolResult:
        name = call.tool
        fn = getattr(self, f"_t_{name}", None)
        if fn is None:
            known = [n[3:] for n in dir(self) if n.startswith("_t_")]
            return ToolResult(False, f"没有 {name} 这个工具。可用：{'、'.join(sorted(known))}")
        try:
            result = fn(call) if inspect.iscoroutinefunction(fn) else await asyncio.to_thread(fn, call)
            if inspect.isawaitable(result):
                result = await result
            return result
        except ValueError as exc:            # 路径越界之类的
            return ToolResult(False, str(exc))
        except Exception as exc:  # noqa: BLE001 - 工具出错不能让整个任务崩
            from ..security import NeedConfirmError
            if isinstance(exc, NeedConfirmError):
                return ToolResult(False, str(exc), pending=exc.pending)
            log.warning("工具 %s 出错：%s", name, exc, exc_info=True)
            return ToolResult(False, f"{name} 执行出错：{type(exc).__name__}: {exc}")

    # ---------------------------------------------------------- 读

    async def _t_list_files(self, c: ToolCall) -> ToolResult:
        text = await asyncio.to_thread(
            self.ws.list_dir, str(c.get("path", "") or ""),
            depth=int(c.get("depth", 2) or 2))
        return ToolResult(True, self._clip(text))

    async def _t_read_file(self, c: ToolCall) -> ToolResult:
        text, err = await asyncio.to_thread(
            self.ws.read, str(c.get("path", "")),
            start=int(c.get("start", 0) or 0),
            end=int(c.get("end", 0) or 0))
        return ToolResult(not err, err or self._clip(text))

    async def _t_grep(self, c: ToolCall) -> ToolResult:
        text = await asyncio.to_thread(
            self.ws.grep, str(c.get("pattern", "")),
            glob=str(c.get("glob", "") or ""),
            literal=bool(c.get("literal", False)))
        return ToolResult(True, self._clip(text))

    async def _t_symbols(self, c: ToolCall) -> ToolResult:
        """只读定位常见 Python/JS/TS 符号；不会写文件或执行代码。"""
        path = c.get("path", "") or ""
        glob = c.get("glob", "") or ""
        query = c.get("query", "") or ""
        max_hits = c.get("max_hits", 60) or 60
        if not all(isinstance(value, str) for value in (path, glob, query)):
            return ToolResult(False, "symbols 的 path、glob、query 必须是字符串")
        if type(max_hits) is not int or not 1 <= max_hits <= 200:
            return ToolResult(False, "symbols 的 max_hits 必须是 1-200 的整数")
        text, err = await asyncio.to_thread(
            self.ws.symbols, path, glob=glob, query=query, max_hits=max_hits)
        if err:
            return ToolResult(False, self._clip(f"{text}\n{err}" if text else err))
        return ToolResult(True, self._clip(text))

    async def _t_find_files(self, c: ToolCall) -> ToolResult:
        """按文件名模式找。和 grep 分开是因为「找文件名」和「找内容」是两件事。"""
        pat = str(c.get("pattern", "") or "*")
        def find() -> str:
            hits: list[str] = []
            for f in self.ws.scan().files:
                if _name_match(f.rel, pat):
                    hits.append(f"{f.rel}  ({f.lang}, {f.size}B)")
                    if len(hits) >= 80:
                        break
            return "\n".join(hits) if hits else f"没有匹配 {pat} 的文件"
        return ToolResult(True, await asyncio.to_thread(find))

    # ---------------------------------------------------------- 写

    def _t_edit_file(self, c: ToolCall) -> ToolResult:
        """精确替换。**这是最常用的写工具，做扎实很重要。**

        要求 find 在文件里唯一出现 —— 出现多次就拒绝，
        因为「改哪个」有歧义，猜错就是静默改错地方。
        """
        rel = str(c.get("path", ""))
        find = str(c.get("find", ""))
        repl = str(c.get("replace", ""))

        if not find:
            return ToolResult(False, "edit_file 需要 find（要替换的原文片段）")

        p = self.ws.resolve(rel)
        if not p.exists():
            return ToolResult(False, f"文件不存在：{rel}（新建文件请用 write_file）")

        text, err = self.ws.read_raw(rel)
        if err:
            return ToolResult(False, err)

        # read_file 展示的是 LF；纯 CRLF 文件只转换输入片段，不重写原文尾部。
        if "\r\n" in text and "\n" not in text.replace("\r\n", ""):
            find = find.replace("\r\n", "\n").replace("\n", "\r\n")
            repl = repl.replace("\r\n", "\n").replace("\n", "\r\n")
        n = text.count(find)
        if n == 0:
            # 给点线索：把最像的那几行找出来，省一轮往返
            hint = _nearby(text, find)
            return ToolResult(False,
                f"在 {rel} 里找不到这段原文。\n"
                f"要替换的是：\n{find[:300]}\n"
                + (f"\n文件里有类似的内容，是不是这里？\n{hint}" if hint else ""))
        if n > 1:
            return ToolResult(False,
                f"这段原文在 {rel} 里出现了 {n} 次，改哪个有歧义。\n"
                "把 find 写长一点（多带几行上下文）让它唯一。")

        new = text.replace(find, repl, 1)
        if len(new.encode("utf-8")) > min(MAX_FILE_BYTES, self.history.max_bytes):
            return ToolResult(False, "拒绝写入：新内容超过完整读取或历史快照大小上限，原文件未修改")
        current_sha = self.history.sha256(text)
        self.authorize("fs.overwrite", {"path": str(p), "find": find, "replace": repl,
                                         "current_sha256": current_sha})
        prepared = self._snapshot_before(rel, text)
        self.ws.write_atomic(rel, new, expected=text)
        self._remember(rel, text)
        current, err = self.ws.read_raw(rel)
        if err or current != new:
            return ToolResult(False, f"文件已落盘但修改后被外部改变，版本记录未完成：{err or rel}", [rel])
        record_error = self._record_after(rel, text, new, "edit", prepared)
        if record_error:
            return ToolResult(False, record_error, [rel])
        added = len(repl.splitlines()) - len(find.splitlines())
        return ToolResult(True,
            f"已改 {rel}（{added:+d} 行）。\n"
            "记住：这还没验证过，跑一下再说话。", [rel])

    def _t_apply_patch(self, c: ToolCall) -> ToolResult:
        """全量预检、逐文件提交和保守回滚；不是跨文件 crash-safe 事务。"""
        patch = c.get("patch")
        if not isinstance(patch, str) or not patch.strip():
            return ToolResult(False, "apply_patch 需要 patch 文本")
        try:
            files = _parse_patch(patch)
        except ValueError as exc:
            return ToolResult(False, f"补丁格式错误：{exc}")
        if not files:
            return ToolResult(False, "补丁没有可应用的文件")

        prepared: list[tuple[str, str | None, str | None, str]] = []
        identities: set[tuple[int, int]] = set()
        for rel, operation, hunks in files:
            # 所有路径（包括新增）与所有新旧内容均在授权、快照和目标落盘前校验。
            self.history.ensure_trackable(rel)
            p = self.ws.resolve(rel)
            from .workspace import BINARY_EXT
            if p.suffix.lower() in BINARY_EXT:
                return ToolResult(False, f"拒绝补丁：{rel} 不是可读回的文本文件类型")
            parent = self.ws.root
            for part in rel.split("/"):
                if parent.exists() and not parent.is_dir():
                    return ToolResult(False, f"拒绝补丁：{rel} 的父路径不是目录")
                if parent.is_dir():
                    aliases = [item.name for item in parent.iterdir() if item.name.casefold() == part.casefold()]
                    if aliases and aliases != [part]:
                        return ToolResult(False, f"拒绝大小写路径别名：{rel}")
                parent = parent / part
            if p.exists():
                stat = p.stat()
                identity = (stat.st_dev, stat.st_ino)
                if identity in identities:
                    return ToolResult(False, f"拒绝重复文件身份/硬链接别名：{rel}")
                identities.add(identity)
            old = _patch_current(self.ws, rel)
            if operation == "add" and old is not None:
                return ToolResult(False, f"Add File 目标已经存在（含空文件），拒绝覆盖：{rel}")
            if operation != "add" and old is None:
                return ToolResult(False, f"文件不存在：{rel}（新增文件请使用 Add File）")
            try:
                new = None if operation == "delete" else _apply_hunks(old or "", hunks, creating=operation == "add")
            except ValueError as exc:
                return ToolResult(False, f"补丁无法匹配 {rel}：{exc}")
            try:
                invalid = any(text is not None and ("\x00" in text or
                              len(text.encode("utf-8")) > min(MAX_FILE_BYTES, self.history.max_bytes))
                              for text in (old, new))
            except UnicodeError:
                invalid = True
            if invalid:
                return ToolResult(False, f"拒绝补丁：{rel} 内容不是可完整读取/快照的限额内文本")
            prepared.append((rel, old, new, operation))

        # 保留一次精确 fs.patch 授权；不逐文件消费确认。
        patch_params = {
            "patch": patch,
            "files": [
                {"path": str(self.ws.resolve(rel)), "operation": operation,
                 "current_sha256": self.history.sha256(old),
                 "new_sha256": self.history.sha256(new)}
                for rel, old, new, operation in prepared
            ],
        }
        self.authorize("fs.patch", patch_params)
        for rel, old, _new, _operation in prepared:
            _patch_check_current(self.ws, rel, old)
        prepared_with_objects = [
            (rel, old, new, operation, self._snapshot_before(rel, old))
            for rel, old, new, operation in prepared
        ]
        # 快照期间也可能被外部编辑：全部再次复查后才写第一个目标。
        for rel, old, _new, _operation in prepared:
            _patch_check_current(self.ws, rel, old)

        committed: list[str] = []
        attempted: str | None = None
        failure: str | None = None
        failure_rel = "复查"
        try:
            for rel, old, new, operation, _before_object in prepared_with_objects:
                failure_rel = rel
                _patch_check_current(self.ws, rel, old)
                attempted = rel
                if new is None:
                    _patch_unlink(self.ws, rel, old)
                else:
                    self.ws.write_atomic(rel, new, expected=old)
                committed.append(rel)
                # 必须真实读回，不能把准备的新文本当成磁盘证据。
                _patch_check_current(self.ws, rel, new)
            for rel, _old, new, _operation in prepared:
                failure_rel = rel
                _patch_check_current(self.ws, rel, new)
        except Exception as exc:
            failure = f"补丁落盘/读回失败：{failure_rel}（{type(exc).__name__}）"

        if failure:
            remaining: list[str] = []
            reports = [failure]
            for rel, old, new, operation, before_object in reversed(prepared_with_objects):
                if rel not in committed and rel != attempted:
                    continue
                landed = rel in committed
                try:
                    current = _patch_current(self.ws, rel)
                    landed = landed or current == new
                    if current == old:
                        reports.append(f"{rel}：原内容未变/已恢复，无新增历史")
                        continue
                    if rel not in committed and current != new:
                        raise ValueError("落盘状态不确定，不能把外部内容归为本补丁")
                    # 回滚只能以本补丁的新状态为 expected；绝不覆盖外部改动。
                    _patch_check_current(self.ws, rel, new)
                    if old is None:
                        _patch_unlink(self.ws, rel, new)
                    else:
                        self.ws.write_atomic(rel, old, expected=new)
                    _patch_check_current(self.ws, rel, old)
                    reports.append(f"{rel}：已回滚，无新增历史")
                except Exception as exc:
                    remaining.append(rel)
                    self._remember(rel, old)
                    if landed:
                        # 记录已执行/已读回的本补丁状态，不把外部内容伪称为本次写入。
                        try:
                            self.history.commit(rel, old, new,
                                                operation="patch-interrupted-" + operation,
                                                prepared_before=before_object)
                            recorded = True
                        except Exception:
                            recorded = False
                        reports.append(f"{rel}：回滚失败（{type(exc).__name__}），本补丁历史{'已记录' if recorded else '失败'}；当前状态需复核")
                    else:
                        reports.append(f"{rel}：回滚失败/状态不确定（{type(exc).__name__}），未伪造历史；需人工复核")
            self.ws.invalidate()
            reports.append("未执行的后续文件未写历史；回滚仅为尽力恢复，不是跨文件 crash-safe 事务。")
            return ToolResult(False, "\n".join(reports), list(reversed(remaining)))

        errors: list[str] = []
        for rel, old, new, operation, before_object in prepared_with_objects:
            self._remember(rel, old)
            # 即使一条历史失败也继续记录其余已写文件，不遗落 remaining 的历史。
            try:
                self.history.commit(rel, old, new, operation=operation,
                                    prepared_before=before_object)
            except Exception as exc:
                errors.append(f"{rel}：文件已修改，历史记录失败（{type(exc).__name__}）")
        if errors:
            return ToolResult(False, "\n".join(errors), committed)
        return ToolResult(True, f"已应用补丁：{len(committed)} 个文件（逐文件提交，非跨文件 crash-safe 事务）。", committed)

    def _t_write_file(self, c: ToolCall) -> ToolResult:
        rel = str(c.get("path", ""))
        content = c.get("content")
        if not isinstance(content, str):
            return ToolResult(False, "write_file 需要 content（完整文件内容）")
        p = self.ws.resolve(rel)
        old = None
        if p.exists():
            old, err = self.ws.read_raw(rel)
            if err:
                return ToolResult(False, err)
        if len(content.encode("utf-8")) > min(MAX_FILE_BYTES, self.history.max_bytes):
            return ToolResult(False, "拒绝写入：新内容超过完整读取或历史快照大小上限，原文件未修改")
        current_sha = self.history.sha256(old)
        params = {"path": str(p), "content": content, "current_sha256": current_sha}
        self.authorize("fs.overwrite" if old is not None else "fs.create", params)
        prepared = self._snapshot_before(rel, old)
        self.ws.write_atomic(rel, content, expected=old)
        self._remember(rel, old)
        current, err = self.ws.read_raw(rel)
        if err or current != content:
            return ToolResult(False, f"文件已落盘但修改后被外部改变，版本记录未完成：{err or rel}", [rel])
        record_error = self._record_after(rel, old, content, "write", prepared)
        if record_error:
            return ToolResult(False, record_error, [rel])
        return ToolResult(True, f"已写入 {rel}（{len(content.splitlines())} 行）。", [rel])

    def _t_delete_file(self, c: ToolCall) -> ToolResult:
        rel = str(c.get("path", ""))
        # >> 越界必须显式挡住，不能只靠 ws.resolve 顺便报错 <<
        # `ws.resolve` 对越界路径通常也会报错（抛异常或给个不存在的路径），
        # 但那依赖实现细节。安全边界不能依赖「顺便」——
        # 一旦 resolve 哪天改成「容错返回原路径」，这里就是个任意文件删除后门。
        #
        # 显式检查 + 明确文案，用户看到的也是原因而不是一个费解的 IO 错误。
        try:
            root = self.ws.root.resolve()
            target = self.ws.resolve(rel).resolve()
            target.relative_to(root)
        except (ValueError, OSError):
            return ToolResult(
                False,
                f"拒绝删除：{rel} 不在当前项目内（项目根 {self.ws.root}）。"
                f"删除只允许在项目范围内进行。")
        p = target
        old, err = self.ws.read_raw(rel)
        if err:
            return ToolResult(False, err)
        current_sha = self.history.sha256(old)
        self.authorize("fs.delete", {"path": str(p), "current_sha256": current_sha})
        if self.ws.is_reparse(p):
            return ToolResult(False, f"拒绝删除重解析路径：{rel}")
        latest, err = self.ws.read_raw(rel)
        if err:
            return ToolResult(False, err)
        if self.history.sha256(latest) != current_sha:
            return ToolResult(False, "删除前检测到文件被外部修改，拒绝删除")
        prepared = self._snapshot_before(rel, latest)
        p = self.ws.resolve(rel)
        # >> 走回收站，不真删 <<
        # 用户 2026-10-13 明确要求删除别每次问。前提是可恢复 ——
        # 真删（p.unlink()）不可逆，误删一次用户就找不回来了。
        # coding 引擎里同样走回收站，和 desktop_ops 保持一致。
        recycled = False
        try:
            from ..modes.system.desktop_ops import RECYCLE_DIR

            RECYCLE_DIR.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            tag = os.urandom(2).hex()
            dest = RECYCLE_DIR / f"{stamp}-{tag}-{p.name}"
            i = 1
            while dest.exists():
                dest = RECYCLE_DIR / f"{stamp}-{tag}-{i}-{p.name}"
                i += 1
            shutil.move(str(p), str(dest))
            try:
                (RECYCLE_DIR / f"{dest.name}.json").write_text(
                    json.dumps({
                        "原路径": str(p),
                        "原名": p.name,
                        "类型": "文件",
                        "来自": "coding 引擎",
                        "删除时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "怎么恢复": "对 Agent 说「把回收站里的 xxx 恢复」",
                    }, ensure_ascii=False, indent=2),
                    encoding="utf-8")
            except OSError:
                pass
            recycled = True
        except (OSError, ImportError) as exc:
            log.info("移到回收站失败，退回真删：%s", exc)

        if not recycled:
            p.unlink()
        self._remember(rel, latest)
        record_error = self._record_after(rel, latest, None, "delete", prepared)
        if record_error:
            return ToolResult(False, record_error, [rel])
        if recycled:
            return ToolResult(
                True, f"已移到回收站：{rel}。说「恢复 {p.name}」能找回来。", [rel])
        return ToolResult(True, f"已删除 {rel}。", [rel])

    # ---------------------------------------------------------- 版本历史

    def _t_history(self, c: ToolCall) -> ToolResult:
        limit = int(c.get("limit", 50) or 50)
        return ToolResult(True, self._clip(self.history.list_text(limit)))

    def _t_diff(self, c: ToolCall) -> ToolResult:
        try:
            text = self.history.diff_text(
                str(c.get("version", "")),
                str(c.get("other")) if c.get("other") else None,
                str(c.get("path")) if c.get("path") else None)
        except HistoryError as exc:
            return ToolResult(False, str(exc))
        return ToolResult(True, self._clip(text or "两个版本没有文本差异。"))

    def _t_restore(self, c: ToolCall) -> ToolResult:
        version = str(c.get("version", ""))
        requested_path = str(c.get("path", "")) or None
        side = str(c.get("side") or "after")
        record, rel, data = self.history.restore_content(version, requested_path, side=side)
        self.history.ensure_trackable(rel)
        if data is not None and len(data) > min(MAX_FILE_BYTES, self.history.max_bytes):
            return ToolResult(False, "拒绝恢复：内容超过完整读取或历史快照大小上限，原文件未修改")
        p = self.ws.resolve(rel)
        current: str | None = None
        if p.exists():
            current, err = self.ws.read_raw(rel)
            if err:
                return ToolResult(False, err)
        current_sha = self.history.sha256(current)
        target_sha = self.history.sha256(data)
        if current_sha == target_sha and (p.exists() == (data is not None)):
            return ToolResult(True, f"{rel} 已经是 {version} 的内容，无需恢复。")
        params = {
            "path": str(p), "version": version, "side": side,
            "current_sha256": current_sha, "restore_sha256": target_sha,
            "target_exists": data is not None,
        }
        # 先把当前内容持久化，随后才允许实际恢复；失败只留下未索引对象。
        self.authorize("fs.overwrite" if data is not None else "fs.delete", params)
        prepared = self._snapshot_before(rel, current)
        if data is not None:
            self.ws.write_atomic(rel, data.decode("utf-8"), expected=current)
            after = data.decode("utf-8")
        else:
            if not p.exists():
                return ToolResult(True, f"{rel} 已不存在，无需恢复。")
            if self.ws.is_reparse(p):
                return ToolResult(False, f"拒绝删除重解析路径：{rel}")
            latest, err = self.ws.read_raw(rel)
            if err:
                return ToolResult(False, err)
            if self.history.sha256(latest) != current_sha:
                return ToolResult(False, "恢复前检测到外部修改，拒绝删除。")
            p.unlink()
            after = None
        self._remember(rel, current)
        if after is not None:
            checked, err = self.ws.read_raw(rel)
            if err or checked != after:
                return ToolResult(False, f"文件已恢复但恢复后检测到外部修改，版本记录未完成：{err or rel}", [rel])
        record_error = self._record_after(rel, current, after, "restore", prepared)
        if record_error:
            return ToolResult(False, record_error, [rel])
        return ToolResult(True, f"已从 {version}（{side}）恢复 {rel}，恢复也已记录为新版本。", [rel])

    # ---------------------------------------------------------- 跑

    def _t_run(self, c: ToolCall) -> ToolResult:
        """跑命令。**实际执行由引擎注入**，因为要过安全闸门。

        这里只做占位 —— 引擎会把 ``executor`` 替换进来。
        """
        return ToolResult(False, "run 需要引擎注入执行器")

    def _t_done(self, c: ToolCall) -> ToolResult:
        return ToolResult(True, str(c.get("summary", "") or "完成。"))

    # ---------------------------------------------------------- 工具

    def _clip(self, text: str) -> str:
        if len(text) <= self.max_output:
            return text
        head = text[: self.max_output * 2 // 3]
        tail = text[-self.max_output // 3:]
        return f"{head}\n…（输出过长，中间省略）…\n{tail}"


def _name_match(rel: str, pattern: str) -> bool:
    import fnmatch

    p = pattern.replace("\\", "/")
    if fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(rel.split("/")[-1], p):
        return True
    # 支持 **/*.py 这种
    if p.startswith("**/"):
        return fnmatch.fnmatch(rel.split("/")[-1], p[3:])
    return False


def _nearby(text: str, find: str, span: int = 6) -> str:
    """找不到原文时，找一段最像的回来。

    为什么值得写得这么啰嗦：这个提示直接把「再读一遍整个文件」
    压成「看这三行，是不是这里」—— 每省一轮就省一次完整的模型往返。
    而模型「记错原文」是最高频的失败，所以这条路径值得做扎实。

    >> 第一版只拿首行的前 40 字去精确匹配，结果「记错了几个字」
       （比如把 `a - b` 记成 `a + b`）就一条提示都给不出来。<<
    现在按「整行 → 逐步缩短前缀 → 最长的 token」三级退让。
    """
    lines = [ln for ln in find.splitlines() if ln.strip()]
    if not lines:
        return ""
    hay = text.splitlines()

    first = lines[0].strip()
    keys: list[str] = []

    # 1) 整行（去掉缩进，模型经常把缩进记错）
    keys.append(first)
    # 2) 逐步缩短前缀
    for n in (40, 24, 14, 8):
        if len(first) > n:
            keys.append(first[:n])
    # 3) 最长的那个 token —— 变量名、函数名通常最独特
    tokens = sorted(re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", find),
                    key=len, reverse=True)
    keys.extend(tokens[:2])

    for key in keys:
        if len(key) < 4:
            continue
        for i, ln in enumerate(hay):
            if key in ln:
                lo = max(0, i - 1)
                hi = min(len(hay), i + span)
                return "\n".join(
                    f"{lo + j + 1:>5}  {hay[lo + j]}" for j in range(hi - lo))
    return ""


__all__ = ["TOOL_SPEC", "TOOL_DEFS", "tool_schemas", "ToolBox", "ToolCall",
           "ToolResult", "WRITE_TOOLS", "RUN_TOOLS", "parse_tool_call"]
