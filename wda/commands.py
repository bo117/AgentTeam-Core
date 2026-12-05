"""对话里能用的服务类指令：任务 / 空间 / 档案 / 技能 / 上下文。

设计原则
--------
1. **全部本地处理，不调模型** —— 快、免费、离线可用。
   「把任务标成完成」这种事不该等一次网络往返。

2. **控制台和微信走同一套指令** —— 所以两边行为天然一致。
   控制台里的按钮本质上就是替用户发一条消息，不是另一条代码路径。
   这是刻意的：两套实现一定会漂移，一套不会。

3. **输出走 textfmt** —— 和整个项目保持同一套排版。
"""

from __future__ import annotations

import re
import time

from .context import compact, format_usage, measure, window_for
from .identity import effective_uid
from .logging_setup import get_logger
from .profile import SECTION_ORDER, default_path, get_profile
from .skills import get_skills
from .spaces import get_spaces
from .tasks import get_tasks
from .textfmt import MISSING, human_size, kv_block, pad, table

log = get_logger("commands")

#: 任务小节的别名，让「记下」能落到档案的正确位置
_NOTE_SECTION = re.compile(
    r"^(?:到|进|在)?\s*(人物画像|画像|偏好|操作电脑的权限|权限|电脑权限|"
    r"模型网关|网关|插件|技能)\s*[:：]?\s*(.*)$"
)


async def dispatch(agent, msg, st, cmd: str) -> str | None:
    """处理服务类指令。返回 None 表示「不是这类命令」。"""
    for handler in (_tasks_cmd, _spaces_cmd, _schedules_cmd, _library_cmd,
                    _wechat_cmd, _catalog_cmd, _maturity_cmd, _profile_cmd, _skills_cmd,
                    _context_cmd):
        out = await handler(agent, msg, st, cmd)
        if out is not None:
            return out
    return None


# ================================================================== 定时任务


async def _schedules_cmd(agent, msg, st, cmd: str) -> str | None:
    from .identity import effective_uid
    from .schedules import get_schedules

    uid = effective_uid(msg.sender)
    store = get_schedules(uid)

    if cmd in ("定时任务", "定时任务列表", "定时"):
        return _render_schedules(uid)

    m = re.match(r"^(?:新建定时任务|加定时任务|定时任务\s*[:：])\s*(.+)$", cmd)
    if m:
        item, err = store.add(
            m.group(1).strip(),
            channel=msg.channel,
            employee_id=str(getattr(st, "employee_id", "") or "").strip(),
            sender=msg.sender,
        )
        if item is None:
            return err
        nxt = item.next_run()
        return (
            f"已建定时任务  #{item.id}\n\n"
            f"  时间  {item.when_text()}\n"
            f"  内容  {item.text}\n"
            f"  下次  {nxt:%m-%d %H:%M}\n\n"
            "到点它会自己跑，结果发到这个会话里。"
        )

    m = re.match(r"^(?:删除定时任务|删掉定时任务)\s*[:：]?\s*#?(\d+)$", cmd)
    if m:
        s = store.remove(int(m.group(1)))
        return f"已删除  #{s.id}  {s.when_text()}  {s.text}" if s else f"没有 #{m.group(1)}"

    m = re.match(r"^(暂停定时任务|暂停)\s*[:：]?\s*#?(\d+)$", cmd)
    if m:
        s = store.find(int(m.group(2)))
        if s is None:
            return f"没有 #{m.group(2)}"
        if s.enabled:
            store.toggle(s.id)
        return f"已暂停  #{s.id}  {s.when_text()}"

    m = re.match(r"^启用定时任务\s*[:：]?\s*#?(\d+)$", cmd)
    if m:
        s = store.find(int(m.group(1)))
        if s is None:
            return f"没有 #{m.group(1)}"
        if not s.enabled:
            store.toggle(s.id)
        return f"已启用  #{s.id}  {s.when_text()}"

    return None


def _render_schedules(uid: str) -> str:
    from .schedules import get_schedules

    store = get_schedules(uid)
    if not store.items:
        return (
            "还没有定时任务。\n\n"
            "到点它会自己跑，结果发到这个会话里：\n\n"
            "  ▸ 新建定时任务 每天 9:00 汇总昨天工作区的文件变动\n"
            "  ▸ 新建定时任务 每天 09:30 看看电脑状态\n"
            "  ▸ 新建定时任务 每周一 9:00 把销售表按地区汇总\n"
            "  ▸ 新建定时任务 10-15 14:00 提醒我交材料"
        )

    rows: list[list[str]] = [["#", "时间", "内容", "下次", "状态"]]
    now = time.localtime()
    for s in sorted(store.items, key=lambda x: x.id):
        nxt = s.next_run()
        rows.append([
            str(s.id),
            s.when_text(),
            s.text[:34],
            f"{nxt:%m-%d %H:%M}",
            "启用" if s.enabled else "暂停",
        ])
    lines = [f"定时任务  {store.summary()}", ""]
    lines.append(table(rows, max_col=[4, 16, 34, 12, 6]))
    lines.append("")
    lines.append("新建定时任务 <时间> <内容> · 暂停定时任务 2 · 删除定时任务 2")
    lines.append("检查周期 20 秒（Agent 得开着）")
    return "\n".join(lines)


# ================================================================== 能力清单


async def _catalog_cmd(agent, msg, st, cmd: str) -> str | None:
    """「它到底会做什么」—— 不知道就等于不会用。"""
    base = cmd.replace("全部", "").strip()
    if base not in ("工具", "能力", "能力清单", "会什么", "会做什么", "功能"):
        return None
    from .catalog import render, summary

    brief = "全部" not in cmd and len(cmd) <= 6
    return render(brief=False) if not brief else summary() + "\n\n" + render(brief=True)


# ================================================================== 能力体检


async def _maturity_cmd(agent, msg, st, cmd: str) -> str | None:
    """「它现在到底多强」—— 每一项都从运行时探测，测不到就是没到那一层。"""
    if cmd not in ("体检", "能力体检", "成熟度", "多强", "等级"):
        return None
    from .maturity import render

    return render()


# ================================================================== 微信


async def _wechat_cmd(agent, msg, st, cmd: str) -> str | None:
    """微信接入状态与「在哪扫码」的答案。"""
    if cmd not in ("微信", "接入微信", "连接微信", "微信怎么接", "扫码"):
        return None
    from .wechat import guide

    return guide()


# ================================================================== 资料库


async def _library_cmd(agent, msg, st, cmd: str) -> str | None:
    """资料库 = 所有空间 + 公共工作区的文件，一处看全。"""
    from .identity import effective_uid
    from .spaces import get_spaces
    from . import spaces as spaces_mod

    if cmd not in ("资料库", "文件", "所有文件", "文件库"):
        return None

    uid = effective_uid(msg.sender)
    store = get_spaces()

    entries: list[dict] = []
    for s in store.list():
        for f in store.files(s.slug, limit=60):
            entries.append({**f, "space": s.title})
    for d, label in ((spaces_mod.search_dirs(uid)[2], "公共工作区"),
                     (spaces_mod.search_dirs(uid)[3], "收件箱")):
        import os
        try:
            for p in sorted(d.glob("*.*"), key=lambda q: q.stat().st_mtime, reverse=True)[:40]:
                if p.is_file() and not p.name.startswith("."):
                    entries.append({
                        "name": p.name, "rel": p.name, "size": p.stat().st_size,
                        "mtime": p.stat().st_mtime, "space": label,
                    })
        except OSError:
            continue

    if not entries:
        return (
            "资料库是空的。\n\n"
            "把文件发给我，或者放进空间目录里，就会出现在这儿。\n"
            "发「空间」可以看到各个空间的目录在哪。"
        )

    entries.sort(key=lambda e: e.get("mtime", 0), reverse=True)
    rows: list[list[str]] = [["文件名", "大小", "所属", "修改"]]
    for e in entries[:40]:
        rows.append([
            e["name"][:34],
            human_size(e.get("size", 0)),
            e.get("space", "")[:10],
            time.strftime("%m-%d %H:%M", time.localtime(e.get("mtime", 0))),
        ])
    lines = [f"资料库  {len(entries)} 个文件", ""]
    lines.append(table(rows, max_col=[34, 10, 12, 12]))
    if len(entries) > 40:
        lines.append("")
        lines.append(f"（只列了最近 40 个，共 {len(entries)} 个）")
    lines.append("")
    lines.append("点侧边栏的文件名可以直接把它填进输入框")
    return "\n".join(lines)


# ================================================================== 任务


async def _tasks_cmd(agent, msg, st, cmd: str) -> str | None:
    uid = effective_uid(msg.sender)
    store = get_tasks(uid)

    if cmd in ("任务", "我的任务", "任务清单"):
        return _render_tasks(uid)

    m = re.match(r"^(?:新建任务|加任务|添加任务|记一下要做)\s*[:：]?\s*(.+)$", cmd)
    if m:
        raw = m.group(1).strip()
        if not raw:
            return "要记什么任务？说「新建任务 周五前交周报」这样。"
        # 一行写多条：「新建任务 买菜、取快递、交周报」
        parts = [p.strip() for p in re.split(r"[、,，;；\n]|(?:\s+和\s+)", raw) if p.strip()]
        space = get_spaces().active_slug(uid)
        made = store.add_many(parts, space=space)
        if not made:
            return "没提取出有效内容。"
        lines = "\n".join(f"  #{t.id}  {t.title}" for t in made)
        return f"记下了 {len(made)} 条：\n\n{lines}"

    m = re.match(r"^(?:完成任务|完成|做完了|搞定)\s*[:：]?\s*#?(\d+)$", cmd)
    if m:
        t = store.complete(int(m.group(1)))
        if t is None:
            return f"没有 #{m.group(1)} 这个任务。发「任务」看看清单。"
        left = len(store.open_tasks())
        return f"已完成  #{t.id}  {t.title}\n剩下 {left} 个待办。"

    m = re.match(r"^(?:恢复任务|重开任务|取消完成)\s*[:：]?\s*#?(\d+)$", cmd)
    if m:
        t = store.reopen(int(m.group(1)))
        return f"已恢复  #{t.id}  {t.title}" if t else f"没有 #{m.group(1)} 这个任务。"

    m = re.match(r"^(?:删除任务|删掉任务)\s*[:：]?\s*#?(\d+)$", cmd)
    if m:
        t = store.remove(int(m.group(1)))
        return f"已删除  #{t.id}  {t.title}" if t else f"没有 #{m.group(1)} 这个任务。"

    if cmd in ("清空已完成", "清理已完成", "清空完成任务"):
        n = store.clear_done()
        return f"清掉了 {n} 条已完成的任务。" if n else "没有已完成的任务。"

    return None


def _render_tasks(uid: str) -> str:
    store = get_tasks(uid)
    opens, dones = store.open_tasks(), store.done_tasks()

    if not store.tasks:
        return (
            "还没有任务。\n\n"
            "  ▸ 新建任务 周五前交周报\n"
            "  ▸ 新建任务 买菜、取快递      （一次写多条，用顿号隔开）"
        )

    lines = [f"任务  {store.summary()}"]

    if opens:
        lines.append("")
        lines.append("  待办")
        for t in sorted(opens, key=lambda x: x.id):
            lines.append(f"    #{t.id}  {t.title}")

    if dones:
        lines.append("")
        lines.append("  已完成")
        for t in sorted(dones, key=lambda x: -x.done_at)[:8]:
            day = time.strftime("%m-%d %H:%M", time.localtime(t.done_at))
            lines.append(f"    #{t.id}  {t.title}    {day}")

    lines.append("")
    lines.append("完成 3 · 删除任务 3 · 清空已完成")
    return "\n".join(lines)


# ================================================================== 空间


async def _spaces_cmd(agent, msg, st, cmd: str) -> str | None:
    uid = effective_uid(msg.sender)
    spaces = get_spaces()

    if cmd in ("空间", "我的空间", "空间列表", "当前空间"):
        return _render_spaces(uid)

    m = re.match(r"^(?:新建空间|创建空间)\s*[:：]?\s*(\S.*)$", cmd)
    if m:
        try:
            sp = spaces.create(m.group(1).strip())
        except ValueError as exc:
            return str(exc)
        spaces.set_active(uid, sp.slug)
        return (
            f"已创建并切到「{sp.title}」\n\n"
            f"  目录  {spaces.dir(sp.slug)}\n"
            "  以后相对路径的文件都先在这儿找。"
        )

    m = re.match(r"^(?:切换空间|进入空间|切到空间)\s*[:：]?\s*(\S.*)$", cmd)
    if m:
        sp = spaces.set_active(uid, m.group(1).strip())
        if sp is None:
            avail = "、".join(s.title for s in spaces.list())
            return f"没有这个空间。现有：{avail}"
        return f"已切到「{sp.title}」"

    m = re.match(r"^删除空间\s*[:：]?\s*(\S.*)$", cmd)
    if m:
        sp, note = spaces.remove(m.group(1).strip())
        return f"{note}" + (f"：{sp.title}" if sp else "")

    return None


def _render_spaces(uid: str) -> str:
    spaces = get_spaces()
    active = spaces.active_slug(uid)
    lines = [f"空间  {spaces.count()} 个"]

    rows: list[list[str]] = [["", "名称", "文件", "位置"]]
    for s in spaces.list():
        mark = "→" if s.slug == active else ""
        rows.append([
            mark, s.title,
            str(spaces.file_count(s.slug)),
            spaces.relative(s.slug),
        ])
    lines.append("")
    lines.append(table(rows, max_col=[3, 22, 6, 24]))
    lines.append("")
    lines.append("新建空间 <名称> · 切换空间 <名称>")
    lines.append(f"存储根目录  {spaces.dir(active).parent}")
    return "\n".join(lines)


# ================================================================== 档案


async def _profile_cmd(agent, msg, st, cmd: str) -> str | None:
    uid = effective_uid(msg.sender)
    prof = get_profile(uid)

    if cmd in ("档案", "我的档案"):
        return _render_profile(uid)

    if cmd in ("档案路径", "档案文件", "档案在哪"):
        p = default_path(uid)
        return (
            "档案文件\n\n"
            + kv_block([("路径", str(p)), ("条目", str(prof.count()))])
            + "\n\n用记事本直接改就行，改完立刻生效，不用重启。"
        )

    # 「记下 xxx」/「记住 xxx」——默认进备注；带小节名就进对应小节
    m = re.match(r"^(?:记下|记住|帮我记住)\s*[:：]?\s*(.+)$", cmd)
    if m:
        body = m.group(1).strip()
        if not body:
            return "要记什么？说「记下 启动方式别用 .bat」这样。"
        sec = "备注"
        sm = _NOTE_SECTION.match(body)
        if sm:
            sec = sm.group(1)
            body = (sm.group(2) or "").strip() or body
        try:
            canon = prof.add(body, sec)
        except ValueError as exc:
            return str(exc)
        return (
            f"已记到档案「{canon}」\n\n"
            f"  {body}\n\n"
            "这条会出现在**每次**干活的上下文里。"
        )

    return None


def _render_profile(uid: str) -> str:
    prof = get_profile(uid)
    rows = prof.all_entries()
    if not rows:
        return (
            "档案是空的。\n\n"
            "档案是你手写的硬性规定，每次干活前它都会读一遍 ——\n"
            "比如「启动方式别用 .bat」，写一次就永久生效。\n\n"
            "  ▸ 记下 启动方式别用 .bat\n"
            "  ▸ 记下 偏好 结论放第一句\n"
            "  ▸ 记下 权限 禁止安装软件\n\n"
            f"也可以直接编辑文件：{default_path(uid)}"
        )

    lines = [f"档案  {prof.summary()}", ""]
    by_section: dict[str, list[str]] = {}
    for name, text in rows:
        by_section.setdefault(name, []).append(text)
    for name in SECTION_ORDER:
        items = by_section.get(name)
        if not items:
            continue
        lines.append(f"  {name}")
        for t in items:
            lines.append(f"    {t}")
        lines.append("")

    lines.append(f"文件  {default_path(uid)}")
    lines.append("记下 <内容> · 记下 权限 禁止安装软件 · 忘记 <关键词>")
    return "\n".join(lines)


# ================================================================== 技能


async def _skills_cmd(agent, msg, st, cmd: str) -> str | None:
    store = get_skills()

    if cmd in ("技能", "技能列表", "插件", "插件列表"):
        return _render_skills()

    m = re.match(r"^(?:安装技能|装技能)\s*[:：]?\s*(.+)$", cmd)
    if m:
        return await _install_skill(
            agent, msg, m.group(1).strip(),
            employee_id=str(getattr(st, "employee_id", "") or "").strip(),
        )

    m = re.match(r"^卸载技能\s*[:：]?\s*(.+)$", cmd)
    if m:
        ok, note = store.uninstall(m.group(1).strip())
        return note

    return None


def _render_skills() -> str:
    store = get_skills()
    items = store.list()
    prof_note = ""
    if not items:
        return (
            "还没装技能。\n\n"
            "技能分两种：\n"
            "  ▸ 提示词技能   只有 SKILL.md，命中触发词时把指令注入上下文\n"
            "  ▸ 代码技能     额外有 skill.py，能真正干活（调模型、读写文件）\n\n"
            "安装：下载一个技能包到本地，然后「安装技能 <目录>」"
        )

    lines = [f"技能  {store.count()} 个", ""]
    rows: list[list[str]] = [["", "名称", "类型", "版本", "触发词"]]
    for s in items:
        rows.append([
            "内置" if s.builtin else "外部",
            s.title,
            s.kind,
            s.version,
            str(len(s.triggers)) if s.triggers else ("常驻" if s.always else "—"),
        ])
    lines.append(table(rows, max_col=[5, 20, 10, 8, 8]))

    always = [s for s in items if s.always]
    if always:
        lines.append("")
        lines.append("  常驻加载：" + "、".join(s.title for s in always))

    lines.append("")
    lines.append("安装技能 <目录或git地址> · 卸载技能 <名称>")
    lines.append(f"技能目录  {get_skills().skills_dir}")
    return "\n".join(lines)


async def _install_skill(agent, msg, source: str, employee_id: str = "") -> str:
    """安装技能。**先审计、再确认、最后落盘。**

    这条路径刻意做得啰嗦：代码技能和 Agent 同进程，权限一样，
    装之前必须让用户看清楚它想干什么。
    """
    store = get_skills()
    prepared, hard, warn, desc = store.audit_source(source)

    if prepared is None:
        return f"装不了：{desc}"

    if hard:
        lines = "\n".join(f"    · {i}" for i in hard[:10])
        return (
            "已拒绝安装\n\n"
            f"  {desc}\n\n"
            "  审计发现这些问题：\n"
            f"{lines}\n\n"
            "代码技能和 Agent 同进程、权限一样，这些能力一旦被滥用不可逆，"
            "所以直接不装。"
        )

    # 无风险 —— 直接装
    if not warn:
        ok, note = store.install(prepared, source_desc=desc)
        return note if not ok else (
            f"{note}\n\n  来源  {desc}\n\n"
            "发「技能」看完整清单。"
        )

    # 有提醒项 —— 挂起等确认
    warn_lines = "\n".join(f"    · {w}" for w in warn[:8])
    pending = agent.gate.require_confirm(
        msg.session_key,
        "install_skill",
        {"source": str(prepared), "desc": desc},
        f"安装技能（来源 {desc}）\n审计提醒：{'；'.join(warn[:3])}",
        employee_id=employee_id,
    )
    return (
        f"要安装这个技能，先确认一下\n\n"
        f"  来源  {desc}\n\n"
        f"  审计提醒（不阻止安装，但你应该知道）：\n{warn_lines}\n\n"
        "回复「确认执行」安装，回复「取消」放弃。"
    )


# ================================================================== 上下文


async def _context_cmd(agent, msg, st, cmd: str) -> str | None:
    if cmd in ("上下文", "上下文用量"):
        usage = _usage_of(agent, effective_uid(msg.sender), st)
        return _render_usage(usage)

    # 分类清理 —— 「哪一类占了多少、能不能单独清」是这一块的核心价值。
    # 工具输出往往占一半以上，而删掉它**不影响任何结论**：
    # 模型当时已经读过、已经据此做了判断，原文留着只是为了追溯。
    m = re.match(r"^(?:清理|清除|清掉)(工具输出|工具结果|文件内容|读取内容)$", cmd)
    if m:
        from .context import clear_part

        which = {"工具输出": "tool_out", "工具结果": "tool_out",
                 "文件内容": "files", "读取内容": "files"}[m.group(1)]
        n, note = clear_part(st, which)
        if not n:
            return note
        usage = _usage_of(agent, effective_uid(msg.sender), st)
        return note + "\n\n" + _render_usage(usage)

    if cmd in ("压缩", "压缩上下文"):
        ok, note = await compact(st, force=True)
        if not ok:
            return note or "不需要压缩。"
        usage = _usage_of(agent, msg.sender, st)
        return f"{note}\n\n" + format_usage(usage)

    return None


def _render_usage(usage) -> str:
    """上下文用量的完整视图：总量 + 分类明细 + 能做什么。"""
    from .textfmt import table

    lines = [format_usage(usage)]

    # 两层显示：先看分组（一眼知道钱花在哪一类），再看明细。
    # 只给一个总数等于汽车只告诉你油量，不告诉你漏在哪。
    groups = usage.groups()
    if groups:
        lines.append("")
        lines.append("  按类")
        g: list[list[str]] = [["类别", "token", "占比", "占窗口"]]
        for x in groups:
            g.append([x["group"], f"{x['tokens']:,}",
                      f"{x['percent']:.0f}%", f"{x['share']:.1f}%"])
        lines.append(table(g, indent_level=1, max_col=[30, 11, 7, 8]))

    rows = usage.breakdown()
    if rows:
        lines.append("")
        lines.append("  明细")
        # 占比是「占已用的比例」而不是「占窗口的比例」——
        # 后者在 128K 窗口下永远显示 0%，看不出谁在吃预算。
        data: list[list[str]] = [["条目", "token", "占比", ""]]
        for r in rows:
            data.append([
                r["label"],
                f"{r['tokens']:,}",
                f"{r['percent']:.0f}%",
                "可清理" if r["clearable"] else "",
            ])
        lines.append(table(data, indent_level=1, max_col=[20, 11, 7, 8]))

    lines.append("")
    lines.append("  能做什么")
    lines.append("    清理工具输出       删掉读文件/跑命令的原文（结论还在，最划算）")
    lines.append("    压缩              把较早的对话压成摘要（保留最近几条）")
    lines.append("    清空对话          整段丢掉，长期记忆不受影响")
    lines.append("")
    lines.append("  注：固定开销每轮都要重发一遍，删不掉。它太大就去精简档案，")

    if usage.need_compact:
        lines.append("")
        lines.append("  注意：已经接近上限，建议先「清理工具输出」再「压缩」。")
    elif usage.level == "warn":
        lines.append("")
        lines.append("  历史有点长了，必要时清一清。")
    return "\n".join(lines)


def _usage_of(agent, uid: str, st):
    """算用量。

    `extra` 传档案 + 技能文本 —— 它们**每次请求都会带上**，
    不单独算出来的话，用户会以为「我没聊几句怎么就 30% 了」。
    这部分通常就是答案。
    """
    from .ai import get_ai
    from .preamble import preamble, system_parts

    ai = get_ai()
    window = window_for(ai.endpoint.model, ai.endpoint.provider_id)
    total = int(ai.usage_total.get("total", 0))
    try:
        parts = system_parts(uid)
    except Exception:  # noqa: BLE001
        parts = {}
    if not parts:
        try:
            parts = {"sys_other": preamble(uid)} if preamble(uid) else {}
        except Exception:  # noqa: BLE001
            parts = {}
    return measure(st, "", window=window, session_total=total, system_parts=parts)


__all__ = ["dispatch"]
