"""本地 WebSocket 通道 + Web 控制台（过渡方案，也是最好用的调试台）。

为什么这条通道必须存在
---------------------
微信个人号接入有账号风险且协议不稳定。这条通道提供一条**零风险、零依赖**的
可用路径：

  1. 电脑端启动后，浏览器打开 http://127.0.0.1:8848 就是完整的聊天界面
  2. 开着 `web.allow_lan: true` 时，同一局域网的手机浏览器也能连上，
     等于一部手机就是一个遥控器
  3. 微信侧如果暂时接不上，用「文件传输助手」复制粘贴指令也能干活

同时它也是开发调试的主入口 —— 所有功能都能在这里先验证。

为什么不用 FastAPI（2026-10-09 换掉）
------------------------------------
用户反馈启动慢。分项计时发现 `import fastapi` 一个人就吃掉 **0.61 秒**
（它把整个 starlette 拉进来），而这里只用它做几个只读 GET + 一道
WebSocket 握手 + 静态文件。uvicorn 原生就吃 ASGI，所以自己写了
`wda/webapp.py` 那个一百来行的极简应用，启动快一倍。

> 顺带解决了一个历史坑：早期用 FastAPI 时，这个文件**不能**加
> ``from __future__ import annotations``，否则注解变字符串，FastAPI 在模块
> 全局里找不到 ``WebSocket`` 这个名字，会静默把它当成必填查询参数，
> 握手直接 403 且服务端零日志。
> 现在自己处理 ASGI，没有注解解析这回事了 —— 少一类坑。
"""

import asyncio
import json
import logging
import mimetypes
import os
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

try:
    import uvicorn

    _WEB_DEPS_OK = True
    _WEB_DEPS_ERR = ""
except ImportError as _exc:  # pragma: no cover - 取决于运行环境
    _WEB_DEPS_OK = False
    _WEB_DEPS_ERR = str(_exc)

from ..config import BUNDLE_ROOT, INBOX_DIR, OUTBOX_DIR, ROOT, WORKSPACE_DIR
from ..logging_setup import get_logger
from ..schemas import Attachment, InboundMessage, OutboundMessage
from ..webapp import MiniApp, Response, ServerAuth, WS, WSDisconnect
from .base import AdapterUnavailable, MessageAdapter

log = get_logger("adapter.local_ws")

WEB_DIR = BUNDLE_ROOT / "wda" / "web"

#: 允许通过 /api/file 访问的目录白名单（防目录穿越）
_SERVE_ROOTS = [OUTBOX_DIR, WORKSPACE_DIR, INBOX_DIR]


def _first(query: dict, key: str, default: str = "") -> str:
    """取查询参数。

    ASGI 给的 query 是 ``{key: [值, ...]}``，这里只要第一个。

    >> 单值（不是 list）也要处理<<
    原来只认 list，遇到 ``{"uid": "abc"}`` 就直接返回 default——
    **参数明明在那儿，却静默变成空值**。
    症状是「我明明传了 uid，它怎么当成没传」，
    而调用方拿到的还是合法结果，不报错。
    （加这条是因为测试里写了这个用例才发现的 ——
      真实接口不一定传 list，而测试最容易只覆盖自己造的那种形状。）
    """
    v = query.get(key)
    if isinstance(v, list):
        if not v:
            return default
        v = v[0]
    if v is None:
        return default
    s = str(v)
    return s if s else default


def _sender_uid(value: Any = "") -> str:
    """收发和取消使用连接标识；档案归属另行归一。"""
    return str(value or "").strip()[:64] or "local-user"


def _append_import_chunk(path: str, data: bytes) -> None:
    with open(path, "ab") as stream:
        stream.write(data)


def _finish_import(temp: str, target: Path) -> None:
    os.replace(temp, target)


def _create_import_temp(token: str) -> Path:
    directory = INBOX_DIR / ".imports"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{token}.part"


#: 本机回环地址。**不要放空串** —— 上面 `if not peer` 已经拦掉了，
#: 放进去只会让人以为「空地址也算本机」，读代码的人会被误导。
#:
#: IPv6 回环有两种写法，都算：
#:   `::1`是压缩过的，`0:0:0:0:0:0:0:1` 是完整形式。
#: 只认前一种的话，用户从 `http://[::1]:8848` 打开控制台
#: 会被判成「非本机」→ **所有设置接口全被 403**，
#: 而日志里只有一句 debug，看着像功能坏了。
_LOCAL_PEERS = {"127.0.0.1", "::1", "0:0:0:0:0:0:0:1", "localhost"}


def _is_local(query: dict) -> bool:
    """这个请求是不是从本机发出来的。

    >> 拿不到来源地址时必须**拒绝**，不能默认放行<<
    反过来想更安全，其实更糟：
    「查不到就从宽」等于「攻击者只要让来源地址读不出来就进去了」。
    所以这里 fail-closed：读不到来源 = 不是本机 = 拒绝。
    """
    peer = _first(query, "__peer__", "")
    if not peer:
        # 明确说清是哪一种情况，方便排查（是不是没经 ASGI 进来）
        log.debug("请求没有来源地址，按非本机处理")
        return False
    # `fe80::1%eth0` 这种带网卡后缀的也要能认出来
    return peer.split("%")[0] in _LOCAL_PEERS


def _bounded_limit(value: Any, *, default: int = 50, maximum: int = 200) -> int:
    try:
        number = int(str(value or default))
    except (TypeError, ValueError):
        number = default
    return max(1, min(maximum, number))


async def _session_snapshot(uid: str) -> dict[str, Any]:
    """返回控制台需要的会话摘要，和 CRUD 接口使用同一会话真源。"""
    from ..session import get_sessions

    manager = get_sessions()
    active = manager.find(f"local:{uid}", owner_uid=uid)
    if active is None:
        rows = manager.list_for(uid)
        active = rows[0] if rows else manager.get(f"local:{uid}")
    if not active.owner_uid:
        active.owner_uid = uid
        manager.save(active.key)
    items: list[dict[str, Any]] = []
    for st in manager.list_for(uid):
        items.append({
            "id": st.session_id,
            "session_id": st.session_id,
            "key": st.key,
            "title": st.inferred_title(),
            "space_id": st.space_id,
            "status": st.status,
            "updated_at": st.updated_at,
            "last_active": st.last_active,
            "count": len(st.history),
            "pinned": st.pinned,
            "favorite": st.favorite,
            "archived": st.archived,
            "shared": st.shared,
            "references": len(st.references),
            "tasks": len(st.task_ids),
            "traces": len(st.trace_ids),
        })
    return {"active": active.session_id, "active_key": active.key, "items": items}


async def _knowledge_snapshot(uid: str, space_id: str) -> dict[str, Any]:
    """返回当前空间的本地索引状态；刷新是显式动作，状态轮询不重扫磁盘。"""
    from ..knowledge import get_index
    from ..spaces import get_spaces

    spaces = get_spaces()
    space = spaces.resolve(uid, space_id)
    index = get_index(space.slug, spaces.dir(space.slug))
    status = await asyncio.to_thread(index.status)
    return {
        "space_id": space.slug,
        "space_title": space.title,
        "root": str(spaces.dir(space.slug)),
        "index": status,
    }


def _clip_audit_value(value: Any, *, depth: int = 0) -> Any:
    """限制审计响应的深度、条数和单字段长度。"""
    if depth >= 4:
        return "（已截断）"
    if isinstance(value, str):
        return value if len(value) <= 1200 else value[:1200] + "…（已截断）"
    if isinstance(value, dict):
        items = list(value.items())[:32]
        result = {str(k)[:120]: _clip_audit_value(v, depth=depth + 1)
                  for k, v in items}
        if len(value) > len(items):
            result["_truncated"] = f"已省略 {len(value) - len(items)} 个字段"
        return result
    if isinstance(value, (list, tuple)):
        result = [_clip_audit_value(v, depth=depth + 1) for v in list(value)[:32]]
        if len(value) > len(result):
            result.append(f"（已省略 {len(value) - len(result)} 项）")
        return result
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:1200]


def _nested_values(value: Any, names: set[str]) -> list[str]:
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in names:
                found.append(str(item))
            found.extend(_nested_values(item, names))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(_nested_values(item, names))
    return found


def _audit_row_matches(row: dict[str, Any], *, session: str = "",
                       employee: str = "", task: str = "") -> bool:
    filters = (
        (session, {"session", "session_key"}),
        (employee, {"employee", "employee_id", "assignee"}),
        (task, {"task", "task_id", "parent_task_id"}),
    )
    for needle, names in filters:
        if not needle:
            continue
        values = _nested_values(row, names)
        if not any(needle == value or needle in value for value in values):
            # 兼容旧权限记录：历史 params 可能是字符串化对象。
            if needle not in json.dumps(row, ensure_ascii=False, default=str):
                return False
    return True


def _read_audit_data(limit: int, session: str, employee: str,
                     task: str) -> dict[str, Any]:
    """在线程中读取两类审计记录，避免同步文件操作堵住事件循环。"""
    from ..permcheck import AUDIT_FILE
    from ..trace import get_trace

    traces = [row for row in get_trace().read()
              if _audit_row_matches(row, session=session, employee=employee, task=task)]
    permissions: list[dict[str, Any]] = []
    path = Path(AUDIT_FILE)
    if path.is_file():
        try:
            with path.open("r", encoding="utf-8") as stream:
                for line in stream:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(row, dict) and _audit_row_matches(
                            row, session=session, employee=employee, task=task):
                        permissions.append(row)
        except OSError as exc:
            log.warning("读取权限使用记录失败：%s", exc)
    return {
        "traces": [_clip_audit_value(row) for row in traces[-limit:]],
        "permissions": [_clip_audit_value(row) for row in permissions[-limit:]],
        "trace_path": str(get_trace().path),
        "permission_path": str(path),
    }


def _set_pref(key: str, value: str) -> tuple[bool, str]:
    """存一个界面偏好（不是配置项，是「这个用户怎么用」）。

    **返回 ``(成功, 错误说明)``。**
    以前返回 None，注释却写着「存不了要让调用方知道，不能静默」——
    调用方拿不到失败，只能无条件回``{"ok": True}``，
    于是界面说「以后链接用 Edge 打开」而磁盘上还是旧值。
    **注释与实现矛盾，而且矛盾的方向正好是用户看不见的那一边。**

    存 `数据/偏好.json` 而不是 `配置/配置.yaml`：
    前者是**这台机器上的使用习惯**（怎么开链接、用多大字号），
    后者是**程序怎么跑**（用哪个模型、端口是多少）。
    混在一起会把配置文件撑成一堆用户偏好，
    而配置文件是要给人看/改的，越简单越好。
    """
    import json

    path = ROOT / "数据" / "偏好.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        data: dict = {}
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    data = {}
            except (OSError, json.JSONDecodeError):
                # 读不出来就当空 —— 下面会整个覆盖写，所以不会丢别的键
                data = {}
        data[key] = value
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)   # 原子替换：中途断电不会留半截文件
        return True, ""
    except OSError as exc:
        # >> 必须把失败返回给调用方 <<
        # 原来的注释写着「存不了要让调用方知道，不能静默」，
        # 但函数签名是 `-> None` —— **调用方没有任何办法知道**。
        # 结果 `post_link` 写完直接 return {"ok": True}，
        # 界面照样显示「以后链接用 Edge 打开」，而磁盘上还是旧值。
        # **注释与实现矛盾，而且矛盾的方向正好是用户看不见的那一边。**
        log.warning("保存偏好 %s 失败：%s", key, exc, exc_info=True)
        return False, f"写盘失败：{type(exc).__name__}: {exc}"


#: 首次引导确认过没有。
#:
#: 为什么存 ``偏好.json`` 而不是新开一个文件：多一个状态文件就多一处
#: 「它和另一个文件对不上」的可能。这个值和「怎么开链接」「字号多大」
#: 是同一类东西 —— **这台机器上的使用习惯**。
_ONBOARD_KEY = "onboarded"


def _onboard_flag() -> bool:
    return _get_pref(_ONBOARD_KEY, "") == "1"


def _mark_onboarded() -> tuple[bool, str]:
    """记下「引导已确认」。

    **失败必须返回 False** —— 否则用户点完「开始」，下次启动又弹一遍，
    他的第一反应是「这界面坏了」，而不是「存没存住」。
    """
    return _set_pref(_ONBOARD_KEY, "1")
    return True, ""


def _get_pref(key: str, default: str = "") -> str:
    import json

    path = ROOT / "数据" / "偏好.json"
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return str(data.get(key) or default)
    except (OSError, json.JSONDecodeError):
        pass
    return default


class LocalWSAdapter(MessageAdapter):
    name = "local"

    def __init__(self, bus, cfg) -> None:
        super().__init__(bus, cfg)
        self._app: MiniApp | None = None
        self._server = None
        self._task: asyncio.Task | None = None
        #: uid -> 该用户的活跃连接
        self._clients: dict[str, set[WS]] = {}
        #: session_key -> 正在看这个会话的连接。
        #: >> 为什么必须单独一张表 <<
        #: `_clients` 按 **uid** 归组，而进度事件只知道 session_key。
        #: 原来 send_progress 从 session_key 里切一段当 uid 去查，
        #: 正式会话的 key 是 `local:session_xxx`，切出来是 `session_xxx`，
        #: 和注册用的 `local-user` 谁也不是 —— 于是思考过程 100% 发不出去，
        #: 而且不报错、不留日志（`get()` 拿空集合，循环一次不执行）。
        #: 「后端明明有、界面永远空」就是这么来的。
        #: 现在每条连接把它真正用过的 session_key 也登记进来。
        self._session_clients: dict[str, set[WS]] = {}
        self._imports: dict[str, dict[str, Any]] = {}
        self._workflow_turns: dict[tuple[str, str], None] = {}
        self._agent_ref = None  # 由 app 注入，用于 /api/status

    def ask_session(self, uid: str) -> str:
        """询问用的会话标识。

        和 ``InboundMessage.session_key`` 的格式保持一致
        （``channel:sender``），这样询问存进去的位置
        和正常对话存的是同一个 key —— 不然前端一提交就找不到。

        本地控制台是单用户的（一个浏览器一个会话），
        所以不需要前端传会话标识。
        """
        return f"local:{uid or 'me'}"

    # ---------------------------------------------------------- 生命周期

    async def start(self) -> None:
        if not _WEB_DEPS_OK:
            raise AdapterUnavailable(
                "缺少 uvicorn（" + _WEB_DEPS_ERR + "）。执行：\n"
                "    .venv\\Scripts\\pip install \"uvicorn[standard]\""
            )

        cfg = self.cfg.web
        host = "0.0.0.0" if cfg.allow_lan else cfg.host

        app = MiniApp(title="AgentTeam · 控制台", server_token=self.cfg.web.token)

        # 方舟的图片/视频生成接口。**先在提交前占住请求号**，
        # 重试不会变成第二笔生成费用 —— 见 media_api 里那段注释。
        from ..media_api import register_media_routes

        register_media_routes(app)
        bus = self.bus
        adapter = self
        from ..bot import install as install_bot

        install_bot(app, adapter, bus)
        update_token = uuid.uuid4().hex
        update_lock = asyncio.Lock()
        from ..updater import check_release, installed_version, is_desktop

        async def fetch_desktop_release():
            try:
                return await asyncio.to_thread(check_release)
            except Exception as exc:
                return exc

        startup_release = (asyncio.create_task(fetch_desktop_release())
                           if is_desktop() and not ServerAuth.server_mode() else None)

        # ---------------------------------------------------- 页面

        @app.get("/")
        async def index(query: dict) -> Response:
            from ..webapp import _shell_dist_root

            no_store = [("cache-control", "no-store, must-revalidate")]
            dist = _shell_dist_root()
            page = dist / "index.html" if dist is not None else None
            if page is not None and page.is_file():
                return Response.file(page, content_type="text/html; charset=utf-8", headers=no_store)
            html = WEB_DIR / "index.html"
            if not html.exists():
                return Response.html(
                    "<h1>控制台页面缺失</h1><p>wda/web/index.html 不存在。</p>", status=500
                )
            return Response.file(html, content_type="text/html; charset=utf-8")

        @app.get("/console")
        async def legacy_index(query: dict) -> Response:
            html = WEB_DIR / "index.html"
            if not html.exists():
                return Response.error(404, "原来的控制台页面不在")
            return Response.file(html, content_type="text/html; charset=utf-8")

        @app.get("/shell/agentteam-bridge.js")
        async def shell_bridge(query: dict) -> Response:
            script = _shell_file("js")
            if script is None:
                return Response.error(404, "AgentTeam 数据层脚本不在")
            return Response.file(script, content_type="text/javascript; charset=utf-8")

        @app.get("/docs")
        async def docs(query: dict) -> Response:
            """内置使用手册。顶栏「文档」按钮打开这里。

            开发态从项目根目录读；打包后 exe 旁边的 文档/ 优先，
            其次回落到包内资源。缺失时明确说路径，不返回空白页。
            """
            for base in (ROOT, BUNDLE_ROOT):
                f = base / "文档" / "使用手册.html"
                if f.is_file():
                    return Response.file(
                        f,
                        content_type="text/html; charset=utf-8",
                        headers=[("cache-control", "no-store, must-revalidate")],
                    )
            return Response.html(
                "<h1>使用手册缺失</h1><p>文档/使用手册.html 不存在。</p>", status=404
            )

        @app.get("/avatar.svg")
        async def avatar(query: dict) -> Response:
            f = WEB_DIR / "avatar.svg"
            if not f.exists():
                return Response.error(404, "头像文件缺失")
            return Response.file(f, content_type="image/svg+xml")

        @app.get("/favicon.ico")
        async def favicon(query: dict) -> Response:
            ico = WEB_DIR / "agentteam.ico"
            if ico.exists():
                return Response.file(ico, content_type="image/x-icon")
            f = WEB_DIR / "avatar.svg"
            if not f.exists():
                return Response.error(404, "缺少图标")
            return Response.file(f, content_type="image/svg+xml")

        @app.get("/agentteam.ico")
        async def app_ico(query: dict) -> Response:
            f = WEB_DIR / "agentteam.ico"
            if not f.exists():
                return Response.error(404, "图标文件缺失")
            return Response.file(f, content_type="image/x-icon")

        @app.get("/agentteam.png")
        async def app_png(query: dict) -> Response:
            f = WEB_DIR / "agentteam.png"
            if not f.exists():
                return Response.error(404, "图标文件缺失")
            return Response.file(f, content_type="image/png")

        # ---------------------------------------------------- 侧边栏状态
        #
        # 只读。**所有改动都走聊天消息**（前端把「新建空间 xxx」当成一句话发过来），
        # 这样控制台和微信走的是同一条代码路径，行为不会漂移。
        @app.get("/api/sessions")
        async def get_sessions(query: dict) -> Response:
            """会话列表。

            >> 以前完全没有这个接口<<
            后端有``SessionManager.all()``，但界面上一条会话都列不出来
            —— 于是「新建一个会话」在界面上没有意义：
            新建完还是同一条，历史全混在一起。
            DeepSeek Harness 那套的核心交互之一就是**左会话列表常驻**，
            所以这里补上。

            标题取**第一条用户消息的前若干字**——
            内部存储里没有标题字段（那是后来加的），
            而「新会话」「会话 1」这种编号标题对用户毫无意义。
            """
            from ..session import get_sessions as _sess

            # >> 必须走 _first，不能直接 query.get<<
            # ASGI 给的 query 是 {key: [值, ...]}，
            # 直接 str(query.get("uid")) 会得到 "['local-user']"——
            # 于是键成了 local:['local-user']，真实键是 local:local-user，
            # **永远匹配不上**，症状是「会话列表永远是空的」，
            # 而它和「真的没有会话」看起来一模一样。
            # 这个文件里早就有 _first()（就为了这件事），第一版没看见。
            #
            # >> 还要走 effective_uid（2026-10-16 补）<<
            # 发送路径把 uid 归一到 primary_uid（配置里是 me），存成 local:me；
            # 这里若用原始 uid（前端是随机串 local-xxxxxx），键永远对不上。
            # 症状：右栏会话列表恒空 + 日志每 5 秒刷
            # 「会话列表为空：问的是 local:local-7jn4t5」。
            from ..identity import effective_uid as _eff
            uid = _eff(_first(query, "uid", "me"))
            requested = _first(query, "session_id", "")
            manager = _sess()
            if requested:
                active_state = manager.find(requested, owner_uid=uid)
            else:
                active_state = manager.find(_first(query, "active", ""), owner_uid=uid)
            if active_state is None:
                active_state = manager.get(f"local:{uid}")
                if not active_state.owner_uid:
                    active_state.owner_uid = uid
                    manager.save(active_state.key)
            items = []
            for st in manager.list_for(uid, include_archived=_first(query, "archived", "") == "1"):
                msgs = list(getattr(st, "history", None) or [])
                items.append({
                    "id": st.session_id,
                    "session_id": st.session_id,
                    "key": st.key,
                    "title": st.inferred_title(),
                    "mode": getattr(getattr(st, "mode", None), "value", ""),
                    "space_id": st.space_id,
                    "last_active": getattr(st, "last_active", 0),
                    "updated_at": getattr(st, "updated_at", 0),
                    "created_at": getattr(st, "created_at", 0),
                    "count": len(msgs),
                    "status": st.status,
                    "pinned": st.pinned,
                    "favorite": st.favorite,
                    "archived": st.archived,
                    "shared": st.shared,
                    "references": len(st.references),
                    "tasks": len(st.task_ids),
                })
            return Response.json({
                "ok": True,
                "items": items,
                "active": active_state.session_id,
                "active_key": active_state.key,
            })

        @app.get("/api/import/scan")
        async def get_import_scan(query: dict) -> Response:
            """扫描本机其他 Agent 的可导入数据（会话/记忆/技能）。"""
            denied = _require_local(query)
            if denied is not None:
                return denied
            try:
                from ..importer import scan as _scan

                data = await asyncio.to_thread(_scan)
                return Response.json(data)
            except Exception as exc:  # noqa: BLE001
                log.error("导入扫描失败：%s", exc, exc_info=True)
                return Response.error(500, f"导入扫描失败：{type(exc).__name__}: {exc}"[:200])

        @app.post("/api/import/run")
        async def post_import_run(query: dict, body: dict) -> Response:
            """执行导入。body: {source, sessions, memory, skills}。"""
            denied = _require_local(query)
            if denied is not None:
                return denied
            body = body or {}
            source = str(body.get("source") or "").strip()
            if not source:
                return Response.error(400, "先指定来源。")
            try:
                from ..importer import import_from as _import

                result = await asyncio.to_thread(
                    _import,
                    source,
                    sessions=bool(body.get("sessions")),
                    memory=bool(body.get("memory")),
                    skills=bool(body.get("skills")),
                )
                return Response.json(result, status=(200 if result.get("ok") else 400))
            except Exception as exc:  # noqa: BLE001
                log.error("导入执行失败：%s", exc, exc_info=True)
                return Response.error(500, f"导入失败：{type(exc).__name__}: {exc}"[:200])

        @app.post("/api/confirm/explain")
        async def post_confirm_explain(query: dict, body: dict) -> Response:
            """审批卡上的「解释一下」：用大白话说明这条命令要干什么。

            不是逐词翻译命令行，而是说清「目的 / 动到什么 / 该不该执行」。
            模型不可用时回落内置解释表，不允许前端出现「点了没反应」。
            """
            from ..explain import explain_command as _explain

            body = body or {}
            command = str(body.get("command") or "").strip()
            action = str(body.get("action") or "").strip()
            note = str(body.get("description") or "").strip()
            text = command or action
            if not text:
                return Response.json(
                    {"ok": False, "detail": "没有拿到要解释的命令。"}, status=400
                )
            answer = await _explain(text, note=note)
            return Response.json({"ok": True, "text": answer})

        @app.post("/api/sessions/clear")
        async def post_sessions_clear(query: dict, body: dict) -> Response:
            """清空当前会话的完整运行时状态，但保留会话壳。"""
            from ..identity import effective_uid as _eff
            from ..session import get_sessions as _sess

            uid = _eff(_first(query, "uid", "me"))
            requested = str((body or {}).get("session_id") or _first(query, "session_id", "")).strip()
            manager = _sess()
            selected = manager.find(requested, owner_uid=uid) if requested else manager.find(
                f"local:{uid}", owner_uid=uid
            )
            if selected is None:
                if requested:
                    return Response.error(404, "会话不存在")
                selected = manager.get(f"local:{uid}")
                if not selected.owner_uid:
                    selected.owner_uid = uid
                    manager.save(selected.key)
            agent = adapter._agent_ref
            if agent is None:
                return Response.error(503, "Agent 还没起来")
            try:
                result = await agent.clear_session(
                    selected.key, owner_uid=uid, delete=False
                )
            except PermissionError as exc:
                return Response.error(403, str(exc))
            except (ValueError, OSError) as exc:
                log.error("清会话失败：%s", exc, exc_info=True)
                return Response.error(500, f"清不了：{exc}")
            return Response.json({"ok": True, "cleared": result.get("history", 0), **result})

        @app.get("/api/sessions/detail")
        async def get_session_detail(query: dict) -> Response:
            from ..identity import effective_uid as _eff
            from ..session import get_sessions as _sess
            from ..spaces import get_spaces

            uid = _eff(_first(query, "uid", "me"))
            manager = _sess()
            st = manager.find(_first(query, "session_id", ""), owner_uid=uid)
            if st is None:
                return Response.error(404, "会话不存在")
            space = get_spaces().get(st.space_id) or get_spaces().active(uid)
            if not st.directory_snapshot and space is not None:
                st.directory_snapshot = get_spaces().snapshot(space.slug)
                manager.save(st.key)
            return Response.json({
                "ok": True,
                "session": st.to_record(),
                "history": list(st.history),
                "space": {
                    "slug": space.slug,
                    "title": space.title,
                    "root": str(get_spaces().dir(space.slug)),
                },
            })

        @app.post("/api/sessions/create")
        async def post_session_create(query: dict, body: dict) -> Response:
            from ..identity import effective_uid as _eff
            from ..session import get_sessions as _sess
            from ..spaces import get_spaces

            raw_uid = str((body or {}).get("uid") or _first(query, "uid", "me"))[:120]
            uid = _eff(raw_uid)
            spaces = get_spaces()
            space = spaces.resolve(uid, str((body or {}).get("space_id") or ""))
            st = _sess().create(uid, space_id=space.slug, title=str((body or {}).get("title") or ""))
            st.directory_snapshot = spaces.snapshot(space.slug)
            _sess().save(st.key)
            return Response.json({"ok": True, "session": st.to_record()})

        @app.post("/api/spaces/create")
        async def post_spaces_create(query: dict, body: dict) -> Response:
            """新建一个项目（独立目录）。

            >> 「新建任务」和「新建项目」是两件事 <<
            用户原话：「新建任务新建项目是两码事情」。
            任务是会话（清上下文），项目是目录（文件跟着它走）。
            界面上的加号菜单两个入口都在，别再把它们做成同一个 prefill。
            """
            from ..spaces import get_spaces

            title = str((body or {}).get("title") or "").strip()
            if not title:
                return Response.error(400, "项目名不能为空。")
            try:
                space = await asyncio.to_thread(get_spaces().create, title)
            except ValueError as exc:
                return Response.error(400, str(exc))
            return Response.json({"ok": True, "space": {
                "slug": space.slug, "title": space.title}})

        @app.post("/api/spaces/rename")
        async def post_spaces_rename(query: dict, body: dict) -> Response:
            """改项目名（只改标题，目录 slug 不动 —— 文件路径不会因为改名失效）。"""
            from ..spaces import get_spaces

            if not _is_local(query):
                return Response.error(403, "只允许本机操作")
            body = body or {}
            slug = str(body.get("slug") or body.get("space_id") or "").strip()
            title = str(body.get("title") or "").strip()
            if not slug:
                return Response.error(400, "缺少项目 slug")
            if not title:
                return Response.error(400, "项目名不能为空。")
            try:
                space = await asyncio.to_thread(get_spaces().rename, slug, title)
            except ValueError as exc:
                return Response.error(400, str(exc))
            if space is None:
                return Response.error(404, "没有这个项目")
            return Response.json({"ok": True, "space": {
                "slug": space.slug, "title": space.title}})

        @app.get("/api/workflows")
        async def get_workflows(query: dict) -> Response:
            """可复用的工作流清单。读盘放线程池：文件多时别堵事件循环。"""
            from ..workflows import list_workflows

            try:
                items = await asyncio.to_thread(list_workflows)
            except Exception as exc:  # noqa: BLE001
                log.error("工作流列表读不了：%s", exc, exc_info=True)
                return Response.error(500, f"工作流列表读不了：{exc}")
            return Response.json({"ok": True, "items": items})

        @app.post("/api/workflows/save")
        async def post_workflow_save(query: dict, body: dict) -> Response:
            """从会话提炼，或首次导入步骤；现有模板只能局部编辑。"""
            from ..workflows import build_from_session, expected_boards, save_workflow

            payload = body or {}
            if isinstance(payload.get("steps"), list) and payload["steps"]:
                try:
                    template = {key: payload[key] for key in ("id", "name", "goal", "steps", "verify", "notes")
                                if key in payload}
                    expected_boards(template)
                    saved = await asyncio.to_thread(save_workflow, template, create_only=True)
                except ValueError as exc:
                    return Response.error(400, str(exc))
                return Response.json({"ok": True, "workflow": saved})
            ok, saved = await asyncio.to_thread(
                build_from_session, str(payload.get("session_id") or ""),
                name=str(payload.get("name") or ""))
            if not ok:
                return Response.error(400, str(saved))
            return Response.json({"ok": True, "workflow": saved})

        @app.get("/api/workflows/settings")
        async def get_workflow_settings(query: dict) -> Response:
            from ..workflows import get_workflow, workflow_skill_options, workflow_tool_options

            wf = await asyncio.to_thread(get_workflow, _first(query, "id"))
            if wf is None:
                return Response.error(404, "没有这条工作流。")
            skills = await asyncio.to_thread(workflow_skill_options)
            return Response.json({"ok": True, "workflow": wf, "tools": workflow_tool_options(wf),
                                  "skills": [{"id": s.id, "title": s.title} for s in skills.values()]})

        @app.post("/api/workflows/update")
        async def post_workflow_update(query: dict, body: dict) -> Response:
            from ..workflows import update_workflow

            payload = dict(body or {})
            wf_id = str(payload.pop("id", ""))
            payload.pop("uid", None)  # 本机工作流库；连接标识不写入模板。
            try:
                wf = await asyncio.to_thread(update_workflow, wf_id, payload)
            except ValueError as exc:
                return Response.error(400, str(exc))
            except OSError:
                log.exception("保存工作流设置失败：%s", wf_id)
                return Response.error(500, "工作流设置未保存，请重试。")
            if wf is None:
                return Response.error(404, "没有这条工作流。")
            return Response.json({"ok": True, "workflow": wf})

        @app.post("/api/workflows/delete")
        async def post_workflow_delete(query: dict, body: dict) -> Response:
            from ..workflows import delete_workflow

            wf_id = str((body or {}).get("id") or "")
            done = await asyncio.to_thread(delete_workflow, wf_id)
            if not done:
                return Response.error(404, "没有这条工作流（可能已经删了）")
            return Response.json({"ok": True})

        @app.post("/api/workflows/run")
        async def post_workflow_run(query: dict, body: dict) -> Response:
            """按工作流重跑：拼成一条普通消息投进总线，走同一条主管链路。

            >> 为什么不做一条「工作流执行器」 <<
            另开执行器就等于绕开安全闸门、岗位权限、执行回执和审阅。
            这里只负责把结构化步骤渲染成指令，剩下的和用户亲口说一句完全一样。
            """
            from ..identity import effective_uid
            from ..session import get_sessions
            from ..workflows import expected_boards, get_workflow, run_prompt, runtime_settings

            payload = body or {}
            uid = _sender_uid(payload.get("uid") or _first(query, "uid"))
            owner = effective_uid(uid)
            wf = await asyncio.to_thread(get_workflow, str(payload.get("id") or ""))
            if wf is None:
                return Response.error(404, "没有这条工作流")
            requested = str(payload.get("session_id") or "").strip()[:120]
            selected = get_sessions().find(requested, owner_uid=owner) if requested else None
            if requested and selected is None:
                return Response.error(404, "会话不存在，请重新选择会话。")
            if selected is not None and selected.employee_id:
                return Response.error(409, "这条会话绑定了单个岗位，请在普通会话重跑工作流。")
            try:
                boards = expected_boards(wf)
                values = payload.get("values") if isinstance(payload.get("values"), dict) else {}
                text = run_prompt(wf, {str(k): str(v) for k, v in values.items()})
                company, skills, cap = await asyncio.to_thread(runtime_settings, wf)
            except (ValueError, TypeError) as exc:
                return Response.error(400, f"工作流模板不完整：{exc}")
            turn = str(payload.get("turn_id") or "").strip()
            if turn and (len(turn) > 64 or not turn.startswith("wf-")
                         or not all(ch.isascii() and (ch.isalnum() or ch in "-_") for ch in turn)):
                return Response.error(400, "工作流轮次编号不合法。")
            turn = turn or f"wf-{uuid.uuid4().hex[:10]}"
            session_key = selected.key if selected else f"local:{owner}"
            key = (session_key, turn)
            if key in adapter._workflow_turns:
                return Response.error(409, "这个工作流轮次编号已使用，未重复提交。")
            adapter._workflow_turns[key] = None
            if len(adapter._workflow_turns) > 4000:
                adapter._workflow_turns.pop(next(iter(adapter._workflow_turns)))
            peers = adapter._clients.get(uid)
            if peers:
                adapter._session_clients.setdefault(session_key, set()).update(peers)
            await bus.publish_inbound(InboundMessage(
                channel=adapter.name, sender=uid, sender_name="控制台",
                text=text, session_id=session_key, id=turn,
                raw={"via": "workflow", "workflow_id": wf.get("id", ""),
                     "workflow_boards": boards, "workflow_company": company,
                     "workflow_dependencies": {s['board'].strip(): tuple(s.get('depends_on') or ()) for s in wf['steps']},
                     "workflow_skills": skills, "workflow_tool_cap": cap}))
            return Response.json({"ok": True, "turn_id": turn, "text": text,
                                  "workflow": wf})

        @app.post("/api/files/create")
        async def post_file_create(query: dict, body: dict) -> Response:
            """在当前项目目录里新建一个空文件。

            >> 为什么单独一个接口 <<
            「新建任务 / 新建项目 / 新建文件」是三件事：任务=新会话，
            项目=新目录，文件=目录里的一个文件。以前只有前两个，
            用户说「新建文件」时模型只能去拼 fs.write，还要过确认。
            这里只允许落在当前空间目录内、拒绝覆盖、拒绝路径分隔符。
            """
            from pathlib import Path as _Path

            from ..identity import effective_uid as _eff
            from ..spaces import get_spaces

            uid = _eff(_first(query, "uid", "me"))
            name = str((body or {}).get("name") or "").strip()
            if not name or name in (".", "..") or any(
                    c in name for c in '\\/:*?"<>|'):
                return Response.error(400, "文件名不合法（不能带路径分隔符）。")
            spaces = get_spaces()
            space = spaces.resolve(uid, str((body or {}).get("space_id") or ""))
            target = _Path(spaces.dir(space.slug)) / name
            if target.exists():
                return Response.error(409, f"「{name}」已经存在，不覆盖。")
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(str((body or {}).get("content") or ""),
                                  encoding="utf-8")
            except OSError as exc:
                return Response.error(500, f"建不了：{exc}")
            return Response.json({"ok": True, "path": str(target),
                                  "space": space.title})

        @app.post("/api/sessions/update")
        async def post_session_update(query: dict, body: dict) -> Response:
            from ..identity import effective_uid as _eff
            from ..session import get_sessions as _sess
            from ..spaces import get_spaces

            body = body or {}
            uid = _eff(str(body.get("uid") or _first(query, "uid", "me"))[:120])
            sid = str(body.get("session_id") or body.get("id") or "").strip()
            manager = _sess()
            st = manager.find(sid, owner_uid=uid)
            if st is None:
                return Response.error(404, "会话不存在")
            changes = {key: body[key] for key in (
                "title", "pinned", "favorite", "archived", "shared", "shared_token", "knowledge_scope"
            ) if key in body}
            if "space_id" in body:
                space = get_spaces().get(str(body.get("space_id") or ""))
                if space is None:
                    return Response.error(404, "空间不存在")
                changes["space_id"] = space.slug
            updated = manager.update_meta(sid, owner_uid=uid, **changes)
            return Response.json({"ok": True, "session": updated.to_record() if updated else {}})

        @app.post("/api/sessions/delete")
        async def post_session_delete(query: dict, body: dict) -> Response:
            from ..identity import effective_uid as _eff
            from ..session import get_sessions as _sess

            body = body or {}
            uid = _eff(str(body.get("uid") or _first(query, "uid", "me"))[:120])
            raw_ids = body.get("session_ids")
            if isinstance(raw_ids, list):
                # 侧边栏「全选 / 拖选」走这一条：一次请求删一批。
                # 逐个走和单删完全相同的 clear_session，避免两条删除路径行为漂移。
                ids = list(dict.fromkeys(
                    str(x).strip() for x in raw_ids if str(x).strip()
                ))[:300]
                if not ids:
                    return Response.error(400, "session_ids 是空的")
                agent = adapter._agent_ref
                if agent is None:
                    return Response.error(503, "Agent 还没起来")
                manager = _sess()
                deleted: list[str] = []
                failed: list[dict[str, str]] = []
                for sid in ids:
                    selected = manager.find(sid, owner_uid=uid)
                    if selected is None:
                        failed.append({"id": sid, "error": "会话不存在"})
                        continue
                    try:
                        await agent.clear_session(
                            selected.key, owner_uid=uid, delete=True
                        )
                    except PermissionError as exc:
                        failed.append({"id": sid, "error": str(exc)})
                    except (ValueError, OSError) as exc:
                        log.error("批量删除会话失败 %s：%s", sid, exc, exc_info=True)
                        failed.append({"id": sid, "error": f"删不了：{exc}"})
                    else:
                        deleted.append(sid)
                return Response.json({
                    "ok": bool(deleted),
                    "deleted": deleted,
                    "failed": failed,
                })

            sid = str(body.get("session_id") or body.get("id") or "").strip()
            if not sid:
                return Response.error(400, "缺少 session_id")
            manager = _sess()
            selected = manager.find(sid, owner_uid=uid)
            if selected is None:
                return Response.error(404, "会话不存在")
            agent = adapter._agent_ref
            if agent is None:
                return Response.error(503, "Agent 还没起来")
            try:
                result = await agent.clear_session(
                    selected.key, owner_uid=uid, delete=True
                )
            except PermissionError as exc:
                return Response.error(403, str(exc))
            except (ValueError, OSError) as exc:
                log.error("删除会话失败：%s", exc, exc_info=True)
                return Response.error(500, f"删不了：{exc}")
            # `deleted` 这个字段老前端读的是「被删的会话 id」，
            # 清理统计里的同名布尔值会把它覆盖掉 —— 只留一个含义。
            body_out = {k: v for k, v in result.items() if k != "deleted"}
            body_out.update({"ok": True, "deleted": sid})
            return Response.json(body_out)

        @app.post("/api/sessions/copy")
        async def post_session_copy(query: dict, body: dict) -> Response:
            from ..identity import effective_uid as _eff
            from ..session import get_sessions as _sess
            from ..spaces import get_spaces

            body = body or {}
            uid = _eff(str(body.get("uid") or _first(query, "uid", "me"))[:120])
            source = _sess().find(str(body.get("session_id") or body.get("id") or ""), owner_uid=uid)
            if source is None:
                return Response.error(404, "会话不存在")
            spaces = get_spaces()
            target = spaces.get(str(body.get("space_id") or "")) or spaces.active(uid)
            clone = _sess().create(uid, space_id=target.slug, title=str(body.get("title") or (source.inferred_title() + "（副本）")))
            clone.history.extend(list(source.history))
            clone.last_files = list(source.last_files)
            clone.references = list(source.references)
            clone.knowledge_scope = dict(source.knowledge_scope)
            clone.directory_snapshot = spaces.snapshot(target.slug)
            _sess().save(clone.key)
            return Response.json({"ok": True, "session": clone.to_record()})

        @app.post("/api/sessions/share")
        async def post_session_share(query: dict, body: dict) -> Response:
            from ..identity import effective_uid as _eff
            from ..session import get_sessions as _sess

            body = body or {}
            uid = _eff(str(body.get("uid") or _first(query, "uid", "me"))[:120])
            sid = str(body.get("session_id") or body.get("id") or "").strip()
            manager = _sess()
            st = manager.find(sid, owner_uid=uid)
            if st is None:
                return Response.error(404, "会话不存在")
            enabled = body.get("shared", True) is not False
            if enabled:
                st.shared = True
                st.shared_token = st.shared_token or uuid.uuid4().hex
            else:
                st.shared = False
                st.shared_token = ""
            manager.save(st.key)
            return Response.json({
                "ok": True,
                "session_id": st.session_id,
                "shared": st.shared,
                "share_token": st.shared_token,
            })

        @app.get("/api/sessions/shared")
        async def get_shared_session(query: dict) -> Response:
            """按分享令牌只读回放会话，供本机或受控内网预览使用。"""
            from ..session import get_sessions as _sess

            token = _first(query, "token", "").strip()[:160]
            if not token:
                return Response.error(400, "缺少分享令牌")
            found = None
            for candidate in _sess().all().values():
                if candidate.shared and candidate.shared_token == token:
                    found = candidate
                    break
            if found is None:
                return Response.error(404, "分享已失效或不存在")
            return Response.json({
                "ok": True,
                "session": found.to_record(),
                "history": list(found.history),
            })

        @app.get("/api/library/index")
        async def get_library_index(query: dict) -> Response:
            from ..identity import effective_uid as _eff
            from ..knowledge import get_index
            from ..spaces import get_spaces

            uid = _eff(_first(query, "uid", "me"))
            spaces = get_spaces()
            space = spaces.resolve(uid, _first(query, "space_id", ""))
            idx = get_index(space.slug, spaces.dir(space.slug))
            refresh = _first(query, "refresh", "") == "1"
            status = await asyncio.to_thread(idx.refresh if refresh else idx.status)
            return Response.json({"ok": True, "space_id": space.slug, "index": status})

        @app.post("/api/library/index/refresh")
        async def post_library_index_refresh(query: dict, body: dict) -> Response:
            from ..identity import effective_uid as _eff
            from ..knowledge import get_index
            from ..spaces import get_spaces

            body = body or {}
            uid = _eff(str(body.get("uid") or _first(query, "uid", "me"))[:120])
            spaces = get_spaces()
            space = spaces.resolve(uid, str(body.get("space_id") or ""))
            status = await asyncio.to_thread(get_index(space.slug, spaces.dir(space.slug)).refresh)
            return Response.json({"ok": True, "space_id": space.slug, "index": status})

        @app.get("/api/context")
        async def get_context_bus(query: dict) -> Response:
            """团队共享上下文（黑板）的只读快照。

            为什么必须能看见：多员工协同出问题时，第一个要回答的问题是
            「另一个员工当时看到了什么」。看不到就只能猜。
            `conflicts` 单独列出来 —— 有分歧不许藏。
            """
            from ..identity import effective_uid as _eff
            from ..memory.bus import get_bus
            from ..spaces import get_spaces

            uid = _eff(_first(query, "uid", "me"))
            spaces = get_spaces()
            space = spaces.resolve(uid, _first(query, "space_id", ""))
            bus = get_bus(space.slug, spaces.dir(space.slug))
            snap = bus.snapshot()
            snap["digest"] = bus.digest(max_chars=2000)
            try:
                from ..collab import SHARE_HELP, SHARE_LABEL, SHARE_MODES, describe_share

                snap["sharing"] = {
                    "help": SHARE_HELP,
                    "modes": [{"id": m, "label": SHARE_LABEL[m],
                               "desc": describe_share(m)} for m in SHARE_MODES],
                }
            except Exception:  # noqa: BLE001
                pass
            return Response.json({"ok": True, **snap})

        @app.post("/api/context/post")
        async def post_context_entry(query: dict, body: dict) -> Response:
            """人工往黑板写一条（比如主管拍板的决策）。"""
            from ..identity import effective_uid as _eff
            from ..memory.bus import get_bus
            from ..spaces import get_spaces

            body = body or {}
            uid = _eff(str(body.get("uid") or _first(query, "uid", "me"))[:120])
            spaces = get_spaces()
            space = spaces.resolve(uid, str(body.get("space_id") or ""))
            bus = get_bus(space.slug, spaces.dir(space.slug))
            try:
                entry = bus.post(
                    str(body.get("kind") or "fact"),
                    str(body.get("text") or ""),
                    key=str(body.get("key") or ""),
                    value=body.get("value", ""),
                    by=str(body.get("by") or "控制台"),
                    evidence=str(body.get("evidence") or ""),
                    confidence=body.get("confidence", 0.8),
                    tags=body.get("tags") or [],
                )
            except ValueError as exc:
                return Response.error(400, str(exc))
            return Response.json({"ok": True, "entry": entry.to_dict()})

        @app.get("/api/library/search")
        async def get_library_search(query: dict) -> Response:
            from ..identity import effective_uid as _eff
            from ..knowledge import get_index
            from ..spaces import get_spaces

            uid = _eff(_first(query, "uid", "me"))
            spaces = get_spaces()
            space = spaces.resolve(uid, _first(query, "space_id", ""))
            q = _first(query, "q", "")
            limit = _bounded_limit(_first(query, "limit", "20"), default=20, maximum=100)
            idx = get_index(space.slug, spaces.dir(space.slug))
            rows = await asyncio.to_thread(idx.search, q, limit=limit)
            return Response.json({"ok": True, "space_id": space.slug, "query": q, "items": rows})

        # ---------------------------------------------------- 建档引导
        # >> 不问账号密码，但得先了解这个人<<
        # 产品地基是「不确定就问你」，而这要求**它先知道你**。
        # 原来档案文件存在却从来没人问过里面该写什么 ——
        # 用户直接就能说话，它对使用者一无所知就开始干活。
        # 问的是「答了立刻见效」的四件事，每题都能跳过。
        @app.get("/api/onboarding")
        async def get_onboarding(query: dict) -> Response:
            uid = _first(query, "uid", "me")
            from ..onboarding import state_of

            try:
                return Response.json(state_of(uid))
            except Exception as exc:  # noqa: BLE001
                log.error("查建档状态失败：%s", exc, exc_info=True)
                return Response.json({"ok": False, "error": str(exc)[:120],
                                      "needed": False, "step": None})

        @app.post("/api/onboarding/start")
        async def post_onboarding_start(query: dict, body: dict) -> Response:
            uid = _first(query, "uid", "me")
            from ..onboarding import start as _start

            try:
                return Response.json(_start(uid))
            except Exception as exc:  # noqa: BLE001
                log.error("开始建档失败：%s", exc, exc_info=True)
                return Response.error(500, f"没能开始：{exc}")

        @app.post("/api/onboarding/answer")
        async def post_onboarding_answer(query: dict, body: dict) -> Response:
            uid = _first(query, "uid", "me")
            text = str((body or {}).get("text") or "")
            if not text.strip():
                # >> 空回答要说清，不要当成答完<<
                # 返回 200 + 同一题，前端重新显示它。
                # 返回错误的话前端只能弹个红条，而用户根本不知道该重答什么。
                from ..onboarding import state_of

                st = state_of(uid)
                st["ok"] = False
                st["why"] = "没听清，你回一个序号或者说你的想法。"
                return Response.json(st)
            from ..onboarding import answer as _answer

            try:
                return Response.json(_answer(uid, text))
            except Exception as exc:  # noqa: BLE001
                log.error("建档回答处理失败：%s", exc, exc_info=True)
                return Response.error(500, f"这句没接住：{exc}")

        @app.get("/api/state")
        async def state(query: dict) -> Response:
            from ..identity import effective_uid

            who = effective_uid(_first(query, "uid", "local-user")[:64])
            data: dict[str, Any] = {"ok": True}
            try:
                from ..context import measure, window_for
                from ..profile import get_profile
                from ..skills import get_skills
                from ..spaces import get_spaces
                from ..tasks import get_tasks

                spaces = get_spaces()
                active = spaces.active_slug(who)
                space_list = spaces.list()
                data["sessions"] = await _session_snapshot(who)
                data["knowledge"] = await _knowledge_snapshot(who, active)
                data["spaces"] = {
                    "active": active,
                    "count": len(space_list),
                    "items": [
                        {
                            "slug": s.slug,
                            "title": s.title,
                            "files": spaces.file_count(s.slug),
                            "active": s.slug == active,
                        }
                        for s in space_list
                    ],
                    "files": spaces.files(active, limit=60),
                    "root": str(spaces.dir(active).parent),
                }

                ts = get_tasks(who)
                data["tasks"] = {
                    "summary": ts.summary(),
                    "open": [{"id": t.id, "title": t.title} for t in ts.open_tasks()],
                    "done": [
                        {"id": t.id, "title": t.title, "done_at": t.done_at}
                        for t in ts.done_tasks()[-8:]
                    ],
                    "done_count": len(ts.done_tasks()),
                }

                pf = get_profile(who)
                data["profile"] = {
                    "count": pf.count(),
                    "summary": pf.summary(),
                    "path": str(pf.path),
                    "entries": [{"section": s, "text": t} for s, t in pf.all_entries()][:40],
                }

                # >> 建档状态跟着 state 一起给<<
                # 前端首屏要靠它决定「要不要弹建档卡片」，
                # 单独再调一个接口就多一次往返，
                # 而且会出现「state 到了、onboarding 还没到」的中间态
                # —— 那个中间态的表现是卡片闪一下又消失。
                try:
                    from ..onboarding import state_of

                    ob = state_of(who)
                    # 只给界面要用的两样：要不要弹、进度。
                    # 题目本身在 start 之后才给，避免首屏带一坨没用的字。
                    data["onboard"] = {
                        "needed": bool(ob.get("needed")),
                        "started": bool(ob.get("started")),
                        "done": bool(ob.get("done")),
                        "index": ob.get("index", 0),
                        "total": ob.get("total", 0),
                        "step": ob.get("step"),
                    }
                except Exception as exc:  # noqa: BLE001
                    # >> 这一项挂了不能拖垮整个首屏<<
                    # state 里有十几项，档案和技能数都是次要的；
                    # 因为建档读不出来就整个界面打不开，是本末倒置。
                    log.warning("建档状态没取到（首屏不弹引导）：%s", exc)
                    data["onboard"] = {"needed": False, "started": False,
                                       "done": True, "index": 0, "total": 0,
                                       "step": None}

                from ..schedules import get_schedules

                sch = get_schedules(who)
                data["schedules"] = {
                    "count": sch.count(),
                    "active": sch.active_count(),
                    "summary": sch.summary(),
                    "items": [s.to_dict() for s in sorted(sch.items, key=lambda x: x.id)],
                }

                # >> 这里必须丢线程池 <<
                # get_skills() 实测 27~56ms；/api/state 每 5 秒被轮询一次，
                # 直接在事件循环里跑就是每 5 秒卡一下 —— 打字/流式输出会顿。
                sk = await asyncio.to_thread(get_skills)
                items = [
                    {
                        "id": s.id, "title": s.title, "kind": s.kind,
                        "version": s.version, "builtin": s.builtin,
                        "device": s.device, "always": s.always, "issues": s.issues[:3],
                        # 面板要展示「这技能干什么 + 怎么触发」，
                        # 光给 id 和版本号用户看不出装它有什么用。
                        "description": getattr(s, "description", "") or "",
                        "triggers": list(getattr(s, "triggers", []) or [])[:8],
                    }
                    for s in sk.list()
                ]
                # 安装来源：面板上要能回答「这个技能从哪装的」。
                # 读一个小 JSON，和技能扫描一起丢线程池。
                try:
                    from ..skills import read_install_log

                    provenance = await asyncio.to_thread(read_install_log)
                except Exception as exc:  # noqa: BLE001
                    log.debug("技能来源记录读取失败：%s", exc)
                    provenance = {}
                ids = {item["id"] for item in items}
                data["skills"] = {
                    "count": sk.count(),
                    "dir": str(sk.skills_dir),
                    "items": items,
                    "provenance": {
                        key: value for key, value in provenance.items() if key in ids
                    },
                }

                # 设备 Skill / 数字员工配置也是状态真源；读取走线程池，避免扫描参数文件堵住流式消息。
                try:
                    from ..device_skills import device_state, employee_snapshot

                    devices, employees = await asyncio.gather(
                        asyncio.to_thread(device_state),
                        asyncio.to_thread(employee_snapshot),
                    )
                    data["devices"] = devices
                    data["employees"] = employees
                except Exception as exc:  # noqa: BLE001
                    log.warning("设备 Skill 状态没生成：%s", exc, exc_info=True)
                    data["devices"] = {"ok": False, "catalog": [], "installed": [], "error": str(exc)[:120]}
                    data["employees"] = {"ok": False, "items": [], "error": str(exc)[:120]}

                # MCP：server 数 + 已发现的工具数（不主动连接，避免拖慢刷新）
                try:
                    from ..mcp import get_manager

                    mgr = get_manager()
                    mtools = await mgr.all_tools()
                    data["mcp"] = {
                        "servers": [
                            {"name": c.name, "command": c.command, "url": c.url}
                            for c in mgr.configured()
                        ],
                        "tool_count": len(mtools),
                        "tools": [
                            {"name": t.qualified_name, "desc": t.description,
                             "server": t.server}
                            for t in mtools[:60]
                        ],
                    }
                except Exception:  # noqa: BLE001
                    data["mcp"] = {"servers": [], "tool_count": 0, "tools": []}

                if adapter._agent_ref is not None:
                    from ..ai import get_ai
                    from ..session import get_sessions

                    st = get_sessions().get(f"{adapter.name}:{who}")
                    data["employee_id"] = str(getattr(st, "employee_id", "") or "").strip()
                    ai = get_ai()
                    win = window_for(ai.endpoint.model, ai.endpoint.provider_id)
                    # 分段要真实：把「人设 / 档案 / 技能 / 工具说明」喂进去。
                    # 不然用量面板里只有一坨"其他系统提示"，看不出大头在哪。
                    sp: dict = {}
                    try:
                        from ..identity import effective_uid
                        from ..preamble import system_parts as _sys_parts

                        # >> 这一段是全接口最贵的一步 <<
                        # system_parts() 会扫工作区（冷扫实测 0.9 秒）、
                        # 读技能、拼提示词。它以前是**同步**跑的，
                        # /api/state 每 5 秒来一次 → 事件循环每 30 秒
                        # 被堵 0.9 秒。实测证据：一个毫秒级的 /api/privacy
                        # 排在它后面，响应时间被拖到 687ms。
                        sp = await asyncio.to_thread(_sys_parts, effective_uid(who))
                    except Exception:  # noqa: BLE001
                        sp = {}
                    usage = await asyncio.to_thread(
                        measure, st, "", window=win,
                        session_total=int(ai.usage_total.get("total", 0)),
                        system_parts=sp,
                    )
                    data["context"] = usage.to_dict()
                    data["ai"] = {
                        "provider": ai.endpoint.provider_label,
                        "model": ai.endpoint.model,
                        "offline": not ai.endpoint.api_key,
                    }
                    # LLM 精确统计（用量浮层）：TTFT / 输出速度 / 缓存命中 ——
                    # 全部来自流式实测，非估算。
                    data["llm"] = ai.telemetry()
                    # 左下角 Token Plan 条用：本机月度账本（跨重启），
                    # session 保留本进程用量，别把「本次」和「本月」混了。
                    try:
                        from ..usage import snapshot as _usage_snapshot

                        ledger = await asyncio.to_thread(_usage_snapshot)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("读取月度用量账本失败：%s", exc)
                        ledger = {}
                    data["usage"] = {
                        "total": int(ledger.get("used") or 0),
                        "session": int(ai.usage_total.get("total", 0)),
                        "month": str(ledger.get("month") or ""),
                        "quota": int(ledger.get("quota") or 0),
                        "remaining": int(ledger.get("remaining") or 0),
                        "source": "local_ledger",
                    }
                    data["stats"] = adapter._agent_ref.status()
                    # 「正在操控你的电脑」指示器的状态
                    data["control"] = dict(adapter._agent_ref.control)

                    # >> 插件清单（三套机制聚合而来）<<
                    try:
                        from ..pluginstore import get_plugins

                        ps = get_plugins()
                        data["plugins"] = {
                            "stats": ps.stats(),
                            "items": [p.to_dict() for p in ps.list()],
                        }
                    except Exception as exc:  # noqa: BLE001
                        log.warning("插件清单没生成：%s", exc, exc_info=True)
                        data["plugins"] = {"stats": {}, "items": [],
                                           "error": str(exc)[:120]}

                    # >> 首次引导有没有确认过 <<
                    # 判断放在这里而不是前端本地存 —— 本地那份可能被清掉，
                    # 而「该不该再问一次」得由真正知道答案的那边决定。
                    try:
                        data["onboarded"] = _onboard_flag()
                    except Exception as exc:  # noqa: BLE001
                        #读不到就当没确认过 → 引导会再出现一次。
                        # 宁可多问一次，也不要用户以为已经设好了。
                        log.warning("引导状态读取失败：%s", exc)
                        data["onboarded"] = False

                try:
                    from ..catalog import summary as _cat_summary

                    data["catalog"] = {"summary": _cat_summary()}
                except Exception as exc:  # noqa: BLE001
                    # >> 原来这里和下面都是 `pass` <<
                    # 静默 pass 的后果：控制台左侧会**少一块内容**，
                    # 而界面上没有任何提示 —— 用户以为功能本来就没有。
                    # 这跟「设置页全是占位」是同一类病。
                    # 规矩：降级可以，但必须留痕。
                    log.warning("工具清单没生成：%s", exc)
                    data["catalog"] = {"summary": None, "error": str(exc)[:120]}

                try:
                    # 聊天室在侧栏要有个数字，不然讨论跑完了没人知道去看哪一页。
                    # 这里**只读内存里在跑的房间号**，不去翻 聊天室/ 目录：
                    # /api/state 每 5 秒来一次，为一块徽标每 5 秒解析几十个
                    # JSON 文件，正是用户抱怨过的「经常会卡死」那种自己加出来的负载。
                    from ..plugins.forum import get_forum

                    forum = get_forum()
                    if forum is None:
                        data["forum"] = {"mounted": False}
                    else:
                        ids = [str(x) for x in forum.running_ids()]
                        data["forum"] = {"mounted": True, "running": ids,
                                         "count": len(ids)}
                except Exception as exc:  # noqa: BLE001
                    log.warning("聊天室状态没读出来：%s", exc)
                    data["forum"] = {"mounted": False, "error": str(exc)[:120]}

                try:
                    from ..maturity import overall as _overall

                    m = _overall()
                    data["maturity"] = {
                        "short": f"{m['percent']}%",
                        "sum": m["level_sum"], "top": m["level_top"],                    }
                except Exception as exc:  # noqa: BLE001
                    log.warning("成熟度没算出来：%s", exc)
                    data["maturity"] = None

                from ..wechat import status as wechat_status

                running = [a.name for a in (adapter._agent_ref.adapters
                                            if adapter._agent_ref else [])]
                # >> 这一句会去连网关端口，连不通要等超时（实测 307ms）<<
                # 同步跑 = 事件循环每 5 秒堵 0.3 秒。丢线程池。
                data["wechat"] = await asyncio.to_thread(wechat_status, running)
                # 自动检查/自动安装的进度 —— 界面要能看见「现在进行到哪一步」
                try:
                    from .. import wechat_bootstrap

                    data["wechat"]["setup"] = wechat_bootstrap.snapshot()
                except Exception as exc:  # noqa: BLE001
                    log.debug("微信自举状态读不到：%s", exc)
            except Exception as exc:  # noqa: BLE001
                log.warning("生成控制台状态失败：%s", exc)
                data["error"] = str(exc)[:200]
            return Response.json(data)

        @app.get("/health")
        async def health(query: dict) -> Response:
            return Response.json({
                "ok": True,
                "status": "ok",
                "service": "agentteam",
                "server_mode": ServerAuth.server_mode(),
            })

        @app.get("/ready")
        async def ready(query: dict) -> Response:
            """给负载均衡/容器探针用：配置能读、数据目录能写才算就绪。"""
            from ..config import DATA_DIR, get_config

            try:
                get_config()
                DATA_DIR.mkdir(parents=True, exist_ok=True)
                writable = os.access(DATA_DIR, os.W_OK)
            except Exception as exc:  # noqa: BLE001
                return Response.json(
                    {"ok": False, "ready": False, "detail": type(exc).__name__},
                    status=503,
                )
            if not writable:
                return Response.json(
                    {"ok": False, "ready": False, "detail": "数据目录不可写"},
                    status=503,
                )
            return Response.json({"ok": True, "ready": True})

        @app.get("/api/usage")
        async def get_usage(query: dict) -> Response:
            """月度 token 账本。前端可以不用，企业侧/监控侧可直接读。"""
            from ..usage import snapshot as _usage_snapshot

            try:
                data = await asyncio.to_thread(_usage_snapshot)
                return Response.json({"ok": True, **data})
            except Exception as exc:  # noqa: BLE001
                return Response.error(500, f"读取用量账本失败：{type(exc).__name__}")

        @app.get("/api/enterprise/whoami")
        async def enterprise_whoami(query: dict) -> Response:
            from ..identity import current_enterprise

            ctx = current_enterprise()
            if ctx:
                return Response.json({"ok": True, "identity": ctx})
            return Response.json({"ok": True, "identity": {
                "source": "local", "role": "owner", "tenant_id": "", "user_id": "",
            }})

        @app.post("/api/enterprise/bootstrap")
        async def enterprise_bootstrap(query: dict, body: dict) -> Response:
            """只允许本机初始化，避免公网第一次请求就把企业建走。"""
            if not _is_local(query):
                return Response.error(403, "企业初始化只允许在本机执行")
            from .. import enterprise

            try:
                created = enterprise.bootstrap(
                    str(body.get("tenant_name") or "默认企业"),
                    str(body.get("email") or "admin@local"),
                )
            except Exception as exc:  # noqa: BLE001
                return Response.error(500, f"初始化失败：{type(exc).__name__}")
            if created is None:
                return Response.error(409, "企业已初始化；请用已有管理员 Key 操作")
            return Response.json({"ok": True, **created,
                                  "note": "API Key 只显示这一次，请立即保存"})

        def _enterprise_actor() -> tuple[dict[str, Any] | None, Response | None]:
            from ..identity import current_enterprise

            ctx = current_enterprise()
            if ctx:
                return ctx, None
            # 走到这里说明已经通过浏览器登录（MiniApp.auth）或是本机桌面；
            # 企业接口不再要求二次登录，但租户范围仍由 API Key 上下文决定。
            return {"role": "owner", "tenant_id": "", "user_id": "", "source": "local"}, None

        def _enterprise_tenant(ctx: dict[str, Any], requested: str = "") -> str:
            if ctx.get("tenant_id"):
                return str(ctx["tenant_id"])
            return str(requested or "").strip()

        @app.get("/api/enterprise/tenants")
        async def enterprise_tenants(query: dict) -> Response:
            from .. import enterprise

            ctx, error = _enterprise_actor()
            if error:
                return error
            if ctx.get("role") not in ("admin", "owner"):
                return Response.error(403, "需要管理员权限")
            return Response.json({"ok": True, "items": enterprise.list_tenants()})

        @app.post("/api/enterprise/tenants")
        async def enterprise_create_tenant(query: dict, body: dict) -> Response:
            from .. import enterprise

            ctx, error = _enterprise_actor()
            if error:
                return error
            if ctx.get("role") not in ("admin", "owner"):
                return Response.error(403, "需要管理员权限")
            try:
                item = enterprise.create_tenant(str(body.get("name") or ""), actor=ctx)
            except Exception as exc:  # noqa: BLE001
                return Response.error(400, str(exc))
            return Response.json({"ok": True, "item": item})

        @app.get("/api/enterprise/users")
        async def enterprise_users(query: dict) -> Response:
            from .. import enterprise

            ctx, error = _enterprise_actor()
            if error:
                return error
            if ctx.get("role") not in ("admin", "owner"):
                return Response.error(403, "需要管理员权限")
            tenant = _enterprise_tenant(ctx, _first(query, "tenant_id", ""))
            if not tenant:
                return Response.error(400, "缺少 tenant_id")
            return Response.json({"ok": True, "items": enterprise.list_users(tenant)})

        @app.post("/api/enterprise/users")
        async def enterprise_create_user(query: dict, body: dict) -> Response:
            from .. import enterprise

            ctx, error = _enterprise_actor()
            if error:
                return error
            if ctx.get("role") not in ("admin", "owner"):
                return Response.error(403, "需要管理员权限")
            tenant = _enterprise_tenant(ctx, str(body.get("tenant_id") or ""))
            if not tenant:
                return Response.error(400, "缺少 tenant_id")
            try:
                item = enterprise.create_user(
                    tenant, str(body.get("email") or ""),
                    str(body.get("name") or ""), str(body.get("role") or "member"), actor=ctx,
                )
            except Exception as exc:  # noqa: BLE001
                return Response.error(400, str(exc))
            return Response.json({"ok": True, "item": item})

        @app.get("/api/enterprise/keys")
        async def enterprise_keys(query: dict) -> Response:
            from .. import enterprise

            ctx, error = _enterprise_actor()
            if error:
                return error
            if ctx.get("role") not in ("admin", "owner"):
                return Response.error(403, "需要管理员权限")
            tenant = _enterprise_tenant(ctx, _first(query, "tenant_id", ""))
            if not tenant:
                return Response.error(400, "缺少 tenant_id")
            return Response.json({"ok": True, "items": enterprise.list_keys(tenant)})

        @app.post("/api/enterprise/keys")
        async def enterprise_create_key(query: dict, body: dict) -> Response:
            from .. import enterprise

            ctx, error = _enterprise_actor()
            if error:
                return error
            if ctx.get("role") not in ("admin", "owner"):
                return Response.error(403, "需要管理员权限")
            tenant = _enterprise_tenant(ctx, str(body.get("tenant_id") or ""))
            if not tenant:
                return Response.error(400, "缺少 tenant_id")
            try:
                raw, item = enterprise.create_key(
                    tenant, str(body.get("user_id") or ""),
                    label=str(body.get("label") or ""),
                    monthly_tokens=int(body.get("monthly_tokens") or 0),
                    role=str(body.get("role") or ""), actor=ctx,
                )
            except Exception as exc:  # noqa: BLE001
                return Response.error(400, str(exc))
            return Response.json({"ok": True, "item": item, "api_key": raw,
                                  "note": "API Key 只显示这一次，请立即保存"})

        @app.post("/api/enterprise/keys/revoke")
        async def enterprise_revoke_key(query: dict, body: dict) -> Response:
            from .. import enterprise

            ctx, error = _enterprise_actor()
            if error:
                return error
            if ctx.get("role") not in ("admin", "owner"):
                return Response.error(403, "需要管理员权限")
            tenant = _enterprise_tenant(ctx, str(body.get("tenant_id") or ""))
            key_id = str(body.get("key_id") or "")
            if not tenant or not key_id:
                return Response.error(400, "缺少 tenant_id 或 key_id")
            ok = enterprise.revoke_key(key_id, tenant, actor=ctx)
            return Response.json({"ok": ok}) if ok else Response.error(404, "没有这个 Key")

        @app.get("/api/enterprise/usage")
        async def enterprise_usage(query: dict) -> Response:
            from .. import enterprise

            ctx, error = _enterprise_actor()
            if error:
                return error
            tenant = _enterprise_tenant(ctx, _first(query, "tenant_id", ""))
            if not tenant:
                return Response.error(400, "缺少 tenant_id")
            user_id = _first(query, "user_id", "")
            if ctx.get("role") not in ("admin", "owner"):
                user_id = str(ctx.get("user_id") or "")
            data = enterprise.usage_summary(
                tenant, month=_first(query, "month", ""), user_id=user_id,
                key_id=_first(query, "key_id", ""),
            )
            return Response.json({"ok": True, **data})

        @app.get("/api/enterprise/audit")
        async def enterprise_audit(query: dict) -> Response:
            from .. import enterprise

            ctx, error = _enterprise_actor()
            if error:
                return error
            if ctx.get("role") not in ("admin", "owner"):
                return Response.error(403, "需要管理员权限")
            tenant = _enterprise_tenant(ctx, _first(query, "tenant_id", ""))
            if not tenant:
                return Response.error(400, "缺少 tenant_id")
            return Response.json({"ok": True, "items": enterprise.list_audit(
                tenant, limit=int(_first(query, "limit", "200") or 200))})

        @app.post("/api/enterprise/billing/import")
        async def enterprise_billing_import(query: dict, body: dict) -> Response:
            from .. import enterprise

            ctx, error = _enterprise_actor()
            if error:
                return error
            if ctx.get("role") not in ("admin", "owner"):
                return Response.error(403, "需要管理员权限")
            tenant = _enterprise_tenant(ctx, str(body.get("tenant_id") or ""))
            if not tenant:
                return Response.error(400, "缺少 tenant_id")
            try:
                result = enterprise.import_billing(
                    tenant, str(body.get("provider") or ""), str(body.get("month") or ""),
                    int(body.get("total_tokens") or 0),
                    float(body.get("amount_usd") or 0),
                    str(body.get("source") or "manual"),
                )
            except Exception as exc:  # noqa: BLE001
                return Response.error(400, str(exc))
            return Response.json({"ok": True, **result})

        @app.get("/api/enterprise/billing/reconcile")
        async def enterprise_billing_reconcile(query: dict) -> Response:
            from .. import enterprise

            ctx, error = _enterprise_actor()
            if error:
                return error
            if ctx.get("role") not in ("admin", "owner"):
                return Response.error(403, "需要管理员权限")
            tenant = _enterprise_tenant(ctx, _first(query, "tenant_id", ""))
            if not tenant:
                return Response.error(400, "缺少 tenant_id")
            return Response.json({"ok": True, **enterprise.reconcile_billing(
                tenant, _first(query, "provider", ""), _first(query, "month", ""))})

        @app.get("/api/status")
        async def status(query: dict) -> Response:
            data: dict[str, Any] = {"ok": True, "channel": adapter.name}
            if adapter._agent_ref is not None:
                data.update(adapter._agent_ref.status())
            data["clients"] = sum(len(v) for v in adapter._clients.values())
            return Response.json(data)

        def _sched_fields(body: dict) -> dict[str, Any]:
            fields: dict[str, Any] = {}
            for key in ("text", "name", "model", "kind", "channel", "employee_id"):
                if key in body:
                    fields[key] = str(body.get(key) or "")
            for key in ("hour", "minute", "weekday", "month", "day", "year", "interval_minutes"):
                if key in body and body.get(key) not in ("", None):
                    try:
                        fields[key] = int(body[key])
                    except (TypeError, ValueError):
                        raise ValueError(f"{key} 要填数字")
            if "enabled" in body:
                fields["enabled"] = bool(body["enabled"])
            if "expires" in body:
                raw = str(body.get("expires") or "").strip()[:10]
                if not raw:
                    fields["expires_at"] = 0.0
                else:
                    try:
                        fields["expires_at"] = datetime.strptime(raw, "%Y-%m-%d").replace(
                            hour=23, minute=59, second=59).timestamp()
                    except ValueError:
                        raise ValueError("有效期要写 YYYY-MM-DD")
            if "expires_at" in body:
                try:
                    fields["expires_at"] = float(body.get("expires_at") or 0)
                except (TypeError, ValueError):
                    raise ValueError("expires_at 要是时间戳")
            return fields

        def _schedule_employee_error(fields: dict[str, Any]) -> str:
            employee_id = str(fields.get("employee_id") or "").strip()
            if not employee_id:
                return ""
            from ..device_skills import employee_context

            return "" if employee_context(employee_id) is not None else "选择的数字员工不存在或已停用"

        @app.get("/api/schedules")
        async def schedules_get(query: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            from ..schedules import get_schedules

            store = get_schedules(_clean_uid(query))
            return Response.json({
                "ok": True, "summary": store.summary(),
                "items": [item.to_dict() for item in sorted(store.items, key=lambda x: x.id)],
            })

        @app.post("/api/schedules/create")
        async def schedules_create(query: dict, body: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            from ..schedules import get_schedules

            try:
                fields = _sched_fields(body or {})
            except ValueError as exc:
                return Response.error(400, str(exc))
            employee_error = _schedule_employee_error(fields)
            if employee_error:
                return Response.error(400, employee_error)
            text = str(fields.pop("text", "") or "").strip()
            if not text:
                return Response.error(400, "提示词不能为空")
            uid = _clean_uid(query)
            item, error = get_schedules(uid).create(text=text, sender=f"local:{uid}", **fields)
            if error or item is None:
                return Response.error(400, error or "新建定时任务失败")
            return Response.json({"ok": True, "schedule": item.to_dict()})

        @app.post("/api/schedules/update")
        async def schedules_update(query: dict, body: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            from ..schedules import get_schedules

            body = body or {}
            sid = body.get("id", body.get("schedule_id"))
            if sid in (None, ""):
                return Response.error(400, "缺少任务 id")
            try:
                fields = _sched_fields(body)
            except ValueError as exc:
                return Response.error(400, str(exc))
            store = get_schedules(_clean_uid(query))
            current = store.find(sid)
            if current is None:
                return Response.error(404, "没有这条定时任务")
            if current.employee_id and not str(fields.get("employee_id") or "").strip():
                return Response.error(400, "已绑定员工的定时任务不能清空员工身份")
            employee_error = _schedule_employee_error(fields)
            if employee_error:
                return Response.error(400, employee_error)
            item, error = store.update(sid, **fields)
            if error or item is None:
                return Response.error(400, error or "修改定时任务失败")
            return Response.json({"ok": True, "schedule": item.to_dict()})

        @app.post("/api/schedules/delete")
        async def schedules_delete(query: dict, body: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            from ..schedules import get_schedules

            body = body or {}
            raw_ids = body.get("ids", body.get("schedule_ids"))
            if isinstance(raw_ids, list):
                store = get_schedules(_clean_uid(query))
                deleted: list[int] = []
                failed: list[dict[str, Any]] = []
                for raw in dict.fromkeys(raw_ids):
                    try:
                        sid = int(raw)
                    except (TypeError, ValueError):
                        failed.append({"id": raw, "error": "任务 id 不对"})
                        continue
                    if store.remove(sid) is None:
                        failed.append({"id": sid, "error": "没有这条定时任务"})
                    else:
                        deleted.append(sid)
                return Response.json({
                    "ok": bool(deleted),
                    "deleted": deleted,
                    "failed": failed,
                })

            sid = body.get("id", body.get("schedule_id"))
            if sid in (None, ""):
                return Response.error(400, "缺少任务 id")
            if get_schedules(_clean_uid(query)).remove(sid) is None:
                return Response.error(404, "没有这条定时任务")
            return Response.json({"ok": True})

        @app.post("/api/schedules/toggle")
        async def schedules_toggle(query: dict, body: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            from ..schedules import get_schedules

            sid = (body or {}).get("id", (body or {}).get("schedule_id"))
            if sid in (None, ""):
                return Response.error(400, "缺少任务 id")
            item = get_schedules(_clean_uid(query)).toggle(sid)
            if item is None:
                return Response.error(404, "没有这条定时任务")
            return Response.json({"ok": True, "schedule": item.to_dict()})

        @app.get("/api/providers")
        async def providers(query: dict) -> Response:
            from ..ai.providers import PRESETS

            out = []
            for p in PRESETS.values():
                out.append({
                    "id": p.id,
                    "label": p.label,
                    "base_url": p.base_url,
                    "key_url": p.key_url,
                    "note": p.note,
                    "models": [
                        {
                            "id": m.id,
                            "label": m.label,
                            "recommended": m.recommended,
                            "available": m.available,
                            "vision": m.vision,
                        }
                        for m in p.models
                        if m.chat_capable
                    ],
                })
            return Response.json({"providers": out})

        # 聚合平台（OpenRouter / 硅基流动 / 百炼…）动辄几百个模型，内置清单永远追不上。
        # 所以除了预设，再给一条「按 Key 去问供应商要清单」的路子。
        _LIVE_MODELS_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}

        @app.get("/api/ai/models")
        async def live_models(query: dict) -> Response:
            if not _is_local(query):
                return Response.error(403, "只允许从本机控制台调用")
            from ..ai.providers import get_preset, normalize_provider_id
            from ..config import provider_api_key, provider_base_url

            provider = normalize_provider_id(_first(query, "provider", ""))
            if not provider:
                return Response.error(400, "缺少 provider")
            api_key = provider_api_key(provider)
            if not api_key:
                return Response.error(400, "这家还没填 API Key，先去配置")
            base_url = provider_base_url(provider).rstrip("/")
            if not base_url.startswith(("http://", "https://")):
                return Response.error(400, "接口地址不是 http(s)")

            now = time.time()
            cached = _LIVE_MODELS_CACHE.get(provider)
            if cached and now - cached[0] < 600 and _first(query, "refresh", "") != "1":
                return Response.json({"ok": True, "provider": provider, "cached": True,
                                      "models": cached[1]})

            import httpx

            def _pull() -> list[dict[str, Any]]:
                with httpx.Client(timeout=20.0, follow_redirects=False) as client:
                    resp = client.get(base_url + "/models",
                                      headers={"Authorization": f"Bearer {api_key}"})
                if resp.status_code != 200:
                    raise ValueError(f"供应商返回 {resp.status_code}")
                payload = resp.json()
                rows = payload.get("data") if isinstance(payload, dict) else None
                if not isinstance(rows, list):
                    raise ValueError("返回里没有 data 列表")
                out: list[dict[str, Any]] = []
                seen: set[str] = set()
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    mid = str(row.get("id") or "").strip()
                    if not mid or len(mid) > 200 or mid in seen:
                        continue
                    seen.add(mid)
                    out.append({
                        "id": mid,
                        "owned_by": str(row.get("owned_by") or "")[:80],
                        # 各家字段名不统一，能拿到就拿，拿不到就空着 —— 不编。
                        "context_window": int(row.get("context_length") or row.get("max_context_length") or 0)
                        if str(row.get("context_length") or row.get("max_context_length") or "").isdigit() else 0,
                    })
                    if len(out) >= 2000:
                        break
                out.sort(key=lambda r: r["id"].lower())
                return out

            try:
                models = await asyncio.to_thread(_pull)
            except Exception as exc:  # noqa: BLE001
                from ..collab import redact

                return Response.error(502, "拉模型清单失败：" + redact(str(exc))[:200])
            _LIVE_MODELS_CACHE[provider] = (now, models)
            return Response.json({"ok": True, "provider": provider, "cached": False,
                                  "base_url": base_url, "models": models,
                                  "preset": get_preset(provider).label})

        @app.get("/api/sessions/events")
        async def session_events(query: dict) -> Response:
            """会话事件流（只追加日志）——执行详情面板的数据源。"""
            from ..config import DATA_DIR
            from ..eventstream import EventStream
            from ..identity import effective_uid as _eff
            from ..session import get_sessions as _sess

            uid = _eff(_first(query, "uid", "me"))
            st = _sess().find(_first(query, "session_id", ""), owner_uid=uid)
            if st is None:
                return Response.error(404, "会话不存在")
            try:
                limit = max(1, min(2000, int(_first(query, "limit", "600") or 600)))
            except (TypeError, ValueError):
                limit = 600
            stream = EventStream(DATA_DIR / "事件流", st.key)
            rows: list[dict[str, Any]] = []
            try:
                for ev in stream.tail(limit):
                    data = ev.data if isinstance(ev.data, dict) else {}
                    rows.append({
                        "seq": ev.seq,
                        "at": ev.at,
                        "kind": ev.kind,
                        "text": (ev.text or "")[:600],
                        "source": ev.source,
                        "ref": ev.ref,
                        "call_id": str(data.get("id") or "")[:160],
                        "name": str(data.get("name") or data.get("tool") or "")[:120],
                        "ok": data.get("ok"),
                        "ms": data.get("ms"),
                        "status": data.get("status") or "",
                        "round": data.get("round"),
                        "employee_id": str(data.get("employee_id") or "")[:100],
                        "task_id": str(data.get("task_id") or "")[:120],
                        "board": str(data.get("board") or "")[:40],
                    })
            except Exception as exc:  # noqa: BLE001
                log.warning("读事件流失败：%s", exc)
                return Response.json({"ok": True, "events": [], "note": "事件流读不到"})
            return Response.json({"ok": True, "events": rows})

        @app.post("/api/ai/test")
        async def test_ai(query: dict, body: dict) -> Response:
            """用表单里的临时配置真测模型能力，不保存 Key、不改全局客户端。"""
            from urllib.parse import urlsplit

            from ..ai.client import AIClient
            from ..ai.providers import ResolvedEndpoint, get_preset, normalize_provider_id
            from ..config import get_config

            if not _is_local(query):
                return Response.error(403, "模型自测只允许从本机控制台调用")
            if not isinstance(body, dict):
                return Response.error(400, "自测参数格式不对")

            cfg = get_config()
            provider = normalize_provider_id(str(body.get("provider") or cfg.ai.provider))
            preset = get_preset(provider)
            model = str(body.get("model") or "").strip() or preset.default_model()
            base_url = str(body.get("base_url") or "").strip() or preset.base_url
            supplied_key = str(body.get("api_key") or "").strip()
            if len(supplied_key) > 8192:
                return Response.error(400, "API Key 长度不合理")
            active_provider = normalize_provider_id(cfg.ai.provider)
            active_url = cfg.ai.base_url or get_preset(active_provider).base_url
            same_endpoint = (provider == active_provider
                             and base_url.rstrip("/") == active_url.rstrip("/"))
            api_key = supplied_key or (cfg.ai.api_key if body.get("use_saved_key") is True and same_endpoint else "")
            if not api_key:
                return Response.error(400, "先填 API Key；自测不会保存它")
            if not model:
                return Response.error(400, "请填模型 ID")
            try:
                parsed = urlsplit(base_url)
            except ValueError:
                return Response.error(400, "Base URL 格式不对")
            if (parsed.scheme not in {"http", "https"} or not parsed.netloc
                    or parsed.username or parsed.password or parsed.fragment):
                return Response.error(400, "Base URL 必须是无凭据的 HTTP(S) 地址")

            endpoint = ResolvedEndpoint(
                provider_id=provider,
                provider_label=preset.label,
                base_url=base_url,
                model=model,
                api_key=api_key,
                temperature=cfg.ai.temperature,
                top_p=cfg.ai.top_p,
                reasoning_effort=getattr(cfg.ai, "reasoning_effort", "") or "",
                is_native=provider != "custom" and base_url.rstrip("/") == preset.base_url.rstrip("/"),
            )
            client = AIClient(endpoint)
            client.cfg = cfg.ai.model_copy(update={
                "fallback_models": [], "allow_offline_fallback": False,
                "max_retries": 0, "timeout": 20.0,
                "stream_idle_timeout": 25.0, "stream_total_timeout": 35.0,
            })
            try:
                async with asyncio.timeout(125):
                    report = await client.capability_check()
                return Response.json({"ok": True, **report})
            except Exception as exc:  # noqa: BLE001
                from ..collab import redact

                return Response.json({"ok": True, "model": model, "provider": provider,
                                      "checks": {"chat": False, "json": False, "tools": False},
                                      "details": {"test": redact(str(exc))[:500]},
                                      "error": "自测中断"})
            finally:
                await client.aclose()

        # ---------------------------------------------------- 设置（读 / 写）
        #
        # 这是「在哪里配置 API」的答案：控制台里的「设置」面板。
        # 以前只能让用户去手改 配置/配置.yaml —— 那对普通人不是答案。

        def _settings_payload() -> dict:
            from ..ai.providers import PRESETS
            from ..config import (config_env_override, config_path, get_config,
                                  provider_environment_lock, provider_key_configured)
            from ..security import ACTION_RISK_TAGS, ALWAYS_CONFIRM, effective_mode as _eff_mode

            cfg = get_config()
            key = cfg.ai.api_key or ""
            masked = (key[:6] + "…" + key[-4:]) if len(key) > 12 else ("已配置" if key else "")
            key_state = provider_key_configured()

            def provider_models(preset) -> list[dict[str, Any]]:
                rows = [
                    {
                        "id": m.id,
                        "label": m.label,
                        "context_window": m.context_window,
                        "vision": m.vision,
                        "recommended": m.recommended,
                        # 退役模型照样列出来（带标记），但界面必须能区分，
                        # 否则用户选到一个「会直接报错」的模型还以为配好了。
                        "available": m.available,
                        "note": m.note,
                        "reasoning_levels": ["low", "high", "max"] if (
                            preset.id == "deepseek" and m.id in {"deepseek-flash", "deepseek-v4-flash", "deepseek-v4-pro"}
                        ) else [],
                    }
                    for m in preset.models if m.chat_capable
                ]
                # 用户手填的模型不在内置清单里时，也要出现在同一份 payload 里，
                # 否则界面每次打开都要靠「当前值兜底」，企业侧也读不到它。
                if preset.id == cfg.ai.provider and cfg.ai.model and not any(
                        row["id"] == cfg.ai.model for row in rows):
                    try:
                        from ..ai.model_profile import profile_for

                        ctx = int(cfg.ai.context_window_override or profile_for(cfg.ai.model).context_window)
                    except Exception:  # noqa: BLE001
                        ctx = int(cfg.ai.context_window_override or 128_000)
                    rows.append({
                        "id": cfg.ai.model,
                        "label": cfg.ai.model,
                        "context_window": ctx,
                        "vision": False,
                        "recommended": False,
                        "available": True,
                        "note": "你手填的模型 ID。",
                        "custom": True,
                        "reasoning_levels": [],
                    })
                return rows

            return {
                "config_path": str(config_path()),
                "ai": {
                    "provider": cfg.ai.provider,
                    "model": cfg.ai.model or "",
                    "base_url": cfg.ai.base_url or "",
                    "reasoning_effort": getattr(cfg.ai, "reasoning_effort", "") or "",
                    # 模型弹层要回显「用户钉过的窗口」，否则每次打开都显示「自动」。
                    "context_window_override": int(cfg.ai.context_window_override or 0),
                    "max_output_override": int(cfg.ai.max_output_override or 0),
                    "protocol": getattr(cfg.ai, "protocol", "") or "",
                    "has_key": bool(key),
                    "key_masked": masked,
                    "env_override": config_env_override("api_key"),
                },
                "provider_locked": provider_environment_lock(),
                "providers": [
                    {
                        "id": p.id, "label": p.label,
                        "base_url": p.base_url, "key_url": p.key_url,
                        "docs_url": p.docs_url,
                        "key_env": p.key_env,
                        "tags": list(p.tags),
                        "requires_manual_base_url": p.requires_manual_base_url,
                        # 配过 Key 的供应商可以一键切模型，没配的要点进去填。
                        "has_key": bool(key_state.get(p.id)),
                        "note": p.note,
                        "models": provider_models(p),
                    }
                    for p in PRESETS.values()
                ],
                "security": {
                    "mode": _eff_mode(getattr(cfg, "security", None)),
                    "confirm_actions": list(getattr(cfg.security, "confirm_actions", []) or []),
                    "delete_allow_roots": list(getattr(cfg.security, "delete_allow_roots", []) or []),
                    # 「受控」= 把可关闭的那档全部加回确认名单。
                    # 前端恢复受控时直接存这份，不用自己猜名单；
                    # 永远不免的那档不在这里，存了也会被服务端滤掉。
                    "confirm_closable": sorted(
                        {str(v) for v in ACTION_RISK_TAGS.values()}
                        - {str(v) for v in ALWAYS_CONFIRM}),
                },
                "web": {"port": cfg.web.port, "allow_lan": bool(cfg.web.allow_lan)},
                "adapters": {
                    "wxauto": bool(cfg.adapters.wxauto),
                    "wechaty": bool(cfg.adapters.wechaty),
                    "itchat": bool(cfg.adapters.itchat),
                },
                "office": {"max_rows": int(cfg.office.max_rows)},
                "plan": {"name": cfg.plan.name,
                         "monthly_tokens": int(cfg.plan.monthly_tokens)},
                "behavior": {"queue_mode": cfg.behavior.queue_mode},
                # 上下文压缩：什么时候压、压的时候保留几条最近消息。
                # 这三个数以前只在配置类里，界面根本看不见 ——
                # 用户问「什么时候压缩」只能答「代码里写死的 80%」。
                "context": {
                    "compact_at": float(cfg.context.compact_at),
                    "warn_at": float(cfg.context.warn_at),
                    "keep_recent": int(cfg.context.keep_recent),
                },
            }

        @app.get("/api/updates")
        async def check_desktop_updates(query: dict) -> Response:
            if not _is_local(query) or ServerAuth.server_mode():
                return Response.error(403, "此功能仅供桌面客户端使用")
            import httpx
            try:
                if startup_release is not None and _first(query, "refresh", "") != "1":
                    result = await asyncio.shield(startup_release)
                else:
                    result = await fetch_desktop_release()
                if isinstance(result, Exception):
                    raise result
                return Response.json(result)
            except httpx.HTTPError:
                return Response.error(502, "无法安全连接更新服务，请检查网络后重试")
            except (ValueError, KeyError, TypeError):
                return Response.error(502, "服务器发布信息无效，请稍后重试")

        @app.get("/api/updates/checkpoint")
        async def read_update_checkpoint(query: dict) -> Response:
            from ..config import DATA_DIR
            if not _is_local(query) or ServerAuth.server_mode() or not is_desktop():
                return Response.error(403, "此功能仅供桌面客户端使用")
            checkpoint = None
            try:
                saved = json.loads((DATA_DIR / "桌面更新恢复.json").read_text(encoding="utf-8"))
                checkpoint = saved["work"]
            except (OSError, ValueError, KeyError, TypeError):
                pass
            return Response.json({"token": update_token, "checkpoint": checkpoint, "current": installed_version()},
                                 headers=[("Cache-Control", "no-store")])

        @app.post("/api/updates/checkpoint")
        async def clear_update_checkpoint(query: dict, body: dict) -> Response:
            from ..config import DATA_DIR
            from ..updater import is_desktop

            if (not _is_local(query) or ServerAuth.server_mode() or not is_desktop()
                    or body.get("token") != update_token):
                return Response.error(403, "桌面更新会话已失效")
            if update_lock.locked():
                return Response.error(409, "正在准备安装")
            (DATA_DIR / "桌面更新恢复.json").unlink(missing_ok=True)
            return Response.json({"ok": True})

        @app.post("/api/updates/install")
        async def install_desktop_update(query: dict, body: dict) -> Response:
            import httpx
            from ..config import DATA_DIR
            from ..contracts import atomic_write_json
            from ..updater import download_release, is_desktop, launch_installer

            if (not _is_local(query) or ServerAuth.server_mode() or not is_desktop()
                    or body.get("token") != update_token):
                return Response.error(403, "桌面更新会话已失效")
            agent = adapter._agent_ref
            if agent is None or update_lock.locked() or not agent._running:
                return Response.error(409, "暂时无法安装，请稍后重试")
            version = str(body.get("version", ""))
            work = body.get("work")
            limits = {"draft": 100000, "session": 256, "employee": 256, "view": 80, "uid": 80}
            if not isinstance(work, dict) or any(
                not isinstance(work.get(key), str) or len(work[key]) > limit
                for key, limit in limits.items()
            ):
                return Response.error(400, "当前工作进度无法保存，请先另存草稿")

            def work_is_busy() -> bool:
                return bool(bus.pending() or any(not task.done() for task in agent._task_sessions))

            async with update_lock:
                if work_is_busy():
                    return Response.error(409, "还有任务正在运行，请等本轮结束后再安装")
                try:
                    verified = await asyncio.to_thread(download_release, version)
                except httpx.HTTPError:
                    return Response.error(502, "更新下载中断，请检查网络后重试")
                except (ValueError, KeyError, TypeError):
                    return Response.error(409, "安装包校验失败或发布版本已变动，请重新检查")
                except OSError:
                    return Response.error(507, "无法保存安装包，请检查磁盘空间和目录权限")
                if work_is_busy():
                    return Response.error(409, "还有任务正在运行，请等本轮结束后再安装")
                checkpoint = DATA_DIR / "桌面更新恢复.json"
                try:
                    agent.sessions.checkpoint()
                    atomic_write_json(checkpoint, {"version": version,
                                                    "work": {key: work[key] for key in limits}})
                    launch_installer(verified["path"])
                except OSError:
                    return Response.error(507, "无法保存工作进度或打开安装程序，请稍后重试")
                agent._running = False

                async def finish_update() -> None:
                    await asyncio.sleep(0.5)
                    try:
                        await agent.stop()
                    finally:
                        os._exit(0)

                asyncio.create_task(finish_update())
                return Response.json({"ok": True})

        @app.post("/api/updates/download")
        async def download_desktop_update(query: dict, body: dict) -> Response:
            if not _is_local(query) or ServerAuth.server_mode():
                return Response.error(403, "此功能仅供桌面客户端使用")
            import httpx
            from ..updater import download_release

            try:
                return Response.json(await asyncio.to_thread(download_release, str(body.get("version", ""))))
            except httpx.HTTPError:
                return Response.error(502, "更新下载中断，请检查网络后重试")
            except OSError:
                return Response.error(507, "无法保存安装包，请检查磁盘空间和目录权限")
            except (ValueError, KeyError, TypeError):
                return Response.error(409, "安装包校验失败或发布版本已变动，请重新检查")

        @app.get("/api/settings")
        async def get_settings(query: dict) -> Response:
            try:
                return Response.json({"ok": True, **_settings_payload()})
            except Exception as exc:  # noqa: BLE001
                return Response.error(500, str(exc)[:200])

        @app.post("/api/settings")
        async def post_settings(query: dict, body: dict) -> Response:
            from ..config import save_config

            if not body:
                return Response.error(400, "没有收到要保存的内容")

            # 只接受白名单里的键 —— 别让界面能改任意配置项
            updates: dict[str, Any] = {}
            ai = body.get("ai") or {}
            if ai:
                node: dict[str, Any] = {}
                for k in ("provider", "model", "base_url"):
                    if isinstance(ai.get(k), str) and (k != "provider" or ai[k].strip()):
                        value = ai[k].strip()
                        if k == "model" and (len(value) > 200 or any(ord(ch) < 32 for ch in value)):
                            return Response.error(400, "模型 ID 过长或包含控制字符")
                        if k == "base_url" and value:
                            if len(value) > 500 or any(ch.isspace() for ch in value):
                                return Response.error(400, "接口地址过长或包含空白字符")
                            if not value.lower().startswith(("http://", "https://")):
                                return Response.error(400, "接口地址必须是 http:// 或 https://")
                        node[k] = value
                if "provider" in node:
                    from ..ai.providers import normalize_provider_id
                    from ..config import get_config, provider_environment_lock
                    if provider_environment_lock() and normalize_provider_id(node["provider"]) != normalize_provider_id(get_config().ai.provider):
                        return Response.error(409, "模型环境变量正在生效，无法在这里切换供应商")
                # 推理强度：界面给了 6 档（含「超高 / 极致」），
                # 但 OpenAI 兼容协议只认 low/medium/high。
                # 所以这里做**归一化**而不是丢弃 ——
                # 丢弃的话用户点「极致」会悄悄变回「跟随默认」，
                # 而且**界面还显示已选中**，比不给选更坑。
                #
                #   界面档位              → 发给模型的值
                #   跟随默认 ''            → 不传该参数
                #   低/中/高low/medium/high → 原样
                #   超高 xhigh / 极致 max  → high（等效）
                if "reasoning_effort" in ai:
                    eff = str(ai.get("reasoning_effort") or "").strip().lower()
                    if eff in ("low", "medium", "high"):
                        node["reasoning_effort"] = eff
                    elif eff in ("xhigh", "max", "extreme"):
                        # 协议没这一档，映射到最高的那档而不是丢弃
                        node["reasoning_effort"] = "high"
                    else:
                        node["reasoning_effort"] = ""
                # api_key 要区分「没传」和「传了空串」：
                # 没传 = 不改；传空串 = 清掉
                if "api_key" in ai:
                    node["api_key"] = str(ai.get("api_key") or "").strip()
                # 上下文 / 输出上限：模型弹层一直在发这两个键，
                # 但白名单里没有 → 用户点了「1M」也保存不上，界面还显示已选。
                for key, hi in (("context_window_override", 10_000_000),
                                ("max_output_override", 1_000_000)):
                    if key in ai:
                        try:
                            node[key] = max(0, min(hi, int(ai[key] or 0)))
                        except (TypeError, ValueError):
                            pass
                if "protocol" in ai:
                    p = str(ai.get("protocol") or "").strip().lower()
                    node["protocol"] = p if p in ("openai", "anthropic") else ""
                if node:
                    updates["ai"] = node

            web = body.get("web") or {}
            if web:
                node = {}
                if isinstance(web.get("port"), int) and 1 <= web["port"] <= 65535:
                    node["port"] = web["port"]
                if "allow_lan" in web:
                    node["allow_lan"] = bool(web["allow_lan"])
                if node:
                    updates["web"] = node

            ad = body.get("adapters") or {}
            if ad:
                updates["adapters"] = {
                    k: bool(ad[k]) for k in ("wxauto", "wechaty", "itchat") if k in ad
                }

            # 上下文压缩的阈值。界面上填的是百分数，这里收成 0~1。
            # 「提醒」必须早于「压缩」，否则提醒永远来不及 ——
            # 这类两个数之间的约束不校验，用户会配出一个永不提醒的 30%。
            ctx = body.get("context") or {}
            if ctx:
                node = {}
                try:
                    if "compact_at" in ctx:
                        node["compact_at"] = round(
                            min(0.99, max(0.11, float(ctx["compact_at"]))), 2)
                    if "warn_at" in ctx:
                        node["warn_at"] = round(
                            min(0.98, max(0.06, float(ctx["warn_at"]))), 2)
                    if "keep_recent" in ctx:
                        node["keep_recent"] = int(
                            min(200, max(0, int(ctx["keep_recent"]))))
                except (TypeError, ValueError):
                    return Response.error(400, "上下文参数要是数字。")
                if ("compact_at" in node and "warn_at" in node
                        and node["warn_at"] >= node["compact_at"]):
                    return Response.error(
                        400, "提醒阈值要小于压缩阈值（先提醒，后压缩）。")
                if node:
                    updates["context"] = node

            beh = body.get("behavior") or {}
            if isinstance(beh.get("queue_mode"), str):
                mode = beh["queue_mode"].strip().lower()
                if mode in ("queue", "interrupt"):
                    updates["behavior"] = {"queue_mode": mode}

            # 默认权限：哪些操作需要二次确认（只接受白名单里的动作名）
            sec = body.get("security") or {}
            if sec:
                sec_node: dict[str, Any] = {}
                mode = str(sec.get("mode") or "").strip().lower()
                if mode in ("strict", "smart", "full"):
                    sec_node["mode"] = mode
                acts = sec.get("confirm_actions")
                if isinstance(acts, list):
                    # >> 白名单从 ACTION_RISK_TAGS 推，不要硬编码<<
                    # 原来这里写死了 6 个名字。新加 `app.open` /
                    # `recycle.restore` 的风险标签时**忘了同步这里** ——
                    # 结果是这两项永远无法被「完全访问」豁免，
                    # 而界面上也没有对应开关（因为它压根不在名单里）。
                    #
                    # 症状：**永远弹确认框，且用户找不到地方关掉它**。
                    # 不报错，只是让人以为「这个开关坏了」。
                    #
                    # 从标签表推 = 以后加动作自动跟着走，
                    # 不再有「加了一处漏一处」。
                    from ..security import ACTION_RISK_TAGS, ALWAYS_CONFIRM

                    # ALWAYS_CONFIRM 那档是「永远不免」，不能进白名单 ——
                    # 否则「完全访问」就能把它关掉，那道底线就没了。
                    allowed = ({str(v) for v in ACTION_RISK_TAGS.values()}
                               - {str(v) for v in ALWAYS_CONFIRM})
                    sec_node["confirm_actions"] = [a for a in acts
                                                   if isinstance(a, str) and a in allowed]
                if sec_node:
                    updates["security"] = sec_node

            if not updates:
                return Response.error(400, "没有可保存的字段")

            ok, note = save_config(updates)
            if not ok:
                return Response.error(500, note)

            # 保存后让 AI 客户端重建，这样新 Key 立刻生效，不用重启
            try:
                from ..ai import reset_ai

                reset_ai()
            except Exception as exc:  # noqa: BLE001
                log.debug("重建 AI 客户端失败（下次调用会重建）：%s", exc)

            # 权限档位变了就重建安全闸门 —— 否则新档位要重启才生效，
            # 界面显示已切换、实际还在按旧档拦/放，是最容易出事的那种假生效。
            if "security" in updates:
                try:
                    from ..security import reset_gate

                    reset_gate()
                except Exception as exc:  # noqa: BLE001
                    log.warning("重建安全闸门失败：%s", exc)

            return Response.json({"ok": True, "note": note, **_settings_payload()})

        # ---------------------------------------------------- 上传文件

        @app.post("/api/upload")
        async def post_upload(query: dict, body: dict) -> Response:
            """把界面选择的文件存进「数据/收件箱」，对话里说文件名即可处理。"""
            import base64
            import os as _os
            from pathlib import Path

            from ..config import INBOX_DIR

            name = str((body or {}).get("name") or "").strip()
            data = str((body or {}).get("data_b64") or "")
            if not name or not data:
                return Response.error(400, "缺少文件名或内容")
            safe = _os.path.basename(name.replace("\\", "/")) or ""
            if not safe or safe in (".", ".."):
                return Response.error(400, "文件名不合法")
            try:
                raw = base64.b64decode(data.split(",", 1)[-1])
            except Exception:  # noqa: BLE001
                return Response.error(400, "内容不是有效的 base64")
            if len(raw) > 30 * 1024 * 1024:
                return Response.error(400, "文件超过 30MB 上限，请放进 数据/收件箱 目录")
            try:
                inbox = Path(INBOX_DIR)
                inbox.mkdir(parents=True, exist_ok=True)
                dest = inbox / safe
                stem, suffix = dest.stem, dest.suffix
                n = 1
                while dest.exists():
                    dest = inbox / f"{stem}-{n}{suffix}"
                    n += 1
                dest.write_bytes(raw)
            except OSError as exc:
                return Response.error(500, "写入失败：" + str(exc)[:120])
            return Response.json({
                "ok": True, "name": dest.name,
                "note": "已存入收件箱，在对话里直接说文件名即可处理。",
            })

        # ---------------------------------------------------- 打断
        #
        # 顶栏那个「正在操控你的电脑 · 点击打断」调它。

        @app.post("/api/abort")
        async def post_abort(query: dict, body: dict) -> Response:
            if adapter._agent_ref is None:
                return Response.error(503, "Agent 还没起来")
            turn_id = str((body or {}).get("turn_id") or "").strip()[:64]
            if turn_id:
                uid = _sender_uid((body or {}).get("uid") or _first(query, "uid"))
                ok, note = adapter._agent_ref.abort_turn(adapter.name, uid, turn_id)
            else:
                ok, note = adapter._agent_ref.abort()
            return Response.json({"ok": ok, "note": note})

        # ---------------------------------------------------- 语音输入
        #
        # 用 Windows 自带的语音识别引擎（System.Speech）在本机听一句转文字。
        # >> 为什么不用云端 ASR <<
        # 语音是隐私数据；而且这条路**离线可用**、无需额外 Key。
        # 引擎缺失 / 没麦克风 / 没听清 三种情况分开报，别都糊成「失败」。
        _VOICE_LOCK = asyncio.Lock()

        def _voice_ps_script(seconds: int, wav_path: str) -> str:
            head = f"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
function Out($o) {{ $o | ConvertTo-Json -Compress; exit 0 }}
try {{
  Add-Type -AssemblyName System.Speech
  $recogs = [System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers()
  if (-not $recogs -or $recogs.Count -eq 0) {{
    Out @{{ok=$false; error='NO_ENGINE'; detail='这台电脑没装 Windows 语音识别组件（设置 → 时间和语言 → 语音）'}}
  }}
  $target = $recogs | Where-Object {{ $_.Culture.Name -eq 'zh-CN' }} | Select-Object -First 1
  if (-not $target) {{ $target = $recogs | Select-Object -First 1 }}
  $engine = New-Object System.Speech.Recognition.SpeechRecognitionEngine($target)
"""
            if wav_path:
                body = f"  $engine.SetInputToWaveFile('{wav_path}')\n"
            else:
                body = """  try { $engine.SetInputToDefaultAudioDevice() } catch {
    Out @{ok=$false; error='NO_MIC'; detail='没找到麦克风：检查设备连接，以及 设置 → 隐私 → 麦克风 是否允许'}
  }
"""
            tail = f"""  $engine.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar))
  $engine.InitialSilenceTimeout = [TimeSpan]::FromSeconds(9)
  $result = $engine.Recognize([TimeSpan]::FromSeconds({seconds}))
  if ($null -eq $result) {{
    Out @{{ok=$false; error='NO_SPEECH'; detail='没听到说话（太小声或麦克风被占用），再试一次'}}
  }}
  Out @{{ok=$true; text=$result.Text; confidence=[math]::Round($result.Confidence, 2); culture=$target.Culture.Name}}
}} catch {{
  Out @{{ok=$false; error='ENGINE'; detail=$_.Exception.Message}}
}}
"""
            return head + body + tail

        @app.post("/api/voice/listen")
        async def post_voice_listen(query: dict, body: dict) -> Response:
            if not _is_local(query):
                return Response.error(403, "语音输入只允许本机操作")
            body = body or {}
            try:
                seconds = max(3, min(30, int(body.get("seconds") or 12)))
            except (TypeError, ValueError):
                seconds = 12
            if _VOICE_LOCK.locked():
                return Response.error(409, "上一句还在听，等它结束再说")

            wav_b64 = str(body.get("wav_b64") or "").strip()
            wav_path = ""
            temp_file = None
            if wav_b64:
                # 供「浏览器/测试」把一段 WAV 直接送来识别（没有麦克风时也能验证链路）。
                import base64 as _b64
                import tempfile as _tempfile

                try:
                    raw = _b64.b64decode(wav_b64, validate=False)
                except Exception:  # noqa: BLE001
                    return Response.error(400, "wav_b64 不是有效的 base64")
                if len(raw) < 44 or raw[:4] != b"RIFF":
                    return Response.error(400, "送来的不是 WAV（缺 RIFF 头）")
                if len(raw) > 20 * 1024 * 1024:
                    return Response.error(400, "WAV 超过 20MB")
                from ..skills import _temp_root

                fd, wav_path = _tempfile.mkstemp(prefix="voice-", suffix=".wav", dir=str(_temp_root()))
                with os.fdopen(fd, "wb") as fh:
                    fh.write(raw)
                temp_file = wav_path

            import base64
            import subprocess

            script = _voice_ps_script(seconds, wav_path)
            encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")

            def _run() -> dict:
                proc = subprocess.run(  # noqa: S603
                    ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                    capture_output=True, timeout=seconds + 30,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                out = (proc.stdout or b"").decode("utf-8", "replace").strip()
                line = out.splitlines()[-1] if out else ""
                if not line:
                    err = (proc.stderr or b"").decode("utf-8", "replace")[:300]
                    return {"ok": False, "error": "ENGINE", "detail": err or "识别进程没有输出"}
                return json.loads(line)

            try:
                async with _VOICE_LOCK:
                    result = await asyncio.to_thread(_run)
            except Exception as exc:  # noqa: BLE001
                log.warning("语音识别失败：%s", exc)
                return Response.json({"ok": False, "error": "ENGINE",
                                      "detail": f"识别进程出错：{type(exc).__name__}"})
            finally:
                if temp_file:
                    try:
                        os.unlink(temp_file)
                    except OSError:
                        pass
            if not isinstance(result, dict):
                return Response.json({"ok": False, "error": "ENGINE", "detail": "识别结果格式不对"})
            return Response.json(result)

        # ---------------------------------------------- 系统级设置（2026-10-14）
        #
        # 用户原话：「在右下角系统那里面，因为 UI 设计原因导致它被挡住了，
        # 设置能给的东西太少了」。这里补他点名的三项。
        #
        # **全走 to_thread**：三项里两项要碰注册表、一项要打网络，
        # 在事件循环里同步做就是「整个Agent 假死几秒」。
        # 这是本项目的硬约定（见 MEMORY.md）。

        @app.get("/api/appsettings")
        async def get_appsettings(query: dict) -> Response:
            """一次拿全三项 —— 别让前端分三个接口来回问。"""
            from ..appsettings import snapshot

            return Response.json(await asyncio.to_thread(snapshot, _get_pref("link_open")))

        @app.post("/api/appsettings/autostart")
        async def post_autostart(query: dict, body: dict) -> Response:
            """开机自启开关。

            **只在 localhost 上开放**：改注册表 Run 项是改系统设置，
            局域网内能访问时必须挡住，否则同网段的人能给你装后门。
            """
            if not _is_local(query):
                return Response.error(403, "只允许本机操作。")
            from .. import autostart

            on = bool(body.get("enabled"))
            r = await asyncio.to_thread(autostart.set_enabled, on)
            # 回读一次：注册表写成功不等于下次开机就能起来，
            # 而用户需要看到**当前真实状态**而不是「我刚写进去了」
            if r.get("ok"):
                r["state"] = await asyncio.to_thread(autostart.detail)
            return Response.json(r, status=(200 if r.get("ok") else 500))

        @app.post("/api/appsettings/link")
        async def post_link(query: dict, body: dict) -> Response:
            """设定用哪个浏览器打开链接。

            只**存**不打开 —— 一改设置就弹浏览器是骚扰。
            想验证用 `/api/appsettings/link/open`。
            """
            if not _is_local(query):
                return Response.error(403, "只允许本机操作。")
            from ..appsettings import LINK_MODES, link_current, link_options

            mode = str(body.get("mode") or "system").strip()
            if mode not in LINK_MODES:
                return Response.error(400, f"没有这个选项：{mode}")
            # 选了没装的浏览器要说清，而不是存下来等下次打不开
            info = link_current(mode)
            if not info["usable"]:
                return Response.error(400, info["note"])
            # >> 存盘失败必须说失败<<
            # 以前无条件返回 ok:True —— 写盘失败时界面照样显示
            #「以后链接会用 Edge 打开」，而磁盘上还是旧值。
            # 用户改完刷新一看没变，只会觉得功能坏了。
            ok, err = _set_pref("link_open", mode)
            if not ok:
                return Response.error(
                    500, f"设置没存上：{err}\n\n"
                         "刚才的选择只在这次有效，下次打开还是原来那个。")
            return Response.json({"ok": True, "detail": f"链接会用 {info['label']} 打开。",
                                  "state": info, "options": link_options()})

        @app.get("/api/privacy")
        async def get_privacy(query: dict) -> Response:
            """隐私说明。**从磁盘上那份 Markdown 生成，不在前端另写一份。**

            理由：前端硬写一份 = 文档改了前端没改，
            两边说法不一致时用户看到的是「界面上的那份」，
            而真正有约束力的是代码 —— 那更糟。
            """
            from ..config import ROOT as _ROOT
            import html as _html
            import re as _re

            p = _ROOT / "文档" / "隐私.md"
            try:
                raw = p.read_text(encoding="utf-8")
            except OSError as exc:
                log.warning("隐私文档读不到：%s", exc)
                return Response.json({"ok": False,
                                      "error": f"读不到 {p}：{exc}"})

            # 极简 Markdown → HTML。只处理标题、列表、段落、粗体、行内代码。
            # >> 刻意不做完整渲染<<
            # 这份文档是自己写的，结构可控；
            # 为了它引一个 Markdown 库不划算（启动时间也是成本）。
            out: list[str] = []
            in_list = False

            def _inline(s: str) -> str:
                s = _html.escape(s)
                s = _re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
                s = _re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
                s = _re.sub(r"\[([^\]]+)\]\(([^)]+)\)",
                            r'<a href="\2" target="_blank">\1</a>', s)
                return s

            for line in raw.splitlines():
                t = line.rstrip()
                if not t.strip():
                    if in_list:
                        out.append("</ul>")
                        in_list = False
                    continue
                m = _re.match(r"^(#{1,4})\s+(.*)$", t)
                if m:
                    if in_list:
                        out.append("</ul>")
                        in_list = False
                    lv = len(m.group(1))
                    out.append(f"<h{lv}>{_inline(m.group(2))}</h{lv}>")
                    continue
                if _re.match(r"^\s*[-*]\s+", t) or _re.match(r"^\s*\d+\.\s+", t):
                    if not in_list:
                        out.append("<ul>")
                        in_list = True
                    out.append("<li>" + _inline(_re.sub(r"^\s*(?:[-*]|\d+\.)\s+", "", t))
                               + "</li>")
                    continue
                if t.startswith("> "):
                    if in_list:
                        out.append("</ul>")
                        in_list = False
                    out.append(f"<blockquote>{_inline(t[2:])}</blockquote>")
                    continue
                if in_list:
                    out.append("</ul>")
                    in_list = False
                out.append(f"<p>{_inline(t)}</p>")
            if in_list:
                out.append("</ul>")

            return Response.json({"ok": True, "html": "\n".join(out)})

        @app.get("/api/plugins")
        async def get_plugin_list(query: dict) -> Response:
            """统一插件清单：内置能力 / 技能 / MCP。

            和技能市场共用同一份 pluginstore，别在前端再拼一套。
            `reload=True` 让刚装/刚卸的技能立刻反映到插件市场。
            """
            from ..pluginstore import get_plugins

            ps = get_plugins(reload=True)
            return Response.json({
                "ok": True,
                "stats": ps.stats(),
                "items": [p.to_dict() for p in ps.list()],
            })

        @app.post("/api/plugins/toggle")
        async def post_plugin_toggle(query: dict, body: dict) -> Response:
            """开 / 关一个插件。

            >> 这个接口只改「显示与装载清单」这一份状态<<
            真正执行时到底走不走它，由原来那三套各自判断
            （技能看 ``SkillStore``、MCP 看自己的 ``enabled``、模式是静态的）。
            **这里不代为启停** —— 造第二份真相就是下一次不一致的起点
            （项目里 MCP 的 ``configured()`` / ``active()`` 混淆就是这么来的）。
            """
            pid = str(body.get("id") or "").strip()
            on = bool(body.get("on", False))
            if not pid:
                return Response.error(400, "没给插件 id")
            from ..pluginstore import get_plugins

            ok, why = get_plugins().set_enabled(pid, on)
            if not ok:
                return Response.error(400, why)
            return Response.json({"ok": True, "stats": get_plugins().stats()})

        @app.post("/api/onboard/done")
        async def post_onboard_done(query: dict, body: dict) -> Response:
            """首次引导确认过了。

            只写一个标记，**不落任何配置** ——
            引导页上那些「文件不出本机」「能力已就绪」都是告知，
            不是让用户填的表。
            用户原话是「内置功能不许要求用户会写配置」：
            点一下就该能用，不是把配置的活推给他。
            """
            ok, err = _mark_onboarded()
            if not ok:
                log.error("引导确认写盘失败：%s", err)
                return Response.error(
                    500, f"没存上：{err}\n\n下次启动还会再问一次。")
            return Response.json({"ok": True})

        @app.post("/api/appsettings/link/open")
        async def post_link_open(query: dict, body: dict) -> Response:
            """按设定打开一个网址（设置面板的「试试看」）。"""
            if not _is_local(query):
                return Response.error(403, "只允许本机操作。")
            from ..appsettings import open_url

            r = await asyncio.to_thread(open_url, str(body.get("url") or ""),
                                        str(body.get("mode") or ""))
            # >> 参数不对是 400，不是 500<<
            # `open_url` 返回 {ok, detail} 而不是抛异常，
            # 而我在外面一律映射成 500 ——
            # 「只支持 http/https」是用户填错了地址，不是服务器坏了。
            # 报500 会让前端以为是接口问题，去查后端，永远查不出来。
            return Response.json(r, status=(200 if r.get("ok") else 400))

        @app.get("/api/appsettings/proxy")
        async def get_proxy(query: dict) -> Response:
            from .. import netproxy

            return Response.json(await asyncio.to_thread(netproxy.current))

        @app.post("/api/appsettings/proxy/probe")
        async def post_proxy_probe(query: dict, body: dict) -> Response:
            """真打一次请求 —— 「配了」和「生效了」是两件事。"""
            if not _is_local(query):
                return Response.error(403, "只允许本机操作。")
            from .. import netproxy

            url = str(body.get("url") or "").strip()
            if not url:
                return Response.error(400, "给个网址再测。")
            r = await asyncio.to_thread(netproxy.probe, url)
            return Response.json(r)

        @app.post("/api/appsettings/proxy/off")
        async def post_proxy_off(query: dict, body: dict) -> Response:
            """当前进程不再走代理。**不动系统设置。**"""
            if not _is_local(query):
                return Response.error(403, "只允许本机操作。")
            from .. import netproxy

            r = await asyncio.to_thread(netproxy.set_env, False)
            return Response.json(r)

        @app.post("/api/appsettings/proxy/restore")
        async def post_proxy_restore(query: dict, body: dict) -> Response:
            """把刚才清掉的代理设置放回去。

            为什么单独一个动作：这个按钮**必然会被误点** ——
            标题写着「本进程不走代理」，谁都会点一下试试。
            而 Agent 自己调模型也靠这些环境变量，误点了会连不上 AI。
            没有恢复 = 不可逆。
            """
            if not _is_local(query):
                return Response.error(403, "只允许本机操作。")
            from .. import netproxy

            r = await asyncio.to_thread(netproxy.restore_env)
            return Response.json(r, status=(200 if r.get("ok") else 400))

        # ---------------------------------------------------- 技能搜索

        # ---------------------------------------------------- 设备 Skill 封装
        # 设备发现与普通 GitHub 技能搜索分开：前者先识别设备、保留官方冲突，
        # 再由用户确认是否落盘；不能把「搜到一个仓库」误当成「已经接入设备」。
        @app.get("/api/devices")
        async def get_devices(query: dict) -> Response:
            try:
                from ..device_skills import device_state

                return Response.json(await asyncio.to_thread(device_state))
            except Exception as exc:  # noqa: BLE001
                log.error("设备 Skill 状态读取失败：%s", exc, exc_info=True)
                return Response.error(500, f"设备状态读取失败：{type(exc).__name__}: {exc}"[:200])

        @app.get("/api/devices/skills")
        async def get_device_skills(query: dict) -> Response:
            try:
                from ..device_skills import installed_device_skills

                return Response.json({"ok": True, "items": await asyncio.to_thread(installed_device_skills)})
            except Exception as exc:  # noqa: BLE001
                log.error("设备 Skill 列表读取失败：%s", exc, exc_info=True)
                return Response.error(500, f"设备 Skill 列表读取失败：{type(exc).__name__}: {exc}"[:200])

        @app.post("/api/devices/discover")
        async def post_device_discover(query: dict, body: dict) -> Response:
            try:
                from ..device_skills import discover

                text = str((body or {}).get("query") or (body or {}).get("text") or "").strip()
                if not text:
                    return Response.error(400, "请描述设备名称、厂商或型号")
                return Response.json({"ok": True, "candidate": await asyncio.to_thread(discover, text)})
            except Exception as exc:  # noqa: BLE001
                log.error("设备识别失败：%s", exc, exc_info=True)
                return Response.error(500, f"设备识别失败：{type(exc).__name__}: {exc}"[:200])

        @app.post("/api/devices/skill/preview")
        async def post_device_skill_preview(query: dict, body: dict) -> Response:
            try:
                from ..device_skills import preview

                text = str((body or {}).get("query") or "").strip()
                if not text and not isinstance((body or {}).get("candidate"), dict):
                    return Response.error(400, "请先描述设备")
                candidate = (body or {}).get("candidate")
                return Response.json(await asyncio.to_thread(
                    preview, text, str((body or {}).get("note") or ""),
                    candidate if isinstance(candidate, dict) else None,
                ))
            except Exception as exc:  # noqa: BLE001
                log.error("设备 Skill 预览失败：%s", exc, exc_info=True)
                return Response.error(500, f"设备 Skill 预览失败：{type(exc).__name__}: {exc}"[:200])

        @app.get("/api/employees")
        async def get_employees(query: dict) -> Response:
            try:
                from ..device_skills import employee_snapshot

                return Response.json(await asyncio.to_thread(employee_snapshot))
            except Exception as exc:  # noqa: BLE001
                log.error("数字员工配置读取失败：%s", exc, exc_info=True)
                return Response.error(500, f"数字员工配置读取失败：{type(exc).__name__}: {exc}"[:200])

        # ---------------------------------------------------- 企业工作台管理 API
        #
        # MiniApp 只支持 GET / POST，所以「PATCH 员工模板」用 POST
        # /api/employees/templates + body.action=update 表达。桌面版只接受
        # 本机请求；服务器版由 MiniApp 的全路由登录鉴权统一保护。
        def _require_local(query: dict) -> Response | None:
            if not _is_local(query) and not ServerAuth.server_mode():
                return Response.error(403, "企业工作台管理接口只允许本机操作。")
            return None

        def _clean_uid(query: dict, body: dict | None = None) -> str:
            from ..identity import effective_uid

            raw = _first(query, "uid", "")
            if isinstance(body, dict) and body.get("uid") is not None:
                raw = str(body.get("uid") or "")
            return effective_uid(str(raw or "me").strip()[:120])

        def _task_row(task) -> dict[str, Any]:
            if task is None:
                return {}
            return task.to_dict(include_uid=True)

        def _task_snapshot(uid: str, *, status: str = "", assignee: str = "",
                           parent_id: int | None = None) -> dict[str, Any]:
            from ..tasks import get_tasks

            store = get_tasks(uid)
            rows = []
            for task in list(store.tasks):
                if status and task.status != status:
                    continue
                if assignee and task.assignee != assignee:
                    continue
                if parent_id is not None and task.parent_id != parent_id:
                    continue
                rows.append(_task_row(task))
            return {
                "ok": True,
                "uid": uid,
                "summary": store.summary(),
                "items": rows,
                "count": len(rows),
            }

        @app.get("/api/employee-presets")
        async def get_employee_presets(query: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            try:
                from ..employee_catalog import search

                def parse_number(name: str, default: int) -> int:
                    try:
                        return int(_first(query, name, str(default)))
                    except (TypeError, ValueError):
                        return default

                result = await asyncio.to_thread(
                    search,
                    query=_first(query, "q", "")[:120],
                    domain=_first(query, "domain", "")[:40],
                    page=parse_number("page", 1),
                    page_size=parse_number("page_size", 36),
                )
                return Response.json(result)
            except Exception as exc:  # noqa: BLE001
                log.error("员工身份库读取失败：%s", exc, exc_info=True)
                return Response.error(500, f"员工身份库读取失败：{type(exc).__name__}: {exc}"[:200])

        @app.post("/api/employee-presets/import")
        async def import_employee_preset(query: dict, body: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            preset_id = str((body or {}).get("preset_id") or "").strip()
            if not preset_id:
                return Response.error(400, "缺少 preset_id")
            try:
                from ..device_skills import import_employee_preset as import_preset

                result = await asyncio.to_thread(import_preset, preset_id)
            except Exception as exc:  # noqa: BLE001
                log.error("员工身份导入失败：%s", exc, exc_info=True)
                return Response.error(500, f"员工身份导入失败：{type(exc).__name__}: {exc}"[:200])
            code = result.get("code") if isinstance(result, dict) else ""
            status = 200 if result.get("ok") else 404 if code == "not_found" else 409 if code == "exists" else 400
            return Response.json(result, status=status)

        @app.get("/api/employees/templates")
        async def get_employee_templates(query: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            try:
                from ..device_skills import employee_snapshot

                return Response.json(await asyncio.to_thread(employee_snapshot))
            except Exception as exc:  # noqa: BLE001
                log.error("员工模板读取失败：%s", exc, exc_info=True)
                return Response.error(500, f"员工模板读取失败：{type(exc).__name__}: {exc}"[:200])

        async def _post_employee_template(query: dict, body: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            body = body if isinstance(body, dict) else {}
            action = str(body.get("action") or body.get("op") or "create").strip().lower()
            employee_id = str(body.get("employee_id") or body.get("id") or "").strip()
            payload = body.get("employee") if isinstance(body.get("employee"), dict) else body
            if payload is body:
                payload = {key: value for key, value in body.items()
                           if key not in {"action", "op", "employee_id", "uid"}}
            else:
                payload = dict(payload)
            try:
                from ..device_skills import (
                    copy_employee, create_employee, set_employee_enabled,
                    update_employee,
                )

                if action in {"create", "add"}:
                    result = await asyncio.to_thread(create_employee, payload)
                elif action in {"copy", "duplicate"}:
                    if not employee_id:
                        return Response.error(400, "复制员工模板需要 employee_id")
                    result = await asyncio.to_thread(copy_employee, employee_id, payload)
                elif action in {"update", "patch", "edit"}:
                    if not employee_id:
                        return Response.error(400, "更新员工模板需要 employee_id")
                    result = await asyncio.to_thread(update_employee, employee_id, payload)
                elif action in {"enable", "disable", "set_enabled"}:
                    if not employee_id:
                        return Response.error(400, "启停员工模板需要 employee_id")
                    enabled = action == "enable" if action in {"enable", "disable"} else body.get("enabled")
                    if not isinstance(enabled, bool):
                        return Response.error(400, "enabled 必须是布尔值")
                    result = await asyncio.to_thread(set_employee_enabled, employee_id, enabled)
                else:
                    return Response.error(400, f"不支持的员工模板操作：{action}")
            except Exception as exc:  # noqa: BLE001
                log.error("员工模板操作失败：%s", exc, exc_info=True)
                return Response.error(500, f"员工模板操作失败：{type(exc).__name__}: {exc}"[:200])
            ok = bool(result.get("ok")) if isinstance(result, dict) else False
            code = result.get("code") if isinstance(result, dict) else ""
            status = 200 if ok else 404 if code == "not_found" else 409 if code == "exists" else 400
            return Response.json(result, status=status)

        @app.post("/api/employees/templates")
        async def post_employee_template(query: dict, body: dict) -> Response:
            return await _post_employee_template(query, body)

        @app.post("/api/employees/templates/update")
        async def patch_employee_template_compat(query: dict, body: dict) -> Response:
            body = dict(body or {})
            body.setdefault("action", "update")
            return await _post_employee_template(query, body)

        @app.post("/api/employees/templates/enable")
        async def enable_employee_template(query: dict, body: dict) -> Response:
            body = dict(body or {})
            body.setdefault("action", "set_enabled")
            return await _post_employee_template(query, body)

        @app.post("/api/profile/delete")
        async def profile_delete(query: dict, body: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            text = str((body or {}).get("text") or "").strip()[:2000]
            if not text:
                return Response.error(400, "要删除的档案内容不能为空")
            from ..profile import get_profile

            removed = await asyncio.to_thread(get_profile(_clean_uid(query)).remove_exact, text)
            if not removed:
                return Response.error(404, "没有找到这条档案内容")
            return Response.json({"ok": True, "removed": removed})

        # ---------------------------------------------------- 资料库分块导入
        def _import_dest(space_dir: Path, name: str) -> Path:
            dest = space_dir / name
            stem, suffix = dest.stem, dest.suffix
            index = 1
            while dest.exists():
                dest = space_dir / f"{stem}-{index}{suffix}"
                index += 1
            return dest

        @app.post("/api/library/import/start")
        async def library_import_start(query: dict, body: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            import os as _os

            body = body or {}
            name = _os.path.basename(str(body.get("name") or "").replace("\\", "/")).strip()
            if not name or name in {".", ".."} or "\x00" in name:
                return Response.error(400, "文件名不合法")
            try:
                size = int(body.get("size"))
            except (TypeError, ValueError):
                return Response.error(400, "文件大小格式不对")
            if size <= 0 or size > 30 * 1024 * 1024:
                return Response.error(400, "文件大小要在 1 字节到 30MB 之间")
            from ..identity import effective_uid
            from ..spaces import get_spaces

            uid = effective_uid(str(body.get("uid") or _first(query, "uid", "me"))[:120])
            spaces = get_spaces()
            space = spaces.resolve(uid, str(body.get("space_id") or ""))
            now = time.time()
            for token, item in list(adapter._imports.items()):
                if now - float(item.get("created_at", now)) > 3600:
                    temp = Path(item["temp"])
                    await asyncio.to_thread(temp.unlink, missing_ok=True)
                    adapter._imports.pop(token, None)
            if len(adapter._imports) >= 20:
                return Response.error(429, "同时导入的文件太多，请稍后再试")
            token = uuid.uuid4().hex
            temp = await asyncio.to_thread(_create_import_temp, token)
            target = await asyncio.to_thread(_import_dest, spaces.dir(space.slug), name)
            adapter._imports[token] = {
                "temp": str(temp), "target": str(target), "space_dir": str(spaces.dir(space.slug)),
                "name": name, "size": size, "written": 0, "created_at": now,
            }
            return Response.json({"ok": True, "token": token, "chunk_size": 128 * 1024})

        @app.post("/api/library/import/chunk")
        async def library_import_chunk(query: dict, body: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            import base64

            body = body or {}
            token = str(body.get("token") or "")
            item = adapter._imports.get(token)
            if item is None:
                return Response.error(404, "导入会话不存在或已过期")
            data = str(body.get("data_b64") or "")
            if not data or len(data) > 180000:
                return Response.error(400, "分块为空或超过 128KB")
            try:
                raw = base64.b64decode(data, validate=True)
            except Exception:
                return Response.error(400, "分块不是有效的 base64")
            if len(raw) > 128 * 1024 or item["written"] + len(raw) > item["size"]:
                return Response.error(400, "分块大小超出文件总大小")
            try:
                if item["written"] == 0:
                    await asyncio.to_thread(Path(item["temp"]).write_bytes, raw)
                else:
                    await asyncio.to_thread(_append_import_chunk, item["temp"], raw)
            except OSError as exc:
                return Response.error(500, "分块写入失败：" + str(exc)[:120])
            item["written"] += len(raw)
            return Response.json({"ok": True, "written": item["written"], "size": item["size"]})

        @app.post("/api/library/import/finish")
        async def library_import_finish(query: dict, body: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            token = str((body or {}).get("token") or "")
            item = adapter._imports.get(token)
            if item is None:
                return Response.error(404, "导入会话不存在或已过期")
            if item["written"] != item["size"]:
                return Response.error(400, "文件内容不完整")
            target = await asyncio.to_thread(_import_dest, Path(item["space_dir"]), item["name"])
            try:
                await asyncio.to_thread(_finish_import, item["temp"], target)
            except OSError as exc:
                return Response.error(500, "导入落盘失败：" + str(exc)[:120])
            adapter._imports.pop(token, None)
            return Response.json({"ok": True, "name": target.name, "path": str(target), "size": item["size"]})

        @app.post("/api/library/import/abort")
        async def library_import_abort(query: dict, body: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            token = str((body or {}).get("token") or "")
            item = adapter._imports.pop(token, None)
            if item is not None:
                await asyncio.to_thread(Path(item["temp"]).unlink, missing_ok=True)
            return Response.json({"ok": True})

        @app.post("/api/library/memory/preview")
        async def library_memory_preview(query: dict, body: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            from ..identity import effective_uid
            from ..knowledge import memory_document
            from ..spaces import get_spaces

            body = body or {}
            raw_sources = body.get("sources") if isinstance(body.get("sources"), dict) else {}
            sources = {name: bool(raw_sources.get(name, True)) for name in ("memory", "profile", "tasks")}
            uid = effective_uid(str(body.get("uid") or _first(query, "uid", "me"))[:120])
            counts, content, digest = await asyncio.to_thread(memory_document, uid, sources)
            if not sum(counts.values()):
                space = get_spaces().resolve(uid, str(body.get("space_id") or ""))
                return Response.json({
                    "ok": True, "counts": counts, "total": 0,
                    "preview": "", "content_hash": digest,
                    "space": space.title, "space_id": space.slug,
                })
            space = get_spaces().resolve(uid, str(body.get("space_id") or ""))
            return Response.json({
                "ok": True, "counts": counts, "total": sum(counts.values()),
                "preview": content[:4000], "content_hash": digest,
                "space": space.title, "space_id": space.slug,
            })

        @app.post("/api/library/memory/build")
        async def library_memory_build(query: dict, body: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            from ..identity import effective_uid
            from ..knowledge import get_index, memory_document, write_memory_document
            from ..spaces import get_spaces

            body = body or {}
            expected = str(body.get("content_hash") or "").strip()
            if len(expected) != 64:
                return Response.error(400, "请先预览记忆内容，再确认建库")
            raw_sources = body.get("sources") if isinstance(body.get("sources"), dict) else {}
            sources = {name: bool(raw_sources.get(name, True)) for name in ("memory", "profile", "tasks")}
            uid = effective_uid(str(body.get("uid") or _first(query, "uid", "me"))[:120])
            counts, content, digest = await asyncio.to_thread(memory_document, uid, sources)
            if not sum(counts.values()):
                return Response.error(400, "选择的记忆来源里没有可导入内容")
            if digest != expected:
                return Response.error(409, "记忆内容在预览后已变化，请重新预览")
            spaces = get_spaces()
            space = spaces.resolve(uid, str(body.get("space_id") or ""))
            target = await asyncio.to_thread(write_memory_document, spaces.dir(space.slug), content)
            index = await asyncio.to_thread(get_index(space.slug, spaces.dir(space.slug)).refresh)
            return Response.json({
                "ok": True, "name": target.name, "path": str(target),
                "rel": target.relative_to(spaces.dir(space.slug)).as_posix(),
                "counts": counts, "index": index,
            })

        @app.get("/api/tasks")
        async def get_enterprise_tasks(query: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            uid = _clean_uid(query)
            status = _first(query, "status", "").strip().lower()
            assignee = _first(query, "assignee", "").strip()
            raw_parent = _first(query, "parent_id", "").strip()
            parent_id = None
            if raw_parent:
                try:
                    parent_id = int(raw_parent.lstrip("#"))
                except ValueError:
                    return Response.error(400, "parent_id 必须是整数")
            try:
                data = await asyncio.to_thread(
                    _task_snapshot, uid, status=status, assignee=assignee,
                    parent_id=parent_id,
                )
                return Response.json(data)
            except Exception as exc:  # noqa: BLE001
                log.error("企业任务读取失败：%s", exc, exc_info=True)
                return Response.error(500, f"企业任务读取失败：{type(exc).__name__}: {exc}"[:200])

        @app.post("/api/tasks")
        async def post_enterprise_task(query: dict, body: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            body = body if isinstance(body, dict) else {}
            uid = _clean_uid(query, body)
            raw_titles = body.get("titles")
            title = str(body.get("title") or body.get("text") or "").strip()
            if isinstance(raw_titles, list):
                titles = [str(item).strip() for item in raw_titles if str(item).strip()]
            else:
                titles = [title] if title else []
            if not titles:
                return Response.error(400, "缺少任务标题 title 或 titles")
            try:
                parent_id = body.get("parent_id")
                if parent_id in (None, ""):
                    parent_id = None
                else:
                    parent_id = int(str(parent_id).lstrip("#"))
                from ..tasks import get_tasks

                def _create():
                    store = get_tasks(uid)
                    common = {
                        "space": str(body.get("space") or ""),
                        "note": str(body.get("note") or ""),
                        "source": str(body.get("source") or "api"),
                        "priority": str(body.get("priority") or "normal"),
                        "parent_id": parent_id,
                    }
                    assignee = str(body.get("assignee") or "").strip()
                    by = str(body.get("assigned_by") or body.get("by") or "api").strip()
                    if len(titles) == 1:
                        return [_task_row(store.add(
                            titles[0], **common, assignee=assignee, assigned_by=by,
                        ))]
                    return [_task_row(task) for task in store.add_many(titles, **common)]

                items = await asyncio.to_thread(_create)
                return Response.json({"ok": True, "uid": uid, "items": items,
                                     "count": len(items)}, status=201)
            except ValueError as exc:
                return Response.error(400, str(exc)[:200])
            except Exception as exc:  # noqa: BLE001
                log.error("企业任务创建失败：%s", exc, exc_info=True)
                return Response.error(500, f"企业任务创建失败：{type(exc).__name__}: {exc}"[:200])

        async def _task_action(query: dict, body: dict, action: str) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            body = body if isinstance(body, dict) else {}
            uid = _clean_uid(query, body)
            raw_id = body.get("task_id", body.get("id"))
            if raw_id in (None, ""):
                raw_id = _first(query, "task_id", _first(query, "id", ""))
            try:
                task_id = int(str(raw_id).lstrip("#"))
            except (TypeError, ValueError):
                return Response.error(400, "缺少有效的 task_id")
            actor = str(body.get("by") or body.get("actor") or "api").strip()[:200]
            try:
                from ..tasks import get_tasks

                def _change():
                    store = get_tasks(uid)
                    if action == "assign":
                        return store.assign(task_id, str(body.get("assignee") or "").strip(),
                                            by=actor, note=str(body.get("note") or ""))
                    if action == "handoff":
                        return store.handoff(task_id, str(body.get("to_assignee") or body.get("assignee") or "").strip(),
                                             by=actor, note=str(body.get("note") or ""),
                                             reason=str(body.get("reason") or ""))
                    if action == "pause":
                        return store.pause(task_id, reason=str(body.get("reason") or ""), by=actor)
                    if action == "resume":
                        return store.resume(task_id, by=actor)
                    if action == "start":
                        return store.start(task_id, by=actor)
                    if action == "complete":
                        return store.complete(task_id)
                    if action == "fail":
                        return store.fail(task_id, error=str(body.get("error") or body.get("reason") or ""), by=actor)
                    if action == "cancel":
                        return store.cancel(task_id, reason=str(body.get("reason") or ""), by=actor)
                    if action == "artifact":
                        artifact = body.get("artifact")
                        return store.add_artifact(
                            task_id, artifact,
                            path=str(body.get("path") or ""),
                            kind=str(body.get("kind") or ""),
                            produced_by=str(body.get("produced_by") or actor),
                        )
                    raise ValueError(f"不支持的任务操作：{action}")

                task = await asyncio.to_thread(_change)
                if task is None:
                    return Response.error(404, "没有这个任务")
                return Response.json({"ok": True, "uid": uid, "task": _task_row(task)})
            except (ValueError, IndexError) as exc:
                return Response.error(409, str(exc)[:200])
            except Exception as exc:  # noqa: BLE001
                log.error("企业任务 %s 失败：%s", action, exc, exc_info=True)
                return Response.error(500, f"企业任务 {action} 失败：{type(exc).__name__}: {exc}"[:200])

        @app.post("/api/tasks/action")
        async def post_enterprise_task_action(query: dict, body: dict) -> Response:
            body = body if isinstance(body, dict) else {}
            action = str(body.get("action") or body.get("op") or "").strip().lower()
            if action not in {"assign", "handoff", "pause", "resume", "start", "complete", "fail", "cancel", "artifact"}:
                return Response.error(400, "缺少有效的任务 action")
            return await _task_action(query, body, action)

        for _action in ("assign", "handoff", "pause", "resume", "start", "complete", "fail", "cancel", "artifact"):
            async def _route(query: dict, body: dict, _name: str = _action) -> Response:
                return await _task_action(query, body, _name)
            app.post(f"/api/tasks/{_action}")(_route)

        @app.get("/api/forum")
        async def get_forum_rooms(query: dict) -> Response:
            """房间清单（摘要，不含全文）。"""
            denied = _require_local(query)
            if denied is not None:
                return denied
            try:
                from ..plugins.forum import get_forum, list_rooms, model_catalog, speaker_catalog

                plugin = get_forum()
                if plugin is None:
                    # 说「这台机器上没挂聊天室」，不说「没有房间」——
                    # 后者会让用户去点那个本该存在的开关，而开关根本不在。
                    return Response.json({"ok": True, "mounted": False, "rooms": [],
                                          "speakers": [], "models": [],
                                          "detail": "聊天室插件没挂上（配置里 slots.forum 被关掉了）"})
                running = tuple(plugin.running_ids())
                rooms = await asyncio.to_thread(list_rooms, 20, running, owner=_clean_uid(query))
                running = tuple(room['id'] for room in rooms if room['alive'])
                return Response.json({
                    "ok": True, "mounted": True, "rooms": rooms,
                    "running": list(running),
                    "budget": int(getattr(plugin, "budget", 0) or 0),
                    "speakers": await asyncio.to_thread(speaker_catalog),
                    "models": await asyncio.to_thread(model_catalog),
                })
            except Exception as exc:  # noqa: BLE001
                log.error("聊天室清单读取失败：%s", exc, exc_info=True)
                return Response.error(500, f"聊天室清单读取失败：{type(exc).__name__}: {exc}"[:200])

        @app.get("/api/forum/detail")
        async def get_forum_room_detail(query: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            room_id = _first(query, "room_id", "").strip()[:40]
            try:
                from ..plugins.forum import room_detail

                data = await asyncio.to_thread(room_detail, room_id, owner=_clean_uid(query))
                if data is None:
                    return Response.error(404, "没有这个房间（房间号错了，或记录已被清掉）")
                return Response.json({"ok": True, "room": data})
            except Exception as exc:  # noqa: BLE001
                log.error("聊天室房间 %s 读取失败：%s", room_id, exc, exc_info=True)
                return Response.error(500, f"房间读取失败：{type(exc).__name__}: {exc}"[:200])

        @app.post("/api/forum/start")
        async def post_forum_start(query: dict, body: dict) -> Response:
            """开一间房并**立刻返回**，讨论在后台跑。

            >> 为什么不在这里等完 <<
            一间房跑到预算上限是几分钟量级。HTTP 挂着等，浏览器会超时重试，
            用户以为点坏了，实际上开了三间房烧三份钱。
            返回房间号，界面按 /api/forum/detail 轮询 —— 和任务面板一个套路。
            """
            denied = _require_local(query)
            if denied is not None:
                return denied
            body = body if isinstance(body, dict) else {}
            uid = _clean_uid(query, body)
            try:
                from ..plugins.forum import get_forum

                plugin = get_forum()
                if plugin is None:
                    return Response.error(409, "聊天室插件没挂上，开不了房间")
                participants = body.get("participants")
                if isinstance(participants, str):
                    participants = [p.strip() for p in participants.split(",") if p.strip()]
                ok, err, room = await plugin.start_background(
                    topic=str(body.get("topic") or ""),
                    participants=participants,
                    background=str(body.get("background") or ""),
                    constraints=str(body.get("constraints") or ""),
                    done_when=str(body.get("done_when") or ""),
                    rounds=body.get("rounds"),
                    context={"uid": uid, "channel": "local",
                             "employee_id": str(body.get("employee_id") or ""),
                             "session_key": str(body.get("session_key") or ""),
                             "operation_id": "console"},
                )
                if not ok:
                    return Response.error(400, err[:400])
                return Response.json({"ok": True, "room_id": room["id"], "room": room},
                                     status=201)
            except Exception as exc:  # noqa: BLE001
                log.error("聊天室开工失败：%s", exc, exc_info=True)
                return Response.error(500, f"聊天室开工失败：{type(exc).__name__}: {exc}"[:200])

        @app.post("/api/forum/discuss")
        async def post_forum_discuss(query: dict, body: dict) -> Response:
            """聊天式讨论：建群 + 后台让每人先发言，返回房间号。

            >> 和 /api/forum/start 的区别 <<
            start 是「多轮作答 + 投票」的辩论房；这里是群聊房：
            时间线 + 随时插话（/api/forum/say），界面也是聊天气泡。
            """
            denied = _require_local(query)
            if denied is not None:
                return denied
            body = body if isinstance(body, dict) else {}
            uid = _clean_uid(query, body)
            try:
                from ..plugins.forum import get_forum

                plugin = get_forum()
                if plugin is None:
                    return Response.error(409, "聊天室插件没挂上，开不了房间")
                participants = body.get("participants")
                if isinstance(participants, str):
                    participants = [p.strip() for p in participants.split(",") if p.strip()]
                ok, err, room = await plugin.start_chat_background(
                    topic=str(body.get("topic") or ""),
                    perspective=str(body.get("perspective") or "产品经理"),
                    participants=participants if isinstance(participants, list) else None,
                    count=body.get("count") or 4,
                    background=str(body.get("background") or ""),
                    context={"uid": uid, "channel": "local",
                             "employee_id": str(body.get("employee_id") or ""),
                             "session_key": str(body.get("session_key") or ""),
                             "operation_id": "console"},
                )
                if not ok:
                    return Response.error(400, err[:400])
                return Response.json({"ok": True, "room_id": room["id"], "room": room},
                                     status=201)
            except Exception as exc:  # noqa: BLE001
                log.error("聊天室开群失败：%s", exc, exc_info=True)
                return Response.error(500, f"聊天室开群失败：{type(exc).__name__}: {exc}"[:200])

        @app.post("/api/forum/say")
        async def post_forum_say(query: dict, body: dict) -> Response:
            """随时插话：不打断已经发出的发言，但下一句必须接上你说的话。"""
            denied = _require_local(query)
            if denied is not None:
                return denied
            body = body if isinstance(body, dict) else {}
            uid = _clean_uid(query, body)
            room_id = str(body.get("room_id") or "")[:40]
            try:
                from ..plugins.forum import get_forum

                plugin = get_forum()
                if plugin is None:
                    return Response.error(409, "聊天室插件没挂上")
                ok, err, room = await plugin.chat_say(
                    room_id, str(body.get("text") or ""),
                    context={"uid": uid, "channel": "local",
                             "employee_id": str(body.get("employee_id") or ""),
                             "session_key": str(body.get("session_key") or ""),
                             "operation_id": "console"},
                )
                if not ok:
                    return Response.error(400, err[:300])
                return Response.json({"ok": True, "room": room})
            except Exception as exc:  # noqa: BLE001
                log.error("聊天室插话失败：%s", exc, exc_info=True)
                return Response.error(500, f"插话失败：{type(exc).__name__}: {exc}"[:200])

        @app.post("/api/forum/execute")
        async def post_forum_execute(query: dict, body: dict) -> Response:
            from ..identity import current_enterprise
            if not _is_local(query) or current_enterprise():
                return Response.error(403, "聊天室执行交接目前仅开放给本机桌面会话。")
            from ..plugins.forum import execution_brief, reserve_execution, room_detail
            from ..session import get_sessions

            body = body if isinstance(body, dict) else {}
            owner = _clean_uid(query, body)
            uid = _sender_uid(body.get("uid") or _first(query, "uid"))
            room_id = str(body.get("room_id") or "")[:40]
            selected = get_sessions().find(str(body.get("session_id") or "")[:120], owner_uid=owner)
            if selected is None or selected.employee_id:
                return Response.error(409, "请选择属于你的普通会话（不能绑定单个岗位）。")
            room = room_detail(room_id, owner=owner)
            if room is None:
                return Response.error(404, "没有这个讨论。")
            try:
                text = execution_brief(room)
                turn = reserve_execution(room_id, selected.key)
            except ValueError as exc:
                return Response.error(409, str(exc))
            except FileExistsError:
                return Response.error(409, "此讨论已有交接记录，未重复提交。请查看原执行会话。")
            peers = adapter._clients.get(uid)
            if peers:
                adapter._session_clients.setdefault(selected.key, set()).update(peers)
            await bus.publish_inbound(InboundMessage(
                channel=adapter.name, sender=uid, sender_name="控制台", text=text,
                session_id=selected.key, id=turn, raw={"via": "forum_handoff"}))
            return Response.json({"ok": True, "turn_id": turn, "text": "应用聊天室决议：" + str(room.get("topic") or "")})

        @app.post("/api/forum/feishu")
        async def post_forum_feishu(query: dict, body: dict) -> Response:
            # 一套进程级飞书凭据不能供远程租户共用。
            from ..identity import current_enterprise
            if not _is_local(query) or ServerAuth.server_mode() or current_enterprise():
                return Response.error(403, "此版本仅支持本机桌面导出到已配置的飞书表。")
            from ..plugins.forum import export_feishu, room_detail

            body = body if isinstance(body, dict) else {}
            room = room_detail(str(body.get("room_id") or "")[:40], owner=_clean_uid(query, body))
            if room is None:
                return Response.error(404, "没有这个讨论。")
            try:
                record_id = await export_feishu(room)
            except ValueError as exc:
                return Response.error(409, str(exc))
            return Response.json({"ok": True, "record_id": record_id})

        @app.post("/api/forum/note")
        async def post_forum_note(query: dict, body: dict) -> Response:
            """给一间已有的房补一条约束，后台重投一轮。"""
            denied = _require_local(query)
            if denied is not None:
                return denied
            body = body if isinstance(body, dict) else {}
            room_id = str(body.get("room_id") or "").strip()[:40]
            note = str(body.get("note") or "").strip()
            if not room_id or not note:
                return Response.error(400, "要带 room_id 和 note（用户补充了什么）")
            try:
                from ..plugins.forum import get_forum

                plugin = get_forum()
                if plugin is None:
                    return Response.error(409, "聊天室插件没挂上")
                ok, err, room = await plugin.start_note_background(
                    room_id, note, context={"uid": _clean_uid(query, body), "channel": "local", "operation_id": "console"})
                if not ok:
                    return Response.error(409 if "还在跑" in err else 404, err[:400])
                return Response.json({"ok": True, "room_id": room_id})
            except Exception as exc:  # noqa: BLE001
                log.error("聊天室补约束失败：%s", exc, exc_info=True)
                return Response.error(500, f"补约束失败：{type(exc).__name__}: {exc}"[:200])

        @app.post("/api/forum/stop")
        async def post_forum_stop(query: dict, body: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            from ..plugins.forum import get_forum, room_detail

            room_id = str(body.get("room_id") or "")[:40] if isinstance(body, dict) else ""
            plugin = get_forum()
            if room_detail(room_id, owner=_clean_uid(query, body)) is None:
                return Response.error(404, "没有这个讨论。")
            if not plugin or not plugin.stop_background(room_id):
                return Response.error(409, "这间房没有正在运行的后台讨论。")
            return Response.json({"ok": True, "room_id": room_id})

        @app.get("/api/audit")
        async def get_audit(query: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            limit = _bounded_limit(_first(query, "limit", "50"), default=50, maximum=200)
            session = _first(query, "session", "").strip()[:200]
            employee = _first(query, "employee", "").strip()[:120]
            task = _first(query, "task", "").strip()[:120]
            try:
                data = await asyncio.to_thread(
                    _read_audit_data, limit, session, employee, task,
                )
                data.update({"ok": True, "limit": limit, "filters": {
                    "session": session, "employee": employee, "task": task,
                }})
                return Response.json(data)
            except Exception as exc:  # noqa: BLE001
                log.error("审计读取失败：%s", exc, exc_info=True)
                return Response.error(500, f"审计读取失败：{type(exc).__name__}: {exc}"[:200])

        @app.get("/api/employees/skills")
        async def get_employee_skills(query: dict) -> Response:
            try:
                from ..device_skills import employee_snapshot

                return Response.json(await asyncio.to_thread(employee_snapshot))
            except Exception as exc:  # noqa: BLE001
                log.error("员工 Skill 配置读取失败：%s", exc, exc_info=True)
                return Response.error(500, f"员工 Skill 配置读取失败：{type(exc).__name__}: {exc}"[:200])

        @app.post("/api/employees/skills")
        async def post_employee_skills(query: dict, body: dict) -> Response:
            try:
                from ..device_skills import bind_employee

                employee_id = str((body or {}).get("employee_id") or "").strip()
                skill_ids = (body or {}).get("skill_ids") or []
                if not employee_id or not isinstance(skill_ids, list):
                    return Response.error(400, "缺少 employee_id 或 skill_ids")
                ok, note, snapshot = await asyncio.to_thread(
                    bind_employee, employee_id, skill_ids,
                    replace_skill_id=str((body or {}).get("replace_skill_id") or ""),
                )
                result = {"ok": ok, "note": note, "employees": snapshot}
                return Response.json(result, status=200 if ok else 409)
            except Exception as exc:  # noqa: BLE001
                log.error("员工 Skill 绑定失败：%s", exc, exc_info=True)
                return Response.error(500, f"员工 Skill 绑定失败：{type(exc).__name__}: {exc}"[:200])

        @app.post("/api/devices/skill/confirm")
        async def post_device_skill_confirm(query: dict, body: dict) -> Response:
            try:
                from ..device_skills import confirm

                if not isinstance(body, dict):
                    return Response.error(400, "请求体必须是对象")
                result = await asyncio.to_thread(confirm, body)
                return Response.json(result, status=200 if result.get("ok") else 409 if result.get("code") in ("exists", "skill_limit") else 400)
            except Exception as exc:  # noqa: BLE001
                log.error("设备 Skill 保存失败：%s", exc, exc_info=True)
                return Response.error(500, f"设备 Skill 保存失败：{type(exc).__name__}: {exc}"[:200])

        @app.get("/api/skills/search")
        async def get_skill_search(query: dict) -> Response:
            """从 GitHub / Gitee 搜技能仓库。

            为什么要有这个：原来只能「安装技能 <git地址>」，
            等于把最难的一步（找）推给用户。现在能搜、能看、能一键装。
            """
            from .. import skillsearch

            # query 值可能是 list（同名参数出现多次时框架会收集成数组），
            # 直接 .strip() 会抛 AttributeError —— 一律走 _q1 归一。
            def _q1(key: str, default: str = "") -> str:
                v = query.get(key, default)
                if isinstance(v, (list, tuple)):
                    v = v[0] if v else default
                return str(v or default)

            q = _q1("q")
            source = _q1("source", "github")
            try:
                limit = max(3, min(60, int(_q1("limit", "24"))))
            except (TypeError, ValueError):
                limit = 24
            items, err = await skillsearch.search(q, source=source, limit=limit)
            return Response.json({
                "ok": not err,
                "query": q,
                "source": source,
                "error": err,
                "items": [
                    {"name": s.name, "title": s.title, "url": s.url,
                     "web": s.web, "stars": s.stars, "desc": s.desc,
                     "lang": s.lang, "source": s.source, "updated": s.updated}
                    for s in items
                ],
                "presets": [{"q": q0, "label": l} for q0, l in skillsearch.PRESETS],
            })

        # ---------------------------------------------------- 技能商城
        #
        # 为什么不复用聊天里的「安装技能 <地址>」：
        # 那条路要先回一段文字、等用户再说「确认执行」，中间隔着一轮对话。
        # 商城是一屏内的两步操作（预览 → 安装），必须有自己的接口。
        # 两条路最终都落到 SkillStore.install，审计规则只有一份。

        @app.get("/api/skills/market")
        async def get_skill_market(query: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            try:
                from ..marketplace import snapshot

                return Response.json(await asyncio.to_thread(snapshot))
            except Exception as exc:  # noqa: BLE001
                log.error("技能商城读取失败：%s", exc, exc_info=True)
                return Response.error(500, f"技能商城读取失败：{type(exc).__name__}: {exc}"[:200])

        @app.post("/api/skills/preview")
        async def post_skill_preview(query: dict, body: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            body = body if isinstance(body, dict) else {}
            try:
                from ..marketplace import preview

                # 拉 GitHub / 解压是同步阻塞，网络一慢就无限等 ——
                # 用户看到的是按钮一直「审计中」，以为点了没反应。
                # 克隆失败会再试两个镜像，单次 90 秒 → 总预算给到 200 秒。
                result = await asyncio.wait_for(
                    asyncio.to_thread(preview, str(body.get("source") or ""),
                                      str(body.get("subdir") or "")),
                    timeout=200,
                )
            except asyncio.TimeoutError:
                return Response.json(
                    {"ok": False, "message": "审计超过 200 秒没完成：多半是拉 GitHub "
                                             "超时（直连和镜像都试过了），换个来源再试。"},
                    status=504)
            except Exception as exc:  # noqa: BLE001
                log.error("技能预览失败：%s", exc, exc_info=True)
                return Response.error(500, f"技能预览失败：{type(exc).__name__}: {exc}"[:200])
            return Response.json(result, status=200 if result.get("ok") else 409)

        @app.post("/api/skills/install")
        async def post_skill_install(query: dict, body: dict) -> Response:
            denied = _require_local(query)
            if denied is not None:
                return denied
            body = body if isinstance(body, dict) else {}
            confirm = bool(body.get("confirm"))
            try:
                from ..marketplace import install

                # 不确认时等于预览：不允许「点一下就装」。
                result = await asyncio.wait_for(
                    asyncio.to_thread(install, str(body.get("source") or ""),
                                      str(body.get("subdir") or ""),
                                      confirm=confirm),
                    timeout=260,
                )
            except asyncio.TimeoutError:
                return Response.json(
                    {"ok": False, "message": "安装超过 260 秒没完成：下载或解压卡住了，"
                                             "换个来源或检查网络后再试。"},
                    status=504)
            except Exception as exc:  # noqa: BLE001
                log.error("技能安装失败：%s", exc, exc_info=True)
                return Response.error(500, f"技能安装失败：{type(exc).__name__}: {exc}"[:200])
            return Response.json(result, status=200 if result.get("ok") else 409)

        @app.post("/api/skills/uninstall")
        async def post_skill_uninstall(query: dict, body: dict) -> Response:
            """批量卸载外部技能。内置技能不能删，跳过并如实说明。"""
            denied = _require_local(query)
            if denied is not None:
                return denied
            body = body if isinstance(body, dict) else {}
            ids = body.get("ids") or body.get("names") or []
            if isinstance(ids, str):
                ids = [ids]
            if not isinstance(ids, list) or not ids:
                return Response.error(400, "要删哪些？给 ids 数组。")

            def _run() -> dict[str, Any]:
                from ..marketplace import snapshot
                from ..skills import get_skills

                store = get_skills()
                removed: list[dict[str, str]] = []
                failed: list[dict[str, str]] = []
                for raw in ids[:200]:
                    key = str(raw or "").strip()
                    if not key:
                        continue
                    ok, note = store.uninstall(key)
                    (removed if ok else failed).append({"id": key, "note": note})
                return {"ok": True, "removed": removed, "failed": failed,
                        "snapshot": snapshot()}

            try:
                result = await asyncio.to_thread(_run)
            except Exception as exc:  # noqa: BLE001
                log.error("技能卸载失败：%s", exc, exc_info=True)
                return Response.error(500, f"技能卸载失败：{type(exc).__name__}: {exc}"[:200])
            return Response.json(result)

        @app.post("/api/quit")
        async def post_quit(query: dict, body: dict) -> Response:
            """关窗即退出：窗口进程在关闭时调这里。

            >> 为什么需要它 <<
            独立窗口是另一个进程。窗口关掉后服务还在后台跑的话，
            用户再双击就是「端口被占用」，而日志里又没有明显错误 ——
            表现为「点了没反应」。
            """
            denied = _require_local(query)
            if denied is not None:
                return denied
            agent = adapter._agent_ref
            if agent is None:
                return Response.error(503, "Agent 还没起来")

            async def _bye() -> None:
                try:
                    await agent.stop()
                finally:
                    logging.shutdown()
                    os._exit(0)

            asyncio.get_running_loop().create_task(_bye())
            return Response.json({"ok": True, "message": "正在退出"})

        @app.post("/api/ask/answer")
        async def post_ask_answer(query: dict, body: dict) -> Response:
            """提交一次询问的答案：勾选了哪个 + 补充说明（可空）。

            刻意做成**独立接口**而不是复用发消息 ——
            询问有明确的「配对」关系（reply_to + 会话），走通用消息链路
            会丢上下文，还得在文本里编码，又是一处能出错的地方。

            **按 ask_id 定位，不靠队列顺序。**
            以前 Inbox 只存一个，所以直接取出来就行；
            改成队列后模型可能一次问两三个，
            「取队首」会把用户对第二张卡片的答案贴到第一张问题上 ——
            **看起来成功，实际答错了问题**。
            """
            from ..ask import answer as ask_answer, get_inbox

            uid = _first(query, "uid", "").strip()
            picked = str(body.get("picked") or "").strip()
            extra = str(body.get("extra") or "").strip()
            ask_id = str(body.get("ask_id") or "").strip()
            supplied_employee = str(
                body.get("employee_id") or _first(query, "employee_id", "")
            ).strip()
            # 优先使用当前正式会话；没有则兼容旧的 local:<uid> 会话。
            requested_session = str(body.get("session_id") or _first(query, "session_id", "")).strip()
            session_key = requested_session or f"local:{uid or 'me'}"
            agent = adapter._agent_ref
            if agent is None:
                return Response.error(503, "Agent 还没起来")
            session = agent.sessions.get(session_key)
            employee_id = str(getattr(session, "employee_id", "") or "").strip()
            if supplied_employee and supplied_employee != employee_id:
                return Response.error(403, "员工身份与当前会话不一致，拒绝回答这条询问")
            inbox = get_inbox()
            if ask_id:
                a = inbox.get_by_id(session_key, ask_id, employee_id)
            else:
                # 没带 id = 老前端。退回队首，但先不出队，避免空答案时重复入队。
                a = inbox.peek(session_key, employee_id)
            if a is None:
                return Response.error(404, "这次询问已经过期了，重新发一次就行")
            if not picked:
                # 卡片还开着，不能因为点错就吞掉问题。
                return Response.error(400, "得先勾一个选项")
            text = ask_answer(a, picked, extra)
            inbox.remove(session_key, a.id, employee_id)
            # 还有别的没答完的，**明确告诉前端**，否则它们会静默消失。
            rest = len(inbox.peek_all(session_key, employee_id))
            await agent.push_user(
                text,
                uid=uid,
                employee_id=employee_id,
            )
            return Response.json({"ok": True, "sent": text, "remaining": rest})

        # ---------------------------------------------------- 数据包

        # >> 顶层导入，别放在函数里 <<
        # 只在第一次用到时才导入的话，一旦漏了，
        # 报错是运行到那个分支才炸的 NameError —— 而且用户已经点了按钮。
        from ..datapack import SWITCH_WARNING

        @app.get("/api/datapack")
        async def get_datapack(query: dict) -> Response:
            """列出所有数据包 + 当前在用哪个。

            **刻意只读**：这个接口一被调用就产生副作用的话，
            用户刷新一下设置就会换包 —— 那太吓人了。
            """
            from ..datapack import get_active, list_packs

            packs = await asyncio.to_thread(list_packs)
            return Response.json({
                "ok": True,
                "packs": packs,
                "active": get_active(),
                "warning": SWITCH_WARNING,
            })

        @app.get("/api/datapack/workspace")
        async def get_datapack_workspace(query: dict) -> Response:
            """列工作区里可勾选的文件（只读，不改任何东西）。

            前端要让人勾选，就得先告诉他有哪些 —— 而且要**如实列**，
            不列满就是「有些文件你根本选不到」。
            """
            def _scan():
                from ..datapack import WORKSPACE_MAX_BYTES, _root

                root = _root()
                ws = root / "数据" / "工作区"
                out: list[dict] = []
                if not ws.is_dir():
                    return {"ok": True, "files": [], "root": str(ws)}
                n = 0
                for p in sorted(ws.rglob("*")):
                    if not p.is_file() or p.is_symlink():
                        continue
                    # 挡掉 .venv / node_modules 这类 —— 几万个小文件会卡死浏览器
                    parts = set(p.relative_to(ws).parts)
                    if parts & {".venv", "node_modules", "__pycache__",
                                ".git", "dist", "build", ".next"}:
                        continue
                    try:
                        size = p.stat().st_size
                    except OSError:
                        continue
                    rel = p.relative_to(ws).as_posix()
                    out.append({
                        "path": rel,
                        "name": p.name,
                        "size": size,
                        # 超限的也要列出来，但标出来 —— 让人知道「有但带不了」
                        "too_big": size > WORKSPACE_MAX_BYTES,
                    })
                    n += 1
                    if n >= 500:
                        break
                return {"ok": True, "files": out, "root": str(ws),
                        "truncated": n >= 500}

            return Response.json(await asyncio.to_thread(_scan))

        @app.get("/api/perm/check")
        async def get_perm_check(query: dict) -> Response:
            """权限体检：哪些该免确认、哪些该保留。

            替代「一个一个打勾」—— 那是用户 2026-10-13 明确提的诉求。
            用真实调用记录算，不问模型：更准、更快、零 token、可复现。
            """
            from ..permcheck import suggest

            r = await asyncio.to_thread(suggest)
            return Response.json(r)

        @app.post("/api/perm/apply")
        async def post_perm_apply(query: dict, body: dict) -> Response:
            """采纳建议。

            **永远免不了那档不在建议范围内** —— 无论统计怎么说都保留。
            这是设计决定：删文件、跑命令这类不可逆操作不该由统计决定。
            """
            from ..permcheck import apply_suggestions

            r = await asyncio.to_thread(apply_suggestions)
            if r.get("ok"):
                try:
                    from ..config import get_config

                    get_config(reload=True)
                except Exception:  # noqa: BLE001
                    pass
            return Response.json(r, status=(200 if r.get("ok") else 500))

        @app.post("/api/datapack/create")
        async def post_datapack_create(query: dict, body: dict) -> Response:
            """一键打包。**不覆盖已有的包**（用户明确要求）。

            打包要读盘、算哈希、压缩，放线程里跑。
            """
            from ..datapack import create_pack

            note = str(body.get("note") or "").strip()
            activate = bool(body.get("activate", True))
            # 用户勾选要一起带走的工作区文件（可选，默认空 = 一个都不带）
            raw_ws = body.get("include_workspace") or []
            if isinstance(raw_ws, list):
                include_ws = [str(x) for x in raw_ws if str(x).strip()]
            else:
                # 传了不是数组 —— 不能当「没传」处理，那等于默认放行
                include_ws = []
                log.warning("include_workspace 不是数组，已忽略（防误带文件）")
            r = await asyncio.to_thread(create_pack, note=note, activate=activate,
                                        include_workspace=include_ws)
            return Response.json({
                "ok": r.ok,
                "pack_id": r.pack_id,
                "path": r.path,
                "message": r.message,
                "records": r.records,
                "size": r.bytes_out,
                "warnings": r.warnings,
                "entries": [
                    {"name": e.name, "kind": e.kind, "size": e.size,
                     "encrypted": e.encrypted}
                    for e in r.entries
                ],
            }, status=(200 if r.ok else 500))

        @app.post("/api/datapack/inspect")
        async def post_datapack_inspect(query: dict, body: dict) -> Response:
            """看某个包里有什么（不解密）。"""
            from ..datapack import inspect_pack

            pid = str(body.get("pack_id") or "").strip()
            r = await asyncio.to_thread(inspect_pack, pid)
            return Response.json({
                "ok": r.ok, "pack_id": r.pack_id,
                "message": r.message,
                "entries": [
                    {"name": e.name, "path": e.path, "kind": e.kind,
                     "size": e.size, "encrypted": e.encrypted}
                    for e in r.entries
                ],
            }, status=(200 if r.ok else 404))

        @app.post("/api/datapack/apply")
        async def post_datapack_apply(query: dict, body: dict) -> Response:
            """载入一个包，并切过去。

            **busy 时直接拒**：任务途中换包会让 Agent 人格被顶替，
            这是用户明确要求写明的风险。
            """
            from ..datapack import apply_pack, can_switch, set_active

            pid = str(body.get("pack_id") or "").strip()
            busy = bool(body.get("busy", False))
            force = bool(body.get("force", False))

            chk = await asyncio.to_thread(can_switch, pid, busy=busy and not force)
            if not chk.ok and busy and not force:
                return Response.json({
                    "ok": False, "blocked": True,
                    "warning": chk.warning, "detail": chk.detail,
                }, status=409)

            r = await asyncio.to_thread(apply_pack, pid)
            reloaded = 0
            if r.ok:
                # >> 必须读返回值<<
                # `set_active()` 内部会再校验一次（`_safe_pack_dir`），
                # 写盘失败也返回 False。原来直接丢掉返回值，
                # 于是「数据搬完了但切不过去」也照样返回 ok:True，
                # 界面说切换成功，实际还在用旧包。
                switched = await asyncio.to_thread(set_active, pid)
                if not switched:
                    log.error("数据已应用，但切换当前包失败：%s", pid)
                    return Response.json({
                        "ok": False, "pack_id": pid,
                        "message": f"数据搬过去了，但没能切成当前包（{pid}）。\n\n"
                                   "重启一下程序就会生效。",
                        "warnings": r.warnings, "warning": SWITCH_WARNING,
                    }, status=500)
                # 配置变了必须重读，否则界面下拉还是旧的
                try:
                    from ..config import get_config

                    get_config(reload=True)
                except Exception as exc:  # noqa: BLE001
                    log.warning("重读配置失败（可能要重启生效）：%s", exc)
                agent = adapter._agent_ref
                if agent is not None:
                    # >> 档案重载：以前是假动作<<
                    # 原来调 `reload_profile()`，但 profile.py 里根本没这个函数。
                    # 外面包着 try/except，所以编译能过、运行也不报错 ——
                    # **只是静默不生效**。切了包档案却没重载。
                    #
                    # 后一版改成遍历 `("_cache","_memo","_profile")` 三个属性，
                    # 但 `profile.py` 的单例池实际叫 **`_stores`**，
                    # 三个 `hasattr` 全是 False → 一个都没清，
                    # 日志照样打「已请求重载档案」。**还是假的，只是更隐蔽。**
                    #
                    # 现在直接清真的那个池子，并且**如实报告清了几个**。
                    reloaded = 0
                    try:
                        from .. import profile as _prof

                        n = len(getattr(_prof, "_stores", {}) or {})
                        _prof._stores.clear()
                        reloaded = n
                        if n:
                            log.info("档案已重载（清了 %d 个 uid 的缓存）", n)
                        else:
                            log.info("档案缓存本来就是空的，无需重载")
                    except Exception as exc:  # noqa: BLE001
                        log.warning("档案重载失败（可能要重启生效）：%s", exc,
                                    exc_info=True)
            return Response.json({
                "ok": r.ok, "pack_id": r.pack_id,
                "message": r.message, "warnings": r.warnings,
                "warning": SWITCH_WARNING,
                "profile_reloaded": reloaded,
            }, status=(200 if r.ok else 500))

        @app.post("/api/datapack/reveal")
        async def post_datapack_reveal(query: dict, body: dict) -> Response:
            """解密工具：明文显示隐私字段（中间打码）。

            只读不改。密钥对不上会明说原因。
            """
            from ..datapack import reveal_secrets

            pid = str(body.get("pack_id") or "").strip()
            ok, text = await asyncio.to_thread(reveal_secrets, pid)
            return Response.json({"ok": ok, "message": text},
                                 status=(200 if ok else 400))

        @app.post("/api/datapack/delete")
        async def post_datapack_delete(query: dict, body: dict) -> Response:
            """删一个包（正在用的那个不能删）。"""
            from ..datapack import delete_pack

            pid = str(body.get("pack_id") or "").strip()
            ok, msg = await asyncio.to_thread(delete_pack, pid)
            return Response.json({"ok": ok, "message": msg},
                                 status=(200 if ok else 400))

        @app.post("/api/datapack/activate")
        async def post_datapack_activate(query: dict, body: dict) -> Response:
            """只切换「当前用哪个」，不搬数据。"""
            from ..datapack import can_switch, set_active

            pid = str(body.get("pack_id") or "").strip()
            busy = bool(body.get("busy", False))
            chk = await asyncio.to_thread(can_switch, pid, busy=busy)
            if not chk.ok:
                return Response.json({
                    "ok": False, "warning": chk.warning, "detail": chk.detail,
                }, status=409)
            # >> 必须读返回值<<
            # 原来直接丢掉 —— 包名非法或写盘失败时，
            # 这个接口照样回 {"ok": True}，界面显示切换成功而实际没切。
            switched = await asyncio.to_thread(set_active, pid)
            if not switched:
                log.error("切换当前包失败：%s", pid)
                return Response.json({
                    "ok": False,
                    "detail": f"没能切成「{pid}」。可能是包名有问题或磁盘写不进去。",
                }, status=500)
            return Response.json({"ok": True, "detail": chk.detail})

        # ---------------------------------------------------- MCP

        @app.get("/api/mcp")
        async def get_mcp(query: dict) -> Response:
            """列出 MCP server 与已发现的工具（不主动连接）。"""
            from ..mcp import get_manager

            mgr = get_manager()
            cfgs = mgr.configured()
            tools = await mgr.all_tools()
            by_server: dict[str, list] = {}
            for t in tools:
                by_server.setdefault(t.server, []).append(
                    {"name": t.qualified_name, "desc": t.description})
            return Response.json({
                "ok": True,
                "servers": [{"name": c.name, "command": c.command,
                             "args": c.args, "url": c.url, "enabled": c.enabled}
                            for c in cfgs],
                "tools": [{"server": t.server, "name": t.qualified_name,
                           "desc": t.description} for t in tools],
                "by_server": by_server,
            })

        @app.get("/api/mcp/presets")
        async def get_mcp_presets(query: dict) -> Response:
            """列出可以「一键装上」的 MCP server。

            不给这个的话，用户只能自己写 YAML —— 那是把开发的工作
            推给用户。内置能力需要用户会写配置才能用，对普通用户
            就等于不存在。
            """
            from ..mcp import PRESETS, environment_report, get_manager, preset_availability

            installed = {c.name for c in get_manager().configured()}
            # >> 体检放最前面，而且丢线程池 <<
            # 每条预置「装不装得上」是本地检查（which + glob 用户目录 + find_spec），
            # 不该在事件循环上跑 —— 否则市场页一打开就把 /api/state 按住几十毫秒，
            # 用户看到的又是「点一下就卡」。
            env = await asyncio.to_thread(environment_report)
            rows = []
            for p in PRESETS:
                avail = preset_availability(p, env)
                rows.append({
                    "name": p["name"], "label": p["label"], "why": p["why"],
                    "needs_key": p.get("needs_key") or "",
                    "key_url": p.get("key_url") or "",
                    "installed": p["name"] in installed,
                    "runtime": avail["runtime"],
                    "installable": avail["installable"],
                    "blocker": avail["blocker"],
                    "remedy": avail["remedy"],
                    "also": avail["also"],
                })
            return Response.json({
                "ok": True,
                "presets": rows,
                "env": {
                    "npx": bool(env.get("npx")),
                    "uvx": bool(env.get("uvx")),
                    "python": env.get("python") or "",
                    "mcp_package": bool(env.get("mcp_package")),
                },
                "installable_count": sum(1 for r in rows if r["installable"]),
            })

        @app.post("/api/mcp/install")
        async def post_mcp_install(query: dict, body: dict) -> Response:
            """一键装上并开启一个预置 server。"""
            from ..mcp import install_preset

            # >> 丢线程池，别在循环上跑 <<
            # install_preset 是同步函数，内部会 reset_manager() 停旧 host
            # （每个最长 join 11 秒），还可能 npx 现装一个包（实测十几秒）。
            # 原来直接在 await 链上调用，用户点「一键安装」看到的就是
            # 整个控制台僵住 —— 报错还一个字没有。
            ok, note = await asyncio.to_thread(
                install_preset, str(body.get("name") or ""),
                api_key=str(body.get("api_key") or ""))
            if not ok:
                return Response.error(400, note)
            return Response.json({"ok": True, "note": note})

        @app.post("/api/mcp/toggle")
        async def post_mcp_toggle(query: dict, body: dict) -> Response:
            """开关一个 MCP server —— **不用重启，立刻生效**。

            为什么必须有这个：原来面板只能看和测，
            想开一个 server 得手改 `配置/配置.yaml`。
            **那是把开发的工作推给用户** —— 一个内置功能
            要是需要用户会写 YAML 才能用，那它对普通用户就不存在。

            用户视角就该是：点开就是开，点关就是关。
            底层是 YAML 还是别的，都不该露到界面上。
            """
            from ..config import save_config

            name = str(body.get("name") or "").strip()
            if not name:
                return Response.error(400, "缺少 server 名称")

            from ..mcp import get_manager
            target = next((c for c in get_manager().configured() if c.name == name), None)
            if target is None:
                return Response.error(404, f"没有名为「{name}」的 MCP server")

            want = bool(body.get("enabled"))
            ok, note = save_config({"mcp": {"servers": {name: {"enabled": want}}}})
            if not ok:
                return Response.error(400, note)

            # 立刻重建管理器，让下一次调用就按新配置走。
            # 不这么做的话，用户点了开关却要重启才生效 ——
            # 那是另一种形式的「说了没做」。
            #
            # >> 用异步版 <<
            # 同步的 reset_manager 里 _drop/reload_changed 会 join 宿主线程，
            # 一个不肯退的 server 能把主循环按住 11 秒：期间 /api/state
            # 不响应、WS 一帧不发，界面卡在「正在思考」。
            # 用户投诉的「一点 MCP 开关就卡死」就是这一条。
            from ..mcp import reset_manager_async
            await reset_manager_async(disable=name if not want else None)

            return Response.json({
                "ok": True,
                "name": name,
                "enabled": want,
                "note": (f"已开启「{name}」" if want else f"已关闭「{name}」")
                        + "，立刻生效，不用重启。",
            })

        @app.post("/api/mcp/probe")
        async def post_mcp_probe(query: dict, body: dict) -> Response:
            """真去连一遍，报告每个 server 能不能用、带了哪些工具。

            这就是用户要的「装完自动测一下能不能操控电脑」——
            真握手 + 真列工具，不看 enabled 就说"已配置"。
            """
            from ..mcp import get_manager

            mgr = get_manager()
            try:
                probes = await asyncio.wait_for(mgr.probe_all(), timeout=120)
            except asyncio.TimeoutError:
                # npx 冷启动 + 下载可能十几秒一台；某台卡住时不能把整页拖住。
                return Response.json(
                    {"ok": False, "detail": "MCP 自测超过 120 秒没回来："
                                            "多半是 npx 下载卡住或代理不通。"
                                            "先关掉那台 server 再重试。"},
                    status=504)
            items = [{
                "server": p.server, "ok": p.ok, "detail": p.detail,
                "tool_count": p.tool_count, "tools": p.tools[:40],
                "error_kind": p.error_kind,
            } for p in probes]
            good = sum(1 for p in probes if p.ok)
            return Response.json({
                "ok": True,
                "probed": len(probes),
                "healthy": good,
                "items": items,
                "note": (f"{good}/{len(probes)} 个 MCP server 可用，"
                         f"共 {sum(p.tool_count for p in probes)} 个工具"
                         if probes else "还没配置任何 MCP server"),
            })

        @app.post("/api/mcp/call")
        async def post_mcp_call(query: dict, body: dict) -> Response:
            """直接调一个 MCP 工具 —— 用来在面板上手工验证它真能干活的。"""
            from ..mcp import get_manager

            name = str(body.get("name") or "")
            args = body.get("args") or {}
            if not name:
                return Response.error(400, "缺少工具名")
            if not isinstance(args, dict):
                return Response.error(400, "参数必须是对象")
            ok, text = await get_manager().call(name, args)
            return Response.json({"ok": ok, "result": text})

        # ---------------------------------------------------- 邮箱（标准库 IMAP/SMTP）
        #
        # >> 为什么不走 MCP <<
        # 用户的话：「它的所有能连接的软件都连接不了，只是空壳」。
        # MCP 那一排预置全是 npm 包，没 Node 的机器上一条都装不上；
        # 而连邮箱用的是 Python 自带的 imaplib / smtplib —— 零外部前提。
        #
        # >> 确认发送为什么不做成一个工具 <<
        # 「每次都要确认」写进提示词只是一句建议。
        # /api/mail/decide 只能由人来点（界面按钮），模型没有通向它的路径，
        # 所以 wda/plugins/mailbox.py 里根本没有 mail.decide 这个工具。

        async def _mail(call: Any, *args: Any, budget: float = 45.0, **kw: Any):
            """邮箱调用统一丢线程池 + 统一超时。

            IMAP/SMTP 是阻塞 socket，直接在事件循环上跑会把整个控制台按住
            —— 服务器不通时那 20 秒里 /api/state 一帧都不回，
            用户看到的又是「点一下就卡死」。
            """
            try:
                return await asyncio.wait_for(
                    asyncio.to_thread(call, *args, **kw), timeout=budget)
            except asyncio.TimeoutError:
                log.warning("邮箱操作超时（%s）", getattr(call, "__name__", call))
                return False, (f"这次邮箱操作超过 {int(budget)} 秒没回来，已放弃。"
                               "多半是到邮件服务器的网络不通，或服务器在维护。")

        @app.get("/api/mail")
        async def get_mail(query: dict) -> Response:
            """邮箱状态 + 草稿清单。**不返回授权码**，只返回有没有。"""
            from .. import mail

            data = await asyncio.to_thread(mail.summary)
            drafts = await asyncio.to_thread(mail.list_drafts)
            slim = [{
                "id": d.get("id"), "to": d.get("to"), "cc": d.get("cc"),
                "subject": d.get("subject"), "status": d.get("status"),
                "created_at": d.get("created_at"), "approved_at": d.get("approved_at"),
                "sent_at": d.get("sent_at"), "note": d.get("note"),
                "body_preview": str(d.get("body") or "")[:400],
            } for d in drafts[:20]]
            return Response.json({**data,
                                  "providers": await asyncio.to_thread(
                                      mail.provider_options),
                                  "draft_list": slim})

        @app.post("/api/mail/config")
        async def post_mail_config(query: dict, body: dict) -> Response:
            """保存邮箱配置。省略授权码则保留；清除必须显式请求。"""
            from uuid import uuid4

            from ..config import get_config, save_config

            allowed = ("enabled", "provider", "user", "imap_host", "imap_port",
                       "smtp_host", "smtp_port")
            node: dict[str, Any] = {k: body[k] for k in allowed if k in body}
            if "password" in body and str(body.get("password") or "").strip():
                node["password"] = str(body["password"]).strip()
            elif body.get("clear_password"):
                node["password"] = ""
            if not node:
                return Response.error(400, "没说要改什么。")
            current = get_config().mail
            if any(getattr(current, key) != value for key, value in node.items()):
                node["connection_revision"] = uuid4().hex
            ok, note = await asyncio.to_thread(save_config, {"mail": node})
            if not ok:
                return Response.error(400, note)
            from .. import mail

            return Response.json({"ok": True, "note": note,
                                  "status": await asyncio.to_thread(mail.summary)})

        @app.post("/api/mail/test")
        async def post_mail_test(query: dict, body: dict) -> Response:
            """真连一次：IMAP 登录 + 列未读，SMTP 登录但**不发信**。"""
            from .. import mail

            ok, data = await _mail(mail.test)
            if not isinstance(data, dict):
                return Response.json({"ok": False, "detail": str(data)})
            return Response.json({"ok": ok, **data})

        @app.post("/api/mail/inbox")
        async def post_mail_inbox(query: dict, body: dict) -> Response:
            from .. import mail

            limit = int(body.get("limit") or 10)
            unread_only = bool(body.get("unread_only", True))
            ok, data = await _mail(mail.inbox, limit, unread_only=unread_only)
            if not ok:
                return Response.json({"ok": False, "detail": str(data)})
            return Response.json({"ok": True, "items": data})

        @app.post("/api/mail/read")
        async def post_mail_read(query: dict, body: dict) -> Response:
            from .. import mail

            ok, data = await _mail(mail.read_one, str(body.get("uid") or ""))
            if not ok:
                return Response.json({"ok": False, "detail": str(data)})
            return Response.json({"ok": True, "mail": data})

        @app.post("/api/mail/draft")
        async def post_mail_draft(query: dict, body: dict) -> Response:
            """界面直接起草（和模型的 mail.draft 同一个实现，状态都是 pending）。"""
            from .. import mail

            ok, data = await _mail(
                mail.new_draft, to=body.get("to"),
                subject=str(body.get("subject") or ""),
                body=str(body.get("body") or ""), cc=body.get("cc"))
            if not ok:
                return Response.json({"ok": False, "detail": str(data)})
            return Response.json({"ok": True, "draft": data})

        @app.post("/api/mail/decide")
        async def post_mail_decide(query: dict, body: dict) -> Response:
            """**人点确认或否决**。这条路径不经过模型，所以它是唯一的确认入口。"""
            from .. import mail

            approve = bool(body.get("approve"))
            draft_id = str(body.get("draft_id") or "").strip()
            if not draft_id:
                return Response.error(400, "没给草稿编号。")
            ok, data = await asyncio.to_thread(mail.decide, draft_id, approve,
                                               by="界面")
            if not ok:
                return Response.json({"ok": False, "detail": str(data)})
            return Response.json({"ok": True, "draft": {
                "id": data.get("id"), "status": data.get("status"),
                "note": data.get("note")}})

        @app.post("/api/mail/send")
        async def post_mail_send(query: dict, body: dict) -> Response:
            """发一份**已确认**的草稿。没确认会被 :func:`mail.send_draft` 拒绝。"""
            from .. import mail

            draft_id = str(body.get("draft_id") or "").strip()
            if not draft_id:
                return Response.error(400, "没给草稿编号。")
            ok, data = await _mail(mail.send_draft, draft_id)
            if not ok:
                return Response.json({"ok": False, "detail": str(data)})
            detail = (f"已发送给 {'、'.join(data['to'])}" if isinstance(data, dict)
                      else str(data))
            return Response.json({"ok": True, "detail": detail})

        # ---------------------------------------------------- 连接账号（真授权）
        #
        # 用户 2026-11-22 的追问：「我想连接我的 GitHub 仓库，那种跳转过去
        # 做授权的这些，你一口气都做完了吗？」—— 之前只做了邮箱（填授权码），
        # 「点一下跳到对方页面、输个码、回来就通了」这条路是空的。
        #
        # >> 为什么界面能看到的只有 user_code <<
        # 设备码流程里的 ``device_code`` 是换令牌的凭据，泄露等于把账号给别人。
        # 它只存在 ``wda.connectors`` 的进程内字典里；接口只回 8 位用户码和
        # 验证地址 —— 那两样本来就是给用户看的。

        async def _conn(call: Any, *args: Any, budget: float = 30.0, **kw: Any):
            """连接操作统一丢线程池 + 超时。理由同名邮箱那层：阻塞 socket。"""
            try:
                return await asyncio.wait_for(
                    asyncio.to_thread(call, *args, **kw), timeout=budget)
            except asyncio.TimeoutError:
                log.warning("连接操作超时（%s）", getattr(call, "__name__", call))
                return False, {"detail": f"这次连接超过 {int(budget)} 秒没回来，已放弃。"
                                         "检查网络后再点一次。"}

        @app.get("/api/connectors")
        async def get_connectors(query: dict) -> Response:
            """三个供应商的状态。**不返回令牌**，一个字符都不返回。"""
            from .. import connectors

            data = await asyncio.to_thread(connectors.provider_list)
            return Response.json({
                "ok": True, "providers": data,
                "store": str(connectors.STORE_FILE),
                "note": ("令牌只存在本机这个文件里，不进任何接口返回、不进日志。"
                         "GitHub 的密码在对方页面上输入，AgentTeam看不到。"),
            })

        @app.post("/api/connectors/config")
        async def post_connectors_config(query: dict, body: dict) -> Response:
            """存 Client ID / 自建地址。Client ID 是公开信息，可以随时改。"""
            from ..config import save_config

            key = str(body.get("provider") or "").strip()
            if key not in ("github", "gitlab", "gitee"):
                return Response.error(400, "不认识的供应商。")
            node: dict[str, Any] = {}
            if "client_id" in body:
                node["client_id"] = str(body.get("client_id") or "").strip()
            if "base_url" in body:
                node["base_url"] = str(body.get("base_url") or "").strip()
            if not node:
                return Response.error(400, "没说要改什么。")
            ok, note = await asyncio.to_thread(
                save_config, {"connectors": {key: node}})
            if not ok:
                return Response.error(400, note)
            from .. import connectors

            return Response.json({"ok": True, "note": note,
                                  "providers": await asyncio.to_thread(
                                      connectors.provider_list)})

        @app.post("/api/connectors/start")
        async def post_connectors_start(query: dict, body: dict) -> Response:
            """开始设备码授权。返回用户码 + 验证地址，**不返回 device_code**。"""
            from .. import connectors

            key = str(body.get("provider") or "").strip()
            ok, data = await _conn(connectors.start_device, key)
            return Response.json({"ok": ok, **(data if isinstance(data, dict) else {})})

        @app.post("/api/connectors/poll")
        async def post_connectors_poll(query: dict, body: dict) -> Response:
            """问一次「用户点同意了吗」。界面按 interval 轮询。"""
            from .. import connectors

            key = str(body.get("provider") or "").strip()
            data = await _conn(connectors.poll_device, key)
            if not isinstance(data, dict):
                data = {"state": "failed", "detail": str(data)}
            out = {"ok": data.get("state") in ("waiting", "done"), **data}
            if data.get("state") == "done":
                out["providers"] = await asyncio.to_thread(connectors.provider_list)
            return Response.json(out)

        @app.post("/api/connectors/token")
        async def post_connectors_token(query: dict, body: dict) -> Response:
            """粘贴私人令牌。先真调一次「我是谁」，验不过不入库。"""
            from .. import connectors

            key = str(body.get("provider") or "").strip()
            token = str(body.get("token") or "")
            ok, data = await _conn(connectors.save_token, key, token)
            if not ok:
                return Response.json({"ok": False, **(data if isinstance(data, dict) else {})})
            return Response.json({"ok": True, **(data if isinstance(data, dict) else {}),
                                  "providers": await asyncio.to_thread(
                                      connectors.provider_list)})

        @app.post("/api/connectors/check")
        async def post_connectors_check(query: dict, body: dict) -> Response:
            from .. import connectors

            key = str(body.get("provider") or "").strip()
            ok, data = await _conn(connectors.check, key)
            return Response.json({"ok": ok, **(data if isinstance(data, dict) else {})})

        @app.post("/api/connectors/remove")
        async def post_connectors_remove(query: dict, body: dict) -> Response:
            """断开：删掉本机存的那份令牌。对方那边的授权记录仍在，
            要去对方的设置页撤销 —— 这句话必须告诉用户。"""
            from .. import connectors

            key = str(body.get("provider") or "").strip()
            gone = await asyncio.to_thread(connectors.remove, key)
            return Response.json({
                "ok": True, "removed": gone,
                "detail": ("本机令牌已删除。"
                           "要彻底撤销，去对方网站的「已授权应用」里移除AgentTeam。"),
                "providers": await asyncio.to_thread(connectors.provider_list)})

        # ---------------------------------------------------- 微信接入状态

        @app.get("/api/wechat")
        async def get_wechat(query: dict) -> Response:
            try:
                from ..wechat import status as wechat_status

                running = [a.name for a in (adapter._agent_ref.adapters
                                            if adapter._agent_ref else [])]
                return Response.json({"ok": True, **wechat_status(running)})
            except Exception as exc:  # noqa: BLE001
                return Response.error(500, str(exc)[:200])

        # ---------------------------------------------------- 微信扫码绑定（内嵌）
        #
        # 二维码直接画在「微信」面板里（不弹外部窗口）。会话在服务端持有，
        # 前端 2 秒轮询一次状态；confirmed 后服务端自己写账号、重启消息通道。

        @app.post("/api/wechat/qr/start")
        async def wechat_qr_start(query: dict, body: dict) -> Response:
            try:
                from ..weixin_scan import get_scanner

                state = await get_scanner().start()
                return Response.json({"ok": True, **state})
            except Exception as exc:  # noqa: BLE001
                return Response.error(500, str(exc)[:200])

        @app.get("/api/wechat/qr/status")
        async def wechat_qr_status(query: dict) -> Response:
            try:
                from ..weixin_scan import get_scanner

                return Response.json({"ok": True, **get_scanner().snapshot()})
            except Exception as exc:  # noqa: BLE001
                return Response.error(500, str(exc)[:200])

        @app.post("/api/wechat/qr/verify")
        async def wechat_qr_verify(query: dict, body: dict) -> Response:
            try:
                from ..weixin_scan import get_scanner

                code = str((body or {}).get("code", ""))
                return Response.json({"ok": True, **get_scanner().submit_verify(code)})
            except Exception as exc:  # noqa: BLE001
                return Response.error(500, str(exc)[:200])

        @app.post("/api/wechat/qr/stop")
        async def wechat_qr_stop(query: dict, body: dict) -> Response:
            try:
                from ..weixin_scan import get_scanner

                await get_scanner().stop()
                return Response.json({"ok": True})
            except Exception as exc:  # noqa: BLE001
                return Response.error(500, str(exc)[:200])

        # ---------------------------------------------------- 能力清单
        #
        # 「它到底会做什么」——**不知道就等于不会用**。
        # 一个 Agent 的能力如果只存在于代码里，用户只能靠猜，
        # 最后永远只用最熟的那几个，剩下 80% 白写。

        @app.get("/api/catalog")
        async def get_catalog(query: dict) -> Response:
            try:
                from ..catalog import build, summary

                return Response.json({
                    "ok": True, "summary": summary(),
                    "groups": [g.to_dict() for g in build()],
                })
            except Exception as exc:  # noqa: BLE001
                return Response.error(500, str(exc)[:200])

        @app.get("/api/maturity")
        async def get_maturity(query: dict) -> Response:
            """能力体检。**每一项都是运行时探测出来的**，不是手写的自述。"""
            try:
                from ..maturity import overall

                return Response.json({"ok": True, **overall()})
            except Exception as exc:  # noqa: BLE001
                return Response.error(500, str(exc)[:200])

        # ---------------------------------------------------- 文件下载

        @app.get("/api/file")
        async def get_file(query: dict) -> Response:
            raw = _first(query, "path")
            p = adapter._safe_file(raw)
            if p is None:
                return Response.error(403, "路径不在允许范围内")
            if not p.exists():
                return Response.error(404, "文件不存在")
            mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
            return Response.file(p, content_type=mime, download_name=p.name)

        # ---------------------------------------------------- 群聊
        #
        # 房间只存消息。带 @ 的话仍交给主管那条链路派活、审阅，
        # 回复随后从会话历史吸回房间。

        @app.get("/api/groups")
        async def get_groups(query: dict) -> Response:
            from ..groups import list_rooms

            try:
                items = await asyncio.to_thread(list_rooms)
            except OSError as exc:
                return Response.error(500, f"群聊列表读不了：{exc}")
            return Response.json({"ok": True, "items": items})

        @app.get("/api/groups/detail")
        async def get_group_detail(query: dict) -> Response:
            from ..groups import absorb_replies, get_room
            from ..session import get_sessions

            room_id = _first(query, "id", "")
            room = await asyncio.to_thread(get_room, room_id)
            if room is None:
                return Response.error(404, "没有这个群聊")
            key = str(room.get("session_key") or "")
            if key:
                state = get_sessions().find(key)
                if state is not None:
                    room = await asyncio.to_thread(absorb_replies, room_id, list(state.history))
            return Response.json({"ok": True, "room": room})

        @app.post("/api/groups/create")
        async def post_group_create(query: dict, body: dict) -> Response:
            from ..groups import create_room

            payload = body or {}
            members = payload.get("members") if isinstance(payload.get("members"), list) else []
            try:
                room = await asyncio.to_thread(create_room, str(payload.get("name") or ""), [str(item) for item in members])
            except OSError as exc:
                return Response.error(500, f"建不了群聊：{exc}")
            return Response.json({"ok": True, "room": room})

        @app.post("/api/groups/update")
        async def post_group_update(query: dict, body: dict) -> Response:
            from ..groups import update_room

            payload = body or {}
            name = payload.get("name") if "name" in payload else None
            members = payload.get("members") if isinstance(payload.get("members"), list) else None
            try:
                room = await asyncio.to_thread(
                    update_room, str(payload.get("id") or ""),
                    name=None if name is None else str(name),
                    members=None if members is None else [str(item) for item in members],
                )
            except OSError as exc:
                return Response.error(500, f"群资料没保存：{exc}")
            if room is None:
                return Response.error(404, "没有这个群聊")
            return Response.json({"ok": True, "room": room})

        @app.post("/api/groups/delete")
        async def post_group_delete(query: dict, body: dict) -> Response:
            from ..groups import delete_room

            done = await asyncio.to_thread(delete_room, str((body or {}).get("id") or ""))
            if not done:
                return Response.error(404, "没有这个群聊")
            return Response.json({"ok": True})

        @app.post("/api/groups/message")
        async def post_group_message(query: dict, body: dict) -> Response:
            from ..device_skills import employee_snapshot
            from ..groups import add_message, bind_session, mentioned
            from ..identity import effective_uid
            from ..session import get_sessions

            payload = body or {}
            room_id = str(payload.get("id") or "")
            text = str(payload.get("text") or "").strip()
            who = str(payload.get("who") or "你").strip()[:80] or "你"
            if not text:
                return Response.error(400, "消息是空的")
            room = await asyncio.to_thread(add_message, room_id, role="user", who=who, text=text)
            if room is None:
                return Response.error(404, "没有这个群聊")
            snap = await asyncio.to_thread(employee_snapshot)
            people = [item for item in (snap.get("items") or []) if item.get("enabled")]
            picked = mentioned(text, people)
            named_chief = any(token in text for token in ("@Chief", "@chief", "@主管"))
            if not picked and not named_chief:
                return Response.json({"ok": True, "room": room, "dispatched": False})
            if adapter._agent_ref is None:
                return Response.error(503, "Agent 还没起来")
            uid = _sender_uid(payload.get("uid") or _first(query, "uid"))
            owner = effective_uid(uid)
            key = str(room.get("session_key") or "")
            if not key or get_sessions().find(key) is None:
                created = get_sessions().create(owner, title=str(room.get("name") or "群聊"))
                key = created.key
                room = await asyncio.to_thread(bind_session, room_id, key)
            names = "、".join(str(item.get("name") or item.get("id")) for item in picked)
            if picked:
                prompt = (
                    f"这是群聊「{room.get('name')}」里的一条消息。"
                    f"用户点名了这些岗位：{names}。"
                    "请用 domain.dispatch 派给这些岗位，审阅通过后，把可以贴回群里的结果写成回复。\n"
                    f"用户原话：{text}"
                )
            else:
                prompt = f"群聊「{room.get('name')}」里用户对主管说：{text}"
            turn = f"grp-{uuid.uuid4().hex[:10]}"
            await bus.publish_inbound(InboundMessage(
                channel=adapter.name, sender=uid, sender_name="AgentTeam",
                text=prompt, session_id=key, id=turn,
                raw={"via": "group", "room_id": room_id},
            ))
            # 不在房间里写「已交给主管」。主管回复进这条会话后，
            # 详情接口会把助手消息吸回房间；离线回复也走同一条路。
            return Response.json({"ok": True, "room": room, "dispatched": True, "turn_id": turn, "session_key": key})

        # ---------------------------------------------------- WebSocket

        @app.websocket("/ws")
        async def ws_endpoint(ws: WS) -> None:
            await ws.accept()
            # 不再单独等「打招呼」包：浏览器连上就直接发 {"text": ...}，
            # 原来那 10 秒等待会把用户的第一句话当成招呼吞掉（不报错、只是没回复）。
            # 现在任何一条带 uid 的消息都会切换归属；带 text 的照常处理。
            query = parse_qs((ws.scope.get("query_string") or b"").decode("utf-8", "replace"))
            uid = _sender_uid(_first(query, "uid"))
            adapter._clients.setdefault(uid, set()).add(ws)
            log.info("控制台已连接 uid=%s（当前 %d 个连接）",
                     uid, sum(len(v) for v in adapter._clients.values()))

            try:
                await ws.send_json({
                    "type": "welcome",
                    "uid": uid,
                    "hint": "随便说点什么。发「帮助」看能力清单。",
                })
                # 前端带来的 session_id 找不到时，给这条连接开一个干净会话。
                # 只开一次：同一条连接后续的消息继续用它，不然每句话都新开一个。
                orphan_session_key = ""
                while True:
                    raw = await ws.receive_json()
                    if not isinstance(raw, dict):
                        continue
                    if raw.get("uid"):
                        new_uid = _sender_uid(raw["uid"])
                        if new_uid != uid:
                            group = adapter._clients.get(uid)
                            if group:
                                group.discard(ws)
                                if not group:
                                    adapter._clients.pop(uid, None)
                            uid = new_uid
                            adapter._clients.setdefault(uid, set()).add(ws)
                            log.info("控制台连接切换 uid=%s", uid)
                    text = str(raw.get("text", ""))[:8000]
                    if not text.strip():
                        continue

                    attachments = adapter._collect_uploads(raw.get("files") or [])
                    # 客户端可以自带 id：回复里会原样带回（见 OutboundMessage.reply_to）。
                    # **不是为了好看，是为了让调用方能对齐**——
                    # 一轮慢到十几秒时，下一条已经发出去了，
                    # 光靠「收到一条算一轮」必然串位（自检踩过两次）。
                    # 带了 id 就只认自己那一轮，迟到的回复再也赖不到别人头上。
                    client_id = str(raw.get("id") or "").strip()[:64]
                    requested_session = str(raw.get("session_id") or "").strip()[:120]
                    resolved_session_key = ""
                    if requested_session:
                        from ..identity import effective_uid
                        from ..session import get_sessions

                        owner = effective_uid(uid)
                        selected = get_sessions().find(requested_session, owner_uid=owner)
                        if selected is None:
                            # >> 会话找不到时绝不能回落到共享的 local:<uid> <<
                            # 那个会话攒着所有没带 session_id 的历史，回落过去等于
                            # 把别的对话的上下文塞进这一轮 —— 用户看到的是「我明明
                            # 开了个新对话，它却接着上次的话往下说」。
                            # 正确做法是开一个干净会话（每条连接只开一次）。
                            if orphan_session_key:
                                selected = get_sessions().find(orphan_session_key, owner_uid=owner)
                            if selected is None:
                                from ..spaces import get_spaces

                                spaces = get_spaces()
                                space = spaces.resolve(owner, "")
                                selected = get_sessions().create(owner, space_id=space.slug)
                                selected.directory_snapshot = spaces.snapshot(space.slug)
                                get_sessions().save(selected.key)
                                orphan_session_key = selected.key
                            log.warning("会话 %s 不存在，已改用新会话 %s",
                                        requested_session, selected.session_id)
                        # 旧 local:<uid> 会话的正式 ID可能是 UUID，运行时仍必须回到原 key。
                        resolved_session_key = selected.key
                    # >> 登记「这条连接正在看哪个会话」 <<
                    # 不登记的话，进度事件就只能靠猜 uid 去找连接（猜错过，
                    # 而且猜错的代价是安静地什么都不发）。
                    # 没带 session_id 时用的是 InboundMessage 的兼容键
                    # `channel:sender`，这里必须按同一个规则算，
                    # 否则存和读又是两把钥匙（identity 那边栽过一次）。
                    watching = resolved_session_key or f"{adapter.name}:{uid}"
                    adapter._session_clients.setdefault(watching, set()).add(ws)
                    await bus.publish_inbound(
                        InboundMessage(
                            channel=adapter.name,
                            sender=uid,
                            sender_name=str(raw.get("name") or "控制台"),
                            text=text,
                            attachments=attachments,
                            session_id=resolved_session_key,
                            id=client_id or uuid.uuid4().hex[:12],
                            raw={
                                "via": "ws",
                                "session_id": requested_session,
                                "meta": raw.get("meta") if isinstance(raw.get("meta"), dict) else {},
                            },
                        )
                    )
            except WSDisconnect:
                pass
            except Exception as exc:  # noqa: BLE001
                log.warning("WebSocket 异常：%s", exc)
            finally:
                group = adapter._clients.get(uid)
                if group:
                    group.discard(ws)
                    if not group:
                        adapter._clients.pop(uid, None)
                for key, peers in list(adapter._session_clients.items()):
                    peers.discard(ws)
                    if not peers:
                        adapter._session_clients.pop(key, None)

        # ---------------------------------------------------- 启动 uvicorn
        log.debug("路由表：%s", app.routes)
        # 默认 quiet；排查握手类问题时设 WDA_WEB_LOG=debug 可看到详细握手过程
        uvicorn_log_level = os.environ.get("WDA_WEB_LOG", "warning")
        config = uvicorn.Config(
            app, host=host, port=cfg.port,
            log_level=uvicorn_log_level,
            access_log=uvicorn_log_level == "debug",
        )
        self._app = app
        self._server = uvicorn.Server(config)
        self._task = asyncio.create_task(self._server.serve())

        # 等端口真的起来。轮询比固定 sleep 快 —— 通常 80ms 内就绪，
        # 固定 sleep(0.6) 等于白等半秒。
        for _ in range(150):  # 最多等 3 秒
            await asyncio.sleep(0.02)
            if self._task.done():
                exc = self._task.exception()
                raise AdapterUnavailable(f"控制台启动失败：{exc}")
            if getattr(self._server, "started", False):
                break

        shown = "127.0.0.1" if not cfg.allow_lan else "0.0.0.0"
        log.info("控制台已启动    http://%s:%d", shown, cfg.port)

    async def stop(self) -> None:
        for group in self._clients.values():
            for ws in list(group):
                try:
                    await ws.close()
                except Exception:  # noqa: BLE001
                    pass
        self._clients.clear()
        self._session_clients.clear()
        for item in self._imports.values():
            await asyncio.to_thread(Path(item["temp"]).unlink, missing_ok=True)
        self._imports.clear()

        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()

    # ---------------------------------------------------------- 进度

    async def send_progress(self, session_key: str, event: dict[str, Any]) -> None:
        """把「正在想 / 正在执行什么」推给控制台。

        为什么单独一条通道而不是塞进 `send()`：
        `send()` 推的是**一条完整的回复**（有起止），
        而进度事件是**过程中的碎片**，只有控制台要——
        微信那条通道推过去只会变成一堆刷屏。
        而且它们不能共用一个队列：进度必须**立刻**到，
        排队等回复就失去意义了。

        带发送者的轮次进度只发给该发送者；旧调用方按会话和已有连接查找。
        """
        payload = {
            "type": "progress",
            "session": session_key,
            "reply_to": event.get("reply_to", ""),
            # 前端要对齐的是**工具那一步**，不是这一轮。
            # 丢了 id 就只能靠「最后一个 running 的那个」猜，
            # 并发或乱序时结果挂错步骤；刷新后又用 id 配对，
            # 于是出现「实时看着对、刷完不一样」。
            "id": event.get("id", ""),
            "detail": event.get("detail", ""),
            "employee": event.get("employee") or event.get("employee_id", ""),
            "employee_id": event.get("employee_id", ""),
            "board": event.get("board", ""),
            "task_id": event.get("task_id", ""),
            "kind": event.get("kind", ""),
            "text": event.get("text", ""),
            "round": event.get("round", 0),
            "label": event.get("label", ""),
            "name": event.get("name", ""),
            "ok": event.get("ok"),
            "status": event.get("status", ""),
            "ms": event.get("ms", 0),
            "summary": event.get("summary", ""),
            "ts": time.time(),
        }
        raw = json.dumps(payload, ensure_ascii=False)
        sender = event.get("sender")
        group = (set(self._clients.get(sender, ())) if sender
                 else set(self._session_clients.get(session_key, ())))
        if not group and not sender:
            # 兼容两类老调用方：直接传 uid 的、以及 key 恰好等于 uid 的。
            tail = str(session_key).split(":")[-1] if session_key else ""
            group = set(self._clients.get(tail, ())) | set(self._clients.get(session_key, ()))
        if not group and not sender:
            group = {ws for peers in self._clients.values() for ws in peers}
            group |= {ws for peers in self._session_clients.values() for ws in peers}
            if group:
                log.debug("旧进度事件缺少明确的连接，广播给控制台由前端过滤：%s", session_key)
        if not group:
            # 一条连接都没有（浏览器没开或已经关了）——
            # 这不是故障，但要能在日志里看出来，
            # 否则下次「看不见思考过程」又得从头查。
            log.debug("进度事件无人接收（会话 %s 无连接）：%s",
                      session_key, event.get("kind"))
            return
        for ws in list(group):
            try:
                # 这个 WS 包装类**只有 send_json**，没有 send_text。
                # 写成 send_text 时抛 AttributeError，
                # 而下面 except 直接 pass —— 进度一条都发不出去，
                # 且**日志一个字都没有**，看起来像「前端没写」。
                # 兜底成 send_json，payload 是 dict，格式一致。
                if hasattr(ws, "send_json"):
                    await ws.send_json(payload)
                else:
                    await ws.send_text(raw)
            except Exception:  # noqa: BLE001
                log.debug("推送进度失败（忽略）：%s", event.get("kind"), exc_info=True)

    # ---------------------------------------------------------- 发送

    async def send(self, msg: OutboundMessage) -> None:
        payload: dict[str, Any] = {
            "type": ("operation" if msg.meta.get("operation") is not None else
                     "ack" if msg.kind == "ack" else "error" if msg.kind == "error" else "reply"),
            "text": msg.text,
            "ts": msg.ts,
            "reply_to": msg.reply_to,
            # 模型 / 耗时 / token / 上下文占用 —— 控制台渲染成消息下面那行小字
            "meta": msg.meta or {},
        }

        if msg.files:
            from urllib.parse import quote

            files = []
            for f in msg.files:
                p = self._safe_file(f)
                if p is None or not p.exists():
                    continue
                files.append({
                    "name": p.name,
                    "size": p.stat().st_size,
                    "url": f"/api/file?path={quote(str(p))}",
                    "kind": _kind_of(p.suffix),
                })
            if files:
                payload["files"] = files

        dead: list[tuple[str, WS]] = []
        for uid, group in list(self._clients.items()):
            # 过程和批准编号只能送当前本地会话，不能串到别的控制台。
            private = (bool(msg.reply_to) or payload["type"] == "operation" or "coding_confirmation" in payload["meta"])
            if private and uid != msg.to:
                continue
            for ws in list(group):
                try:
                    await ws.send_json(payload)
                except Exception:  # noqa: BLE001
                    dead.append((uid, ws))
        for uid, ws in dead:
            group = self._clients.get(uid)
            if group:
                group.discard(ws)

    async def health(self) -> str:
        n = sum(len(v) for v in self._clients.values())
        cfg = self.cfg.web
        return f"{n} 个连接 · http://127.0.0.1:{cfg.port}"

    # ---------------------------------------------------------- 工具

    @staticmethod
    def _safe_file(path: str) -> Path | None:
        """把路径限制在白名单目录内，挡住 ../../ 这类穿越。"""
        try:
            p = Path(path)
            if not p.is_absolute():
                p = (ROOT / p).resolve()
            else:
                p = p.resolve()
        except (OSError, ValueError):
            return None
        for root in _SERVE_ROOTS:
            try:
                p.relative_to(root.resolve())
                return p
            except ValueError:
                continue
        return None

    @staticmethod
    def _collect_uploads(items: list) -> list[Attachment]:
        """控制台上传的文件已经落在 inbox，这里只做登记。"""
        out: list[Attachment] = []
        for it in items:
            if not isinstance(it, str):
                continue
            p = Path(it)
            if not p.is_absolute():
                p = INBOX_DIR / p
            if p.exists() and p.is_file():
                out.append(Attachment(path=str(p), size=p.stat().st_size, kind="document"))
        return out


def _kind_of(suffix: str) -> str:
    s = suffix.lower()
    if s in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"):
        return "image"
    if s in (".xlsx", ".xlsm", ".xls", ".csv", ".pptx", ".ppt", ".pdf", ".docx", ".txt", ".md"):
        return "document"
    return "other"


# 静默 uvicorn 的启动噪音
logging.getLogger("uvicorn.error").setLevel(logging.WARNING)
