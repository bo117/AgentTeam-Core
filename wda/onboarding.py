"""首次建档 —— 第一次用它，先了解这个人

## 为什么必须有这一步

产品的地基是「不确定就问你」，而这要求**它先知道你**。
但现在：档案文件是空的（`人物画像` 那节只有注释），
用户直接就能说话 —— **它对使用者一无所知就开始干活**。

缺的正是这一段：
`数据/档案/<uid>.md` 存在，但从来没人问过里面该写什么。

## 为什么不问「账号密码」

不需要注册、不出网、Key 存本机（见 `文档/隐私.md`）。
问的是**用起来更顺手的东西**，而且都是可跳过的。

## 三条设计判准

1. >> 一次只问一件事<<
   一口气弹五个问题像填入职表，用户会直接全跳。
   每问完一题，等回答，再问下一题。

2. >> 每题都给「跳过」<<
   不想答就不答。**逼人回答问题，会让人连产品一起不用。**
   而且「跳过」本身也是信息：他不想被问这么多。

3. >> 答案直接落档案，不经过模型<<
   本地写文件就够了，不该为「记一行字」去调模型 ——
   又慢又可能改写用户原话（项目铁律：
   本地能判断的事不要交给模型）。

## 问什么

挑的是**答了立刻见效**的，不是「了解你的一切」：

- 怎么称呼（回复里怎么叫你）
- 主要用它做什么（决定默认进哪个模式）
- 希望它多主动（决定「不确定就问」问得多频繁）
- 能动电脑到什么程度（权限档位，直接影响安全闸门）

答完就写进档案，之后每次干活前都会被读一遍。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any
from typing import Any

from .logging_setup import get_logger

log = get_logger("onboard")


@dataclass
class Step:
    """一道题。"""

    #: 写进档案哪个小节
    section: str
    #: 写进档案的那一行（开头）
    key: str
    question: str
    #: 为什么问 —— 让人知道答了有什么用
    reason: str = ""
    options: list[str] = field(default_factory=list)
    #: 自由填写的引导语
    free_hint: str = ""
    #: 存档时用这一行，None = 这个问题不落盘
    done: bool = False

    def prompt(self) -> str:
        lines = [self.question]
        if self.reason:
            lines.append(f"（{self.reason}）")
        if self.options:
            lines.append("")
            lines.extend(f"  {i + 1}. {o}" for i, o in enumerate(self.options))
        if self.free_hint:
            lines.append("")
            lines.append(self.free_hint)
        lines.append("")
        lines.append("回一个序号或直接说你的想法，说「跳过」就过这题。")
        return "\n".join(lines)


#: 一次完整的建档流程
STEPS: list[Step] = [
    Step(
        section="人物画像", key="称呼",
        question="我该怎么称呼你？",
        reason="以后回复里就这么叫你。",
        options=["直接叫「你」就行", "叫我名字", "叫我的昵称"],
        free_hint="想让我怎么叫，直接说。",
    ),
    Step(
        section="人物画像", key="主要用途",
        question="你主要想用它做什么？",
        reason="决定你开口时我默认走哪条路，少问一次。",
        options=["写代码、改项目", "处理文件和表格", "查东西、做研究",
                 "陪我说说话", "都有，看情况"],
        free_hint="说说你最常干的那一两件事就行。",
    ),
    Step(
        section="偏好", key="回复方式",
        question="希望我回答得多细？",
        reason="有人要结论，有人要过程。你不说我就猜，猜错了你还得再说一遍。",
        options=["给结论就够，别展开", "结论加简短理由",
                 "详细一点，我想看到过程", "看你做的事，复杂的展开、简单的一句话"],
    ),
    Step(
        section="操作电脑的权限", key="默认档位",
        question="我能动你的电脑到什么程度？",
        reason=("删文件、装软件、跑命令这类动作会先问你。"
                "档位调低点，你就不用老是被打断。"),
        options=[
            "每件都问我（最稳）",
            "读随便读，写和删先问我",
            "只读为主，改文件不用问",
        ],
        free_hint=("也可以说「除��某某类动作外都别问」。"
                   "不管选哪个，删文件和装软件我一定先问。"),
    ),
]


class Onboarding:
    """一���人的建档状态。

    >> 状态放内存，不落盘<<
    落盘的话用户中途关掉窗口，下次又从头问一遍 ——
    而「我刚问过你」是他记得的事，重新问会显得没记性。
    真答完才写档案，那时才落盘。
    """

    def __init__(self, uid: str = "me") -> None:
        self.uid = uid
        self.idx = 0
        self.answers: dict[str, str] = {}
        self.started = time.time()
        self.done = False

    @property
    def current(self) -> Step | None:
        if self.done or self.idx >= len(STEPS):
            return None
        return STEPS[self.idx]

    def prompt(self) -> str:
        s = self.current
        return s.prompt() if s else ""

    def accept(self, text: str) -> tuple[str, str]:
        """接受一句回答。返回 ``(下一步提示, 状态说明)``。"""
        s = self.current
        if s is None:
            return "", "已经问完了。"

        t = (text or "").strip()
        if not t:
            return self.prompt(), "没听清，再说一次。"

        #>> 跳过不写档案<<
        # 「不想答」和「答了但很简短」是两回事，
        # 写成「用户没回答」会污染档案，还会让它以后反复试探。
        if t in ("跳过", "略过", "不用了", "不想说", "skip"):
            self.answers[s.key] = ""
            self.idx += 1
            return self._after(), self._status()

        # >> 序号 -> 选项文字<<
        # 越界的数字**不当成合法答案** —— 第四题只有 3 个选项，
        # 用户回「4」（或者习惯性数到了 4）会被原样存进档案，
        # 档案里就多了一条「默认档位：4」，而它什么都不是。
        #
        # 越界时退回「把他当成人话」，再在下面判「选项都不是」那条路。
        # **存档的是用户真说的那句**，不是我们猜的序号。
        if t.isdigit():
            n = int(t)
            if 1 <= n <= len(s.options):
                t = s.options[n - 1]
            else:
                t = (f"（回了 {t}，第 {self.idx + 1} 题只有 "
                     f"{len(s.options)} 个选项）")
        if s.options:
            # 用户打了选项里的原话，认下来
            for o in s.options:
                if t == o:
                    break

        self.answers[s.key] = t
        self.idx += 1
        return self._after(), self._status()

    def _after(self) -> str:
        nxt = self.current
        if nxt is None:
            self.done = True
            return ""
        return nxt.prompt()

    def finish_prompt(self) -> str:
        """最后一题答完后给什么。

        >> 必须显式收尾，不能靠前端判断「prompt 为空」<<
        空字符串有三种含义：还没开始、答完了、出错。
        前端拿到空字符串没法区分，而「答完没反应」是最糟的结局——
        用户以为没听见，会把同一句再答一遍。
        """
        # >> 开头和summary 里那句不重复<<
        # 第一版这里是「记下了。」+ summary() 的「记下了：」，
        # 连着两个「记下了」—— 读起来像卡带了。
        got = [(s.key, v) for s in STEPS if (v := self.answers.get(s.key))]
        if not got:
            return ("那这次就先这样。有需要随时说，或者直接编辑"
                    "「数据/档案/」里那个文件。")
        lines = ["好，这些我记下了："]
        lines.extend(f"  {k}：{v}" for k, v in got)
        lines.append("")
        lines.append("想改就直接编辑「数据/档案/」里的文件，改完立刻生效。")
        return "\n".join(lines)

    def _status(self) -> str:
        if self.done:
            return f"问完了（共 {len(STEPS)} 题）。"
        return f"第 {self.idx + 1}/{len(STEPS)} 题。"

    # ------------------------------------------------------------ 落档案

    def write_profile(self, profile_mod: Any = None) -> tuple[bool, str]:
        """把答案写进档案。**原文照抄，不改写。**

        用现成的 :meth:`ProfileStore.add` ——
        它已经做了去重、``save()``、小节名归一（``add`` 支持别名），
        自己再写一套只会漏掉其中之一。
        """
        if profile_mod is None:
            from . import profile as profile_mod  # noqa: N813
        try:
            store = profile_mod.get_profile(self.uid)
            n = 0
            for s in STEPS:
                v = self.answers.get(s.key, "")
                if not v:
                    continue          # 跳过的就不写
                store.add(f"{s.key}：{v}", s.section)
                n += 1
            return (n > 0), (f"写了 {n} 条" if n else "没有可写的答案")
        except Exception as exc:  # noqa: BLE001
            log.error("写档案失败：%s", exc, exc_info=True)
            return False, f"{type(exc).__name__}: {exc}"

    def summary(self) -> str:
        """给人看的回执。**只列真答了的，跳过的不提。**"""
        got = [(s.key, v) for s in STEPS if (v := self.answers.get(s.key))]
        if not got:
            return "没记下什么。有需要随时改「数据/档案/」里那个文件。"
        lines = ["记下了："]
        lines.extend(f"  {k}：{v}" for k, v in got)
        lines.append("")
        lines.append("想改就直接编辑「数据/档案/」里的文件，改完立刻生效。")
        return "\n".join(lines)


def needs_onboarding(profile_text: str) -> bool:
    """这个档案是不是还没填过。

    >> 判据是「画像小节有没有实质内容」<<
    不用「文件存不存在」——
    ``数据/档案/me.md`` 一开始就存在（模板），
    按存在判断的话永远不会触发引导。
    """
    if not profile_text or not profile_text.strip():
        return True
    for ln in profile_text.splitlines():
        s = ln.strip()
        if s.startswith("##"):
            if "人物画像" in s:
                return True     # 进了画像小节但没内容 = 没填
            continue
        # 画像小节里的第一条非注释、非空行
        if s and not s.startswith("#") and not s.startswith("<!--") \
                and not s.startswith(">") and "：" in s:
            return False
    return True


# ================================================================
# 进程内单例
# ----------------------------------------------------------------
# >> 每个请求都 new 一个是不行的<<
# 前端是「发消息 → 拿下一题」的多次往返，
# 每次 HTTP 请求如果都新建 Onboarding，**第一题之后状态就没了** ——
# 表现为「怎么一直问我第一题」。
#
# >> 键必须归一，而且只能归一一次<<
# 第一版 start() 存的是 ``_runs[uid]``（uid 原样），
# 而 state_of() 读的是 ``_runs[effective_uid(uid)]``。
# 两个函数用了不同的键，于是 start 完立刻查，``step`` 永远是 None。
#
# 症状：「点了开始，什么都没发生」。
# 而 start() 单独测完全正常 —— **跨函数的不一致，单测抓不到**。
# （同项目里踩过三次：MessageAdapter 上是 name 不是 channel、
#  session_key 是 @property 不是构造参数、以及这次。）
_runs: dict[str, Onboarding] = {}


def _key(uid: str) -> str:
    """建档状态的键。**整个模块只有这一个地方算它。**"""
    from .identity import effective_uid

    return effective_uid(uid)


def get_onboarding(uid: str = "me") -> Onboarding:
    """取这个用户的建档状态（没有就新建一个）。"""
    k = _key(uid)
    o = _runs.get(k)
    if o is None or o.done:
        o = Onboarding(k)
        _runs[k] = o
    return o


def state_of(uid: str = "me") -> dict[str, Any]:
    """给界面看的状态。**只给界面渲染要用的字段**。"""
    k = _key(uid)
    o = _runs.get(k)
    cur = o.current if o else None
    return {
        # 没档案且没在问 -> 界面该弹引导
        "needed": cur is not None or needs_profile(k),
        "started": o is not None and not o.done,
        "done": bool(o and o.done),
        "index": (o.idx if o else 0),
        "total": len(STEPS),
        "step": None if cur is None else {
            "section": cur.section,
            "key": cur.key,
            "question": cur.question,
            "reason": cur.reason,
            "options": list(cur.options),
            "free_hint": cur.free_hint,
            "prompt": cur.prompt(),
        },
        "answered": dict(o.answers) if o else {},
    }


def needs_profile(uid: str = "me") -> bool:
    """档案里有没有「了解这个人」的内容。

    >> 判据是「画像小节有没有条目」，不是「整个档案空不空」<<
    第一版用 ``store.is_empty()``，而那个判断的是**所有小节** ——
    于是用户只要在「偏好」里有一条（默认模板里就有「启动别用 .bat」），
    就判定「已经了解他了」，**引导再也不会出现**。

    而事实是：产品地基是「先了解这个人」。
    别人替你填了一条偏好，不等于已经了解你了。
    """
    try:
        from . import profile as _p

        store = _p.get_profile(_key(uid))
        return not store.entries("人物画像")
    except Exception as exc:  # noqa: BLE001
        # >> 读不出来按「需要」处理<<
        # 宁可多弹一次（每题都能跳过），也不要该问的时候不问。
        log.warning("读档案失败，按「需要建档」处理：%s", exc)
        return True


def start(uid: str = "me") -> dict[str, Any]:
    """开始建档。答完过的可以重来（他说「重新设置」时）。"""
    k = _key(uid)
    o = Onboarding(k)
    _runs[k] = o
    return state_of(k)


def answer(uid: str, text: str) -> dict[str, Any]:
    """接受一句回答，自动落盘（答完最后一题时）。

    >> 落盘放在这里而不是让前端另调一次<<
    两步做就多一个「前端调了但后端没调」的缝，
    而那个缝的表现是「界面上说记下了，档案里没有」——
    **界面和实际不一致，比不一致本身更费时间排查。**
    """
    k = _key(uid)
    o = get_onboarding(k)
    nxt, status = o.accept(text)
    if o.done:
        ok, msg = o.write_profile()
        o.final_msg = (o.finish_prompt() if ok else
                       "记到一半出了点问题，你直接编辑「数据/档案/」里那个文件也行。")
        if not ok:
            log.warning("建档落盘失败：%s", msg)
    st = state_of(k)
    st["next"] = nxt
    st["status"] = status
    if o.done:
        st["final"] = getattr(o, "final_msg", o.finish_prompt())
    return st


__all__ = [
    "Onboarding", "STEPS", "Step",
    "answer", "get_onboarding", "needs_onboarding", "needs_profile",
    "start", "state_of",
]
