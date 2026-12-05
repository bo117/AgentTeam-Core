#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""聊天室自测：一屋子人讨论，票数由程序算，没多数就不叫「达成共识」。

用户原话：**「它应该像 Grok BOT 一样有一个聊天室功能，就是说开启这个功能之后，
你可以同时布置多个大模型，或者是让你的六个员工……自己讨论，然后投票给出解决方案」**

## 这个文件钉住的六件事

1. **共识是算出来的，不是模型说的**。``ok=True`` 只允许出现在 ``status == "decided"``，
   而 decided 要求「最高分严格大于第二名」、有 ≥2 张有效票、且有 ≥2 份可比较方案。
   平局、白卷、坏票、只有一个候选 —— 全都要原样回话，不许报成通过。
2. **讨论不许变成提权通道**。房间里的发言人权限为零（只读写这段对话），
   所以 ``desktop`` / ``command`` 岗位拿不到 ``forum.*``，``coding`` / ``office`` / ``skills`` 拿得到；
   结论要落地仍然回 ``domain.dispatch``。这条是结构性的，不靠提示词自觉。
3. **匿名是真的匿名**。互评和投票的提示里只出现【A】【B】，不出现任何发言人名字 ——
   所以这里把构造出来的提示词整段抓下来搜字符串，而不是只信「应该没有」。
   假发言人自己也必须守这条：它交的作答只带编号，不带名字，
   否则这个测试会自己把匿名打破，然后测出一个假的「匿名通过」。
4. **多模型不许骗人**。指定别家供应商却没拿到 Key 时必须在人身上留下 ``note``，
   汇报里要出现「别把它报成几家大模型各自独立同意」。
   Key 也**绝不落盘**：房间记录写进 数据/聊天室/，带 Key 等于把它交给备份和同步盘。
5. **不许把对话卡死**。单间房有墙钟预算，超了就带已有材料停下并写明没跑完；
   预算见底时一位发言人都问不出去 —— 钱和等待都省在真正花掉之前。
   后台任务整个崩掉时也要落成 ``failed`` 并带上原因：留在 ``running`` 的房间，
   在用户眼里就是又一次「卡死」，而原因只在日志里等于没有原因。
6. **界面和接口说的是同一套话**。四条 ``/api/forum*`` 路径在路由注册表和
   index.html 里必须一一对上。这种跨文件对齐只有查源码才测得到。

跑法： .venv/Scripts/python.exe 脚本/聊天室自测.py

>> 为什么全用假发言人 <<
一是**不能连模型**：真跑一次讨论是几十次调用、几分钟墙钟，而「多数 / 平局」
用真模型测就是测运气 —— 它今天给你全过，你照样看不出计票规则有没有生效。
二是**要能稳定造出平局、坏票、白卷、超时**这些真实里很难复现的情形，
而恰恰是这几种情形最容易把「没成」报成「成了」。
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# 不标记的话 import 链会去拉 MCP 子进程，测计票先把自己卡在那儿
os.environ.setdefault("WDA_SELFTEST", "1")

import wda.device_skills as DS  # noqa: E402
import wda.preamble as P  # noqa: E402
import wda.toolkit as T  # noqa: E402
import wda.plugins.forum as F  # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"{'PASS' if ok else 'FAIL'} {name}"
          + (f"\n     {detail}" if detail and not ok else ""))


def read_src(*parts):
    return (ROOT.joinpath(*parts)).read_text(encoding="utf-8")


# 房间记录一律写进临时目录：自测不许往用户的 数据/聊天室/ 里堆文件。
# 先把真实目录的清单记下来，收尾时比对 —— 「重定向了」不等于「没写脏东西」。
_REAL_ROOM_DIR = F.ROOM_DIR
_BEFORE = set(os.listdir(_REAL_ROOM_DIR)) if _REAL_ROOM_DIR.exists() else set()
TMP = Path(tempfile.mkdtemp(prefix="wda-forum-"))
F.ROOM_DIR = TMP

from unittest.mock import patch

LONG_A = "先按周拆三段：第一段收数据，第二段做对比，第三段写结论。风险是数据不齐，验证办法是先跑一天的样例。"
LONG_B = "只做一页纸：三行结论加一张对比表，细节放附录。风险是老板追问过程，验证办法是先演练一遍问答。"
TOPIC = "这份季度汇报怎么写才能让老板当场拍板"
PEOPLE = [{"who": "甲"}, {"who": "乙"}]


class FakeRoom:
    """写好的投票表。每段各记一次调用，方便查「有没有真的去问、问了什么」。

    ``ballots`` 按**发言人显示名**索引（测试里是 甲/乙）：一张表用一轮，
    多几张就是多轮 —— 重投那一轮拿第二张。
    """

    def __init__(self, ballots=None, answers=None, fail=(), blank=()):
        self.ballots = ballots if isinstance(ballots, list) else [ballots or {}]
        self.answers = answers or {}
        self.fail = set(fail)
        self.blank = set(blank)
        self.calls = []            # (phase, label)
        self.prompts = []          # (phase, label, 文本)

    async def __call__(self, speaker, messages, *, phase):
        label = speaker.label
        self.calls.append((phase, label))
        self.prompts.append((phase, label,
                             "\n".join(str(m.get("content") or "") for m in messages)))
        if label in self.fail:
            raise RuntimeError("端点没有响应")
        if phase == "answer":
            if label in self.blank:
                return "（略）"          # 短于候选门槛，进不了投票
            return self.answers.get(label, f"{LONG_A}（编号 {speaker.key} 的写法）")
        if phase == "review":
            return "最可行的是【A】；【B】的第三步要补验收标准。"
        idx = len([1 for p, _ in self.calls if p == "vote"])
        table = self.ballots[min(idx, len(self.ballots)) - 1]
        value = table.get(label)
        if value is None:
            value = {"choose": "A", "second": "B", "veto": "", "why": "就它"}
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)

    def phases(self):
        return [p for p, _ in self.calls]

    def count(self, phase):
        return self.phases().count(phase)

    def text_of(self, phase):
        return [t for p, _l, t in self.prompts if p == phase]


class HangRoom:
    """装成「端点根本不响」的那台。要照常记调用次数，不然测不出「一个不响拖不垮别人」。"""

    def __init__(self, seconds=30.0):
        self.calls = []
        self.seconds = seconds

    async def __call__(self, speaker, messages, *, phase):
        self.calls.append((phase, speaker.label))
        await asyncio.sleep(self.seconds)
        return "（永远不会这么早回来）"


def run(coro):
    return asyncio.run(coro)


def plugin_with(budget=None, timeout=None, rounds=None, max_speakers=None,
                ballots=None, answers=None, fail=(), blank=()):
    """建插件 + 装假发言人。构造参数和被测的 ForumPlugin 一一对应，
    剩下的喂给 FakeRoom —— 混在一起传会报 TypeError，那种错看起来像被测代码坏了。"""
    kw = {}
    for _k, _v in (("budget", budget), ("timeout", timeout),
                   ("rounds", rounds), ("max_speakers", max_speakers)):
        if _v is not None:
            kw[_k] = _v
    plugin = F.ForumPlugin(**kw)
    rec = FakeRoom(ballots=ballots, answers=answers, fail=fail, blank=blank)
    plugin.bind_speaker(rec)
    return plugin, rec


def open_room(plugin, topic=TOPIC, **kw):
    return run(plugin.create(topic=topic, **kw))


# ---------------------------------------------------------------- 假登记表
# 名字用「甲乙丙丁」这种独字符号：第五节要拿它们去提示词里搜字符串，
# 用真员工名会撞上「议题本来就有这三个字」那种假阳性。
FAKE_EMPLOYEES = [
    {"id": "emp_a", "name": "甲", "role": "数据", "duty": "整理与统计",
     "enabled": True, "domain": "data", "tool_policy": "coding",
     "skills": [{"id": "s1", "title": "表格", "installed": True}]},
    {"id": "emp_b", "name": "乙", "role": "办公", "duty": "文档与汇报",
     "enabled": True, "domain": "office", "tool_policy": "office", "skills": []},
    {"id": "emp_c", "name": "丙", "role": "桌面", "duty": "点鼠标",
     "enabled": True, "domain": "desktop", "tool_policy": "desktop", "skills": []},
    {"id": "emp_d", "name": "丁", "role": "快捷调度", "duty": "只跑命令",
     "enabled": True, "domain": "", "tool_policy": "command", "skills": []},
    # 关掉的这位：请不进房间，清单里要单列一行
    {"id": "emp_off", "name": "戊", "role": "停用", "duty": "",
     "enabled": False, "domain": "", "tool_policy": "coding", "skills": []},
]
FAKE_DOMAINS = [
    {"id": "data", "name": "数据", "employee_id": "emp_a", "employee_name": "甲",
     "role": "数据", "duty": "整理与统计"},
    {"id": "office", "name": "办公", "employee_id": "emp_b", "employee_name": "乙",
     "role": "办公", "duty": "文档与汇报"},
    {"id": "desktop", "name": "桌面", "employee_id": "emp_c", "employee_name": "丙",
     "role": "桌面", "duty": "点鼠标"},
]

_real_snapshot, _real_rows, _real_context = (DS.employee_snapshot, DS.domain_rows,
                                             DS.employee_context)
DS.employee_snapshot = lambda: {"items": [dict(x) for x in FAKE_EMPLOYEES]}
DS.domain_rows = lambda: [dict(x) for x in FAKE_DOMAINS]


def fake_employee_context(eid):
    for item in FAKE_EMPLOYEES:
        if item["id"] == eid:
            return dict(item)
    return {}


DS.employee_context = fake_employee_context

print("=" * 62)
print("一、建房就该拒掉的五种请求")
print("=" * 62)

p, rec = plugin_with()
ok, err, room = open_room(p, topic="嗯")
check("议题太短不开房（省得烧一份钱拿一个空房间）",
      ok is False and "议题太短" in err, f"{ok} / {err[:120]}")

ok, err, room = open_room(p, participants=[{"who": "甲"}])
check("只凑到一位不算讨论（一个人那叫自言自语）",
      ok is False and "至少要有 2 位" in err, f"{ok} / {err[:160]}")

ok, err, room = open_room(p, participants="甲,乙")
check("participants 写成字符串要报错并给出写法",
      ok is False and "数组" in err, f"{ok} / {err[:160]}")

ok, err, room = open_room(p, participants=["老王", "乙"])
check("认不出的发言人要说清是谁，并指回 forum.list",
      ok is False and "老王" in err and "forum.list" in err, f"{ok} / {err[:200]}")

with patch.object(F, '_route_targets', return_value=[]):
    ok, err, room = open_room(F.ForumPlugin(), participants=['@route:999/missing', '乙'])
check("指定连接不存在时不开房，不回退主线", ok is False and '不存在' in err, err)

ok, err, room = open_room(p, participants=PEOPLE)
check("条件齐了就建房，并立刻给房间号（界面不用干等）",
      ok is True and str(room.get("id", "")).startswith("f-"), f"{ok} / {err[:120]}")
check("建房当场落盘（进程崩了界面也还能看见这间房）",
      (TMP / f"{room['id']}.json").exists(), str(TMP))
check("发言人编号从 A 往后排，匿名环节全靠它",
      [s["key"] for s in room["speakers"]] == ["A", "B"], str(room["speakers"]))
check("create 只建房、一次模型都不调",
      rec.calls == [], str(rec.calls[:4]))

print()
print("=" * 62)
print("二、能请谁：员工名 / 板块 id / 模型名 / 供应商前缀")
print("=" * 62)

ok, err, room = open_room(p)
check("留空＝板块负责人全部进场（这是那句话里的默认意思，不是兜底）",
      ok is True and len(room["speakers"]) == len(FAKE_DOMAINS), f"{err} / {room['speakers']}")
check("默认这几位的来源标成「板块负责人」",
      {s["source"] for s in room["speakers"]} == {"板块负责人"}, str(room["speakers"]))
check("默认这几位坐的是同一台模型（没有独立端点）",
      all(not s.get("base_url") for s in room["speakers"]), str(room["speakers"]))

ok, err, room = open_room(p, participants=[{"who": "桌面"}, {"who": "乙"}])
check("板块 id 也能当发言人（按板块请负责人）",
      ok is True and {s["label"] for s in room["speakers"]} == {"丙", "乙"}, f"{err}")

ok, err, room = open_room(p, participants=[{"who": "戊"}, {"who": "乙"}])
check("禁用的人请不进房间（用户关掉的岗位不该被模型拉回来）",
      ok is False and "戊" in err, f"{ok} / {err[:200]}")

_real_key_for, _real_targets = F._key_for, F._route_targets
F._key_for = lambda preset, pid: "SK-FAKE-XYZ"
ok, err, room = open_room(p, participants=[{"who": "glm-4.5"}, {"who": "乙"}])
check("直接写模型名也能开房（「同时布置多个大模型」那一半诉求）",
      ok is True and {s["source"] for s in room["speakers"]} == {"模型", "数字员工"},
      f"{err} / {room.get('speakers')}")
_ok, _err, _r = open_room(p, participants=[{"who": "deepseek/deepseek-chat"}, {"who": "乙"}])
_sp = [s for s in _r["speakers"] if s.get("has_key")]
check("带供应商前缀时真按那家端点走（has_key 为真）",
      len(_sp) == 1 and _sp[0]["provider_id"], str(_r["speakers"]))

F._key_for = lambda preset, pid: ""
with patch.object(F, '_route_targets', return_value=[]):
    ok, err, room = open_room(F.ForumPlugin(), participants=['anthropic/claude-test', '乙'])
check("独立供应商无凭据时拒绝创建真实讨论", not ok and 'API 密钥' in err, err)


class _Target:
    provider_id = "sens"
    display = "商汤路由"
    base_url = "https://example.invalid/v1"
    api_key = ""
    protocol = "openai"
    models = ["glm-4.5"]


F._route_targets = lambda: [_Target()]
_sp1 = F.Speaker(label="x")
F._apply_model(_sp1, "glm-4.5")
check("不带前缀的模型名先在路由条目里找归属（找到就连它那台）",
      _sp1.provider_id == "sens" and "API 密钥" in _sp1.note, f"{_sp1.provider_id} / {_sp1.note}")
_sp2 = F.Speaker(label="y")
F._apply_model(_sp2, "unknown-provider/model")
check("未知供应商不回退到主线", "未找到供应商" in _sp2.note and not _sp2.custom, _sp2.note)
F._route_targets, F._key_for = _real_targets, _real_key_for

_many = [{"who": f"glm-{i}.x"} for i in range(10)] + [{"who": "乙"}]
ok, err, room = open_room(p, participants=_many)
check("发言人超上限要说出来，不是默默丢掉",
      ok is True and any("超过" in str(w) for w in room["warnings"]), str(room["warnings"]))
check("超上限真的一位都没多请进来（8 位封顶）",
      len(room["speakers"]) == F.MAX_SPEAKERS, str(len(room["speakers"])))

print()
print("=" * 62)
print("三、计票：只有严格多数才算通过")
print("=" * 62)


def entry(options=("A", "B"), votes=()):
    return {
        "no": 1,
        "options": [{"tag": t, "key": f"k{t}", "label": f"l{t}", "text": LONG_A}
                    for t in options],
        "answers": [], "reviews": [], "votes": [dict(v) for v in votes],
    }


def vote(label, choose, second="", veto="", why="理由"):
    return {"label": label, "key": label, "choose": choose,
            "second": second, "veto": veto, "why": why}


d = F._tally(entry(votes=[vote("A", "A", "B"), vote("B", "A", "B"), vote("C", "A", "B")]))
check("三票都指同一个方案才算共识", d["decided"] is True, str(d["verdict"]))
check("胜出者要带得出人（用户要的是「谁的点子」）",
      d["verdict"]["winner_label"] == "lA" and d["verdict"]["winner_tag"] == "A",
      str(d["verdict"]))
d = F._tally(entry(votes=[vote("A", "A", "B"), vote("B", "A", "B")]))
check("计分是首选 3 分、次选 1 分（规则要简单到能在汇报里一行说清）",
      d["tally"] == {"A": 6, "B": 2}, str(d["tally"]))
d = F._tally(entry(votes=[vote("A", "B", "A"), vote("B", "A", "B")]))
check("两人互投对方 → 4:4 平局，不通过", d["decided"] is False, str(d["tally"]))
check("平局要把「分歧还在」写成话，而不是留一个空结论",
      "分歧还在" in d["verdict"]["reason"], d["verdict"]["reason"])
d = F._tally(entry(votes=[vote("A", "A", "B")]))
check("只有一张有效票不算共识（少于两位谈不上投票）",
      d["decided"] is False and "有效票" in d["verdict"]["reason"], str(d["verdict"]))
d = F._tally(entry(votes=[vote("A", "Z", ""), vote("B", "A", "B"), vote("C", "A", "B")]))
check("投了不存在的方案：这一张作废，别人的票照算",
      d["decided"] is True and len(d["verdict"]["invalid"]) == 1
      and "Z" in d["verdict"]["invalid"][0], str(d["verdict"]["invalid"]))
d = F._tally(entry(options=("A",), votes=[vote("A", "A"), vote("B", "A")]))
check("只有一个候选时给不出胜出者（那叫没人提别的，不叫共识）",
      d["decided"] is False and "谈不上投票" in d["verdict"]["reason"], str(d["verdict"]))
d = F._tally(entry(options=(), votes=[]))
check("一个方案都没有时原因写「没有可投票的方案」，不许留白",
      d["decided"] is False and "没有可投票的方案" in d["verdict"]["reason"],
      str(d["verdict"]))
d = F._tally(entry(votes=[vote("A", "A", "B", veto="B"), vote("B", "A", "B")]))
check("反对票单独收集，汇报里要有「明确反对」这一行",
      d["decided"] is True and len(d["verdict"]["vetoes"]) == 1
      and d["verdict"]["vetoes"][0]["tag"] == "B", str(d["verdict"]["vetoes"]))
d = F._tally(entry(votes=[vote("A", "A", "B"), vote("B", "A", "B"), vote("C", "A", "B")]))
check("落选方案也列出来，并说清为什么落选",
      len(d["verdict"]["dropped"]) == 1 and d["verdict"]["dropped"][0]["tag"] == "B",
      str(d["verdict"]["dropped"]))
check("坏票（没写成 JSON）按失败票计入作废",
      F._parse_vote("我推荐 A，因为……（忘了写 JSON）") is None
      and F._parse_vote('好的！{"choose": "A", "second": "", "veto": "", "why": "行"}')["choose"] == "A",
      "")

print()
print("=" * 62)
print("四、一间房跑到底：结论 / 平局 / 全体失败 / 白卷 / 坏票")
print("=" * 62)

p, rec = plugin_with(ballots=[{"甲": {"choose": "A", "second": "B"},
                               "乙": {"choose": "A", "second": "B"}}])
ok, err, room = open_room(p, participants=PEOPLE)
ok_run, text = run(p.run(room))
check("多数通过时 ok=True，文本里出现「结论」",
      ok_run is True and "结论：" in text, f"{ok_run} / {text[:200]}")
check("通过时点名胜出方案和提出人", "方案 A" in text and "甲" in text, text[:300])
check("通过时把执行指回 domain.dispatch（房间里的人不落地）",
      "domain.dispatch" in text, text[-300:])
check("跑完状态落盘成 decided",
      (F._load_room(room["id"]) or {}).get("status") == "decided", str(room["status"]))
check("三段都问过了：作答、互评、投票各 2 次",
      rec.count("answer") == 2 and rec.count("review") == 2 and rec.count("vote") == 2,
      str(rec.phases()))
check("一间房跑完就不在「正在跑」名单里（侧栏徽标要跟着掉下来）",
      room["id"] not in p.running_ids(), str(p.running_ids()))

p, rec = plugin_with(ballots=[{"甲": {"choose": "B", "second": "A"},
                               "乙": {"choose": "A", "second": "B"}}])
ok, err, room = open_room(p, participants=PEOPLE, rounds=1)
ok_run, text = run(p.run(room))
check("平局时 ok=False —— 最要紧的一条：不许把平局报成通过",
      ok_run is False, f"{ok_run} / {text[:200]}")
check("平局时写「没有共识」并带上计分", "没有共识" in text and "计分" in text, text[:400])
check("平局时的下一步是「原样告诉用户」，不是「再投一次就过了」",
      "把上面的分歧原样告诉用户" in text, text[-400:])

p, rec = plugin_with(fail=("甲", "乙"))
ok, err, room = open_room(p, participants=PEOPLE, rounds=1)
ok_run, text = run(p.run(room))
check("所有人都没答上来 → 没跑成，原因指向端点 / Key / 网络",
      ok_run is False and "讨论未完成" in text and "端点" in text, text[:260])
check("全员失败时不出现「结论」「一致」这类字样",
      "结论：" not in text and "一致" not in text, text[:260])

p, rec = plugin_with(blank=("甲",), ballots=[{"乙": {"choose": "A", "second": "B"}}])
ok, err, room = open_room(p, participants=PEOPLE, rounds=1)
ok_run, text = run(p.run(room))
check("一位交白卷 → 只剩一份方案，谈不上投票（不许写成一致通过）",
      ok_run is False and "谈不上投票" in text, text[:300])
check("交白卷那位不进候选，但也不谎称他失败了",
      rec.count("answer") == 2, str(rec.phases()))

_dump = "我觉得 A 更好，就不写 JSON 了"
p, rec = plugin_with(ballots=[{"甲": json.dumps({"choose": "A", "second": "B", "why": "行"},
                                                ensure_ascii=False),
                               "乙": _dump}])
ok, err, room = open_room(p, participants=PEOPLE, rounds=1)
ok_run, text = run(p.run(room))
check("有人把票写坏了：这张作废、写清是谁，但不谎报成多数通过",
      ok_run is False and "作废票" in text and "没写成" in text, text[:400])

print()
print("=" * 62)
print("五、匿名：互评和投票的提示里不许出现名字")
print("=" * 62)

p, rec = plugin_with(answers={"甲": LONG_A, "乙": LONG_B},
                     ballots=[{"甲": {"choose": "A", "second": "B"},
                               "乙": {"choose": "A", "second": "B"}}])
ok, err, room = open_room(p, participants=PEOPLE, rounds=1)
run(p.run(room))
_names = ("甲", "乙", "丙", "丁")
_leak = []
for _phase in ("review", "vote"):
    for _t in rec.text_of(_phase):
        for _n in _names:
            if _n in _t:
                _leak.append(f"{_phase}: …{_t[max(0, _t.index(_n) - 24):_t.index(_n) + 24]}…")
check("互评与投票的提示词里没有任何发言人真名（认出作者就带偏见）",
      not _leak, " | ".join(_leak[:2]))
check("提示里给的是【A】【B】这种编号",
      all("【A】" in t and "【B】" in t for t in rec.text_of("review")),
      str(rec.text_of("review")[:1])[:200])
check("方案原文本身也不带名字（匿名不能只靠提示词自觉）",
      all(_n not in o["text"] for o in F._options_of(
          [{"key": "A", "label": "甲", "text": LONG_A},
           {"key": "B", "label": "乙", "text": LONG_B}]) for _n in _names), "")
check("投票要求输出带 choose 的 JSON（否则算不出票）",
      all("choose" in t for t in rec.text_of("vote")), str(rec.text_of("vote")[:1])[-200:])
check("作答阶段就要求别署名（否则匿名被自己写漏）",
      all("不要署名" in t for t in rec.text_of("answer")), str(rec.text_of("answer")[:1])[-200:])
check("投票提示里写了「不许弃权、不许提新方案」",
      "不许弃权" in rec.text_of("vote")[0] and "不许提新方案" in rec.text_of("vote")[0],
      rec.text_of("vote")[0][-260:])
check("每位发言人都被告知自己碰不到文件或系统（权限为零要说给它听）",
      all("无法读写任何文件或系统" in t for t in rec.text_of("answer")),
      rec.text_of("answer")[0][-200:])

print()
print("=" * 62)
print("六、带新约束重投：复用已有方案，不重新作答")
print("=" * 62)

p, rec = plugin_with(answers={"甲": LONG_A, "乙": LONG_B},
                     ballots=[{"甲": {"choose": "B", "second": "A"},
                               "乙": {"choose": "A", "second": "B"}},
                              {"甲": {"choose": "A", "second": "B"},
                               "乙": {"choose": "A", "second": "B"}}])
ok, err, room = open_room(p, participants=PEOPLE, rounds=1)
run(p.run(room))
check("第一轮平局（这张表专门造平局）", room["status"] == "tie", str(room["status"]))
_before = rec.count("answer")
ok, err, room2 = run(p.note(room["id"], "预算不能超过 5 万"))
check("补约束能启动重投并立刻返回（不在 HTTP 里等）",
      ok is True and room2["status"] == "running", f"{ok} / {err[:160]}")
ok_note, text = run(p.run_note(room2))
check("带上新约束重投后真的有了多数", ok_note is True and "结论：" in text, text[:260])
check("重投没有重新收一遍作答（重答只会得到一屋子新方案，新约束反而没被对着旧方案检查）",
      rec.count("answer") == _before, str(rec.phases()))
_check_room = F._load_room(room["id"]) or {}
check("重投这一轮记下带进去的约束",
      (_check_room.get("rounds") or [{}])[-1].get("note") == "预算不能超过 5 万",
      str((_check_room.get("rounds") or [{}])[-1].get("note")))
check("重投把「上一轮的分歧」也带进投票提示",
      any("上一轮" in t for t in rec.text_of("vote")), rec.text_of("vote")[-1][-200:])
check("房间记录里留着用户那句话（谁补的约束要能追溯）",
      any(n.get("note") == "预算不能超过 5 万" for n in _check_room.get("notes") or []),
      str(_check_room.get("notes")))

ok, err, _ = run(p.note("f-不存在", "再来一轮"))
check("房间号不对要说清是抄错还是被清了",
      ok is False and "找不到这个房间" in err, f"{ok} / {err[:160]}")
ok, err, _ = run(p.note(room["id"], ""))
check("没写新约束就不重投（省一份钱，也免得凭空多一轮）",
      ok is False and "没写新约束" in err, f"{ok} / {err[:160]}")

print()
print("=" * 62)
print("七、不许把对话卡死")
print("=" * 62)

p, rec = plugin_with(budget=0.0001)
ok, err, room = open_room(p, participants=PEOPLE, rounds=2)
ok_run, text = run(p.run(room))
check("预算见底时一位都不问（钱和等待省在真花掉之前）",
      rec.calls == [], str(rec.calls[:4]))
check("预算见底时 ok=False 并写明是预算截断",
      ok_run is False and "预算" in text, f"{ok_run} / {text[:260]}")
check("被截断的房间状态是 failed，不留 running 让人干等",
      room["status"] == "failed", str(room["status"]))

p, _ignored = plugin_with(timeout=1.0, rounds=1, budget=60.0)
hang = HangRoom(seconds=30.0)
p.bind_speaker(hang)
ok, err, room = open_room(p, participants=PEOPLE, rounds=1)
_start = time.monotonic()
ok_run, text = run(p.run(room))
_waited = time.monotonic() - _start
check("端点不响时按单人超时截断，不把整轮对话钉在那儿",
      _waited < 12, f"实际等了 {_waited:.1f} 秒")
check("一个不响的发言人拖不垮别人：两位都被试过",
      len(hang.calls) == 2, str(hang.calls))
check("超时要说成人话（谁没答、为什么没跑成）",
      "讨论未完成" in text and "没交上" in text, text[:300])
check("单段超时上限写死在代码里（外层没有工具超时兜着，只能自己截）",
      "SPEAK_TIMEOUT" in read_src("wda", "plugins", "forum.py"), "")


async def _crash_then_wait(plugin, **kw):
    """开一间房，让编排自己崩掉，然后等后台任务收尾 —— 界面看到的就是收尾后的记录。"""
    ok, err, room = await plugin.start_background(**kw)
    task = plugin._tasks.get(room["id"])
    if task is not None:
        await asyncio.gather(task, return_exceptions=True)
    return ok, err, room


async def _boom(room):
    raise RuntimeError("编排自己崩了")


p, _ignored = plugin_with(rounds=1)
p._run_all_rounds = _boom          # 故意把被测代码搞崩，看界面拿到的是什么
ok, err, room = run(_crash_then_wait(p, topic=TOPIC, participants=PEOPLE))
_crashed = F._load_room(room["id"]) or {}
check("后台任务崩了要把状态写成 failed 并带上原因",
      _crashed.get("status") == "failed" and "编排自己崩了" in str(_crashed.get("reason")),
      str(_crashed)[:220])
check("崩过的房间不在「正在跑」名单里（侧栏数字不能骗人）",
      room["id"] not in p.running_ids(), str(p.running_ids()))

async def _cancellation_and_budget():
    plugin, _ = plugin_with(rounds=1)
    ok, _, room = await plugin.start_background(topic=TOPIC, participants=PEOPLE)
    rid = room['id']
    check('创建返回时后台房间已登记', ok and rid in plugin.running_ids(), rid)
    other, _, _ = await plugin.start_note_background(rid, '避免重复启动')
    check('后台任务首个调度之前拒绝重复重投', not other, '')
    task = plugin._tasks[rid]
    check('支持在后台任务首个调度之前停止', plugin.stop_background(rid), '')
    await asyncio.gather(task, return_exceptions=True)
    check('停止后持久化状态且从运行列表移除',
          F._load_room(rid)['status'] == 'cancelled' and not plugin.is_running(rid), '')
    calls = []
    async def slow(sp, messages, phase):
        calls.append(sp.label)
        await asyncio.Event().wait()
    plugin.bind_speaker(slow)
    people = [F.Speaker(key=str(i), label=str(i)) for i in range(6)]
    when = time.monotonic() + 0.12
    results = await plugin._gather(people, lambda sp: [], phase='answer', temperature=0, until=when)
    check('进入并发限额后重新计算预算，后两人不启动', len(calls) == 4, str(calls))
    check('预算用尽的六位都有明确失败结果', len(results) == 6 and all(r.get('failed') for r in results), '')


run(_cancellation_and_budget())

print()
print("=" * 62)
print("八、Key 绝不落盘")
print("=" * 62)

_secret = "sk-SECRET-DO-NOT-PERSIST"
_owner = F.Speaker(key="A", label="甲", persona="p", model="glm-4.5",
                   provider_id="sens", base_url="https://example.invalid/v1",
                   api_key=_secret)
_room = F._new_room("议题", [_owner], constraints="", done_when="", rounds=1,
                    context={"employee_id": "emp_a", "channel": "local"})
F._save_room(_room)
_raw = (TMP / f"{_room['id']}.json").read_text(encoding="utf-8")
check("房间 JSON 里没有 Key 原文（备份、同步盘、发人的压缩包都不该拿到）",
      _secret not in _raw and "api_key" not in _raw, _raw[:200])
check("但留了 has_key，界面还能说清这位接上了没",
      _room["speakers"][0]["has_key"] is True, str(_room["speakers"][0]))

_real_key_for3 = F._key_for
F._key_for = lambda preset, pid: ""
_back = F._speakers_from(_room)
check("重开这套房时按来源重新取 Key，而不是从盘上读出来",
      _back[0].api_key == "" and _back[0].custom is False, str(_back[0].to_dict()))
F._key_for = _real_key_for3
_nokey = F.Speaker(key="B", label="模型乙", persona="p", model="deepseek-chat",
                   provider_id="deepseek", base_url="https://example.other/v1",
                   note="模型连接不可用")
_room2 = F._new_room("议题", [F.Speaker(key="A", label="甲", persona="p"), _nokey],
                     constraints="", done_when="", rounds=1, context={})
_report2 = F.report(_room2)
check("没接上 Key 的那位在汇报里单列一行，不冒充独立来源",
      any(_nokey.label in line and "⚠ 模型连接不可用" in line for line in _report2.splitlines())
      and "不能把结果视为涵盖该模型的观点" in _report2,
      _report2[:400])

print()
print("=" * 62)
print("九、权限：讨论不是提权通道")
print("=" * 62)

_real_forum_tools = T._forum_tools
T._forum_tools = lambda: {"forum.start", "forum.list", "forum.status", "forum.revote"}

for _eid, _want in (("emp_a", True), ("emp_b", True), ("emp_c", False), ("emp_d", False)):
    _label, _local, _mcp = T._employee_tool_policy(_eid)
    _has = _local is not None and "forum.start" in _local
    if _want:
        check(f"{_label} 岗位能拿到 forum.start", _has, str(sorted(_local or set())[:6]))
    else:
        check(f"{_label} 岗位拿不到 forum.*（只会点鼠标/跑命令的不需要比较方案）",
              not _has, str(sorted(_local or set())[:8]))
check("普通对话（没有岗位）不受这套限制，工具集是 None",
      T._employee_tool_policy("")[1] is None, str(T._employee_tool_policy("")))

_block = P.forum_block("emp_a")
check("forum_block 在有权限的岗位里出现，并说清权限为零",
      "聊天室" in _block and "没有任何工具权限" in _block, _block[:150])
check("forum_block 把成本说死（人数 × 2~3 次调用）",
      "人数 × 2~3 次模型调用" in _block, _block[:400])
check("forum_block 提醒默认那六位是同一台模型，别报成几家独立同意",
      "同一台模型" in _block, _block[-260:])
check("forum_block 要求把「没有共识」原样带回，不许替用户挑一个",
      "没有共识" in _block and "不要替 TA 挑一个" in _block, _block)
check("forum_block 在拿不到的岗位里是空串（不给看得见又调不动的东西）",
      P.forum_block("emp_c") == "", P.forum_block("emp_c")[:120])
T._forum_tools = lambda: set()
check("聊天室插件没挂上时 forum_block 也是空串",
      P.forum_block("emp_a") == "", P.forum_block("emp_a")[:120])
T._forum_tools = lambda: {"forum.start", "forum.list", "forum.status", "forum.revote"}

check("with_forum=False 时前奏不带这一段（分类和判分那两路每句话都跑，不该带上）",
      "## 聊天室" not in P.with_preamble("SYS", "me", "", employee_id="emp_a",
                                         with_forum=False), "")
check("默认带着这一段", "## 聊天室" in P.with_preamble("SYS", "me", "", employee_id="emp_a"), "")
T._forum_tools = _real_forum_tools
check("这段开销记在 system_parts 的 sys_forum 里（隐形开销必须能被算出来）",
      'parts["sys_forum"] = forum_block(employee_id)' in read_src("wda", "preamble.py"), "")
check("模式路由和 office 判分这两处确实免带了（源码级对齐）",
      read_src("wda", "modes", "system", "handler.py").count("with_forum=False") >= 1
      and read_src("wda", "modes", "office", "runner.py").count("with_forum=False") >= 1, "")

_forum_src = read_src("wda", "plugins", "forum.py")
check("发言人只走 chat，代码里没有工具执行路径（提权在结构上不成立）",
      "client.chat(" in _forum_src and "execute_tool" not in _forum_src
      and "toolbox" not in _forum_src.lower(), "")
check("聊天室不开离线兜底：allow_offline=False 写死在调用处",
      "allow_offline=False" in _forum_src, "")
check("聊天室和子 Agent 是两个插槽，不是一个（挤一个槽会把板块协作顶掉）",
      'Slot("forum", "聊天室")' in read_src("wda", "kernel.py")
      and 'Slot("subagent", "子 Agent")' in read_src("wda", "kernel.py"), "")

print()
print("=" * 62)
print("十、清单：能请谁、能坐哪些模型")
print("=" * 62)

_cat = F.render_catalog()
check("forum.list 列出能请的人", "甲" in _cat and "乙" in _cat, _cat[:200])
check("forum.list 说清房间里没有工具权限", "没有任何工具权限" in _cat, _cat[-200:])
check("forum.list 交代多模型房间要先在路由条目或环境变量里填 Key",
      "router.routes" in _cat or "环境变量" in _cat, _cat[-300:])
check("禁用的人单列一行，模型不会反复请同一位",
      "已禁用" in _cat and "戊" in _cat, _cat)
check("forum.list 的工具说明里就写明「房间里的人没有任何工具权限」",
      "没有任何工具权限" in json.dumps(F.FORUM_TOOL_SCHEMAS, ensure_ascii=False), "")
check("人数上限、轮数上限都在 schema 里说死（别让模型以为能无限投）",
      "最多" in json.dumps(F.FORUM_TOOL_SCHEMAS, ensure_ascii=False), "")

print()
print("=" * 62)
print("十一、界面和接口说的是同一套话")
print("=" * 62)

_ws = read_src("wda", "adapters", "local_ws.py")
_html = read_src("wda", "web", "index.html")
_registered = set(re.findall(r'app\.(?:get|post)\("(/api/forum[^"]*)"', _ws))
_called = {p for p in re.findall(r"fetch\('(/api/forum(?:/\w+)?)\?", _html)}
_called.update('/api/forum/' + action for action in re.findall(r"forumPost\('([a-z]+)'", _html))
check("后端保留原接口并注册新版讨论接口",
      _registered == {"/api/forum", "/api/forum/detail", "/api/forum/start", "/api/forum/note", "/api/forum/stop", "/api/forum/execute", "/api/forum/feishu", "/api/forum/discuss", "/api/forum/say"},
      str(sorted(_registered)))
check("保留的旧控制台调用均有后端处理",
      {"/api/forum", "/api/forum/detail", "/api/forum/start", "/api/forum/note", "/api/forum/stop"} <= _called <= _registered,
      f"调用 {sorted(_called)} / 注册 {sorted(_registered)}")
check("聊天室进了视图清单，PANEL_OF 和渲染器都接上了",
      "{ id: 'forum'" in _html and "forum: 'forum'" in _html and "forum: panelForum" in _html, "")
check("开房走后台任务，界面轮询 —— 不在 HTTP 请求里等七八分钟",
      "start_background" in _ws and "start_note_background" in _ws, "")
check("界面确实按房间号轮询详情（看不到过程用户就不敢让它跑）",
      "/api/forum/detail" in _html and "pollForum" in _html, "")
check("轮询失败要说出来并且会停（不能停在「一直不变」）",
      "连着 3 次读不到房间状态" in _html, "")
check("切走页面就停轮询", "stopForumPoll()" in _html, "")
check("侧栏那个数字只从内存读（running_ids），不为一块徽标每 5 秒解析几十个 JSON",
      "forum.running_ids()" in _ws, "")
check("读不出来时在 /api/state 里降级成 mounted=False，而不是整块状态 500",
      'data["forum"] = {"mounted": False' in _ws, "")
check("界面把「进程没了的半成品」和「正在讨论」分开显示",
      "上次运行中断" in _html and '"stale":' in _forum_src, "")
check("界面把「平局」和「达成共识」分开显示，不许只留一个成功态",
      "尚无共识" in _html and "达成共识" in _html and "已停止" in _html, "")
check("插件没挂上时界面说的是「这台机器上没这个功能」，不是「没有房间」",
      "没挂聊天室插件" in _html and "if (!d.mounted)" in _html
      and '"mounted"' in _ws, "")
check("界面留空时说明默认请板块负责人（把那句话的默认意思摆在明面上）",
      "不选则默认六位板块负责人" in _html, "")

print()
print("=" * 62)
print("新增链路：背景、路由隔离、执行去重和飞书")
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import UUID
import httpx

p, _ = plugin_with()
with patch('wda.identity.effective_uid', side_effect=lambda uid: uid):
    ok, err, room = open_room(p, participants=PEOPLE, background='资料标识 ABC', context={'uid': 'tester'})
check('背景资料落盘且不能跨账号读取', ok and F.room_detail(room['id'], owner='tester')['background'] == '资料标识 ABC'
      and F.room_detail(room['id'], owner='other') is None)
check('背景资料进入作答、互评、投票共用材料', '资料标识 ABC' in '\n'.join(F._material_head(room)))
private = F._private_history([{'answers': [{'key': 'A', 'text': '方案甲'}, {'key': 'B', 'text': '方案乙'}]}], 'A')
check('独立作答阶段只复用本人的方案', private == '方案甲')
check('会议纪要包含公开互评记录', '互评：可审阅依据' in F.report({**room, 'rounds': [{'reviews': [{'label': '甲', 'text': '可审阅依据'}]}]}, full=True))
check('超长背景拒绝保存', not open_room(p, participants=PEOPLE, background='甲' * 12001)[0])

a, b = _Target(), _Target()
a.api_key, b.api_key, b.protocol = 'fake-a', 'fake-b', 'anthropic'
with patch.object(F, '_route_targets', return_value=[a, b]):
    speakers = [F._model_speaker('@route:0/glm-4.5'), F._model_speaker('@route:1/glm-4.5')]
    restored = F._speakers_from({'speakers': [s.to_dict() for s in speakers]})
    check('同地址不同协议和凭据的模型恢复到各自连接', [(s.api_key, s.protocol) for s in restored] == [('fake-a', 'openai'), ('fake-b', 'anthropic')])
    check('序列化记录不含密钥', all('fake-' not in json.dumps(s.to_dict()) for s in speakers))
    async def fake_chat(*args, **kwargs):
        return SimpleNamespace(text='答复')
    async def call_both():
        for speaker in restored * 2:
            await p._speak(speaker, [], temperature=0)
    with patch.object(F, '_make_client', side_effect=lambda s: SimpleNamespace(chat=fake_chat)) as maker:
        run(call_both())
        check('同一地址不串用客户端且同连接可复用', maker.call_count == 2)

try:
    F.execution_brief(room)
except ValueError:
    check('未决议禁止派发', True)
else:
    check('未决议禁止派发', False)
room.update(status='decided', verdict={'decided': True, 'winner_text': '执行方案'})
check('执行说明携带真实决议和背景', '执行方案' in F.execution_brief(room) and '资料标识 ABC' in F.execution_brief(room))
def claim(_):
    try:
        return bool(F.reserve_execution(room['id'], 'local:test'))
    except FileExistsError:
        return False
with ThreadPoolExecutor(max_workers=20) as pool:
    check('20 次并发申请只写入一条执行交接', sum(pool.map(claim, range(20))) == 1)

requests = []
def handle(request):
    requests.append(request)
    if request.url.path.endswith('/internal'):
        return httpx.Response(200, json={'code': 0, 'tenant_access_token': 'test-token'})
    return httpx.Response(200, json={'code': 0, 'data': {'record': {'record_id': 'test-record'}}})
http_client = httpx.AsyncClient
with patch.dict(os.environ, {'WDA_FEISHU_APP_ID': 'cli_test', 'WDA_FEISHU_APP_SECRET': 'test-secret',
                             'WDA_FEISHU_BASE_TOKEN': 'base_test', 'WDA_FEISHU_TABLE_ID': 'tbl_test'}):
    with patch.object(httpx, 'AsyncClient', side_effect=lambda **kw: http_client(transport=httpx.MockTransport(handle), **kw)):
        records = [run(F.export_feishu(room)), run(F.export_feishu(room))]
check('飞书模拟请求写入并使用固定的 UUIDv4 防重编号', records == ['test-record'] * 2 and
      requests[1].url.params['client_token'] == requests[3].url.params['client_token'] and
      UUID(requests[1].url.params['client_token']).version == 4 and
      requests[1].headers['authorization'] == 'Bearer test-token' and
      set(json.loads(requests[1].content)['fields']) == {'讨论编号', '议题', '决议'})

print("收尾：外部世界换回来")
print("=" * 62)

DS.employee_snapshot, DS.domain_rows, DS.employee_context = _real_snapshot, _real_rows, _real_context
check("假登记表能干净换回真表",
      DS.employee_snapshot is _real_snapshot and DS.domain_rows is _real_rows
      and DS.employee_context is _real_context, "")
check("路由表与 Key 取法也换回真的",
      F._route_targets is _real_targets and F._key_for is _real_key_for, "")
check("工具白名单探测函数换回真的", T._forum_tools is _real_forum_tools, "")
_after = set(os.listdir(_REAL_ROOM_DIR)) if _REAL_ROOM_DIR.exists() else set()
check("一间房都没往用户的 数据/聊天室/ 里写（临时目录真的生效了）",
      _after == _BEFORE, f"新增 {sorted(_after - _BEFORE)[:5]}")

print("\n" + "=" * 62)
print(f"结果：{len(PASS)}/{len(PASS) + len(FAIL)} 通过")
if FAIL:
    print("失败项：")
    for f in FAIL:
        print(f"  - {f}")
print("=" * 62)
sys.exit(1 if FAIL else 0)
