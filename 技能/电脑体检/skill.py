"""电脑体检 —— 技能的实际执行部分。

只读技能：只采集、只报告，**不碰任何东西**。
用户说「电脑很卡」时，真正想知道的是「哪一项卡住了」，所以输出按
严重程度排序，第一行直接给结论。

数据全部实时读，不写死、不估算。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

_W = 74


def _pad(s: str, w: int) -> str:
    """按显示宽度补空格（中文算两格），保证表格能对齐。"""
    n = sum(2 if ord(c) > 0x2E80 else 1 for c in s)
    return s + " " * max(0, w - n)


def _pct(v: float) -> str:
    """百分比 + 前导空格：85% 和「← 头号问题」之间留一点呼吸。"""
    return f" {v:.0f}%"


def _gb(n: float) -> str:
    return f"{n / 1024 ** 3:.1f} GB"


def _mem_info() -> tuple[float, float, list[tuple[str, float]]] | None:
    """(已用 GB, 总量 GB, 按占用排序的进程列表)。"""
    try:
        import psutil
    except ImportError:
        return None
    vm = psutil.virtual_memory()
    used, total = vm.used / 1024 ** 3, vm.total / 1024 ** 3
    procs: list[tuple[str, float]] = []
    for p in psutil.process_iter(["name", "memory_info"]):
        try:
            mi = p.info.get("memory_info")
            if mi and mi.rss > 80 * 1024 * 1024:      # 只看 >80MB 的
                procs.append((p.info.get("name") or "?", mi.rss / 1024 ** 3))
        except Exception:  # noqa: BLE001
            continue
    procs.sort(key=lambda kv: -kv[1])
    return used, total, procs[:5]


def _cpu_info() -> tuple[float, int] | None:
    try:
        import psutil
        # 采样 0.3 秒：够真实，又不至于让用户等
        return psutil.cpu_percent(interval=0.3), psutil.cpu_count(logical=True) or 0
    except Exception:  # noqa: BLE001
        return None


def _disk_info() -> list[tuple[str, float, float]]:
    """[(盘符, 已用 GB, 总量 GB)]，只看固定盘。"""
    out: list[tuple[str, float, float]] = []
    for letter in "CDEFGH":
        path = Path(f"{letter}:\\")
        if not path.is_dir():
            continue
        try:
            import psutil

            du = psutil.disk_usage(str(path))
        except Exception:  # noqa: BLE001
            try:
                total = shutil.disk_usage(str(path))
                du = total
            except Exception:  # noqa: BLE001
                continue
        out.append((f"{letter}:", du.used / 1024 ** 3, du.total / 1024 ** 3))
    return out


def _startup_count() -> int:
    """开机自启项数量。Windows 用注册表 Run 键 + 启动目录。"""
    if sys.platform != "win32":
        return 0
    n = 0
    try:
        import winreg

        for root, path in (
            (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run"),
            (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Run"),
        ):
            try:
                with winreg.OpenKey(root, path) as k:
                    n += winreg.QueryInfoKey(k)[0]
            except OSError:
                pass
    except ImportError:
        pass
    startup = os.path.expandvars(r"%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup")
    if os.path.isdir(startup):
        try:
            n += len([f for f in os.listdir(startup) if f.lower().endswith(".lnk")])
        except OSError:
            pass
    return n


def _verdict(mem_pct: float | None, disks: list[tuple[str, float, float]],
             cpu: float | None, startup: int) -> list[str]:
    """按严重程度给结论，第一条就是最要紧的。"""
    out: list[tuple[str, int, str]] = []

    if mem_pct is not None:
        if mem_pct >= 85:
            out.append((f"卡顿主因是内存（已用 {mem_pct:.0f}%）", 0, ""))
        elif mem_pct >= 70:
            out.append((f"内存偏紧（已用 {mem_pct:.0f}%）", 2, ""))
    if disks:
        worst = max(disks, key=lambda d: d[1] / d[2] if d[2] else 0)
        pct = worst[1] / worst[2] * 100 if worst[2] else 0
        if pct >= 90:
            out.append((f"{worst[0]} 空间紧张（已用 {pct:.0f}%）", 1, ""))
        elif pct >= 80:
            out.append((f"{worst[0]} 空间偏紧（已用 {pct:.0f}%）", 3, ""))
    if cpu is not None and cpu >= 85:
        out.append((f"CPU 正在跑满（{cpu:.0f}%）", 1, ""))
    if startup >= 40:
        out.append((f"开机自启项偏多（{startup} 个）", 3, ""))

    if not out:
        return ["各项都正常，没有明显瓶颈"]
    out.sort(key=lambda x: x[1])
    return [t[0] for t in out]


async def run(args: dict) -> str:
    from wda.textfmt import section

    query = (args.get("query") or args.get("text") or "").strip()

    mem = _mem_info()
    cpu = _cpu_info()
    disks = _disk_info()
    startup = _startup_count()

    mem_pct = (mem[0] / mem[1] * 100) if mem and mem[1] else None
    cpu_pct = cpu[0] if cpu else None
    verdicts = _verdict(mem_pct, disks, cpu_pct, startup)

    lines = [section("电脑体检"), "", "  " + "　".join(verdicts), ""]

    urgent: list[str] = []
    normal: list[str] = []

    # ---- 内存
    if mem:
        used, total, procs = mem
        flag = "← 头号问题" if (mem_pct or 0) >= 85 else ""
        line = f"  {_pad('内存', 8)}{_pad(f'{used:.1f} / {total:.1f} GB', 22)}"
        line += _pct(mem_pct) + flag if mem_pct is not None else ""
        (urgent if (mem_pct or 0) >= 85 else normal).append(line)
        if procs:
            top = " · ".join(f"{n} {g:.1f}G" for n, g in procs[:3])
            (urgent if (mem_pct or 0) >= 85 else normal).append(
                f"  {_pad('', 8)}{_pad('占用前 3：' + top, 60)}")

    # ---- 磁盘
    for letter, used, total in disks:
        pct = used / total * 100 if total else 0
        flag = "← 空间紧张" if pct >= 90 else ""
        line = f"  {_pad('磁盘', 8)}{_pad(f'{letter} 已用 {used:.0f} / {total:.0f} GB', 22)}"
        line += _pct(pct) + flag
        (urgent if pct >= 90 else normal).append(line)

    # ---- CPU
    if cpu_pct is not None:
        flag = "← 正在跑满" if cpu_pct >= 85 else ""
        line = f"  {_pad('CPU', 8)}{_pad(f'{cpu_pct:.0f}%' + (f'（{cpu[1]} 核）' if cpu else ''), 22)}{flag}"
        (urgent if cpu_pct >= 85 else normal).append(line)

    # ---- 开机项
    flag = "← 偏多" if startup >= 40 else ""
    (urgent if startup >= 40 else normal).append(
        f"  {_pad('开机项', 8)}{_pad(str(startup) + ' 个', 22)}{flag}")

    if urgent:
        lines += ["  【要紧】"] + urgent + [""]
    if normal:
        lines += ["  【正常】"] + normal + [""]

    # ---- 下一步建议
    lines.append("  建议按这个顺序处理：")
    steps: list[str] = []
    if mem_pct and mem_pct >= 85 and mem and mem[2]:
        steps.append("1. 关掉不用的浏览器标签页（能立刻释放几个 G）")
    if any(u[1] / u[2] >= 0.9 for u in disks if u[2]):
        steps.append("2. 清一下磁盘（问我「清理电脑文件」就行）")
    if cpu_pct and cpu_pct >= 85:
        steps.append("3. 关掉最占 CPU 的程序（告诉我程序名，我帮你看）")
    if startup >= 40:
        steps.append("4. 关掉不用的开机自启项（问我，我列给你挑）")
    if not steps:
        steps.append("1. 目前没发现明显问题，正常用就好")
    lines += ["    " + s for s in steps]

    if steps and "清理电脑文件" in steps[0]:
        lines.append("")
        lines.append("  直接说「清理电脑文件」我来跑。")
    return "\n".join(lines)