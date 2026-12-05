"""Check the official Windows release and save a verified installer."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx

from .config import ROOT

UPDATE_ORIGIN = "https://47.84.26.101"
MAX_INSTALLER_BYTES = 512 * 1024 * 1024
VERSION_PATTERN = re.compile(r"(\d{1,6})\.(\d{1,6})\.(\d{1,6})(?:-r(\d{1,6}))?")
INSTALLER_PATTERN = re.compile(r"AgentTeam-(\d+\.\d+\.\d+(?:-r\d+)?)-Setup\.exe")
UPDATE_LEVELS = ("minor", "normal", "security")


def is_desktop() -> bool:
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False))


def _version(value: str) -> tuple[int, ...]:
    match = VERSION_PATTERN.fullmatch(value)
    if not match:
        raise ValueError("无法识别发布版本")
    return tuple(int(part or 0) for part in match.groups())


def installed_version() -> str:
    for name in ("install.json", "version.json"):
        try:
            data = json.loads((ROOT / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        version = str(data.get("version", ""))
        if VERSION_PATTERN.fullmatch(version):
            revision = data.get("installer_revision", 0)
            if "-r" not in version and type(revision) is int and 0 < revision <= 999999:
                version += f"-r{revision}"
            return version
    return "0.7.3"


def check_release() -> dict:
    current = installed_version()
    with httpx.stream("GET", f"{UPDATE_ORIGIN}/release.json", timeout=10, follow_redirects=False) as response:
        response.raise_for_status()
        raw = bytearray()
        for chunk in response.iter_bytes():
            raw.extend(chunk)
            if len(raw) > 128 * 1024:
                raise ValueError("发布信息大小异常")
    asset = json.loads(raw)["assets"]["windows"]
    archive = asset["archive"]
    match = INSTALLER_PATTERN.fullmatch(archive)
    size, digest = asset["bytes"], asset["sha256"]
    if not match or type(size) is not int or not 1 <= size <= MAX_INSTALLER_BYTES:
        raise ValueError("发布信息中的 Windows 安装包无效")
    if not re.fullmatch(r"[a-fA-F0-9]{64}", digest):
        raise ValueError("发布信息缺少有效的安装包校验值")
    latest = match[1]
    if asset.get("version") and asset["version"] != latest:
        raise ValueError("发布版本与安装包名称不一致")
    level = asset.get("level", "normal")
    notes = asset.get("notes", "")
    if level not in UPDATE_LEVELS or not isinstance(notes, str) or len(notes) > 4000:
        raise ValueError("发布信息中的更新等级或说明无效")
    return {"current": current, "latest": latest, "available": _version(latest) > _version(current),
            "archive": archive, "bytes": size, "sha256": digest.lower(),
            "desktop": is_desktop(), "level": level, "notes": notes}


def download_release(expected_version: str) -> dict:
    release = check_release()
    if not release["desktop"] or not release["available"] or expected_version != release["latest"]:
        raise ValueError("版本已变动或当前环境无需更新，请重新检查")
    folder = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "AgentTeam" / "Updates"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / release["archive"]
    digest = hashlib.sha256()
    size = 0
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=folder, prefix=".update-", suffix=".part", delete=False) as output:
            temporary = Path(output.name)
            with httpx.stream("GET", f"{UPDATE_ORIGIN}/downloads/{release['archive']}",
                              timeout=30, follow_redirects=False) as response:
                response.raise_for_status()
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > release["bytes"]:
                        raise ValueError("安装包大小与发布信息不符")
                    digest.update(chunk)
                    output.write(chunk)
        if size != release["bytes"] or digest.hexdigest() != release["sha256"]:
            raise ValueError("安装包完整性检查失败")
        temporary.replace(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return {"path": str(target)}


def launch_installer(path: str) -> None:
    subprocess.Popen([path, "--apply-update", "--install-dir", str(ROOT)],
                     cwd=str(Path(path).parent),
                     creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
                     env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"),
                     close_fds=True)
