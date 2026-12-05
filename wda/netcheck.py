"""端口探测与打开浏览器。

为什么值得单独做一个模块
----------------------
uvicorn 撞端口时只吐一行英文：

    ERROR: [Errno 10048] error while attempting to bind on address
    ('127.0.0.1', 8848): 通常每个套接字地址只允许使用一次。

用户看到的是「程序闪一下就没了」或者「一直起不来」，
根本不知道发生了什么、该怎么办。而这个场景**很容易发生**：
上次没关干净、或者双击了两次。

所以启动前先看一眼，把三种情况分别说人话：

    free  端口空着          -> 正常启动
    ours  是我们自己在跑    -> 不报错，直接告诉他打开哪个网址就行
    busy  被别的程序占了    -> 告诉他改端口 / 怎么查是谁
"""

from __future__ import annotations

import os
import socket
import sys
from pathlib import Path

from .logging_setup import get_logger

log = get_logger("netcheck")


def _can_bind(host: str, port: int) -> bool:
    """能不能绑上这个端口。

    这是最快的判据 —— 实测 0.0003 秒，比 connect 快一千倍
    （在装了安全软件的机器上，connect 一个本地端口要 0.3 秒以上）。
    绝大多数情况走这一条就够了。
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind((host, port))
        return True
    except OSError:
        return False


def _accepts_connection(port: int, timeout: float = 0.4) -> bool:
    """有没有东西真的在 accept 连接。

    只探 127.0.0.1 —— 探 0.0.0.0 是非法的连接目标，会一直卡到超时。
    """
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except (OSError, TimeoutError, socket.timeout):
        return False


def port_status(host: str, port: int, allow_lan: bool = False) -> str:
    """返回 ``"free"`` / ``"ours"`` / ``"busy"``。

    三级判据，从最便宜的往上：
      1. 能不能 bind        —— 0.3 毫秒。能绑就是空的，直接结束
      2. 有没有人 accept    —— 绑不上但连不上，说明只是 TIME_WAIT 还没散，
                              这种情况 uvicorn 靠 SO_REUSEADDR 照样能起，算 free
      3. 是不是我们自己     —— 真的有人在听，问一句 /api/status
    """
    if _can_bind(host, port):
        return "free"

    # 绑不上。可能是真被占了，也可能只是上一个进程刚退出、端口还在 TIME_WAIT。
    # 后者不该判成 busy —— 那会导致「关掉立刻重开」被误报成端口冲突。
    if not _accepts_connection(port):
        return "free"

    return "ours" if is_our_instance(port) else "busy"


def _http_get(host: str, port: int, path: str, timeout: float = 0.8) -> str:
    """手写一个极简 HTTP GET，返回响应体。

    为什么不用 urllib.request：实测 import 它要几百毫秒，而这里只是想在启动时
    问一句「这个端口上是不是我们自己」。为了这一句话付那个导入成本不划算。
    只依赖 `socket` —— 它是 C 模块，导入几乎不花时间。
    """
    req = (
        f"GET {path} HTTP/1.0\r\n"
        f"Host: {host}\r\n"
        f"User-Agent: wda-startup-probe\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("ascii")
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(req)
            chunks: list[bytes] = []
            total = 0
            while total < 64 * 1024:
                block = s.recv(8192)
                if not block:
                    break
                chunks.append(block)
                total += len(block)
    except (OSError, TimeoutError, socket.timeout):
        return ""

    raw = b"".join(chunks)
    _, _, body = raw.partition(b"\r\n\r\n")
    return body.decode("utf-8", "replace")


def is_our_instance(port: int, host: str = "127.0.0.1") -> bool:
    """那个监听者是不是我们自己。

    判据是 ``/api/status`` 的响应里有 ``"channel": "local"`` ——
    这是本控制台独有的字段，别的程序不会恰好也这么答。
    """
    body = _http_get(host, port, "/api/status")
    if not body:
        return False
    # 不做完整 JSON 解析，省一层导入；这个字段是我们自己写的，格式固定
    return '"channel"' in body and '"local"' in body


def _app_window_enabled() -> bool:
    """配置里是否要求「独立应用窗口」。读不到配置时按开启处理。"""

    try:
        from .config import get_config

        return bool(getattr(get_config().web, "app_window", True))
    except Exception:  # noqa: BLE001
        return True


def open_app_window(port: int, host: str = "127.0.0.1") -> bool:
    """起一个独立窗口进程（没有标签页、没有地址栏）。

    窗口必须在独立进程里跑：pywebview 要占主线程，而主进程是 asyncio 事件循环。
    返回是否成功拉起。
    """

    try:
        import subprocess

        from .config import ROOT

        url = f"http://{host}:{port}/"
        exe = sys.executable
        pyw = str(Path(sys.executable).with_name("pythonw.exe"))
        if os.path.isfile(pyw):
            exe = pyw
        subprocess.Popen(  # noqa: S603
            [exe, "-m", "wda.window", url],
            cwd=str(ROOT),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        log.info("已打开独立窗口：%s", url)
        return True
    except Exception as exc:  # noqa: BLE001
        log.debug("独立窗口没起来：%s", exc)
        return False


def open_browser(port: int, host: str = "127.0.0.1") -> None:
    """打开控制台。

    默认开**独立应用窗口**；配置里关掉或窗口起不来时才退回浏览器。
    失败不抛异常 —— 双击运行时没有窗口环境也不该影响启动。
    """
    url = f"http://{host}:{port}"
    if _app_window_enabled() and open_app_window(port, host):
        return
    try:
        import webbrowser

        webbrowser.open(url)
        log.info("已为你打开控制台：%s", url)
    except Exception as exc:  # noqa: BLE001
        log.debug("打开浏览器失败（忽略）：%s", exc)


__all__ = ["is_our_instance", "open_app_window", "open_browser", "port_status"]
