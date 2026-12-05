"""轻量实测：让模型用 MCP 在电脑上建一个文档。**最多 3 次模型调用**。

和 脚本/MCP实测写页面.py 的区别只有一个但很关键：那个走完整 coding
引擎，一跑就是 20+ 次模型调用（46 个工具 schema + 14K system 每次都是
输入）—— 商汤端点 rpm/tpm 限速，那种跑法是把配额点着烧。

这个脚本按限速环境设计：
  · system 只有几百字（手写最小版，不用 14K 的 TOOL_SPEC）；
  · tools 只给 2 个 MCP 工具（write_file / make_dir），不给 46 个；
  · 循环硬上限 3 轮：第 1 轮它调 write_file，执行后回传，
    第 2 轮它调 done，结束。第 3 轮还不干就放弃，绝不恋战。

任务：在 文档/MCP实操/ 下建一个 markdown 小记（内容模型自己写）。

跑法::

    .venv/Scripts/python.exe 脚本/MCP轻量建文档.py
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TARGET = Path.home() / "Documents" / "MCP实操" / "MCP创建的小记.md"
MAX_ROUNDS = 3   # >> 限速环境硬预算：调模型不许超过这个数 <<

ALLOWED = {"mcp__自检__write_file", "mcp__自检__make_dir"}

SYSTEM = (
    "你在通过 MCP 工具操作用户的电脑。**每次只调用一个工具**，"
    "等结果回来再调下一个。可用工具：\n"
    "- mcp__自检__make_dir：建目录，参数 {\"path\": \"绝对路径\"}\n"
    "- mcp__自检__write_file：写文本文件（父目录会自动建，不必先 make_dir），"
    "参数 {\"path\": \"绝对路径\", \"content\": \"文件内容\"}\n"
    "- done：做完后调用，参数 {\"summary\": \"一句话\"}；"
    "**没实际调用过写工具之前不许调 done**。\n"
    "不要闲聊，直接用工具。"
)

TASK = (
    f"调用一次 mcp__自检__write_file 创建文件 {TARGET}，"
    "content 是一份 markdown 小记：标题「MCP 实操记录」、日期 2026-10-17、"
    "三五条要点写你如何被调用、用 write_file 把这个文件建出来。"
    "写完调 done。"
)


async def main() -> int:
    from wda.ai.client import AIClient
    from wda.coding.tools import parse_tool_call
    from wda.mcp import get_manager

    print(f"目标：{TARGET}\n预算：最多 {MAX_ROUNDS} 次数据纠错\n")

    ai = AIClient()
    mgr = get_manager()

    # 只挑那两个工具的 schema —— 46 个全塞进去一轮就是几千 token 输入
    from wda.coding.engine import CodingEngine
    probe = CodingEngine(ROOT, ai=None)
    await probe._load_mcp_tools()
    spec = [t.to_schema() for t in probe._mcp_tools
            if getattr(t, "name", "") in ALLOWED]
    done_spec = {"type": "function", "function": {
        "name": "done", "description": "任务完成",
        "parameters": {"type": "object",
                       "properties": {"summary": {"type": "string"}}}}}
    spec.append(done_spec)

    msgs: list[dict] = [{"role": "user", "content": TASK}]
    used = 0
    written = False   # 真写过/建过才算干过活（引擎同款底线，最小版）
    for _ in range(MAX_ROUNDS):
        used += 1
        reply = await ai.chat([{"role": "system", "content": SYSTEM}, *msgs],
                              temperature=0.2, max_tokens=1500, tools=spec)
        tcs = getattr(reply, "tool_calls", None) or []
        tc = tcs[0] if tcs else None
        call = None
        if tc is None:
            call = parse_tool_call((reply.text or "").strip())
        name = (tc or {}).get("name") or (call.tool if call else None)
        args = (tc or {}).get("args") or (call.args if call else {}) or {}

        if name is None:
            msgs.append({"role": "user", "content": "用工具，别说话。"})
            continue
        if name == "done":
            if not written:
                # 实测第一轮它就空调 done —— 底线不能省
                msgs.append({"role": "user", "content":
                             "你还没调用任何写文件的工具，不许 done。现在调用。"})
                continue
            print(f"[{used}/{MAX_ROUNDS}] done: {args.get('summary', '')}")
            break
        if name not in ALLOWED:
            msgs.append({"role": "user", "content": f"「{name}」不在允许列表，"
                         "只能用 write_file / make_dir / done。"})
            continue
        ok, text = await mgr.call(name, args)
        p = str(args.get("path", ""))
        print(f"[{used}/{MAX_ROUNDS}] {name} -> {'ok' if ok else '失败'}  {p}")
        if ok and name == "mcp__自检__write_file":
            written = True
        msgs.append({"role": "user", "content": f"[{name} 结果] {text[:300]}"})

    print(f"\n磁盘核对：", end="")
    if TARGET.exists():
        print(f"存在，{TARGET.stat().st_size} B")
        body = TARGET.read_text(encoding="utf-8", errors="replace")
        print("-" * 50)
        print(body[:600])
        print("-" * 50)
        print(f"模型调用 {used} 次。")
        return 0
    print("不存在 —— 没建成。")
    return 2


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
