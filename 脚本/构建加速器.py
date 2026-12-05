"""把 Go 加速器编译到 core/bin/，并做一次进程内自检。

用法：.venv/Scripts/python.exe 脚本/构建加速器.py
      可选 --go <go.exe 路径>；默认查 PATH，再查 D:/tools/go/bin。
产物 core/bin/atcore.exe 不进版本库（见 .gitignore），由本脚本生成。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / "core"
OUT = CORE / "bin"
NAME = "atcore.exe" if os.name == "nt" else "atcore"


def find_go() -> str:
    explicit = [arg.split("=", 1)[1] for arg in sys.argv[1:] if arg.startswith("--go=")]
    candidates = list(explicit)
    found = shutil.which("go")
    if found:
        candidates.append(found)
    candidates.append("D:/tools/go/bin/go.exe")
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    raise SystemExit("找不到 go 工具链。装一个 Go 1.21+，或用 --go=<路径> 指定。")


def main() -> int:
    go = find_go()
    env = dict(os.environ)
    env.setdefault("GOPROXY", "https://goproxy.cn,direct")
    env.setdefault("GOTOOLCHAIN", "local")
    OUT.mkdir(parents=True, exist_ok=True)
    target = OUT / NAME
    print(f"go      {go}")
    print(f"输出    {target}")
    build = subprocess.run(
        [go, "build", "-trimpath", "-ldflags", "-s -w", "-o", str(target), "./cmd/atcore"],
        cwd=CORE, env=env, capture_output=True, text=True,
    )
    if build.returncode != 0:
        print(build.stdout[-2000:])
        print(build.stderr[-4000:])
        raise SystemExit("编译失败")
    print(f"体积    {target.stat().st_size / 1024 / 1024:.1f} MB")

    check = subprocess.run([str(target)], input='{"id":"1","op":"ping"}\n',
                           capture_output=True, text=True, timeout=30)
    print(f"自检    {check.stdout.strip() or check.stderr.strip()}")
    return 0 if '"ok":true' in check.stdout else 1


if __name__ == "__main__":
    raise SystemExit(main())
