"""MCP（Model Context Protocol）接入。

为什么做这个
------------
用户说得直白：「工具越多，能力越无限放大」。手写技能是有限的路 ——
GitHub 上别人写好的 GitHub / 数据库 / 浏览器工具成千上万，
**接上 MCP 就能直接用，不必重写**。

协议长什么样（2026 现状）
--------------------------
MCP = JSON-RPC 2.0 over stdio。客户端做的事很少，但每一步都不能错：

    1. 用配置里的 command/args 拉起 server 子进程
    2. ``initialize`` 握手，双方交换协议版本与能力 —— **不做这步后续全失败**
    3. ``notifications/initialized``
    4. ``tools/list`` 拿到工具名/描述/inputSchema（inputSchema 已经是
       JSON Schema，和各家 function calling 的格式天然对齐）
    5. 模型要调工具时 ``tools/call``，把结果回灌进对话继续

为什么每个 server 跑在自己的线程里（重要，别改回去）
------------------------------------------------------
anyio 的 context manager（stdio_client / ClientSession）有个硬约束：
**必须在创建它的那个 task 里退出**，否则抛
``Attempted to exit cancel scope in a different task``，
而且这个错是在**关连接时**才炸，会把整段调用方代码连带崩掉。

试过在同一个事件循环里用锁串行化 —— 没用：
调用方（引擎、界面、API）各自在不同 task 里，加锁只保证不并发，
不保证「创建和退出是同一个 task」，照样炸。

所以每个 server 一个独立线程 + 独立事件循环，
主循环只通过 ``run_coroutine_threadsafe`` 跨线程通信。
这样每个 server 的 asyncio 资源**从生到死都在同一个线程的同一个循环里**，
anyio 的约束天然满足。

其他设计取舍
------------
- **懒连接**：不在启动时全连。启动就拉起所有 server 会拖慢双击启动
  （本项目硬约束：0.5 秒内屏幕上要有东西）。
- **结果一律截断**：MCP 工具可能返回整本书。上下文是最贵的资源。
- **超时兜底**：第三方 server 卡住不能拖垮 Agent（宁可回一句"超时了"）。
"""

from __future__ import annotations

import asyncio
import atexit
import hashlib
import importlib.util
import json
import os
import shutil
import sys
import threading
import time
import tempfile
from dataclasses import dataclass, field
from collections import deque
from pathlib import Path
from typing import Any

from .logging_setup import get_logger

log = get_logger("mcp")

#: 单个工具结果最多回灌多少字符（约 2000 token）
RESULT_CHAR_LIMIT = 6000

#: 握手/列工具最多等多久（秒）。第三方进程不可控，别让它拖死 Agent。
HANDSHAKE_TIMEOUT = 30.0

#: 项目根（wda 包的上一级）。
#: 所有「配置里的相对路径」都以它为基准 —— 这样整个项目换个目录、
#: 换台机器，MCP 不用改一行配置。
ROOT_DIR = Path(__file__).resolve().parent.parent


def _default_runtime_dir() -> Path:
    """npx / uvx 的包缓存与产物目录。

    >> 默认跟着项目走，不写死 D:\\Agent <<
    原先是 ``D:\\Agent\\mcp-runtime``：项目一挪、或者把项目拷给别人，
    这个目录还是老路径，Node 包找不到 → 表现为「Connection closed」，
    看起来像网络问题，实际是路径问题。
    现在默认 ``<项目根>/数据/mcp-runtime``，只有显式设 WDA_MCP_DIR 才改。
    """
    override = os.environ.get("WDA_MCP_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return ROOT_DIR / "数据" / "mcp-runtime"


RUNTIME_DIR = _default_runtime_dir()

#: 工具清单缓存。把「有哪些工具」和「子进程在不在跑」解耦。
#:
#: >> 为什么必须有它 <<
#: 每轮对话都得让模型看见 MCP 工具的 schema，而 list_tools 必须先有一个
#: 活着的子进程 —— npx 冷启动实测 10~20 秒。于是「随便打个招呼」也要
#: 付一次全量拉起，用户看到的就是「双击启动慢」和「聊两句就卡」。
#: 清单落盘之后，工具箱只读盘、不起进程；真要用某个工具时才走
#: call() → _ask() → _host_for() 懒连接。这与本模块开头写的
#: 「懒连接：不在启动时全连」是同一个决定，之前只在启动侧落实了。
MANIFEST_PATH = ROOT_DIR / "数据" / "mcp-manifest.json"
MANIFEST_VERSION = 1

#: 配置里可用的占位符。写绝对路径 = 换机器就废，写占位符才跟着项目走。
PLACEHOLDERS = {
    "ROOT": lambda: str(ROOT_DIR),
    "PROJECT": lambda: str(ROOT_DIR),
    "MCP_DIR": lambda: str(RUNTIME_DIR),
    "HOME": lambda: str(Path.home()),
}


def expand_placeholders(text: str) -> str:
    """展开 ``${ROOT}`` / ``${MCP_DIR}`` / ``${HOME}``，再展开环境变量。

    兼容 ``%ROOT%`` 写法：用户在 Windows 上习惯百分号。
    """
    value = str(text or "")
    for key, provider in PLACEHOLDERS.items():
        value = value.replace("${" + key + "}", provider())
        value = value.replace("%" + key + "%", provider())
    return os.path.expandvars(value)


_NPX_NAMES = {"npx", "npx.cmd", "npx.exe"}
_UVX_NAMES = {"uvx", "uvx.exe"}


def _candidate_bins(name: str) -> list[Path]:
    """npx / uvx 可能出现的位置（按优先级）。"""
    stem = "uvx" if name in _UVX_NAMES else "npx"
    out: list[Path] = []

    found = shutil.which(stem) or shutil.which(stem + ".cmd")
    if found:
        out.append(Path(found))

    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                 os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                 os.environ.get("LOCALAPPDATA", "")):
        if base:
            out.append(Path(base) / "nodejs" / f"{stem}.cmd")
            out.append(Path(base) / "Programs" / "Python" / "Scripts" / f"{stem}.exe")

    # WorkBuddy / 其他工具自带的 node：版本号会变，所以用通配找。
    home = Path.home()
    for rel in (
        f".workbuddy/binaries/node/versions/*/{stem}.cmd",
        f".workbuddy/binaries/node/versions/*/{stem}",
        f".nvm/current/{stem}.cmd",
        f"AppData/Roaming/npm/{stem}.cmd",
        f"AppData/Local/Programs/Python/Python3*/Scripts/{stem}.exe",
        f"AppData/Local/Programs/Python/Python3*/Scripts/{stem}",
    ):
        try:
            out.extend(sorted(home.glob(rel), reverse=True))
        except OSError:
            continue
    return out


def find_launcher(name: str) -> str:
    """找一个可执行的 npx / uvx，找不到返回空串。"""
    for candidate in _candidate_bins(name):
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    return ""


def resolve_command(command: str) -> str:
    """把配置里的 command 解析成真正能执行的东西。

    >> 换机器/换 node 版本不该让 MCP 全废 <<
    旧配置里存的是 ``C:/Users/Administrator/.workbuddy/binaries/node/
    versions/22.22.2-6/npx.cmd`` —— 路径里带版本号，升级一次就失效。
    这里按 basename 判别：只要写的是 npx / uvx，就现场找一个能用的；
    配置里的绝对路径还有效时优先用它（尊重用户的显式选择）。
    """
    raw = expand_placeholders(command).strip()
    if not raw:
        return ""
    name = Path(raw).name.lower()
    if name in _NPX_NAMES or name in _UVX_NAMES:
        if os.path.isabs(raw) and Path(raw).is_file():
            return raw
        found = find_launcher(name)
        if found:
            if os.path.isabs(raw) and os.path.normcase(raw) != os.path.normcase(found):
                log.warning(
                    "MCP 命令路径已失效，自动改用可用的 %s（原配置：%s）", found, raw
                )
            return found
        log.warning(
            "找不到 %s：装 Node.js（npx）或 uv（uvx），"
            "或把配置里的 command 写成可执行文件的绝对路径", name
        )
        return raw
    if os.path.isabs(raw):
        return raw
    if os.sep in raw or "/" in raw:
        # 相对项目根的路径（.venv/Scripts/python.exe）
        return str(ROOT_DIR / raw)
    return raw


def _with_launcher_path(command: str, env: dict[str, str]) -> dict[str, str]:
    """npx/uvx 所在目录要进 PATH —— 否则它们自己拉起的 node/uv 找不到。"""
    if not command or not os.path.isabs(command):
        return env
    folder = str(Path(command).parent)
    current = env.get("PATH") or os.environ.get("PATH", "")
    parts = current.split(os.pathsep) if current else []
    if os.path.normcase(folder) not in {os.path.normcase(p) for p in parts if p}:
        env["PATH"] = folder + (os.pathsep + current if current else "")
    return env


@dataclass
class MCPServerConfig:
    """一个 MCP server 的配置。字段与各家 client 的 JSON 约定一致。"""

    name: str
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    #: HTTP 形态的 server（SSE / streamable http）留空则走 stdio
    url: str = ""
    #: 截图之类产物往哪放（给 browser_take_screenshot 用）。留空=不指定。
    output_dir: str = ""
    #: 显式指定工作目录。相对路径按**项目根**解析 ——
    #: server 常要 cwd 才能找到自己的模块（相对路径 + 换进程 = 找不到）。
    cwd: str = ""
    headers: dict[str, str] = field(default_factory=dict, repr=False)

    @classmethod
    def from_dict(cls, name: str, raw: dict[str, Any]) -> "MCPServerConfig":
        # 所有字符串字段都先展开占位符与环境变量：
        # 配置里写 ${ROOT} 才能在换目录后继续用。
        resolved = {str(k): expand_placeholders(str(v))
                    for k, v in (raw.get("env") or {}).items()}
        cwd = expand_placeholders(str(raw.get("cwd") or "")).strip()
        if cwd and not os.path.isabs(cwd):
            cwd = str(ROOT_DIR / cwd)
        command = resolve_command(str(raw.get("command") or ""))
        args = [expand_placeholders(str(a)) for a in (raw.get("args") or [])]
        output_dir = expand_placeholders(str(raw.get("output_dir") or ""))
        if output_dir and not os.path.isabs(output_dir):
            output_dir = str(ROOT_DIR / output_dir)

        # >> 不要替 Playwright 指定浏览器缓存目录 <<
        # 曾经把它设成「项目内 数据/mcp-runtime/browsers」：项目一挪，
        # 缓存就找不到了，报「chrome-for-testing is not installed」，
        # 用户看到的是「浏览器坏了」，实际是缓存路径换了。
        # 交给 Playwright 用用户级默认缓存（%LOCALAPPDATA%/ms-playwright），
        # 它本来就是为跨项目复用设计的。
        resolved = _with_launcher_path(command, resolved)
        return cls(
            name=name,
            command=command,
            args=args,
            env=resolved,
            enabled=bool(raw.get("enabled", True)),
            url=expand_placeholders(str(raw.get("url") or "")),
            output_dir=output_dir,
            cwd=cwd,
            headers={str(k): expand_placeholders(str(v))
                     for k, v in (raw.get("headers") or {}).items()},
        )


@dataclass
class MCPTool:
    """从 server 发现的工具。名字统一加 ``mcp__<server>__`` 前缀 ——
    这是 MCP 社区的通用约定，不加前缀会和本地工具重名（比如两边都有 run）。"""

    server: str
    name: str
    description: str
    schema: dict[str, Any]

    @property
    def qualified_name(self) -> str:
        return f"mcp__{self.server}__{self.name}"

    def to_schema(self) -> dict[str, Any]:
        """转成 OpenAI 兼容的 function calling 规格。"""
        params = self.schema if isinstance(self.schema, dict) else {}
        if isinstance(params.get("inputSchema"), dict) and "type" not in params:
            params = params["inputSchema"]
        return {
            "type": "function",
            "function": {
                "name": self.qualified_name,
                "description": self.description or f"{self.server} 提供的 {self.name}",
                "parameters": params or {"type": "object", "properties": {}},
            },
        }


@dataclass
class MCPProbe:
    """探测结果（给 UI 和「装完自动测一下」用）。"""

    server: str
    ok: bool
    detail: str = ""
    tool_count: int = 0
    tools: list[str] = field(default_factory=list)
    error_kind: str = ""


def _flatten_result(result: Any) -> str:
    """把 MCP 的 content 块列表压成一段纯文本。

    官方返回是 ``[TextContent | ImageContent | EmbeddedResource]``，
    对模型来说只有文字有用 —— 图片转成一行说明，不丢信息也不炸上下文。
    """
    parts: list[str] = []
    for block in getattr(result, "content", None) or []:
        kind = getattr(block, "type", "") or ""
        if kind == "text":
            parts.append(str(getattr(block, "text", "") or ""))
        elif kind == "image":
            mime = getattr(block, "mimeType", "") or "image"
            parts.append(f"[图片 {mime}]")
        elif kind == "resource":
            res = getattr(block, "resource", None)
            parts.append(str(getattr(res, "text", "") or f"[资源 {getattr(res, 'uri', '')}]"))
        else:
            parts.append(str(block))
    if not parts:
        try:
            parts.append(json.dumps(result, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            parts.append(str(result))
    return "\n".join(p for p in parts if p).strip()


class _ErrTail:
    """留住 server 最后几行 stderr。

    子进程起不来的真实原因几乎都在 stderr 里（比如
    「xxx is not a valid Git repository」），而原来只报一句
    「宿主线程已停」——用户看不出该改什么。这里把尾巴带进错误里。
    """

    def __init__(self) -> None:
        self.lines: deque[str] = deque(maxlen=30)

    def write(self, text: Any) -> None:
        for line in str(text).splitlines():
            line = line.strip()
            if line:
                self.lines.append(line)

    def flush(self) -> None:
        return None

    def tail(self, n: int = 2) -> str:
        return " / ".join(list(self.lines)[-n:])[:300]


class _ServerHost:
    """一个 MCP server 的宿主：独立线程 + 独立事件循环 + 独立 session。

    **所有 asyncio 资源都在这个线程的循环里创建和退出**，
    这是满足 anyio 约束的唯一可靠办法。
    """

    def __init__(self, cfg: MCPServerConfig) -> None:
        self.cfg = cfg
        self.loop = asyncio.new_event_loop()
        self.session: Any = None
        self.error = ""
        #: 子进程 stderr 落到临时文件里 —— anyio 要真实文件描述符，
        #: 内存里的 StringIO 没有 fileno()，会报 '_ErrTail' object has no attribute 'fileno'。
        self._errfile = tempfile.TemporaryFile(mode="w+b")
        self._ready = threading.Event()
        self._stop_requested = threading.Event()
        #: 会话主任务。关停时cancel 它而不是硬停 loop ——
        #: 硬停会让 anyio 的 cancel scope 退不出来（见 stop() 里的说明）。
        self._main_task: asyncio.Task | None = None
        self._thread = threading.Thread(
            target=self._serve, name=f"mcp-{cfg.name}", daemon=True)
        self._thread.start()
        # npx 冷启动实测要 10~20 秒（它要先解析包），
        # 所以这里等的是「握手完成」而不是「线程起来」。
        if not self._ready.wait(timeout=HANDSHAKE_TIMEOUT):
            # 还没好也别急着放弃：线程可能在超时后才连上，
            # 后续 request() 会再检查一次。
            log.debug("MCP %s 启动超过 %ds，继续等",
                      cfg.name, HANDSHAKE_TIMEOUT)

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()

    def _stderr_tail(self, n: int = 2) -> str:
        """子进程最后的 stderr。读不出来就返回空串 —— 不能因为日志读失败再崩一次。"""
        try:
            self._errfile.flush()
            self._errfile.seek(0)
            text = self._errfile.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            return ""
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        return " / ".join(lines[-n:])[:300]

    def _serve(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._session_forever())
        except asyncio.CancelledError:
            # stop() 里cancel 主任务走的就是这条路 —— 这是**正常关停**，
            # 不是错误。别把它记成 error。
            pass
        except Exception as exc:  # noqa: BLE001
            self.error = str(exc)
            self._ready.set()
        finally:
            self._main_task = None
            self.session = None
            self._ready.set()
            try:
                self.loop.run_until_complete(self.loop.shutdown_asyncgens())
            except Exception:  # noqa: BLE001
                pass
            try:
                self.loop.close()
            except Exception:  # noqa: BLE001
                pass

    async def _session_forever(self) -> None:
        self._main_task = asyncio.current_task()
        if self._stop_requested.is_set():
            return
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        if self.cfg.url:
            from contextlib import AsyncExitStack
            from mcp.client import streamable_http as transport

            async with AsyncExitStack() as stack:
                http = getattr(transport, "streamable_http_client", None)
                if http is None:  # SDK 1.x 的旧入口
                    streams = await stack.enter_async_context(
                        transport.streamablehttp_client(self.cfg.url, headers=self.cfg.headers))
                else:
                    kwargs = {}
                    if self.cfg.headers:
                        # SDK 2.x 使用 httpx2；SDK 1.x 使用 httpx。
                        import httpx
                        client_module = getattr(transport, "httpx2", httpx)
                        kwargs["http_client"] = await stack.enter_async_context(
                            client_module.AsyncClient(headers=self.cfg.headers,
                                                      timeout=client_module.Timeout(30, read=300),
                                                      follow_redirects=False))
                    streams = await stack.enter_async_context(http(self.cfg.url, **kwargs))
                sess = await stack.enter_async_context(ClientSession(streams[0], streams[1]))
                await sess.initialize()
                self.session = sess
                self._ready.set()
                await asyncio.Event().wait()
            return

        # cwd 优先级：配置显式指定 > node_modules 所在目录 > 不设
        # 不设 cwd 的话 npx 找不到本地包，表现为 "Connection closed"
        # （server 压根没起来，很容易被误判成网络问题）
        if self.cfg.cwd:
            cwd = self.cfg.cwd
        elif (RUNTIME_DIR / "node_modules").is_dir():
            cwd = str(RUNTIME_DIR)
        else:
            cwd = None
        params = StdioServerParameters(
            command=self.cfg.command,
            args=self.cfg.args,
            env={**os.environ, **self.cfg.env} if self.cfg.env else None,
            cwd=cwd,
        )
        # 这两个 async with 覆盖本线程的全部生命周期：
        # 进入和退出都在同一个 task，anyio 的约束天然满足。
        try:
            cm = stdio_client(params, errlog=self._errfile)
        except TypeError:  # 老版 SDK 不认 errlog
            cm = stdio_client(params)
        async with cm as (read, write):
            async with ClientSession(read, write) as sess:
                await sess.initialize()
                self.session = sess
                self._main_task = asyncio.current_task()
                self._ready.set()
                await asyncio.Event().wait()

    # -------------------------------------------------------------- 调用

    async def _list_tools(self, session: Any) -> list[Any]:
        from mcp import types

        tools = []
        seen = set()
        page = await session.list_tools()
        while True:
            tools.extend(page.tools or [])
            cursor = getattr(page, "nextCursor", None)
            if not cursor:
                return tools
            if cursor in seen or len(seen) >= 100:
                raise RuntimeError("MCP 工具清单分页未结束或游标重复")
            seen.add(cursor)
            page = await session.list_tools(params=types.PaginatedRequestParams(cursor=cursor))

    def _request_result(self, coro: Any, timeout: float) -> Any:
        try:
            future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        except RuntimeError:
            coro.close()
            raise
        try:
            return future.result(timeout=timeout)
        except TimeoutError:
            future.cancel()
            raise

    def request(self, op: str, timeout: float, *extra):
        """在宿主线程里执行一次操作（同步等结果，由主循环 await）。"""
        if not self._thread.is_alive():
            reason = self._stderr_tail() or self.error
            raise RuntimeError(f"{self.cfg.name} 的宿主线程已停"
                               + (f"：{reason}" if reason else ""))
        # session 还没就绪就再等等 —— npx 冷启动可能比构造线程慢
        if self.session is None:
            self._ready.wait(timeout=timeout)
        session = self.session
        if session is None:
            raise RuntimeError(self.error or f"{self.cfg.name} 还没握手完成")

        if op == "list_tools":
            return self._request_result(self._list_tools(session), timeout)

        if op == "call_tool":
            tool = extra[0]
            args = dict(extra[1]) if len(extra) > 1 and extra[1] else {}
            # 截图默认落到配置里指定的目录 —— 否则它会扔到它自己的工作目录，
            # 用户根本找不到。调用方显式给了 filename 就听调用方的。
            if (self.cfg.output_dir and tool.endswith("take_screenshot")
                    and not args.get("filename")):
                import time as _t

                d = Path(self.cfg.output_dir)
                d.mkdir(parents=True, exist_ok=True)
                args["filename"] = str(
                    d / f"截图-{_t.strftime('%m%d-%H%M%S')}.png")
            result = self._request_result(session.call_tool(tool, arguments=args), timeout)
            return bool(getattr(result, "is_error", getattr(result, "isError", False))), _flatten_result(result)

        raise ValueError(f"未知操作：{op}")

    def stop(self) -> None:
        """停线程 —— 必须**让协程自己正常退出**，不能从外部硬停 loop。

        >> 这里踩过一个坑，值得记下来<<
        原来用 ``self.loop.call_soon_threadsafe(self.loop.stop)``，
        结果退出时刷一屏::

            RuntimeError: Attempted to exit cancel scope in a different
            task than it was entered in

        原因：anyio 的 ``stdio_client`` 内部用 TaskGroup + cancel scope。
        ``loop.stop()`` 让循环在 ``async with`` 的 ``__aexit__`` **执行到一半**时
        被掐断，那个 cancel scope 就永远退不出去了 —— 而报错是**在关停阶段**
        抛的，所以平时调用一切正常，只有关进程/关server 时才炸。
        这类"只在收尾时炸"的错误最容易漏，因为主路径全绿。

        正确做法：记下当前主任务并 cancel 它，让 ``async with`` 有机会
        走完正常的退出流程。
        """
        self._stop_requested.set()
        if not self._thread.is_alive():
            return

        def cancel_main() -> None:
            if self._main_task is not None:
                self._main_task.cancel()

        try:
            self.loop.call_soon_threadsafe(cancel_main)
        except RuntimeError:
            pass
        self._thread.join(timeout=8.0)
        if self._thread.is_alive():
            log.warning("MCP %s 在 8 秒内未完成关闭", self.cfg.name)


def _config_fingerprint(cfg: "MCPServerConfig") -> str:
    """server 的「可执行身份」摘要：命令、参数、地址、环境、cwd 任一变化即失效。

    工具清单必须跟着配置走。换个版本的包、换条 args，工具名和参数
    schema 都可能变；拿旧清单喂给模型，表现是「模型调一个不存在的工具」，
    比没有工具更难查。
    """
    raw = json.dumps({
        "command": cfg.command, "args": cfg.args, "url": cfg.url,
        "cwd": cfg.cwd, "env": cfg.env, "headers": cfg.headers,
    }, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _read_manifest() -> dict[str, Any]:
    """读整份清单缓存。读不出来就当没有 —— 缓存坏了不能拖累启动。"""
    try:
        raw = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001
        log.info("MCP 清单缓存读不出来（按无缓存处理，本次照常现连）：%s", exc)
        return {}
    if not isinstance(raw, dict) or raw.get("version") != MANIFEST_VERSION:
        return {}
    servers = raw.get("servers")
    return servers if isinstance(servers, dict) else {}


def _write_manifest_entry(name: str, fingerprint: str,
                          tools: list["MCPTool"]) -> None:
    """把一个 server 的清单写进缓存文件（整份重写、原子替换）。

    失败只影响「下次能不能免起进程」，不影响本次结果，所以降级不报错。
    """
    data = _read_manifest()
    data[name] = {
        "fingerprint": fingerprint,
        "updated_at": time.time(),
        "tools": [{"name": t.name, "description": t.description,
                   "schema": t.schema} for t in tools],
    }
    payload = {"version": MANIFEST_VERSION, "servers": data}
    try:
        MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = MANIFEST_PATH.with_name(MANIFEST_PATH.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        os.replace(tmp, MANIFEST_PATH)
    except Exception as exc:  # noqa: BLE001
        log.info("MCP 清单缓存写盘失败（下次仍会现连）：%s", exc)


class MCPManager:
    """管理所有 MCP server：加载配置、按需连接、汇总工具、转发调用。"""

    def __init__(self) -> None:
        self._servers: dict[str, MCPServerConfig] = {}
        self._tools: dict[str, list[MCPTool]] = {}
        #: server 名 -> 这份清单是在哪个配置指纹下拿到的。
        #: 没有它就没法判断 `self._tools` 里那份是不是还配得上现在的配置
        #: （见 cached() 的说明）。
        self._tools_fp: dict[str, str] = {}
        #: server 名 -> 宿主线程（见 _ServerHost 的文档，why 独立线程）
        self._hosts: dict[str, _ServerHost] = {}
        #: 本进程内已经试过且没列出工具的 server -> 错误说明。
        #: >> 为什么要有它 <<
        #: 清单缓存没命中时要现连一次；连不上如果每轮都再试，
        #: 一个坏掉的 npx 包就把每句话都拖慢一个握手超时（30 秒）。
        #: 记一次失败，本进程内改用离线清单，配置一变（reload）就重测。
        self._catalog_failed: dict[str, str] = {}
        self._loaded = False

    # -------------------------------------------------------------- 配置

    def load_config(self) -> list[MCPServerConfig]:
        """从配置读 server 列表。读不到就当没有（不能因此启动失败）。"""
        self._servers.clear()
        self._loaded = True
        try:
            from .config import get_config

            raw = getattr(get_config(), "mcp", None)
            servers = getattr(raw, "servers", None) if raw is not None else None
            if not servers:
                return []
            for name, item in servers.items():
                if isinstance(item, dict):
                    cfg = MCPServerConfig.from_dict(str(name), item)
                    # 这里**收全部**，不只收 enabled 的。
                    # 以前只收 enabled，代价是：面板里一点「关闭」，
                    # 这个 server 就从清单里消失，用户再也点不回来 ——
                    # 开关变成了单向门。运行时要不要真的连，是active() 的事。
                    if cfg.command or cfg.url:
                        self._servers[cfg.name] = cfg
            return list(self._servers.values())
        except Exception as exc:  # noqa: BLE001
            log.warning("读 MCP 配置失败（不影响使用）：%s", exc)
            return []

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self.load_config()

    def configured(self) -> list[MCPServerConfig]:
        """全部已配置的 server，**含关闭的** —— 面板要用它显示清单。"""
        self._ensure_loaded()
        return list(self._servers.values())

    def active(self) -> list[MCPServerConfig]:
        """真正该去连的 server（已开启且有可执行入口）。

        运行时**只认这个**，别用 `configured()`。
        两者混用过一次，代价是关闭的 server 照样被起子进程。
        """
        return [c for c in self.configured() if c.enabled]

    # -------------------------------------------------------------- 清单

    def cached(self, name: str) -> list[MCPTool]:
        """这个 server 的工具清单，**不起进程**。

        先看本进程已经发现的，再看盘上的清单缓存。

        >> 两条路径都得核对配置指纹，内存里那份也一样会过期 <<
        用户改了 args、换了包版本，`self._tools` 里躺着的还是旧清单。
        旧清单喂给模型的结果是「它很自信地调用一个已经不存在的工具」，
        比一句「没有这个工具」难查得多。宁可没有，不能给错的。
        """
        cfg = self._servers.get(name)
        if cfg is None:
            # 新进程里还没读过配置时，_servers 是空的。
            # 不补这一句，开机后第一次对话就会把「有 MCP」读成「没有」。
            self._ensure_loaded()
            cfg = self._servers.get(name)
        if cfg is None:
            return []
        fp = _config_fingerprint(cfg)
        live = self._tools.get(name)
        if live is not None:
            return live if self._tools_fp.get(name) == fp else []
        entry = _read_manifest().get(name)
        if not isinstance(entry, dict) or entry.get("fingerprint") != fp:
            return []
        tools: list[MCPTool] = []
        for item in (entry.get("tools") or []):
            if not isinstance(item, dict) or not str(item.get("name") or ""):
                continue
            schema = item.get("schema")
            tools.append(MCPTool(
                server=name,
                name=str(item["name"]),
                description=str(item.get("description") or ""),
                schema=schema if isinstance(schema, dict) else {},
            ))
        if tools:
            self._tools[name] = tools
            self._tools_fp[name] = fp
        return tools

    async def catalog(self, name: str) -> tuple[list[MCPTool], str]:
        """给工具箱用的清单：读得到缓存就不起进程，读不到才现连一次。

        >> 这是「默认不开 MCP」能成立的关键 <<
        原来 build_toolbox 每轮对每个 enabled 的 server 直接 discover，
        等于每句话都把子进程拉一遍。现在模型看见的工具来自盘上清单，
        子进程只在真被调用时（call → _ask → _host_for）才起。
        """
        self._ensure_loaded()
        tools = self.cached(name)
        if tools:
            return tools, ""
        if name in self._catalog_failed:
            return [], self._catalog_failed[name]
        found, err = await self.discover(name)
        if err:
            self._catalog_failed[name] = err
        else:
            self._catalog_failed.pop(name, None)
        return found, err

    def catalog_all(self) -> list[str]:
        """已经连着、随时可聊的 server 名（给状态面板用）。"""
        return sorted(self._tools)

    # -------------------------------------------------------------- 连接

    def _host_for(self, name: str) -> _ServerHost:
        """拿到（或起）某 server 的宿主线程。起线程是同步的，但很短。"""
        h = self._hosts.get(name)
        if h is not None and h.alive:
            return h
        if h is not None:
            # 上一次死了，重开一个
            try:
                h.stop()
            except Exception:  # noqa: BLE001
                pass
        h = _ServerHost(self._servers[name])
        self._hosts[name] = h
        return h

    async def _ask(self, name: str, op: str, timeout: float, *extra):
        """在 server 自己的线程里执行操作，主循环这边 await 结果。

        起子进程是阻塞的，所以用默认线程池 executor 起连接；
        之后的会话调用走 ``run_coroutine_threadsafe`` 回 server 自己的循环。
        """
        loop = asyncio.get_running_loop()
        host = await loop.run_in_executor(None, self._host_for, name)
        return await loop.run_in_executor(
            None, lambda: host.request(op, timeout, *extra))

    def _drop(self, name: str) -> None:
        """停掉一个 server。线程 join 是阻塞的，但很短（最多 5 秒）。

        >> 只允许在**非事件循环**的线程里调用 <<
        `_ServerHost.stop()` 里是 ``thread.join(8s)`` 再 ``join(3s)``，
        同步等最长 11 秒。在事件循环上调它，这 11 秒里 `/api/state`
        不响应、WS 一帧不发、界面卡在「正在思考」—— 看起来像 Agent 死了，
        实际是主循环在等一个不肯退的线程。异步上下文一律用 `_drop_async`。
        """
        h = self._hosts.pop(name, None)
        self._tools.pop(name, None)
        self._tools_fp.pop(name, None)
        if h is not None:
            h.stop()

    async def _drop_async(self, name: str) -> None:
        """`_drop` 的异步版：摘引用在循环上做，停线程丢给线程池。"""
        h = self._hosts.pop(name, None)
        self._tools.pop(name, None)
        self._tools_fp.pop(name, None)
        if h is None:
            return
        try:
            await asyncio.to_thread(h.stop)
        except Exception as exc:  # noqa: BLE001
            # 停不干净只是留一个孤儿子进程，atexit 那一道兜底会收；
            # 不能因此让调用方（往往是超时处理）再炸一次。
            log.info("停 MCP %s 没停干净：%s", name, exc)

    def reload_changed(self) -> None:
        """重读配置，**只停掉「真变了」的 server，其余子进程原地复用**。

        为什么必须有它：面板上开关/安装一个 server 后配置落盘，
        manager 必须看到新配置才「立刻生效」。老做法是整个丢掉
        管理器重建（reset_manager 旧实现）—— 那会把**所有**还在跑的
        server 的引用一起丢掉：界面上工具数瞬间归零（用户看到的就是
        「所有进程都自动停止了」），下次要用还得全量重起 npx（又慢）。
        「开关一个」不该惩罚「其它的」。

        >> diff 的基准是 host.cfg，不是内存里的旧 _servers <<
        写第一版时拿 self._servers 当旧值 —— manager 还没加载过配置
        时它是空 dict，结果**每个** host 都被判「配置变了」全部 drop，
        等于把 bug 原样写了一遍（自测当场抓住）。host 是按它创建
        时的 cfg 起的进程，比较对象就应该是它。
        """
        self.load_config()          # 重新读盘，填充 self._servers
        for name in list(self._hosts):
            h = self._hosts[name]
            cfg = self._servers.get(name)
            if cfg is None or not cfg.enabled or cfg != h.cfg:
                self._drop(name)
        self._tools = {k: v for k, v in self._tools.items() if k in self._servers}
        self._tools_fp = {k: v for k, v in self._tools_fp.items() if k in self._servers}

    async def reload_changed_async(self) -> None:
        """`reload_changed` 的异步版，给请求处理里用。

        面板上点一下开关就走这条路。同步版在循环里 join 线程，
        用户点完开关界面僵十几秒 —— 那是「卡死」投诉的头号来源。
        配置一变，本进程的「连不上」记录同时清掉：用户换的往往就是
        那条让 server 连不上的配置。
        """
        self.load_config()
        self._catalog_failed.clear()
        for name in list(self._hosts):
            h = self._hosts[name]
            cfg = self._servers.get(name)
            if cfg is None or not cfg.enabled or cfg != h.cfg:
                await self._drop_async(name)
        self._tools = {k: v for k, v in self._tools.items() if k in self._servers}
        self._tools_fp = {k: v for k, v in self._tools_fp.items() if k in self._servers}

    async def close(self) -> None:
        """关掉所有 server。子进程和宿主线程一起收。

        串行 join 原来是 N 个 host × 最长 11 秒，退出时整段挂在循环上。
        并发收，最坏一个 host 的时间；而且不再阻塞循环。
        """
        names = list(self._hosts)
        if names:
            await asyncio.gather(*(self._drop_async(n) for n in names),
                                 return_exceptions=True)
        self._tools.clear()
        self._tools_fp.clear()
        # 盘上的清单**故意不清**：下次启动还要靠它免起进程。
        # 清了就等于「关一次软件，MCP 又看不见工具了」。

    # -------------------------------------------------------------- 工具

    async def discover(self, name: str) -> tuple[list[MCPTool], str]:
        """连上某个 server 并列出它的工具。返回 ``(工具, 错误说明)``。"""
        if name not in self._servers:
            return [], f"没有名为「{name}」的 MCP server"
        if not self._servers[name].enabled:
            # 关掉的要能看见但不能连 —— 否则「关闭」只是个装饰。
            return [], f"「{name}」已关闭，先在面板里打开它"

        try:
            resp = await self._ask(name, "list_tools", HANDSHAKE_TIMEOUT)
        except asyncio.TimeoutError:
            await self._drop_async(name)
            return [], f"连不上（超过 {HANDSHAKE_TIMEOUT:.0f} 秒没回应）"
        except Exception as exc:  # noqa: BLE001
            await self._drop_async(name)
            return [], _friendly_error(exc)

        tools = [
            MCPTool(
                server=name,
                name=str(t.name),
                description=str(getattr(t, "description", "") or ""),
                # SDK 各版本字段名不一致：inputSchema / input_schema 都认
                schema=(getattr(t, "inputSchema", None)
                        or getattr(t, "input_schema", None) or {}),
            )
            for t in (resp or [])
        ]
        self._tools[name] = tools
        self._tools_fp[name] = _config_fingerprint(self._servers[name])
        # 清单落盘：下一次不用为了「模型得知道有哪些工具」再起一次进程。
        await asyncio.to_thread(_write_manifest_entry, name,
                                self._tools_fp[name], tools)
        return tools, ""

    async def probe_all(self) -> list[MCPProbe]:
        """探测全部**已启用**的 server —— 这就是「装完自动测一下能不能操控电脑」。

        真去 list_tools 一次，光握手不做事：能列出来就说明子进程起来了、
        协议通了；连不上会给出人话原因。
        **关闭的不进来**：用户点「自测」想看的是「能用的怎么样」，
        把关闭的报成 FAIL 是把状态当错误 —— 面板清单里本来就有开关。
        """
        self._ensure_loaded()
        out: list[MCPProbe] = []
        for cfg in list(self._servers.values()):
            if not cfg.enabled:
                continue
            tools, err = await self.discover(cfg.name)
            if err:
                out.append(MCPProbe(cfg.name, False, err, error_kind=_kind_of(err)))
            else:
                out.append(MCPProbe(cfg.name, True, "正常",
                                    tool_count=len(tools),
                                    tools=[t.qualified_name for t in tools]))
        return out

    async def all_tools(self) -> list[MCPTool]:
        """所有 server 的工具汇总。**没连过的不会自动去连** ——
        启动时全连会拖慢双击；要用到时按 server 名现连。"""
        self._ensure_loaded()
        out: list[MCPTool] = []
        for lst in self._tools.values():
            out.extend(lst)
        return out

    async def tools_of(self, server: str) -> list[MCPTool]:
        """某个 server 的工具；没连过就先连。"""
        if server not in self._tools:
            await self.discover(server)
        return self._tools.get(server, [])

    # -------------------------------------------------------------- 调用

    async def call(self, qualified: str, args: dict[str, Any]) -> tuple[bool, str]:
        """调用一个工具。``qualified`` 是 ``mcp__server__tool`` 形式。

        返回 ``(成功, 文本)``。**绝不抛异常给上层** ——
        工具失败是业务结果，不是程序错误。
        """
        parts = qualified.split("__", 2)
        if len(parts) != 3 or parts[0] != "mcp" or not all(parts[1:]):
            return False, f"不是 MCP 工具：{qualified}"
        server, tool = parts[1], parts[2]

        if server not in self._servers:
            return False, f"没有名为「{server}」的 MCP server"
        if not self._servers[server].enabled:
            return False, f"「{server}」已关闭，先在面板里打开它"

        try:
            is_err, text = await asyncio.wait_for(
                self._ask(server, "call_tool", 120.0, tool, self._prepare_args(server, tool, args)),
                timeout=180.0,
            )
        except asyncio.TimeoutError:
            await self._drop_async(server)
            return False, f"{server} 的 {tool} 超时了"
        except Exception as exc:  # noqa: BLE001
            await self._drop_async(server)
            return False, _friendly_error(exc)

        if len(text) > RESULT_CHAR_LIMIT:
            text = text[:RESULT_CHAR_LIMIT] + f"\n…（太长了，已截断，共 {len(text)} 字）"
        # >> 「返回了一段说错误的话」不等于成功 <<
        # Playwright 这类 server 出错时把 "### Error\nError: ..." 当普通文本
        # 返回，isError 却是 false。直接透传的话，上层看到「调用成功」，
        # 用户看到「截图成功」，磁盘上什么都没有 —— 典型报喜不报忧。
        looks_failed = not is_err and _looks_like_error(text)
        return (not is_err) and not looks_failed, text

    def _prepare_args(self, server: str, tool: str, args: dict[str, Any] | None) -> dict[str, Any]:
        """截图类工具补一个 filename。

        >> 不补就等于「截图成功，但没有文件」<<
        Playwright 的 browser_take_screenshot 不给 filename 时，
        图片以 base64 塞在返回值里；上层只把文本回给模型，
        于是用户拿到一句「截图成功」，磁盘上什么都没有。
        配了 output_dir 就说明用户要文件，这里替他补上。
        """
        prepared = dict(args or {})
        cfg = self._servers.get(server)
        if (cfg is not None and cfg.output_dir
                and tool.endswith("take_screenshot")
                and not str(prepared.get("filename") or "").strip()):
            stamp = time.strftime("%Y%m%d-%H%M%S")
            # >> 必须给绝对路径 <<
            # 相对名会按 **server 的 cwd** 解析，不是按我们配的 output_dir；
            # 实测直接落在项目根目录里，用户既找不到也把目录搞乱。
            folder = Path(cfg.output_dir)
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                log.debug("建截图目录失败（继续交给 server 处理）：%s", exc)
            prepared["filename"] = str(folder / f"screenshot-{stamp}.png")
        return prepared


# ------------------------------------------------------------------ 错误翻译


def _looks_like_error(text: str) -> bool:
    """工具把错误当正文返回时，认得出这是失败。

    只认开头几行：正文里正常引用 "Error:" 这个词不该被误判成失败。
    """
    head = (text or "").lstrip()[:200]
    if head.startswith("### Error"):
        return True
    for line in head.splitlines()[:3]:
        if line.strip().startswith("Error:"):
            return True
    return False


def _friendly_error(exc: Exception) -> str:
    """把第三方进程的原始报错翻成人话。"""
    msg = str(exc)
    low = msg.lower()
    if "no such file or directory" in low or "cannot find the file" in low:
        return "命令找不到 —— 这个 server 依赖的程序没装（比如 npx / node / uvx）"
    if "connection closed" in low:
        return ("连上又断了 —— server 启动即退出。常见原因：包名错、"
                "cwd 不对、或它往 stdout 打了日志")
    if "permission" in low or "access is denied" in low:
        return "权限不足 —— 换个终端以管理员身份试一次"
    if "timed out" in low or "timeout" in low:
        return "连接超时 —— server 可能没启动，或者卡在等输入"
    if "econnrefused" in low or "connection refused" in low:
        return "连接被拒 —— 地址不对，或者服务没跑起来"
    if "json" in low and "decode" in low:
        return "回的不是合法 JSON —— 这可能不是 MCP server（或者它往 stdout 打了日志）"
    if "cancel scope" in low:
        return "server 内部线程崩了 —— 已断开重连"
    return msg[:300] or type(exc).__name__


def _kind_of(err: str) -> str:
    """给 UI 分类用，好显示成不同颜色。"""
    if "命令找不到" in err:
        return "missing_cmd"
    if "超时" in err:
        return "timeout"
    if "不是 MCP server" in err:
        return "not_mcp"
    if "没有名为" in err:
        return "unknown"
    if "连上又断" in err:
        return "crashed"
    return "error"


_MANAGER: MCPManager | None = None
_ATEXIT_REGISTERED = False


def _kill_strays() -> None:
    """退出兜底：MCP server 是本机子进程，父进程没了它们还活着就是孤儿。

    SDK 不外露子进程句柄，所以只能按进程树去找（见模块文档里为什么不用优雅关闭）。
    """
    global _MANAGER
    if _MANAGER is None or not _MANAGER._hosts:
        return
    try:
        import psutil
    except ImportError:
        return
    me = psutil.Process()
    try:
        kids = me.children(recursive=True)
    except psutil.Error:
        kids = []
    killed = 0
    for p in kids:
        try:
            p.kill()
            killed += 1
        except psutil.Error:
            continue
    if killed:
        log.debug("退出时收掉 %d 个 MCP 子进程", killed)


def get_manager() -> MCPManager:
    global _MANAGER, _ATEXIT_REGISTERED
    if _MANAGER is None:
        _MANAGER = MCPManager()
        if not _ATEXIT_REGISTERED:
            atexit.register(_kill_strays)
            _ATEXIT_REGISTERED = True
    return _MANAGER


def reset_manager(disable: str | None = None) -> MCPManager:
    """让面板上的开关/安装**立刻生效**，同时**不牵连其它 server**。

    ``disable`` 是刚被关掉的 server 名：它已经在跑的子进程要**当场停掉**
    —— 不然界面上写着「已关闭」，底下进程还在跑，那是骗用户。

    >> 这里修过一个 T0：老实现直接 ``_MANAGER = None`` 整个重建<<
    注释写着「其余 server 继续复用」，实际把**所有**在跑 server 的
    引用一起丢了 —— 用户点一个开关，全部 server 在界面上「自动停止」，
    下次使用还要全量重起 npx（实测十几秒一个）。现在改为
    ``reload_changed()``：只停真变了的那一个，其余原地复用。

    这是**同步**函数，而 `MCPManager.close()` 是 async。
    所以不能在这里 await —— 调用方在请求处理里；
    diff 与停线程都不需要事件循环。
    """
    global _MANAGER
    mgr = _MANAGER
    if mgr is None:
        return get_manager()
    if disable:
        try:
            mgr._drop(disable)
        except Exception as exc:  # noqa: BLE001
            # 清理失败不该让开关失败 —— 开关写的是配置，不是子进程
            log.debug("停 MCP 子进程 %s 失败（不影响开关结果）：%s", disable, exc)
    try:
        mgr.reload_changed()
    except Exception as exc:  # noqa: BLE001
        # 重载失败时退回老语义：整个重建（至少保证配置生效）。
        # close() 是 async 的不能在这里 await —— 老实现本来就会留下
        # 孤儿子进程，这是降级路径，不是主路径。
        log.warning("MCP 增量重载失败，退回整体重建：%s", exc)
        _MANAGER = None
        return get_manager()
    return mgr


async def reset_manager_async(disable: str | None = None) -> MCPManager:
    """`reset_manager` 的异步版 —— **请求处理里用这个**。

    >> 为什么要单独一条 <<
    同步版里的 `_drop`/`reload_changed` 都要 join 宿主线程（每个最长 11 秒）。
    它们在 `/api/mcp/toggle`、`/api/mcp/install` 的 await 链上被直接调用，
    于是「用户点一下 MCP 开关 → 整个控制台僵十几秒 → 看起来像卡死」。
    异步版把停线程丢进线程池，主循环继续发帧、继续响应。
    """
    global _MANAGER
    mgr = _MANAGER
    if mgr is None:
        return get_manager()
    if disable:
        try:
            await mgr._drop_async(disable)
        except Exception as exc:  # noqa: BLE001
            # 清理失败不该让开关失败 —— 开关写的是配置，不是子进程
            log.debug("停 MCP 子进程 %s 失败（不影响开关结果）：%s", disable, exc)
    try:
        await mgr.reload_changed_async()
    except Exception as exc:  # noqa: BLE001
        log.warning("MCP 增量重载失败，退回整体重建：%s", exc)
        _MANAGER = None
        return get_manager()
    return mgr


#: 常见 MCP server 的预置。**这是「点一下就装上」的清单。**
#:
#: 为什么不做成「教用户写 YAML」：内置能力要是需要用户会写配置才能用，
#: 对普通用户就等于不存在。底层是文件还是数据库都不该露到界面上。
#:
#: ``needs_key`` 的那些**装的时候就要问Key** —— 因为没 Key 装了也是废的，
#: 与其装一个不能用的，不如在安装时就说清楚要什么。
#:
#: ``runtime`` 缺省是 ``npx``（要 Node）。只有 ``python`` 那条是自带的，
#: **不依赖 Node、不联网下载** —— 它存在的意义是让这一页在没有 Node 的机器上
#: 也至少有一条能真连、真调通的东西。一排红和「一条绿 + 六条写明缺什么」
#: 是两种产品：后者用户知道下一步该装什么，前者只知道「这功能是假的」。
PRESETS: tuple[dict[str, Any], ...] = (
    {
        "name": "自检",
        "label": "自带自检（不用装 Node）",
        "why": "验证 MCP 链路本身：echo、现在几点、读写指定目录、认路径",
        "runtime": "python",
        "module": "wda.mcp_demo_server",
    },
    {
        "name": "GitHub",
        "label": "GitHub",
        "why": "读issue、查代码、管 PR",
        "package": "@modelcontextprotocol/server-github",
        "needs_key": "GITHUB_TOKEN",
        "key_url": "https://github.com/settings/tokens",
    },
    {
        "name": "文件系统",
        "label": "文件系统",
        "why": "让 Agent 读写指定目录（跨项目用它）",
        "package": "@modelcontextprotocol/server-filesystem",
        "args": ["."],
    },
    {
        "name": "SQLite",
        "label": "SQLite",
        "why": "直接查本地数据库",
        "package": "@modelcontextprotocol/server-sqlite",
    },
    {
        "name": "抓取网页",
        "label": "网页抓取",
        "why": "把网页转成 Markdown 交给 Agent 读",
        "package": "mcp-server-fetch",
    },
    {
        "name": "记忆",
        "label": "记忆",
        "why": "跨会话记住事实（Knowledge Graph）",
        "package": "@modelcontextprotocol/server-memory",
    },
    {
        # Agent 赛道最容易被追问的一条：工具调用是不是真的能碰到外部世界。
        # 浏览器是最直观的证据 —— 真开页面、真点按钮、真截图。
        "name": "浏览器",
        "label": "浏览器（Playwright）",
        "why": "真开网页、点按钮、截图，端到端任务能当场演示",
        "package": "@playwright/mcp@latest",
    },
    {
        "name": "顺序思考",
        "label": "顺序思考",
        "why": "把多步任务拆成可回看的步骤，便于事后追责",
        "package": "@modelcontextprotocol/server-sequential-thinking",
    },
)


def find_preset(name: str) -> dict[str, Any] | None:
    key = (name or "").strip().lower()
    for p in PRESETS:
        if key and key in (str(p["name"]).lower(), str(p["label"]).lower()):
            return p
    return None


def _npx_path() -> str:
    """找 npx。

    >> 这里踩过一个坑 <<
    只认 PATH 上的 npx 是不够的：Windows 上 npx.cmd 常常只在
    Node 安装目录里，而 PATH 里那个可能指向另一个版本。
    找不到就如实说装不了，**不要拿一个大概率不存在的路径去试** ——
    跑一条注定失败的命令，用户只会看到「不是内部或外部命令」。

    >> 2026-11-22 改走 find_launcher <<
    这个函数原来只看 PATH 和 ``C:/Program Files/nodejs``，而 :func:`find_launcher`
    还认 ``.nvm``、``AppData/Roaming/npm``、WorkBuddy 自带的 node。
    于是出现「我命令行里 npx 能跑，这里却说装不了」—— 同一件事两份查找逻辑。
    """
    return find_launcher("npx") or shutil.which("npx") or shutil.which("npx.cmd") or ""


def _server_python() -> str:
    """自带 MCP server（``python -m wda.mcp_demo_server``）该用哪个解释器。

    >> 为什么不能直接给 sys.executable <<
    打成 exe 之后 ``sys.executable`` 是**AgentTeam自己**，拿它去 ``-m`` 一个
    Python 模块只会再开一个界面。exe 模式回到项目里的 ``.venv``；
    连它都没有就返回空串，让上层如实说「这台机器跑不了自带 server」，
    不要起一个注定死的子进程去换一句「Connection closed」。
    """
    if getattr(sys, "frozen", False):
        for cand in (ROOT_DIR / ".venv" / "Scripts" / "python.exe",
                     ROOT_DIR / ".venv" / "bin" / "python"):
            if cand.is_file():
                return str(cand)
        return ""
    return str(sys.executable or "")


def _bundled_mcp_server() -> Path | None:
    if not getattr(sys, "frozen", False):
        return None
    helper = Path(sys.executable).resolve().parent / "AgentTeam-MCP.exe"
    return helper if helper.is_file() else None


def _has_mcp_package() -> bool:
    """第三方 ``mcp`` 包在不在。

    用 :func:`importlib.util.find_spec` 而不是真 import：这里只要回答
    「装了没有」。把一个带 anyio 钩子的库拉进主进程是另一回事，
    探测不该有副作用（更不该因此把 server 拉起来）。
    """
    try:
        return importlib.util.find_spec("mcp") is not None
    except (ImportError, ValueError) as exc:  # noqa: BLE001
        # find_spec 对残缺的命名空间包会抛这两种。都按「不可用」处理，
        # 但要留痕：不然界面只会说「没装」，用户以为自己机器上装了，说不清。
        log.debug("探测 mcp 包失败，按不可用处理：%s", exc)
        return False


_ENV_TTL = 30.0
_env_cache: dict[str, Any] = {"at": 0.0, "report": None}


def environment_report(*, refresh: bool = False) -> dict[str, Any]:
    """本机能不能装 MCP 预置 —— **全是本地检查，一条网络请求都不发**。

    >> 为什么必须有这个函数 <<
    用户原话（2026-11-22）：「插件市场什么的都是有的，但是就是都用不了」。
    7 个预置全是 npm 包，本机没 Node 时每一条都要点了才知道装不上，
    而界面上每个按钮都是一副能点的样子。
    微信那三条通道早就有 :func:`wechat.status` 报 ready / hint，
    MCP 这一层一直缺 —— 现在补上：**能不能装，在点之前就说**。

    结果缓存 30 秒：这页跟着侧栏刷新会被反复拉，
    而 ``find_launcher`` 一次要摸十几个候选路径（含 glob 用户目录）。
    """
    now = time.time()
    if not refresh and _env_cache["report"] and now - _env_cache["at"] < _ENV_TTL:
        return _env_cache["report"]
    report = {
        "npx": find_launcher("npx"),
        "uvx": find_launcher("uvx"),
        "python": _server_python(),
        "bundled_mcp": bool(_bundled_mcp_server()),
        "mcp_package": _has_mcp_package(),
    }
    _env_cache.update(at=now, report=report)
    return report


#: 装不上时的「怎么补」。**报错要说三件事**：哪里不对、为什么、你能怎么做。
_FIX = {
    "npx": "装 Node.js LTS：https://nodejs.org/ 下载装好，"
           "或命令行 winget install OpenJS.NodeJS.LTS。装完重启AgentTeam，这行自己变绿。",
    "uvx": "装 uv：命令行 .venv\\Scripts\\pip install uv（或 winget install astral-sh.uv），装完重启AgentTeam。",
    "mcp_package": "命令行跑 .venv\\Scripts\\python -m pip install \"mcp>=1.0\"，装完重启AgentTeam。",
    "python": "项目里没有可用的 Python。双击「装环境.py」建一遍 .venv，再重启AgentTeam。",
}


def preset_availability(preset: dict[str, Any],
                        env: dict[str, Any] | None = None) -> dict[str, Any]:
    """这个预置现在装不装得上。返回 ``{runtime, installable, blocker, remedy, also}``。

    >> 为什么不在这里探网络 <<
    ``npx -y`` 第一次要联网下载 npm 包，成不成只有试了才知道，而探一次要几秒 ——
    市场页不该为「也许装不了」付一次等待。这里只报**本地硬前提**
    （有没有 npx、有没有 Python、装没装 mcp 包），联网那一层用 ``also`` 提醒一句，
    真失败了由自测 / probe 那条路说清（那条本来就有 25 秒预算）。
    """
    env = env if env is not None else environment_report()
    runtime = str(preset.get("runtime") or "npx")
    if runtime == "python":
        if env.get("bundled_mcp") and preset.get("module") == "wda.mcp_demo_server":
            return {"runtime": runtime, "installable": True, "blocker": "", "remedy": "",
                    "also": "使用安装包内附的运行环境"}
        if not env.get("python"):
            return {"runtime": runtime, "installable": False,
                    "blocker": "自带的 server 要用本项目的 Python 跑，现在找不到它",
                    "remedy": _FIX["python"], "also": ""}
        if not env.get("mcp_package"):
            return {"runtime": runtime, "installable": False,
                    "blocker": "还没装 Python 包 mcp —— 自带的 server 就是用它写的",
                    "remedy": _FIX["mcp_package"], "also": ""}
        return {"runtime": runtime, "installable": True, "blocker": "", "remedy": "",
                "also": "不依赖 Node、不联网下载，装完点上面的自测真连一次"}
    if not env.get("npx"):
        return {"runtime": runtime, "installable": False,
                "blocker": "本机没有 Node.js（找不到 npx），而这是一个 npm 包",
                "remedy": _FIX["npx"], "also": "另外第一次装要联网下载，十几秒起"}
    return {"runtime": runtime, "installable": True, "blocker": "", "remedy": "",
            "also": "第一次装上要联网下载 npm 包，十几秒起"}


def install_preset(name: str, *, api_key: str = "") -> tuple[bool, str]:
    """把一个预置 server 写进配置并开启。

    返回 ``(成功, 说明)``。**失败时必须说清缺什么**，
    不能只说「失败」—— 那用户没法自己解决。

    >> 为什么现在按 runtime 分流 <<
    原来第一行就是「找不到 npx 就退出」，于是**唯一不依赖 Node 的那条
    （自带的自检 server）也被同一句话挡死** —— 界面上一条都亮不起来。
    现在只有 npx 类预置才要求 npx；Python 类走 ``sys.executable``。
    """
    preset = find_preset(name)
    if preset is None:
        return False, f"没有叫「{name}」的预置 server"

    avail = preset_availability(preset)
    if not avail["installable"]:
        return False, f"{avail['blocker']}　怎么补：{avail['remedy']}"

    need_key = preset.get("needs_key")
    env: dict[str, str] = {}
    if need_key:
        if not api_key.strip():
            return False, (f"这个 server 要一个 {need_key}，现在没有。"
                           f"去 {preset.get('key_url', '')} 生成后填进来。")
        env[need_key] = api_key.strip()

    if avail["runtime"] == "python":
        helper = _bundled_mcp_server() if preset.get("module") == "wda.mcp_demo_server" else None
        entry: dict[str, Any] = {
            "command": str(helper) if helper else _server_python(),
            "args": [] if helper else ["-m", str(preset.get("module") or "wda.mcp_demo_server")],
            # cwd 必须是项目根：`-m wda.xxx` 靠 cwd 找到 wda 这个包。
            "cwd": ".",
            "enabled": True,
        }
    else:
        entry = {
            "command": _npx_path(),
            "args": ["-y", preset["package"], *[str(a) for a in preset.get("args", [])]],
            "enabled": True,
        }
    if env:
        entry["env"] = env

    from .config import save_config
    ok, note = save_config({"mcp": {"servers": {preset["name"]: entry}}})
    if not ok:
        return False, note
    reset_manager()
    return True, f"已装上并开启「{preset['label']}」，{note}"


def config_path() -> str:
    """MCP 配置文件路径（让用户手写配置时知道放哪）。"""
    try:
        from .config import CONFIG_DIR
        return str(CONFIG_DIR / "配置.yaml")
    except Exception:  # noqa: BLE001
        return "配置/配置.yaml"


__all__ = ["MCPManager", "MCPServerConfig", "MCPTool", "MCPProbe",
           "get_manager", "reset_manager", "reset_manager_async", "config_path",
           "RESULT_CHAR_LIMIT", "RUNTIME_DIR", "MANIFEST_PATH", "PLACEHOLDERS",
           "expand_placeholders", "find_launcher", "resolve_command",
           "PRESETS", "find_preset", "install_preset",
           "environment_report", "preset_availability"]
