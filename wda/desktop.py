"""桌面窗口 —— 用系统 WebView2 把控制台装进一个真正的程序窗口。

为什么不用浏览器标签页
--------------------
用户明确要求过「不要打开浏览器，自己写界面」。标签页上边是地址栏、
旁边是一堆标签、还有书签栏 —— 一眼就看得出是网页；而且混在一堆标签里
找不着，关掉就没了。

pywebview 直接调系统的 **WebView2** 运行时（Windows 10/11 自带），
不用打包 Chromium（那要 100MB+），窗口里也没有浏览器那一套 chrome。
本质上它是个「只有网页内容、没有浏览器外壳」的原生窗口。

线程模型（这块容易搞错）
----------------------
    · pywebview 的 `start()` **必须在主线程**，而且它是阻塞的
    · Agent 需要自己的 asyncio 事件循环，而且 `run_agent()` 里
      `_loop()` 是常驻的

所以只能是：**Agent 跑后台守护线程，窗口占住主线程**。
窗口关掉 -> `start()` 返回 -> main 返回 -> 进程结束，守护线程一起走。

不用「停事件循环再退出」那套：Agent 的状态（任务/档案/记忆/空间）
全是改一次写一次盘，没有未落盘的缓存，直接退出不会丢东西。
"""

from __future__ import annotations

import asyncio
import os
import threading
import time

from .config import ROOT
from .logging_setup import get_logger

log = get_logger("desktop")

#: 窗口默认尺寸。比一般的浏览器窗口窄一点、高一点，像工具不像网页。
DEFAULT_SIZE = (1440, 920)
MIN_SIZE = (1020, 700)

#: 应用图标（.ico）。任务栏、窗口左上角、固定到任务栏后都用它。
ICON = ROOT / "素材" / "AgentTeam.ico"

#: 任务栏身份。不设的话 Windows 把窗口归到 pythonw.exe 名下 ——
#: 任务栏图标是 Python、固定住的也是 Python，一眼就不像个正经软件。
APP_ID = "Bo.OfficeAssistant.Desktop"


def set_app_user_model_id() -> None:
    """给本进程一个独立的任务栏身份（Windows 专属，失败无害）。"""
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except Exception:  # noqa: BLE001
        log.debug("设置任务栏身份失败（忽略）")


_WINDOW_MARK = "AgentTeam.Desktop.Window"


def _window_mark_api():
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetPropW.argtypes = (wintypes.HWND, wintypes.LPCWSTR)
    user32.GetPropW.restype = wintypes.HANDLE
    user32.SetPropW.argtypes = (wintypes.HWND, wintypes.LPCWSTR, wintypes.HANDLE)
    user32.SetPropW.restype = wintypes.BOOL
    user32.RemovePropW.argtypes = (wintypes.HWND, wintypes.LPCWSTR)
    user32.RemovePropW.restype = wintypes.HANDLE
    return user32


def focus_existing_window() -> bool:
    """把已经打开的「AgentTeam」窗口带到前台。找不到返回 False。

    用途：用户再次双击桌面图标时，不要再开一个窗口 —— 切回已有界面。
    """
    try:
        import win32con
        import win32gui
        user32 = _window_mark_api()
    except (ImportError, OSError):
        return False

    hits: list[int] = []

    def _collect(hwnd, _extra):
        try:
            title = win32gui.GetWindowText(hwnd) or ""
            # 隐藏到托盘的窗口只能按原生窗口标记找，不能匹配浏览器标题。
            if user32.GetPropW(hwnd, _WINDOW_MARK) or (
                win32gui.IsWindowVisible(hwnd) and title == "AgentTeam"
            ):
                hits.append(hwnd)
        except Exception:  # noqa: BLE001
            return

    try:
        win32gui.EnumWindows(_collect, None)
    except Exception:  # noqa: BLE001
        return False

    if not hits:
        return False

    hwnd = hits[0]
    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        elif not win32gui.IsWindowVisible(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
        win32gui.SetForegroundWindow(hwnd)
    except Exception:  # Windows 可能拒绝抢占前台
        log.debug("恢复已有窗口未完全成功", exc_info=True)
    return True


def attach_tray(window) -> None:
    """在 WinForms 窗口线程上注册系统托盘，失败时保留原关闭行为。"""
    if os.name != "nt":
        return

    def setup() -> None:
        form = window.native
        tray = menu = icon = None
        owns_icon = exiting = False
        registered = False
        hwnd = None
        user32 = None
        try:
            from System.Drawing import Icon, SystemIcons
            from System.Windows.Forms import (
                CloseReason, ContextMenuStrip, FormWindowState, NotifyIcon,
                ToolStripMenuItem, MouseButtons,
            )

            def show(*_) -> None:
                form.Show()
                if form.WindowState == FormWindowState.Minimized:
                    form.WindowState = FormWindowState.Normal
                form.Activate()

            def exit_app(*_) -> None:
                nonlocal exiting
                exiting = True
                form.Close()

            def hide_on_close(_sender, event) -> None:
                if registered and not exiting and event.CloseReason == CloseReason.UserClosing:
                    form.Hide()
                    event.Cancel = True

            def dispose(*_) -> None:
                nonlocal registered
                if not registered:
                    return
                registered = False
                if user32 is not None and hwnd is not None:
                    user32.RemovePropW(hwnd, _WINDOW_MARK)
                tray.Dispose()
                menu.Dispose()
                if owns_icon:
                    icon.Dispose()

            tray = NotifyIcon()
            menu = ContextMenuStrip()
            open_item = ToolStripMenuItem("打开 AgentTeam")
            exit_item = ToolStripMenuItem("退出 AgentTeam")
            open_item.Click += show
            exit_item.Click += exit_app
            menu.Items.Add(open_item)
            menu.Items.Add(exit_item)
            if ICON.is_file():
                icon = Icon(str(ICON))
                owns_icon = True
                form.Icon = icon
            else:
                icon = SystemIcons.Application
            tray.Icon = icon
            tray.Text = "AgentTeam"
            tray.ContextMenuStrip = menu

            def on_click(_sender, event) -> None:
                if event.Button == MouseButtons.Left:
                    show()

            tray.MouseClick += on_click
            form.FormClosing += hide_on_close
            form.FormClosed += dispose
            tray.Visible = True
            registered = True
            log.info("系统托盘已注册（图标 %s）", "自带" if ICON.is_file() else "系统默认")
            try:
                user32 = _window_mark_api()
                hwnd = form.Handle.ToInt64()
                if not user32.SetPropW(hwnd, _WINDOW_MARK, 1):
                    log.warning("未能标记托盘窗口；可从托盘恢复")
            except Exception:
                log.debug("未能标记托盘窗口", exc_info=True)
        except Exception:
            log.warning("无法创建系统托盘；关闭仍会退出", exc_info=True)
            if tray is not None:
                tray.Dispose()
            if menu is not None:
                menu.Dispose()
            if owns_icon:
                icon.Dispose()

    window.events.before_show += setup


def available() -> tuple[bool, str]:
    """pywebview 能不能用。返回 (能不能, 说明)。"""
    try:
        import webview  # noqa: F401
    except ImportError:
        return False, "没装 pywebview"
    except Exception as exc:  # noqa: BLE001
        return False, f"pywebview 载入失败：{exc}"
    return True, ""


def wait_for_server(port: int, host: str = "127.0.0.1",
                    timeout: float = 20.0) -> bool:
    """等控制台真的能访问了再开窗口。

    不等的话会先弹出一个「无法访问」的白窗口，很难看。
    """
    from .netcheck import is_our_instance

    deadline = time.time() + timeout
    while time.time() < deadline:
        if is_our_instance(port, host):
            return True
        time.sleep(0.12)
    return False


def start_agent_thread(ready: threading.Event) -> threading.Thread:
    """把 Agent 丢到后台线程里跑。`ready` 在通道全部就绪时被 set。"""
    from .app import run_agent

    def runner() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(run_agent(on_ready=ready.set))
        except Exception as exc:  # noqa: BLE001
            log.error("Agent 线程异常退出：%s", exc, exc_info=True)
            ready.set()          # 别让主线程一直等
        finally:
            try:
                loop.close()
            except Exception:  # noqa: BLE001
                pass

    t = threading.Thread(target=runner, daemon=True, name="wda-agent")
    t.start()
    return t


#: WebView2 运行时可能装在哪。pywebview 自己靠读注册表判断，
#: 而注册表在受限环境下读不到 —— 它**不报错**，只是默默退回
#: IE 控件（mshtml），那个控件渲染不了现代 JS，
#: 表现出来就是一个 Windows 文件浏览器。
#: 所以这里主动探测文件路径，显式告诉 pywebview。
WEBVIEW2_GLOBS = (
    r"C:\Program Files (x86)\Microsoft\EdgeWebView\Application\*\msedgewebview2.exe",
    r"C:\Program Files\Microsoft\EdgeWebView\Application\*\msedgewebview2.exe",
)


def find_webview2() -> str:
    """找到 WebView2 运行时的可执行文件。找不到返回空串。

    为什么必须自己找：pywebview 的 `winforms` 平台靠**读注册表**决定
    用不用 Chromium（`winforms.py` 里的 `_is_chromium()`）。
    注册表读不到时它返回 False，于是选 `mshtml`（老 IE 控件）——
    **整条链路一声不吭**，窗口正常打开，标题也对，
    但里面是个文件浏览器。

    >> 这就是 2026-10-13「双击弹出文件浏览器」的真因 <<
    """

    import glob

    for pat in WEBVIEW2_GLOBS:
        hits = sorted(glob.glob(pat))
        if hits:
            # 版本号大的排前面（目录名形如 154.0.4258.62）
            hits.sort(key=lambda p: _ver_key(p), reverse=True)
            return hits[0]
    return ""


def _ver_key(path: str) -> tuple:
    """从路径里抠出版本号，用来排序。抠不出就排最后。"""
    import re

    m = re.search(r"Application[\\/](\d+)\.(\d+)\.(\d+)\.(\d+)", path)
    if not m:
        return (0, 0, 0, 0)
    return tuple(int(x) for x in m.groups())   # type: ignore[return-value]


def setup_webview2_env() -> str:
    """把探测到的 WebView2 路径写进环境变量，供 pywebview 使用。

    返回实际设置的路径（没设置成空串）。
    """
    import os

    path = find_webview2()
    if not path:
        return ""
    # 只在没设过的时候设，别覆盖用户自己的指定
    os.environ.setdefault("WEBVIEW2_RUNTIME_PATH", path)
    os.environ["WEBVIEW2_RUNTIME_PATH"] = path
    return path


def verify_backend() -> tuple[bool, str]:
    """开窗口前先验一次后端选对没。

    为什么单独做：后端选错时 pywebview **不报错、不抛异常**，
    窗口会正常打开、标题也对，只是内容是个文件浏览器。
    那种失败从外面完全看不出来，只能靠提前问一句。

    >> 这里踩了三次坑，都值得记 <<
    1. 第一版写 `initialize()` 不传参 —— 它照样选 winforms。
       **自检必须用和真实启动完全一样的参数。**
    2. 第二版传 `forced_gui='edgechromium'` —— 读源码才发现
       pywebview 6.2.1 的 Windows 分支**根本不认这个值**，
       只有 `'qt'` 是特例，其他一律走 winforms。
       **不要假设 API 语义，要读实现。**
    3. 第三版才知道真正的问题在 winforms **内部**：
       它靠 `is_chromium` 决定用 edgechromium 还是 mshtml，
       而那个判断依赖注册表。所以正解是设 `WEBVIEW2_RUNTIME_PATH`。

    这三条合起来说明一件事：**自检必须验「真实启动会走的路径」，
    而不是验「我以为的那条路径」。**
    """
    try:
        import sys

        import webview  # noqa: F401

        mod = sys.modules.get("webview.guilib")
        if mod is None:            # 还没 import 过
            import webview.guilib  # noqa: F401
            mod = sys.modules.get("webview.guilib")
        if mod is None:
            return False, "pywebview 的后端探测模块没载入"

        # 先告诉 pywebview WebView2 在哪 —— 这一步是关键
        wv2 = setup_webview2_env()
        if not wv2:
            return False, (
                "找不到 WebView2 运行时。装一下再试："
                "https://developer.microsoft.com/microsoft-edge/webview2/"
            )

        # 回到「还没探测过」的干净状态，否则复用了上次的结论
        mod.guilib = None
        if hasattr(mod, "forced_gui_"):
            mod.forced_gui_ = None

        got = mod.initialize()
        if got is None:
            return False, "pywebview 没选中任何后端"
        name = getattr(got, "__name__", str(got))

        # 光看平台模块不够 —— winforms 下面还有 edgechromium / mshtml / cef 三档。
        # 真正要验的是**渲染器**，不是平台。
        renderer = getattr(got, "renderer", "")
        if "winforms" in name and renderer != "edgechromium":
            return False, (
                f"渲染器选错了：{name} 下的渲染器是 {renderer or '（未知）'}。"
                f"mshtml 是老 IE 控件，渲染不了现代页面，"
                f"会显示成文件浏览器。需要 edgechromium。"
            )
        return True, f"{name} / {renderer}"
    except Exception as exc:  # noqa: BLE001
        return False, f"后端自检出错：{exc}"


def pick_gui() -> str:
    """传给 `webview.start(gui=...)` 的值。

    >> 不要试图在这里写 'edgechromium' <<
    pywebview 6.2.1 的 `guilib.py` Windows 分支只认 `'qt'` 作特例，
    写别的（包括 'edgechromium'）一律走 winforms 平台。
    **edgechromium 是 winforms 平台内部选的渲染器，不是顶层后端。**

    所以这里必须传 None（让它自己探），
    真正的控制点是在 `setup_webview2_env()` 里设好环境变量。
    """
    return ""


def run_window(url: str, *, title: str = "AgentTeam",
               size: tuple[int, int] = DEFAULT_SIZE) -> int:
    """开一个原生窗口指向控制台。**这个调用会阻塞到窗口关闭。**

    返回进程退出码。
    """
    ok, why = available()
    if not ok:
        return -1

    # 后端不对就别开了 —— 开了只会让人看见一个文件浏览器，
    # 还以为程序坏了。
    good, detail = verify_backend()
    if not good:
        log.error("渲染后端不对：%s", detail)
        return 2
    log.info("渲染后端：%s", detail)

    # 任务栏身份要在窗口创建前设置，Windows 才认。
    set_app_user_model_id()

    import webview

    window = webview.create_window(
        title, url,
        width=size[0], height=size[1],
        min_size=MIN_SIZE,
        text_select=True,      # 允许选中文字（否则用户复制不了回复）
        confirm_close=False,
    )

    attach_tray(window)

    def _on_closed() -> None:
        log.info("窗口已关闭，退出。")

    try:
        window.events.closed += _on_closed
    except Exception:  # noqa: BLE001 - 老版本没有 events
        pass

    log.info("打开程序窗口：%s", url)
    try:
        # 窗口与任务栏图标。文件缺失也不影响启动，只是回到默认图标。
        extra = {"icon": str(ICON)} if ICON.is_file() else {}
        # gui 传空串 = 交给 pywebview 自己探。
        # 真正的开关是 WEBVIEW2_RUNTIME_PATH（见 pick_gui 的说明）。
        gui = pick_gui()
        from .config import DATA_DIR
        kwargs = dict(extra, private_mode=False, storage_path=str(DATA_DIR / "桌面浏览器"))
        if gui:
            kwargs["gui"] = gui
        webview.start(**kwargs)
    except Exception as exc:  # noqa: BLE001
        log.error("窗口启动失败：%s", exc)
        return 1
    return 0


def run(port: int, host: str = "127.0.0.1", *,
        size: tuple[int, int] = DEFAULT_SIZE,
        wait: float = 20.0,
        start_agent: bool = True) -> int:
    """完整的桌面模式：后台起 Agent，主线程开窗口。

    返回 0 正常，1 窗口起不来，-1 pywebview 不可用（调用方据此回退）。

    >> ``start_agent=False``：端口已经有人在用了 <<
    用户 2026-10-16 双击弹黑框秒退 —— 真因在这里：

        启动.py 判断到「已经有一个在跑了」-> 跳过启动 Agent
          -> 调 run()开窗口
            -> run() 内部 **又启了一个 Agent**
              -> 端口已被占，它永远绑不上
                -> ready 事件永远不置位
                  -> 白等满 20 秒 -> 窗口开个空页面

    而 `启动.py` 的判断是对的（确实有人在跑），
    **`run()` 却又启了一个** —— 同一件事做了两遍，
    且第二遍必然失败。

    所以这里要能说清「Agent 不用你起」。
    """
    ok, why = available()
    if not ok:
        log.warning("桌面窗口不可用（%s）", why)
        return -1

    ready = threading.Event()
    if start_agent:
        start_agent_thread(ready)

        if not ready.wait(timeout=wait):
            log.warning("Agent 启动超时（%.0fs），仍尝试开窗口", wait)
    else:
        # >> 不是我们的进程，但端口是通的，照样算就绪<<
        # 不置位的话下面会白等一个 timeout。
        ready.set()
        log.info("端口已有实例在跑，本进程不再起 Agent")

    url = f"http://{host}:{port}"
    if not wait_for_server(port, host, timeout=8.0):
        log.warning("控制台还没就绪，先开窗口，页面会自动重连")

    return run_window(url, size=size)


__all__ = [
    "APP_ID",
    "DEFAULT_SIZE",
    "ICON",
    "MIN_SIZE",
    "available",
    "focus_existing_window",
    "run",
    "run_window",
    "set_app_user_model_id",
    "start_agent_thread",
    "wait_for_server",
]
