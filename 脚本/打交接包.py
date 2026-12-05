"""打交接包 —— 干净、能跑、不含密钥

## 为什么不用简单的 zip 命令

三个理由：

1. **密钥**。`配置/配置.yaml` 里有真实 API Key（商汤日日新）。
   直接把项目压出去，等于把 Key 送给对方。要脱敏。
2. **体积**。项目 397M，其中 `.venv` 占 300M、`数据/` 62M（日志和历史记录）。
   打包不是为了备份自己的机器，是给对方一个能跑的最小集。
3. **垃圾**。`__pycache__`、`outputs/`、`备份/`、`工具/`（安装产物）
   对方一概用不上。

## 脱敏不只改一处

Key 出现在 `配置/配置.yaml` 和 `备份/.../配置.yaml` 两个地方。
所以这里是**遍历所有文本文件做替换**，而不是改某一个已知路径 ——
万一以后有人在别处贴了 Key，这条也兜得住。

输出到桌面，文件名带日期。
"""

from __future__ import annotations

import datetime
import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path

# >> 这个脚本自己就在 `脚本/` 里，所以要退两层 <<
# 写成 `.parent` 的话 ROOT 等于 `脚本/`，于是 wda/ 配置/ 文档/ 全都
# 「不存在」，打出来一个 0 字节的空包 —— 而脚本还会打印「自查通过」。
# **空包也能通过自查，这就是自查的盲区。**
ROOT = Path(__file__).resolve().parent.parent
桌面 = Path(os.path.expanduser("~")) / "Desktop"

#: 要打进包的东西（相对路径，目录会被整个递归带上）
带 = [
    "wda",
    "脚本",
    "配置",
    "文档",
    "技能",
    "开放技能",
    "桥接",          # 微信桥接脚本，不是白秋残留
    "素材",
    "启动.py",
    "装环境.py",
    "requirements.txt",
    "交接-给接手的人.md",
    "给Codex的提示词.txt",
    "使用说明.md",
    "变更记录.md",
]

#: 递归时要跳过的目录名 / 后缀
跳过目录 = {"__pycache__", ".git", "outputs", "node_modules", ".pytest_cache"}
# >> 只跳缓存和日志，不跳图片 <<
# 第一版把 .png/.svg/.ico 也跳了 —— 而 `wda/web/avatar.svg`
# 是前端头像（`/avatar.svg` 由服务端发出），素材里的 .ico 是程序图标。
# 跳过它们，界面就会缺图，而**这种缺失只有打开页面才看得见**，
# 打包时一切正常。
跳过后缀 = {".pyc", ".pyo", ".log", ".zip"}

#: 需要脱敏的文本后缀
文本后缀 = {".yaml", ".yml", ".json", ".md", ".py", ".txt", ".js", ".html", ".css"}

#: API Key 的形状。宁可多匹配，也不能漏 —— 漏一个就是把别人的钱送出去。
KEY_模式 = re.compile(
    r"(sk-[A-Za-z0-9]{16,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|ghp_[A-Za-z0-9]{20,}"
    r"|eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.)"
)


def 脱敏(文本: str) -> tuple[str, int]:
    """把密钥换掉，返回 (新文本, 替换次数)。"""
    次数 = [0]

    def 换(m: re.Match[str]) -> str:
        次数[0] += 1
        # >> 替换成空串，不留占位文字 <<
        # 第一版替换成「请在这里填你自己的 Key」。
        # 但程序只判 ，一串中文非空 -> 它以为配好了 ->
        # 真的拿这句话去请求 -> 失败 -> 报「网络不太顺」。
        # **占位文字让程序说谎，空值才让它说真话（缺 Key）。**
        return ""

    新 = KEY_模式.sub(换, 文本)
    return 新, 次数[0]


def 应该跳(path: Path) -> bool:
    if any(p in 跳过目录 for p in path.parts):
        return True
    return path.suffix.lower() in 跳过后缀


def main() -> int:
    时间戳 = datetime.datetime.now().strftime("%Y%m%d")
    包名 = f"AgentTeam-交接包-{时间戳}.zip"
    目标 = 桌面 / 包名

    暂存 = Path(tempfile.mkdtemp(prefix="xb_pack_"))
    包根 = 暂存 / "AgentTeam"
    包根.mkdir(parents=True, exist_ok=True)

    文件数 = 0
    剔除数 = 0
    脱敏数 = 0

    for 项 in 带:
        源 = ROOT / 项
        if not 源.exists():
            print(f"  跳过（不存在）：{项}")
            continue
        if 源.is_file():
            目标文件 = 包根 / 项
            目标文件.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(源, 目标文件)
            文件数 += 1
            continue
        for 子 in 源.rglob("*"):
            if not 子.is_file():
                continue
            相对 = 子.relative_to(ROOT)
            if 应该跳(相对):
                剔除数 += 1
                continue
            目标文件 = 包根 / 相对
            目标文件.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(子, 目标文件)
            文件数 += 1

    # 脱敏：遍历包内所有文本文件
    for 子 in 包根.rglob("*"):
        if not 子.is_file() or 子.suffix.lower() not in 文本后缀:
            continue
        try:
            原文 = 子.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        新文, 次数 = 脱敏(原文)
        if 次数:
            子.write_text(新文, encoding="utf-8")
            脱敏数 += 次数

    # 打 zip（中文名用 UTF-8，别用 GBK —— 对方多半不是 Windows）
    with zipfile.ZipFile(目标, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for 子 in 包根.rglob("*"):
            if 子.is_file():
                zf.write(子, 子.relative_to(暂存).as_posix())

    # >> 空包必须当场报错 <<
    # 第一次跑的时候 ROOT 算错了一层，所有目录都「不存在」，
    # 结果打出一个 0 文件 0 字节的包，而下面的密钥自查照样打印「通过」——
    # **空包当然没有密钥**。一个只会说好的自查，比没有自查更危险。
    if 文件数 == 0:
        print()
        print("错误：一个文件都没打进去。ROOT 可能算错了：", ROOT)
        print("       就在这个目录下找 wda/ 和 配置/ ——")
        for x in sorted(ROOT.iterdir())[:12]:
            print("        ", x.name, "(目录)" if x.is_dir() else "(文件)")
        return 2

    大小 = 目标.stat().st_size / 1024 / 1024
    print()
    print("=" * 52)
    print(f"包：{目标}")
    print(f"大小：{大小:.1f} MB")
    print(f"文件：{文件数} 个（剔除 {剔除数} 个缓存/日志/资源）")
    print(f"脱敏：{脱敏数} 处密钥")
    print("=" * 52)

    shutil.rmtree(暂存, ignore_errors=True)

    # >> 打完自查一遍 <<
    # 万一脱敏漏了，这里的检查能当场发现 ——
    # 因为「包里还有 Key」这件事，发出去以后就收不回来了。
    with zipfile.ZipFile(目标) as zf:
        残留 = []
        for n in zf.namelist():
            if not n.lower().endswith(tuple(文本后缀)):
                continue
            try:
                t = zf.read(n).decode("utf-8")
            except (UnicodeDecodeError, KeyError):
                continue
            if KEY_模式.search(t):
                残留.append(n)
    if 残留:
        print("警告：以下文件里还有疑似密钥，别发出去：")
        for n in 残留:
            print("  ", n)
        return 1
    print("自查：包内没有残留密钥")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
