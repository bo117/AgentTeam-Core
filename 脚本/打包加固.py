"""发布加固：把发布目录里的 .py 编成 .pyc，并删掉源码。

先把话说清楚
------------
Python 不是可编译语言，**任何"加固"都只能提高逆向成本，不能保证不可逆**。
这个脚本做的是最基本的几件事：

  1. 复制一份干净的项目到 ``dist/AgentTeam``（不带 .venv / 数据 / 日志）；
  2. 用 ``compileall`` 生成 **legacy 形式** 的 ``module.pyc``（和 .py 同级，
     没有源码时 Python 仍能 import）；
  3. 删掉所有 .py（启动入口和一个 .bat 除外，方便排查）；
  4. 保留 LICENSE / NOTICE / 水印信息，方便维权。

它挡不住决心足够的人；但它能挡住「拷走源码改个名字就当自己的」这一类。
真要更强，得用商业混淆器（如 PyArmor），那要单独买授权。

跑法：
    .venv/Scripts/python.exe 脚本/打包加固.py
输出：
    dist/AgentTeam/     可直接运行的目录
    dist/AgentTeam.zip  整个发布包
"""
from __future__ import annotations

import compileall
import shutil
import sys
import zipfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist" / "AgentTeam"
ZIP = ROOT / "dist" / "AgentTeam.zip"

SKIP_DIRS = {".venv", "__pycache__", ".git", "dist", "数据", "日志", "node_modules"}
#: 这些文件保持源码：启动入口与装环境需要能被普通的 python 直接跑。
KEEP_SRC = {"启动.py", "装环境.py"}


def copy_tree() -> None:
    if DIST.exists():
        shutil.rmtree(DIST)
    DIST.mkdir(parents=True)

    def ignore(dirpath: str, names: list[str]) -> set[str]:
        out = set()
        for n in names:
            p = Path(dirpath) / n
            if n in SKIP_DIRS or p.is_dir() and n in SKIP_DIRS:
                out.add(n)
            if n.endswith((".pyc", ".pyo")) or n.endswith(".log"):
                out.add(n)
        return out

    shutil.copytree(ROOT, DIST, ignore=ignore, dirs_exist_ok=True)
    # 数据目录不带走；第一次运行会在 D 盘/最大盘自动建
    for junk in ("数据", "dist", ".venv"):
        p = DIST / junk
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)


def compile_and_strip() -> tuple[int, int]:
    # legacy=True：生成 module.pyc 而不是 __pycache__/module.cpython-312.pyc，
    # 源码删掉后 Python 仍能从同级 .pyc 导入。
    compileall.compile_dir(str(DIST), legacy=True, quiet=1, force=True)
    removed = 0
    for py in DIST.rglob("*.py"):
        if py.name in KEEP_SRC:
            continue
        try:
            py.unlink()
            removed += 1
        except OSError:
            pass
    left = sum(1 for _ in DIST.rglob("*.pyc"))
    return removed, left


def main() -> int:
    copy_tree()
    removed, pyc = compile_and_strip()
    with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in DIST.rglob("*"):
            if f.is_file():
                zf.write(f, f.relative_to(DIST.parent))
    print(f"发布目录：{DIST}")
    print(f"删除源码 {removed} 个 · 保留 .pyc {pyc} 个")
    print(f"压缩包：{ZIP}")
    print("提醒：这只提高逆向成本，不保证不可逆；商业授权请自备混淆方案。")
    return 0


if __name__ == "__main__":
    sys.exit(main())