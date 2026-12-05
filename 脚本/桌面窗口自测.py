"""桌面窗口自测 —— 盯住 2026-10-13 修的「双击弹出文件浏览器」

## 那天的现象

用户双击桌面「AgentTeam」，弹出来的**不是界面，是 Windows 文件浏览器**
（左边「桌面/文档/图片/此电脑」，右边一片图标）。

## 真因（三层，逐层剥出来）

1. **表层**：pywebview 选中了 `winforms` 平台 —— 这个不算错，正常。
2. **中层**：winforms 平台内部靠 `is_chromium` 决定用哪个渲染器：
   - True→ `edgechromium`（WebView2，正常）
   - False → `mshtml`（老 IE 控件，**渲染不了现代 JS**）
3. **根子**：`is_chromium` 的判定靠**读注册表**拿 WebView2 版本号。
   读不到（受限环境 / 注册表访问被拦）就返回 False，
   **一声不吭地**退回 IE 控件。

而 IE 控件处理不了的页面会退化成 ShellView —— 也就是那个文件浏览器。

## 为什么难查

**整条链路零报错**：窗口正常开、标题正常、任务栏正常，
只有内容不对。日志里什么都没有。
「双击了但不是我要的界面」这种问题，看代码看不出任何毛病。

## 修法

主动探测 WebView2 的文件路径，写进 `WEBVIEW2_RUNTIME_PATH`，
pywebview 的 `_is_chromium()` 第一条就认它（不用读注册表）。

## 这个测试盯什么

1. WebView2 能被找到（找不到 = 问题还在）
2. 渲染器是 edgechromium 而**不是** mshtml ← **真正要断言的那条**
3. 自检自己可重复（全局状态污染会让第二次结果不同）

跑法： .venv/Scripts/python.exe 脚本/桌面窗口自测.py
"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wda import desktop  # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"\n     {detail}" if detail and not ok else ""))


# ===========================================================================
print("---- WebView2 探测 ----")
wv2 = desktop.find_webview2()
check("能找到 WebView2 可执行文件", bool(wv2), "探测路径全失效了")
if wv2:
    check("路径确实存在（不是拼出来的）", Path(wv2).is_file(), wv2)
    check("文件名对（msedgewebview2.exe）", wv2.endswith("msedgewebview2.exe"), wv2)

# 版本排序：多个版本共存时要挑新的
vs = [desktop._ver_key(p) for p in (
    r"C:\Program Files (x86)\Microsoft\EdgeWebView\Application\154.0.4258.62\msedgewebview2.exe",
    r"C:\Program Files (x86)\Microsoft\EdgeWebView\Application\99.0.1234.5\msedgewebview2.exe",
)]
check("能从路径抠出版本号", vs[0] == (154, 0, 4258, 62), f"抠出 {vs[0]}")
check("版本排序正确（新版本在前）", vs[0] > vs[1], f"{vs[0]} vs {vs[1]}")
check("抠不出版本号时排最后而不是崩",
      desktop._ver_key(r"C:\随便\什么\msedgewebview2.exe") == (0, 0, 0, 0))

# ===========================================================================
print("\n---- 渲染后端（真正的问题所在）----")
good, detail = desktop.verify_backend()
check("后端自检通过", good, detail)

# >> 这条是核心 <<
# 只验「平台是 winforms」会漏掉真正的问题 ——
# winforms + mshtml 照样是个文件浏览器。
# 必须验到**渲染器**这一层。
check("渲染器是 edgechromium（不是 mshtml）",
      "edgechromium" in detail, f"实际：{detail}")
check("渲染器不是 mshtml（老 IE 控件）", "mshtml" not in detail, f"实际：{detail}")

# ===========================================================================
print("\n---- 自检可重复（全局状态污染）----")
# >> 这条也是踩过的坑 <<
# pywebview 的 guilib / forced_gui_ 都是模块级全局。
# 自检跑完会把状态钉死，第二次再验就可能给出不同结论 ——
# 而「第一次过第二次不过」比「一直不过」更难查。
results = []
for _ in range(2):
    g, d = desktop.verify_backend()
    results.append((g, d))
check("连续两次自检结果一致",
      results[0] == results[1],
      f"第一次 {results[0]} / 第二次 {results[1]}")

# ===========================================================================
print("\n---- pick_gui 不能瞎设 ----")
# pywebview 6.2.1 的 guilib.py Windows 分支只认 'qt' 作特例，
# 写 'edgechromium' 会被当成「非 qt」，走 winforms —— 白设。
check("pick_gui 不返回 'edgechromium'（pywebview 不认）",
      desktop.pick_gui() != "edgechromium",
      f"当前返回 {desktop.pick_gui()!r} —— 传了也没用")

# ===========================================================================
print("\n---- 环境变量设置 ----")
import os  # noqa: E402

setup_path = desktop.setup_webview2_env()
check("setup_webview2_env 返回了路径", bool(setup_path), setup_path)
check("WEBVIEW2_RUNTIME_PATH 已写进环境",
      os.environ.get("WEBVIEW2_RUNTIME_PATH") == setup_path,
      os.environ.get("WEBVIEW2_RUNTIME_PATH", "(没设)"))
# _is_chromium() 的第一条判断就是它 —— 这是整个修复的支点
check("路径指向真实文件（pywebview 第一条就认它）",
      Path(os.environ["WEBVIEW2_RUNTIME_PATH"]).is_file())

# ===========================================================================
print("\n---- 启动自检里有这一段 ----")
qd = ROOT / "启动.py"
src = qd.read_text(encoding="utf-8") if qd.exists() else ""
check("启动.py 调用了 verify_backend", "verify_backend" in src)
check("启动.py 里后端不对会退化成浏览器",
      "退化成" in src and "edgechromium" in src or "退化成" in src,
      "后端不对时要能退化成浏览器，不能开出一个文件浏览器")
check("启动 --check 里也报了渲染后端",
      "渲染后端" in src, "--check 里没这一段，问题只能等用户撞上")

# ===========================================================================
print("\n" + "=" * 62)
print(f"结果：{len(PASS)}/{len(PASS) + len(FAIL)} 通过")
if FAIL:
    print("失败项：")
    for f in FAIL:
        print(f"  - {f}")
print("=" * 62)
sys.exit(1 if FAIL else 0)