"""邮箱插件 —— 把 :mod:`wda.mail` 那套标准库客户端接到模型的工具调用上。

为什么单独一个插件而不是 MCP
----------------------------
MCP 那一排预置全是 npm 包，没 Node 的机器上一条都装不上
（用户：「它的所有能连接的软件都连接不了，只是空壳」）。
连邮箱不需要 Node：``imaplib`` + ``smtplib`` 是 Python 自带的。
所以这一条**装上AgentTeam就能用**，只差一个授权码。

发件那条死规矩
--------------
用户 2026-11-22 定的：「每次都要确认」。落地方式是**结构性的**：

    模型能调   mail.draft（起草）、mail.send（发一份**已确认**的草稿）
    模型不能调 确认本身 —— 写 ``approved`` 标志位的那条路径只有界面有

所以这里不存在「模型说服模型自己点头」的口子：
:func:`wda.mail.decide` 在本模块里**没有被引用**，
它只被 ``/api/mail/decide`` 调用，而那条 HTTP 路径只有人来点。
比写在提示词里的「你要先问用户」硬得多 —— 提示词是建议，这个是结构。

没配授权码时 ``tools()`` 返回空
------------------------------
能力不告诉模型 = 不存在；**告诉模型一个调不通的能力 = 更糟**。
所以未连接状态下这五个工具根本不出现在清单里，
界面上则另外写明缺什么（``missing()``）。
"""

from __future__ import annotations

from typing import Any

from ..kernel import Plugin
from ..logging_setup import get_logger

log = get_logger("plugin.mail")


class MailPlugin(Plugin):
    """收发邮件。读随时可以，**发必须有人点头**。"""

    slot = "tool"
    name = "邮箱"
    version = "1.0.0"
    description = "读本机邮箱、起草邮件；发送必须由人在界面上确认"

    # ------------------------------------------------------------ 清单

    def ready(self) -> bool:
        try:
            from .. import mail

            return mail.ready()
        except Exception as exc:  # noqa: BLE001
            # 连「能不能用」都问不出来时，按不能用处理，但要留痕：
            # 不留痕的表现是邮箱工具莫名消失，谁也说不清为什么。
            log.warning("邮箱状态探测失败，按未连接处理：%s", exc)
            return False

    def tools(self) -> list[dict[str, Any]]:
        if not self.ready():
            return []
        return [
            {
                "name": "mail.status", "label": "看邮箱状态",
                "desc": "连的是哪家、上次自测什么结果、有没有待确认的草稿。"
                        "不会返回授权码",
                "props": {},
                "required": [],
            },
            {
                "name": "mail.inbox", "label": "列最近邮件",
                "desc": "列收件箱里最近的邮件（默认只看未读）。"
                        "邮件正文会被带进对话，也就是会发给模型服务商 —— "
                        "涉及隐私时先提醒用户",
                "props": {
                    "limit": {"type": "integer", "description": "列几封，默认 10，最多 30"},
                    "unread_only": {"type": "boolean",
                                    "description": "只看未读，默认 true"},
                },
                "required": [],
            },
            {
                "name": "mail.read", "label": "读一封邮件",
                "desc": "按编号读一封的正文（超过约 4000 字会截断并说明）",
                "props": {"uid": {"type": "string",
                                  "description": "mail.inbox 返回的那个编号"}},
                "required": ["uid"],
            },
            {
                "name": "mail.draft", "label": "起草邮件",
                "desc": "写一封邮件存成草稿，**不会发出去**。"
                        "建完要把编号告诉用户，让 TA 在界面上确认",
                "props": {
                    "to": {"type": "string",
                           "description": "收件人地址，多个用逗号分开（最多 8 个）"},
                    "subject": {"type": "string", "description": "主题"},
                    "body": {"type": "string", "description": "正文"},
                    "cc": {"type": "string", "description": "抄送，可选"},
                },
                "required": ["to", "subject", "body"],
            },
            {
                "name": "mail.send", "label": "发送已确认的草稿",
                "desc": "发送一份**用户已在界面上点过确认**的草稿。"
                        "未确认的草稿会被拒绝，这时把编号还给用户，别重试",
                "props": {"draft_id": {"type": "string",
                                       "description": "草稿编号"}},
                "required": ["draft_id"],
            },
        ]

    # ------------------------------------------------------------ 调用

    async def call(self, name: str, args: dict[str, Any]) -> tuple[bool, str]:
        if not self.ready():
            try:
                from .. import mail

                lack = mail.missing()
            except Exception as exc:  # noqa: BLE001
                lack = f"（读状态时出错：{type(exc).__name__}）"
            return False, ("邮箱还没连上。"
                           + (f"缺：{lack}。" if lack else "先在界面上填账号和授权码。")
                           + "在侧栏「MCP 接入」那页的「不用装 Node 的连接」里填，"
                             "填完点连接自测，过了这五个工具才会出现。")
        if name == "mail.status":
            return await self._status()
        if name == "mail.inbox":
            return await self._inbox(args)
        if name == "mail.read":
            return await self._read(args)
        if name == "mail.draft":
            return await self._draft(args)
        if name == "mail.send":
            return await self._send(args)
        return False, f"没有名为 {name} 的邮箱工具。"

    # ------------------------------------------------------------ 各工具

    async def _status(self) -> tuple[bool, str]:
        from .. import mail

        import asyncio

        data = await asyncio.to_thread(mail.summary)
        pending = data.get("drafts") or []
        last = data.get("last_test") or {}
        lines = [
            f"邮箱：{data.get('provider_label', '')}（{data.get('user_masked', '')}）",
            f"IMAP {data.get('imap_host')}:{data.get('imap_port')}，"
            f"SMTP {data.get('smtp_host')}:{data.get('smtp_port')}",
            "上次自测：" + (f"{last.get('at')} — {last.get('imap')} / {last.get('smtp')}"
                          if last else "还没测过"),
            f"待你确认的草稿：{len(pending)} 份"
            + (f"（编号 {'、'.join(str(x) for x in pending[:5])}）" if pending else ""),
            "发件规矩：每一份草稿都要你在界面上点「确认发送」，我不会自己发。",
        ]
        return True, "\n".join(lines)

    async def _inbox(self, args: dict[str, Any]) -> tuple[bool, str]:
        import asyncio

        from .. import mail

        limit = args.get("limit") or 10
        unread = args.get("unread_only")
        unread_only = True if unread is None else bool(unread)
        ok, data = await asyncio.to_thread(mail.inbox, limit,
                                          unread_only=unread_only)
        if not ok:
            return False, str(data)
        if not data:
            return True, ("未读邮件是空的。" if unread_only else "收件箱里没有邮件。")
        lines = [f"{'未读' if unread_only else '最近'} {len(data)} 封："]
        for row in data:
            lines.append(
                f"- 编号 {row.get('uid')}｜{row.get('date') or '日期未知'}｜"
                f"{row.get('from') or '发件人未知'}｜{(row.get('subject') or '')[:60]}"
                + (f"｜{row.get('note')}" if row.get("note") else ""))
        lines.append("要看正文说一声，我按编号读。正文会比较长，占上下文。")
        return True, "\n".join(lines)

    async def _read(self, args: dict[str, Any]) -> tuple[bool, str]:
        import asyncio

        from .. import mail

        ok, data = await asyncio.to_thread(mail.read_one, str(args.get("uid") or ""))
        if not ok:
            return False, str(data)
        # >> 「截了」要带上下字数<<
        # 只说「已截断」，模型不知道后面还有多少，就会含糊地讲「大概这么长」。
        tail = (f"（正文过长，已截断：全文约 {data.get('body_chars', '?')} 字，"
                f"这里给前 {mail.BODY_LIMIT} 字）" if data.get("truncated") else "")
        return True, (
            f"主题：{data['subject']}\n发件人：{data['from']}\n"
            f"时间：{data['date']}\n收件人：{data['to']}\n"
            f"正文取自：{data.get('body_source', '')}{tail}\n\n{data['body']}")

    async def _draft(self, args: dict[str, Any]) -> tuple[bool, str]:
        import asyncio

        from .. import mail

        ok, data = await asyncio.to_thread(
            mail.new_draft,
            to=args.get("to"), subject=str(args.get("subject") or ""),
            body=str(args.get("body") or ""), cc=args.get("cc"))
        if not ok:
            return False, str(data)
        return True, (
            f"草稿建好了，编号 {data['id']}，状态：等你确认（还没发出去）。\n"
            f"发给：{'、'.join(data['to'])}\n主题：{data['subject']}\n"
            "请用户在侧栏「MCP 接入」那页的「不用装 Node 的连接」里点「确认发送」；"
            "TA 点完之后再让我用这个编号发。")

    async def _send(self, args: dict[str, Any]) -> tuple[bool, str]:
        import asyncio

        from .. import mail

        draft_id = str(args.get("draft_id") or "").strip()
        if not draft_id:
            return False, "没给草稿编号（draft_id）。先 mail.draft 建一份。"
        ok, data = await asyncio.to_thread(mail.send_draft, draft_id)
        if not ok:
            return False, str(data)
        if isinstance(data, dict):
            return True, (f"已发送给 {'、'.join(data['to'])}"
                          f"（{data['sent_at']}）。记录写进 数据/邮箱/发送记录.log。")
        return True, str(data)


__all__ = ["MailPlugin"]
