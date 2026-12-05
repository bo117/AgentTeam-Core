"""内核（Kernel）—— 只做三件事：挂载、卸载、依赖。

**这里没有一行 Agent 逻辑。**

为什么要这么写
--------------
改造前这个项目的「内核」是 ``wda/app.py`` 的 ``Agent._handle()``（269 行），
它把模型调用、模式路由、安全挂起、事件流、上下文注入**全部硬编在一起**。
结果：想换一个模型客户端？改内核。想加一种执行策略？改内核。
**改内核就意味着「我要弄坏其他所有能力」** —— 这是最贵的开发体验。

对标 DeepSeek Harness（``dsh``）的「无特权内核」：

    Cordis 元框架只负责插件的加载与卸载以及依赖关系，
    Harness 的所有具体组件都是不同的插件。

所以本文件里只有：
- :class:`Kernel` —— 挂载 / 卸载 / 查依赖
- :class:`Service` —— 一个具名的能力槽（模型、循环、会话…）
- :class:`EventBus` —— 插件之间的事件协作
- :data:`SLOTS` —— 有哪些槽

**没有**「怎么调模型」「怎么路由」「怎么跑循环」。
那些全部住在插件里。

插件之间怎么协作
----------------
两种方式，都不要求插件认识彼此的实现：

1. **服务**—— ``kernel.get("model").chat(...)``
   需要什么就去哪个槽拿。换个实现，插件代码一行不改。
2. **事件**—— ``await bus.emit("task.done", {...})``
   监听方不知道谁发起的。

这也是「一切皆插件」能成立的原因：
**插件只依赖插槽名，不依赖别的插件。**

挂载顺序
--------
``mount()`` 时按 ``slot`` 决定插槽，但同一插槽内**后挂的覆盖先挂的**
（和 DeepSeek 那个「配置层自由组合」一致）。
覆盖前会先 ``unmount()`` 旧的，让它有机会收尾。

不做的事
--------
- **不做依赖解析。** 真要做也得先有插件市场的需求。
  现在的规则是「插槽有值就能挂」，缺依赖在 ``check()`` 里查出来并报出来。
- **不解释配置。** 配置怎么映射到挂载顺序是调用方的事。
"""

from __future__ import annotations

# >> 不 import asyncio <<
# 原来这里有一行 `import asyncio`，但整个文件**一次都没用到它**
# （`asyncio.isawaitable` 写成了 `inspect.isawaitable`，
#  `asyncio.wait_for` 也没出现）。
#
# 而 `asyncio` 自己要 256ms —— 项目里「启动必须在 0.5 秒内有反应」
# 这条铁律，就是为了守这类「顺手加的 import」。
# 一个用不到的 import = 白扔 0.25 秒。
import inspect
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .logging_setup import get_logger

log = get_logger("kernel")


# ---------------------------------------------------------------- 插槽定义

@dataclass(frozen=True)
class Slot:
    """一个能力槽。

    ``required=True`` 的槽在 ``Kernel.check()`` 里必须有值，
    否则报出来 —— 缺依赖要**说得出来**，不能等到运行时才发现。
    """

    name: str
    #: 一个人类能看懂的名字，报错和文档里用
    title: str
    #: 能不能没有。默认 True（没这个能力也能跑，只是少一块）
    required: bool = False
    #: 有多个时怎么选。``last`` = 后挂的赢（配置层自由组合的语义）
    multi: bool = False


#: 全部插槽。**这一张表就是「万物皆插件」的完整清单。**
#:
#: 改造前这些东西全是硬编码：模型在 ``ai/client.py``、
#: 循环在 ``app.py``、会话在 ``session.py``、存储散落在各处。
#: 现在它们全部是可替换的槽。
SLOTS = (
    Slot("model", "模型", required=True),
    Slot("loop", "执行循环", required=True),
    Slot("session", "会话状态", required=True),
    Slot("transport", "通道", required=True),
    Slot("tool", "工具", multi=True),
    Slot("skill", "技能", multi=True),
    Slot("memory", "记忆", multi=True),
    Slot("subagent", "子 Agent"),
    # 聊天室和子 Agent **不同槽**：一个槽只能有一个实现，
    # 挤进去就会把 SubagentPlugin 顶掉（这个坑在 bootstrap 里写过）。
    # 而且它们的判定方式本来就不一样 —— 子 Agent 是服务端审阅闸门，
    # 聊天室是投票计票，混在一个插件里两头都写不干净。
    Slot("forum", "聊天室"),
    Slot("storage", "存储", multi=True),
    Slot("recycle", "回收站"),
    Slot("sandbox", "边界策略"),
    Slot("policy", "权限策略"),
    Slot("scheduler", "调度"),
    Slot("registry", "工具清单"),
    Slot("trace", "可追溯"),
    Slot("trace_view", "轨迹视图"),
    Slot("ui", "界面"),
)

_SLOT_BY_NAME = {s.name: s for s in SLOTS}


# ---------------------------------------------------------------- 插件

class Plugin:
    """插件基类。

    子类声明 ``slot``，实现 ``setup``（挂载时）和可选的 ``teardown``（卸载时）。

    **不强制继承这个类。** 任何有 ``slot`` 属性和 ``setup`` 方法的对象
    都能挂上——鸭子类型。继承只是为了少写几行。
    """

    #: 装进哪个槽。默认取类名转snake_case。
    slot: str = ""

    #: 插件自己的名字，报错和清单里用
    name: str = ""

    #: 版本。清单里展示用。
    version: str = "1.0.0"

    #: 一句话说明。清单和文档里展示。
    description: str = ""

    #: 这个插件依赖哪些插槽。**声明了就必须在，缺了由 check() 报出来。**
    #:
    #: 为什么不是自动解析：真做依赖解析就得处理循环依赖、可选依赖、
    #: 版本约束，那是插件市场的活。这里只回答一个问题 ——
    #: 「挂上了但跑不动」的插件，是哪几个、缺什么。
    requires: tuple[str, ...] = ()

    def __init__(self) -> None:
        if not self.slot:
            self.slot = _snake(type(self).__name__)
        if not self.name:
            self.name = type(self).__name__

    async def setup(self, kernel: "Kernel") -> None:
        """挂载时调一次。"""

    async def teardown(self) -> None:
        """卸载时调一次。**默认什么都不做，但一定要有这个钩子** ——
        一个不能干净卸载的插件，换不了。"""

    # ------------------------------------------------------------ 元信息

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "slot": self.slot,
            "version": self.version,
            "description": self.description,
        }

    def __repr__(self) -> str:
        return f"<{type(self).__name__} slot={self.slot} name={self.name}>"


def _snake(s: str) -> str:
    out = []
    for ch in s:
        if ch.isupper() and out:
            out.append("_")
        out.append(ch.lower())
    return "".join(out)


# ---------------------------------------------------------------- 事件

class EventBus:
    """进程内事件总线。插件之间唯一的横向通信方式。

    为什么不让插件互相 import：
    那样就产生了「A 依赖 B」的硬边，换掉 B 就得改 A。
    事件是**弱耦合**——发的人不知道谁在听，听的人不知道谁在发。

    监听器抛异常**不会打断发方** —— 一个订阅者坏了，
    不该让整条消息流程挂掉。但会记日志。
    """

    def __init__(self) -> None:
        self._subs: dict[str, list[Callable]] = {}

    def on(self, event: str, fn: Callable) -> Callable:
        """订阅。返回 ``fn`` 本身，方便当装饰器用。"""
        self._subs.setdefault(event, []).append(fn)
        return fn

    def off(self, event: str, fn: Callable) -> None:
        lst = self._subs.get(event)
        if lst and fn in lst:
            lst.remove(fn)

    async def emit(self, event: str, **payload: Any) -> None:
        for fn in list(self._subs.get(event, [])):
            try:
                r = fn(**payload)
                if inspect.isawaitable(r):
                    await r
            except Exception as exc:  # noqa: BLE001
                # >> 监听器坏了不能连累发方<<
                # 但必须留痕 —— 否则「某个环节没跑」完全查不出来。
                log.warning("事件 %s 的监听器出错：%s", event, exc, exc_info=True)

    def listeners(self, event: str) -> int:
        return len(self._subs.get(event, []))


# ---------------------------------------------------------------- 内核

class Kernel:
    """插件挂载器。**不含任何 Agent 逻辑。**

    用法::

        k = Kernel()
        await k.mount(DeepSeekModel())       # slot=model
        await k.mount(LocalLoop())            # slot=loop
        session = k.get("session")            # 按插槽名取
        model = k.require("model")            # 取不到就抛
    """

    def __init__(self) -> None:
        #: slot -> 该槽当前的插件（single）或列表（multi）
        self._slots: dict[str, Any] = {}
        #: 全部挂过的插件，按挂载顺序
        self._mounted: list[Plugin] = []
        self.bus = EventBus()

    # ------------------------------------------------------------ 挂载

    async def mount(self, plugin: Plugin) -> Plugin:
        """挂一个插件。**同槽覆盖**（配置层自由组合的语义）。

        覆盖前先 ``teardown()`` 旧的——不然旧插件的定时任务、后台线程
        还活着，而它的槽位已经被抢了。
        """
        slot = getattr(plugin, "slot", "")
        if slot not in _SLOT_BY_NAME:
            # 未知插槽：挂进去（以后可能加槽），但记一笔
            log.info("插件 %s 用了未声明的插槽「%s」", plugin.name, slot)
        spec = _SLOT_BY_NAME.get(slot)

        if spec and not spec.multi and slot in self._slots:
            old = self._slots.pop(slot)
            if old in self._mounted:
                self._mounted.remove(old)
            log.info("插槽「%s」被 %s 替换（原 %s）",
                     slot, plugin.name, getattr(old, "name", old))
            await self._teardown(old)

        # >> 先摘旧插件，再 setup 新的 <<
        # 旧实现是「setup 成功后才覆盖槽位」：新插件 setup 抛错时，
        # 槽里躺着的是**已经 teardown 过的旧插件**，调用方拿到的
        # 是一个外壳还在、内部已经关掉的死对象 —— 比空槽更难查，
        # 因为 has() 为真、get() 有值，所有「有没有装」的判断都不报警。
        # 现在槽位在卸载旧插件时就清掉：替换失败 = 该槽暂时为空，
        # 谁要用谁就按「缺插件」处理，不会静默用到一个废对象。
        try:
            await plugin.setup(self)
        except BaseException:
            log.error("插件 %s 挂载失败，插槽「%s」保持为空",
                      getattr(plugin, "name", plugin), slot, exc_info=True)
            raise
        if spec and spec.multi:
            self._slots.setdefault(slot, []).append(plugin)
        else:
            self._slots[slot] = plugin
        self._mounted.append(plugin)
        log.info("已挂载 %s（插槽 %s）", plugin.name, slot)
        return plugin

    async def mount_all(self, plugins: list[Plugin]) -> list[Plugin]:
        """按顺序挂一批。**中途失败不回滚**——
        已经挂上的留着，因为它们可能已经被别人用着了；
        回滚比留着更危险。返回成功挂上的那些。
        """
        ok: list[Plugin] = []
        for p in plugins:
            try:
                ok.append(await self.mount(p))
            except Exception as exc:  # noqa: BLE001
                log.error("挂载 %s 失败：%s", getattr(p, "name", p), exc,
                          exc_info=True)
        return ok

    # ------------------------------------------------------------ 卸载

    async def unmount(self, name_or_slot: str) -> bool:
        """卸载。按插件名或插槽名。找不到返回 False。"""
        target = None
        for p in list(self._mounted):
            if p.name == name_or_slot or p.slot == name_or_slot:
                target = p
                break
        if target is None:
            return False
        # >> 先摘登记，再拆资源 <<
        # teardown 里经常要顺手卸掉自己带起来的东西（定时器、子插件、连接）。
        # 旧实现是「先 teardown 再 pop(i)」：teardown 里一旦再调 unmount，
        # 同一个插件会被找到第二次 —— 要么被拆两遍，要么在 pop 时撞上
        # 已经被清空的列表，抛 IndexError，把一次正常的卸载变成崩溃。
        # 现在登记表先摘干净，重入的 unmount 找不到它，自然就安全了。
        self._mounted.remove(target)
        slot = target.slot
        spec = _SLOT_BY_NAME.get(slot)
        if spec and spec.multi:
            lst = self._slots.get(slot) or []
            if target in lst:
                lst.remove(target)
            if not lst:
                self._slots.pop(slot, None)
        elif self._slots.get(slot) is target:
            self._slots.pop(slot, None)
        await self._teardown(target)
        log.info("已卸载 %s（插槽 %s）", target.name, slot)
        return True

    async def _teardown(self, plugin: Plugin) -> None:
        teardown = getattr(plugin, "teardown", None)
        if teardown is None:
            return
        try:
            r = teardown()
            if inspect.isawaitable(r):
                await r
        except Exception as exc:  # noqa: BLE001
            # 卸载失败**不能阻止继续卸载** —— 否则一个坏插件会把内核卡住，
            # 之后什么都换不了。记日志，让它走。
            log.warning("插件 %s 卸载时报错（继续）：%s", plugin.name, exc,
                        exc_info=True)

    async def shutdown(self) -> None:
        """全卸。**倒序** —— 后来挂的先走，跟资源获取顺序相反。

        某个插件的 teardown 顺手卸掉别的插件是常见做法（子插件、定时器）。
        所以每拆一个都先把它从登记表摘掉，循环里发现「已经被别人摘走」就跳过，
        同一个插件不会拆两遍。
        """
        for p in reversed(list(self._mounted)):
            if p not in self._mounted:
                continue
            self._mounted.remove(p)
            await self._teardown(p)
        self._mounted.clear()
        self._slots.clear()

    # ------------------------------------------------------------ 取用

    def get(self, slot: str, default: Any = None) -> Any:
        """按插槽名取。

        >> 取不到返回 default，不抛<<
        插件不该因为「另一个插件没装」就崩 —— 那会让「少装一个东西」
        变成「整个系统起不来」。
        真的必须要有，用 :meth:`require`。
        """
        v = self._slots.get(slot, default)
        return v if v is not None else default

    def require(self, slot: str) -> Any:
        """取不到就抛 —— 用于「没有它真的没法跑」的地方。"""
        v = self._slots.get(slot)
        if v is None:
            raise RuntimeError(
                f"插槽「{slot}」是空的。已挂载："
                f"{[p.name for p in self._mounted] or '（无）'}"
                f"\n\n装一个：kernel.mount(XxxPlugin())")
        return v

    def all(self, slot: str) -> list[Plugin]:
        """某个槽里全部插件（multi 槽用）。"""
        v = self._slots.get(slot)
        if v is None:
            return []
        spec = _SLOT_BY_NAME.get(slot)
        if spec and spec.multi:
            return list(v)
        return [v]

    def mounted(self) -> list[Plugin]:
        return list(self._mounted)

    def has(self, slot: str) -> bool:
        return slot in self._slots

    # ------------------------------------------------------------ 健康

    def check(self) -> dict[str, Any]:
        """查缺依赖。**缺了要说得出是哪个、装什么能补。**

        返回 ``{"ok": bool, "missing": [...], "unmet": [...], "loaded": {...}}``。

        - ``missing``：必填插槽是空的（全局层次）。
        - ``unmet``：插件**自己声明**的依赖没挂上（插件层次）。
          这类插件挂是挂上了，一调就炸；启动时报出来比等第一次用到好。
        """
        missing = []
        for s in SLOTS:
            if s.required and s.name not in self._slots:
                missing.append({
                    "slot": s.name,
                    "title": s.title,
                    "fix": f"挂一个 {s.title} 插件（kernel.mount(...)）",
                })
        unmet = []
        for p in self._mounted:
            needs = tuple(getattr(p, "requires", ()) or ())
            absent = [name for name in needs if name not in self._slots]
            if absent:
                titles = {s.name: s.title for s in SLOTS}
                unmet.append({
                    "plugin": getattr(p, "name", repr(p)),
                    "slot": getattr(p, "slot", ""),
                    "missing": absent,
                    "fix": "先挂上：" + "、".join(
                        f"{name}（{titles.get(name, '未声明插槽')}）" for name in absent),
                })
        return {
            "ok": not missing and not unmet,
            "missing": missing,
            "unmet": unmet,
            "loaded": {
                slot: ([p.name for p in v] if isinstance(v, list) else [v.name])
                for slot, v in self._slots.items()
            },
        }

    def summary(self) -> str:
        """给人看的一行行清单。清单界面和文档都用它。"""
        out = []
        for s in SLOTS:
            v = self._slots.get(s.name)
            if isinstance(v, list):
                out.append(f"  {s.title:8} {'、'.join(p.name for p in v) or '（空）'}")
            elif v is not None:
                out.append(f"  {s.title:8} {v.name}")
            elif s.required:
                out.append(f"  {s.title:8} 缺（必填）")
            else:
                out.append(f"  {s.title:8} —")
        return "\n".join(out)


# ---------------------------------------------------------------- 默认实例

_KERNEL: Kernel | None = None


def get_kernel() -> Kernel:
    global _KERNEL
    if _KERNEL is None:
        _KERNEL = Kernel()
    return _KERNEL


def reset_kernel() -> None:
    """换内核（测试用）。**同步的**——真要卸载干净用 ``await kernel.shutdown()``。"""
    global _KERNEL
    _KERNEL = None


__all__ = [
    "EventBus",
    "Kernel",
    "Plugin",
    "SLOTS",
    "Slot",
    "get_kernel",
    "reset_kernel",
]
