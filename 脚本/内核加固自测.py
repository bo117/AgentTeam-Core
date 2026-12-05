"""内核加固自测：替换失败的一致性、插件依赖检查、multi 槽与卸载顺序。

只测 wda/kernel.py，不启动 Agent、不读配置、不碰界面。
跑法：.venv/Scripts/python.exe 脚本/内核加固自测.py
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wda.kernel import Kernel, Plugin, reset_kernel  # noqa: E402

CHECKS = 0
FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    if not ok:
        FAILS.append(f"{name}{('：' + detail) if detail else ''}")


class Sink(Plugin):
    slot = "session"
    name = "sink"

    def __init__(self) -> None:
        super().__init__()
        self.torn = 0

    async def teardown(self) -> None:
        self.torn += 1


class Broken(Plugin):
    slot = "session"
    name = "broken"

    async def setup(self, kernel) -> None:  # noqa: ANN001
        raise RuntimeError("测试：故意在挂载时失败")


class Tool(Plugin):
    slot = "tool"

    def __init__(self, name: str, requires: tuple[str, ...] = ()) -> None:
        self.name = name
        self.requires = requires
        super().__init__()

    async def setup(self, kernel) -> None:  # noqa: ANN001
        self.seen = kernel.has("session")


def _dep_rows(report: dict, name: str) -> list[dict]:
    return [row for row in report.get("unmet", []) if row.get("plugin") == name]


async def main() -> int:
    reset_kernel()

    # 1. 同槽替换：新插件 setup 抛错时，槽里不能留一个已经卸载的旧插件
    kernel = Kernel()
    old = await kernel.mount(Sink())
    try:
        await kernel.mount(Broken())
    except RuntimeError:
        pass
    check("替换失败时旧插件已被卸载", old.torn == 1, f"teardown 次数 {old.torn}")
    check("替换失败后槽位不再指向已卸载的旧插件",
          kernel.get("session") is None, f"实际拿到 {kernel.get('session')!r}")
    check("替换失败后挂载清单里没有残留",
          [p.name for p in kernel.mounted()] == [], str([p.name for p in kernel.mounted()]))

    # 2. 替换成功后只留新插件，旧插件收到一次卸载
    kernel = Kernel()
    first = await kernel.mount(Sink())
    second = await kernel.mount(Plugin.__new__(type("Second", (Plugin,), {"slot": "session", "name": "second"})))
    check("替换成功后槽位是新插件", kernel.get("session") is second, repr(kernel.get("session")))
    check("替换成功后旧插件被卸载一次", first.torn == 1, f"teardown 次数 {first.torn}")

    # 3. 插件声明的依赖缺失时，check() 要指名报出来
    kernel = Kernel()
    for required in ("model", "loop", "transport"):
        stub = Plugin.__new__(type(f"Stub_{required}", (Plugin,), {"slot": required, "name": required}))
        await kernel.mount(stub)
    await kernel.mount(Tool("reader", requires=("session",)))
    report = kernel.check()
    rows = _dep_rows(report, "reader")
    check("必填插槽只报真正没挂的那个",
          [row["slot"] for row in report.get("missing", [])] == ["session"],
          str(report.get("missing")))
    check("依赖缺失会在 check() 里报出插件名", len(rows) == 1, str(report.get("unmet")))
    check("依赖缺失会指出缺的是哪个插槽",
          bool(rows) and rows[0].get("missing") == ["session"], str(rows))
    check("依赖缺失时整体健康状态为不健康", report.get("ok") is False, str(report.get("ok")))

    # 4. 依赖补齐后不再误报，且插件 setup 时能看到已挂好的依赖
    await kernel.mount(Sink())
    report = kernel.check()
    check("依赖补齐后不再报缺失", _dep_rows(report, "reader") == [], str(report))
    check("依赖补齐后健康状态恢复为健康", report.get("ok") is True, str(report.get("ok")))

    # 5. multi 槽：追加顺序、all() 快照、按名字卸载
    kernel = Kernel()
    tools = [await kernel.mount(Tool(name)) for name in ("t1", "t2", "t3")]
    check("multi 槽按挂载顺序返回", [p.name for p in kernel.all("tool")] == ["t1", "t2", "t3"],
          str([p.name for p in kernel.all("tool")]))
    snapshot = kernel.all("tool")
    snapshot.clear()
    check("all() 返回的是副本，改它不影响内核",
          len(kernel.all("tool")) == 3, str(len(kernel.all("tool"))))
    check("按插件名卸载 multi 槽成员", await kernel.unmount("t2") is True)
    check("卸载后只剩其余成员", [p.name for p in kernel.all("tool")] == ["t1", "t3"],
          str([p.name for p in kernel.all("tool")]))
    check("卸载不存在的名字返回 False", await kernel.unmount("nope") is False)
    check("tools 都还在挂载清单里", len(tools) == 3)

    # 6. shutdown 倒序卸载并清空
    order: list[str] = []

    class Ordered(Plugin):
        slot = "memory"

        async def teardown(self) -> None:
            order.append(self.name)

    kernel = Kernel()
    for name in ("a", "b", "c"):
        await kernel.mount(Ordered())
        kernel.mounted()[-1].name = name
    await kernel.shutdown()
    check("shutdown 倒序卸载", order == ["c", "b", "a"], str(order))
    check("shutdown 后内核为空", kernel.mounted() == [] and kernel.get("session") is None)

    # 7. 未声明的插槽仍可挂载，但不会被当成必填项
    kernel = Kernel()
    ghost = await kernel.mount(Plugin.__new__(type("Ghost", (Plugin,), {"slot": "ghost", "name": "ghost"})))
    check("未声明插槽可以挂载", kernel.get("ghost") is ghost)
    check("未声明插槽不进必填检查",
          all(row["slot"] != "ghost" for row in kernel.check()["missing"]),
          str(kernel.check()["missing"]))

    # 8. 卸载重入：一个插件的 teardown 里卸载别的插件，不能把后者拆两遍
    torn: list[str] = []

    class Reentrant(Plugin):
        slot = "memory"

        def __init__(self, name: str, victim: str = "") -> None:
            self.name = name
            self.victim = victim
            super().__init__()

        async def teardown(self) -> None:
            torn.append(self.name)
            if self.victim:
                await kernel.unmount(self.victim)

    kernel = Kernel()
    await kernel.mount(Reentrant("a", victim="b"))
    await kernel.mount(Reentrant("b"))
    await kernel.unmount("a")
    check("teardown 里卸载他人后，被卸载者只拆一次",
          torn == ["a", "b"], str(torn))
    check("重入卸载后槽位已清空", kernel.all("memory") == [], str(kernel.all("memory")))

    # 9. shutdown 途中发生重入卸载，也不许把同一个插件拆两遍
    torn.clear()
    kernel = Kernel()
    await kernel.mount(Reentrant("x", victim="y"))
    await kernel.mount(Reentrant("y"))
    await kernel.shutdown()
    check("shutdown 期间的重入卸载不重复拆解", sorted(torn) == ["x", "y"], str(torn))
    check("shutdown 结束后挂载清单为空", kernel.mounted() == [])

    # 10. 自己拆自己不能递归
    torn.clear()

    class SelfRemover(Plugin):
        slot = "memory"

        async def teardown(self) -> None:
            torn.append("self")
            await kernel.unmount("self-remover")

    kernel = Kernel()
    await kernel.mount(SelfRemover())
    kernel.mounted()[-1].name = "self-remover"
    await kernel.unmount("self-remover")
    check("teardown 里卸载自己不会无限递归", torn == ["self"], str(torn))

    print(f"共 {CHECKS} 项检查，失败 {len(FAILS)} 项")
    for line in FAILS:
        print("× " + line)
    print("== 结论：" + ("通过" if not FAILS else "不通过") + " ==")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
