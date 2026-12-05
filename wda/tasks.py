"""任务清单与企业任务后端。

旧接口仍然可用：``Task`` 的前八个字段、``TaskStore.add`` / ``complete`` /
``reopen`` / ``toggle`` / ``remove`` 等方法，以及旧的 JSON 文件格式都保留。
企业任务能力只增加在同一份任务记录上，不把「更新了状态」冒充成「执行成功」：
执行结果由 ``execution_status`` 和 ``record_execution`` / ``finish_execution`` 单独记录。
"""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from .config import TASKS_DIR
from .logging_setup import get_logger

log = get_logger("tasks")

TASK_DIR = TASKS_DIR
TASK_DIR.mkdir(parents=True, exist_ok=True)

# 旧状态名称必须保留。新状态通过受限操作进入，不能由调用方任意覆盖。
STATUS_OPEN = "open"
STATUS_ASSIGNED = "assigned"
STATUS_IN_PROGRESS = "in_progress"
STATUS_PAUSED = "paused"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

# 对外提供常见的企业命名别名，但默认仍然是旧的 open/done。
STATUS_PENDING = STATUS_OPEN
STATUS_COMPLETED = STATUS_DONE
TASK_STATUS_OPEN = STATUS_OPEN
TASK_STATUS_ASSIGNED = STATUS_ASSIGNED
TASK_STATUS_IN_PROGRESS = STATUS_IN_PROGRESS
TASK_STATUS_PAUSED = STATUS_PAUSED
TASK_STATUS_DONE = STATUS_DONE
TASK_STATUS_FAILED = STATUS_FAILED
TASK_STATUS_CANCELLED = STATUS_CANCELLED

STATUS_LABEL = {
    STATUS_OPEN: "待办",
    STATUS_ASSIGNED: "已分配",
    STATUS_IN_PROGRESS: "执行中",
    STATUS_PAUSED: "已暂停",
    STATUS_DONE: "已完成",
    STATUS_FAILED: "执行失败",
    STATUS_CANCELLED: "已取消",
}
VALID_STATUSES = frozenset(STATUS_LABEL)

PRIORITY_LOW = "low"
PRIORITY_NORMAL = "normal"
PRIORITY_HIGH = "high"
PRIORITY_URGENT = "urgent"
PRIORITIES = (PRIORITY_LOW, PRIORITY_NORMAL, PRIORITY_HIGH, PRIORITY_URGENT)

EXECUTION_NOT_STARTED = "not_started"
EXECUTION_RUNNING = "running"
EXECUTION_PAUSED = "paused"
EXECUTION_SUCCEEDED = "succeeded"
EXECUTION_FAILED = "failed"
EXECUTION_CANCELLED = "cancelled"
EXECUTION_NOT_RECORDED = "not_recorded"

_VALID_STATUSES = frozenset(STATUS_LABEL)
_STATUS_ALIASES = {
    "pending": STATUS_OPEN,
    "todo": STATUS_OPEN,
    "completed": STATUS_DONE,
    "complete": STATUS_DONE,
    "in-progress": STATUS_IN_PROGRESS,
    "in progress": STATUS_IN_PROGRESS,
    "canceled": STATUS_CANCELLED,
    "cancelled": STATUS_CANCELLED,
}
_PRIORITY_ALIASES = {
    "p0": PRIORITY_URGENT,
    "p1": PRIORITY_HIGH,
    "p2": PRIORITY_NORMAL,
    "p3": PRIORITY_LOW,
    "最高": PRIORITY_URGENT,
    "紧急": PRIORITY_URGENT,
    "高": PRIORITY_HIGH,
    "中": PRIORITY_NORMAL,
    "普通": PRIORITY_NORMAL,
    "低": PRIORITY_LOW,
}

# transition() 是唯一的通用状态入口。旧 complete/reopen 是明确的兼容操作，
# 也只能落在这里声明过的边上，不允许任意 from -> to。
_ALLOWED_TRANSITIONS = {
    STATUS_OPEN: frozenset({STATUS_ASSIGNED, STATUS_DONE, STATUS_CANCELLED}),
    STATUS_ASSIGNED: frozenset({STATUS_OPEN, STATUS_IN_PROGRESS, STATUS_DONE, STATUS_CANCELLED}),
    STATUS_IN_PROGRESS: frozenset({STATUS_PAUSED, STATUS_DONE, STATUS_FAILED, STATUS_CANCELLED}),
    STATUS_PAUSED: frozenset({STATUS_IN_PROGRESS, STATUS_ASSIGNED, STATUS_DONE, STATUS_CANCELLED}),
    STATUS_FAILED: frozenset({STATUS_OPEN, STATUS_ASSIGNED, STATUS_DONE, STATUS_CANCELLED}),
    STATUS_DONE: frozenset({STATUS_OPEN}),
    STATUS_CANCELLED: frozenset({STATUS_OPEN}),
}


@dataclass
class Task:
    """一条任务记录。

    前八个字段的顺序与旧版完全一致，避免旧代码按位置构造 ``Task`` 时失效。
    """

    id: int
    title: str
    status: str = STATUS_OPEN
    space: str = ""
    note: str = ""
    created_at: float = field(default_factory=time.time)
    done_at: float = 0.0
    uid: str = ""

    # 企业任务字段
    assignee: str = ""
    source: str = ""
    priority: str = PRIORITY_NORMAL
    parent_id: int | None = None
    assigned_by: str = ""
    assigned_at: float = 0.0
    handoff_history: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    # 运行时追踪字段：企业整数 id 与子 Agent 的字符串 task_id 分开保存。
    # 这样重启后仍能通过 runtime_id 找回同一条执行记录，不把 UUID 塞进旧 id 字段。
    runtime_id: str = ""
    session_key: str = ""
    channel: str = ""
    operation_id: str = ""
    employee_id: str = ""
    parent_runtime_id: str = ""
    paused_at: float = 0.0
    resumed_at: float = 0.0
    pause_reason: str = ""

    # 执行结果独立于任务协调状态，防止 pause/assign/complete 被误报成执行成功。
    execution_status: str = EXECUTION_NOT_STARTED
    execution_result: Any = None
    execution_error: str = ""
    execution_started_at: float = 0.0
    execution_finished_at: float = 0.0

    updated_at: float = field(default_factory=time.time)
    status_history: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.status = _normalize_status(self.status)
        self.priority = _normalize_priority(self.priority)
        if self.updated_at <= 0:
            self.updated_at = self.created_at

    @property
    def done(self) -> bool:
        """旧 API 属性：只有明确的 done 才算已完成。"""

        return self.status == STATUS_DONE

    @property
    def terminal(self) -> bool:
        return self.status in {STATUS_DONE, STATUS_CANCELLED}

    @property
    def assigned_to(self) -> str:
        return self.assignee

    @assigned_to.setter
    def assigned_to(self, value: str) -> None:
        self.assignee = value

    @property
    def owner(self) -> str:
        return self.assignee

    @owner.setter
    def owner(self, value: str) -> None:
        self.assignee = value

    @property
    def handoffs(self) -> list[dict[str, Any]]:
        return self.handoff_history

    @property
    def is_paused(self) -> bool:
        return self.status == STATUS_PAUSED

    @property
    def execution_succeeded(self) -> bool:
        return self.execution_status == EXECUTION_SUCCEEDED

    def label(self) -> str:
        return STATUS_LABEL.get(self.status, self.status)

    def to_dict(self, *, include_uid: bool = False) -> dict[str, Any]:
        value = asdict(self)
        if not include_uid:
            value.pop("uid", None)
        return value


class TaskStore:
    """单用户一份 JSON 的线程安全任务仓库。

    所有修改先在内存中完成，序列化和原子替换成功后才提交；保存失败会恢复
    本次修改前的对象状态。读坏文件时只跳过坏记录，不会用空数据覆盖原文件。
    """

    def __init__(self, uid: str) -> None:
        self.uid = str(uid)
        self.path = TASK_DIR / f"{_safe(self.uid)}.json"
        self.tasks: list[Task] = []
        self.next_id = 1
        self._lock = _lock_for_path(self.path)
        self.last_load_error = ""
        self.load()

    # ---------------------------------------------------------- 持久化

    def load(self) -> None:
        """读取任务文件；解析失败时保留当前内存状态并不写回文件。"""

        with self._lock:
            if not self.path.exists():
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                parsed_tasks, parsed_next_id = self._parse_payload(raw)
            except Exception as exc:  # noqa: BLE001
                self.last_load_error = str(exc)
                log.warning("任务文件损坏，已跳过：%s (%s)", self.path, exc)
                return
            self.tasks = parsed_tasks
            self.next_id = parsed_next_id
            self.last_load_error = ""

    def save(self) -> None:
        """将当前状态原子保存；任何校验或写入失败都不替换旧文件。"""

        with self._lock:
            payload = self._payload()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            encoded = json.dumps(
                payload,
                ensure_ascii=False,
                indent=2,
                allow_nan=False,
            ).encode("utf-8")
            _atomic_write(self.path, encoded)

    def _payload(self) -> dict[str, Any]:
        self._validate_current_state()
        return {
            "uid": self.uid,
            "next_id": self.next_id,
            "updated_at": time.time(),
            "tasks": [task.to_dict() for task in self.tasks],
        }

    def _parse_payload(self, raw: Any) -> tuple[list[Task], int]:
        if not isinstance(raw, dict):
            raise ValueError("任务文件顶层必须是对象")
        raw_tasks = raw.get("tasks", [])
        if not isinstance(raw_tasks, list):
            raise ValueError("任务文件 tasks 必须是数组")

        parsed: list[Task] = []
        seen: set[int] = set()
        for item in raw_tasks:
            task = _task_from_json(item, self.uid)
            if task is None or task.id in seen:
                continue
            seen.add(task.id)
            parsed.append(task)

        # next_id 缺失是旧文件的正常情况；非法值不让它污染内存状态。
        next_id = _positive_int(raw.get("next_id"), 1)
        if parsed:
            next_id = max(next_id, max(task.id for task in parsed) + 1)
        _repair_parent_links(parsed)
        return parsed, next_id

    def _validate_current_state(self) -> None:
        if not isinstance(self.next_id, int) or isinstance(self.next_id, bool) or self.next_id < 1:
            raise ValueError("next_id 必须是正整数")
        ids: set[int] = set()
        for task in self.tasks:
            if not isinstance(task, Task):
                raise ValueError("tasks 只能包含 Task")
            if not isinstance(task.id, int) or isinstance(task.id, bool) or task.id < 1:
                raise ValueError("任务 id 必须是正整数")
            if task.id in ids:
                raise ValueError("任务 id 不能重复")
            ids.add(task.id)
            if not isinstance(task.title, str) or not task.title.strip():
                raise ValueError("任务标题不能为空")
            if task.status not in _VALID_STATUSES:
                raise ValueError(f"未知任务状态：{task.status}")
            if task.priority not in PRIORITIES:
                raise ValueError(f"未知任务优先级：{task.priority}")
            if task.parent_id is not None and task.parent_id not in ids | {t.id for t in self.tasks}:
                raise ValueError("父任务不存在")
            if not isinstance(task.handoff_history, list) or not isinstance(task.artifacts, list):
                raise ValueError("交接记录和产物必须是数组")
        if self.tasks:
            self.next_id = max(self.next_id, max(ids) + 1)
        # 让 JSON 序列化在替换旧文件前完成，不能写出不可序列化的对象。
        json.dumps([task.to_dict() for task in self.tasks], ensure_ascii=False, allow_nan=False)

    # ---------------------------------------------------------- 写：旧 API

    def add(
        self,
        title: str,
        *,
        space: str = "",
        note: str = "",
        assignee: str = "",
        source: str = "",
        priority: str = PRIORITY_NORMAL,
        parent_id: int | None = None,
        assigned_by: str = "",
        assigned_to: str = "",
    ) -> Task:
        title = (title or "").strip()
        if not title:
            raise ValueError("任务内容不能为空")
        if assignee and assigned_to and _clean_text(assignee, 200) != _clean_text(assigned_to, 200):
            raise ValueError("assignee 与 assigned_to 不一致")
        assignee = assignee or assigned_to
        with self._lock:
            parent = self._find_unlocked(parent_id) if parent_id is not None else None
            if parent_id is not None and parent is None:
                raise ValueError("父任务不存在")
            clean_assignee = _clean_text(assignee, 200)
            clean_priority = _normalize_priority(priority)
            task = Task(
                id=self.next_id,
                title=title[:200],
                space=_clean_text(space, 200),
                note=_clean_text(note, 500),
                uid=self.uid,
                assignee=clean_assignee,
                source=_clean_text(source, 200),
                priority=clean_priority,
                parent_id=parent.id if parent else None,
                assigned_by=_clean_text(assigned_by, 200),
                assigned_at=time.time() if clean_assignee else 0.0,
            )
            if clean_assignee:
                task.status = STATUS_ASSIGNED
                _record_status(task, STATUS_OPEN, STATUS_ASSIGNED, actor=assigned_by, reason="创建时分配")
            old_next = self.next_id
            self.next_id += 1
            self.tasks.append(task)
            try:
                self.save()
            except Exception:
                self.tasks.pop()
                self.next_id = old_next
                raise
            log.info("任务 +1  #%d %s", task.id, task.title[:40])
            return task

    def add_many(
        self,
        titles: list[str],
        *,
        space: str = "",
        note: str = "",
        source: str = "",
        priority: str = PRIORITY_NORMAL,
        parent_id: int | None = None,
    ) -> list[Task]:
        """批量新增一次提交，避免中途写失败留下半批任务。"""

        clean_titles = [(title or "").strip()[:200] for title in titles if (title or "").strip()]
        if not clean_titles:
            return []
        with self._lock:
            parent = self._find_unlocked(parent_id) if parent_id is not None else None
            if parent_id is not None and parent is None:
                raise ValueError("父任务不存在")
            old_next = self.next_id
            made = [
                Task(
                    id=self.next_id + index,
                    title=title,
                    space=_clean_text(space, 200),
                    note=_clean_text(note, 500),
                    source=_clean_text(source, 200),
                    priority=_normalize_priority(priority),
                    parent_id=parent.id if parent else None,
                    uid=self.uid,
                )
                for index, title in enumerate(clean_titles)
            ]
            self.next_id += len(made)
            self.tasks.extend(made)
            try:
                self.save()
            except Exception:
                del self.tasks[-len(made):]
                self.next_id = old_next
                raise
            return made

    def complete(self, tid: int) -> Task | None:
        """旧兼容操作：记录人为完成声明，但不写入执行成功。"""

        return self._change_status(tid, STATUS_DONE, reason="旧 API 完成声明")

    def reopen(self, tid: int) -> Task | None:
        return self._change_status(tid, STATUS_OPEN, reason="重新打开任务")

    def toggle(self, tid: int) -> Task | None:
        with self._lock:
            task = self._find_unlocked(tid)
            if task is None:
                return None
            target = STATUS_OPEN if task.done else STATUS_DONE
        return self.complete(tid) if target == STATUS_DONE else self.reopen(tid)

    def remove(self, tid: int) -> Task | None:
        with self._lock:
            task = self._find_unlocked(tid)
            if task is None:
                return None
            if any(child.parent_id == task.id for child in self.tasks):
                raise ValueError("有子任务时不能删除父任务")
            index = self.tasks.index(task)
            self.tasks.pop(index)
            try:
                self.save()
            except Exception:
                self.tasks.insert(index, task)
                raise
            return task

    def clear_done(self) -> int:
        with self._lock:
            old_tasks = list(self.tasks)
            self.tasks = [task for task in self.tasks if not task.done]
            count = len(old_tasks) - len(self.tasks)
            if not count:
                return 0
            try:
                self.save()
            except Exception:
                self.tasks = old_tasks
                raise
            return count

    # ---------------------------------------------------------- 写：企业任务操作

    def assign(self, tid: int, assignee: str, *, by: str = "", note: str = "") -> Task | None:
        """分配任务；分配不是开始执行，execution_status 不会变成成功。"""

        who = _required_text(assignee, "执行人", 200)
        actor = _clean_text(by, 200)

        def mutate(task: Task) -> None:
            if task.terminal:
                raise ValueError("终态任务不能分配")
            old_status = task.status
            if task.status == STATUS_OPEN or task.status == STATUS_FAILED:
                task.status = STATUS_ASSIGNED
                _record_status(task, old_status, STATUS_ASSIGNED, actor=actor, reason="分配")
            task.assignee = who
            task.assigned_by = actor
            task.assigned_at = time.time()
            if note:
                task.note = _clean_text(note, 500)

        return self._mutate(tid, mutate)

    def unassign(self, tid: int, *, by: str = "", reason: str = "") -> Task | None:
        def mutate(task: Task) -> None:
            if task.status not in {STATUS_OPEN, STATUS_ASSIGNED, STATUS_FAILED}:
                raise ValueError("只有待办、已分配或失败任务可以取消指派")
            old_status = task.status
            task.assignee = ""
            task.assigned_by = _clean_text(by, 200)
            task.assigned_at = 0.0
            if task.status in {STATUS_ASSIGNED, STATUS_FAILED}:
                task.status = STATUS_OPEN
                _record_status(task, old_status, STATUS_OPEN, actor=by, reason=reason or "取消指派")

        return self._mutate(tid, mutate)

    def handoff(
        self,
        tid: int,
        to_assignee: str,
        *,
        by: str = "",
        note: str = "",
        reason: str = "",
    ) -> Task | None:
        """交接给另一执行人，保留交接记录；不改变执行成功结果。"""

        target = _required_text(to_assignee, "接手人", 200)
        actor = _clean_text(by, 200)

        def mutate(task: Task) -> None:
            if task.terminal:
                raise ValueError("终态任务不能交接")
            if task.assignee == target:
                raise ValueError("接手人未发生变化")
            now = time.time()
            previous = task.assignee
            task.handoff_history.append({
                "from": previous,
                "to": target,
                "from_assignee": previous,
                "to_assignee": target,
                "by": actor,
                "reason": _clean_text(reason, 300),
                "note": _clean_text(note, 500),
                "at": now,
            })
            task.assignee = target
            task.assigned_by = actor
            task.assigned_at = now
            if task.status in {STATUS_OPEN, STATUS_FAILED}:
                old_status = task.status
                task.status = STATUS_ASSIGNED
                _record_status(task, old_status, STATUS_ASSIGNED, actor=actor, reason="交接")

        return self._mutate(tid, mutate)

    transfer = handoff
    assign_task = assign
    handoff_task = handoff

    def start(self, tid: int, *, by: str = "") -> Task | None:
        def mutate(task: Task) -> None:
            if task.status != STATUS_ASSIGNED:
                raise ValueError("只有已分配任务可以开始执行")
            if not task.assignee:
                raise ValueError("开始执行前必须有执行人")
            _record_status(task, task.status, STATUS_IN_PROGRESS, actor=by, reason="开始执行")
            task.status = STATUS_IN_PROGRESS
            task.execution_status = EXECUTION_RUNNING
            if not task.execution_started_at:
                task.execution_started_at = time.time()

        return self._mutate(tid, mutate)

    begin = start
    start_task = start

    def pause(self, tid: int, *, reason: str = "", by: str = "") -> Task | None:
        def mutate(task: Task) -> None:
            if task.status != STATUS_IN_PROGRESS:
                raise ValueError("只有执行中的任务可以暂停")
            _record_status(task, task.status, STATUS_PAUSED, actor=by, reason=reason or "暂停")
            task.status = STATUS_PAUSED
            task.paused_at = time.time()
            task.pause_reason = _clean_text(reason, 500)
            if task.execution_status == EXECUTION_RUNNING:
                task.execution_status = EXECUTION_PAUSED

        return self._mutate(tid, mutate)

    pause_task = pause

    def resume(self, tid: int, *, by: str = "") -> Task | None:
        def mutate(task: Task) -> None:
            if task.status != STATUS_PAUSED:
                raise ValueError("只有已暂停任务可以恢复")
            if not task.assignee:
                raise ValueError("恢复执行前必须有执行人")
            _record_status(task, task.status, STATUS_IN_PROGRESS, actor=by, reason="恢复执行")
            task.status = STATUS_IN_PROGRESS
            task.resumed_at = time.time()
            task.pause_reason = ""
            if task.execution_status in {EXECUTION_PAUSED, EXECUTION_NOT_STARTED}:
                task.execution_status = EXECUTION_RUNNING

        return self._mutate(tid, mutate)

    resume_task = resume

    def fail(self, tid: int, *, error: str = "", by: str = "") -> Task | None:
        """只记录协调状态失败；要同时记录真实执行结果请使用 finish_execution。"""

        def mutate(task: Task) -> None:
            if task.status != STATUS_IN_PROGRESS:
                raise ValueError("只有执行中的任务可以标记失败")
            _record_status(task, task.status, STATUS_FAILED, actor=by, reason=error or "执行失败")
            task.status = STATUS_FAILED
            task.execution_error = _clean_text(error, 1000)

        return self._mutate(tid, mutate)

    def cancel(self, tid: int, *, reason: str = "", by: str = "") -> Task | None:
        def mutate(task: Task) -> None:
            if task.terminal:
                raise ValueError("终态任务不能取消")
            _record_status(task, task.status, STATUS_CANCELLED, actor=by, reason=reason or "取消")
            task.status = STATUS_CANCELLED
            task.execution_error = _clean_text(reason, 1000)

        return self._mutate(tid, mutate)

    def cancel_session_runtime_tasks(
        self,
        session_key: str,
        *,
        reason: str = "会话已清空",
        by: str = "会话清理",
    ) -> int:
        """取消指定会话尚未结束的运行时任务，并原子保存取消结果。"""
        key = str(session_key or "").strip()
        if not key:
            return 0
        with self._lock:
            targets = [
                task for task in self.tasks
                if task.session_key == key and not task.terminal
                and task.runtime_id
            ]
            if not targets:
                return 0
            snapshots = [(task, copy.deepcopy(task)) for task in targets]
            now = time.time()
            try:
                for task in targets:
                    old = task.status
                    if STATUS_CANCELLED in _ALLOWED_TRANSITIONS.get(old, frozenset()):
                        _record_status(task, old, STATUS_CANCELLED, actor=by, reason=reason)
                        task.status = STATUS_CANCELLED
                    task.execution_status = EXECUTION_CANCELLED
                    task.execution_error = _clean_text(reason, 1000)
                    task.execution_finished_at = now
                    if not task.execution_started_at:
                        task.execution_started_at = now
                    task.pause_reason = _clean_text(reason, 500)
                    task.updated_at = now
                self.save()
            except Exception:
                for task, snapshot in snapshots:
                    task.__dict__.clear()
                    task.__dict__.update(snapshot.__dict__)
                raise
            return len(targets)

    def transition(self, tid: int, status: str, *, by: str = "", reason: str = "") -> Task | None:
        """按白名单执行一次状态转换，不接受任意状态覆盖。"""

        target = _normalize_status(status)

        def mutate(task: Task) -> None:
            if target not in _ALLOWED_TRANSITIONS.get(task.status, frozenset()):
                raise ValueError(f"不允许从 {task.status} 转到 {target}")
            old = task.status
            task.status = target
            if target == STATUS_DONE:
                task.done_at = time.time()
            elif old == STATUS_DONE:
                task.done_at = 0.0
            _record_status(task, old, target, actor=by, reason=reason or "状态转换")

        return self._mutate(tid, mutate)

    def record_execution(
        self,
        tid: int,
        *,
        success: bool,
        result: Any = None,
        error: str = "",
    ) -> Task | None:
        """记录执行结果但不自动篡改任务协调状态。"""

        def mutate(task: Task) -> None:
            task.execution_status = EXECUTION_SUCCEEDED if success else EXECUTION_FAILED
            task.execution_result = copy.deepcopy(result)
            task.execution_error = "" if success else _clean_text(error, 1000)
            task.execution_finished_at = time.time()
            if not task.execution_started_at:
                task.execution_started_at = task.execution_finished_at

        return self._mutate(tid, mutate)

    def finish_execution(
        self,
        tid: int,
        *,
        success: bool,
        result: Any = None,
        error: str = "",
        by: str = "",
    ) -> Task | None:
        """用真实执行结果完成一次执行，并同步到明确的协调状态。"""

        def mutate(task: Task) -> None:
            if task.status not in {STATUS_IN_PROGRESS, STATUS_PAUSED}:
                raise ValueError("只有执行中或暂停中的任务可以结束执行")
            now = time.time()
            task.execution_status = EXECUTION_SUCCEEDED if success else EXECUTION_FAILED
            task.execution_result = copy.deepcopy(result)
            task.execution_error = "" if success else _clean_text(error, 1000)
            task.execution_finished_at = now
            if not task.execution_started_at:
                task.execution_started_at = now
            target = STATUS_DONE if success else STATUS_FAILED
            old = task.status
            task.status = target
            if success:
                task.done_at = now
            _record_status(task, old, target, actor=by, reason="执行结果成功" if success else "执行结果失败")

        return self._mutate(tid, mutate)

    def mark_execution_succeeded(self, tid: int, result: Any = None) -> Task | None:
        return self.record_execution(tid, success=True, result=result)

    def mark_execution_failed(
        self, tid: int, error: str = "", result: Any = None
    ) -> Task | None:
        return self.record_execution(tid, success=False, result=result, error=error)

    def complete_execution(self, *args: Any, **kwargs: Any) -> Task | None:
        return self.finish_execution(*args, **kwargs)

    def bind_runtime(
        self,
        tid: int,
        *,
        runtime_id: str,
        session_key: str = "",
        channel: str = "",
        operation_id: str = "",
        employee_id: str = "",
        parent_runtime_id: str = "",
    ) -> Task | None:
        """把一次运行绑定到企业任务，供子 Agent/恢复查询使用。"""

        runtime = _required_text(runtime_id, "runtime_id", 200)

        def mutate(task: Task) -> None:
            if task.terminal:
                raise ValueError("终态任务不能绑定运行时")
            task.runtime_id = runtime
            task.session_key = _clean_text(session_key, 300)
            task.channel = _clean_text(channel, 80)
            task.operation_id = _clean_text(operation_id, 200)
            task.employee_id = _clean_text(employee_id, 120)
            task.parent_runtime_id = _clean_text(parent_runtime_id, 200)

        return self._mutate(tid, mutate)

    def find_by_runtime(self, runtime_id: str) -> Task | None:
        runtime = str(runtime_id or "").strip()
        if not runtime:
            return None
        with self._lock:
            return next((task for task in self.tasks if task.runtime_id == runtime), None)

    # ------------------------------------------------ 子 Agent 运行时生命周期
    #
    # 运行时 ID（字符串）与企业任务 ID（整数）是两套编号：
    # 前者由子 Agent 生成，会出现在轨迹、审批和 WebSocket 事件里；
    # 后者由看板维护，是用户看到的 #12。
    # 这组方法只负责在两者之间建立并维护一一映射，
    # 不改变旧的 add/complete 语义。

    def start_runtime_task(
        self,
        runtime_id: str,
        title: str,
        *,
        parent_runtime_id: str = "",
        session_key: str = "",
        channel: str = "",
        operation_id: str = "",
        employee_id: str = "",
        source: str = "子 Agent 委派",
    ) -> Task:
        """开始（或复用）一条运行时任务，必要时惰性建出父任务。

        - 同一个 ``runtime_id`` 重复调用返回同一条记录（重启后也认得出）
        - 给了 ``parent_runtime_id`` 但父记录还不存在时，先建父记录
        - 新任务直接进入「执行中」，因为调用它的意思就是「现在就跑」
        """

        runtime = _required_text(runtime_id, "runtime_id", 200)
        parent_runtime = _clean_text(parent_runtime_id, 200)
        with self._lock:
            existing = next((task for task in self.tasks if task.runtime_id == runtime), None)
            if existing is not None:
                return existing

            parent = None
            if parent_runtime:
                parent = next(
                    (task for task in self.tasks if task.runtime_id == parent_runtime), None
                )
                if parent is None:
                    parent = self._spawn_runtime_unlocked(
                        parent_runtime,
                        "子 Agent 委派",
                        parent_id=None,
                        session_key=session_key,
                        channel=channel,
                        operation_id="",
                        employee_id=employee_id,
                        source=source,
                    )

            return self._spawn_runtime_unlocked(
                runtime,
                title,
                parent_id=parent.id if parent is not None else None,
                session_key=session_key,
                channel=channel,
                operation_id=operation_id,
                employee_id=employee_id,
                source=source,
            )

    def _spawn_runtime_unlocked(
        self,
        runtime: str,
        title: str,
        *,
        parent_id: int | None,
        session_key: str,
        channel: str,
        operation_id: str,
        employee_id: str,
        source: str,
    ) -> Task:
        """在已持有锁的前提下建一条执行中的任务，失败回滚内存与序号。"""

        now = time.time()
        assignee = _clean_text(employee_id, 200) or "主 Agent"
        task = Task(
            id=self.next_id,
            title=(_clean_text(title, 200) or "子 Agent 任务"),
            uid=self.uid,
            assignee=assignee,
            source=_clean_text(source, 200),
            parent_id=parent_id,
            assigned_at=now,
            status=STATUS_IN_PROGRESS,
            runtime_id=runtime,
            session_key=_clean_text(session_key, 300),
            channel=_clean_text(channel, 80),
            operation_id=_clean_text(operation_id, 200),
            employee_id=_clean_text(employee_id, 120),
            execution_status=EXECUTION_RUNNING,
            execution_started_at=now,
        )
        _record_status(
            task, STATUS_ASSIGNED, STATUS_IN_PROGRESS,
            actor=assignee, reason="子 Agent 开始执行",
        )
        old_next = self.next_id
        self.next_id += 1
        self.tasks.append(task)
        try:
            self.save()
        except Exception:
            self.tasks.pop()
            self.next_id = old_next
            raise
        log.info("运行时任务 %s → #%d %s", runtime[:32], task.id, task.title[:40])
        return task

    def close_runtime_task(
        self,
        runtime_id: str,
        *,
        success: bool,
        result: Any = None,
        error: str = "",
        artifacts: list[str | dict[str, Any]] | None = None,
        by: str = "",
    ) -> Task | None:
        """结束一条运行时任务；子任务全部收尾时顺带结束它的父任务。

        ``artifacts`` 只登记元数据，不移动文件。
        父任务只在**所有子任务都到终态**后才结束，
        否则「3 个子任务成了 1 个，父任务已完成」会把半成品当交付。
        """

        runtime = str(runtime_id or "").strip()
        if not runtime:
            return None
        with self._lock:
            task = next((item for item in self.tasks if item.runtime_id == runtime), None)
            if task is None:
                return None
            if not task.terminal:
                snapshot = copy.deepcopy(task)
                try:
                    for artifact in artifacts or []:
                        try:
                            task.artifacts.append(
                                _normalize_artifact(artifact, produced_by=by)
                            )
                        except (TypeError, ValueError) as exc:
                            log.warning("运行时任务 %s 的产物没有登记：%s",
                                        runtime[:32], exc)
                    self._finish_runtime_unlocked(task, success=success, result=result,
                                                  error=error, by=by)
                except Exception:
                    task.__dict__.clear()
                    task.__dict__.update(snapshot.__dict__)
                    raise
            parent = self._find_unlocked(task.parent_id) if task.parent_id else None
            if parent is not None and not parent.terminal:
                self._close_parent_if_settled_unlocked(parent)
            return task

    def pause_runtime_task(self, runtime_id: str, *, reason: str = "") -> Task | None:
        """把运行时任务标成「等人确认」，不冒充执行失败。"""

        runtime = str(runtime_id or "").strip()
        if not runtime:
            return None
        with self._lock:
            task = next((item for item in self.tasks if item.runtime_id == runtime), None)
            if task is None or task.terminal:
                return task
            snapshot = copy.deepcopy(task)
            try:
                if task.status == STATUS_IN_PROGRESS:
                    _record_status(task, task.status, STATUS_PAUSED,
                                   reason=reason or "等待人工确认")
                    task.status = STATUS_PAUSED
                    task.paused_at = time.time()
                    task.pause_reason = _clean_text(reason, 500)
                    if task.execution_status == EXECUTION_RUNNING:
                        task.execution_status = EXECUTION_PAUSED
                    self.save()
            except Exception:
                task.__dict__.clear()
                task.__dict__.update(snapshot.__dict__)
                raise
            return task

    def _finish_runtime_unlocked(
        self,
        task: Task,
        *,
        success: bool,
        result: Any,
        error: str,
        by: str,
    ) -> None:
        snapshot = copy.deepcopy(task)
        now = time.time()
        task.execution_status = EXECUTION_SUCCEEDED if success else EXECUTION_FAILED
        task.execution_result = copy.deepcopy(result)
        task.execution_error = "" if success else _clean_text(error, 1000)
        task.execution_finished_at = now
        if not task.execution_started_at:
            task.execution_started_at = now
        target = STATUS_DONE if success else STATUS_FAILED
        old = task.status
        task.status = target
        if success:
            task.done_at = now
        _record_status(
            task, old, target, actor=by,
            reason="执行结果成功" if success else "执行结果失败",
        )
        task.updated_at = now
        try:
            self.save()
        except Exception:
            task.__dict__.clear()
            task.__dict__.update(snapshot.__dict__)
            raise

    def _close_parent_if_settled_unlocked(self, parent: Task) -> None:
        children = [task for task in self.tasks if task.parent_id == parent.id]
        if not children:
            return
        if any(child.status not in {STATUS_DONE, STATUS_FAILED, STATUS_CANCELLED}
               for child in children):
            return
        ok = all(child.execution_status == EXECUTION_SUCCEEDED for child in children)
        summary = {
            "children": len(children),
            "succeeded": sum(
                1 for child in children
                if child.execution_status == EXECUTION_SUCCEEDED
            ),
            "failed": sum(
                1 for child in children
                if child.execution_status == EXECUTION_FAILED
            ),
        }
        self._finish_runtime_unlocked(
            parent,
            success=ok,
            result=summary,
            error="" if ok else f"{summary['failed']} 个子任务没有完成",
            by="子 Agent 汇总",
        )

    def add_artifact(
        self,
        tid: int,
        artifact: str | dict[str, Any] | None = None,
        *,
        path: str = "",
        kind: str = "",
        produced_by: str = "",
    ) -> Task | None:
        """登记产物元数据；不验证或移动外部文件。"""

        if artifact is None:
            artifact = path
        elif path:
            raise ValueError("artifact 与 path 只能提供一个")
        normalized = _normalize_artifact(artifact, kind=kind, produced_by=produced_by)

        def mutate(task: Task) -> None:
            if task.terminal and task.status == STATUS_CANCELLED:
                raise ValueError("已取消任务不能登记产物")
            task.artifacts.append(normalized)

        return self._mutate(tid, mutate)

    record_artifact = add_artifact

    def remove_artifact(self, tid: int, index: int) -> Task | None:
        def mutate(task: Task) -> None:
            if not isinstance(index, int) or index < 0 or index >= len(task.artifacts):
                raise IndexError("产物索引不存在")
            task.artifacts.pop(index)

        return self._mutate(tid, mutate)

    def set_priority(self, tid: int, priority: str) -> Task | None:
        value = _normalize_priority(priority)

        def mutate(task: Task) -> None:
            if task.terminal:
                raise ValueError("终态任务不能调整优先级")
            task.priority = value

        return self._mutate(tid, mutate)

    def set_parent(self, tid: int, parent_id: int | None) -> Task | None:
        def mutate(task: Task) -> None:
            if parent_id is None:
                task.parent_id = None
                return
            parent = self._find_unlocked(parent_id)
            if parent is None:
                raise ValueError("父任务不存在")
            if parent.id == task.id or self._is_descendant_unlocked(parent.id, task.id):
                raise ValueError("父子关系不能形成循环")
            task.parent_id = parent.id

        return self._mutate(tid, mutate)

    def create_child(self, parent_id: int, title: str, **kwargs: Any) -> Task:
        kwargs["parent_id"] = parent_id
        return self.add(title, **kwargs)

    add_child = create_child

    # ---------------------------------------------------------- 读

    def find(self, tid: int | str) -> Task | None:
        with self._lock:
            return self._find_unlocked(tid)

    get = find

    def _find_unlocked(self, tid: int | str | None) -> Task | None:
        if tid is None:
            return None
        try:
            number = int(str(tid).lstrip("#"))
        except (TypeError, ValueError):
            return None
        return next((task for task in self.tasks if task.id == number), None)

    def find_by_title(self, keyword: str) -> list[Task]:
        kw = (keyword or "").strip().lower()
        if not kw:
            return []
        with self._lock:
            return [task for task in self.tasks if kw in task.title.lower()]

    def open_tasks(self) -> list[Task]:
        with self._lock:
            return [task for task in self.tasks if task.status not in {STATUS_DONE, STATUS_CANCELLED}]

    def done_tasks(self) -> list[Task]:
        with self._lock:
            return [task for task in self.tasks if task.done]

    def cancelled_tasks(self) -> list[Task]:
        with self._lock:
            return [task for task in self.tasks if task.status == STATUS_CANCELLED]

    def active_tasks(self) -> list[Task]:
        with self._lock:
            return [task for task in self.tasks if task.status in {STATUS_ASSIGNED, STATUS_IN_PROGRESS}]

    def assigned_tasks(self, assignee: str) -> list[Task]:
        who = (assignee or "").strip()
        with self._lock:
            return [task for task in self.tasks if task.assignee == who]

    def children(self, parent_id: int | str) -> list[Task]:
        with self._lock:
            parent = self._find_unlocked(parent_id)
            if parent is None:
                return []
            return [task for task in self.tasks if task.parent_id == parent.id]

    def descendants(self, parent_id: int | str) -> list[Task]:
        with self._lock:
            root = self._find_unlocked(parent_id)
            if root is None:
                return []
            result: list[Task] = []
            pending = [root.id]
            while pending:
                current = pending.pop(0)
                direct = [task for task in self.tasks if task.parent_id == current]
                result.extend(direct)
                pending.extend(task.id for task in direct)
            return result

    def summary(self) -> str:
        with self._lock:
            open_count = sum(task.status not in {STATUS_DONE, STATUS_CANCELLED} for task in self.tasks)
            done_count = sum(task.done for task in self.tasks)
            if not self.tasks:
                return "还没有任务"
            return f"{open_count} 个待办 · {done_count} 个已完成"

    # ---------------------------------------------------------- 内部事务

    def _change_status(self, tid: int, target: str, *, reason: str) -> Task | None:
        def mutate(task: Task) -> None:
            # 旧 complete/reopen 对重复调用是幂等的；保留该兼容行为，
            # 但真正跨状态的变化仍然必须经过白名单。
            if task.status == target:
                return
            if target not in _ALLOWED_TRANSITIONS.get(task.status, frozenset()):
                raise ValueError(f"不允许从 {task.status} 转到 {target}")
            old = task.status
            task.status = target
            if target == STATUS_DONE:
                task.done_at = time.time()
            else:
                task.done_at = 0.0
            _record_status(task, old, target, reason=reason)

        return self._mutate(tid, mutate)

    def _mutate(self, tid: int | str, change: Callable[[Task], None]) -> Task | None:
        with self._lock:
            task = self._find_unlocked(tid)
            if task is None:
                return None
            snapshot = copy.deepcopy(task)
            try:
                change(task)
                task.updated_at = time.time()
                self.save()
            except Exception:
                task.__dict__.clear()
                task.__dict__.update(snapshot.__dict__)
                raise
            return task

    def _is_descendant_unlocked(self, candidate_id: int, ancestor_id: int) -> bool:
        current = self._find_unlocked(candidate_id)
        seen: set[int] = set()
        while current is not None and current.parent_id is not None:
            if current.id in seen:
                return True
            seen.add(current.id)
            if current.parent_id == ancestor_id:
                return True
            current = self._find_unlocked(current.parent_id)
        return False


def _atomic_write(path: Path, payload: bytes) -> None:
    """同目录唯一临时文件 + flush/fsync + replace，避免固定 tmp 互相覆盖。"""

    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        # Windows 不支持对目录 fsync；文件 replace 已是提交点，目录同步失败不回滚。
        if os.name != "nt":
            try:
                directory_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError:
                pass
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _task_from_json(item: Any, uid: str) -> Task | None:
    if not isinstance(item, dict):
        return None
    try:
        task_id = int(item["id"])
        if isinstance(item["id"], bool) or task_id < 1:
            return None
        title = str(item.get("title", "")).strip()
        if not title:
            return None
        status = _normalize_status(item.get("status", STATUS_OPEN))
        if status not in _VALID_STATUSES:
            return None
        priority = _normalize_priority(item.get("priority", PRIORITY_NORMAL))
        parent_raw = item.get("parent_id")
        parent_id = None if parent_raw in (None, "") else int(parent_raw)
        if parent_id is not None and parent_id < 1:
            parent_id = None
        handoffs = _clean_record_list(item.get("handoff_history", item.get("handoffs", [])))
        artifacts = _clean_artifact_list(item.get("artifacts", []))
        execution_status = str(item.get("execution_status", EXECUTION_NOT_STARTED))
        if execution_status not in {
            EXECUTION_NOT_STARTED,
            EXECUTION_RUNNING,
            EXECUTION_PAUSED,
            EXECUTION_SUCCEEDED,
            EXECUTION_FAILED,
            EXECUTION_CANCELLED,
            EXECUTION_NOT_RECORDED,
        }:
            execution_status = EXECUTION_NOT_RECORDED
        return Task(
            id=task_id,
            title=title[:200],
            status=status,
            space=_clean_text(item.get("space", ""), 200),
            note=_clean_text(item.get("note", ""), 500),
            created_at=_number(item.get("created_at"), time.time()),
            done_at=_number(item.get("done_at"), 0.0),
            uid=uid,
            assignee=_clean_text(item.get("assignee", item.get("assigned_to", "")), 200),
            source=_clean_text(item.get("source", ""), 200),
            priority=priority,
            parent_id=parent_id,
            assigned_by=_clean_text(item.get("assigned_by", ""), 200),
            assigned_at=_number(item.get("assigned_at"), 0.0),
            handoff_history=handoffs,
            artifacts=artifacts,
            runtime_id=_clean_text(item.get("runtime_id", ""), 200),
            session_key=_clean_text(item.get("session_key", ""), 300),
            channel=_clean_text(item.get("channel", ""), 80),
            operation_id=_clean_text(item.get("operation_id", ""), 200),
            employee_id=_clean_text(item.get("employee_id", ""), 120),
            parent_runtime_id=_clean_text(item.get("parent_runtime_id", ""), 200),
            paused_at=_number(item.get("paused_at"), 0.0),
            resumed_at=_number(item.get("resumed_at"), 0.0),
            pause_reason=_clean_text(item.get("pause_reason", ""), 500),
            execution_status=execution_status,
            execution_result=copy.deepcopy(item.get("execution_result")),
            execution_error=_clean_text(item.get("execution_error", ""), 1000),
            execution_started_at=_number(item.get("execution_started_at"), 0.0),
            execution_finished_at=_number(item.get("execution_finished_at"), 0.0),
            updated_at=_number(item.get("updated_at"), _number(item.get("created_at"), time.time())),
            status_history=_clean_record_list(item.get("status_history", [])),
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _repair_parent_links(tasks: list[Task]) -> None:
    by_id = {task.id: task for task in tasks}
    for task in tasks:
        if task.parent_id not in by_id or task.parent_id == task.id:
            task.parent_id = None
    for task in tasks:
        seen: set[int] = set()
        current = task
        while current.parent_id is not None:
            if current.id in seen:
                task.parent_id = None
                break
            seen.add(current.id)
            parent = by_id.get(current.parent_id)
            if parent is None:
                task.parent_id = None
                break
            current = parent


def _normalize_status(value: Any) -> str:
    text = str(value or "").strip().lower()
    return _STATUS_ALIASES.get(text, text)


def _normalize_priority(value: Any) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        value = {0: PRIORITY_URGENT, 1: PRIORITY_HIGH, 2: PRIORITY_NORMAL, 3: PRIORITY_LOW}.get(value)
    text = str(value or PRIORITY_NORMAL).strip().lower()
    text = _PRIORITY_ALIASES.get(text, text)
    if text not in PRIORITIES:
        raise ValueError(f"未知任务优先级：{value}")
    return text


def _clean_text(value: Any, limit: int) -> str:
    if value is None:
        return ""
    return str(value).strip()[:limit]


def _required_text(value: Any, label: str, limit: int) -> str:
    result = _clean_text(value, limit)
    if not result:
        raise ValueError(f"{label}不能为空")
    return result


def _number(value: Any, default: float) -> float:
    try:
        result = float(value)
        if result != result or result in (float("inf"), float("-inf")):
            return default
        return result
    except (TypeError, ValueError, OverflowError):
        return default


def _positive_int(value: Any, default: int) -> int:
    try:
        result = int(value)
        return result if result > 0 and not isinstance(value, bool) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _clean_record_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        try:
            json.dumps(item, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            continue
        result.append(copy.deepcopy(item))
    return result


def _clean_artifact_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for item in value:
        try:
            normalized = _normalize_artifact(item)
        except (TypeError, ValueError):
            continue
        result.append(normalized)
    return result


def _normalize_artifact(
    artifact: str | dict[str, Any],
    *,
    kind: str = "",
    produced_by: str = "",
) -> dict[str, Any]:
    if isinstance(artifact, str):
        value: dict[str, Any] = {"path": _required_text(artifact, "产物", 1000)}
    elif isinstance(artifact, dict):
        value = copy.deepcopy(artifact)
        if not value:
            raise ValueError("产物不能为空")
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    else:
        raise TypeError("产物必须是路径字符串或对象")
    if kind:
        value["kind"] = _clean_text(kind, 100)
    if produced_by:
        value["produced_by"] = _clean_text(produced_by, 200)
    value.setdefault("created_at", time.time())
    json.dumps(value, ensure_ascii=False, allow_nan=False)
    return value


def _record_status(
    task: Task,
    old: str,
    new: str,
    *,
    actor: str = "",
    reason: str = "",
) -> None:
    task.status_history.append({
        "from": old,
        "to": new,
        "by": _clean_text(actor, 200),
        "reason": _clean_text(reason, 500),
        "at": time.time(),
    })


def _safe(uid: str) -> str:
    return re.sub(r"[^0-9A-Za-z_\u4e00-\u9fff-]", "_", uid)[:64] or "anonymous"


_lock_registry_guard = threading.Lock()
_path_locks: dict[str, threading.RLock] = {}


def _lock_for_path(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _lock_registry_guard:
        lock = _path_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _path_locks[key] = lock
        return lock


_stores: dict[str, TaskStore] = {}
_stores_lock = threading.RLock()


def get_tasks(uid: str) -> TaskStore:
    """获取缓存仓库；切换临时 TASK_DIR 后不会错误复用旧路径实例。"""

    key = str(uid)
    path = TASK_DIR / f"{_safe(key)}.json"
    with _stores_lock:
        store = _stores.get(key)
        if store is None or store.path != path:
            store = TaskStore(key)
            _stores[key] = store
        return store


def new_uid() -> str:
    return uuid.uuid4().hex[:8]
