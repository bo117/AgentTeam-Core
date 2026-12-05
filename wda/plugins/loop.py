"""循环插件 —— 「怎么执行一步」是可替换的策略。

这是「无特权内核」最关键的一块
--------------------------------
改造前 ``Agent._handle()``（269 行）把决策硬编在一起：
路由 → 模式粘性 → 安全挂起 → 事件流 → 上下文 → 分发到模式处理器。
**想换一种执行策略，就得改内核。**

而 DeepSeek Harness 明确把「Loops（甚至 agent loop 本身）」列为插件槽。
差别在于：内核不再知道「循环」长什么样，它只问插槽要一个能跑的循环。

四个循环插件
------------
``RouterLoop``    —— 默认。按意图路由到模式处理器（现有行为）
``ReActLoop``     —— 思考-调用-观察循环，自己决定下一步，不问路由
``AskFirstLoop``  —— 先判断不确定就问，问完再走（主打「不确定就问你」）
``SingleShotLoop``—— 只回一句话，不调工具（测路由和渲染时最快）

写一个自己的循环需要什么
------------------------
只需要实现 ``async def run(ctx) -> str``。
**不需要知道模式怎么分发、事件怎么发、上下文怎么注入** ——
那些是 :class:`LoopContext` 提供的服务。

这个「只实现一个方法就能换掉整个执行方式」，
就是「内核没有特权」的判据。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from ..kernel import Plugin, get_kernel
from ..logging_setup import get_logger

log = get_logger("plugin.loop")


@dataclass
class LoopContext:
    """循环能拿到的一切。

    >>为什么循环拿不到「内核」<<
    给了它内核，它就能 ``kernel.mount()`` 自己、自己起循环、自己发消息 ——
    那是特权。**它只能通过这里列出的服务做事**，
    想加能力就换一个插件，而不是拿到更大的权限。
    """

    #: 这条消息的原文
    text: str
    #: 会话键
    session_key: str
    #: 通道名（local / wechat…）
    channel: str = "local"
    #: 调模型用这个（插件，不用 import）
    model: Any = None
    #: 意图路由的结果。**ReAct 等循环可以完全无视它**
    decision: Any = None
    #: 数字员工 ID；空值表示普通对话。循环必须把它传给工具箱和前奏。
    employee_id: str = ""
    #: 企业任务或子任务的追踪 ID。
    task_id: str = ""
    #: 本次执行的操作 ID。
    operation_id: str = ""
    #: 发一条回复出去。返回值表示是否已处理。
    reply: Callable[..., Any] = None
    #: 跑一个模式处理器
    dispatch: Callable[..., Any] = None
    #: 发起一次询问（AskFirst 用）
    ask: Callable[..., Any] = None
    #: 额外上下文，由调用方塞
    extra: dict[str, Any] = field(default_factory=dict)


class LoopPlugin(Plugin):
    """循环插件基类。

    子类实现 :meth:`run`。就这一个方法。
    """

    slot = "loop"
    name = "循环"
    version = "1.0.0"
    description = "决定一条消息怎么被执行"

    async def run(self, ctx: LoopContext) -> Any:
        raise NotImplementedError

    # ------------------------------------------------------------ 便利

    async def call_model(self, ctx: LoopContext, system: str,
                         **kw: Any) -> str:
        """按插槽调模型。**不 import 具体实现** ——
        所以换个模型服务商，这个循环代码一个字都不用改。"""
        model = ctx.model or get_kernel().get("model")
        if model is None:
            raise RuntimeError("模型插槽是空的，先挂个模型插件")
        res = await model.chat(
            [{"role": "system", "content": system},
             {"role": "user", "content": ctx.text}], **kw)
        return getattr(res, "text", "") or ""


# ---------------------------------------------------------------- 四个循环

class RouterLoop(LoopPlugin):
    """默认：按意图路由到对应模式。

    行为和改造前一致 —— 它是**回归基线**，
    别的循环行为不对时，用它对照。
    """

    name = "按意图路由"
    description = "先判断意图类型，再交给对应的处理器（默认）"

    async def run(self, ctx: LoopContext) -> Any:
        if ctx.dispatch is None:
            raise RuntimeError("RouterLoop 需要 dispatch 服务")
        return await ctx.dispatch(ctx)


class SingleShotLoop(LoopPlugin):
    """只回一句话，不调工具。

    用途：测渲染和路由时它最快——不执行任何东西，
    所以不会因为「某个工具炸了」而误判成渲染问题。
    """

    name = "单轮直答"
    description = "只回一句话，不调工具、不执行动作"

    async def run(self, ctx: LoopContext) -> str:
        text = await self.call_model(ctx, "用一句话回答，不要做任何动作。")
        if ctx.reply:
            await ctx.reply(text)
        return text


class AskFirstLoop(LoopPlugin):
    """**不确定就先问**，问完再走。

    这是「万物皆插件」和「不确定就问你」两个卖点合起来的形态 ——
    而且它证明了循环是可替换的：**把「问」插进主循环，
    不是往内核里加if，是换掉内核里的循环插件。**

    问的判据和现有 ``ask.describe()`` 一致：
    「你要是做错了，能靠猜补救吗」——
    能查的自己查，不可逆的问用户。
    """

    name = "先问后做"
    description = "不确定时先问用户，拿到答案再执行"

    def __init__(self, then: LoopPlugin | None = None) -> None:
        super().__init__()
        #: 问完之后交给谁（默认回RouterLoop）
        self.then = then or RouterLoop()

    async def run(self, ctx: LoopContext) -> Any:
        # 能查到的自己查 —— 问了就是把能自己做的事推给用户
        if _needs_lookup(ctx):
            if ctx.reply:
                await ctx.reply("让我先看一下实际情况。")
            return await self.then.run(ctx)

        q = await self._decide(ctx)
        if q and ctx.ask:
            asked = await ctx.ask(**q)
            # >> 问出去了就停<<
            # 继续往下跑 = 问了个寂寞，而且用户会发现「我还没回答你就动了」
            if asked:
                ctx.extra["asked"] = True
                return None
        return await self.then.run(ctx)

    async def _decide(self, ctx: LoopContext) -> dict[str, Any] | None:
        """让模型判断该不该问。**问不出来就当成不该问** ——
        宁可少问一次，也不要每次都弹卡片变成骚扰。"""
        try:
            res = await self.call_model(
                ctx,
                "判断这条指令有没有明显的不确定（要做的事不明确、要动的东西没说清范围）。\n"
                "确定就只回 JSON {\"ask\": false}；"
                "不确定就回 {\"ask\": true, \"question\": \"...\", "
                "\"options\": [\"...\", \"...\"], \"suggest\": \"...\"}",
                temperature=0.1,
            )
        except Exception as exc:  # noqa: BLE001
            # >> 判不准就当不需要问<<
            # 模型不可用时不该每个任务都卡住等用户回答
            log.warning("判断该不该问失败，按「不需要问」处理：%s", exc)
            return None

        import json
        import re

        m = re.search(r"\{.*\}", res or "", re.S)
        if not m:
            return None
        try:
            d = json.loads(m.group(0))
        except ValueError:
            return None
        if not d.get("ask"):
            return None
        opts = d.get("options") or []
        # 选项不足 2 个不算询问 —— 那是确认，是安全模块的活
        if len(opts) < 2:
            return None
        return {
            "question": str(d.get("question") or "")[:120],
            "options": [str(x)[:40] for x in opts[:5]],
            "suggest": str(d.get("suggest") or "")[:200],
        }


class ReActLoop(LoopPlugin):
    """思考-调用-观察，自己决定下一步，**不问路由**。

    对应 DSH 的 Code 模式的朴素版：不走「先分类再执行」，
    而是「想到什么调什么，直到觉得够了」。

    有轮数上限——不然模型可能一直转。
    """

    name = "ReAct 循环"
    description = "自己决定下一步，不先分类（最多 8 轮）"

    def __init__(self, max_rounds: int = 8) -> None:
        super().__init__()
        self.max_rounds = max_rounds

    async def run(self, ctx: LoopContext) -> Any:
        from ..ai.prompts import GENERAL_CHAT_SYSTEM

        box = None
        try:
            from ..toolkit import build_toolbox, run_tool_loop

            box = await build_toolbox(employee_id=ctx.employee_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("工具箱没建起来，ReAct 降级成单轮：%s", exc)

        model = ctx.model or get_kernel().get("model")
        if model is None or box is None:
            return await SingleShotLoop().run(ctx)

        system = GENERAL_CHAT_SYSTEM
        if ctx.employee_id:
            try:
                from ..preamble import with_preamble
                from ..identity import effective_uid
                system = with_preamble(system, effective_uid(ctx.extra.get("sender") or "me"),
                                        ctx.text, employee_id=ctx.employee_id)
            except Exception as exc:  # noqa: BLE001
                log.warning("ReAct 数字员工上下文加载失败：%s", exc)
        msgs = [{"role": "system", "content": system},
                {"role": "user", "content": ctx.text}]
        try:
            text, used = await run_tool_loop(
                model, msgs, box=box, temperature=0.5,
                context={
                    "employee_id": ctx.employee_id,
                    "task_id": ctx.task_id,
                    "session_key": ctx.session_key,
                    "channel": ctx.channel,
                    "operation_id": ctx.operation_id,
                    "space_id": getattr(ctx.session, "space_id", ""),
                },
            )
        except Exception as exc:  # noqa: BLE001
            log.error("ReAct 循环失败：%s", exc, exc_info=True)
            text = f"这轮没跑通：{exc}"
        if ctx.reply:
            await ctx.reply(text)
        return text


# ---------------------------------------------------------------- 工具

def _needs_lookup(ctx: LoopContext) -> bool:
    """判断是不是「本该自己查」的那类。

    **刻意很窄**：只认「看/列出/检查」这类词。
    判据宁可少判 —— 误判成「该问」会让 Agent 变得很啰嗦，
    而用户明确说过那样「显得没主见」。
    """
    t = ctx.text or ""
    if len(t) > 40:
        return False
    return any(k in t for k in
               ("看看", "看一下", "列一下", "查一下", "有哪些", "现在是什么"))


def current_loop() -> LoopPlugin:
    """拿到当前循环。**没挂就用默认的** ——
    内核不该因为「循环插件没装」就拒绝处理消息，
    那会让「少装一个东西」变成「整个系统起不来」。"""
    lp = get_kernel().get("loop")
    return lp if lp is not None else RouterLoop()


__all__ = [
    "AskFirstLoop",
    "LoopContext",
    "LoopPlugin",
    "ReActLoop",
    "RouterLoop",
    "SingleShotLoop",
    "current_loop",
]
