"""诊断：模型到底有没有收到 MCP 工具、收到后为什么不用。

背景：端到端实测里模型连一次工具都没调（0 工具事件），
而更早那次是真调了 `mcp__自检__make_dir` 的。同样的任务、同样的引擎，
一次调一次不调 —— 差别可能在意提示词块、有没有在 tools 里、
或者模型那边就是随机。

这个脚本把链路拆开单测，每一段都打印事实（不打「成功」这种含糊话）：
    1. MCP manager 里到底有哪些 server / 工具
    2. 引擎的 _tools_spec() 里到底带没带 mcp__ 工具
    3. 提示词块（_mcp_prompt_block）到底长什么样、有没有进 system
    4. 真发一次请求，看模型返回的是 tool_calls 还是纯文本

跑法::

    .venv/Scripts/python.exe 脚本/MCP模型诊断.py
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wda.config import get_config  # noqa: E402

TARGET = Path.home() / "Desktop" / "鹈鹕竞骑自行车"

QUESTION = (
    f"用 MCP 工具在 {TARGET} 建一个目录，然后写一个 index.html。"
    "只做这两件事，做完就调 done。"
)


async def main() -> int:
    from wda.ai.client import AIClient
    from wda.coding.engine import CodingEngine, _mcp_written_paths
    from wda.coding.workspace import Workspace
    from wda.mcp import get_manager

    cfg = get_config()
    print("=" * 66)
    print(f"  模型：{cfg.ai.provider} / {cfg.ai.model}")
    print("=" * 66)

    # ---- 1. MCP manager 里有什么
    print("\n[1] MCP manager")
    mgr = get_manager()
    servers = getattr(mgr, "servers", None)
    if isinstance(servers, dict):
        for name, sv in servers.items():
            n = len(getattr(sv, "tools", []) or [])
            print(f"    server {name!r}：{n} 个工具")
    else:
        print(f"    servers 属性类型：{type(servers).__name__}")

    # ---- 2. 引擎眼里的工具清单
    print("\n[2] 引擎 _tools_spec()")
    eng = CodingEngine(ROOT, ai=None)
    await eng._load_mcp_tools()
    spec = eng._tools_spec()
    names = [t.get("function", {}).get("name", "") for t in spec]
    mcp_names = [n for n in names if n.startswith("mcp__")]
    print(f"    工具总数 {len(names)}，其中 mcp__ {len(mcp_names)} 个")
    for n in mcp_names:
        print(f"      {n}")

    # ---- 3. 提示词块
    print("\n[3] 提示词块 _mcp_prompt_block()")
    block = eng._mcp_prompt_block()
    print(f"    长度 {len(block)}")
    print("    ---- 前 900 字 ----")
    print("    " + block[:900].replace("\n", "\n    "))

    # ---- 4. 真发一次请求，看模型回什么
    print("\n[4] 真发一次请求")
    from wda.coding import prompts
    from wda.coding.engine import TOOL_SPEC

    system = prompts.build_system(
        repo_map="（空）", tool_spec=TOOL_SPEC, extra="",
        profile="", ask_text="", mcp_spec=block,
    )
    print(f"    system 长度 {len(system)}，含 mcp__ 提及 {system.count('mcp__')} 次")

    ai = AIClient()
    try:
        reply = await ai.chat(
            [{"role": "system", "content": system},
             {"role": "user", "content": QUESTION}],
            temperature=0.15, max_tokens=2048, tools=spec or None,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"    模型调用失败：{exc}")
        return 2

    tcs = getattr(reply, "tool_calls", None) or []
    print(f"    tool_calls {len(tcs)} 个")
    for tc in tcs:
        print(f"      {tc.get('name')} args={tc.get('args')}")
    text = (reply.text or "").strip()
    print(f"    文本 {len(text)} 字：{text[:400]}")
    if tcs:
        for tc in tcs:
            paths = _mcp_written_paths(
                type("C", (), {"tool": tc.get("name", ""),
                               "args": tc.get("args", {})})(), "")
            print(f"    会记为产出：{paths}")

    print("\n" + "=" * 66)
    if not tcs:
        print("  结论：模型没给 tool_calls —— 问题在模型侧或提示词侧，")
        print("        不在引擎的判定逻辑（判定逻辑已按 MCP 产出修好并有自测）。")
    else:
        print("  结论：模型给了 tool_calls，引擎侧能接住。")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
