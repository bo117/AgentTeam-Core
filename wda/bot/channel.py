"""POST /api/bot：按 endpoint 名字分发。"""

from __future__ import annotations

import inspect
from typing import Any

from ..webapp import Response
from .errors import BotError, not_implemented, refused
from .handlers import HANDLERS  # noqa: F401  登记副作用
from . import engine_api  # noqa: F401  登记副作用：界面那批端点的落点
from .runtime import runtime

# 这次不开放的功能。
#
# >> 这里原来是 109 个「界面在调、内核没做」的端点名单 <<
# 它们被当成「已关闭」回给界面，但那 109 个接口**一个处理器都没有**——
# 用户点下去看到的「这个功能已关闭」根本不是开关状态，而是「没做」。
# 现在改成：没处理器就回 bot/not-implemented（并说明缺什么），
# 真的按策略关掉的才列在这里。目前没有。
_HIDDEN_EXACT: set[str] = set()
_HIDDEN_PREFIXES: tuple[str, ...] = ()

_OPEN_NAMES = frozenset({
    "engine-presets-list", "engine-presets-read", "engine-presets-default",
    "preset-mine-save", "preset-mine-remove", "preset-builtin-toggle",
})


def hidden(name: str) -> bool:
    if name in _OPEN_NAMES:
        return False
    if name in _HIDDEN_EXACT:
        return True
    return any(name.startswith(prefix) for prefix in _HIDDEN_PREFIXES)


async def dispatch(name: str, payload: Any) -> Any:
    if hidden(name):
        raise refused()
    fn = HANDLERS.get(name)
    if fn is None:
        # >> 「没有这个接口」不能回「这个功能已关闭」 <<
        # 界面一共调 291 个端点，内核只实现了其中一部分。以前这里把两种情况
        # 合并成一句话，结果是：用户点了一个根本没做的按钮，界面说「已关闭」，
        # 他就去设置里找开关 —— 找不到。查这个问题花掉的时间，比实现它多。
        from .engine_api import missing_reason

        raise not_implemented(missing_reason(name))
    result = fn(payload if isinstance(payload, dict) else {})
    if inspect.isawaitable(result):
        result = await result
    return result


def install(app, adapter, bus) -> None:
    runtime.adapter = adapter
    runtime.bus = bus

    @app.post("/api/bot")
    async def post_bot(query: dict, body: dict) -> Response:
        name = str((body or {}).get("endpoint") or "").strip()
        payload = (body or {}).get("payload")
        if not name:
            return Response.json({"ok": False, "error": {"code": "bot/invalid", "message": "缺少 endpoint"}})
        try:
            value = await dispatch(name, payload)
        except BotError as exc:
            return Response.json({"ok": False, "error": {"code": exc.code, "message": exc.message}})
        return Response.json({"ok": True, "value": value})

    from .stream import install_streams
    install_streams(app)

    # 界面插件的清单与静态文件。界面一挂载就要它（ui/src/ui-plugin-loader.js），
    # 少它控制台里会留一条 404 —— 功能不致命，但「界面调、后端没接」正是这次要清掉的东西。
    engine_api.install(app)
