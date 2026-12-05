"""会话状态：短期对话历史 + 模式粘性 + 工作上下文。

三个概念别混：
- **短期历史**（这里）：最近几条对话，用于让模型接得上话。进程内存储，重启即失。
- **长期记忆**（memory.store）：跨会话的事实与偏好，落盘。
- **安全挂起**（security）：待确认的高危动作，独立状态机，在路由之前拦截。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import jsoncache

from .contracts import SCHEMA_VERSION, atomic_write_json, new_id

from .logging_setup import get_logger
from .schemas import Mode

log = get_logger("session")

#: 短期历史保留的轮数（一轮 = 一问一答）
HISTORY_TURNS = 12
#: 模式粘性时长（秒）。刚做完 Excel，接着说「再加一列」应该还留在办公模式。
MODE_STICKY_SECONDS = 600


@dataclass
class SessionState:
    key: str
    #: 稳定的正式会话 ID。旧数据没有时由 key 派生，避免升级后出现重复会话。
    session_id: str = ""
    title: str = ""
    owner_uid: str = ""
    space_id: str = "default"
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    status: str = "open"
    pinned: bool = False
    favorite: bool = False
    archived: bool = False
    shared: bool = False
    shared_token: str = ""
    directory_snapshot: list[dict[str, Any]] = field(default_factory=list)
    references: list[dict[str, Any]] = field(default_factory=list)
    knowledge_scope: dict[str, Any] = field(default_factory=dict)
    task_ids: list[str] = field(default_factory=list)
    trace_ids: list[str] = field(default_factory=list)
    history: deque[dict[str, str]] = field(default_factory=lambda: deque(maxlen=HISTORY_TURNS * 2))
    mode: Mode = Mode.CHAT
    mode_since: float = field(default_factory=time.time)
    last_active: float = field(default_factory=time.time)
    #: 最近一次办公任务涉及的文件，支持「再改一下那个表」这类省略指代
    last_files: list[str] = field(default_factory=list)
    #: 本轮对话里用户提到的当前文件
    context_file: str = ""
    turns: int = 0
    #: 首响耗时统计（毫秒）
    latencies: deque[float] = field(default_factory=lambda: deque(maxlen=50))
    #: 上下文压缩过几次。给 UI 显示，也让用户知道「它记性被整理过」
    compactions: int = 0
    #: 本次会话累计消耗的 token（含输入输出）
    tokens_used: int = 0
    #: 当前会话绑定的数字员工。服务端持久化，避免页面刷新/重连后
    #: 只恢复模式却丢掉岗位权限，进而静默降级成普通全权限对话。
    employee_id: str = ""

    def __post_init__(self) -> None:
        if not self.session_id:
            # 旧 key 仍作为兼容别名，但正式 ID 不再依赖用户/通道文本。
            self.session_id = "session_" + uuid.uuid5(uuid.NAMESPACE_URL, self.key).hex
        self.key = str(self.key or self.session_id)
        self.space_id = str(self.space_id or "default")
        self.status = str(self.status or "open")
        self.created_at = float(self.created_at or time.time())
        self.updated_at = float(self.updated_at or self.created_at)

    def set_title(self, title: str) -> None:
        value = str(title or "").strip().replace("\\n", " ")
        if value:
            self.title = value[:120]
        self.updated_at = time.time()

    def inferred_title(self) -> str:
        if self.title.strip():
            return self.title.strip()
        for message in self.history:
            if isinstance(message, dict) and message.get("role") == "user":
                text = str(message.get("content") or "").strip().replace("\\n", " ")
                if text:
                    return text[:117] + "…" if len(text) > 120 else text
        return "新会话"

    def touch(self) -> None:
        self.last_active = time.time()
        self.updated_at = self.last_active

    def to_record(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "id": self.session_id,
            "type": "conversation",
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "space_id": self.space_id,
            "session_id": self.session_id,
            "status": self.status,
            "source": {"channel": self.key.split(":", 1)[0] if ":" in self.key else "local"},
            "scope": {"owner_uid": self.owner_uid, "knowledge": self.knowledge_scope},
            "artifacts": list(self.last_files),
            "events": list(self.trace_ids),
            "key": self.key,
            "title": self.inferred_title(),
            "owner_uid": self.owner_uid,
            "pinned": self.pinned,
            "favorite": self.favorite,
            "archived": self.archived,
            "shared": self.shared,
            "shared_token": self.shared_token,
            "directory_snapshot": list(self.directory_snapshot),
            "references": list(self.references),
            "knowledge_scope": dict(self.knowledge_scope),
            "task_ids": list(self.task_ids),
            "trace_ids": list(self.trace_ids),
            "mode": self.mode.value,
            "turns": self.turns,
            "history": list(self.history),
            "last_files": list(self.last_files),
            "context_file": self.context_file,
            "compactions": self.compactions,
            "tokens_used": self.tokens_used,
            "employee_id": self.employee_id,
        }

    # ------------------------------------------------------ 历史维护

    def add_user(self, text: str) -> None:
        """记一条用户消息。

        >> 尾部去重<<
        原来是无条件 append。而调用点有多处（`_handle` 入口先记一次，
        各分支处理完再记一次），重复记会让上下文里出现
        **同一条用户消息出现两遍** —— 模型会以为用户重复强调，
        而用户看到的历史也多一行。
        #
        只看**尾部一条**：太早的重复可能是用户真的又说了一遍
        （「再说一次」），那种要留着。
        """
        if not text:
            return
        if self.history:
            last = self.history[-1]
            if (isinstance(last, dict) and last.get("role") == "user"
                    and last.get("content") == text):
                return
        self.history.append({"role": "user", "content": text})

    def add_assistant(self, text: str) -> None:
        if text:
            # 太长的回复（比如文件清单）截断后再入历史，避免撑爆 context
            self.history.append({"role": "assistant", "content": text[:1500]})

    def messages(self, system: str, extra: list[dict] | None = None) -> list[dict]:
        msgs: list[dict] = [{"role": "system", "content": system}]
        if extra:
            msgs.extend(extra)
        msgs.extend(self.history)
        return msgs

    # ------------------------------------------------------ 模式

    def switch_mode(self, mode: Mode) -> bool:
        """返回是否真的切换了。粘性期内同模式不算切换。"""
        if mode == self.mode:
            return False
        self.mode = mode
        self.mode_since = time.time()
        return True

    def effective_mode(self, routed: Mode) -> Mode:
        """路由结果 + 粘性修正。

        情感陪伴**不粘**——用户难过完，下一句可能就是「帮我改个表」，
        不能因为上一句在陪聊就把他扣在陪伴模式里。
        """
        if routed in (Mode.CONFIRM, Mode.COMMAND, Mode.OFFICE, Mode.SYSTEM):
            return routed
        sticky = (time.time() - self.mode_since) < MODE_STICKY_SECONDS
        if sticky and self.mode in (Mode.OFFICE, Mode.SYSTEM) and routed == Mode.CHAT:
            # 模糊的追问句留在原模式，例如「再加一列」「换成饼图」
            return self.mode
        return routed

    # ------------------------------------------------------ 统计

    def record_latency(self, ms: float) -> None:
        self.latencies.append(ms)
        self.turns += 1
        self.touch()

    def latency_p95(self) -> float:
        if not self.latencies:
            return 0.0
        s = sorted(self.latencies)
        idx = min(len(s) - 1, int(len(s) * 0.95))
        return s[idx]

    def clear_history(self) -> int:
        n = len(self.history)
        self.history.clear()
        self.updated_at = time.time()
        return n


class SessionManager:
    def __init__(self, idle_ttl: float = 3600 * 6) -> None:
        self._sessions: dict[str, SessionState] = {}
        self.idle_ttl = idle_ttl

    def get(self, key: str) -> SessionState:
        st = self._sessions.get(key)
        if st is None:
            st = _load_persisted(key)
            self._sessions[key] = st
        st.touch()
        return st

    def create(self, owner_uid: str = "me", *, space_id: str = "default", title: str = "") -> SessionState:
        """创建正式会话；key 仍保留通道兼容格式，前端使用 session_id。"""
        session_id = new_id("session")
        key = f"local:{session_id}"
        st = SessionState(key=key, session_id=session_id, owner_uid=str(owner_uid or "me"), space_id=space_id)
        st.set_title(title)
        self._sessions[key] = st
        self.save(key)
        return st

    def find(self, session_id: str, *, owner_uid: str = "") -> SessionState | None:
        needle = str(session_id or "").strip()
        if not needle:
            return None
        for st in self.all().values():
            if needle not in {st.key, st.session_id}:
                continue
            if owner_uid and st.owner_uid and st.owner_uid != owner_uid:
                continue
            return st
        return None

    def list_for(self, owner_uid: str = "", *, include_archived: bool = False) -> list[SessionState]:
        rows = []
        for st in self.all().values():
            if owner_uid and st.owner_uid and st.owner_uid != owner_uid:
                continue
            if st.archived and not include_archived:
                continue
            rows.append(st)
        rows.sort(key=lambda item: (not item.pinned, not item.favorite, -item.last_active))
        return rows

    def drop(self, key: str) -> None:
        self._sessions.pop(key, None)
        _clear_persisted(key)

    def delete(self, session_id: str, *, owner_uid: str = "") -> bool:
        st = self.find(session_id, owner_uid=owner_uid)
        if st is None:
            return False
        self.drop(st.key)
        return True

    def update_meta(self, session_id: str, *, owner_uid: str = "", **changes: Any) -> SessionState | None:
        st = self.find(session_id, owner_uid=owner_uid)
        if st is None:
            return None
        allowed = {"title", "space_id", "pinned", "favorite", "archived", "shared", "shared_token", "knowledge_scope"}
        for key, value in changes.items():
            if key not in allowed:
                continue
            if key == "title":
                st.set_title(str(value or ""))
            elif key == "space_id":
                st.space_id = str(value or "default")
            elif key == "knowledge_scope":
                st.knowledge_scope = dict(value or {}) if isinstance(value, dict) else {}
            else:
                setattr(st, key, bool(value) if key not in {"shared_token"} else str(value or ""))
        st.touch()
        self.save(st.key)
        return st

    def gc(self) -> int:
        current = time.time()
        stale = [k for k, v in self._sessions.items() if current - v.last_active > self.idle_ttl]
        for k in stale:
            self._sessions.pop(k, None)
        if stale:
            log.debug("回收 %d 个闲置会话", len(stale))
        return len(stale)

    def all(self) -> dict[str, SessionState]:
        # 把磁盘上有、内存里没有的会话也列出来（重启后右栏不空白）
        for key in _persisted_keys():
            if key not in self._sessions:
                self._sessions[key] = _load_persisted(key)
        return dict(self._sessions)

    # ------------------------------------------------------ 落盘

    def save(self, key: str, *, strict: bool = False) -> None:
        """把一个会话写盘（统一 JSON 契约 + 原子替换）。"""
        st = self._sessions.get(key)
        if st is None:
            return
        try:
            st.updated_at = time.time()
            atomic_write_json(_persist_path(key), st.to_record())
        except Exception as exc:  # noqa: BLE001
            if strict:
                raise
            log.warning("会话落盘失败（不影响对话）：%s", exc)

    def checkpoint(self) -> None:
        for key in tuple(self._sessions):
            self.save(key, strict=True)

_manager: SessionManager | None = None


def get_sessions() -> SessionManager:
    global _manager
    if _manager is None:
        _manager = SessionManager()
    return _manager


# ---------------------------------------------------------------- 落盘
# >> 为什么现在才加（2026-10-16）<<
# 之前的设计是「短期历史，进程内存储，重启即失」，靠 memory.store 补长期。
# 用户实测反馈「听不到人说话」：窗口一关一开，刚才交代的事全没了，
# 每次都从零开始 —— 对单用户桌面工具来说，这就是失忆，不是「短记忆」。
# 折中：历史轮数上限不变（HISTORY_TURNS），落盘的也只是这份短期历史 +
# 模式粘性 + 最近文件，重启后接得上话；长期记忆仍归 memory.store。

def _persist_dir() -> Path:
    from .config import DATA_DIR
    return DATA_DIR / "会话"

def _persist_path(key: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", key)
    return _persist_dir() / f"{safe}.json"

def _persisted_keys() -> list[str]:
    """盘上有哪些会话键。文件名是净化过的（冒号→下划线），
    真键存在 JSON 里 —— 读文件拿，别拿文件名当键。"""
    try:
        d = _persist_dir()
        if not d.is_dir():
            return []
        out: list[str] = []
        for p in d.glob("*.json"):
            # 这里只需要文件里的 key，但以前是「每个文件都完整解析一遍」。
            # 25 个会话 = 25 次读盘 + 25 次解析，而这时刻都在被团队状态轮询。
            data = jsoncache.load(p, None)
            out.append(str((data or {}).get("key") or p.stem) if isinstance(data, dict) else p.stem)
        return out
    except Exception:  # noqa: BLE001
        return []

def _load_persisted(key: str) -> SessionState:
    """从盘上恢复；兼容 schema 2 旧会话。"""
    st = SessionState(key=key)
    try:
        path = _persist_path(key)
        if not path.is_file():
            return st
        data = jsoncache.load(path, None)
        if not isinstance(data, dict):
            return st
        st.session_id = str(data.get("session_id") or data.get("id") or st.session_id)
        st.title = str(data.get("title") or "")[:120]
        st.owner_uid = str(data.get("owner_uid") or (data.get("scope") or {}).get("owner_uid") or "")
        if not st.owner_uid and ":" in key:
            st.owner_uid = key.split(":", 1)[1]
        st.space_id = str(data.get("space_id") or "default")
        st.created_at = float(data.get("created_at") or st.created_at)
        st.updated_at = float(data.get("updated_at") or st.updated_at)
        st.status = str(data.get("status") or "open")
        st.pinned = bool(data.get("pinned", False))
        st.favorite = bool(data.get("favorite", False))
        st.archived = bool(data.get("archived", False))
        st.shared = bool(data.get("shared", False))
        st.shared_token = str(data.get("shared_token") or "")
        st.directory_snapshot = list(data.get("directory_snapshot") or [])[:200]
        st.references = list(data.get("references") or [])[:200]
        scope = data.get("knowledge_scope")
        st.knowledge_scope = dict(scope) if isinstance(scope, dict) else {}
        st.task_ids = [str(x) for x in (data.get("task_ids") or [])][:200]
        st.trace_ids = [str(x) for x in (data.get("trace_ids") or [])][:200]
        for m in (data.get("history") or [])[-HISTORY_TURNS * 2:]:
            if isinstance(m, dict) and m.get("role") in ("user", "assistant"):
                st.history.append({"role": m["role"], "content": str(m.get("content") or "")})
        st.last_files = [str(x) for x in (data.get("last_files") or [])][:20]
        st.context_file = str(data.get("context_file") or "")
        st.employee_id = str(data.get("employee_id") or "").strip()
        try:
            st.mode = Mode(str(data.get("mode") or "chat"))
        except ValueError:
            pass
        st.mode_since = float(data.get("mode_since") or st.mode_since)
        st.last_active = float(data.get("last_active") or st.last_active)
        st.compactions = int(data.get("compactions") or 0)
        st.tokens_used = int(data.get("tokens_used") or 0)
        st.turns = int(data.get("turns") or 0)
    except Exception as exc:  # noqa: BLE001
        log.debug("会话恢复失败（当新会话用）：%s", exc)
    return st

def _clear_persisted(key: str) -> None:
    """「重来」语义 = 盘上也清掉，否则重启又回来了。"""
    try:
        _persist_path(key).unlink(missing_ok=True)
    except Exception as exc:  # noqa: BLE001
        log.debug("清会话文件失败：%s", exc)
