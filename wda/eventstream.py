"""事件流：一次会话 = 一条只追加的事件日志。

为什么不能再用「消息数组」
--------------------------
现在 `session.py` 的 `history` 是 ``deque(maxlen=24)`` —— 超过 12 轮就从头丢。
这带来三个连锁后果，而且是**结构性的**，不是能靠打补丁修好的：

  1. **回不去**：想重看三天前那次任务怎么跑的，历史早被挤掉了。
  2. **搜不到**：跨会话找「上次那个报错」，没有可搜的东西。
  3. **分不了叉**：想从第 8 步重来一次（改一个决定再往下走），没有「第 8 步」。

DSH 的做法是把会话当**追加日志**：模型看到的每一样东西都记一笔 ——
系统提示、思考、工具调用与结果、上下文注入、子代理往来。
resume / fork / search / 回放 / 自动标题 / 上下文压缩，全部从同一条流上派生。

这里实现的是它的最小可用版：``.jsonl``，一行一个事件，**只追加，从不改写**。

三条必须守住的
--------------
1. **半行不能把整个会话读崩。** 写入过程中断电/被杀，最后一行可能是残的。
   读的时候要跳过它，而不是抛异常让整个会话打不开。
2. **追加不改历史字节。** 这是「可回放」的前提：昨天的记录今天必须一模一样。
3. **fork 是复制前缀，不是引用。** 叉出去的会话独立演进，
   在叉上继续写不能影响原会话 —— 否则「重来一次」就等于「毁掉原来那次」。
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .logging_setup import get_logger

log = get_logger("eventstream")

#: 事件类型。用字符串而不是枚举，方便插件扩展出新的 kind 而不改这里。
KIND_USER = "user"
KIND_ASSISTANT = "assistant"
KIND_THINKING = "thinking"
KIND_TOOL_CALL = "tool_call"
KIND_TOOL_RESULT = "tool_result"
KIND_CONTEXT = "context"      # 上下文注入（压缩摘要、档案、知识片段）
KIND_SUBAGENT = "subagent"
KIND_SYSTEM = "system"
KIND_META = "meta"            # 会话级标记：标题、fork 来源、模式切换

#: 一行最长容忍。超长的工具结果不截断 —— 但读的时候要知道可能很大。
MAX_LINE_BYTES = 8 * 1024 * 1024


@dataclass
class Event:
    seq: int
    at: float
    kind: str
    text: str = ""
    source: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    ref: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "at": round(self.at, 6),
            "kind": self.kind,
            "text": self.text,
            "source": self.source,
            "data": self.data,
            "ref": self.ref,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Event":
        return cls(
            seq=int(raw.get("seq") or 0),
            at=float(raw.get("at") or 0.0),
            kind=str(raw.get("kind") or ""),
            text=str(raw.get("text") or ""),
            source=str(raw.get("source") or ""),
            data=raw.get("data") if isinstance(raw.get("data"), dict) else {},
            ref=str(raw.get("ref") or ""),
        )

    def brief(self, limit: int = 80) -> str:
        body = (self.text or "").replace("\n", " ")
        if len(body) > limit:
            body = body[:limit] + "…"
        return f"#{self.seq} [{self.kind}] {body}"


def _safe_id(value: str) -> str:
    """会话 ID 直接当文件名用，必须过滤掉路径分隔符等危险字符。

    >> 只留字母数字和 ``-`` ``_`` <<
    第一版保留了 ``.``，于是 ``../../etc/passwd`` 变成 ``....etcpasswd`` ——
    路径穿越被挡住了，但 ``..`` 还在，看着仍然像个危险 ID。
    会话 ID 没有任何理由需要点号，直接不允许。
    """
    text = str(value or "").strip()
    keep = "".join(c for c in text if c.isalnum() or c in "-_")
    return keep[:80] or "session"


class EventStream:
    """一个会话的事件日志。

    ``root`` 是存 ``.jsonl`` 的目录；文件名由 ``session_id`` 决定。
    同一个 ``session_id`` 重复构造是安全的：会从文件末尾续上 ``seq``。
    """

    def __init__(self, root: Path | str, session_id: str) -> None:
        self.root = Path(root)
        self.session_id = _safe_id(session_id)
        self.path = self.root / f"{self.session_id}.jsonl"
        self._next_seq: int | None = None

    # ---------------------------------------------------------------- 写

    def append(
        self,
        kind: str,
        text: str = "",
        *,
        source: str = "",
        data: dict[str, Any] | None = None,
        ref: str = "",
        at: float | None = None,
    ) -> Event:
        """追加一条事件。

        >> 用 ``open("a")`` 而不是「读出整个文件改完再写回」 <<
        后者有两个问题：文件一大就慢；两个进程同时写会互相覆盖。
        追加模式下，每条事件最多影响自己那一行。
        """
        seq = self.next_seq()
        event = Event(
            seq=seq,
            at=float(at if at is not None else time.time()),
            kind=str(kind or ""),
            text=str(text or ""),
            source=str(source or ""),
            data=dict(data or {}),
            ref=str(ref or ""),
        )
        line = json.dumps(event.to_dict(), ensure_ascii=False) + "\n"
        self.root.mkdir(parents=True, exist_ok=True)
        self._seal_tail()
        with self.path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)
            fh.flush()
        self._next_seq = seq + 1
        return event

    def _seal_tail(self) -> None:
        """写之前先确保文件以换行结尾。

        >> 漏了这一步会丢掉此后**所有**事件 <<
        进程被杀时最后一行可能没有换行符。下一次 append 会直接粘在那半行后面，
        于是新事件和残行合并成一条坏行 —— 读的时候被跳过，
        表现是「从某一次崩溃之后，这个会话再也记不下任何东西」，
        而且**每次写入都成功**，没有任何报错。
        补一个换行，等于把残行封口，让它在读的时候被单独跳过。
        """
        try:
            if not self.path.exists() or self.path.stat().st_size == 0:
                return
            with self.path.open("rb") as fh:
                fh.seek(-1, 2)
                last = fh.read(1)
            if last != b"\n":
                with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write("\n")
        except OSError as exc:  # noqa: BLE001
            log.warning("封口失败（继续尝试写入）：%s", exc)

    def append_many(self, events: Iterable[tuple[str, str]]) -> int:
        """批量追加 ``(kind, text)``。返回写入条数。"""
        count = 0
        for kind, text in events:
            self.append(kind, text)
            count += 1
        return count

    # ---------------------------------------------------------------- 读

    def _iter_lines(self):
        """逐行读，跳过损坏的行。

        >> 残行必须跳过而不是抛 <<
        进程被杀时最后一行往往是半截 JSON。如果这里抛异常，
        整个会话就再也打不开了 —— 一条坏行毁掉全部历史，是最贵的那种故障。
        """
        if not self.path.exists():
            return
        try:
            with self.path.open("r", encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        obj = json.loads(raw)
                    except json.JSONDecodeError:
                        log.warning("事件流有一行无法解析，已跳过（%s）", self.path.name)
                        continue
                    if isinstance(obj, dict):
                        yield obj
        except OSError as exc:  # noqa: BLE001
            log.warning("读取事件流失败：%s", exc)

    def read(self, *, since_seq: int = 0, kind: str = "", limit: int = 0) -> list[Event]:
        out: list[Event] = []
        for raw in self._iter_lines():
            ev = Event.from_dict(raw)
            if ev.seq <= since_seq:
                continue
            if kind and ev.kind != kind:
                continue
            out.append(ev)
            if limit and len(out) >= limit:
                break
        return out

    def clear(self) -> int:
        """Remove this session's event stream and its own truncation backups."""
        removed = 0
        for path in (self.path, *self.root.glob(f"{self.session_id}.jsonl.bak-*")):
            try:
                if path.is_file():
                    path.unlink()
                    removed += 1
            except OSError as exc:
                log.warning("清理会话事件流失败（%s）：%s", path.name, exc, exc_info=True)
                raise
        self._next_seq = 1
        return removed

    def count(self) -> int:
        return sum(1 for _ in self._iter_lines())

    def tail(self, n: int = 10) -> list[Event]:
        events = self.read()
        return events[-n:] if n > 0 else []

    def next_seq(self) -> int:
        """下一个序号。首次调用时从文件里推出来。

        >> 坏行也要占一个号 <<
        进程被杀时最后一行可能是半截 JSON。它读不出来，但**它曾经占用过一个序号**。
        如果只按「能解析的最大 seq + 1」算，新事件会顶掉那个号 ——
        同一份日志里出现两个 #6，回放时就分不清谁是谁。
        所以这里把不可解析的行也算进去，宁可跳号，不许撞号。
        """
        if self._next_seq is not None:
            return self._next_seq
        last = 0
        broken = 0
        if self.path.exists():
            try:
                with self.path.open("r", encoding="utf-8", errors="replace") as fh:
                    for raw in fh:
                        raw = raw.strip()
                        if not raw:
                            continue
                        try:
                            obj = json.loads(raw)
                            last = max(last, int(obj.get("seq") or 0))
                        except (json.JSONDecodeError, TypeError, ValueError):
                            broken += 1
            except OSError:
                pass
        self._next_seq = last + 1 + broken
        return self._next_seq

    # ---------------------------------------------------------------- 查

    def search(
        self,
        query: str,
        *,
        kind: str = "",
        limit: int = 50,
        case_sensitive: bool = False,
    ) -> list[Event]:
        """在文本里搜。空查询返回空 —— 别把整条流当结果倒出来。"""
        needle = str(query or "")
        if not needle:
            return []
        if not case_sensitive:
            needle = needle.lower()
        hits: list[Event] = []
        for raw in self._iter_lines():
            ev = Event.from_dict(raw)
            if kind and ev.kind != kind:
                continue
            hay = ev.text if case_sensitive else ev.text.lower()
            if needle in hay:
                hits.append(ev)
                if len(hits) >= limit:
                    break
        return hits

    def context_window(self, max_chars: int) -> list[Event]:
        """从尾部往前取，凑够 max_chars。

        给「压缩」用：日志是全的，但喂给模型的只能是一段。
        **砍的是窗口，不是日志** —— 这就是它和 deque(maxlen) 的根本差别。
        """
        events = self.read()
        picked: list[Event] = []
        used = 0
        for ev in reversed(events):
            cost = len(ev.text) + 40
            if picked and used + cost > max_chars:
                break
            picked.append(ev)
            used += cost
        picked.reverse()
        return picked

    # ---------------------------------------------------------------- 叉

    def fork(self, new_session_id: str, *, upto_seq: int = 0) -> "EventStream":
        """复制到 ``upto_seq``（含）为止的事件，生成一个新会话。

        >> 复制而不是引用 <<
        引用式的 fork 会让「在叉上继续写」污染原会话 ——
        而用户要的是「从这一步重来」，不是「毁掉原来那次」。
        """
        child = EventStream(self.root, new_session_id)
        if child.path.exists() and child.path.stat().st_size > 0:
            raise ValueError(f"目标会话已存在且非空：{child.session_id}")
        cutoff = int(upto_seq or 0)
        copied = 0
        for ev in self.read():
            if cutoff and ev.seq > cutoff:
                break
            child.append(ev.kind, ev.text, source=ev.source, data=ev.data,
                         ref=ev.ref, at=ev.at)
            copied += 1
        child.append(
            KIND_META,
            f"从会话 {self.session_id} 的第 {cutoff or copied} 条分叉而来",
            source="system",
            data={"forked_from": self.session_id, "upto_seq": cutoff or copied},
        )
        return child

    def truncate_after(self, seq: int, *, backup: bool = True) -> int:
        """删掉 ``seq`` 之后的事件（用于「从这里重来」）。

        这是**唯一**会改动已有字节的操作，所以默认先备份。
        正常演进不需要它 —— resume / fork / 回放都只用追加。
        """
        events = [e for e in self.read() if e.seq <= int(seq)]
        if backup and self.path.exists():
            stamp = time.strftime("%Y%m%d_%H%M%S")
            self.path.with_suffix(f".jsonl.bak-{stamp}").write_bytes(self.path.read_bytes())
        self.root.mkdir(parents=True, exist_ok=True)
        with self.path.open("w", encoding="utf-8", newline="\n") as fh:
            for ev in events:
                fh.write(json.dumps(ev.to_dict(), ensure_ascii=False) + "\n")
        self._next_seq = None
        return len(events)

    # ---------------------------------------------------------------- 观测

    def stats(self) -> dict[str, Any]:
        events = self.read()
        by_kind: dict[str, int] = {}
        for ev in events:
            by_kind[ev.kind] = by_kind.get(ev.kind, 0) + 1
        size = self.path.stat().st_size if self.path.exists() else 0
        return {
            "session_id": self.session_id,
            "path": str(self.path),
            "events": len(events),
            "bytes": size,
            "by_kind": by_kind,
            "first_at": events[0].at if events else 0.0,
            "last_at": events[-1].at if events else 0.0,
            "next_seq": self.next_seq(),
        }

    def digest(self, limit: int = 30) -> str:
        """给人看的摘要：最近若干条，一行一条。"""
        lines = []
        for ev in self.tail(limit):
            stamp = time.strftime("%m-%d %H:%M", time.localtime(ev.at))
            lines.append(f"{stamp} {ev.brief()}")
        return "\n".join(lines)

    def fingerprint(self, *, upto_bytes: int = 0) -> str:
        """内容指纹。用于断言「追加不改历史字节」。"""
        if not self.path.exists():
            return ""
        data = self.path.read_bytes()
        if upto_bytes:
            data = data[:upto_bytes]
        return hashlib.sha256(data).hexdigest()[:16]


def list_streams(root: Path | str) -> list[dict[str, Any]]:
    """列出目录下所有会话流（按最近写入时间倒序）。"""
    base = Path(root)
    if not base.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for path in base.glob("*.jsonl"):
        try:
            stat = path.stat()
        except OSError:
            continue
        rows.append({
            "session_id": path.stem,
            "path": str(path),
            "bytes": stat.st_size,
            "mtime": stat.st_mtime,
        })
    rows.sort(key=lambda r: -r["mtime"])
    return rows


__all__ = [
    "Event",
    "EventStream",
    "KIND_ASSISTANT",
    "KIND_CONTEXT",
    "KIND_META",
    "KIND_SUBAGENT",
    "KIND_SYSTEM",
    "KIND_THINKING",
    "KIND_TOOL_CALL",
    "KIND_TOOL_RESULT",
    "KIND_USER",
    "list_streams",
]
