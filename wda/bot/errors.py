"""前端 call() 用的错误。"""

from __future__ import annotations


class BotError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def invalid(message: str) -> BotError:
    return BotError("bot/invalid", message)


def missing(message: str) -> BotError:
    return BotError("bot/not-found", message)


def refused(message: str = "这个功能已关闭") -> BotError:
    return BotError("bot/refused", message)


def not_implemented(message: str) -> BotError:
    """内核确实没有这个能力。

    和 `refused` 必须分开：`refused` 是「有，但你关了」，用户去设置里能打开；
    这个是没有，去设置里翻一辈子也翻不到。两句话混用，等于把「缺功能」
    说成「你设置错了」—— 定位成本全落在用户身上。
    """
    return BotError("bot/not-implemented", message)
