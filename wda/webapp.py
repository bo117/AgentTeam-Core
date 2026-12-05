"""极简 ASGI 应用 —— 替代 FastAPI。

为什么要自己写
-------------
实测 `import fastapi` 要 **0.61 秒**（它把整个 starlette 拉进来了），
而这个控制台只用它做三件事：几个只读 GET、一道 WebSocket 握手、静态文件。

uvicorn 原生就吃 ASGI，自己写这一百来行，启动能快一倍。
代价是没有 OpenAPI 文档和自动参数校验 —— 这个项目本来也不用。

ASGI 的契约很小，这里写清楚免得以后看不懂
-----------------------------------------
    scope      一个 dict，至少含 type / path / method / query_string / headers
    receive    一个 awaitable，返回
                 {"type": "http.request", "body": b"", "more_body": bool}
                 或 {"type": "websocket.connect"} / {".receive"} / {".disconnect"}
    send       一个 awaitable，收
                 {"type": "http.response.start", "status": int, "headers": [(bytes, bytes)]}
                 然后 {"type": "http.response.body", "body": bytes, "more_body": bool}
                 或 {"type": "websocket.accept"} / {".send", "text": str} / {".close", "code": int}

另外 uvicorn 启动时会先发 **lifespan** 事件，必须应答，
否则日志里会出现「ASGI 'lifespan' protocol appears unsupported」。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import mimetypes
import os
import secrets
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from .config import BUNDLE_ROOT
from .logging_setup import get_logger

log = get_logger("webapp")

#: 分块读文件的大小。别一次性 read_bytes —— 用户下载一个 20MB 的表格，
#: 那就是一次 20MB 的内存尖峰。
_CHUNK = 256 * 1024


# ================================================================== 响应


class Response:
    """手写 ASGI 最烦的是拼 header，这里收一道口。"""

    __slots__ = ("status", "body", "content_type", "file_path", "download_name",
                 "close_conn", "headers")

    def __init__(
        self,
        *,
        status: int = 200,
        body: bytes = b"",
        content_type: str = "text/plain; charset=utf-8",
        file_path: Path | None = None,
        download_name: str = "",
        #: 发完就关掉 TCP 连接。
        #:
        #: >> 为什么需要这个开关 <<
        #: 整合版前端（/app/*）响应完之后，浏览器复用同一条 keep-alive
        #: 连接发下一个请求，**服务端不响应** —— 连续请求全挂住。
        #: 单独一个请求能过，连续请求就死，看起来像「服务器只处理一次就废了」。
        #: 实测加上 `connection: close` 后连测三次都正常。
        #: 静态文件多一个小开销（每个文件重连一次），换来的是能用。
        close_conn: bool = False,
        headers: list[tuple[str, str]] | None = None,
    ) -> None:
        self.status = status
        self.body = body
        self.content_type = content_type
        self.file_path = file_path
        self.download_name = download_name
        self.close_conn = close_conn
        self.headers = headers or []

    # ---------------------------------------------------------- 构造

    @classmethod
    def json(cls, obj: Any, *, status: int = 200,
             headers: list[tuple[str, str]] | None = None) -> Response:
        return cls(
            status=status,
            body=json.dumps(obj, ensure_ascii=False).encode("utf-8"),
            content_type="application/json; charset=utf-8",
            headers=headers,
        )

    @classmethod
    def html(cls, text: str, *, status: int = 200) -> Response:
        return cls(status=status, body=text.encode("utf-8"),
                   content_type="text/html; charset=utf-8")

    @classmethod
    def text(cls, text: str, *, status: int = 200) -> Response:
        return cls(status=status, body=text.encode("utf-8"))

    @classmethod
    def file(cls, path: Path, *, content_type: str = "", download_name: str = "",
             close_conn: bool = False,
             headers: list[tuple[str, str]] | None = None) -> Response:
        """发一个磁盘文件。

        >> `close_conn` 必须在这里也声明一份 <<
        我给 `__init__` 加了 `close_conn`，却忘了这个 classmethod——
        它内部调 `cls(...)` 时不转发，于是传进来就是
        `TypeError: Response.file() got an unexpected keyword argument 'close_conn'`。
        **加参数要顺着调用链一路加，只加一头等于没加。**
        """
        return cls(
            file_path=path,
            content_type=content_type or (mimetypes.guess_type(path.name)[0]
                                          or "application/octet-stream"),
            download_name=download_name,
            close_conn=close_conn,
            headers=headers,
        )

    @classmethod
    def error(cls, status: int, detail: str) -> Response:
        return cls.json({"ok": False, "detail": detail}, status=status)

    # ---------------------------------------------------------- 发送

    async def send(self, send: Callable[[dict], Awaitable[None]]) -> None:
        headers = [
            (b"content-type", self.content_type.encode("latin-1", "replace")),
            (b"cache-control", b"no-store"),
        ]
        headers.extend((k.encode("latin-1", "replace"), v.encode("latin-1", "replace"))
                       for k, v in self.headers)
        if self.download_name:
            from urllib.parse import quote

            headers.append((
                b"content-disposition",
                f"attachment; filename*=UTF-8''{quote(self.download_name)}".encode("latin-1"),
            ))
        if self.close_conn:
            headers.append((b"connection", b"close"))

        if self.file_path is not None:
            try:
                size = self.file_path.stat().st_size
            except OSError:
                await Response.error(404, "文件不存在").send(send)
                return
            headers.append((b"content-length", str(size).encode()))
            await send({"type": "http.response.start", "status": self.status, "headers": headers})

            # 分块读，且丢线程池 —— 读盘是阻塞调用，别堵事件循环
            try:
                with self.file_path.open("rb") as fh:
                    while True:
                        chunk = await asyncio.to_thread(fh.read, _CHUNK)
                        if not chunk:
                            break
                        await send({"type": "http.response.body", "body": chunk,
                                    "more_body": True})
            except OSError as exc:
                log.warning("读文件失败 %s：%s", self.file_path, exc)
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return

        headers.append((b"content-length", str(len(self.body)).encode()))
        await send({"type": "http.response.start", "status": self.status, "headers": headers})
        await send({"type": "http.response.body", "body": self.body})


class EventStream:
    """把异步文本块写成 text/event-stream。断开时由 ASGI 取消生成器。"""

    def __init__(self, chunks) -> None:
        self._chunks = chunks

    async def send(self, send) -> None:
        await send({
            "type": "http.response.start",
            "status": 200,
            "headers": [
                (b"content-type", b"text/event-stream; charset=utf-8"),
                (b"cache-control", b"no-cache"),
                (b"x-accel-buffering", b"no"),
            ],
        })
        try:
            async for chunk in self._chunks:
                data = chunk.encode("utf-8") if isinstance(chunk, str) else chunk
                await send({"type": "http.response.body", "body": data, "more_body": True})
        finally:
            await send({"type": "http.response.body", "body": b"", "more_body": False})


# ================================================================== 静态文件


#: 静态文件根目录：`wda/web/`。
#:
#: >> 为什么用 `__file__` 算，不引用 local_ws 里的 WEB_DIR <<
#: `local_ws` 会 import `webapp`，反过来 import 就是循环依赖。
#: 用 `__file__` 定位一次，两个模块各算各的，结果一样。
WEB_STATIC_ROOT = BUNDLE_ROOT / "wda" / "web"

#: 新版 React 前端的构建产物目录。存在时优先于旧前端提供服务；
#: 回滚 = 删掉这个目录，旧前端立刻恢复，不需要改代码。
WEB_NEXT_ROOT = BUNDLE_ROOT / "wda" / "web_next"


def _serve_from_root(根: Path, path: str) -> Response | None:
    """把 URL 路径映射到指定根目录下的真实文件。找不到返回 None。"""
    if not path or path == "/":
        return None

    相对 = path.lstrip("/")
    if not 相对:
        return None

    try:
        根 = 根.resolve()
        目标 = (根 / 相对).resolve()
    except (OSError, ValueError):
        return None

    # 目录 -> 补 index.html
    if 目标.is_dir():
        目标 = 目标 / "index.html"

    # >> 逃逸检查 <<
    try:
        目标.relative_to(根)
    except ValueError:
        log.warning("拒绝越界的静态请求：%s -> %s", path, 目标)
        return Response.error(403, "不许访问这个路径")

    if not 目标.is_file():
        return None

    后缀 = 目标.suffix.lower()
    类型 = mimetypes.guess_type(目标.name)[0] or ""
    # >> 这几个必须写死 <<
    # `mimetypes` 在 Windows 上对 .js 可能给出 `text/plain`，
    # 而浏览器拿到 `text/plain` 的 module 脚本**直接不执行**，
    # 控制台只报一句 MIME 错 —— 很容易被当成「脚本写错了」。
    if 后缀 in (".js", ".mjs"):
        类型 = "text/javascript; charset=utf-8"
    elif 后缀 == ".css":
        类型 = "text/css; charset=utf-8"
    elif 后缀 in (".html", ".htm"):
        类型 = "text/html; charset=utf-8"
    elif 后缀 == ".json":
        类型 = "application/json; charset=utf-8"
    elif 后缀 == ".svg":
        类型 = "image/svg+xml"
    elif not 类型:
        类型 = "application/octet-stream"

    return Response.file(目标, content_type=类型, close_conn=True)


def _serve_web_static(path: str) -> Response | None:
    """静态文件调度：新版前端目录优先，找不到回退旧前端目录。

    回滚方式：删掉 `wda/web_next/`，旧界面立刻恢复。
    """
    shell = _serve_shell_dist(path)
    if shell is not None:
        return shell
    for 根 in (WEB_NEXT_ROOT, WEB_STATIC_ROOT):
        resp = _serve_from_root(根, path)
        if resp is not None:
            return resp
    return None


def _shell_dist_root() -> Path | None:
    """界面构建目录。默认是项目里的 ui/dist，也可以用 WDA_SHELL_DIST 指到别处。"""
    raw = os.environ.get("WDA_SHELL_DIST", "").strip()
    root = Path(raw) if raw else Path(__file__).resolve().parents[1] / "ui" / "dist"
    try:
        root = root.resolve()
    except OSError:
        return None
    return root if root.is_dir() else None


def _serve_shell_dist(path: str) -> Response | None:
    root = _shell_dist_root()
    if root is None or not path or path == "/":
        return None
    try:
        target = (root / path.lstrip("/")).resolve()
        target.relative_to(root)
    except (OSError, ValueError):
        return None
    if target.is_dir():
        target = target / "index.html"
    if not target.is_file():
        return None
    suffix = target.suffix.lower()
    content_type = {
        ".js": "text/javascript; charset=utf-8",
        ".mjs": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".html": "text/html; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".svg": "image/svg+xml",
        ".woff": "font/woff",
        ".woff2": "font/woff2",
        ".ttf": "font/ttf",
    }.get(suffix) or mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return Response.file(target, content_type=content_type, close_conn=True)


# ================================================================== WebSocket


class WSDisconnect(Exception):
    """客户端断开了。"""


#: 只认这些主机名。
#: 配置层（config.WebConfig._safe_listener）已经禁止非回环监听，
#: 这里再挡一次 Host 头 —— 防的不是「用户配错」，是 **DNS rebinding**：
#: 攻击者把自己的域名解析到 127.0.0.1，浏览器认为同源，
#: 请求就会带着 `Host: evil.com:8848` 打进来。只听 127.0.0.1 挡不住这种。
_LOCAL_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1"})


def _header_map(scope: dict) -> dict[str, str]:
    """把 ASGI 的 [(bytes, bytes)] 头表转成小写字典。"""
    out: dict[str, str] = {}
    for key, value in scope.get("headers") or []:
        try:
            out[key.decode("latin-1").lower()] = value.decode("latin-1")
        except (UnicodeDecodeError, AttributeError):
            continue
    return out


def _host_name(value: str) -> str:
    """从 Host / Origin 里取主机名（去端口、去方括号、小写）。"""
    raw = (value or "").strip()
    if not raw:
        return ""
    from urllib.parse import urlsplit

    try:
        return (urlsplit("//" + raw).hostname or "").lower()
    except ValueError:
        return ""


_AUTH_COOKIE = "agentteam_session"
_AUTH_PUBLIC_PATHS = frozenset({
    "/", "/index.html", "/styles.css", "/app.js", "/avatar.svg",
    "/release.json", "/agentteam-ui.png", "/agentteam.png", "/agentteam.ico",
    "/server-auth.js", "/health", "/ready",
})


class ServerAuth:
    def __init__(self, token: str) -> None:
        if len(token.strip()) < 32:
            raise ValueError("服务器模式要求至少 32 位访问令牌")
        self._key = hashlib.sha256(token.encode("utf-8")).digest()
        self._sessions: dict[str, float] = {}
        self._attempts: dict[str, list[float]] = {}

    @staticmethod
    def server_mode() -> bool:
        return os.environ.get("WDA_SERVER_MODE", "").strip() == "1"

    @staticmethod
    def configured_token() -> str:
        return os.environ.get("WDA_WEB_TOKEN", "").strip()

    def authenticated(self, scope: dict) -> bool:
        cookie = ""
        for key, value in scope.get("headers") or []:
            if key.decode("latin-1").lower() == "cookie":
                cookie = value.decode("latin-1")
                break
        for item in cookie.split(";"):
            name, _, value = item.strip().partition("=")
            if name != _AUTH_COOKIE:
                continue
            raw, _, signature = value.partition(".")
            expected = hmac.new(self._key, raw.encode("utf-8"), hashlib.sha256).hexdigest()
            if not signature or not hmac.compare_digest(signature, expected):
                return False
            expires = self._sessions.get(raw, 0)
            if expires < time.time():
                self._sessions.pop(raw, None)
                return False
            return True
        return False

    def allow_login(self, peer: str) -> bool:
        now = time.time()
        recent = [stamp for stamp in self._attempts.get(peer, []) if now - stamp < 300]
        self._attempts[peer] = recent
        return len(recent) < 10

    def login(self, token: str, peer: str, secure: bool) -> Response | None:
        if not self.allow_login(peer):
            return Response.error(429, "尝试次数过多，请五分钟后再试")
        supplied = hashlib.sha256(token.encode("utf-8")).digest()
        if not hmac.compare_digest(supplied, self._key):
            now = time.time()
            self._attempts.setdefault(peer, []).append(now)
            return Response.error(401, "访问令牌不正确")
        self._attempts.pop(peer, None)
        now = time.time()
        raw = secrets.token_urlsafe(32)
        signature = hmac.new(self._key, raw.encode("utf-8"), hashlib.sha256).hexdigest()
        self._sessions[raw] = now + 12 * 3600
        self._sessions = {key: expiry for key, expiry in self._sessions.items()
                          if expiry > now}
        cookie = f"{_AUTH_COOKIE}={raw}.{signature}; Path=/; HttpOnly; SameSite=Strict; Max-Age=43200"
        if secure:
            cookie += "; Secure"
        return Response.json({"ok": True}, headers=[("set-cookie", cookie)])

    def logout(self, scope: dict) -> Response:
        cookie = ""
        for key, value in scope.get("headers") or []:
            if key.decode("latin-1").lower() == "cookie":
                cookie = value.decode("latin-1")
                break
        for item in cookie.split(";"):
            name, _, value = item.strip().partition("=")
            if name == _AUTH_COOKIE:
                self._sessions.pop(value.partition(".")[0], None)
        secure = (scope.get("scheme") == "https" or
                  _header_map(scope).get("x-forwarded-proto", "").lower() == "https")
        cookie = f"{_AUTH_COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"
        if secure:
            cookie += "; Secure"
        return Response.json({"ok": True}, headers=[("set-cookie", cookie)])


def _agentbus_worker_path(scope: dict) -> bool:
    return (scope.get('method', '').upper() == 'POST' and
            scope.get('path', '').rstrip('/') in ('/api/agentbus/poll', '/api/agentbus/reply'))


def request_trusted(scope: dict) -> tuple[bool, str]:
    """这个请求是不是可信的本机来源。返回 (可信, 拒绝原因)。

    >> 为什么光靠「只听 127.0.0.1」不够 <<
    界面里的 23 个 POST 接口能改配置、传文件、调 MCP 工具、删数据包，
    而它们原本**没有任何来源校验**。两条攻击路径：

    1. **DNS rebinding**：evil.com 解析到 127.0.0.1，浏览器当成同源，
       请求带着 `Host: evil.com` 进来 —— 监听回环完全拦不住，
       攻击者还能读到响应（同源）。
    2. **CSRF**：任意网页 `fetch('http://127.0.0.1:8848/api/mcp/call',
       {method:'POST', body:'...', mode:'no-cors'})`，
       不需要读响应，副作用已经发生（改模型地址、写文件、删数据包）。

    所以三样一起判：
      · Host 必须是本机名（挡 rebinding）；
      · Origin 有就必须是本机（挡跨站 fetch；没有 Origin 的是 curl /
        地址栏导航，靠 Host 已经够了）；
      · sec-fetch-site 有就必须 same-origin / none（新浏览器的补充信号）。

    少了任何一条，另外两条都还能被绕。别为了「兼容」把 Origin 检查放宽 ——
    正方（界面）永远同源，反方（攻击页）永远跨源。
    """
    headers = _header_map(scope)
    if ServerAuth.server_mode():
        host = (headers.get("host") or "").strip().lower()
        if not host:
            return False, "缺少 Host 头"
        origin = (headers.get("origin") or "").strip()
        if origin:
            if origin.lower() == "null":
                return False, "Origin 为 null"
            from urllib.parse import urlsplit

            try:
                parsed = urlsplit(origin)
                origin_authority = parsed.netloc.lower()
            except ValueError:
                return False, "Origin 格式无效"
            if not parsed.hostname or origin_authority != host:
                return False, f"跨站来源被拒：{origin[:60]}"
        site = (headers.get("sec-fetch-site") or "").strip().lower()
        if site and site not in ("same-origin", "none"):
            return False, f"跨站请求被拒（sec-fetch-site={site}）"
        return True, ""

    host = _host_name(headers.get("host", ""))
    if not host:
        return False, "缺少 Host 头"
    if host not in _LOCAL_HOSTNAMES:
        return False, f"Host 不是本机：{headers.get('host', '')[:60]}"

    origin = (headers.get("origin") or "").strip()
    if origin:
        if origin.lower() == "null":
            # file:// 页面、沙箱 iframe 的 Origin 就是 null
            return False, "Origin 为 null"
        o_host = _host_name(origin.split("://", 1)[-1])
        if o_host not in _LOCAL_HOSTNAMES:
            return False, f"跨站来源被拒：{origin[:60]}"

    site = (headers.get("sec-fetch-site") or "").strip().lower()
    if site and site not in ("same-origin", "none"):
        return False, f"跨站请求被拒（sec-fetch-site={site}）"
    return True, ""


class WS:
    """把 ASGI 的那几条消息包一下，用起来跟 FastAPI 的 WebSocket 差不多。"""

    __slots__ = ("scope", "_receive", "_send", "_accepted", "_closed", "uid")

    def __init__(self, scope: dict, receive: Callable, send: Callable) -> None:
        self.scope = scope
        self._receive = receive
        self._send = send
        self._accepted = False
        self._closed = False
        self.uid = "local-user"

    async def accept(self) -> None:
        # 规范要求先收 websocket.connect 再 accept
        msg = await self._receive()
        if msg.get("type") == "websocket.disconnect":
            raise WSDisconnect()
        await self._send({"type": "websocket.accept"})
        self._accepted = True

    async def receive_text(self) -> str:
        msg = await self._receive()
        if msg.get("type") == "websocket.disconnect":
            raise WSDisconnect()
        text = msg.get("text")
        if text is None:
            text = (msg.get("bytes") or b"").decode("utf-8", "replace")
        return text

    async def receive_json(self) -> Any:
        raw = await self.receive_text()
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            return {}

    async def send_json(self, obj: Any) -> None:
        if self._closed:
            return
        await self._send({
            "type": "websocket.send",
            "text": json.dumps(obj, ensure_ascii=False),
        })

    async def close(self, code: int = 1000) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self._send({"type": "websocket.close", "code": code})
        except Exception as exc:  # noqa: BLE001 - 已经断了就算了
            log.debug("关闭 WebSocket 时出错（忽略）：%s", exc)


# ================================================================== 应用


async def _agentbus_call(action: str, body: dict, *, owner: str = '', token: str = '') -> Response:
    from . import agentbus

    try:
        result = await asyncio.to_thread(agentbus.worker if token else agentbus.host,
                                         token or owner, action, body)
    except PermissionError as exc:
        return Response.error(401, str(exc))
    except LookupError as exc:
        return Response.error(404, str(exc))
    except ValueError as exc:
        return Response.error(400, str(exc))
    return Response.json({'ok': True, **result}, headers=[('cache-control', 'no-store')])


class MiniApp:
    """路由表驱动的极简 ASGI 应用。

    用法跟 FastAPI 差不多：

        app = MiniApp()

        @app.get("/api/status")
        async def status(query):
            return Response.json({"ok": True})

        @app.websocket("/ws")
        async def ws_endpoint(ws):
            await ws.accept()
            ...
    """

    def __init__(self, *, title: str = "", server_token: str = "") -> None:
        self.title = title
        self.routes: list[tuple[str, str]] = []
        self._get: dict[str, Callable[[dict], Awaitable[Response]]] = {}
        self._post: dict[str, Callable[[dict, dict], Awaitable[Response]]] = {}
        self._ws: dict[str, Callable[[WS], Awaitable[None]]] = {}
        self.auth = ServerAuth(ServerAuth.configured_token() or server_token) if ServerAuth.server_mode() else None

    # ---------------------------------------------------------- 注册

    def get(self, path: str):
        def deco(fn: Callable[[dict], Awaitable[Response]]):
            self._get[path] = fn
            self.routes.append(("GET", path))
            return fn

        return deco

    def post(self, path: str):
        """POST 处理器收两个参数：查询串和 JSON 体。

        体解析失败时给空 dict，由处理器自己报错 —— 别在这儿抛，
        否则客户端拿到的是一个没有上下文的 500。
        """
        def deco(fn: Callable[[dict, dict], Awaitable[Response]]):
            self._post[path] = fn
            self.routes.append(("POST", path))
            return fn

        return deco

    def websocket(self, path: str):
        def deco(fn: Callable[[WS], Awaitable[None]]):
            self._ws[path] = fn
            self.routes.append(("WS", path))
            return fn

        return deco

    # ---------------------------------------------------------- 入口

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        kind = scope.get("type", "")
        try:
            if kind == "http":
                # 企业部署的日志/排障要能跨服务追一条请求。入口统一生成，
                # 所有响应（包括 401/403/静态文件）都带同一个 X-Request-ID。
                request_id = uuid.uuid4().hex
                started = time.perf_counter()
                method = (scope.get("method") or "GET").upper()
                path = scope.get("path", "/")

                async def send_with_id(message: dict) -> None:
                    if message.get("type") == "http.response.start":
                        headers = list(message.get("headers") or [])
                        headers.append((b"x-request-id", request_id.encode("ascii")))
                        headers.append((b"x-content-type-options", b"nosniff"))
                        headers.append((b"x-frame-options", b"SAMEORIGIN"))
                        headers.append((b"referrer-policy", b"no-referrer"))
                        message = {**message, "headers": headers}
                        log.info(
                            "http %s %s -> %s %.0fms rid=%s",
                            method, path, message.get("status", 0),
                            (time.perf_counter() - started) * 1000, request_id,
                        )
                    await send(message)

                scope["wda.request_id"] = request_id
                enterprise_ctx = None
                try:
                    from . import enterprise as _enterprise

                    if _enterprise.enabled() and not _agentbus_worker_path(scope):
                        headers = _header_map(scope)
                        authz = (headers.get("authorization") or "").strip()
                        if authz.lower().startswith("bearer "):
                            enterprise_ctx = _enterprise.resolve_key(authz.split(None, 1)[1])
                            if enterprise_ctx is None:
                                await Response.error(401, "API Key 无效或已停用").send(send_with_id)
                                return
                        else:
                            enterprise_ctx = _enterprise.trusted_sso(headers)
                except Exception as exc:  # noqa: BLE001
                    log.warning("企业身份解析失败：%s", exc)

                from .identity import request_identity

                with request_identity(
                    uid=(enterprise_ctx or {}).get("uid", ""),
                    enterprise=enterprise_ctx,
                ):
                    await self._http(scope, receive, send_with_id,
                                     enterprise_ctx=enterprise_ctx)
            elif kind == "websocket":
                await self._websocket(scope, receive, send)
            elif kind == "lifespan":
                await self._lifespan(receive, send)
            else:
                log.debug("忽略未知的 scope 类型：%s", kind)
        except Exception:  # noqa: BLE001
            log.exception("处理请求时出错（%s %s）", kind, scope.get("path"))

    # ---------------------------------------------------------- 内部

    async def _lifespan(self, receive: Callable, send: Callable) -> None:
        """uvicorn 启动/关闭时的事件。不应答会看到一条刺眼的告警。"""
        while True:
            msg = await receive()
            t = msg.get("type", "")
            if t == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif t == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return

    async def _http(self, scope: dict, receive: Callable, send: Callable,
                    enterprise_ctx: dict | None = None) -> None:
        path = scope.get("path", "/")
        if len(path) > 1:
            path = path.rstrip("/") or "/"

        method = (scope.get("method") or "GET").upper()
        # 来源校验：所有方法、所有路由统一在入口判一次。
        # 放在路由分发**之前** —— 漏一个接口就漏一条路，入口判最保险。
        trusted, why = request_trusted(scope)
        if not trusted:
            log.warning("拒绝可疑请求 %s %s：%s", method, path, why)
            await Response.error(403, f"拒绝访问：{why}").send(send)
            return
        if _agentbus_worker_path(scope):
            headers = _header_map(scope)
            parts = headers.get('authorization', '').split()
            if len(parts) != 2 or parts[0].lower() != 'bearer' or not parts[1].startswith('abt_'):
                await Response.error(401, '需要智能体邀请凭据').send(send)
                return
            if scope.get('scheme') != 'https' and (ServerAuth.server_mode() or
                    (scope.get('client') or ('',))[0] not in _LOCAL_HOSTNAMES):
                await Response.error(403, '远程接入必须使用 HTTPS').send(send)
                return
            response = await _agentbus_call(path.rsplit('/', 1)[1], await _read_body(receive), token=parts[1])
            await response.send(send)
            return
        if enterprise_ctx is not None:
            from .enterprise import allowed as _enterprise_allowed

            if not _enterprise_allowed(str(enterprise_ctx.get("role") or "viewer"), method, path):
                await Response.error(403, "当前 API Key 没有这个操作的权限").send(send)
                return
        if self.auth is not None and enterprise_ctx is None:
            if method == "GET" and path == "/api/auth/status":
                await Response.json({
                    "ok": True,
                    "server_mode": True,
                    "authenticated": self.auth.authenticated(scope),
                }).send(send)
                return
            if method == "POST" and path in ("/api/auth", "/api/auth/logout"):
                body = await _read_body(receive)
                if path.endswith("logout"):
                    await self.auth.logout(scope).send(send)
                    return
                token = body.get("token", "")
                token = token.strip() if isinstance(token, str) else ""
                secure = (scope.get("scheme") == "https" or
                          _header_map(scope).get("x-forwarded-proto", "").lower() == "https")
                peer = (scope.get("client") or ("", ""))[0]
                response = self.auth.login(token, peer, secure)
                await (response or Response.error(401, "登录失败")).send(send)
                return
            public = method in ("GET", "HEAD") and path in _AUTH_PUBLIC_PATHS
            if not public and not self.auth.authenticated(scope):
                await Response.error(401, "请先登录").send(send)
                return

        if method == 'POST' and path == '/api/agentbus/host':
            peer = (scope.get('client') or ('',))[0]
            if enterprise_ctx is not None:
                uid = enterprise_ctx.get('uid')
                if not uid:
                    await Response.error(401, '缺少已认证的企业身份').send(send)
                    return
                owner = 'enterprise:' + uid
            elif self.auth is not None:
                owner = 'server-operator'
            elif peer in _LOCAL_HOSTNAMES and not ServerAuth.server_mode():
                owner = 'desktop-operator'
            else:
                await Response.error(403, '远程主持人必须登录').send(send)
                return
            body = await _read_body(receive)
            action = body.get('action')
            if not isinstance(action, str):
                await Response.error(400, '缺少操作名称').send(send)
                return
            await (await _agentbus_call(action, body, owner=owner)).send(send)
            return

        raw_qs = scope.get("query_string") or b""
        query = parse_qs(raw_qs.decode("utf-8", "replace"), keep_blank_values=True)

        # >> 把客户端地址带进 query<<
        # 以前 query 只有 URL 里的参数，于是**任何需要判断「是不是本机」
        # 的接口都拿不到来源** —— 只能猜，或者干脆不判。
        # 「改注册表/打开浏览器」这类接口必须能判本机，
        # 所以这里注入来源地址。
        # 用 `__peer__` 这种带下划线的键名：它不可能和真实参数同名
        # （URL 参数名是用户可控的，取个 `ip` 就会被伪造）。
        # 前端处理器读它时只用 ``query.get("__peer__")``。
        client = scope.get("client") or ()
        query["__peer__"] = [str(client[0]) if client else ""]

        if method == "POST":
            fn_post = self._post.get(path)
            if fn_post is None:
                await Response.error(404, f"没有这个路径：{path}").send(send)
                return
            body = await _read_body(receive, 32 * 1024 * 1024 if path == "/api/bot" else 256 * 1024)
            try:
                resp = await fn_post(query, body)
            except Exception as exc:  # noqa: BLE001
                log.exception("处理接口 %s 出错", path)
                resp = Response.error(500, f"{type(exc).__name__}: {exc}"[:200])
            await resp.send(send)
            return

        if method not in ("GET", "HEAD"):
            await Response.error(405, "只支持 GET / POST").send(send)
            return

        fn = self._get.get(path)
        if fn is None:
            # >> 整合版前端的静态路由 <<
            # 精确匹配的路由表没法写通配，所以在这里兜一道：
            # 路径以 /app/ 开头的，当作静态文件从磁盘取。
            #
            # >> 为什么必须由这个后端来服务 <<
            # 整合版前端要调 /api/* 和 /ws。如果它由另一个端口
            # （比如预览用的 8899）提供，浏览器会按同源策略拦掉所有请求，
            # 报 "Failed to fetch" —— 界面能显示、功能全哑。
            # 让它从同一个端口出去，同源问题自然消失。
            静态 = None
            try:
                静态 = _serve_web_static(path)
            except Exception as exc:  # noqa: BLE001
                # >> 这个分支必须自己兜异常 <<
                # 路由函数那一段有 try/except，但这里是「路由没找到」之后的
                # 补救分支，**不在那个 try 里**。
                # 异常一抛出去，ASGI 那边就没人发响应 —— 请求会一直挂着，
                # 浏览器表现成「一直在加载」，而日志里只有一条 traceback。
                log.error("服务前端静态文件失败 %s：%s", path, exc, exc_info=True)
                await Response.error(
                    500, f"前端文件读取失败：{type(exc).__name__}: {exc}"[:200]).send(send)
                return
            if 静态 is not None:
                # >> 临时：把执行轨迹打到 stdout <<
                # 这个分支反复「连上了但不响应」，而直接调用函数一切正常。
                # 差别只可能在异步发送这一段，所以把响应体大小也打出来。
                # 定位完会删掉。
                print(f"[静态] {path} -> {静态.status} {静态.file_path} "
                      f"{len(静态.body)}B", flush=True)
                try:
                    await 静态.send(send)
                    print(f"[静态] {path} 发送完成", flush=True)
                except Exception as exc:  # noqa: BLE001
                    print(f"[静态] {path} 发送失败：{type(exc).__name__}: {exc}",
                          flush=True)
                return
            await Response.error(404, f"没有这个路径：{path}").send(send)
            return

        try:
            resp = await fn(query)
        except Exception as exc:  # noqa: BLE001 - 单个接口出错别拖垮服务
            log.exception("处理接口 %s 出错", path)
            resp = Response.error(500, f"{type(exc).__name__}: {exc}"[:200])
        await resp.send(send)

    async def _websocket(self, scope: dict, receive: Callable, send: Callable) -> None:
        path = scope.get("path", "/")
        if len(path) > 1:
            path = path.rstrip("/") or "/"

        # >> 跨站 WebSocket 劫持（CSWSH）<<
        # 浏览器**不会**对 WebSocket 施加同源策略拦截：
        # 任意网页都能 new WebSocket("ws://127.0.0.1:8848/ws")，
        # 连上之后收发都是真实会话。所以握手阶段必须自己判来源。
        trusted, why = request_trusted(scope)
        if not trusted:
            log.warning("拒绝可疑 WebSocket %s：%s", path, why)
            await send({"type": "websocket.close", "code": 1008})
            return

        if self.auth is not None and not self.auth.authenticated(scope):
            await send({"type": "websocket.close", "code": 1008})
            return

        fn = self._ws.get(path)
        if fn is None:
            await send({"type": "websocket.close", "code": 1008})
            return

        ws = WS(scope, receive, send)
        try:
            await fn(ws)
        except WSDisconnect:
            log.debug("客户端主动断开")
        except Exception as exc:  # noqa: BLE001
            log.debug("WebSocket 处理异常：%s", exc)
        finally:
            if ws._accepted and not ws._closed:
                await ws.close()


async def _read_body(receive: Callable, limit: int = 256 * 1024) -> dict:
    """读请求体并解析成 dict。读不动或者不是 JSON 就给空 dict。"""
    chunks: list[bytes] = []
    total = 0
    while True:
        msg = await receive()
        if msg.get("type") != "http.request":
            break
        chunk = msg.get("body") or b""
        chunks.append(chunk)
        total += len(chunk)
        if total > limit:
            return {}
        if not msg.get("more_body"):
            break
    raw = b"".join(chunks)
    if not raw:
        return {}
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


__all__ = ["MiniApp", "Response", "WS", "WSDisconnect"]
