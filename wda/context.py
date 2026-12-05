"""上下文窗口管理 —— 估算占用、触发压缩。

为什么要估而不是等报错
--------------------
超上下文的表现是「请求直接失败」，用户看到的是「它突然不工作了」。
在这之前它一直是好的 —— 聊得越久越危险，而用户完全无感。

所以要在**接近**上限时就介入：先提示，再自动压缩。

关于估算精度
-----------
这里不引 tokenizer（要下载词表、加依赖、还可能和供应商的实现不一致）。
用保守的经验公式：

    ASCII  ≈ 4 字符 / token
    中日韩  ≈ 1 字符 / token
    其他    ≈ 2 字符 / token

**故意往多了估**。估高了只会提前压缩（轻微损失），
估低了会导致真的超限报错（完全不可用）。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any

from .logging_setup import get_logger

log = get_logger("context")

#: 触发「自动压缩」的占用比例（默认值；实际取值见 current_limits，可在配置里改）
COMPACT_AT = 0.80
#: 触发「提醒用户」的占用比例（同上）
WARN_AT = 0.65
#: 压缩时保留最近多少条消息不动（同上）
KEEP_RECENT = 8
#: 每条消息的固定开销（role 字段、分隔符等）
PER_MESSAGE_OVERHEAD = 4

_limits_cache: tuple[float, float, int] | None = None


def current_limits() -> tuple[float, float, int]:
    """返回 (压缩阈值, 提醒阈值, 保留条数)，优先读配置。

    >> 这三个数不该写死在代码里 <<
    它们直接决定「长会话什么时候开始丢细节」，属于使用者的策略。
    原来全是模块常量，用户只能改源码 —— 而改源码这件事，
    在这个项目里已经被证明是做不成的（改完下次装配就覆盖了）。
    """
    global _limits_cache
    if _limits_cache is not None:
        return _limits_cache
    values = (COMPACT_AT, WARN_AT, KEEP_RECENT)
    try:
        from .config import get_config

        section = getattr(get_config(), "context", None)
        if section is not None:
            compact = float(getattr(section, "compact_at", COMPACT_AT))
            warn = float(getattr(section, "warn_at", WARN_AT))
            keep = int(getattr(section, "keep_recent", KEEP_RECENT))
            # 提醒阈值必须低于压缩阈值，否则「先提醒再压缩」的顺序就倒了
            if warn >= compact:
                warn = max(0.05, compact - 0.10)
            values = (compact, warn, keep)
    except Exception as exc:  # noqa: BLE001 - 配置读不到就用默认值，不许影响主流程
        log.debug("读取上下文阈值失败，用默认值：%s", exc)
    _limits_cache = values
    return values


def reset_limits_cache() -> None:
    """配置改动后调用，让下次读取生效。"""
    global _limits_cache
    _limits_cache = None


# ---------------------------------------------------------------- 估算


def estimate_tokens(text: Any) -> int:
    """估算一段文本的 token 数。保守偏高。"""
    if text is None:
        return 0
    s = str(text)
    if not s:
        return 0

    ascii_n = cjk_n = other_n = 0
    for ch in s:
        o = ord(ch)
        if o < 128:
            ascii_n += 1
        elif 0x4E00 <= o <= 0x9FFF or 0x3040 <= o <= 0x30FF or 0xAC00 <= o <= 0xD7AF:
            cjk_n += 1
        else:
            other_n += 1

    return (ascii_n + 3) // 4 + cjk_n + (other_n + 1) // 2


def messages_tokens(messages: list[dict]) -> int:
    total = 0
    for m in messages or []:
        content = m.get("content")
        if isinstance(content, list):   # 多模态内容块
            for blk in content:
                if isinstance(blk, dict):
                    total += estimate_tokens(blk.get("text", ""))
        else:
            total += estimate_tokens(content)
        total += PER_MESSAGE_OVERHEAD
    return total


# ---------------------------------------------------------------- 用量


#: 上下文的分类。
#:
#: **拆开算这件事本身就有诊断价值** —— 只知道「用了 47%」等于
#: 汽车只告诉你油量，不告诉你漏在哪。而「漏在哪」通常很反直觉：
#: 不是聊天记录吃掉的，是**工具输出**和**每次都要带上的固定开销**。
#:
#: 分得细是有实际用处的：分类不同，**处理方式完全不同** ——
#:   · 档案太长     → 去精简档案（不是清上下文）
#:   · 技能太多     → 关掉用不上的
#:   · 读文件输出   → 清掉，不丢结论
#:   · 跑命令输出   → 清掉，不丢结论（错误信息早就看过了）
#:   · 你的消息     → 不能动，那是原始需求
PART_LABELS = {
    # 固定开销：每一次请求都得带上，看不见但一直在花
    "sys_persona": "人设与规范",
    "sys_profile": "用户档案",
    "sys_skills": "技能指令",
    "sys_tools": "工具说明书",
    "sys_repo": "项目结构",
    "sys_other": "其他系统提示",
    # 会话内容
    "history": "对话历史",
    "summary": "历史摘要",
    "reply": "它的回复",
    "tool_read": "工具输出·读文件",
    "tool_run": "工具输出·跑命令",
    "tool_search": "工具输出·搜索",
    "tool_edit": "工具输出·改文件",
    "tool_other": "工具输出·其他",
    "files": "文件内容",
}

#: 显示时的分组。界面按这个折叠，不然二十行没人看得下去。
PART_GROUPS = {
    "固定开销（每次请求都带上）": (
        "sys_persona", "sys_profile", "sys_skills", "sys_tools", "sys_repo", "sys_other",
    ),
    "会话内容": ("history", "summary", "reply", "files"),
    "工具输出（可清理）": (
        "tool_read", "tool_run", "tool_search", "tool_edit", "tool_other",
    ),
}

#: 工具名 -> 归到哪个分类。没列到的落 tool_other。
_TOOL_KIND = {
    "read_file": "tool_read",
    "list_files": "tool_read",
    "grep": "tool_search",
    "find_files": "tool_search",
    "run": "tool_run",
    "edit_file": "tool_edit",
    "write_file": "tool_edit",
    "delete_file": "tool_edit",
}

#: 工具输出在历史里的标记。coding 引擎写的是 `[read_file 结果]`。
_TOOL_RE = re.compile(r"^\s*\[([\w\u4e00-\u9fff]+)\s+结果\]", re.M)

#: 判断一段内容像不像「贴进来的文件内容」（带行号的那种）
_FILE_MARK = re.compile(r"^\s*\d+\s\s", re.M)

#: 历史摘要的标记
_SUMMARY_MARK = re.compile(r"【早前对话摘要】|已清理，省下约")


def classify(role: str, content: str) -> str:
    """给一条消息归类。

    规则都很朴素 —— **宁可粗一点也不要错**。
    归错的后果比归得不够细严重得多：用户会照着错的信息去做决定。
    """
    text = content or ""

    if role == "system":
        if _SUMMARY_MARK.search(text):
            return "summary"
        return "sys_other"

    m = _TOOL_RE.match(text)
    if m:
        return _TOOL_KIND.get(m.group(1).lower(), "tool_other")

    if _SUMMARY_MARK.search(text[:200]):
        return "summary"

    if role == "user" and _FILE_MARK.search(text[:400]):
        return "files"

    return "reply" if role == "assistant" else "history"


@dataclass
class ContextUsage:
    used: int
    window: int
    messages: int = 0
    #: 本次会话累计消耗的 token（含输出）
    session_total: int = 0
    #: 压缩过几次
    compactions: int = 0
    #: 分类明细：类别 -> token 数
    parts: dict[str, int] = field(default_factory=dict)

    @property
    def ratio(self) -> float:
        return (self.used / self.window) if self.window else 0.0

    @property
    def percent(self) -> int:
        return int(round(self.ratio * 100))

    @property
    def level(self) -> str:
        """给 UI 用的档位：ok / warn / critical"""
        compact_at, warn_at, _keep = current_limits()
        if self.ratio >= compact_at:
            return "critical"
        if self.ratio >= warn_at:
            return "warn"
        return "ok"

    @property
    def need_compact(self) -> bool:
        compact_at, _warn, _keep = current_limits()
        return self.ratio >= compact_at

    #: 能单独清掉的分类。共同点是：**模型当时已经读过、已经据此做了判断**，
    #: 原文留着只是为了追溯，删掉不影响任何结论。
    CLEARABLE = ("tool_read", "tool_run", "tool_search", "tool_edit",
                 "tool_other", "files")

    def breakdown(self) -> list[dict]:
        """按分组 + 占比排好的明细，给界面直接渲染。"""
        total = sum(self.parts.values()) or 1
        rows = []

        def emit(group: str, keys):
            sub = [(k, self.parts.get(k, 0)) for k in keys if self.parts.get(k, 0) > 0]
            for key, tokens in sorted(sub, key=lambda kv: -kv[1]):
                rows.append({
                    "group": group,
                    "key": key,
                    "label": PART_LABELS.get(key, key),
                    "tokens": tokens,
                    "percent": round(tokens / total * 100, 1),
                    "share": round(tokens / max(1, self.window) * 100, 1),
                    "clearable": key in self.CLEARABLE,
                })

        for group, keys in PART_GROUPS.items():
            emit(group, keys)

        # 兜底：分类表没覆盖到的（理论上不该有）
        known = {k for ks in PART_GROUPS.values() for k in ks}
        for key, tokens in self.parts.items():
            if key not in known and tokens > 0:
                rows.append({
                    "group": "其他", "key": key,
                    "label": PART_LABELS.get(key, key), "tokens": tokens,
                    "percent": round(tokens / total * 100, 1),
                    "share": round(tokens / max(1, self.window) * 100, 1),
                    "clearable": key in self.CLEARABLE,
                })
        return rows

    def groups(self) -> list[dict]:
        """按分组合计 —— 界面第一屏显示这个，展开才看明细。"""
        acc: dict[str, int] = {}
        for r in self.breakdown():
            acc[r["group"]] = acc.get(r["group"], 0) + r["tokens"]
        total = sum(acc.values()) or 1
        return [
            {"group": g, "tokens": v, "percent": round(v / total * 100, 1),
             "share": round(v / max(1, self.window) * 100, 1)}
            for g, v in sorted(acc.items(), key=lambda kv: -kv[1])
        ]

    def to_dict(self) -> dict:
        return {
            "used": self.used,
            "window": self.window,
            "percent": self.percent,
            "level": self.level,
            "messages": self.messages,
            "session_total": self.session_total,
            "compactions": self.compactions,
            "parts": self.breakdown(),
            "groups": self.groups(),
        }

    def bar(self, width: int = 16) -> str:
        """纯文本进度条。终端和聊天里都能看。"""
        filled = int(round(self.ratio * width))
        filled = max(0, min(width, filled))
        return "█" * filled + "░" * (width - filled)


def window_for(model_id: str, provider_id: str = "") -> int:
    """查模型的上下文窗口。**用户手动设置优先**，查不到给保守默认值。

    为什么要有"手动"这一档：模型清单会过期（窗口被厂商悄悄调了、
    新模型还没收录），而**上限算错的后果是不对称的**——
    算大了：对话早就超限却被截断，用户只看到"它答非所问"；
    算小了：白白触发压缩，白丢历史。
    所以宁可让人自己钉一个值。
    """
    # 1) 用户手动指定（配置里写死，最高优先级）
    try:
        from .config import get_config

        override = int(get_config().ai.context_window_override or 0)
        if override > 0:
            return override
    except Exception as exc:  # noqa: BLE001
        log.debug("读上下文窗口覆盖值失败：%s", exc)

    # 2) 查内置清单
    try:
        from .ai.providers import PRESETS, get_preset

        preset = get_preset(provider_id) if provider_id else None
        if preset is None:
            for p in PRESETS.values():
                if p.find(model_id):
                    preset = p
                    break
        if preset is not None:
            spec = preset.find(model_id)
            if spec is not None:
                return spec.context_window
            return preset.max_output_tokens * 4 if preset.max_output_tokens else 128_000
    except Exception as exc:  # noqa: BLE001
        log.debug("查上下文窗口失败：%s", exc)
    return 128_000


def measure(session, system_prompt: str = "", *, window: int,
            session_total: int = 0, extra: str = "",
            system_parts: dict[str, str] | None = None) -> ContextUsage:
    """算出当前对话占了多少上下文，**并拆出每一类各占多少**。

    ``system_parts`` 是分好段的固定开销，比如::

        {"sys_persona": "...", "sys_profile": "...", "sys_tools": "..."}

    为什么不直接传一坨文本：**「固定开销」往往是隐形大户**，
    用户会以为「我才聊了三句怎么就 30% 了」，答案通常就在这儿。
    分不了段的时候退回 ``extra`` 整体计入。

    注意：工具说明书、项目结构这些是**每轮都要重发的**。
    一份 3000 token 的工具说明，聊 20 轮就是 6 万 token 的累计消耗 ——
    这个是真实花费，值得让用户看见。
    """
    parts: dict[str, int] = {}

    if system_parts:
        for key, text in system_parts.items():
            if text:
                parts[key] = estimate_tokens(text) + PER_MESSAGE_OVERHEAD
    else:
        sys_text = system_prompt or ""
        if extra:
            sys_text = (sys_text + "\n" + extra) if sys_text else extra
        if sys_text:
            parts["sys_other"] = estimate_tokens(sys_text) + PER_MESSAGE_OVERHEAD

    used = sum(parts.values())

    for m in session.history:
        content = m.get("content")
        text = content if isinstance(content, str) else ""
        n = estimate_tokens(text) + PER_MESSAGE_OVERHEAD
        used += n
        parts[classify(m.get("role", ""), text)] =             parts.get(classify(m.get("role", ""), text), 0) + n

    return ContextUsage(
        used=used,
        window=max(1, window),
        messages=len(session.history),
        session_total=session_total,
        compactions=getattr(session, "compactions", 0),
        parts=parts,
    )


def clear_part(session, part: str) -> tuple[int, str]:
    """清掉某一类内容，返回 (清掉的条数, 说明)。

    **只支持清理工具输出和文件内容。** 这两类的共同点是：
    模型当时已经读过、已经据此做了判断，原文留着只是为了追溯，
    删掉不影响任何结论。

    会话历史和系统提示词不给清 —— 删前者等于失忆，
    删后者等于把规矩全扔了。
    """
    # 也允许按大类清（"tool"=所有工具输出）
    if part == "tool":
        targets = {k for k in ContextUsage.CLEARABLE if k.startswith("tool_")}
    elif part in ContextUsage.CLEARABLE:
        targets = {part}
    else:
        return 0, (
            f"「{PART_LABELS.get(part, part)}」不能单独清。\n"
            "能清的是**工具输出**和**文件内容** —— 它们的共同点是"
            "「模型当时已经读过、已经据此做了判断」，删掉不丢结论。\n"
            "对话历史请用「压缩」；人设、档案、技能是固定开销，"
            "要减得去精简档案本身。"
        )

    keep: list[dict] = []
    dropped = 0
    freed = 0
    for m in session.history:
        text = m.get("content") if isinstance(m.get("content"), str) else ""
        if classify(m.get("role", ""), text) in targets:
            dropped += 1
            freed += estimate_tokens(text)
            # 留一行占位，让模型知道「这里原本有东西，被清掉了」——
            # 直接删会让它以为中间那段对话不存在，反而更糊涂
            keep.append({
                "role": m.get("role", "user"),
                "content": f"（{PART_LABELS.get(part, '工具输出')}已清理，省下约 {freed} token）",
            })
            continue
        keep.append(m)

    if not dropped:
        return 0, f"没有可清理的「{PART_LABELS.get(part, part)}」。"

    session.history.clear()
    session.history.extend(keep)
    return dropped, (
        f"清掉了 {dropped} 条{PART_LABELS.get(part, part)}，省下约 {freed:,} token。\n"
        "结论和改动都还在，只是中间过程的原文不留了。"
    )


# ---------------------------------------------------------------- 压缩

_SUMMARY_SYSTEM = """你要把一段对话历史压缩成简报，供后续对话继续使用。

要求：
- **只保留后续还用得上的信息**：用户的目标、已确认的事实、做过的决定、
  未完成的事项、用户明确表达过的偏好
- 用户说过的**硬性要求必须原样保留**，尤其是「思考用中文」「回复用中文」
  「不要做某件事」这类。它们不是背景，是约束，压掉就等于没说过
- 任何密钥、令牌、请求地址一律不写进简报（写「用户提供了授权配置」即可）
- 丢掉：寒暄、重复确认、已经完成且不再相关的细节、工具输出的原始内容
- 用「用户…」「我…」的第三人称陈述，不要对话形式
- 分点写，每条一行，控制在 300 字以内
- 不要写「以下是对历史的总结」这种开场白，直接给内容

如果历史里确实没有值得保留的信息，只输出：无。"""


#: 判定「这其实不是摘要，是兜底文案」的特征。
#:
#: 取自**真实的**兜底文案（``ai/client.py`` 的 ``_unreachable_result`` /
#: ``_offline_result``），不是想象的。漏一个特征等于少一道防线。
#:
#: 为什么需要这张表：``compact()`` 是**唯一会清空用户历史**的地方，
#: 代价完全不对称 —— 误判「失败」只是多占点 token，
#: 误判「成功」是用户说过的话被一段网络提示替换掉，而他完全不知道。
#: 所以宁可多挡。
_BAD_SUMMARY_MARKS = (
    "网络不太顺",
    "没有可用的 API Key",
    "刚试了没调通",
    "已收到",
    "离线模式",
)


#: 压缩后**固定写回历史顶部**的偏好。
#:
#: 用户原话（2026-11-30）：「压缩上下文的时候，不要把『思考用中文』和
#: 『回复用中文』这两条指令压缩掉」。只靠摘要模型「记得保留」是不可靠的 ——
#: 它每次都可能漏。所以这段由代码写死，不参与摘要，也不占用摘要额度。
#: 凭据与请求地址只允许留在供应商配置里，这一条同时守住摘要和工作流。
PINNED_PREFERENCES = (
    "【固定偏好 · 不随压缩丢失】\n"
    "- 思考过程（reasoning）用中文写。\n"
    "- 回复用中文。\n"
    "- 不把 API 密钥、令牌或请求地址写进对话摘要、工作流或验收日志；"
    "它们只在供应商配置里。"
)


def pinned_block() -> str:
    """固定偏好块。压缩写回历史时前置，确保下一轮仍然看得到。"""
    return PINNED_PREFERENCES


async def summarize_history(messages: list[dict]) -> str:
    """让模型把旧历史压成简报。失败时返回空串，由调用方决定怎么办。"""
    from .ai import get_ai

    ai = get_ai()
    if not ai.endpoint.ready or not messages:
        return ""

    # 拼成一段纯文本喂进去，比原样丢消息数组更省 token
    lines = []
    for m in messages:
        role = {"user": "用户", "assistant": "我", "system": "系统"}.get(
            m.get("role", ""), m.get("role", "?")
        )
        content = m.get("content")
        if not isinstance(content, str):
            continue
        text = content.strip()
        if len(text) > 1200:
            text = text[:1200] + "…"
        lines.append(f"{role}：{text}")

    if not lines:
        return ""

    try:
        #>> allow_offline=False 是必须的<<
        # 全部候选模型失败时，`chat()` 默认会返回一段**面向用户的散文**
        #（「我这边网络不太顺…」），而不是抛异常。
        # 以前这里没检查 `res.offline`，于是那段话被当成「摘要生成成功」，
        # `compact()` 的 `if not summary` 拦不住 → **清空历史并写入那段报错文案**。
        # 用户说过的内容就此被一句网络提示替换掉，而且他完全不知道。
        #
        # 内部调用绝不能拿面向用户的兜底文案 —— 它会被当模型输出继续往下走。
        # `compact()` 下面那句「摘要失败时绝不删历史」的执行依赖就在这一行。
        res = await ai.chat(
            [
                {"role": "system", "content": _SUMMARY_SYSTEM},
                {"role": "user", "content": "\n".join(lines)},
            ],
            temperature=0.2,
            max_tokens=600,
            allow_offline=False,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("历史摘要失败：%s", exc, exc_info=True)
        return ""

    # 双保险：就算 allow_offline 没生效，也别把兜底文案当摘要收下。
    if getattr(res, "offline", False):
        log.warning("摘要拿到的���离线兜底文案，丢弃（否则会被当成摘要写进历史）")
        return ""

    out = (res.text or "").strip()
    if not out:
        log.warning("摘要返回空内容，丢弃")
        return ""
    return "" if out in ("无", "（无）", "None") else out


async def compact(session, *, keep_recent: int | None = None,
                  force: bool = False) -> tuple[bool, str]:
    """把旧历史压成一段摘要，保留最近若干条。

    返回 (是否压缩了, 说明)。压缩后 session.compactions 会 +1。

    ``keep_recent`` 不传时读配置（``context.keep_recent``）而不是模块常量 ——
    「保留几条」是使用者的策略，不是我们的。
    """
    if keep_recent is None:
        keep_recent = current_limits()[2]
    hist = list(session.history)
    if len(hist) <= keep_recent + 4:
        if force:
            return False, "对话还短，不需要压缩。"
        return False, ""

    head, tail = hist[:-keep_recent], hist[-keep_recent:]

    summary = await summarize_history(head)
    if not summary:
        # 摘要失败时**不删历史** —— 宁可让它超限报错，
        # 也不能把用户说过的内容无声地丢掉
        return False, "摘要没生成出来（模型不可用？），历史保持原样。"

    # >> 第三道防线：写进历史之前再验一次<<
    # 上面两道（allow_offline=False + 检查 res.offline）都在 summarize_history 里。
    # 但这段代码是**唯一会清空用户历史**的地方，代价不对称：
    # 误判「失败」只是多占点 token，误判「成功」是用户说过的话被删掉。
    # 在这里再挡一道，摘要文本里出现下面这些特征就宁可当作失败。
    # 特征取自真实兜底文案，不是想象的。
    hit = [k for k in _BAD_SUMMARY_MARKS if k in summary]
    if hit:
        log.error("摘要内容命中兜底文案特征 %s，判定为失败，**不删历史**", hit)
        return False, "摘要看起来是模型不可用时说的提示，不是真摘要。历史保持原样。"

    session.history.clear()
    # 摘要先脱敏再入库：模型可能把用户贴过的密钥原样复述出来，
    # 而这条摘要是**唯一会被长期反复读到**的历史记录。
    try:
        from .collab import redact as _redact

        safe_summary = _redact(summary)
    except Exception:  # noqa: BLE001
        safe_summary = summary
    session.history.append({
        "role": "system",
        "content": f"{pinned_block()}\n\n【早前对话摘要】\n{safe_summary}",
    })
    session.history.extend(tail)
    session.compactions = getattr(session, "compactions", 0) + 1
    log.info("上下文已压缩：%d 条 -> 1 条摘要 + %d 条保留", len(head), len(tail))

    return True, f"已把 {len(head)} 条较早的对话压成摘要，保留最近 {len(tail)} 条。"


def format_usage(usage: ContextUsage, *, label: str = "上下文") -> str:
    """给用户看的一行用量说明。走 textfmt 的排版习惯。"""
    from .textfmt import pad

    line = (
        f"{label}  {usage.bar()}  {usage.percent:>3}%"
        f"   {usage.used:,} / {usage.window:,} token"
    )
    extra = [f"历史 {usage.messages} 条"]
    if usage.compactions:
        extra.append(f"已压缩 {usage.compactions} 次")
    if usage.session_total:
        extra.append(f"本次累计 {usage.session_total:,}")
    return line + "\n" + pad("", 2) + "   ".join(extra)


__all__ = [
    "COMPACT_AT",
    "current_limits",
    "reset_limits_cache",
    "WARN_AT",
    "ContextUsage",
    "_BAD_SUMMARY_MARKS",
    "compact",
    "estimate_tokens",
    "format_usage",
    "measure",
    "messages_tokens",
    "summarize_history",
    "window_for",
]
