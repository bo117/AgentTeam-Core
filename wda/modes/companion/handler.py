"""情感陪伴模式。

设计取舍
--------
这个模式最大的风险不是「答得不够好」，而是**答得太急着解决问题**。
用户说「今天好累」，回一段「建议你早睡、多喝水、做做拉伸」是最典型的失败。

所以这里的 System Prompt 是围绕「禁止过早给建议」构造的，
并且把记忆库（偏好/边界/情绪触发点）注入进去，让回复有连续性。

另外，陪伴模式**不留模式粘性**：用户倾诉完下一句可能就是「帮我改个表」，
不能因为上一句在陪聊就把他扣在陪伴模式里。
"""

from __future__ import annotations

import asyncio
import re

from ...ai.client import get_ai
from ...ai.prompts import COMPANION_CORE, MEMORY_EXTRACT_SYSTEM
from ...config import get_config
from ...logging_setup import get_logger
from ...memory import get_memory
from ...schemas import AgentResult, Mode
from ..base import ModeContext

log = get_logger("mode.companion")

#: 危机信号。命中时不走普通陪伴逻辑，优先给出支持性回应与求助路径。
_CRISIS = re.compile(
    r"(自杀|不想活|活不下去|结束生命|去死|轻生|伤害自己|自残|割腕|跳楼|"
    r"没有意义了|撑不下去了|一了百了)",
    re.IGNORECASE,
)

_CRISIS_REPLY = """我在。

你现在一定很难受，我不会劝你「想开点」，也不会跟你说那些没用的大道理。

但有一件事我得说：这种时候一个人扛太危险了。请你现在做一件事——
给一个你信得过的人打个电话，或者拨 **全国心理援助热线 12356**（24 小时）。

如果情况紧急，打 **120**。

我在这儿，你说什么都行。但我不想只做你的唯一出口。"""


class CompanionMode:
    name = "companion"

    async def handle(self, ctx: ModeContext) -> AgentResult:
        text = ctx.text.strip()
        employee_id = str(getattr(ctx, "employee_id", "") or "").strip()
        if employee_id:
            from ...device_skills import employee_context

            employee = employee_context(employee_id)
            if employee is None or str(employee.get("tool_policy") or "").strip().lower() != "command":
                return AgentResult(
                    text="当前数字员工没有陪伴对话权限，请切换到普通对话入口。",
                    mode=Mode.COMPANION, error="employee-permission-denied",
                )
        if not text and not ctx.attachments:
            return AgentResult(text="我在，你说。", mode=Mode.COMPANION)

        # 危机信号优先处理，不交给模型自由发挥
        if _CRISIS.search(text):
            log.warning("检测到危机信号 uid=%s", ctx.uid)
            return AgentResult(text=_CRISIS_REPLY, mode=Mode.COMPANION)

        cfg = get_config()
        mem = get_memory(ctx.uid)
        memory_block = mem.to_prompt_block(text, cfg.companion.memory_inject_topk)

        from ...ai.prompts import OUTPUT_STYLE, load_persona

        system = COMPANION_CORE.format(memory_block=memory_block)
        # 人格文件放在 system 最前面，用户编辑后立即生效
        persona = load_persona().strip()
        if persona:
            system = persona + "\n\n" + system
        # 输出风格是硬约束，放在最后，优先级高于人格文件的措辞
        system += "\n\n" + OUTPUT_STYLE

        # 档案 + 技能：无条件放最前面（用户手写的硬性规定优先于一切）
        from ...preamble import with_preamble

        system = with_preamble(system, ctx.uid, text, employee_id=employee_id)

        ai = get_ai()
        msgs = ctx.session.messages(system)

        try:
            res = await ai.chat(msgs, temperature=0.85)
        except Exception as exc:  # noqa: BLE001
            log.error("陪伴模式调用失败：%s", exc)
            return AgentResult(
                text="我这边网络卡了一下，你刚说的我收到了。再说一句？",
                mode=Mode.COMPANION,
                error=str(exc),
            )

        reply = res.text.strip()

        # 记忆抽取放到后台，不占用户等待时间
        if cfg.companion.auto_memory and not res.offline:
            asyncio.create_task(self._extract_memory(ctx, text, reply))

        return AgentResult(text=reply, mode=Mode.COMPANION)

    # -------------------------------------------------------------- 记忆抽取

    async def _extract_memory(self, ctx: ModeContext, user_text: str, reply: str) -> None:
        """异步抽记忆。失败静默，不影响对话。"""
        try:
            ai = get_ai()
            if not ai.endpoint.ready:
                return
            msgs = [
                {"role": "system", "content": MEMORY_EXTRACT_SYSTEM},
                {"role": "user", "content": f"用户说：{user_text}\n\n我回复：{reply}"},
            ]
            data = await ai.chat_json(msgs, temperature=0.0)
            items = data.get("memories") or []
            if not items:
                return
            mem = get_memory(ctx.uid)
            n = mem.add_many(items)
            if n:
                log.info("为 %s 新增 %d 条记忆", ctx.uid, n)
        except Exception as exc:  # noqa: BLE001
            log.debug("记忆抽取失败（忽略）：%s", exc)
