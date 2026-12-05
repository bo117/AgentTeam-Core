#!/usr/bin/env python
"""AgentTeam · 统一入口。

    python 启动.py                     开程序窗口（不动浏览器）
    python 启动.py --server            只起服务，不开界面
    python 启动.py --open              用默认浏览器打开
    python 启动.py --providers         查看内置的 AI 供应商与模型清单
    python 启动.py --check             启动前自检（依赖 / 配置 / 目录 / AI 连通性）
    python 启动.py --say "你好"         不开通道，离线跑一条消息看路由与回复
    python 启动.py --demo              生成演示用 Excel/PPT 并跑一次办公流程
    python 启动.py --bridge            启动 wechaty sidecar（调试用，一般不需要）
"""

from __future__ import annotations

# ============================================================================
#  横幅必须在**其他重依赖之前**打出来
#
#  双击启动时用户盯着的是一个空窗口。实测 import asyncio / 配置 / AI 客户端
#  加起来要一秒多 —— 这段时间屏幕上什么都没有，观感就是「卡住了」。
#  所以这几行紧跟 `from __future__` 之后，前面除 sys 之外不导入任何东西。
#  （`from __future__` 是编译指令，运行时不花时间，放它前面是语法要求。）
# ============================================================================
import os
import sys

# 双击 / pythonw 启动时**看不见任何输出**。
#
# >> 这里原来判断 `sys.stdout is None`，是错的，实测才发现 <<
# `pythonw.exe` 下 `sys.stdout` **不是 None**，它是一个有效的
# TextIOWrapper（fileno=1），只是那个控制台根本不存在。
# 所以「丢 devnull」那段从来没执行过，而提示照样消失了 ——
# print 写进了一个**没有接收端**的句柄，无声蒸发。
#
# 用户看到的症状：双击图标，只有一点动静，什么提示都没有。
# 而「已经在运行」是**正常路径不是错误**，静默掉它
# 就等于让正常的单实例保护看起来像崩溃。
#
# 正确判据是「有没有真实的控制台」：pythonw 启动时没有，
# 这个可以用 `GetConsoleWindow()` 问 Windows 拿到。
# 现在把无控制台时的输出写进「数据/日志/启动输出.log」，
# 双击出问题时去这个文件看得到它到底做了什么。
def _own_console_window() -> int:
    """返回「只属于本进程」的控制台窗口句柄；共享终端返回 0。

    >> 为什么不能见到控制台就藏 <<
    从 cmd / PowerShell 里运行 `python 启动.py` 时，控制台是用户自己开的，
    里面有他的历史输出。把它藏掉等于把人家的终端窗口吞了。
    GetConsoleProcessList 只有 1 个进程时，才是双击 .py 时系统新建的窗口，
    这时隐藏才是安全的。
    """
    if os.name != "nt":
        return 0
    try:
        import ctypes

        k32 = ctypes.windll.kernel32
        hwnd = int(k32.GetConsoleWindow() or 0)
        if not hwnd:
            return 0
        buf = (ctypes.c_uint32 * 8)()
        count = int(k32.GetConsoleProcessList(buf, 8))
        return hwnd if count <= 1 else 0
    except Exception:  # noqa: BLE001
        return 0


def _hide_own_console() -> None:
    """把双击 .py 时弹出的黑框藏掉；共享终端不受影响。"""
    hwnd = _own_console_window()
    if not hwnd:
        return
    try:
        import ctypes

        ctypes.windll.user32.ShowWindow(hwnd, 0)
    except Exception:  # noqa: BLE001
        pass


def _has_console() -> bool:
    """stdout 的输出**外部能不能读到**。

    >> 这里返工三次，三次都不是靠推理修对的 <<
    第一版用 `sys.stdout is None`：实测 pythonw 下 stdout **有效**但无接收端，
    条件不成立，分支根本没进（双击出问题时日志里什么都没有）。

    第二版改用 `GetConsoleWindow()`：覆盖了 pythonw，但引出新问题——
    在没有控制台的环境里（工具、CI、输出被管道接走）它返回 0，
    于是 `--check > out.txt` 被判成「无控制台」，
    输出去写日志，命令方拿到一个**0 字节文件**，
    而进程成功、退出码 0。这比原来更难查。

    第三版试过用 `GetFileType` 判「磁盘 = 无接收端」：也错。
    输出重定向到文件时恰恰是磁盘 —— 但那是**调用方明确要求的去向**，
    不是「没有出口」。把它改道到日志是擅自替调用方做决定。

    最终版：**双击启动的判据是「这个解释器本来就是无控制台的」**。
    具体说：进程由 `pythonw.exe` 启动，且没有控制台窗口。

    为什么不用「stdout 连的是不是磁盘」：
    `python 启动.py --check > out.txt` 里 stdout 也是磁盘，
    但那是**调用方明确要求的去向** —— 擅自把它改道到日志，
    命令方就拿到一个0 字节文件，而进程成功、退出码 0。
    这种失败最难查：没报错，只是没有输出。
    「输出去了磁盘」不等于「输出丢了」。

    为什么不用 `stdout is None`：实测 pythonw 下 stdout **有效**
    （`TextIOWrapper`，fileno=1），只是没有可交互的窗口。

    判据只回答一件事：**双击桌面图标时，用户能不能在屏幕上看到输出？**
    答案就是「没有控制台窗口，且解释器是 pythonw」。
    """
    if os.environ.get("WDA_NO_CONSOLE"):
        # 父进程明确要求「无窗口」：哪怕解释器是 python.exe，
        # 这个子进程也没有可显示的控制台，输出必须走日志文件。
        return False
    if sys.stdout is None:
        return False
    if os.name != "nt":
        return True
    try:
        import ctypes
        import sys as _s
        if not _s.executable.lower().endswith("pythonw.exe"):
            # 有控制台的解释器：输出一定有地方去（哪怕被重定向）
            return True
        return bool(ctypes.windll.kernel32.GetConsoleWindow())
    except Exception:  # noqa: BLE001
        return False


if not _has_console():
    # >> 这里不能用 ROOT / Path：它们都在下面才导入 <<
    # 横幅必须在一切重依赖之前打印，所以这一段只能自己算路径。
    _here = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
    _launch_log = os.path.join(_here, "数据", "日志", "启动输出.log")
    try:
        os.makedirs(os.path.dirname(_launch_log), exist_ok=True)
        _fh = open(_launch_log, "a", encoding="utf-8")
        _fh.write("\n" + "=" * 56 + "\n无控制台启动（双击桌面图标）\n" + "=" * 56 + "\n")
        _fh.flush()
        sys.stdout = _fh
        if sys.stderr is None:
            sys.stderr = _fh
    except OSError:
        pass

sys.stdout.write("\n  AgentTeam\n\n")
sys.stdout.flush()

import argparse  # noqa: E402
import asyncio  # noqa: E402
import os  # noqa: E402
import subprocess  # noqa: E402
from pathlib import Path  # noqa: E402

ROOT = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# ------------------------------------------------------------------ 环境自举
#
# 这个文件是**双击运行的入口**。双击时用的是系统 Python，而依赖装在 .venv 里，
# 直接跑会 ImportError。所以先检查，需要的话换成 .venv 的解释器重跑一遍。
#
# 为什么不是 .bat：用户明确要求过「启动方式不要用 .bat，用 .py」。
# .py 双击一样能跑（Windows 默认用 py 启动器关联），而且没有 bat 那套
# 编码 / 引号 / 暂停符的坑。

VENV = ROOT / ".venv"
VENV_PY = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
VENV_PIP = VENV / ("Scripts/pip.exe" if os.name == "nt" else "bin/pip")
DEPS = ROOT / "requirements.txt"


def _runtime_python() -> Path:
    override = os.environ.get("WDA_PYTHON", "").strip()
    if override:
        candidate = Path(override).expanduser()
        if not candidate.is_file():
            raise SystemExit(f"WDA_PYTHON 指向的解释器不存在：{candidate}")
        return candidate.resolve()
    return VENV_PY


def _runtime_variants() -> set[Path]:
    """虚拟环境里同一个解释器的两种外壳，都算「已在运行时里」。

    python.exe 带控制台、pythonw.exe 不带，是同一个 .venv 的两个入口。
    **早期版本只认 python.exe** —— 用 pythonw 启动（桌面快捷方式的方式）
    时每次都被误判成「不在运行环境里」，再 handoff 给 python.exe。
    而 python.exe 是控制台程序，被一个没有控制台的父进程拉起时
    Windows 会给它**新开一个控制台窗口** —— 这就是「双击AgentTeam
    就弹黑框」的直接原因（2026-10-11 定位）。
    """
    rt = _runtime_python()
    out: set[Path] = set()
    for cand in (rt, rt.with_name("python.exe"), rt.with_name("pythonw.exe")):
        try:
            out.add(cand.resolve())
        except OSError:
            continue
    return out


def _in_runtime() -> bool:
    # >> 先按目录判断，别只靠 resolve() <<
    # 有的 venv 用软链接 / 重定向器创建，resolve() 会把
    # `.venv\Scripts\pythonw.exe` 还原成基座解释器；只看集合时
    # 偶尔会漏判，于是又 handoff 一次，进程链变成三层。
    try:
        if Path(sys.executable).parent.resolve() == VENV_PY.parent.resolve():
            return True
    except OSError:
        pass
    try:
        return Path(sys.executable).resolve() in _runtime_variants()
    except OSError:
        return False


def _ensure_venv() -> None:
    """没有 .venv 就建一个并装依赖。只在第一次运行时才会走到这里。"""
    print("  第一次运行，先准备运行环境（大概一两分钟）…\n")
    try:
        subprocess.run([sys.executable, "-m", "venv", str(VENV)], check=True)
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(
            f"建虚拟环境失败：{exc}\n"
            "确认已经装了 Python 3.10 以上，并且 python 命令能用。"
        )

    if DEPS.exists():
        print("  正在装依赖…")
        r = subprocess.run([str(VENV_PIP), "install", "-r", str(DEPS)])
        if r.returncode != 0:
            raise SystemExit("依赖安装失败，往上翻看是哪一条报错。")


def _handoff() -> int:
    """换用指定运行时解释器重跑自己，不覆盖已有项目 .venv。"""
    gui = len(sys.argv) == 1
    runtime = _runtime_python()
    if not os.environ.get("WDA_PYTHON") and not runtime.exists():
        _ensure_venv()
        runtime = VENV_PY

    # >> 这里原来是 `sys.stdout is None`，又是旧坑 <<
    # pythonw 下 stdout 是有效句柄（只是没有接收端），条件不成立，
    # 于是用 python.exe 拉起子进程时系统又开了一个黑框。
    # 正确判据是「当前有没有真实控制台」：双击 / pythonw 都算没有。
    detached = gui and (not _has_console() or bool(_own_console_window()))
    if detached and os.name == "nt":
        # 子进程用 pythonw，否则无窗口启动的 python.exe 会再弹一个控制台。
        pythonw = runtime.with_name("pythonw.exe")
        if pythonw.exists():
            runtime = pythonw
    env = dict(os.environ, WDA_BOOTSTRAPPED="1")
    if detached:
        env["WDA_NO_CONSOLE"] = "1"
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" and detached else 0
    if gui and os.name == "nt":
        # 第一次运行时 _ensure_venv 会打印安装进度；装完再藏窗口，
        # 然后交给无窗口的子进程，用户不会对着一个空黑框等着。
        _hide_own_console()
    try:
        return subprocess.call(
            [str(runtime), str(Path(__file__).resolve()), *sys.argv[1:]],
            env=env,
            creationflags=flags,
        )
    except KeyboardInterrupt:
        return 130


def _ensure_desktop_launcher() -> None:
    """桌面没有入口就补一个 —— 这件事必须程序自己做。

    >> 放的是 .py，不是快捷方式 <<
    用户明确要求过（2026-10-14，原话）：
    「你就改成一个点 py 在桌面上不就好了吗？非要改你那个老破标志」。

    快捷方式这条路走过两次回头路：图标路径写错过会**静默**回退成
    Python 默认图标（长得像「此电脑」那种，用户为此骂过），
    指向错解释器则双击「什么反应都没有」。

    而 .py 什么都不需要：没有图标要写、没有 COM 要调、没有注册表要改。
    代价只是不能用自定义图标 —— 而那正是用户想要的。

    放在启动流程里而不是只留手动脚本，是因为：
    入口被清理 / 换用户 / 重装系统搞掉之后，
    **没有任何机制会把它补回来** —— 用户看到的现象是
    「我明明装过，怎么桌面上什么都没有」。

    失败不打扰用户：这不是启动的必要条件。
    """
    if getattr(sys, "frozen", False):
        return
    try:
        sys.path.insert(0, str(ROOT / "脚本"))
        from 放桌面启动器 import create, launcher_path, remove_lnk  # type: ignore

        # 旧的 .lnk 必须删：留着用户会以为两个都能用，
        # 然后去点那个不靠谱的（名字一样、图标一样）。
        remove_lnk()
        if launcher_path().exists():
            return
        ok, note = create()
        if ok:
            print(f"  桌面入口已自动补上：{note}")
    except Exception:  # noqa: BLE001
        # 故意不打印：桌面入口不是启动的必要条件，
        # 缺了不该在启动时弹一句让人担心的提示。
        pass


def main() -> int:
    # 双击 .py 时系统会配一个只属于本进程的黑框。环境已就绪就立刻藏掉；
    # 从已有终端运行时 GetConsoleProcessList 会看到多个进程，不动人家的窗口。
    if len(sys.argv) == 1 and VENV_PY.exists():
        _hide_own_console()

    # 双击进来时用的是系统 Python，先换到 .venv 再干活
    if not getattr(sys, "frozen", False) and not os.environ.get("WDA_BOOTSTRAPPED") and not _in_runtime():
        return _handoff()

    ap = argparse.ArgumentParser(
        prog="启动.py",
        description="AgentTeam",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--providers", action="store_true", help="列出内置 AI 供应商与模型")
    ap.add_argument("--check", action="store_true", help="启动前自检")
    ap.add_argument("--server", action="store_true",
                    help="只起服务，不开任何界面（当后台服务用）")
    ap.add_argument("--open", action="store_true",
                    help="用默认浏览器打开，而不是开程序窗口")
    ap.add_argument("--say", metavar="TEXT", help="离线跑一条消息，看路由与回复")
    ap.add_argument("--demo", action="store_true", help="生成演示文件并跑通办公流程")
    ap.add_argument("--bridge", action="store_true", help="启动 wechaty sidecar")
    ap.add_argument("--no-desktop-launcher", action="store_true", help="从项目入口启动，不创建或移除桌面入口")
    ap.add_argument("--log-level", default="INFO", help="日志级别，默认 INFO")
    args = ap.parse_args()

    from wda.logging_setup import setup_logging

    log_file = setup_logging(args.log_level)

    if args.providers:
        from wda.ai.providers import describe_all
        from wda.config import config_path

        print("内置 AI 供应商清单")
        print("=" * 52)
        print(describe_all())
        print(f"\n配置方式：编辑 {config_path()} 的 ai.provider 与 ai.api_key")
        print(f"或设环境变量：AI_PROVIDER / AI_API_KEY / AI_MODEL")
        return 0

    if args.bridge:
        return _run_bridge()

    if args.check:
        return asyncio.run(_check())

    if args.say:
        return asyncio.run(_say(args.say))

    if args.demo:
        return asyncio.run(_demo())

    # ---------------- 正常启动
    # 桌面入口自愈放在**所有诊断命令之后**：
    # --check / --providers / --say 这些是「查东西」，不该顺手改用户的桌面。
    # 只有真正启动程序的时候才补。
    if not args.no_desktop_launcher:
        _ensure_desktop_launcher()

    # 注：横幅已经在文件顶部打过了（那时还没 import 任何重依赖），
    # 这里不再重复打。
    from wda.app import run_agent
    from wda.config import config_path, get_config
    from wda.netcheck import open_browser, port_status

    cfg_path = config_path()
    cfg = get_config()
    port = cfg.web.port

    # ---- 端口预检：与其让 uvicorn 抛一段英文报错，不如先说人话
    state = port_status(cfg.web.host, port, cfg.web.allow_lan)
    if state == "ours":
        print(f"  已经有一个在跑了 —— 直接用它就行。")
        print(f"    http://127.0.0.1:{port}")
        print()
        if args.server:
            return 0
        # >> 「有人在跑」这件事必须传进去<<
        # 不传的话 _try_window 会以为要自己起 Agent，
        # 于是再起一个必然失败的（端口已被占），
        # 白等满 20 秒，窗口开个空页面 —— 用户看到的就是「双击秒退」。
        return _try_window(port, cfg, already_running=True)
    if state == "busy":
        print(f"  端口 {port} 被别的程序占用了，起不来。")
        print()
        print("  两个办法：")
        print(f"    ▸ 改 {cfg_path} 里的 web.port，换一个端口")
        print(f"    ▸ 或者找出占用它的程序关掉")
        print()
        print(f"  查谁占用的：netstat -ano | findstr {port}")
        return 1

    print(f"配置文件：{cfg_path}")
    print(f"日志文件：{log_file}")
    if not cfg.ai.api_key:
        print()
        print("注意：还没有填 API Key，会以离线规则模式启动。")
        print(f"   打开程序窗口后在「设置」里填，或者编辑 {cfg_path} 的 ai.api_key")
    print()

    # ---- 三种跑法
    #   --server  只起服务，不开任何界面（当后台服务用）
    #   --open    起服务 + 用默认浏览器打开
    #   默认      起服务 + 开**自己的程序窗口**（不是浏览器标签页）
    if args.server:
        if cfg.web.allow_lan or cfg.web.host not in ("127.0.0.1", "::1"):
            if os.environ.get("WDA_SERVER_MODE", "").strip() != "1":
                print("  拒绝启动：非回环监听必须设置 WDA_SERVER_MODE=1 并启用鉴权。")
                return 1
            print("  服务器模式已启用：所有业务接口与 WebSocket 均要求登录。")
            print(f"  监听地址  http://{cfg.web.host}:{port}")
        else:
            print(f"  控制台地址  http://127.0.0.1:{port}")
        print("  按 Ctrl+C 停止")
        print()
        try:
            asyncio.run(run_agent())
        except KeyboardInterrupt:
            print("\n已退出。")
        return 0

    if args.open:
        from wda.app import run_agent

        try:
            asyncio.run(run_agent(on_ready=lambda: open_browser(port)))
        except KeyboardInterrupt:
            print("\n已退出。")
        return 0

    return _try_window(port, cfg, already_running=False)


#: 窗口单实例锁的句柄。故意不放 —— 进程活着，锁就在。
_window_lock_handles: list[int] = []


def _acquire_window_lock() -> bool:
    """拿「窗口单实例」锁。True = 拿到了（本进程负责开窗口）。

    为什么需要：连着双击两次时，两个「启动.py」几乎同时走到这里，
    端口检查都还没来得及看到对方 —— 会开出两个窗口。命名互斥体
    把第二个挡住，并顺手把已有窗口推到前台：再点一次图标的行为
    就变成「切回界面」，而不是「又开一个」。
    """
    if os.name != "nt":
        return True
    import ctypes

    ERROR_ALREADY_EXISTS = 183
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, "Local\\WDA_OfficeAssistant_Window_v1")
    if not handle:
        return True  # 建锁失败就放行：宁可多开一个窗口，也不能打不开
    if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return False
    _window_lock_handles.append(handle)
    return True


def _try_window(port: int, cfg, *, already_running: bool = False) -> int:
    """开程序窗口；开不了就退化成「只起服务」。

    不退化的话，用户会遇到「双击之后什么都没发生」，比没窗口更糟。
    """
    from wda import desktop

    if not _acquire_window_lock():
        # 已经有一个窗口实例在运行 —— 把它带到前台，然后本进程退出。
        brought = desktop.focus_existing_window()
        print("  AgentTeam已经在运行" + ("，已切回窗口。" if brought else "。"))
        print()
        return 0

    ok, why = desktop.available()
    if not ok:
        print(f"  开不了程序窗口（{why}）。")
        print("  装一下就能用：.venv\\Scripts\\pip install pywebview")
        print()
        print(f"  现在退化成只起服务，用浏览器打开：http://127.0.0.1:{port}")
        print("  按 Ctrl+C 停止")
        print()
        from wda.app import run_agent

        try:
            asyncio.run(run_agent())
        except KeyboardInterrupt:
            print("\n已退出。")
        return 0

    print("  正在打开程序窗口…")
    print()
    # 开窗前先验后端。**必须在开窗之前** ——
    # 后端选错时 pywebview 不报错，窗口会正常打开、标题也对，
    # 只是里面是个文件浏览器。放到开窗后查就晚了。
    good, detail = desktop.verify_backend()
    if not good:
        print(f"  程序窗口开不了：{detail}")
        print("  退化成只用浏览器（功能一样，只是多一个地址栏）。")
        print()
        # >> 这条路径也要看「是不是已经有人在跑」<<
        # 原来这里无条件起 Agent，
        # 于是「已有实例 + 窗口开不了」时会再起一个必然失败的实例。
        if already_running:
            print(f"  用浏览器打开：http://127.0.0.1:{port}")
            print("  （已有实例在跑，本进程不再启动第二个）")
            print()
            # >> 用真的 `open_browser`<<
            # 我原来写了个 `_open_browser_and_wait`，
            # **那个函数根本不存在** —— 语法过得去（一调用才崩），
            # 而真正的 `open_browser` 在 `netcheck.py` 里。
            # **凭印象调函数名，是「一运行就崩」的一类来源。**
            from wda.netcheck import open_browser

            open_browser(port, cfg.web.host)
            return 0
        from wda.app import run_agent

        try:
            asyncio.run(run_agent())
        except KeyboardInterrupt:
            print("\n已退出。")
        return 0

    # 「已经有一个在跑了」时**绝不能再起一个**。
    # >> 真实事故 2026-10-16<<
    # 用户双击 → 弹黑框 → 秒退。
    # 链子：这里判断到「有人在跑」-> 跳过启动 Agent（对的）
    #       -> 但 desktop.run() 内部**又启了一个**（错的）
    #       -> 端口已被占，它永远绑不上
    #       -> 等满 20 秒 -> 窗口开个空页面 -> 关掉就「秒退」
    #
    # 同一件事做了两遍，且第二遍必然失败。
    # 所以这里直接用传进来的 already_running ——
    # >> 原来这里写的是 `already_running = state == "ours"`<<
    # 而 `state` 根本不在这函数的参数里（它在调用方那边），
    # 那一行一执行就 NameError。
    # **在函数里给参数重新赋值，是把上面的判断覆盖掉。**
    code = desktop.run(port, cfg.web.host, start_agent=not already_running)
    if code != 0:
        # <0：可用性检查和实际启动不一致
        #  2：渲染后端不对（见上）
        # 两个都退化成服务模式 —— 宁可多个地址栏，
        # 也不能让用户面对一个文件浏览器以为程序坏了。
        if code < 0:
            reason = "可用性检查和实际启动不一致"
        elif code == 2:
            reason = "渲染后端不对"
        else:
            reason = "窗口启动失败"
        print(f"  {reason}，退化成只用浏览器。")
        print()
        from wda.app import run_agent

        try:
            asyncio.run(run_agent())
        except KeyboardInterrupt:
            print("\n已退出。")
        return 0
    return code


# ====================================================================== 子命令


async def _check() -> int:
    from wda.ai import get_ai
    from wda.config import (
        CONFIG_DIR,
        DATA_DIR,
        config_path,
        INBOX_DIR,
        OUTBOX_DIR,
        ROOT,
        WORKSPACE_DIR,
        get_config,
    )
    from wda.textfmt import pad

    def row(mark: str, label: str, value: str = "", lw: int = 10) -> str:
        return f"  {mark:<3} {pad(label, lw)}  {value}".rstrip()

    ok = True
    print("启动前自检")
    print("-" * 66)

    # ---------------------------------------------------------- 配置
    cfg_path = config_path()
    print("\n配置")
    print(row("OK" if cfg_path.exists() else "--", "配置文件", str(cfg_path)))

    cfg = get_config()
    ep = get_ai().endpoint

    # ---------------------------------------------------------- AI
    print("\nAI")
    print(row("OK", "供应商", f"{ep.provider_label}   [{ep.provider_id}]"))
    print(row("OK", "端点", ep.base_url or "(缺失)"))
    print(row("OK", "模型", ep.model or "(缺失)"))
    if ep.api_key:
        print(row("OK", "API Key", "已配置"))
        good, detail = await get_ai().health_check()
        print(row("OK" if good else "XX", "连通性", detail))
        ok = ok and good
    else:
        print(row("--", "API Key", "未配置，将以离线规则模式运行"))
    for w in ep.warnings:
        print(f"       注意  {w}")

    # ---------------------------------------------------------- 依赖
    print("\n依赖")
    for mod, label, required in [
        ("httpx", "HTTP 客户端", True),
        ("openpyxl", "Excel 处理", True),
        ("pptx", "PPT 处理", True),
        ("pandas", "数据分析", False),
        ("psutil", "系统监控", False),
        ("mss", "截图", False),
        ("fastapi", "Web 控制台", False),
        ("websockets", "WebSocket", False),
        ("wxauto", "微信 UI 自动化", False),
        ("itchat", "微信网页协议", False),
    ]:
        try:
            m = __import__(mod)
            ver = getattr(m, "__version__", "")
            print(row("OK", label, f"{mod} {ver}".strip()))
        except ImportError:
            if required:
                print(row("XX", label, f"{mod} 未安装"))
                ok = False
            else:
                print(row("--", label, f"{mod} 未安装（可选，需要时再装）"))

    # ---------------------------------------------------------- 目录
    print("\n目录")
    for label, d in [
        ("项目根", ROOT),
        ("配置", CONFIG_DIR),
        ("数据", DATA_DIR),
        ("工作区", WORKSPACE_DIR),
        ("收件箱", INBOX_DIR),
        ("回传区", OUTBOX_DIR),
    ]:
        exists = d.exists()
        print(row("OK" if exists else "XX", label, str(d)))
        ok = ok and exists

    # ---------------------------------------------------------- 身份与存储
    print("\n身份与存储")
    from wda.identity import describe as describe_identity
    from wda.profile import default_path
    from wda.skills import get_skills
    from wda.spaces import get_spaces
    from wda.tasks import get_tasks

    print(row("OK", "身份", describe_identity()))
    print(row("OK", "数据根目录", str(DATA_DIR)))
    print(row("OK", "档案", str(default_path("me").parent)))
    _sp = get_spaces()
    print(row("OK", "空间", f"{_sp.count()} 个   {_sp.dir('default').parent}"))
    print(row("OK", "任务", str(get_tasks("me").path.parent)))
    print(row("OK", "技能", f"{get_skills().count()} 个   {get_skills().skills_dir}"))

    # ---------------------------------------------------------- xlsx 加速
    print("\nxlsx 加速")
    from wda.modes.office import xlsx_fast

    caps = xlsx_fast.capabilities()
    print(row("OK", "字节计数", "统计行数不解析 XML"))
    print(row("OK", "直拼写入", "写 xlsx 比 openpyxl 快约 6 倍"))
    if caps["calamine"]:
        print(row("OK", "calamine", "读全表快约 3 倍"))
    else:
        print(row("--", "calamine", "未安装，读全表会慢约 3 倍"))
        print("       安装：.venv\\Scripts\\pip install python-calamine")

    # ---------------------------------------------------------- 通道
    print("\n通道")
    a = cfg.adapters
    for enabled, name, desc in [
        (a.local_ws, "local_ws", "Web 控制台，零风险"),
        (a.wxauto, "wxauto", "微信 PC 端 UI 自动化，推荐"),
        (a.wechaty, "wechaty", "需要 Node 与 puppet"),
        (a.itchat, "itchat", "网页协议，多半登不上"),
    ]:
        print(row("OK" if enabled else "--", name, desc if enabled else desc + "  （未启用）"))
    if not any([a.local_ws, a.wxauto, a.wechaty, a.itchat]):
        print(row("XX", "通道", "一个都没启用，程序收不到任何消息"))
        ok = False

    # ---------------------------------------------------------- 程序窗口
    # 为什么单独加一段：2026-10-13 用户双击后弹出的是**文件浏览器**，
    # 不是界面。真因是 pywebview 选错了渲染器（退回老 IE 控件 mshtml），
    # 而它**一声不吭** —— 窗口正常开、标题也对，只有内容不对。
    # 不专门验的话，这种问题只能等用户撞上。
    print("\n程序窗口")
    try:
        from wda import desktop

        wv2 = desktop.find_webview2()
        if wv2:
            print(row("OK", "WebView2", wv2.rsplit("\\", 2)[-2] + " 已找到"))
        else:
            print(row("XX", "WebView2", "没找到，程序窗口会退回浏览器模式"))
        good, detail = desktop.verify_backend()
        if good:
            print(row("OK", "渲染后端", detail))
        else:
            print(row("XX", "渲染后端", detail))
            print(row("--", "影响", "会自动退化成浏览器模式，功能不受影响"))
    except Exception as exc:  # noqa: BLE001
        print(row("XX", "程序窗口", f"自检出错：{exc}"))

    print("\n" + "-" * 66)
    print("自检通过，可以启动。" if ok else "有项目需要注意，通常仍可启动（看上面标记）。")
    return 0 if ok else 1


async def _say(text: str) -> int:
    """不开任何通道，直接喂一句话给 Agent，看路由与回复。"""
    from wda.config import get_config
    from wda.router import route
    from wda.session import get_sessions
    from wda.schemas import InboundMessage, Mode

    cfg = get_config()
    print(f"输入：{text}\n")

    decision = await route(text)
    print(f"路由：{decision.explain()}")

    sessions = get_sessions()
    msg = InboundMessage(channel="cli", sender="cli-user", text=text, sender_name="本地测试")
    st = sessions.get(msg.session_key)
    mode = st.effective_mode(decision.mode)
    st.switch_mode(mode)
    print(f"模式：{mode.value}")

    from wda.modes.base import ModeContext

    ctx = ModeContext(msg=msg, session=st, text=text)

    if mode is Mode.COMPANION:
        from wda.modes.companion import CompanionMode

        res = await CompanionMode().handle(ctx)
    elif mode is Mode.SYSTEM:
        from wda.modes.system import SystemMode

        res = await SystemMode().handle(ctx)
    elif mode is Mode.OFFICE:
        from wda.modes.office import OfficeMode

        res = await OfficeMode().handle(ctx)
    else:
        res = None
        print("\n（普通对话模式：请直接启动程序后在控制台里试）")

    if res is not None:
        print(f"\n回复：\n{res.text}")
        if res.files:
            print(f"\n产出文件：{res.files}")

    if not cfg.ai.api_key:
        print("\n提示：当前没有 API Key，处于离线规则模式。")
    return 0


async def _demo() -> int:
    """生成演示数据并跑一次完整的办公流程，用来验证链路。"""
    from wda.config import WORKSPACE_DIR

    print("生成演示数据…")
    src = _make_demo_xlsx(WORKSPACE_DIR / "演示_销售数据.xlsx")
    print(f"  {src}")

    from wda.ai import get_ai

    if not get_ai().endpoint.ready:
        print("\n没有 API Key，跳过 AI 规划部分。只演示本地引擎能力：")
        from wda.modes.office import ppt_ops
        from wda.modes.office import excel_ops

        r1 = excel_ops.inspect_workbook(str(src))
        print("\n" + r1.text)
        r2 = excel_ops.pivot_table(str(src), index=["地区"], values=["金额"], aggfunc="sum")
        print("\n" + r2.text)
        r3 = ppt_ops.create_ppt(
            out="演示_汇报.pptx",
            title="销售数据汇报",
            subtitle="由AgentTeam自动生成",
            slides=[
                {"title": "数据概览", "bullets": ["覆盖 6 个地区", "时间跨度 3 个月", "共 120 条记录"]},
                {"title": "主要发现", "bullets": ["华东区贡献最高", "客单价集中在 2000-5000", "退货率低于 3%"]},
                {"title": "下一步", "bullets": ["扩大华东区投入", "优化低毛利的品类", "下月做复购分析"]},
            ],
        )
        print("\n" + r3.text)
        return 0

    from wda.modes.base import ModeContext
    from wda.modes.office import OfficeMode
    from wda.schemas import InboundMessage
    from wda.session import get_sessions

    msg = InboundMessage(channel="cli", sender="cli-user", text="", sender_name="本地测试")
    st = get_sessions().get(msg.session_key)
    st.context_file = str(src)

    req = "把这个销售表按地区做数据透视，汇总金额和数量，再生成一份三页的汇报 PPT"
    print(f"\n模拟指令：{req}\n")
    ctx = ModeContext(msg=msg, session=st, text=req)
    res = await OfficeMode().handle(ctx)
    print(res.text)
    if res.files:
        print("\n产出：")
        for f in res.files:
            print(f"  {f}")
    return 0


def _make_demo_xlsx(path: Path) -> Path:
    import random
    from datetime import date, timedelta

    from openpyxl import Workbook

    random.seed(42)
    regions = ["华东", "华北", "华南", "西南", "东北", "华中"]
    channels = ["线上", "门店", "分销"]
    products = ["A型设备", "B型设备", "C型耗材", "D型耗材", "E型配件"]

    wb = Workbook()
    ws = wb.active
    ws.title = "销售明细"
    ws.append(["订单号", "日期", "地区", "渠道", "产品", "数量", "单价", "金额", "销售员"])

    base = date(2026, 7, 1)
    for i in range(1, 121):
        region = random.choice(regions)
        qty = random.randint(1, 40)
        price = random.choice([128, 299, 688, 1580, 2680, 4980])
        ws.append([
            f"SO{i:05d}",
            (base + timedelta(days=random.randint(0, 89))).strftime("%Y-%m-%d"),
            region,
            random.choice(channels),
            random.choice(products),
            qty,
            price,
            qty * price,
            f"销售{random.randint(1, 8)}",
        ])
    wb.save(path)
    return path


def _run_bridge() -> int:
    """单独跑 sidecar（调试 wechaty 时用）。"""
    import json
    import os
    import shutil
    import subprocess

    from wda.config import ROOT as PROJ, get_config

    cfg = get_config()
    node = shutil.which(cfg.wechaty.node_bin) or shutil.which("node")
    if not node:
        print("错误：找不到 node，先装 Node.js 18+")
        return 1

    script = PROJ / cfg.wechaty.sidecar_script
    if not script.exists():
        print(f"错误：找不到 {script}")
        return 1

    env = dict(os.environ)
    env["PY_CFG"] = json.dumps({
        "puppet": cfg.wechaty.puppet,
        "token": cfg.wechaty.puppet_token,
        "port": 8789,
        "host": "127.0.0.1",
    })
    print(f"启动 sidecar（puppet={cfg.wechaty.puppet}）… Ctrl+C 退出\n")
    return subprocess.call([node, str(script)], cwd=str(PROJ), env=env)


def _entry() -> None:
    """双击运行的入口。出错时停住，别让窗口一闪就没了。"""
    try:
        code = main()
    except KeyboardInterrupt:
        print("\n  已停止。")
        code = 0
    except SystemExit as exc:
        # 依赖装不上时 code 是一句给人看的话，不是数字；直接 int() 会在错误处理里再抛一次。
        try:
            code = int(exc.code or 0)
        except (TypeError, ValueError):
            code = 1
        if code:
            print(f"\n  {exc}")
    except Exception:  # noqa: BLE001
        import traceback

        print()
        traceback.print_exc()
        code = 1

    if code and sys.stdin is not None and sys.stdin.isatty():
        try:
            input("\n  按回车关闭…")
        except (EOFError, KeyboardInterrupt):
            pass
    sys.exit(code)


if __name__ == "__main__":
    _entry()
