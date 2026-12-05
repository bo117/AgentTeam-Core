# -*- coding: utf-8 -*-
"""前端面板冒烟：把每个面板真点一遍，抓运行时异常与空面板。

为什么要有它：
    设置面板那次 T0（白底白字）所有自测全绿 —— 因为没人**真的把界面渲染出来**。
    静态扫描能查「类有没有定义」，查不出「渲染时会不会抛异常」。

做法：
    1. 从运行中的控制台抓真实 /api/state、/api/settings、/api/appsettings
    2. 复制 index.html 到临时目录，在 <head> 里注入桩 + 冒烟脚本
    3. 无头 Edge 跑一遍：**按导航文字点**（应用代码自成作用域，
       外部调 openPanel 只会得到 "is not defined"），逐面板检查
    4. dump-dom 取回结果

指纹（数据/回传区/前端面板指纹.json）用于改前改后比对：
    --save 存基线；不带参数则与基线比对，不一致就列出。

用法：
    .venv/Scripts/python.exe 脚本/前端面板冒烟.py [--save]
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = Path(__file__).resolve().parent.parent
PROD = ROOT / "wda" / "web" / "index.html"
BASE = "http://127.0.0.1:8848"

#: 导航上的文字（点了会打开对应面板）
PANELS = ["插件", "工具清单", "资料库", "定时任务", "档案", "隐私",
          "微信接入", "代码 / 版本"]


def find_edge() -> str:
    for base in (os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                 os.environ.get("PROGRAMFILES", r"C:\Program Files")):
        p = Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
        if p.is_file():
            return str(p)
    raise FileNotFoundError("未找到 msedge.exe")


def _grab(path: str) -> dict:
    """能连上控制台就拿真数据；连不上退化成空壳，只验「不抛异常」。"""
    try:
        req = urllib.request.Request(BASE + path)
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return {}


def grab_state() -> dict:
    d = _grab("/api/state?uid=local-user")
    if not d:
        d = {"ok": True,
             "spaces": {"active": "默认", "count": 0, "items": [], "files": []},
             "tasks": {"summary": "", "open": [], "done": [], "done_count": 0},
             "profile": {"count": 0, "summary": "", "entries": [], "path": ""},
             "skills": {"count": 0, "items": []},
             "schedules": {"count": 0, "active": 0, "items": []},
             "plugins": {"stats": {}, "items": []},
             "catalog": {}, "wechat": {}, "mcp": {"servers": [], "tools": []},
             "context": {}, "ai": {}, "stats": {}, "control": {}, "llm": {},
             "clients": 1, "onboard": {"needed": False, "done": True}}
    return d


def grab_settings() -> dict:
    """设置面板的数据源。**必须一起桩**，否则「下拉是空的」全是误报。"""
    d = _grab("/api/settings")
    return d or {"ok": True, "ai": {"provider": "deepseek", "model": "deepseek-flash",
                                    "has_key": True, "key_masked": "sk-…"},
                 "providers": [{"id": "deepseek", "label": "DeepSeek 官方",
                                "models": [{"id": "deepseek-flash"}]}],
                 "security": {"confirm_actions": []}, "web": {"port": 8848},
                 "adapters": {}, "config_path": ""}


def grab_appsettings() -> dict:
    """系统设置面板的数据源（自启动 / 打开链接 / 代理）。"""
    d = _grab("/api/appsettings")
    return d or {"ok": True,
                 "autostart": {"enabled": False},
                 "link": {"mode": "system", "usable": True, "note": ""},
                 "link_options": {"options": [
                     {"id": "system", "label": "系统默认", "installed": True},
                     {"id": "edge", "label": "Edge", "installed": True}]},
                 "proxy": {"enabled": False, "url": ""}}


# >> 这段 JS 用 raw string：里面有 \d \s 这类正则转义，
#    普通字符串在 Python 3.12+ 会直接 SyntaxError。<<
PRELUDE = r"""
<script>
window.__smoke = [];
window.__err = [];
window.__fp = {};
window.addEventListener('error', function (e) {
  window.__err.push('ERR: ' + (e.message || '') + ' @' + (e.lineno || '?'));
});
window.addEventListener('unhandledrejection', function (e) {
  var r = e.reason;
  window.__err.push('REJ: ' + ((r && r.message) || r));
});

/* >> WebSocket 必须掐掉 <<
   页面会连 ws://127.0.0.1:8848/ws。连上之后服务端推来的真实 state 会
   **覆盖**我们桩的 state —— 同一份代码连跑两次，面板内容不一样。 */
window.WebSocket = function () {
  return { close: function () {}, send: function () {},
           addEventListener: function () {}, removeEventListener: function () {} };
};

var __STATE = %s;
var __SETTINGS = %s;
var __APPSET = %s;
var __ONBOARD = {
  needed: true, started: false, done: false, index: 0, total: 2,
  step: { question: '你希望我怎么称呼你？', reason: '称呼会影响语气',
          free_hint: '也可以直接打字', options: ['AgentTeam', '助手'] }
};
__STATE.onboard = { needed: true, started: false, done: false, index: 0, total: 2 };

var __origFetch = window.fetch;
window.fetch = function (url, opt) {
  var u = String(url);
  var bag = null;
  if (u.indexOf('/api/onboarding/') === 0) bag = __ONBOARD;
  else if (u.indexOf('/api/settings') === 0) bag = __SETTINGS;
  else if (u.indexOf('/api/appsettings') === 0) bag = __APPSET;
  else if (u.indexOf('/api/state') === 0) bag = __STATE;
  if (bag) {
    return Promise.resolve({ok: true,
      json: function () { return Promise.resolve(bag); }});
  }
  return __origFetch.apply(this, arguments);
};

setTimeout(async function () {
  // >> 任何异常都必须留下结果 <<
  // 原来异常一抛，<pre id="smoke"> 根本没被创建，Python 侧只看到
  // 「没拿到结果」—— 分不清是页面没跑还是跑砸了。
  try {
    var targets = %s;
    function clickByText(label) {
      // >> 只点 .navrow 本身，别点它的容器 <<
      // 侧栏改成「分组卡片」后，`#nav` 的直接子元素是 .grp（一组好几行），
      // 原来按 `#nav > *` 取到的是整组，click() 落在容器上没有处理函数 ——
      // 症状是八个面板全报 NO-NAV，看着像面板坏了，其实是选择器过期。
      // 另外收起态会用 CSS 隐藏文字，innerText 取不到；
      // textContent 不受 display 影响，所以按它匹配。
      var rows = Array.prototype.slice.call(
        document.querySelectorAll('#nav .sb-panelrow, #nav .navrow'));
      var hit = rows.filter(function (n) {
        return ((n.textContent || '').replace(/\s+/g, ' ')).indexOf(label) >= 0;
      })[0];
      if (!hit) return false;
      (hit.querySelector('button') || hit).click();
      return true;
    }
    for (var i = 0; i < targets.length; i++) {
      var t = targets[i];
      if (!clickByText(t)) { window.__smoke.push('NO-NAV: ' + t); continue; }
      // >> 等 500ms，不是 150ms << 面板有异步请求，150ms 时快照经常还没回来
      await new Promise(function (r) { setTimeout(r, 500); });
      var holder = document.getElementById('pane-detail');
      var txt = holder ? (holder.innerText || '').trim() : '';
      if (!txt || txt.length < 2) window.__smoke.push('EMPTY: ' + t);
      if (txt.indexOf('还在配置中') >= 0) window.__smoke.push('PLACEHOLDER: ' + t);

      // 「字面量 undefined」：某处把空值拼进了 innerHTML。
      // 2026-10-21 靠它抓出 note() 把消息当成 CSS 类名传的 bug。
      var all = holder ? holder.querySelectorAll('*') : [];
      for (var q = 0; q < all.length; q++) {
        if ((all[q].textContent || '').trim() === 'undefined') {
          window.__smoke.push('UNDEF-TEXT: ' + t + ' <' + all[q].tagName.toLowerCase()
            + ' class="' + (all[q].className || '') + '">');
        }
      }

      // 归一化后再存指纹：时间和数字每次跑都不一样，不抹掉就永远假红
      var nrm = (txt || '')
        .replace(/\d+\s*(秒|分钟|小时|天)前/g, '<时间>')
        .replace(/\d{1,2}:\d{2}(:\d{2})?/g, '<时刻>')
        .replace(/\d+/g, '#')
        .replace(/[ \t]+/g, ' ').trim();
      window.__fp[t] = nrm.slice(0, 1200);
    }

    /* ---- 建档流程（首次引导）----
       2026-10-21：startOnboard 调了一个**从未被定义**的 post()，
       用户点「开始建档」直接看到 "post is not defined」。补了 post/get 后
       必须真点一次，否则又是「代码写着、从来没人跑过」。 */
    // >> 不要点按钮 << 2026-10-21：onb-start 的语义是「收起」，
    // 点了之后 innerText 对隐藏元素返回空，冒烟自己报假红。
    // 第一题应该**自己出现**（用户不该先点一个看不懂的按钮）。
    await new Promise(function (r) { setTimeout(r, 600); });
    {
      var qq = document.getElementById('ob-q');
      var obErr = document.getElementById('ob-note');
      if (obErr && (obErr.innerText || '').trim()) {
        window.__smoke.push('ONBOARD-ERR: ' + obErr.innerText.trim().slice(0, 90));
      }
      var opts = document.querySelectorAll('#ob-opts .ob-opt, #ob-opts button');
      if (!opts.length) window.__smoke.push('ONBOARD-NO-OPTIONS');
      // 「先认识一下」必须自己展开着，不能让用户先点一行小字
      var dt = document.querySelector('details.ob-fold');
      if (dt && dt.open === false) window.__smoke.push('ONBOARD-FOLDED');
    }

    /* ---- 设置弹窗 ---- */
    var bs = document.getElementById('btn-settings');
    if (bs) {
      bs.click();
      await new Promise(function (r) { setTimeout(r, 600); });
      var mb = document.getElementById('modal-body');
      var mtxt = mb ? (mb.innerText || '').trim() : '';
      if (!mtxt) window.__smoke.push('EMPTY: 设置弹窗');
      var sels = mb ? mb.querySelectorAll('select') : [];
      for (var j = 0; j < sels.length; j++) {
        if (!sels[j].options.length) window.__smoke.push('EMPTY-SELECT: ' + (sels[j].id || '?'));
        else if (!sels[j].value) window.__smoke.push('UNSELECTED: ' + (sels[j].id || '?'));
      }
    }
  } catch (e) {
    window.__smoke.push('SMOKE-FAIL: ' + ((e && e.stack) || e));
  }
  var pre = document.createElement('pre');
  pre.id = 'wda-smoke-result';
  pre.textContent = JSON.stringify({panels: window.__smoke, errors: window.__err, fp: window.__fp});
  document.body.appendChild(pre);
}, 1800);
</script>
"""


def build_prelude(state: dict, settings: dict, appset: dict) -> str:
    return PRELUDE % (json.dumps(state, ensure_ascii=False),
                      json.dumps(settings, ensure_ascii=False),
                      json.dumps(appset, ensure_ascii=False),
                      json.dumps(PANELS, ensure_ascii=False))


def main() -> int:
    state = grab_state()
    settings = grab_settings()
    appset = grab_appsettings()
    src = PROD.read_text(encoding="utf-8")
    prelude = build_prelude(state, settings, appset)

    # >> 必须插在 <head> 里（<title> 之后）<<
    # 两个坑都踩过：1) replace("</body>", ..., 1) 会把桩塞进 JS 模板串，
    # 永远不执行；2) 插在 </body> 前则页面初始化的 fetch 跑在桩之前，
    # ST 时而是桩数据时而是空的 —— 指纹连跑两次都不一样。
    anchor = "<title>"
    assert anchor in src, "页面结构变了，找不到 <title>"
    page = src.replace(anchor, prelude + "\n" + anchor, 1)

    tmp = Path(tempfile.mkdtemp(prefix="fesmoke_"))
    page_path = tmp / "index.html"
    page_path.write_text(page, encoding="utf-8")
    cmd = [find_edge(), "--headless=new", "--disable-gpu",
           "--disable-web-security", "--allow-file-access-from-files",
           f"--user-data-dir={tmp / 'p'}", "--dump-dom",
           "--virtual-time-budget=30000", page_path.as_uri()]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=240,
                       encoding="utf-8", errors="replace")
    m = re.search(r'<pre id="wda-smoke-result">(.*?)</pre>', r.stdout or "", re.S)
    if not m:
        print("没拿到结果。页面可能没跑到冒烟脚本。")
        print((r.stdout or "")[-300:])
        shutil.rmtree(tmp, ignore_errors=True)
        return 1
    raw = (m.group(1).replace("&quot;", '"').replace("&amp;", "&")
           .replace("&lt;", "<").replace("&gt;", ">"))
    try:
        data = json.loads(raw)
    except ValueError:
        print("结果不是 JSON：", raw[:300])
        shutil.rmtree(tmp, ignore_errors=True)
        return 1

    shutil.rmtree(tmp, ignore_errors=True)
    fp = data.get("fp") or {}
    fp_file = ROOT / "数据" / "回传区" / "前端面板指纹.json"

    if "--save" in sys.argv:
        fp_file.parent.mkdir(parents=True, exist_ok=True)
        fp_file.write_text(json.dumps(fp, ensure_ascii=False, indent=1),
                           encoding="utf-8")
        print(f"  指纹已存（{len(fp)} 个面板）")
    elif fp_file.exists():
        base = json.loads(fp_file.read_text(encoding="utf-8"))
        diffs = [k for k in set(base) | set(fp)
                 if (base.get(k) or "") != (fp.get(k) or "")]
        if diffs:
            print("  与基线不一致的面板：", "、".join(sorted(diffs)))
        else:
            print(f"  与基线一致（{len(fp)} 个面板）")

    problems = data.get("panels") or []
    errors = data.get("errors") or []
    for p in problems:
        print("  ✗", p)
    for e in errors:
        print("  ! 页面异常：", e)
    if not problems and not errors:
        print(f"  全部 {len(PANELS)} 个面板渲染正常，无 JS 异常，建档流程可用")
    return 1 if (problems or errors) else 0


if __name__ == "__main__":
    sys.exit(main())
