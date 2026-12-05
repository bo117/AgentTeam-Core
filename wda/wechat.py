"""微信连接状态与接入指引。

回答一个具体问题：**「在哪里扫码连接微信？」**

当前主推 **微信官方通道（ClawBot）**：二维码直接出现在控制台「微信」面板里
（见 `wda/weixin_scan.py`），手机扫一下即完成绑定，全程不弹外部窗口。
下面三条是保留的可选通道：

    wxauto          它驱动的是**已经登录的电脑版微信**，程序自己不产生二维码。
                    「扫码」发生在你登录电脑版微信那一步 ——
                    手机上打开微信 -> 扫电脑屏幕上那个码 -> 电脑版就登录了。
                    之后这个程序只是读窗口、模拟输入，对微信服务器而言
                    就是「你本人在用电脑版微信」，没有额外的登录动作。

    wechaty（小号）  这条才需要程序自己的二维码：用**小号**扫。
                    二维码出现在启动它的那个终端里。

    itchat          网页版协议，2017 年起对新账号关闭。基本没用。

这个模块把上面这些落成可查询的状态，控制台的「微信」面板用它渲染。
"""

from __future__ import annotations

import importlib.util
import shutil
import socket
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .config import DATA_DIR, ROOT, get_config
from .logging_setup import get_logger

log = get_logger("wechat")


@dataclass
class ChannelInfo:
    key: str
    title: str
    #: 能不能用（依赖装了没）
    ready: bool
    #: 配置里开没开
    enabled: bool
    #: 当前是不是在跑
    running: bool
    #: 需不需要扫码
    needs_scan: bool
    summary: str
    steps: list[str]
    hint: str = ""

    def to_dict(self) -> dict:
        return {
            "key": self.key, "title": self.title,
            "ready": self.ready, "enabled": self.enabled, "running": self.running,
            "needs_scan": self.needs_scan,
            "summary": self.summary, "steps": self.steps, "hint": self.hint,
        }


def _installed(mod: str) -> bool:
    try:
        return importlib.util.find_spec(mod) is not None
    except (ImportError, ValueError):
        return False


@lru_cache(maxsize=1)
def _node_installed() -> bool:
    return bool(shutil.which("node"))


def _gateway_up() -> bool:
    """直接查监听端口，避免 Windows 回环连接失败时的固定网络等待。"""
    try:
        import psutil

        return any(
            connection.status == psutil.CONN_LISTEN
            and connection.laddr
            and connection.laddr.port == 18789
            and connection.laddr.ip in {"127.0.0.1", "::1"}
            for connection in psutil.net_connections(kind="tcp")
        )
    except Exception:
        try:
            with socket.create_connection(("127.0.0.1", 18789), timeout=0.15):
                return True
        except OSError:
            return False


def status(running_channels: list[str] | None = None) -> dict:
    """当前微信接入的完整状态。控制台和「微信」指令都用它。"""
    cfg = get_config()
    a = cfg.adapters
    running = set(running_channels or [])

    has_wxauto = _installed("wxauto")
    has_wechaty_node = _node_installed()
    bridge = ROOT / (cfg.wechaty.sidecar_script or "桥接/微信桥接.js")

    # 官方通道的两个事实：绑没绑过（插件账号索引）、网关在不在跑
    bound = ""
    try:
        from .weixin_scan import bound_account

        bound = bound_account()
    except Exception:  # noqa: BLE001 - 状态查询不能因为一个可选信息崩掉
        pass
    gateway_up = _gateway_up()

    channels: list[ChannelInfo] = [
        ChannelInfo(
            key="openclaw",
            title="微信官方通道（ClawBot）",
            ready=True,
            enabled=True,
            running=bool(bound) and gateway_up,
            needs_scan=True,
            # >> 绑了但网关没起来，叫「重连中」，不叫「起不来」<<
            # 2026-10-21 实拍：用户微信明明用着，状态却是个红字「起不来」——
            # 一眼看成产品坏了。网关是后台自己拉起来的，用户不需要做任何事。
            summary=((f"已绑定 {bound}" if bound
                      else "在「微信」面板里扫码绑定 —— 扫码内嵌，不弹窗口")
                     + ("" if (gateway_up or not bound) else " · 消息通道正在重连，一般一两分钟就好")),
            steps=[
                "点左侧「微信」，在面板里点「扫码连接」",
                "用手机微信扫面板里出现的二维码，并确认",
                "绑定成功后消息通道会自动重启（约 1-2 分钟生效）",
                "在微信聊天列表里找到「微信 ClawBot」，发一句「截个屏」试试",
            ],
            hint="" if bound else "还没绑定：上面「连接微信」卡片点「扫码连接」即可。",
        ),
        ChannelInfo(
            key="wxauto",
            title="电脑版微信（wxauto）",
            ready=has_wxauto,
            enabled=bool(a.wxauto),
            running="wxauto" in running,
            needs_scan=False,
            summary="驱动已经登录的电脑版微信，不用程序扫码",
            steps=[
                "在电脑上打开微信并登录（手机扫电脑屏幕上的码，这一步就完成了「扫码」）",
                "配置里把 adapters.wxauto 改成 true",
                "重启程序（双击 启动.py）",
                "在微信里跟自己说一句话试试，比如「截个屏」",
            ],
            hint="" if has_wxauto else "还没装 wxauto：.venv\\Scripts\\pip install wxauto uiautomation comtypes",
        ),
        ChannelInfo(
            key="wechaty",
            title="独立微信号（小号）",
            ready=has_wechaty_node and bridge.exists(),
            enabled=bool(a.wechaty),
            running="wechaty" in running,
            needs_scan=True,
            summary="用一个单独的微信号当 Agent，它才有自己的头像和身份",
            steps=[
                "准备一个单独的微信号（小号），准备一台手机能登录它",
                "配置里把 adapters.wechaty 改成 true，并填 wechaty.puppet_token",
                "重启程序，**二维码会出现在启动它的那个终端窗口里**",
                "用小号的手机微信扫那个码",
                "二维码过期就重启一次程序，会刷新",
            ],
            hint="" if (has_wechaty_node and bridge.exists())
            else ("没装 Node.js" if not has_wechaty_node else f"桥接脚本缺失：{bridge}"),
        ),
        ChannelInfo(
            key="itchat",
            title="微信网页版协议",
            ready=_installed("itchat"),
            enabled=bool(a.itchat),
            running="itchat" in running,
            needs_scan=True,
            summary="2017 年起对新账号关闭，多半登不上",
            steps=[
                "不建议走这条。报「此微信号不能登录网页微信」是账号级限制，改代码解决不了。",
            ],
            hint="保留这个通道只是留个插槽，别在上面浪费时间。",
        ),
    ]

    # 有哪条在跑？或者哪条配置开了但没起来？
    active = [c for c in channels if c.running]
    enabled = [c for c in channels if c.enabled]

    if bound:
        # 官方通道优先：绑定过就算接上了（网关没跑的话说明白怎么办）
        headline = (f"微信已连接（{bound}）" if gateway_up
                    else "微信已连接，但消息通道没在跑 —— 重新双击桌面「AgentTeam」")
    elif active:
        headline = f"{active[0].title} 已连接"
    elif enabled:
        broken = [c for c in enabled if not c.ready]
        if broken:
            headline = f"{broken[0].title} 启用了但起不来"
        else:
            headline = f"{enabled[0].title} 已启用（等待连接）"
    else:
        headline = "还没接微信，现在只能用控制台"

    return {
        "headline": headline,
        "connected": bool(active) or bool(bound),
        "channels": [c.to_dict() for c in channels],
        "log_dir": str(DATA_DIR / "日志"),
    }


def guide() -> str:
    """给聊天里用的纯文本指引。走 textfmt 的排版。"""
    from .textfmt import kv_block, section

    st = status()
    lines = [section("微信接入"), "", f"  当前  {st['headline']}", ""]

    for c in st["channels"]:
        mark = "已连接" if c["running"] else ("已启用" if c["enabled"] else "未启用")
        lines.append(f"  {c['title']}    {mark}")
        lines.append(f"    {c['summary']}")
        if c["hint"]:
            lines.append(f"    注意  {c['hint']}")
        lines.append("")

    lines.append("  怎么接（推荐第一条）")
    for i, s in enumerate(st["channels"][0]["steps"], 1):
        lines.append(f"    {i}. {s}")

    lines.append("")
    lines.append("  回答你的问题：在哪里扫码？")
    lines.append("    官方通道：左侧「微信」面板里点「扫码连接」，")
    lines.append("    二维码直接画在面板里，手机扫一下即可（约 2 分钟自动换新）。")
    lines.append("    走 wxauto 的话，「扫码」就是登录电脑版微信那一步。")
    return "\n".join(lines)


__all__ = ["ChannelInfo", "guide", "status"]
