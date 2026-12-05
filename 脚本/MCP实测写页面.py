"""端到端实测：用 Agent 的 MCP 真在电脑上建文件夹、写前端页面。

这不是单测，是**实测**——真起模型、真走 MCP 子进程、真落盘。
用户明确要求「操控它的 MCP 写一串前端页面」，那就得真做一遍给他看。

走的是**完整模式路径**（CodingMode.handle），不是直接 new 引擎：
    · 只有走这条才有询问块应答（模型中途问你「建在哪」时能接住，
      否则实测会卡在「它一直问、我不答」，比真实使用还惨）；
    · 也顺带验了工作区选择、档案注入、安全闸门这一整条链。

跑法::

    .venv/Scripts/python.exe 脚本/MCP实测写页面.py
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

#: 落点必须**在写入白名单里**（工作区/回传区/桌面/文档/下载），
#: 否则安全边界会真拦 —— 那是设计，不是 bug。
#: 桌面最合适：用户肉眼就能看到成果，不用翻目录。
TARGET = Path.home() / "Desktop" / "鹈鹕竞骑自行车"

TASK = (
    f"在 {TARGET} 做一个前端小项目，主题是「鹈鹕竞骑自行车」"
    "（网上很火的那个梗：一只鹈鹕骑着自行车在公路上飞驰）。\n"
    "要求：\n"
    "1. 必须用 MCP 工具来做文件操作：make_dir 建目录，write_file 写文件；\n"
    "2. 至少三个文件：index.html、style.css、app.js；\n"
    "3. 页面要有：标题、鹈鹕和自行车的动画（纯 CSS 或 canvas，别引外部库）、"
    "一个「加速」按钮（点了车更快）、一个计速器显示速度；\n"
    "4. 配色走专业蓝白，别搞花哨的游戏化装饰；页脚写「本网站由bo开发」；\n"
    "5. 页面里不要用 emoji，图标用线性 SVG。\n"
    "如果中途需要问我问题，最多问一次；拿到答复后直接做完，不要再问第二次。"
)

ANSWERS = (
    f"就用 {TARGET}，那是允许写的目录（桌面在写入白名单里）。"
    "如果某个路径被拒，就换一个白名单内的目录继续，不要停下来等我。"
)


async def main() -> int:
    import logging

    # >> 引擎里记了「每轮模型给了几个 tool_calls、解析出调用没、文本多长」，
    # 默认 DEBUG 级不输出。「模型没调工具」有两种完全不同的原因
    # （它不想调 / 它调了但被解析丢了），不打开这个就分不出来。
    logging.basicConfig(level=logging.DEBUG, stream=sys.stdout)
    for noisy in ("httpx", "httpcore", "asyncio", "uvicorn"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    from wda.config import get_config
    from wda.modes.base import ModeContext
    from wda.modes.coding.handler import CodingMode
    from wda.schemas import InboundMessage
    from wda.session import SessionState

    print("=" * 62)
    print("  MCP 实测：让 Agent 用自己的 MCP 建文件夹 + 写前端页面")
    print("=" * 62)

    cfg = get_config()
    print(f"\n  模型：{cfg.ai.provider} / {cfg.ai.model}")
    print(f"  思考强度：{cfg.ai.reasoning_effort or '（跟随默认）'}"
          f"　上下文窗口：{cfg.ai.context_window_override or '（按清单）'}")
    print(f"  目标目录：{TARGET}")

    thinking: list[str] = []
    tools: list[str] = []

    async def on_progress(ev: dict) -> None:
        kind = str(ev.get("kind") or "")
        if kind == "thinking":
            t = str(ev.get("text") or "").strip()
            if t:
                thinking.append(t)
        elif kind == "tool_start":
            label = str(ev.get("label") or "?")
            tools.append(label)
            print(f"    -> {label}　{ev.get('detail') or ''}")
        elif kind == "tool_end":
            print(f"    <- ok={ev.get('ok')} {ev.get('ms')}ms　"
                  f"{ev.get('summary') or ''}")

    mode = CodingMode()
    key = "mcp-selftest:local-user"
    msg = InboundMessage(channel="mcp-selftest", sender="local-user",
                         text=TASK)
    session = SessionState(key=key)
    ctx = ModeContext(msg=msg, session=session, text=TASK, on_progress=on_progress)
    result = await mode.handle(ctx)

    print("\n" + "=" * 62)
    print("  第一轮结果")
    print("=" * 62)
    print(f"  错误码：{getattr(result, 'error', '') or '（无）'}")

    if getattr(result, "pending", None) is not None:
        print("  >> 模型在提问，自动答复后续跑")
        print(f"  问题：{getattr(result.pending, 'question', '')}")
        for o in getattr(result.pending, "options", []):
            print(f"      · {getattr(o, 'text', o)}")
        msg2 = InboundMessage(channel="mcp-selftest", sender="local-user",
                              text=ANSWERS)
        session2 = getattr(result, "session", None) or session
        ctx2 = ModeContext(msg=msg2, session=session2, text=ANSWERS,
                           on_progress=on_progress)
        result = await mode.handle(ctx2)

    text = (getattr(result, "text", "") or "").strip()
    print("\n  最终回执：\n   ", text[:1500].replace("\n", "\n    "))

    print("\n" + "=" * 62)
    print(f"  磁盘核对：{TARGET}")
    print("=" * 62)
    if not TARGET.exists():
        print("  目录不存在 —— 模型没真建出来。")
        return 2
    files = sorted(p for p in TARGET.rglob("*") if p.is_file())
    if not files:
        print("  目录是空的。")
        return 2
    for p in files:
        print(f"  {p.stat().st_size:>8} B  {p.relative_to(TARGET)}")
    print(f"\n  共 {len(files)} 个文件，合计 "
          f"{sum(p.stat().st_size for p in files)/1024:.1f} KB")
    print(f"  工具事件 {len(tools)} 条；"
          f"其中 MCP 工具 {sum(1 for t in tools if 'mcp__' in t)} 条")
    if thinking:
        print(f"  实时思考 {len(thinking)} 段，共 {sum(len(t) for t in thinking)} 字")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))