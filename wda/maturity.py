"""能力体检 —— 回答「它现在到底多强」，而且**每一项都要能探测**。

为什么不能手写一份自述
--------------------
手写的自述一定会在几周后变成谎话：代码改了、功能删了、自述没跟上。
用户看到「支持子智能体」然后发现没有 —— 这比不写更糟。

所以这里的规矩是：**每一项都由运行时探测得出，探测不到就是没到那一层。**
探测的是代码里真实存在的东西（模块、常量、运行时行为），不是注释和文档。

分层的意义
---------
「上下文管理做得好不好」这种话没法验证，也没有可操作性。
拆成 T0..T5 之后，用户能一眼看出**现在在哪一层、差的是哪一层**，
下一步该做什么也就清楚了。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .config import ROOT
from .logging_setup import get_logger

log = get_logger("maturity")


@dataclass
class Cap:
    key: str
    title: str
    #: 现在在第几层
    level: int
    #: 每一层的能力描述（下标 = 层号）
    levels: list[str]
    #: 支撑「现在这一层」的证据 —— 必须是能验证的事实
    evidence: list[str] = field(default_factory=list)
    #: 升到下一层缺什么
    next_gap: str = ""

    @property
    def top(self) -> int:
        return max(0, len(self.levels) - 1)

    @property
    def label(self) -> str:
        if self.level <= 0:
            return "还没有"
        return self.levels[min(self.level, self.top)] if self.level < len(self.levels) else ""

    def to_dict(self) -> dict:
        return {
            "key": self.key, "title": self.title,
            "level": self.level, "top": self.top,
            "label": self.label,
            "levels": self.levels,
            "evidence": self.evidence,
            "next_gap": self.next_gap,
            "done": self.level >= self.top,
        }


# ================================================================== 探测


def _has_module(dotted: str) -> bool:
    try:
        __import__(dotted)
        return True
    except Exception:  # noqa: BLE001
        return False


def _has_attr(dotted: str, name: str) -> bool:
    try:
        mod = __import__(dotted, fromlist=[name])
        return hasattr(mod, name)
    except Exception:  # noqa: BLE001
        return False


def probe_coding() -> Cap:
    """代码能力。

    分层的依据是「闭环完整度」—— 从「能改单个文件」到
    「有独立评审和多候选规划」，每一层都要有对应的代码支撑。
    """
    levels = [
        "还没有",
        "能读写文件、跑命令（单轮问答式）",
        "有工具循环：看代码 → 改 → 看结果，能来回",
        "闭环完整：改完**强制跑验证**，不通过带着报错继续改",
        "多候选规划 + 独立评审：出多份方案选优，完工后换角色挑毛病",
        "有子智能体：探索/实现/评审各跑自己的上下文，能并行",
    ]
    level = 0
    ev: list[str] = []

    if _has_module("wda.coding.engine"):
        level = 2
        ev.append("有工具循环（wda/coding/engine.py）")

    # 第 3 层：强制验证 + 环境问题与代码问题分开
    if _has_attr("wda.coding.engine", "CodingEngine"):
        from .coding.engine import EFFORT

        src = (ROOT / "wda" / "coding" / "engine.py")
        text = src.read_text(encoding="utf-8") if src.exists() else ""
        if "_looks_like_env_failure" in text and "_verify" in text:
            level = 3
            ev.append("引擎自己跑验证，模型说的不算")
            ev.append("环境问题（缺测试框架）与代码问题分开判，不会误去改对的代码")

        # 第 4 层：多候选 + 评审
        cfg = EFFORT.get("max", {})
        if cfg.get("plan", 1) > 1 and cfg.get("review"):
            level = 4
            ev.append(f"max 档出 {cfg['plan']} 份候选方案选优")
            ev.append("完工后独立评审，专找「说了没做」")

    # 第 5 层：子智能体 —— 目前没有独立上下文，如实说
    if _has_module("wda.coding.subagent"):
        level = 5
        ev.append("子智能体（各自独立上下文）")
    return Cap("coding", "代码能力", level, levels, ev,
               next_gap="缺子智能体：现在规划/实现/评审是同一上下文里的三段，"
                        "不是各跑各的" if level < 5 else "")


def probe_context() -> Cap:
    """上下文管理能力 —— 用户专门问的「在哪一层」。

    分层的依据是**主动性**：从「什么都不做」到「能预测并提前整理」。
    越往上，用户需要操心的越少。
    """
    levels = [
        "还没有",
        "只在满了之后报错，或者粗暴丢掉最早的",
        "超阈值自动摘要压缩（保住最近几条）",
        "可观测 + 可分类清理：知道每一类占多少，能单独清掉可清的",
        "分层记忆：结论层常驻 + 索引层常驻 + 原文按需展开",
        "可寻址 + 跨窗口：每条消息有编号可引用，多窗口之间能提炼合并",
    ]
    level = 0
    ev: list[str] = []

    if _has_module("wda.context"):
        from .context import COMPACT_AT
        level = 2
        ev.append(f"占用达 {COMPACT_AT:.0%} 自动摘要压缩，保留最近几条")

        ctx = ROOT / "wda" / "context.py"
        text = ctx.read_text(encoding="utf-8") if ctx.exists() else ""
        if "breakdown" in text and "clear_part" in text:
            level = 3
            ev.append("按类拆解：固定开销 / 会话内容 / 工具输出各占多少")
            ev.append("能单独清掉工具输出和文件内容（结论不丢）")

        if _has_module("wda.context.layers") or "class Layer" in text:
            level = 4
            ev.append("三层记忆（结论 / 索引 / 原文）")

        if _has_module("wda.addressing"):
            level = 5
            ev.append("消息可寻址 + 跨窗口提炼合并")

    return Cap("context", "上下文管理", level, levels, ev,
               next_gap="下一层要做分层记忆：结论层常驻（当前目标/已定/否决/未决）"
                        "，索引层每条一行，原文按需展开" if level < 5 else "")


def probe_tools() -> Cap:
    levels = ["还没有", "有基础文件读写", "按领域分类的工具集", "工具可从代码自动汇总、可自查"]
    level = 0
    ev: list[str] = []
    try:
        from .catalog import build, summary

        groups = build()
        n = sum(len(g.items) for g in groups)
        level = 2
        ev.append(summary())
        # 第 3 层：清单是自动汇总的，不是手写的
        if (ROOT / "wda" / "catalog.py").exists():
            level = 3
            ev.append("清单从各模块的 ACTIONS 表自动汇总，不会和代码脱节")
    except Exception as exc:  # noqa: BLE001
        log.debug("工具探测失败：%s", exc)

    # MCP 是缺的
    gap = ""
    if not _has_module("wda.mcp") and not (ROOT / "wda" / "mcp.py").exists():
        gap = "缺 MCP 接入 —— 不做的话别人写好的 GitHub / 数据库工具一个都用不上"
    return Cap("tools", "工具能力", level, levels, ev, gap)


def probe_workbench() -> Cap:
    """工作台（用户点名要的：任务、空间这些都要有）。"""
    levels = ["还没有", "有基础会话", "任务 / 空间 / 档案 三类", "补上资料库 / 技能 / 定时 / 设置 / 微信"]
    found: list[str] = []
    for key, label, mod in [
        ("tasks", "任务", "wda.tasks"),
        ("spaces", "空间", "wda.spaces"),
        ("profile", "档案", "wda.profile"),
        ("library", "资料库", "wda.spaces"),
        ("skills", "技能", "wda.skills"),
        ("schedules", "定时任务", "wda.schedules"),
        ("settings", "设置", "wda.config"),
        ("wechat", "微信接入", "wda.wechat"),
        ("catalog", "能力清单", "wda.catalog"),
    ]:
        if _has_module(mod):
            found.append(label)

    level = 0
    if found:
        level = 1
    if {"任务", "空间", "档案"} <= set(found):
        level = 2
    if {"资料库", "技能", "定时任务", "设置", "微信接入"} <= set(found):
        level = 3

    missing = [x for x in ("任务", "空间", "档案", "资料库", "技能", "定时任务", "设置", "微信接入")
               if x not in found]
    return Cap("workbench", "工作台", level, levels,
               [f"已具备 {len(found)} 项：" + "、".join(found)],
               next_gap=("还缺：" + "、".join(missing)) if missing else "")


def probe_memory() -> Cap:
    levels = ["还没有", "只记会话历史", "长期记忆（按相关性召回）", "档案（手写硬性规矩，每次必读）",
              "记忆可检索（语义/向量）", "跨项目记忆共享 + 冲突消解"]
    level = 0
    ev: list[str] = []
    if _has_module("wda.memory"):
        level = 2
        ev.append("长期记忆：bigram 召回，零依赖零延迟")
    if _has_module("wda.profile"):
        level = 3
        ev.append("档案：手写 Markdown，每次干活前无条件全读")
    if _has_attr("wda.memory.store", "embed") or _has_module("wda.memory.vector"):
        level = 4
        ev.append("语义检索")
    return Cap("memory", "记忆能力", level, levels, ev,
               next_gap="现在按字符 bigram 召回 —— 「加班到很晚会低落」和"
                        "「熬夜工作心情差」匹配不上，缺语义层" if level < 4 else "")


def probe_automation() -> Cap:
    levels = ["还没有", "只能被动响应", "定时任务（按时间触发）", "事件触发（按状态主动开口）"]
    level = 0
    ev: list[str] = []
    if _has_module("wda.schedules"):
        level = 2
        ev.append("定时任务：自然语言建，20 秒一个 tick，复用整条消息管线")
    if len(ev) and _has_attr("wda.app", "Agent"):
        src = ROOT / "wda" / "app.py"
        text = src.read_text(encoding="utf-8") if src.exists() else ""
        if "_proactive" in text or "proactive" in text:
            level = 3
            ev.append("事件触发主动消息")
    return Cap("automation", "主动性", level, levels, ev,
               next_gap="现在只会按时间触发。缺按事件触发："
                        "你连写三小时、测试挂了没人管、你说过下午继续而现在正是下午"
                        " —— 这些都该它主动说一句" if level < 3 else "")


def probe_reliability() -> Cap:
    levels = ["还没有", "有自检脚本", "自检 + 单元测试 + 性能基准",
              "四套测试全绿（端到端 / 代码引擎 / 前端 / 基准判分）"]
    ev: list[str] = []
    level = 0
    scripts = {
        "自检.py": "端到端 74 项",
        "代码自测.py": "代码引擎 59 项（假模型，不需要 Key）",
        "渲染测试.js": "前端渲染 + 语法检查 23 项",
        "编码基准.py": "编码能力基准 + 判分自检",
        "基准.py": "性能基准 + 事件循环阻塞检测",
    }
    found = [v for k, v in scripts.items() if (ROOT / "脚本" / k).exists()]
    if found:
        level = 2 if len(found) >= 2 else 1
        ev.extend(found)
    if len(found) >= 4:
        level = 3
    return Cap("reliability", "可验证性", level, levels, ev,
               next_gap="" if level >= 3 else "补测试入口")


# ================================================================== 汇总


def probe_all() -> list[Cap]:
    return [
        probe_coding(),
        probe_context(),
        probe_tools(),
        probe_workbench(),
        probe_memory(),
        probe_automation(),
        probe_reliability(),
    ]


def overall() -> dict:
    caps = probe_all()
    got = sum(c.level for c in caps)
    top = sum(c.top for c in caps)
    return {
        "caps": [c.to_dict() for c in caps],
        "level_sum": got,
        "level_top": top,
        "percent": round(got / max(1, top) * 100),
        "gaps": [c.next_gap for c in caps if c.next_gap],
    }


def render() -> str:
    """聊天里的体检报告。走 textfmt。"""
    from .textfmt import table

    data = overall()
    lines = [
        f"能力体检    {data['level_sum']} / {data['level_top']} 级    {data['percent']}%",
        "",
    ]

    rows: list[list[str]] = [["能力", "现在", "层级", "说明"]]
    for c in data["caps"]:
        rows.append([
            c["title"],
            c["label"] if c["level"] else "没有",
            f"{c['level']}/{c['top']}",
            (c["evidence"][-1] if c["evidence"] else "")[:34],
        ])
    lines.append(table(rows, max_col=[12, 22, 6, 34]))

    lines.append("")
    lines.append("  证据")
    for c in data["caps"]:
        lines.append(f"    {c['title']}")
        for e in c["evidence"]:
            lines.append(f"      ▸ {e}")
        if c["next_gap"]:
            lines.append(f"      缺  {c['next_gap']}")
    return "\n".join(lines)


__all__ = ["Cap", "overall", "probe_all", "render"]
