"""微信接入 C 方案：wechaty sidecar（Node 子进程桥接）。

架构
----
    [微信] <-> [wechaty (Node, 桥接/微信桥接.js)] <--ws--> [本适配器] <-> [总线]

为什么用 sidecar 而不是 Python 直连
---------------------------------
wechaty 是 TypeScript 生态，Python 侧只有社区维护的 `wechaty-puppet` 移植，
跟进慢、坑多。与其在 Python 里硬接，不如让它跑在原生环境里，
两边用一条 WebSocket 约定好 JSON 协议 —— 边界干净，谁坏都不影响谁。

关于 puppet 的现实
-----------------
- ``wechaty-puppet-wechat4u`` 免费，但和 itchat 一样走**网页协议**，多数账号登不上。
- 能真正跑通的 ``padlocal`` / ``donut`` 等是**付费**的，且仍有账号风险。
- 所以这条通道的定位是：**你已经有 puppet token 时用**。没有就用 wxauto。

启动
----
    1) npm install -g wechaty wechaty-puppet-wechat4u   （或对应 puppet）
    2) 配置 配置/配置.yaml:
         adapters.wechaty: true
         wechaty.puppet: wechaty-puppet-wechat4u
         wechaty.puppet_token: ""      # 付费 puppet 才需要
    3) 正常启动本程序，sidecar 会自动拉起，二维码会打印在终端/日志里
"""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

from ..config import ROOT, get_config
from ..logging_setup import get_logger
from ..schemas import InboundMessage, OutboundMessage
from .base import AdapterUnavailable, MessageAdapter

log = get_logger("adapter.wechaty")

#: sidecar 监听的地址（两边约定，不要随意改，改了要同步改 JS）
BRIDGE_HOST = "127.0.0.1"
BRIDGE_PORT = 8789


class WechatyAdapter(MessageAdapter):
    name = "wechat"

    def __init__(self, bus, cfg) -> None:
        super().__init__(bus, cfg)
        self._proc: asyncio.subprocess.Process | None = None
        self._ws = None
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._ready = asyncio.Event()

    # ---------------------------------------------------------- 启动

    async def start(self) -> None:
        if not self.cfg.adapters.wechaty:
            raise AdapterUnavailable("配置里未启用 wechaty 通道（adapters.wechaty: false）")

        script = (ROOT / self.cfg.wechaty.sidecar_script).resolve()
        if not script.exists():
            raise AdapterUnavailable(
                f"找不到 sidecar 脚本：{script}\n"
                "如果文件确实缺失，可从项目仓库重新拉取 桥接/ 目录。"
            )

        node = shutil.which(self.cfg.wechaty.node_bin) or shutil.which("node")
        if not node:
            raise AdapterUnavailable(
                "找不到 node。wechaty sidecar 需要 Node.js 18+。\n"
                "下载：https://nodejs.org/  （装完重开终端，确认 node -v 能输出版本）"
            )

        env = {
            "PY_CFG": json.dumps({
                "puppet": self.cfg.wechaty.puppet,
                "token": self.cfg.wechaty.puppet_token,
                "port": BRIDGE_PORT,
                "host": BRIDGE_HOST,
            }),
        }
        import os

        full_env = {**os.environ, **env}

        log.info("启动 wechaty sidecar：%s %s", node, script.name)
        self._proc = await asyncio.create_subprocess_exec(
            node, str(script),
            cwd=str(ROOT),
            env=full_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )

        self._stop.clear()
        self._task = asyncio.create_task(self._supervise())

        # 等 sidecar 真正连上（最多 30 秒）
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=30)
        except asyncio.TimeoutError:
            raise AdapterUnavailable(
                "wechaty sidecar 30 秒内没连上。\n"
                "常见原因：\n"
                "  · 没装 puppet：npm install -g wechaty wechaty-puppet-wechat4u\n"
                "  · puppet 需要 token 但没配\n"
                "  · 上游依赖装到一半失败了（看上面的 npm 输出）"
            ) from None

        log.info("微信通道就绪（wechaty sidecar）")

    async def stop(self) -> None:
        self._stop.set()
        try:
            if self._ws:
                await self._ws.close()
        except Exception:  # noqa: BLE001
            pass
        if self._task:
            self._task.cancel()
        if self._proc and self._proc.returncode is None:
            try:
                self._proc.terminate()
                await asyncio.wait_for(self._proc.wait(), timeout=5)
            except Exception:  # noqa: BLE001
                self._proc.kill()

    # ---------------------------------------------------------- 监督循环

    async def _supervise(self) -> None:
        """拉日志 + 断线重连。sidecar 崩溃不影响主程序。"""
        log_task = asyncio.create_task(self._pipe_logs())

        while not self._stop.is_set():
            try:
                await self._connect_once()
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                log.debug("sidecar 连接断开：%s", exc)
            if not self._stop.is_set():
                await asyncio.sleep(3)

        log_task.cancel()

    async def _pipe_logs(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").rstrip()
                if text:
                    # 二维码会以 QRCODE 前缀打出来，原样透传到日志
                    log.info("[wechaty] %s", text)
        except asyncio.CancelledError:
            pass

    async def _connect_once(self) -> None:
        try:
            import websockets  # type: ignore
        except ImportError as exc:
            raise AdapterUnavailable("缺少 websockets 库") from exc

        uri = f"ws://{BRIDGE_HOST}:{BRIDGE_PORT}"
        async with websockets.connect(uri, ping_interval=20, ping_timeout=20) as ws:
            self._ws = ws
            self._ready.set()
            async for raw in ws:
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                await self._on_event(data)

    async def _on_event(self, data: dict) -> None:
        etype = str(data.get("type", ""))

        if etype == "message":
            text = str(data.get("text", "")).strip()
            if not text:
                return
            await self.bus.publish_inbound(
                InboundMessage(
                    channel=self.name,
                    sender=str(data.get("from", "unknown")),
                    sender_name=str(data.get("fromName", "微信用户")),
                    text=text,
                    msg_type=str(data.get("msgType", "text")),
                    raw={"via": "wechaty", "room": data.get("room", "")},
                )
            )
        elif etype == "qrcode":
            # 二维码：把 data URL 落盘 + 打印地址，用户扫码
            url = str(data.get("url", ""))
            log.info("=" * 56)
            log.info("请扫码登录微信（二维码有效期约 2 分钟）：")
            log.info("%s", url[:400])
            log.info("也可以在浏览器打开上面的链接，或用微信扫描 sidecar 输出的图片")
            log.info("=" * 56)
        elif etype == "status":
            log.info("[wechaty] 状态：%s", data.get("message", ""))
        elif etype == "error":
            log.error("[wechaty] 错误：%s", data.get("message", ""))

    # ---------------------------------------------------------- 发送

    async def send(self, msg: OutboundMessage) -> None:
        ws = self._ws
        if ws is None:
            log.warning("wechaty 未连接，消息丢弃")
            return

        payload = {
            "type": "send",
            "to": msg.to,
            "text": msg.text or "",
            "files": msg.files or [],
        }
        try:
            await ws.send(json.dumps(payload, ensure_ascii=False))
        except Exception as exc:  # noqa: BLE001
            log.error("wechaty 发送失败：%s", exc)

    async def health(self) -> str:
        alive = "已连接" if self._ws is not None else "未连接"
        proc = self._proc
        state = "运行中" if (proc and proc.returncode is None) else "已退出"
        return f"sidecar {state} · 桥接 {alive}"
