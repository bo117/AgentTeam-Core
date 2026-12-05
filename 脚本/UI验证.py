# -*- coding: utf-8 -*-
"""用系统 Edge 的 headless 模式真跑 index.html，抓 JS 报错。

为什么不用 MCP 浏览器：它的 Chromium 跑在隔离的网络栈里，
连不上宿主机的 127.0.0.1（ERR_CONNECTION_REFUSED）。Edge 是本机进程，没这问题。

用法：先起后端，再跑这个。
    .venv/Scripts/python.exe 启动.py&              # 另一个窗口
    .venv/Scripts/python.exe 脚本/UI验证.py
"""
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
]
URL = "http://127.0.0.1:8848/"
PROBE = r"D:\Agent\mcp-runtime\output\_probe.html"


def find_browser() -> str | None:
    for p in EDGE_CANDIDATES:
        if Path(p).is_file():
            return p
    return None


def run(url: str, *, dump_dom: bool, timeout: int = 90) -> subprocess.CompletedProcess:
    """跑一次 headless。dump_dom=True 时把 DOM 存到 PROBE。"""
    edge = find_browser()
    if edge is None:
        raise RuntimeError("没找到 Edge / Chrome")
    prof = tempfile.mkdtemp(prefix="uiverify_")
    cmd = [edge, "--headless=new", "--disable-gpu", "--hide-scrollbars",
           "--no-first-run", "--no-sandbox",
           f"--user-data-dir={prof}",
           "--window-size=1600,900",
           "--virtual-time-budget=9000",
           "--enable-logging=stderr", "--v=0",
           url]
    if dump_dom:
        cmd.append("--dump-dom")
    return subprocess.run(cmd, capture_output=True, timeout=timeout)


def main() -> int:
    if find_browser() is None:
        print("没找到 Edge / Chrome，跳过")
        return 1

    print("=" * 62)
    print("  UI 验证（真跑 JS）")
    print("=" * 62)

    # 1) 抓 DOM：JS 跑完之后的真实 DOM
    r = run(URL, dump_dom=True)
    dom = r.stdout.decode("utf-8", "replace")
    Path(PROBE).write_text(dom, encoding="utf-8")
    print(f"  DOM {len(dom)} 字符 -> {PROBE}")

    # 2) stderr 里的 JS 报错（--enable-logging 会把 console.error 打出来）
    err = r.stderr.decode("utf-8", "replace")
    js_errs = [ln for ln in err.splitlines()
               if any(k in ln for k in ("ERROR", "Uncaught", "SEVERE"))
               and "GPU" not in ln and "gpu" not in ln
               and "Voice" not in ln and "Registration" not in ln]
    print("")
    print("  JS / 页面报错：")
    if js_errs:
        for ln in js_errs[:12]:
            print("    " + ln[:160])
    else:
        print("    （没有）")

    # 3) DOM 里判断页面到底渲染出什么了
    print("")
    print("  DOM 关键标记：")
    checks = {
        "导航容器 nav": 'id="nav"',
        "对话区 v-chat": 'id="v-chat"',
        "页面区 v-page": 'id="v-page"',
        "抽屉 d-body": 'id="d-body"',
        "已渲染的导航行": 'class="nv"',
        "技能卡片": "sk-card",
        "MCP 相关": "mcp",
    }
    for label, needle in checks.items():
        hit = needle in dom
        print(f"    {'有' if hit else '无'}  {label}")

    # 4) 截图
    shot = r"D:\Agent\mcp-runtime\output\ui-verify.png"
    Path(shot).unlink(missing_ok=True)
    r2 = run(URL, dump_dom=False, timeout=120)
    # headless 截图要单独跑一次
    edge = find_browser()
    prof = tempfile.mkdtemp(prefix="uishot_")
    subprocess.run([edge, "--headless=new", "--disable-gpu", "--hide-scrollbars",
                    "--no-first-run", f"--user-data-dir={prof}",
                    "--window-size=1600,900", "--virtual-time-budget=9000",
                    f"--screenshot={shot}", URL],
                   capture_output=True, timeout=120)
    if Path(shot).is_file():
        print(f"\n  截图 {Path(shot).stat().st_size // 1024} KB -> {shot}")
    else:
        print("\n  截图没生成")
    return 0


if __name__ == "__main__":
    sys.exit(main())