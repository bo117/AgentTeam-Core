# -*- coding: utf-8 -*-
"""把四个主要视图都截出来，做设计审查用。用完即删。"""
import asyncio
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(r"D:\Agent\wechat-desktop-agent")
INDEX = ROOT / "wda/web/index.html"
OUTDIR = ROOT / "outputs/_审查"
PORT = 18940

# 每个视图：文件名 -> 要点的侧栏文字
VIEWS = [
    ("1_聊天", None),
    ("2_技能市场", "技能市场"),
    ("3_MCP接入", "MCP 接入"),
    ("4_工具清单", "工具清单"),
    ("5_设置", "设置"),
]


def inject_js(target_nav_text):
    """点侧栏对应项。target 为 None 表示不点（聊天视图）。"""
    if not target_nav_text:
        return "<script>setTimeout(function(){},10);</script>"
    return f"""
<script>
setTimeout(function () {{
  const t = setInterval(() => {{
    const b = Array.from(document.querySelectorAll('.navrow,.mk-fitem'))
      .find(x => x.textContent.indexOf('{target_nav_text}') >= 0);
    if (b) {{ try {{ b.click(); }} catch (e) {{}} clearInterval(t); }}
  }}, 350);
  setTimeout(() => clearInterval(t), 20000);
}}, 1800);
</script>"""


orig = INDEX.read_text(encoding="utf-8")
os.environ["WDA_STORAGE_ROOT"] = tempfile.mkdtemp(prefix="wda-audit-")
sys.path.insert(0, str(ROOT))
OUTDIR.mkdir(parents=True, exist_ok=True)


def serve() -> None:
    from wda.app import Agent

    async def m() -> None:
        a = Agent()
        a.cfg.web.port = PORT
        await a.start()
        while True:
            await asyncio.sleep(3600)

    try:
        asyncio.run(m())
    except Exception:  # noqa: BLE001
        pass


def wait_port(p: int, t: float = 45) -> bool:
    end = time.time() + t
    while time.time() < end:
        try:
            with socket.create_connection(("127.0.0.1", p), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.3)
    return False


threading.Thread(target=serve, daemon=True).start()
edge = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"

try:
    if not wait_port(PORT):
        print("服务没起来")
        sys.exit(1)
    print("服务就绪，开始逐视图截图")

    for name, nav_text in VIEWS:
        td = Path(tempfile.mkdtemp(prefix=f"aud-"))
        full = td / "s.png"
        try:
            INDEX.write_text(orig.replace("</body>", inject_js(nav_text) + "</body>"),
                             encoding="utf-8")
            subprocess.run(
                [edge, "--headless=new", "--disable-gpu", "--hide-scrollbars",
                 "--no-first-run", f"--user-data-dir={td}",
                 "--window-size=1500,950", "--virtual-time-budget=26000",
                 f"--screenshot={full}", f"http://127.0.0.1:{PORT}/"],
                capture_output=True, timeout=180)
            if full.is_file() and full.stat().st_size > 5000:
                from PIL import Image

                img = Image.open(full)
                w, h = img.size
                dst = OUTDIR / f"{name}.png"
                img.crop((0, 0, w, int(h * 0.88))).save(dst)
                print(f"  OK {name:<12} {dst.stat().st_size // 1024} KB")
            else:
                print(f"  失败 {name}")
        finally:
            INDEX.write_text(orig, encoding="utf-8")
            shutil.rmtree(td, ignore_errors=True)
finally:
    INDEX.write_text(orig, encoding="utf-8")
    print("已还原 index.html")
