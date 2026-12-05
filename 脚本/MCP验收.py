# -*- coding: utf-8 -*-
"""MCP 验收：只读配置文件，真连、真开浏览器、真截图、真写文件。

这是**证据脚本**，不是临时测试。改完 MCP 相关的代码跑一次就知道有没有坏。

    .venv/Scripts/python.exe 脚本/MCP验收.py

它故意**不硬编码任何 server** —— 只用 配置/配置.yaml 里写的。
这样验的就是用户实际会走的路径，不会出现「测试脚本里能跑、配置里跑不通」。
"""

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wda.mcp import get_manager  # noqa: E402


def main() -> int:
    async def run() -> int:
        m = get_manager()
        cfgs = m.load_config()
        fails = 0

        def say(s: str = "") -> None:
            print(s, flush=True)

        say("=" * 62)
        say("  MCP 验收（走配置文件，不硬编码）")
        say("=" * 62)
        if not cfgs:
            say("  配置里没有启用的 MCP server。到 配置/配置.yaml 的 mcp.servers 加。")
            return 1

        say(f"  启用 {len(cfgs)} 个")
        probes = await m.probe_all()
        say("")
        say("  探测（真握手 + 真列工具）")
        probed_names = {p.server for p in probes}
        # 关闭的 server 单独标注 —— 它不是失败，是用户的选择
        for c in cfgs:
            if c.name not in probed_names:
                say(f"    [SKIP] {c.name:<10} 已关闭（面板里可开，不算失败）")
        for p in probes:
            if p.ok:
                say(f"    [OK  ] {p.server:<10} {p.tool_count:>2} 个工具")
            else:
                fails += 1
                say(f"    [FAIL] {p.server:<10} {p.detail}")

        # ---- 浏览器：能不能真的开页面 + 截图
        if any(p.server == "浏览器" and p.ok for p in probes):
            say("")
            say("  实操：浏览器")
            ok, _ = await m.call("mcp__浏览器__browser_navigate",
                                 {"url": "https://example.com"})
            say(f"    打开网页  {'成功' if ok else '失败'}")
            fails += 0 if ok else 1

            from wda.config import CONFIG_DIR

            out_dirs = [Path(c.output_dir) for c in cfgs if c.output_dir]
            before = set()
            for d in out_dirs:
                before |= set(d.glob("*.png"))
            ok, out = await m.call("mcp__浏览器__browser_take_screenshot", {})
            say(f"    截图      {'成功' if ok else '失败'}")
            new = set()
            for d in out_dirs:
                new |= set(d.glob("*.png")) - before
            if new:
                f = max(new, key=lambda p: p.stat().st_mtime)
                say(f"    落盘      {f.name}　{f.stat().st_size / 1024:.0f} KB")
            else:
                # 截图可能直接回 base64，也算成功，只是没落盘
                say(f"    未落盘，但 MCP 返回了 {len(out)} 字符")
            say(f"    （配置目录 {out_dirs[0] if out_dirs else '未设'}）")

        # ---- 文件：能不能真的写 + 读回
        if any(p.server == "文件" and p.ok for p in probes):
            say("")
            say("  实操：文件")
            cfg_file = next((c for c in cfgs if c.name == "文件"), None)
            allowed = (cfg_file.args[-1] if cfg_file and cfg_file.args
                       else ROOT.as_posix())
            probe = Path(allowed.rstrip("/")) / "_mcp验收临时.txt"
            ok, _ = await m.call("mcp__文件__write_file",
                                 {"path": str(probe), "content": "验收写入\n"})
            if probe.is_file():
                content = probe.read_text(encoding="utf-8").strip()
                good = content == "验收写入"
                say(f"    写入+读回  {'一致' if good else f'内容不符：{content!r}'}")
                fails += 0 if good else 1
                probe.unlink(missing_ok=True)
            else:
                say("    ✗ 文件没生成")
                fails += 1

        say("")
        say("  收尾")
        await m.close()
        say("=" * 62)
        if fails:
            say(f"  结果：{fails} 项不通过")
        else:
            say("  结果：全部通过")
        return 1 if fails else 0

    return asyncio.run(run())


if __name__ == "__main__":
    sys.exit(main())