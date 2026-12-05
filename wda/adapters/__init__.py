"""通道工厂：按配置组装启用的适配器。

微信侧三条路（itchat / wxauto / wechaty）都注册为同一个通道名 ``wechat``，
所以 **同一时刻只能启用一条**——重复注册会互相覆盖出站回调。
启用优先级：wxauto > wechaty > itchat（按实际可用性排序）。
"""

from __future__ import annotations

from ..bus import MessageBus
from ..config import AppConfig
from ..logging_setup import get_logger
from .base import AdapterUnavailable, MessageAdapter
from .local_ws import LocalWSAdapter

log = get_logger("adapters")

__all__ = [
    "AdapterUnavailable",
    "LocalWSAdapter",
    "MessageAdapter",
    "build_adapters",
]


def build_adapters(bus: MessageBus, cfg: AppConfig) -> list[MessageAdapter]:
    """返回本次要启动的适配器列表。构造失败不影响其他通道。"""
    out: list[MessageAdapter] = []

    if cfg.adapters.local_ws:
        out.append(LocalWSAdapter(bus, cfg))

    # ---- 微信：三选一
    wechat_pick = None
    if cfg.adapters.wxauto:
        from .wechat_wxauto import WxAutoAdapter

        wechat_pick = WxAutoAdapter(bus, cfg)
    elif cfg.adapters.wechaty:
        from .wechat_wechaty import WechatyAdapter

        wechat_pick = WechatyAdapter(bus, cfg)
    elif cfg.adapters.itchat:
        from .wechat_itchat import ItchatAdapter

        wechat_pick = ItchatAdapter(bus, cfg)

    if wechat_pick is not None:
        others = [
            k for k, v in (
                ("wxauto", cfg.adapters.wxauto),
                ("wechaty", cfg.adapters.wechaty),
                ("itchat", cfg.adapters.itchat),
            ) if v
        ]
        if len(others) > 1:
            log.warning(
                "同时启用了多个微信通道 %s，只生效 %s（其余请改成 false）",
                others, type(wechat_pick).__name__,
            )
        out.append(wechat_pick)

    if not out:
        log.warning("没有启用任何通道。至少打开 adapters.local_ws 才能用。")

    return out
