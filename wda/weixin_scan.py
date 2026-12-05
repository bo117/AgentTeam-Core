"""微信扫码连接 —— 内嵌在AgentTeam界面里完成绑定。

（历史）旧版是「独立窗口版」：`工具/微信扫码窗口.mjs` 在 cmd 窗口里
画字符二维码。2026-10-11 用户要求「图标融合、扫码内嵌」后退役，
连同 `微信扫码连接.py` 一起移入 `工具/存档/`（它的加载期会显示成
一片全黑的 node 控制台，用户实际被吓到过）。

本模块是内嵌版：二维码以 PNG 直接画在控制台的「微信」面板里，
全程不弹任何外部窗口。

流程（腾讯官方 iLink 接口，与 OpenClaw 微信插件同源）：
  1. POST ilink/bot/get_bot_qrcode?bot_type=3  → 拿二维码
  2. 轮询 GET ilink/bot/get_qrcode_status       → 跟踪扫码状态
  3. confirmed → 账号写进插件凭据（格式逐字段对齐插件 accounts.js）
     → 重启消息通道让新账号生效

请求头与插件 dist/src/api/api.js 的 buildHeaders 保持一致
（iLink-App-Id / iLink-App-ClientVersion / X-WECHAT-UIN）。
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import random
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import httpx

from .logging_setup import get_logger

log = get_logger("weixin.scan")

BASE_URL = "https://ilinkai.weixin.qq.com"
#: 插件 package.json 的 ilink_appid
APP_ID = "bot"
#: 插件 2.4.10 → (2<<16)|(4<<8)|10，与插件 buildClientVersion 一致
CLIENT_VERSION = (2 << 16) | (4 << 8) | 10
#: 一个扫码会话最多活多久（秒）。没人扫就自动收摊，不占资源。
SESSION_TTL = 600.0
#: 轮询间隔（秒）
POLL_INTERVAL = 1.5

USERPROFILE = Path(os.environ.get("USERPROFILE", r"C:\Users\Administrator"))
WEIXIN_DIR = USERPROFILE / ".openclaw" / "openclaw-weixin"
ACCOUNTS_INDEX = WEIXIN_DIR / "accounts.json"
ACCOUNTS_DIR = WEIXIN_DIR / "accounts"


# ------------------------------------------------------------------ 基础设施


def _headers(token: str = "") -> dict:
    """与插件 api.js 的 buildHeaders 一致。"""
    out = {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "X-WECHAT-UIN": base64.b64encode(str(random.getrandbits(32)).encode()).decode(),
        "iLink-App-Id": APP_ID,
        "iLink-App-ClientVersion": str(CLIENT_VERSION),
    }
    if token.strip():
        out["Authorization"] = f"Bearer {token.strip()}"
    return out


def _qr_png_data_url(content: str) -> str:
    """把二维码内容画成 PNG data URL，前端 <img src> 直接用。"""
    import io

    import qrcode

    img = qrcode.make(content)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def save_account(account_id: str, *, token: str, base_url: str, user_id: str) -> None:
    """写进 OpenClaw 插件凭据，格式与插件 accounts.js 的输出逐字段对齐。

    产出两样东西：
      ~/.openclaw/openclaw-weixin/accounts/<id>.json   凭据本体
      ~/.openclaw/openclaw-weixin/accounts.json        账号索引（数组）
    """
    ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)
    data: dict[str, str] = {}
    if token.strip():
        data["token"] = token.strip()
        now = datetime.now(timezone.utc)
        data["savedAt"] = (
            now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"
        )
    if base_url.strip():
        data["baseUrl"] = base_url.strip()
    if user_id.strip():
        data["userId"] = user_id.strip()

    path = ACCOUNTS_DIR / f"{account_id}.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    try:
        ids = json.loads(ACCOUNTS_INDEX.read_text(encoding="utf-8"))
        if not isinstance(ids, list):
            ids = []
    except (OSError, ValueError):
        ids = []
    if account_id not in ids:
        ids.append(account_id)
        ACCOUNTS_INDEX.write_text(
            json.dumps(ids, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    log.info("微信账号已保存：%s", account_id)


def bound_account() -> str:
    """已经绑定过的账号编号；没绑过返回空串。"""
    try:
        ids = json.loads(ACCOUNTS_INDEX.read_text(encoding="utf-8"))
        if isinstance(ids, list) and ids:
            return str(ids[0])
    except (OSError, ValueError):
        pass
    return ""


# ------------------------------------------------------------------ 会话状态


@dataclass
class ScanState:
    status: str = "idle"
    message: str = ""
    qr_image: str = ""
    need_verify: bool = False
    connected: bool = False
    account_id: str = ""
    gateway: str = ""      # 绑定后重启消息通道的进展：restarting / ready / failed
    updated_at: float = 0.0

    def snapshot(self) -> dict:
        return {
            "status": self.status,
            "message": self.message,
            "qr_image": self.qr_image,
            "need_verify": self.need_verify,
            "connected": self.connected,
            "account_id": self.account_id,
            "gateway": self.gateway,
        }


class WeixinScanner:
    """一个扫码会话：先拿码，再轮询；confirmed 后写账号并重启通道。"""

    def __init__(self) -> None:
        self.state = ScanState(status="idle", message="还没开始。")
        self._task: asyncio.Task | None = None
        self._client: httpx.AsyncClient | None = None
        self._qr = ""
        self._verify = ""
        self._base = BASE_URL
        self._stopped = True
        self._started_at = 0.0

    # -------------------------------------------------------------- 对外控制

    async def start(self) -> dict:
        """开始（或重新开始）一个扫码会话，返回首屏状态。"""
        await self.stop()
        self._stopped = False
        self._started_at = time.time()
        self._verify = ""
        self._base = BASE_URL
        self.state = ScanState(
            status="starting", message="正在获取二维码…", updated_at=time.time()
        )
        self._task = asyncio.create_task(self._run(), name="weixin-scan")
        # 等第一张码出来（最多 12 秒），免得前端拿到的是一张空状态
        for _ in range(60):
            if self.state.qr_image or self.state.status in (
                "error", "confirmed", "binded"
            ):
                break
            await asyncio.sleep(0.2)
        return self.state.snapshot()

    async def stop(self) -> None:
        self._stopped = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None
        if self._client is not None:
            try:
                await self._client.aclose()
            except Exception:  # noqa: BLE001
                pass
            self._client = None
        if self.state.status not in ("confirmed", "binded"):
            self.state.status = "idle"
            self.state.message = "已停止。"
            self.state.qr_image = ""
            self.state.need_verify = False
            self.state.updated_at = time.time()

    def submit_verify(self, code: str) -> dict:
        """用户在界面上提交手机显示的数字。"""
        self._verify = (code or "").strip()
        if self._verify and not self._stopped:
            self._set("need_verifycode", "已收到数字，正在校验…")
        return self.state.snapshot()

    def snapshot(self) -> dict:
        d = self.state.snapshot()
        # 会话里没有账号时，回落到「磁盘上已绑定的账号」——
        # 前端刚打开面板（还没有会话）也要能显示「已连接 xxx / 未连接」。
        if not d["account_id"]:
            d["account_id"] = bound_account()
        return d

    # -------------------------------------------------------------- 主循环

    async def _run(self) -> None:
        try:
            self._client = httpx.AsyncClient(timeout=40.0)
            await self._fetch_qr()
            while not self._stopped:
                if time.time() - self._started_at > SESSION_TTL:
                    self.state.qr_image = ""
                    self._set("idle", "二维码太久没扫，已经停掉。要连就再点一次「扫码连接」。")
                    break
                await self._poll_once()
                if self.state.status in ("confirmed", "binded", "error"):
                    break
                await asyncio.sleep(POLL_INTERVAL)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("扫码会话异常：%s", exc)
            self._set("error", f"连接出错：{exc}")

    async def _fetch_qr(self) -> None:
        assert self._client is not None
        resp = await self._client.post(
            f"{self._base}/ilink/bot/get_bot_qrcode?bot_type=3",
            headers=_headers(),
            content=json.dumps({"local_token_list": []}),
        )
        resp.raise_for_status()
        data = resp.json()
        self._qr = str(data.get("qrcode", ""))
        content = str(data.get("qrcode_img_content", ""))
        if not self._qr or not content:
            self._set("error", "服务器没有返回二维码，稍后再试。")
            return
        self.state.qr_image = await asyncio.to_thread(_qr_png_data_url, content)
        self._set("wait", "用手机微信「扫一扫」扫描这个二维码（约每 2 分钟自动换新）")

    async def _poll_once(self) -> None:
        assert self._client is not None
        endpoint = f"{self._base}/ilink/bot/get_qrcode_status?qrcode={quote(self._qr)}"
        if self._verify:
            endpoint += f"&verify_code={quote(self._verify)}"
        try:
            resp = await self._client.get(endpoint, headers=_headers())
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:  # noqa: BLE001 - 网络波动属常态，下一轮再试
            log.debug("扫码状态轮询失败（自动重试）：%s", exc)
            return

        st = str(data.get("status", ""))

        if st == "scaned_but_redirect" and data.get("redirect_host"):
            self._base = "https://" + str(data["redirect_host"])
            return
        if st == "expired":
            self.state.need_verify = False
            self._verify = ""
            await self._fetch_qr()
            self._set("expired", "二维码已自动换新，请重新扫描")
            return
        if st == "need_verifycode":
            self.state.need_verify = True
            if not self._verify:
                self._set("need_verifycode", "请在手机上查看数字，填到下面的输入框")
            return
        if st == "scaned":
            self.state.need_verify = False
            if self.state.status != "scaned":
                self._set("scaned", "已扫描 —— 请在手机上点「确认」")
            return
        if st == "binded_redirect":
            self.state.connected = True
            self.state.qr_image = ""
            self._set("binded", "这个微信之前已经绑定过，无需重复连接。")
            return
        if st == "confirmed":
            await self._on_confirmed(data)
            return
        # wait / 未知状态：保持现状，不刷新 message（避免文字闪烁）

    async def _on_confirmed(self, data: dict) -> None:
        account_id = str(data.get("ilink_bot_id", "")).strip()
        token = str(data.get("bot_token", "")).strip()
        base = str(data.get("baseurl", "")).strip() or self._base
        user_id = str(data.get("ilink_user_id", "")).strip()

        if not account_id:
            self._set("error", "绑定确认收到，但服务器没返回账号编号，请重新扫码。")
            return
        try:
            await asyncio.to_thread(
                save_account, account_id, token=token, base_url=base, user_id=user_id
            )
        except OSError as exc:
            self._set("error", f"账号写入失败：{exc}")
            return

        self.state.connected = True
        self.state.account_id = account_id
        self.state.qr_image = ""
        self.state.need_verify = False
        self.state.gateway = "restarting"
        self._set("confirmed", "已连接微信。消息通道正在重启，约 1-2 分钟后就能收发消息。")

        # 后台重启消息通道（让新账号生效），不阻塞界面
        asyncio.create_task(self._restart_gateway_async(), name="gateway-restart")

    async def _restart_gateway_async(self) -> None:
        from . import gateway

        try:
            state = await asyncio.to_thread(gateway.restart)
            if state in ("started", "already"):
                self.state.gateway = "ready"
            else:
                self.state.gateway = "failed"
                log.warning("绑定后重启消息通道失败：%s", state)
        except Exception as exc:  # noqa: BLE001
            self.state.gateway = "failed"
            log.warning("绑定后重启消息通道异常：%s", exc)

    # -------------------------------------------------------------- 内部

    def _set(self, status: str, message: str) -> None:
        self.state.status = status
        self.state.message = message
        self.state.updated_at = time.time()


# ------------------------------------------------------------------ 单例

_scanner: WeixinScanner | None = None


def get_scanner() -> WeixinScanner:
    global _scanner
    if _scanner is None:
        _scanner = WeixinScanner()
    return _scanner


__all__ = ["WeixinScanner", "get_scanner", "save_account", "bound_account", "ScanState"]
