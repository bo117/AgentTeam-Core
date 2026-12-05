"""DSH 内核适配器 —— 用 ACP 驱动 DeepSeek Harness，而不是自己重写一遍循环。

为什么走这条路
--------------
2026-11-18 用户原话：「你内核直接用 harness，我也不介意。」

自研循环的代价是**每一样能力都要自己追**：上下文压缩、工具编排、
权限、会话恢复、失败重试。DSH 这些都已经做好了，而且它的自动化入口是
标准协议，不需要反编译它的界面：

    @deepseek-ai/dsh-acp
    "Automation-only Agent Client Protocol server for driving
     DeepSeek Harness agents over JSON-RPC stdio"

也就是说：**Python 起一个 node 子进程，按 ACP 发 JSON-RPC 就行。**
实测（2026-11-18，本机 node 22）：

    initialize   -> agentInfo.name = "deepseek-harness-acp"
    session/new  -> sessionId + 模型选项（deepseek-v4-flash / v4-pro）

本文件只做客户端这一层，不改 DSH 一行代码；找不到运行时就如实说缺什么，
不会假装连上了。

和后端其它部分的关系
--------------------
默认不接管主流程：``kernel.backend`` 仍是 ``native``（自研循环）。
要把某一路切到 harness，用 ``DSHClient`` 直接建会话、发 prompt。
这样切换是**可回退**的 —— 出问题改回来就行，不用回滚整个项目。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from .logging_setup import get_logger

log = get_logger("kernel.dsh")

#: ACP 协议版本（initialize 里协商的那个）。
ACP_PROTOCOL_VERSION = 1

#: 单次请求最多等多久。建会话要起一堆插件，比握手慢。
REQUEST_TIMEOUT = 60.0

#: 用户可以用它指定 DSH 运行时目录（里面应有 node_modules/@deepseek-ai/dsh）。
DSH_HOME_ENV = "WDA_DSH_HOME"


def _dsh_manifest(dsh_home: Path) -> Path:
    return dsh_home / "node_modules" / "@deepseek-ai" / "dsh" / "lib" / "bin.js"


def find_dsh_home() -> Path | None:
    """找 DSH 运行时目录。

    只认「里面有 node_modules/@deepseek-ai/dsh/lib/bin.js」的目录 ——
    光有 package.json 不够，那可能只是应用外壳。
    """
    override = os.environ.get(DSH_HOME_ENV, "").strip()
    candidates: list[Path] = []
    if override:
        candidates.append(Path(override).expanduser())
    candidates += [
        Path(r"D:/Agent/dsh-ref-asar/dsh"),
        Path.home() / ".workbuddy" / "dsh",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "dsh" / "resources" / "dsh",
    ]
    for candidate in candidates:
        try:
            if candidate and _dsh_manifest(candidate).is_file():
                return candidate.resolve()
        except OSError:
            continue
    return None


def find_node() -> str:
    """找一个能跑 DSH 的 node。

    DSH 自带清单里写的 nodeVersion 是 24.x，但实测 22.x 也能完成
    握手与建会话；这里只要求「存在」，版本判断交给真正的运行结果 ——
    预先按版本号拦下来，反而会把能用的情况挡在外面。
    """
    found = shutil.which("node") or shutil.which("node.exe")
    if found:
        return found
    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"),):
        candidate = Path(base) / "nodejs" / "node.exe"
        if candidate.is_file():
            return str(candidate)
    home = Path.home()
    for rel in (
        ".workbuddy/binaries/node/versions/*/node.exe",
        ".workbuddy/binaries/node/versions/*/node",
        "AppData/Local/Programs/nodejs/node.exe",
    ):
        try:
            hits = sorted(home.glob(rel), reverse=True)
        except OSError:
            continue
        for hit in hits:
            if hit.is_file():
                return str(hit)
    return ""


@dataclass
class DSHStatus:
    """一次连接的现状。给界面/自检看，不用去猜。"""

    ok: bool = False
    detail: str = ""
    agent: str = ""
    version: str = ""
    node: str = ""
    home: str = ""
    session_id: str = ""
    models: list[str] = field(default_factory=list)


class DSHClient:
    """一个 ``dsh --profile acp`` 子进程 + JSON-RPC 客户端。

    用法::

        client = DSHClient()
        status = await client.start()          # 握手
        sid = await client.new_session(cwd)    # 建会话
        await client.prompt(sid, "看一下这个项目")
        await client.stop()
    """

    def __init__(
        self,
        *,
        on_update: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
        api_key: str = "",
        base_url: str = "",
    ) -> None:
        self.on_update = on_update
        #: 复用本产品已经配好的 DeepSeek 凭据。
        #: DSH 桌面端里存的那把 key 可能早就失效（实测报 invalid），
        #: 但项目配置里这把是能用的；不注入的话「内核搬过来」等于搬了个空壳。
        self.api_key = str(api_key or "").strip()
        self.base_url = str(base_url or "").strip()
        self.home: Path | None = None
        self.node = ""
        self.status = DSHStatus()
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self._stderr: asyncio.Task | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._next_id = 0
        self._stderr_tail: list[str] = []
        self._closed = False

    # ------------------------------------------------------------ 生命周期

    async def start(self) -> DSHStatus:
        """起进程并完成 initialize。失败不抛，``status`` 里说明原因。"""
        home = find_dsh_home()
        node = find_node()
        self.home, self.node = home, node
        self.status.home = str(home or "")
        self.status.node = node

        if home is None:
            self.status.detail = (
                "找不到 DSH 运行时（node_modules/@deepseek-ai/dsh）。"
                f"把它所在目录设成环境变量 {DSH_HOME_ENV} 再试。"
            )
            return self.status
        if not node:
            self.status.detail = "找不到 node。装 Node.js 之后再来。"
            return self.status

        entry = _dsh_manifest(home)
        try:
            env = dict(os.environ)
            if self.api_key:
                env["DEEPSEEK_API_KEY"] = self.api_key
            if self.base_url:
                env["DEEPSEEK_BASE_URL"] = self.base_url
            self._proc = await asyncio.create_subprocess_exec(
                node, str(entry), "--profile", "acp",
                cwd=str(home),
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            self.status.detail = f"起不来 DSH 进程：{exc}"
            return self.status

        self._reader = asyncio.create_task(self._read_stdout())
        self._stderr = asyncio.create_task(self._read_stderr())

        try:
            result = await self._request("initialize", {
                "protocolVersion": ACP_PROTOCOL_VERSION,
                "clientCapabilities": {"fs": {}, "terminal": False},
            })
        except Exception as exc:  # noqa: BLE001
            self.status.detail = f"握手失败：{exc}" + self._stderr_hint()
            await self.stop()
            return self.status

        info = (result or {}).get("agentInfo") or {}
        self.status.ok = True
        self.status.agent = str(info.get("name") or "")
        self.status.version = str(info.get("version") or "")
        self.status.detail = "已连上 DSH"
        log.info("DSH 内核已连上：%s %s", self.status.agent, self.status.version)
        return self.status

    async def stop(self) -> None:
        """关会话、退进程。**任何一步失败都不该把调用方带崩。**"""
        if self._closed:
            return
        self._closed = True
        for future in self._pending.values():
            if not future.done():
                future.cancel()
        self._pending.clear()
        if self._reader is not None:
            self._reader.cancel()
        if self._stderr is not None:
            self._stderr.cancel()
        if self._proc is not None and self._proc.returncode is None:
            try:
                self._proc.terminate()
                await asyncio.wait_for(self._proc.wait(), timeout=5)
            except (asyncio.TimeoutError, ProcessLookupError):
                try:
                    self._proc.kill()
                except ProcessLookupError:
                    pass
            except OSError as exc:
                log.debug("关 DSH 进程时出错（忽略）：%s", exc)
        self._proc = None

    # ------------------------------------------------------------ 会话

    async def new_session(self, cwd: str | Path, *,
                          mcp_servers: list[dict[str, Any]] | None = None) -> str:
        """按绝对路径 cwd 建一个会话，返回 sessionId。

        ``mcp_servers`` 用 ACP 的声明格式（stdio/http），
        这样 DSH 那边的工具和我们这边的 MCP 配置是同一份来源。
        """
        path = Path(cwd).expanduser()
        if not path.is_absolute():
            raise ValueError("会话工作目录必须是绝对路径")
        if not path.is_dir():
            raise ValueError(f"会话工作目录不存在：{path}")
        result = await self._request("session/new", {
            "cwd": str(path),
            "mcpServers": list(mcp_servers or []),
        })
        sid = str((result or {}).get("sessionId") or "")
        if not sid:
            raise RuntimeError(f"DSH 没返回 sessionId：{result!r}")
        self.status.session_id = sid
        self.status.models = _model_values(result or {})
        return sid

    async def prompt(self, session_id: str, text: str) -> dict[str, Any]:
        """发一轮对话。语义更新通过 ``on_update`` 回调流出。"""
        if not session_id:
            raise ValueError("缺少 sessionId")
        return await self._request("session/prompt", {
            "sessionId": session_id,
            "prompt": [{"type": "text", "text": str(text or "")}],
        })

    async def close_session(self, session_id: str) -> None:
        if not session_id:
            return
        await self._request("session/close", {"sessionId": session_id})

    # ------------------------------------------------------------ 协议细节

    async def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        stream = self._proc.stdout
        while True:
            line = await stream.readline()
            if not line:
                break
            raw = line.decode("utf-8", "replace").strip()
            if not raw:
                continue
            try:
                message = json.loads(raw)
            except json.JSONDecodeError:
                log.debug("DSH 输出了一行非 JSON（忽略）：%s", raw[:200])
                continue
            await self._dispatch(message)

    async def _read_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        stream = self._proc.stderr
        while True:
            line = await stream.readline()
            if not line:
                break
            text = line.decode("utf-8", "replace").rstrip()
            if text:
                self._stderr_tail.append(text)
                del self._stderr_tail[:-20]
                log.debug("DSH stderr: %s", text[:300])

    async def _dispatch(self, message: dict[str, Any]) -> None:
        mid = message.get("id")
        if isinstance(mid, int) and mid in self._pending:
            future = self._pending.pop(mid)
            if future.done():
                return
            if "error" in message:
                future.set_exception(RuntimeError(_error_text(message["error"])))
            else:
                future.set_result(message.get("result"))
            return
        # 通知：session/update 之类，交给调用方渲染/落库
        if self.on_update is not None:
            try:
                result = self.on_update(message)
                if asyncio.iscoroutine(result):
                    await result
            except Exception as exc:  # noqa: BLE001
                log.warning("处理 DSH 通知失败（忽略）：%s", exc)

    async def _request(self, method: str, params: dict[str, Any]) -> Any:
        if self._proc is None or self._proc.stdin is None:
            raise RuntimeError("DSH 进程还没起来")
        self._next_id += 1
        mid = self._next_id
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[mid] = future
        payload = json.dumps(
            {"jsonrpc": "2.0", "id": mid, "method": method, "params": params},
            ensure_ascii=False,
        ) + "\n"
        try:
            self._proc.stdin.write(payload.encode("utf-8"))
            await self._proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            self._pending.pop(mid, None)
            raise RuntimeError(f"DSH 进程已经退出：{exc}" + self._stderr_hint()) from exc
        try:
            return await asyncio.wait_for(future, timeout=REQUEST_TIMEOUT)
        except asyncio.TimeoutError as exc:
            self._pending.pop(mid, None)
            raise RuntimeError(
                f"{method} 超过 {REQUEST_TIMEOUT:.0f} 秒没有回应" + self._stderr_hint()
            ) from exc

    def _stderr_hint(self) -> str:
        if not self._stderr_tail:
            return ""
        return "\nDSH 最后几行输出：\n" + "\n".join(self._stderr_tail[-6:])


def _error_text(error: Any) -> str:
    if isinstance(error, dict):
        return str(error.get("message") or error.get("code") or error)
    return str(error)


def _model_values(result: dict[str, Any]) -> list[str]:
    """从 session/new 的 configOptions 里挑出可选模型名，给自检/界面用。"""
    names: list[str] = []
    for option in result.get("configOptions") or []:
        if not isinstance(option, dict) or option.get("category") != "model":
            continue
        for group in option.get("options") or []:
            for item in (group or {}).get("options") or []:
                name = str((item or {}).get("name") or "")
                if name:
                    names.append(name)
    return names



class DSHBackend:
    """把 DSH 当成一个「会思考、会用工具」的后端来用。

    与 ``DSHClient`` 的分工：Client 只管协议，Backend 管**一次问答** ——
    收思考、收正文、把用量记下来，调用方只拿到 ``(ok, text, meta)``。

    凭据：默认复用本产品 ``ai.api_key``（provider=deepseek 时）。
    DSH 桌面端里那把 key 可能早就失效，不注入就是「连上了但一问就报
    Authentication Fails」。
    """

    def __init__(self, *, api_key: str = "", cwd: str | Path = "",
                 on_thought: Callable[[str], None] | None = None,
                 on_step: Callable[[str], None] | None = None) -> None:
        self.api_key = str(api_key or "").strip()
        self.cwd = str(cwd or ROOT_FALLBACK)
        self.on_thought = on_thought
        self.on_step = on_step
        self._client: DSHClient | None = None
        self._session: str = ""
        self.last_error = ""
        self.usage: dict[str, Any] = {}
        self._chunks: list[str] = []

    async def _ensure(self) -> DSHClient:
        if self._client is not None and self._client.status.ok:
            return self._client
        client = DSHClient(on_update=self._on_update, api_key=self.api_key)
        status = await client.start()
        if not status.ok:
            raise RuntimeError(status.detail or "DSH 没起来")
        self._client = client
        self._session = await client.new_session(self.cwd)
        return client

    def _on_update(self, message: dict[str, Any]) -> None:
        if message.get("method") != "session/update":
            return
        update = (message.get("params") or {}).get("update") or {}
        kind = str(update.get("sessionUpdate") or "")
        content = update.get("content")
        text = ""
        if isinstance(content, dict):
            text = str(content.get("text") or "")
        elif isinstance(content, list):
            text = "".join(str((c or {}).get("text") or "") for c in content
                           if isinstance(c, dict))
        if kind == "agent_thought_chunk" and text and self.on_thought:
            self.on_thought(text)
        elif kind == "agent_message_chunk" and text:
            self._chunks.append(text)
        elif kind == "tool_call" and self.on_step:
            title = str(update.get("title") or update.get("toolName") or "调用工具")
            self.on_step(title)
        elif kind == "usage_update":
            self.usage = {"used": update.get("used"), "size": update.get("size")}

    async def ask(self, text: str, *, timeout: float = 300.0) -> tuple[bool, str, dict[str, Any]]:
        """问一轮。失败不抛，``(False, 人话, meta)``。"""
        self._chunks: list[str] = []
        self.last_error = ""
        try:
            client = await self._ensure()
            result = await asyncio.wait_for(
                client.prompt(self._session, text), timeout=timeout
            )
        except Exception as exc:  # noqa: BLE001
            self.last_error = _friendly_dsh_error(exc)
            # 会话可能已经坏了：下次重建，别一直撞同一堵墙
            await self._reset()
            return False, self.last_error, {"error": type(exc).__name__}
        answer = "".join(self._chunks).strip()
        stop = str((result or {}).get("stopReason") or "")
        if not answer:
            answer = "（DSH 已结束这一轮，但没有输出正文）"
        return True, answer, {"stop_reason": stop, "usage": dict(self.usage)}

    async def _reset(self) -> None:
        if self._client is not None:
            await self._client.stop()
        self._client = None
        self._session = ""

    async def close(self) -> None:
        await self._reset()


ROOT_FALLBACK = str(Path(__file__).resolve().parent.parent)


def _friendly_dsh_error(exc: BaseException) -> str:
    """把 DSH 的原始报错翻成能照着做的中文。"""
    msg = str(exc)
    low = msg.lower()
    if "authentication fails" in low or "invalid" in low and "api key" in low:
        return ("DSH 的模型凭据无效：请在 配置/配置.yaml 填一个可用的 "
                "ai.api_key（provider=deepseek），重启后再试。")
    if "not found" in low:
        return ("DSH 调模型返回 Not Found：base_url 或模型名对不上。"
                "本项目只注入 api_key，base_url 交给 DSH 默认值。")
    if "timeout" in low or isinstance(exc, asyncio.TimeoutError):
        return "DSH 这一轮超时了，任务可能还在跑；再问一次会重新建会话。"
    return f"DSH 出错：{msg[:400]}"


__all__ = [
    "ACP_PROTOCOL_VERSION",
    "DSHBackend",
    "DSHClient",
    "DSHStatus",
    "DSH_HOME_ENV",
    "find_dsh_home",
    "find_node",
]
