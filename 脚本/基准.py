#!/usr/bin/env python
"""性能基准：把 xlsx 处理链路上每一步单独计时，并测事件循环是否被阻塞。

用法：
    .venv\\Scripts\\python 脚本\\基准.py                 # 自动生成测试文件并测
    .venv\\Scripts\\python 脚本\\基准.py <某个xlsx>       # 测指定的文件

关注的不是「绝对值多少」，而是：
  1. 哪些操作是**常数级**（看结构、预览）—— 这些必须毫秒级
  2. 哪些是**线性级**（统计行数、透视）—— 这些要看清每万行多少毫秒
  3. 有没有操作会**阻塞事件循环** —— 有的话整个 Agent 会假死
"""

from __future__ import annotations

import asyncio
import gc
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wda.config import WORKSPACE_DIR  # noqa: E402
from wda.modes.office import xlsx_stream  # noqa: E402

BIG = WORKSPACE_DIR / "基准_大表.xlsx"


def rss_mb() -> float:
    try:
        import psutil

        return psutil.Process(os.getpid()).memory_info().rss / 1024 / 1024
    except Exception:  # noqa: BLE001
        return 0.0


class Timer:
    def __init__(self, label: str) -> None:
        self.label = label
        self.peak = 0.0

    def __enter__(self):
        gc.collect()
        self.t0 = time.perf_counter()
        self.m0 = rss_mb()
        return self

    def __exit__(self, *exc):
        self.cost = time.perf_counter() - self.t0
        self.peak = rss_mb() - self.m0
        print(f"  {self.label:<38} {self.cost:>8.3f}s   内存 {self.peak:>+7.1f}MB")
        return False


def make_big(path: Path, target_mb: int = 20) -> Path:
    """造一个跟真实导出文件形状接近的大表：列多、行多、有大段文本。"""
    from openpyxl import Workbook

    if path.exists() and path.stat().st_size / 1024 / 1024 >= target_mb * 0.9:
        print(f"复用已有测试文件：{path}  ({path.stat().st_size/1024/1024:.1f}MB)")
        return path

    print(f"生成 {target_mb}MB 测试文件…")
    t0 = time.perf_counter()
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("明细")
    ws.append([
        "订单号", "下单日期", "客户名称", "地区", "渠道", "产品名称",
        "数量", "单价", "金额", "成本", "毛利", "备注",
    ])
    regions = ["华东", "华北", "华南", "西南", "东北", "华中", "西北"]
    channels = ["线上", "门店", "分销", "团购"]
    # 12 列、约 150 字节/行 —— 接近真实业务表，而不是窄表
    rows = int(target_mb * 1024 * 1024 / 150)
    for i in range(rows):
        ws.append([
            f"SO{i:08d}", "2026-09-15", f"客户{i % 5000:05d}有限公司",
            regions[i % 7], channels[i % 4], f"产品型号-{i % 120:03d}",
            (i % 40) + 1, 128 + (i % 20) * 60, ((i % 40) + 1) * (128 + (i % 20) * 60),
            ((i % 40) + 1) * 80, ((i % 40) + 1) * (48 + (i % 20) * 60),
            f"这是一段用于撑满体积的备注文本，模拟真实业务表里的描述字段 {i}",
        ])
    wb.save(path)
    print(f"  生成完毕 {time.perf_counter()-t0:.1f}s  实际 "
          f"{path.stat().st_size/1024/1024:.1f}MB / {rows+1} 行\n")
    return path


async def bench_file(path: Path) -> int:
    from wda.modes.office import excel_ops

    size_mb = path.stat().st_size / 1024 / 1024
    print("=" * 70)
    print(f"文件：{path.name}   {size_mb:.1f}MB")
    print("=" * 70)

    with Timer("sheet_names") as t_names:
        names = xlsx_stream.sheet_names(path)
    with Timer("dimensions（读 <dimension>）") as t_dims:
        dims = xlsx_stream.dimensions(path)
    print(f"    → {names}  {dims}")

    print("\n--- 常数级操作（应该毫秒级）---")
    with Timer("iter_rows(limit=5)") as t5:
        list(xlsx_stream.iter_rows(path, limit=5))
    with Timer("inspect_workbook（完整）") as t_inspect:
        r = excel_ops.inspect_workbook(str(path))
    print(f"    → {r.text.splitlines()[0]}")
    with Timer("preview(rows=10)") as t_preview:
        excel_ops.preview(str(path), rows=10)

    print("\n--- 线性级操作 ---")
    with Timer("count_rows（统计全部行）") as t_count:
        n = excel_ops.count_rows(str(path))
    print(f"    → {n.text}")

    with Timer("iter_rows 全量（纯解析）") as t_full:
        total = sum(1 for _ in xlsx_stream.iter_rows(path))
    print(f"    → {total} 行   {total/max(t_full.cost,1e-6)/1000:.0f}k 行/秒")

    with Timer("read_dataframe（全量进 pandas）") as t_df:
        df, _ = xlsx_stream.read_dataframe(path)
    print(f"    → {df.shape}")

    with Timer("pivot_table（地区 × 金额）") as t_pivot:
        excel_ops.pivot_table(str(path), out="基准_透视.xlsx", index=["地区"], values=["金额"])

    print("\n--- 就地变换（读全表 + 重写全表）---")
    with Timer("dedupe（按订单号去重并重写）") as t_dedupe:
        excel_ops.dedupe(str(path), keys=["订单号"])

    # 清理产出
    for f in ("基准_透视.xlsx",):
        p = WORKSPACE_DIR / f
        if p.exists():
            p.unlink()

    print("\n" + "=" * 70)
    print("事件循环阻塞测试（关键：会卡死整个 Agent 的就是这个）")
    print("=" * 70)
    return await _bench_event_loop(path)


async def _bench_event_loop(path: Path) -> int:
    """测「离线规则模式下走 office 快路」到底会不会堵住事件循环。"""
    from wda.modes.base import ModeContext
    from wda.modes.office import OfficeMode
    from wda.schemas import InboundMessage
    from wda.session import get_sessions

    # 心跳：每 50ms 打一次，被阻塞时会出现明显的间隔空洞
    ticks: list[float] = []
    stop = asyncio.Event()

    async def heartbeat() -> None:
        while not stop.is_set():
            ticks.append(time.perf_counter())
            try:
                await asyncio.wait_for(stop.wait(), timeout=0.05)
            except asyncio.TimeoutError:
                pass

    msg = InboundMessage(channel="cli", sender="bench", text="数一下这个表有多少行")
    st = get_sessions().get(msg.session_key)
    st.context_file = str(path)

    hb = asyncio.create_task(heartbeat())
    t0 = time.perf_counter()
    try:
        await asyncio.wait_for(
            OfficeMode().handle(ModeContext(msg=msg, session=st, text="数一下这个表有多少行")),
            timeout=180,
        )
    except asyncio.TimeoutError:
        print("  办公快路超时（>180s）")
    cost = time.perf_counter() - t0
    stop.set()
    await hb

    gaps = [b - a for a, b in zip(ticks, ticks[1:])]
    worst = max(gaps) if gaps else 0.0
    print(f"  办公快路总耗时        {cost:>8.3f}s")
    print(f"  心跳最长间隔          {worst:>8.3f}s   ← 超过 1s 说明事件循环被堵住了")
    if worst > 1.0:
        print(f"  >> 事件循环被阻塞 {worst:.1f}s。这段时间内 Agent 收不到任何消息。")
        return 1
    print("  事件循环通畅。")
    return 0


def main() -> int:
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else make_big(BIG)
    if not target.exists():
        print(f"文件不存在：{target}")
        return 2
    return asyncio.run(bench_file(target))


if __name__ == "__main__":
    sys.exit(main())
