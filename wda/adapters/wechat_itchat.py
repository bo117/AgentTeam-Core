"""微信接入 B 方案：itchat（**大概率开箱即失效，保留作为兼容插槽**）。

必须先读这段
------------
itchat 依赖微信 **网页版** 协议。微信从 2017 年起逐步关闭了网页版登录，
新注册的账号基本 100% 登录失败，报错通常是：

    为了你的帐号安全，此微信号不能登录网页微信。

也就是说：**这条通道能跑通的前提是你的微信号是 2017 年前注册、且从未被风控过。**
如果你符合这个条件，它确实是最省事的方案；不符合就别在这上面浪费时间，
直接用 ``wxauto``（微信 PC 端 UI 自动化）或 Web 控制台。

另外 itchat 自 2019 年停更，与新版 Python 存在兼容问题，
这里全部用延迟导入 + 异常兜底，保证**它坏掉也不会影响其他通道**。

依赖
----
    .venv\\Scripts\\pip install itchat
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

from ..config import INBOX_DIR
from ..logging_setup import get_logger
from ..schemas import Attachment, InboundMessage, OutboundMessage
from .base import AdapterUnavailable, MessageAdapter

log = get_logger("adapter.itchat")

#: 登录失败时给用户看的说明（这几乎是必然要看到的）
FAIL_HINT = """itchat 登录失败。这是预期内的情况，不是配置问题。

原因：微信网页版协议自 2017 年起对新账号关闭，
      「此微信号不能登录网页微信」是账号层面的限制，改代码解决不了。

可行的替代方案（按推荐度排序）：
  1. 通道改用 wxauto（微信 PC 端 UI 自动化）
       编辑 配置/配置.yaml:  adapters.wxauto: true
       然后 .venv\\Scripts\\pip install wxauto uiautomation comtypes
  2. 直接用 Web 控制台（零风险）
       浏览器打开 http://127.0.0.1:8848
  3. 换 wechaty + 付费 puppet（有成本，仍有风险）
"""


class ItchatAdapter(MessageAdapter):
    name = "wechat"

    def __init__(self, bus, cfg) -> None:
        super().__init__(bus, cfg)
        self._itchat = None
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        self._self_name = ""

    # ---------------------------------------------------------- 启动

    async def start(self) -> None:
        if not self.cfg.adapters.itchat:
            raise AdapterUnavailable("配置里未启用 itchat 通道（adapters.itchat: false）")

        try:
            import itchat  # type: ignore
        except ImportError as exc:
            raise AdapterUnavailable(
                "没装 itchat。执行：.venv\\Scripts\\pip install itchat\n"
                "（提醒：装了也很可能因为网页版协议关闭而登不上）"
            ) from exc

        self._itchat = itchat
        self._loop = asyncio.get_running_loop()

        # itchat 的 run() 是阻塞的，必须丢到独立线程
        self._thread = threading.Thread(target=self._run_blocking, name="itchat", daemon=True)
        self._thread.start()

        ok = await asyncio.to_thread(self._ready.wait, 180)
        if not ok:
            raise AdapterUnavailable(
                "itchat 登录超时（180 秒内没扫上二维码）。\n" + FAIL_HINT
            )
        if not getattr(self._itchat, "loginInfo", None):
            raise AdapterUnavailable(FAIL_HINT)

        self._self_name = self._itchat.loginInfo.get("User", {}).get("NickName", "")
        log.info("微信通道就绪（itchat），登录账号 %s", self._self_name)
        log.warning("提示：itchat 属于非官方协议，存在账号风控风险，请自行评估。")

    def _run_blocking(self) -> None:
        ic = self._itchat
        assert ic is not None

        @ic.msg_register(ic.content.TEXT, isFriendChat=True, isGroupChat=False, isMpChat=False)
        def _on_text(msg):  # noqa: ANN001
            self._push(
                sender=msg.get("FromUserName", ""),
                sender_name=msg.get("User", {}).get("NickName", "") or "微信用户",
                text=str(msg.get("Text", "")),
                msg_type="text",
                raw=msg,
            )

        @ic.msg_register(ic.content.PICTURE, isFriendChat=True)
        def _on_pic(msg):  # noqa: ANN001
            atts: list[Attachment] = []
            try:
                p = msg.get("FileName") or ""
                if p and Path(p).exists():
                    atts.append(Attachment(path=p, kind="image"))
            except Exception:  # noqa: BLE001
                pass
            self._push(
                sender=msg.get("FromUserName", ""),
                sender_name=msg.get("User", {}).get("NickName", "") or "微信用户",
                text="[图片]",
                msg_type="image",
                raw=msg,
                attachments=atts,
            )

        @ic.msg_register(ic.content.ATTACHMENT, isFriendChat=True)
        def _on_file(msg):  # noqa: ANN001
            atts: list[Attachment] = []
            try:
                p = msg.get("FileName") or ""
                if p and Path(p).exists():
                    atts.append(Attachment(path=p, kind="document"))
            except Exception:  # noqa: BLE001
                pass
            self._push(
                sender=msg.get("FromUserName", ""),
                sender_name=msg.get("User", {}).get("NickName", "") or "微信用户",
                text="[文件]",
                msg_type="file",
                raw=msg,
                attachments=atts,
            )

        try:
            # enableCmdQR=2 在 Windows 终端里用字符块渲染二维码，比弹图片窗口稳
            ic.auto_login(hotReload=True, enableCmdQR=2, statusStorageDir=".itchat.pkl")
            self._ready.set()
            ic.run()
        except Exception as exc:  # noqa: BLE001
            log.error("itchat 运行失败：%s", exc)
            log.error(FAIL_HINT)
            self._ready.set()  # 别让 start() 一直等

    async def stop(self) -> None:
        try:
            if self._itchat:
                await asyncio.to_thread(self._itchat.logout)
        except Exception:  # noqa: BLE001
            pass

    # ---------------------------------------------------------- 收

    def _push(self, *, sender: str, sender_name: str, text: str, msg_type: str,
              raw: dict, attachments: list[Attachment] | None = None) -> None:
        if not sender or sender == getattr(self._itchat, "storageClass", None):
            return
        if sender_name == self._self_name:
            return

        msg = InboundMessage(
            channel=self.name,
            sender=sender,
            sender_name=sender_name,
            text=text.strip(),
            msg_type=msg_type,
            attachments=attachments or [],
            raw={k: str(v)[:200] for k, v in (raw or {}).items()},
        )
        loop = self._loop
        if loop and not loop.is_closed():
            asyncio.run_coroutine_threadsafe(self.bus.publish_inbound(msg), loop)

    # ---------------------------------------------------------- 发

    async def send(self, msg: OutboundMessage) -> None:
        ic = self._itchat
        if ic is None:
            return

        if msg.text:
            # itchat 单条消息别太长，超了分段
            for chunk in _chunks(msg.text, 1800):
                await asyncio.to_thread(ic.send, chunk, msg.to)
                await asyncio.sleep(0.4)

        for f in msg.files or []:
            p = Path(f)
            if p.exists():
                try:
                    await asyncio.to_thread(ic.send_file, str(p), msg.to)
                    await asyncio.sleep(0.6)
                except Exception as exc:  # noqa: BLE001
                    log.error("文件发送失败 %s：%s", p.name, exc)

    async def health(self) -> str:
        return f"已登录：{self._self_name or '未知'}"


def _chunks(text: str, size: int) -> list[str]:
    if len(text) <= size:
        return [text]
    out, cur = [], ""
    for line in text.splitlines(keepends=True):
        if len(cur) + len(line) > size:
            out.append(cur)
            cur = ""
        cur += line
    if cur:
        out.append(cur)
    return out or [text[:size]]
