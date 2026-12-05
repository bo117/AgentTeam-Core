"""模式插件：办公 / 系统 / 情感陪伴。

每个模式实现 ``handle(ctx) -> AgentResult``，由 ``wda.app`` 调度。
新增模式 = 新建一个包 + 在 app 的模式表里注册一行，不需要改动其他模式。
"""

from .base import ModeContext, ModeHandler

__all__ = ["ModeContext", "ModeHandler"]
