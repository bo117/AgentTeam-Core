#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""思考强度分段控件的无头截图验收。

为什么单独一个：用户报的「奇怪」是一张截图，不是报错——
渲染自测、观感自测、面板自测全绿，但界面上那排按钮是浏览器默认
灰方块（.eff-sg 没重置 button 样式、.eff-sg.on 压根没定义）。
所以这类件必须**看图**验收，不能只看测试过没过。

产出：outputs/思考强度验收.png（深色，覆盖当前产品默认主题）
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRODUCTION = ROOT / "wda" / "web" / "index.html"
SHOT = ROOT / "outputs" / "思考强度验收.png"


def find_edge() -> str:
    for var in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
        base = os.environ.get(var, "")
        if not base:
            continue
        p = Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
        if p.is_file():
            return str(p)
    raise FileNotFoundError("未找到 Microsoft Edge msedge.exe")


PRELUDE = r"""
<style>
  /* 验收台：把弹层摆到页面正中，方便截图看清；产品样式一行不改 */
  #probe-stage{ position:fixed; inset:0; z-index:99999;
    background:var(--xb-alias-bg-base); display:flex;
    align-items:center; justify-content:center; }
</style>
<script>
(() => {
  const settings = {
    ai: {provider: 'stub', model: 'headless-test-model', reasoning_effort: 'high'},
    providers: [{id: 'stub', label: '验收桩', models: [
      {id: 'headless-test-model', context_window: 128000, recommended: true},
    ]}],
    web: {port: 8848}, adapters: {},
  };
  window.__uiTest = {settings};
  window.prompt = () => 'v000123';
  window.fetch = async (u, o) => {
    const url = String(u);
    if (url === '/api/settings') return {json: async () => settings};
    if (url === '/api/state') return {json: async () => ({stats: {}, context: {}, spaces: {},
      tasks: {}, schedules: {}, profile: {}, skills: {}, wechat: {}, catalog: {},
      control: {}, spacesList: []})};
    return {json: async () => ({ok: true})};
  };
  class FakeWS { constructor(u){ this.url=u; this.readyState=0; setTimeout(()=>{this.readyState=1; if(this.onopen)this.onopen();},0);}
    send(){} close(){} }
  window.WebSocket = FakeWS;
  setTimeout(() => {
    const stage = document.createElement('div');
    stage.id = 'probe-stage';
    document.body.appendChild(stage);
    // 真实入口：点模型 chip 打开模型弹层，再点「思考强度」行展开档位
    const chip = document.getElementById('chip-model');
    if (!chip) { stage.textContent = 'FAIL: 没找到 #chip-model'; return; }
    chip.click();
    setTimeout(() => {
      const pop = document.getElementById('mpop-root');
      const popEl = pop && pop.querySelector('#mpop, .mpop');
      if (popEl) popEl.style.display = 'block';
      const row = document.getElementById('mp-eff-row');
      if (!row) { stage.textContent = 'FAIL: 没找到 #mp-eff-row'; return; }
      row.click();
      setTimeout(() => {
        // 把真实的 eff-seg 原样搬进验收台（不复制、不改 class），
        // 这样截出来的就是产品实际会渲染的那排按钮。
        const real = document.querySelector('.eff-seg');
        if (!real) { stage.textContent = 'FAIL: 没找到 .eff-seg'; return; }
        const title = document.createElement('div');
        title.textContent = '思考强度';
        title.style.cssText = 'font-size:13px;color:var(--xb-alias-label-secondary);margin-bottom:6px';
        const holder = document.createElement('div');
        holder.style.cssText = 'width:360px';
        holder.appendChild(title);
        // 先量原位（弹层内）的宽度关系——占满整行与否要看真实父容器
        const parentEl = real.parentElement;
        const inPlace = {
          '父容器类名': parentEl.className,
          '档位宽度(原位)': Math.round(real.getBoundingClientRect().width),
          '父容器宽度(原位)': Math.round(parentEl.getBoundingClientRect().width),
          '占满整行(原位)': Math.abs(real.getBoundingClientRect().width
            - parentEl.getBoundingClientRect().width) < 2,
        };
        holder.appendChild(real);
        const desc = document.querySelector('.eff-desc');
        if (desc) holder.appendChild(desc);
        stage.appendChild(holder);
        const on = real.querySelector('.eff-sg.on');
        const bs = getComputedStyle(real.firstElementChild);
        const rpt = Object.assign(inPlace, {
          '逐项': [...real.querySelectorAll('.eff-sg')].map(
            b => b.className + '=' + getComputedStyle(b).backgroundColor),
          '选中项文案': on ? on.textContent : null,
          '选中项底色': on ? getComputedStyle(on).backgroundColor : null,
          '选中项有边框': on ? (getComputedStyle(on).borderTopWidth !== '0px') : null,
          '首项底色': bs.backgroundColor,
          '首项有边框': bs.borderTopWidth !== '0px',
          '档位数': real.querySelectorAll('.eff-sg').length,
          '说明文字': desc ? desc.textContent : null,
          '容器换行': getComputedStyle(real).flexWrap,
          '容器底色': getComputedStyle(real).backgroundColor,
        });
        const pre = document.createElement('pre');
        pre.id = 'eff-report';
        pre.style.cssText = 'position:fixed;left:8px;bottom:8px;z-index:100000;font:11px monospace;color:#9fb;background:#000a;padding:6px;max-width:420px;white-space:pre-wrap';
        pre.textContent = JSON.stringify(rpt, null, 1);
        document.body.appendChild(pre);
      }, 300);
    }, 400);
  }, 500);
})();
</script>
"""


def main() -> int:
    src = PRODUCTION.read_text(encoding="utf-8")
    assert "</body>" in src, "生产页结构变了，找不到 </body>"
    page = src.replace("</body>", PRELUDE + "\n</body>", 1)
    tmpdir = Path(tempfile.mkdtemp(prefix="effshot_"))
    page_path = tmpdir / "index.html"
    page_path.write_text(page, encoding="utf-8")
    prof = tmpdir / "p"
    cmd = [
        find_edge(), "--headless=new", "--disable-gpu", "--hide-scrollbars",
        "--window-size=980,760", f"--user-data-dir={prof}",
        f"--screenshot={SHOT}", "--virtual-time-budget=6000",
        f"--allow-file-access-from-files", page_path.as_uri(),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    ok = SHOT.is_file()
    print("returncode:", r.returncode, "| screenshot:", ok, SHOT)
    if not ok:
        print((r.stderr or "")[-800:])
    # 报告从页面里抠不出来时，至少给出截图；但把 stdout 里的探针信息打出来
    shutil.rmtree(tmpdir, ignore_errors=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
