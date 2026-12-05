"""Agent 预设 —— AgentTeam 自己的「预制的员工」。

DS-Bot 的「Agent 预设」原本是引擎自带的 standard / ptc / minimal / cordis 四份
人格模板。这个项目里真正预制好的人在 AgentTeam 这边：

* 6 个内置岗位（EMPLOYEE_DOMAINS）——信息核验、表格、文稿、代码、桌面、调度；
* wda/data/employee_presets.json 那份 1500 条员工身份库（行业研究员、财务
  分析师……）。

这个模块只做两件事：把它们整理成前端「Agent 预设」页要的形状，以及
「某个预设到底包含什么字段」这一条解析。选预设之后怎么落到员工身上，由
handlers.update_bot / handlers.create_bot 负责。
"""

from __future__ import annotations

import copy
import time
from typing import Any

from .store import read_json, write_json

#: 内置岗位的预设 id 前缀。身份库的 id 直接用目录里的 p_info_01_01 那种。
BUILTIN_PREFIX = "builtin-"

#: 用户自己存下来的预设（「我的预设」）。
MINE_PREFIX = "mine-"

#: 身份库一次一页。前端「Agent 预设」页用搜索 + 分页取。
PAGE_SIZE = 24

#: 预设落到员工身上的字段。name 不在此列 —— 选预设是换「怎么干活」，
#: 不是把用户给这个 Bot 起的名字改掉。
APPLIED_FIELDS = (
    "role", "duty", "tool_policy", "skill_ids", "system_prompt",
    "workflow", "quality_checks", "deliverables", "tags",
    "category", "scenario", "preset_id", "domain",
)


def builtin_presets() -> list[dict[str, Any]]:
    from ..device_skills import EMPLOYEE_DOMAINS

    rows: list[dict[str, Any]] = []
    for domain in copy.deepcopy(EMPLOYEE_DOMAINS):
        rows.append({
            "id": f"{BUILTIN_PREFIX}{domain['id']}",
            "name": str(domain["employee_name"]),
            "role": str(domain["role"]),
            "duty": str(domain["duty"]),
            "tool_policy": str(domain["tool_policy"]),
            "domain": str(domain["id"]),
            "skill_ids": [],
            "system_prompt": "",
            "workflow": [],
            "quality_checks": [],
            "deliverables": "",
            "tags": ["内置岗位", str(domain["name"])],
            "category": "内置岗位",
            "scenario": "通用",
            "builtin": True,
            "description": f"{domain['role']} · {domain['duty']}",
        })
    return rows


def _catalog_row(preset_id: str) -> dict[str, Any] | None:
    from ..employee_catalog import get_preset

    try:
        item = get_preset(preset_id)
    except Exception:  # noqa: BLE001 - 身份库读不出来就当没有这个预设
        return None
    if not isinstance(item, dict):
        return None
    description = " · ".join(
        part for part in (
            str(item.get("role") or ""),
            str(item.get("scenario") or ""),
            str(item.get("domain_name") or ""),
        ) if part
    )
    return {
        "id": str(item.get("id")),
        "name": str(item.get("name") or item.get("id")),
        "role": str(item.get("role") or ""),
        "duty": str(item.get("duty") or ""),
        "tool_policy": str(item.get("tool_policy") or "command"),
        "domain": str(item.get("domain") or ""),
        "skill_ids": list(item.get("skill_ids") or []),
        "system_prompt": str(item.get("system_prompt") or ""),
        "workflow": list(item.get("workflow") or []),
        "quality_checks": list(item.get("quality_checks") or []),
        "deliverables": str(item.get("deliverables") or ""),
        "tags": list(item.get("tags") or []),
        "category": str(item.get("category") or "专家身份"),
        "scenario": str(item.get("scenario") or ""),
        "builtin": False,
        "description": description,
    }


def _my_rows() -> list[dict[str, Any]]:
    saved = read_json("my-presets.json", [])
    if not isinstance(saved, list):
        return []
    rows: list[dict[str, Any]] = []
    for item in saved:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        row = {key: copy.deepcopy(item.get(key)) for key in ("id", "name", "description", *APPLIED_FIELDS)}
        row["name"] = str(row.get("name") or row["id"])
        row["builtin"] = False
        row["mine"] = True
        row["description"] = str(row.get("description") or row.get("role") or "")
        rows.append(row)
    return rows


def _write_my_rows(rows: list[dict[str, Any]]) -> None:
    payload = []
    for row in rows:
        item = {key: copy.deepcopy(row.get(key)) for key in ("id", "name", "description", *APPLIED_FIELDS)}
        payload.append(item)
    write_json("my-presets.json", payload)


def my_presets(*, query: str = "", domain: str = "") -> list[dict[str, Any]]:
    """用户自己存下的预设，按名字排序；可按关键词/板块筛。"""
    needle = str(query or "").strip().casefold()
    wanted = str(domain or "").strip()
    rows = [row for row in _my_rows()
            if (not wanted or row.get("domain") == wanted)
            and (not needle or needle in " ".join(
                str(row.get(key) or "") for key in ("name", "description", "role", "duty")
            ).casefold())]
    return sorted(rows, key=lambda row: str(row.get("name") or "").lower())


def save_my_preset(payload: dict[str, Any]) -> dict[str, Any]:
    """把一份岗位存进「我的预设」。

    来源三选一：某个 Bot 现在怎么干（``fromBotId``）、某份已有预设
    （``fromPresetId``）、或者只给名字现场写（``fields``）。同名不覆盖：
    存两份同名预设是允许的，id 各自独立。
    """
    from .errors import invalid, missing

    body = payload if isinstance(payload, dict) else {}
    name = str(body.get("name") or "").strip()[:60]
    if not name:
        raise invalid("给这个预设起个名字")

    fields: dict[str, Any] = {}
    for key in APPLIED_FIELDS:
        if key in body and body[key] is not None:
            fields[key] = copy.deepcopy(body[key])

    source_id = str(body.get("fromPresetId") or "").strip()
    if source_id:
        preset = resolve(source_id)
        if preset is None:
            raise missing("没有这个预设")
        for key in APPLIED_FIELDS:
            if preset.get(key) is not None:
                fields[key] = copy.deepcopy(preset.get(key))

    bot_id = str(body.get("fromBotId") or "").strip()
    if bot_id:
        from ..device_skills import employee_context

        employee = employee_context(bot_id)
        if not employee:
            raise missing("没有这个员工")
        for key in APPLIED_FIELDS:
            if employee.get(key) is not None:
                fields[key] = copy.deepcopy(employee.get(key))

    wanted_id = str(body.get("id") or "").strip()
    rows = _my_rows()
    existing = next((row for row in rows if row["id"] == wanted_id), None) if wanted_id else None
    preset_id = existing["id"] if existing else f"{MINE_PREFIX}{int(time.time() * 1000):x}"
    row: dict[str, Any] = {
        "id": preset_id,
        "name": name,
        "description": str(body.get("description") or fields.get("role") or "").strip()[:200],
        **{key: copy.deepcopy(fields.get(key, existing.get(key) if existing else None)) for key in APPLIED_FIELDS},
    }
    row["preset_id"] = ""
    if existing is not None:
        rows = [row if item["id"] == preset_id else item for item in rows]
    else:
        rows.append(row)
    _write_my_rows(rows)
    saved_row = next((item for item in _my_rows() if item["id"] == preset_id), None)
    return saved_row or row


def remove_my_preset(preset_id: str) -> bool:
    pid = str(preset_id or "").strip()
    if not pid.startswith(MINE_PREFIX):
        return False
    rows = [row for row in _my_rows() if row["id"] != pid]
    _write_my_rows(rows)
    # 删掉正在当默认的、或正在被 Bot 用着的，就把那两处引用一起清掉。
    if default_preset_id() == pid:
        write_json("preset-default.json", {"id": ""})
    owners = bot_presets()
    for employee_id, chosen in list(owners.items()):
        if chosen == pid:
            remember_bot_preset(employee_id, "")
    return True


#: 「加入内置」的身份库 id。只影响下拉和设置页分组，不改 builtin 分类。
PINNED_FILE = "preset-builtin.json"
PINNED_LIMIT = 200


def pinned_ids() -> list[str]:
    """本机记住的「加入内置」身份库 id，按加入顺序（最近的在最前）。"""
    saved = read_json(PINNED_FILE, {"ids": []})
    raw = saved.get("ids") if isinstance(saved, dict) else None
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        pid = str(item or "").strip()
        if pid and pid not in out:
            out.append(pid)
    return out[:PINNED_LIMIT]


def pinned_rows() -> list[dict[str, str]]:
    """设置页分组用：不在当前分页里的条目也要有名字和描述。"""
    rows: list[dict[str, str]] = []
    for pid in pinned_ids():
        row = _catalog_row(pid)
        if row is not None:
            rows.append({"id": row["id"], "name": row["name"], "description": row["description"]})
    return rows


def toggle_pinned(preset_id: str, pinned: bool) -> list[str]:
    """勾上/取消。只接受身份库条目：内置岗位和「我的预设」本来就在下拉里。"""
    from .errors import missing

    pid = str(preset_id or "").strip()
    if not pid or pid.startswith(MINE_PREFIX) or pid.startswith(BUILTIN_PREFIX):
        raise missing("这个预设本来就在内置里")
    if pinned and _catalog_row(pid) is None:
        raise missing("没有这个预设")
    ids = pinned_ids()
    if pinned:
        if pid not in ids:
            ids.insert(0, pid)
    else:
        ids = [item for item in ids if item != pid]
    write_json(PINNED_FILE, {"ids": ids[:PINNED_LIMIT]})
    return ids[:PINNED_LIMIT]


def resolve(preset_id: str) -> dict[str, Any] | None:
    """预设 id → 完整字段。内置岗位、身份库、我的预设走同一张脸。"""
    pid = str(preset_id or "").strip()
    if not pid:
        return None
    if pid.startswith(BUILTIN_PREFIX):
        return next((row for row in builtin_presets() if row["id"] == pid), None)
    if pid.startswith(MINE_PREFIX):
        return next((row for row in _my_rows() if row["id"] == pid), None)
    return _catalog_row(pid)


def preset_fields(preset: dict[str, Any]) -> dict[str, Any]:
    """预设里可以写到员工身上的那部分（不含 id / name / enabled）。"""
    out: dict[str, Any] = {}
    for field in APPLIED_FIELDS:
        if field in preset:
            out[field] = copy.deepcopy(preset[field])
    out["preset_id"] = str(preset.get("id") or "")
    return out


def default_preset_id() -> str:
    saved = read_json("preset-default.json", {})
    if not isinstance(saved, dict):
        return ""
    pid = str(saved.get("id") or "").strip()
    return pid if pid and resolve(pid) is not None else ""


def set_default_preset(preset_id: str) -> str:
    from .errors import missing

    pid = str(preset_id or "").strip()
    if pid and resolve(pid) is None:
        raise missing("没有这个预设")
    write_json("preset-default.json", {"id": pid})
    return pid


def bot_presets() -> dict[str, str]:
    saved = read_json("bot-presets.json", {})
    if not isinstance(saved, dict):
        return {}
    return {str(key): str(value) for key, value in saved.items() if isinstance(value, str) and value}


def bot_preset_id(employee_id: str) -> str:
    return bot_presets().get(str(employee_id or ""), "")


def remember_bot_preset(employee_id: str, preset_id: str) -> None:
    saved = bot_presets()
    key = str(employee_id or "")
    if not key:
        return
    if preset_id:
        saved[key] = str(preset_id)
    else:
        saved.pop(key, None)
    write_json("bot-presets.json", saved)


def _baselines() -> dict[str, Any]:
    saved = read_json("preset-baseline.json", {})
    return saved if isinstance(saved, dict) else {}


def stash_baseline(employee_id: str, employee: dict[str, Any]) -> None:
    """选预设前把员工原本那几个字段存一份，取消预设时还回去。"""
    saved = _baselines()
    key = str(employee_id or "")
    if not key or key in saved:
        return
    saved[key] = {field: copy.deepcopy(employee.get(field)) for field in APPLIED_FIELDS}
    write_json("preset-baseline.json", saved)


def pop_baseline(employee_id: str) -> dict[str, Any] | None:
    saved = _baselines()
    key = str(employee_id or "")
    row = saved.pop(key, None)
    write_json("preset-baseline.json", saved)
    return row if isinstance(row, dict) else None


def _bot_rows() -> list[dict[str, str]]:
    """「从某个 Bot 复制」那份清单：id 和界面上的名字。"""
    try:
        from ..device_skills import employee_snapshot

        items = employee_snapshot().get("items") or []
    except Exception:  # noqa: BLE001 - 员工表读不出来就当没有 Bot
        return []
    return [
        {"id": str(item.get("id")), "name": str(item.get("name") or item.get("id"))}
        for item in items
        if item.get("id") and item.get("enabled") is not False
    ]


def list_presets(*, query: str = "", domain: str = "", page: int = 1,
                 page_size: int = PAGE_SIZE) -> dict[str, Any]:
    """前端「Agent 预设」页的数据：内置岗位 + 身份库（可按关键词/板块筛）。"""
    needle = str(query or "").strip().casefold()
    wanted = str(domain or "").strip()
    builtin = [
        row for row in builtin_presets()
        if (not wanted or row.get("domain") == wanted)
        and (not needle or needle in " ".join(
            str(row.get(key) or "") for key in ("name", "role", "duty", "category")
        ).casefold())
    ]
    catalog: list[dict[str, Any]] = []
    total = 0
    pages = 1
    start_page = 1
    try:
        from ..employee_catalog import search

        found = search(query=query, domain=domain, page=page, page_size=page_size)
        total = int(found.get("total") or 0)
        pages = int(found.get("pages") or 1)
        start_page = int(found.get("page") or 1)
        for item in found.get("items") or []:
            row = _catalog_row(str(item.get("id") or ""))
            if row is not None:
                catalog.append(row)
    except Exception:  # noqa: BLE001 - 身份库坏了也不能让整页打不开
        catalog = []

    default = default_preset_id()
    mine = my_presets(query=query, domain=domain)
    for row in [*mine, *builtin, *catalog]:
        row["isDefault"] = row["id"] == default
    domains: list[dict[str, Any]] = []
    try:
        from ..employee_catalog import categories

        domains = [
            {"id": str(item.get("id") or ""), "name": str(item.get("name") or item.get("id") or "")}
            for item in categories() if isinstance(item, dict) and item.get("id")
        ]
    except Exception:  # noqa: BLE001
        domains = []
    return {
        "available": True,
        "writable": True,
        "revision": int(time.time()),
        "presets": [*builtin, *catalog],
        "mine": mine,
        "pinned": pinned_rows(),
        "bots": _bot_rows(),
        "builtinCount": len(builtin),
        "mineCount": len(mine),
        "libraryTotal": total,
        "page": start_page,
        "pages": pages,
        "defaultId": default,
        "domains": domains,
    }


def compact_presets() -> list[dict[str, Any]]:
    """下拉用得着的那份短清单：内置岗位 + 我的预设 + 正在被用/被设为默认的身份库条目。

    1500 条全塞进下拉等于没法选；完整目录留给设置里的「Agent 预设」页。
    """
    rows = [*my_presets(), *builtin_presets()]
    extra_ids: list[str] = []
    for pid in [*bot_presets().values(), default_preset_id(), *pinned_ids()]:
        if pid and not pid.startswith(MINE_PREFIX) and not pid.startswith(BUILTIN_PREFIX) and pid not in extra_ids:
            extra_ids.append(pid)
    for pid in extra_ids:
        row = _catalog_row(pid)
        if row is not None:
            rows.append(row)
    default = default_preset_id()
    return [
        {"id": row["id"], "name": row["name"], "description": row["description"],
         "builtin": bool(row.get("builtin")), "mine": bool(row.get("mine")),
         "isDefault": row["id"] == default}
        for row in rows
    ]


def preset_document(preset: dict[str, Any]) -> str:
    """「查看配置」里那份可读全文。"""
    lines = [
        f"# {preset.get('name') or preset.get('id')}",
        "",
        f"- 岗位：{preset.get('role') or '未填'}",
        f"- 板块：{preset.get('domain') or '未指定'}",
        f"- 工具权限组：{preset.get('tool_policy') or '未指定'}",
        f"- 分类：{preset.get('category') or '未分类'}",
    ]
    scenario = str(preset.get("scenario") or "").strip()
    if scenario:
        lines.append(f"- 场景：{scenario}")
    duty = str(preset.get("duty") or "").strip()
    if duty:
        lines.extend(["", "## 职责", "", duty])
    prompt = str(preset.get("system_prompt") or "").strip()
    if prompt:
        lines.extend(["", "## 岗位专业指令", "", prompt])
    workflow = preset.get("workflow") or []
    if workflow:
        lines.extend(["", "## 工作流程", ""])
        lines.extend(f"{index}. {step}" for index, step in enumerate(workflow, 1))
    checks = preset.get("quality_checks") or []
    if checks:
        lines.extend(["", "## 交付自检", ""])
        lines.extend(f"- {item}" for item in checks)
    deliverables = str(preset.get("deliverables") or "").strip()
    if deliverables:
        lines.extend(["", "## 交付物", "", deliverables])
    skills = preset.get("skill_ids") or []
    lines.extend(["", "## 绑定技能", "", "、".join(skills) if skills else "（无）"])
    return "\n".join(lines).strip() + "\n"


__all__ = [
    "BUILTIN_PREFIX", "MINE_PREFIX", "APPLIED_FIELDS",
    "builtin_presets", "my_presets", "save_my_preset", "remove_my_preset",
    "resolve", "preset_fields", "list_presets",
    "compact_presets", "preset_document",
    "default_preset_id", "set_default_preset",
    "bot_presets", "bot_preset_id", "remember_bot_preset",
    "stash_baseline", "pop_baseline",
    "PINNED_FILE", "pinned_ids", "pinned_rows", "toggle_pinned",
]
