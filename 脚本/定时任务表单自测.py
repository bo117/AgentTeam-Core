"""结构化定时任务与按任务模型覆盖的离线回归。"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(name)
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"：{detail}" if detail and not ok else ""))


from wda.ai.client import AIClient, ChatResult, model_scope  # noqa: E402
from wda.schedules import Schedule, ScheduleStore  # noqa: E402

with tempfile.TemporaryDirectory(prefix="agentteam-schedules-") as tmp:
    with patch("wda.schedules.TASKS_DIR", Path(tmp)):
        store = ScheduleStore("me")
        item, error = store.create(
            text="汇总昨天的文件", name="每日汇总", kind="interval",
            interval_minutes=30, expires_at=time.time() + 3600,
        )
        check("间隔任务可创建", error == "" and item is not None, error)
        data = item.to_dict()
        check("展示契约含名称/模型/有效期/下次运行", data["title"] == "每日汇总" and data["expires"] and data["next_run"])
        check("间隔任务不会补跑一串", item.next_run() > datetime.now())
        item.last_run = time.time() - 3600
        check("间隔任务按锚点到期", item.is_due())

        original = item.text
        _, error = store.update(item.id, kind="interval", interval_minutes=0)
        check("非法更新被拒绝", bool(error))
        check("非法更新不污染原对象", store.find(item.id).text == original and store.find(item.id).interval_minutes == 30)
        updated, error = store.update(item.id, name="新名称", enabled=False)
        check("合法更新生效", error == "" and updated.name == "新名称" and not updated.enabled)

        expired = Schedule(id=99, text="过期任务", kind="daily", expires_at=time.time() - 1)
        check("过期任务保留但不再触发", expired.expired() and not expired.is_due() and "已过期" in expired.describe())

        ancient = Schedule(id=101, text="极限间隔", kind="interval", interval_minutes=1, created_at=0)
        check("极端间隔下次运行常数时间计算", ancient.next_run() > datetime.now())
        _, error = store.create(text="任务", name="名" * 41)
        check("超长任务名被拒绝", bool(error))
        _, error = store.create(text="任务", expires_at=float("inf"))
        check("无限有效期被拒绝", bool(error))

        once, error = store.create(text="跨年任务", kind="once", year=2028, month=1, day=2, hour=9)
        check("跨年单次任务保留完整年份", error == "" and once.next_run().year == 2028 and "2028-01-02" in once.when_text())
        _, error = store.create(text="过去任务", kind="once", year=2020, month=1, day=2, hour=9)
        check("过去的单次任务不被立即触发", bool(error))

        _, error = store.create(text="跨供应商任务", model="claude-sonnet-4-5")
        check("拒绝其他供应商的模型名", bool(error))

        legacy = Schedule(id=100, text="旧任务", kind="daily")
        check("旧任务数据兼容", legacy.to_dict()["title"] == "旧任务" and legacy.to_dict()["expires"] == "")


async def verify_model_scope() -> None:
    client = object.__new__(AIClient)
    client.cfg = SimpleNamespace(fallback_models=[], allow_offline_fallback=True)
    client.endpoint = SimpleNamespace(ready=True, model="global-model", warnings=[])
    client.stats = {"calls": 0, "failures": 0, "offline": 0, "total_latency": 0.0}
    seen: list[str] = []

    async def fake_call(messages, *, model, **kwargs):
        seen.append(model)
        return ChatResult(text="ok", model=model)

    client._call = fake_call
    with model_scope("task-model"):
        await client.chat([{"role": "user", "content": "hi"}])
    await client.chat([{"role": "user", "content": "hi"}], model="explicit-model")

    async def run(name: str) -> None:
        with model_scope(name):
            await asyncio.sleep(0.01)
            await client.chat([{"role": "user", "content": name}])

    await asyncio.gather(run("model-a"), run("model-b"))
    check("任务模型覆盖全局模型", seen[:2] == ["task-model", "explicit-model"], str(seen))
    check("并发任务模型不串台", seen[2:] == ["model-a", "model-b"], str(seen))


asyncio.run(verify_model_scope())
print(f"\n结果：{len(PASS)}/{len(PASS) + len(FAIL)} 通过")
if FAIL:
    raise SystemExit(1)
