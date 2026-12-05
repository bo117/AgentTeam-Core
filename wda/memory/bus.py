"""多员工共享上下文总线（黑板）。

为什么不是「共享上下文」
------------------------
项目原来有一条硬结论：子 Agent 不共享上下文，只共享文件系统。
理由是「共享上下文会让一个 Agent 的错误判断污染另一个」——这是对的。

但企业协同又必须让多个员工看到同一批事实，否则：
  ▸ 采购算出总价 61462，财务还在用 54392，汇总时对不上
  ▸ 客服说「库存不足」，仓储说「有货」，谁也不知道该信谁
  ▸ 同一个客户被三个员工各问一遍同样的问题

所以要区分**两种东西**：

  ▸ 推理过程（chain of thought）—— **绝不共享**。那是各家的私货，
    共享出去等于让别人的猜测变成自己的前提。
  ▸ 事实与结论（fact / decision / artifact / risk）—— **必须共享**，
    而且必须能追溯是谁说的、依据是什么、什么时候说的。

这个模块只做后者。它是一块**黑板**，不是一份共享的大脑。

冲突怎么处理
------------
两个人给出同一个键的不同值，`facts()` **不会静默取最后一个**。
那样做的话，谁后写谁对，而用户永远不知道曾经有过分歧。
这里的做法是：两条都留着，标 `conflict=True`，并把双方都列出来。
上层看到冲突可以决定问人、或者按证据强弱取一个 —— 但**不能假装没分歧**。

存储
----
``<空间>/.context/bus.json``，原子落盘（复用 contracts.atomic_write_json）。
按空间隔离：不同项目的黑板互不可见，避免 A 项目的结论污染 B 项目。

已知代价（实测，别当成没问题）
----------------------------
每次 ``post()`` 都会整份重写 JSON，条目接近上限（2000）时单次约 20-30ms，
所以连续写入 2500 条的实测总耗时约 70 秒。这个量级对「一次任务写几十条」
完全够用，但如果哪天要做**高频写入**（几百条/秒的遥测类数据），
必须换成追加日志 + 定期压实，否则会成为瓶颈。这里不做提前优化，
但把它写下来，免得后来的人以为写不进去是自己的问题。
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

from ..contracts import atomic_write_json, new_id, read_json
from ..logging_setup import get_logger

log = get_logger("memory.bus")

#: 允许的条目类型。收窄是有意的 —— 类型一多就会有人往里塞自由文本，
#: 那块黑板就退化成聊天记录了，没人会去读。
KIND_FACT = "fact"           # 可核对的事实（带数值/引用）
KIND_DECISION = "decision"   # 已定的决策
KIND_ARTIFACT = "artifact"   # 产物位置
KIND_RISK = "risk"           # 风险与阻塞
KIND_QUESTION = "question"   # 待确认的问题

KINDS = (KIND_FACT, KIND_DECISION, KIND_ARTIFACT, KIND_RISK, KIND_QUESTION)

KIND_LABEL = {
    KIND_FACT: "事实",
    KIND_DECISION: "决策",
    KIND_ARTIFACT: "产物",
    KIND_RISK: "风险",
    KIND_QUESTION: "待确认",
}

MAX_ENTRIES = 2000

#: 条目状态。**未审阅的员工结论不是事实** —— 这是主管/执行者分工的落点：
#: 员工干完只提交汇报，主管（或独立审阅）通过后才升级成 approved，
#: 别的员工才看得到。旧数据没有 status，按「主管写的=approved、
#: 员工结论=reported」迁移，见 :meth:`ContextBus.load`。
STATUS_APPROVED = "approved"
STATUS_REPORTED = "reported"
STATUSES = (STATUS_APPROVED, STATUS_REPORTED)

STATUS_LABEL = {
    STATUS_APPROVED: "已批准",
    STATUS_REPORTED: "未审阅",
}

#: 可见范围。空列表 = 全局（所有员工都能看到），见 MetaGPT 的
#: ``Message.send_to`` + 角色 ``watch``：消息可以广播，但每个角色
#: 只取自己订阅的那部分，而不是所有上下文都往一个人的窗口里塞。
AUDIENCE_ALL = "all"
AUDIENCE_SUPERVISOR = "supervisor"


@dataclass
class Entry:
    """黑板上的一条。"""

    id: str
    kind: str
    text: str
    #: 结构化键。同 kind + 同 key 视为在说同一件事 —— 冲突检测靠它。
    key: str = ""
    #: 结构化值（字符串化）。有 key 时用来比对
    value: str = ""
    #: 谁写的（员工 id 或 "主 Agent"）
    by: str = ""
    at: float = field(default_factory=time.time)
    #: 依据：文件路径、引用、命令输出摘要
    evidence: str = ""
    #: 0-1。低的会被 digest 排在后面
    confidence: float = 0.8
    #: 归属任务，便于回放「这次协同里发生了什么」
    task_id: str = ""
    tags: list[str] = field(default_factory=list)
    #: 见 :data:`STATUSES`。只有 approved 会进入员工的共享上下文。
    status: str = STATUS_APPROVED
    #: 来自哪个板块 / 哪一批协作，便于主管按批次追责与回滚。
    board: str = ""
    batch: str = ""
    #: 批准依据（审阅结论、主管拍板），为空表示人工/历史写入。
    approved_by: str = ""
    #: 可见范围：空=全局；``all``=全部；``supervisor``=仅主管；
    #: 其余值按板块 id 定向。员工读板时按自己的板块过滤。
    audience: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ContextBus:
    """一个空间一块黑板。"""

    def __init__(self, space_dir: str | Path, *, space_id: str = "") -> None:
        self.root = Path(space_dir)
        self.space_id = space_id or self.root.name
        self.path = self.root / ".context" / "bus.json"
        self.entries: list[Entry] = []
        self.load()

    # ---------------------------------------------------------- 持久化

    def load(self) -> None:
        raw = read_json(self.path, default=None)
        if not isinstance(raw, dict):
            return
        self.entries = []
        for item in raw.get("entries") or []:
            if not isinstance(item, dict):
                continue
            try:
                kind = str(item.get("kind") or KIND_FACT)
                if kind not in KINDS:
                    continue
                key = str(item.get("key") or "")[:200]
                status = str(item.get("status") or "").strip()
                if status not in STATUSES:
                    # 旧数据迁移：历史上员工结论是自动写成 fact 的，
                    # 那些必须降成「未审阅」，否则一次升级就把旧的污染
                    # 继续当成事实发给所有员工。主管/人工写的保持批准。
                    status = STATUS_REPORTED if (kind == KIND_FACT
                                                 and key.startswith("结论:")) else STATUS_APPROVED
                self.entries.append(Entry(
                    id=str(item.get("id") or new_id("ctx")),
                    kind=kind,
                    text=str(item.get("text") or "")[:4000],
                    key=key,
                    value=str(item.get("value") or "")[:2000],
                    by=str(item.get("by") or "")[:120],
                    at=float(item.get("at") or time.time()),
                    evidence=str(item.get("evidence") or "")[:1000],
                    confidence=_clamp01(item.get("confidence", 0.8)),
                    task_id=str(item.get("task_id") or "")[:200],
                    tags=[str(t)[:60] for t in (item.get("tags") or [])][:12],
                    status=status,
                    board=str(item.get("board") or "")[:80],
                    batch=str(item.get("batch") or "")[:120],
                    approved_by=str(item.get("approved_by") or "")[:120],
                    audience=_audience(item.get("audience")),
                ))
            except (TypeError, ValueError):
                # 单条坏记录不许拖垮整块黑板
                continue

    def save(self) -> None:
        self._trim()
        atomic_write_json(self.path, {
            "schema_version": 1,
            "space_id": self.space_id,
            "updated_at": time.time(),
            "entries": [e.to_dict() for e in self.entries],
        })

    def _trim(self) -> None:
        """超过上限时裁掉低价值条目，**但绝不裁掉还没解决的问题**。

        >> 这里原来有一个自己拆自己台的 bug <<
        旧实现是「按 置信度+时间 排序，取前 2000 条」。看起来合理，实际后果是：
        一条低置信的待核实分歧（比如仓储说库存 100、销售说 12），
        会被后面涌入的高置信日常事实挤掉 —— 连同两个值一起消失，
        `digest()` 里的「有分歧」也没了。
        于是这个模块存在的唯一理由（分歧必须显式保留）被它自己的保洁逻辑
        静默废掉了。实测：写入 2500 条无关事实后，冲突数从 1 变成 0。

        现在的规则：
          · 参与冲突的事实 —— 保护，不裁
          · 决策与风险 —— 保护，它们数量少且是结论
          · 其余按 置信度、时间 排序裁
          · 保护项本身超限时才动它们，并**记警告**（掩盖不了就得说出来）
        """
        if len(self.entries) <= MAX_ENTRIES:
            return

        conflicted = {k for k, v in self.facts().items() if v.get("conflict")}

        def protected(entry: Entry) -> bool:
            if entry.kind in (KIND_DECISION, KIND_RISK, KIND_QUESTION):
                return True
            return entry.kind == KIND_FACT and bool(entry.key) and entry.key in conflicted

        keep = [e for e in self.entries if protected(e)]
        rest = [e for e in self.entries if not protected(e)]
        rest.sort(key=lambda e: (e.confidence, e.at), reverse=True)

        if len(keep) > MAX_ENTRIES:
            # 保护项自己就超过了上限：只能按价值裁，但必须留痕。
            # 静默裁掉冲突，比裁掉普通事实严重得多。
            log.warning(
                "共享上下文超限且冲突/决策条目已达 %d 条（上限 %d），"
                "将按置信度裁剪，可能丢失待核实的分歧",
                len(keep), MAX_ENTRIES,
            )
            keep.sort(key=lambda e: (e.confidence, e.at), reverse=True)
            keep = keep[:MAX_ENTRIES]
            rest = []

        room = max(0, MAX_ENTRIES - len(keep))
        dropped = len(rest) - room
        if dropped > 0:
            log.info("共享上下文裁剪：保护 %d 条，裁掉 %d 条低价值记录",
                     len(keep), dropped)
        self.entries = keep + rest[:room]

    # ---------------------------------------------------------- 写

    def post(
        self,
        kind: str,
        text: str,
        *,
        key: str = "",
        value: Any = "",
        by: str = "",
        evidence: str = "",
        confidence: float = 0.8,
        task_id: str = "",
        tags: Iterable[str] | None = None,
        status: str = STATUS_APPROVED,
        board: str = "",
        batch: str = "",
        approved_by: str = "",
        audience: Iterable[str] | None = None,
    ) -> Entry:
        """往黑板上写一条。

        >> 同一个人重复写同样内容不重复记 <<
        重试、轮询、子任务重启都会让同一条事实被写很多遍。
        不查重的话黑板会被重复项淹没，digest 里全是废话。

        >> 状态只升不降 <<
        同一条汇报先以 ``reported`` 写入，审阅通过后再以 ``approved``
        写一次：命中旧条目就升级，不产生两条互相打架的记录。
        反过来，已批准的条目不会被一条迟到的汇报降级。
        """
        from ..collab import redact

        kind = str(kind or KIND_FACT)
        if kind not in KINDS:
            raise ValueError(f"未知的条目类型：{kind}（允许：{'、'.join(KINDS)}）")
        text = redact(str(text or "")).strip()
        if not text:
            raise ValueError("条目内容不能为空")
        status = str(status or STATUS_APPROVED).strip()
        if status not in STATUSES:
            raise ValueError(f"未知的条目状态：{status}（允许：{'、'.join(STATUSES)}）")

        value_text = redact(_stringify(value))[:2000]
        norm_key = str(key or "").strip()[:200]
        norm_by = str(by or "").strip()[:120]
        aud = _audience(audience)

        # >> 决策按「作者 + 键」覆盖 <<
        # 方向改了却留两条互相打架的决策，下一轮员工会各按各的做。
        # 同一个人（主管）对同一件事改主意，就应该是覆盖，不是追加。
        if kind == KIND_DECISION and norm_key:
            for existing in reversed(self.entries):
                if (existing.kind == kind and existing.by == norm_by
                        and existing.key == norm_key):
                    # 已批准的决策不能被一条迟到的汇报改写/降级。
                    if existing.status == STATUS_APPROVED and status != STATUS_APPROVED:
                        return existing
                    existing.text = text[:4000]
                    existing.value = value_text
                    existing.at = time.time()
                    existing.evidence = redact(evidence)[:1000]
                    existing.status = status
                    existing.approved_by = str(approved_by or "")[:120]
                    if aud:
                        existing.audience = aud
                    self.save()
                    return existing

        # 同一作者、同类型、同键、同值 → 视为重复写入，更新时间但不新增
        for existing in self.entries:
            if (existing.kind == kind and existing.by == norm_by
                    and existing.key == norm_key and existing.value == value_text):
                existing.at = time.time()
                existing.text = text[:4000]
                if aud:
                    existing.audience = aud
                if status == STATUS_APPROVED and existing.status != STATUS_APPROVED:
                    existing.status = STATUS_APPROVED
                    existing.approved_by = str(approved_by or "")[:120]
                self.save()
                return existing

        entry = Entry(
            id=new_id("ctx"),
            kind=kind,
            text=text[:4000],
            key=norm_key,
            value=value_text,
            by=norm_by,
            at=time.time(),
            evidence=redact(evidence)[:1000],
            confidence=_clamp01(confidence),
            task_id=str(task_id or "")[:200],
            tags=[str(t)[:60] for t in (tags or [])][:12],
            status=status,
            board=str(board or "")[:80],
            batch=str(batch or "")[:120],
            approved_by=str(approved_by or "")[:120],
            audience=aud,
        )
        self.entries.append(entry)
        self.save()
        log.info("黑板 +1 [%s] %s%s", kind, (norm_key + "=") if norm_key else "", text[:40])
        return entry

    # ---------------------------------------------------------- 读

    def entries_of(
        self,
        kind: str = "",
        *,
        tag: str = "",
        by: str = "",
        status: str = "",
        audience: str = "",
        limit: int = 200,
    ) -> list[Entry]:
        rows = list(self.entries)
        if audience:
            rows = [e for e in rows if _visible(e, audience)]
        if kind:
            rows = [e for e in rows if e.kind == kind]
        if tag:
            rows = [e for e in rows if tag in e.tags]
        if by:
            rows = [e for e in rows if e.by == by]
        if status:
            rows = [e for e in rows if e.status == status]
        rows.sort(key=lambda e: e.at, reverse=True)
        return rows[:max(1, limit)]

    def facts(self, *, audience: str = "") -> dict[str, dict[str, Any]]:
        """按 key 归并事实，冲突显式标出来。

        返回 ``{key: {"value": ..., "conflict": bool, "sources": [...]}}``。
        **不静默取最后一个** —— 谁后写谁对会让用户永远不知道曾经有分歧。
        ``audience`` 非空时只统计该角色看得到的条目。
        """
        grouped: dict[str, list[Entry]] = {}
        for e in self.entries:
            # 未审阅的汇报不参与「事实」与冲突判定：它只是某个人说的，
            # 还不能拿来当别人做事的依据。
            if e.kind != KIND_FACT or not e.key or e.status != STATUS_APPROVED:
                continue
            if not _visible(e, audience):
                continue
            grouped.setdefault(e.key, []).append(e)

        out: dict[str, dict[str, Any]] = {}
        for key, rows in grouped.items():
            rows.sort(key=lambda e: e.at, reverse=True)
            latest = rows[0]
            distinct = {e.value for e in rows if e.value}
            out[key] = {
                "value": latest.value,
                "text": latest.text,
                "conflict": len(distinct) > 1,
                "sources": [
                    {"by": e.by, "value": e.value, "at": e.at,
                     "evidence": e.evidence, "confidence": e.confidence}
                    for e in rows[:6]
                ],
            }
        return out

    def conflicts(self, *, audience: str = "") -> list[dict[str, Any]]:
        """只返回有分歧的事实。上层可以据此决定问人还是取信证据强的那个。"""
        return [
            {"key": k, **v}
            for k, v in self.facts(audience=audience).items()
            if v.get("conflict")
        ]

    def digest(self, *, max_chars: int = 2000, kinds: Iterable[str] | None = None,
               include_reported: bool = False, audience: str = "") -> str:
        """压成一段可以塞进提示词的共享上下文。

        >> 冲突必须出现在这段文字里 <<
        如果 digest 只报「唯一真相」，模型就会当成确定事实去做，
        而分歧被藏在了 JSON 里没人看。所以冲突条目要显式标出来，
        并要求上层在回答里说明。

        >> 默认只发已批准条目 <<
        这是「主管定方向」的结构保证：员工 A 没审阅的结论，
        不会变成员工 B 的前提。主管自己看板时可以把
        ``include_reported`` 打开，但那段会被明确标成「未审阅」。

        排序：冲突优先 → 高置信 → 新。低价值的不占预算。
        """
        wanted = set(kinds or (KIND_FACT, KIND_DECISION, KIND_ARTIFACT, KIND_RISK))
        facts = self.facts(audience=audience)
        lines: list[str] = []

        # 1. 冲突先报
        for key, info in facts.items():
            if not info["conflict"]:
                continue
            desc = "；".join(
                f"{s['by'] or '?'} 说 {s['value'] or s['text'][:30]}"
                for s in info["sources"][:4]
            )
            lines.append(f"- [有分歧] {key}：{desc}（不要当成确定事实，需要确认）")

        # 2. 其余按类型
        for kind in (KIND_DECISION, KIND_FACT, KIND_ARTIFACT, KIND_RISK):
            if kind not in wanted:
                continue
            rows = [e for e in self.entries_of(kind, status=STATUS_APPROVED,
                                               audience=audience)
                    if not (kind == KIND_FACT and e.key
                            and facts.get(e.key, {}).get("conflict"))]
            if not rows:
                continue
            lines.append(f"\n【{KIND_LABEL[kind]}】")
            for e in rows[:10]:
                who = f"（{e.by}）" if e.by else ""
                ev = f"  ← {e.evidence}" if e.evidence else ""
                body = e.text
                if e.key and e.value:
                    body = f"{e.key} = {e.value}" + (f" —— {e.text}" if e.text != e.value else "")
                lines.append(f"- {body}{who}{ev}")

        # 3. 未审阅汇报（默认不出现；打开时要明确标注不可当结论用）
        if include_reported:
            pending = self.entries_of(status=STATUS_REPORTED, audience=audience,
                                      limit=20)
            if pending:
                lines.append("\n【未审阅汇报（不能当作事实，需主管确认）】")
                for e in pending[:10]:
                    who = f"（{e.by}）" if e.by else ""
                    lines.append(f"- {e.text[:300]}{who}")

        if not lines:
            return ""

        text = "\n".join(lines).strip()
        if len(text) <= max_chars:
            return text
        # 截断要留话说清楚，不能让模型以为这就是全部
        return text[:max_chars] + f"\n（共享上下文已截断，原长 {len(text)} 字）"

    def snapshot(self) -> dict[str, Any]:
        """给界面/审计用的完整快照。"""
        facts = self.facts()
        return {
            "space_id": self.space_id,
            "path": str(self.path),
            "count": len(self.entries),
            "by_kind": {
                KIND_LABEL[k]: sum(1 for e in self.entries if e.kind == k)
                for k in KINDS
            },
            "by_status": {
                STATUS_LABEL[s]: sum(1 for e in self.entries if e.status == s)
                for s in STATUSES
            },
            "facts": facts,
            "conflicts": [k for k, v in facts.items() if v["conflict"]],
            "recent": [e.to_dict() for e in self.entries_of(limit=40)],
            "reported": [e.to_dict() for e in self.entries_of(status=STATUS_REPORTED, limit=20)],
        }

    def clear(self, kind: str = "") -> int:
        """清空（或按类型清）。返回删掉多少条。"""
        before = len(self.entries)
        if kind:
            self.entries = [e for e in self.entries if e.kind != kind]
        else:
            self.entries = []
        removed = before - len(self.entries)
        if removed:
            self.save()
        return removed


def _audience(value: Any) -> list[str]:
    """规范化可见范围。空=全局；去重、限长，防止模型塞一大串。"""
    if value is None:
        return []
    if isinstance(value, str):
        items = value.split(",")
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        items = [value]
    out: list[str] = []
    for item in items:
        text = str(item or "").strip()[:40]
        if text and text not in out:
            out.append(text)
    return out[:12]


def _visible(entry: Entry, audience: str) -> bool:
    """员工 ``audience`` 能不能看到这条。

    ``audience`` 为空 = 主管/审计视角，不做过滤（要能看到全局）。
    条目没有 audience = 全局；带 ``all`` 也是全局；
    带 ``supervisor`` 的只有主管能看到。
    """
    if not audience:
        return True
    if not entry.audience:
        return True
    if AUDIENCE_ALL in entry.audience:
        return True
    return audience in entry.audience


def _clamp01(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.8
    return min(1.0, max(0.0, number))


def _stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value[:2000]
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        # >> 有效位不能用 .6g <<
        # .6g 只有 6 位有效数字，61462.96 会被压成 61463 ——
        # 金额场景下这是**直接算错钱**，而且黑板上的值和模型说的值对不上，
        # 冲突检测会误判成「两个不同值」。用 .15g：既能吃掉
        # 61462.96000000001 这种浮点噪声，又不丢真实精度。
        return f"{float(value):.15g}"
    return str(value)[:2000]


# ------------------------------------------------------------------ 单例池

_buses: dict[str, ContextBus] = {}


def get_bus(space_id: str, space_dir: str | Path) -> ContextBus:
    """同一空间同一实例，避免两个子 Agent 各写一份互相覆盖。"""
    key = f"{space_id}::{Path(space_dir).resolve()}"
    if key not in _buses:
        _buses[key] = ContextBus(space_dir, space_id=space_id)
    return _buses[key]


def reset_buses() -> None:
    """测试用：清掉单例，强制重新读盘。"""
    _buses.clear()


__all__ = [
    "AUDIENCE_ALL",
    "AUDIENCE_SUPERVISOR",
    "ContextBus",
    "Entry",
    "STATUSES",
    "STATUS_APPROVED",
    "STATUS_LABEL",
    "STATUS_REPORTED",
    "KIND_ARTIFACT",
    "KIND_DECISION",
    "KIND_FACT",
    "KIND_LABEL",
    "KIND_QUESTION",
    "KIND_RISK",
    "KINDS",
    "get_bus",
    "reset_buses",
]
