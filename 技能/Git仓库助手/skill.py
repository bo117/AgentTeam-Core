"""{TITLE} —— 技能的实际执行部分。

查看 git 状态/最近提交/分支/差异，也能帮你写好规范的提交信息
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


def _repo(root: Path) -> Path | None:
    """往上找 .git。找不到返回 None。"""
    for p in [root, *root.parents]:
        if (p / ".git").exists():
            return p
    return None


def _git(repo: Path, *args: str, timeout: int = 30) -> tuple[int, str]:
    try:
        r = subprocess.run(
            ["git", *args], cwd=str(repo), capture_output=True, timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW)
    except FileNotFoundError:
        return -1, "没装 git"
    except subprocess.TimeoutExpired:
        return -1, f"git {args[0]} 超时"
    return r.returncode, (r.stdout or r.stderr).decode("utf-8", "replace")


async def run(args: dict) -> str:
    from wda.textfmt import section

    from wda.ai import get_ai
    from wda.coding.workspace import Workspace

    query = (args.get("query") or args.get("text") or "").strip()
    m = re.search(r"([A-Za-z]:[\\/][^\s，。]+)", query)
    base = Path(m.group(1).rstrip("\\/")) if m else Path(__file__).resolve().parents[2]
    repo = _repo(base)

    if repo is None:
        return (section("Git 仓库助手") + "\n\n"
                f"  {base} 不是 git 仓库（往上找也没找到 .git）。\n\n"
                "  给我一个仓库路径试试，或者先 git init。")

    # ---- 写提交信息
    if re.search(r"提交信息|commit message|写提交", query, re.I):
        rc, diff = _git(repo, "diff", "--staged")
        if rc != 0:
            rc, diff = _git(repo, "diff")
        if not diff.strip():
            rc2, st = _git(repo, "status", "--short")
            return (section("Git 仓库助手") + "\n\n"
                    f"  仓库  {repo}\n\n"
                    + (f"  待提交的改动：\n```\n{st[:1500]}\n```" if st.strip()
                       else "  没有待提交的改动。")
                    + "\n\n  改完再问我一次。")

        ai = get_ai()
        if not ai.endpoint.ready:
            return section("Git 仓库助手") + "\n\n  没配 API Key，我先给你原始 diff。"
        try:
            res = await ai.chat(
                [{"role": "system", "content":
                    "你写 git 提交信息。要求：只用一行，动词开头（fix/add/update/refactor/...），"
                    "50 字以内，说明「改了什么」不解释「为什么」。只输出这一行。"},
                 {"role": "user", "content": f"diff：\n{diff[:6000]}"}],
                temperature=0.2, max_tokens=100)
        except Exception as exc:  # noqa: BLE001
            return section("Git 仓库助手") + f"\n\n  生成失败：{exc}"
        msg = (res.text or "").strip().splitlines()[0][:72] if res.text else ""
        return (section("Git 提交信息") + "\n\n"
                f"  {msg}\n\n"
                f"  确认就说「提交 {msg}」——我不会自动提交。")

    # ---- 默认：状态概览
    lines = [section("Git 仓库助手"), "", f"  {repo}", ""]

    rc, branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if rc == 0:
        lines.append(f"  当前分支  {branch.strip()}")

    rc, st = _git(repo, "status", "--short")
    changed = [ln for ln in st.splitlines() if ln.strip()]
    lines.append(f"  改动文件  {len(changed)} 个")
    for ln in changed[:12]:
        lines.append(f"    {_pad(ln[:2], 4)}{ln[3:]}")
    if len(changed) > 12:
        lines.append(f"    …… 还有 {len(changed) - 12} 个")

    rc, log = _git(repo, "log", "--oneline", "-5")
    if rc == 0 and log.strip():
        lines += ["", "  最近提交"]
        for ln in log.strip().splitlines()[:5]:
            lines.append("    " + ln)

    rc, br = _git(repo, "branch", "--list")
    if rc == 0:
        allb = [b.strip().lstrip("* ") for b in br.splitlines() if b.strip()]
        lines += ["", f"  分支 {len(allb)} 个：" + "、".join(allb[:8])]

    lines += ["", "  要我写提交信息就说「写提交信息」；"
              "要我帮你提交会说「提交 <信息>」（会先确认）。"]
    return "\n".join(lines)
