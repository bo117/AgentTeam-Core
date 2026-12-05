"""统一 JSON 记录契约与原子落盘工具。

所有可持久化的 Agent 对象都至少带有 schema_version、id、type、时间、状态和来源。
这里不绑定某个业务模块，避免会话、知识、任务各自发明一套不可迁移的 JSON。
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1


def new_id(prefix: str = "") -> str:
    value = uuid.uuid4().hex
    return f"{prefix}_{value}" if prefix else value


def now() -> float:
    return time.time()


def make_record(
    record_type: str,
    *,
    record_id: str = "",
    status: str = "open",
    space_id: str = "",
    session_id: str = "",
    source: dict[str, Any] | None = None,
    scope: dict[str, Any] | None = None,
    artifacts: list[Any] | None = None,
    events: list[Any] | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """创建统一顶层记录；业务字段放在同一层，方便旧代码读取。"""
    ts = now()
    item: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "id": record_id or new_id(record_type),
        "type": str(record_type),
        "created_at": ts,
        "updated_at": ts,
        "space_id": str(space_id or ""),
        "session_id": str(session_id or ""),
        "status": str(status or "open"),
        "source": dict(source or {}),
        "scope": dict(scope or {}),
        "artifacts": list(artifacts or []),
        "events": list(events or []),
    }
    item.update(fields)
    return item


def atomic_write_json(path: Path, data: Any, *, indent: int = 2) -> None:
    """以同目录临时文件 + fsync + replace 写 JSON。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=indent, default=str).encode("utf-8")
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def read_json(path: Path, default: Any = None) -> Any:
    """读取 JSON；文件不存在或损坏时返回 default，不把坏索引拖垮主流程。"""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError):
        return default


def normalize_record(data: Any, record_type: str, *, record_id: str = "") -> dict[str, Any]:
    """给旧 JSON 补齐统一字段，保留业务字段。"""
    item = dict(data) if isinstance(data, dict) else {}
    ts = float(item.get("created_at") or now())
    item.setdefault("schema_version", SCHEMA_VERSION)
    item.setdefault("id", record_id or new_id(record_type))
    item.setdefault("type", record_type)
    item.setdefault("created_at", ts)
    item.setdefault("updated_at", ts)
    item.setdefault("space_id", "")
    item.setdefault("session_id", "")
    item.setdefault("status", "open")
    item.setdefault("source", {})
    item.setdefault("scope", {})
    item.setdefault("artifacts", [])
    item.setdefault("events", [])
    return item


__all__ = [
    "SCHEMA_VERSION",
    "atomic_write_json",
    "make_record",
    "new_id",
    "normalize_record",
    "now",
    "read_json",
]
