"""重复文件查找器 —— 技能的实际执行部分。

判定方式：**内容哈希**（不是文件名）。
理由：`报告(1).docx` 和 `报告.docx` 名字不一样但内容一样 —— 这才是真正的
"重复"，也是用户真正在找的那种。反过来，同名但内容不同的文件不算。

安全策略：**只报告，绝不自动删**。重复文件里常常有一份是后来改过的，
只有用户知道该留哪一份。技能只负责把清单摆清楚。

性能做法：先按文件大小分桶（大小不同的一定不同），
再对同桶文件算 sha256 —— 这样只有"大小相同"的文件才要读磁盘，
大目录能快几十倍。
"""

from __future__ import annotations

import hashlib
import os
from collections import defaultdict
from pathlib import Path

#: 小于这个大小不查（快捷方式、系统小文件误报率高）
_MIN_BYTES = 1024

#: 单个文件超过这个大小不参与哈希（超大文件读盘太慢，且极少重复）
_MAX_BYTES = 512 * 1024 * 1024

#: 一次最多列出多少组（表太长没人看得下去）
_MAX_GROUPS = 20

#: 默认不扫的目录名（进去只会拖慢并产生噪音）
_SKIP_DIRS = {
    "$recycle.bin", "system volume information", "windows", "program files",
    "program files (x86)", "programdata", "node_modules", ".git", "__pycache__",
    ".venv", "venv", "appdata",
}


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


def _hash_file(p: Path) -> str | None:
    h = hashlib.sha256()
    try:
        with p.open("rb") as f:
            while True:
                chunk = f.read(1024 * 256)
                if not chunk:
                    break
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def _collect(root: Path, max_files: int = 400_000) -> list[Path]:
    """收集待查文件（跳过系统目录与超范围文件）。"""
    out: list[Path] = []
    for cur, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d.lower() not in _SKIP_DIRS and not d.startswith("~$")]
        for name in files:
            if name.startswith("."):
                continue
            p = Path(cur) / name
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_size < _MIN_BYTES or st.st_size > _MAX_BYTES:
                continue
            out.append(p)
            if len(out) >= max_files:
                return out
    return out


def _find_duplicates(root: Path) -> list[tuple[int, list[Path]]]:
    """返回 [(浪费字节, [路径…])] —— 每组至少 2 份。

    >> 这里**没有**走 Go 加速器，是量过之后决定的 <<
    同一棵 2.4 万文件、171MB 的树上：Python 3774ms，Go 3384ms，只有 1.1×。
    原因是这一步的瓶颈在磁盘读，不在解释器 —— 两边都得把同样的字节读一遍
    算 SHA-256，换语言改不了这个物理事实。走加速器只会多一层进程边界，
    所以按内容查重继续用这份 Python 实现。
    """
    files = _collect(root)
    by_size: dict[int, list[Path]] = defaultdict(list)
    for p in files:
        try:
            by_size[p.stat().st_size].append(p)
        except OSError:
            continue

    by_hash: dict[str, list[Path]] = defaultdict(list)
    for size, group in by_size.items():
        if len(group) < 2:
            continue          # 大小都不同，不用读盘
        for p in group:
            h = _hash_file(p)
            if h:
                by_hash[h].append(p)

    dupes: list[tuple[int, list[Path]]] = []
    for h, group in by_hash.items():
        if len(group) < 2:
            continue
        size = group[0].stat().st_size
        waste = size * (len(group) - 1)
        dupes.append((waste, sorted(group, key=lambda x: str(x))))
    dupes.sort(key=lambda kv: -kv[0])
    return dupes


def _resolve_root(args: dict) -> tuple[Path | None, str]:
    """决定扫哪里：query 里的路径 > 当前空间 > 报错。"""
    query = (args.get("query") or args.get("text") or "").strip()
    for token in query.replace("，", " ").replace(",", " ").split():
        t = token.strip("：:的「」\"'")
        if not t:
            continue
        p = Path(t)
        if p.is_dir():
            return p, str(p)

    space = args.get("space") or {}
    root = space.get("root") if isinstance(space, dict) else None
    if root and Path(root).is_dir():
        return Path(root), str(root)

    return None, ""


async def run(args: dict) -> str:
    from wda.textfmt import section

    root, shown = _resolve_root(args)
    if root is None:
        return (section("重复文件查找") + "\n\n"
                "  在哪找？给我一个目录就行：\n\n"
                "    找重复文件 D:\\照片\n\n"
                "  不想给目录也可以，我扫「当前空间」。")

    dupes = _find_duplicates(root)

    if not dupes:
        return (section("重复文件查找") + "\n\n"
                f"  扫完 {shown} —— 没有内容完全相同的文件。\n\n"
                "  干干净净。")

    total_waste = sum(w for w, _g in dupes)

    lines = [section("重复文件查找"), "",
             f"  {shown}", "",
             f"  找到 {len(dupes)} 组重复，多占 {_human(total_waste)}", ""]

    for i, (waste, group) in enumerate(dupes[:_MAX_GROUPS], 1):
        try:
            size = group[0].stat().st_size
        except OSError:
            size = 0
        lines.append(f"  【组 {i}】{_human(waste * 2 if len(group) == 2 else waste)}"
                     f"（{len(group)} 份，每份 {_human(size)}）")
        for p in group:
            lines.append(f"      {p}")
        lines.append("")

    if len(dupes) > _MAX_GROUPS:
        lines.append(f"  …… 还有 {len(dupes) - _MAX_GROUPS} 组没列")
        lines.append("")

    lines.append("  这些文件内容完全一样，只是名字或位置不同。")
    lines.append("  每组留一份就够了 —— 要我把多余的移到回收站吗？")
    lines.append("  回「移到回收站」我来处理（可指定保留哪一份）。")
    return "\n".join(lines)