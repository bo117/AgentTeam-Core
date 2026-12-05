"""可追溯（Trace）—— 只追加的事件流。

为什么单独一个模块
------------------
项目里已经有过程事件（``thinking`` / ``tool_start`` / ``tool_end``），
但它们只往**界面**推，不落盘、不能回放。所以：

- 出问题只能翻日志文件，而日志是给人读的散文，不是结构化数据
- 「上一轮它到底看到了什么」答不出来
- **看不到执行过程就不敢让它跑** —— 这是用户明确提过的（2026-10-14）

所以这里做的是**落盘 + 可回放**：模型看到的一切，
按顺序追加成一个文件，事后能原样复现。

只追加，不改写
--------------
可改写的日志只能看当下，出事复原不出来。
只追加的日志能回放 —— 那才是调试模型行为真正要的东西。

隐私
----
事件里有用户说过的话。**默认落本机，不出网。**
这点在``文档/隐私.md`` 里写着，改这里要同步改那份文档。
"""

from __future__ import annotations

import json
import re
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .schemas import OutboundMessage

from .config import DATA_DIR
from .logging_setup import get_logger

log = get_logger("trace")

#: 一天一个文件。太大会难翻，而调试通常看的是最近几天。
DIR = DATA_DIR / "日志" / "轨迹"

#: 单条事件的最大长度。
#: 不截断的话，一条粘贴的长文本能把文件撑爆；
#: 但截得太狠，「它当时到底看到了什么」就答不出来了。
#: 4000 字 ≈ 一个中等长度的文件内容，够判断了。
MAX_TEXT = 4000


class TraceRecorder:
    """只追加的事件流；跨线程和并发协程共享同一把写锁。"""

    _locks: dict[str, threading.RLock] = {}
    _locks_guard = threading.Lock()

    def __init__(self, day: str | None = None) -> None:
        d = day or time.strftime("%Y-%m-%d")
        self.day = d
        self.path = DIR / f"{d}.jsonl"
        with self._locks_guard:
            self._lock = self._locks.setdefault(str(self.path), threading.RLock())
        with self._lock:
            self._seq = self._last_seq()
        self._ok = True

    def _last_seq(self) -> int:
        """接上次的序号。**跨进程重启不重置** ——
        否则同一个文件里会出现两段 seq=1，回放时顺序就乱了。"""
        if not self.path.is_file():
            return 0
        last = 0
        try:
            with self.path.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        # 断电/强杀可能留半行。**跳过，不要因此整个文件读不了**
                        continue
                    s = ev.get("seq")
                    if isinstance(s, int) and s > last:
                        last = s
        except OSError as exc:
            log.warning("读历史轨迹失败，序号从0 开始：%s", exc)
        return last

    # ------------------------------------------------------------ 写

    def append(self, event: dict[str, Any]) -> dict[str, Any]:
        """追加一条。**返回补全后的事件**（带 seq 和 ts）。

        写盘失败**不抛** ——
        追踪是加分项，不是业务逻辑。
        但必须记日志，而且要在返回值里标记失败，
        让「这轮没记上」这件事有地方能看到。
        """
        with self._lock:
            self._seq += 1
            ev = {"seq": self._seq,
                  "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                  **event}
            # 长文本截断
            for k in ("text", "summary", "reason", "detail"):
                v = ev.get(k)
                if isinstance(v, str) and len(v) > MAX_TEXT:
                    ev[k] = v[:MAX_TEXT] + f"…（截断，共{len(v)} 字）"
            try:
                DIR.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(ev, ensure_ascii=False) + "\n")
            except OSError as exc:
                self._ok = False
                #>> 不抛，但一定要说<<
                # 这正是本项目最在意的那类：静默失败。
                # 「追踪断了」看起来不影响功能，但出问题时你就少了一只手。
                log.warning("轨迹写入失败（本条没记上）：%s", exc, exc_info=True)
                ev["_write_failed"] = True
            return ev

    # ------------------------------------------------------------ 读

    def read(self, *, kind: str = "", session: str = "",
             since: int = 0, limit: int = 0) -> list[dict[str, Any]]:
        """读事件。**按来源过滤** —— DSH 那个 Trajectory 视图就是这么用的。

        ``kind``    只看某类（thinking / tool_start / tool_call / reply…）
        ``session`` 只看某个会话
        ``since``   只看 seq 大于它的
        """
        out: list[dict[str, Any]] = []
        if not self.path.is_file():
            return out
        try:
            with self.path.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue          # 半行，跳过
                    if not isinstance(ev, dict):
                        continue
                    if kind and ev.get("kind") != kind:
                        continue
                    if session and ev.get("session") != session:
                        continue
                    s = ev.get("seq")
                    if isinstance(s, int) and s <= since:
                        continue
                    out.append(ev)
        except OSError as exc:
            log.warning("读轨迹失败：%s", exc)
        if limit and len(out) > limit:
            out = out[-limit:]      # 取最近 N 条
        return out

    def clear_session(self, session: str) -> int:
        """Remove this session's records from every daily trace file."""
        target = str(session or "").strip()
        if not target or not DIR.is_dir():
            return 0
        removed_total = 0
        for path in sorted(DIR.glob("????-??-??.jsonl")):
            recorder = self if path == self.path else TraceRecorder(path.stem)
            with recorder._lock:
                kept: list[str] = []
                kept_events: list[dict[str, Any]] = []
                removed = 0
                temporary: Path | None = None
                try:
                    with path.open("r", encoding="utf-8") as stream:
                        for line in stream:
                            raw = line.rstrip("\r\n")
                            if not raw:
                                continue
                            try:
                                event = json.loads(raw)
                            except (TypeError, ValueError):
                                kept.append(raw)
                                continue
                            if isinstance(event, dict) and event.get("session") == target:
                                removed += 1
                                continue
                            kept.append(raw)
                            if isinstance(event, dict):
                                kept_events.append(event)
                    if removed:
                        temporary = path.with_name(
                            f".{path.name}.{threading.get_ident()}.tmp"
                        )
                        with temporary.open("w", encoding="utf-8", newline="\n") as stream:
                            for line in kept:
                                stream.write(line + "\n")
                            stream.flush()
                        temporary.replace(path)
                        recorder._seq = max((
                            int(event.get("seq", 0))
                            for event in kept_events
                            if isinstance(event.get("seq"), int)
                        ), default=0)
                        removed_total += removed
                except OSError as exc:
                    log.error("清理会话轨迹失败（session=%s）：%s", target, exc, exc_info=True)
                    raise
                finally:
                    if temporary is not None and temporary.exists():
                        temporary.unlink(missing_ok=True)
        return removed_total

    def read_task(self, task_id: str, limit: int = 0) -> list[dict[str, Any]]:
        """按任务号取一条执行链的事件，含它派生出的子任务。

        看板上点一条任务、想追到「当时到底怎么跑的」，靠的就是它。
        只按字符串完全相等匹配 —— 不做前缀匹配：
        ``subtask:ab`` 会误伤 ``subtask:abc``，那等于把别人的记录混进来。
        """
        tid = str(task_id or "").strip()
        if not tid:
            return []
        out = [
            ev for ev in self.read()
            if str(ev.get("task_id") or "") == tid
            or str(ev.get("parent_task_id") or "") == tid
        ]
        if limit and len(out) > limit:
            out = out[-limit:]
        return out

    def replay(self, session: str = "") -> str:
        """把一轮对话还原成可读的文本。

        这是「回放」的真正用途 ——
        **出问题时要能原样看到「模型当时看到了什么」**，
        而不是自己脑补。
        """
        lines = []
        for ev in self.read(session=session):
            k = ev.get("kind", "?")
            t = ev.get("text") or ev.get("summary") or ev.get("detail") or ""
            if not t and ev.get("question"):
                t = f"问：{ev['question']}"
            if not t:
                t = json.dumps({x: y for x, y in ev.items()
                                if x not in ("seq", "ts", "kind")},
                               ensure_ascii=False)[:200]
            lines.append(f"{ev.get('seq', '?'):>4} {ev.get('ts', '')[11:]} "
                         f"[{k}] {t}")
        return "\n".join(lines)

    def stats(self) -> dict[str, Any]:
        evs = self.read()
        by_kind: dict[str, int] = {}
        for e in evs:
            k = e.get("kind", "?")
            by_kind[k] = by_kind.get(k, 0) + 1
        return {
            "day": self.day,
            "path": str(self.path),
            "total": len(evs),
            "by_kind": by_kind,
            "write_ok": self._ok,
        }


_RECORDER: TraceRecorder | None = None


@dataclass
class ExecutionReceipt:
    """同一轮主对话的轻量执行记录；并行员工继承同一个上下文。"""

    session: str
    turn_id: str
    started: float = field(default_factory=time.perf_counter)
    calls: list[dict[str, Any]] = field(default_factory=list)
    pending: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    checks: list[dict[str, Any]] = field(default_factory=list)
    write_failed: bool = False
    workflow_reply: OutboundMessage | None = None
    turn_reply: OutboundMessage | None = None

    def review(self, batch: str, board: str, attempt: int, passed: bool, source: str) -> None:
        row = {'batch': batch, 'board': board, 'attempt': attempt, 'passed': passed, 'source': source}
        self.checks.append(row)
        self.persist('execution_review', **row)

    def persist(self, kind: str, **fields: Any) -> None:
        item = record(kind, session=self.session, turn_id=self.turn_id, **fields)
        self.write_failed |= bool(item.get('_write_failed') or 'seq' not in item)

    def observe(self, ev: dict[str, Any]) -> None:
        kind = ev.get('kind')
        if kind not in ('tool_start', 'tool_end'):
            return
        ident = str(ev.get('id') or '')[:160]
        task = str(ev.get('task_id') or '')[:160]
        key = (task, ident)
        if kind == 'tool_start':
            raw = str(ev.get('name') or '')
            safe_name = raw if re.fullmatch(r'[a-zA-Z0-9_.-]{1,120}', raw) and not re.match(r'(?i)(sk[-_]|ghp_|xox[bp]-|eyJ)', raw) else 'unknown_tool'
            row = {'call_no': len(self.calls) + 1, 'call_id': ident, 'tool': safe_name, 'task_id': task,
                   'employee_id': str(ev.get('employee_id') or '')[:100], 'board': str(ev.get('board') or '')[:40],
                   'start_offset_ms': int((time.perf_counter() - self.started) * 1000),
                   'duration_ms': None, 'status': 'running'}
            self.calls.append(row)
            self.pending[key] = row
            self.persist('execution_tool_start', **row)
        elif (row := self.pending.pop(key, None)) is not None:
            ms = ev.get('ms')
            status = ev.get('status')
            row['duration_ms'] = ms if type(ms) is int and ms >= 0 else None
            row['status'] = status if status in ('blocked', 'duplicate', 'cancelled', 'timeout', 'awaiting_confirmation') else ('ok' if ev.get('ok') is True else 'failed')
            self.persist('execution_tool_end', **row)

    def snapshot(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for row in self.calls:
            counts[row['status']] = counts.get(row['status'], 0) + 1
        return {'turn_id': self.turn_id, 'elapsed_ms': int((time.perf_counter() - self.started) * 1000),
                'counts': counts, 'calls': [dict(row) for row in self.calls],
                'checks': [dict(row) for row in self.checks], 'write_failed': self.write_failed}

    def finish(self, status: str) -> None:
        for row in self.pending.values():
            row['status'] = 'cancelled' if status == 'cancelled' else 'unconfirmed'
            self.persist('execution_tool_end', **row)
        self.pending.clear()
        snap = self.snapshot()
        self.persist('execution_turn_end', status=status, elapsed_ms=snap['elapsed_ms'], counts=snap['counts'])


active_receipt: ContextVar[ExecutionReceipt | None] = ContextVar('active_execution_receipt', default=None)


def get_trace() -> TraceRecorder:
    global _RECORDER
    if _RECORDER is None:
        _RECORDER = TraceRecorder()
    return _RECORDER


def record(kind: str, **payload: Any) -> dict[str, Any]:
    """记一条的简写。**任何地方想留痕都用它。**"""
    try:
        return get_trace().append({"kind": kind, **payload})
    except Exception as exc:  # noqa: BLE001
        # 追踪绝不能反过来把业务搞崩
        log.warning("记轨迹时出错（忽略）：%s", exc)
        return {"kind": kind, **payload}


__all__ = ["DIR", "TraceRecorder", "get_trace", "record"]
