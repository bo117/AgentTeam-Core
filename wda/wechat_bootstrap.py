"""微信通道自举：打开程序就把环境查明白，缺的依赖自己装上。

用户原话（2026-10-20）：
    「为什么我连接微信要手动？就不能在打开的一瞬间自动检查环境然后安装」

设计约束（都是被坑出来的）：
1. **不阻塞启动**。检查 + 安装放后台任务里跑，装依赖可能几十秒，
   主界面不能等它 —— 用户打开程序是为了干活，不是为了看进度条。
2. **不碰系统**。只往本项目 venv 里装 Python 包，不装客户端、
   不改注册表、不写系统目录。微信 PC 客户端必须用户自己装好并登录。
3. **失败要说人话**。装不上就留下一条明确的原因和下一步，
   界面能看到，不能变成「点了一下没反应」。
4. **可关**。`wechat_setup.auto_setup=false` 就退回老行为。
5. **不重复试错**。上次失败 6 小时内不再自动重试，避免每次启动都卡半天。

状态是模块级单例 `STATE`，`/api/state` 直接读它给界面用。
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
import time
from pathlib import Path

from .logging_setup import get_logger

log = get_logger("wechat.setup")

#: 微信客户端常见安装位置（4.x 改名 Weixin.exe 了，两个都认）
_CLIENT_CANDIDATES = (
    r"C:\Program Files\Tencent\WeChat\WeChat.exe",
    r"C:\Program Files (x86)\Tencent\WeChat\WeChat.exe",
    r"C:\Program Files\Tencent\Weixin\Weixin.exe",
    r"C:\Program Files (x86)\Tencent\Weixin\Weixin.exe",
)

#: wxauto 依赖的三个包
_PIP_PACKAGES = ("wxauto", "uiautomation", "comtypes")

#: 失败后冷却时间（秒）
_RETRY_COOLDOWN = 6 * 3600

_STATE_FILE = Path(__file__).resolve().parent.parent / "数据" / "微信自检.json"

#: 给界面看的状态。读它的人包括 /api/state 与控制台「微信」面板。
STATE: dict = {
    "phase": "idle",        # idle / probing / installing / enabling / ready / failed
    "detail": "",
    "client_found": False,
    "client_path": "",
    "client_running": False,
    "deps": {},             # 包名 -> True/False
    "missing": [],
    "official": "",         # 官方通道已绑定账号（非空 = 不需要装任何东西）
    "last_attempt": 0.0,
    "updated_at": 0.0,
}


def _has(name: str) -> bool:
    """包在不在。用 find_spec：不执行包的顶层代码，比 import 安全也更快。"""
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def detect_deps() -> dict[str, bool]:
    return {p: _has(p) for p in _PIP_PACKAGES}


def detect_client() -> tuple[bool, str]:
    """微信 PC 客户端装没装。只看文件存在性 —— 不启动它。"""
    for raw in _CLIENT_CANDIDATES:
        if Path(raw).is_file():
            return True, raw
    return False, ""


def client_running() -> bool:
    """微信进程在不在。装好了但没登录，wxauto 同样用不了。

    >> 先试 psutil，再退回 tasklist <<
    tasklist 一次要 200ms 左右（中文 Windows 还要处理 GBK 输出）；
    psutil 遍历 200 个进程只要 11ms。启动流程不该为了「查个进程」花半秒。

    >> 用 tasklist 时不要 text=True <<
    中文 Windows 的输出是 GBK，按 UTF-8 解码会在**读取线程**里抛
    UnicodeDecodeError（控制台一屏 traceback，函数却照样返回结果）。
    直接比字节最稳。
    """
    try:
        import psutil

        for proc in psutil.process_iter(["name"]):
            name = (proc.info.get("name") or "").lower()
            if name in ("wechat.exe", "weixin.exe"):
                return True
        return False
    except Exception:  # noqa: BLE001 - 没装 psutil 或权限不足都退回 tasklist
        pass

    for exe in ("WeChat.exe", "Weixin.exe"):
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {exe}", "/NH"],
                capture_output=True, timeout=6,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if exe.lower().encode() in (out.stdout or b"").lower():
            return True
    return False


def _touch(**kw) -> None:
    STATE.update(kw)
    STATE["updated_at"] = time.time()


def probe() -> dict:
    """只查，不动任何东西。任何启动路径都可以安全调用。"""
    _touch(phase="probing", detail="正在检查微信环境…")
    found, path = detect_client()
    deps = detect_deps()
    missing = [k for k, ok in deps.items() if not ok]
    running = client_running() if found else False
    bound = official_bound()
    # 结论要落在 phase 上 —— 界面上「进行中」和「缺东西」是两回事，
    # 长期停在 probing 会让人以为卡住了。
    if bound:
        # 官方通道已经绑好：这条路不需要任何本地依赖，直接算就绪。
        phase = "ready"
        detail = f"官方通道已绑定（{bound}），不需要安装任何组件。"
    elif missing:
        phase, detail = "need_deps", f"缺依赖：{', '.join(missing)}"
    elif not found:
        phase, detail = "need_client", "没找到微信 PC 客户端"
    elif not running:
        phase, detail = "need_login", "微信没在运行"
    else:
        phase, detail = "ready", "环境齐全"
    _touch(phase=phase, detail=detail, client_found=found, client_path=path,
           deps=deps, missing=missing, client_running=running, official=bound)
    return dict(STATE)


def _cooldown_left() -> int:
    try:
        import json

        data = json.loads(_STATE_FILE.read_text(encoding="utf-8"))
        last = float(data.get("last_attempt") or 0)
    except (OSError, ValueError, TypeError):
        return 0
    left = int(last + _RETRY_COOLDOWN - time.time())
    return max(0, left)


def _record_attempt(ok: bool, why: str) -> None:
    try:
        import json

        _STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _STATE_FILE.write_text(json.dumps({
            "last_attempt": time.time(), "ok": ok, "why": why[:300],
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def install_deps(timeout: int = 300) -> tuple[bool, str]:
    """把缺的包装进**当前解释器**所在的 venv。返回 (成功, 人话)。

    >> 2026-10-20 实测：`wxauto` 已经不能按包名装了 <<
    `pip install wxauto` 返回 `from versions: none`，
    PyPI 的 JSON 直接 404（项目已下架）；退回 GitHub 源
    `git+https://github.com/cluic/wxauto.git` 在国内网络下 clone 超时。
    所以「自动安装」必须准备一条**不需要安装**的路 ——
    官方通道扫码即可，否则用户会卡在「它说自动装，但装不上」。

    这里的策略：先按包名装（镜像里有时还能找到），再报清楚原因。
    不静默、不假装成功。
    """
    missing = [p for p, ok in detect_deps().items() if not ok]
    if not missing:
        return True, "依赖齐全，不用装。"
    _touch(phase="installing", detail=f"正在安装 {', '.join(missing)}…")
    log.info("微信依赖缺失，开始安装：%s", missing)
    cmd = [sys.executable, "-m", "pip", "install",
           "--disable-pip-version-check", "-q", *missing]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        why = (f"安装超时（>{timeout}s）。可以不装 —— 改用「扫码连接」官方通道，"
               f"那条路不需要任何依赖。")
        _touch(phase="need_manual", detail=why)
        _record_attempt(False, why)
        return False, why
    except OSError as exc:
        why = f"装不了：{exc}"
        _touch(phase="need_manual", detail=why)
        _record_attempt(False, why)
        return False, why

    if r.returncode != 0:
        tail = ((r.stderr or r.stdout or "").strip().splitlines() or ["（无输出）"])[-1]
        if "No matching distribution" in tail:
            why = ("wxauto 已从 PyPI 下架，自动安装这条路走不通。"
                   "改用「扫码连接」（官方通道）—— 它不需要安装任何东西。")
        else:
            why = f"pip 退出码 {r.returncode}：{tail[:160]}"
        _touch(phase="need_manual", detail=why)
        _record_attempt(False, why)
        return False, why

    deps = detect_deps()
    still = [k for k, ok in deps.items() if not ok]
    _touch(deps=deps, missing=still)
    if still:
        why = f"装完仍然缺：{', '.join(still)}（可能需要重启程序）"
        _record_attempt(False, why)
        return False, why
    _record_attempt(True, "ok")
    return True, "依赖装好了。"


def official_bound() -> str:
    """官方通道（扫码）绑定到的账号。空串 = 没绑。

    这条路**不需要装任何东西** —— 是 wxauto 不可用时的正解，
    界面上也一直有入口，只是没人告诉用户「先试这个」。
    """
    try:
        from .weixin_scan import bound_account

        return bound_account() or ""
    except Exception:  # noqa: BLE001
        return ""


async def ensure(*, start_adapter=None) -> dict:
    """完整流程：查 →（缺就）装 →（客户端在跑就）启用通道。

    ``start_adapter`` 是一个 async 可调用，负责把 wxauto 通道真正挂起来；
    不传就只改配置，下次启动生效。**任何一步失败都不抛**。
    """
    import asyncio

    from .config import get_config, save_config

    cfg = get_config()
    setup = getattr(cfg, "wechat_setup", None)
    if setup is not None and not setup.auto_setup:
        _touch(phase="off", detail="自动检查已关闭（wechat_setup.auto_setup=false）")
        return dict(STATE)

    probe()
    # 官方通道已绑定 = 微信本来就能用。别再去装 wxauto 折腾用户。
    if STATE.get("official"):
        _touch(phase="ready",
               detail=f"官方通道已绑定（{STATE['official']}），无需安装。")
        return dict(STATE)
    if STATE["missing"]:
        left = _cooldown_left()
        if left > 0:
            _touch(phase="failed",
                   detail=f"{STATE['detail']}；{left // 60} 分钟内不再自动重试")
            return dict(STATE)
        if setup is not None and not setup.auto_pip:
            _touch(phase="failed", detail="缺依赖，但 auto_pip 关着，需要手动装。")
            return dict(STATE)
        await asyncio.to_thread(install_deps, getattr(setup, "pip_timeout", 300))
        probe()

    if not STATE["client_found"]:
        _touch(phase="need_client",
               detail="没找到微信 PC 客户端 —— 装好并登录微信后再打开本程序，"
                      "其余步骤会全自动。")
        return dict(STATE)

    if not STATE["client_running"]:
        _touch(phase="need_login",
               detail="微信装好了但没在运行。登录微信后重启本程序即可自动接上。")
        return dict(STATE)

    if STATE["missing"]:
        return dict(STATE)

    # 依赖齐、客户端在跑 —— 自动打开通道
    if setup is not None and setup.auto_enable and not cfg.adapters.wxauto:
        try:
            save_config({"adapters": {"wxauto": True}})
            cfg.adapters.wxauto = True
            log.info("检测到微信在运行，已自动打开 wxauto 通道")
        except Exception as exc:  # noqa: BLE001
            log.warning("自动打开 wxauto 通道失败：%s", exc)

    if start_adapter is None:
        _touch(phase="ready", detail="环境就绪，下次启动生效。")
        return dict(STATE)

    _touch(phase="enabling", detail="正在接入微信…")
    try:
        ok, why = await start_adapter()
    except Exception as exc:  # noqa: BLE001
        ok, why = False, f"{type(exc).__name__}: {exc}"
    _touch(phase="ready" if ok else "failed",
           detail=(f"微信通道已接入（{why}）。" if ok else f"接入失败：{why}"))
    return dict(STATE)


def snapshot() -> dict:
    """给 /api/state 用的只读快照。"""
    return dict(STATE)
