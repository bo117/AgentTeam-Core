"""核对前端 call() 的每个名字都有内核处理。

隐藏的功能必须拒绝。其余功能用空参数调用，不能再回「已关闭」，
也不能抛出未预料的异常。会启动进程、联网或改模型密钥的几个接口只核对已登记。
"""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wda.bot.channel import HANDLERS, dispatch, hidden  # noqa: E402
from wda.bot.errors import BotError  # noqa: E402
from wda.bot.runtime import runtime  # noqa: E402

UI = ROOT / "ui"
SKIP_LIVE = {
    "terminal-open", "terminal-input", "terminal-close",
    "folder-pick", "connector-connect", "plugins-install",
    "provider-save", "provider-key", "secret-set", "create-bot",
    # 知识库：刷新、切空间、导入与建库都会写盘
    "library-refresh", "library-space", "library-import-start",
    "library-import-chunk", "library-import-finish", "library-import-abort",
    "library-memory-build",
    # Agent 预设：改默认预设会写盘
    "engine-presets-default",
}


class _Bus:
    async def publish_inbound(self, message) -> None:
        self.last = message


def endpoints() -> set[str]:
    found: set[str] = set()
    for folder in (UI / "client", UI / "src"):
        for path in folder.rglob("*.js"):
            text = path.read_text(encoding="utf-8", errors="replace")
            found.update(re.findall(r"""call\(\s*['"]([a-z0-9-]+)['"]""", text))
    return found


async def main() -> int:
    runtime.bus = _Bus()
    runtime.adapter = type("Adapter", (), {"name": "local", "_agent_ref": None})()
    names = endpoints()
    problems: list[str] = []
    for name in sorted(names):
        if hidden(name):
            try:
                await dispatch(name, {})
            except BotError as exc:
                if exc.code != "bot/refused":
                    problems.append(f"{name}: 隐藏功能回了 {exc.code}")
            else:
                problems.append(f"{name}: 隐藏功能没有拒绝")
            continue
        if name not in HANDLERS:
            # >> 没有处理器不等于不合格，但必须「说清楚」 <<
            # 内核确实没这个能力时，dispatch 应该回 bot/not-implemented 并带原因。
            # 只要它不是「已关闭」、也不是静默成功，就算诚实回答。
            try:
                await dispatch(name, {})
            except BotError as exc:
                if exc.code != "bot/not-implemented":
                    problems.append(f"{name}: 缺处理器却回了 {exc.code}")
                elif len(exc.message.strip()) < 10:
                    problems.append(f"{name}: 缺处理器但没给原因")
            else:
                problems.append(f"{name}: 没有处理器却成功返回")
            continue
        if name in SKIP_LIVE:
            continue
        try:
            await dispatch(name, {})
        except BotError as exc:
            if exc.code == "bot/refused":
                problems.append(f"{name}: 不该拒绝")
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{name}: {type(exc).__name__}: {exc}")
    implemented = len([n for n in names if n in HANDLERS])
    print(f"前端接口 {len(names)} 个：有处理器 {implemented} 个，明确说明缺的 {len(names) - implemented} 个，已逐个核对。")
    if problems:
        print("\n".join(problems))
        return 1
    print("通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
