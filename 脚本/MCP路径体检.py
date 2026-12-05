# -*- coding: utf-8 -*-
"""MCP 路径体检：换目录、换机器之后 MCP 还能不能起来。

## 为什么单独一个体检

2026-11-18 用户原话：「我换了个什么路径啊，他就直接搞不了了」。
当时配置里是这样的：

    command: C:/Users/Administrator/.workbuddy/binaries/node/versions/22.22.2-6/npx.cmd
    args: [-y, '@modelcontextprotocol/server-filesystem', 'D:/Agent']
    env:  PLAYWRIGHT_BROWSERS_PATH: D:/Agent/mcp-runtime/browsers

三处都写死了本机路径：升级 Node（版本号变了）、把项目挪个盘、
拷给别人 —— 任一条都会让 server 起不来，而报错是
「Connection closed」，看起来像网络问题。

所以这份体检只盯一件事：**配置是否还依赖本机的某个具体路径**。

    .venv/Scripts/python.exe 脚本/MCP路径体检.py [--probe]

``--probe`` 会真的拉起每个启用的 server（慢，npx 冷启动十几秒）。
"""
from __future__ import annotations

import io
import os
import re
import sys
import tempfile
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import wda.mcp as mcp  # noqa: E402
from wda.config import get_config  # noqa: E402

PASS = 0
FAIL = 0
FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  通过  {name}")
    else:
        FAIL += 1
        FAILED.append(name)
        print(f"  失败  {name}" + (f" —— {detail}" if detail else ""))


#: 形如 D:/... 、D:\... 、/usr/... 的绝对路径
_ABS = re.compile(r"^(?:[A-Za-z]:[\\/]|/)")


def _raw_strings(raw: dict) -> list[tuple[str, str]]:
    """把一个 server 配置里所有「可能被当路径用」的字符串摊平。"""
    out: list[tuple[str, str]] = []
    for key in ("command", "cwd", "output_dir", "url"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            out.append((key, value.strip()))
    for arg in raw.get("args") or []:
        if isinstance(arg, str) and arg.strip():
            out.append(("args", arg.strip()))
    for key, value in (raw.get("env") or {}).items():
        if isinstance(value, str) and value.strip():
            out.append((f"env.{key}", value.strip()))
    return out


def _is_local_absolute(value: str) -> bool:
    """是绝对路径，且没有用占位符 —— 这就是换机器会废的写法。"""
    if "${" in value or "%ROOT%" in value.upper():
        return False
    return bool(_ABS.match(value))


def main() -> int:
    print("=" * 66)
    print("  MCP 路径体检（换目录/换机器后还能不能起来）")
    print("=" * 66)

    cfg = get_config()
    servers = dict(cfg.mcp.servers or {})
    print(f"\n配置里共 {len(servers)} 个 server，"
          f"启用 {sum(1 for v in servers.values() if v.get('enabled', True))} 个")

    # ---- 1. 不许出现本机绝对路径
    print("\n[1] 配置里不能有本机绝对路径")
    offenders: list[str] = []
    for name, raw in servers.items():
        for field, value in _raw_strings(raw):
            if _is_local_absolute(value):
                offenders.append(f"{name}.{field} = {value}")
    check("没有写死的盘符/绝对路径", not offenders,
          "；".join(offenders[:6]) + ("（还有更多）" if len(offenders) > 6 else ""))
    if offenders:
        print("        改法：换成 ${ROOT} / ${MCP_DIR} / ${HOME}，"
              "command 直接写 npx 或 uvx")

    # ---- 2. 每个启用的 server 命令都真的能执行
    print("\n[2] 启用的 server，命令必须真的存在")
    for name, raw in servers.items():
        if not raw.get("enabled", True):
            print(f"  跳过  {name}（已关闭）")
            continue
        resolved = mcp.MCPServerConfig.from_dict(name, raw)
        command = resolved.command
        if not command:
            check(f"{name} 有命令", False, "command 是空的")
            continue
        if os.path.isabs(command):
            check(f"{name} 命令存在", Path(command).is_file(), command)
        else:
            found = mcp.find_launcher(Path(command).name) or (
                __import__("shutil").which(command)
            )
            check(f"{name} 命令可解析", bool(found), command)

    # ---- 3. 换一个项目根，路径必须跟着走
    print("\n[3] 模拟「把项目挪到别处」")
    fake = Path(tempfile.mkdtemp(prefix="mcp-move-"))
    real_root, real_runtime = mcp.ROOT_DIR, mcp.RUNTIME_DIR
    try:
        mcp.ROOT_DIR = fake
        mcp.RUNTIME_DIR = fake / "数据" / "mcp-runtime"
        moved_root = mcp.expand_placeholders("${ROOT}/a.txt")
        moved_dir = mcp.expand_placeholders("${MCP_DIR}/b")
        # 按路径语义比对，不按字面量：占位符后面接的是正斜杠，
        # 展开后会是 `...\目录/a.txt` 这种混合分隔符，Windows 上完全合法。
        # 直接比字符串会假红 —— 而假红会掩盖真的没跟随。
        check("${ROOT} 跟着项目根走",
              Path(moved_root) == fake / "a.txt", moved_root)
        check("${MCP_DIR} 跟着项目根走",
              Path(moved_dir) == fake / "数据" / "mcp-runtime" / "b", moved_dir)
        moved_cfg = mcp.MCPServerConfig.from_dict("文件", {
            "command": "npx",
            "args": ["-y", "@modelcontextprotocol/server-filesystem", "${ROOT}"],
        })
        check("文件 server 的允许目录跟着项目走",
              moved_cfg.args[-1] == str(fake), moved_cfg.args[-1])
    finally:
        mcp.ROOT_DIR, mcp.RUNTIME_DIR = real_root, real_runtime

    # ---- 4. npx / uvx 能定位（换 Node 版本也不该影响）
    print("\n[4] 启动器探测")
    check("找得到 npx", bool(mcp.find_launcher("npx")))
    check("找得到 uvx（没装只是这个可选项用不了）",
          bool(mcp.find_launcher("uvx")),
          "没装 uv：取网页/读仓库这两个可选项起不来，其余不受影响")

    # ---- 5. 可选：真拉起
    if "--probe" in sys.argv:
        print("\n[5] 真拉起（可能十几秒）")
        import asyncio

        async def probe() -> None:
            manager = mcp.MCPManager(cfg.mcp)
            try:
                results = await manager.probe_all(timeout=60)
                for r in results:
                    if not r.ok and r.error_kind != "disabled":
                        check(f"{r.server} 真握手", False, r.detail[:160])
                    else:
                        print(f"  跳过/通过  {r.server}：{r.detail[:80]}")
            finally:
                await manager.close()

        try:
            asyncio.run(probe())
        except Exception as exc:  # noqa: BLE001
            check("真拉起不抛异常", False, f"{type(exc).__name__}: {exc}")

    print("\n" + "=" * 66)
    total = PASS + FAIL
    print(f"结果：通过 {PASS} / {total}，失败 {FAIL}")
    if FAILED:
        print("失败项：" + "、".join(FAILED))
    print("=" * 66)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
