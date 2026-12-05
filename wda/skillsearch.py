"""从 GitHub / Gitee 搜技能 —— 让人不必"知道地址才能装"。

问题
----
原来只有「安装技能 <git地址>」，用户得先自己知道有个仓库存在。
这是**把最难的一步（找）推给了用户**。

能搜到什么
----------
GitHub 搜索 API 能按关键词找到**仓库**，但搜不到仓库里的文件内容
（code search 要登录）。所以只能拿仓库元信息（星数、描述、语言）做筛选，
再靠 clone 下来看它到底是不是技能包（有没有 SKILL.md）。

真限制
------
- 不带 token 只有 10 次/分钟，带 token 30 次/分钟。**要配 GITHUB_TOKEN
  可以搜得更凶**，配置里支持（读环境变量，不写明文）。
- 只搜仓库不搜文件：搜"数据分析"能搜到一堆仓库，但那个仓库里的技能
  跟数据分析有没有关系，得 clone 下来才知道。这是能力边界，不装懂。
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass
from typing import Any

from .logging_setup import get_logger

log = get_logger("skillsearch")

GITHUB_SEARCH = "https://api.github.com/search/repositories"
GITEE_SEARCH = "https://gitee.com/api/v5/search/repositories"

#: 一次搜多少个（GitHub 单页最多 100）
PAGE_SIZE = 30

#: 超时：不能因为网络慢就卡住整个界面
TIMEOUT = 20.0


@dataclass
class RemoteSkill:
    """搜出来的一个候选。**不代表它一定是技能包** —— 装了才知道。"""

    name: str            # 仓库全名 owner/repo
    title: str
    url: str             # clone 地址
    web: str             # 网页地址
    stars: int
    desc: str
    lang: str
    source: str          # github / gitee
    updated: str = ""

    def brief(self) -> str:
        star = f"{self.stars:,}"
        lang = f" · {self.lang}" if self.lang else ""
        desc = self.desc.strip().replace("\n", " ")
        return (f"  {self.title:<34} {star:>9} ★{lang}\n"
                f"    {desc[:76]}\n"
                f"    {self.web}")


def _token() -> str:
    """GitHub token 只从环境变量读（配置里写明文不好）。"""
    return (os.environ.get("GITHUB_TOKEN")
            or os.environ.get("GH_TOKEN") or "").strip()


def _gitee_token() -> str:
    """Gitee 搜索接口现在不带令牌只回空数组，等于搜不了。"""
    return (os.environ.get("GITEE_TOKEN") or "").strip()


def _headers() -> dict[str, str]:
    h = {"Accept": "application/vnd.github+json",
         "User-Agent": "wda-skill-search"}
    t = _token()
    if t:
        h["Authorization"] = f"Bearer {t}"
    return h


def _to_items(raw: Any, source: str) -> list[RemoteSkill]:
    # Gitee 的 API 直接回**数组**，GitHub 回 {"items": [...]}。
    # 以前只按字典解，Gitee 一搜就 AttributeError（'list' object has no attribute 'get'）。
    if isinstance(raw, list):
        rows = raw
    elif isinstance(raw, dict):
        rows = raw.get("items") or []
    else:
        rows = []
    out: list[RemoteSkill] = []
    for it in rows:
        if not isinstance(it, dict):
            continue
        full = str(it.get("full_name") or it.get("path_with_namespace") or "")
        if not full:
            continue
        if source == "github":
            url = str(it.get("clone_url") or f"https://github.com/{full}.git")
            web = str(it.get("html_url") or f"https://github.com/{full}")
            stars = int(it.get("stargazers_count") or 0)
            updated = str(it.get("pushed_at") or "")[:10]
        else:
            web = str(it.get("html_url") or f"https://gitee.com/{full}")
            url = str(it.get("clone_url") or (web + ".git"))
            stars = int(it.get("stargazers_count") or it.get("stars_count") or 0)
            updated = str(it.get("updated_at") or "")[:10]
        out.append(RemoteSkill(
            name=full,
            title=full,
            url=url,
            web=web,
            stars=stars,
            desc=str(it.get("description") or ""),
            lang=str(it.get("language") or ""),
            source=source,
            updated=updated,
        ))
    return out


async def search(q: str, *, source: str = "github",
                 sort: str = "stars", limit: int = PAGE_SIZE) -> tuple[list[RemoteSkill], str]:
    """搜技能仓库。返回 ``(候选, 错误说明)``。

    查询词会补上 ``SKILL.md`` 之类的限定词 —— 否则搜"办公"会搜出
    一堆跟技能无关的仓库，用户还得自己筛一遍。
    """
    q = (q or "").strip()
    if not q:
        return [], "搜什么？给个关键词，比如「excel」「数据可视化」「翻译」。"

    # 让搜索结果大概率含 SKILL.md：用户搜的通常是技能用途
    query = q if re.search(r"skill|skills|SKILL", q) else f"{q} skill agent"

    try:
        import httpx
    except ImportError:
        return [], "缺少 httpx，搜不了。"

    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True) as c:
            if source == "gitee":
                token = _gitee_token()
                if not token:
                    # 实测：不带令牌的 Gitee 搜索**恒回空数组**，看起来像「没搜到」，
                    # 实际是没权限。直接说清楚，别让用户以为是自己词写得不对。
                    return [], ("Gitee 搜索现在要私人令牌：gitee.com → 设置 → 私人令牌，"
                                "生成后设环境变量 GITEE_TOKEN 再重启。"
                                "也可以直接粘贴仓库地址安装；GitHub 搜索不需要令牌。")
                r = await c.get(GITEE_SEARCH,
                                params={"q": query, "per_page": limit, "access_token": token},
                                headers={"User-Agent": "wda"})
            else:
                r = await c.get(GITHUB_SEARCH,
                                params={"q": query, "per_page": limit, "sort": sort},
                                headers=_headers())
    except Exception as exc:  # noqa: BLE001
        return [], _friendly(exc)

    if r.status_code == 403:
        return [], ("被限流了 —— 配置 GITHUB_TOKEN 环境变量能提到 30 次/分钟。"
                    if source == "github" else "Gitee 拒绝访问：检查 GITEE_TOKEN 是否有效。")
    if r.status_code == 401:
        return [], "令牌无效（401）：重新生成后再设环境变量。"
    if r.status_code == 422:
        return [], "搜索词被拒了（可能是特殊字符太多）。"
    if r.status_code != 200:
        return [], f"{'GitHub' if source == 'github' else 'Gitee'} 返回 {r.status_code}"

    try:
        data = r.json()
    except Exception:  # noqa: BLE001
        return [], "GitHub 回的不是 JSON（可能被网络劫持或需要登录）。"

    items = _to_items(data, source)
    if not items:
        return [], f"没搜到和「{q}」相关的技能仓库。换个词试试（比如用途，不是技术名）。"
    return items[:limit], ""


def _friendly(exc: Exception) -> str:
    msg = str(exc).lower()
    if "timeout" in msg:
        return "超时了 —— 到 GitHub 的网络不通"
    if "connect" in msg or "resolve" in msg:
        return "连不上 GitHub —— 检查网络或代理"
    if "ssl" in msg or "certificate" in msg:
        return "证书验证失败 —— 公司网络可能有 SSL 拦截"
    return str(exc)[:200]


#: 推荐清单：第一次用、或者不知道搜什么时，先看这些
PRESETS: tuple[tuple[str, str], ...] = (
    ("excel 数据处理", "表格/数据"),
    ("数据可视化", "图表"),
    ("文档写作", "文档"),
    ("前端开发", "前端"),
    ("测试", "测试"),
    ("翻译", "翻译"),
    ("爬虫", "抓数据"),
    ("设计", "UI/设计"),
    ("代码审查", "代码质量"),
    ("DevOps 部署", "运维"),
)


__all__ = ["RemoteSkill", "search", "PRESETS", "GITHUB_SEARCH"]
