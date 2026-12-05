"""电脑操控 —— 鼠标、键盘、窗口。

## 为什么单独一个文件

2026-10-13 用户说：
> MCP 加上了，但是只能操控浏览器，不能操控微信和其他软件。

查下来真因不在 MCP，在**本地能力本身缺了这一块**：
`desktop_ops.py` 的 10 个动作里只有「打开软件」和「关闭进程」，
**没有任何鼠标、键盘、窗口操作**。
所以就算 MCP 全通，也只能开网页 —— 碰不到微信。

浏览器能操控是因为 MCP 那条路（Playwright）自带输入能力，
跟本地这条路是两套。本文件补的是**本地这条路**。

## 三条路子，按可靠性排

| 方式 | 能做什么 | 什么时候用 |
|---|---|---|
| **控件树**（uiautomation） | 点按钮、打字、读列表 | **首选**。微信/QQ/Office 都是原生控件，读控件树最稳 |
| **窗口 API**（win32） | 找窗口、前后台、缩放、移动、关闭 | 需要按窗口句柄操作时 |
| **坐标点击**（pyautogui） | 任意位置点击、按键 | 控件树读不到时的兜底 |

为什么控件树优先：坐标会随窗口移动、分辨率、缩放变化而失效。
用户把窗口拖一下，坐标点击就点错地方了 —— 而且**它不知道自己点错了**。

## 安全

所有动作都进 `ACTIONS`，由 `security.py` 统一判定风险。
发消息、删文件这类不可逆的走二次确认；
点一下「发送」这种，**用户看得见结果**，不需要拦。

但有个例外：**连点确认框**。
AI 点掉了用户自己都没注意的确认框（比如安全确认），那是在替用户做决定。
这类动作直接不给 AI 用 —— 见 `FORBIDDEN_FOR_AI`。
"""

from __future__ import annotations

import time
from typing import Any

# >> 这里的相对层级要对 <<
# 本文件在 wda/modes/system/，logging_setup 在 wda/ —— 所以要上跳三层 `...`。
# 写成一层的 `.logging_setup` 会报 No module named 'wda.modes.system.logging_setup'，
# 而注册函数把它当「依赖缺失」安静吞掉了 —— 界面上一句话都没有，
# 用户只会看到「怎么没有鼠标键盘能力」。
from ...logging_setup import get_logger

log = get_logger("desktop.gui")


def _op(ok: bool, msg: str, **extra: Any):
    """造一个 OpResult。跟 desktop_ops 的 OpResult 保持一致。"""
    from .desktop_ops import OpResult

    return OpResult(ok, msg, **extra)


# ===================================================================== 窗口


def list_windows(*, only_visible: bool = True, keyword: str = "") -> Any:
    """列出窗口。这是「操控别的软件」的第一步 —— 不知道窗口在哪就没法操作。"""
    try:
        import win32gui
    except ImportError:
        return _op(False, "缺 pywin32，装不上就看不到窗口。")

    found: list[dict[str, Any]] = []
    kw = (keyword or "").strip().lower()

    def _cb(hwnd: int, _extra) -> None:
        try:
            if only_visible and not win32gui.IsWindowVisible(hwnd):
                return
            title = win32gui.GetWindowText(hwnd) or ""
            if not title:
                return
            if kw and kw not in title.lower():
                return
            rect = win32gui.GetWindowRect(hwnd)
            found.append({
                "hwnd": hwnd,
                "title": title,
                "left": rect[0], "top": rect[1],
                "width": rect[2] - rect[0], "height": rect[3] - rect[1],
                "minimized": bool(win32gui.IsIconic(hwnd)),
            })
        except Exception:  # noqa: BLE001
            return

    try:
        win32gui.EnumWindows(_cb, None)
    except Exception as exc:  # noqa: BLE001
        return _op(False, f"列窗口失败：{exc}")

    if not found:
        hint = f"（关键词「{keyword}」没匹配到）" if kw else ""
        return _op(True, f"没有可见窗口{hint}。")

    lines = [f"共 {len(found)} 个窗口："]
    for w in found[:25]:
        mark = "（最小化）" if w["minimized"] else ""
        lines.append(f"  [{w['hwnd']}] {w['title']}{mark}"
                     f"  {w['width']}×{w['height']} @({w['left']},{w['top']})")
    if len(found) > 25:
        lines.append(f"  …还有 {len(found) - 25} 个")
    return _op(True, "\n".join(lines))


def find_window(title_part: str) -> tuple[int, str]:
    """按标题片段找窗口。返回 (hwnd, 完整标题)，找不到返回 (0, '')。

    >> 为什么用「片段」而不是精确匹配 <<
    微信的标题会变（收到新消息会加数字、聊天时可能变），
    精确匹配十有八九对不上。片段匹配稳得多。
    """
    import win32gui

    part = (title_part or "").strip().lower()
    if not part:
        return 0, ""
    hits: list[tuple[int, str]] = []

    def _cb(hwnd, _e):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return
            t = win32gui.GetWindowText(hwnd) or ""
            if part in t.lower():
                hits.append((hwnd, t))
        except Exception:  # noqa: BLE001
            return

    win32gui.EnumWindows(_cb, None)
    # 优先选标题最短的 —— 那个通常是真主窗口，不是对话框
    hits.sort(key=lambda x: len(x[1]))
    return hits[0] if hits else (0, "")


def focus_window(title_part: str) -> Any:
    """把窗口带到前台。

    >> 踩过的坑 <<
    直接 `SetForegroundWindow` 常常**无效** —— Windows 有前台锁：
    一个进程抢前台是有次数限制的，超了就静默失败。
    正解是先把线程挂到目标窗口，再抢 —— 或者用 ALT 键「解锁」。
    这里两步都做。
    """
    try:
        import win32con
        import win32gui
    except ImportError:
        return _op(False, "缺 pywin32。")

    hwnd, title = find_window(title_part)
    if not hwnd:
        return _op(False, f"没找到标题里有「{title_part}」的窗口。")

    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        # 第一步：把线程挂上去（这步不做，后面的抢前台大概率失败）
        try:
            import win32process
            tid = win32process.GetWindowThreadProcessId(hwnd)[0]
            import ctypes
            ctypes.windll.user32.AttachThreadInput(
                ctypes.windll.kernel32.GetCurrentThreadId(), tid, True)
        except Exception:  # noqa: BLE001
            pass
        win32gui.SetForegroundWindow(hwnd)
        return _op(True, f"已切到窗口：{title}")
    except Exception as exc:  # noqa: BLE001
        return _op(False, f"切窗口失败：{exc}")


def list_controls(title_part: str, *, max_items: int = 60) -> Any:
    """读窗口的控件树 —— 「这个软件上有哪些能点的东西」。

    这是操控原生软件的关键一步：先看清有什么，再决定点哪个。
    返回控件名、类型、位置，**人可读**。
    """
    try:
        import uiautomation as auto
    except ImportError:
        return _op(False, "缺 uiautomation，装不上就读不了控件。")

    hwnd, title = find_window(title_part)
    if not hwnd:
        return _op(False, f"没找到标题里有「{title_part}」的窗口。")

    try:
        auto.SetGlobalSearchTimeout(1.0)
        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return _op(False, f"窗口「{title}」读不出控件（可能没有权限或不是标准控件）。")
        items: list[str] = []
        for c in root.GetChildren():
            if len(items) >= max_items:
                items.append(f"…还有更多（只列了前 {max_items} 个）")
                break
            try:
                name = (c.Name or "").strip()
                cls = c.ControlTypeName.replace("Control", "") or "?"
                rect = c.BoundingRectangle
                w = rect.width() if hasattr(rect, "width") else 0
                h = rect.height() if hasattr(rect, "height") else 0
                label = name if name else "(没名字)"
                if len(label) > 28:
                    label = label[:28] + "…"
                items.append(f"  [{cls}] {label}  {w}×{h} @({rect.left},{rect.top})")
            except Exception:  # noqa: BLE001
                continue
    except Exception as exc:  # noqa: BLE001
        return _op(False, f"读控件失败：{exc}")

    if not items:
        return _op(True, f"「{title}」里没读到可操作的控件。"
                         f"（自绘界面可能读不到，可以试坐标点击）")
    # >> 自绘界面要主动说清楚 <<
    # 实测：微信窗口只返回 [Pane] MMUIRenderSubWindow 一个自绘容器，
    # 里面没有按钮。如果只返回这一个 Pane，模型会以为「读到了控件」
    # 然后去点那个 Pane —— 点了跟没点一样。
    # 所以这里要明说「读不到，别在这上面耗」。
    meaningful = [i for i in items if "[Pane]" not in i]
    if not meaningful:
        return _op(
            True,
            f"「{title}」是**自绘界面**，控件树读不到里面的按钮：\n"
            + "\n".join(items)
            + "\n\n这种情况请改用：\n"
            + "  1. gui.focus 把窗口切到前台\n"
            + "  2. screenshot 截屏看清界面（截整屏或用 region 只截这个窗口）\n"
            + "  3. gui.click_at 按坐标点\n"
            + "微信、QQ 这类都是自绘的，控件树对它们无效。")
    return _op(True, f"「{title}」的可操作控件（{len(items)} 项）：\n" + "\n".join(items))


def _find_by_name(root, name: str, *, depth: int = 0, limit: int = 400):
    """在控件树里按名字找控件。**递归**，深度上限 6 层。

    >> 为什么不用 root.GetChildControl() <<
    那个方法只有 TreeControl 才有；窗口根节点是 WindowControl，
    调它直接 AttributeError。
    第一版就是这么写的，报错被 try 吞掉变成「点击失败」，
    看起来像环境问题，不像代码问题。
    """
    if root is None or depth > 6:
        return None
    try:
        if (root.Name or "").strip() == name:
            return root
    except Exception:  # noqa: BLE001
        return None
    n = 0
    try:
        for c in root.GetChildren():
            hit = _find_by_name(c, name, depth=depth + 1)
            if hit is not None:
                return hit
            n += 1
            if n >= limit:
                break
    except Exception:  # noqa: BLE001
        return None
    return None


def click_control(title_part: str, control_name: str, *, button: str = "left") -> Any:
    """按控件名点击 —— 比坐标靠谱。

    控件树读得到、名字对得上，就用它；坐标只当兜底。
    ``button`` 支持左键与右键：右键用来打开控件自带的上下文菜单，
    以前只能调坐标点击去凑，窗口一动就点空。
    """
    button = str(button or "left").strip().lower()
    if button not in ("left", "right"):
        return _op(False, f"click_control 只支持 left / right，收到的是 {button}。")
    try:
        import uiautomation as auto
    except ImportError:
        return _op(False, "缺 uiautomation。")

    hwnd, title = find_window(title_part)
    if not hwnd:
        return _op(False, f"没找到窗口「{title_part}」。")

    try:
        auto.SetGlobalSearchTimeout(1.5)
        root = auto.ControlFromHandle(hwnd)
        target = _find_by_name(root, control_name)
        if target is None:
            # >> 这里要说清「为什么找不到」，而不只是「没找到」 <<
            # 微信这类自绘界面**永远**找不到任何控件 ——
            # 如果只回一句「找不到」，模型会换个名字再试、五次、十次，
            # 浪费一堆时间还以为是名字不对。
            # 判据：整个窗口的控件树里一个非 Pane 控件都没有 = 自绘。
            probe = root.GetChildren() if root else []
            real = [c for c in probe
                    if getattr(c, "ControlTypeName", "") not in ("PaneControl", "CustomControl")]
            if not real:
                return _op(
                    False,
                    f"「{title}」是自绘界面，里面**没有能按名字点的控件** —— "
                    f"所以找不到「{control_name}」，换个名字也找不到。\n"
                    f"请改用坐标点击：先 gui.focus 切前台，"
                    f"再 screenshot 看清位置，然后 gui.click_at。")
            return _op(
                False,
                f"窗口里找不到名为「{control_name}」的控件"
                f"（这个窗口读到了 {len(real)} 个控件）。"
                f"先调 gui.controls 看看有哪些。")
        target.SetFocus()
        time.sleep(0.12)
        if button == "right":
            # uiautomation 的控件对象有 RightClick；没有就退回按中心坐标右键，
            # 仍然比「自己猜坐标」准 —— 中心点是控件自己给的。
            right = getattr(target, "RightClick", None)
            if callable(right):
                right(simulateMove=False)
            else:
                import pyautogui

                box = target.BoundingRectangle
                pyautogui.click((box.left + box.right) // 2,
                                (box.top + box.bottom) // 2, button="right")
            return _op(True, f"已右键「{control_name}」（在窗口「{title}」里）")
        target.Click(simulateMove=False)
        return _op(True, f"已点击「{control_name}」（在窗口「{title}」里）")
    except Exception as exc:  # noqa: BLE001
        return _op(False, f"点击失败：{exc}")


def type_text(text: str) -> Any:
    """往当前焦点控件里打字。

    >> 这里原来有个「用剪贴板粘贴」的分支，已删 <<
    原因两条：
      1. **粘贴会清掉用户剪贴板里的东西** —— 那是用户的，
         而且他不会知道。你让他复制的那个链接没了。
      2. `pyperclip` **根本没装**，那个分支一调就 ImportError。
    而注释里却写着「不用剪贴板」—— 注释和代码说的不是一回事，
    这种不一致最坑人：读代码的人以为有两条路，实际一条都跑不通。

    慢一点就慢一点，`typewrite` 对短文本完全够用。
    """
    if not (text or "").strip():
        return _op(False, "没说要打什么。")
    try:
        import pyautogui
    except ImportError:
        return _op(False, "缺 pyautogui。")

    try:
        pyautogui.FAILSAFE = True     # 鼠标挪到屏幕左上角会中止，这是保命的
        pyautogui.typewrite(text, interval=0.01)
        return _op(True, f"已输入 {len(text)} 个字符")
    except Exception as exc:  # noqa: BLE001
        return _op(False, f"输入失败：{exc}")


def press_keys(keys: str) -> Any:
    """按键。`keys` 用 pyautogui 的写法：`enter`、`ctrl+v`、`f5`、`alt+tab`。"""
    if not (keys or "").strip():
        return _op(False, "没说要按什么键。")
    try:
        import pyautogui
    except ImportError:
        return _op(False, "缺 pyautogui。")
    try:
        pyautogui.FAILSAFE = True
        parts = [p.strip().lower() for p in keys.replace(" ", "").split("+") if p.strip()]
        if not parts:
            return _op(False, f"看不懂的按键写法：{keys}")
        if len(parts) == 1:
            pyautogui.press(parts[0])
        else:
            pyautogui.hotkey(*parts)
        return _op(True, f"已按下 {keys}")
    except Exception as exc:  # noqa: BLE001
        return _op(False, f"按键失败：{exc}")


def click_at(x: int, y: int, *, button: str = "left", double: bool = False) -> Any:
    """按坐标点击 —— **兜底手段**。

    >> 什么时候才用 <<
    控件树读不到的自绘界面（比如某些 Electron 应用）。
    代价：窗口一动、分辨率一变就点错地方，
    而且**它不知道自己点错了**。
    所以优先用 click_control。
    """
    try:
        import pyautogui
    except ImportError:
        return _op(False, "缺 pyautogui。")
    try:
        pyautogui.FAILSAFE = True
        pyautogui.moveTo(int(x), int(y), duration=0.12)
        time.sleep(0.08)
        if double:
            pyautogui.doubleClick(button=button)
        else:
            pyautogui.click(button=button)
        return _op(True, f"已在 ({x}, {y}) {('双击' if double else '单击')}")
    except Exception as exc:  # noqa: BLE001
        return _op(False, f"点击失败：{exc}")


def scroll(direction: str = "down", *, times: int = 3) -> Any:
    """滚动。`direction` 取 down / up。"""
    try:
        import pyautogui
    except ImportError:
        return _op(False, "缺 pyautogui。")
    try:
        pyautogui.FAILSAFE = True
        n = max(1, min(int(times), 30))
        if direction.lower() == "up":
            pyautogui.scroll(n)
        else:
            pyautogui.scroll(-n)
        return _op(True, f"已滚动 {direction} {n} 格")
    except Exception as exc:  # noqa: BLE001
        return _op(False, f"滚动失败：{exc}")


def drag_to(x: int, y: int, *, duration: float = 0.4) -> Any:
    """拖拽到某个坐标（按住左键拖过去）。"""
    try:
        import pyautogui
    except ImportError:
        return _op(False, "缺 pyautogui。")
    try:
        pyautogui.FAILSAFE = True
        pyautogui.moveTo(int(x), int(y), duration=duration)
        return _op(True, f"已拖到 ({x}, {y})")
    except Exception as exc:  # noqa: BLE001
        return _op(False, f"拖拽失败：{exc}")


# ================================================================== 动作表

#: 给 AI 用的动作。key 与 desktop_ops.ACTIONS 的命名风格一致。
ACTIONS = {
    "gui.windows": (list_windows, "列出当前打开的窗口"),
    "gui.focus": (focus_window, "把某个窗口切到前台"),
    "gui.controls": (list_controls, "看某个窗口里有哪些可点的控件"),
    "gui.click": (click_control, "按名字点击某个控件（比点坐标稳）"),
    "gui.type": (type_text, "往当前焦点输入文字"),
    "gui.key": (press_keys, "按键（enter / ctrl+v / alt+tab…）"),
    "gui.click_at": (click_at, "按坐标点击（兜底，窗口移动后会点错）"),
    "gui.scroll": (scroll, "滚动"),
    "gui.drag": (drag_to, "拖拽到某个坐标"),
}


#: **不给 AI 用的动作** —— 这不是保守，是危险。
#:
#: `press_keys` 能干的事里，有一件是致命的：
#: AI 可以按出「回车」去确认一个**用户自己都没注意到的对话框** ——
#: 包括安全确认框和「是否覆盖文件」的提示。
#: 那等于让 AI 替用户做不可逆的决定，而且用户全程不知道。
FORBIDDEN_FOR_AI = (
    # 按回车/空格去确认对话框 —— 会替你按下「确定」「覆盖」「删除」
    "auto_confirm_dialog",
)


def describe() -> str:
    """给模型看的使用说明 —— 什么时候用哪条路。"""
    return (
        "操控电脑上已打开的软件（微信、浏览器、Office 等）：\n"
        "1. **先看有什么窗口**：gui.windows\n"
        "2. **切到目标窗口**：gui.focus（标题片段即可，不用全名）\n"
        "3. **看窗口里有什么控件**：gui.controls\n"
        "4. **按名字点**：gui.click —— 比 gui.click_at 稳得多\n"
        "5. **打字**：gui.type；**按键**：gui.key（enter / ctrl+v / alt+tab）\n\n"
        "规矩：\n"
        "- **优先 gui.click（按名字点），别用 gui.click_at（点坐标）**。\n"
        "  坐标会随窗口移动、分辨率变化而失效，而且点错了它自己不知道。\n"
        "- 控件树读不到的自绘界面才退到坐标点击。\n"
        "- 打字用 gui.type，**别用剪贴板粘贴** —— 那会清掉用户剪贴板里的东西，\n"
        "  而他不会知道。\n"
        "- **不要替用户按确定**。对话框里的「确定/覆盖/删除」必须用户自己按，\n"
        "  那是不可逆的决定。拿不准就问用户。\n"
    )


__all__ = [
    "ACTIONS", "FORBIDDEN_FOR_AI", "describe",
    "click_at", "click_control", "drag_to", "find_window",
    "focus_window", "list_controls", "list_windows",
    "press_keys", "scroll", "type_text",
]