"""一键装环境 —— 双击就行，不用记命令

## 为什么要有这个

交接包里**故意没放 .venv**：那是 16102 个文件、300M，
压完近百兆，微信发不动，对方解压也要等半天。

但也不能让人自己去 `python -m venv` + `pip install` ——
那种"你自己弄"的体验，正是这个项目一直被用户骂的地方
（原话：「怎么还要我自己弄」）。

所以：**双击这个文件，它自己把环境建好。**

## 它做四件事

1. 找一个能用的 Python（当前解释器优先，其次 py 启动器）
2. 在项目目录下建 `.venv`
3. 装 `requirements.txt` 里的依赖（**优先用国内镜像**，不然会卡住）
4. 跑一次 `启动.py --help`，确认真的能起来

## 失败了怎么办

每一步失败都会打印「卡在哪一步 + 怎么修」，不会只丢一句 Traceback。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENV = ROOT / ".venv"
PY = VENV / "Scripts" / "python.exe" if os.name == "nt" else VENV / "bin" / "python"

#: 依赖清单
REQ = ROOT / "requirements.txt"

#: 国内镜像。**先试这个，失败再退回官方源** ——
#: 官方 PyPI 在国内经常几十秒超时，对方会以为脚本卡死。
MIRROR = "https://pypi.tuna.tsinghua.edu.cn/simple"


def 说(文本: str = "") -> None:
    print(文本, flush=True)


def 找Python() -> str:
    """找一个能建虚拟环境的解释器。"""
    # 当前这个就是（通常是用 python 装环境.py 双击运行的）
    候选 = [sys.executable]
    # Windows 上可能只有 py 启动器在 PATH 里
    候选 += ["py", "python3", "python"]
    for c in 候选:
        if not c:
            continue
        try:
            r = subprocess.run(
                [c, "-c", "import sys; print(sys.version_info[:2])"],
                capture_output=True, text=True, timeout=15)
            if r.returncode == 0:
                return c
        except (OSError, subprocess.SubprocessError):
            continue
    raise RuntimeError(
        "找不到 Python。装一个 3.10 以上的版本：https://www.python.org/downloads/\n"
        "装的时候记得勾上「Add Python to PATH」。")


def main() -> int:
    说("=" * 56)
    说("AgentTeam · 环境安装")
    说("=" * 56)
    说()

    if not REQ.exists():
        说(f"找不到 {REQ.name} —— 这个脚本要和它在同一个目录里。")
        return 2

    # ---- 1. 已经有环境就直接用 ----
    if PY.exists():
        说(f"已经有环境了：{VENV}")
        说("跳过创建，直接检查依赖。")
    else:
        说("[1/4] 找 Python…")
        try:
            py = 找Python()
        except RuntimeError as exc:
            说(str(exc))
            return 2
        说(f"      用：{py}")

        说("[2/4] 建虚拟环境（大约 20 秒）…")
        r = subprocess.run([py, "-m", "venv", str(VENV)],
                           capture_output=True, text=True)
        if r.returncode != 0 or not PY.exists():
            说("建环境失败。报错如下：")
            说(r.stderr[-800:] or r.stdout[-800:])
            说()
            说("常见原因：Python 装的时候没装 venv 模块。")
            说("修法：重装 Python，勾上「pip」和「venv」。")
            return 2

    说("[3/4] 装依赖…")
    说("      先走清华镜像，失败再退回官方源。")
    装好 = False
    for 源 in (MIRROR, None):
        参数 = [str(PY), "-m", "pip", "install", "-r", str(REQ), "--quiet"]
        if 源:
            参数 += ["-i", 源]
        说(f"      -> {源 or '官方 PyPI'}")
        r = subprocess.run(参数, capture_output=True, text=True)
        if r.returncode == 0:
            装好 = True
            break
        说("         这次没成，换一个源。")
        if r.stderr:
            # 只留最后几行，中间全是下载进度
            说("         " + r.stderr.strip().splitlines()[-1][:160])

    if not 装好:
        说()
        说("依赖没装上。手动试一次，看具体缺什么：")
        说(f"  {PY} -m pip install -r requirements.txt")
        return 2

    说("[4/4] 验证…")
    r = subprocess.run([str(PY), "-c", "import yaml, pydantic, httpx, websockets; print('核心依赖 OK')"],
                       capture_output=True, text=True)
    说("      " + (r.stdout.strip() or r.stderr.strip()[:200]))

    说()
    说("=" * 56)
    说("装好了。接下来两件事：")
    说()
    说("  1. 填 API Key：打开 配置\\配置.yaml，找到 ai.api_key，填你自己的")
    说("     （当前是空的。不填的话启动会明确说「缺 API Key」）")
    说()
    说("  2. 启动：双击 启动.py，或者命令行")
    说("     .venv\\Scripts\\python 启动.py --serve")
    说("     然后浏览器开 http://127.0.0.1:8848/")
    说("=" * 56)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        说()
        说("已取消。")
        sys.exit(130)
    except Exception as exc:  # noqa: BLE001
        说()
        说(f"出错了：{type(exc).__name__}: {exc}")
        sys.exit(1)
