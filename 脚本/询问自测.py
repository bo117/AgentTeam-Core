# -*- coding: utf-8 -*-
"""询问（Ask）机制自测。

用户 2026-10-13 提的需求：
1. AI 遇到不确定的必须问，不能自己猜
2. 保底两个选项
3. 勾选后点「下一步」
4. 下一步有补充建议，不填也能过

    .venv/Scripts/python.exe 脚本/询问自测.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wda.ask import (  # noqa: E402
    AskInbox, answer, describe, extract, parse_ask, strip,
)

PASS = 0
FAIL = 0
FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print("PASS " + name)
    else:
        FAIL += 1
        FAILED.append(name + (("  ← " + detail) if detail else ""))
        print("FAIL " + name + (("  ← " + detail) if detail else ""))


SAMPLE = '''我准备把强调色改成暖色。不过你说的"色调"我拿不准。

<ask>{"question":"你说的这个色调，是偏暖还是偏冷？","reason":"不同方向会配完全不同的强调色","options":[{"text":"偏暖，橙红调","hint":"适合强调食欲的场景"},{"text":"偏冷，蓝灰调","hint":"更稳重专业"}],"suggest":"我建议偏冷，因为这批是财务数据"}</ask>

你先看看这个方向行不行。'''


def main() -> int:
    print("=" * 60)
    print("  询问机制自测")
    print("=" * 60)

    # ---- 抽取
    print("\n---- 从模型输出里抠出询问 ----")
    blocks = extract(SAMPLE)
    check("能抠出 1 个询问块", len(blocks) == 1, f"实际 {len(blocks)}")
    check("没有 <ask> 时返回空", extract("普通回复，没有任何询问") == [])

    body = strip(SAMPLE)
    check("正文里 <ask> 已被摘掉", "<ask>" not in body, body[:80])
    check("正文里的其它文字保留着", "强调色改成暖色" in body)
    check("正文里模型自己的说明也保留", "你先看看这个方向" in body)

    # ---- 解析
    print("\n---- 解析与校验 ----")
    a = parse_ask(blocks[0], "local:me")
    check("解析成功", a is not None)
    if a is None:
        return 1
    check("问题正确", a.question == "你说的这个色调，是偏暖还是偏冷？", a.question)
    check("保底 2 个选项", len(a.options) == 2, str(len(a.options)))
    check("选项带说明", bool(a.options[1].hint), a.options[1].hint)
    check("拿到了建议", "建议偏冷" in a.suggest, a.suggest)
    check("拿到了「为什么问」", "强调色" in a.reason, a.reason)

    print("\n---- 校验不过的要丢掉（不是什么都弹窗）----")
    check("只有 1 个选项 → 丢弃",
          parse_ask({"question": "?", "options": ["只有一个"]}, "local:me") is None,
          "只有一个选项那不叫询问，叫确认——那是安全模块的活")
    check("没有选项 → 丢弃",
          parse_ask({"question": "?", "options": []}, "local:me") is None)
    check("没有问句 → 丢弃",
          parse_ask({"question": "", "options": ["a", "b"]}, "local:me") is None)
    dup = parse_ask({"question": "?", "options": ["一样的", "一样的", "另一个"]},
                    "local:me")
    check("重复选项会去重", dup is not None and len(dup.options) == 2,
          str(len(dup.options)) if dup else "解析失败")
    many = parse_ask({"question": "?", "options": [f"选项{i}" for i in range(20)]},
                     "local:me")
    check("选项超过上限会截断", many is not None and len(many.options) <= 5,
          str(len(many.options)) if many else "")

    print("\n---- JSON 坏掉时不崩 ----")
    check("坏 JSON 被忽略而不是抛异常",
          extract('<ask>{"question": 坏掉的}</ask>') == [])
    check("坏 JSON 不影响正文（块被摘掉，后文保留）",
          "后文" in strip('<ask>{"question": 坏掉的}</ask>后文')
          and "坏掉的" not in strip('<ask>{"question": 坏掉的}</ask>后文'),
          repr(strip('<ask>{"question": 坏掉的}</ask>后文')))

    # ---- 回答
    print("\n---- 勾选 + 补充 → 给模型看的文本 ----")
    out = answer(a, "偏冷，蓝灰调", "先做一版我看看")
    check("标成「已确认」", "已确认" in out)
    check("带上问题原文", a.question in out)
    check("带上「为什么问」", a.reason in out)
    check("勾选的那项有标记", "✓" in out)
    check("补充内容带上去了", "先做一版我看看" in out)

    b2 = parse_ask(blocks[0], "local:me")
    answer(b2, "偏冷，蓝灰调")     # 不填补充
    out2 = b2.render()
    check("补充留空也能过（不报错、不塞空段）",
          "你补充的" not in out2, out2[-60:])

    c = parse_ask(blocks[0], "local:me")
    answer(c, "我自己写的说法")
    check("用户改写自己的意思也接受", "我自己写的说法" in c.render())

    # ---- 收件箱
    #>> 2026-10-15：这里原来锁的是「后一个覆盖前一个」<<
    # 那条断言锁的是**旧实现的一个限制**，不是用户要的行为。
    # 旧 docstring 的理由是「同时问两个问题没有意义，用户只能一次答一个」——
    # **那个前提不成立**：前端本来就按列表渲染多张卡片，回传带 id 可以分清。
    # 真实后果是：模型一次问两件事（「改哪个目录」+「按什么标准改」），
    # 第二张把第一张覆盖掉，用户看到的第一张**直接消失且没有任何提示**。
    # 一问两答恰恰是「不确定就问」这个卖点的常见场景，不该被砍掉。
    # → Inbox 改成队列，并补上「按 id 回收」的正确性断言。
    print("\n---- 收件箱（队列：一个 session 可以积压多个）----")
    inbox = AskInbox()
    a1 = parse_ask({"question": "第一个问题", "options": ["a", "b"]}, "s1")
    a2 = parse_ask({"question": "第二个问题", "options": ["c", "d"]}, "s1")
    inbox.put(a1)
    check("能取到", inbox.peek("s1") is a1)
    inbox.put(a2)
    check("两个问题都在，不互相覆盖",
          len(inbox.peek_all("s1")) == 2)
    check("peek 仍返回队首（兼容旧调用方）",
          inbox.peek("s1") is a1)
    check("不同 session 互不干扰",
          inbox.peek("s2") is None)

    # >> 这条锁的是修好之后最容易再犯的错<<
    # 按 id 回收是「用户答的是哪张卡片」的唯一依据。
    # 靠队列顺序取（老实现）会把第二张的答案贴到第一张的问题上：
    # **界面显示「已发送」，用户以为答对了，其实答的是另一个问题。**
    got = inbox.get_by_id("s1", a2.id)
    check("能按 id 精确找到第二个问题", got is a2)
    inbox.remove("s1", a2.id)
    check("删一个不会连带删掉另一个",
          len(inbox.peek_all("s1")) == 1)
    check("剩下的是第一个问题",
          inbox.peek("s1") is a1)
    check("取走后就清掉", inbox.take("s1") is a1 and inbox.peek("s1") is None)

    #>> 必须守住的一条：id 唯一<<
    # id 撞了，「按 id 回收」会一次收走全部 —— 第一张卡片静默消失。
    # 以前 new_id() 用毫秒时间戳，**同一次回复里的多个询问必然撞**，
    # 那时因为只存一个所以看不出来，队列化才暴露。
    b1 = parse_ask({"question": "X", "options": ["p", "q"]}, "s3")
    b2 = parse_ask({"question": "Y", "options": ["r", "s"]}, "s3")
    check("同一批解析出的询问 id 不相同", b1.id != b2.id,
          f"{b1.id} / {b2.id}")

    # 老前端不带 ask_id 时的退路：退回队首，且**只出队首**
    ib = AskInbox()
    c1 = parse_ask({"question": "C1", "options": ["a", "b"]}, "s4")
    c2 = parse_ask({"question": "C2", "options": ["c", "d"]}, "s4")
    ib.put(c1)
    ib.put(c2)
    check("老前端不带 id 时退回队首", ib.take("s4") is c1)
    check("退路不会把队列整个清空（第二个问题还在）",
          len(ib.peek_all("s4")) == 1)

    # ---- 提示词
    print("\n---- 给模型的使用说明 ----")
    d = describe()
    check("说明了至少两个选项", "至少两个" in d)
    check("说明了必须写建议", "suggest" in d and "必须写" in d)
    check("说明了问完就停", "等用户回话" in d)
    check("说了不要滥用（会显得没主见）", "别问" in d or "不要自己猜" in d)

    # ---- 2026-10-13 新增：启动澄清（用户明确要求「AI 可以问这是要做什么」）
    print("\n---- 启动澄清 ----")
    check("教了：任务没听懂要问", "任务本身没听懂" in d)
    check("举了空指令的例子", "帮我弄一下" in d)
    check("说了别挑最像的开做", "不要挑一个最像" in d)
    check("给了可操作的判据", "做错了" in d and "补救" in d)
    check("教了：动文件前问清范围", "删除、覆盖、批量修改" in d)
    check("教了：能查就别问（反直觉那条）", "别问，直接调工具查" in d)
    check("防止变成推卸", "别把「不确定」变成推卸" in d)

    # >> 2026-10-15：接线断言 <<
    # 上面测的都是**数据结构**。但真正的故障不在这里 ——
    # 是「询问只在普通对话一路接了，四个模式全都没有」。
    # 那种缺陷**测数据永远测不出来**：队列功能完好无损，
    # 只是没人调用它。所以必须断言「接上了」。
    print("\n---- 接线：四个模式都能问 ----")
    from wda import preamble as _pre

    # 1) 前奏默认就带询问说明
    parts = _pre.system_parts("me", "随便说点什么", with_code=False)
    check("system_parts 默认带询问说明",
          "遇到**不确定**的事" in parts.get("sys_ask", ""),
          "以前这段只由 _handle_chat 单独拼，别的模式拿不到")

    # 2) with_preamble 也带（这是四个模式真正走的那条路）
    s = _pre.with_preamble("系统提示", "me", "改一下项目")
    check("with_preamble 带上了询问说明",
          "遇到**不确定**的事" in s)

    # 3) 无人值守的场合能关掉 —— 定时任务问了没人答
    s2 = _pre.with_preamble("系统提示", "me", "定时", with_ask=False)
    check("定时任务能关掉询问（问了没人答）",
          "遇到**不确定**的事" not in s2)

    # 4) 代码任务的提示词里有询问，且**有代码专属的判据**
    from wda.coding.prompts import build_system

    cs = build_system("repo", "tools")
    check("代码任务带询问机制", "遇到**不确定**的事" in cs)
    check("代码任务有专属判据（需求有多种解读）",
          "需求本身有多种合理解读" in cs)
    check("代码任务说明了什么时候别问",
          "什么时候别问" in cs)

    # 5) `_emit` 真的会处理 —— 打真实入口，不量辅助函数
    import inspect

    from wda.app import Agent

    emit_src = inspect.getsource(Agent._emit)
    check("_emit 里接了询问（四个模式的共同出口）",
          "_take_asks" in emit_src,
          "只测 describe() 是给产品开了旁路：写得多漂亮不代表接上了")
    check("_emit 还处理模式本地发起的询问",
          "result.asks" in emit_src)

    # 6) 前端能渲染多张卡片、回传带 ask_id
    html = (ROOT / "wda" / "web" / "index.html").read_text(encoding="utf-8")
    check("前端按数组渲染多张卡片",
          "Array.isArray(askRaw)" in html,
          "只渲染第一张的话，另外几张会静默消失")
    check("回传带 ask_id（否则会串题）",
          "ask_id: a.id" in html)

    # ---- 人格文件：加载的是哪一份，以及有没有自相矛盾 ----
    #>> 这条 2026-10-15 加的 <<
    # 踩过的坑：一次改名只改了文件名，配置项里的值是硬编码字符串、漏改了，
    # 于是用户手写的完整版人格**从未生效**，加载的一直是自动生成的简版。
    # 而且简版和 `GENERAL_CHAT_SYSTEM` 各有一条「要短」，
    # 叠在一起模型就只会吞内容（用户抱怨「回答太简短」）。
    #>> 所以要锁两件事：加载的是哪份、有没有互相打架 <<
    print("\n---- 人格：加载哪一份 + 有没有自相矛盾 ----")
    from wda.ai.prompts import _DEFAULT_PERSONA, load_persona
    from wda.config import get_config

    cfg = get_config()
    check("配置指向的是中文文件名（磁盘上一律中文）",
          cfg.companion.persona_file == "人格.md",
          f"实际={cfg.companion.persona_file}")
    persona = load_persona()
    check("加载的是完整版（有「干活的时候」那节）",
          "## 干活的时候" in persona)
    # >> 这条第一版写成 `persona != _DEFAULT_PERSONA`，反证才抓到它是无效的<<
    # `配置/persona.md` 当初就是从 _DEFAULT_PERSONA 写出去的，内容几乎一样，
    # 所以配置指回它时这条照样 PASS —— 而实际加载的确实就是那份简版。
    # **拿「和默认值不一样」当「是完整版」，测的不是同一件事。**
    # 而且第二版用「简版的特征句」当反向判据也不对：
    # 那句我已经从完整版里删掉了（冲突源），反向判据因此失效。
    # 改成**只做正向判断**：锁完整版真正独有的内容。
    check("加载的是完整版而不是短版（锁独有内容）",
          "## 干活的时候" in persona and "## 陪伴的时候" in persona
          and len(persona.splitlines()) > 30,
          f"行数={len(persona.splitlines())}，短版只有十几行")
    # 冲突检查：人格和 GENERAL_CHAT_SYSTEM 不能各说一套「要短」
    check("人格里没有「吞内容」式的要短",
          "能一句说完就别用三句" not in persona,
          "它和 GENERAL_CHAT_SYSTEM 的「目标是说得清楚」直接打架")
    check("人格和 chat 提示词口径一致",
          "说得清楚" in persona)
    check("默认人格也同步改了（换台机器不会复发）",
          "能一句说完就别用三句" not in _DEFAULT_PERSONA)

    print()
    print("=" * 60)
    print(f"结果：{PASS}/{PASS + FAIL} 通过")
    if FAILED:
        print("\n不通过：")
        for f in FAILED:
            print("  · " + f)
    print("=" * 60)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())