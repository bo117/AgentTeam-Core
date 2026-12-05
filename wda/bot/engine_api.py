"""DS-Bot 界面的 endpoint 在内核里的落点。

背景
----
界面（`ui/`）用的是 DS-Bot 那套端点名，一共 291 个；内核原本只有 184 个。
缺的那些，`channel.dispatch()` 原来一律回 `bot/refused`「这个功能已关闭」——
**把「没有这个接口」说成「功能被关掉」**，用户会去设置里找开关，永远找不到。
这类「不报错、只是没效果」的回答，比直接报错更费时间。

这里按能力分三类处理，**没有第四类**：

1. 内核有真实存储的：真的读写，返回界面要的字段（定时任务、记忆、插件、会话、配置）。
2. 内核有能力但语义不同的：转换后调用内核（模型目录、更新检查、诊断日志）。
3. 内核确实没有的：明确回 `bot/not-implemented`，并说清缺什么。
   不假装能用，也不退回「已关闭」。

第 3 类在 `MISSING_REASONS` 里逐组写明原因，界面显示的是那句话。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config import DATA_DIR, LOG_DIR, config_path, get_config, save_config
from ..memory.store import get_memory
from ..pluginstore import get_plugins, plugin_enabled
from ..schedules import all_schedules, get_schedules
from ..session import get_sessions
from ..updater import check_release, installed_version, is_desktop
from .handlers import HANDLERS, endpoint
from .errors import BotError, invalid, missing, not_implemented
from .state import build_state
from .store import read_json, write_json

#: 界面插件目录。命名跟数据区一致用中文，同时认 DS-Bot 的英文名，
#: 免得已经有一份 `ui-plugins/` 的人升级之后发现「插件不见了」。
UI_PLUGINS_DIRS = (DATA_DIR / "界面插件", DATA_DIR / "ui-plugins")

#: 内核确实没有的能力，按前缀归组，说清缺的是什么。
#: 键是前缀，值是给用户看的一句话 —— 必须能回答「那我该怎么办」。
MISSING_REASONS: tuple[tuple[str, str], ...] = (
    ("chatgpt", "内核没有 ChatGPT 账号体系：登录、模型清单、登出都依赖 DS-Bot 的 OpenAI 授权链路，这一版没接。想用 OpenAI 模型，在设置里填 api_key。"),
    ("deepseek-service", "内核没有 DeepSeek 官方服务账号（余额、套餐）查询，只有自己的模型调用账本。"),
    ("engine-account", "内核没有引擎账号体系（登录/订阅/运行中任务），这一版只认配置里的 api_key。"),
    ("computer-", "内核的电脑操控走权限档位与桌面工具，没有界面要的「接管/交还/光标等待」这套会话协议。"),
    ("browser-", "内核没有可接管的浏览器实例，网页能力走本机 Edge 截图与读取，没有 takeover 语义。"),
    ("im-", "内核的微信通道是配置项（`配置.yaml` 的 wechat 段），没有界面要的配对/登录/重试状态机。"),
    ("phone-", "内核没有手机端配对。"),
    ("local-agent", "内核没有本地 Agent 池（多模型子代理编排），只有数字员工派单。"),
    ("engine-feedback", "内核没有反馈收集后端，反馈请直接写文件或提 issue。"),
    ("engine-plugins-install", "内核没有从远端安装插件的通道：插件从 `技能/`、MCP 配置和模式枚举里来，不下载包。"),
    ("engine-plugins-remove", "内核没有卸载插件的通道，只能关掉（`engine-plugins-toggle-plugin`）。"),
    ("engine-plugins-toggle-bundle", "内核没有「插件包」这一层，只有单个插件的开关。"),
    ("engine-plugins-exempt-version", "内核不做插件版本校验，没有豁免名单。"),
    ("engine-web-providers", "内核的模型供应商清单是静态表（`wda/ai/providers.py`），没有网页端供应商管理。"),
    ("engine-credentials", "内核的凭据写在 `配置/配置.yaml` 与密钥存储里，没有界面要的凭据描述/设置/清除三段式。"),
    ("dsh-update", "内核没有 DS-Bot 引擎的更新通道，只有 AgentTeam 自己的发布检查。"),
    ("repo-stars", "内核不访问 GitHub 统计星标。"),
    ("release-notes-claim", "内核没有发布说明的领取状态。"),
    ("diagnostics-", "内核没有独立的诊断数据库，日志在 `日志/` 目录，用 `diagnostics-log` 取。"),
    ("memory-layer", "内核的记忆只有「条目 + 重要度」，没有记忆层/始终注入这一档。"),
    ("memory-move", "内核的记忆不分区，没有「从 A 移到 B」这个概念。"),
    ("memory-pin", "内核的记忆没有置顶位，重要度（1-5）是唯一的权重。"),
    ("memory-restore", "内核没有记忆回收站，删掉就是删掉了。"),
    ("memory-tidy-undo", "内核不做批量整理，也就没有整批撤销。"),
    ("agent-adopt", "内核没有「收编外部 Agent」这个概念，数字员工只能新建。"),
    ("deepseek-synthesize", "内核不做语音合成（TTS），只有语音识别侧的输入。"),
    ("notices", "内核没有通告栏。"),
    ("hello", "内核没有握手接口，连接后第一条消息就是普通的对话消息。"),
    ("secret-store", "内核没有独立的密钥仓库面板，密钥在 `配置/配置.yaml`。"),
    ("speech-", "内核没有语音播报（TTS）与语音设置。"),
)


def _serialize(value: Any) -> Any:
    """把 dataclass / 简单对象转成能进 JSON 的结构。"""
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if hasattr(value, "__dict__"):
        return {k: v for k, v in vars(value).items() if not k.startswith("_")}
    return value


def _body(payload: Any) -> dict:
    return payload if isinstance(payload, dict) else {}


# --------------------------------------------------------------- 定时任务


def _schedule_session(schedule) -> str:
    """界面按「任务发到哪个对话」分组，用 `bot:<员工>` 这种 key。"""
    return f"bot:{schedule.employee_id}" if schedule.employee_id else "bot:chief"


def _schedule_view(schedule) -> dict:
    return {
        "id": str(schedule.id),
        "sessionId": _schedule_session(schedule),
        "title": schedule.title(),
        "prompt": schedule.text,
        "status": "active" if schedule.enabled else "paused",
        "when": schedule.when_text(),
        "nextRun": schedule.next_run().isoformat(timespec="minutes") if schedule.enabled else "",
        "runs": schedule.runs,
        "lastRun": datetime.fromtimestamp(schedule.last_run).isoformat(timespec="minutes") if schedule.last_run else "",
    }


def _all_task_views() -> list[dict]:
    views: list[dict] = []
    for store in all_schedules():
        for item in store.items:
            views.append(_schedule_view(item))
    views.sort(key=lambda row: row["id"], reverse=True)
    return views


@endpoint("schedules")
@endpoint("schedule-enable")
def schedules(_payload: dict) -> dict:
    """列出全部定时任务。界面在定时任务页和每个 Bot 的卡片上都读它。"""
    return {"tasks": _all_task_views(), "available": True}


@endpoint("schedule-create")
def schedule_create(payload: dict) -> dict:
    """界面表单 → 内核 Schedule。

    界面给的是 `{target, title, prompt, when:{kind,at|time|timeZone|weekdays|minutes}}`；
    内核的 Schedule 用的是 hour/minute/weekday/interval_minutes 这套字段，
    所以这里必须做一次换算 —— 直接存原样，调度器读不懂。
    """
    body = _body(payload)
    text = str(body.get("prompt") or "").strip()
    if not text:
        raise invalid("任务要做的事不能为空")
    when = body.get("when") if isinstance(body.get("when"), dict) else {}
    kind = str(when.get("kind") or "daily")
    target = str(body.get("target") or "")
    employee = "" if target in {"", "chief"} else target

    fields: dict[str, Any] = {"name": str(body.get("title") or "").strip(), "employee_id": employee}
    if kind == "at":
        try:
            moment = datetime.fromisoformat(str(when.get("at") or "").replace("Z", "+00:00"))
        except ValueError as exc:
            raise invalid("执行时间看不懂") from exc
        local = moment.astimezone()
        fields.update(kind="date", year=local.year, month=local.month, day=local.day,
                      hour=local.hour, minute=local.minute)
    elif kind == "every":
        minutes = int(when.get("minutes") or 0)
        if minutes < 1:
            raise invalid("间隔至少 1 分钟")
        fields.update(kind="interval", interval_minutes=minutes)
    elif kind == "weekly":
        days = [int(d) for d in (when.get("weekdays") or []) if str(d).strip().isdigit()]
        if not days:
            raise invalid("每周任务至少要选一天")
        hour, minute = _split_time(str(when.get("time") or "09:00"))
        # 内核一条任务只有一个 weekday，多选就拆成多条 —— 合并会丢信息。
        created = 0
        for day in days:
            ok, error = get_schedules("me").create(text=text, kind="weekly", hour=hour,
                                                   minute=minute, weekday=day % 7, **fields)
            if error:
                raise invalid(error)
            created += 1
        return {"tasks": _all_task_views(), "created": created}
    else:
        hour, minute = _split_time(str(when.get("time") or "09:00"))
        fields.update(kind="daily", hour=hour, minute=minute)

    ok, error = get_schedules("me").create(text=text, **fields)
    if error:
        raise invalid(error)
    return {"tasks": _all_task_views(), "created": 1}


def _split_time(text: str) -> tuple[int, int]:
    head, _, tail = text.partition(":")
    try:
        return max(0, min(23, int(head))), max(0, min(59, int(tail or 0)))
    except ValueError:
        return 9, 0


@endpoint("schedule-pause")
def schedule_pause(payload: dict) -> dict:
    body = _body(payload)
    sid = str(body.get("id") or "").strip()
    store = get_schedules("me")
    item = store.find(sid)
    if item is None:
        raise missing(f"没有 {sid} 这条定时任务")
    store.toggle(item.id)
    return {"tasks": _all_task_views()}


@endpoint("schedule-delete")
def schedule_delete(payload: dict) -> dict:
    body = _body(payload)
    sid = str(body.get("id") or "").strip()
    store = get_schedules("me")
    item = store.find(sid)
    if item is None:
        raise missing(f"没有 {sid} 这条定时任务")
    store.remove(item.id)
    return {"tasks": _all_task_views()}


# ------------------------------------------------------------------- 记忆


@endpoint("memory-view")
def memory_view(payload: dict) -> dict:
    body = _body(payload)
    uid = str(body.get("botId") or body.get("id") or "me")
    store = get_memory("me")
    entries = [{"id": e.id, "kind": e.kind, "label": e.label(), "text": e.text,
                "importance": e.importance, "createdAt": e.created_at, "hits": e.hits}
               for e in store.recent(int(body.get("limit") or 50))]
    return {"botId": uid, "entries": entries, "summary": store.summary()}


@endpoint("memory-history")
def memory_history(payload: dict) -> dict:
    body = _body(payload)
    store = get_memory("me")
    entries = [{"id": e.id, "text": e.text, "label": e.label(), "createdAt": e.created_at}
               for e in store.recent(int(body.get("limit") or 100))]
    return {"entries": entries, "before": body.get("before")}


@endpoint("memory-forget")
def memory_forget(payload: dict) -> dict:
    text = str(_body(payload).get("text") or "").strip()
    if not text:
        raise invalid("要忘掉哪一条？")
    removed = get_memory("me").forget(text)
    if not removed:
        raise missing("记忆里没有能对上的条目")
    return {"removed": removed}


@endpoint("memory-ask")
def memory_ask(payload: dict) -> dict:
    """检索记忆。**不调模型** —— 这一步是「把相关条目找出来」，回答由对话那侧给。"""
    text = str(_body(payload).get("text") or "").strip()
    if not text:
        raise invalid("要问什么？")
    hits = get_memory("me").retrieve(text, topk=8)
    return {"matches": [{"id": e.id, "text": e.text, "importance": e.importance} for e in hits]}


# ----------------------------------------------------------------- 会话


@endpoint("engine-classic-sessions")
def classic_sessions(_payload: dict) -> dict:
    return {"sessions": _session_rows(archived=False)}


@endpoint("engine-inactive-sessions")
def inactive_sessions(_payload: dict) -> dict:
    prefs = read_json("prefs.json", {})
    return {"keepDays": int(prefs.get("inactiveKeepDays") or 30), "sessions": _session_rows(archived=False)}


@endpoint("engine-inactive-sessions-set")
def inactive_sessions_set(payload: dict) -> dict:
    days = int(_body(payload).get("keepDays") or 0)
    if not 1 <= days <= 3650:
        raise invalid("保留天数要在 1 到 3650 之间")
    prefs = read_json("prefs.json", {})
    prefs["inactiveKeepDays"] = days
    write_json("prefs.json", prefs)
    return {"keepDays": days}


@endpoint("engine-archived-list")
def archived_list(_payload: dict) -> dict:
    return {"sessions": _session_rows(archived=True)}


@endpoint("engine-archived-unarchive")
def archived_unarchive(payload: dict) -> dict:
    sid = str(_body(payload).get("id") or "")
    session = get_sessions().find(sid)
    if session is None:
        raise missing("没有这个会话")
    session.archived = False
    get_sessions().save(session.key)
    return {"sessions": _session_rows(archived=True)}


def _session_rows(archived: bool) -> list[dict]:
    rows = []
    for session in get_sessions().list_for("me", include_archived=True):
        if bool(getattr(session, "archived", False)) != archived:
            continue
        rows.append({
            "id": session.session_id,
            "key": session.key,
            "title": getattr(session, "title", "") or session.session_id,
            "updatedAt": session.updated_at,
            "employeeId": getattr(session, "employee_id", ""),
        })
    rows.sort(key=lambda row: row["updatedAt"], reverse=True)
    return rows


@endpoint("agent-session")
def agent_session(payload: dict) -> dict:
    """某个 Bot 当前在哪个会话里 —— 界面切 Tab 时要用。"""
    body = _body(payload)
    wanted = str(body.get("id") or body.get("botId") or "chief")
    state = build_state()
    for bot in state.get("bots") or []:
        if bot.get("id") == wanted:
            return {"id": wanted, "sessionId": bot.get("sessionId") or ""}
    raise missing("没有这个 Agent")


# ----------------------------------------------------------------- 诊断


def _log_files() -> list[Path]:
    if not LOG_DIR.is_dir():
        return []
    return sorted(LOG_DIR.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)


@endpoint("diagnostics-log")
def diagnostics_log(_payload: dict) -> str:
    """界面拿它做「下载日志」，所以**回字符串**，不是对象。"""
    files = _log_files()
    if not files:
        return "（还没有日志）"
    # >> 按时间倒序，取第一份**非空**的 <<
    # 刚启动时最新那个文件是 0 字节（日志还没写），拿它返回空字符串，
    # 界面上就成了「日志是空的」，而实际上前一天的日志就在旁边。
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise invalid(f"日志读不出来：{exc}") from exc
        if text.strip():
            return "\n".join(text.splitlines()[-4000:])
    return "（日志文件存在，但还没有内容）"


@endpoint("diagnostics")
def diagnostics(_payload: dict) -> dict:
    files = _log_files()
    rows = []
    for path in files[:8]:
        try:
            rows.append({"name": path.name, "bytes": path.stat().st_size,
                         "modified": datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds")})
        except OSError:
            continue
    return {"dir": str(LOG_DIR), "files": rows}


@endpoint("diagnostics-clear")
def diagnostics_clear(_payload: dict) -> dict:
    cleared = 0
    for path in _log_files():
        try:
            path.write_text("", encoding="utf-8")
            cleared += 1
        except OSError:
            continue
    return {"cleared": cleared}


# ----------------------------------------------------------------- 遥测


#: 遥测设置只落在本机，不上报。界面文案也是这个意思，别让它变成「偷偷发」。
TELEMETRY_FILE = "遥测.json"


def _telemetry() -> dict:
    data = read_json(TELEMETRY_FILE, {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault("enabled", False)
    data.setdefault("clientId", uuid.uuid4().hex[:16])
    data.setdefault("log", [])
    return data


@endpoint("telemetry-status")
def telemetry_status(_payload: dict) -> dict:
    data = _telemetry()
    return {"enabled": bool(data["enabled"]), "clientId": data["clientId"],
            "events": len(data.get("log") or []), "file": str(DATA_DIR / TELEMETRY_FILE)}


@endpoint("telemetry-update")
def telemetry_update(payload: dict) -> dict:
    data = _telemetry()
    body = _body(payload)
    if "enabled" in body:
        data["enabled"] = bool(body["enabled"])
    write_json(TELEMETRY_FILE, data)
    return telemetry_status({})


@endpoint("telemetry-reset-id")
def telemetry_reset_id(_payload: dict) -> dict:
    data = _telemetry()
    data["clientId"] = uuid.uuid4().hex[:16]
    write_json(TELEMETRY_FILE, data)
    return telemetry_status({})


@endpoint("telemetry-clear-log")
def telemetry_clear_log(_payload: dict) -> dict:
    data = _telemetry()
    data["log"] = []
    write_json(TELEMETRY_FILE, data)
    return telemetry_status({})


@endpoint("telemetry-client-error")
def telemetry_client_error(payload: dict) -> dict:
    """前端报错落到本机日志。**只在开启遥测时记**，否则就是偷偷收集。"""
    data = _telemetry()
    if not data["enabled"]:
        return {"recorded": False, "reason": "遥测未开启"}
    line = json.dumps({"at": time.time(), "detail": _body(payload)}, ensure_ascii=False)
    log = list(data.get("log") or [])
    log.append(line)
    data["log"] = log[-200:]
    write_json(TELEMETRY_FILE, data)
    return {"recorded": True, "events": len(data["log"])}


# ----------------------------------------------------------------- 更新


@endpoint("update-check")
def update_check(payload: dict) -> dict:
    """检查发布。**联网失败要如实说**，不能让界面以为「已是最新」。"""
    body = _body(payload)
    current = installed_version()
    try:
        release = check_release()
    except Exception as exc:  # noqa: BLE001 - 网络、解析都可能失败
        return {"current": current, "available": False, "checked": False,
                "error": f"{type(exc).__name__}: {exc}", "level": "normal", "notes": ""}
    release["checked"] = body.get("fresh", False)
    if not is_desktop():
        release["available"] = False
        release["reason"] = "当前不是安装版，更新走 git"
    return release


@endpoint("update-install")
def update_install(_payload: dict) -> dict:
    if not is_desktop():
        raise not_implemented("当前不是安装版，没有可执行的更新包。用 git pull 更新源码。")
    raise not_implemented("自动安装没有在这台机器上验证过，不替你执行。手动下载发布包覆盖安装。")


# --------------------------------------------------------------- 团队


@endpoint("add-agent")
def add_agent(payload: dict) -> dict:
    """界面「新建 Agent」→ 内核的数字员工。

    >> 不做角色映射 <<
    界面给的 `role` 是 DS-Bot 的岗位名，内核员工有自己的一套字段校验；
    猜着填会造出一个字段半对、跑起来才炸的员工。缺的名字直接报错让用户填。
    """
    from ..device_skills import create_employee

    body = _body(payload)
    name = str(body.get("name") or "").strip()
    if not name:
        raise invalid("Agent 得有个名字")
    result = create_employee({"name": name, "role": str(body.get("role") or "自定义")})
    if not result.get("ok", True) and result.get("error"):
        raise invalid(str(result.get("error")))
    return {"agent": result.get("item") or result.get("employee") or result}


@endpoint("remove-agent")
def remove_agent(payload: dict) -> dict:
    from ..device_skills import delete_employee

    eid = str(_body(payload).get("id") or "").strip()
    if not eid:
        raise invalid("要删哪个 Agent？")
    result = delete_employee(eid)
    if result.get("error"):
        raise invalid(str(result.get("error")))
    return {"ok": True, "result": result}


@endpoint("agent-rename")
def agent_rename(payload: dict) -> dict:
    from ..device_skills import update_employee

    body = _body(payload)
    eid = str(body.get("id") or "").strip()
    name = str(body.get("name") or "").strip()
    if not eid or not name:
        raise invalid("要改哪个 Agent，改成什么名字？")
    result = update_employee(eid, {"name": name})
    if result.get("error"):
        raise invalid(str(result.get("error")))
    return {"ok": True, "result": result}


@endpoint("agent-archive")
def agent_archive(payload: dict) -> dict:
    """归档 = 停用。**内核没有「删了还能翻出来」的归档区**，
    所以这里明确是停用，不是删除；提示里也这么说。"""
    from ..device_skills import set_employee_enabled

    eid = str(_body(payload).get("id") or "").strip()
    if not eid:
        raise invalid("要停用哪个 Agent？")
    result = set_employee_enabled(eid, False)
    if result.get("error"):
        raise invalid(str(result.get("error")))
    return {"ok": True, "archived": eid, "note": "已停用，可在员工列表里重新启用"}


# ------------------------------------------------------------ 界面插件路由


def _ui_plugins_root() -> Path:
    for candidate in UI_PLUGINS_DIRS:
        if candidate.is_dir():
            return candidate
    return UI_PLUGINS_DIRS[0]


def _read_manifest(folder: Path) -> dict | None:
    """一个界面插件目录里必须有的 `ui.json`。

    字段直接对应界面加载器要的 descriptor：`{id,name,kind,entry,theme,pages,inject}`。
    读坏了不抛异常 —— 一个坏插件不该让整页没有插件，只把错误写进它自己那一行。
    """
    meta = folder / "ui.json"
    if not meta.is_file():
        return None
    try:
        data = json.loads(meta.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"id": folder.name, "name": folder.name, "source": "local",
                "kind": "theme", "error": f"ui.json 读不出来：{exc}"}
    if not isinstance(data, dict):
        return {"id": folder.name, "name": folder.name, "source": "local",
                "kind": "theme", "error": "ui.json 不是一个对象"}
    pid = str(data.get("id") or folder.name).strip()
    entry = str(data.get("entry") or data.get("url") or "").strip()
    row = {
        "id": pid,
        "name": str(data.get("name") or pid),
        "source": "local",
        "kind": str(data.get("kind") or ("esm" if entry else "theme")),
        "dir": str(folder),
        "pages": data.get("pages") if isinstance(data.get("pages"), list) else [],
        "inject": data.get("inject") if isinstance(data.get("inject"), list) else [],
    }
    if entry:
        # 精确路由表写不了通配，所以文件走一个固定路径 + 查询参数。
        from urllib.parse import quote

        row["url"] = f"/ui-plugins/file?id={quote(pid)}&file={quote(entry.lstrip('/'))}"
    if isinstance(data.get("theme"), dict):
        row["theme"] = data["theme"]
    if isinstance(data.get("packageName"), str):
        row["packageName"] = data["packageName"]
    return row


def install(app) -> None:
    """挂两个路由：清单 + 单个资源文件。清单只读，不装、不删、不联网。"""

    @app.get("/api/ui-plugins/manifest")
    async def manifest(_query: dict):
        from ..webapp import Response

        root = _ui_plugins_root()
        plugins: list[dict] = []
        if root.is_dir():
            for folder in sorted(root.iterdir(), key=lambda p: p.name.lower()):
                if not folder.is_dir():
                    continue
                row = _read_manifest(folder)
                if row:
                    plugins.append(row)
        return Response.json({"uiPluginsDir": str(root), "plugins": plugins})

    @app.get("/ui-plugins/file")
    async def ui_plugin_file(query: dict):
        from ..webapp import Response

        pid = str(_first(query, "id"))
        rel = str(_first(query, "file"))
        folder = (_ui_plugins_root() / pid).resolve()
        target = (folder / rel).resolve()
        # 路径穿越必须挡在 resolve 之后判断：`..%2f..` 这类写法解析完才现形。
        if not str(target).startswith(str(folder)) or not target.is_file():
            return Response.error(404, "没有这个文件")
        return Response.file(target, content_type=_guess_type(target))


def _first(query: dict[str, list[str]], key: str) -> str:
    values = query.get(key) or []
    return str(values[0]) if values else ""


def _guess_type(path: Path) -> str:
    return {
        ".js": "text/javascript; charset=utf-8",
        ".mjs": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".woff2": "font/woff2",
    }.get(path.suffix.lower(), "application/octet-stream")


#: 报告之外的兜底：真的是没登记原因的新缺口，也说清楚是哪一类。
DEFAULT_MISSING = "内核没有这个接口。界面上这个按钮来自 DS-Bot 的端点表，这一版没接。"


def missing_reason(name: str) -> str:
    """缺一个接口时，给一句能定位的话。

    先按前缀查 `MISSING_REASONS`，查不到就说「没这个接口」并点名，
    不要退回「这个功能已关闭」——那是另一个意思。
    """
    for prefix, reason in MISSING_REASONS:
        if name.startswith(prefix):
            return f"{reason}（接口：{name}）"
    return f"{DEFAULT_MISSING}（接口：{name}）"



@endpoint("engine-plugins-list")
@endpoint("engine-plugins-inventory")
def engine_plugins(_payload: dict) -> dict:
    store = get_plugins()
    items = []
    for plugin in store.list():
        row = _serialize(plugin)
        # >> 不能沿用插件对象上的字段 <<
        # Plugin 里没有 enabled 这一项（启停状态单独存在 数据/插件状态.json），
        # 用 getattr(..., True) 兜底的结果是：关掉的插件在清单里永远显示「开」。
        # 开关是假的，比没有开关更糟。这里一律问 plugin_enabled()。
        pid = str(row.get("id") or row.get("plugin_id") or "")
        row["enabled"] = plugin_enabled(pid, default=True) if pid else True
        items.append(row)
    return {"items": items, "stats": store.stats(), "dir": str(UI_PLUGINS_DIRS[0])}


@endpoint("engine-plugins-toggle-plugin")
def engine_plugins_toggle(payload: dict) -> dict:
    body = _body(payload)
    pid = str(body.get("id") or body.get("pluginId") or "").strip()
    if not pid:
        raise invalid("缺插件 id")
    wanted = body.get("enabled")
    ok, error = get_plugins().set_enabled(pid, bool(wanted))
    if not ok:
        raise invalid(error or "开关没写进去")
    return engine_plugins({})


@endpoint("engine-plugins-open-ui-dir")
def engine_plugins_open_dir(_payload: dict) -> dict:
    target = UI_PLUGINS_DIRS[0]
    target.mkdir(parents=True, exist_ok=True)
    if sys.platform.startswith("win"):
        os.startfile(str(target))  # noqa: S606 - 打开资源管理器，用户点的就是这个
    else:
        subprocess.Popen(["xdg-open", str(target)])  # noqa: S603,S607
    return {"dir": str(target)}


# ----------------------------------------------------------------- 设置


@endpoint("engine-model-catalog")
def engine_model_catalog(_payload: dict) -> dict:
    from ..catalog import build

    # 直接吃 Group.to_dict()：目录的数据结构本来就有序列化方法，
    # 在这里再手抄一遍字段，改一处漏一处。
    return {"groups": [group.to_dict() for group in build()]}


@endpoint("engine-settings-list")
def engine_settings_list(_payload: dict) -> dict:
    cfg = get_config()
    return {
        "file": str(config_path()),
        "sections": [
            {"id": "ai", "title": "模型", "values": {"provider": getattr(cfg.ai, "provider", ""),
                                                    "model": getattr(cfg.ai, "model", ""),
                                                    "hasKey": bool(getattr(cfg.ai, "api_key", ""))}},
            {"id": "web", "title": "控制台", "values": {"host": getattr(cfg.web, "host", ""),
                                                        "port": getattr(cfg.web, "port", 0)}},
        ],
    }


@endpoint("engine-settings-open-file")
def engine_settings_open_file(_payload: dict) -> dict:
    target = config_path()
    if not target.is_file():
        raise missing("配置文件还不存在，先跑一次 `启动.py` 生成模板")
    if sys.platform.startswith("win"):
        os.startfile(str(target))  # noqa: S606
    else:
        subprocess.Popen(["xdg-open", str(target)])  # noqa: S603,S607
    return {"file": str(target)}


@endpoint("engine-settings-mutate")
def engine_settings_mutate(payload: dict) -> dict:
    """改配置。**只放行白名单** —— 界面能改的和内核敢改的不是一回事。"""
    body = _body(payload)
    patch = body.get("patch") if isinstance(body.get("patch"), dict) else {}
    allowed = {"ai.provider", "ai.model", "web.host", "web.port"}
    applied: dict[str, Any] = {}
    cfg = get_config()
    for dotted, value in patch.items():
        if dotted not in allowed:
            raise not_implemented(f"`{dotted}` 不在可改白名单里（{', '.join(sorted(allowed))}）")
        section, _, field = dotted.partition(".")
        setattr(getattr(cfg, section), field, value)
        applied[dotted] = value
    if applied:
        save_config(cfg)
    return {"applied": applied, "settings": engine_settings_list({})}


# --------------------------------------------------------------- 凭据


def _key_source() -> str:
    """Key 从哪儿来：环境变量优先，其次才是配置文件里的原文。

    界面靠这个值决定「清除」按钮能不能点 —— env 来的 key 清不掉，
    让它以为清掉了，下次启动还是通的，才是真的错。
    """
    if str(os.environ.get("AI_API_KEY") or "").strip():
        return "env"
    return "config" if str(getattr(get_config().ai, "api_key", "") or "").strip() else ""


def _credential_view() -> dict:
    source = _key_source()
    return {
        "configured": source != "",
        "writable": source != "env",
        "source": source,
        "managedBy": "",
    }


def _require_current_ref(ref: str) -> None:
    """内核只有一份 Key，绑在 `ai.provider` 上。

    >> 为什么不按 ref 存多份 <<
    配置模型是「一个 provider + 一个 api_key」，另存一份只会让两处不一致：
    界面显示已填、对话却还用旧的。要换供应商，先改 provider。
    """
    current = str(getattr(get_config().ai, "provider", "") or "").strip()
    if ref and current and ref.split("/")[0] != current:
        raise not_implemented(
            f"内核只有一份 Key，绑在 ai.provider 上（当前是 {current}）。"
            f"要换供应商，先在「设置 → 模型」里改 provider，再回来填 Key。"
        )


@endpoint("engine-credentials-describe")
def engine_credentials_describe(payload: dict) -> dict:
    body = _body(payload)
    refs = body.get("refs") if isinstance(body.get("refs"), list) else []
    views: dict[str, dict] = {}
    for raw in refs:
        ref = str(raw or "").strip()
        if not ref:
            continue
        try:
            _require_current_ref(ref)
        except BotError as exc:
            raise not_implemented(exc.message) from exc
        views[ref] = _credential_view()
    return {"available": True, "views": views}


@endpoint("engine-credentials-set")
def engine_credentials_set(payload: dict) -> dict:
    body = _body(payload)
    ref = str(body.get("ref") or "").strip()
    value = str(body.get("value") or "").strip()
    if not value:
        raise invalid("Key 不能是空的")
    _require_current_ref(ref)
    cfg = get_config()
    if str(os.environ.get("AI_API_KEY") or "").strip():
        raise not_implemented("Key 来自环境变量 AI_API_KEY，改它请改环境变量；内核不覆盖环境变量。")
    cfg.ai.api_key = value
    save_config(cfg)
    view = _credential_view()
    return {"configured": view["configured"], "writable": view["writable"], "source": view["source"]}


@endpoint("engine-credentials-unset")
def engine_credentials_unset(payload: dict) -> dict:
    body = _body(payload)
    ref = str(body.get("ref") or "").strip()
    _require_current_ref(ref)
    if _key_source() == "env":
        raise not_implemented("Key 来自环境变量 AI_API_KEY，内核不清环境变量。")
    cfg = get_config()
    cfg.ai.api_key = ""
    save_config(cfg)
    view = _credential_view()
    return {"configured": view["configured"], "writable": view["writable"], "source": view["source"]}


# --------------------------------------------------------------- 反馈


#: 评价按会话分文件。**不塞进 §数据/界面/feedback.json 一个大文件**：
#: 一个会话写坏，不该让所有会话的反馈一起打不开。
FEEDBACK_PREFIX = "feedback."


def _feedback_name(session_id: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in session_id)[:80]
    return f"{FEEDBACK_PREFIX}{safe or 'default'}.json"


def _feedback_load(session_id: str) -> dict:
    data = read_json(_feedback_name(session_id), {})
    return data if isinstance(data, dict) else {}


@endpoint("engine-feedback-list")
def engine_feedback_list(payload: dict) -> dict:
    session_id = str(_body(payload).get("sessionId") or "").strip()
    if not session_id:
        raise invalid("缺会话 id")
    data = _feedback_load(session_id)
    items = sorted((row for row in data.values() if isinstance(row, dict)),
                   key=lambda row: float(row.get("at") or 0))
    return {"available": True, "items": items}


@endpoint("engine-feedback-put")
def engine_feedback_put(payload: dict) -> dict:
    body = _body(payload)
    session_id = str(body.get("sessionId") or "").strip()
    message_id = str(body.get("messageId") or "").strip()
    if not session_id or not message_id:
        raise invalid("缺会话 id 或消息 id")
    rating = body.get("rating")
    data = _feedback_load(session_id)
    current = data.get(message_id) if isinstance(data.get(message_id), dict) else {}
    # 乐观并发：界面带着 ifVersion 来，版本对不上就回冲突，让它重读再提交。
    expected = body.get("ifVersion")
    if expected is not None and current and expected != current.get("version"):
        return {"ok": False, "error": {"code": "version-conflict",
                                       "message": "这条评价已经被改过，刷新再提交。"}}
    item = {
        "messageId": message_id,
        "rating": rating,
        "category": str(body.get("category") or ""),
        "note": str(body.get("note") or ""),
        "version": int(current.get("version") or 0) + 1,
        "at": time.time(),
    }
    data[message_id] = item
    write_json(_feedback_name(session_id), data)
    return {"ok": True, "item": item}


@endpoint("engine-feedback-delete")
def engine_feedback_delete(payload: dict) -> dict:
    body = _body(payload)
    session_id = str(body.get("sessionId") or "").strip()
    message_id = str(body.get("messageId") or body.get("id") or "").strip()
    if not session_id or not message_id:
        raise invalid("缺会话 id 或消息 id")
    data = _feedback_load(session_id)
    if message_id not in data:
        raise missing("这条评价不存在")
    data.pop(message_id, None)
    write_json(_feedback_name(session_id), data)
    return {"ok": True, "items": [row for row in data.values() if isinstance(row, dict)]}


# --------------------------------------------------------------- 发布说明


@endpoint("release-notes-claim")
def release_notes_claim(payload: dict) -> dict:
    """「这次更新说明我看过了」。存一个版本号就够，不需要服务端。"""
    version = str(_body(payload).get("version") or "").strip()
    prefs = read_json("prefs.json", {})
    prefs["releaseNotesClaimed"] = version
    prefs["releaseNotesClaimedAt"] = time.time()
    write_json("prefs.json", prefs)
    return {"claimed": version, "version": version}
