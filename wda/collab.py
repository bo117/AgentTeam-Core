"""协作方式：主管定方向，员工干活，共享分层。

用户 2026-11-23 的原话：
    「哪些上下文是要共享、哪些不要共享，这个政策要能决定整个 Agent 的走向。
      跟我们对话那个主 Agent 相当于是主管，我们相当于是 CEO，他们相当于是干活的。」

所以这里不是一个「多 Agent 让它们自由发挥」的开关，而是一份**服务端执行的合同**：

    用户 = CEO        只决定目标和取舍，不参与调度
    主 Agent = 主管   代表 CEO 定方向、拆活、定共享范围、验收
    板块员工 = 执行者  只在被指派的板块内干活，不能改方向、不能扩范围

共享分三类，由主管每次派活时显式选，模型不能扩大：

    approved（默认）  总目标 + 验收标准 + 已批准决策/事实 + 已审阅结论 + 产物路径
    brief             只给总目标 + 验收标准 + 本次任务说明，不看团队白板
    none              只给这一件活，结果只回主管，不进白板

无论哪一档，以下东西**永远不共享**（服务端保证，不靠提示词自觉）：

    · 推理过程 / 思维链        A 的猜测不能变成 B 的前提
    · 工具原始输出 / 日志      噪声大，且常带路径与凭据
    · 草稿 / 中间尝试          没做完的东西不该被当成事实
    · 未审阅的员工结论         这是本模块存在的核心理由，见 ``ContextBus`` 的 status
    · 凭据 / 密钥 / 授权码     写黑板前统一脱敏，见 :func:`redact`
"""

from __future__ import annotations

import re

#: 主管可选的共享档位。**只有这三个**，没有「全部共享」。
SHARE_APPROVED = "approved"
SHARE_BRIEF = "brief"
SHARE_NONE = "none"
SHARE_MODES = (SHARE_APPROVED, SHARE_BRIEF, SHARE_NONE)
SHARE_LABEL = {
    SHARE_APPROVED: "已批准事实",
    SHARE_BRIEF: "只给目标",
    SHARE_NONE: "互不共享",
}
SHARE_HELP = (
    "approved=共享已批准的事实/决策/已审结论/产物（默认）；"
    "brief=只给总目标和验收标准，不看团队白板；"
    "none=各干各的，结果只回主管，不进白板"
)


def normalize_share(value: object) -> str:
    """把模型/配置给的档位收窄到三个合法值。

    不认识的值直接报错，不猜、不退回默认 —— 猜错的代价是
    「我说了别共享，它还是把结论广播出去了」，而用户事后看不出来。
    """
    raw = str(value or "").strip().lower()
    if not raw:
        return SHARE_APPROVED
    if raw not in SHARE_MODES:
        raise ValueError(f"共享档位只能是 {SHARE_HELP}，收到的是「{raw}」")
    return raw


#: 常见凭据形态。宁可多脱敏，也不让密钥以「事实」的名义躺在白板上。
_SECRET_TOKEN = re.compile(
    r"(?i)\b("
    r"sk-[A-Za-z0-9_-]{10,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r")\b"
)
_CRED_PAIR = re.compile(
    r"(?i)((?:api[_ -]?key|access[_ -]?token|refresh[_ -]?token|secret|password|passwd"
    r"|授权码|私钥|client[_ -]?secret)\s*[:=：]\s*)([^\s，,；;]{4,})"
)
_BEARER = re.compile(r"(?i)(bearer\s+)([A-Za-z0-9._~+/=-]{8,})")


def redact(text: object) -> str:
    """写黑板前脱敏。返回新字符串，不改原文。"""
    out = str(text or "")
    out = _SECRET_TOKEN.sub("***", out)
    out = _CRED_PAIR.sub(r"\1***", out)
    out = _BEARER.sub(r"\1***", out)
    return out


def contract_block() -> str:
    """给主 Agent 的角色合同。每轮都带，约 250 token。"""
    return "\n".join([
        "## 你是主管：用户是 CEO，板块员工是执行者",
        "- 方向由你定：目标、范围、先后、验收标准、要不要加板块，都是你的决定；",
        "  板块员工只在你给的范围里干活，**不能替你改目标，也不能自己扩大范围**。",
        "- 拆活时把「做到什么算完」写清楚（done_when）；审阅按它判，不按员工自己说「完成了」。",
        "- 能自己做的别派；一块能做完的别开三块。每多开一块都是钱和时间，"
        "而且多块之间更容易做重复。",
        "- 员工未经审阅的结论默认只是「汇报」，**不是团队事实**，不能让别的板块拿它当前提；",
        "  只有审阅通过的结论才会进团队白板。",
        "- 员工提出「要改方向 / 要加人 / 要扩权」时，那是请示，不是决定：由你判断，",
        "  涉及用户目标的改动要回来问 CEO，不要顺着员工的建议直接改。",
        "- 你自己的推理过程也不用广播给员工：给他们的只有目标、约束、已批准的事实和产物路径。",
    ])


def worker_block() -> str:
    """给板块员工的边界。附加在员工上下文里，防止它自封合伙人。"""
    return "\n".join([
        "## 你是执行者，不是方向决策者",
        "- 只做这一次被指派的板块任务，按 done_when 交付；不要顺手扩范围、改目标或替别的板块做决定。",
        "- 需要改方向、加资源、放宽权限时，写进汇报或提问交给主管，不要自行执行。",
        "- 你的推理过程、工具原始输出和草稿属于本板块私有，不要当成团队共享内容复述。",
        "- 你看到的团队事实只来自白板上已批准的条目；你自己的结论在被审阅通过前不算团队事实，",
        "  也不要去改别人的结论。",
    ])


def describe_share(mode: str) -> str:
    """给结果/界面看的一行共享策略。"""
    mode = normalize_share(mode)
    return {
        SHARE_APPROVED: "共享已批准事实：总目标、验收标准、已批准决策、已审阅结论、产物路径；不共享推理与草稿",
        SHARE_BRIEF: "只给总目标与验收标准：本次执行不注入团队白板；审阅通过的结论和产物仍会入板",
        SHARE_NONE: "互不共享：员工只收到这一件活，结果只回主管，不进白板",
    }[mode]


__all__ = [
    "SHARE_APPROVED", "SHARE_BRIEF", "SHARE_LABEL", "SHARE_MODES", "SHARE_NONE",
    "contract_block", "describe_share", "normalize_share", "redact", "worker_block",
]
