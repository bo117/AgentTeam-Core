"""电脑操控自测 —— 盯住 2026-10-13 加的鼠标/键盘/窗口能力

## 用户原话

> MCP 加上了，但是只能操控浏览器，不能操控微信和其他软件。

真因不在 MCP，在**本地能力里根本没有这一块**：
`desktop_ops.py` 原来 10 个动作，只有「打开软件」和「关闭进程」，
没有鼠标、键盘、窗口操作。浏览器能操控是因为 MCP 那条路
（Playwright）自带输入能力 —— 跟本地这条路是两套。

## 这个测试盯什么

1. 动作真的注册进总表了（而不是「代码写了但没接上」）
2. 每个动作**都要登记到安全闸门**（不然模型原生调用能绕过二次确认）
3. 依赖缺失要**分清是缺依赖还是代码写错了**（见下面那条坑）
4. 自绘界面要如实告诉模型「控件树没用，走坐标」，别让它反复试

跑法： .venv/Scripts/python.exe 脚本/电脑操控自测.py
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"\n     {detail}" if detail and not ok else ""))


# ===========================================================================
print("---- 1. 动作真的接上了 ----")
from wda.modes.system import desktop_ops as D  # noqa: E402

check("动作表不只是原来那 10 个", len(D.ACTIONS) >= 18, f"只有 {len(D.ACTIONS)} 个")
gui_actions = [k for k in D.ACTIONS if k.startswith("gui.")]
check("有 gui.* 这组动作", len(gui_actions) == 9, f"实际 {len(gui_actions)} 个")

for need in ("gui.windows", "gui.focus", "gui.controls", "gui.click",
             "gui.type", "gui.key", "gui.click_at"):
    check(f"{need} 已注册", need in D.ACTIONS)

# 每个 gui 动作都要真的可调用（不是只占个位）
for name, (fn, desc) in D.ACTIONS.items():
    if name.startswith("gui."):
        check(f"{name} 有可调用对象和说明",
              callable(fn) and isinstance(desc, str) and len(desc) > 0)

# ===========================================================================
print("\n---- 2. 必须过安全闸门（这条最要紧）----")
from wda.security import ACTION_RISK_TAGS  # noqa: E402

# >> 为什么这条不能漏 <<
# 不登记的后果和当初 cmd.run 一模一样：
# 配置里写了风险标签，但代码里没有 → 动作直接执行 → 绕过二次确认。
# 而打字 + 回车 = 给别人发出一条不可撤回的消息。
unregistered = [k for k in gui_actions if k not in ACTION_RISK_TAGS]
check("所有 gui 动作都登记了风险标签", not unregistered,
      f"没登记：{unregistered}　→ 会绕过二次确认")

check("打字有风险标签（发消息不可撤回）",
      ACTION_RISK_TAGS.get("gui.type") == "desktop_type")
check("按键有风险标签（能替你按确定）",
      ACTION_RISK_TAGS.get("gui.key") == "desktop_key")
check("点击有风险标签", "desktop_click" in
      (ACTION_RISK_TAGS.get("gui.click"), ACTION_RISK_TAGS.get("gui.click_at")))

# 确认框要能看到「要打什么字」—— 不显示内容的确认框等于没有确认
src = (ROOT / "wda" / "security.py").read_text(encoding="utf-8")
check("确认框会显示打字内容",
      'self.params.get("text")' in src,
      "不显示内容的话用户只看到「操作 gui.type」，不知道它要打什么")
check("确认框会显示点的是哪个控件",
      'self.params.get("control")' in src)
check("确认框会显示按了什么键",
      'self.params.get("keys")' in src)

# ===========================================================================
print("\n---- 3. 工具箱这边接上了 ----")
from wda import toolkit as T  # noqa: E402

specs = {s["function"]["name"] for s in T.local_schemas()}
for need in ("list_windows", "focus_window", "list_controls",
             "click_control", "type_text", "press_keys", "click_at"):
    check(f"工具 {need} 已暴露给模型", need in specs)

check("schema 参数名与函数参数名有映射表",
      hasattr(T, "_GUI_PARAM_MAP") and T._GUI_PARAM_MAP.get("focus_window", {}).get("title") == "title_part",
      "schema 用 title、函数用 title_part，不映射就报 unexpected keyword argument")
check("click_control 的 control 也映射了",
      T._GUI_PARAM_MAP.get("click_control", {}).get("control") == "control_name")

# 每个 gui 工具的描述都要够长（太短模型学不会怎么用）
for s in T.local_schemas():
    n = s["function"]["name"]
    if n in ("list_windows", "focus_window", "list_controls", "click_control",
             "type_text", "press_keys", "click_at", "scroll_screen"):
        d = s["function"]["description"]
        check(f"{n} 描述够长（>20字）", len(d) > 20, f"只有 {len(d)} 字")

# ===========================================================================
print("\n---- 4. 自绘界面要如实说 ----")
from wda.modes.system import gui_ops  # noqa: E402

gsrc = (ROOT / "wda" / "modes" / "system" / "gui_ops.py").read_text(encoding="utf-8")
check("list_controls 会识别自绘界面",
      "自绘界面" in gsrc and "MMUIRenderSubWindow" in gsrc,
      "微信是自绘的（实测只返回 [Pane] MMUIRenderSubWindow），"
      "不识别的话模型会一路 click_control 反复失败")
check("click_control 找不到时会说明「换个名字也没用」",
      "换个名字也找不到" in gsrc,
      "只说「没找到」的话模型会换个名字试十次")
check("给出了替代路径（截屏 + 坐标）",
      "screenshot" in gsrc and "click_at" in gsrc)
check("提示优先按名字点而不是点坐标",
      "click_at" in gsrc and "优先" in T.local_schemas()[0].get("description", "") + gsrc)

# 打字不该动用户剪贴板
# >> 这里要剥掉注释再查 <<
# 第一版直接扫源码，结果命中的是**注释里那句解释为什么删掉它的话** ——
# 「pyperclip 根本没装，那个分支一调就 ImportError」。
# 测的是代码，看到的却是注释。
# 这是今天第 N 次栽在「静态检查不剥注释」上（剥注释扫描器时就栽过一次）。
import re as _re

_type_body = gsrc.split("def type_text")[1].split("\ndef ")[0]
_type_code = _re.sub(r"#[^\n]*", "", _type_body)          # 剥行注释
_type_code = _re.sub(r'"""[\s\S]*?"""', "", _type_code)     # 剥 docstring
check("打字不用剪贴板（那会清掉用户的东西）",
      "pyperclip" not in _type_code,
      "用剪贴板粘贴会清掉用户剪贴板里的内容，而他不会知道")
check("打字走 typewrite（真的能输）",
      "typewrite" in _type_code)

# ===========================================================================
print("\n---- 5. 依赖缺失要分清原因 ----")
gsrc2 = gsrc
d_src = (ROOT / "wda" / "modes" / "system" / "desktop_ops.py").read_text(encoding="utf-8")
check("注册函数区分「缺依赖」和「代码写错」",
      "ModuleNotFoundError" in d_src and "log.error" in d_src,
      "第一版只 catch ImportError，结果我把 gui_ops 的相对导入层级写错了一层，"
      "那个 ImportError 被当成「依赖没装」吞掉，界面上一句话都没有")

# ===========================================================================
print("\n---- 6. 实测：能枚举窗口 ----")
try:
    import win32gui  # noqa: F401
    from wda.modes.system.gui_ops import list_windows

    r = list_windows()
    check("能真的列出窗口", bool(r.ok), r.as_message()[:80] if hasattr(r, "ok") else "")
    # 不校验具体数量 —— 桌面上开几个窗口是环境决定的，断言死了会天天假红
except ImportError:
    check("能真的列出窗口", False, "缺 pywin32")
except Exception as exc:  # noqa: BLE001
    check("能真的列出窗口", False, f"{type(exc).__name__}: {exc}")

# ===========================================================================
print("\n" + "=" * 62)
print(f"结果：{len(PASS)}/{len(PASS) + len(FAIL)} 通过")
if FAIL:
    print("失败项：")
    for f in FAIL:
        print(f"  - {f}")
print("=" * 62)
sys.exit(1 if FAIL else 0)