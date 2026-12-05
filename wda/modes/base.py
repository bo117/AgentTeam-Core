"""模式处理器契约。

所有模式（办公/系统/陪伴）都实现同一个签名，这样 app 的调度代码只有一份，
加新模式不用动调度逻辑。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Awaitable, Callable, Protocol

from ..session import SessionState
from ..schemas import AgentResult, Attachment, InboundMessage


@dataclass
class ModeContext:
    """一次处理的全部上下文。"""

    msg: InboundMessage
    session: SessionState
    #: 剥离命令前缀后的正文
    text: str = ""
    #: 数字员工 ID；空值表示普通用户对话。所有模式都必须沿用这个身份。
    employee_id: str = ""
    #: 企业任务或子任务的追踪 ID；普通用户消息为空。
    task_id: str = ""
    #: 父企业任务或父子任务的追踪 ID。
    parent_task_id: str = ""
    #: 父会话键；子任务进度和询问回送用。
    parent_session_key: str = ""
    #: 本次执行的操作 ID；用于审批、恢复和轨迹关联。
    operation_id: str = ""
    #: 子任务级工具白名单。None = 不加这一层限制。
    #: 它是岗位权限的下级约束：只能收窄，不能扩权。
    tool_allowlist: set[str] | None = None
    #: 子任务的验收条件（做到这些才算完成）；空值表示调用方没给。
    done_when: str = ""
    attachments: list[Attachment] = field(default_factory=list)
    #: 路由给出的模式（可能与 session.mode 不同）
    decided_by: str = "rule"
    #: 过程事件只允许投递到当前会话，不阻塞主任务。
    on_step: Callable[[str], None] | None = None
    #: 实时过程事件（thinking / tool_start / tool_end），异步。
    #: 与 on_step 的区别：on_step 是一行行给人看的「操作记录」，
    #: 这个是结构化事件，前端据此渲染可折叠的思考过程栏。
    #: 两条都要 —— 只有前者用户看不到模型自己想什么。
    on_progress: Callable[[dict], Awaitable[None]] | None = None

    @property
    def uid(self) -> str:
        """档案归属者。默认所有通道归并成同一个人，见 wda/identity.py。"""
        from ..identity import effective_uid

        return effective_uid(self.msg.sender)

    @property
    def channel(self) -> str:
        return self.msg.channel


class ModeHandler(Protocol):
    """模式处理器协议。"""

    name: str

    async def handle(self, ctx: ModeContext) -> AgentResult:
        ...
