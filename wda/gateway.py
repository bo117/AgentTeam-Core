"""消息通道（OpenClaw 网关）的启停 —— 程序内版本。

为什么有这个模块
----------------
扫码绑定的最后一步：新账号写进插件凭据之后，**网关要重新启动**才能用上它。
这条链路发生在运行中的程序里（不是桌面启动器），所以逻辑要能在包内调用。

与 工具/启动Agent.py 的关系：那边有一份等价实现，是给桌面快捷方式用的
独立工具（刻意不依赖本包）。两处的参数必须一致 —— node.exe 直起、
CREATE_NO_WINDOW 无窗口、日志写 ``数据/日志/网关.log``。改一处的时候
记得看一眼另一处（文件顶部都有提示）。
"""

from __future__ import annotations

import os
import socket
import subprocess
import time
from pathlib import Path

from .logging_setup import get_logger

log = get_logger("gateway")

#: 网关监听的本地端口
PORT = 18789

APPDATA = Path(os.environ.get("APPDATA", r"C:\Users\Administrator\AppData\Roaming"))
NODE_DIR = Path(r"C:\Program Files\nodejs")
NODE_EXE = NODE_DIR / "node.exe"
OPENCLAW_HOME = APPDATA / "npm" / "node_modules" / "openclaw"
#: 本机「node 同步 spawn + 管道被拦（EBUSY）」的修复补丁
FIX = Path(__file__).resolve().parent.parent / "工具" / "oc-spawn-fix.cjs"


def port_open(port: int = PORT, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def running() -> bool:
    """消息通道是否在跑（端口在听）。"""
    return port_open()


def _known() -> list:
    """现存的网关进程（node.exe + openclaw gateway）。"""
    try:
        import psutil
    except ImportError:
        return []
    out = []
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (p.info["name"] or "").lower()
            cmd = " ".join(p.info["cmdline"] or []).lower()
            if name == "node.exe" and "openclaw" in cmd and "gateway" in cmd:
                out.append(p)
        except Exception:  # noqa: BLE001
            continue
    return out


def start() -> str:
    """启动消息通道（无窗口后台进程）。返回状态词。"""
    if port_open():
        return "already"
    if not NODE_EXE.is_file():
        return "no-node"
    if not (OPENCLAW_HOME / "openclaw.mjs").is_file():
        return "no-openclaw"

    env = dict(os.environ)
    env["PATH"] = str(NODE_DIR) + os.pathsep + env.get("PATH", "")
    if FIX.is_file():
        env["NODE_OPTIONS"] = f"--require={FIX}"

    from .config import LOG_DIR

    log_path = LOG_DIR / "网关.log"
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

    flags = (subprocess.CREATE_NO_WINDOW
             | subprocess.CREATE_NEW_PROCESS_GROUP
             | subprocess.DETACHED_PROCESS)
    try:
        with open(log_path, "ab") as fh:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            fh.write(f"\n===== {stamp} 消息通道启动（程序内） =====\n".encode("utf-8"))
            subprocess.Popen(
                [str(NODE_EXE), "openclaw.mjs", "gateway", "run"],
                env=env,
                cwd=str(OPENCLAW_HOME),
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=subprocess.STDOUT,
                creationflags=flags,
            )
    except OSError as exc:
        log.warning("消息通道启动失败：%s", exc)
        return f"failed:{exc}"
    log.info("消息通道已启动（日志：%s）", log_path)
    return "started"


def restart(wait_release: float = 5.0) -> str:
    """重启消息通道（绑定新账号后用）。返回状态词。

    先杀掉旧进程、等端口释放，再拉起新的。冷启动约 1-2 分钟 ——
    调用方不该阻塞等它就绪，这里只保证「进程已拉起」。
    """
    killed = 0
    for p in _known():
        try:
            p.kill()
            killed += 1
        except Exception:  # noqa: BLE001
            continue

    # 等端口释放（老进程退出 + socket 回收）
    deadline = time.time() + wait_release
    while time.time() < deadline and port_open():
        time.sleep(0.25)

    state = start()
    log.info("消息通道重启：停止 %d 个旧进程，新状态=%s", killed, state)
    return state


__all__ = ["PORT", "port_open", "running", "start", "restart"]
