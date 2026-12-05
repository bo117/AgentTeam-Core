"""框架状态机回归：单时钟调度、入队失败重试与工具预算终态。"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wda.app import Agent
from wda.schedules import ScheduleStore


class FakeBus:
    def __init__(self) -> None:
        self.calls = 0
        self.fail = True

    async def publish_inbound(self, message) -> None:
        self.calls += 1
        if self.fail:
            raise RuntimeError("模拟入队失败")


async def main() -> None:
    with tempfile.TemporaryDirectory(prefix="agentteam-framework-") as tmp:
        with patch("wda.schedules.TASKS_DIR", Path(tmp)):
            store = ScheduleStore("me")
            item, error = store.create(text="框架调度回归", kind="interval", interval_minutes=1)
            assert not error and item is not None, error
            item.created_at = time.time() - 120
            agent = object.__new__(Agent)
            agent.bus = FakeBus()
            with patch("wda.schedules.all_schedules", return_value=[store]):
                assert await agent._schedule_tick() == 0
                assert store.find(item.id).last_run == 0
                agent.bus.fail = False
                assert await agent._schedule_tick() == 1
                assert store.find(item.id).last_run > 0
                assert await agent._schedule_tick() == 0
    print("PASS 调度入队失败重试且成功后不重复 6/6")


asyncio.run(main())
