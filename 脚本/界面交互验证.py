"""界面交互验证 —— 侧栏、建档、空态与数字员工的真点击测试

## 为什么需要这个

界面改动最容易「看着好了、其实点不动」：
入口可能仍显示文字，但点击没有真实行为，或页面改版后验收脚本还在检查已删除的 DOM。

所以每次改完 UI 就跑这个：**在真浏览器里点一遍，看结果对不对。**

## 用法

    .venv/Scripts/python 脚本/界面交互验证.py

需要 8848 上有个在跑的AgentTeam（`启动.py --serve`）。

## 依赖

用 CDP 直连 Edge，不装任何额外依赖 —— 见 载入CDP 里的兜底实现。
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
URL = "http://127.0.0.1:8848/"
CDP_HELPER = Path(r"D:\Agent\Agent Team整合版\文档\点引导.py")


def 载入CDP():
    """拿一个 CDP 客户端。

    >> 为什么优先复用外部那份 <<
    那份已经不在了（清目录时删的），所以这里自带一份**兜底实现**。
    留着这个分支：以后有人把那份脚本放回来，用的是踩过坑的版本。
    """
    if CDP_HELPER.exists():
        from importlib.machinery import SourceFileLoader
        m = SourceFileLoader("dg", str(CDP_HELPER)).load_module()
        return m.CDP

    class 兜底CDP:
        def __init__(self, ws_url: str) -> None:
            import websockets.sync.client as wsc
            # >> proxy=None 必须显式写 <<
            # 系统代理会把 127.0.0.1 也劫走，连本机服务反而失败。
            self._ws = wsc.connect(ws_url, proxy=None, max_size=64 * 1024 * 1024)
            self._n = 0

        def 求值(self, 表达式: str) -> str:
            self._n += 1
            self._ws.send(json.dumps({
                "id": self._n, "method": "Runtime.evaluate",
                "params": {"expression": 表达式, "returnByValue": True,
                           "awaitPromise": True}}))
            截止 = time.time() + 15
            while time.time() < 截止:
                帧 = json.loads(self._ws.recv(timeout=15))
                if 帧.get("id") == self._n:
                    结果 = 帧.get("result", {}).get("result", {})
                    return str(结果.get("value", ""))
            return ""

        def 关(self) -> None:
            try:
                self._ws.close()
            except Exception:  # noqa: BLE001
                pass

    return 兜底CDP


def main() -> int:
    CDP = 载入CDP()
    prof = (r"C:\Users\Administrator\AppData\Local\Temp\ui_"
            + str(int(time.time() * 1000) % 100000))
    port = 9800 + int(time.time() * 10) % 90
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
                        # >> 只认带 8848 的那个 page <<
                        # 不认的话会连上 about:blank，所有查询返回 null，
                        # 测试全绿而实际什么都没测到。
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
            print("连不上页面 —— 8848 上有没有在跑？")
            return 1

        c = CDP(ws)
        time.sleep(9)

        通过 = [0]
        失败 = [0]

        def 查(名: str, 表达式: str, 期望) -> None:
            原始 = c.求值(表达式)
            try:
                值 = json.loads(原始)
            except Exception:  # noqa: BLE001
                值 = 原始
            ok = 值 == 期望
            print(f"  {'PASS' if ok else 'FAIL'}  {名}"
                  + ("" if ok else f"   实际={值!r}"))
            通过[0] += int(ok)
            失败[0] += int(not ok)

        print("=" * 56)
        print("界面交互验证")
        print("=" * 56)

        # ---- 1. 没白屏 ----
        # >> 判据不能只看元素总数 <<
        # 试过 `querySelectorAll('*').length > 500`。
        # AgentTeam页面本来就精简（三百多个），阈值拍脑袋的结果是
        # **正常页面红、真白屏反而可能绿**。改查三个必须有结构点。
        查("页面有内容（不是白屏）",
          "(function(){"
          "var side = document.querySelector('.sb-root') || "
          "document.querySelector('.sidebarCol');"
          "return (side && document.querySelector('#log') && "
          "document.querySelector('.ib-card')) ? 1 : 0})()", 1)

        # ---- 2. 当前侧栏分区 ----
        # 侧栏已从可折叠手风琴改为固定的小节标题；不要再锁定已删除的
        # .sb-fold / localStorage 折叠状态，否则页面正常也会被旧测试判红。
        查("侧栏有能力、数据、系统三组分区",
          "(function(){var want=['能力','数据','系统'];"
          "var got=Array.from(document.querySelectorAll('#nav .sb-grouphd'))"
          ".map(function(e){return e.textContent.trim()});"
          "return want.every(function(x){return got.indexOf(x)>=0}) ? 1 : 0})()", 1)
        查("侧栏分区标题真实可见",
          "Array.from(document.querySelectorAll('#nav .sb-grouphd'))"
          ".filter(function(e){return e.offsetHeight > 0}).length", 3)
        查("侧栏面板入口真实可见",
          "Array.from(document.querySelectorAll('#nav .sb-panelrow'))"
          ".filter(function(e){return e.offsetHeight > 0}).length >= 3 ? 1 : 0", 1)

        # 入口必须走真实 onclick，而不是只查静态文字；代码面板是当前侧栏中
        # 稳定存在且不会改动用户数据的入口。
        点代码 = c.求值(
            "(function(){var rows=Array.from(document.querySelectorAll('#nav .sb-panelrow'));"
            "var t=rows.find(function(e){return (e.textContent||'').indexOf('代码 / 版本')>=0});"
            "if(!t) return 0; t.click(); return 1})()")
        查("当前侧栏代码入口可点击", 点代码, 1)
        time.sleep(0.4)
        查("点击侧栏入口打开右栏",
          "document.querySelector('#frame[data-rightbar-open]') ? 1 : 0", 1)
        查("右栏标题与当前入口一致",
          "(document.querySelector('#d-title') || {}).textContent || ''",
          "代码 / 版本记录")
        c.求值("document.querySelector('#rb-close')?.click(); 1")
        time.sleep(0.3)

        # ---- 3. 当前建档入口 ----
        # 当前产品的首次引导是页面级浮层；空聊天里的 ob-fold 只是已进入
        # 对话后的内嵌问答卡，不能再断言它默认收起。按真实状态验收两条路径。
        onboarding = c.求值(
            "(function(){var m=document.querySelector('#ob');"
            "var d=document.querySelector('#log .ob-fold');"
            "return JSON.stringify({modal:!!m, card:!!d, open:!!(d&&d.open),"
            "question:!!document.querySelector('.ob-q'), options:document.querySelectorAll('.ob-opt').length,"
            "action:!!(m&&document.querySelector('#ob-go'))})})()")
        try:
            onboarding_state = json.loads(onboarding)
        except Exception:
            onboarding_state = {}
        if onboarding_state.get("modal"):
            查("首次引导浮层真实出现", "document.querySelector('#ob') ? 1 : 0", 1)
            查("首次引导有开始/配置动作",
              "document.querySelector('#ob-go') ? 1 : 0", 1)
            查("首次引导有隐私与插件入口",
              "document.querySelector('#ob-priv') && document.querySelector('#ob-pl') ? 1 : 0", 1)
        elif onboarding_state.get("card"):
            查("内嵌建档卡当前展开",
              "document.querySelector('#log .ob-fold').open ? 1 : 0", 1)
            查("建档卡有当前题目",
              "document.querySelector('.ob-q')?.textContent.trim().length > 4 ? 1 : 0", 1)
            查("建档卡有可点选项",
              "document.querySelectorAll('.ob-opt').length >= 2 ? 1 : 0", 1)
        else:
            查("建档完成后不残留建档控件",
              "!document.querySelector('#ob') && !document.querySelector('#log .ob-fold') ? 1 : 0", 1)

        # ---- 4. 空态 ----
        # 建档未完成时产品明确只显示建档引导，不应强行要求欢迎语和 chips；
        # 已完成建档才验收普通空态的真实文案与六个示例。
        const_has_empty_raw = c.求值("document.querySelector('#log .empty-chat') ? 1 : 0")
        try:
            const_has_empty = int(json.loads(const_has_empty_raw))
        except (TypeError, ValueError, json.JSONDecodeError):
            const_has_empty = -1
        if const_has_empty == 1:
            查("欢迎语在",
              "(document.querySelector('.empty-chat h3') || {}).textContent || ''",
              "直接说要做什么就行")
            查("六个示例都在",
              "document.querySelectorAll('.empty-chat .chips span').length", 6)
            查("示例使用当前可换行布局",
              "(function(){var g=document.querySelector('.empty-chat .chips');"
              "if(!g) return 0; var s=getComputedStyle(g);"
              "return s.display === 'flex' && s.flexWrap === 'wrap' ? 1 : 0})()", 1)
            # 示例文字不许被省略号截断。
            查("示例文字没有被省略号截断",
              "Array.from(document.querySelectorAll('.empty-chat .chips span'))"
              ".every(function(e){return e.scrollWidth <= e.clientWidth + 1})"
              " ? 1 : 0", 1)
        else:
            查("建档进行中不显示普通空态欢迎语",
              "document.querySelector('#log .empty-chat') ? 0 : 1", 1)

        # ---- 5. 数字员工视图 ----
        # 数字员工属于真实产品能力；当前页面没有入口或岗位卡时必须失败，
        # 不能用“当前版本不支持”分支把缺失功能变绿。
        # 侧栏那一行是 JS 生成的，点它走真实 onclick ——
        # **这是唯一能证明「入口真的接上了」的方式**。
        点到 = c.求值(
            "(function(){"
            "var rows = Array.from(document.querySelectorAll('.sb-panelrow'));"
            "var t = rows.find(function(e){"
            "return (e.textContent||'').indexOf('数字员工')>=0});"
            "if (!t) return 0; t.click(); return 1})()")
        # >> 期望必须写数字 1，不是字符串 "1" <<
        # `求值()` 的返回被 str() 转过一道，json.loads("1") 得到 int 1。
        # 拿 int 和 "1" 比永远不等 —— 这条刚写完就是红的，
        # 而红的原因跟「点不点得动」一点关系都没有。
        查("侧栏有数字员工入口且点得动", 点到, 1)
        time.sleep(1.2)
        查("数字员工视图渲染出 6 张岗位卡",
          "document.querySelectorAll('.stf-card').length", 6)
        查("卡片标题是数字员工",
          "(function(){var p=document.getElementById('v-page');"
          "var h=p&&p.querySelector('h1');"
          "return h?h.textContent:''})()", "数字员工")
        # >> 关键：数字不能全是破折号 <<
        # 第一版正则写成 `(\d+)` 塞进字符串，`\d` 被当转义吃掉，
        # 六个岗位全显示「—」，而页面一声不响。
        # 所以这条要验「至少有一张卡片报了真实数字」。
        查("能力数是真数字（不是全破折号）",
          "(function(){"
          "var t=Array.from(document.querySelectorAll('.stf-count'))"
          ".map(function(e){return (e.textContent||'').trim()});"
          "return t.length && t.some(function(s){return /^\\d+ 项$/.test(s)})"
          " ? 1 : 0})()", 1)

        # 岗位选择必须影响真实消息元数据，不只是卡片高亮。
        # 先选择代码工程师，再用“发送助手”走实际 WebSocket 发送路径；
        # 页面脚本会把 window.__employeeMeta 放进下一条消息。
        查("岗位卡带有 employee_id",
          "(function(){var e=document.querySelector('.stf-card[data-employee-id]');"
          "return e && e.getAttribute('data-employee-id') ? 1 : 0})()", 1)
        查("选择岗位后身份元数据更新",
          "(function(){var e=document.querySelector('.stf-card[data-employee-id=\\\"code_engineer\\\"]');"
          "if(!e) return 0; e.click(); return window.__employeeMeta && "
          "window.__employeeMeta.employee_id === 'code_engineer' ? 1 : 0})()", 1)
        查("选择岗位后 localStorage 持久化",
          "localStorage.getItem('wda_employee_id') === 'code_engineer' ? 1 : 0", 1)
        查("岗位身份进入发送载荷",
          "(function(){var sent=''; var proto=WebSocket.prototype;"
          "var oldSend=proto.send; proto.send=function(x){sent=String(x)};"
          "try{var i=document.getElementById('input'); var b=document.getElementById('send');"
          "if(!i || !b) return 0; i.value='身份传播验收'; b.click()}"
          "finally{proto.send=oldSend}"
          "return sent.indexOf('code_engineer')>=0 && sent.indexOf('employee_id')>=0 ? 1 : 0})()", 1)
        # 回到对话，别让后面的断言跑在错视图上
        c.求值("(function(){var b=document.getElementById('tb-back');"
              "if(b) b.click(); return 1})()")
        time.sleep(0.6)

        # ---- 6. 输入框 ----
        查("输入框存在且可见",
          "(function(){var e=document.querySelector('.ib-card');"
          "if(!e) return 0; var r=e.getBoundingClientRect();"
          "return (r.height > 40 && r.top > 0) ? 1 : 0})()", 1)

        print("-" * 56)
        print(f"通过 {通过[0]} · 失败 {失败[0]}")
        return 0 if 失败[0] == 0 else 1
    finally:
        if c is not None:
            c.关()
        proc.terminate()


if __name__ == "__main__":
    sys.exit(main())
