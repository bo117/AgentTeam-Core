"""长期记忆库。

为什么不直接上向量库
--------------------
微信助理的对话量小（单用户几百条记忆封顶），上 embedding 要引入模型调用、
网络依赖和额外延迟，性价比很低。这里用「字符 bigram 重合 + 重要度 + 时近性」
的轻量打分，中文场景实测够用，而且**完全离线、零延迟**。
真需要语义检索时，`retrieve()` 是唯一入口，换成向量召回不影响其他模块。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..config import MEMORY_DIR
from ..logging_setup import get_logger

log = get_logger("memory")

_PUNCT = re.compile(
    r"[\s\u3000，。！？、；：\u201c\u201d\u2018\u2019（）《》【】"
    r",.!?;:()\[\]{}<>\"'`~@#$%^&*+=|\\/—-]+"
)
_ASCII = re.compile(r"[a-zA-Z0-9_]+")

KIND_LABELS = {
    "preference": "偏好",
    "fact": "事实",
    "trigger": "情绪触发",
    "boundary": "边界",
    "profile": "档案",
}


@dataclass
class MemoryEntry:
    id: str
    kind: str
    text: str
    importance: int = 3
    created_at: float = field(default_factory=time.time)
    last_used: float = 0.0
    hits: int = 0

    def label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind)


def _tokens(text: str) -> set[str]:
    """中文用 bigram，英文数字用整词。够鲁棒，且不需要分词器。"""
    t = _PUNCT.sub(" ", text.lower())
    out: set[str] = set()
    for word in _ASCII.findall(t):
        out.add(word)
    zh = _PUNCT.sub("", text)
    for i in range(len(zh) - 1):
        pair = zh[i : i + 2]
        if all("\u4e00" <= c <= "\u9fff" for c in pair):
            out.add(pair)
    return out


class MemoryStore:
    """单用户一份 JSON。文件放在 data/memory/{uid}.json，用户可手工编辑。"""

    def __init__(self, uid: str) -> None:
        self.uid = uid
        self.path = MEMORY_DIR / f"{self._safe(uid)}.json"
        self.entries: list[MemoryEntry] = []
        self.profile: dict[str, str] = {}
        self.load()

    @staticmethod
    def _safe(uid: str) -> str:
        return re.sub(r"[^0-9A-Za-z_\u4e00-\u9fff-]", "_", uid)[:64] or "anonymous"

    # ---------------------------------------------------------- 持久化

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            log.warning("记忆文件损坏，已跳过：%s (%s)", self.path, exc)
            return
        self.profile = raw.get("profile", {}) or {}
        self.entries = []
        for e in raw.get("entries", []):
            try:
                self.entries.append(
                    MemoryEntry(
                        id=e.get("id") or uuid.uuid4().hex[:8],
                        kind=e.get("kind", "fact"),
                        text=e.get("text", "").strip(),
                        importance=int(e.get("importance", 3)),
                        created_at=float(e.get("created_at", time.time())),
                        last_used=float(e.get("last_used", 0.0)),
                        hits=int(e.get("hits", 0)),
                    )
                )
            except Exception:  # noqa: BLE001
                continue

    def save(self) -> None:
        payload = {
            "uid": self.uid,
            "updated_at": time.time(),
            "profile": self.profile,
            "entries": [asdict(e) for e in self.entries],
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    # ---------------------------------------------------------- 写入

    def add(self, kind: str, text: str, importance: int = 3) -> MemoryEntry | None:
        text = (text or "").strip()
        if len(text) < 2:
            return None
        norm = _PUNCT.sub("", text.lower())
        for e in self.entries:
            if _PUNCT.sub("", e.text.lower()) == norm:
                e.importance = max(e.importance, importance)
                e.last_used = time.time()
                self.save()
                return e
        entry = MemoryEntry(
            id=uuid.uuid4().hex[:8],
            kind=kind if kind in KIND_LABELS else "fact",
            text=text,
            importance=max(1, min(5, importance)),
        )
        self.entries.append(entry)
        # 控制体积：超过 500 条时淘汰「低重要度 + 久未使用」
        if len(self.entries) > 500:
            self.entries.sort(key=lambda e: (e.importance, e.last_used, e.created_at), reverse=True)
            self.entries = self.entries[:400]
        self.save()
        log.info("记忆 +1 [%s] %s", entry.kind, text[:40])
        return entry

    def add_many(self, items: list[dict]) -> int:
        n = 0
        for it in items or []:
            if not isinstance(it, dict):
                continue
            if self.add(
                str(it.get("kind", "fact")),
                str(it.get("text", "")),
                int(it.get("importance", 3) or 3),
            ):
                n += 1
        return n

    def set_profile(self, key: str, value: str) -> None:
        self.profile[key] = value.strip()
        self.save()

    def forget(self, keyword: str) -> int:
        before = len(self.entries)
        self.entries = [e for e in self.entries if keyword not in e.text]
        removed = before - len(self.entries)
        if removed:
            self.save()
        return removed

    # ---------------------------------------------------------- 读取

    def retrieve(self, query: str, topk: int = 8) -> list[MemoryEntry]:
        """返回与当前话题最相关的记忆。

        策略：boundary（边界）永远带出；高重要度（>=4）永远带出；
        其余按 bigram 重合度打分补齐。
        """
        if not self.entries:
            return []

        qtok = _tokens(query)
        now = time.time()
        pinned: list[MemoryEntry] = []
        scored: list[tuple[float, MemoryEntry]] = []

        for e in self.entries:
            etok = _tokens(e.text)
            overlap = len(qtok & etok)
            # 中文 bigram 命中 1 个就很相关了，权重给足
            sim = overlap / max(1.0, (len(qtok) ** 0.5) * (len(etok) ** 0.5) ** 0.5)
            recency = 1.0 / (1.0 + (now - max(e.created_at, e.last_used)) / 86400.0 / 30.0)
            score = sim * 4.0 + e.importance * 0.5 + recency * 0.5

            if e.kind == "boundary" or e.importance >= 4:
                pinned.append(e)
            scored.append((score, e))

        scored.sort(key=lambda x: x[0], reverse=True)
        out: list[MemoryEntry] = []
        seen: set[str] = set()
        for e in pinned:
            if e.id not in seen:
                out.append(e)
                seen.add(e.id)
        for _, e in scored:
            if len(out) >= topk:
                break
            if e.id not in seen:
                out.append(e)
                seen.add(e.id)

        for e in out:
            e.last_used = now
            e.hits += 1
        if out:
            self.save()
        return out

    def to_prompt_block(self, query: str, topk: int = 8) -> str:
        """把记忆渲染成塞进 System Prompt 的文本块。"""
        lines: list[str] = []
        if self.profile:
            for k, v in self.profile.items():
                lines.append(f"- 【{k}】{v}")
        for e in self.retrieve(query, topk):
            lines.append(f"- 【{e.label()}】{e.text}")
        if not lines:
            return "（还没有关于这个用户的记忆。自然对话中慢慢了解。）"
        return "\n".join(lines)

    def summary(self) -> str:
        if not self.entries:
            return "记忆库是空的。"
        by_kind: dict[str, int] = {}
        for e in self.entries:
            by_kind[e.label()] = by_kind.get(e.label(), 0) + 1
        parts = "、".join(f"{k} {v} 条" for k, v in by_kind.items())
        return f"共 {len(self.entries)} 条记忆（{parts}）"

    def recent(self, n: int = 10) -> list[MemoryEntry]:
        return sorted(self.entries, key=lambda e: e.created_at, reverse=True)[:n]


# ------------------------------------------------------------------ 单例池

_stores: dict[str, MemoryStore] = {}


def get_memory(uid: str) -> MemoryStore:
    if uid not in _stores:
        _stores[uid] = MemoryStore(uid)
    return _stores[uid]


def list_memory_files() -> list[Path]:
    return sorted(MEMORY_DIR.glob("*.json"))
