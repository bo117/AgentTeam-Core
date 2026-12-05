"""用真 Edge（无头）打开合并后的界面，记录报错、失败请求和首屏截图。

这不是「看一眼长得对不对」，是查三件事：
  1. 首屏能不能挂载（白屏 = 前端根本起不来）
  2. 有没有 JS 报错（控制台 text 为空但 layout 塌了，通常在这里）
  3. 有没有接口 4xx/5xx（界面调了、后端没接住）

用法：
    python 脚本/界面冒烟.py                      # 打本机 8848
    python 脚本/界面冒烟.py --base http://127.0.0.1:8848 --keep
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "outputs"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8848")
    ap.add_argument("--wait", type=float, default=6.0, help="首屏等待秒数")
    ap.add_argument("--headless", action="store_true", default=True)
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    OUT.mkdir(parents=True, exist_ok=True)
    console: list[str] = []
    pageerrors: list[str] = []
    failed: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="msedge", headless=args.headless, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="zh-CN")
        page.on("console", lambda m: console.append(f"{m.type}: {m.text}") if m.type in {"error", "warning"} else None)
        page.on("pageerror", lambda e: pageerrors.append(str(e)))
        page.on("response", lambda r: failed.append(f"{r.status} {r.request.method} {r.url}") if r.status >= 400 else None)

        page.goto(args.base + "/", wait_until="domcontentloaded", timeout=45000)
        time.sleep(args.wait)

        title = page.title()
        body_len = page.evaluate("document.body.innerText.trim().length")
        text = page.evaluate("document.body.innerText.trim().slice(0, 800)")
        shot = OUT / "合并后首屏.png"
        page.screenshot(path=str(shot), full_page=False)

        # 侧栏按钮点名点一遍（点不到不算失败，只记录）
        clicked: list[str] = []
        for label in ("聊天室", "技能", "插件", "设置", "工作流", "连接器"):
            try:
                locator = page.get_by_text(label, exact=True).first
                if locator.count() and locator.is_visible():
                    locator.click(timeout=2500)
                    clicked.append(label)
                    time.sleep(1.2)
            except Exception as exc:  # noqa: BLE001 - 点不到只记录
                clicked.append(f"{label}(未点开: {type(exc).__name__})")
        page.screenshot(path=str(OUT / "合并后点完侧栏.png"), full_page=False)
        browser.close()

    report = {
        "url": args.base + "/",
        "title": title,
        "body_text_len": body_len,
        "console": console[:40],
        "pageerrors": pageerrors[:20],
        "failed_requests": failed[:40],
        "clicked": clicked,
        "screenshots": [str(shot), str(OUT / "合并后点完侧栏.png")],
    }
    (OUT / "界面冒烟结果.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"标题: {title}")
    print(f"正文长度: {body_len}")
    print(f"JS 报错: {len(pageerrors)}  控制台错误/警告: {len(console)}  失败请求: {len(failed)}")
    for item in pageerrors[:6]:
        print("  页面异常:", item[:160])
    for item in console[:6]:
        print("  控制台:", item[:160])
    for item in failed[:8]:
        print("  请求失败:", item[:160])
    print("点到:", "、".join(clicked) or "（无）")
    print(f"截图: {shot}")
    return 0 if (body_len > 50 and not pageerrors) else 1


if __name__ == "__main__":
    raise SystemExit(main())
