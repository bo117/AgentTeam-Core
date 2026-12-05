from __future__ import annotations

import compileall
import hashlib
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = "0.7.3"
PACKAGE_NAME = f"AgentTeam-Server-{VERSION}-linux-x64"
DESKTOP = Path.home() / "Desktop"
STAGING_BASE = Path("D:/uitest")


def copy_tree(source: Path, target: Path) -> None:
    if not source.exists():
        raise FileNotFoundError(source)
    shutil.copytree(source, target, ignore=shutil.ignore_patterns(
        "__pycache__", "*.pyc", "*.pyo", ".pytest_cache", ".git"
    ))


def file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_manifest(root: Path) -> None:
    rows = []
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.name != "SHA256SUMS":
            rows.append(f"{file_hash(path)}  {path.relative_to(root).as_posix()}")
    (root / "SHA256SUMS").write_text("\n".join(rows) + "\n", encoding="utf-8", newline="\n")


def add_file(tar: tarfile.TarFile, path: Path, name: str, executable: bool = False) -> None:
    info = tarfile.TarInfo(name)
    data = path.read_bytes()
    info.size = len(data)
    info.mode = 0o755 if executable else 0o644
    info.mtime = int(path.stat().st_mtime)
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    import io

    tar.addfile(info, io.BytesIO(data))


def main() -> None:
    if not DESKTOP.is_dir():
        raise FileNotFoundError(f"桌面不存在：{DESKTOP}")
    STAGING_BASE.mkdir(parents=True, exist_ok=True)
    archive = DESKTOP / f"{PACKAGE_NAME}.tar.gz"
    checksum = DESKTOP / f"{PACKAGE_NAME}.tar.gz.sha256"

    with tempfile.TemporaryDirectory(prefix="agentteam-linux-", dir=STAGING_BASE) as temp:
        stage = Path(temp) / PACKAGE_NAME
        stage.mkdir()

        shutil.copy2(ROOT / "启动.py", stage / "启动.py")
        copy_tree(ROOT / "wda", stage / "wda")
        copy_tree(ROOT / "技能", stage / "技能")
        if (ROOT / "开放技能").exists():
            copy_tree(ROOT / "开放技能", stage / "开放技能")

        config = stage / "配置"
        config.mkdir()
        shutil.copy2(ROOT / "配置/配置示例-server.yaml", config / "配置示例-server.yaml")
        shutil.copy2(ROOT / "配置/人格.md", config / "人格.md")

        deploy = ROOT / "部署"
        for name in ("requirements-server.txt", ".env.example", "README-部署.md", "deploy.sh"):
            shutil.copy2(deploy / name, stage / name)
        copy_tree(deploy / "systemd", stage / "systemd")
        copy_tree(deploy / "nginx", stage / "nginx")
        scripts = stage / "scripts"
        scripts.mkdir()
        shutil.copy2(deploy / "scripts/backup.sh", scripts / "backup.sh")
        shutil.copy2(deploy / "scripts/upgrade.sh", scripts / "upgrade.sh")
        shutil.copy2(ROOT / "脚本/Linux鉴权自测.py", scripts / "linux_auth_test.py")


        if not compileall.compile_dir(stage, quiet=1, force=True):
            raise RuntimeError("Python 语法编译失败")
        for cache in stage.rglob("__pycache__"):
            shutil.rmtree(cache)

        result = subprocess.run(
            [sys.executable, str(stage / "scripts/linux_auth_test.py")],
            cwd=stage, text=True, capture_output=True, encoding="utf-8", errors="replace",
        )
        if result.returncode:
            print(result.stdout)
            print(result.stderr, file=sys.stderr)
            raise RuntimeError("Linux 鉴权自测失败")
        for cache in stage.rglob("__pycache__"):
            shutil.rmtree(cache)
        shutil.rmtree(stage / "数据", ignore_errors=True)
        forbidden = [path for path in stage.rglob("*") if path.name in {
            ".env", "配置.yaml", "账号.json", "credentials.json"
        }]
        if forbidden:
            raise RuntimeError(f"拒绝打包疑似凭据或私有配置文件：{forbidden}")

        (stage / "release.json").write_text(json.dumps({
            "name": "AgentTeam Server", "version": VERSION,
            "platform": "linux-x64", "kind": "server-source",
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        write_manifest(stage)

        directories = sorted({path.relative_to(stage).as_posix()
                              for path in stage.rglob("*") if path.is_dir()})
        with tarfile.open(archive, "w:gz", format=tarfile.PAX_FORMAT) as tar:
            for directory in directories:
                info = tarfile.TarInfo(f"{PACKAGE_NAME}/{directory}")
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                info.mtime = 0
                info.uid = info.gid = 0
                info.uname = info.gname = "root"
                tar.addfile(info)
            executable = {"deploy.sh", "scripts/backup.sh", "scripts/upgrade.sh"}
            for path in sorted(stage.rglob("*")):
                if path.is_file():
                    relative = path.relative_to(stage).as_posix()
                    add_file(tar, path, f"{PACKAGE_NAME}/{relative}", relative in executable)

    digest = file_hash(archive)
    checksum.write_text(f"{digest}  {archive.name}\n", encoding="utf-8", newline="\n")
    print(f"部署包：{archive}")
    print(f"大小：{archive.stat().st_size} 字节")
    print(f"SHA-256：{digest}")
    print(f"校验文件：{checksum}")


if __name__ == "__main__":
    main()
