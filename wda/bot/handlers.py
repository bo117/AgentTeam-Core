"""按名字实现前端 call()。关闭的功能不在这里登记。"""

from __future__ import annotations

import base64
import json
import os
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

from ..config import INBOX_DIR, config_path, get_config, save_config
from ..device_skills import (
    copy_employee,
    create_employee,
    delete_employee,
    employee_context,
    employee_snapshot,
    set_employee_enabled,
    update_employee,
)
from ..groups import add_message, create_room, delete_room, get_room, list_rooms, update_room
from ..schemas import InboundMessage
from ..session import get_sessions
from ..workflows import delete_workflow, get_workflow, list_workflows, save_workflow
from .errors import BotError, invalid, missing
from . import presets
from .runtime import runtime
from .state import build_state
from .store import read_json, write_json

Handler = Callable[[dict], Any | Awaitable[Any]]
HANDLERS: dict[str, Handler] = {}


def endpoint(name: str):
    def wrap(fn: Handler) -> Handler:
        HANDLERS[name] = fn
        return fn
    return wrap


def _body(payload: Any) -> dict:
    return payload if isinstance(payload, dict) else {}


async def _publish(text: str, *, session_id: str = "", employee_id: str = "", turn: str = "", extra: dict | None = None) -> str:
    if runtime.bus is None or runtime.adapter is None:
        raise BotError("bot/refused", "内核还没准备好")
    owner_sessions = get_sessions()
    selected = owner_sessions.find(session_id) if session_id else None
    key = selected.key if selected is not None else ""
    if employee_id and employee_id != "chief":
        if selected is None:
            selected = owner_sessions.create("me", title=employee_id)
            key = selected.key
        selected.employee_id = employee_id
        owner_sessions.save(selected.key)
        _remember_bot_session(employee_id, key)
    turn_id = turn or uuid.uuid4().hex[:12]
    meta: dict[str, Any] = {}
    if employee_id and employee_id != "chief":
        meta["employee_id"] = employee_id
    picked = read_json("bot-models.json", {})
    chosen = picked.get(employee_id or "chief") if isinstance(picked, dict) else None
    if isinstance(chosen, str) and "/" in chosen:
        meta["model"] = chosen.split("/", 1)[1]
    raw = {"via": "bot", "meta": meta}
    if extra:
        raw.update(extra)
    await runtime.bus.publish_inbound(InboundMessage(
        channel=runtime.adapter.name,
        sender="me",
        sender_name="AgentTeam",
        text=str(text or "")[:8000],
        session_id=key,
        id=turn_id,
        raw=raw,
    ))
    return turn_id


def _remember_bot_session(employee_id: str, key: str) -> None:
    saved = read_json("bot-sessions.json", {})
    if not isinstance(saved, dict):
        saved = {}
    saved[employee_id] = key
    write_json("bot-sessions.json", saved)


def _session_for_bot(bot_id: str):
    if not bot_id or bot_id == "chief":
        rows = [item for item in get_sessions().list_for("me") if not item.employee_id]
        return rows[0] if rows else None
    saved = read_json("bot-sessions.json", {})
    key = saved.get(bot_id) if isinstance(saved, dict) else ""
    found = get_sessions().find(key) if key else None
    if found is not None:
        return found
    return next((item for item in get_sessions().list_for("me") if item.employee_id == bot_id), None)


def _history_frames(session_id: str, history: list[dict], created_at: float) -> dict[str, Any]:
    # The kernel history has no per-message timestamps. Use the session date.
    records = []
    event_time = int(created_at * 1000)
    for index, item in enumerate(history):
        text = str(item.get("content") or "")
        if item.get("role") == "assistant":
            event = {
                "seq": index, "time": event_time, "type": "assistant/message",
                "data": {"turn": index, "step": 0, "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}},
            }
        else:
            event = {
                "seq": index, "time": event_time, "type": "user/message",
                "data": {"turn": index, "source": {"kind": "user"}, "content": [{"type": "text", "text": text}]},
            }
        records.append({"event": event})
    return {
        "type": "snapshot",
        "header": {"id": session_id},
        "cursor": max(0, len(records) - 1),
        "hasMore": False,
        "records": records,
    }


def _save_upload(name: str, data: str) -> str:
    raw = str(data or "")
    if "," in raw and raw[:40].lower().startswith("data:"):
        raw = raw.split(",", 1)[1]
    try:
        blob = base64.b64decode(raw, validate=False)
    except Exception as exc:  # noqa: BLE001
        raise invalid("文件内容不是有效的 base64") from exc
    if len(blob) > 30 * 1024 * 1024:
        raise invalid("文件超过 30MB")
    safe = Path(name or "upload").name or "upload"
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    target = INBOX_DIR / f"{uuid.uuid4().hex[:8]}-{safe}"
    target.write_bytes(blob)
    return target.name


@endpoint("state")
def state(_payload: dict) -> dict:
    return build_state()


@endpoint("send")
async def send(payload: dict) -> dict:
    body = _body(payload)
    text = str(body.get("text") or "")
    session_id = str(body.get("sessionId") or "")
    employee = ""
    selected = get_sessions().find(session_id) if session_id else None
    if selected is not None and selected.employee_id:
        employee = selected.employee_id
    files = []
    for image in body.get("images") or []:
        if isinstance(image, dict):
            files.append(_save_upload(str(image.get("name") or "image.png"), str(image.get("data") or "")))
    for item in body.get("files") or []:
        if isinstance(item, str):
            files.append(item)
    turn = await _publish(text, session_id=session_id, employee_id=employee, extra={"files": files} if files else None)
    return {"accepted": True, "id": turn}


@endpoint("stage-image")
@endpoint("stage-file")
def stage_file(payload: dict) -> dict:
    body = _body(payload)
    name = _save_upload(str(body.get("name") or "file"), str(body.get("data") or ""))
    return {"name": name, "id": name}


@endpoint("stop-chat")
@endpoint("cancel-work")
@endpoint("stop-agent")
def stop_chat(_payload: dict) -> dict:
    agent = getattr(runtime.adapter, "_agent_ref", None) if runtime.adapter else None
    if agent is not None and hasattr(agent, "abort"):
        agent.abort()
    return {"ok": True}


@endpoint("resume")
@endpoint("resume-work")
async def resume(payload: dict) -> dict:
    body = _body(payload)
    bot_id = str(body.get("botId") or body.get("id") or "")
    session = _session_for_bot(bot_id)
    await _publish("继续", session_id=session.key if session else "", employee_id="" if bot_id == "chief" else bot_id)
    return {"ok": True}


@endpoint("abandon-work")
def abandon_work(_payload: dict) -> dict:
    return stop_chat(_payload)


@endpoint("approval-answer")
async def approval_answer(payload: dict) -> dict:
    body = _body(payload)
    choice = str(body.get("choice") or "")
    text = "取消" if choice in {"reject", "no", "cancel"} else "确认执行"
    session_id = str(body.get("sessionId") or "")
    await _publish(text, session_id=session_id)
    return {"ok": True}


@endpoint("answer-question")
@endpoint("session-question-answer")
async def answer_question(payload: dict) -> dict:
    body = _body(payload)
    text = str(body.get("answer") or body.get("text") or "")
    await _publish(text, session_id=str(body.get("sessionId") or ""))
    return {"ok": True}


@endpoint("dismiss-question")
@endpoint("dismiss-view")
@endpoint("session-question-dismiss")
@endpoint("view-reply")
def dismiss_question(_payload: dict) -> dict:
    return {"ok": True}


@endpoint("earlier")
@endpoint("session-page")
def earlier(payload: dict) -> dict:
    body = _body(payload)
    session_id = str(body.get("sessionId") or body.get("id") or "")
    selected = get_sessions().find(session_id) if session_id else None
    history = list(selected.history) if selected is not None else []
    return _history_frames(session_id, history, selected.created_at if selected is not None else 0)


@endpoint("new-part")
@endpoint("recover-session")
def new_part(payload: dict) -> dict:
    body = _body(payload)
    created = get_sessions().create("me", title=str(body.get("botId") or "新对话"))
    bot_id = str(body.get("botId") or "")
    if bot_id and bot_id != "chief":
        created.employee_id = bot_id
        get_sessions().save(created.key)
        _remember_bot_session(bot_id, created.key)
    return {"sessionId": created.key}


@endpoint("thinking")
@endpoint("run-stats")
@endpoint("changes-check")
@endpoint("session-mentions")
@endpoint("session-trace")
@endpoint("session-subagents")
@endpoint("session-controls")
@endpoint("session-files")
@endpoint("job-list")
def empty_read(_payload: dict) -> dict:
    return {"items": [], "commands": [], "skills": [], "jobs": []}


@endpoint("session-model")
@endpoint("session-permission")
@endpoint("session-command-run")
@endpoint("session-skills")
@endpoint("session-commands")
@endpoint("session-queue-update")
@endpoint("bot-steer-queue")
@endpoint("job-read")
@endpoint("job-kill")
@endpoint("bot-task-read")
@endpoint("btw-delete")
def ack(_payload: dict) -> dict:
    return {"ok": True}


@endpoint("side-new")
def side_new(payload: dict) -> dict:
    chats = read_json("side-chats.json", {})
    if not isinstance(chats, dict):
        chats = {}
    chat_id = uuid.uuid4().hex[:10]
    session_id = str(_body(payload).get("sessionId") or "")
    chats[chat_id] = {"id": chat_id, "sessionId": session_id, "messages": []}
    write_json("side-chats.json", chats)
    return {"id": chat_id, "chat": chats[chat_id]}


@endpoint("side-ask")
async def side_ask(payload: dict) -> dict:
    body = _body(payload)
    await _publish(str(body.get("text") or ""), session_id=str(body.get("sessionId") or ""))
    return {"ok": True}


@endpoint("side-cancel")
@endpoint("side-close")
def side_close(payload: dict) -> dict:
    chats = read_json("side-chats.json", {})
    if isinstance(chats, dict):
        chats.pop(str(_body(payload).get("chatId") or ""), None)
        write_json("side-chats.json", chats)
    return {"ok": True}


@endpoint("bot-move-to-background")
@endpoint("bot-stop-task")
@endpoint("bot-task-send")
def retired(_payload: dict) -> dict:
    return {"retired": True}


def _employee_fields(body: dict) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "name": body.get("name") or "新员工",
        "role": body.get("role") or "员工",
        "duty": body.get("prompt") or body.get("duty") or "按这个岗位完成本职工作",
        "tool_policy": body.get("tool_policy") or "command",
        "skill_ids": body.get("skill_ids") if isinstance(body.get("skill_ids"), list) else [],
        "mcp_tools": body.get("mcp_tools") if isinstance(body.get("mcp_tools"), list) else [],
        "plugin_ids": [],
        "system_prompt": str(body.get("system_prompt") or ""),
        "enabled": True if body.get("enabled") is None else bool(body.get("enabled")),
    }
    return fields


@endpoint("create-bot")
def create_bot(payload: dict) -> dict:
    body = _body(payload)
    fields = _employee_fields(body)
    preset_id = str(body.get("agentPreset") or "").strip()
    if not preset_id:
        preset_id = presets.default_preset_id()
    if preset_id:
        preset = presets.resolve(preset_id)
        if preset is None:
            raise missing("没有这个预设")
        # 预设给的是「怎么干活」，名字仍然听用户自己的：没起名才用预设的名字。
        if not body.get("name"):
            fields["name"] = preset.get("name") or fields["name"]
        fields.update(presets.preset_fields(preset))
    result = create_employee(fields)
    if not result.get("ok"):
        raise invalid(str(result.get("detail") or "建不了员工"))
    employee = result.get("employee") or {}
    if preset_id and employee.get("id"):
        presets.remember_bot_preset(str(employee["id"]), preset_id)
    return employee


@endpoint("update-bot")
def update_bot(payload: dict) -> dict:
    body = _body(payload)
    employee_id = str(body.get("id") or "")
    patch = {key: body[key] for key in ("name", "role", "duty", "enabled") if key in body}
    if "prompt" in body:
        patch["duty"] = body["prompt"]
    if "agentPreset" in body and employee_id and employee_id != "chief":
        # 选预设 = 把这份岗位的职责/指令/权限写到这个 Bot 身上；取消 = 还原。
        wanted = str(body.get("agentPreset") or "").strip()
        if wanted:
            preset = presets.resolve(wanted)
            if preset is None:
                raise missing("没有这个预设")
            current = employee_context(employee_id)
            if current is None:
                raise missing("没有这个员工")
            presets.stash_baseline(employee_id, current)
            patch.update(presets.preset_fields(preset))
        else:
            baseline = presets.pop_baseline(employee_id)
            if baseline:
                patch.update({key: value for key, value in baseline.items()
                              if key in presets.APPLIED_FIELDS})
            else:
                patch["preset_id"] = ""
        presets.remember_bot_preset(employee_id, wanted)
    result: dict[str, Any] = {"ok": True}
    if employee_id and employee_id != "chief":
        result = update_employee(employee_id, patch)
        if not result.get("ok"):
            raise missing(str(result.get("detail") or "没有这个员工"))
    if "model" in body:
        ref = str(body.get("model") or "").strip()
        picked = read_json("bot-models.json", {})
        if not isinstance(picked, dict):
            picked = {}
        if ref:
            from ..ai.providers import normalize_provider_id

            provider = ref.split("/", 1)[0]
            active = normalize_provider_id(get_config().ai.provider)
            if provider != active:
                raise invalid("这家服务商还不是当前的，先到「模型 → 服务商」填 Key 并启用")
            picked[employee_id or "chief"] = ref
        else:
            picked.pop(employee_id or "chief", None)
        write_json("bot-models.json", picked)
    return result.get("employee") or result


@endpoint("delete-bot")
def delete_bot(payload: dict) -> dict:
    employee_id = str(_body(payload).get("id") or "")
    result = delete_employee(employee_id)
    if result.get("ok"):
        return {"ok": True}
    if result.get("code") == "refused":
        set_employee_enabled(employee_id, False)
        return {"ok": True, "disabled": True}
    raise missing(str(result.get("detail") or "没有这个员工"))


@endpoint("duplicate-bot")
def duplicate_bot(payload: dict) -> dict:
    result = copy_employee(str(_body(payload).get("id") or ""))
    if not result.get("ok"):
        raise missing(str(result.get("detail") or "复制失败"))
    return result.get("employee") or result


@endpoint("set-main")
def set_main(payload: dict) -> dict:
    body = _body(payload)
    mains = read_json("mains.json", ["chief"])
    if not isinstance(mains, list):
        mains = ["chief"]
    bot_id = str(body.get("id") or "chief")
    if body.get("main", True):
        if bot_id not in mains:
            mains.append(bot_id)
    else:
        mains = [item for item in mains if item != bot_id]
    if "chief" not in mains:
        mains.insert(0, "chief")
    write_json("mains.json", mains)
    return {"mainBotIds": mains}


@endpoint("set-flags")
def set_flags(payload: dict) -> dict:
    flags = read_json("flags.json", {})
    if not isinstance(flags, dict):
        flags = {}
    body = _body(payload)
    flags[str(body.get("id") or "")] = {key: value for key, value in body.items() if key != "id"}
    write_json("flags.json", flags)
    return {"ok": True}


@endpoint("section-save")
def section_save(payload: dict) -> dict:
    sections = read_json("sections.json", [])
    if not isinstance(sections, list):
        sections = []
    body = _body(payload)
    section_id = str(body.get("id") or uuid.uuid4().hex[:8])
    row = {"id": section_id, "name": body.get("name") or "分组", "collapsed": bool(body.get("collapsed"))}
    sections = [row if item.get("id") == section_id else item for item in sections]
    if not any(item.get("id") == section_id for item in sections):
        sections.append(row)
    write_json("sections.json", sections)
    return {"id": section_id, "sections": sections}


@endpoint("section-order")
def section_order(payload: dict) -> dict:
    wanted = [str(item) for item in (_body(payload).get("ids") or [])]
    current = {item.get("id"): item for item in read_json("sections.json", []) if isinstance(item, dict)}
    ordered = [current[item] for item in wanted if item in current]
    ordered.extend(item for key, item in current.items() if key not in wanted)
    write_json("sections.json", ordered)
    return {"sections": ordered}


@endpoint("section-delete")
def section_delete(payload: dict) -> dict:
    section_id = str(_body(payload).get("id") or "")
    sections = [item for item in read_json("sections.json", []) if item.get("id") != section_id]
    write_json("sections.json", sections)
    return {"ok": True}


@endpoint("avatar-library")
def avatar_library(_payload: dict) -> dict:
    return {"items": read_json("avatars.json", [])}


@endpoint("avatar-import")
def avatar_import(payload: dict) -> dict:
    items = read_json("avatars.json", [])
    if not isinstance(items, list):
        items = []
    for item in _body(payload).get("items") or []:
        if isinstance(item, dict):
            item = dict(item)
            item.setdefault("id", uuid.uuid4().hex[:8])
            items.append(item)
    write_json("avatars.json", items)
    return {"items": items}


@endpoint("avatar-delete")
def avatar_delete(payload: dict) -> dict:
    avatar_id = str(_body(payload).get("id") or "")
    items = [item for item in read_json("avatars.json", []) if item.get("id") != avatar_id]
    write_json("avatars.json", items)
    return {"ok": True}


@endpoint("avatar")
def avatar(_payload: dict) -> dict:
    return {"items": read_json("avatars.json", [])}


@endpoint("private-release")
def private_release(_payload: dict) -> dict:
    return {"ok": True}


@endpoint("create-room")
def create_room_ep(payload: dict) -> dict:
    body = _body(payload)
    members = body.get("members") if isinstance(body.get("members"), list) else []
    room = create_room(str(body.get("name") or "群聊"), [str(item) for item in members])
    return {"room": room, "id": room.get("id")}


@endpoint("update-room")
def update_room_ep(payload: dict) -> dict:
    body = _body(payload)
    room = update_room(
        str(body.get("id") or ""),
        name=None if "name" not in body else str(body.get("name") or ""),
        members=body.get("members") if isinstance(body.get("members"), list) else None,
    )
    if room is None:
        raise missing("没有这个群聊")
    return {"room": room}


@endpoint("delete-room")
def delete_room_ep(payload: dict) -> dict:
    if not delete_room(str(_body(payload).get("id") or "")):
        raise missing("没有这个群聊")
    return {"ok": True}


@endpoint("room-todo")
def room_todo(payload: dict) -> dict:
    body = _body(payload)
    room_id = str(body.get("roomId") or body.get("id") or "")
    todos = read_json("todos.json", {})
    if not isinstance(todos, dict):
        todos = {}
    rows = todos.get(room_id) if isinstance(todos.get(room_id), list) else []
    action = str(body.get("action") or "")
    if action == "clear":
        rows = []
    elif action == "remove":
        rows = [item for item in rows if item.get("id") != body.get("id")]
    elif "done" in body:
        for item in rows:
            if item.get("id") == body.get("id"):
                item["done"] = bool(body.get("done"))
    else:
        rows.append({"id": uuid.uuid4().hex[:8], "text": str(body.get("text") or ""), "done": False})
    todos[room_id] = rows
    write_json("todos.json", todos)
    return {"items": rows}


@endpoint("room-chat")
@endpoint("group-rows")
def room_chat(payload: dict) -> dict:
    room = get_room(str(_body(payload).get("roomId") or _body(payload).get("id") or ""))
    if room is None:
        return {"messages": []}
    return {"messages": room.get("messages") or [], "room": room}


@endpoint("room-progress")
@endpoint("group-relay-replies")
@endpoint("exchange")
def empty_list(_payload: dict) -> list:
    return []


@endpoint("exchange-text")
@endpoint("file-text")
def empty_text(_payload: dict) -> dict:
    return {"text": ""}


@endpoint("group-search")
def group_search(payload: dict) -> dict:
    query = str(_body(payload).get("q") or _body(payload).get("text") or "").strip().lower()
    hits = []
    for room in list_rooms():
        for message in room.get("messages") or []:
            text = str(message.get("text") or "")
            if query and query not in text.lower():
                continue
            hits.append({"roomId": room.get("id"), "text": text})
    return {"items": hits[:50]}


@endpoint("stop-member-work")
@endpoint("stop-room-work")
def stop_room(_payload: dict) -> dict:
    return stop_chat(_payload)


@endpoint("resume-room-pause")
async def resume_room(payload: dict) -> dict:
    room = get_room(str(_body(payload).get("roomId") or ""))
    if room is None:
        raise missing("没有这个群聊")
    await _publish("继续", session_id=str(room.get("session_key") or ""))
    return {"ok": True}


@endpoint("task-note")
def task_note(payload: dict) -> dict:
    body = _body(payload)
    notes = read_json("task-notes.json", {})
    if not isinstance(notes, dict):
        notes = {}
    key = f"{body.get('roomId')}:{body.get('id')}"
    notes[key] = str(body.get("text") or "")
    write_json("task-notes.json", notes)
    return {"ok": True}


@endpoint("task-cancel")
def task_cancel(payload: dict) -> dict:
    from ..tasks import get_tasks

    body = _body(payload)
    try:
        task_id = int(body.get("id"))
    except (TypeError, ValueError):
        return {"ok": True}
    get_tasks("me").cancel(task_id, reason="界面取消", by="界面")
    return {"ok": True}


@endpoint("goal-draft")
def goal_draft(payload: dict) -> dict:
    body = _body(payload)
    text = str(body.get("text") or "新目标").strip() or "新目标"
    saved = save_workflow({
        "name": text[:40],
        "steps": [{
            "board": "chief",
            "employee": "chief",
            "goal": text,
            "depends_on": [],
            "tools": [],
            "acceptance": "",
            "outputs": [],
        }],
    })
    return {"goal": saved, "id": saved.get("id")}


@endpoint("goal-control")
async def goal_control(payload: dict) -> dict:
    body = _body(payload)
    action = str(body.get("action") or "")
    goal_id = str(body.get("goalId") or body.get("id") or "")
    if action in {"delete", "remove"}:
        delete_workflow(goal_id)
        return {"ok": True}
    workflow = get_workflow(goal_id)
    if workflow is None:
        raise missing("没有这个目标")
    if action in {"run", "start", "resume"}:
        from ..workflows import expected_boards, run_prompt, runtime_settings

        text = run_prompt(workflow, {})
        company, skills, cap = runtime_settings(workflow)
        await _publish(text, extra={
            "via": "workflow",
            "workflow_id": workflow.get("id", ""),
            "workflow_boards": list(expected_boards(workflow)),
            "workflow_company": company,
            "workflow_skills": skills,
            "workflow_tool_cap": list(cap) if cap else None,
        })
    return {"ok": True, "workflows": list_workflows()}


_PROTOCOLS = ("openai-completions", "anthropic-messages")


def _mask(value: str) -> str:
    text = str(value or "")
    return "••••" + text[-4:] if len(text) >= 8 else ""


def _provider_store() -> list[dict[str, Any]]:
    rows = read_json("providers.json", [])
    if not isinstance(rows, list):
        return []
    return [item for item in rows if isinstance(item, dict) and item.get("id")]


def _save_provider_store(rows: list[dict[str, Any]]) -> None:
    write_json("providers.json", rows)


def _config_revision() -> int:
    try:
        return int(config_path().stat().st_mtime)
    except OSError:
        return 0


def _key_state(preset, *, active: bool) -> dict[str, Any]:
    cfg = get_config()
    env_name = getattr(preset, "key_env", "") if preset is not None else ""
    env_key = os.environ.get(env_name, "") if env_name else ""
    stored = cfg.ai.api_key if active else ""
    secret = stored or env_key
    return {
        "configured": bool(secret),
        "writable": True,
        "masked": _mask(secret),
        "source": "file" if stored else ("env" if env_key else "none"),
    }


def _served(preset) -> list[dict[str, str]]:
    return [
        {"id": model.id, "name": model.label or model.id, "ref": f"{preset.id}/{model.id}"}
        for model in preset.models if model.id
    ]


def _provider_rows() -> list[dict[str, Any]]:
    """一家一行，形状照前端「模型 → 服务商」。"""
    from ..ai.providers import PRESETS, normalize_provider_id

    cfg = get_config()
    active = normalize_provider_id(cfg.ai.provider)
    rows: list[dict[str, Any]] = []
    for preset in PRESETS.values():
        if preset.id == "custom":
            continue
        is_active = preset.id == active
        rows.append({
            "id": preset.id,
            "name": preset.label,
            "provider": preset.id,
            "custom": False,
            "active": is_active,
            "baseURL": preset.base_url,
            "api": "anthropic-messages" if preset.id == "anthropic" else "openai-completions",
            "key": _key_state(preset, active=is_active),
            "models": _served(preset),
        })
    custom_preset = PRESETS.get("custom")
    for item in _provider_store():
        base = str(item.get("baseUrl") or "")
        is_active = active == "custom" and (
            not cfg.ai.base_url or not base or base.rstrip("/") == cfg.ai.base_url.rstrip("/")
        )
        models = [
            {"id": str(model.get("id")), "name": str(model.get("name") or model.get("id")),
             "ref": f"custom/{model.get('id')}"}
            for model in (item.get("models") or [])
            if isinstance(model, dict) and model.get("id")
        ]
        rows.append({
            "id": str(item.get("id")),
            "name": str(item.get("name") or item.get("id")),
            "provider": "custom",
            "custom": True,
            "active": is_active,
            "baseURL": base,
            "api": str(item.get("api") or "openai-completions"),
            "key": _key_state(custom_preset, active=is_active),
            "models": models,
        })
    return rows


def _find_provider(pid: str) -> dict[str, Any] | None:
    return next((row for row in _provider_rows() if row.get("id") == pid), None)


def _provider_detail(pid: str) -> dict[str, Any]:
    from ..ai.providers import PRESETS, normalize_provider_id

    cfg = get_config()
    active = normalize_provider_id(cfg.ai.provider)
    row = _find_provider(pid)
    revision = _config_revision()
    if row is None:
        if pid:
            raise missing("没有这个模型服务商")
        return {
            "id": "", "name": "自定义", "custom": True,
            "displayName": {"value": "", "placeholder": "自定义"},
            "baseURL": {"value": "", "placeholder": "https://gateway.example/v1"},
            "api": {"value": "openai-completions", "choices": list(_PROTOCOLS)},
            "key": {"configured": False, "writable": True, "masked": "", "source": "none"},
            "models": {"served": [], "installed": [], "inherited": [], "listable": True, "defaults": {}},
            "fields": ["displayName", "baseURL", "api"],
            "family": "openai-completions", "declared": True,
            "revision": revision, "writable": True, "removable": False,
            "env": [], "active": active == "custom",
        }
    is_custom = bool(row.get("custom"))
    preset = PRESETS.get(str(row.get("id"))) if not is_custom else None
    if is_custom:
        base_value = str(row.get("baseURL") or "")
        base_hint = base_value
    else:
        base_value = cfg.ai.base_url if row.get("active") else ""
        base_hint = str(preset.base_url if preset is not None else row.get("baseURL") or "")
    detail: dict[str, Any] = {
        "id": row["id"],
        "name": row["name"],
        "custom": is_custom,
        "displayName": {"value": row["name"], "placeholder": row["name"]},
        "baseURL": {"value": base_value, "placeholder": base_hint},
        "api": {"value": str(row.get("api") or "openai-completions"), "choices": list(_PROTOCOLS)},
        "key": row["key"],
        "models": {
            "served": list(row.get("models") or []),
            "installed": [],
            "inherited": [],
            "listable": is_custom,
            "defaults": {},
            **({"user": [{"id": str(model.get("id")), "name": str(model.get("name") or model.get("id"))}
                         for model in (row.get("models") or [])]} if is_custom else {}),
        },
        "fields": ["displayName", "baseURL", "api"] if is_custom else ["baseURL"],
        "revision": revision,
        "writable": True,
        "removable": is_custom,
        "env": [],
        "active": bool(row.get("active")),
    }
    if is_custom:
        detail["family"] = str(row.get("api") or "openai-completions")
        detail["declared"] = True
    return detail


def _apply_ai(ai: dict[str, Any]) -> None:
    ok, note = save_config({"ai": ai})
    if not ok:
        raise invalid(note)
    try:
        from ..ai import reset_ai
        reset_ai()
    except Exception:  # noqa: BLE001
        pass


def _discover_models(base_url: str, key: str) -> list[dict[str, str]]:
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        raise invalid("先填端点地址")
    url = base if base.endswith("/models") else f"{base}/models"
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    if key:
        request.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            data = json.loads(response.read().decode("utf-8", "replace"))
    except Exception as exc:  # noqa: BLE001
        raise invalid(f"列不出模型：{exc}")
    items = data.get("data") if isinstance(data, dict) else None
    out: list[dict[str, str]] = []
    for item in items or []:
        if isinstance(item, dict) and item.get("id"):
            out.append({"id": str(item["id"]), "name": str(item.get("name") or item["id"])})
    return out


@endpoint("providers")
def providers(payload: dict) -> dict:
    rows = _provider_rows()
    wanted = str(_body(payload).get("provider") or "")
    current = next((row for row in rows if row["id"] == wanted), None) if wanted else None
    return {
        "available": True,
        "providers": rows,
        "items": rows,
        "provider": current or (rows[0] if rows else None),
        "addable": [],
        "protocols": list(_PROTOCOLS),
    }


@endpoint("provider-detail")
def provider_detail(payload: dict) -> dict:
    return _provider_detail(str(_body(payload).get("provider") or ""))


@endpoint("provider-key")
def provider_key(payload: dict) -> dict:
    body = _body(payload)
    pid = str(body.get("provider") or "")
    row = _find_provider(pid)
    if row is None:
        raise missing("没有这个模型服务商")
    if "value" in body:
        _apply_ai({
            "provider": "custom" if row.get("custom") else pid,
            "api_key": str(body.get("value") or ""),
        })
    return providers({})


@endpoint("provider-save")
def provider_save(payload: dict) -> dict:
    body = _body(payload)
    pid = str(body.get("provider") or "")
    patch = body.get("patch") if isinstance(body.get("patch"), dict) else {}
    row = _find_provider(pid)
    if row is None:
        raise missing("没有这个模型服务商")
    is_custom = bool(row.get("custom"))
    ai: dict[str, Any] = {"provider": "custom" if is_custom else pid}
    models_patch = patch.get("models") if isinstance(patch.get("models"), list) else None
    if "baseURL" in patch:
        ai["base_url"] = str(patch.get("baseURL") or "")
    if "api" in patch:
        ai["protocol"] = "anthropic" if str(patch.get("api")) == "anthropic-messages" else "openai"
    if models_patch is not None:
        ids = [str(model.get("id")) for model in models_patch if isinstance(model, dict) and model.get("id")]
        ai["model"] = ids[0] if ids else ""
    if "key" in body:
        ai["api_key"] = str(body.get("key") or "")
    _apply_ai(ai)
    if is_custom:
        stored = _provider_store()
        for item in stored:
            if item.get("id") != pid:
                continue
            if "displayName" in patch:
                item["name"] = str(patch.get("displayName") or item.get("name") or pid)
            if "baseURL" in patch:
                item["baseUrl"] = str(patch.get("baseURL") or "")
            if "api" in patch:
                item["api"] = str(patch.get("api") or "openai-completions")
            if models_patch is not None:
                item["models"] = [
                    {"id": str(model.get("id")), "name": str(model.get("name") or model.get("id"))}
                    for model in models_patch if isinstance(model, dict) and model.get("id")
                ]
        _save_provider_store(stored)
    return _provider_detail(pid)


@endpoint("provider-add")
def provider_add(payload: dict) -> dict:
    body = _body(payload)
    if body.get("custom"):
        cid = str(body.get("provider") or "").strip()
        if not cid:
            raise invalid("缺少服务商 ID")
        models = [
            {"id": str(model.get("id")), "name": str(model.get("name") or model.get("id"))}
            for model in (body.get("models") or []) if isinstance(model, dict) and model.get("id")
        ]
        stored = [item for item in _provider_store() if item.get("id") != cid]
        stored.append({
            "id": cid,
            "name": str(body.get("name") or cid),
            "baseUrl": str(body.get("baseURL") or ""),
            "api": str(body.get("api") or "openai-completions"),
            "models": models,
        })
        _save_provider_store(stored)
        _apply_ai({
            "provider": "custom",
            "base_url": str(body.get("baseURL") or ""),
            "model": models[0]["id"] if models else "",
            "api_key": str(body.get("key") or ""),
            "protocol": "anthropic" if str(body.get("api")) == "anthropic-messages" else "openai",
        })
        return _provider_detail(cid)
    pid = str(body.get("provider") or "")
    if _find_provider(pid) is None:
        raise missing("没有这个模型服务商")
    ai: dict[str, Any] = {"provider": pid}
    if "key" in body:
        ai["api_key"] = str(body.get("key") or "")
    config = body.get("config") if isinstance(body.get("config"), dict) else {}
    if config.get("baseURL"):
        ai["base_url"] = str(config["baseURL"])
    if isinstance(config.get("models"), list) and config["models"]:
        first = config["models"][0]
        if isinstance(first, dict) and first.get("id"):
            ai["model"] = str(first["id"])
    _apply_ai(ai)
    return _provider_detail(pid)


@endpoint("provider-remove")
def provider_remove(payload: dict) -> dict:
    pid = str(_body(payload).get("provider") or "")
    row = _find_provider(pid)
    if row is None or not row.get("custom"):
        raise invalid("只有自定义服务商可以删除")
    _save_provider_store([item for item in _provider_store() if item.get("id") != pid])
    if row.get("active"):
        _apply_ai({"provider": "deepseek"})
    return {"ok": True, "providers": _provider_rows()}


@endpoint("provider-models")
def provider_models(payload: dict) -> list[dict[str, str]]:
    body = _body(payload)
    base = str(body.get("baseURL") or "")
    key = str(body.get("key") or "")
    row = _find_provider(str(body.get("provider") or ""))
    if not base and row is not None:
        base = str(row.get("baseURL") or "")
    if not key and row is not None and row.get("active"):
        key = str(get_config().ai.api_key or "")
    return _discover_models(base, key)


@endpoint("models")
@endpoint("efforts")
def provider_models_summary(payload: dict) -> dict:
    rows = _provider_rows()
    wanted = str(_body(payload).get("provider") or get_config().ai.provider)
    match = next((row for row in rows if row["id"] == wanted or row.get("provider") == wanted), None)
    models = (match or {}).get("models") or []
    return {"models": models, "modelsKey": "agentteam", "efforts": ["low", "medium", "high"]}


# ---------------------------------------------------------------- Agent 预设
# AgentTeam 自己预制的人：6 个内置岗位 + 1500 条员工身份库。前端「Agent 预设」
# 页要的是 ``presets``；Bot 设置里的下拉只要一份短清单，所以两边分开取。


@endpoint("presets")
def agent_presets(_payload: dict) -> dict:
    rows = presets.compact_presets()
    default = presets.default_preset_id()
    meta = None
    if default:
        preset = presets.resolve(default)
        if preset is not None:
            name = str(preset.get("name") or default)
            meta = {
                "id": default,
                "name": name,
                "effective": {"id": default, "name": name, "usable": True},
            }
    return {"available": True, "presets": rows, "dsBotDefault": meta, "defaultId": default}


@endpoint("engine-presets-list")
def engine_presets_list(payload: dict) -> dict:
    body = _body(payload)
    try:
        page = int(body.get("page") or 1)
    except (TypeError, ValueError):
        page = 1
    try:
        size = int(body.get("pageSize") or presets.PAGE_SIZE)
    except (TypeError, ValueError):
        size = presets.PAGE_SIZE
    return presets.list_presets(
        query=str(body.get("query") or ""),
        domain=str(body.get("domain") or ""),
        page=max(1, page),
        page_size=max(6, min(60, size)),
    )


@endpoint("engine-presets-read")
def engine_presets_read(payload: dict) -> dict:
    pid = str(_body(payload).get("id") or "")
    preset = presets.resolve(pid)
    if preset is None:
        raise missing("没有这个预设")
    return {"id": pid, "content": presets.preset_document(preset)}


@endpoint("engine-presets-default")
def engine_presets_default(payload: dict) -> dict:
    pid = str(_body(payload).get("id") or "")
    presets.set_default_preset(pid)
    return engine_presets_list({})


@endpoint("preset-mine-save")
def preset_mine_save(payload: dict) -> dict:
    row = presets.save_my_preset(_body(payload))
    return {"preset": row, "mine": presets.my_presets()}


@endpoint("preset-mine-remove")
def preset_mine_remove(payload: dict) -> dict:
    pid = str(_body(payload).get("id") or "")
    if not presets.remove_my_preset(pid):
        raise invalid("只有自己保存的预设可以删除")
    return {"ok": True, "mine": presets.my_presets()}


@endpoint("preset-builtin-toggle")
def preset_builtin_toggle(payload: dict) -> dict:
    body = _body(payload)
    ids = presets.toggle_pinned(str(body.get("id") or ""), bool(body.get("pinned")))
    return {"ok": True, "ids": ids, "pinned": presets.pinned_rows()}


@endpoint("usage")
@endpoint("usage-summary")
def usage(_payload: dict) -> dict:
    sessions = get_sessions().list_for("me", include_archived=True)
    total = sum(int(item.tokens_used or 0) for item in sessions)
    ledger = read_json("usage.json", {"days": {}})
    if not isinstance(ledger, dict):
        ledger = {"days": {}}
    from datetime import date
    today = date.today().isoformat()
    days = ledger.get("days") if isinstance(ledger.get("days"), dict) else {}
    days[today] = max(int(days.get(today) or 0), total)
    ledger["days"] = days
    write_json("usage.json", ledger)
    return {"total": total, "days": days, "byEmployee": {
        (item.employee_id or "chief"): int(item.tokens_used or 0) for item in sessions
    }}


@endpoint("set-prefs")
def set_prefs(payload: dict) -> dict:
    prefs = read_json("prefs.json", {})
    if not isinstance(prefs, dict):
        prefs = {}
    prefs.update(_body(payload))
    write_json("prefs.json", prefs)
    return prefs


@endpoint("background-add")
def background_add(payload: dict) -> dict:
    body = _body(payload)
    items = read_json("backgrounds.json", [])
    if not isinstance(items, list):
        items = []
    item = {"id": uuid.uuid4().hex[:8], "image": body.get("image")}
    items.append(item)
    write_json("backgrounds.json", items)
    return item


@endpoint("set-chat-background")
@endpoint("background-picture")
def set_background(payload: dict) -> dict:
    prefs = read_json("prefs.json", {})
    if not isinstance(prefs, dict):
        prefs = {}
    prefs["background"] = _body(payload)
    write_json("prefs.json", prefs)
    return {"ok": True}


def _plugin_rows() -> list[dict[str, Any]]:
    from ..pluginstore import get_plugins

    rows = []
    for plugin in get_plugins().list():
        rows.append({
            "id": plugin.id,
            "name": plugin.name,
            "kind": str(getattr(plugin.kind, "value", plugin.kind)),
            "enabled": bool(plugin.on),
            "description": plugin.description,
        })
    return rows


@endpoint("plugins-list")
@endpoint("plugins-catalog-refresh")
def plugins_list(_payload: dict) -> dict:
    plugins = _plugin_rows()
    return {"available": True, "bundles": [], "plugins": plugins, "items": plugins}


@endpoint("plugins-toggle")
def plugins_toggle(payload: dict) -> dict:
    from ..pluginstore import get_plugins

    body = _body(payload)
    plugin_id = str(body.get("id") or "")
    enabled = bool(body.get("enabled"))
    store = get_plugins()
    plugin = store.get(plugin_id)
    if plugin is None:
        raise missing("没有这个插件")
    if hasattr(store, "set_enabled"):
        store.set_enabled(plugin_id, enabled)
    else:
        plugin.on = enabled
    return {"ok": True, "plugins": _plugin_rows()}


@endpoint("plugins-install")
def plugins_install(payload: dict) -> dict:
    from ..marketplace import install
    from ..mcp import install_preset

    body = _body(payload)
    source = str(body.get("source") or body.get("name") or "")
    if body.get("kind") == "mcp" or source.startswith("mcp:"):
        ok, note = install_preset(source.removeprefix("mcp:"), api_key=str(body.get("apiKey") or ""))
        if not ok:
            raise invalid(note)
        return {"ok": True, "note": note}
    result = install(source, str(body.get("subdir") or ""), confirm=True)
    if isinstance(result, dict) and result.get("ok") is False:
        raise invalid(str(result.get("detail") or result.get("error") or "安装失败"))
    return result if isinstance(result, dict) else {"ok": True}


@endpoint("plugins-remove")
@endpoint("plugins-update")
@endpoint("plugins-consent")
@endpoint("plugins-slot-set")
@endpoint("plugins-bot-toggle")
@endpoint("plugins-custom-save")
@endpoint("plugins-source-save")
@endpoint("plugins-source-remove")
@endpoint("plugins-retry")
def plugins_ack(payload: dict) -> dict:
    return plugins_list(payload)


@endpoint("capability-save")
@endpoint("capability-delete")
@endpoint("capability-approve")
@endpoint("bot-capability")
@endpoint("learning-answer")
def capability(payload: dict) -> dict:
    body = _body(payload)
    items = read_json("capabilities.json", [])
    if not isinstance(items, list):
        items = []
    name = str(body.get("name") or "")
    if name and body.get("attached") is False:
        items = [item for item in items if item.get("name") != name]
    elif name:
        items = [item for item in items if item.get("name") != name]
        items.append({"name": name, "botId": body.get("botId"), "mode": body.get("mode") or "always"})
    write_json("capabilities.json", items)
    return {"items": items}


@endpoint("connector-connect")
def connector_connect(payload: dict) -> dict:
    from ..connectors import start_device, status

    provider = str(_body(payload).get("id") or _body(payload).get("provider") or "github")
    ok, info = start_device(provider)
    if not ok:
        raise invalid(str(info.get("detail") or info) if isinstance(info, dict) else str(info))
    return {"ok": True, "status": status(provider), **(info if isinstance(info, dict) else {})}


@endpoint("connector-disconnect")
@endpoint("connector-remove")
def connector_disconnect(payload: dict) -> dict:
    from ..connectors import remove

    provider = str(_body(payload).get("id") or _body(payload).get("provider") or "")
    remove(provider)
    return {"ok": True}


@endpoint("connector-retry")
@endpoint("connector-cancel")
@endpoint("connector-sign-in-code")
def connector_poll(payload: dict) -> dict:
    from ..connectors import poll_device, status

    provider = str(_body(payload).get("id") or "github")
    polled = poll_device(provider)
    return {"status": status(provider), "poll": polled}


@endpoint("connector-client")
@endpoint("connector-set")
@endpoint("connector-add")
def connector_config(payload: dict) -> dict:
    body = _body(payload)
    rows = read_json("connector-config.json", {})
    if not isinstance(rows, dict):
        rows = {}
    provider = str(body.get("id") or body.get("provider") or "custom")
    rows[provider] = {key: value for key, value in body.items() if key != "clientSecret"}
    if body.get("clientSecret"):
        rows[provider]["hasSecret"] = True
    write_json("connector-config.json", rows)
    return {"ok": True, "provider": provider}


@endpoint("connector-import-scan")
@endpoint("connector-import")
@endpoint("connector-request-cancel")
def connector_import(_payload: dict) -> dict:
    return {"items": []}


@endpoint("mail-account-add")
def mail_account_add(payload: dict) -> dict:
    body = _body(payload)
    accounts = read_json("mail-accounts.json", [])
    if not isinstance(accounts, list):
        accounts = []
    row = {
        "id": str(body.get("id") or uuid.uuid4().hex[:8]),
        "user": str(body.get("user") or body.get("address") or ""),
        "provider": str(body.get("provider") or "custom"),
    }
    accounts.append(row)
    write_json("mail-accounts.json", accounts)
    ai_update = {
        "enabled": True,
        "provider": row["provider"],
        "user": row["user"],
    }
    if body.get("password"):
        ai_update["password"] = str(body.get("password"))
    from ..mail import summary
    return {"account": row, "mail": summary()}


@endpoint("mail-account-remove")
def mail_account_remove(payload: dict) -> dict:
    account_id = str(_body(payload).get("id") or "")
    accounts = [item for item in read_json("mail-accounts.json", []) if item.get("id") != account_id]
    write_json("mail-accounts.json", accounts)
    return {"ok": True}


@endpoint("mail-rule-set")
def mail_rule_set(payload: dict) -> dict:
    write_json("mail-rules.json", _body(payload))
    return {"ok": True}


@endpoint("mail-send-answer")
def mail_send_answer(payload: dict) -> dict:
    from ..mail import decide

    body = _body(payload)
    approve = str(body.get("choice") or "") not in {"reject", "no"}
    ok, info = decide(str(body.get("requestId") or body.get("draft_id") or ""), approve, by="界面")
    if not ok:
        raise invalid(str(info))
    return {"ok": True, "draft": info}


@endpoint("mail-sign-in-code")
def mail_sign_in_code(payload: dict) -> dict:
    return mail_account_add(payload)


def _secret_key():
    from cryptography.fernet import Fernet

    from .store import DIR

    key_path = DIR / "密钥.key"
    DIR.mkdir(parents=True, exist_ok=True)
    if key_path.is_file():
        return Fernet(key_path.read_bytes().strip())
    key = Fernet.generate_key()
    key_path.write_bytes(key)
    return Fernet(key)


@endpoint("secret-set")
def secret_set(payload: dict) -> dict:
    body = _body(payload)
    name = str(body.get("name") or "")
    if not name:
        raise invalid("密钥需要名字")
    token = _secret_key().encrypt(str(body.get("value") or body.get("secret") or "").encode("utf-8")).decode("ascii")
    items = [item for item in read_json("secrets.json", []) if item.get("name") != name]
    items.append({"name": name, "value": token, "purpose": body.get("purpose") or ""})
    write_json("secrets.json", items)
    return {"ok": True, "name": name}


@endpoint("secret-delete")
def secret_delete(payload: dict) -> dict:
    name = str(_body(payload).get("name") or "")
    items = [item for item in read_json("secrets.json", []) if item.get("name") != name]
    write_json("secrets.json", items)
    return {"ok": True}


@endpoint("secret-update")
@endpoint("secret-allow")
@endpoint("secret-cancel")
@endpoint("secret-unlock")
@endpoint("secret-encrypt")
@endpoint("secret-decrypt")
@endpoint("secret-refresh-external")
def secret_ack(_payload: dict) -> dict:
    return {"ok": True, "items": [item.get("name") for item in read_json("secrets.json", [])]}


@endpoint("api-set")
def api_set(payload: dict) -> dict:
    settings = read_json("api.json", {"enabled": False})
    if not isinstance(settings, dict):
        settings = {"enabled": False}
    settings.update({key: value for key, value in _body(payload).items() if key != "tokens"})
    write_json("api.json", settings)
    return settings


@endpoint("api-token-create")
def api_token_create(payload: dict) -> dict:
    body = _body(payload)
    settings = read_json("api.json", {"enabled": True, "tokens": []})
    if not isinstance(settings, dict):
        settings = {"enabled": True, "tokens": []}
    tokens = settings.get("tokens") if isinstance(settings.get("tokens"), list) else []
    token = "at_" + uuid.uuid4().hex
    row = {"keyId": uuid.uuid4().hex[:8], "name": str(body.get("name") or "token"), "token": token}
    tokens.append({"keyId": row["keyId"], "name": row["name"], "hash": token})
    settings["tokens"] = tokens
    settings["enabled"] = True
    write_json("api.json", settings)
    return row


@endpoint("api-token-update")
def api_token_update(payload: dict) -> dict:
    body = _body(payload)
    settings = read_json("api.json", {"tokens": []})
    for item in settings.get("tokens") or []:
        if item.get("keyId") == body.get("keyId"):
            item.update({key: value for key, value in body.items() if key != "keyId"})
    write_json("api.json", settings)
    return {"ok": True}


@endpoint("api-token-revoke")
def api_token_revoke(payload: dict) -> dict:
    key_id = str(_body(payload).get("keyId") or "")
    settings = read_json("api.json", {"tokens": []})
    settings["tokens"] = [item for item in settings.get("tokens") or [] if item.get("keyId") != key_id]
    write_json("api.json", settings)
    return {"ok": True}


@endpoint("api-audit")
def api_audit(_payload: dict) -> dict:
    return {"items": read_json("api-audit.json", [])}


@endpoint("api-audit-clear")
def api_audit_clear(_payload: dict) -> dict:
    write_json("api-audit.json", [])
    return {"ok": True}


def _workspace_root() -> Path:
    from ..spaces import get_spaces

    space = get_spaces().active("me")
    return get_spaces().dir(space.slug)


@endpoint("folders")
@endpoint("team-workspace")
def folders(payload: dict) -> dict:
    body = _body(payload)
    if body.get("path"):
        prefs = read_json("prefs.json", {})
        if not isinstance(prefs, dict):
            prefs = {}
        prefs["workspace"] = str(body.get("path"))
        write_json("prefs.json", prefs)
    root = _workspace_root()
    return {"path": str(root), "items": [item["rel"] for item in _list_files(root)]}


@endpoint("folder-pick")
def folder_pick(_payload: dict) -> dict:
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        chosen = filedialog.askdirectory()
        root.destroy()
    except Exception:  # noqa: BLE001
        chosen = ""
    return {"path": chosen or ""}


@endpoint("folder-list")
@endpoint("workspace-list")
def folder_list(payload: dict) -> dict:
    root = _workspace_root()
    extra = str(_body(payload).get("path") or "")
    target = (root / extra).resolve() if extra else root
    try:
        target.relative_to(root.resolve())
    except ValueError:
        raise invalid("不能列出工作区外面的目录")
    return {"path": str(target), "items": _list_files(target)}


def _list_files(root: Path) -> list[dict[str, Any]]:
    if not root.is_dir():
        return []
    rows = []
    for path in sorted(root.rglob("*"))[:400]:
        if path.name.startswith("."):
            continue
        rows.append({
            "name": path.name,
            "rel": str(path.relative_to(root)).replace("\\", "/"),
            "dir": path.is_dir(),
            "size": path.stat().st_size if path.is_file() else 0,
        })
    return rows


@endpoint("workspace-search")
def workspace_search(payload: dict) -> dict:
    query = str(_body(payload).get("q") or "").lower()
    rows = [item for item in _list_files(_workspace_root()) if query in item["rel"].lower()]
    return {"items": rows[:80]}


@endpoint("workspace-read")
@endpoint("file-download")
@endpoint("image")
@endpoint("markdown-image")
def workspace_read(payload: dict) -> dict:
    rel = str(_body(payload).get("path") or _body(payload).get("file") or _body(payload).get("name") or "")
    root = _workspace_root().resolve()
    target = (root / rel).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise invalid("不能读取工作区外面的文件")
    if not target.is_file():
        inbox = INBOX_DIR / Path(rel).name
        target = inbox if inbox.is_file() else target
    if not target.is_file():
        raise missing("没有这个文件")
    data = target.read_bytes()
    if len(data) > 2 * 1024 * 1024:
        return {"name": target.name, "size": len(data), "truncated": True}
    encoded = base64.b64encode(data).decode("ascii")
    return {"name": target.name, "data": encoded, "text": data.decode("utf-8", "replace") if _text_like(target) else ""}


def _text_like(path: Path) -> bool:
    return path.suffix.lower() in {".md", ".txt", ".json", ".py", ".js", ".css", ".html", ".yaml", ".yml"}


@endpoint("workspace-open")
@endpoint("workspace-watch")
@endpoint("workspace-unwatch")
@endpoint("workspace-changes")
def workspace_watch(_payload: dict) -> dict:
    return {"items": [], "changes": []}


_TERMS: dict[str, dict[str, Any]] = {}


@endpoint("terminal-shells")
def terminal_shells(_payload: dict) -> dict:
    return {"shells": ["powershell", "cmd"]}


@endpoint("terminal-list")
def terminal_list(_payload: dict) -> dict:
    return {"items": [{"id": key, "title": item.get("title") or key, "output": "".join(item.get("output") or [])} for key, item in _TERMS.items()]}


@endpoint("terminal-open")
def terminal_open(payload: dict) -> dict:
    import subprocess

    body = _body(payload)
    term_id = uuid.uuid4().hex[:8]
    shell = "powershell.exe" if str(body.get("shell") or "powershell") != "cmd" else "cmd.exe"
    proc = subprocess.Popen(
        [shell],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    _TERMS[term_id] = {"proc": proc, "title": shell, "output": []}
    return {"id": term_id, "title": shell}


@endpoint("terminal-input")
def terminal_input(payload: dict) -> dict:
    body = _body(payload)
    item = _TERMS.get(str(body.get("id") or ""))
    if item is None:
        raise missing("没有这个终端")
    proc = item["proc"]
    data = str(body.get("data") or body.get("text") or "")
    if proc.stdin:
        proc.stdin.write(data)
        proc.stdin.flush()
    if proc.stdout:
        proc.stdout.flush()
    return {"ok": True}


@endpoint("terminal-clear")
def terminal_clear(payload: dict) -> dict:
    item = _TERMS.get(str(_body(payload).get("id") or ""))
    if item is not None:
        item["output"] = []
    return {"ok": True}


@endpoint("terminal-rename")
def terminal_rename(payload: dict) -> dict:
    body = _body(payload)
    item = _TERMS.get(str(body.get("id") or ""))
    if item is not None:
        item["title"] = str(body.get("title") or item.get("title") or "")
    return {"ok": True}


@endpoint("terminal-resize")
def terminal_resize(_payload: dict) -> dict:
    return {"ok": True}


@endpoint("terminal-close")
def terminal_close(payload: dict) -> dict:
    term_id = str(_body(payload).get("id") or "")
    item = _TERMS.pop(term_id, None)
    if item is not None:
        proc = item["proc"]
        proc.terminate()
    return {"ok": True}


# ---------------------------------------------------------------- 知识库

#: 分块导入的会话。前端每片 ≤128KB，避开 /api/bot 的单请求体积限制。
_LIBRARY_IMPORTS: dict[str, dict[str, Any]] = {}
_LIBRARY_CHUNK = 128 * 1024
_LIBRARY_MAX_FILE = 30 * 1024 * 1024
_MEMORY_SOURCES = ("memory", "profile", "tasks")


def _library_uid() -> str:
    from ..identity import effective_uid

    return effective_uid("me")


def _memory_sources(raw: Any) -> dict[str, bool]:
    values = raw if isinstance(raw, dict) else {}
    return {name: bool(values.get(name, True)) for name in _MEMORY_SOURCES}


def _library_snapshot(space_id: str = "") -> dict[str, Any]:
    from ..knowledge import get_index
    from ..spaces import get_spaces

    spaces = get_spaces()
    space = spaces.resolve(_library_uid(), space_id)
    index = get_index(space.slug, spaces.dir(space.slug))
    return {
        "spaceId": space.slug,
        "spaceTitle": space.title,
        "root": str(spaces.dir(space.slug)),
        "spaces": [
            {"id": item.slug, "title": item.title, "files": spaces.file_count(item.slug),
             "active": item.slug == space.slug}
            for item in spaces.list()
        ],
        "index": index.status(),
        "files": index.files(),
    }


@endpoint("library-status")
def library_status(payload: dict) -> dict:
    return _library_snapshot(str(_body(payload).get("spaceId") or ""))


@endpoint("library-space")
def library_space(payload: dict) -> dict:
    from ..spaces import get_spaces

    wanted = str(_body(payload).get("spaceId") or "")
    spaces = get_spaces()
    if wanted:
        if spaces.get(wanted) is None:
            raise missing("没有这个空间")
        spaces.set_active(_library_uid(), wanted)
    return _library_snapshot(wanted)


@endpoint("library-refresh")
def library_refresh(payload: dict) -> dict:
    from ..knowledge import get_index
    from ..spaces import get_spaces

    spaces = get_spaces()
    space = spaces.resolve(_library_uid(), str(_body(payload).get("spaceId") or ""))
    index = get_index(space.slug, spaces.dir(space.slug))
    status = index.refresh()
    snapshot = _library_snapshot(space.slug)
    snapshot["index"] = status
    return snapshot


@endpoint("library-files")
def library_files(payload: dict) -> dict:
    snapshot = _library_snapshot(str(_body(payload).get("spaceId") or ""))
    return {"spaceId": snapshot["spaceId"], "files": snapshot["files"]}


@endpoint("library-import-start")
def library_import_start(payload: dict) -> dict:
    body = _body(payload)
    name = os.path.basename(str(body.get("name") or "").replace("\\", "/")).strip()
    if not name or name in {".", ".."} or "\x00" in name:
        raise invalid("文件名不合法")
    try:
        size = int(body.get("size"))
    except (TypeError, ValueError):
        raise invalid("文件大小格式不对") from None
    if size <= 0 or size > _LIBRARY_MAX_FILE:
        raise invalid("文件大小要在 1 字节到 30MB 之间")
    from ..spaces import get_spaces

    spaces = get_spaces()
    space = spaces.resolve(_library_uid(), str(body.get("spaceId") or ""))
    now = time.time()
    for token, item in list(_LIBRARY_IMPORTS.items()):
        if now - float(item.get("createdAt") or now) > 3600:
            Path(item["temp"]).unlink(missing_ok=True)
            _LIBRARY_IMPORTS.pop(token, None)
    if len(_LIBRARY_IMPORTS) >= 20:
        raise invalid("同时导入的文件太多，请稍后再试")
    token = uuid.uuid4().hex
    directory = INBOX_DIR / ".imports"
    directory.mkdir(parents=True, exist_ok=True)
    temp = directory / f"{token}.part"
    temp.touch()
    _LIBRARY_IMPORTS[token] = {
        "temp": str(temp), "spaceId": space.slug, "name": name,
        "size": size, "written": 0, "createdAt": now,
    }
    return {"token": token, "chunkSize": _LIBRARY_CHUNK}


@endpoint("library-import-chunk")
def library_import_chunk(payload: dict) -> dict:
    body = _body(payload)
    token = str(body.get("token") or "")
    item = _LIBRARY_IMPORTS.get(token)
    if item is None:
        raise missing("导入会话不存在或已过期")
    data = str(body.get("data") or "")
    if not data:
        raise invalid("分块为空")
    try:
        raw = base64.b64decode(data, validate=False)
    except Exception as exc:  # noqa: BLE001
        raise invalid("分块不是有效的 base64") from exc
    if len(raw) > _LIBRARY_CHUNK or item["written"] + len(raw) > item["size"]:
        raise invalid("分块大小超出文件总大小")
    with open(item["temp"], "ab") as stream:
        stream.write(raw)
    item["written"] += len(raw)
    return {"written": item["written"], "size": item["size"]}


@endpoint("library-import-finish")
def library_import_finish(payload: dict) -> dict:
    from ..knowledge import get_index
    from ..spaces import get_spaces

    token = str(_body(payload).get("token") or "")
    item = _LIBRARY_IMPORTS.get(token)
    if item is None:
        raise missing("导入会话不存在或已过期")
    if item["written"] != item["size"]:
        raise invalid("文件内容不完整")
    spaces = get_spaces()
    space = spaces.resolve(_library_uid(), str(item.get("spaceId") or ""))
    target_dir = spaces.dir(space.slug)
    target = target_dir / str(item["name"])
    stem, suffix = target.stem, target.suffix
    serial = 1
    while target.exists():
        target = target_dir / f"{stem}-{serial}{suffix}"
        serial += 1
    try:
        os.replace(item["temp"], target)
    except OSError as exc:  # noqa: BLE001
        raise invalid("导入落盘失败：" + str(exc)[:120]) from exc
    _LIBRARY_IMPORTS.pop(token, None)
    status = get_index(space.slug, target_dir).refresh()
    snapshot = _library_snapshot(space.slug)
    return {
        "name": target.name,
        "rel": target.relative_to(target_dir).as_posix(),
        "size": int(item["size"]),
        "spaceId": space.slug,
        "index": status,
        "files": snapshot["files"],
    }


@endpoint("library-import-abort")
def library_import_abort(payload: dict) -> dict:
    token = str(_body(payload).get("token") or "")
    item = _LIBRARY_IMPORTS.pop(token, None)
    if item is not None:
        Path(item["temp"]).unlink(missing_ok=True)
    return {"ok": True}


@endpoint("library-memory-preview")
def library_memory_preview(payload: dict) -> dict:
    from ..knowledge import memory_document

    sources = _memory_sources(_body(payload).get("sources"))
    counts, content, digest = memory_document(_library_uid(), sources)
    return {
        "counts": counts,
        "total": sum(counts.values()),
        "preview": content[:4000],
        "contentHash": digest,
        "sources": sources,
    }


@endpoint("library-memory-build")
def library_memory_build(payload: dict) -> dict:
    from ..knowledge import get_index, memory_document, write_memory_document
    from ..spaces import get_spaces

    body = _body(payload)
    expected = str(body.get("contentHash") or "").strip()
    if len(expected) != 64:
        raise invalid("请先预览记忆内容，再确认建库")
    sources = _memory_sources(body.get("sources"))
    counts, content, digest = memory_document(_library_uid(), sources)
    if not sum(counts.values()):
        raise invalid("选择的记忆来源里没有可导入内容")
    if digest != expected:
        raise invalid("记忆内容在预览后已变化，请重新预览")
    spaces = get_spaces()
    space = spaces.resolve(_library_uid(), str(body.get("spaceId") or ""))
    space_dir = spaces.dir(space.slug)
    target = write_memory_document(space_dir, content)
    status = get_index(space.slug, space_dir).refresh()
    snapshot = _library_snapshot(space.slug)
    return {
        "name": target.name,
        "rel": target.relative_to(space_dir).as_posix(),
        "counts": counts,
        "spaceId": space.slug,
        "index": status,
        "files": snapshot["files"],
    }
