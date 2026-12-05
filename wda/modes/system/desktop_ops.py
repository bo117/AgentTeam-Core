"""系统控制：打开/关闭软件、看文件、跑命令、截图、看电脑状态。

两条纪律
--------
1. **同步阻塞函数，全部由上层丢进线程池跑**。这里不写 async，
   避免 pyautogui / psutil 阻塞事件循环。
2. **危险动作不自作主张**：本模块只暴露能力，是否放行由 ``security`` 决定。
   需要确认的动作在函数名/白名单里有明确标记。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ...config import OUTBOX_DIR, ROOT
from ...logging_setup import get_logger
from ...security import BlockedError, get_gate
from ...textfmt import (
    INDENT,
    failure,
    file_listing,
    human_size,
    kv_block,
    pad,
    section,
    table,
)

__all__ = ["ACTIONS", "OpResult", "dispatch", "human_size", "normalize_params"]

log = get_logger("system")

IS_WINDOWS = sys.platform.startswith("win")

#: 浏览器别名 -> **按优先级排的候选可执行文件**
#:
#: >> 为什么从 str 改成了 tuple<<
#: 原来是 `"chrome": "chrome.exe"` 一个字符串，于是「浏览器/打开 Chrome」
#: 只有一条路：硬编码某个 exe 名。
#: 本机没装 Chrome 时，`open_app` 一路退化到
#: `cmd /c start chrome.exe` —— 那会弹一个
#: 「Windows 找不到文件 'chrome.exe'」的**系统对话框**。
#: 用户看到的是：一个他没要求过的报错框，
#: 而且不管他点确定还是取消都没用。
#:
#: 现在给每个浏览器多个候选，按本机实际装的挨个试，
#: 全都没有才报错 ——而且报的是**我们的话**，列出装了什么、没装什么。
BROWSER_CANDIDATES: dict[str, tuple[str, ...]] = {
    # Chrome：官方默认装在 Program Files，但 32 位版和
    # 用户级安装（LocalAppData）都见过，只写一个必然漏
    "chrome.exe": (
        "{PF}\\Google\\Chrome\\Application\\chrome.exe",
        "{PF86}\\Google\\Chrome\\Application\\chrome.exe",
        "{LOCAL}\\Google\\Chrome\\Application\\chrome.exe",
    ),
    "msedge.exe": (
        "{PF86}\\Microsoft\\Edge\\Application\\msedge.exe",
        "{PF}\\Microsoft\\Edge\\Application\\msedge.exe",
        "{LOCAL}\\Microsoft\\Edge\\Application\\msedge.exe",
    ),
    "firefox.exe": (
        "{PF}\\Mozilla Firefox\\firefox.exe",
        "{PF86}\\Mozilla Firefox\\firefox.exe",
        "{LOCAL}\\Mozilla Firefox\\firefox.exe",
    ),
}

#: 常见软件的启动别名 -> 实际可执行文件 / 协议
APP_MAP: dict[str, str] = {
    # Windows 内置
    "记事本": "notepad.exe", "notepad": "notepad.exe", "txt": "notepad.exe",
    "计算器": "calc.exe", "calc": "calc.exe", "calculator": "calc.exe",
    "画图": "mspaint.exe", "mspaint": "mspaint.exe", "paint": "mspaint.exe",
    "资源管理器": "explorer.exe", "explorer": "explorer.exe", "文件管理器": "explorer.exe",
    "任务管理器": "taskmgr.exe", "taskmgr": "taskmgr.exe",
    "控制面板": "control.exe", "cmd": "cmd.exe",
    "命令提示符": "cmd.exe", "powershell": "powershell.exe", "终端": "wt.exe",
    "写字板": "write.exe", "截图工具": "snippingtool.exe",
    # 办公
    "excel": "excel.exe", "word": "winword.exe", "ppt": "powerpnt.exe",
    "powerpoint": "powerpnt.exe", "outlook": "outlook.exe", "wps": "wps.exe",
    # 浏览器
    #
    # 「浏览器」不写死成某一个 —— 用户装的可能是 Chrome、Edge 或 Firefox，
    # 写死就是「打开浏览器」在另一种机器上必然失败。
    # 这里给的是**偏好顺序**，实际哪个装了开哪个（见 resolve_browser）。
    "浏览器": "browser", "browser": "browser",
    "edge": "msedge.exe", "edge浏览器": "msedge.exe",
    "chrome": "chrome.exe", "谷歌浏览器": "chrome.exe",
    "firefox": "firefox.exe", "火狐": "firefox.exe",
    # 通讯 / 常用
    "微信": "WeChat.exe", "wechat": "WeChat.exe", "qq": "QQ.exe",
    "钉钉": "DingTalk.exe", "飞书": "Feishu.exe", "腾讯会议": "wemeetapp.exe",
    "网易云音乐": "cloudmusic.exe", "网易云": "cloudmusic.exe",
    "vscode": "code.exe", "code": "code.exe", "pycharm": "pycharm64.exe",
    "steam": "steam.exe", "迅雷": "Thunder.exe",
}

#: 明确拒绝执行的命令特征（二次防线，主防线在 security）
_DEADLY = re.compile(
    r"(format\s+[a-z]:|diskpart|bcdedit|vssadmin|rm\s+-rf\s+/|"
    r"Remove-Item\s+-Recurse\s+-Force\s+[A-Z]:\\?\s*$|cipher\s+/w|"
    r"reg\s+delete\s+HKLM|net\s+user\s+\S+\s+/delete)",
    re.IGNORECASE,
)


@dataclass
class OpResult:
    ok: bool
    text: str = ""
    files: list[str] = field(default_factory=list)
    #: 结构化附加数据，供上层做进一步处理
    data: dict = field(default_factory=dict)

    def as_message(self) -> str:
        return self.text or ("完成。" if self.ok else "执行失败。")


# ------------------------------------------------------------------ 工具


def _env_paths() -> dict[str, str]:
    """程序安装目录的常见环境变量。

    用环境变量而不是硬编码 `C:/Program Files` ——
    Windows 可以装到别的盘上，硬盘写死就等于赌用户没改过。
    """
    return {
        "PF": os.environ.get("PROGRAMFILES", "C:/Program Files"),
        "PF86": os.environ.get("PROGRAMFILES(X86)", "C:/Program Files (x86)"),
        "LOCAL": os.environ.get("LOCALAPPDATA", ""),
    }


def resolve_browser(prefer: str = "") -> tuple[str | None, list[str], bool]:
    """找出本机**真实存在**的浏览器。

    返回 ``(可执行文件路径, 本机已装的浏览器名列表, 点名的那个是否命中)``。

    第三个返回值是给「点名了但没装」这种情况用的：
    用户说「打开 Chrome」而机器上只有 Edge 时，
    **不能默默开 Edge 顶上**—— 那是擅自替换用户的意图。
    正确做法是告诉他「没装 Chrome，已装的是 Edge，要不要开 Edge」，
    让他自己决定。静默替换比报错更糟：他会以为在用 Chrome。
    """
    installed: list[str] = []
    winner: str | None = None
    preferred_hit: str | None = None
    env = _env_paths()

    # 偏好顺序：用户点名的排第一，其余按 Edge / Chrome / Firefox
    order = [prefer] if prefer else []
    order += [n for n in ("msedge.exe", "chrome.exe", "firefox.exe") if n != prefer]

    for name in order:
        for tpl in BROWSER_CANDIDATES.get(name, ()):
            hit = Path(tpl.format(**env))
            if not hit.is_file():
                continue
            label = name.replace(".exe", "")
            if label not in installed:
                installed.append(label)
            if winner is None:
                winner = str(hit)
            if prefer and name == prefer and preferred_hit is None:
                preferred_hit = str(hit)

    # 点名了：只认点名那个，别拿别的顶替
    if prefer:
        return preferred_hit, installed, preferred_hit is not None
    return winner, installed, True


def _decode(raw: bytes) -> str:
    """中文 Windows 的控制台输出是 GBK，先按 utf-8 试，再退 GBK。"""
    for enc in ("utf-8", "gbk", "cp936", "utf-16"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _run(
    args: list[str],
    *,
    shell: bool = False,
    cwd: Path | None = None,
    timeout: int = 60,
) -> tuple[int, str]:
    try:
        p = subprocess.run(
            args,
            shell=shell,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW if IS_WINDOWS else 0,
        )
    except subprocess.TimeoutExpired:
        return 124, f"命令超时（>{timeout}s），已终止。"
    except FileNotFoundError as exc:
        return 127, f"找不到可执行文件：{exc}"
    out = _decode(p.stdout or b"") + _decode(p.stderr or b"")
    return p.returncode, out.strip()


# ------------------------------------------------------------------ 打开 / 关闭


def open_app(target: str, args: list[str] | None = None) -> OpResult:
    """打开软件 / 文件 / 网址。"""
    raw = (target or "").strip()
    if not raw:
        return OpResult(False, "没说要打开什么。")

    # 网址直接交给系统默认浏览器
    if re.match(r"^https?://", raw, re.I):
        if IS_WINDOWS:
            os.startfile(raw)  # noqa: S606
        return OpResult(True, f"已打开 {raw}")

    key = raw.lower().replace(" ", "")
    exe = APP_MAP.get(key) or APP_MAP.get(raw)
    want_args = list(args or [])

    # >> 错误提示自己写着「可以给我可执行文件名（如 code.exe）」，<<
    # >> 但以前 code.exe 也会走到「认不出」—— 只查了 APP_MAP，没把它当可执行名。<<
    # 这里把「纯 ASCII 的可执行名」当候选交给 PATH / _find_exe 去找。
    # 中文描述（「那个聊天软件」）不匹配这个正则，仍然走「认不出」。
    if not exe and re.fullmatch(r"[A-Za-z0-9_.\-]+", raw) and "." in raw:
        exe = raw

    # 目标是一个真实存在的路径 -> 交给 shell 关联程序打开
    p = Path(raw)
    if p.exists():
        if IS_WINDOWS:
            os.startfile(str(p))  # noqa: S606
        return OpResult(True, f"已打开 {p.name}", data={"path": str(p)})

    # ---- 浏览器：只开本机真装了的那个
    #
    # 这一段放在 exe 分支**之前**，因为「浏览器」不是 exe 名，
    # 它是个要现解析的别名。
    if exe == "browser" or exe in BROWSER_CANDIDATES:
        prefer = exe if exe in BROWSER_CANDIDATES else ""
        hit, installed, matched = resolve_browser(prefer)
        want = raw if prefer else "浏览器"

        if hit and matched:
            try:
                subprocess.Popen([hit, *want_args])  # noqa: S603
                return OpResult(True, f"已打开 {Path(hit).stem}")
            except Exception as exc:  # noqa: BLE001
                return OpResult(False, f"启动浏览器失败：{exc}")

        # 点名的没装：**不拿别的顶替**，告诉用户装了什么、让他决定
        if prefer:
            if installed:
                return OpResult(
                    False,
                    f"这台电脑上没装 {want}。\n"
                    f"已装的是：{'、'.join(installed)}。\n"
                    f"要开 {'或'.join(installed)} 的话说一声，或者直接给我完整路径。",
                )
            return OpResult(
                False,
                f"这台电脑上没装 {want}，也没找到其他浏览器。\n"
                f"给我完整路径也行，比如 C:\\...\\xxx.exe。",
            )
        return OpResult(
            False,
            "这台电脑上没找到任何浏览器"
            "（查过 Chrome、Edge、Firefox 的常见安装位置）。\n"
            "给我完整路径也行。",
        )

    if exe:
        # 先试 PATH
        if shutil.which(exe):
            try:
                subprocess.Popen(  # noqa: S603
                    [exe, *want_args],
                    creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                    if IS_WINDOWS
                    else 0,
                )
                return OpResult(True, f"已启动 {raw}")
            except Exception as exc:  # noqa: BLE001
                log.warning("直接启动失败：%s", exc)

        found = _find_exe(exe)
        if found:
            try:
                subprocess.Popen([str(found), *want_args])  # noqa: S603
                return OpResult(True, f"已启动 {raw}")
            except Exception as exc:  # noqa: BLE001
                return OpResult(False, f"启动 {raw} 失败：{exc}")

        # >> 这里原来还有一条 `cmd /c start` 兜底，已删<<
        # 它在 exe 不存在时会让 **Windows 自己弹一个**
        # 「Windows 找不到文件 'chrome.exe'」的对话框。
        # 那是个用户没要求过的系统弹窗，点确定也没用 ——
        # 而且用户看到的是一个英文报错，不是我们的话。
        # 找不到就说找不到，我们自己的话更短也更有用。
        return OpResult(
            False,
            f"没找到 {raw}（{exe}）。\n"
            f"可以给我完整路径，比如 C:\\Program Files\\...\\xxx.exe。",
        )

    return OpResult(
        False,
        f"认不出「{raw}」是什么程序。\n"
        "可以给我可执行文件名（如 code.exe）或完整路径。",
    )


def _find_exe(name: str) -> Path | None:
    """在常见安装目录里找可执行文件。"""
    if not IS_WINDOWS:
        return None
    roots = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs",
        Path(os.environ.get("PROGRAMFILES", "C:/Program Files")),
        Path(os.environ.get("PROGRAMFILES(X86)", "C:/Program Files (x86)")),
        Path(os.environ.get("APPDATA", "")),
    ]
    for root in roots:
        if not root.exists():
            continue
        try:
            for hit in root.rglob(name):
                if hit.is_file():
                    return hit
        except (PermissionError, OSError):
            continue
    return None


def close_app(target: str) -> OpResult:
    """关闭进程。**高危动作**，调用方必须先过安全闸门。"""
    raw = (target or "").strip()
    if not raw:
        return OpResult(False, "没说要关什么。")

    name = APP_MAP.get(raw.lower().replace(" ", ""), raw)

    # 「关掉浏览器」不能靠猜进程名 ——
    # 本机只装了 Edge 时，「关掉浏览器」该关 Edge，
    # 而按字面去杀 chrome.exe 只会得到「没找到那个进程」。
    if name == "browser":
        _, installed, _m = resolve_browser("")
        if not installed:
            return OpResult(False, "这台电脑上没找到浏览器进程。")
        targets = [f"{n}.exe" for n in installed]
    else:
        if not name.lower().endswith(".exe"):
            name += ".exe"
        targets = [name]

    try:
        import psutil  # 延迟导入，模块级 import 会拖慢启动
    except ImportError:
        outs = []
        ok_any = False
        for t in targets:
            rc, out = _run(["taskkill", "/IM", t, "/F"], timeout=30)
            if rc == 0:
                ok_any = True
                outs.append(f"已结束 {t}")
            else:
                outs.append(f"结束 {t} 失败：{out[:200]}")
        return OpResult(ok_any, "；".join(outs))

    want_set = {t.lower() for t in targets}
    killed, denied = [], []
    for proc in psutil.process_iter(["name"]):
        try:
            if (proc.info.get("name") or "").lower() in want_set:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except psutil.TimeoutExpired:
                    proc.kill()
                killed.append(proc.pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            denied.append(getattr(proc, "pid", -1))

    shown = "、".join(targets)
    if killed:
        return OpResult(True, f"已关闭 {shown}（{len(killed)} 个进程）")
    if denied:
        return OpResult(False, f"找到了 {shown} 但没权限关闭，可能要以管理员身份运行。")
    return OpResult(False, f"没有找到正在运行的 {shown}。")


# ------------------------------------------------------------------ 文件


#: 用户嘴里的常见文件夹 -> 真实路径。
#: 用户说「看看桌面上有什么」，不该因为「桌面」不是一个真实相对路径就失败。
_FRIENDLY_DIRS: dict[str, str] = {
    "桌面": "~/Desktop", "desktop": "~/Desktop", "电脑桌面": "~/Desktop",
    "下载": "~/Downloads", "下载文件夹": "~/Downloads", "downloads": "~/Downloads",
    "文档": "~/Documents", "我的文档": "~/Documents", "documents": "~/Documents",
    "图片": "~/Pictures", "照片": "~/Pictures", "pictures": "~/Pictures",
    "音乐": "~/Music", "视频": "~/Videos", "videos": "~/Videos",
    "主目录": "~", "家目录": "~", "home": "~",
    "c盘": "C:/", "d盘": "D:/", "e盘": "E:/", "f盘": "F:/",
}


def _resolve_dir(path: str) -> Path:
    """把用户口语化的目录名解析成真实路径。"""
    raw = (path or "").strip().strip('"').strip("'").replace("\\", "/")
    if not raw:
        return Path.home() / "Desktop"

    low = raw.lower().rstrip("/").rstrip("的")
    hit = _FRIENDLY_DIRS.get(low) or _FRIENDLY_DIRS.get(raw)
    if hit:
        return Path(hit).expanduser()

    # 「桌面的截图」这种说法：取开头的目录关键词
    for key, target in _FRIENDLY_DIRS.items():
        if low.startswith(key) and len(key) >= 2:
            return Path(target).expanduser()

    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = (ROOT / p).resolve()
    return p


def list_dir(path: str = "", *, limit: int = 60) -> OpResult:
    target = _resolve_dir(path)
    # >> 本地工具也要过读闸门 <<
    # 2026-10-20 查出来的：我在 MCP 那边的 read_file 上加了闸门，
    # 但模型换一条路调本地 list_dir / read_text_file 就能照样读整盘 ——
    # 「只在一条路上装锁」等于没装。读闸门是黑名单制（只挡私钥/凭据）。
    try:
        target = get_gate().screen_read_path(str(target))
    except BlockedError as exc:
        return OpResult(False, str(exc))
    if not target.exists():
        return OpResult(
            False,
            f"路径不存在：{target}\n"
            "可以试试说「看看桌面」「看看下载文件夹」。",
        )
    if not target.is_dir():
        return OpResult(False, f"这不是文件夹：{target}")

    try:
        items = sorted(
            target.iterdir(),
            key=lambda p: (not p.is_dir(), p.name.lower()),
        )
    except PermissionError:
        return OpResult(False, f"没有权限读取：{target}")

    dirs: list[str] = []
    files: list[tuple[str, int]] = []
    for p in items[:limit]:
        try:
            if p.is_dir():
                dirs.append(p.name)
            else:
                files.append((p.name, p.stat().st_size))
        except OSError:
            files.append((p.name, 0))

    return OpResult(
        True,
        file_listing(
            str(target), dirs, files,
            total=len(items),
            extra=max(0, len(items) - limit),
        ),
        data={"path": str(target), "count": len(items)},
    )


def read_text_file(path: str, *, lines: int = 60) -> OpResult:
    try:
        lines = max(1, min(5000, int(lines)))
    except (TypeError, ValueError):
        lines = 60
    p = Path(path)
    if not p.is_absolute():
        p = (ROOT / p).resolve()
    # 同 list_dir：本地这条路以前完全没闸门，能直接读私钥。
    try:
        p = get_gate().screen_read_path(str(p))
    except BlockedError as exc:
        return OpResult(False, str(exc))
    if not p.exists() or not p.is_file():
        return OpResult(False, f"文件不存在：{p}")

    size = p.stat().st_size
    if size > 5 * 1024 * 1024:
        return OpResult(False, f"文件太大（{human_size(size)}），先告诉我你要看哪一部分。")

    for enc in ("utf-8", "gbk", "cp936"):
        try:
            content = p.read_text(encoding=enc)
            break
        except (UnicodeDecodeError, LookupError):
            continue
    else:
        return OpResult(False, "这个文件不是纯文本（可能是二进制），我没法直接读。")

    all_lines = content.splitlines()
    head = all_lines[:lines]
    body = "\n".join(head)

    meta = f"{p.name}   {human_size(size)}   {len(all_lines)} 行"
    if len(all_lines) > lines:
        meta += f"   （显示前 {len(head)} 行）"

    return OpResult(True, f"{meta}\n\n```\n{body}\n```", data={"path": str(p)})


def find_files(root: str = "", pattern: str = "*", *, limit: int = 40) -> OpResult:
    base = Path(root).expanduser() if root else Path.home()
    if not base.is_absolute():
        base = (ROOT / base).resolve()
    # 搜索也是「看」的一种：不给闸门的话，搜一遍就能把私钥目录列出来。
    try:
        base = get_gate().screen_read_path(str(base))
    except BlockedError as exc:
        return OpResult(False, str(exc))
    if not base.exists():
        return OpResult(False, f"目录不存在：{base}")

    hits: list[Path] = []
    # >> 说明写的是「文件名里包含的字」，实现却是 rglob <<
    # `rglob("config")` 只找**恰好叫 config** 的文件，
    # 用户说「找 config」永远找不到 config.py —— 2026-10-20 实测。
    # 现在：带通配符的按 glob 走（尊重用户写的模式），
    # 不带通配符的按**子串**走（和说明一致）。
    needle = pattern.strip().lower()
    glob_mode = any(ch in needle for ch in "*?[")
    from ...security import read_denied as _deny_of
    try:
        for p in base.rglob("*"):
            if not p.is_file():
                continue
            # >> 只检查 base 不够 <<：从主目录搜「id_rsa」照样能把
            # .ssh 里的私钥路径列出来。命中路径本身也要过黑名单。
            if _deny_of(p):
                continue
            if glob_mode:
                if not p.match(pattern):
                    continue
            elif needle and needle not in p.name.lower():
                continue
            hits.append(p)
            if len(hits) >= limit * 3:
                break
    except (PermissionError, OSError) as exc:
        log.warning("搜索中断：%s", exc)

    hits.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
    hits = hits[:limit]
    if not hits:
        return OpResult(False, f"在 {base} 下没有匹配 {pattern} 的文件。")

    rows: list[list[str]] = [["修改时间", "大小", "位置"]]
    for p in hits:
        try:
            st = p.stat()
            rel = p.relative_to(base)
            rows.append([
                datetime.fromtimestamp(st.st_mtime).strftime("%m-%d %H:%M"),
                human_size(st.st_size),
                str(rel),
            ])
        except (OSError, ValueError):
            rows.append(["—", "—", p.name])

    return OpResult(
        True,
        f"{base}\n匹配 {pattern} 共 {len(hits)} 个\n\n{table(rows, max_col=[12, 8, 56])}",
        data={"files": [str(p) for p in hits]},
    )


#: 自建回收站。删掉的东西先进这里，随时能捞回来。
RECYCLE_DIR = ROOT / "数据" / "回收站"


def _to_recycle(p: Path) -> OpResult | None:
    """把文件/目录移到回收站。成功返回 OpResult，失败返回 None。

    ## 为什么要自建，而不是用 Windows 回收站

    试过 `SHFileOperationW`(FO_DELETE + FOF_ALLOWUNDO)，实测：
    **返回 2（声称失败），但文件真的被删了**。
    这就是「返回码和实际状态矛盾」—— 按返回码判断会把一次成功的删除
    报成失败，用户以为没删，结果文件已经没了。
    更糟的是它到底进没进系统回收站，**没法从返回值判断**。

    所以自建：目录自己管、清单写清楚、恢复就是移回去。
    丢不了，也不会有「以为没删其实删了」这种事。

    ## 代价

    1. 不占系统回收站的配额（用户自己删的东西不会把它填满）
    2. 跨盘移动改成了复制+删除（大文件慢一点，但可靠）
    3. 恢复要通过本程序（不能直接在资源管理器里翻出来）——
       所以清单里写清楚「怎么捞回来」
    """
    try:
        RECYCLE_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        # 同名文件不撞车：加 4 位随机
        tag = os.urandom(2).hex()
        dest = RECYCLE_DIR / f"{stamp}-{tag}-{p.name}"
        i = 1
        while dest.exists():
            dest = RECYCLE_DIR / f"{stamp}-{tag}-{i}-{p.name}"
            i += 1

        if p.is_dir():
            shutil.move(str(p), str(dest))
            kind = "目录"
        else:
            shutil.move(str(p), str(dest))
            kind = "文件"

        # 写一份清单：光有文件不知道原来叫什么、原来是干什么的
        try:
            meta = RECYCLE_DIR / f"{dest.name}.json"
            meta.write_text(
                json.dumps({
                    "原路径": str(p),
                    "原名": p.name,
                    "类型": kind,
                    "删除时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "怎么恢复": "对 Agent 说「把回收站里的 xxx 恢复」",
                }, ensure_ascii=False, indent=2),
                encoding="utf-8")
        except OSError:
            pass      # 清单写不了不影响删除本身

        return OpResult(
            True,
            f"已移到回收站：{p.name}（{kind}）。"
            f"说「恢复 {p.name}」就能找回来。",
            data={"path": str(p), "recycle": str(dest), "recoverable": True})
    except (OSError, shutil.Error) as exc:
        # 移不动就退回真删 —— 但要说清楚「这次找不回来了」
        log.warning("移到回收站失败，退回真删：%s", exc)
        return None


def _recycle_items() -> list[Path]:
    """回收站里所有项。**文件和目录都算**。

    >> 这里原来只认目录，是我的错 <<
    shutil.move 一个文件过去之后，它在回收站里就**是个文件**，
    不是目录。我按 `d.is_dir()` 过滤，于是「删除成功了但列表是空的」。
    这种失败最糟：动作报告成功，状态查询说没有 —— 用户完全懵了。

    判据：以 `.json` 结尾的是清单，其余都是内容。
    """
    if not RECYCLE_DIR.is_dir():
        return []
    out: list[Path] = []
    for d in RECYCLE_DIR.iterdir():
        if d.suffix == ".json":
            continue                      # 那是清单，不是内容
        if d.name.startswith("."):
            continue
        out.append(d)
    return out


def _find_recycle(key: str) -> list[Path]:
    """按名字找回收站项。**宽松匹配**。

    用户会说「恢复 回收站测试」，而磁盘上是「回收站测试.txt」。
    严格 glob 匹配不上 —— 而用户以为它明明在里面。
    所以：**带不带扩展名都能找到**，全名匹配优先，不唯一再退回包含。
    """
    key = (key or "").strip()
    if not key:
        return []
    items = _recycle_items()
    # 1) 精确（含自动补扩展名）
    for d in items:
        if d.name == key or d.stem == key:
            return [d]
    # 2) 唯一包含
    inc = [d for d in items if key in d.name or key in d.stem]
    return inc


def _read_meta(item_dir: Path) -> dict:
    """读一个回收站项的清单。读不出来返回空 dict（不抛）。"""
    meta = RECYCLE_DIR / f"{item_dir.name}.json"
    if not meta.is_file():
        return {}
    try:
        d = json.loads(meta.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def list_recycle() -> OpResult:
    """列出回收站里有什么，能恢复什么。"""
    if not RECYCLE_DIR.is_dir():
        return OpResult(True, "回收站是空的。")
    items: list[str] = []
    for d in sorted(_recycle_items(), key=lambda x: x.name, reverse=True):
        meta = _read_meta(d)
        items.append(f"  {meta.get('原名', d.name)}　{meta.get('类型', '?')}"
                     f"　删于 {meta.get('删除时间', '?')}")
    if not items:
        return OpResult(True, "回收站是空的。")
    return OpResult(True, f"回收站里有 {len(items)} 项：\n" + "\n".join(items[:30]))


def restore_recycle(name: str) -> OpResult:
    """从回收站恢复。说「恢复 xxx」时走这里。"""
    if not RECYCLE_DIR.is_dir():
        return OpResult(False, "回收站是空的。")
    key = (name or "").strip()
    if not key:
        return OpResult(False, "没说恢复哪个。")
    # >> 这里要去重 <<
    # 第一版写 `hits = glob(...) + glob(...)`，结果同一个文件
    # 被算成 2 个（一次是目录，一次是它的 .json 清单），
    # 于是走「有 2 个同名，说清楚是哪个」——
    # 而那两条列出来**一模一样**，用户根本没法选。
    #
    # 判据：一个回收站项 = 一个目录 + 一个同名 .json。
    # 所以只取目录，再拿清单目录名去读元信息。
    cand_dirs = _find_recycle(key)
    if not cand_dirs:
        return OpResult(False, f"回收站里没有「{key}」。")
    if len(cand_dirs) > 1:
        return OpResult(
            False,
            f"回收站里有 {len(cand_dirs)} 个叫「{key}」的，说清楚是哪个：\n"
            + "\n".join(
                f"  {d.name}"
                + (f"　（{_read_meta(d).get('删除时间', '?')}）" if _read_meta(d) else "")
                for d in cand_dirs[:8]))
    src = cand_dirs[0]
    meta_data = _read_meta(src)
    dest = Path(meta_data.get("原路径") or (ROOT / src.name))
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dest))
        # 清单也一并清掉 —— 留着它下次「回收站里有什么」还会列出已恢复的
        try:
            (RECYCLE_DIR / f"{src.name}.json").unlink()
        except OSError:
            pass
        return OpResult(True, f"已恢复 {dest.name} → {dest}", data={"path": str(dest)})
    except (OSError, shutil.Error) as exc:
        return OpResult(False, f"恢复失败：{exc}")


def make_dir(path: str, *, exist_ok: bool = True) -> OpResult:
    """创建文件夹。

    **为什么必须有这个**（2026-10-15）：
    原来本地工具里只有「看/找/读/删」，**没有创建**。
    于是用户说「在桌面上建个文件夹」，模型只有两条路：
      · 调 `cmd.run` 跑 mkdir —— 要走命令闸门，用户会看到确认弹窗，
        而且模型常常压根不选它（工具清单里没有提示这条）
      · 或者直接说自己做不到
    用户看到的原话就是「做不到」。这不是权限问题，是**能力缺口**。

    `parents=True`：用户说「D:/工作/2026/一季度」时，
    中间目录不存在也应该一次建好，而不是报错让人手动建。
    """
    gate = get_gate()
    p = gate.screen_write_path(path)
    try:
        if p.exists():
            if not p.is_dir():
                return OpResult(False, f"同名文件已经在了：{p}")
            if not exist_ok:
                return OpResult(False, f"已经存在：{p}")
            return OpResult(True, f"已经存在，没动它：{p}")
        p.mkdir(parents=True, exist_ok=True)
    except PermissionError:
        return OpResult(False, f"没有权限建这个文件夹：{p}")
    except OSError as exc:
        return OpResult(False, f"建不了：{exc}")
    return OpResult(True, f"建好了：{p}")


def write_text_file(path: str, content: str = "", *, append: bool = False) -> OpResult:
    """写一个文本文件（父目录不存在就建好）。

    **为什么必须有这个**（2026-10-21，和 make_dir 是同一个病）：
    `ACTIONS` 里有读、找、删、建目录、移动，**唯独没有写文件**。
    用户说「建个 test.txt 写 hello」，模型只有一条路：`cmd.run`
    跑 `mkdir -p ... && echo hello > ...` —— 那是 Unix 语法，
    在 Windows 上必然「命令语法不正确」。用户看到的就是
    「让它正常跑一个任务都跑不了」。

    这不是权限问题，是**能力缺口**：最基础的一件事没有动作可调。
    守卫和 make_dir 一致，走写入闸门（工作区/桌面/文档/下载）。
    """
    gate = get_gate()
    try:
        p = gate.screen_write_path(path)
    except Exception as exc:  # noqa: BLE001 - 闸门拒绝要原样告诉用户
        return OpResult(False, f"这个位置不让写：{exc}")
    try:
        if p.exists() and p.is_dir():
            return OpResult(False, f"同名文件夹已经在了：{p}")
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a" if append else "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content or "")
    except PermissionError:
        return OpResult(False, f"没有权限写这个文件：{p}")
    except OSError as exc:
        return OpResult(False, f"写不进去：{exc}")
    n = len(content or "")
    return OpResult(True, f"写好了：{p}（{n} 字）")


def _is_launcher(p: Path) -> bool:
    """这个文件是不是**桌面启动入口**。

    >> 为什么会咬人<<
    2026-10-15 真的发生过：给模型加了「移动文件」能力之后，
    我自己拿一句「把桌面上的重要文件整理到一个文件夹里」去测它，
    它**真的把 `Agent Team.py` 移进了那个文件夹**——
    桌面入口没了，`脚本/桌面入口自测.py` 直接报 FAIL。

    这不是模型乱来：我让它整理桌面，它照做了。
    **问题在于「桌面入口」对它和对我意义完全不同**：
    对我只是双击启动，对它是「桌面上一个看起来不重要的 .py」。
    所以不能指望模型分辨，必须在动作层挡住。
    """
    return p.name in _LAUNCHER_NAMES and p.suffix.lower() == ".py"


def move_path(src: str, dst: str, *, overwrite: bool = False) -> OpResult:
    """移动 / 重命名。

    **重命名是 `dst` 只有文件名、没有目录** 的情形 ——
    所以这两个用户诉求（移动、重命名）**共用一个动作**，
    不要拆成两个工具让模型去猜区别。

    **启动入口不许移动**：见 `_is_launcher`。
    移走它用户就没法双击启动了，而模型完全看不出这一点。
    """
    gate = get_gate()
    s = gate.screen_move_path(src)
    d = gate.screen_move_path(dst)
    if not s.exists():
        return OpResult(False, f"找不到：{s}")
    if _is_launcher(s):
        return OpResult(False,
                        f"{s.name} 是桌面启动入口，双击它才能打开AgentTeam，"
                        f"不能移走。"
                        f"要挪的话自己拖，这个入口得留在桌面上。")
    if d.exists() and not overwrite:
        return OpResult(False, f"目标已经在了：{d}（要覆盖请明确说「覆盖」）")
    if s == d:
        return OpResult(True, f"源和目标是同一个地方，没动：{s}")
    # >> 自嵌套要提前挡，别指望 shutil 报错 <<
    # `shutil.move(A, A/_t_b)` 会抛
    # 「Cannot move a directory 'A' into itself 'A/_t_b'」——
    # **一整句英文**，用户看完不知道发生了什么。
    # 典型触发方式：模型想「把文件夹挪进它自己建的那个文件夹」。
    try:
        d.relative_to(s)
    except ValueError:
        pass
    else:
        return OpResult(False,
                        f"不能把文件夹搬进它自己里面：{s.name} 是 {d.name} 的上级。"
                        f"换个位置吧。")
    try:
        # 跨盘（移动到 D 盘）shutil.move 会走复制+删除，可能失败一半
        if d.parent and not d.parent.exists():
            d.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(s), str(d))
    except PermissionError:
        return OpResult(False, f"没有权限移动：{exc_msg(s, d)}")
    except (OSError, shutil.Error) as exc:
        return OpResult(False, f"移动失败：{_zh_error(exc)}")
    return OpResult(True, f"已移动：{s.name} → {d}")


#: shutil 的英文报错 -> 中文。**只翻用户会真的撞上的那几个。**
#: 为什么要翻：这一层是面向用户的，英文报错等于让用户猜。
_SHUTIL_ZH: tuple[tuple[str, str], ...] = (
    ("into itself", "不能把文件夹搬进它自己里面"),
    ("Cannot move a directory", "不能把文件夹搬进它自己里面"),
    ("Access is denied", "没有权限（可能被别的程序占用）"),
    ("being used by another process", "正被别的程序占用，关掉那个程序再试"),
    ("No such file or directory", "路径不存在"),
    ("Permission denied", "没有权限"),
    ("Invalid cross-device link", "跨磁盘移动不支持，请直接复制"),
    ("File exists", "目标已经存在"),
)


def _zh_error(exc: Exception) -> str:
    """把英文异常翻成中文；翻不出原样返回（比隐藏好）。"""
    raw = str(exc)
    for needle, zh in _SHUTIL_ZH:
        if needle in raw:
            # 去掉英文原句，只留中文
            return zh
    return raw


def exc_msg(s: Path, d: Path) -> str:
    return f"{s} → {d}"


#: 桌面上「双击才能启动」的文件名。这些不许被移动/重命名。
#:
#: >> 为什么按**文件名**认，不按内容认<<
#: 用户可以改名字（那就用不上了），也可能多个项目各有一个。
#: 名字是唯一稳定的标识 —��� 而误伤的代价是
#: 「用户双击没反应」，而他完全不知道入口被挪走了。
_LAUNCHER_NAMES = frozenset({"Agent Team.py"})


def delete_path(path: str, *, recursive: bool = False) -> OpResult:
    """删除文件/目录。

    >> 默认是「移到回收站」，不是真删 <<
    用户 2026-10-13 明确要求：删除和杀进程**不要每次都问**，
    只有格式化磁盘那种才问。

    那就不能是「不可逆的真删」—— 误删一次用户就找不回来了。
    所以改成移到回收站：可恢复 = 不需要每次拦一下。
    **只有用户明确说「永久删除 / 彻底删掉」才走真删**，那时才要确认。

    范围限制仍由 security 强制（越界直接 BlockedError）。
    """
    gate = get_gate()
    p = gate.screen_delete_path(path)  # 越界直接 BlockedError
    if not p.exists():
        return OpResult(False, f"不存在：{p}")

    if p.is_dir() and not recursive:
        try:
            if any(p.iterdir()):
                return OpResult(False, f"{p.name} 不是空目录。要递归删除请明确说「递归删除」。")
        except PermissionError:
            return OpResult(False, f"没有权限：{p}")

    r = _to_recycle(p)
    if r is not None:
        return r

    # 回收站放不下才真删 —— 这条路要明确说「找不回来了」
    try:
        if p.is_dir():
            shutil.rmtree(p)
        else:
            p.unlink()
    except OSError as exc:
        return OpResult(False, f"删除失败：{exc}")
    return OpResult(
        True,
        f"已永久删除 {p.name}（**没进回收站，找不回来**）",
        data={"path": str(p), "recoverable": False})


# ------------------------------------------------------------------ 截图


def screenshot(*, region: tuple[int, int, int, int] | None = None) -> OpResult:
    """截屏并保存到 outbox，返回文件路径供回传。"""
    OUTBOX_DIR.mkdir(parents=True, exist_ok=True)
    out = OUTBOX_DIR / f"截图_{datetime.now():%Y%m%d_%H%M%S}.png"

    # 首选 mss：比 PIL.ImageGrab 快一个量级，多屏支持也好
    try:
        import mss  # type: ignore

        with mss.mss() as sct:
            mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            area = {
                "left": region[0] if region else mon["left"],
                "top": region[1] if region else mon["top"],
                "width": region[2] if region else mon["width"],
                "height": region[3] if region else mon["height"],
            }
            sct.shot(mon=-1, output=str(out)) if region is None else None
            if region is not None:
                shot = sct.grab(area)
                mss.tools.to_png(shot.rgb, shot.size, output=str(out))
        if out.exists():
            w, h = _png_size(out)
            return OpResult(
                True,
                f"已截屏   {w} × {h}   {human_size(out.stat().st_size)}",
                files=[str(out)],
                data={"path": str(out), "width": w, "height": h},
            )
    except Exception as exc:  # noqa: BLE001
        log.warning("mss 截图失败，回退 PIL：%s", exc)

    # 回退 PIL
    try:
        from PIL import ImageGrab  # type: ignore

        img = ImageGrab.grab(bbox=region)
        img.save(out)
        return OpResult(
            True,
            f"已截屏   {img.width} × {img.height}   {human_size(out.stat().st_size)}",
            files=[str(out)],
            data={"path": str(out), "width": img.width, "height": img.height},
        )
    except Exception as exc:  # noqa: BLE001
        return OpResult(False, failure(f"截图没有成功（{exc}）"))


def _png_size(path: Path) -> tuple[int, int]:
    try:
        import struct

        with path.open("rb") as f:
            head = f.read(24)
        return struct.unpack(">II", head[16:24])
    except Exception:  # noqa: BLE001
        return (0, 0)


# ------------------------------------------------------------------ 系统状态


def system_info() -> OpResult:
    try:
        import psutil  # type: ignore
    except ImportError:
        return OpResult(False, "没装 psutil，读不到系统状态。")

    cpu = psutil.cpu_percent(interval=0.5)
    mem = psutil.virtual_memory()
    boot = datetime.fromtimestamp(psutil.boot_time())
    up = time.time() - psutil.boot_time()

    pairs: list[tuple[str, str]] = [
        ("CPU", f"{cpu:.0f}%   ({psutil.cpu_count()} 核)"),
        ("内存", f"{mem.percent:.0f}%   {human_size(mem.used)} / {human_size(mem.total)}"),
    ]

    for part in psutil.disk_partitions(all=False):
        try:
            u = psutil.disk_usage(part.mountpoint)
            pairs.append((
                f"磁盘 {part.device}",
                f"{u.percent:.0f}%   {human_size(u.free)} 可用 / {human_size(u.total)}",
            ))
        except (PermissionError, OSError):
            continue

    try:
        bat = psutil.sensors_battery()
        if bat:
            plug = "充电中" if bat.power_plugged else "使用电池"
            text = f"{bat.percent:.0f}%   {plug}"
            if bat.secsleft and bat.secsleft > 0:
                text += f"   剩余 {int(bat.secsleft // 60)} 分钟"
            pairs.append(("电池", text))
    except Exception:  # noqa: BLE001
        pass

    h, m = divmod(int(up // 60), 60)
    pairs.append(("开机", f"{boot:%m-%d %H:%M}   已运行 {h} 小时 {m} 分"))

    return OpResult(True, section("电脑状态") + "\n\n" + kv_block(pairs))


def list_processes(*, top: int = 10, sort_by: str = "cpu") -> OpResult:
    try:
        import psutil  # type: ignore
    except ImportError:
        return OpResult(False, "没装 psutil，列不出进程。")

    procs = []
    handles = []
    for p in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            info = p.info
            # PID 0 是「系统空闲进程」—— 它是 CPU 占用的补集，不是真实进程。
            # 列出来会得到「344%」这种让人困惑的数字，直接跳过。
            if info["pid"] == 0:
                continue
            mem = info.get("memory_info")
            procs.append(
                {
                    "pid": info["pid"],
                    "name": (info["name"] or "?")[:30],
                    "mem": mem.rss if mem else 0,
                    "cpu": 0.0,
                }
            )
            handles.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    key = "mem" if sort_by == "mem" else "cpu"

    if key == "cpu":
        # cpu_percent 的语义是「距上次调用的平均占用」，所以第一次调用必然返回 0.0。
        # 必须先空读一次做基线，间隔后再读，否则整张表全是 0（而且排序也是错的）。
        for p in handles:
            try:
                p.cpu_percent(interval=None)
            except Exception:  # noqa: BLE001
                pass
        time.sleep(0.35)
        for p, item in zip(handles, procs):
            try:
                item["cpu"] = p.cpu_percent(interval=None)
            except Exception:  # noqa: BLE001
                item["cpu"] = 0.0

    procs.sort(key=lambda x: x[key], reverse=True)
    procs = procs[:top]

    rows: list[list[str]] = [["进程", "PID", "CPU", "内存"]]
    for pr in procs:
        rows.append([
            pr["name"],
            str(pr["pid"]),
            f"{pr['cpu']:.1f}%",
            human_size(pr["mem"]),
        ])

    head = (
        f"进程占用  按{'内存' if key == 'mem' else 'CPU'}排序，前 {len(procs)} 个"
        + ("（CPU 为单核占比，多核可超 100%）" if key == "cpu" else "")
    )
    return OpResult(
        True,
        head + "\n\n" + table(rows, max_col=[30, 7, 9, 11]),
        data={"processes": procs},
    )


# ------------------------------------------------------------------ 命令行


def run_command(command: str, *, timeout: int = 60, cwd: str = "") -> OpResult:
    """执行命令行。**高危动作**，调用方必须先过安全闸门。"""
    cmd = (command or "").strip()
    if not cmd:
        return OpResult(False, "命令是空的。")

    # 二次防线：即便闸门被绕过，这里也拦一道
    if _DEADLY.search(cmd):
        raise BlockedError(f"这条命令会破坏系统数据，我不执行：\n`{cmd}`")

    if IS_WINDOWS:
        # >> cmd 内建命令把正斜杠当开关 <<
        # 模型常按 Linux 习惯写 `mkdir outputs/审批`，cmd 会报
        # 「命令语法不正确」——实测 dir/mkdir 对 a/b 路径直接失败。
        # 只转换「夹在两段正常字符之间」的 /（路径分隔符），
        # 保留 `/s` `/w` 这类开关和 http:// 里的双斜杠。
        cmd = re.sub(r"(?<=[\w.\u4e00-\u9fff])/(?=[\w.\u4e00-\u9fff])", r"\\", cmd)

    workdir = Path(cwd) if cwd else ROOT
    if IS_WINDOWS:
        args: list[str] = ["cmd", "/c", cmd]
    else:
        args = ["/bin/sh", "-c", cmd]

    rc, out = _run(args, cwd=workdir, timeout=timeout)
    if not out:
        out = "（无输出）"
    if len(out) > 3000:
        out = out[:3000] + f"\n…（输出过长已截断，共 {len(out)} 字符）"

    return OpResult(
        rc == 0,
        f"退出码 {rc}\n\n```\n{out}\n```",
        data={"returncode": rc, "cwd": str(workdir)},
    )


# ------------------------------------------------------------------ 动作注册表

#: 动作名 -> (执行函数, 人类可读说明)。上层据此做参数校验与安全判定。
ACTIONS = {
    "app.open": (open_app, "打开软件/文件/网址"),
    "app.close": (close_app, "关闭进程（高危）"),
    "fs.list": (list_dir, "列出目录"),
    "fs.read": (read_text_file, "读取文本文件"),
    "fs.find": (find_files, "搜索文件"),
    "fs.delete": (delete_path, "删除文件（移到回收站，可恢复）"),
    "fs.mkdir": (make_dir, "创建文件夹"),
    "fs.write": (write_text_file, "写入文本文件（父目录自动建）"),
    "fs.move": (move_path, "移动 / 重命名"),
    "recycle.list": (list_recycle, "看回收站里有什么"),
    "recycle.restore": (restore_recycle, "从回收站恢复文件"),
    "screenshot": (screenshot, "截屏"),
    "sys.info": (system_info, "查看系统状态"),
    "proc.list": (list_processes, "查看进程占用"),
    "cmd.run": (run_command, "执行命令行（高危）"),
}


def _register_gui_actions() -> None:
    """把「电脑操控」那组动作挂进总表。

    单独一个函数而不是直接写在 ACTIONS 里：
    gui_ops 依赖 uiautomation / pyautogui，**可能没装**。
    直接 import 会让整个 desktop_ops 连带崩掉 ——
    连「截屏」「列目录」这些不需要依赖的动作都用不了。
    所以这里只在依赖齐的时候注册，缺了就安静地没有这组能力。

    >> 但「安静」只对缺依赖成立，对代码错误不成立 <<
    第一版这里写 `except ImportError` 就完事，结果我把 gui_ops 里的
    相对导入层级写错了一层（`.logging_setup` → 应该 `...logging_setup`），
    报的是同一个 ImportError，于是**被当成「依赖没装」吞掉了**。

    表现：界面上一句话都没有，用户只看到「怎么没有鼠标键盘能力」，
    而日志里只有一行 info。
    教训：**导入失败有两种，必须分开**：
      - `ModuleNotFoundError` 且模块名确实是第三方库 → 缺依赖，正常降级
      - 其他 ImportError → 是我们自己的代码写错了，必须报出来
    """
    try:
        from . import gui_ops
    except ModuleNotFoundError as exc:
        # 只有「缺的是第三方库」才算正常降级
        missing = getattr(exc, "name", "") or ""
        if missing in ("", "uiautomation", "pyautogui", "win32gui",
                       "win32api", "pyperclip", "win32process"):
            log.info("电脑操控能力未启用（缺 %s）", missing or "依赖")
        else:
            # >> 这一类不是「缺依赖」，是我们代码有问题 <<
            # 再安静下去，功能会一直缺而没人知道原因。
            log.error("电脑操控能力加载失败（这是代码问题，不是缺依赖）：%s", exc)
        return
    except Exception as exc:  # noqa: BLE001
        log.error("电脑操控能力加载出错：%s", exc, exc_info=True)
        return

    try:
        # >> 这里只查「装没装」，不真的 import <<
        # 原来这两行是真 import：pyautogui 一条链带进 mouseinfo → pymsgbox →
        # tkinter（28ms），pyrect → doctest → pdb（62ms），实测启动白扔 ~290ms，
        # 而这段代码只是想知道「能不能注册鼠标键盘动作」。
        # find_spec 只查安装位置，不执行模块代码；真正用到时 gui_ops 里
        # 那些函数级 import 再加载 —— 功能一个不少，冷启动省下来。
        import importlib.util

        for module_name in ("pyautogui", "win32gui"):
            if importlib.util.find_spec(module_name) is None:
                log.info("电脑操控能力未启用（缺依赖）：%s", module_name)
                return
    except (ImportError, ValueError) as exc:
        log.info("电脑操控能力未启用（缺依赖）：%s", exc)
        return
    ACTIONS.update(gui_ops.ACTIONS)
    log.info("电脑操控能力已启用：%d 个动作", len(gui_ops.ACTIONS))


_register_gui_actions()


#: 参数别名 -> 规范名。
#: 两个来源会给出五花八门的参数名：我的规则表、以及 AI 解析的结果。
#: 与其在几十个地方各自对齐，不如在入口统一收敛一次。
_PARAM_ALIASES: dict[str, dict[str, str]] = {
    "cmd.run": {
        "target": "command", "cmd": "command", "command_line": "command",
        "text": "command", "shell": "command", "script": "command",
    },
    "app.open": {"app": "target", "name": "target", "program": "target", "path": "target", "软件": "target"},
    "app.close": {
        "app": "target", "name": "target", "process": "target",
        "path": "target", "软件": "target", "进程": "target",
    },
    "fs.list": {"dir": "path", "directory": "path", "target": "path", "folder": "path", "目录": "path"},
    "fs.read": {"file": "path", "target": "path", "filename": "path", "filepath": "path"},
    "fs.find": {
        "path": "root", "dir": "root", "directory": "root",
        "keyword": "pattern", "name": "pattern", "query": "pattern",
    },
    "fs.delete": {"file": "path", "target": "path", "filepath": "path"},
    "fs.mkdir": {"dir": "path", "directory": "path", "folder": "path",
                "folder_name": "path", "target": "path", "目录": "path", "文件夹": "path"},
    "fs.write": {"file": "path", "filename": "path", "filepath": "path", "target": "path",
                 "文件": "path", "text": "content", "data": "content", "body": "content",
                 "内容": "content"},
    "fs.move": {"file": "src", "from": "src", "source": "src", "old": "src", "原路径": "src",
                "target": "dst", "to": "dst", "dest": "dst", "new": "dst",
                "name": "dst", "renamed": "dst", "新路径": "dst"},
    "screenshot": {"monitor": "region", "area": "region", "screen": "region"},
    "proc.list": {"limit": "top", "n": "top", "count": "top", "sort": "sort_by",
                 "howmany": "top", "个数": "top", "数量": "top"},
    # ---- 2026-10-15 补：这几个动作一个别名都没有 ----
    # 症状：模型用别的说法传参（比如把 limit 叫成 limit_of），
    # 就只得到一句「没有这个参数」，看起来像功能坏了。
    # 为什么漏掉：加动作时只顾着写实现，没同步这张表。
    "sys.info": {},
    "recycle.list": {"dir": "path", "folder": "path"},
    "recycle.restore": {"item": "name", "key": "name", "file": "name",
                        "名字": "name", "文件名": "name", "东西": "name"},
}


def normalize_params(action: str, params: dict) -> dict:
    """把五花八门的参数名收敛到规范名。

    **安全相关：必须在做风险判定之前调用。**
    否则会出现「检查的是 params['command']，实际执行的是 params['target']」
    这种绕过 —— 这不是假设，是踩过的真实缺陷。
    """
    alias = _PARAM_ALIASES.get(action, {})
    out: dict = {}
    for k, v in (params or {}).items():
        key = alias.get(k, k)
        # 同一个规范名被多次赋值时，非空值优先
        if key in out and (out[key] in (None, "", [], {})):
            out[key] = v
        elif key not in out:
            out[key] = v
    return out


# 向后兼容：内部旧调用点
_normalize_params = normalize_params


def dispatch(action: str, params: dict) -> OpResult:
    """按动作名分发。参数名先归一化，再过滤掉动作不认识的键。"""
    entry = ACTIONS.get(action)
    if entry is None:
        return OpResult(False, f"不认识的动作：{action}")

    fn, _desc = entry
    cleaned = normalize_params(action, params or {})

    # 只保留函数签名里真实存在的参数，多余的丢掉而不是报 TypeError
    import inspect

    try:
        sig = inspect.signature(fn)
        accepts_kwargs = any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        if not accepts_kwargs:
            allowed = set(sig.parameters)
            dropped = [k for k in cleaned if k not in allowed]
            if dropped:
                log.debug("动作 %s 忽略多余参数：%s", action, dropped)
            cleaned = {k: v for k, v in cleaned.items() if k in allowed}
    except (TypeError, ValueError):
        pass

    try:
        return fn(**cleaned)
    except BlockedError:
        raise
    except TypeError as exc:
        return OpResult(False, f"动作 {action} 的参数不对：{exc}")
    except Exception as exc:  # noqa: BLE001
        log.error("动作 %s 执行异常：%s", action, exc, exc_info=True)
        return OpResult(False, f"{action} 执行出错：{exc}")
