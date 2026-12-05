"""邮箱连接器 —— **纯标准库，不依赖 Node、不依赖 npx、不用装任何包**。

为什么要自己写一条
------------------
用户的话（2026-11-22）：「它的所有能连接的软件都连接不了，只是空壳」。
去看根因，MCP 那 7 个预置**全是 npm 包**：没装 Node.js 的机器上
每一个都要点一次、等一次失败，才知道本机装不了。
而「连个邮箱」这件事根本不需要 Node —— Python 自带
:mod:`imaplib` 和 :mod:`smtplib`。所以这一条是**当场就能真连上**的那种。

连哪家
------
默认按 QQ 邮箱：``imap.qq.com:993`` + ``smtp.qq.com:465``，全程 SSL。
**要用的是 16 位授权码，不是 QQ 密码** —— 这一点必须写在界面上，
因为填错的东西长得像对的：密码也能存下来，只有连接时才失败，
而失败原因服务器只回一句 ``LOGIN Failed``。

发件的规矩（用户 2026-11-22 定：**每次都要确认**）
------------------------------------------------
模型手里只有 ``mail.draft``（建草稿）和 ``mail.send``（发一份**已确认**的草稿）。
「确认」这个动作**只能由人在界面上点**：
写标志位的那条 HTTP 路径不经过模型，所以它没有任何办法自己点头。
草稿没确认就发，返回的是一句「等人点」，不是异常。

这条不是保守，是这个产品对外承诺的一部分（``文档/隐私.md``：
不自己往外发邮件）。**能读能起草、发那一下归人**，
评委追问「你的 Agent 敢不敢自己往外发」时，答案是一个动作而不是一句声明。

留痕
----
每次真发出去都追加一行 ``数据/邮箱/发送记录.log``（时间、收件人、主题）。
授权码**永不落进这个文件、永不进日志、永不过 HTTP 返回**。
"""

from __future__ import annotations

import email
import email.policy
import imaplib
import json
import re
import smtplib
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import DATA_DIR
from .logging_setup import get_logger

log = get_logger("mail")

#: 连接和读写各最多等多久。邮箱服务器在公网另一头，
#: 但不能等到天荒地老 —— 「卡死」是用户投诉过的老问题。
CONNECT_TIMEOUT = 20.0
FETCH_TIMEOUT = 30.0

#: 一封邮件正文最多带回去多少字。上下文是最贵的资源，
#: 而长公告、长周报动辄几万字。
BODY_LIMIT = 4000
#: 读进来的全文最多留多少字（是上面那个的 8 倍）。
#: 留全文是为了**量得出**「原来多少字、截没截」；
#: 但不设上限的话，一封夹了大附件的邮件会把整个 base64 读进内存。
HARD_BODY_CAP = BODY_LIMIT * 8
#: 收件箱一次最多列几封
MAX_LIST = 30
#: 一封草稿最多几个收件人 —— 防止「顺手群发」
MAX_RECIPIENTS = 8
#: 正文长度上限
MAX_BODY = 20000

DRAFT_DIR = DATA_DIR / "邮箱" / "草稿"
SEND_LOG = DATA_DIR / "邮箱" / "发送记录.log"

#: 各家服务器预设。**端口一律 SSL**：993 / 465。
#: 143、587 那套 STARTTLS 这里不支持 —— 少一条代码路径就少一类
#: 「在有的机器上能连有的不能连」的排查。
PROVIDERS: tuple[dict[str, Any], ...] = (
    {
        "id": "qq", "label": "QQ 邮箱",
        "imap_host": "imap.qq.com", "imap_port": 993,
        "smtp_host": "smtp.qq.com", "smtp_port": 465,
        "how": "网页版 设置 → 账号与安全 → 开启 IMAP/SMTP 服务，"
               "按提示验证后给你一串 16 位授权码（不是 QQ 密码）。",
    },
    {
        "id": "163", "label": "163 / 126 邮箱",
        "imap_host": "imap.163.com", "imap_port": 993,
        "smtp_host": "smtp.163.com", "smtp_port": 465,
        "how": "网页版 设置 → POP3/SMTP/IMAP，开启服务并生成客户端授权码。"
               "126 邮箱把主机名换成 imap.126.com / smtp.126.com。",
    },
    {
        "id": "exmail", "label": "腾讯企业邮箱",
        "imap_host": "imap.exmail.qq.com", "imap_port": 993,
        "smtp_host": "smtp.exmail.qq.com", "smtp_port": 465,
        "how": "用企业邮箱网页版登录后在 收件箱设置 里开启 IMAP/SMTP 服务。",
    },
    {
        "id": "custom", "label": "其他（自己填服务器）",
        "imap_host": "", "imap_port": 993,
        "smtp_host": "", "smtp_port": 465,
        "how": "填 IMAP 与 SMTP 主机名，端口保持 993 / 465（SSL）。",
    },
)


def provider_options() -> list[dict[str, Any]]:
    """给界面下拉用的清单。"""
    return [dict(p) for p in PROVIDERS]


def _provider_by_id(pid: str) -> dict[str, Any]:
    key = str(pid or "qq").strip().lower()
    for p in PROVIDERS:
        if p["id"] == key:
            return p
    return PROVIDERS[0] if key != "custom" else PROVIDERS[-1]


def _cfg() -> Any:
    from .config import get_config

    return get_config().mail


def _hosts(conf: Any) -> tuple[str, int, str, int]:
    """取 (imap 主机, imap 端口, smtp 主机, smtp 端口)。

    custom 时用户填什么算什么；其他情况填了也听他的
    （公司换过域名这种事实只有用户知道），空才回落到预设。
    """
    preset = _provider_by_id(getattr(conf, "provider", "qq"))
    imap_host = (getattr(conf, "imap_host", "") or "").strip() or preset["imap_host"]
    smtp_host = (getattr(conf, "smtp_host", "") or "").strip() or preset["smtp_host"]
    return (imap_host, int(getattr(conf, "imap_port", 0) or preset["imap_port"]),
            smtp_host, int(getattr(conf, "smtp_port", 0) or preset["smtp_port"]))


def ready() -> bool:
    """能不能用：账号、授权码、IMAP 主机三样齐了才算。

    >> 为什么三样都要 <<
    只有 user 没有 password 是最常见的一半配置（授权码没填就保存了）。
    这时候把工具亮出来，模型每次调用都会撞到登录失败 ——
    那又是一层「看得见、用不了」。宁可整个能力不出现，
    并在界面上写清楚缺哪一样。
    """
    conf = _cfg()
    imap_host, _p, _s, _q = _hosts(conf)
    return bool(str(conf.user or "").strip()
                and str(conf.password or "").strip() and imap_host)


def missing() -> str:
    """还缺什么。给界面和模型看，要说得能照着做。"""
    conf = _cfg()
    imap_host, _a, smtp_host, _b = _hosts(conf)
    lack = []
    if not str(conf.user or "").strip():
        lack.append("邮箱账号（完整地址，如 xxx@qq.com）")
    if not str(conf.password or "").strip():
        lack.append("授权码（不是登录密码，去邮箱网页设置里生成）")
    if not imap_host:
        lack.append("IMAP 服务器地址")
    if not smtp_host:
        lack.append("SMTP 服务器地址（要发才用得上）")
    return "、".join(lack)


def current_connection_test(conf: Any) -> dict[str, Any]:
    saved = dict(getattr(conf, "last_test", None) or {})
    if not saved or saved.get("connection_revision") != str(getattr(conf, "connection_revision", "")):
        return {}
    saved.pop("connection_revision", None)
    return saved


def summary() -> dict[str, Any]:
    """给界面的状态。**授权码永远不回传**，只说有没有。"""
    conf = _cfg()
    imap_host, imap_port, smtp_host, smtp_port = _hosts(conf)
    preset = _provider_by_id(getattr(conf, "provider", "qq"))
    user = str(conf.user or "").strip()
    return {
        "ok": True,
        "enabled": bool(getattr(conf, "enabled", True)),
        "provider": preset["id"],
        "provider_label": preset["label"],
        "how": preset["how"],
        "user": user,
        "user_masked": _mask(user),
        "has_password": bool(str(conf.password or "").strip()),
        "imap_host": imap_host, "imap_port": imap_port,
        "smtp_host": smtp_host, "smtp_port": smtp_port,
        "ready": ready(),
        "missing": missing(),
        "last_test": current_connection_test(conf),
        "send_needs_confirm": True,
        "drafts": [d["id"] for d in list_drafts(status="pending")],
    }


def _mask(user: str) -> str:
    """邮箱地址也要打码：界面上不该出现完整身份标识。"""
    if not user:
        return "（没填）"
    name, _, domain = user.partition("@")
    if not domain:
        return (user[:1] + "***") if len(user) > 1 else "***"
    head = name[:2] if len(name) > 3 else name[:1]
    return f"{head}***@{domain}"


# ---------------------------------------------------------------- 连接

def _imap_login(conf: Any) -> tuple[Any, str]:
    """连上并登录 IMAP。返回 ``(连接, "")`` 或 ``(None, 人话原因)``。"""
    imap_host, imap_port, _s, _q = _hosts(conf)
    user = str(conf.user or "").strip()
    password = str(conf.password or "").strip()
    if not (user and password and imap_host):
        return None, f"还没连好：缺{missing() or '配置'}。在「邮箱」那一栏填好再试。"
    try:
        conn = imaplib.IMAP4_SSL(imap_host, imap_port, timeout=CONNECT_TIMEOUT)
    except OSError as exc:
        # 连不上主机：DNS、代理、防火墙、公司网拦截都算这一类
        return None, (f"连不上 {imap_host}:{imap_port}（{type(exc).__name__}：{str(exc)[:120]}）。"
                      f"这台机器到该服务器的网络不通，或被代理拦了。")
    except Exception as exc:  # noqa: BLE001
        log.warning("IMAP 连接失败：%s", exc)
        return None, f"连不上 {imap_host}:{imap_port}：{type(exc).__name__}: {str(exc)[:150]}"
    try:
        conn.login(user, _redact_keep(password))
    except imaplib.IMAP4.error as exc:
        _safe_close(conn)
        detail = str(exc)[:200]
        if "login" in detail.lower() or "auth" in detail.lower():
            return None, ("登录被拒。QQ 邮箱这里十有八九是**填了 QQ 密码而不是授权码**，"
                          f"或者没在网页设置里开 IMAP/SMTP 服务。服务器原话：{detail}")
        return None, f"登录失败：{detail}"
    except OSError as exc:
        _safe_close(conn)
        return None, f"登录时连接断了：{type(exc).__name__}: {str(exc)[:120]}"
    return conn, ""


def _redact_keep(password: str) -> str:
    """把密码原样交出去，但**绝不让它出现在这条调用栈的返回值里**。

    单独一个函数不是为了好看：imaplib 失败时会把参数写进异常文本的
    情况并不多，但日志里 ``log.warning("...%s", exc)`` 一旦带上整个
    请求就会漏。这一层是提醒后来人：**这里过的是凭据**。
    """
    return password


def _safe_close(conn: Any) -> None:
    try:
        conn.logout()
    except Exception as exc:  # noqa: BLE001
        # 已经要关连接了，失败只是没关干净，不影响结论；
        # 但留一行 debug，否则「服务器侧会话堆积」这种问题无从对齐。
        log.debug("IMAP 关闭会话没成功（不影响结果）：%s", exc)


def test(*, write_back: bool = True) -> tuple[bool, dict[str, Any]]:
    """真连一次：IMAP 登录 + 看收件箱未读数，SMTP 登录但**不发信**。

    SMTP 只做连接、EHLO、LOGIN、QUIT —— 这三步过了就说明能发，
    而发一封测试信给陌生人不是「自测」该有的代价。
    """
    conf = _cfg()
    revision = str(getattr(conf, "connection_revision", ""))
    result: dict[str, Any] = {"at": time.strftime("%Y-%m-%d %H:%M:%S")}
    conn, err = _imap_login(conf)
    if conn is None:
        result.update(ok=False, imap=err, smtp="没测（IMAP 先失败了）")
        if write_back:
            _write_last_test(result, revision)
        return False, result
    try:
        typ, data = conn.select("INBOX", readonly=True)
        if typ != "OK":
            result.update(ok=False, imap=f"登录成功但选不到收件箱（服务器回 {typ}）",
                          smtp="没测")
            if write_back:
                _write_last_test(result, revision)
            return False, result
        total = _exists_count(data)
        result["imap"] = (f"连接并登录成功，收件箱共 {total} 封" if total is not None
                          else "连接并登录成功，收件箱能打开")
    except Exception as exc:  # noqa: BLE001
        result.update(ok=False, imap=f"登录后读收件箱失败：{type(exc).__name__}: {str(exc)[:150]}",
                      smtp="没测")
        if write_back:
            _write_last_test(result, revision)
        return False, result
    finally:
        _safe_close(conn)

    smtp_host, smtp_port = _hosts(conf)[2], _hosts(conf)[3]
    if not smtp_host:
        result.update(ok=True, smtp="没配 SMTP 主机，只能收不能发")
        if write_back:
            _write_last_test(result, revision)
        return True, result
    try:
        server = smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=CONNECT_TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        result.update(ok=False, smtp=(f"连不上 {smtp_host}:{smtp_port}"
                                      f"（{type(exc).__name__}：{str(exc)[:120]}）"))
        if write_back:
            _write_last_test(result, revision)
        return False, result
    try:
        server.login(str(conf.user or "").strip(), str(conf.password or "").strip())
        result["smtp"] = f"{smtp_host}:{smtp_port} 登录成功（未发送任何邮件）"
        result["ok"] = True
    except smtplib.SMTPException as exc:
        result.update(ok=False, smtp=(f"{smtp_host} 登录被拒：{str(exc)[:180]}。"
                                      f"授权码通常同一份，两边都不认就是授权码本身不对"))
    except OSError as exc:
        result.update(ok=False, smtp=f"SMTP 连接中断：{type(exc).__name__}: {str(exc)[:120]}")
    finally:
        try:
            server.quit()
        except Exception as exc:  # noqa: BLE001
            log.debug("SMTP 退出没成功（不影响结果）：%s", exc)
    if write_back:
        _write_last_test(result, revision)
    return bool(result.get("ok")), result


def _write_last_test(result: dict[str, Any], revision: str) -> None:
    """把自测结果写回配置，界面下次打开就能看到上次是什么情况。

    >> 只回写 last_test，绝不回写凭据 <<
    ``save_config`` 传进什么就会落盘什么。这里如果顺手把整个配置
    字典塞回去，日志或备份文件里就多一份授权码。
    """
    from .config import save_config

    clean = {k: (str(v)[:200] if isinstance(v, str) else v) for k, v in result.items()}
    clean["connection_revision"] = revision
    if str(getattr(_cfg(), "connection_revision", "")) != revision:
        return
    ok, note = save_config({"mail": {"last_test": clean}})
    if not ok:
        log.warning("自测结果写不进配置：%s", note)


# ---------------------------------------------------------------- 收件

def _exists_count(data: Any) -> int | None:
    """SELECT 回来的那一段是字节，形如 ``b"3"``，代表箱里几封。

    >> 为什么不是 ``len(data[0].split())`` <<
    早先这里数的是「空格分了几段」，而那永远等于 1 ——
    于是界面显示「收件箱共 1 封」，实际里有 3 封。
    IMAP 在这段里给的是**数字本身**，要按数字读。
    读不出来就回 ``None`` 说「能打开但没说几封」，
    不要报一个看着像结论的错数。
    """
    if not data or not data[0]:
        return None
    raw = data[0]
    if isinstance(raw, int):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    hit = re.search(r"\d+", str(raw))
    return int(hit.group()) if hit else None


def _decode(raw: bytes, charset: str = "") -> str:
    """按邮件自己声明的字符集解。

    >> 为什么不能一律 utf-8 <<
    国内邮箱（QQ、163 的老系统）大量正文是 GBK。
    ``decode("utf-8", "replace")`` 不会报错，只会**解成一屏乱码** ——
    然后那串乱码被当成正文读进对话，模型照着「猜」邮件内容。
    静默错下去比失败难查得多，所以先试声明的字符集，
    再退 utf-8、再退 gb18030（GBK 的超集），都不行才用 replace 兜底。
    """
    for enc in [c for c in (str(charset or "").strip(), "utf-8", "gb18030") if c]:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def _parse_envelope(data: bytes) -> dict[str, str]:
    msg = email.message_from_bytes(data, policy=email.policy.default)
    return {
        "from": str(msg.get("From") or "").strip(),
        "to": str(msg.get("To") or "").strip(),
        "subject": str(msg.get("Subject") or "").strip() or "（无主题）",
        "date": str(msg.get("Date") or "").strip(),
    }


def inbox(limit: int = 10, *, unread_only: bool = True,
          folder: str = "INBOX") -> tuple[bool, Any]:
    """列最近的邮件（默认只看未读）。返回 ``(ok, 列表 | 人话原因)``。"""
    conf = _cfg()
    limit = max(1, min(MAX_LIST, int(limit or 10)))
    conn, err = _imap_login(conf)
    if conn is None:
        return False, err
    try:
        typ, _data = conn.select(folder, readonly=True)
        if typ != "OK":
            return False, f"打不开「{folder}」这个文件夹（服务器回 {typ}）。"
        typ, found = conn.uid("SEARCH", None, "UNSEEN" if unread_only else "ALL")
        if typ != "OK":
            return False, "服务器没同意列出邮件（SEARCH 失败），换个文件夹或稍后再试。"
        ids = (found[0] or b"").split()
        take = ids[-limit:][::-1]          # 新的在前
        rows: list[dict[str, Any]] = []
        for uid in take:
            typ, part = conn.uid("FETCH", uid, "(BODY.PEEK[HEADER])")
            raw = b""
            if typ == "OK" and part:
                for item in part:
                    if isinstance(item, tuple) and len(item) > 1:
                        raw = item[1]
                        break
            if not raw:
                # 这一封读不到不能拖垮整页：列出来，并在界面上标「读不到」。
                rows.append({"uid": uid.decode(), "subject": "（这封没读出来）",
                             "from": "", "date": "", "unread": unread_only,
                             "note": "服务器没返回正文头"})
                continue
            env = _parse_envelope(raw)
            env["uid"] = uid.decode()
            env["unread"] = unread_only
            rows.append(env)
        return True, rows
    except Exception as exc:  # noqa: BLE001
        log.warning("读收件箱失败：%s", exc)
        return False, f"读收件箱失败：{type(exc).__name__}: {str(exc)[:150]}"
    finally:
        _safe_close(conn)


def _strip_html(text: str) -> str:
    """没有纯文本版时的兜底。**只做能读**，不做排版还原。"""
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text or "")
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"&lt;", "<", text)
    text = re.sub(r"&gt;", ">", text)
    text = re.sub(r"&quot;", '"', text)
    text = re.sub(r"&#\d+;", " ", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def read_one(uid: str) -> tuple[bool, Any]:
    """读一封。正文截到 :data:`BODY_LIMIT`，并**如实说截了没有**。"""
    uid = str(uid or "").strip()
    if not uid or not uid.isdigit():
        return False, "没给对的邮件编号（uid 要的是收件箱列表里那个数字）。"
    conn, err = _imap_login(_cfg())
    if conn is None:
        return False, err
    try:
        conn.select("INBOX", readonly=True)
        typ, part = conn.uid("FETCH", uid.encode(), "(BODY.PEEK[])")
        raw = b""
        if typ == "OK" and part:
            for item in part:
                if isinstance(item, tuple) and len(item) > 1:
                    raw = item[1]
                    break
        if not raw:
            return False, f"没有找到编号 {uid} 这封邮件（可能已删或编号过期，重新列一次收件箱）。"
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        full, how = _extract_body(msg)
        out = {
            "uid": uid,
            "from": str(msg.get("From") or ""),
            "to": str(msg.get("To") or ""),
            "subject": str(msg.get("Subject") or "（无主题）"),
            "date": str(msg.get("Date") or ""),
            "body": full[:BODY_LIMIT],
            "body_source": how,
            # >> 截断标记要在**截之前**量<<
            # 早先是拿截完的长度和上限比，那永远不大于上限 ——
            # 于是 truncated 永远是 False，界面和模型都以为拿到的是全文。
            "truncated": len(full) > BODY_LIMIT,
            "body_chars": len(full),
        }
        return True, out
    except Exception as exc:  # noqa: BLE001
        log.warning("读单封邮件失败：%s", exc)
        return False, f"读这封邮件失败：{type(exc).__name__}: {str(exc)[:150]}"
    finally:
        _safe_close(conn)


def _extract_body(msg: Any) -> tuple[str, str]:
    """优先 text/plain，退到 text/html 再退到裸 payload。

    返回的是**没截断的全文**（上限 :data:`HARD_BODY_CAP`），
    截断与「截了没有」由调用方一次算清楚 —— 分两处就会像以前那样
    一处截了、另一处拿截完的长度判断有没有截。
    """
    plain, html, worst = "", "", ""
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        payload = part.get_payload(decode=True) or b""
        charset = part.get_content_charset() or "utf-8"
        text = _decode(payload, charset)
        if not text:
            text = str(part.get_payload() or "")
        if ctype == "text/plain" and not plain:
            plain = text
        elif ctype == "text/html" and not html:
            html = text
        elif not worst:
            worst = text
    if plain.strip():
        return plain.strip()[:HARD_BODY_CAP], "text/plain"
    if html.strip():
        return _strip_html(html)[:HARD_BODY_CAP], "text/html（已粗略去标签）"
    return worst.strip()[:HARD_BODY_CAP], "原文（格式不认识）"


# ---------------------------------------------------------------- 草稿与发送

def _draft_path(draft_id: str) -> Path:
    safe = re.sub(r"[^0-9A-Za-z_-]", "", str(draft_id or ""))
    return DRAFT_DIR / f"{safe}.json"


def _load_draft(draft_id: str) -> dict[str, Any] | None:
    path = _draft_path(draft_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError) as exc:
        log.warning("草稿 %s 读不出来：%s", draft_id, exc)
        return None


def _save_draft(draft: dict[str, Any]) -> tuple[bool, str]:
    try:
        DRAFT_DIR.mkdir(parents=True, exist_ok=True)
        tmp = DRAFT_DIR / f".{draft['id']}.tmp"
        tmp.write_text(json.dumps(draft, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(_draft_path(draft["id"]))
    except OSError as exc:
        log.error("草稿写盘失败：%s", exc)
        return False, f"草稿没存下来（{type(exc).__name__}: {str(exc)[:120]}）"
    return True, ""


def list_drafts(status: str = "") -> list[dict[str, Any]]:
    """草稿清单。``status`` 传 pending/approved/sent/rejected 只留那一种。"""
    if not DRAFT_DIR.is_dir():
        return []
    out = []
    for path in sorted(DRAFT_DIR.glob("*.json"), reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("草稿文件 %s 读不了，跳过：%s", path.name, exc)
            continue
        if not isinstance(data, dict):
            continue
        if status and str(data.get("status") or "") != status:
            continue
        out.append(data)
    return out


def new_draft(*, to: Any, subject: str, body: str, cc: Any = None) -> tuple[bool, Any]:
    """建一份草稿，状态永远是 ``pending``（等人确认）。

    >> 这里没有「直接发」的口子 <<
    模型的 ``mail.send`` 只能发已确认的草稿，而确认标志只有界面那条
    HTTP 路径能写。所以「Agent 会不会自己往外发」这个问题，
    答案写在代码结构里，不写在提示词里。
    """
    to_list = _clean_recipients(to)
    if not to_list:
        return False, "没给收件人。要发给谁，写完整邮箱地址。"
    if len(to_list) > MAX_RECIPIENTS:
        return False, (f"收件人 {len(to_list)} 个，超过 {MAX_RECIPIENTS} 个上限 —— "
                       f"这看起来像群发，我不会替你做这个决定。")
    subject = str(subject or "").strip()[:200]
    if not subject:
        return False, "没给主题。空主题的信对方很容易当垃圾。"
    body = str(body or "")
    if not body.strip():
        return False, "正文是空的。要不要先写两句？"
    if len(body) > MAX_BODY:
        return False, f"正文 {len(body)} 字，超过 {MAX_BODY} 字上限，先精简一版。"
    draft = {
        "id": time.strftime("%Y%m%d%H%M%S") + f"_{int(time.time() * 1000) % 1000:03d}",
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "to": to_list,
        "cc": _clean_recipients(cc),
        "subject": subject,
        "body": body,
        "status": "pending",
        "approved_at": "",
        "sent_at": "",
        "note": "",
    }
    ok, err = _save_draft(draft)
    if not ok:
        return False, err
    return True, draft


def _clean_recipients(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = re.split(r"[,;、\s]+", value)
    elif isinstance(value, (list, tuple)):
        items = [str(x) for x in value]
    else:
        items = [str(value)]
    out = []
    for item in items:
        addr = item.strip()
        if addr and "@" in addr and addr not in out:
            out.append(addr)
    return out


def decide(draft_id: str, approve: bool, *, by: str = "界面") -> tuple[bool, Any]:
    """**人**点确认或否决。模型没有通向这个函数的调用路径。"""
    draft = _load_draft(draft_id)
    if draft is None:
        return False, f"找不到编号 {draft_id} 的草稿（可能已发出或已删）。"
    if draft.get("status") == "sent":
        return False, "这封已经发出去了，不能再确认 —— 要重发请新建一份草稿。"
    if draft.get("status") == "rejected":
        return False, "这封已经否决过了。要改就重新起草。"
    draft["status"] = "approved" if approve else "rejected"
    draft["approved_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S") if approve else ""
    draft["note"] = f"{by}{'同意发送' if approve else '否决'}"
    ok, err = _save_draft(draft)
    if not ok:
        return False, err
    return True, draft


def send_draft(draft_id: str) -> tuple[bool, Any]:
    """发一封**已确认**的草稿。没确认就是拒绝，且拒绝理由可执行。"""
    draft = _load_draft(draft_id)
    if draft is None:
        return False, f"找不到编号 {draft_id} 的草稿。先 mail.draft 建一份。"
    status = str(draft.get("status") or "")
    if status == "sent":
        return False, f"这封在 {draft.get('sent_at') or '之前'} 已经发过一次，不重发。"
    if status != "approved":
        return False, (f"这封还没经你确认（当前状态：{status or '未定'}），我不自己发。"
                       f"在「邮箱」那页点「确认发送」之后，再让我发编号 {draft_id}。")
    conf = _cfg()
    smtp_host, smtp_port = _hosts(conf)[2], _hosts(conf)[3]
    if not smtp_host:
        return False, "配置里没有 SMTP 服务器，只能起草不能发。"
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["From"] = str(conf.user or "").strip()
    msg["To"] = ", ".join(draft["to"])
    if draft.get("cc"):
        msg["Cc"] = ", ".join(draft["cc"])
    msg["Subject"] = draft["subject"]
    msg.set_content(draft["body"], charset="utf-8")
    recipients = list(draft["to"]) + list(draft.get("cc") or [])
    try:
        server = smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=CONNECT_TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        return False, (f"连不上 {smtp_host}:{smtp_port}（{type(exc).__name__}："
                       f"{str(exc)[:120]}）。信没发出去，草稿还是「已确认」，可以再试。")
    try:
        server.login(str(conf.user or "").strip(), str(conf.password or "").strip())
        server.send_message(msg, from_addr=str(conf.user or "").strip(),
                            to_addrs=recipients)
    except smtplib.SMTPException as exc:
        log.error("发信被服务器拒绝：%s", type(exc).__name__)
        return False, (f"服务器拒收（{type(exc).__name__}: {str(exc)[:180]}）。"
                       f"信没发出去，草稿还是「已确认」，改完可以再试。")
    except OSError as exc:
        return False, f"发送中连接断了：{type(exc).__name__}: {str(exc)[:120]}。草稿仍是「已确认」。"
    finally:
        try:
            server.quit()
        except Exception as exc:  # noqa: BLE001
            log.debug("SMTP 退出没成功：%s", exc)
    draft["status"] = "sent"
    draft["sent_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ok, err = _save_draft(draft)
    if not ok:
        # 信已经出去了，状态没落盘 —— 必须说，否则用户会再点一次而重复发。
        log.error("信已发出但状态没写回：%s", err)
        return True, (f"发出去了（{', '.join(draft['to'])}），"
                      f"但草稿状态没存上：{err}。别再点一次，会重发。")
    _log_send(draft)
    return True, draft


def _log_send(draft: dict[str, Any]) -> None:
    """发送留痕。**这一行里不许出现任何凭据。**"""
    try:
        SEND_LOG.parent.mkdir(parents=True, exist_ok=True)
        line = (f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\t{draft['id']}\t"
                f"{'/'.join(draft['to'])}\t{draft['subject']}\n")
        with SEND_LOG.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError as exc:
        log.warning("发送记录写不进去（信已发出）：%s", exc)


__all__ = [
    "PROVIDERS", "provider_options", "ready", "missing", "summary", "test",
    "inbox", "read_one", "new_draft", "list_drafts", "decide", "send_draft",
    "DRAFT_DIR", "SEND_LOG", "BODY_LIMIT", "MAX_RECIPIENTS",
]
