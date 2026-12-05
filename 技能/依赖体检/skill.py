"""{TITLE} —— 技能的实际执行部分。

检查依赖冲突、过期包、安全漏洞（pip audit / npm audit），给出升级建议
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path


def _pad(s: str, w: int) -> str:
    n = sum(2 if ord(c) > 0x2E80 else 1 for c in s)
    return s + " " * max(0, w - n)


async def run(args: dict) -> str:
    from wda.textfmt import section

    query = (args.get("query") or args.get("text") or "").strip()
    m = re.search(r"([A-Za-z]:[\\/][^\s，。]+)", query)
    root = Path(m.group(1).rstrip("\\/")) if m else Path(__file__).resolve().parents[2]

    is_py = (root / "requirements.txt").is_file() or (root / "pyproject.toml").is_file()
    is_js = (root / "package.json").is_file()

    if not (is_py or is_js):
        return (section("依赖体检") + "\n\n"
                f"  {root} 里没有 requirements.txt / pyproject.toml / package.json，"
                "不知道从哪查。")

    lines = [section("依赖体检"), "", f"  {root}", ""]

    if is_py:
        req = root / "requirements.txt"
        if not req.is_file():
            req = root / "pyproject.toml"
        lines.append(f"  依赖文件  {req.name}")
        pkgs = [ln.split("==")[0].split(">=")[0].split("[")[0].strip()
                for ln in req.read_text(encoding="utf-8").splitlines()
                if ln.strip() and not ln.strip().startswith("#")]
        pkgs = [p for p in pkgs if p and not p.startswith("-")][:80]
        lines.append(f"  声明依赖  {len(pkgs)} 个")

        # pip list 交叉核对：声明了但没装的 / 装了但没声明的
        try:
            r = subprocess.run([sys.executable, "-m", "pip", "list", "--format=freeze"],
                               capture_output=True, timeout=60,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            installed = {ln.split("==")[0].lower().replace("_", "-")
                         for ln in r.stdout.decode("utf-8", "replace").splitlines()
                         if "==" in ln}
        except Exception:  # noqa: BLE001
            installed = set()

        if installed:
            declared = {p.lower().replace("_", "-") for p in pkgs}
            missing = sorted(declared - installed)
            if missing:
                lines += ["", f"  声明了但没装（{len(missing)}）："]
                lines.append("    " + "、".join(missing[:10]))
            lines.append(f"  当前环境装了 {len(installed)} 个包")

        # 漏洞检查
        try:
            r = subprocess.run([sys.executable, "-m", "pip_audit", "--format=json"],
                               capture_output=True, timeout=90,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            import json as _json
            vulns = _json.loads(r.stdout.decode("utf-8", "replace") or "[]")
            if vulns:
                lines += ["", f"  已知漏洞 {len(vulns)} 处："]
                for v in vulns[:8]:
                    lines.append(f"    {_pad(v.get('name', '?'), 22)}{v.get('id', '')}")
            else:
                lines += ["", "  没查到已知漏洞（pip-audit 未安装时会这样）。"]
        except Exception:  # noqa: BLE001
            lines += ["", "  漏洞检查：没装 pip-audit，跳过"
                      "（要的话告诉我，我帮你装）"]

    if is_js:
        lines += ["", "  npm 项目"]
        try:
            r = subprocess.run(["npm", "audit", "--json"], cwd=str(root),
                               capture_output=True, timeout=120,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            import json as _json
            d = _json.loads(r.stdout.decode("utf-8", "replace") or "{}")
            meta = (d.get("metadata") or {}).get("vulnerabilities") or {}
            total = sum(int(v) for v in meta.values() if isinstance(v, int))
            lines.append(f"  npm audit：{total} 处问题 {meta or ''}")
        except FileNotFoundError:
            lines.append("  没装 npm，跳过。")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"  npm audit 失败：{exc}")

    lines += ["", "  要我直接升级吗？告诉我升哪些，我改配置文件给你看。"]
    return "\n".join(lines)
