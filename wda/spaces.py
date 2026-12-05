"""工作空间 —— 把不同项目的文件隔离开。

为什么需要它
-----------
没有空间的时候，所有文件都堆在 ``data/workspace/``。做到第三个项目就会发现：
  · 「看看这个表」到底指哪个表？同名文件互相覆盖
  · 文件列表越来越长，找个东西要翻半天
  · 上下文里的「当前文件」在项目之间串来串去

空间就是给每组工作配一个独立的文件夹 + 独立的文件列表。

和「任务」的关系
---------------
    空间  装**文件**的（做哪个项目）
    任务  装**待办**的（要做什么）

任务可以归属到某个空间，也可以不归属。两者不是绑定的 ——
「给客户发邮件」这种任务不需要空间。

存储
----
    data/spaces/
      .index.json        空间清单
      .active.json       每个用户当前在哪个空间
      default/           默认空间的文件
      网站改版/
      竞品调研/
"""

from __future__ import annotations

import json
import re
import shutil
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import SPACES_DIR
from .logging_setup import get_logger

log = get_logger("spaces")

INDEX_FILE = SPACES_DIR / ".index.json"
ACTIVE_FILE = SPACES_DIR / ".active.json"

DEFAULT_SLUG = "default"
DEFAULT_TITLE = "默认空间"

#: 空间名里不允许的字符（当目录名用，得跨平台安全）
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
#: 目录名长度上限，留余量给子文件
_MAX_SLUG = 48


@dataclass
class Space:
    slug: str
    title: str
    created_at: float = field(default_factory=time.time)
    note: str = ""

    @property
    def is_default(self) -> bool:
        return self.slug == DEFAULT_SLUG


class SpaceStore:
    """空间清单 + 每个用户的当前空间。进程内单例。"""

    def __init__(self) -> None:
        self.spaces: dict[str, Space] = {}
        self._active: dict[str, str] = {}
        self.load()
        self._ensure_default()

    # ---------------------------------------------------------- 持久化

    def load(self) -> None:
        if INDEX_FILE.exists():
            try:
                raw = json.loads(INDEX_FILE.read_text(encoding="utf-8"))
                for item in raw.get("spaces", []):
                    sp = Space(
                        slug=str(item["slug"]),
                        title=str(item.get("title") or item["slug"]),
                        created_at=float(item.get("created_at", time.time())),
                        note=str(item.get("note", "")),
                    )
                    self.spaces[sp.slug] = sp
            except Exception as exc:  # noqa: BLE001
                log.warning("空间清单损坏，已重建：%s", exc)

        if ACTIVE_FILE.exists():
            try:
                self._active = {
                    str(k): str(v)
                    for k, v in (json.loads(ACTIVE_FILE.read_text(encoding="utf-8")) or {}).items()
                }
            except Exception:  # noqa: BLE001
                self._active = {}

    def save(self) -> None:
        INDEX_FILE.write_text(
            json.dumps(
                {"spaces": [asdict(s) for s in self.spaces.values()]},
                ensure_ascii=False, indent=2,
            ),
            encoding="utf-8",
        )

    def _save_active(self) -> None:
        ACTIVE_FILE.write_text(
            json.dumps(self._active, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def _ensure_default(self) -> None:
        if DEFAULT_SLUG not in self.spaces:
            self.spaces[DEFAULT_SLUG] = Space(slug=DEFAULT_SLUG, title=DEFAULT_TITLE)
            self.save()
        self.dir(DEFAULT_SLUG).mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------- 目录

    def dir(self, slug: str) -> Path:
        return SPACES_DIR / slug

    def path_of(self, slug: str) -> Path:
        return self.dir(slug)

    # ---------------------------------------------------------- 读

    def get(self, key: str) -> Space | None:
        """按 slug 或标题查找，支持模糊匹配（用户说话不会那么精确）。"""
        key = (key or "").strip()
        if not key:
            return None
        if key in self.spaces:
            return self.spaces[key]
        low = key.lower()
        for sp in self.spaces.values():
            if sp.title.lower() == low:
                return sp
        for sp in self.spaces.values():
            if low in sp.title.lower() or low in sp.slug.lower():
                return sp
        return None

    def list(self) -> list[Space]:
        """默认空间排最前，其余按创建时间倒序。"""
        others = sorted(
            (s for s in self.spaces.values() if not s.is_default),
            key=lambda s: s.created_at, reverse=True,
        )
        return ([self.spaces[DEFAULT_SLUG]] if DEFAULT_SLUG in self.spaces else []) + others

    def count(self) -> int:
        return len(self.spaces)

    # ---------------------------------------------------------- 写

    def create(self, title: str, *, note: str = "") -> Space:
        title = (title or "").strip()
        if not title:
            raise ValueError("空间名不能为空")
        if len(title) > 40:
            raise ValueError("空间名太长了（40 字以内）")

        # 同名直接拒绝，不要静默建一个「网站改版-2」——
        # 那样侧边栏会出现两条一模一样的名字，用户根本分不清哪个是哪个。
        for s in self.spaces.values():
            if s.title == title:
                raise ValueError(
                    f"已经有叫「{title}」的空间了。\n"
                    f"要用它就说「切换空间 {title}」，想建新的就换个名字。"
                )

        slug = self._unique_slug(title)
        sp = Space(slug=slug, title=title[:40], note=note[:200])
        self.spaces[slug] = sp
        self.dir(slug).mkdir(parents=True, exist_ok=True)
        self.save()
        log.info("空间 +1  %s（%s）", sp.title, slug)
        return sp

    def rename(self, key: str, new_title: str) -> Space | None:
        sp = self.get(key)
        if sp is None:
            return None
        sp.title = (new_title or "").strip()[:40] or sp.title
        self.save()
        return sp

    def remove(self, key: str) -> tuple[Space | None, str]:
        """删除空间。

        返回 (空间, 说明)。**非空空间不删** —— 里面是用户的文件，
        擅自递归删除是不可接受的。让用户自己先清空。
        """
        sp = self.get(key)
        if sp is None:
            return None, "没有这个空间"
        if sp.is_default:
            return None, "默认空间不能删除"

        d = self.dir(sp.slug)
        try:
            remaining = [p for p in d.iterdir()] if d.exists() else []
        except OSError:
            remaining = []
        if remaining:
            return None, (
                f"「{sp.title}」里还有 {len(remaining)} 个文件，没有删。\n"
                f"确认不要了就手动清空 {d}，再删空间。"
            )

        self.spaces.pop(sp.slug, None)
        try:
            d.rmdir()
        except OSError:
            pass
        for uid, slug in list(self._active.items()):
            if slug == sp.slug:
                self._active[uid] = DEFAULT_SLUG
        self.save()
        self._save_active()
        log.info("空间 -1  %s", sp.title)
        return sp, "已删除"

    # ---------------------------------------------------------- 当前空间

    def active_slug(self, uid: str) -> str:
        slug = self._active.get(uid, DEFAULT_SLUG)
        if slug not in self.spaces:
            slug = DEFAULT_SLUG
        return slug

    def active(self, uid: str) -> Space:
        return self.spaces[self.active_slug(uid)]

    def set_active(self, uid: str, key: str) -> Space | None:
        sp = self.get(key)
        if sp is None:
            return None
        self._active[uid] = sp.slug
        self._save_active()
        return sp

    def resolve(self, uid: str, key: str = "") -> Space:
        """key 为空时返回当前空间；否则按 key 找（找不到就退回当前）。"""
        if not key:
            return self.active(uid)
        return self.get(key) or self.active(uid)

    def relative(self, slug: str) -> str:
        """给用户看的相对路径写法（别暴露绝对路径）。"""
        return f"spaces/{slug}"

    # ---------------------------------------------------------- 文件

    def files(self, slug: str, *, limit: int | None = None) -> list[dict]:
        """空间里的文件清单。只在设置里露出、供控制台渲染。"""
        d = self.dir(slug)
        out: list[dict] = []
        if not d.exists():
            return out
        try:
            items = sorted(d.rglob("*"), key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            return out
        for p in items:
            if not p.is_file() or p.name.startswith("."):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            out.append({
                "name": p.name,
                "rel": str(p.relative_to(d)).replace("\\", "/"),
                "size": st.st_size,
                "mtime": st.st_mtime,
            })
            if limit and len(out) >= limit:
                break
        return out

    def snapshot(self, slug: str, *, limit: int = 200) -> list[dict]:
        """返回可嵌入会话的空间目录快照，不暴露空间外绝对路径。"""
        return [
            {
                "rel": item.get("rel", ""),
                "name": item.get("name", ""),
                "size": int(item.get("size") or 0),
                "mtime": float(item.get("mtime") or 0),
            }
            for item in self.files(slug, limit=limit)
        ]

    def file_count(self, slug: str) -> int:
        return len(self.files(slug))

    def total_files(self) -> int:
        return sum(self.file_count(s.slug) for s in self.spaces.values())

    # ---------------------------------------------------------- 工具

    def _unique_slug(self, title: str) -> str:
        base = _BAD_CHARS.sub("_", title).strip().strip(".")
        base = re.sub(r"\s+", "-", base)
        base = base[:_MAX_SLUG] or "space"
        if base.lower() == DEFAULT_SLUG:
            base = f"{base}-1"
        slug = base
        n = 2
        while slug in self.spaces:
            slug = f"{base}-{n}"
            n += 1
        return slug


_store: SpaceStore | None = None


def get_spaces() -> SpaceStore:
    global _store
    if _store is None:
        _store = SpaceStore()
    return _store


def search_dirs(uid: str) -> list[Path]:
    """文件查找顺序：当前空间 → 默认空间 → 公共 workspace → 收件箱。

    之所以还要找后面几个：用户从微信发来的文件落在 inbox，
    早期版本的文件在 workspace，都不能因为引入了空间就找不到。
    """
    from .config import INBOX_DIR, WORKSPACE_DIR

    st = get_spaces()
    out = [st.dir(st.active_slug(uid))]
    if st.active_slug(uid) != DEFAULT_SLUG:
        out.append(st.dir(DEFAULT_SLUG))
    out.append(WORKSPACE_DIR)
    out.append(INBOX_DIR)
    return out


def cleanup_empty() -> int:
    """删掉目录已不存在的空间记录（手工删目录之后的收尾）。"""
    st = get_spaces()
    n = 0
    for slug in list(st.spaces):
        if slug == DEFAULT_SLUG:
            continue
        if not st.dir(slug).exists():
            st.spaces.pop(slug, None)
            n += 1
    if n:
        st.save()
    return n


__all__ = [
    "DEFAULT_SLUG",
    "DEFAULT_TITLE",
    "Space",
    "SpaceStore",
    "get_spaces",
    "search_dirs",
    "cleanup_empty",
]
