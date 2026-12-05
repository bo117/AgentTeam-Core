from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import zipfile
from pathlib import Path

SCRIPT = Path(__file__).resolve()
PROJECT = SCRIPT.parents[1]
WORKSPACE = PROJECT.parents[1]
SITE = WORKSPACE / "AgentTeam-Download-Site"
VERSION = "0.7.3"
DESKTOP = Path.home() / "Desktop"
PACKAGE_NAME = f"AgentTeam-Website-And-Downloads-{VERSION}"
STAGING_BASE = Path("D:/uitest")


def file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def copy_file(source: Path, target: Path) -> None:
    if not source.is_file():
        raise FileNotFoundError(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)


def ignored(path: str, names: list[str]) -> set[str]:
    result = set()
    for name in names:
        if name in {
            ".venv", "build", "dist", "数据", ".workbuddy", "__pycache__",
            ".pytest_cache", ".git", "test-results", "downloads",
        }:
            result.add(name)
        elif name in {".env", "配置.yaml", "config.yaml", "账号.json", "credentials.json"}:
            result.add(name)
        elif name.endswith((".pyc", ".pyo", ".bak")):
            result.add(name)
        elif name == ".Agent Team.qoder.site":
            result.add(name)
    return result


def build_source_zip(target: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="agentteam-source-", dir=STAGING_BASE) as temp:
        root = Path(temp) / f"AgentTeam-Source-{VERSION}"
        root.mkdir()
        shutil.copytree(PROJECT, root / "AgentTeam", ignore=ignored)
        shutil.copytree(SITE, root / "AgentTeam-Download-Site", ignore=ignored)
        shutil.copytree(WORKSPACE / "AgentTeam-Site", root / "AgentTeam-Qoder-Site", ignore=ignored)
        for name in ("release.json", "SHA256SUMS"):
            (root / "AgentTeam-Download-Site" / name).unlink(missing_ok=True)
        (root / "源码说明.md").write_text(
            "# AgentTeam 完整源码\n\n"
            "包含桌面应用、Linux 服务器模式、1500 身份库、技能、测试、构建脚本、"
            "通用静态官网和原 Qoder 站点源码。\n\n"
            "不包含 .venv、构建产物、业务数据、真实配置、API Key、邮箱授权码、"
            "访问令牌和下载安装包。安装包请从官网下载。\n",
            encoding="utf-8", newline="\n",
        )
        forbidden = [path for path in root.rglob("*") if path.name in {
            ".env", "配置.yaml", "config.yaml", "账号.json", "credentials.json"
        }]
        if forbidden:
            raise RuntimeError(f"源码包包含私有配置：{forbidden}")
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    archive.write(path, path.relative_to(root).as_posix())


def main() -> None:
    if not DESKTOP.is_dir() or not SITE.is_dir():
        raise FileNotFoundError("桌面或官网目录不存在")
    STAGING_BASE.mkdir(parents=True, exist_ok=True)
    windows = PROJECT / "dist/AgentTeam-0.7.3-Setup.exe"
    linux = DESKTOP / "AgentTeam-Server-0.7.3-linux-x64.tar.gz"
    source = SITE / "downloads/AgentTeam-Source-0.7.3.zip"
    build_source_zip(source)
    copy_file(windows, SITE / "downloads/AgentTeam-0.7.3-Setup.exe")
    copy_file(linux, SITE / "downloads/AgentTeam-Server-0.7.3-linux-x64.tar.gz")

    assets = {
        "windows": SITE / "downloads/AgentTeam-0.7.3-Setup.exe",
        "linux": SITE / "downloads/AgentTeam-Server-0.7.3-linux-x64.tar.gz",
        "source": source,
    }
    release = {
        "name": "AgentTeam",
        "version": VERSION,
        "public_download": True,
        "assets": {
            key: {"archive": path.name, "bytes": path.stat().st_size, "sha256": file_hash(path)}
            for key, path in assets.items()
        },
    }
    (SITE / "release.json").write_text(
        json.dumps(release, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    rows = []
    for path in sorted(SITE.rglob("*")):
        if path.is_file() and path.name != "SHA256SUMS":
            rows.append(f"{file_hash(path)}  {path.relative_to(SITE).as_posix()}")
    (SITE / "SHA256SUMS").write_text("\n".join(rows) + "\n", encoding="utf-8", newline="\n")

    output = DESKTOP / f"{PACKAGE_NAME}.zip"
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path in sorted(SITE.rglob("*")):
            if path.is_file():
                archive.write(path, f"{PACKAGE_NAME}/{path.relative_to(SITE).as_posix()}")
    digest = file_hash(output)
    (DESKTOP / f"{output.name}.sha256").write_text(
        f"{digest}  {output.name}\n", encoding="utf-8", newline="\n"
    )
    print(f"发布包：{output}")
    print(f"大小：{output.stat().st_size} 字节")
    print(f"文件数：{sum(1 for path in SITE.rglob('*') if path.is_file())}")
    print(f"SHA-256：{digest}")
    print(json.dumps(release, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
