from __future__ import annotations

import argparse
import base64
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import tempfile
import time
import urllib.request
import urllib.parse
import webbrowser
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

VERSION = "0.7.3"
INSTALLER_REVISION = 7
DEVELOPER_URL = os.environ.get("AGENTTEAM_DEV_URL", "")
APP_NAME = "Agent Team"
MIN_FREE_BYTES = 5 * 1024 ** 3
CONTACT_EMAIL = "https://github.com/bo117/AgentTeam/issues"

USER_AGREEMENT = f"""AgentTeam 用户协议

更新日期：2026-11-27

1. 协议范围
本协议适用于 AgentTeam Windows 桌面软件及其安装、更新和卸载。安装或使用本软件即表示你已阅读并同意本协议。

2. 使用许可
我们授予你非独占、不可转让的使用许可，仅用于你自身或你所授权主体的日常办公、研发和自动化任务。

3. 用户责任
你应合法使用本软件，不得利用本软件从事违法活动、侵犯他人权益、绕过安全控制或损害第三方系统。你应自行保管 API Key、账号凭据和敏感数据。

4. 数据与隐私
软件默认在本机运行。配置、日志、任务和模型调用记录由用户自行管理；使用第三方模型服务时，相关请求会发送到你所配置的服务商。详细说明见《隐私政策》。

5. 更新与卸载
你可以随时停止使用并卸载本软件。更新和卸载保留现有配置、会话和任务数据。

6. 免责声明
本软件按“现状”提供。我们不对第三方模型、网络、系统组件或外部服务导致的可用性作保证。重要操作前请自行备份并复核结果。

7. 联系我们
意见反馈或合作：{CONTACT_EMAIL}
"""

PRIVACY_POLICY = f"""AgentTeam 隐私政策

更新日期：2026-11-27

1. 我们处理哪些信息
本软件主要在本机处理你主动提供的任务内容、文件、配置、日志和模型供应商信息。我们不会主动收集与本软件使用无关的个人信息。

2. 信息存储位置
默认配置位于安装目录的“配置”文件夹；任务、记忆、日志等数据默认位于 D:\\AgentTeamData。你可以在配置文件中修改数据目录。

3. 模型请求
当你配置并调用第三方模型时，任务内容会按你的配置发送到相应模型服务商。请勿在未授权的情况下发送个人敏感信息、商业机密或受监管数据。

4. API Key 与凭据
API Key 由用户在本机设置中填写或通过环境变量传入。安装包不包含任何 API Key。软件不会将 Key 写入下载包或用于与软件功能无关的用途。

5. 日志与诊断
本地日志用于排查问题和恢复任务。日志可能包含任务摘要、工具调用和错误信息，但不会主动记录密码、授权码等凭据。

6. 数据共享与出售
我们不会出售你的个人信息，也不会将本机数据用于广告画像。

7. 你的选择
你可以随时删除本机数据、清除模型配置、卸载软件或停止使用。卸载时配置会备份到用户目录，你可以手动彻底删除。

8. 联系我们
隐私相关问题请联系：{CONTACT_EMAIL}
"""


def payload_dir() -> Path:
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1] / "dist"))
    return root / "payload"


def payload_size() -> int:
    total = 0
    for path in payload_dir().rglob("*"):
        if path.is_file():
            try:
                total += path.stat().st_size
            except OSError:
                pass
    return total


def default_install_dir() -> Path:
    if os.name == "nt":
        import winreg
        try:
            key_path = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\AgentTeam"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                existing = Path(winreg.QueryValueEx(key, "InstallLocation")[0])
            if existing.is_absolute() and (existing / "AgentTeam.exe").is_file():
                return existing
        except (OSError, TypeError):
            pass
    preferred = Path("D:/") / "AgentTeam"
    if preferred.parent.exists() and shutil.disk_usage(preferred.parent).free >= MIN_FREE_BYTES:
        return preferred
    candidates = []
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        drive = Path(f"{letter}:/")
        if drive.exists():
            try:
                candidates.append((shutil.disk_usage(drive).free, drive))
            except OSError:
                continue
    if not candidates:
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "Programs" / "AgentTeam"
    return max(candidates)[1] / "AgentTeam"


def app_is_running() -> bool:
    try:
        result = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq AgentTeam.exe", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return "AgentTeam.exe" in (result.stdout or "")
    except (OSError, subprocess.SubprocessError):
        return False


def desktop_dir() -> Path:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
            value, _ = winreg.QueryValueEx(key, "Desktop")
        return Path(os.path.expandvars(value))
    except Exception:
        return Path.home() / "Desktop"


def create_shortcut(path: Path, target: Path, working_dir: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update(AT_LINK_PATH=str(path), AT_LINK_TARGET=str(target), AT_LINK_DIR=str(working_dir))
    subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
        "$ErrorActionPreference='Stop'; $s=New-Object -ComObject WScript.Shell; "
        "$l=$s.CreateShortcut($env:AT_LINK_PATH); $l.TargetPath=$env:AT_LINK_TARGET; "
        "$l.WorkingDirectory=$env:AT_LINK_DIR; $l.IconLocation=$env:AT_LINK_TARGET+',0'; "
        "$l.Description='AgentTeam'; $l.Save()"], env=env, check=True,
        capture_output=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def programs_dir() -> Path:
    return Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))) / "Microsoft" / "Windows" / "Start Menu" / "Programs"


def shortcut_paths(install_dir: Path) -> tuple[Path, Path]:
    """新版安装写的快捷方式：桌面和开始菜单都用 `AgentTeam.lnk`。"""
    start_menu = programs_dir() / "AgentTeam" / "AgentTeam.lnk"
    return desktop_dir() / "AgentTeam.lnk", start_menu


def legacy_shortcut_paths(install_dir: Path) -> tuple[Path, Path]:
    """旧版本写下的快捷方式（名字带空格）。

    升级和卸载都要认得出来，否则用户桌面上会并排两个图标，
    或者卸载后旧图标点开指向已删除的目录。
    """
    start_menu = programs_dir() / "Agent Team" / "Agent Team.lnk"
    return desktop_dir() / "Agent Team.lnk", start_menu


def remove_shortcut(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def remove_empty_dir(path: Path) -> None:
    """只删空目录：里面还有别的东西就不动。"""
    try:
        path.rmdir()
    except OSError:
        pass


def register_uninstaller(install_dir: Path, uninstaller: Path) -> None:
    import winreg

    key_path = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\AgentTeam"
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, APP_NAME)
        winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, f"{VERSION}-r{INSTALLER_REVISION}")
        winreg.SetValueEx(key, "Publisher", 0, winreg.REG_SZ, "AgentTeam 学生开发团队")
        winreg.SetValueEx(key, "InstallLocation", 0, winreg.REG_SZ, str(install_dir))
        winreg.SetValueEx(key, "DisplayIcon", 0, winreg.REG_SZ, str(install_dir / "AgentTeam.exe"))
        winreg.SetValueEx(key, "UninstallString", 0, winreg.REG_SZ, f'"{uninstaller}" --uninstall')
        winreg.SetValueEx(key, "NoModify", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(key, "NoRepair", 0, winreg.REG_DWORD, 1)


def remove_uninstaller_registry() -> None:
    import winreg

    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall\AgentTeam")
    except FileNotFoundError:
        pass


def validate_install_dir(install_dir: Path) -> tuple[bool, str]:
    if not str(install_dir).strip():
        return False, "请选择安装目录。"
    if install_dir.exists() and not install_dir.is_dir():
        return False, "安装路径已存在且不是文件夹。"
    if install_dir.resolve() == install_dir.anchor or len(install_dir.parts) < 2:
        return False, "不能直接安装到磁盘根目录。"
    try:
        parent = install_dir.parent
        parent.mkdir(parents=True, exist_ok=True)
        needed = max(200 * 1024 ** 2, int(payload_size() * 1.2))
        if shutil.disk_usage(parent).free < needed:
            return False, "安装磁盘剩余空间不足，请选择其他目录。"
    except OSError as exc:
        return False, f"无法检查安装目录：{exc}"
    return True, ""


def write_agreements(install_dir: Path) -> None:
    docs = install_dir / "协议"
    docs.mkdir(parents=True, exist_ok=True)
    (docs / "用户协议.txt").write_text(USER_AGREEMENT, encoding="utf-8")
    (docs / "隐私政策.txt").write_text(PRIVACY_POLICY, encoding="utf-8")


def has_webview2() -> bool:
    import winreg
    key = r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
            try:
                with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | view) as handle:
                    value = str(winreg.QueryValueEx(handle, "pv")[0])
                if value and value != "0.0.0.0":
                    return True
            except OSError:
                continue
    return False


def has_dotnet() -> bool:
    import winreg
    for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                    r"SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full", 0,
                    winreg.KEY_READ | view) as handle:
                if int(winreg.QueryValueEx(handle, "Release")[0]) >= 528040:
                    return True
        except (OSError, ValueError):
            continue
    return False


def install_microsoft_runtime(url: str, name: str, flags: list[str], report) -> bool:
    """Download over HTTPS, validate Authenticode, then install without rebooting."""
    report(f"正在下载 {name}，请保持联网…")
    with tempfile.TemporaryDirectory(prefix="AgentTeam-runtime-") as temp:
        executable = Path(temp) / "runtime-setup.exe"
        with urllib.request.urlopen(url, timeout=60) as response:
            final = urllib.parse.urlparse(response.url)
            if final.scheme != 'https' or not (final.hostname or '').endswith('.microsoft.com'):
                raise RuntimeError(f"{name} 下载来源校验失败，未执行。")
            with executable.open('wb') as out:
                total = 0
                while chunk := response.read(1024 * 1024):
                    total += len(chunk)
                    if total > 150 * 1024 * 1024:
                        raise RuntimeError(f"{name} 安装包大小异常。")
                    out.write(chunk)
        report(f"正在验证 {name} 的微软数字签名…")
        env = os.environ.copy()
        env['AT_RUNTIME_INSTALLER'] = str(executable)
        verify = subprocess.run([
            'powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
            "$s=Get-AuthenticodeSignature -LiteralPath $env:AT_RUNTIME_INSTALLER; "
            "if($s.Status -eq 'Valid' -and $s.SignerCertificate.Subject -match 'O=Microsoft Corporation(?:,|$)'){exit 0}else{exit 1}"
        ], env=env, capture_output=True, timeout=120,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if verify.returncode != 0:
            raise RuntimeError(f"{name} 数字签名验证未通过，已停止安装，请检查系统时间或网络后重试。")
        report(f"正在安装 {name}，可能需要几分钟…")
        try:
            result = subprocess.run([str(executable), *flags], timeout=1800)
        except OSError as exc:
            if getattr(exc, 'winerror', None) != 740:
                raise
            report(f"{name} 需要系统授权，请在 Windows 提示中确认…")
            env['AT_RUNTIME_FLAGS'] = ' '.join(flags)
            result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
                "$ErrorActionPreference='Stop'; $p=Start-Process -FilePath $env:AT_RUNTIME_INSTALLER "
                "-ArgumentList ($env:AT_RUNTIME_FLAGS -split ' ') -Verb RunAs -WindowStyle Hidden -Wait -PassThru; exit $p.ExitCode"],
                env=env, timeout=1800, capture_output=True,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if result.returncode not in (0, 3010, 1641):
            raise RuntimeError(f"{name} 安装未完成（代码 {result.returncode}），请重试。")
        return result.returncode in (3010, 1641)


def ensure_runtime(source: Path, report=lambda _text: None) -> dict:
    report("检查内置 Python 与运行库…")
    internal = source / '_internal'
    if not list(internal.glob('python3*.dll')) or not (internal / 'VCRUNTIME140.dll').is_file():
        raise RuntimeError("安装包缺少内置 Python 或运行库，请重新下载安装包。无需单独安装 Python。")
    restart = False
    if not has_dotnet():
        restart |= install_microsoft_runtime('https://go.microsoft.com/fwlink/?linkid=2088631',
            '.NET Framework 4.8', ['/q', '/norestart'], report)
        if not restart and not has_dotnet():
            raise RuntimeError('.NET Framework 安装后未检测到，请重试。')
    if not has_webview2():
        restart |= install_microsoft_runtime('https://go.microsoft.com/fwlink/p/?LinkId=2124703',
            'Microsoft Edge WebView2', ['/silent', '/install'], report)
        if not restart and not has_webview2():
            raise RuntimeError('WebView2 安装后未检测到，请重试。')
    report("运行环境检查完成，正在安装程序…")
    return {'python': 'bundled', 'restart_required': restart}


def install(install_dir: Path, *, test: bool = False, desktop_shortcut: bool = True,
            start_menu_shortcut: bool = True, report=lambda _text: None) -> dict:
    source = payload_dir()
    if not (source / "AgentTeam.exe").is_file():
        raise RuntimeError("安装包内容不完整，未找到 AgentTeam.exe")
    if app_is_running():
        raise RuntimeError("AgentTeam 正在运行，请先关闭程序再安装。")
    valid, detail = validate_install_dir(install_dir)
    if not valid:
        raise RuntimeError(detail)
    runtime = ensure_runtime(source, report) if not test else {'python': 'bundled', 'restart_required': False}
    install_dir.parent.mkdir(parents=True, exist_ok=True)
    metadata = {
        "name": APP_NAME,
        "version": VERSION,
        "installer_revision": INSTALLER_REVISION,
        "runtime": runtime,
        "installed_at": datetime.now().isoformat(timespec="seconds"),
        "install_dir": str(install_dir),
        "desktop_shortcut": bool(desktop_shortcut),
        "start_menu_shortcut": bool(start_menu_shortcut),
    }
    report("正在准备程序文件…")
    with tempfile.TemporaryDirectory(prefix=".AgentTeam-install-", dir=install_dir.parent) as temporary:
        stage = Path(temporary) / "new"
        backup = Path(temporary) / "previous"
        backup.mkdir()
        shutil.copytree(source, stage)
        write_agreements(stage)
        (stage / "install.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
        uninstaller = install_dir / "卸载 AgentTeam.exe"
        if not test:
            shutil.copy2(Path(sys.executable), stage / uninstaller.name)
        install_dir.mkdir(exist_ok=True)
        replaced = []

        def install_entry(src: Path, dest: Path) -> None:
            if src.is_dir() and dest.is_dir() and src.name != "_internal":
                if dest.is_symlink() or dest.is_junction():
                    raise RuntimeError(f"安装路径包含链接，无法写入：{dest}")
                for child in src.iterdir():
                    install_entry(child, dest / child.name)
                return
            if dest.exists() and dest.relative_to(install_dir).parts[0] == "配置":
                return
            previous = backup / str(len(replaced))
            if dest.exists() or dest.is_symlink():
                dest.replace(previous)
            replaced.append((dest, previous))
            src.replace(dest)

        try:
            if app_is_running():
                raise RuntimeError("AgentTeam 正在运行，请先关闭程序再安装。")
            for item in stage.iterdir():
                install_entry(item, install_dir / item.name)
            if not test:
                desktop, start_menu = shortcut_paths(install_dir)
                legacy_desktop, legacy_start_menu = legacy_shortcut_paths(install_dir)
                if desktop_shortcut:
                    create_shortcut(desktop, install_dir / "AgentTeam.exe", install_dir)
                    remove_shortcut(legacy_desktop)
                if start_menu_shortcut:
                    create_shortcut(start_menu, install_dir / "AgentTeam.exe", install_dir)
                    remove_shortcut(legacy_start_menu)
                    remove_empty_dir(legacy_start_menu.parent)
                register_uninstaller(install_dir, uninstaller)
        except Exception:
            for destination, previous in reversed(replaced):
                if destination.exists():
                    destination.replace(stage / (".failed-" + previous.name))
                if previous.exists() or previous.is_symlink():
                    previous.replace(destination)
            raise
    return metadata


def uninstall(install_dir: Path, *, test: bool = False) -> None:
    if app_is_running():
        raise RuntimeError("AgentTeam 正在运行，请先关闭程序再卸载。")
    metadata_path = install_dir / "install.json"
    metadata = {}
    if metadata_path.exists():
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        except Exception:
            metadata = {}
    uninstaller = install_dir / "卸载 AgentTeam.exe"
    if not metadata_path.is_file() or metadata.get("name") != APP_NAME:
        raise RuntimeError("找不到有效的 AgentTeam 安装记录。")
    program_entries = ("_internal", "AgentTeam.exe", "AgentTeam-MCP.exe",
                       "素材", "桥接", "协议", "使用说明.md", "requirements.txt",
                       "version.json", "安装说明.txt", "首次使用.txt", "README.txt")
    for name in program_entries:
        path = install_dir / name
        if path.is_dir() and not path.is_symlink() and not path.is_junction():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    (install_dir / "脚本" / "放桌面启动器.py").unlink(missing_ok=True)
    if not test:
        desktop, start_menu = shortcut_paths(install_dir)
        legacy_desktop, legacy_start_menu = legacy_shortcut_paths(install_dir)
        if metadata.get("desktop_shortcut", True):
            remove_shortcut(desktop)
            remove_shortcut(legacy_desktop)
        if metadata.get("start_menu_shortcut", True):
            remove_shortcut(start_menu)
            remove_shortcut(legacy_start_menu)
        for folder in (start_menu.parent, legacy_start_menu.parent):
            remove_empty_dir(folder)
        deadline = time.monotonic() + 12
        while True:
            try:
                uninstaller.unlink(missing_ok=True)
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.25)
        remove_uninstaller_registry()
    metadata_path.unlink()


def remove_temporary_uninstaller(path: Path) -> None:
    env = dict(os.environ, AT_UNINSTALL_FILE=str(path))
    command = ("for ($i=0; $i -lt 120; $i++) {"
               "try { Remove-Item -LiteralPath $env:AT_UNINSTALL_FILE -ErrorAction Stop; "
               "Remove-Item -LiteralPath (Split-Path -LiteralPath $env:AT_UNINSTALL_FILE) -ErrorAction SilentlyContinue; break }"
               "catch { Start-Sleep -Milliseconds 500 } }")
    subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand",
                      base64.b64encode(command.encode("utf-16-le")).decode("ascii")],
                     env=env, creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)


def launch(install_dir: Path) -> None:
    subprocess.Popen([str(install_dir / "AgentTeam.exe")], cwd=str(install_dir),
                     env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"))


def run_quiet(args) -> int:
    try:
        target = Path(args.install_dir) if args.install_dir else default_install_dir()
        if args.uninstall:
            uninstall(target, test=args.test)
        else:
            if not args.accept_agreement and not args.test:
                raise RuntimeError("静默安装需要 --accept-agreement 确认用户协议与隐私政策。")
            metadata = install(
                target,
                test=args.test,
                desktop_shortcut=not args.no_desktop_shortcut,
                start_menu_shortcut=not args.no_start_menu_shortcut,
            )
            if not args.no_launch and not args.test and not metadata['runtime']['restart_required']:
                launch(target)
            if sys.stdout is not None:
                print(json.dumps(metadata, ensure_ascii=False))
        return 0
    except Exception as exc:
        if sys.stderr is not None:
            print(f"安装失败：{exc}", file=sys.stderr)
        return 1


def show_agreement(parent: tk.Tk, title: str, text: str) -> None:
    window = tk.Toplevel(parent)
    window.title(title)
    window.geometry("720x560")
    window.configure(bg="#f5f7fa")
    tk.Label(window, text=title, font=("Microsoft YaHei UI", 16, "bold"), bg="#f5f7fa", fg="#263445").pack(anchor="w", padx=24, pady=(20, 8))
    body = ScrolledText(window, wrap="word", font=("Microsoft YaHei UI", 10), bg="#ffffff", fg="#263445", relief="solid", bd=1)
    body.pack(fill="both", expand=True, padx=24, pady=(0, 16))
    body.insert("1.0", text)
    body.configure(state="disabled")
    tk.Button(window, text="我已阅读", command=window.destroy, width=12).pack(pady=(0, 16))


def run_gui(args) -> int:
    initial_target = Path(args.install_dir) if args.install_dir else default_install_dir()
    root = tk.Tk()
    root.title(f"{APP_NAME} {VERSION} 安装程序")
    width = min(760, max(560, root.winfo_screenwidth() - 80))
    height = min(780, max(440, root.winfo_screenheight() - 120))
    root.geometry(f"{width}x{height}")
    root.minsize(540, 400)
    root.resizable(True, True)
    root.configure(bg="#f5f7fa")

    status = tk.StringVar(value="请确认协议并选择安装选项")
    path_var = tk.StringVar(value=str(initial_target))
    accepted = tk.BooleanVar(value=False)
    desktop_var = tk.BooleanVar(value=True)
    start_menu_var = tk.BooleanVar(value=True)
    launch_var = tk.BooleanVar(value=not args.no_launch and not args.test)
    events: queue.Queue[tuple[str, object]] = queue.Queue()

    header = tk.Frame(root, bg="#ffffff", height=108)
    header.pack(fill="x")
    logo = tk.Label(header, text="A", font=("Microsoft YaHei UI", 26, "bold"), bg="#4b5563", fg="#ffffff", width=3, height=1)
    logo.pack(side="left", padx=(28, 16), pady=24)
    tk.Label(header, text=APP_NAME, font=("Microsoft YaHei UI", 22, "bold"), bg="#ffffff", fg="#263445").pack(anchor="w", pady=(24, 2))
    tk.Label(header, text=f"Windows 64 位 · v{VERSION} · 学生开发团队", font=("Microsoft YaHei UI", 10), bg="#ffffff", fg="#6b7785").pack(anchor="w")

    footer = tk.Frame(root, bg="#f5f7fa")
    footer.pack(side="bottom", fill="x")
    scroll_area = tk.Frame(root, bg="#f5f7fa")
    scroll_area.pack(fill="both", expand=True)
    canvas = tk.Canvas(scroll_area, bg="#f5f7fa", highlightthickness=0)
    scrollbar = ttk.Scrollbar(scroll_area, orient="vertical", command=canvas.yview)
    scrollbar.pack(side="right", fill="y")
    canvas.pack(side="left", fill="both", expand=True)
    canvas.configure(yscrollcommand=scrollbar.set)
    content = tk.Frame(canvas, bg="#f5f7fa")
    canvas_window = canvas.create_window((0, 0), window=content, anchor="nw")
    content.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
    canvas.bind("<Configure>", lambda e: canvas.itemconfigure(canvas_window, width=e.width))
    def wheel(event):
        if event.widget.winfo_toplevel() == root:
            canvas.yview_scroll(-int(event.delta / 120), "units")
    root.bind_all("<MouseWheel>", wheel)

    def section(title: str) -> tk.Frame:
        card = tk.Frame(content, bg="#ffffff", highlightbackground="#dfe5eb", highlightthickness=1)
        card.pack(fill="x", padx=28, pady=(12, 0))
        tk.Label(card, text=title, font=("Microsoft YaHei UI", 11, "bold"), bg="#ffffff", fg="#263445").pack(anchor="w", padx=16, pady=(14, 4))
        return card

    agreement = section("1. 用户协议与隐私政策")
    tk.Label(agreement, text="本软件在本机运行。请阅读并同意协议后继续安装。", font=("Microsoft YaHei UI", 10), bg="#ffffff", fg="#6b7785").pack(anchor="w", padx=16)
    links = tk.Frame(agreement, bg="#ffffff")
    links.pack(anchor="w", padx=16, pady=(8, 4))
    tk.Button(links, text="查看用户协议", command=lambda: show_agreement(root, "用户协议", USER_AGREEMENT), relief="flat", fg="#486780").pack(side="left", padx=(0, 12))
    tk.Button(links, text="查看隐私政策", command=lambda: show_agreement(root, "隐私政策", PRIVACY_POLICY), relief="flat", fg="#486780").pack(side="left")
    tk.Checkbutton(agreement, text="我已阅读并同意《用户协议》和《隐私政策》", variable=accepted, bg="#ffffff", fg="#263445", anchor="w").pack(anchor="w", padx=16, pady=(4, 14))

    location = section("2. 安装位置")
    path_row = tk.Frame(location, bg="#ffffff")
    path_row.pack(fill="x", padx=16, pady=(4, 6))
    path_entry = tk.Entry(path_row, textvariable=path_var, font=("Microsoft YaHei UI", 10), relief="solid", bd=1)
    path_entry.pack(side="left", fill="x", expand=True, ipady=5)
    tk.Button(path_row, text="浏览…", command=lambda: path_var.set(filedialog.askdirectory(initialdir=path_var.get()) or path_var.get())).pack(side="left", padx=(8, 0))
    free_label = tk.Label(location, text="", font=("Microsoft YaHei UI", 9), bg="#ffffff", fg="#6b7785")
    free_label.pack(anchor="w", padx=16, pady=(0, 12))

    options = section("3. 快捷方式与选项")
    tk.Checkbutton(options, text="创建桌面快捷方式", variable=desktop_var, bg="#ffffff", fg="#263445", anchor="w").pack(anchor="w", padx=16)
    tk.Checkbutton(options, text="创建开始菜单快捷方式", variable=start_menu_var, bg="#ffffff", fg="#263445", anchor="w").pack(anchor="w", padx=16)
    tk.Checkbutton(options, text="安装完成后启动 AgentTeam", variable=launch_var, bg="#ffffff", fg="#263445", anchor="w").pack(anchor="w", padx=16, pady=(0, 12))

    summary = section("4. 安装摘要")
    summary_label = tk.Label(summary, text="", justify="left", font=("Microsoft YaHei UI", 10), bg="#ffffff", fg="#526273")
    summary_label.pack(anchor="w", padx=16, pady=(0, 14))
    tk.Label(summary, text="已内置 Python；缺少 WebView2 / .NET 时会从微软官方补装。", wraplength=560,
             font=("Microsoft YaHei UI", 9), bg="#ffffff", fg="#6b7785").pack(anchor="w", padx=16, pady=(0, 12))

    progress = ttk.Progressbar(footer, mode="indeterminate", length=664)
    progress.pack(fill="x", padx=28, pady=(12, 4))
    tk.Label(footer, textvariable=status, wraplength=600, font=("Microsoft YaHei UI", 10), bg="#f5f7fa", fg="#526273").pack(pady=(0, 8))
    actions = tk.Frame(footer, bg="#f5f7fa")
    actions.pack(fill="x", padx=28, pady=(4, 18))
    install_button = tk.Button(actions, text="开始安装", width=16, bg="#4b5563", fg="#ffffff", activebackground="#374151", activeforeground="#ffffff", relief="flat")
    install_button.pack(side="right")
    cancel_button = tk.Button(actions, text="取消", width=12, command=root.destroy, relief="flat")
    cancel_button.pack(side="right", padx=(0, 10))
    root.protocol('WM_DELETE_WINDOW', lambda: root.destroy() if str(cancel_button.cget('state')) != 'disabled' else None)
    if DEVELOPER_URL:
        # 内网后台地址不进版本库，需要用 AGENTTEAM_DEV_URL 环境变量在本地提供。
        tk.Button(actions, text="开发者后台 ↗", command=lambda: webbrowser.open(DEVELOPER_URL), relief="flat",
                  fg="#486780").pack(side="left")

    def refresh_summary(*_args) -> None:
        target = Path(path_var.get())
        try:
            free = shutil.disk_usage(target.parent).free if target.parent.exists() else 0
            free_label.configure(text=f"可用空间：{free / 1024 ** 3:.1f} GB · 默认建议 D 盘")
        except OSError:
            free_label.configure(text="可用空间：无法读取")
        shortcuts = []
        if desktop_var.get():
            shortcuts.append("桌面")
        if start_menu_var.get():
            shortcuts.append("开始菜单")
        summary_label.configure(text=(
            f"版本：{VERSION}\n"
            f"安装目录：{target}\n"
            f"快捷方式：{'、'.join(shortcuts) if shortcuts else '不创建'}\n"
            f"安装后启动：{'是' if launch_var.get() else '否'}\n"
            f"反馈与合作：{CONTACT_EMAIL}"
        ))
        valid, detail = validate_install_dir(target)
        install_button.configure(state="normal" if accepted.get() and valid else "disabled")
        if not valid:
            status.set(detail)

    for variable in (accepted, desktop_var, start_menu_var, launch_var):
        variable.trace_add("write", refresh_summary)
    path_var.trace_add("write", refresh_summary)
    refresh_summary()

    def worker(target: Path, desktop: bool, start_menu: bool) -> None:
        try:
            events.put(("status", "正在安装文件…"))
            metadata = install(
                target,
                test=args.test,
                desktop_shortcut=desktop,
                start_menu_shortcut=start_menu,
                report=lambda text: events.put(("status", text)),
            )
            events.put(("installed", metadata))
        except Exception as exc:
            events.put(("error", str(exc)))

    def finish(metadata: dict) -> None:
        progress.stop()
        progress.pack_forget()
        scroll_area.pack_forget()
        actions.pack_forget()
        status.set("安装完成")
        if metadata.get('runtime', {}).get('restart_required'):
            launch_var.set(False)
            status.set("安装完成，运行环境需要重启电脑后生效")
        done_card = tk.Frame(root, bg="#ffffff", highlightbackground="#dfe5eb", highlightthickness=1)
        done_card.pack(fill="both", expand=True, padx=28, pady=28)
        tk.Label(done_card, text="✓", font=("Microsoft YaHei UI", 30, "bold"), bg="#ffffff", fg="#4b5563").pack(pady=(36, 8))
        tk.Label(done_card, text="AgentTeam 安装完成", font=("Microsoft YaHei UI", 18, "bold"), bg="#ffffff", fg="#263445").pack()
        tk.Label(done_card, text=str(metadata["install_dir"]), font=("Microsoft YaHei UI", 10), bg="#ffffff", fg="#6b7785").pack(pady=8)
        tk.Label(done_card, text="协议文件已保存在安装目录的“协议”文件夹。", font=("Microsoft YaHei UI", 10), bg="#ffffff", fg="#6b7785").pack()
        row = tk.Frame(done_card, bg="#ffffff")
        row.pack(pady=28)
        if launch_var.get() and not args.test:
            tk.Button(row, text="启动 AgentTeam", width=16, bg="#4b5563", fg="#ffffff", relief="flat", command=lambda: (launch(Path(metadata["install_dir"])), root.destroy())).pack(side="left", padx=6)
        tk.Button(row, text="完成", width=12, command=root.destroy, relief="flat").pack(side="left", padx=6)
        if launch_var.get() and not args.test:
            root.after(900, lambda: (launch(Path(metadata["install_dir"])), root.destroy()))

    def poll() -> None:
        try:
            kind, value = events.get_nowait()
        except queue.Empty:
            root.after(80, poll)
            return
        if kind == "status":
            status.set(str(value))
        elif kind == "installed":
            finish(value)
            return
        elif kind == "error":
            progress.stop()
            messagebox.showerror("安装失败", str(value), parent=root)
            status.set(str(value))
            install_button.configure(state="normal")
            cancel_button.configure(state="normal")
        root.after(80, poll)

    def start_install() -> None:
        target = Path(path_var.get())
        valid, detail = validate_install_dir(target)
        if not accepted.get() or not valid:
            messagebox.showwarning("无法安装", detail or "请先同意用户协议与隐私政策。", parent=root)
            return
        install_button.configure(state="disabled")
        cancel_button.configure(state="disabled")
        progress.start(12)
        threading.Thread(target=worker, args=(target, desktop_var.get(), start_menu_var.get()), daemon=True).start()

    install_button.configure(command=start_install)
    root.after(200, poll)
    root.mainloop()
    return 0


def run_uninstall_gui(args) -> int:
    target = Path(args.install_dir) if args.install_dir else Path(sys.executable).parent
    root = tk.Tk()
    root.withdraw()
    try:
        confirmed = messagebox.askyesno(
            "卸载 AgentTeam", "是否卸载 AgentTeam？\n\n你的会话、任务和配置会保留。",
            parent=root,
        )
        if confirmed:
            uninstall(target, test=args.test)
            messagebox.showinfo("卸载 AgentTeam", "卸载已完成。你的数据已保留。", parent=root)
        return 0
    except Exception as exc:
        messagebox.showerror("卸载失败", str(exc), parent=root)
        return 1
    finally:
        root.destroy()


def run_update(args) -> int:
    root = tk.Tk()
    root.withdraw()
    try:
        target = Path(args.install_dir)
        metadata = json.loads((target / "install.json").read_text(encoding="utf-8"))
        if metadata.get("name") != APP_NAME or not (target / "AgentTeam.exe").is_file():
            raise RuntimeError("找不到需要更新的 AgentTeam 安装。")
        deadline = time.monotonic() + 45
        while app_is_running() and time.monotonic() < deadline:
            time.sleep(0.5)
        updated = install(target, desktop_shortcut=metadata.get("desktop_shortcut", True),
                          start_menu_shortcut=metadata.get("start_menu_shortcut", True))
        if updated["runtime"]["restart_required"]:
            messagebox.showinfo("AgentTeam 更新", "更新已安装。重启 Windows 后可继续工作。", parent=root)
        else:
            launch(target)
        return 0
    except Exception as exc:
        messagebox.showerror("更新未完成", str(exc), parent=root)
        return 1
    finally:
        root.destroy()


def main() -> int:
    parser = argparse.ArgumentParser(description=f"{APP_NAME} Windows 安装程序")
    parser.add_argument("--install-dir", default="")
    parser.add_argument("--uninstall", action="store_true")
    parser.add_argument("--apply-update", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--test", action="store_true")
    parser.add_argument("--no-launch", action="store_true")
    parser.add_argument("--accept-agreement", action="store_true")
    parser.add_argument("--no-desktop-shortcut", action="store_true")
    parser.add_argument("--no-start-menu-shortcut", action="store_true")
    args = parser.parse_args()
    if args.apply_update:
        return run_update(args)
    if args.uninstall:
        executable = Path(sys.executable)
        if getattr(sys, "_MEIPASS", None) and executable.name == "卸载 AgentTeam.exe":
            directory = Path(tempfile.mkdtemp(prefix="AgentTeam-uninstall-"))
            worker = directory / "AgentTeam-Uninstall-Worker.exe"
            shutil.copy2(executable, worker)
            command = [str(worker), "--uninstall", "--install-dir", str(executable.parent)]
            if args.quiet:
                command.append("--quiet")
            subprocess.Popen(command, cwd=str(directory), close_fds=True,
                             env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"),
                             creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
            return 0
        result = run_quiet(args) if args.quiet else run_uninstall_gui(args)
        if executable.name == "AgentTeam-Uninstall-Worker.exe" and executable.parent.name.startswith("AgentTeam-uninstall-"):
            remove_temporary_uninstaller(executable)
        return result
    return run_quiet(args) if args.quiet else run_gui(args)


if __name__ == "__main__":
    raise SystemExit(main())
