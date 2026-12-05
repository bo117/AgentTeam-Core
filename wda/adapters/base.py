"""通道适配器契约。

一个适配器只负责「搬运」：把外部世界的消息变成 ``InboundMessage`` 丢进总线，
把 ``OutboundMessage`` 发到外部世界。它不解析意图、不做业务判断。

这样新增一条通道（钉钉/飞书/Telegram）的成本 = 写一个这样的小类，
Agent 侧一行都不用改。
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..bus import MessageBus
from ..config import AppConfig
from ..schemas import OutboundMessage


class MessageAdapter(ABC):
    #: 必须与 In/OutboundMessage.channel 一致
    name: str = "unnamed"

    def __init__(self, bus: MessageBus, cfg: AppConfig) -> None:
        self.bus = bus
        self.cfg = cfg

    @abstractmethod
    async def start(self) -> None:
        """启动通道。抛异常表示启动失败，主程序会记日志并继续。"""

    @abstractmethod
    async def stop(self) -> None:
        """关闭通道，释放资源。"""

    @abstractmethod
    async def send(self, msg: OutboundMessage) -> None:
        """把消息发给用户。"""

    # ---------------------------------------------------------- 可选钩子

    async def health(self) -> str:
        """通道自述状态，供「状态」命令使用。"""
        return "ok"

    async def __aenter__(self) -> MessageAdapter:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()


class AdapterUnavailable(RuntimeError):
    """依赖缺失或环境不满足，无法启用该通道。给出可执行的修复建议。"""
