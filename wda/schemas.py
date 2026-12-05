"""统一消息模型。所有通道（微信 / WebSocket / 控制台）都翻译成这套结构。"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal


class Mode(str, Enum):
    #: 代码能力。**第一能力** —— 路由优先判它，见 wda/router.py
    CODING = "coding"
    OFFICE = "office"
    SYSTEM = "system"
    COMPANION = "companion"
    CHAT = "chat"
    COMMAND = "command"
    CONFIRM = "confirm"


class Risk(str, Enum):
    SAFE = "safe"       # 纯读取，随时可做
    LOW = "low"         # 有副作用但可逆
    HIGH = "high"       # 不可逆 / 影响系统，必须二次确认
    BLOCKED = "blocked"  # 命中黑名单，直接拒绝


@dataclass(slots=True)
class Attachment:
    """随消息携带的文件。"""

    path: str
    name: str = ""
    size: int = 0
    kind: Literal["image", "document", "other"] = "other"

    def __post_init__(self) -> None:
        if not self.name:
            from pathlib import Path

            self.name = Path(self.path).name


@dataclass(slots=True)
class InboundMessage:
    """用户 -> Agent"""

    channel: str
    sender: str
    text: str = ""
    sender_name: str = ""
    msg_type: str = "text"
    attachments: list[Attachment] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)
    #: 正式会话 ID。为空时兼容旧的 channel:sender 会话。
    session_id: str = ""
    ts: float = field(default_factory=time.time)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])

    @property
    def session_key(self) -> str:
        """同一用户在同一通道的运行时键；正式会话优先。"""
        explicit = str(self.session_id or "").strip()
        if explicit:
            return explicit if ":" in explicit else f"{self.channel}:{explicit}"
        return f"{self.channel}:{self.sender}"

    def display(self, limit: int = 120) -> str:
        t = self.text.replace("\n", " ")
        return t if len(t) <= limit else t[:limit] + "…"


@dataclass(slots=True)
class OutboundMessage:
    """Agent -> 用户"""

    channel: str
    to: str
    text: str = ""
    files: list[str] = field(default_factory=list)
    #: 语气标记，供适配器选择发送方式（如是否拆条）
    kind: Literal["reply", "ack", "error", "notice"] = "reply"
    reply_to: str = ""
    #: 每条消息附带的元信息（模型 / 耗时 / token / 上下文占用）。
    #: 适配器愿意显示就显示 —— 控制台会把它渲染成消息下面那一行小字。
    meta: dict[str, Any] = field(default_factory=dict)
    ts: float = field(default_factory=time.time)


@dataclass(slots=True)
class AgentResult:
    """一次任务处理的结果。"""

    text: str = ""
    files: list[str] = field(default_factory=list)
    mode: Mode = Mode.CHAT
    #: 后台任务需要用 ack 先回执
    needs_ack: bool = False
    ack_text: str = ""
    error: str = ""
    #: 本次任务的实时过程事件（thinking / tool_start / tool_end）。
    #: 随最终回复一起存进历史 —— 刷新页面、重连 WebSocket 都还在。
    #: 过程是发生过的事实，不该是一次性的动画。
    steps: list[dict] = field(default_factory=list)
    #: 本模式主动发起的询问（不是模型输出 <ask> 块那种）。
    #:
    #: 办公模式有很多「本地就知道、但得问用户」的岔路口
    #: （用哪个文件、按哪个维度汇总），它们不经过模型，
    #: 所以模型输出里永远不会�� <ask> 块 —— 以前只能退化成纯文本回问，
    #: 用户得照着文件名手打一遍。
    #:
    #: 有这个字段之后，**这些岔路口也能出卡片**。
    #: ``app._emit`` 会把它和模型产生的询问合并后一起发给前端。
    asks: list = field(default_factory=list)
    #: 执行器生成的文件回执，不从模型文字提取。
    artifacts: list[dict] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.error
