"""一键把 CLI 工具指到本地路由（或直连供应商）。

为什么需要它
------------
本地路由起在 ``127.0.0.1:15721`` 只是「服务在跑」。工具不会自己找过来 ——
要让 Claude Code / Codex / Gemini CLI 用它，得改各自的配置文件。
手改三份格式完全不同的文件（JSON / TOML / .env），是这件事最容易出错的地方，
也是 CC Switch 真正在卖的那个功能。

所以这里做三件事，缺一不可：
  1. **只动连接字段**：endpoint / key / model。plugins、hooks、注释、其他键原样保留。
  2. **写之前先备份**，并且备份路径要告诉用户 —— 不然改坏了没法回退。
  3. **可撤销**：``restore()`` 把备份放回去。

不做什么
--------
不猜路径。每家工具的配置位置是固定的，路径不对就明确报「没找到」，
不会到处乱写 —— 往用户家目录里乱塞文件比不改更糟。
"""

from __future__ import annotations

import json
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..logging_setup import get_logger

log = get_logger("ai.cli_config")

#: 我们在 TOML/.env 里插入的段落用这对标记包起来，便于幂等替换与撤销
MARK_BEGIN = "# >>> xiaoban-router >>>"
MARK_END = "# <<< xiaoban-router <<<"

#: 支持的工具。key 是稳定标识，值是给人看的名字
TOOLS = {
    "claude": "Claude Code",
    "codex": "Codex",
    "gemini": "Gemini CLI",
}


@dataclass
class WriteResult:
    tool: str
    path: str
    ok: bool
    backup: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool, "label": TOOLS.get(self.tool, self.tool),
            "path": self.path, "ok": self.ok,
            "backup": self.backup, "detail": self.detail,
        }


def home() -> Path:
    """家目录。测试时用 XIAOBAN_HOME 指到临时目录，避免碰真实配置。"""
    import os

    override = os.environ.get("XIAOBAN_HOME", "").strip()
    return Path(override) if override else Path.home()


def config_path(tool: str) -> Path:
    """各工具的配置文件位置。找不到就抛，不猜。"""
    root = home()
    if tool == "claude":
        return root / ".claude" / "settings.json"
    if tool == "codex":
        return root / ".codex" / "config.toml"
    if tool == "gemini":
        return root / ".gemini" / ".env"
    raise ValueError(f"不支持的工具：{tool}（支持：{'、'.join(TOOLS)}）")


def backup(path: Path) -> Path | None:
    """写前备份。文件名带毫秒时间戳，同一个文件多次修改不会互相覆盖。"""
    if not path.exists():
        return None
    stamp = time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time() * 1000) % 1000:03d}"
    dst = path.with_name(f"{path.name}.bak-{stamp}")
    shutil.copy2(path, dst)
    return dst


# ------------------------------------------------------------------ 各家写法


def _write_claude(path: Path, *, base_url: str, api_key: str, model: str) -> str:
    """Claude Code 读 settings.json 里的 env 段。

    三个键分工不同，少一个都用不了：
      · ANTHROPIC_BASE_URL  决定请求打到哪
      · ANTHROPIC_AUTH_TOKEN 鉴权（注意不是 ANTHROPIC_API_KEY）
      · ANTHROPIC_MODEL     决定模型名
    """
    data: dict[str, Any] = {}
    if path.exists():
        try:
            raw = path.read_text(encoding="utf-8").strip()
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path} 不是合法 JSON，拒绝覆盖：{exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"{path} 顶层不是对象，拒绝覆盖")
    env = data.get("env")
    if not isinstance(env, dict):
        env = {}
    env["ANTHROPIC_BASE_URL"] = base_url.rstrip("/")
    env["ANTHROPIC_AUTH_TOKEN"] = api_key
    if model:
        env["ANTHROPIC_MODEL"] = model
    data["env"] = env
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return f"写入 env：BASE_URL / AUTH_TOKEN{' / MODEL' if model else ''}"


def _replace_block(text: str, block: str) -> str:
    """用标记段替换。已有标记就换掉，没有就追加 —— 幂等。"""
    if MARK_BEGIN in text and MARK_END in text:
        head, rest = text.split(MARK_BEGIN, 1)
        _old, tail = rest.split(MARK_END, 1)
        return head + block + tail.lstrip("\n")
    body = text.rstrip("\n")
    return (body + "\n\n" if body else "") + block + "\n"


def _write_codex(path: Path, *, base_url: str, api_key: str, model: str) -> str:
    """Codex 用 TOML。只插一个 provider 段，不动别的键与注释。"""
    lines = [
        MARK_BEGIN,
        'model_provider = "xiaoban-router"',
    ]
    if model:
        lines.append(f'model = "{model}"')
    lines += [
        "",
        "[model_providers.xiaoban-router]",
        'name = "AgentTeam本地路由"',
        f'base_url = "{base_url.rstrip("/")}"',
        'wire_api = "chat"',
        f'env_key = "XIAOBAN_ROUTER_KEY"',
        MARK_END,
    ]
    block = "\n".join(lines)
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_replace_block(old, block), encoding="utf-8")
    return "写入 [model_providers.xiaoban-router]；key 走环境变量 XIAOBAN_ROUTER_KEY"


def _write_gemini(path: Path, *, base_url: str, api_key: str, model: str) -> str:
    """Gemini CLI 读 .env。同样用标记段，幂等。"""
    lines = [
        MARK_BEGIN,
        f"GOOGLE_GEMINI_BASE_URL={base_url.rstrip('/')}",
        f"GEMINI_API_KEY={api_key}",
    ]
    if model:
        lines.append(f"GEMINI_MODEL={model}")
    lines.append(MARK_END)
    block = "\n".join(lines)
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_replace_block(old, block), encoding="utf-8")
    return "写入 GOOGLE_GEMINI_BASE_URL / GEMINI_API_KEY"


_WRITERS = {
    "claude": _write_claude,
    "codex": _write_codex,
    "gemini": _write_gemini,
}


def point_to(tool: str, *, base_url: str, api_key: str = "", model: str = "") -> WriteResult:
    """把某个工具指到指定地址。"""
    if tool not in _WRITERS:
        return WriteResult(tool=tool, path="", ok=False,
                           detail=f"不支持的工具：{tool}（支持：{'、'.join(TOOLS)}）")
    if not str(base_url).strip():
        return WriteResult(tool=tool, path="", ok=False, detail="base_url 不能为空")
    try:
        path = config_path(tool)
    except ValueError as exc:
        return WriteResult(tool=tool, path="", ok=False, detail=str(exc))

    bak = backup(path) if path.exists() else None
    try:
        detail = _WRITERS[tool](path, base_url=base_url, api_key=api_key, model=model)
    except Exception as exc:  # noqa: BLE001
        # 写失败要能回到原样，别把用户配置留在半坏状态
        if bak and bak.exists():
            shutil.copy2(bak, path)
        return WriteResult(tool=tool, path=str(path), ok=False,
                           backup=str(bak or ""), detail=f"写入失败已回滚：{exc}")
    return WriteResult(tool=tool, path=str(path), ok=True,
                       backup=str(bak or ""), detail=detail)


def restore(tool: str, backup_path: str) -> WriteResult:
    """把备份放回去。"""
    path = config_path(tool)
    src = Path(backup_path)
    if not src.exists():
        return WriteResult(tool=tool, path=str(path), ok=False,
                           detail=f"备份不存在：{backup_path}")
    shutil.copy2(src, path)
    return WriteResult(tool=tool, path=str(path), ok=True, backup=str(src),
                       detail="已从备份恢复")


def preview(tool: str) -> dict[str, Any]:
    """看一眼当前配置里我们关心的字段（不打印 Key 全文）。"""
    try:
        path = config_path(tool)
    except ValueError as exc:
        return {"ok": False, "detail": str(exc)}
    if not path.exists():
        return {"ok": True, "path": str(path), "exists": False, "detail": "配置文件还不存在"}

    text = path.read_text(encoding="utf-8", errors="replace")
    info: dict[str, Any] = {"ok": True, "path": str(path), "exists": True}
    if tool == "claude":
        try:
            data = json.loads(text or "{}")
            env = data.get("env") if isinstance(data, dict) else {}
            env = env if isinstance(env, dict) else {}
            info["base_url"] = env.get("ANTHROPIC_BASE_URL", "")
            info["model"] = env.get("ANTHROPIC_MODEL", "")
            token = str(env.get("ANTHROPIC_AUTH_TOKEN") or "")
            info["api_key"] = _mask(token)
        except json.JSONDecodeError:
            info["ok"] = False
            info["detail"] = "配置文件不是合法 JSON"
    else:
        info["has_block"] = MARK_BEGIN in text
    return info


def _mask(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 12:
        return "(已设置)"
    return f"{key[:6]}…{key[-4:]}"


__all__ = [
    "MARK_BEGIN",
    "MARK_END",
    "TOOLS",
    "WriteResult",
    "config_path",
    "point_to",
    "preview",
    "restore",
]
