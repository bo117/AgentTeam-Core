"""定时任务 —— 到点自动执行一句话。

设计上最关键的一点
-----------------
定时任务**不另开一条执行路径**。到点做的事就是「假装用户说了这句话」，
把它塞进正常的入站管线：

    到点 -> 构造一条 InboundMessage -> 走总线 -> 路由 -> 模式处理器

好处是自动继承全部能力：安全闸门、档案注入、技能触发、办公引擎、上下文管理，
一个都不用重写。将来管线加什么，定时任务自动就有。

时间格式（自然语言，写在指令里）
------------------------------
    新建定时任务 每天 9:00 汇总昨天工作区的文件变动
    新建定时任务 每天 09:30 看看电脑状态
    新建定时任务 每周一 9:00 把上周的销售表按地区汇总
    新建定时任务 10-15 14:00 提醒我交材料

为什么不用 Windows 计划任务
--------------------------
`schtasks` 拉起的进程是独立的、能长期存活，但那要另起一个进程去读同一份配置，
而且用户改一条规则要去动系统计划任务 —— 体验很差。
Agent 本身就是常驻的，在进程内跑一个每 20 秒醒一次的 tick 就够了。
（真要脱离 Agent 独立跑，那是另一档需求，见 文档/06-路线图.md）
"""

from __future__ import annotations

import json
import math
import re
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .config import TASKS_DIR
from .logging_setup import get_logger

log = get_logger("schedules")

SCHEDULE_FILE = TASKS_DIR / "定时任务.json"

#: 多久检查一次到期。20 秒足够准 —— 定时任务不要求秒级精度，
#: 而检查本身几乎不花时间（就是个整数比较）。
TICK_SECONDS = 20

_WEEKDAYS = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}

#: 「每天 9:00 内容」「每周一 9:00 内容」「10-15 14:00 内容」
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("daily", re.compile(
        r"^每天\s*(\d{1,2})\s*[:：点]\s*(\d{1,2})?\s*分?\s+(.+)$")),
    ("weekly", re.compile(
        r"^每周\s*([一二三四五六日天])\s*(\d{1,2})\s*[:：点]\s*(\d{1,2})?\s*分?\s+(.+)$")),
    ("once", re.compile(
        r"^(\d{1,2})\s*[-/月]\s*(\d{1,2})\s*日?\s*(\d{1,2})\s*[:：点]\s*(\d{1,2})?\s*分?\s+(.+)$")),
]


def _interval_text(minutes: int) -> str:
    value = max(1, int(minutes or 1))
    if value % 1440 == 0:
        return f"每隔 {value // 1440} 天"
    if value % 60 == 0:
        return f"每隔 {value // 60} 小时"
    return f"每隔 {value} 分钟"


_EDITABLE = {
    "text", "name", "model", "kind", "hour", "minute", "weekday",
    "month", "day", "year", "interval_minutes", "expires_at", "channel",
    "employee_id", "enabled",
}
_KINDS = ("daily", "weekly", "once", "interval")


@dataclass
class Schedule:
    id: int
    text: str
    name: str = ""
    model: str = ""
    kind: str = "daily"
    hour: int = 9
    minute: int = 0
    weekday: int = 0
    month: int = 0
    day: int = 0
    year: int = 0
    interval_minutes: int = 0
    expires_at: float = 0.0
    channel: str = "local"
    employee_id: str = ""
    sender: str = ""
    enabled: bool = True
    created_at: float = field(default_factory=time.time)
    last_run: float = 0.0
    runs: int = 0

    # ---------------------------------------------------------- 显示

    def when_text(self) -> str:
        hm = f"{self.hour:02d}:{self.minute:02d}"
        if self.kind == "interval":
            text = _interval_text(self.interval_minutes)
        elif self.kind == "daily":
            text = f"每天 {hm}"
        elif self.kind == "weekly":
            names = "一二三四五六日"
            text = f"每周{names[self.weekday] if 0 <= self.weekday < 7 else '?'} {hm}"
        else:
            text = (f"{self.year:04d}-" if self.year else "") + f"{self.month:02d}-{self.day:02d} {hm}"
        if self.expires_at:
            text += "，到 " + datetime.fromtimestamp(self.expires_at).strftime("%Y-%m-%d") + " 止"
        return text

    def title(self) -> str:
        name = (self.name or "").strip()
        if name:
            return name
        text = " ".join((self.text or "").split())
        return (text[:16] + "…") if len(text) > 16 else (text or f"定时任务 #{self.id}")

    def expired(self, now: datetime | None = None) -> bool:
        return bool(self.expires_at and (now or datetime.now()).timestamp() > self.expires_at)

    def next_run(self, now: datetime | None = None) -> datetime:
        now = now or datetime.now()
        if self.kind == "interval":
            step = max(1, int(self.interval_minutes or 1)) * 60
            anchor = self.last_run or self.created_at or now.timestamp()
            nxt = anchor + step
            if nxt <= now.timestamp():
                nxt += ((now.timestamp() - nxt) // step + 1) * step
            return datetime.fromtimestamp(nxt)
        base = now.replace(second=0, microsecond=0, hour=self.hour, minute=self.minute)
        if self.kind == "once":
            try:
                return base.replace(year=self.year or now.year, month=self.month, day=self.day)
            except ValueError:
                return base + timedelta(days=3650)
        if self.kind == "weekly":
            delta = (self.weekday - now.weekday()) % 7
            target = base + timedelta(days=delta)
            return target if target > now else target + timedelta(days=7)
        return base if base > now else base + timedelta(days=1)

    def is_due(self, now: datetime | None = None) -> bool:
        if not self.enabled:
            return False
        now = now or datetime.now()
        if self.expired(now):
            return False
        if self.kind == "interval":
            step = max(1, int(self.interval_minutes or 1)) * 60
            anchor = self.last_run or self.created_at or now.timestamp()
            return now.timestamp() - anchor >= step
        if self.kind == "once":
            try:
                target = now.replace(hour=self.hour, minute=self.minute,
                                     second=0, microsecond=0,
                                     year=self.year or now.year,
                                     month=self.month, day=self.day)
            except ValueError:
                return False
            return self.last_run < target.timestamp() and now >= target
        if self.kind == "weekly" and now.weekday() != self.weekday:
            return False
        today_point = now.replace(hour=self.hour, minute=self.minute,
                                  second=0, microsecond=0)
        return now >= today_point and self.last_run < today_point.timestamp()

    def describe(self) -> str:
        tail = "" if self.enabled else "   （已暂停）"
        if self.expired():
            tail += "   （已过期）"
        return f"#{self.id}  {self.when_text()}  {self.title()}  {self.text}{tail}"

    def to_dict(self) -> dict:
        data = asdict(self)
        data["title"] = self.title()
        data["when"] = self.when_text()
        data["expired"] = self.expired()
        try:
            data["next_run"] = self.next_run().strftime("%Y-%m-%d %H:%M")
        except (ValueError, OverflowError):
            data["next_run"] = ""
        data["expires"] = datetime.fromtimestamp(self.expires_at).strftime("%Y-%m-%d") if self.expires_at else ""
        return data


def _validate(schedule: Schedule) -> str:
    if not (schedule.text or "").strip():
        return "提示词不能为空 —— 到点要它做什么，得写清楚。"
    if len(schedule.text) > 4000:
        return "提示词太长了（最多 4000 字）。"
    if len((schedule.name or "").strip()) > 40:
        return "任务名字最多 40 字。"
    if len((schedule.model or "").strip()) > 200:
        return "模型名称太长了。"
    if schedule.kind not in _KINDS:
        return f"周期只能是 {'/'.join(_KINDS)} 之一。"
    try:
        if not 0 <= int(schedule.hour) <= 23 or not 0 <= int(schedule.minute) <= 59:
            return "小时要 0–23，分钟要 0–59。"
        if schedule.kind == "weekly" and not 0 <= int(schedule.weekday) <= 6:
            return "星期几要在周一~周日之间。"
        if schedule.kind == "once":
            if not 1 <= int(schedule.month) <= 12 or not 1 <= int(schedule.day) <= 31:
                return "月份或日期超出范围。"
            year = int(schedule.year or datetime.now().year)
            if not 1970 <= year <= 2100:
                return "年份要在 1970–2100 之间。"
            target = datetime(year, int(schedule.month), int(schedule.day),
                              int(schedule.hour), int(schedule.minute))
            if target.timestamp() <= time.time() and not schedule.last_run:
                return "单次任务的执行时间已经过去了，改一个将来的时间。"
        if schedule.kind == "interval" and not 1 <= int(schedule.interval_minutes) <= 60 * 24 * 30:
            return "间隔要 1 分钟到 30 天。"
        if schedule.expires_at and (not math.isfinite(float(schedule.expires_at)) or float(schedule.expires_at) <= time.time()):
            return "有效期已经过去了或格式无效，改一个将来的日期。"
        if schedule.expires_at:
            datetime.fromtimestamp(float(schedule.expires_at))
    except (TypeError, ValueError, OverflowError):
        return "时间或有效期格式不对。"
    known = _known_models()
    if schedule.model and known is not None and schedule.model not in known:
        return f"当前供应商没有「{schedule.model}」这个模型，从列表里选一个。"
    return ""


def _known_models() -> set[str] | None:
    try:
        from .ai.client import get_ai
        from .ai.providers import get_preset

        ai = get_ai()
        if ai.endpoint.provider_id == "custom":
            return None
        preset = get_preset(ai.endpoint.provider_id)
        names = {ai.endpoint.model} | set(getattr(ai.cfg, "fallback_models", []) or [])
        names.update(getattr(item, "id", "") for item in getattr(preset, "models", []) or [])
        return {name for name in names if name}
    except Exception:
        return None


class ScheduleStore:
    """单用户一份 JSON。"""

    def __init__(self, uid: str = "me") -> None:
        self.uid = uid
        self.path = TASKS_DIR / f"定时任务-{_safe(uid)}.json"
        self.items: list[Schedule] = []
        self.next_id = 1
        self.load()

    # ---------------------------------------------------------- 持久化

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            log.warning("定时任务文件损坏，已跳过：%s (%s)", self.path, exc)
            return
        self.next_id = int(raw.get("next_id", 1) or 1)
        for item in raw.get("items", []):
            try:
                d = {k: v for k, v in item.items() if k in Schedule.__dataclass_fields__}
                self.items.append(Schedule(**d))
            except (TypeError, ValueError):
                continue
        if self.items:
            self.next_id = max(self.next_id, max(s.id for s in self.items) + 1)

    def save(self) -> None:
        payload = {
            "uid": self.uid,
            "next_id": self.next_id,
            "items": [asdict(s) for s in self.items],
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    # ---------------------------------------------------------- 写

    def create(
        self, *, text: str, name: str = "", model: str = "", kind: str = "daily",
        hour: int = 9, minute: int = 0, weekday: int = 0, month: int = 0, day: int = 0,
        year: int = 0, interval_minutes: int = 0, expires_at: float = 0.0, channel: str = "local",
        employee_id: str = "", sender: str = "", enabled: bool = True,
    ) -> tuple[Schedule | None, str]:
        try:
            schedule = Schedule(
                id=self.next_id, text=(text or "").strip(), name=(name or "").strip(),
                model=(model or "").strip(), kind=(kind or "daily").strip().lower(),
                hour=int(hour or 0), minute=int(minute or 0), weekday=int(weekday or 0),
                month=int(month or 0), day=int(day or 0), year=int(year or 0),
                interval_minutes=int(interval_minutes or 0), expires_at=float(expires_at or 0.0),
                channel=channel or "local", employee_id=str(employee_id or "").strip(),
                sender=str(sender or "").strip(), enabled=bool(enabled),
            )
        except (TypeError, ValueError):
            return None, "时间、间隔或有效期格式不对。"
        error = _validate(schedule)
        if error:
            return None, error
        self.next_id += 1
        self.items.append(schedule)
        self.save()
        log.info("定时任务 +1（表单）  %s", schedule.describe())
        return schedule, ""

    def update(self, sid: int | str, **fields) -> tuple[Schedule | None, str]:
        current = self.find(sid)
        if current is None:
            return None, f"没有 #{sid} 这条定时任务"
        clean: dict[str, Any] = {}
        for key, value in fields.items():
            if value is None or key not in _EDITABLE:
                continue
            if key in {"hour", "minute", "weekday", "month", "day", "year", "interval_minutes", "expires_at"}:
                try:
                    value = float(value) if key == "expires_at" else int(value)
                except (TypeError, ValueError):
                    return None, f"{key} 要填数字"
            elif key in {"text", "name", "model", "kind", "channel", "employee_id"}:
                value = str(value).strip()
            clean[key] = value
        candidate = replace(current, **clean)
        candidate.kind = (candidate.kind or "daily").strip().lower()
        error = _validate(candidate)
        if error:
            return None, error
        self.items[self.items.index(current)] = candidate
        self.save()
        log.info("定时任务 更新  %s", candidate.describe())
        return candidate, ""

    def add(
        self,
        text: str,
        channel: str = "local",
        employee_id: str = "",
        sender: str = "",
    ) -> tuple[Schedule | None, str]:
        """从一句自然语言里解析出定时任务。"""
        text = (text or "").strip()
        if not text:
            return None, "要说清楚什么时候、做什么。例：新建定时任务 每天 9:00 汇总昨天的文件"

        for kind, pat in _PATTERNS:
            m = pat.match(text)
            if not m:
                continue
            try:
                if kind == "daily":
                    h, mi, body = int(m.group(1)), int(m.group(2) or 0), m.group(3)
                    s = Schedule(id=self.next_id, text=body.strip(),
                                 kind="daily", hour=h, minute=mi)
                elif kind == "weekly":
                    wd, h, mi, body = (_WEEKDAYS.get(m.group(1), 0),
                                       int(m.group(2)), int(m.group(3) or 0), m.group(4))
                    s = Schedule(id=self.next_id, text=body.strip(), kind="weekly",
                                 hour=h, minute=mi, weekday=wd)
                else:
                    mo, d, h, mi, body = (int(m.group(1)), int(m.group(2)),
                                          int(m.group(3)), int(m.group(4) or 0), m.group(5))
                    s = Schedule(id=self.next_id, text=body.strip(), kind="once",
                                 hour=h, minute=mi, month=mo, day=d)
            except (ValueError, IndexError):
                continue

            if not (0 <= s.hour <= 23 and 0 <= s.minute <= 59):
                return None, f"时间不对：{s.hour}:{s.minute:02d}。小时要 0-23，分钟要 0-59。"
            if not s.text:
                return None, "只说了时间，没说做什么。"
            if not (1 <= s.weekday <= 6 or s.kind != "weekly"):
                pass
            error = _validate(s)
            if error:
                return None, error

            s.channel = channel or "local"
            s.employee_id = str(employee_id or "").strip()
            s.sender = str(sender or "").strip()
            self.next_id += 1
            self.items.append(s)
            self.save()
            log.info("定时任务 +1  %s", s.describe())
            return s, ""

        return None, (
            "没看懂这个时间。支持这几种写法：\n\n"
            "  ▸ 新建定时任务 每天 9:00 汇总昨天的文件\n"
            "  ▸ 新建定时任务 每天 09:30 看看电脑状态\n"
            "  ▸ 新建定时任务 每周一 9:00 把销售表按地区汇总\n"
            "  ▸ 新建定时任务 10-15 14:00 提醒我交材料"
        )

    def remove(self, sid: int) -> Schedule | None:
        s = self.find(sid)
        if s is None:
            return None
        self.items.remove(s)
        self.save()
        return s

    def toggle(self, sid: int) -> Schedule | None:
        s = self.find(sid)
        if s is None:
            return None
        s.enabled = not s.enabled
        self.save()
        return s

    def mark_run(self, sid: int) -> None:
        s = self.find(sid)
        if s is None:
            return
        s.last_run = time.time()
        s.runs += 1
        if s.kind == "once":
            s.enabled = False       # 一次性任务跑完自动停
        self.save()

    # ---------------------------------------------------------- 读

    def find(self, sid: int | str) -> Schedule | None:
        try:
            n = int(str(sid).lstrip("#"))
        except ValueError:
            return None
        for s in self.items:
            if s.id == n:
                return s
        return None

    def due(self, now: datetime | None = None) -> list[Schedule]:
        now = now or datetime.now()
        return [s for s in self.items if s.is_due(now)]

    def count(self) -> int:
        return len(self.items)

    def active_count(self) -> int:
        return sum(1 for s in self.items if s.enabled)

    def summary(self) -> str:
        if not self.items:
            return "还没有定时任务"
        return f"{self.active_count()} 个启用 · 共 {len(self.items)} 个"


def _safe(uid: str) -> str:
    return re.sub(r"[^0-9A-Za-z_\u4e00-\u9fff-]", "_", uid or "")[:64] or "me"


_stores: dict[str, ScheduleStore] = {}


def get_schedules(uid: str = "me") -> ScheduleStore:
    if uid not in _stores:
        _stores[uid] = ScheduleStore(uid)
    return _stores[uid]


def all_schedules() -> list[ScheduleStore]:
    """返回进程内及磁盘上所有用户的任务仓库。"""
    stores = dict(_stores)
    try:
        for path in TASKS_DIR.glob("定时任务-*.json"):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                uid = str(raw.get("uid") or "").strip()
            except Exception:  # noqa: BLE001
                uid = ""
            if uid:
                stores.setdefault(uid, get_schedules(uid))
    except OSError:
        pass
    return list(stores.values())


__all__ = ["Schedule", "ScheduleStore", "TICK_SECONDS", "get_schedules", "all_schedules"]
