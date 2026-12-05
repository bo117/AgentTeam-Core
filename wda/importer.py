"""从本机其他 Agent 导入会话、长期记忆与技能。

对标成熟 Agent 的 /import：把别家工具里已经攒下的东西带进来，而不是
让用户从零开始。所有来源都读本地文件，不发任何网络请求。

支持的来源：

- **Claude Code**：``~/.claude/projects/<目录>/<id>.jsonl``（会话）、
  ``~/.claude/CLAUDE.md``（记忆）、``~/.claude/skills/*``（技能）
- **Codex CLI**：``~/.codex/sessions/**/rollout-*.jsonl``（会话，事件流格式）、
  ``~/.codex/AGENTS.md``（记忆）
- **Cline**（VS Code / Cursor 扩展）：``globalStorage/saoudrizwan.claude-dev/tasks/<id>/api_conversation_history.json``

一条规矩：**导入必须保留「会话发生在哪个目录」**。丢了工作目录，
记录就只能看不能续 —— 所以按原始 cwd 归组，映射成本产品的「项目」。
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

from .logging_setup import get_logger

log = get_logger("importer")

CLAUDE_ROOT = Path.home() / ".claude"
CODEX_ROOT = Path.home() / ".codex"

MEMORY_MARK = "## 从 Claude Code 导入的长期记忆"
CODEX_MEMORY_MARK = "## 从 Codex 导入的长期记忆"

#: Cline 扩展在常见编辑器里的 globalStorage 位置（Windows / macOS 通用写法）。
CLINE_EXT_ID = "saoudrizwan.claude-dev"


def _cline_roots() -> list[Path]:
    roots: list[Path] = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        base = Path(appdata)
        for editor in ("Code", "Cursor", "Windsurf", "VSCodium", "Trae"):
            p = base / editor / "User" / "globalStorage" / CLINE_EXT_ID / "tasks"
            if p.is_dir():
                roots.append(p)
    # macOS
    home = Path.home()
    for editor in ("Code", "Cursor", "Windsurf"):
        p = home / "Library" / "Application Support" / editor / "User" / "globalStorage" / CLINE_EXT_ID / "tasks"
        if p.is_dir():
            roots.append(p)
    # 新版 Cline 独立目录
    p = home / ".cline" / "data" / "tasks"
    if p.is_dir():
        roots.append(p)
    return roots


def _claude_session_files() -> list[Path]:
    root = CLAUDE_ROOT / "projects"
    if not root.is_dir():
        return []
    return sorted(root.glob("*/*.jsonl"))


def _claude_skills() -> list[Path]:
    root = CLAUDE_ROOT / "skills"
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and (p / "SKILL.md").is_file())


def _codex_session_files() -> list[Path]:
    root = CODEX_ROOT / "sessions"
    if not root.is_dir():
        return []
    return sorted(root.glob("**/rollout-*.jsonl"))


def _cline_history_files() -> list[Path]:
    files: list[Path] = []
    for tasks in _cline_roots():
        for task in sorted(tasks.iterdir()):
            if not task.is_dir():
                continue
            hist = task / "api_conversation_history.json"
            if hist.is_file():
                files.append(hist)
    return files


def scan() -> dict[str, Any]:
    """列出本机可导入的 Agent 数据源。"""

    sources: list[dict[str, Any]] = []

    files = _claude_session_files()
    skills = _claude_skills()
    memory = CLAUDE_ROOT / "CLAUDE.md"
    sources.append({
        "id": "claude-code",
        "label": "Claude Code",
        "path": str(CLAUDE_ROOT),
        "found": CLAUDE_ROOT.is_dir(),
        "sessions": len(files),
        "memory": memory.is_file(),
        "skills": len(skills),
        "importable": bool(files or memory.is_file() or skills),
        "note": "会话按原始工作目录归组成本地项目；记忆追加进档案；技能复制进技能目录。",
    })

    codex_files = _codex_session_files()
    codex_mem = CODEX_ROOT / "AGENTS.md"
    sources.append({
        "id": "codex",
        "label": "Codex CLI",
        "path": str(CODEX_ROOT),
        "found": CODEX_ROOT.is_dir(),
        "sessions": len(codex_files),
        "memory": codex_mem.is_file(),
        "skills": 0,
        "importable": bool(codex_files or codex_mem.is_file()),
        "note": "读取 sessions 下的 rollout 记录；AGENTS.md 并入档案。",
    })

    cline_files = _cline_history_files()
    cline_roots = _cline_roots()
    sources.append({
        "id": "cline",
        "label": "Cline",
        "path": str(cline_roots[0]) if cline_roots else str(Path(os.environ.get("APPDATA") or Path.home()) / "Code" / "User" / "globalStorage" / CLINE_EXT_ID / "tasks"),
        "found": bool(cline_roots),
        "sessions": len(cline_files),
        "memory": False,
        "skills": 0,
        "importable": bool(cline_files),
        "note": "读取 VS Code / Cursor 扩展目录里的任务对话记录。",
    })

    return {"ok": True, "sources": sources}


# ---------------------------------------------------------------- 解析

def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if not isinstance(item, dict):
                continue
            # Anthropic / OpenAI 各种 text block 形态
            if item.get("type") in ("text", "input_text", "output_text"):
                parts.append(str(item.get("text") or ""))
        return "\n".join(p.strip() for p in parts if p.strip())
    return ""


def _keep(role: str, text: str) -> bool:
    if role not in ("user", "assistant") or not text:
        return False
    # 工具结果/环境注入常以 user 行回灌，跳过
    if role == "user" and text.startswith(("<", "[tool", "Caveat:")):
        return False
    return True


def _parse_claude(file: Path) -> tuple[list[dict[str, str]], str]:
    history: list[dict[str, str]] = []
    cwd = ""
    try:
        with file.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict):
                    continue
                if not cwd and isinstance(row.get("cwd"), str):
                    cwd = row["cwd"]
                if row.get("type") not in ("user", "assistant"):
                    continue
                msg = row.get("message")
                if not isinstance(msg, dict):
                    continue
                role = str(msg.get("role") or row.get("type"))
                text = _text_of(msg.get("content"))
                if _keep(role, text):
                    history.append({"role": role, "content": text[:4000]})
    except OSError as exc:
        log.warning("读取会话文件失败 %s：%s", file, exc)
    return history, cwd


def _parse_codex(file: Path) -> tuple[list[dict[str, str]], str]:
    """Codex rollout 是事件流：session_meta 带 cwd，response_item 带消息。"""

    history: list[dict[str, str]] = []
    events: list[dict[str, str]] = []
    cwd = ""
    try:
        with file.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict):
                    continue
                typ = row.get("type")
                payload = row.get("payload")
                if not isinstance(payload, dict):
                    continue
                if typ == "session_meta":
                    if not cwd and isinstance(payload.get("cwd"), str):
                        cwd = payload["cwd"]
                    continue
                if typ == "response_item" and payload.get("type") == "message":
                    role = str(payload.get("role") or "")
                    text = _text_of(payload.get("content"))
                    if _keep(role, text):
                        history.append({"role": role, "content": text[:4000]})
                elif typ == "event_msg":
                    kind = payload.get("type")
                    if kind == "user_message":
                        events.append({"role": "user", "content": str(payload.get("message") or "")[:4000]})
                    elif kind == "agent_message":
                        events.append({"role": "assistant", "content": str(payload.get("message") or "")[:4000]})
    except OSError as exc:
        log.warning("读取 Codex 会话失败 %s：%s", file, exc)
    if not history:
        history = [e for e in events if _keep(e["role"], e["content"])]
    return history, cwd


def _parse_cline(hist_file: Path) -> tuple[list[dict[str, str]], str]:
    """Cline 存的是 Anthropic messages 数组；cwd 在 task_metadata.json。"""

    history: list[dict[str, str]] = []
    cwd = ""
    meta = hist_file.parent / "task_metadata.json"
    if meta.is_file():
        try:
            m = json.loads(meta.read_text(encoding="utf-8", errors="replace"))
            if isinstance(m, dict) and isinstance(m.get("cwd"), str):
                cwd = m["cwd"]
            else:
                envs = m.get("environment_history") if isinstance(m, dict) else None
                if isinstance(envs, list):
                    for env in envs:
                        if isinstance(env, dict) and isinstance(env.get("cwd"), str):
                            cwd = env["cwd"]
                            break
        except (json.JSONDecodeError, OSError):
            pass
    try:
        rows = json.loads(hist_file.read_text(encoding="utf-8", errors="replace"))
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                role = str(row.get("role") or "")
                text = _text_of(row.get("content"))
                if _keep(role, text):
                    history.append({"role": role, "content": text[:4000]})
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("读取 Cline 会话失败 %s：%s", hist_file, exc)
    return history, cwd


# ---------------------------------------------------------------- 导入

PARSERS = {
    "claude-code": (_claude_session_files, _parse_claude),
    "codex": (_codex_session_files, _parse_codex),
    "cline": (_cline_history_files, _parse_cline),
}


def _import_log_path() -> Path:
    from .config import DATA_DIR

    return DATA_DIR / "导入记录.json"


def _load_import_log() -> dict[str, Any]:
    p = _import_log_path()
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def _save_import_log(log_map: dict[str, Any]) -> None:
    p = _import_log_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(log_map, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError as exc:
        log.warning("导入记录写不进去：%s", exc)


def _title_from(history: list[dict[str, str]], fallback: str) -> str:
    for item in history:
        if item["role"] == "user":
            text = item["content"].replace("\n", " ").strip()
            if text:
                return text[:30]
    return fallback


def import_from(source: str, *, sessions: bool, memory: bool, skills: bool) -> dict[str, Any]:
    """执行导入。返回每类内容的导入数量与项目映射。"""

    if source not in PARSERS:
        return {"ok": False, "message": "这个来源的导入还没做。"}

    from .identity import effective_uid
    from .session import get_sessions
    from .spaces import get_spaces

    uid = effective_uid("me")
    manager = get_sessions()
    spaces = get_spaces()
    report: dict[str, Any] = {"ok": True, "sessions": 0, "skills": 0, "memory": False,
                              "projects": [], "skipped": 0}

    # 目录 → 项目 slug。空 cwd 归到已有项目，不新建。
    project_of: dict[str, str] = {}
    existing = {sp.title: sp.slug for sp in spaces.list()}

    if sessions:
        lister, parser = PARSERS[source]
        imported_log = _load_import_log()
        log_changed = False
        for path in lister():
            file_key = f"{source}:{path}"
            if file_key in imported_log:
                # 同一份记录不重复导入 —— 重复点「开始导入」不该翻倍
                report["skipped"] += 1
                continue
            history, cwd = parser(path)
            if not history:
                report["skipped"] += 1
                continue
            space_id = "default"
            if cwd:
                dir_name = Path(cwd).name or cwd
                if dir_name in project_of:
                    space_id = project_of[dir_name]
                elif dir_name in existing:
                    space_id = existing[dir_name]
                    project_of[dir_name] = space_id
                else:
                    try:
                        sp = spaces.create(dir_name)
                        space_id = sp.slug
                        existing[dir_name] = sp.slug
                        project_of[dir_name] = sp.slug
                        report["projects"].append({"title": dir_name, "slug": sp.slug, "cwd": cwd})
                    except Exception as exc:  # noqa: BLE001 - 项目建不出来就归默认项目
                        log.warning("为目录 %s 建项目失败：%s", cwd, exc)
                        space_id = "default"
            title = _title_from(history, path.stem[:12])
            st = manager.create(uid, space_id=space_id, title=title)
            st.history = history[-400:]
            manager.save(st.key)
            imported_log[file_key] = {"session_id": st.session_id, "at": int(__import__("time").time())}
            log_changed = True
            report["sessions"] += 1
        if log_changed:
            _save_import_log(imported_log)

    if memory:
        from .profile import get_profile

        def append_memory(text: str, mark: str) -> bool:
            profile = get_profile(uid)
            current = profile.path.read_text(encoding="utf-8") if profile.path.is_file() else ""
            if mark in current:
                return False
            with profile.path.open("a", encoding="utf-8") as fh:
                fh.write(f"\n\n{mark}\n\n{text}\n")
            return True

        try:
            if source == "claude-code":
                mem = CLAUDE_ROOT / "CLAUDE.md"
                if mem.is_file():
                    text = mem.read_text(encoding="utf-8", errors="replace").strip()
                    if text and append_memory(text, MEMORY_MARK):
                        report["memory"] = True
                    elif text:
                        report["memory_note"] = "档案里已有导入的记忆，跳过（避免重复）。"
            elif source == "codex":
                mem = CODEX_ROOT / "AGENTS.md"
                if mem.is_file():
                    text = mem.read_text(encoding="utf-8", errors="replace").strip()
                    if text and append_memory(text, CODEX_MEMORY_MARK):
                        report["memory"] = True
                    elif text:
                        report["memory_note"] = "档案里已有导入的记忆，跳过（避免重复）。"
        except Exception as exc:  # noqa: BLE001
            log.warning("导入记忆失败：%s", exc)
            report["memory_note"] = f"记忆导入失败：{type(exc).__name__}"

    if skills and source == "claude-code":
        from .skills import get_skills

        store = get_skills()
        target_root = store.skills_dir
        for src in _claude_skills():
            dst = target_root / src.name
            if dst.exists():
                report["skipped"] += 1
                continue
            try:
                shutil.copytree(src, dst)
                report["skills"] += 1
            except OSError as exc:
                log.warning("复制技能 %s 失败：%s", src, exc)
        if report["skills"]:
            # 技能列表是内存缓存，复制完必须重扫，否则市场里看不到
            store.reload()

    return report


__all__ = ["scan", "import_from"]
