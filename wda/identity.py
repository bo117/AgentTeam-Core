"""身份归并 —— 决定「谁是谁」。

为什么需要它
-----------
档案、任务、记忆、当前空间都是**按用户**存的。而「用户」的标识来自通道：
微信是昵称，控制台是浏览器 localStorage 里的随机串。

不归并的话会出现很荒唐的情况：
    你在微信里写「启动方式别用 .bat」，打开控制台一看 —— 档案是空的。
    换个浏览器，任务列表又空了。

对一个**个人助手**来说这是错的。它服务的就是一个人，
所以默认所有通道共用同一份档案 / 任务 / 记忆 / 空间。

想关掉（比如把 Agent 借给别人用），把配置里的 `identity.primary_uid`
改成空串，就会退回「按 通道+发送者 分开存」。
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator

from .logging_setup import get_logger

log = get_logger("identity")

#: 归并时统一用的 uid。不用真名，避免和真实用户标识撞车。
DEFAULT_UID = "me"

#: 企业请求级身份。API Key / SSO 解析出来后放这里；
#: 它优先于配置里的 primary_uid，让现有按 uid 存储的数据自动隔离。
_REQUEST_UID: ContextVar[str] = ContextVar("wda_request_uid", default="")
_REQUEST_ENTERPRISE: ContextVar[dict[str, Any] | None] = ContextVar(
    "wda_request_enterprise", default=None)


@contextmanager
def request_identity(uid: str = "", enterprise: dict[str, Any] | None = None) -> Iterator[None]:
    """在请求处理期间绑定租户用户，退出时恢复，避免串请求。"""
    token_uid = _REQUEST_UID.set(str(uid or ""))
    token_ent = _REQUEST_ENTERPRISE.set(enterprise)
    try:
        yield
    finally:
        _REQUEST_ENTERPRISE.reset(token_ent)
        _REQUEST_UID.reset(token_uid)


def current_uid() -> str:
    return _REQUEST_UID.get()


def current_enterprise() -> dict[str, Any] | None:
    return _REQUEST_ENTERPRISE.get()


def effective_uid(sender: str) -> str:
    """把通道侧的发送者标识归一成「档案归属者」。

    企业请求上下文优先：API Key / SSO 已经把租户用户绑定好，
    此时不能再被配置里的 ``primary_uid`` 归并回同一个人。
    否则多租户看起来登录了不同账号，实际读写的是同一份数据。
    """
    scoped = _REQUEST_UID.get()
    if scoped:
        return scoped
    try:
        from .config import get_config

        primary = (get_config().identity.primary_uid or "").strip()
    except Exception as exc:  # noqa: BLE001 - 配置坏了也要能用
        log.debug("读身份配置失败：%s", exc)
        return DEFAULT_UID if not sender else sender

    return primary or sender


def is_unified() -> bool:
    try:
        from .config import get_config

        return bool((get_config().identity.primary_uid or "").strip())
    except Exception:  # noqa: BLE001
        return True


def describe() -> str:
    """给自检/控制台显示当前的身份策略。"""
    try:
        from .config import get_config

        uid = (get_config().identity.primary_uid or "").strip()
    except Exception:  # noqa: BLE001
        return "未知"
    if uid:
        return f"归并（所有通道共用「{uid}」的档案/任务/记忆/空间）"
    return "按通道隔离（每个通道各有一份）"


__all__ = ["DEFAULT_UID", "current_enterprise", "current_uid", "describe",
           "effective_uid", "is_unified", "request_identity"]
