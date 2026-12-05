"""消息总线：入站队列 + 出站分发。

通道适配器只做两件事：
  - 收到消息 -> bus.publish_inbound(msg)
  - 注册出站回调 -> bus.register_outbound(channel, handler)

Agent 只做两件事：
  - 循环 bus.next_inbound()
  - bus.send(outbound_msg)

这样新增通道（微信/钉钉/Telegram）不用动 Agent 一行代码。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from .logging_setup import get_logger
from .schemas import InboundMessage, OutboundMessage

log = get_logger("bus")

OutboundHandler = Callable[[OutboundMessage], Awaitable[None]]


@dataclass
class BusStats:
    inbound: int = 0
    outbound: int = 0
    errors: int = 0


class MessageBus:
    def __init__(self, maxsize: int = 1000) -> None:
        self._in: asyncio.Queue[InboundMessage] = asyncio.Queue(maxsize=maxsize)
        self._handlers: dict[str, OutboundHandler] = {}
        self.stats = BusStats()
        #: 便于控制台/调试查看最近消息
        self.recent: list[tuple[str, InboundMessage | OutboundMessage]] = []

    # ---------------------------------------------------------- 入站

    async def publish_inbound(self, msg: InboundMessage) -> None:
        self.stats.inbound += 1
        self._remember("in", msg)
        await self._in.put(msg)

    async def next_inbound(self) -> InboundMessage:
        return await self._in.get()

    def pending(self) -> int:
        return self._in.qsize()

    # ---------------------------------------------------------- 出站

    def register_outbound(self, channel: str, handler: OutboundHandler) -> None:
        self._handlers[channel] = handler
        log.debug("注册出站通道: %s", channel)

    def unregister_outbound(self, channel: str) -> None:
        self._handlers.pop(channel, None)

    def has_channel(self, channel: str) -> bool:
        return channel in self._handlers

    def channels(self) -> list[str]:
        return sorted(self._handlers)

    async def send(self, msg: OutboundMessage) -> bool:
        """分发到对应通道。失败不抛异常，避免拖垮 Agent 主循环。"""
        handler = self._handlers.get(msg.channel)
        self._remember("out", msg)
        if handler is None:
            log.warning("无可用出站通道 %s，消息丢弃（长度 %d）", msg.channel, len(msg.text))
            self.stats.errors += 1
            return False
        try:
            await handler(msg)
            self.stats.outbound += 1
            return True
        except Exception as exc:  # noqa: BLE001
            self.stats.errors += 1
            log.error("出站分发失败 channel=%s: %s", msg.channel, exc, exc_info=True)
            return False

    # ---------------------------------------------------------- 调试

    def _remember(self, direction: str, msg: InboundMessage | OutboundMessage) -> None:
        self.recent.append((direction, msg))
        if len(self.recent) > 200:
            del self.recent[:100]
