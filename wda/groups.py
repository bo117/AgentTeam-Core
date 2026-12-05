"""群聊房间。

这里只记房间和消息。带 @ 的派活不在这个文件里做，
调用方把那句话交给现有主管链路，审阅后的回复再吸回房间。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
from threading import RLock
from typing import Any

from . import jsoncache

from .config import DATA_DIR

DIR = DATA_DIR / "群聊"
_LOCK = RLock()
_SAFE = re.compile(r"[^0-9A-Za-z_-]")


def _room_id(value: str = "") -> str:
    raw = _SAFE.sub("", str(value or ""))[:40]
    return raw or f"room-{uuid.uuid4().hex[:10]}"


def _path(room_id: str) -> Path:
    return DIR / f"{_room_id(room_id)}.json"


def _read(path: Path) -> dict[str, Any] | None:
    data = jsoncache.load(path, None)
    return data if isinstance(data, dict) and data.get("id") else None


def _write(room: dict[str, Any]) -> dict[str, Any]:
    DIR.mkdir(parents=True, exist_ok=True)
    path = _path(str(room["id"]))
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(room, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return room


def list_rooms() -> list[dict[str, Any]]:
    if not DIR.is_dir():
        return []
    items = []
    for path in DIR.glob("*.json"):
        room = _read(path)
        if room is not None:
            items.append(room)
    items.sort(key=lambda item: float(item.get("updated_at") or item.get("created_at") or 0), reverse=True)
    return items


def get_room(room_id: str) -> dict[str, Any] | None:
    return _read(_path(room_id))


def create_room(name: str, members: list[str] | None = None) -> dict[str, Any]:
    title = str(name or "").strip()[:80] or "群聊"
    people = []
    for item in members or []:
        text = str(item or "").strip()
        if text and text not in people:
            people.append(text[:80])
    if "chief" not in people:
        people.insert(0, "chief")
    now = time.time()
    room = {
        "id": _room_id(),
        "name": title,
        "members": people[:24],
        "session_key": "",
        "messages": [],
        "reply_count": 0,
        "created_at": now,
        "updated_at": now,
    }
    with _LOCK:
        return _write(room)


def update_room(room_id: str, *, name: str | None = None, members: list[str] | None = None) -> dict[str, Any] | None:
    """改群名或成员。不写消息。"""
    with _LOCK:
        room = get_room(room_id)
        if room is None:
            return None
        if name is not None:
            title = str(name).strip()[:80]
            if title:
                room["name"] = title
        if members is not None:
            people = []
            for item in members:
                text = str(item or "").strip()
                if text and text not in people:
                    people.append(text[:80])
            if "chief" not in people:
                people.insert(0, "chief")
            room["members"] = people[:24]
        room["updated_at"] = time.time()
        return _write(room)


def delete_room(room_id: str) -> bool:
    path = _path(room_id)
    with _LOCK:
        if not path.is_file():
            return False
        path.unlink()
        return True


def add_message(room_id: str, *, role: str, who: str, text: str) -> dict[str, Any] | None:
    with _LOCK:
        room = get_room(room_id)
        if room is None:
            return None
        room.setdefault("messages", []).append({
            "id": uuid.uuid4().hex[:12],
            "role": role,
            "who": str(who or "")[:80],
            "text": str(text or "")[:8000],
            "at": time.time(),
        })
        room["messages"] = room["messages"][-200:]
        room["updated_at"] = time.time()
        return _write(room)


def bind_session(room_id: str, session_key: str) -> dict[str, Any] | None:
    with _LOCK:
        room = get_room(room_id)
        if room is None:
            return None
        room["session_key"] = str(session_key or "")
        room["updated_at"] = time.time()
        return _write(room)


def absorb_replies(room_id: str, history: list[Any]) -> dict[str, Any] | None:
    """把这条会话里新出现的主管回复抄进房间。用户原话仍以房间记录为准。"""
    assistants = [
        item for item in history
        if isinstance(item, dict) and item.get("role") == "assistant"
    ]
    with _LOCK:
        room = get_room(room_id)
        if room is None:
            return None
        seen = int(room.get("reply_count") or 0)
        if seen > len(assistants):
            seen = len(assistants)
        for item in assistants[seen:]:
            room.setdefault("messages", []).append({
                "id": uuid.uuid4().hex[:12],
                "role": "assistant",
                "who": "Chief",
                "text": str(item.get("content") or "")[:8000],
                "at": time.time(),
            })
        room["messages"] = room.get("messages", [])[-200:]
        room["reply_count"] = len(assistants)
        room["updated_at"] = time.time()
        return _write(room)


def mentioned(text: str, employees: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 @名字 或 @id 找出被点名的员工。Chief 不是员工。"""
    body = str(text or "")
    found = []
    seen = set()
    for item in employees:
        eid = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip()
        if not eid or eid in seen:
            continue
        tokens = [f"@{name}"] if name else []
        tokens.append(f"@{eid}")
        if any(token and token in body for token in tokens):
            seen.add(eid)
            found.append(item)
    return found
