"""技能商城 —— 把「找技能 → 看审计 → 安装」做成一条可核对的路。

对标的是 Agent 赛道评分里的两条：
- **技术实现**：工具/能力可扩展，不是写死几个技能
- **可落地性**：装之前看得见它要什么权限，装之后查得到它从哪来

能力边界（别装懂）
------------------
- 只做**安装器**，不做托管仓库：技能仍然来自 GitHub / Gitee / 直链压缩包 / 本地目录
- 搜索只搜仓库，不搜仓库里的文件（GitHub code search 要登录）
- 装之前必须审计；有硬拦项直接拒绝，有提醒项交给调用方确认

为什么单独一个模块
------------------
``SkillStore`` 负责「技能是什么、怎么加载」，这里负责「从哪来、装哪一份、装过什么」。
把来源解析塞进 SkillStore 会让它同时管磁盘布局和网络协议，两边都不好改。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from .logging_setup import get_logger
from .skills import (
    INSTALL_LOG,
    MANIFEST,
    _parse_manifest,
    get_skills,
    list_skill_dirs,
    read_install_log,
)

log = get_logger("marketplace")

#: 一次只允许一个安装/预览在跑。
#: 两个 git clone 并发落盘时，同名技能会互相判「已存在」，
#: 用户看到的是「我明明没装过，它说已装」。
_INSTALL_LOCK = threading.Lock()

#: 商城首页的分类。**只是筛选口径，不是写死的技能清单** ——
#: 技能真身仍然来自远程仓库，避免把「演示用的假条目」当成商品。
CATEGORIES: tuple[dict[str, str], ...] = (
    {"key": "installed", "label": "已安装", "hint": "现在就能用的"},
    {"key": "builtin", "label": "内置", "hint": "随程序带的，不能卸载"},
    {"key": "external", "label": "外部安装", "hint": "从仓库或链接装的"},
    {"key": "search", "label": "搜索 GitHub", "hint": "找别人写好的"},
)

#: 来源类型说明。前端拿它渲染「从哪装」的四种入口。
SOURCE_KINDS: tuple[dict[str, str], ...] = (
    {"key": "github", "label": "GitHub 仓库",
     "example": "https://github.com/owner/repo",
     "hint": "也支持 /tree/main/skills/xxx 直接指到子目录"},
    {"key": "archive", "label": "下载直链",
     "example": "https://example.com/skill.zip",
     "hint": "支持 zip / tar.gz；会先解压再审计"},
    {"key": "gitee", "label": "Gitee 仓库",
     "example": "https://gitee.com/owner/repo",
     "hint": "国内网络更稳，规则与 GitHub 相同"},
    {"key": "local", "label": "本地目录 / 压缩包",
     "example": "D:\\skills\\我的技能",
     "hint": "自己改过的技能用这个"},
)


def snapshot() -> dict[str, Any]:
    """商城首页：分类 + 来源说明 + 已安装 + 安装来源记录。"""

    store = get_skills()
    items = []
    for skill in store.list():
        items.append({
            "id": skill.id,
            "title": skill.title,
            "description": skill.description,
            "version": skill.version,
            "kind": skill.kind,
            "builtin": skill.builtin,
            "always": skill.always,
            "triggers": list(skill.triggers),
        })
    installed_ids = {item["id"] for item in items}
    provenance = {
        key: value for key, value in read_install_log().items()
        if key in installed_ids
    }
    try:
        from . import skillsearch

        presets = [{"q": q, "label": label} for q, label in skillsearch.PRESETS]
    except Exception as exc:  # noqa: BLE001
        log.warning("商城预设读取失败：%s", exc)
        presets = []
    return {
        "ok": True,
        "categories": list(CATEGORIES),
        "sources": list(SOURCE_KINDS),
        "presets": presets,
        "items": items,
        "provenance": provenance,
        "skills_dir": str(store.skills_dir),
        "provenance_path": str(INSTALL_LOG),
        "counts": {
            "all": len(items),
            "builtin": sum(1 for item in items if item["builtin"]),
            "external": sum(1 for item in items if not item["builtin"]),
        },
    }


def _candidate_meta(prepared, limit: int = 12) -> list[dict[str, Any]]:
    """列出压缩包/仓库里可选装的技能，带标题和触发词。

    触发词要在**装之前**给用户看：装完却不知道怎么唤醒它，
    等于没装 —— 用户原话「装完了对话里用不上」。
    """

    if prepared.path is None:
        return []
    out: list[dict[str, Any]] = []
    for subdir in prepared.subdirs[:limit]:
        folder = prepared.path / subdir if subdir else prepared.path
        title = ""
        version = ""
        triggers: list[str] = []
        meta: dict[str, Any] = {}
        try:
            meta, _ = _parse_manifest((folder / MANIFEST).read_text(encoding="utf-8"))
            title = str(meta.get("title") or meta.get("name") or "").strip()
            version = str(meta.get("version") or "").strip()
            raw_trig = meta.get("triggers")
            if isinstance(raw_trig, str):
                import re as _re

                triggers = [t for t in _re.split(r"[、,，;；\s]+", raw_trig) if t.strip()]
            elif isinstance(raw_trig, (list, tuple)):
                triggers = [str(t).strip() for t in raw_trig if str(t).strip()]
        except Exception:  # noqa: BLE001
            pass
        if not triggers and not str(meta.get("always") or "").lower() in ("1", "true", "yes"):
            # 社区技能多数不写 triggers。装完会用**技能名当唤醒词**（见 SkillStore 加载），
            # 这里把同一规则回显给用户 —— 不然预览里永远提示「没有触发词」。
            for cand in (title, str(meta.get("name") or ""), subdir.split("/")[-1] if subdir else ""):
                c = str(cand or "").strip()
                if c and (len(c) >= 3 or any("\u4e00" <= ch <= "\u9fff" for ch in c)) \
                        and all(c.lower() != d.lower() for d in triggers):
                    triggers.append(c)
        out.append({
            "subdir": subdir,
            "title": title or (subdir or "根目录"),
            "version": version,
            "triggers": triggers[:6],
        })
    return out


def _temp_root(path: Path | None) -> Path | None:
    """找出 ``wda-skill-*`` 临时目录的根，用来判断能不能删。"""

    if path is None:
        return None
    current = path if path.is_dir() else path.parent
    for parent in [current, *current.parents]:
        if parent.name.startswith("wda-skill-"):
            return parent
    return None


def _drop_temp(prepared) -> None:
    root = _temp_root(prepared.path)
    if root is None:
        return
    try:
        from .skills import _rmtree

        _rmtree(root)
    except Exception as exc:  # noqa: BLE001
        log.debug("清理技能临时目录失败：%s", exc)


def _audit_payload(prepared) -> dict[str, Any]:
    return {
        "source": prepared.source,
        "desc": prepared.desc,
        "kind": prepared.kind,
        "ref": prepared.ref,
        "subdir": prepared.chosen_subdir,
        "hard": list(prepared.hard),
        "warn": list(prepared.warn),
        "candidates": _candidate_meta(prepared),
        "path": str(prepared.path or ""),
    }


def preview(source: str, subdir: str = "") -> dict[str, Any]:
    """只审计，不安装。返回的问题清单原样给用户看。"""

    source = str(source or "").strip()
    if not source:
        return {"ok": False, "message": "先给一个来源：GitHub 地址、下载链接或本地目录。"}
    if not _INSTALL_LOCK.acquire(timeout=150):
        return {"ok": False, "message": "另一个安装任务还在跑，稍等一下再试。"}
    prepared = None
    try:
        prepared = get_skills().prepare_source(source, subdir)
        payload = _audit_payload(prepared)
        if prepared.path is None:
            return {"ok": False, "message": prepared.desc or "来源打不开", "audit": payload}
        return {
            "ok": not prepared.hard,
            "message": "审计通过，可以安装。" if not prepared.hard
                       else "审计发现硬拦项，不能安装。",
            "audit": payload,
        }
    except Exception as exc:  # noqa: BLE001
        log.error("技能预览失败：%s", exc, exc_info=True)
        return {"ok": False, "message": f"预览失败：{type(exc).__name__}: {exc}"}
    finally:
        # 预览只返回元信息，临时目录留着没用，反而会越积越多。
        if prepared is not None:
            _drop_temp(prepared)
        _INSTALL_LOCK.release()


def install(source: str, subdir: str = "", *, confirm: bool = False) -> dict[str, Any]:
    """安装一个来源。``confirm=False`` 等同于预览（两步式，避免误装）。"""

    source = str(source or "").strip()
    if not source:
        return {"ok": False, "message": "先给一个来源：GitHub 地址、下载链接或本地目录。"}
    if not confirm:
        return preview(source, subdir)
    if not _INSTALL_LOCK.acquire(timeout=150):
        return {"ok": False, "message": "另一个安装任务还在跑，稍等一下再试。"}
    prepared = None
    try:
        store = get_skills()
        prepared = store.prepare_source(source, subdir)
        payload = _audit_payload(prepared)
        if prepared.path is None:
            return {"ok": False, "message": prepared.desc or "来源打不开", "audit": payload}
        if prepared.hard:
            return {
                "ok": False,
                "message": "审计发现硬拦项，已拒绝安装。",
                "audit": payload,
            }
        ok, note = store.install(
            prepared.path,
            source_desc=prepared.desc,
            # prepare_source 已经把子目录拼进去了，这里再传一次会拼两遍。
            subdir="",
            provenance={
                "source": prepared.source,
                "ref": prepared.ref,
                "kind": prepared.kind,
                # prepare 已经把子目录拼进 path，来源记录要保留用户选的那一层
                "subdir": subdir or prepared.chosen_subdir,
            },
        )
        result = {
            "ok": ok,
            "message": note,
            "audit": payload,
            "installed_at": time.time() if ok else 0,
        }
        if ok:
            result["snapshot"] = snapshot()
        return result
    except Exception as exc:  # noqa: BLE001
        log.error("技能安装失败：%s", exc, exc_info=True)
        return {"ok": False, "message": f"安装失败：{type(exc).__name__}: {exc}"}
    finally:
        if prepared is not None:
            _drop_temp(prepared)
        _INSTALL_LOCK.release()


__all__ = ["CATEGORIES", "SOURCE_KINDS", "install", "preview", "snapshot"]
