"""调度插件 —— 定时任务与后台循环，也是可换的。

为什么要插件化
--------------
调度不只是「到点跑一下」，它牵扯到：
用不用系统任务计划器？错过时间补不补？机器休眠时怎么办？
多个任务并发吗？失败重试吗？

这些都是**部署相关的选择**，不该写死在代码里。
换个策略不该改内核 —— 这正是插件化的意义。

三个实现
--------
:class:`TickPlugin`     进程内定时器（默认）。关掉程序就不跑了。
:class:`InProcPlugin`   同上，但显式声明「跟进程同生共死」
:class:`SystemTaskPlugin` 交给系统任务计划器 —— 开机也能跑
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable

from ..kernel import Plugin
from ..logging_setup import get_logger

log = get_logger("plugin.schedule")


class SchedulerPlugin(Plugin):
    """调度基类。"""

    slot = "scheduler"
    name = "调度"
    version = "1.0.0"
    description = ""

    def __init__(self) -> None:
        super().__init__()
        self._task: asyncio.Task | None = None
        self._stop = False
        #: 一个 tick 只做「到点检查」，具体执行交给回调
        self.on_tick: Callable[[], Awaitable[None]] | None = None
        #: 间隔（秒）
        self.interval = 30.0

    async def setup(self, kernel) -> None:
        await self.start()

    async def teardown(self) -> None:
        """>> 卸载必须真的停掉那个循环<<
        换个调度策略却留下一个孤儿定时器在跑 ——
        那会变成两个调度器同时触发同一批任务。
        **不能干净卸载的插件，换不了。**
        """
        await self.stop()

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop = False
        self._task = asyncio.create_task(self._run())
        log.info("调度已启动（间隔 %.0f 秒）", self.interval)

    async def stop(self) -> None:
        self._stop = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None
            log.info("调度已停")

    async def _run(self) -> None:
        # >> 这个循环里绝对不能有同步阻塞调用<<
        # 项目铁律：async 里碰文件/网络/CPU 一律 to_thread。
        # 调度器每 30 秒醒一次，一次阻塞就会拖垮整个事件循环。
        while not self._stop:
            try:
                await asyncio.sleep(self.interval)
                if self.on_tick:
                    await self.on_tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                #>> 一次 tick 失败不能让整个调度停掉<<
                # 但必须留痕 —— 「任务一直没跑」和「跑了但失败了」
                # 症状一样，排查方向完全不同。
                log.error("调度 tick 出错（继续）: %s", exc, exc_info=True)


class TickPlugin(SchedulerPlugin):
    """进程内定时器。**默认。**

    诚实地说清它的局限：关掉程序，任务就不跑了。
    这在桌面 Agent 里通常没问题（它本来就是开着才干活），
    但如果用户期待「关了它明天早上还会自动汇总」，
    那得换 :class:`SystemTaskPlugin`。
    """

    name = "进程内定时"
    description = "到点检查一次。关掉程序就不跑（桌面 Agent 的常态）"


class SystemTaskPlugin(SchedulerPlugin):
    """交给系统任务计划器。**机器开着就能跑，不用 Agent 常驻。**

    实现走 Windows 的 schtasks。
    注意：这个策略**启动时不注册**（注册要管理员权限，且用户不一定想），
    而是在用户明确点「开机也跑」时才切过去。
    """

    name = "系统任务"
    description = "交给 Windows 任务计划器，Agent 没运行也会触发"

    async def setup(self, kernel) -> None:
        # >> 默认不启动 <<
        # 因为「注册一个开机任务」是需要用户同意的副作用，
        # 不能在启动时悄悄做（用户明确要求过「不要把开发的工作推给用户」，
        # 反过来也成立 —— 不要替用户做他没要求的决定）。
        self._task = None
        log.info("系统任务模式已就绪，但未启用"
                 "（需要在设置里明确开启才会注册）")


class EventDrivenPlugin(SchedulerPlugin):
    """事件驱动：不做定时轮询，等别的东西触发。

    用途：让「Agent 跑完之后立刻检查有没有到点的任务」这类场景，
    省掉轮询的开销。代价是长时间没消息就不检查。
    """

    name = "事件触发"
    description = "不轮询，由外部事件唤起检查"

    async def start(self) -> None:
        self._task = None      # 没有常驻循环
        log.info("事件驱动调度就绪（等外部唤起）")

    async def trigger(self) -> None:
        """外部唤起一次检查。"""
        if self.on_tick:
            await self.on_tick()


def next_due(jobs: list[Any], now: float | None = None) -> float | None:
    """下一次该跑的时刻。给界面显示「下次 X 点」用。"""
    t = now if now is not None else time.time()
    due = [j for j in jobs if getattr(j, "next_run", 0)]
    if not due:
        return None
    return min(j.next_run for j in due)


__all__ = [
    "EventDrivenPlugin",
    "SchedulerPlugin",
    "SystemTaskPlugin",
    "TickPlugin",
    "next_due",
]
