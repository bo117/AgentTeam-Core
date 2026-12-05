# -*- coding: utf-8 -*-
"""按钮体检 —— 在真浏览器里找出「看得见、点不动」的控件。

为什么需要它
------------
`界面交互验证.py` 只覆盖侧栏 / 建档 / 数字员工三块，其余面板的按钮
从来没有被真点过。改版后最常见的事故不是页面白屏，而是按钮还在、
`onclick` 丢了 —— 看起来正常，点下去什么也不发生。

怎么判「点不动」
----------------
不用猜 `onclick` 有没有赋值（很多控件是 addEventListener 或事件委托），
而是通过 CDP 的 `DOMDebugger.getEventListeners` 直接问浏览器：
**这个元素身上到底挂了几个监听器。** 零个才算可疑。

用法
----
先启动服务（8848），再跑：
    .venv/Scripts/python.exe 脚本/按钮体检.py
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
URL = "http://127.0.0.1:8848/"
ROOT = Path(__file__).resolve().parents[1]

#: 会改变数据或退出程序的文字，不点。体检只查监听器，不执行它们。
DANGEROUS = ("删除", "清空", "卸载", "取消", "关闭", "退出", "重置", "断开",
             "重启", "立即执行", "放弃", "永久")


class CDP:
    """最小 CDP 客户端：能发任意命令，也能取 objectId。"""

    def __init__(self, ws_url: str) -> None:
        import websockets.sync.client as wsc

        self._ws = wsc.connect(ws_url, proxy=None, max_size=64 * 1024 * 1024)
        self._n = 0

    def 命令(self, method: str, params: dict | None = None) -> dict:
        self._n += 1
        mid = self._n
        self._ws.send(json.dumps({"id": mid, "method": method,
                                  "params": params or {}}))
        while True:
            frame = json.loads(self._ws.recv(timeout=20))
            if frame.get("id") == mid:
                if "error" in frame:
                    raise RuntimeError(f"{method}: {frame['error']}")
                return frame.get("result", {})

    def 值(self, expression: str):
        r = self.命令("Runtime.evaluate", {
            "expression": expression, "returnByValue": True,
            "awaitPromise": True,
        })
        return r.get("result", {}).get("value")

    def 对象(self, expression: str) -> str:
        r = self.命令("Runtime.evaluate", {
            "expression": expression, "returnByValue": False,
        })
        return str(r.get("result", {}).get("objectId") or "")

    def 监听器数(self, object_id: str) -> int:
        if not object_id:
            return 0
        r = self.命令("DOMDebugger.getEventListeners", {"objectId": object_id})
        return len(r.get("listeners") or [])

    def 关(self) -> None:
        try:
            self._ws.close()
        except Exception:  # noqa: BLE001
            pass


def 等页面(c: CDP, seconds: float = 15.0) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        ok = c.值("document.readyState === 'complete' && document.body"
                  " && document.body.children.length > 0")
        if ok:
            return True
        time.sleep(0.4)
    try:
        print("  · 页面状态：", c.值(
            "document.readyState + ' | ' + location.href + ' | ' + "
            "((document.body && document.body.innerText) || '').slice(0, 120)"))
    except Exception:  # noqa: BLE001
        pass
    return False


#: 用**真点文字**导航，而不是调页面里的函数。
#: 前端脚本整体在闭包里，`switchView` 不是全局的 —— 从 CDP 直接调会
#: 「is not defined」，然后每个视图都静默停留在首屏，报告显示全绿。
#: 点侧栏是用户真实路径，也能顺带验证入口本身有没有反应。
SCENES: list[str] = [
    "技能市场", "数字员工", "工具", "MCP 接入", "资料库",
    "定时任务", "档案", "设置", "插件", "工具清单",
    "技能", "微信接入", "用量", "隐私", "首屏",
]

CLICK_JS = r"""
(() => {
  const want = %s;
  const all = Array.from(document.querySelectorAll('.sb-panelrow, .sb-row, .navrow, .prow, button, .mk-fitem, .mk-cat'));
  const vis = all.filter(e => {
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && (e.innerText || '').trim();
  });
  if (want === '首屏') {
    const b = document.getElementById('brand-home');
    if (b) { b.click(); return 'brand'; }
  }
  // 精确等于优先，其次以它开头；取文字最短的那个，避免点到容器
  const exact = vis.filter(e => (e.innerText || '').trim() === want);
  const starts = vis.filter(e => (e.innerText || '').trim().startsWith(want));
  const pool = exact.length ? exact : starts;
  if (!pool.length) return '';
  pool.sort((a, b) => (a.innerText || '').length - (b.innerText || '').length);
  pool[0].click();
  return (pool[0].innerText || '').trim().slice(0, 20);
})()
"""

AUDIT_JS = r"""
(() => {
  const sel = 'button, [role="button"], .sb-panelrow, .sb-row, .navrow, .mk-cat, .mk-fitem, .prow, .sk-fchip';
  const out = [];
  let i = 0;
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    if (r.width <= 0 || r.height <= 0 || st.visibility === 'hidden' || st.display === 'none') continue;
    if (el.disabled) continue;
    // 容器行（插件列表/任务列表）本身不需要监听：真正的开关在行内。
    // 不排除的话，32 个纯展示行会把报告刷满，真正的死按钮被淹掉。
    if (el.classList.contains('prow') || el.classList.contains('sb-row')) {
      if (el.querySelector('button, input, select, [role="button"]')) continue;
    }
    el.setAttribute('data-audit-i', String(i));
    out.push({
      i: i,
      tag: el.tagName,
      id: el.id || '',
      cls: String(el.className || '').slice(0, 80),
      text: (el.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 24),
    });
    i += 1;
  }
  return out;
})()
"""


def 体检当前页(c: CDP) -> tuple[int, list[dict]]:
    """返回 (本页可点控件数, 零监听器的那批)。"""
    rows = c.值(AUDIT_JS) or []
    dead: list[dict] = []
    for row in rows:
        expr = f'document.querySelector(\'[data-audit-i="{row["i"]}"]\')'
        oid = c.对象(expr)
        try:
            n = c.监听器数(oid)
        except Exception:  # noqa: BLE001
            n = -1
        if n == 0:
            row["listeners"] = n
            dead.append(row)
    return len(rows), dead


def main() -> int:
    prof = (r"C:\Users\Administrator\AppData\Local\Temp\btn_"
            + str(int(time.time() * 1000) % 100000))
    port = 9700 + int(time.time() * 10) % 90
    proc = subprocess.Popen(
        [EDGE, "--headless=new", "--disable-gpu", "--no-sandbox",
         "--no-first-run", f"--remote-debugging-port={port}",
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
                        if tab.get("type") == "page" and "8848" in (tab.get("url") or ""):
                            ws = tab["webSocketDebuggerUrl"]
                            break
                if ws:
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.5)
        if not ws:
            print("连不上页面 —— 8848 上有没有在跑？")
            return 1
        c = CDP(ws)
        c.命令("Runtime.enable")
        if not 等页面(c):
            print("页面没加载完")
            return 1
        # 侧栏是 /api/state 回来后才渲染的。只等 readyState 会拿到一个
        # 只有顶栏的空壳，于是「页面里没有这个入口」—— 测试自己没等到，
        # 却看起来像产品少了入口。
        for _ in range(40):
            if c.值("document.querySelectorAll('.sb-panelrow').length"):
                break
            time.sleep(0.5)
        else:
            print("侧栏没渲染出来（/api/state 可能没回）")
            return 1
        time.sleep(1)

        总数 = 0
        无响应: list[dict] = []

        for name in SCENES:
            try:
                hit = c.值(CLICK_JS % json.dumps(name, ensure_ascii=False))
            except Exception as exc:  # noqa: BLE001
                print(f"  · {name}: 点不到（{exc}）")
                continue
            if not hit:
                print(f"  · {name}: 页面里没有这个入口")
                continue
            time.sleep(0.8)
            count, dead = 体检当前页(c)
            总数 += count
            for r in dead:
                r["where"] = name
                if any(word in r["text"] for word in DANGEROUS):
                    r["where"] += "（危险词，未点击）"
                无响应.append(r)
            print(f"  · {name}: 可点 {count} 个 / 零监听 {len(dead)} 个")

        print("\n" + "=" * 60)
        print(f"共扫描可点控件 {总数} 个，零监听器 {len(无响应)} 个")
        for r in 无响应[:40]:
            print(f"  [{r['where']}] <{r['tag'].lower()}> "
                  f"id={r['id'] or '-'} class={r['cls'] or '-'} "
                  f"text={r['text'] or '-'}")
        return 0 if not 无响应 else 2
    finally:
        if c is not None:
            c.关()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    raise SystemExit(main())
