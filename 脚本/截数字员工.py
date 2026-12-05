"""截数字员工视图 —— 点了侧栏那一项之后的真实样子

## 为什么要单独一个脚本

普通 `--screenshot` 只能拍首屏。数字员工是点了才渲染的视图，
不点永远是"对话"那一屏。

用 CDP：连上去 -> 点侧栏「数字员工」-> 等渲染 -> 截图。
"""

from __future__ import annotations

import base64
import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
URL = "http://127.0.0.1:8848/"
OUT = Path(r"D:\Agent\wechat-desktop-agent\文档\数字员工.png")


class CDP:
    def __init__(self, ws_url: str) -> None:
        import websockets.sync.client as wsc
        self._ws = wsc.connect(ws_url, proxy=None, max_size=64 * 1024 * 1024)
        self._n = 0

    def 发(self, 方法: str, 参数: dict | None = None) -> dict:
        self._n += 1
        帧 = {"id": self._n, "method": 方法}
        if 参数:
            帧["params"] = 参数
        self._ws.send(json.dumps(帧))
        截止 = time.time() + 20
        while time.time() < 截止:
            r = json.loads(self._ws.recv(timeout=20))
            if r.get("id") == self._n:
                return r
        return {}

    def 求值(self, 表达式: str) -> str:
        r = self.发("Runtime.evaluate", {
            "expression": 表达式, "returnByValue": True, "awaitPromise": True})
        结果 = r.get("result", {}).get("result", {})
        return str(结果.get("value", ""))

    def 关(self) -> None:
        try:
            self._ws.close()
        except Exception:  # noqa: BLE001
            pass


def main() -> int:
    prof = (r"C:\Users\Administrator\AppData\Local\Temp\stf_"
            + str(int(time.time() * 1000) % 100000))
    port = 9850 + int(time.time() * 10) % 80
    proc = subprocess.Popen(
        [EDGE, "--headless=new", "--disable-gpu", "--no-sandbox",
         "--no-first-run", "--hide-scrollbars",
         f"--remote-debugging-port={port}",
         f"--user-data-dir={prof}", "--window-size=1600,1000", URL],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    c = None
    try:
        ws = None
        for _ in range(40):
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/json", timeout=2) as r:
                    for tab in json.loads(r.read()):
                        if tab.get("type") == "page" and "8848" in (
                                tab.get("url") or ""):
                            ws = tab["webSocketDebuggerUrl"]
                            break
                if ws:
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.5)
        if not ws:
            print("连不上页面")
            return 1
        c = CDP(ws)
        time.sleep(9)

        # >> 先看侧栏到底渲染出什么 <<
        # 上一版直接找「数字员工」那一行返回 0 —— 可能是还没渲染完，
        # 也可能是类名不对。先把它全部打出来，别猜。
        行 = c.求值(
            "JSON.stringify(Array.from("
            "document.querySelectorAll('.sb-panelrow, .navrow'))"
            ".map(e => (e.textContent||'').trim().slice(0,12)))")
        print("侧栏行:", 行)
        点 = c.求值(
            "(function(){"
            "var rows = Array.from(document.querySelectorAll('.sb-panelrow, .navrow'));"
            "var t = rows.find(function(e){return (e.textContent||'').indexOf('数字员工')>=0});"
            "if (!t) return 'not-found';"
            "t.click(); return 'clicked'})()")
        print("点击结果:", 点)

        time.sleep(1.5)
        检查 = c.求值(
            "(function(){"
            "var p = document.getElementById('v-page');"
            "var n = p ? p.querySelectorAll('.stf-card').length : -1;"
            "var t = p ? (p.querySelector('h1')||{}).textContent : '';"
            "return JSON.stringify({cards: n, title: t})})()")
        print("视图状态:", 检查)
        # >> 打印 ST 里到底有什么 <<
        # 卡片上一个数字都没出来，说明 取数() 全返回 null。
        # 要么 sum 是空的，要么正则没匹配。
        # **别猜，把原始值打出来。**
        print("catalog:", c.求值(
            "JSON.stringify((typeof ST !== 'undefined' && ST.catalog) "
            "? ST.catalog : 'no-ST')"))

        r = c.发("Page.captureScreenshot", {"format": "png"})
        data = r.get("result", {}).get("data")
        if data:
            OUT.parent.mkdir(parents=True, exist_ok=True)
            OUT.write_bytes(base64.b64decode(data))
            print("截图:", OUT, OUT.stat().st_size // 1024, "KB")
            return 0
        print("截图失败")
        return 1
    finally:
        if c is not None:
            c.关()
        proc.terminate()


if __name__ == "__main__":
    sys.exit(main())
