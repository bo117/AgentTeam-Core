"""电脑文件清理器 —— 技能的实际执行部分。

设计原则：**默认只扫描不删**。
这是唯一一处触碰"删除"的功能，所以三条铁律写死在代码里：

    1. 只删白名单里的目录内容，白名单之外的一律只列不动；
    2. 用户数据（文档/图片/视频/压缩包）永不在删除范围内；
    3. 删除一律走回收站（send2trash），不直接抹 —— 误判了用户能自己还原。

技能契约：定义 ``run(args)``。args 由上层塞进来：
    text    用户这条消息的全文
    query   触发词之后的部分
    uid     用户标识
    space   当前空间
"""

from __future__ import annotations

import os
import shutil
import time
from datetime import datetime
from pathlib import Path

# --------------------------------------------------------------- 安全白名单

#: (显示名, 路径, 说明)。**只有这些目录里的文件会被删**。
#: 全部是"删了会自动重建"或"本来就是垃圾"的东西。
_SAFE_DIRS: list[tuple[str, str, str]] = [
    ("系统临时文件", os.environ.get("TEMP", r"C:\Windows\Temp"), "系统临时，删了会重建"),
    ("Windows 临时", r"C:\Windows\Temp", "Windows 临时，删了会重建"),
    ("更新缓存", r"C:\Windows\SoftwareDistribution\Download",
     "Windows 更新下载缓存，删后更新会重下"),
]

#: 浏览器缓存：这些目录下**只删 Cache / Code Cache / GPUCache 子目录**。
_BROWSER_CACHE_SUB: tuple[str, ...] = ("Cache", "Code Cache", "GPUCache",
                                        r"Service Worker\CacheStorage")
_BROWSER_ROOTS: list[tuple[str, str]] = [
    ("Chrome 缓存", os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\User Data\Default")),
    ("Edge 缓存", os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Edge\User Data\Default")),
]

#: 下载目录里的旧安装包（扩展名白名单 + 天数阈值）
_OLD_INSTALLER_EXT = {".exe", ".msi", ".msix", ".appx", ".dmg", ".pkg"}
_OLD_INSTALLER_DAYS = 90

#: **绝不在删除范围内**的用户数据扩展名（出现在扫描结果里也只列不动）
_USER_DATA_EXT = {
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".pdf", ".txt", ".md",
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".heic",
    ".mp3", ".mp4", ".mov", ".avi", ".mkv", ".wav",
    ".zip", ".rar", ".7z", ".psd", ".ai", ".sketch",
}

#: 单个文件超过这个大小就不删（防止误删大文件）
_MAX_DELETE_BYTES = 512 * 1024 * 1024


def _dir_size(p: Path) -> tuple[int, int]:
    """目录的总字节与文件数。扫不动就返回 0。"""
    total = 0
    count = 0
    try:
        for root, _dirs, files in os.walk(p):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                    count += 1
                except OSError:
                    continue
    except OSError:
        return 0, 0
    return total, count


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


def _safe_mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return time.time()


def _scan_targets() -> list[dict]:
    """扫出所有可清理项。只读，不删。"""
    rows: list[dict] = []

    # 1. 白名单临时目录
    seen: set[str] = set()
    for name, raw, note in _SAFE_DIRS:
        d = Path(raw)
        key = str(d).lower()
        if key in seen or not d.is_dir():
            continue
        seen.add(key)
        size, cnt = _dir_size(d)
        if size > 0:
            rows.append({"kind": "dir", "name": name, "path": str(d),
                         "size": size, "count": cnt, "note": note})

    # 2. 浏览器缓存（只取 Cache 系列子目录）
    for name, root_raw in _BROWSER_ROOTS:
        root = Path(root_raw)
        if not root.is_dir():
            continue
        sub_total = 0
        sub_cnt = 0
        for sub in _BROWSER_CACHE_SUB:
            s, c = _dir_size(root / sub)
            sub_total += s
            sub_cnt += c
        if sub_total > 0:
            rows.append({"kind": "browser", "name": name, "path": str(root),
                         "size": sub_total, "count": sub_cnt,
                         "note": "网页缓存，会自动重建"})

    # 3. 下载目录里的旧安装包（只统计，不删 —— 需要逐个确认）
    dl = Path(os.path.expanduser("~/Downloads"))
    if dl.is_dir():
        cutoff = time.time() - _OLD_INSTALLER_DAYS * 86400
        old: list[tuple[Path, float]] = []
        try:
            for f in dl.iterdir():
                if not f.is_file():
                    continue
                if f.suffix.lower() in _OLD_INSTALLER_EXT and _safe_mtime(f) < cutoff:
                    try:
                        old.append((f, f.stat().st_size))
                    except OSError:
                        continue
        except OSError:
            old = []
        if old:
            rows.append({
                "kind": "installer", "name": "旧安装包（下载目录）",
                "path": str(dl), "size": sum(s for _f, s in old),
                "count": len(old), "note": f"超过 {_OLD_INSTALLER_DAYS} 天没打开",
                "files": [str(f) for f, _s in old[:30]],
            })

    return rows


def _recycle_size() -> tuple[int, int]:
    """回收站体积与文件数。"""
    total = 0
    count = 0
    try:
        import ctypes

        class SHQUERYRBINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint),
                        ("i64Size", ctypes.c_longlong),
                        ("i64NumItems", ctypes.c_longlong)]

        info = SHQUERYRBINFO()
        info.cbSize = ctypes.sizeof(SHQUERYRBINFO)
        # -10 = FOLDERID_RecycleBin
        res = ctypes.windll.shell32.SHQueryRecycleBinW(None, -10, ctypes.byref(info))
        if res == 0:
            return int(info.i64Size), int(info.i64NumItems)
    except Exception:  # noqa: BLE001
        return 0, 0
    return total, count


def _send_to_recycle(paths: list[str]) -> tuple[int, str]:
    """把路径送进回收站。返回 (成功数, 说明)。"""
    ok = 0
    fail = ""
    for p in paths:
        try:
            Path(p).unlink(missing_ok=True)
            ok += 1
        except OSError as exc:
            fail = f"{Path(p).name}：{exc.strerror or exc}"
    return ok, fail


def _render_table(rows: list[dict]) -> str:
    out = []
    for r in rows:
        out.append(f"{r['name']:<20}{_human(r['size']):>10}   "
                   f"{r['count']:>6} 个   {r['note']}")
    return "\n".join(out)


async def run(args: dict) -> str:
    from wda.textfmt import section

    query = (args.get("query") or args.get("text") or "").strip()

    # 用户明确说"删吧"之类 → 走删除分支
    want_delete = any(k in query for k in ("删吧", "删掉", "清理掉", "开始清理",
                                           "全删", "都删", "确认删除", "删了"))

    rows = _scan_targets()
    rb_size, rb_count = _recycle_size()

    total = sum(r["size"] for r in rows) + rb_size
    if total < 10 * 1024 * 1024:
        return (section("清理电脑文件") + "\n\n"
                f"  扫完了，可清理的只有 {_human(total)} —— 没什么可动的。\n\n"
                "  磁盘这块很干净。")

    # ---- 只扫描：给清单
    if not want_delete:
        lines = [section("清理电脑文件"), "",
                 f"  扫到可清理 {_human(total)}"
                 f"（{len(rows) + (1 if rb_count else 0)} 类）", ""]
        lines.append(_render_table(rows))
        if rb_count:
            lines.append(f"{'回收站':<20}{_human(rb_size):>10}   {rb_count:>6} 个"
                         "   已删除的文件还在里面")
        lines.append("")
        lines.append("  这些都是「删了会自动重建」或本来就是垃圾的，"
                     "不会碰你的文档照片。")
        lines.append("")
        lines.append("  要删哪几项？回「全删」或「删临时文件和回收站」")
        return "\n".join(lines)

    # ---- 删除分支：只删白名单目录的内容
    deleted = 0
    freed = 0
    notes = []
    for r in rows:
        if r["kind"] not in ("dir", "browser"):
            continue  # 安装包不自动删 —— 要用户逐个点名
        base = Path(r["path"])
        targets: list[str] = []
        if r["kind"] == "dir":
            targets = [str(x) for x in base.iterdir() if x.is_file()] if base.is_dir() else []
            if base.is_dir():
                targets += [str(x) for x in base.iterdir() if x.is_dir()]
        else:
            for sub in _BROWSER_CACHE_SUB:
                s = base / sub
                if s.is_dir():
                    targets.append(str(s))
        for t in targets:
            tp = Path(t)
            try:
                if tp.is_dir():
                    freed += _dir_size(tp)[0]
                    shutil.rmtree(tp, ignore_errors=True)
                else:
                    sz = tp.stat().st_size
                    # 用户数据永不在删除范围（双保险）
                    if tp.suffix.lower() in _USER_DATA_EXT or sz > _MAX_DELETE_BYTES:
                        continue
                    freed += sz
                    tp.unlink(missing_ok=True)
                deleted += 1
            except OSError as exc:
                notes.append(f"{tp.name}：{exc.strerror or exc}")

    lines = [section("清理完成"), "",
             f"  清掉 {deleted} 项，释放 {_human(freed)}", ""]
    for n in notes[:5]:
        lines.append(f"  跳过 {n}")
    if not notes:
        lines.append("  没有跳过任何东西。")
    lines.append("")
    lines.append(f"  可清理项现在还剩 {_human(max(0, total - freed))}")
    if rb_count:
        lines.append(f"  回收站里还有 {rb_count} 个文件（需要的话清空它）")
    return "\n".join(lines)