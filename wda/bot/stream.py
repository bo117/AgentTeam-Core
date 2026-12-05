"""团队变化和会话跟随，用 SSE 推给原来的前端。"""

from __future__ import annotations

import asyncio
import json
import uuid

from ..session import get_sessions
from ..webapp import EventStream
from .handlers import _history_frames
from .state import build_state


def _event(name: str, data, event_id: str = "") -> str:
    head = f"id: {event_id}\n" if event_id else ""
    return f"{head}event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def install_streams(app) -> None:
    @app.get("/api/bot/feed")
    async def feed(query: dict):
        async def chunks():
            boot = uuid.uuid4().hex
            seq = 0
            yield _event("hello", {"boot": boot, "revision": 0}, f"{boot}:{seq}")
            last = ""
            while True:
                try:
                    stamp = str(build_state().get("revision"))
                except Exception:  # noqa: BLE001
                    stamp = last
                if stamp != last:
                    last = stamp
                    seq += 1
                    yield _event("revision", {"revision": seq}, f"{boot}:{seq}")
                await asyncio.sleep(1.5)
                yield ": keepalive\n\n"

        return EventStream(chunks())

    @app.get("/api/bot/session")
    async def session_follow(query: dict):
        session_id = ""
        raw = query.get("id") or query.get("sessionId") or []
        if isinstance(raw, list) and raw:
            session_id = str(raw[0])
        elif isinstance(raw, str):
            session_id = raw

        async def chunks():
            if not session_id:
                yield _event("error", {"code": "bot/invalid", "message": "缺少会话 id"})
                yield _event("end", {})
                return
            seen = ""
            while True:
                selected = get_sessions().find(session_id)
                if selected is None:
                    yield _event("error", {"code": "bot/not-found", "message": "没有这个会话"})
                    yield _event("end", {})
                    return
                history = list(selected.history)
                signature = "\n".join(f"{item.get('role')}:{item.get('content')}" for item in history)
                if signature != seen:
                    seen = signature
                    yield _event("frame", _history_frames(selected.key, history, selected.created_at))
                await asyncio.sleep(1.2)
                yield ": keepalive\n\n"

        return EventStream(chunks())
