# -*- coding: utf-8 -*-
"""邮箱自测 —— **全程离线**：IMAP/SMTP 都换成假对象，一个包都不发出去。

为什么值得单独写一份
--------------------
用户的话（2026-11-22）：「它的所有能连接的软件都连接不了，只是空壳。」
空壳最难查的地方是**它不报错**：界面上有按钮、提示词里有工具、
模型照着调，才拿到一句「没有名为 xxx 的工具」。
所以这份自测断言的不是「函数返回什么」，而是**几条例规矩**：

  1. 没配齐时，这个能力**根本不出现**（不给模型一个点了必失败的按钮）
  2. 授权码**不回显、不落盘、不进日志、不进错误文案**
  3. 发送必须人点头 —— 而且要点两次：一次确认、一次发送
  4. 报错误要说得出**下一步做什么**（「填了 QQ 密码而不是授权码」）
  5. 「清单里报的名」和「派发得到的名」是**同一批**（空壳那一类的回归）

跑法：.venv/Scripts/python.exe 脚本/邮箱自测.py
"""
from __future__ import annotations

import asyncio
import smtplib
import sys
import tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wda import mail  # noqa: E402
from wda.plugins.mailbox import MailPlugin  # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("PASS " if ok else "FAIL ") + name + (f"　{detail}" if detail and not ok else ""))


#: 假授权码。长得像真的（16 位小写字母），**每次断言凭据不外泄时拿它比对**。
SECRET = "aqwxskdebgtpmxce"
ACCOUNT = "xiaoban@qq.com"


# ---------------------------------------------------------------- 假服务器
class ImapError(Exception):
    """顶替 ``imaplib.IMAP4.error``。"""


MSGS: dict[bytes, bytes] = {}
RECORDS: dict[str, list] = {"imap_ctor": [], "imap_login": [],
                            "smtp_ctor": [], "smtp_login": [], "sent": []}
BAD = {"login": False, "net": False, "smtp_login": False}


def _build(subject: str, body: str, *, date: str, frm: str) -> bytes:
    from email.message import EmailMessage

    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Date"] = frm, ACCOUNT, subject, date
    m.set_content(body)
    return m.as_bytes()


MSGS[b"11"] = _build("会议纪要与下周安排", "第一版：把三个板块的进度对齐。",
                     date="Sat, 21 Nov 2026 09:00:00 +0800",
                     frm="老板 <boss@example.com>")
MSGS[b"12"] = _build("报价单确认", "请确认附件里的报价。",
                     date="Sun, 22 Nov 2026 10:30:00 +0800",
                     frm="客户 <client@example.com>")
MSGS[b"13"] = _build("超长公告", "这条很长。" * 1200,
                     date="Mon, 23 Nov 2026 08:00:00 +0800",
                     frm="系统 <no-reply@example.com>")


class FakeIMAP:
    def __init__(self, host, port, timeout=None):
        RECORDS["imap_ctor"].append((host, port, timeout))
        if BAD["net"]:
            raise ConnectionRefusedError(f"{host}:{port} 连接被拒绝")

    def login(self, user, password):
        RECORDS["imap_login"].append((user, password))
        if BAD["login"] or password != SECRET:
            raise ImapError("b'LOGIN' Failed: Invalid credentials")

    def select(self, folder="INBOX", readonly=False):
        return "OK", [str(len(MSGS)).encode()]

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            # 服务器回的是一串字节编号，按数字排（bytes 排会 11 < 12 < 2 这种乱序）
            return "OK", [b" ".join(sorted(MSGS, key=lambda x: int(x.decode())))]
        if cmd == "FETCH":
            uid = args[0] if isinstance(args[0], bytes) else str(args[0]).encode()
            raw = MSGS.get(uid)
            if raw is None:
                return "OK", []
            return "OK", [(uid + b" (BODY[HEADER] {%d}" % len(raw), raw)]
        return "NO", [b""]

    def logout(self):
        return "BYE", [b"ok"]


class FakeIMAPModule:
    """顶替 ``imaplib`` 这个模块对象。"""

    IMAP4_SSL = FakeIMAP

    class IMAP4:
        error = ImapError


class FakeSMTP:
    def __init__(self, host, port=None, timeout=None):
        RECORDS["smtp_ctor"].append((host, port, timeout))
        if BAD["net"]:
            raise ConnectionRefusedError(f"{host}:{port} 连接被拒绝")

    def login(self, user, password):
        RECORDS["smtp_login"].append((user, password))
        if BAD["smtp_login"] or password != SECRET:
            raise smtplib.SMTPException("535 b'LOGIN' failed: Invalid credentials")

    def send_message(self, msg, from_addr=None, to_addrs=None):
        RECORDS["sent"].append({"to": list(to_addrs or []),
                                "subject": str(msg["subject"]),
                                "body": msg.get_body(("plain",)).get_content()})
        return {}

    def quit(self):
        pass


class FakeSMTPModule:
    SMTP_SSL = FakeSMTP
    # 用真的异常基类：mail.py 里 `except smtplib.SMTPException` 才接得住
    SMTPException = smtplib.SMTPException


def conf(**over):
    """一份假配置。默认**配齐**。"""
    from types import SimpleNamespace

    base = dict(enabled=True, provider="qq", user=ACCOUNT, password=SECRET,
                imap_host="", imap_port=0, smtp_host="", smtp_port=0,
                last_test={})
    base.update(over)
    return SimpleNamespace(**base)


# ---------------------------------------------------------------- 环境隔离
TMP = Path(tempfile.mkdtemp(prefix="wda_mail_selftest_"))
_real = {"_cfg": mail._cfg, "imaplib": mail.imaplib, "smtplib": mail.smtplib,
         "DRAFT_DIR": mail.DRAFT_DIR, "SEND_LOG": mail.SEND_LOG}
mail.imaplib = FakeIMAPModule
mail.smtplib = FakeSMTPModule
mail.DRAFT_DIR = TMP / "草稿"
mail.SEND_LOG = TMP / "发送记录.log"


def main() -> int:
    plugin = MailPlugin()

    # =================================================================
    print("---- 1. 没配齐时，能力不出现（不给模型一个必失败的按钮）----")
    mail._cfg = lambda: conf(password="")
    check("缺授权码 → ready() 假", not mail.ready())
    check("缺什么说得出（授权码）", "授权码" in mail.missing(), mail.missing())
    check("插件一个工具都不报", plugin.tools() == [], plugin.tools())
    ok, why = asyncio.run(plugin.call("mail.inbox", {}))
    check("硬调也只拿到一句人话", not ok and "缺" in why, why)
    check("这句人话不含授权码", SECRET not in str(why), why)

    mail._cfg = lambda: conf(password="", user="")
    check("账号和授权码都缺时两条都点到",
          "邮箱账号" in mail.missing() and "授权码" in mail.missing(), mail.missing())

    # =================================================================
    print("\n---- 2. 配齐了：报名，且不回显凭据 ----")
    mail._cfg = lambda: conf()
    check("配齐 → ready() 真", mail.ready())
    names = [t["name"] for t in plugin.tools()]
    check("五个邮箱工具都报了名",
          names == ["mail.status", "mail.inbox", "mail.read",
                    "mail.draft", "mail.send"], names)
    check("每个工具都带参数规格（否则模型不知道怎么填）",
          all(isinstance(t.get("props"), dict) for t in plugin.tools()))
    s = mail.summary()
    check("summary 不含授权码", SECRET not in str(s), str(s)[:120])
    check("summary 只说有没有", s.get("has_password") is True)
    check("账号打码", s.get("user_masked") == "xi***@qq.com", s.get("user_masked"))
    check("界面上写明「发件要确认」", s.get("send_needs_confirm") is True)
    check("默认按 QQ 邮箱的 SSL 端口",
          (s["imap_host"], s["imap_port"], s["smtp_host"], s["smtp_port"])
          == ("imap.qq.com", 993, "smtp.qq.com", 465), s)

    # =================================================================
    print("\n---- 3. 连接自测：连上、报信、不发一封测试信 ----")
    RECORDS["sent"].clear()
    ok, res = mail.test(write_back=False)
    check("自测通过", ok, res)
    check("IMAP 报了封数", "收件箱共 3 封" in res["imap"], res["imap"])
    check("SMTP 那句写明没发信", "未发送" in res["smtp"], res["smtp"])
    check("连的是预设主机和 SSL 端口",
          RECORDS["imap_ctor"][-1][:2] == ("imap.qq.com", 993)
          and RECORDS["smtp_ctor"][-1][:2] == ("smtp.qq.com", 465),
          (RECORDS["imap_ctor"], RECORDS["smtp_ctor"]))
    check("一封都没发出去", not RECORDS["sent"], RECORDS["sent"])

    # =================================================================
    print("\n---- 4. 报错要说得出下一步（不是「登录失败」四个字）----")
    BAD["login"] = True
    ok, res = mail.test(write_back=False)
    check("登录被拒时自测失败", not ok, res)
    check("错误里点了「授权码不是密码」这个坑", "授权码" in res["imap"], res["imap"])
    check("错误里带服务器原话", "LOGIN" in res["imap"], res["imap"])
    check("错误文案不含授权码本身", SECRET not in str(res), str(res))
    BAD["login"] = False

    BAD["net"] = True
    ok, res = mail.test(write_back=False)
    check("连不上时说「连不上」，不谎称登录失败",
          not ok and "连不上" in res["imap"], res)
    check("连不上时也点名 SMTP 没测", "没测" in str(res.get("smtp")), res)
    BAD["net"] = False

    # =================================================================
    print("\n---- 5. 收信：新的在前、中文主题解得开、超长如实说 ----")
    ok, rows = mail.inbox(3)
    check("列收件箱成功", ok, rows)
    check("三封", len(rows) == 3, len(rows))
    check("新的在前", [r["uid"] for r in rows] == ["13", "12", "11"],
          [r["uid"] for r in rows])
    check("中文主题解出来了", rows[1]["subject"] == "报价单确认", rows[1])
    ok, one = mail.read_one("12")
    check("读单封成功", ok, one)
    check("正文字段是纯文本", one["body"].startswith("请确认附件里的报价"), one)
    check("没截断时如实说没截断", one["truncated"] is False, one.get("truncated"))
    ok, long_one = mail.read_one("13")
    check("超长正文被截到上限", long_one["truncated"] is True
          and len(long_one["body"]) <= mail.BODY_LIMIT, len(long_one["body"]))
    check("截了就用字段标出来（不是靠字数猜）",
          "truncated" in long_one and "body_source" in long_one)
    ok, why = mail.read_one("9999")
    check("编号过期时说的是重列一次", not ok and "重新列" in str(why), why)
    ok, why = mail.read_one("abc")
    check("编号不是数字时不发给服务器", not ok and "编号" in str(why), why)

    # =================================================================
    print("\n---- 6. 发送闸门：模型起草、人点头、才发得出去 ----")
    RECORDS["sent"].clear()
    ok, d = mail.new_draft(to="client@example.com", subject="回复报价",
                           body="好的，按这个价。")
    check("草稿建起来了", ok, d)
    draft_id = d["id"]
    check("草稿状态是 pending（不是 approved）", d["status"] == "pending", d)

    ok, why = asyncio.run(plugin.call("mail.send", {"draft_id": draft_id}))
    check("没确认 → 模型发的这条路走不通", not ok, why)
    check("拒绝理由给的是「去点确认」这个动作", "确认" in str(why), why)
    check("被拒时一封都没发", not RECORDS["sent"], RECORDS["sent"])

    ok, why = plugin_call(plugin, "mail.draft", {"to": "x@example.com",
                                                 "subject": "", "body": "hi"})
    check("空主题被挡（对方容易当垃圾）", not ok and "主题" in str(why), why)

    ok, why = mail.new_draft(to="a@x.com,b@x.com,c@x.com,d@x.com,e@x.com,"
                               "f@x.com,g@x.com,h@x.com,i@x.com",
                               subject="群发", body="大家好")
    check("9 个收件人被挡（不做顺手群发）", not ok and "群发" in str(why), why)
    ok, why = mail.new_draft(to="不是地址", subject="x", body="y")
    check("地址里没有 @ 就不算收件人", not ok and "收件人" in str(why), why)

    ok, res = mail.decide(draft_id, True)
    check("人点确认之后状态才是 approved", ok and res["status"] == "approved", res)
    ok, res = mail.send_draft(draft_id)
    check("确认过就发得出去", ok, res)
    check("真的只发了一封", len(RECORDS["sent"]) == 1, RECORDS["sent"])
    check("发给的是草稿里那个收件人",
          RECORDS["sent"][0]["to"] == ["client@example.com"], RECORDS["sent"])
    ok, res2 = mail.send_draft(draft_id)
    check("同一份草稿不重发", not ok and "不重发" in str(res2), res2)
    check("第二次调用没有再发一封", len(RECORDS["sent"]) == 1, RECORDS["sent"])

    ok, why = mail.decide(draft_id, True)
    check("已发出的草稿不能再确认", not ok, why)
    ok, res = asyncio.run(plugin.call("mail.send", {"draft_id": "不存在"}))
    check("发一个不存在的编号说的是人话", not ok and "找不到" in str(res), res)

    ok, d2 = mail.new_draft(to=["a@x.com", "b@x.com"], subject="两份",
                            body="顺便抄送", cc="boss@example.com")
    check("收件人也能给列表", ok and d2["to"] == ["a@x.com", "b@x.com"], d2)
    mail.decide(d2["id"], False)
    ok, why = mail.send_draft(d2["id"])
    check("被否决的草稿发不出去", not ok and "确认" in str(why), why)

    # =================================================================
    print("\n---- 7. 凭据不落盘（草稿文件、发送记录、状态返回）----")
    files = list((TMP / "草稿").glob("*.json"))
    check("草稿文件确实写了", files, files)
    leaked = [f.name for f in files if SECRET in f.read_text(encoding="utf-8")]
    check("草稿里没有授权码", not leaked, leaked)
    if mail.SEND_LOG.is_file():
        text = mail.SEND_LOG.read_text(encoding="utf-8")
        check("发送记录里没有授权码", SECRET not in text, text[:120])
        check("发送记录留了收件人和主题", "client@example.com" in text, text[:120])
        check("发送记录不含正文（正文里有报价）", "按这个价" not in text, text[:120])

    ok, status_text = plugin_call(plugin, "mail.status", {})
    check("mail.status 能用", ok, status_text)
    check("mail.status 不回显授权码", SECRET not in str(status_text), status_text[:160])
    check("mail.status 说清了「我不会自己发」", "界面上点" in str(status_text), status_text)

    # =================================================================
    print("\n---- 8. 空壳回归：报的名 == 派发得到的名 ----")
    from wda import kernel as K
    from wda import toolkit as T

    class StubKernel:
        def __init__(self, domains):
            self.domains = domains

        def all(self, slot):
            return list(self.domains) if slot == "tool" else []

        def get(self, slot):
            return None

    class ShellDomain:
        """报了工具但没有 call —— 就是用户撞到的那种空壳。"""

        name = "空壳域"

        def tools(self):
            return [{"name": "shell.only", "label": "只有名字", "desc": "没有实现"}]

    class GoodDomain:
        name = "好域"

        def __init__(self):
            self.calls = []

        def tools(self):
            return [{"name": "demo.draw", "label": "画一个",
                     "desc": "测试用的插件工具",
                     "props": {"what": {"type": "string"}}, "required": ["what"]}]

        async def call(self, name, args):
            self.calls.append((name, args))
            return True, f"画了 {args.get('what')}"

    class ClashDomain:
        name = "撞名域"

        def tools(self):
            # >> 撞的必须是一个**真的内建名**<<
            # 这里以前写 `fs.list`（动作名的拼法），而内建工具清单里
            # 那个叫 `list_dir` —— 于是它谁也没撞上，只是多一个普通插件工具，
            # 这条断言就成了永远为真的空断言。
            # **断言前先确认反例真的能失败**，否则测的是空气。
            return [{"name": "list_dir", "label": "撞内建的名字", "desc": "该被忽略"}]

        async def call(self, name, args):
            return True, "不该走到这里"

    good, real_get = GoodDomain(), K.get_kernel
    K.get_kernel = lambda: StubKernel([ShellDomain(), good, ClashDomain(), plugin])
    try:
        idx = T._plugin_tool_index()
        check("有 call 的域，工具进派发索引", "demo.draw" in idx, sorted(idx))
        check("报名没实现的域，整个不进清单（不给必失败的按钮）",
              "shell.only" not in idx)
        check("与内建撞名的插件工具被忽略（不留两份真相）",
              "list_dir" not in idx, sorted(idx))
        check("邮箱那五个工具也进了派发索引（清单=能调，不是空壳）",
              all(n in idx for n in [t["name"] for t in plugin.tools()]),
              sorted(idx))
        _plugin, _entry = idx["demo.draw"]
        spec = _entry["function"]
        check("参数规格来自插件自己声明的 props",
              "what" in spec["parameters"]["properties"]
              and spec["parameters"]["required"] == ["what"], spec)
        schema_names = {((s.get("function", s) or {}).get("name"))
                        for s in T.local_schemas()}
        check("清单里报的名都在 local_schemas 里",
              set(idx) <= schema_names, sorted(set(idx) - schema_names))
        ok, out = asyncio.run(T._exec_local("demo.draw", {"what": "圆"}))
        check("派发层真的调到了插件（不是「没有名为」）",
              ok and out == "画了 圆" and good.calls, (ok, out))
        ok, out = asyncio.run(T._exec_local("shell.only", {}))
        check("空壳工具走到派发层时说的是「没这个工具」",
              not ok and "没有名为" in str(out), (ok, out))
        gate = (ROOT / "wda" / "toolkit.py").read_text(encoding="utf-8")
        import re

        m = re.search(r"elif name in \(\{[^}]*\}[^:]*\):", gate, re.S)
        check("派发闸门里含聊天室那批工具",
              bool(m) and "_forum_tools()" in m.group(0),
              m.group(0)[:200] if m else "闸门表达式没找到")
        check("派发闸门里含工具域插件那批工具",
              bool(m) and "_plugin_tool_index()" in m.group(0),
              m.group(0)[:200] if m else "")
    finally:
        K.get_kernel = real_get

    # =================================================================
    print("\n---- 9. 只读边界把外发那两件事挡掉 ----")
    from wda.plugins.sandbox import ReadOnlyPlugin

    ro = ReadOnlyPlugin()
    for n in ("mail.draft", "mail.send", "image.generate"):
        check(f"只读模式不给 {n}", not ro.allows(n))
    for n in ("mail.inbox", "mail.read", "fs.read"):
        check(f"只读模式仍可查 {n}", ro.allows(n))

    print("\n" + "=" * 60)
    print(f"结果：{len(PASS)}/{len(PASS) + len(FAIL)} 通过")
    if FAIL:
        print("失败项：")
        for f in FAIL:
            print("  -", f)
    print(f"（草稿与记录写在临时目录 {TMP}，不碰 数据/）")
    print("=" * 60)
    return 1 if FAIL else 0


def plugin_call(plugin, name, args):
    """同步版：自测里到处要用，包一层少写 asyncio.run。"""
    return asyncio.run(plugin.call(name, args))


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        for k, v in _real.items():
            setattr(mail, k, v)
        import shutil

        shutil.rmtree(TMP, ignore_errors=True)
