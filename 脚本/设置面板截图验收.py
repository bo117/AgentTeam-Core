# -*- coding: utf-8 -*-
"""无头截图验收：设置面板的控件到底看不看得见。

为什么要这个脚本：用户报的 T0 是「两个下拉全空白」。
这不是逻辑错（数据一直是好的），是**控件没重置样式**——
浅色文字 + 浏览器白底 = 白底白字。所有自测都能绿，只有人眼能发现。

做法：把生产页拿过来，注入一个 prelude 桩掉 fetch（灌真实结构的
providers），打开设置弹窗，截图。file:// 下走，不依赖服务。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = Path(__file__).resolve().parent.parent
PROD = ROOT / "wda" / "web" / "index.html"
SHOT = ROOT / "数据" / "回传区" / "验收-设置面板.png"


def find_edge() -> str:
    for base in (os.environ.get("PROGRAMFILES(X86)", r"C:/Program Files (x86)"),
                 os.environ.get("PROGRAMFILES", r"C:/Program Files")):
        p = Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
        if p.is_file():
            return str(p)
    raise FileNotFoundError("未找到 msedge.exe")


SETTINGS = {
    "ok": True, "config_path": "配置/配置.yaml",
    "ai": {"provider": "sensenova", "model": "glm-5.2", "base_url": "",
           "has_key": True, "key_masked": "sk-oop…lfgJ", "env_override": ""},
    "providers": [
        {"id": "deepseek", "label": "DeepSeek 官方",
         "key_url": "https://platform.deepseek.com/api_keys",
         "models": [{"id": "deepseek-flash", "recommended": True,
                     "context_window": 1000000}]},
        {"id": "sensenova", "label": "商汤日日新 SenseNova",
         "key_url": "https://platform.sensenova.cn/console/keys",
         "models": [{"id": "glm-5.2", "recommended": True,
                     "context_window": 200000}]},
    ],
    "security": {}, "web": {"port": 8848}, "adapters": {},
}

PRELUDE = """
<script>
(function(){
  const S = %s;
  window.fetch = async (url, opt) => {
    const u = String(url);
    let body = {ok: true};
    if (u.indexOf('/api/settings') === 0) body = S;
    else if (u.indexOf('/api/state') === 0) body = {ok: true, settings: S, log: []};
    return {ok: true, json: async () => body, text: async () => JSON.stringify(body)};
  };
  // 直接调用真实的 buildSettingsForm —— 要验的是「控件长得对不对」，
  // 不是弹窗动画。把它挂到一个干净的容器里，避免首屏引导挡镜头。
  setTimeout(() => {
    try {
      document.body.innerHTML = '';
      const root = document.createElement('div');
      root.style.cssText = 'padding:24px;width:820px;background:var(--xb-alias-bg-layer-1)';
      document.body.appendChild(root);
      if (typeof ST !== 'undefined') ST.settings = S;   // 直灌数据，绕过 fetch 时序
      buildSettingsForm(root);
    } catch (e) {
      document.body.innerHTML = '<pre style="color:#ff8080;font-size:15px;'
        + 'white-space:pre-wrap;padding:20px">BUILD-FAIL\n' + (e && e.stack || e) + '</pre>';
    }
  }, 400);
})();
</script>
""" % json.dumps(SETTINGS, ensure_ascii=False)


def main() -> int:
    src = PROD.read_text(encoding="utf-8")
    assert "</body>" in src
    # 必须插在 <head> 里：页面初始化那一下就会 fetch /api/state，
    # 插在 </body> 前面的桩来不及生效（踩过一次，截图里还是脱机页面）。
    # 插在 <title> 之后：**必须在 <meta charset> 之后**。
    # 插在 <head> 紧跟处时，中文脚本先于 charset 声明被解析，
    # 整个 script 变成语法错误、桩静默失效（截图里还是脱机页）。
    anchor = "<title>"
    assert anchor in src
    page = src.replace(anchor, PRELUDE + "\n" + anchor, 1)
    tmp = Path(tempfile.mkdtemp(prefix="setshot_"))
    page_path = tmp / "index.html"
    page_path.write_text(page, encoding="utf-8")
    SHOT.parent.mkdir(parents=True, exist_ok=True)
    cmd = [find_edge(), "--headless=new", "--disable-gpu", "--hide-scrollbars",
           "--window-size=1180,820", f"--user-data-dir={tmp / 'p'}",
           f"--screenshot={SHOT}", "--virtual-time-budget=8000",
           "--allow-file-access-from-files", page_path.as_uri()]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    ok = SHOT.is_file()
    print("returncode:", r.returncode, "| 截图:", ok, SHOT)
    if not ok:
        print((r.stderr or "")[-600:])
    shutil.rmtree(tmp, ignore_errors=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
