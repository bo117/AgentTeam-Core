"""微信接入 A 方案：Windows 微信 PC 客户端 UI 自动化（**实际可用性最高**）。

为什么推荐这条路
---------------
- **itchat 已经死了**。它走的是微信网页版协议，而网页版登录从 2017 年起
  就对绝大多数账号关闭了，只有极少数老账号还能用。继续押注它是在浪费你的时间。
- **wechaty 免费 puppet（wechat4u）同样走网页协议**，结局一样；
  能用的 puppet 是付费的（padlocal 等），而且仍然有封号风险。
- **UI 自动化不一样**：它不碰微信的通信协议，只是用 Windows 自带的
  无障碍接口（UIAutomation）去读窗口上的文字、点输入框、按发送键。
  对微信服务器来说，这就是「用户本人在用电脑版微信」，风控模型完全不同。

代价与前提
---------
- 必须：Windows + 已安装并登录的微信 PC 版。
- 运行时微信窗口不能关闭（可以最小化）。
- 界面改动（微信换版）可能导致选择器失效，需要升级 wxauto。
- 它仍然是自动化操作，**请自行评估账号风险**；建议先用「文件传输助手」跑通，
  确认稳定了再挂到真实会话上。

依赖
----
    .venv\\Scripts\\pip install wxauto uiautomation comtypes
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from ..config import INBOX_DIR
from ..logging_setup import get_logger
from ..schemas import Attachment, InboundMessage, OutboundMessage
from .base import AdapterUnavailable, MessageAdapter

log = get_logger("adapter.wxauto")


class WxAutoAdapter(MessageAdapter):
    name = "wechat"

    def __init__(self, bus, cfg) -> None:
        super().__init__(bus, cfg)
        self._wx = None
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        #: 已处理过的消息指纹，防止重复投递
        self._seen: set[str] = set()
        self._seen_order: list[str] = []
        self._send_kw = True  # 新版 wxauto 用关键字参数

    # ---------------------------------------------------------- 启动

    async def start(self) -> None:
        if not self.cfg.adapters.wxauto:
            raise AdapterUnavailable("配置里未启用 wxauto 通道（adapters.wxauto: false）")

        try:
            from wxauto import WeChat  # type: ignore
        except ImportError as exc:
            raise AdapterUnavailable(
                "没装 wxauto。执行：\n"
                "    .venv\\Scripts\\pip install wxauto uiautomation comtypes\n"
                "装完还要确保电脑上已经登录了微信 PC 版。"
            ) from exc

        try:
            # 这一步会去附加到已运行的微信窗口；没开微信会失败
            self._wx = await asyncio.to_thread(WeChat)
        except Exception as exc:  # noqa: BLE001
            raise AdapterUnavailable(
                f"没能连上微信 PC 客户端：{exc}\n"
                "请先打开并登录微信（窗口不用置顶，但不能关闭）。"
            ) from exc

        watch = self.cfg.wxauto.watch or ["文件传输助手"]
        for who in watch:
            try:
                await asyncio.to_thread(self._wx.AddListenChat, who=who)
                log.info("开始监听会话：%s", who)
            except TypeError:
                await asyncio.to_thread(self._wx.AddListenChat, who)
                log.info("开始监听会话：%s", who)
            except Exception as exc:  # noqa: BLE001
                log.warning("监听「%s」失败：%s（检查会话名是否与微信里完全一致）", who, exc)

        self._stop.clear()
        self._task = asyncio.create_task(self._poll_loop())
        log.info("微信通道就绪（UI 自动化），监听会话 %s", "、".join(watch))

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    # ---------------------------------------------------------- 轮询

    async def _poll_loop(self) -> None:
        interval = max(0.5, float(self.cfg.wxauto.poll_interval or 1.5))
        while not self._stop.is_set():
            try:
                await asyncio.to_thread(self._drain_once)
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                log.warning("轮询异常（继续）：%s", exc)
                await asyncio.sleep(3)
                continue
            await asyncio.sleep(interval)

    def _drain_once(self) -> None:
        """同步版本：从微信窗口捞一次新消息，转成 InboundMessage 投进总线。"""
        wx = self._wx
        if wx is None:
            return

        try:
            msgs = wx.GetListenMessage()
        except Exception as exc:  # noqa: BLE001
            # 微信窗口被关掉/切走了
            log.debug("GetListenMessage 失败：%s", exc)
            return

        if not msgs:
            return

        for chat, items in (msgs.items() if hasattr(msgs, "items") else []):
            who = getattr(chat, "who", None) or str(chat)
            for item in items or []:
                try:
                    self._handle_one(who, item)
                except Exception as exc:  # noqa: BLE001
                    log.warning("处理一条消息失败：%s", exc)

    def _handle_one(self, who: str, item) -> None:
        mtype = str(getattr(item, "type", "") or "")
        content = getattr(item, "content", "") or ""
        sender = str(getattr(item, "sender", "") or who)

        # 忽略自己发的消息（wxauto 会把发出的也算进来）
        if mtype.lower() in ("self", "friend"):
            if sender in ("Self", "self") or mtype.lower() == "self":
                return

        fp = f"{who}|{sender}|{mtype}|{content}|{int(time.time() // 5)}"
        if fp in self._seen:
            return
        self._seen.add(fp)
        self._seen_order.append(fp)
        if len(self._seen_order) > 800:
            for old in self._seen_order[:400]:
                self._seen.discard(old)
            del self._seen_order[:400]

        attachments: list[Attachment] = []
        text = str(content)

        # 图片消息：wxauto 可能已经把图存下来了
        if mtype in ("image", "图片"):
            p = getattr(item, "imgpath", None) or getattr(item, "image_path", None)
            if p and Path(str(p)).exists():
                dst = INBOX_DIR / Path(str(p)).name
                try:
                    import shutil

                    shutil.copy2(str(p), dst)
                    attachments.append(Attachment(path=str(dst), kind="image"))
                    text = text or "[图片]"
                except Exception:  # noqa: BLE001
                    pass

        if mtype in ("file", "文件"):
            p = getattr(item, "filepath", None) or getattr(item, "info", None)
            if p and Path(str(p)).exists():
                dst = INBOX_DIR / Path(str(p)).name
                try:
                    import shutil

                    shutil.copy2(str(p), dst)
                    attachments.append(Attachment(path=str(dst), kind="document"))
                except Exception:  # noqa: BLE001
                    pass

        if not text.strip() and not attachments:
            return

        # 异步投递回总线（这里在子线程里，用 call_soon_threadsafe）
        msg = InboundMessage(
            channel=self.name,
            sender=who,
            sender_name=sender,
            text=text.strip(),
            msg_type=mtype or "text",
            attachments=attachments,
            raw={"via": "wxauto", "chat": who},
        )
        try:
            loop = asyncio.get_event_loop()
            asyncio.run_coroutine_threadsafe(self.bus.publish_inbound(msg), loop)
        except RuntimeError:
            # 事件循环不在本线程，兜底缓存
            log.debug("投递失败：事件循环不可用")

    # ---------------------------------------------------------- 发送

    async def send(self, msg: OutboundMessage) -> None:
        if self._wx is None:
            return

        who = msg.to
        text = msg.text or ""

        if text:
            await asyncio.to_thread(self._send_text, who, text[:4000])

        for f in msg.files or []:
            p = Path(f)
            if p.exists():
                await asyncio.to_thread(self._send_file, who, str(p))

    def _send_text(self, who: str, text: str) -> None:
        wx = self._wx
        # wxauto 各版本签名不同（3.9 用关键字，早期用位置参数），逐个试
        attempts: list[tuple] = [
            ({"msg": text, "who": who, "clear": self.cfg.wxauto.clear_input}, True),
            ({"msg": text, "who": who}, True),
            ((text, who), False),
            ((who, text), False),
        ]
        last: Exception | None = None
        for args, is_kw in attempts:
            try:
                if is_kw:
                    wx.SendMsg(**args)  # type: ignore[arg-type]
                else:
                    wx.SendMsg(*args)  # type: ignore[misc]
                log.info("已发送到「%s」：%s", who, text[:40].replace("\n", " "))
                return
            except Exception as exc:  # noqa: BLE001
                last = exc
                continue
        log.error("发送失败（%s）：%s", who, last)

    def _send_file(self, who: str, path: str) -> None:
        wx = self._wx
        for call in (
            lambda: wx.SendFiles(filepath=path, who=who),
            lambda: wx.SendFiles(path, who),
            lambda: wx.SendFiles(path),
        ):
            try:
                call()
                log.info("已发送文件到「%s」：%s", who, Path(path).name)
                return
            except Exception:  # noqa: BLE001
                continue
        log.error("文件发送失败：%s", path)

    async def health(self) -> str:
        return f"监听 {self.cfg.wxauto.watch}"
