from __future__ import annotations

import copy
import json
from functools import lru_cache
from typing import Any

from .config import BUNDLE_ROOT
from .logging_setup import get_logger

log = get_logger("employee_catalog")
CATALOG_FILE = BUNDLE_ROOT / "wda" / "data" / "employee_presets.json"
EXPECTED_COUNT = 1500
MAX_PAGE_SIZE = 60


@lru_cache(maxsize=1)
def _load() -> dict[str, Any]:
    raw = json.loads(CATALOG_FILE.read_text(encoding="utf-8"))
    items = raw.get("items")
    if not isinstance(items, list) or len(items) != EXPECTED_COUNT:
        raise ValueError(f"员工身份库数量错误：{len(items) if isinstance(items, list) else '未知'}")
    ids: set[str] = set()
    names: set[str] = set()
    domains: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("员工身份库含有非对象项目")
        eid = str(item.get("id") or "")
        name = str(item.get("name") or "")
        if not eid or eid in ids or not name or name in names:
            raise ValueError("员工身份库存在重复或空身份")
        if item.get("tool_policy") not in {"coding", "desktop", "office", "skills", "command"}:
            raise ValueError(f"身份权限组无效：{eid}")
        if not str(item.get("system_prompt") or "").strip():
            raise ValueError(f"身份缺少提示词：{eid}")
        skill_ids = item.get("skill_ids")
        if not isinstance(skill_ids, list) or len(skill_ids) > 6:
            raise ValueError(f"身份技能数量无效：{eid}")
        for field in ("workflow", "quality_checks"):
            values = item.get(field)
            if not isinstance(values, list) or not 3 <= len(values) <= 12:
                raise ValueError(f"身份{field}无效：{eid}")
            if any(not isinstance(value, str) or not value.strip() for value in values):
                raise ValueError(f"身份{field}含有空项目：{eid}")
        if "工作流程" not in item["system_prompt"] or "交付自检" not in item["system_prompt"]:
            raise ValueError(f"身份提示词缺少流程或自检：{eid}")
        ids.add(eid)
        names.add(name)
        domains.add(str(item.get("domain") or ""))
    if domains != {"info", "data", "doc", "code", "desktop", "dispatch"}:
        raise ValueError("员工身份库板块不完整")
    return raw


def categories() -> list[dict[str, str]]:
    return copy.deepcopy(_load().get("domains") or [])


def get_preset(preset_id: str) -> dict[str, Any] | None:
    eid = str(preset_id or "").strip()
    if not eid:
        return None
    for item in _load()["items"]:
        if item["id"] == eid:
            return copy.deepcopy(item)
    return None


def search(*, query: str = "", domain: str = "", page: int = 1,
           page_size: int = 36) -> dict[str, Any]:
    terms = [term for term in str(query or "").strip().casefold().split() if term]
    selected_domain = str(domain or "").strip()
    size = max(1, min(MAX_PAGE_SIZE, int(page_size or 36)))
    number = max(1, int(page or 1))
    rows = []
    for item in _load()["items"]:
        if selected_domain and item.get("domain") != selected_domain:
            continue
        if terms:
            haystack = " ".join(str(item.get(key) or "") for key in (
                "name", "role", "duty", "deliverables", "domain_name", "scenario", "tags",
                "skill_ids", "workflow", "quality_checks",
            )).casefold()
            if not all(term in haystack for term in terms):
                continue
        rows.append(item)
    total = len(rows)
    start = (number - 1) * size
    page_items = copy.deepcopy(rows[start:start + size])
    return {
        "ok": True,
        "total": total,
        "count": EXPECTED_COUNT,
        "page": number,
        "page_size": size,
        "pages": max(1, (total + size - 1) // size),
        "items": page_items,
        "domains": categories(),
    }


__all__ = ["CATALOG_FILE", "EXPECTED_COUNT", "categories", "get_preset", "search"]
