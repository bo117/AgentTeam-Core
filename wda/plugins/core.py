"""会话与通道插件 —— 剩下两个必填槽。

为什么单独拉出来
----------------
它们和模型/循环不一样：**不是可替换的能力，而是「这条消息从哪来、状态放哪」**。

但它们**仍然是插件**，这一点很重要 ——
DSH 那份材料里 sessions 明确也是插件槽，
而这条也正好对上本项目的一个硬需求：
**换一条通道（加飞书、加 Telegram）不该改内核。**

现在通道已经有三个适配器（``local_ws`` / ``wechat_wxauto`` / ``wechaty``），
把它们挂进内核之后，加第四条就是写个适配器 + 挂上去。
"""

from __future__ import annotations

from typing import Any

from ..kernel import Plugin
from ..logging_setup import get_logger

log = get_logger("plugin.core")


class SessionPlugin(Plugin):
    """会话状态。默认用进程内的那套（``wda.session``）。

    为什么默认是「进程内」而不是文件：
    换存储是**部署时**的决定（要在多进程/多机器上跑才换），
    不是一个运行时功能。所以这里薄薄一层，真要换的时候另挂一个。
    """

    slot = "session"
    name = "进程内会话"
    version = "1.0.0"
    description = "对话状态存在内存里（换存储就挂别的实现）"

    def __init__(self) -> None:
        super().__init__()
        self._sessions: Any = None

    async def setup(self, kernel) -> None:
        from ..session import get_sessions

        self._sessions = get_sessions()
        log.info("会话存储就绪（进程内）")

    def get(self, key: str) -> Any:
        if self._sessions is None:
            return None
        return self._sessions.get(key)


class TransportPlugin(Plugin):
    """通道。**默认不挂** —— 因为通道由 ``启动.py`` 按配置拉起，
    而不是一个插件。

    >> 这里为什么留一个空壳<<
    因为「通道」在插槽表里是必填的，而实际实现不在插件层。
    留一个 ``PassthroughTransport`` 是为了：
    1. 单测和 Creator 模式里能起一个最小运行时（不接通道也能跑循环）
    2. 把「通道到底归谁管」这件事写清楚，而不是留一个隐形的约定
    """

    slot = "transport"
    name = "不接通道"
    version = "1.0.0"
    description = "只在内存里跑，不接微信也不开控制台（调试用）"

    def __init__(self) -> None:
        super().__init__()
        self._bus: Any = None

    async def setup(self, kernel) -> None:
        # >> 注意：这里不自己造bus <<
        # 通道由 `启动.py` 按配置拉起，它已经有自己的 MessageBus 实例
        # （`wda.bus.MessageBus` 是个类，不是单例）。
        # 这里只是把「通道归谁管」这件事写清楚：
        # 真实通道不进内核槽，它们自己在适配器里起。
        # 所以这个插件**不持有 bus**，只是占住必填槽 + 说明情况。
        log.info("无通道模式：消息只在进程内流转（不接微信、不开控制台）")


class SkillPlugin(Plugin):
    """技能。**每个技能包一个实例** —— 这样单个技能可独立开/关/卸载。

    这是 ``slot="skill", multi=True`` 的用法：
    挂 19 个技能就是挂 19 个实例，卸哪一个都不影响其他的。
    """

    slot = "skill"
    name = "技能"
    version = "1.0.0"
    description = "可复用的指令/代码包"

    def __init__(self, skill: Any) -> None:
        super().__init__()
        self.skill = skill
        self.name = getattr(skill, "title", None) or getattr(skill, "id", "技能")
        self.description = getattr(skill, "description", "")[:80]
        self.skill_id = getattr(skill, "id", "")

    async def setup(self, kernel) -> None:
        pass

    async def teardown(self) -> None:
        # 技能本身无资源；真要缓存的话在这里清
        pass


class TracePlugin(Plugin):
    """可追溯：**append-only 事件流**。

    对应 DSH 的「Every run is traceable」——
    模型看到的一切都记下来，system prompt / 思考 / 工具调用 / 结果 /
    询问 / 模式切换，能按来源查，能回放。

    为什么必须 append-only
    ----------------------
    可改写的日志只能看当下，出问题没法复原。
    只追加的日志能**回放**——那才是调试模型行为真正要的东西。

    现在落的是 :class:`TraceRecorder`，先落在进程内 + JSONL 落盘。
    """

    slot = "trace"
    name = "可追溯"
    version = "1.0.0"
    description = "模型看到的一切都记成只追加的事件流"

    def __init__(self, sink: Any = None) -> None:
        super().__init__()
        self._sink = sink
        self._events: list[dict] = []
        self._seq = 0

    async def setup(self, kernel) -> None:
        if self._sink is None:
            try:
                from ..trace import get_trace

                self._sink = get_trace()
            except Exception as exc:  # noqa: BLE001
                # >> 没有它系统照样能跑<<
                # 可追溯是加分项，不是启动的前提。
                # 降级成内存记录，并在日志里说清降级了。
                log.warning("落盘追踪不可用，改用内存记录：%s", exc)
                self._sink = None
        # >> 起始序号必须问 sink 要<<
        # 之前这里 `self._seq` 停在 0，于是每次重启都从 1 重新编号 ——
        # 同一天的文件里出现两段 seq=1，`replay()` 出来的顺序就乱了，
        # 而「按 seq 排序回放」正是 trace 存在的理由。
        # 这个 bug 在第一次跑的时候看不见（文件是空的），
        # 第二次跑就暴露了 —— **只有跨重启才测得出来的那类**。
        if self._sink is not None:
            try:
                self._seq = max(self._seq, int(self._sink._last_seq()))
            except Exception as exc:  # noqa: BLE001
                log.warning("轨迹起始序号读不到，从 0 开始：%s", exc)
        log.info("可追溯就绪（%s，seq 从 %d 开始）",
                 "落盘" if self._sink else "仅内存", self._seq)

    def record(self, kind: str, **payload: Any) -> dict:
        """记一条。**只追加，永不改写。**"""
        self._seq += 1
        ev = {"seq": self._seq, "kind": kind, **payload}
        self._events.append(ev)
        if self._sink is not None:
            try:
                # >> seq 由 sink 重排<<
                # sink 要保证跨进程重启后序号继续（文件里已有更大的 seq），
                # 否则回放时两段 seq=1 会乱序。
                saved = self._sink.append(ev)
                self._seq = max(self._seq, int(saved.get("seq") or self._seq))
            except Exception as exc:  # noqa: BLE001
                log.warning("事件 %d（%s）没落盘：%s", ev["seq"], kind, exc)
        return ev

    def events(self, kind: str = "") -> list[dict]:
        if not kind:
            return list(self._events)
        return [e for e in self._events if e.get("kind") == kind]

    #>> 下面三个是透传，不是重写 <<
    # 真正的实现全在 ``wda/trace.py``。
    # 这里再写一遍就是「两个地方各改一半」——
    # 那是这个项目最贵的一类 bug（两套渲染入口、两套提问实现）。
    def replay(self, session: str = "") -> str:
        if self._sink is None:
            return "\n".join(
                f"{e['seq']:>4} [{e.get('kind')}] "
                f"{e.get('text') or e.get('summary') or ''}"
                for e in self._events)
        return self._sink.replay(session)

    def read(self, **kw: Any) -> list[dict]:
        if self._sink is None:
            evs = self._events
            k = kw.get("kind") or ""
            return [e for e in evs if not k or e.get("kind") == k]
        return self._sink.read(**kw)

    def stats(self) -> dict:
        base = {"in_memory": len(self._events),
                "write_ok": self._sink is not None}
        if self._sink is not None:
            try:
                base.update(self._sink.stats())
            except Exception as exc:  # noqa: BLE001
                log.warning("轨迹统计失败：%s", exc)
        return base

    def count(self) -> int:
        return len(self._events)


class PolicyPlugin(Plugin):
    """权限策略。默认走 ``wda.security`` 那套闸门。

    挂上去是为了让「谁在管权限」这件事**在运行时可见**——
    换一套权限策略（比如某个部署里全放开）不用改内核。
    """

    slot = "policy"
    name = "默认权限"
    version = "1.0.0"
    description = "删除进回收站、黑名单永不允许、高危动作二次确认"

    async def setup(self, kernel) -> None:
        from ..security import get_gate

        self.gate = get_gate()
        log.info("权限策略就绪")

    # ------------------------------------------------------------ 委托
    #
    # >> 为什么是薄薄一层委托，不重新实现一套<<
    # 这个项目里已经有一整套成熟的闸门：黑名单、删除白名单、
    # 档案里的禁止项、二次确认、可逆性判断。
    # **在这里重写一遍 = 造第二套权限逻辑**，
    # 而两套一定会有不一致的时候 —— 那时用户不知道该听谁的。
    #
    # 所以这里只**暴露原有能力**，让它在运行时可见、可换。
    # 真要换策略（比如某个部署里放开），换的是整个 ``get_gate()``。

    def screen_command(self, command: str) -> None:
        """命令行黑名单。**抛异常就是拦下。**"""
        self.gate.screen_command(command)

    def screen_delete_path(self, target: str):
        """删除范围检查。返回解析后的绝对路径。"""
        return self.gate.screen_delete_path(target)

    def screen_write_path(self, target: str):
        """写入范围检查。"""
        return self.gate.screen_write_path(target)

    def screen_move_path(self, target: str):
        """移动范围检查。"""
        return self.gate.screen_move_path(target)

    def check_profile(self, uid: str, action: str,
                      params: dict | None = None, user_text: str = "") -> None:
        """执行档案里声明的禁止项。**fail-closed**
        （读档案失败时拦下来并报错，见 security.py 里的说明）。"""
        self.gate.check_profile(uid, action, params, user_text)

    def authorize_coding(self, uid: str, action: str,
                         params: dict[str, Any], **kw: Any):
        """代码动作的授权（高危动作挂起等确认）。"""
        return self.gate.authorize_coding(uid, action, params, **kw)


class StoragePlugin(Plugin):
    """存储。默认 ``数据/`` 目录。

    ``multi=True``：可以挂多个（比如一个放工作区，一个放日志）。
    """

    slot = "storage"
    name = "本地目录"
    version = "1.0.0"
    description = "数据存在本机数据目录下"

    async def setup(self, kernel) -> None:
        pass


__all__ = [
    "PolicyPlugin",
    "SessionPlugin",
    "SkillPlugin",
    "StoragePlugin",
    "TracePlugin",
    "TransportPlugin",
]
