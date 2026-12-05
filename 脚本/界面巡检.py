# -*- coding: utf-8 -*-
"""界面巡检：以「第一次打开的人」视角，把主界面逐个截图并记录可读性。

用法：先启动服务，再跑
    .venv/Scripts/python.exe 脚本/界面巡检.py
产物：数据/回传区/巡检-<名字>.png
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = Path(__file__).resolve().parent.parent
PROD = ROOT / "wda" / "web" / "index.html"
OUT = ROOT / "数据" / "回传区"
BASE = "http://127.0.0.1:8848"

# (截图名, 导航文字或 None=首屏)
SHOTS = [("首屏", None), ("技能市场", "技能市场"), ("数字员工", "数字员工"),
         ("代码版本", "代码 / 版本"), ("插件", "插件"), ("工具清单", "工具清单"),
         ("MCP接入", "MCP 接入"), ("资料库", "资料库"), ("定时任务", "定时任务"),
         ("档案", "档案"), ("隐私", "隐私"), ("微信接入", "微信接入")]


def find_edge() -> str:
    for base in (os.environ.get("PROGRAMFILES(X86)", r"C:/Program Files (x86)"),
                 os.environ.get("PROGRAMFILES", r"C:/Program Files")):
        p = Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
        if p.is_file():
            return str(p)
    raise FileNotFoundError("未找到 msedge.exe")


def _grab(path):
    try:
        with urllib.request.urlopen(urllib.request.Request(BASE + path), timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return {}


PRELUDE = r"""
<script>
window.WebSocket = function () {
  return { close: function () {}, send: function () {},
           addEventListener: function () {}, removeEventListener: function () {} };
};
var __STATE = %s;
var __origFetch = window.fetch;
window.fetch = function (url) {
  var u = String(url);
  if (u.indexOf('/api/state') === 0) {
    return Promise.resolve({ok: true, json: function () { return Promise.resolve(__STATE); }});
  }
  return __origFetch.apply(this, arguments);
};
window.__shot = %s;
setTimeout(async function () {
  var name = window.__shot[0], label = window.__shot[1];
  if (label) {
    var rows = Array.prototype.slice.call(document.querySelectorAll('#nav > *'));
    var hit = rows.filter(function (n) {
      return ((n.innerText || '').replace(/\s+/g, ' ')).indexOf(label) >= 0;
    })[0];
    if (hit) (hit.querySelector('button') || hit).click();
  }
  await new Promise(function (r) { setTimeout(r, 900); });
  document.title = 'READY-' + name;
}, 1500);
</script>
"""


def main() -> int:
    state = _grab("/api/state?uid=local-user") or {"ok": True}
    for name, label in SHOTS:
        src = PROD.read_text(encoding="utf-8")
        prelude = PRELUDE % (json.dumps(state, ensure_ascii=False),
                             json.dumps([name, label], ensure_ascii=False))
        page = src.replace("<title>", prelude + "\n<title>", 1)
        tmp = Path(tempfile.mkdtemp(prefix="tour_"))
        (tmp / "index.html").write_text(page, encoding="utf-8")
        shot = OUT / f"巡检-{name}.png"
        cmd = [find_edge(), "--headless=new", "--disable-gpu", "--hide-scrollbars",
               "--window-size=1280,860", f"--user-data-dir={tmp / 'p'}",
               f"--screenshot={shot}", "--virtual-time-budget=9000",
               "--allow-file-access-from-files", (tmp / "index.html").as_uri()]
        subprocess.run(cmd, capture_output=True, text=True, timeout=120,
                       encoding="utf-8", errors="replace")
        shutil.rmtree(tmp, ignore_errors=True)
        print(("  已截图 " if shot.is_file() else "  失败 ") + str(shot.name))
    return 0


if __name__ == "__main__":
    sys.exit(main())
