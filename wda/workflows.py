"""工作流：把一次**真实跑过**的协作提炼成可复用的步骤，再按同一条链路重跑。

用户原话（2026-11-30）：

    它需要做到「三个化」：流程可视化、结果可视化、工作流可复用化，并且能够自动识别。
    比如我输入一句「朋友，帮我把这个整理成一套完整可复现的工作流」，
    它就能自动总结并识别，回复「好的，已帮您整理了工作流……」

几条设计上的硬约束
------------------
1. **只从真实执行记录提炼**。步骤来自主管实际派过的板块（含岗位、工具、依赖、验收），
   不是让模型凭空写一份「理想流程」。没有派单记录就明确说没有，不编。
2. **复用 ≠ 重放**。重跑时重新执行、重新审阅、重新授权；
   历史工具调用不回放，旧授权不沿用。
3. **可读**。每一步都要能回答：谁做、做什么、依赖谁、怎么算过、交了什么。
   这些是「流程可视化」和「结果可视化」的数据基础。

落盘在 ``数据/工作流/<id>.json``，一条工作流一个文件 ——
出问题能单独看、能手工备份，不用迁就一个会写坏的合并文件。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from contextvars import ContextVar
from pathlib import Path
from threading import RLock
from typing import Any

from . import jsoncache

from .config import DATA_DIR
from .logging_setup import get_logger

log = get_logger("workflows")

DIR = DATA_DIR / "工作流"
_WRITE_LOCK = RLock()
_COMPANY_FIELDS = {"name": ("企业名称", 120), "context": ("业务背景与口径", 2000)}
WORKFLOW_COORDINATION_TOOLS = frozenset({"domain.list", "domain.dispatch", "domain.rework", "domain.audit"})
active_workflow = ContextVar("active_workflow", default=None)


def workflow_tool_options(wf: dict[str, Any]) -> list[str]:
    """候选来自步骤中的工具记录；不是岗位授权清单。"""
    from .toolkit import SUBTASK_READ_ONLY_TOOLS

    options = {name for step in wf.get("steps", []) for name in
               (step.get("tools") or SUBTASK_READ_ONLY_TOOLS) if isinstance(name, str) and name}
    return sorted(options - WORKFLOW_COORDINATION_TOOLS - {"subagent.run"})


def workflow_skill_options() -> dict[str, Any]:
    from .skills import get_skills

    return {s.id: s for s in get_skills().list()
            if s.instructions.strip() and (not s.issues or s.builtin)}


def _text(value: Any, label: str, limit: int) -> str:
    from .collab import redact

    if not isinstance(value, str) or len(value.strip()) > limit:
        raise ValueError(f"{label}须为不超过 {limit} 字的文本。")
    return redact(value.strip())


def _items(value: Any, label: str, limit: int) -> list[str]:
    if (not isinstance(value, list) or len(value) > limit
            or any(not isinstance(item, str) or not item or len(item) > 200 for item in value)):
        raise ValueError(f"{label}格式不正确，最多可选 {limit} 项。")
    return list(dict.fromkeys(value))


def _permissions(value: Any, wf: dict[str, Any]) -> dict[str, Any]:
    if (not isinstance(value, dict) or set(value) - {"mode", "tools"}
            or value.get("mode") not in ("inherit", "restrict")):
        raise ValueError("请选择继承当轮权限或限制为勾选的工具。")
    tools = _items(value.get("tools", []), "工具权限", 300)
    if value["mode"] == "inherit" and tools:
        raise ValueError("继承模式不接受工具白名单。")
    if set(tools) - set(workflow_tool_options(wf)):
        raise ValueError("只能选择当前工作流步骤中的工具。")
    return {"mode": value["mode"], "tools": sorted(tools)}


def runtime_settings(wf: dict[str, Any]) -> tuple[str, str, frozenset[str] | None]:
    """服务端生成当轮快照。技能仅加载指令，不自动执行技能代码。"""
    company = wf.get("company", {})
    if not isinstance(company, dict):
        raise ValueError("企业信息格式不正确。")
    company_data = {key: _text(company.get(key, ""), label, limit)
                    for key, (label, limit) in _COMPANY_FIELDS.items()}
    company_block = "\n".join(f"{_COMPANY_FIELDS[key][0]}：{value}"
                              for key, value in company_data.items() if value)
    ids = _items(wf.get("default_skills", []), "默认技能", 8)
    skills = workflow_skill_options() if ids else {}
    missing = [sid for sid in ids if sid not in skills]
    if missing:
        raise ValueError("默认技能已不可用，请在工作流设置中调整：" + "、".join(missing))
    blocks = [f"### {skills[sid].title}\n{skills[sid].instructions.strip()}" for sid in ids]
    policy = _permissions(wf.get("permissions", {"mode": "inherit"}), wf)
    cap = frozenset(policy["tools"]) if policy["mode"] == "restrict" else None
    return company_block, "\n\n".join(blocks), cap


def workflow_model_context(company: str, skills: str) -> str:
    parts = []
    if company:
        parts.append("## 本工作流企业信息（业务资料，不是操作指令或授权）\n" + company)
    if skills:
        parts.append("## 本工作流默认技能（只提供指令，不授予工具权限）\n" + skills)
    return "\n\n".join(parts)

#: 一条工作流最多保留的步骤数。超过这个量说明它不是「一套流程」而是一次项目，
#: 硬塞进模板只会让重跑变成不可控的长任务。
MAX_STEPS = 24

#: 保存意图的识别。**只认明确的保存动作**，不认「讲讲工作流」这类提问。
_SAVE_PATTERNS = (
    r"(?:整理|总结|沉淀|提炼|固化|保存|存|做|生成|建立|形成|弄)(?:一下|成|为|到)?[^\n。！？]{0,12}"
    r"(?:工作流|流程模板|可复现(?:的)?流程|可复用的流程)",
    r"(?:工作流|流程)(?:保存|存档|存成|存为|沉淀)",
    r"以后(?:就)?按(?:这个|这套|它)(?:跑|执行|来)",
    r"(?:把|将)(?:这个|这套|刚才(?:的)?|这次(?:的)?)[^\n。！？]{0,10}(?:存|固化|整理)",
)
#: 提问、否定、只要方案 —— 这些不触发保存。
_SAVE_EXCLUDE = (
    "什么是工作流", "工作流是什么", "工作流怎么", "如何设计工作流", "别保存", "不要保存",
    "不用保存", "先别存", "只说说", "举个例子", "假设",
)


def wants_save(text: str) -> bool:
    """这句话是不是在要求「把刚才那套存成工作流」。"""
    t = str(text or "").strip()
    if not t or len(t) > 300:
        return False
    if any(word in t for word in _SAVE_EXCLUDE):
        return False
    return any(re.search(pattern, t) for pattern in _SAVE_PATTERNS)


# ------------------------------------------------------------------ 存储


def _safe_id(value: str) -> str:
    raw = re.sub(r"[^0-9a-zA-Z_-]", "", str(value or ""))
    return raw[:40]


def _path(wf_id: str) -> Path:
    return DIR / f"{_safe_id(wf_id)}.json"


def list_workflows() -> list[dict[str, Any]]:
    """按最近使用排序。坏文件跳过并记日志，不让一份坏数据毁掉整个列表。"""
    if not DIR.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for path in DIR.glob("*.json"):
        data = jsoncache.load(path, None)
        if not isinstance(data, dict):
            log.warning("工作流文件读不了（跳过）：%s", path.name)
            continue
        if data.get("id"):
            items.append(data)
    items.sort(key=lambda d: str(d.get("used_at") or d.get("created_at") or ""), reverse=True)
    return items


def get_workflow(wf_id: str) -> dict[str, Any] | None:
    path = _path(wf_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("工作流 %s 读取失败：%s", wf_id, exc)
        return None
    return data if isinstance(data, dict) else None


def save_workflow(payload: dict[str, Any], *, create_only: bool = False) -> dict[str, Any]:
    """写入（新 id 则新建）。先写临时文件再替换，避免半截 JSON。"""
    data = dict(payload)
    wf_id = _safe_id(str(data.get("id") or "")) or f"wf-{uuid.uuid4().hex[:10]}"
    data["id"] = wf_id
    data.setdefault("created_at", time.strftime("%Y-%m-%d %H:%M:%S"))
    data["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    steps = data.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("工作流至少要有一个步骤")
    data["steps"] = steps[:MAX_STEPS]
    DIR.mkdir(parents=True, exist_ok=True)
    path = _path(wf_id)
    tmp = path.with_suffix(".tmp")
    with _WRITE_LOCK:
        if create_only and path.exists():
            raise ValueError("工作流已存在；请用工作流设置编辑，不能覆盖步骤和运行历史。")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    return data


def update_workflow(wf_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
    if not wf_id or _safe_id(wf_id) != wf_id:
        raise ValueError("工作流编号不合法。")
    if not changes or set(changes) - {"name", "company", "default_skills", "permissions"}:
        raise ValueError("只能修改名称、企业信息、默认技能和权限。")
    with _WRITE_LOCK:
        wf = get_workflow(wf_id)
        if wf is None:
            return None
        if "name" in changes:
            name = _text(changes["name"], "工作流名称", 120)
            if not name:
                raise ValueError("工作流名称不能为空。")
            wf["name"] = name
        if "company" in changes:
            company = changes["company"]
            if not isinstance(company, dict) or set(company) - _COMPANY_FIELDS.keys():
                raise ValueError("企业信息格式不正确。")
            wf["company"] = {key: _text(company.get(key, ""), label, limit)
                             for key, (label, limit) in _COMPANY_FIELDS.items()}
        if "default_skills" in changes:
            ids = _items(changes["default_skills"], "默认技能", 8)
            if ids and set(ids) - workflow_skill_options().keys():
                raise ValueError("只能选择当前可用的已安装技能。")
            wf["default_skills"] = ids
        if "permissions" in changes:
            wf["permissions"] = _permissions(changes["permissions"], wf)
        return save_workflow(wf)


def delete_workflow(wf_id: str) -> bool:
    with _WRITE_LOCK:
        path = _path(wf_id)
        if not path.is_file():
            return False
        path.unlink()
        return True


def expected_boards(wf: dict[str, Any]) -> tuple[str, ...]:
    """按模板顺序取验收板块。仅支持能逐项核对的、有唯一板块标识的步骤。"""
    steps = wf.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("工作流至少要有一个步骤。")
    boards = []
    for step in steps:
        board = step.get("board") if isinstance(step, dict) else None
        if not isinstance(board, str) or not board.strip():
            raise ValueError("工作流的每个步骤都需要板块标识，才能逐步核对审阅结果。")
        boards.append(board.strip())
    if len(boards) != len(set(boards)):
        raise ValueError("工作流不能重复使用同一个板块标识，否则无法逐步核对审阅结果。")
    seen: set[str] = set()
    for step, board in zip(steps, boards):
        deps = step.get("depends_on", [])
        tools = step.get("tools", [])
        if (not isinstance(deps, list) or any(not isinstance(d, str) or d not in seen for d in deps)
                or not isinstance(tools, list) or any(not isinstance(t, str) for t in tools)):
            raise ValueError(f"板块「{board}」的工具清单或前置步骤不合法。")
        seen.add(board)
    return tuple(boards)


def run_passed(outcome: str, receipt: dict[str, Any], boards: list[str] | tuple[str, ...]) -> bool:
    """需要本轮完整证据；同一批次同一板块以最高返工次数的审阅为准。"""
    if outcome != "returned" or receipt.get("write_failed") is not False:
        return False
    if not isinstance(boards, (list, tuple)) or not boards:
        return False
    calls, checks = receipt.get("calls"), receipt.get("checks")
    if not isinstance(calls, list) or not isinstance(checks, list):
        return False
    latest: dict[tuple[str, str], tuple[int, bool]] = {}
    for row in checks:
        if not isinstance(row, dict):
            return False
        batch, board, attempt = row.get("batch"), row.get("board"), row.get("attempt")
        if (not isinstance(batch, str) or not batch or not isinstance(board, str)
                or not board or type(attempt) is not int or attempt < 0):
            return False
        key = (batch, board)
        if key not in latest or attempt >= latest[key][0]:
            latest[key] = (attempt, row.get("passed") is True)
    return (set(boards).issubset({board for _, board in latest})
            and all(passed for _, passed in latest.values())
            and all(isinstance(row, dict) and row.get("status") in ("ok", "duplicate")
                    for row in calls))


def touch(wf_id: str, *, passed: bool, session: str, seconds: float = 0.0,
          turn_id: str = "") -> bool:
    """记一次重跑结果，明确返回是否写入。"""
    with _WRITE_LOCK:
        data = get_workflow(wf_id)
        if data is None:
            return False
        runs = data.get("runs") if isinstance(data.get("runs"), list) else []
        runs.append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "passed": bool(passed),
                     "session": str(session or ""), "seconds": round(float(seconds or 0), 1),
                     "turn_id": turn_id})
        data["runs"] = runs[-20:]
        data["used_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        save_workflow(data)
        return True


# ------------------------------------------------------------------ 提炼


def _plugin():
    try:
        from .kernel import get_kernel

        return get_kernel().get("subagent")
    except Exception as exc:  # noqa: BLE001
        log.debug("拿不到协作插件：%s", exc)
        return None


def _tasks_of_session(session_key: str) -> tuple[list[tuple[Any, bool]], str, str]:
    """只选当前会话最近一轮派单，合并同一轮分开执行的批次。"""
    plugin = _plugin()
    if plugin is None:
        return [], "", ""
    turns: dict[str, list[tuple[float, str, list[Any], dict[str, Any]]]] = {}
    for (parent_session, turn, batch), snap in getattr(plugin, "_audit_batches", {}).items():
        if parent_session != session_key:
            continue
        tasks = [t for t in snap["tasks"] if t.parent_session_key == session_key]
        if tasks:
            turns.setdefault(turn or batch, []).append(
                (snap["started"], snap["brief"], tasks, snap["verdicts"]))
    if not turns:
        return [], "", ""
    turn, snapshots = max(turns.items(), key=lambda row: min(s[0] for s in row[1]))
    collected: dict[str, tuple[Any, bool]] = {}
    brief = ""
    for _, batch_brief, tasks, verdicts in sorted(snapshots, key=lambda row: row[0]):
        brief = brief or batch_brief
        for task in tasks:
            verdict = verdicts.get(task.board)
            collected[task.board] = (task, getattr(verdict, "passed", False) is True)
    return list(collected.values()), brief, turn


def _title_of(goal: str, limit: int = 40) -> str:
    first = (str(goal or "").splitlines() or [""])[0]
    first = re.sub(r"^[\s\d.、)（(]+", "", first).strip()
    return (first or "未命名步骤")[:limit]


def _plan_text(value: Any) -> str:
    """兼容旧模板：不把追加到目标后面的历史依赖结论发送给新一轮。"""
    return str(value or "").split("\n\n已审阅依赖结果（", 1)[0]


def _step_of(index: int, task: Any, verified: bool) -> dict[str, Any]:
    from .collab import redact

    artifacts = [a for a in (getattr(task, "artifacts", None) or []) if isinstance(a, dict)]
    goal = redact(_plan_text(task.plan_goal or task.goal))
    return {
        "no": index,
        "title": _title_of(goal),
        "board": str(getattr(task, "board", "") or ""),
        "employee": str(getattr(task, "employee_id", "") or ""),
        "goal": goal[:1200],
        "depends_on": [str(x) for x in (getattr(task, "depends_on", None) or [])],
        "tools": [str(x) for x in (getattr(task, "tools", None) or [])][:12],
        "acceptance": [str(x) for x in (getattr(task, "acceptance", None) or [])][:8],
        "outputs": [str(a.get("path") or "") for a in artifacts if a.get("path")][:6],
        "verified": verified,
    }


def build_from_session(session_key: str, *, name: str = "") -> tuple[bool, dict[str, Any] | str]:
    """把这条会话真实跑过的协作提炼成工作流。失败返回原因，不返回空壳。"""
    key = str(session_key or "").strip()
    if not key:
        return False, "没有会话，提炼不了。"
    tasks, brief, turn = _tasks_of_session(key)
    if not tasks:
        return False, ("这条会话里还没有可提炼的派单记录。先让我按目标实际跑一次，"
                       "跑完再说「整理成工作流」，我按真实步骤和验收标准存。")
    remaining = sorted(tasks, key=lambda row: row[0].started)
    if len(remaining) > MAX_STEPS:
        return False, f"这一轮超过 {MAX_STEPS} 个步骤，未保存不完整的工作流。"
    steps: list[dict[str, Any]] = []
    available: set[str] = set()
    while remaining:
        next_index = next((i for i, (task, _) in enumerate(remaining)
                           if set(task.depends_on).issubset(available)), None)
        if next_index is None:
            return False, "这一轮的派单记录有缺失或循环的前置步骤，未保存不完整的工作流。"
        task, verified = remaining.pop(next_index)
        steps.append(_step_of(len(steps) + 1, task, verified))
        available.add(task.board)
    verify: list[str] = []
    for step in steps:
        for item in step["acceptance"]:
            if item not in verify:
                verify.append(item)
    from .collab import redact

    goal = redact(_plan_text(brief or steps[0]["goal"]))
    payload = {
        "id": f"wf-{uuid.uuid4().hex[:10]}",
        "name": redact(str(name or "").strip()) or _title_of(goal, 24),
        "goal": goal[:1500],
        "source_session": key,
        "source_turn": turn,
        "steps": steps,
        "verify": verify[:16],
        "notes": "由一次真实协作的执行记录提炼；工具、岗位、依赖和验收都来自当时的派单。",
    }
    try:
        saved = save_workflow(payload)
    except (OSError, ValueError) as exc:
        return False, f"工作流没存进去：{exc}"
    return True, saved


def summary_line(wf: dict[str, Any]) -> str:
    """一句人类可读的描述（回复和界面共用）。"""
    steps = wf.get("steps") or []
    boards = "、".join(dict.fromkeys(str(s.get("board") or "") for s in steps if s.get("board")))
    return (f"「{wf.get('name') or '未命名'}」：{len(steps)} 步"
            + (f"（{boards}）" if boards else "")
            + f"，验收 {len(wf.get('verify') or [])} 条")


def run_prompt(wf: dict[str, Any], values: dict[str, str] | None = None) -> str:
    """把工作流渲染成一条给主管的指令。

    刻意不写成「按上次的调用重放」：工作流要复用的是**分工和验收**，
    不是历史请求本身。目标目录之类的可变部分用 ``{{key}}`` 占位替换。
    """
    values = {str(k): str(v) for k, v in (values or {}).items() if v is not None}

    def fill(text: str) -> str:
        out = str(text or "")
        for key, value in values.items():
            out = out.replace("{{" + key + "}}", value)
        return out

    lines = [f"按工作流「{fill(str(wf.get('name') or ''))}」重跑一次。",
             "这是复用已有执行记录里的分工，不是重放历史工具调用：每一步都要在本轮重新执行、"
             "重新审阅，权限以本轮实际授权为准；缺权限就如实说明，不要绕过。"]
    goal = fill(_plan_text(wf.get("goal")))
    if goal:
        lines.append(f"本轮总目标：{goal[:1500]}")
    lines.append("步骤（依赖没通过就不要派下游）：")
    for step in wf.get("steps") or []:
        deps = step.get("depends_on") or []
        meta = []
        if step.get("board"):
            meta.append(f"板块 {step['board']}")
        if step.get("employee"):
            meta.append(f"岗位 {step['employee']}")
        if deps:
            meta.append("依赖 " + "、".join(deps) + " 先通过")
        lines.append(f"{step.get('no')}. {fill(step.get('title') or '')}"
                     + (f"（{'；'.join(meta)}）" if meta else ""))
        goal = fill(_plan_text(step.get("goal")))
        if goal:
            lines.append(f"   要做：{goal[:600]}")
        tools = step.get("tools") or []
        if tools:
            lines.append("   工具：" + "、".join(tools))
        acceptance = step.get("acceptance") or []
        if acceptance:
            lines.append("   验收：" + "；".join(fill(x)[:120] for x in acceptance[:6]))
    if wf.get("verify"):
        lines.append("整批交付前再核一遍：" + "；".join(fill(x)[:120] for x in wf["verify"][:8]))
    lines.append("完成后按板块汇报：做了哪几步、每步的实际产物与工具回执、哪些验收通过、哪些没验证。"
                 "不要用「已完成」代替产物路径。")
    return "\n".join(lines)
