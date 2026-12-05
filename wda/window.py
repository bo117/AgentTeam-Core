"""独立应用窗口 —— 控制台不再开在浏览器标签页里。

为什么单开一个进程
------------------
主进程跑 asyncio 事件循环，窗口必须占主线程（pywebview 的要求）。
把它塞进事件循环里等，整个 Agent 会假死 —— 本项目已经吃过一次
「async def 里同步阻塞」的亏。所以窗口单独起进程，主进程只负责拉起它。

两级实现
--------
1. **pywebview + Edge WebView2**：真正的应用窗口，没有地址栏、没有标签页，
   任务栏里是「AgentTeam」。
2. **Edge --app 兜底**：WebView2 不可用时用 Edge 的应用模式，
   同样没有浏览器控件；仍有 Edge 进程，但不给用户一个可乱输网址的地址栏。

托盘与退出
----------
原生窗口关闭到托盘；从托盘退出时通知服务端清理。托盘不可用时仍直接退出。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

TITLE = "AgentTeam"


def _log(msg: str) -> None:
    try:
        root = Path(__file__).resolve().parents[1]
        path = root / "数据" / "日志" / "窗口.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass


def _ask_quit(url: str) -> None:
    """关窗时通知服务端退出。失败不影响关窗。"""

    try:
        body = json.dumps({"uid": "me"}).encode("utf-8")
        req = urllib.request.Request(
            url.rstrip("/") + "/api/quit?uid=me", data=body, method="POST",
            headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=3).read()
    except Exception as exc:  # noqa: BLE001
        _log(f"通知退出失败：{exc}")


def _edge_path() -> str:
    for base in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ):
        if Path(base).is_file():
            return base
    return shutil.which("msedge") or ""


def _edge_app(url: str) -> bool:
    exe = _edge_path()
    if not exe:
        return False
    root = Path(__file__).resolve().parents[1]
    profile = root / "数据" / "窗口"
    profile.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.Popen(  # noqa: S603
            [exe, f"--app={url}", "--window-size=1440,920",
             "--no-first-run", "--no-default-browser-check",
             f"--user-data-dir={profile}"],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        _log(f"已用 Edge 应用模式打开：{url}")
        return True
    except Exception as exc:  # noqa: BLE001
        _log(f"Edge 应用模式失败：{exc}")
        return False


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    url = args[0] if args else "http://127.0.0.1:8848/"
    try:
        import webview
    except Exception as exc:  # noqa: BLE001
        _log(f"没有 pywebview，退回 Edge 应用模式：{exc}")
        return 0 if _edge_app(url) else 1

    try:
        from .desktop import attach_tray, set_app_user_model_id

        set_app_user_model_id()
        window = webview.create_window(
            TITLE, url, width=1440, height=920, min_size=(1024, 700),
            text_select=True,
        )

        attach_tray(window)

        def _closed(*_args: object) -> None:
            _ask_quit(url)

        try:
            window.events.closed += _closed
        except Exception:  # noqa: BLE001
            pass
        webview.start()
        return 0
    except Exception as exc:  # noqa: BLE001
        # WebView2 缺失 / pythonnet 装坏 / 其它 GUI 初始化失败
        _log(f"pywebview 起不来，退回 Edge 应用模式：{exc}")
        return 0 if _edge_app(url) else 1


if __name__ == "__main__":
    raise SystemExit(main())
