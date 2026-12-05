"""全局档案 —— 用户手写的硬性规定，每次干活前无条件读一遍。

它和「长期记忆」的区别（两个都要有，别合并）
------------------------------------------
    长期记忆 memory/store.py      关于**人**：偏好、事实、情绪触发点
                                   AI 自动抽取 · 模糊 · 相关时才召回

    全局档案 profile.py           关于**规矩**：权限、网关、插件、画像
                                   **用户手写** · 精确 · 每次无条件全读

为什么必须是 Markdown
--------------------
用户的心智模型是「我在备忘录里写一条」。所以文件就是 ``data/profile/<uid>.md``，
可以直接用记事本打开改，程序按二级标题切成小节。
改完**不用重启** —— 每次注入 prompt 前都会检查 mtime，变了就重新解析。

这一条是关键：用户的原话是
    「每次它在文件夹里开始工作之前，都会读一遍这个记忆。
      这样我的启动方式就不用 .bat，而是用 .py 了」

所以 ``render()`` 被接进了**所有** System Prompt：
普通对话 / 情感陪伴 / 办公规划 / 结果校验 / 系统指令解析。
"""

from __future__ import annotations

import re
import time
from pathlib import Path

from .config import PROFILE_DIR, get_config
from .logging_setup import get_logger

log = get_logger("profile")

# ---------------------------------------------------------------- 小节定义

#: 规范小节名 -> 别名。用户写哪个都认。
SECTION_ALIASES: dict[str, tuple[str, ...]] = {
    "人物画像": ("人物画像", "画像", "简介", "我是谁", "关于我", "用户画像"),
    "偏好": ("偏好", "习惯", "喜好", "我的习惯", "工作习惯"),
    "操作电脑的权限": ("操作电脑的权限", "权限", "电脑权限", "安全", "红线"),
    "插件": ("插件", "技能", "插件与技能", "要用的插件"),
    "模型网关": ("模型网关", "网关", "模型", "接入", "API"),
    "备注": ("备注", "其他", "杂项", "记一下"),
}

_ALIAS_TO_CANON: dict[str, str] = {}
for _canon, _aliases in SECTION_ALIASES.items():
    for _a in _aliases:
        _ALIAS_TO_CANON[_a.strip().lower()] = _canon

#: 小节在 prompt 里的排列顺序（权限放前面 —— 它最硬）
SECTION_ORDER = ["人物画像", "偏好", "操作电脑的权限", "模型网关", "插件", "备注"]

#: 小节标题行的说明文字，写进模板让用户知道该填什么
SECTION_HINTS = {
    "人物画像": "我是谁、做什么的、习惯怎么沟通。例：做前端，讨厌啰嗦，要结论。",
    "偏好": "凡是「我希望它怎么做」的规矩都写这儿。例：启动方式别用 .bat，用 .py。",
    "操作电脑的权限": "能做什么、不能做什么。例：禁止安装软件和改注册表；关机必须先问。",
    "模型网关": "走哪个网关、有什么访问限制。例：只许走内网网关；含客户名单的内容不许出外网。",
    "插件": "每次开工要自动加载哪些技能。例：每次加载：提示词优化",
    "备注": "零碎的、不属于上面任何一类的记录。",
}

#: 权限小节里「禁止」类写法的前缀
_DENY_PREFIX = re.compile(
    r"^\s*[-*]?\s*(?:禁止|不要|不允许|禁用|别用|禁止使用|不能)\s*[:：]?\s*(.+)$"
)
#: 插件小节里「每次加载」类写法
_ALWAYS_PLUGIN = re.compile(
    r"^\s*[-*]?\s*(?:每次(?:都)?(?:要)?(?:加载|使用|启用)|总是加载|always|默认加载)"
    r"\s*[:：]\s*(.+)$",
    re.IGNORECASE,
)

#: 注入 prompt 的字符上限。超了截断并说明 —— 档案再重要也不能把上下文吃光。
MAX_INJECT_CHARS = 4000


class ProfileStore:
    """单用户一份 Markdown。文件可以直接手工编辑。"""

    def __init__(self, uid: str) -> None:
        self.uid = uid
        self.path = PROFILE_DIR / f"{_safe(uid)}.md"
        self.sections: dict[str, list[str]] = {}
        self._mtime: float = -1.0
        self.ensure()

    # ---------------------------------------------------------- 读写

    def ensure(self) -> None:
        """文件不存在就用模板建一个 —— 用户得先看见结构才知道怎么写。"""
        if self.path.exists():
            return
        self.load(force=True)
        self.path.write_text(self.render_markdown(), encoding="utf-8")
        log.info("已为 %s 创建档案模板：%s", self.uid, self.path)

    def load(self, *, force: bool = False) -> None:
        """解析档案。mtime 没变就直接用缓存 —— 这个方法每次对话都会调。"""
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            self.sections = {}
            return
        if not force and mtime == self._mtime:
            return

        try:
            text = self.path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            log.warning("档案读不出来：%s (%s)", self.path, exc)
            return

        self.sections = _parse(text)
        self._mtime = mtime

    def render_markdown(self) -> str:
        """把当前内容渲染成文件文本。

        ``ensure()``（首次建模板）和 ``save()``（写回）都用这一份 ——
        各写一份的后果是「第一次打开有说明、存过一次就没」，
        用户会以为功能坏了。
        """
        blocks = [
            "# 档案",
            "",
            "> 这是给 Agent 看的备忘录。**每次它开始干活之前都会把整个文件读一遍**，",
            "> 所以这里写的东西优先级高于它的默认习惯。",
            ">",
            "> 直接编辑这个文件就行，改完立刻生效，不用重启。",
            "> 小节标题（`##` 开头的行）用下面这几个，写别的会被归到「备注」。",
            "",
        ]
        for name in SECTION_ORDER:
            items = [
                i.lstrip("-* ").strip()
                for i in (self.sections.get(name) or [])
            ]
            items = [i for i in items if i]

            blocks.append(f"## {name}")
            blocks.append("")
            if items:
                blocks.extend(f"- {i}" for i in items)
            else:
                # 空小节留一行说明，用户才知道该往这儿填什么
                blocks.append(f"<!-- {SECTION_HINTS.get(name, '')} -->")
            blocks.append("")
        return "\n".join(blocks)

    def save(self) -> None:
        """写回文件。

        内部一律存**裸文本**（不带项目符号），写盘时统一加 `- `。
        早期版本在 add() 里加符号、解析时又剥掉，来回几次之后
        文件里就变成「有的行有符号有的没有」—— 虽然不影响解析，
        但用户直接看文件时会觉得乱。
        """
        self.path.write_text(self.render_markdown(), encoding="utf-8")
        self._mtime = -1.0   # 下次强制重读

    # ---------------------------------------------------------- 改

    def add(self, text: str, section: str = "备注") -> str:
        """往某个小节追加一条。section 可以写别名。"""
        text = (text or "").strip().lstrip("-*").strip()
        if not text:
            raise ValueError("内容不能为空")
        canon = _ALIAS_TO_CANON.get(str(section).strip().lower(), "备注")
        self.load()
        self.sections.setdefault(canon, [])
        if text not in self.sections[canon]:
            self.sections[canon].append(text)
        self.save()
        log.info("档案 +1 [%s] %s", canon, text[:40])
        return canon

    def remove_exact(self, text: str) -> int:
        target = (text or "").strip()
        if not target:
            return 0
        self.load()
        removed = 0
        for name, lines in self.sections.items():
            keep = [line for line in lines if line.lstrip("-* ").strip() != target]
            removed += len(lines) - len(keep)
            self.sections[name] = keep
        if removed:
            self.save()
        return removed

    def forget(self, keyword: str) -> int:
        kw = (keyword or "").strip().lower()
        if not kw:
            return 0
        self.load()
        removed = 0
        for name, lines in self.sections.items():
            keep = [ln for ln in lines if kw not in ln.lower()]
            removed += len(lines) - len(keep)
            self.sections[name] = keep
        if removed:
            self.save()
        return removed

    # ---------------------------------------------------------- 读

    def is_empty(self) -> bool:
        self.load()
        return not any(v for v in self.sections.values())

    def entries(self, section: str) -> list[str]:
        self.load()
        canon = _ALIAS_TO_CANON.get(str(section).strip().lower(), section)
        return [ln.lstrip("-* ").strip() for ln in self.sections.get(canon, []) if ln.strip()]

    def all_entries(self) -> list[tuple[str, str]]:
        """[(小节名, 条目)]，按 SECTION_ORDER 排列。"""
        self.load()
        out: list[tuple[str, str]] = []
        for name in SECTION_ORDER:
            for ln in self.sections.get(name, []):
                t = ln.lstrip("-* ").strip()
                if t:
                    out.append((name, t))
        return out

    def count(self) -> int:
        return len(self.all_entries())

    def summary(self) -> str:
        n = self.count()
        if not n:
            return "档案是空的"
        parts = []
        for name in SECTION_ORDER:
            c = len(self.entries(name))
            if c:
                parts.append(f"{name} {c}")
        return f"{n} 条 · " + " · ".join(parts)

    # ---------------------------------------------------------- 注入 prompt

    def render(self, *, max_chars: int = MAX_INJECT_CHARS) -> str:
        """渲染成注入 System Prompt 的文本块。

        空档案返回空串 —— 调用方据此决定要不要拼进去，
        避免在 prompt 里塞一大段「（空）」的废话。
        """
        rows = self.all_entries()
        if not rows:
            return ""

        blocks: list[str] = []
        by_section: dict[str, list[str]] = {}
        for name, text in rows:
            by_section.setdefault(name, []).append(text)

        for name in SECTION_ORDER:
            items = by_section.get(name)
            if not items:
                continue
            blocks.append(f"### {name}")
            blocks.extend(f"- {t}" for t in items)

        body = "\n".join(blocks)
        truncated = ""
        if len(body) > max_chars:
            body = body[:max_chars]
            truncated = "\n\n（档案过长已截断，完整内容见档案文件）"

        return (
            "## 用户档案（每次干活前必读）\n\n"
            + body
            + truncated
            + "\n\n以上是用户手写的硬性规定。"
            "**与你的默认习惯冲突时，以这里为准**；"
            "不确定要不要做某件事时，先对照「操作电脑的权限」那一节。"
        )

    # ---------------------------------------------------------- 结构化读取

    def denied_keywords(self) -> list[str]:
        """权限小节里的「禁止」项，供安全闸门做关键词拦截。

        注意：这是**自然语言关键词**，只能拦明显的违规，不是严密沙箱。
        真正的高危动作仍然走 security.py 的三级风险模型。
        """
        out: list[str] = []
        for entry in self.entries("操作电脑的权限"):
            m = _DENY_PREFIX.match(entry)
            if not m:
                continue
            for part in re.split(r"[、,，;/／]|和|以及", m.group(1)):
                p = part.strip()
                if 1 < len(p) <= 20:
                    out.append(p)
        return out

    def auto_skills(self) -> list[str]:
        """插件小节里声明「每次加载」的技能 id。"""
        out: list[str] = []
        for entry in self.entries("插件"):
            m = _ALWAYS_PLUGIN.match(entry)
            if not m:
                continue
            for part in re.split(r"[、,，;/／\s]+", m.group(1)):
                p = part.strip().strip("「」\"'")
                if p and p not in out:
                    out.append(p)
        return out


# ---------------------------------------------------------------- 解析


def _parse(text: str) -> dict[str, list[str]]:
    """按二级标题切段。认不出的标题归到「备注」。"""
    sections: dict[str, list[str]] = {}
    current = "备注"
    in_comment = False

    for raw in text.splitlines():
        line = raw.rstrip()

        # <!-- ... --> 注释块跨行跳过
        if in_comment:
            if "-->" in line:
                in_comment = False
            continue
        if line.lstrip().startswith("<!--"):
            if "-->" not in line:
                in_comment = True
            continue

        stripped = line.strip()

        # 二级标题 = 换小节；一级标题（# 档案）忽略
        if stripped.startswith("##"):
            title = stripped.lstrip("#").strip().strip("*：:")
            current = _ALIAS_TO_CANON.get(title.lower(), "备注")
            sections.setdefault(current, [])
            continue
        if stripped.startswith("#"):
            continue
        if stripped.startswith(">") or not stripped:
            continue

        # 条目：去掉项目符号
        item = stripped.lstrip("-*").strip()
        if item:
            sections.setdefault(current, []).append(item)

    return sections


def _safe(uid: str) -> str:
    return re.sub(r"[^0-9A-Za-z_\u4e00-\u9fff-]", "_", uid or "")[:64] or "anonymous"


# ---------------------------------------------------------------- 单例池

_stores: dict[str, ProfileStore] = {}


def get_profile(uid: str) -> ProfileStore:
    if uid not in _stores:
        _stores[uid] = ProfileStore(uid)
    return _stores[uid]


def profile_block(uid: str) -> str:
    """便捷入口：拿到可直接拼进 System Prompt 的文本块（空档案返回空串）。"""
    try:
        return get_profile(uid).render()
    except Exception as exc:  # noqa: BLE001 - 档案坏了不能拖垮对话
        log.warning("档案渲染失败：%s", exc)
        return ""


def default_path(uid: str) -> Path:
    return PROFILE_DIR / f"{_safe(uid)}.md"


def storage_note() -> str:
    """给控制台/自检显示当前档案目录在哪。"""
    try:
        return str(PROFILE_DIR)
    except Exception:  # noqa: BLE001
        return "(未知)"


__all__ = [
    "MAX_INJECT_CHARS",
    "SECTION_ORDER",
    "ProfileStore",
    "default_path",
    "get_profile",
    "profile_block",
    "storage_note",
]
