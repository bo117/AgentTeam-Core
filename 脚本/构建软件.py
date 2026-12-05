from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
BUILD = ROOT / "build" / "agentteam-pyinstaller"
OUT = DIST / "AgentTeam"
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
VERSION = "0.7.3-r7"
ARCHIVE = DIST / f"AgentTeam-{VERSION}-windows-x64.zip"
INSTALLER = DIST / f"AgentTeam-{VERSION}-Setup.exe"
PARTS_DIR = DIST / "download-parts"
PART_SIZE = 8 * 1024 * 1024

RESOURCE_DIRS = ("素材", "技能", "桥接")
RESOURCE_FILES = (
    Path("配置/配置示例.yaml"),
    Path("配置/插件.yaml"),
    Path("配置/人格.md"),
    Path("脚本/放桌面启动器.py"),
    Path("使用说明.md"),
    Path("requirements.txt"),
)


def run(command: list[str]) -> None:
    print("+", " ".join(command), flush=True)
    subprocess.run(command, cwd=ROOT, check=True)


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def copy_resources() -> None:
    for name in RESOURCE_DIRS:
        source = ROOT / name
        if source.exists():
            shutil.copytree(source, OUT / name, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for relative in RESOURCE_FILES:
        source = ROOT / relative
        if source.exists():
            target = OUT / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
    (OUT / "version.json").write_text(
        '{\n  "name": "AgentTeam",\n  "version": "%s",\n  "platform": "windows-x64"\n}\n' % VERSION,
        encoding="utf-8",
    )
    (OUT / "首次使用.txt").write_text(
        "AgentTeam %s（Windows 10/11 64位）\n\n"
        f"1. 双击 AgentTeam-{VERSION}-Setup.exe 开始安装。\n"
        "2. 默认安装到 D:\\AgentTeam；D 盘不可用或空间不足时自动选择可用空间最大的盘。\n"
        "3. 安装完成后自动创建桌面和开始菜单快捷方式，并启动程序。\n"
        "4. 首次启动在设置中填写 AI 供应商与 API Key。\n"
        "5. 配置保存在安装目录，任务数据默认保存在 D:\\AgentTeamData。\n"
        "5. 需要 WebView2 Runtime；桌面自动化与部分 MCP 工具另有系统依赖。\n"
        "6. 本发布版不含 pandas/numpy 大表加速组件；普通 Excel/CSV 可用，数据透视会提示安装可选组件。\n\n"
        "本软件默认只监听本机，不开放局域网或公网访问。\n" % VERSION,
        encoding="utf-8",
    )


def make_archive() -> None:
    if ARCHIVE.exists():
        ARCHIVE.unlink()
    with zipfile.ZipFile(ARCHIVE, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path in sorted(OUT.rglob("*")):
            if path.is_file():
                archive.write(path, Path("AgentTeam") / path.relative_to(OUT))
    checksum = digest(ARCHIVE)
    ARCHIVE.with_suffix(".zip.sha256").write_text(f"{checksum}  {ARCHIVE.name}\n", encoding="ascii")
    (DIST / "构建信息.json").write_text(
        '{\n  "name": "AgentTeam",\n  "version": "%s",\n  "platform": "windows-x64",\n'
        '  "archive": "%s",\n  "bytes": %d,\n  "sha256": "%s"\n}\n'
        % (VERSION, ARCHIVE.name, ARCHIVE.stat().st_size, checksum),
        encoding="utf-8",
    )
    print(f"完成：{ARCHIVE} ({ARCHIVE.stat().st_size / 1024 / 1024:.1f} MiB)")
    print(f"SHA256：{checksum}")


def build_installer() -> None:
    installer_build = ROOT / "build" / "agentteam-installer"
    if installer_build.exists():
        shutil.rmtree(installer_build)
    run([
        str(PYTHON), "-m", "PyInstaller", "--noconfirm", "--clean",
        "--onefile", "--windowed", "--name", f"AgentTeam-{VERSION}-Setup",
        "--icon", str(ROOT / "素材" / "AgentTeam.ico"),
        "--hidden-import", "win32com.client",
        "--exclude-module", "pandas", "--exclude-module", "numpy",
        "--exclude-module", "python_calamine", "--exclude-module", "itchat",
        "--exclude-module", "wxauto",
        "--distpath", str(DIST), "--workpath", str(installer_build),
        "--specpath", str(installer_build),
        "--add-data", f"{OUT};payload",
        str(ROOT / "脚本" / "制作安装包.py"),
    ])
    checksum = digest(INSTALLER)
    INSTALLER.with_suffix(".exe.sha256").write_text(f"{checksum}  {INSTALLER.name}\n", encoding="ascii")
    (DIST / "安装包信息.json").write_text(
        '{\n  "name": "AgentTeam",\n  "version": "%s",\n  "platform": "windows-x64",\n'
        '  "kind": "installer",\n  "archive": "%s",\n  "bytes": %d,\n  "sha256": "%s",\n'
        '  "default_install_dir": "D:\\\\AgentTeam"\n}\n'
        % (VERSION, INSTALLER.name, INSTALLER.stat().st_size, checksum),
        encoding="utf-8",
    )
    print(f"安装包：{INSTALLER} ({INSTALLER.stat().st_size / 1024 / 1024:.1f} MiB)")
    print(f"SHA256：{checksum}")


def split_archive() -> None:
    if PARTS_DIR.exists():
        shutil.rmtree(PARTS_DIR)
    PARTS_DIR.mkdir(parents=True, exist_ok=True)
    parts = []
    with INSTALLER.open("rb") as source:
        index = 0
        while True:
            chunk = source.read(PART_SIZE)
            if not chunk:
                break
            index += 1
            name = f"AgentTeam-{VERSION}-Setup-{index:02d}.bin"
            (PARTS_DIR / name).write_bytes(chunk)
            parts.append({ "file": name, "bytes": len(chunk) })
    (PARTS_DIR / "parts.json").write_text(
        '{\n  "name": "AgentTeam",\n  "version": "%s",\n  "platform": "windows-x64",\n'
        '  "kind": "installer",\n  "archive": "%s",\n  "bytes": %d,\n  "sha256": "%s",\n  "parts": %s\n}\n'
        % (VERSION, INSTALLER.name, INSTALLER.stat().st_size, digest(INSTALLER),
           json.dumps(parts, ensure_ascii=False, indent=2)),
        encoding="utf-8",
    )
    print(f"下载分段：{len(parts)} 个，每个不超过 8 MiB")


def main() -> int:
    if os.name != "nt":
        print("当前构建脚本只支持 Windows。", file=sys.stderr)
        return 2
    if not PYTHON.exists():
        print(f"找不到项目虚拟环境：{PYTHON}", file=sys.stderr)
        return 2
    DIST.mkdir(parents=True, exist_ok=True)
    for path in (BUILD, OUT):
        if path.exists():
            shutil.rmtree(path)
    data = []
    for source, target in (
        (ROOT / "wda" / "web", "wda/web"),
        (ROOT / "wda" / "data", "wda/data"),
        (ROOT / "素材", "素材"),
        (ROOT / "配置" / "配置示例.yaml", "配置"),
        (ROOT / "配置" / "插件.yaml", "配置"),
        (ROOT / "配置" / "人格.md", "配置"),
        (ROOT / "技能", "技能"),
        (ROOT / "桥接", "桥接"),
        (ROOT / "脚本" / "放桌面启动器.py", "脚本"),
        (ROOT / "使用说明.md", "."),
        (ROOT / "requirements.txt", "."),
    ):
        if source.exists():
            data.extend(["--add-data", f"{source};{target}"])
    run([
        str(PYTHON), "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--windowed",
        "--name", "AgentTeam", "--icon", str(ROOT / "素材" / "AgentTeam.ico"),
        "--paths", str(ROOT), "--collect-submodules", "wda",
        "--exclude-module", "pandas", "--exclude-module", "numpy",
        "--exclude-module", "python_calamine", "--exclude-module", "itchat",
        "--exclude-module", "wxauto",
        "--distpath", str(DIST), "--workpath", str(BUILD), "--specpath", str(BUILD),
        *data, str(ROOT / "启动.py"),
    ])
    copy_resources()
    run([
        str(PYTHON), "-m", "PyInstaller", "--noconfirm", "--onefile", "--console",
        "--name", "AgentTeam-MCP", "--paths", str(ROOT),
        "--distpath", str(OUT), "--workpath", str(BUILD / "mcp"),
        "--specpath", str(BUILD / "mcp"), str(ROOT / "wda" / "mcp_demo_server.py"),
    ])
    make_archive()
    build_installer()
    split_archive()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
