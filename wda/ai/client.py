"""AI 客户端：统一走 OpenAI 兼容协议，原生适配 DeepSeek / 商汤日日新。

设计要点
--------
1. **单客户端多供应商**：换供应商只改 config，不改代码。
2. **参数自适应**：部分端点不认 ``max_tokens``（要 ``max_completion_tokens``），
   命中 400 时自动改写重试，用户无感。
3. **降级链**：主模型 -> fallback_models -> 离线规则兜底。
   任何一层成功即返回，保证 Agent 永不因为网络问题哑掉。
4. **首响预算**：调用方可以拿到 ``latency``，用于验证「微信 3 秒内响应」指标。
"""

from __future__ import annotations

import asyncio
import html
import json
import re
import time
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

# httpx 故意**不在这里 import** —— 实测它要 0.28 秒，而离线模式下根本用不到。
# 改在真正发请求时按需加载（见 _http / _post_with_retry），
# 这样「双击启动」能少等一截。
#
# 这个文件开了 `from __future__ import annotations`，所以下面那些
# `httpx.AsyncClient` 注解都是字符串、运行时不求值，不加导入也不会报错。

from ..config import get_config
from ..logging_setup import get_logger
from .model_profile import (
    JSONStyle,
    extract_reasoning,
    json_instruction,
    normalize_messages,
    normalize_tools,
    profile_for,
)
from .providers import ProviderPreset, ResolvedEndpoint, get_preset, resolve_endpoint

log = get_logger("ai")

Message = dict[str, Any]

#: 推理模型的最小输出预算。取值依据：实测 glm-5.2 处理一份 400 字故障报告，
#: 思考稳定在 650–900 token，正文 150–400 token。3000 留了一倍余量，
#: 又不至于让普通请求的账单翻倍（只有 reasoning_heavy 的模型才会用到）。
_REASONING_TOKEN_FLOOR = 3000

#: 一次请求被截断到「几乎没正文」时，抬预算重试用到的输出上限。
#: 只给推理模型留思考余量，不是让它写长文；端点上限更低时按端点来。
_TRUNCATE_RETRY_TOKENS = 16384

#: 低于这个预算的调用视为「探测」，被截断也不重试（健康检查就是 16）。
_TRUNCATE_RETRY_MIN_BASE = 256
_MODEL_OVERRIDE: ContextVar[str] = ContextVar("wda_model_override", default="")


@contextmanager
def model_scope(name: str):
    token = _MODEL_OVERRIDE.set(str(name or "").strip())
    try:
        yield
    finally:
        _MODEL_OVERRIDE.reset(token)


class AIError(RuntimeError):
    """AI 调用彻底失败（含降级链全部失效）。"""

    def __init__(self, message: str, *, retryable: bool | None = None,
                 hint: str = "") -> None:
        super().__init__(message)
        self.retryable = retryable
        self.hint = hint


class _StreamUnsupported(RuntimeError):
    """端点不支持流式（或 stream_options），触发非流式回退。"""


@dataclass
class ChatResult:
    text: str
    model: str = ""
    provider: str = ""
    latency: float = 0.0
    #: 是否走了离线兜底
    offline: bool = False
    usage: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    #: 原生 function calling 的结果（若请求带了 tools）。
    #: 每项：{"id":..., "name":..., "args": {...}}；空列表 = 模型没调工具。
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    #: 推理模型的思考内容（`reasoning_content`）。
    #:
    #: >> 这个字段必须真的有<<
    #: 前端要显示的「思考过程」全靠它。缺了它，
    #: `getattr(res, "reasoning", "")` 会**静默返回空串** ——
    #: 不报错，事件照发，只是 text 永远是空的。
    #: 用户看到的现象是「思考块一直显示『正在想…』但点开什么都没有」，
    #: 而排查方向会全部跑到前端上去 —— 真因在数据源这一层。
    reasoning: str = ""
    #: **回复是不是被截断了。**
    #:
    #: 流式响应没收到 ``finish_reason`` 就结束（超时、连接断、服务端异常）时，
    #: 收到的半截内容会以正常结束的形态返回 —— 下游当完整回复处理，
    #: 用户看到的是「结论说一半没了」或者被拼接的乱码，
    #: 排查方向会全跑到渲染层去，而真因在传输层。
    #:
    #: 有这个字段，上层才能明确告诉用户「这次没说完」，
    #: 而不是把半截当结论。
    truncated: bool = False
    #: 截断原因（能说给人听的那种，不是技术术语）
    trunc_reason: str = ""
    #: 截断时收到了多少字 —— 用来让用户知道「收到了一半还是几乎没收到」
    received_chars: int = 0


# ------------------------------------------------------------------ 工具


def strip_code_fence(text: str) -> str:
    """剥掉 ```json ... ``` 包裹。模型很爱加这层壳。"""
    t = text.strip()
    m = re.match(r"^```(?:[a-zA-Z0-9_+-]*)\s*\n(.*?)\n?```$", t, re.DOTALL)
    if m:
        return m.group(1).strip()
    return t


def _prune_tool_outputs(messages: list[Message], limit: int = 6000) -> list[Message]:
    """发给模型前，把超长工具回执裁成「头一半 + 尾一半」。

    对应 DSH 的 tool-result-pruner：一条 `dir` / 日志 / 网页正文动辄几万字，
    真正有用的通常是开头（结构）和结尾（结论/报错），中间那段最占地方。
    **只改发给模型的副本，不改会话历史** —— 用户回头看轨迹时仍是全文。
    """
    out: list[Message] = []
    for msg in messages:
        role = str(msg.get("role") or "")
        content = msg.get("content")
        if role in ("tool", "function") and isinstance(content, str) and len(content) > limit:
            keep = limit // 2
            msg = dict(msg)
            msg["content"] = (content[:keep]
                              + f"\n…（工具输出过长，已裁剪；原文 {len(content)} 字）…\n"
                              + content[-keep:])
        out.append(msg)
    return out


def _append_hint(messages: list[Message], hint: str) -> list[Message]:
    """把一段约束挂到最后一条消息末尾。

    为什么不新造一条 system / user：
    多一条消息会让部分模型的 chat template 失效（尤其是只接受
    「system + 单轮 user」的部署），而复用最后一条 user 的末尾
    在任何协议下都成立 —— 它只是那段文字的一部分。
    """
    if not hint or not messages:
        return list(messages)
    out = [dict(m) for m in messages]
    last = out[-1]
    content = last.get("content")
    if isinstance(content, str):
        last["content"] = f"{content}\n\n{hint}"
    elif isinstance(content, list):
        # 多模态：追加一个 text 块，不动原有图片块
        last["content"] = list(content) + [{"type": "text", "text": hint}]
    else:
        last["content"] = hint
    return out


def extract_json(text: str) -> dict[str, Any]:
    """从模型输出里抠出 JSON 对象。

    >> 2026-11-17 换成强韧性实现 <<
    旧版只有三招：直解 → 去围栏 → 取首尾花括号。真实日志里 12 种畸形格式
    能扛住 4 种，剩下 8 种直接抛「模型未返回可解析的 JSON」——
    用户看到的是整个任务失败，而真因只是多了一个尾逗号。

    现在委托给 :mod:`wda.ai.json_resilient`，它逐级修复围栏、尾逗号、单引号、
    中文引号、Python 字面量、裸换行、注释、截断括号。**修复过程会记日志**，
    否则永远不知道线上模型退化成了什么样。

    语义不变：拿不到 dict 就抛 ValueError，不返回空 dict。
    """
    from .json_resilient import JSONRepairError, loads_lenient

    try:
        obj, repaired = loads_lenient(text)
    except JSONRepairError as exc:
        raise ValueError(f"模型未返回可解析的 JSON：{str(exc)[:300]}\n原文：{text[:300]}") from None

    if repaired:
        # 只在真修过时记，纯合法 JSON 走不到这里，不刷日志
        log.warning("JSON 靠修复才解析成功（%s）：%s", "、".join(repaired), text[:160])

    if isinstance(obj, dict):
        return obj
    if isinstance(obj, list):
        for item in obj:
            if isinstance(item, dict):
                return item
        raise ValueError(f"模型返回的 JSON 数组里没有对象：{str(obj)[:300]}")
    raise ValueError(f"模型返回的 JSON 顶层不是对象（是 {type(obj).__name__}）")


def _text_tool_calls(text: str, tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """恢复模型把工具调用写成 XML 文本的情况，只接受本次清单里的工具。"""
    valid: dict[str, str] = {}
    for tool in tools or []:
        name = str((tool.get("function") or {}).get("name") or "").strip()
        if name:
            valid[name] = name
            valid[name.replace(".", "_")] = name
    pattern = re.compile(
        r"<(?:[\w-]+:)?invoke\b(?P<attrs>[^>]*)(?:/\s*>|>(?P<body>.*?)</(?:[\w-]+:)?invoke\s*>)",
        re.S | re.I,
    )
    function_pattern = re.compile(
        r"<(?:[\w-]+:)?function\s*=\s*[\"']?([^\"'>\s]+)[^>]*>"
        r"(.*?)</(?:[\w-]+:)?function\s*>", re.S | re.I,
    )
    param_patterns = (
        re.compile(r"<(?:[\w-]+:)?parameter\b[^>]*\bname=[\"']([^\"']+)[\"'][^>]*>"
                   r"(.*?)</(?:[\w-]+:)?parameter\s*>", re.S | re.I),
        re.compile(r"<(?:[\w-]+:)?parameter\s*=\s*[\"']?([^\"'>\s]+)[\"']?[^>]*>"
                   r"(.*?)</(?:[\w-]+:)?parameter\s*>", re.S | re.I),
    )
    found: list[tuple[str, str]] = []
    for match in pattern.finditer(str(text or "")):
        name_match = re.search(r"\bname=[\"']([^\"']+)[\"']", match.group("attrs") or "", re.I)
        if name_match:
            found.append((name_match.group(1), match.group("body") or ""))
    for match in function_pattern.finditer(str(text or "")):
        found.append((match.group(1), match.group(2) or ""))
    calls: list[dict[str, Any]] = []
    for index, (raw_name, body) in enumerate(found):
        name = valid.get(raw_name.strip()) or valid.get(raw_name.strip().replace("functions.", ""))
        if not name:
            continue
        args: dict[str, Any] = {}
        for param_pattern in param_patterns:
            for param in param_pattern.finditer(body):
                value = html.unescape(param.group(2)).strip()
                try:
                    args[param.group(1)] = json.loads(value)
                except (ValueError, TypeError):
                    args[param.group(1)] = value
        if not args and body.strip().startswith("{"):
            try:
                parsed = json.loads(body.strip())
                if isinstance(parsed, dict):
                    args = parsed
            except ValueError:
                pass
        calls.append({"id": f"text_call_{index}", "name": name, "args": args})
    return calls


def build_image_content(text: str, image_urls: list[str]) -> list[dict[str, Any]]:
    """构造多模态 content 块（DeepSeek V4.1-Flash 与 SenseNova 6.8 都支持）。"""
    blocks: list[dict[str, Any]] = []
    for url in image_urls:
        blocks.append({"type": "image_url", "image_url": {"url": url}})
    blocks.append({"type": "text", "text": text})
    return blocks


def _is_retryable(exc: Exception) -> bool:
    """这个错误值不值得退避重试。

    判据从**文案**里认状态码 —— 流式路径只能在拿到 HTTP 状态码时
    构造 AIError 文案，没法再挂属性。文案是我们自己写的，格式稳定，
    所以认它比改一大圈签名便宜。

    重试：429 限流、5xx 服务端错误、网络瞬断。
    不重试：401/403 鉴权、402 余额、400 请求本身不对 ——
    再试一百次也一样，白白拖慢（用户看着界面一直转更烦）。
    """
    if isinstance(exc, AIError) and exc.retryable is not None:
        return exc.retryable
    text = str(exc)
    if "HTTP 401" in text or "HTTP 403" in text or "HTTP 402" in text:
        return False
    if "HTTP 400" in text:
        return False
    return ("429" in text or "HTTP 5" in text
            or "连接" in text or "超时" in text or "timed out" in text.lower())


def ai_error_hint(exc: Exception) -> str:
    """把模型错误翻译成下一步动作，不把鉴权失败误导成限流。"""
    text = str(exc)
    if "HTTP 401" in text or "HTTP 403" in text or "鉴权失败" in text:
        return ("这是鉴权失败，不会自动重试。请到设置页重新创建或粘贴 API Key，"
                "并确认 Base URL 与 Key 属于同一平台。")
    if "HTTP 402" in text or "余额" in text or "配额不足" in text:
        return "这是余额或配额不足，不会自动重试。请到供应商控制台检查额度。"
    if any(code in text for code in ("HTTP 400", "HTTP 404", "HTTP 422")):
        return "这是请求参数或模型 ID 不匹配，不会自动重试。请检查 Base URL、模型 ID 和协议。"
    if getattr(exc, "hint", ""):
        return str(exc.hint)
    if _is_retryable(exc):
        return "这类网络、限流或服务端错误可重试；仍失败时再检查供应商状态。"
    return "请根据上方原始原因修正配置或请求；本次没有自动重试。"


async def _paced_lines(
    lines: Any,
    *,
    started_at: float,
    idle: float,
    total: float,
    seen: Callable[[], int],
) -> Any:
    """转发 SSE 行，同时守住两条时间线。

    >> 为什么要单独包一层 <<
    ``cfg.timeout``（90s）是 httpx 的**单次读超时**，对流式来说它只保证
    「一行最多等 90s」，既不管首字节来得多慢，也不管总共能吐多久：
    一边卡一边吐可以把一轮拖到十几分钟，界面上看着就是「死在那儿了」
    —— 不报错、不结束、也不知道还要不要等。用户原话：「经常会卡死」。

    两条线分开管，是因为**处理办法不一样**：
      · 两行之间空太久（idle）→ 大概率是网络或端点打了个小盹，
        值得让上层退避重试，所以文案里带「超时」二字（``_is_retryable`` 认它）；
      · 整轮总时长用完（total）→ 预算真没了，再重试只是把用户多晾一会儿，
        所以文案刻意避开「超时/连接/429」这些会被判成可重试的字眼。

    >> 掐断时不保留半截正文 <<
    正文吐一半被切断，如果把这半截当答案交上去，看起来像「模型坏了 /
    渲染坏了」，而真因是超时 —— 2026-10-14 那次「回答变成一堆乱码」
    就是这么绕远的。所以这里一律抛错，让上层走重试或降级。
    """
    import httpx

    ait = lines.__aiter__()
    got_any = False
    while True:
        spent = time.perf_counter() - started_at
        if spent > total:
            raise AIError(
                f"这轮回答累计 {spent:.0f}s 仍没说完（已产出 {seen()} 字），"
                f"已达整轮上限 {total:.0f}s，主动掐断"
            )
        try:
            line = await ait.__anext__()
        except StopAsyncIteration:
            return
        except httpx.TimeoutException as exc:
            head = "还没等到模型第一个字" if not got_any else "中途停住没再吐字"
            raise AIError(
                f"读取模型响应超时：{idle:.0f}s 没有任何返回（{head}，"
                f"已产出 {seen()} 字）"
            ) from exc
        got_any = True
        yield line


# ------------------------------------------------------------------ 离线兜底


_OFFLINE_RULES: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"(你好|您好|hi|hello|在吗|在么)", re.I),
        "在的，我在。\n\n（当前处于离线模式：没有配置可用的 API Key，"
        "只能做规则应答。到电脑上把 配置/配置.yaml 里的 ai.api_key 填上就能正常聊天了。）",
    ),
    (
        re.compile(r"(帮助|help|怎么用|咋用|能做什么)", re.I),
        "【离线模式】可用命令：\n"
        "· 帮助 / 状态 / 模式\n"
        "· 截图 / 查看文件 <路径> / 运行 <命令>\n"
        "· 填上 API Key 后即可解锁情感陪伴与办公模式。",
    ),
]


class _OfflineBrain:
    """没有 Key 时的兜底，保证「项目能跑起来」而不是一片报错。

    >> 这个类只有一个调用场景：端点确实没就绪（真的没填 Key）<<
    调用前必须先分清「没配置」和「配置了但这次调不通」——
    两者天差地远，而**报错文案不能说错**：
    用户明明填了 Key，却看到「没有配置可用的 API Key」，
    他会去找一个根本不存在的问题（重填 Key、重启、改配置），
    而真因（超时/网络/模型侧）被藏起来了。
    这比报错本身更费时间。
    """

    @staticmethod
    def reply(messages: list[Message]) -> str:
        last = ""
        for m in reversed(messages):
            if m.get("role") == "user":
                c = m.get("content")
                last = c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)
                break
        for pat, ans in _OFFLINE_RULES:
            if pat.search(last):
                return ans
        head = last[:60].replace("\n", " ")
        return (
            f"收到：「{head}{'…' if len(last) > 60 else ''}」\n\n"
            "不过我现在是**离线模式**——没有可用的 API Key，"
            "只能确认消息已经到达电脑端，没法真正理解内容。\n\n"
            "去电脑上编辑 `配置/配置.yaml`：\n"
            "```yaml\nai:\n  provider: deepseek   # 或 sensenova\n  api_key: sk-xxxx\n```\n"
            "填好重启即可。"
        )

    @staticmethod
    def unreachable_reply(messages: list[Message], reason: str) -> str:
        """**配置是好的，但这次没调通** —— 与「离线」是两回事。

        这条的措辞是刻意选的：
          · 不说「离线」「没填 Key」（那是另一回事，说错比不说更糟）
          · 不抛长串堆栈（用户看不懂，也不该由他处理）
          · 说清「刚才试了、没成」和「不是你配置错了」——
            这样用户知道该等一会儿再试，而不是去改配置
        """
        last = ""
        for m in reversed(messages):
            if m.get("role") == "user":
                c = m.get("content")
                last = c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)
                break
        head = last[:40].replace("\n", " ")
        # >> 原因不能是空的<<
        # 实测踩过：`extract_json` 抛的 ValueError 带**空消息**，
        # 于是 `str(exc)` 是空串，文案变成
        #   「原因：」
        #   「你的 API Key 是配好的…」
        # 看着像渲染坏了，其实是异常本身没带信息。
        # 一个空白的「原因」比不给更让人困惑 ——
        # 用户会以为是程序出错。
        # 所以：有类型名就用类型名兜底，并说清这是哪一类。
        raw = re.sub(r"\s+", " ", str(reason)).strip()
        if not raw:
            raw = type(reason).__name__ if reason is not None else "未知原因"
            if raw in ("ValueError", "JSONDecodeError"):
                # 这个类型在chat_json 路径上的唯一来源是「模型没按 JSON 格式回」
                raw = ("模型返回的内容不是预期的格式（它可能答得太随意，"
                       "或者超时只回了半句）")
            else:
                raw = f"{raw}（没有更具体的说明）"
        # >> 限流要说清「等多久」，别让用户干等或者反复重试<<
        # 429 有两种可能：配额用完（等一会儿就好）、
        # 或者每分钟请求数超了（**等一分钟**，重试没用）。
        # 不分清的话用户会一直重试，越试越不通。
        if "429" in raw or "rate_limit" in raw:
            return (
                f"「{head}{'…' if len(last) > 40 else ''}」这条我刚试了，"
                "服务方说**请求太频繁**，暂时不接。\n\n"
                f"原话：{raw[:100]}\n\n"
                "**这不是你的配置问题，Key 也是好的。** "
                "如果是每分钟次数超了，等一分钟再发一次就行；"
                "要是配额用完了，得等到它重置。"
            )
        detail = raw[:120]
        return (
            f"「{head}{'…' if len(last) > 40 else ''}」这条我刚试了，没调通。\n\n"
            f"原因：{detail}\n\n"
            "**你的 API Key 是配好的，不用重填。** "
            "这种一般是网络抖动或服务端忙，等一会儿再说一次就行。"
        )


# ------------------------------------------------------------------ 客户端


class AIClient:
    def __init__(self, endpoint: ResolvedEndpoint | None = None, *, protocol: str = "") -> None:
        cfg = get_config()
        self.cfg = cfg.ai
        self.endpoint = endpoint or resolve_endpoint(cfg.ai)
        self.preset: ProviderPreset = get_preset(self.endpoint.provider_id)
        #: 原生 Anthropic 协议（/v1/messages）。OpenAI 兼容端点不走这条。
        #: 单独指定的连接不继承主线协议。
        proto = str(protocol or getattr(cfg.ai, "protocol", "") or "").strip().lower()
        self._is_anthropic = (proto == "anthropic") or (
            proto not in ("openai",)
            and "anthropic" in str(getattr(self.endpoint, "base_url", "") or "").lower())
        self._client: httpx.AsyncClient | None = None
        #: 调过的端点“脾气”记录（是否接受 max_tokens）
        self._use_max_completion_tokens = self.endpoint.provider_id.startswith("sensenova") or (
            self.endpoint.provider_id == "openai" and self.endpoint.model.startswith("gpt-5"))
        self.stats = {"calls": 0, "failures": 0, "offline": 0, "total_latency": 0.0}
        #: 累计 token 消耗。用于控制台显示「这次会话烧了多少」
        self.usage_total: dict[str, int] = {"prompt": 0, "completion": 0, "total": 0}
        #: 流式"脾气"：None = 未知；试过一次就记住，避免每次都先失败一遍
        self._stream_ok: bool | None = None
        #: 原生 tools 不被支持时记住，之后不再白试（老端点常见）
        self._tools_unsupported = False
        #: 最近一次调用的精确统计（TTFT / 生成速度 / 缓存命中），用量面板直接读
        self.last_stats: dict[str, Any] = {}
        #: 最近 20 次的统计（看趋势）
        self.recent_stats: deque[dict] = deque(maxlen=20)
        #: 最近一次调用的思考过程（推理模型才有），随回复折叠展示
        self.last_reasoning: str = ""
        #: 被用量反推出来的推理模型（名字认不出时靠这个兜）
        self._reasoning_models_suspected: dict[str, bool] = {}

    # -------------------------------------------------------------- 生命周期

    async def _http(self):
        # 同上：httpx 按需导入，不进模块顶层
        import httpx

        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.cfg.timeout, connect=10.0),
                headers={
                    "Authorization": f"Bearer {self.endpoint.api_key}",
                    "Content-Type": "application/json",
                },
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
            )
        return self._client

    async def aclose(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    # -------------------------------------------------------------- 主入口

    async def chat(
        self,
        messages: list[Message],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
        model: str | None = None,
        allow_offline: bool | None = None,
        tools: list[dict[str, Any]] | None = None,
        on_reasoning: Callable[[str], Any] | None = None,
        reasoning_effort: str | None = None,
        thinking: bool | None = None,
    ) -> ChatResult:
        """发一次对话请求，自带降级链与重试。

        ``tools`` 传 OpenAI 兼容的 function calling 规格（``{"type":"function",
        "function":{...}}``）。传了就发给接口，模型会用原生 tool_calls
        而不是"输出 JSON 文本让我们猜"。

        >> ``on_reasoning``：思考内容的实时回调<<
        推理模型的思考是一个**很长的等待**（有的几十秒）。
        而思考内容原来只在**全部结束后**一次性塞进 ``ChatResult.reasoning``，
        所以等待期间界面上什么都没有 ——
        用户原话「看不到执行过程就不敢让它跑」（2026-10-14），
        而「等它想」这一段恰恰是最需要看见的。

        传了这个回调，每收到一段思考增量就调一次（参数是**累计到目前的全文**）。
        不传 = 行为和以前完全一样，不影响任何现有调用点。
        """
        allow_offline = self.cfg.allow_offline_fallback if allow_offline is None else allow_offline

        if not self.endpoint.ready:
            if allow_offline:
                return self._offline_result(messages)
            raise AIError(
                "AI 端点未就绪：缺少 API Key 或 base_url。\n"
                f"请编辑 配置/配置.yaml 里的 ai.api_key（provider={self.endpoint.provider_label}）。"
            )

        # 套餐额度是硬闸门：额度为 0 表示不限；配置了额度且已用完时，
        # 不再向供应商发请求，避免「账单已经超了还在继续烧」。
        try:
            from ..usage import QuotaExceeded, check_quota

            check_quota()
        except QuotaExceeded as exc:
            raise AIError(str(exc), retryable=False) from None

        candidates: list[str] = [model or _MODEL_OVERRIDE.get() or self.endpoint.model]
        for m in self.cfg.fallback_models:
            if m and m not in candidates:
                candidates.append(m)

        warnings = list(self.endpoint.warnings)
        last_err: Exception | None = None

        for idx, cand in enumerate(candidates):
            try:
                res = await self._call(
                    messages,
                    model=cand,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    json_mode=json_mode,
                    warnings=warnings if idx == 0 else [],
                    tools=tools,
                    on_reasoning=on_reasoning,
                    reasoning_effort=reasoning_effort,
                    thinking=thinking,
                )
                return await self._retry_if_emptied(
                    res, messages, model=cand, temperature=temperature,
                    max_tokens=max_tokens, json_mode=json_mode, tools=tools,
                    on_reasoning=on_reasoning, reasoning_effort=reasoning_effort,
                    thinking=thinking,
                )
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                log.warning("模型 %s 调用失败：%s", cand, exc)
                if idx + 1 < len(candidates):
                    warnings.append(f"模型 {cand} 失败，回退到 {candidates[idx + 1]}。")

        self.stats["failures"] += 1
        if allow_offline:
            # >> 全部候选都失败 ≠ 没有 Key <<
            # 这两条路径原来共用 _offline_result，于是「网络超时」
            # 会被报成「你没有配置 API Key」—— 用户明明填了，
            # 却被引导去改一个本来正确的地方。这是**报错文案说谎**，
            # 比报错本身更费时间（用户找不到真因）。
            r = self._unreachable_result(messages, last_err)
            r.warnings = warnings + [f"全部模型调用失败：{last_err}"]
            return r
        raise AIError(
            f"AI 调用失败（已尝试 {candidates}）：{last_err}",
            retryable=_is_retryable(last_err) if last_err is not None else False,
            hint=str(last_err.hint) if isinstance(last_err, AIError) else "",
        )

    async def chat_text(self, messages: list[Message], **kw: Any) -> str:
        return (await self.chat(messages, **kw)).text

    async def _retry_if_emptied(self, res: ChatResult, messages: list[Message],
                                **kw: Any) -> ChatResult:
        """被输出上限截断到几乎没有正文时，抬预算再要一次。

        实测（2026-11-30，deepseek-v4.1-flash-1017）：``ai.max_tokens`` 是 2048，
        推理模型先花 31 个 token 思考就被判 length，正文 0 字 ——
        **请求是成功的**，上层拿到的是一段空回复，主管这一轮因此没有终态。
        这类故障不会报错、不会重试，只会让用户觉得「它卡住了」。

        策略：正文不足 40 字就按 4 倍（至少 16384）抬一次预算重试；
        抬不动（端点上限本来就低）或重试失败就保留原结果，
        让上层带着 ``truncated`` 如实说「这次没说完」，绝不假装完整。
        """
        body = (res.text or "").strip()
        if not res.truncated or len(body) >= 40 or getattr(res, "tool_calls", None):
            return res
        current = int(kw.get("max_tokens") or self.cfg.max_tokens or 0)
        # 健康检查这类**故意**只给 16 个 token 的探测调用不算「被截断」：
        # 它本来就不要正文，抬到 16384 只是白花钱、还容易撞限流。
        if 0 < current < _TRUNCATE_RETRY_MIN_BASE:
            return res
        ceiling = int(self.preset.max_output_tokens or 0)
        bump = min(max(current * 4, _TRUNCATE_RETRY_TOKENS), ceiling or current * 4)
        if bump <= current:
            return res
        log.warning("回复被截断（正文 %d 字），把 max_tokens 从 %s 提到 %s 重试一次",
                    len(body), current, bump)
        try:
            retry = await self._call(messages, **{**kw, "max_tokens": bump, "warnings": []})
        except Exception as exc:  # noqa: BLE001
            log.warning("抬预算重试失败，保留原结果：%s", exc)
            return res
        if len((retry.text or "").strip()) <= len(body):
            return res
        retry.warnings = list(res.warnings) + [
            f"首次回复被输出上限截断，已把上限从 {current} 提到 {bump} 重试。"]
        model_name = str(kw.get("model") or self.endpoint.model)
        self._reasoning_models_suspected[model_name] = True
        return retry

    async def chat_json(
        self,
        messages: list[Message],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        thinking: bool | None = None,
    ) -> dict[str, Any]:
        """要结构化结果。失败时抛 ValueError，由调用方决定兜底。

        >> 内部调用绝不能拿到「面向用户」的兜底文案<<
        这个方法目前只有路由在用。路由失败时的正确做法是
        **按规则回退**（`router.py` 的 except 分支就是这么写的）。

        以前这里允许 offline 兜底，于是路由超时 →
        拿到一句「在的，我在。（离线模式…）」→
        当成模型回答去解析 JSON → 报「模型未返回可解析的 JSON」
        → 回退规则。绕了一大圈，**最后用户看到的是那句离线文案**，
        而模型其实答了、只是慢了几秒。
        一句话本来该内部消化，结果直接糊到了用户脸上。
        """
        res = await self.chat(messages, temperature=temperature, json_mode=True,
                              model=model, max_tokens=max_tokens, allow_offline=False,
                              thinking=thinking)
        return extract_json(res.text)

    # -------------------------------------------------------------- 内部

    async def _call(
        self,
        messages: list[Message],
        *,
        model: str,
        temperature: float | None,
        max_tokens: int | None,
        json_mode: bool,
        warnings: list[str],
        tools: list[dict[str, Any]] | None = None,
        on_reasoning: Callable[[str], Any] | None = None,
        reasoning_effort: str | None = None,
        thinking: bool | None = None,
    ) -> ChatResult:
        # >> 按目标模型的能力改写请求 <<
        # 这一层是「一个 Agent 对 9000 个模型」的落点：同一个调用方代码，
        # 换模型时自动适配。做四件事，每件都对应一类真实的跨厂商差异：
        #   1. system 角色不被支持 -> 折进首条 user（**不许丢人格**）
        #   2. 没有原生 json_mode  -> 补提示词约束，而不是发一个会 400 的参数
        #   3. 没有原生工具调用    -> 转成文本协议，而不是把请求打崩
        #   4. 温度超出合法区间    -> 夹到区间内（o 系列只认 1.0）
        profile = profile_for(model)
        # 先裁超长工具回执再谈别的 —— 和 DSH 的 tool-result-pruner 同一个位置。
        messages = _prune_tool_outputs(messages)
        warnings = list(warnings)
        if profile.family == "unknown" and model:
            warnings.append(
                f"模型 {model} 未登记能力矩阵，已按保守默认处理（上下文按 "
                f"{profile.context_window} 估）。"
            )

        adapted = normalize_messages(messages, profile)
        json_hint = json_instruction(profile) if json_mode else ""
        if json_hint:
            # 没有原生 JSON 模式：靠提示词。挂在最后一条消息末尾最贴近生成点。
            adapted = _append_hint(adapted, json_hint)

        send_tools, tool_hint = normalize_tools(tools, profile)
        if tool_hint:
            adapted = _append_hint(adapted, tool_hint)
            warnings.append("该模型未声明原生工具调用，已改用文本工具协议。")

        temp = self.endpoint.temperature if temperature is None else temperature
        low, high = profile.temp_range
        if temp < low or temp > high:
            clamped = min(high, max(low, temp))
            if clamped != temp:
                warnings.append(
                    f"{profile.label} 的温度区间是 {low:g}–{high:g}，已从 {temp:g} 夹到 {clamped:g}。"
                )
            temp = clamped

        payload: dict[str, Any] = {
            "model": model,
            "messages": adapted,
            "temperature": temp,
            "top_p": self.endpoint.top_p,
            "stream": False,
        }
        thinking_disabled = thinking is False
        if profile.supports_thinking_toggle:
            if thinking is not None:
                payload["chat_template_kwargs"] = {"enable_thinking": thinking}
            elif send_tools or json_mode:
                payload["chat_template_kwargs"] = {"enable_thinking": False}
                thinking_disabled = True
        # >> 输出上限不能只看预设 <<
        # `custom` 预设写死 8192。一次交付整个项目（多个文件源码）远超这个量，
        # 被夹到 8192 后正文直接截断，表现是「项目跑不起来」——
        # 而真因是请求发出时预算就被砍了。显式覆盖优先。
        ceiling = self.preset.max_output_tokens
        override = int(getattr(self.cfg, "max_output_override", 0) or 0)
        if override > 0:
            ceiling = max(ceiling, override)
        mt = min(max_tokens or self.cfg.max_tokens, ceiling)
        # >> 推理模型的思考也算在 max_tokens 里 <<
        # 实测：glm-5.2 用 700 的预算时，698 个 token 花在 reasoning_content，
        # 正文只吐出 "**" 两个字符，finish_reason="length"。
        # 请求成功、内容报废 —— 这是最难查的一类故障。
        # 对策：推理模型给一个下限，宁可多花一点 token，也不能交出空回答。
        reasoning_floor = max(_REASONING_TOKEN_FLOOR, int(profile.min_output_tokens or 0))
        if (profile.reasoning_heavy or self._reasoning_models_suspected.get(model)) \
                and not thinking_disabled and mt < reasoning_floor:
            warnings.append(
                f"{profile.label} 是推理模型，思考会占用输出预算；"
                f"max_tokens 已从 {mt} 提到 {reasoning_floor}。"
            )
            mt = min(reasoning_floor, self.preset.max_output_tokens)
        key = "max_completion_tokens" if self._use_max_completion_tokens else "max_tokens"
        payload[key] = mt

        # 原生 function calling：传了就用接口的 tool_calls，不走"输出 JSON 文本"那套土办法
        if send_tools and not self._tools_unsupported:
            # 端点声明不支持就退回文本协议（提示词里写 JSON），别把请求打崩
            if not getattr(self.preset, "supports_tools", True):
                warnings.append("该端点未声明支持原生工具调用，已退回文本方式。")
            else:
                payload["tools"] = send_tools
                payload["tool_choice"] = "auto"

        # 推理强度：调用方显式指定优先，否则用配置。
        # >> 为什么要有按调用覆盖 <<
        # 批量生成（写一整个项目、几十个文件）时，思考会把输出预算全吃掉：
        # 实测 deepseek-flash 在一次「交付整个项目」的请求里思考了 22271 字，
        # 正文一个字没出来。这种场景该按调用关掉思考，
        # 而不是去改全局配置 —— 全局关掉，判断题也跟着变笨。
        effort = reasoning_effort if reasoning_effort is not None else \
            getattr(self.endpoint, "reasoning_effort", "")
        if effort:
            payload["reasoning_effort"] = effort
        if self._is_anthropic or (self.endpoint.provider_id == "openai" and model.startswith("gpt-5")):
            payload.pop("temperature", None)
            payload.pop("top_p", None)

        # >> 只给真支持原生 JSON 的模型发 response_format <<
        # 对 Claude / 老 Qwen / 部分自建模型发这个字段会直接 400，
        # 而调用方看到的是「模型调用失败」——真因是我们在发一个它不认的参数。
        if json_mode and profile.json_style in (JSONStyle.NATIVE, JSONStyle.SCHEMA):
            payload["response_format"] = {"type": "json_object"}
        elif json_mode:
            warnings.append(
                f"{profile.label} 不支持原生 JSON 模式，已改用提示词约束 + 容错解析。"
            )

        t0 = time.perf_counter()
        timing: dict[str, float] = {}
        data: dict[str, Any] = {}

        # 流式优先：只有流式才能拿到精确的 TTFT（首 token 时刻）与生成耗时，
        # 「用量」面板的 token 输出速度、缓存命中率都靠它来算。
        # 端点不支持时记住脾气、回退非流式 —— 对上游调用完全无感。
        if self._stream_ok is not False and not self._is_anthropic:
            payload["stream"] = True
            # >> stream_options 不是所有端点都认 <<
            # 部分自建/代理网关收到这个字段直接 400，症状是「模型调用失败」，
            # 而真因只是我们要多拿一个 usage。能力矩阵说不支持就别发。
            if profile.supports_stream_usage:
                payload["stream_options"] = {"include_usage": True}
            try:
                data, timing = await self._post_stream(payload, on_reasoning, profile)
                self._stream_ok = True
            except _StreamUnsupported as exc:
                log.info("端点不支持流式，改用非流式：%s", exc)
                self._stream_ok = False
                data = {}

        if not data:
            payload["stream"] = False
            payload.pop("stream_options", None)
            data = await self._post_with_retry(payload)

        latency = time.perf_counter() - t0

        try:
            text = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise AIError(f"响应结构异常：{json.dumps(data, ensure_ascii=False)[:400]}") from exc

        self.stats["calls"] += 1
        self.stats["total_latency"] += latency

        usage = data.get("usage", {}) or {}
        # >> 用真实用量兜住「没认出来的推理模型」<<
        # 名字认不出来时，靠这一次的账单反推：思考占了输出的大头、
        # 正文却很短，那就是推理模型把预算吃完了。
        # 记进实例记忆，同进程后续调用直接给足预算，不再赌一次。
        try:
            details = usage.get("completion_tokens_details") or {}
            reason_tokens = int(details.get("reasoning_tokens") or 0)
            total_out = int(usage.get("completion_tokens") or 0)
            body_chars = len(text or "")
            if reason_tokens >= 200 and total_out and reason_tokens / total_out >= 0.6:
                if not self._reasoning_models_suspected.get(model):
                    self._reasoning_models_suspected[model] = True
                    warnings.append(
                        f"{model} 的思考占了 {reason_tokens}/{total_out} 个输出 token，"
                        f"已判定为推理模型，后续调用会预留更多预算。"
                    )
                    log.warning("模型 %s 判定为推理优先（思考占 %.0f%% 输出）",
                                model, 100 * reason_tokens / total_out)
                if body_chars and body_chars < 40:
                    data["_truncated"] = True
                    data["_trunc_reason"] = (
                        f"正文只收到 {body_chars} 字，思考用掉 {reason_tokens} 个 token —— "
                        f"输出预算被思考吃完了。请调大 max_tokens 或降低推理强度。"
                    )
        except (TypeError, ValueError):
            pass
        for key, src in (("prompt", "prompt_tokens"),
                         ("completion", "completion_tokens"),
                         ("total", "total_tokens")):
            try:
                self.usage_total[key] += int(usage.get(src) or 0)
            except (TypeError, ValueError):
                continue

        # 内存里的 usage_total 只活一个进程；月度账本必须跨重启。
        # 记录失败只进日志，不能让「记账坏了」把正常回复吞掉。
        try:
            from ..usage import record_usage

            prompt_tokens = int(usage.get("prompt_tokens") or 0)
            completion_tokens = int(usage.get("completion_tokens") or 0)
            record_usage(
                prompt=prompt_tokens,
                completion=completion_tokens,
                total=int(usage.get("total_tokens") or (prompt_tokens + completion_tokens)),
                model=str(model or self.endpoint.model),
                provider=str(self.endpoint.provider_id),
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("月度用量记账失败（不影响本次回复）：%s", exc)

        self._record_stats(usage, timing, latency, model)
        # >> 非流式路径原来永远拿不到思考内容 <<
        # `_reasoning` 只由 `_stream_once` 写入。端点回退到非流式时
        # （`_stream_ok = False`，比如自建网关不支持 SSE），
        # 模型明明返回了 reasoning_content，这里却一直读空 ——
        # 界面上的「思考过程」整块消失，而日志里没有任何异常。
        # 现在按能力矩阵去 message 上取一次。
        if not data.get("_reasoning"):
            _msg_for_reasoning = ((data.get("choices") or [{}])[0] or {}).get("message") or {}
            _recovered = extract_reasoning(_msg_for_reasoning, profile)
            if _recovered:
                data["_reasoning"] = _recovered
        self.last_reasoning = str(data.get("_reasoning") or "")

        # 原生 tool_calls：arguments 是 JSON 字符串，解析成 dict 才好用
        parsed_calls: list[dict[str, Any]] = []
        raw_msg = (data.get("choices") or [{}])[0].get("message") or {}
        for tc in raw_msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            # >> 工具参数也必须走强韧性解析 <<
            # 旧版 `except ValueError: args = {"_raw": raw_args}` 是真的静默失效：
            # 模型只要多写一个尾逗号，工具就收到一个只有 _raw 的参数字典，
            # 然后「参数缺失」被当成模型不会用工具 —— 排查方向全错。
            # 换段落解析后，畸形参数能被修回来；真修不回来才留 _raw 并记日志。
            args: dict[str, Any]
            if isinstance(raw_args, str):
                try:
                    args = extract_json(raw_args)
                except ValueError:
                    log.warning("工具 %s 的参数无法解析，保留原文供排查：%s",
                                fn.get("name") or "?", raw_args[:160])
                    args = {"_raw": raw_args}
            else:
                args = dict(raw_args or {})
            parsed_calls.append({
                "id": tc.get("id") or "",
                "name": str(fn.get("name") or ""),
                "args": args,
            })
        if not parsed_calls and send_tools:
            parsed_calls = _text_tool_calls(text, send_tools)
            if parsed_calls:
                warnings.append("模型把工具调用写成文本，已按本次工具清单恢复。")

        return ChatResult(
            text=strip_code_fence(text) if json_mode else text,
            model=data.get("model", model),
            provider=self.endpoint.provider_label,
            latency=latency,
            usage=usage,
            warnings=warnings,
            tool_calls=parsed_calls,
            # 思考内容：上面刚解析出来的，直接挂上。
            # 只写 `self.last_reasoning` 是不够的 —— 那是**实例级**的，
            # 拿到 ChatResult 的人（比如 run_tool_loop）看不到。
            reasoning=str(data.get("_reasoning") or ""),
            # >> 截断信号必须挂到 ChatResult 上<<
            # 只留在 data 里等于没加 —— 拿到 ChatResult 的调用方看不到，
            # 还是会把半截当完整回复用。同 `reasoning` 那个坑。
            truncated=bool(data.get("_truncated")),
            trunc_reason=str(data.get("_trunc_reason") or ""),
            received_chars=int(data.get("_received_chars") or 0),
        )

    async def _post_with_retry(self, payload: dict[str, Any]) -> dict[str, Any]:
        # httpx 按需导入 —— 实测它占 0.28 秒导入时间，而离线模式下根本用不到。
        # 放在这里而不是模块顶层，是为了让「双击启动」少等一截。
        import httpx

        client = await self._http()
        url = self.endpoint.chat_url
        attempts = max(1, self.cfg.max_retries + 1)
        # ---- 原生 Anthropic：/v1/messages + x-api-key ----
        # 转换函数复用本地路由那套（router.py），不另写一份真相。
        # anthropic 端点已在 _call 里强制成非流式，避免发一个会 404 的
        # /chat/completions。
        anthropic = self._is_anthropic
        if anthropic:
            from .router import (anthropic_headers,
                                 anthropic_to_openai_response,
                                 openai_to_anthropic_request)

            base = str(self.endpoint.base_url).rstrip("/")
            url = (base if base.endswith("/v1") else base + "/v1") + "/messages"
            payload = openai_to_anthropic_request(payload)
        last: Exception | None = None

        for attempt in range(attempts):
            try:
                resp = await client.post(
                    url, json=payload,
                    headers=(anthropic_headers(self.endpoint.api_key)
                             if anthropic else None))
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last = exc
                log.warning("网络异常（第 %d 次）：%s", attempt + 1, exc)
            else:
                if resp.status_code == 200:
                    data = resp.json()
                    if anthropic:
                        data = anthropic_to_openai_response(
                            data, str(payload.get("model") or self.endpoint.model))
                    return data

                body = resp.text[:500]

                # --- 参数不兼容自适应
                if resp.status_code == 400 and "max_tokens" in body:
                    alt = (
                        "max_tokens"
                        if "max_completion_tokens" in payload
                        else "max_completion_tokens"
                    )
                    if alt not in payload:
                        log.info("端点不认 %s，改写为 %s 重试", 
                                 "max_completion_tokens" if alt == "max_tokens" else "max_tokens", alt)
                        payload[alt] = payload.pop(
                            "max_completion_tokens" if alt == "max_tokens" else "max_tokens"
                        )
                        self._use_max_completion_tokens = alt == "max_completion_tokens"
                        continue

                # --- JSON 模式不被支持
                if resp.status_code == 400 and "response_format" in body and "response_format" in payload:
                    log.info("端点不支持 response_format，去掉后重试")
                    payload.pop("response_format", None)
                    continue

                # --- 原生工具调用不被支持（老端点常见）
                if resp.status_code == 400 and "tools" in payload and (
                        "tool" in body.lower()):
                    log.info("端点不支持原生 tools，去掉后重试（退回文本方式）")
                    payload.pop("tools", None)
                    payload.pop("tool_choice", None)
                    self._tools_unsupported = True
                    continue

                if resp.status_code in (401, 403):
                    raise AIError(
                        f"鉴权失败（HTTP {resp.status_code}）。请检查 api_key 是否正确、"
                        f"是否属于 {self.endpoint.provider_label}。\n原始响应：{body}",
                        retryable=False,
                    )
                if resp.status_code == 402:
                    raise AIError(f"账户余额/配额不足（HTTP 402）：{body}", retryable=False)
                if resp.status_code == 429:
                    last = AIError(f"触发限流（429）：{body}")
                    log.warning("限流，退避重试：%s", body)
                elif resp.status_code >= 500:
                    last = AIError(f"服务端错误（{resp.status_code}）：{body}")
                else:
                    raise AIError(f"请求失败（HTTP {resp.status_code}）：{body}")

            if attempt + 1 < attempts:
                await asyncio.sleep(min(2 ** attempt * 0.8, 6.0))

        raise AIError(f"重试 {attempts} 次后仍失败：{last}")

    async def _post_stream(
        self,
        payload: dict[str, Any],
        on_reasoning: Callable[[str], Any] | None = None,
        profile: Any = None,
    ) -> tuple[dict[str, Any], dict[str, float]]:
        """SSE 流式执行，把 chunks 拼成与非流式同款的 data，并附精确计时。

        ``on_reasoning``：思考内容的实时回调（每次推累计全文，不是增量）。
        >> 这个参数曾经漏在签名里 <<
        函数体一直在用、调用处也一直在传，唯独签名没接 ——
        结果每次流式调用都 TypeError。而流式是**默认路径**
        （``self._stream_ok is not False``），于是每一次模型调用都失败。
        表现是「它听不到人说话 / 说什么都答不上」，
        而且报错被 except 兜住只打一行日志，自测用的假模型不走这条
        路径，所以 200/200 全绿也照样漏过去。

        拼装要点：
          · content 只累积 delta.content —— **不含 reasoning_content**
            （思考内容混进来会破坏 JSON 解析；它只用于 token 统计）；
          · usage 取最后一个 chunk（include_usage 模式才会带）；
          · 端点不支持流式（400/404/422）时抛 _StreamUnsupported 交给回退。
        """
        client = await self._http()
        url = self.endpoint.chat_url
        t0 = time.perf_counter()
        attempts = max(1, self.cfg.max_retries + 1)

        while True:
            try:
                return await self._stream_once(
                    client, url, payload, on_reasoning, t0, profile)
            except _StreamUnsupported:
                raise
            except AIError as exc:
                # >> 流式也必须退避重试 <<
                # 非流式路径（_post_with_retry）有 429/5xx 退避，流式原来没有，
                # 一撞限流就直接抛死。而流式是**默认路径**，
                # 于是「一分钟内请求多了点」就变成整个任务失败 ——
                # 实测写页面时正好撞上（HTTP 429 tpm/rpm limit）。
                if not _is_retryable(exc) or attempts <= 1:
                    raise
                attempts -= 1
                # >> 429 的退避要按「限流窗口」量级，不是秒 <<
                # 商汤/DeepSeek 的 tpm/rpm 限流窗口是**一分钟**。
                # 退 0.8s 再试必然还在窗口里 —— 自检实测就死在这：
                # 重试 2 次共 2 秒，全打在同一个窗口内，
                # 结果「多试几次反而更确定地失败」。
                #
                # 但退避不能无限长：整段必须塞进 ``cfg.timeout``，
                # 否则微信侧（首响预算 3s、整体有降级）会先超时，
                # 用户看到的是「没反应」而不是「限流了，稍等」。
                # 10s / 20s 两档 ≈ 30s，覆盖多数窗口，代价也可接受。
                _backoff = 10.0 if attempts >= 2 else 20.0
                _room = max(0.0, float(self.cfg.timeout) - 5.0)
                delay = min(_backoff, _room)
                if delay < 1.0:
                    # 预算不够再等 —— 与其在这儿干耗到超时，
                    # 不如立刻把「限流」这个真原因抛上去。
                    raise
                log.warning("流式请求失败，退避 %.0fs 后重试（剩 %d 次）：%s",
                            delay, attempts, exc)
                await asyncio.sleep(delay)

    async def _stream_once(
        self,
        client,
        url: str,
        payload: dict[str, Any],
        on_reasoning: Callable[[str], Any] | None,
        t0: float,
        profile: Any = None,
    ) -> tuple[dict[str, Any], dict[str, float]]:
        """跑一次流式请求。**重试逻辑在调用方**，这里只管这一趟。

        ``profile`` 决定去哪个字段取思考内容 —— DeepSeek 叫
        ``reasoning_content``，Claude/Gemini 叫 ``thinking``。
        写死一个名字的结果是：换模型后思考过程**静默变空**，
        界面上一片安静，日志里一条错都没有。

        ``t0`` 必须是重试循环起点用 ``time.perf_counter()`` 量出来的值：
        整轮总时限（含重试）按它算。传 0 或传 ``time.time()`` 都会算歪 ——
        前者一上来就把这趟判成超预算，后者永远算不出超时。
        """
        prof = profile if profile is not None else profile_for(self.endpoint.model)
        # 流式的两条时间线（见 _paced_lines）：单次读用 idle，整轮用 total。
        # connect 保持 10s —— 连不上是另一回事，别拿读超时去掩盖它。
        import httpx

        _idle = float(self.cfg.stream_idle_timeout)
        _total = float(self.cfg.stream_total_timeout)
        #: 思考推送的节流状态（见 push_reasoning）
        rt_last = 0.0
        rt_sent = ""

        def push_reasoning(text: str) -> None:
            """把累计思考交给展示钩子。

            >> 推的是累计全文，不是增量 <<
            界面那边只要替换文本，不用自己拼接 —— 自己拼接一旦漏一次就永远是错的。

            >> 必须节流 <<
            思考增量一秒能来几十条，每条都触发一次界面重排；长思考能把主线程压成
            卡顿 —— 用户说的「卡死」有一部分是这个，不是模型慢。
            限流靠的是「反正推的都是累计全文，中间几条没推出去也不丢内容」，
            收尾还有一次补推兜底。

            >> 回调抛异常不许影响主流程 <<
            它是可选的展示钩子，界面挂了不该让这次模型调用失败。
            """
            nonlocal rt_last, rt_sent
            if on_reasoning is None or text == rt_sent:
                return
            rt_last = time.perf_counter()
            rt_sent = text
            try:
                r = on_reasoning(text)
                # 回调可能是协程；这里不 await（热路径），
                # 交给调用方自己 fire-and-forget。
                if asyncio.iscoroutine(r):
                    asyncio.ensure_future(r)
            except Exception as exc:  # noqa: BLE001
                log.debug("思考回调失败（忽略）：%s", exc)

        ttft_at: float | None = None
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        usage: dict[str, Any] = {}
        model = ""
        finish_reason = ""
        #: 流式下的 tool_calls 是**分片**推来的：先来 index+id+函数名，
        #: 后来的 chunk 只带 arguments 的一小段。要按 index 归并再拼字符串。
        tool_acc: dict[int, dict[str, Any]] = {}

        async with client.stream(
            "POST", url, json=payload, timeout=httpx.Timeout(_idle, connect=10.0)
        ) as resp:
            if resp.status_code >= 400:
                body = (await resp.aread()).decode("utf-8", "replace")[:400]
                if resp.status_code in (401, 403):
                    raise AIError(
                        f"鉴权失败（HTTP {resp.status_code}）。请检查 api_key 是否正确、"
                        f"是否属于 {self.endpoint.provider_label}。\n原始响应：{body}",
                        retryable=False,
                    )
                if resp.status_code == 402:
                    raise AIError(f"账户余额/配额不足（HTTP 402）：{body}", retryable=False)
                if resp.status_code in (400, 404, 422):
                    raise _StreamUnsupported(f"HTTP {resp.status_code}: {body}")
                raise AIError(f"流式请求失败（HTTP {resp.status_code}）：{body}")

            async for line in _paced_lines(
                resp.aiter_lines(),
                started_at=t0,
                idle=_idle,
                total=_total,
                seen=lambda: sum(len(x) for x in content_parts),
            ):
                if not line or not line.startswith("data:"):
                    continue
                chunk = line[5:].strip()
                if chunk == "[DONE]":
                    break
                if not chunk:
                    continue
                try:
                    d = json.loads(chunk)
                except ValueError:
                    continue
                if d.get("model"):
                    model = str(d["model"])
                if d.get("usage"):
                    usage = d["usage"] or {}
                for ch in d.get("choices") or []:
                    delta = ch.get("delta") or {}
                    think = extract_reasoning(delta, prof)
                    if think:
                        reasoning_parts.append(str(think))
                        # >> 每段推一次，让界面能看见「它在想」<<
                        # 120ms 内的重复推送跳过（push_reasoning 里有原因）。
                        if time.perf_counter() - rt_last >= 0.12:
                            push_reasoning("".join(reasoning_parts))
                    piece = delta.get("content")
                    if piece:
                        if ttft_at is None:
                            ttft_at = time.perf_counter()
                        content_parts.append(str(piece))
                    for tc in delta.get("tool_calls") or []:
                        idx = int(tc.get("index") or 0)
                        slot = tool_acc.setdefault(
                            idx, {"id": "", "type": "function", "name": "", "args": ""}
                        )
                        if tc.get("id"):
                            slot["id"] = str(tc["id"])
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            slot["name"] = str(fn["name"])
                        if fn.get("arguments"):
                            slot["args"] += str(fn["arguments"])
                        if ttft_at is None:
                            ttft_at = time.perf_counter()
                    if ch.get("finish_reason"):
                        finish_reason = str(ch["finish_reason"])

        t_end = time.perf_counter()
        # 收尾补推：节流期间压掉的最后一截思考在这里补齐，
        # 否则界面永远差着尾巴（而且看不出来差）。放在计时之后，
        # 免得把 fire-and-forget 的调度开销算进本轮耗时。
        if reasoning_parts:
            push_reasoning("".join(reasoning_parts))
        # 归并后的原生工具调用（arguments 是拼好的完整 JSON 字符串）
        tool_calls: list[dict[str, Any]] = []
        for idx in sorted(tool_acc):
            slot = tool_acc[idx]
            if not slot["name"]:
                continue
            tool_calls.append({
                "id": slot["id"] or f"call_{idx}",
                "type": "function",
                "function": {"name": slot["name"], "arguments": slot["args"] or "{}"},
            })
        if not tool_calls:
            for call in _text_tool_calls("".join(content_parts), payload.get("tools") or []):
                tool_calls.append({
                    "id": call["id"], "type": "function",
                    "function": {"name": call["name"],
                                 "arguments": json.dumps(call.get("args") or {}, ensure_ascii=False)},
                })

        msg: dict[str, Any] = {
            "role": "assistant",
            "content": "".join(content_parts) or None,
        }
        if tool_calls:
            msg["tool_calls"] = tool_calls

        # >> 断流和正常结束必须能区分<<
        # 原来 `finish_reason or (... or "stop")` —— 拿不到就当正常结束。
        # 于是「流式吐了一半被掐断」（超时、连接断、服务端异常），
        # 半截文本会以 `"stop"` 返回，下游当完整回复处理。
        #
        # >>症状是「回答变成一堆乱码」或「结论说一半没了」，<<
        # 看着像模型坏了或渲染坏了，排查方向全错。
        #
        # 这里把「没拿到 finish_reason 且正文非空」标成 `length`，
        # 并**把真实原因告诉调用方**（_truncated + 收到的字数）。
        # 上层据此决定是重试还是告知用户，而不是默默收下半截。
        got_finish = bool(finish_reason)
        truncated = False
        why = ""
        if not got_finish:
            if content_parts or reasoning_parts or tool_calls:
                truncated = True
                why = (f"流式响应没收到 finish_reason 就结束了"
                       f"（已收 {sum(len(p) for p in content_parts)} 字）"
                       f"—— 可能是超时、连接中断或服务端异常")
                log.warning("流式中断：%s", why)
            else:
                why = "一条内容都没收到"

        # >> `finish_reason == "length"` 也是截断，必须说出来 <<
        # 这是实测抓到的一个真事故：推理模型把 max_tokens 几乎全花在思考上，
        # 正文只吐出 2 个字（"**"）就被砍断，而 finish_reason 明确是 "length"。
        # 旧逻辑只在「没拿到 finish_reason」时标截断 —— 于是这种情况
        # 一路绿灯：内容非空、无异常、truncated=False，上层把「**」当成
        # 完整回答写进工单。**请求成功地返回了垃圾**，比报错难查一百倍。
        if got_finish and finish_reason == "length":
            truncated = True
            reason_chars = sum(len(p) for p in reasoning_parts)
            why = (f"被 max_tokens 截断：正文只收到 {sum(len(p) for p in content_parts)} 字"
                   + (f"，思考占 {reason_chars} 字" if reason_chars else "")
                   + "。推理模型的思考也算在 max_tokens 里，预算给小了就会这样。")
            log.warning("响应截断：%s", why)

        data = {
            "model": model or payload.get("model", ""),
            "choices": [
                {
                    "message": msg,
                    # 没有 finish_reason 时**不许谎报 stop** ——
                    # `length` 在 OpenAI 兼容协议里表示「被截断」，
                    # 比伪造一个正常结束信号诚实，也和上面那个标记一致。
                    "finish_reason": finish_reason
                    or ("tool_calls" if tool_calls else ("length" if truncated else "stop")),
                }
            ],
            "usage": usage,
            # >> 下游据此判断「这是不是完整回复」<<
            "_truncated": truncated,
            "_trunc_reason": why,
            "_received_chars": sum(len(p) for p in content_parts),
            # >> 思考内容必须挂到 data 上 <<
            # 只喂给 on_reasoning 回调是不够的：回调是可选的，
            # 而 ChatResult.reasoning 读的是这里。不挂的话，
            # 走流式时思考内容 100% 丢失 —— 界面上「思考过程」永远是空的，
            # 且没有任何报错。这是「存在但用不上」的典型形状。
            "_reasoning": "".join(reasoning_parts),
        }
        timing = {
            "ttft_ms": ((ttft_at or t_end) - t0) * 1000,
            "gen_ms": ((t_end - ttft_at) * 1000) if ttft_at else 0.0,
        }
        return data, timing

    def _record_stats(
        self,
        usage: dict[str, Any],
        timing: dict[str, float],
        latency: float,
        model: str,
    ) -> None:
        """记下一次调用的精确统计 —— 「用量」面板的数据源。"""

        def _i(key: str) -> int:
            try:
                return int(usage.get(key) or 0)
            except (TypeError, ValueError):
                return 0

        comp = _i("completion_tokens")
        # 缓存命中：**各家字段名不一样**，三个都得认，否则用户永远看到"—"。
        #   DeepSeek  : prompt_cache_hit_tokens / prompt_cache_miss_tokens
        #   商汤/多数 : prompt_tokens_details.cached_tokens
        #   OpenAI   : prompt_tokens_details.cached_tokens（同样是嵌套）
        hit = _i("prompt_cache_hit_tokens")
        miss = _i("prompt_cache_miss_tokens")
        pdetails = usage.get("prompt_tokens_details")
        if isinstance(pdetails, dict):
            try:
                cached = int(pdetails.get("cached_tokens") or 0)
            except (TypeError, ValueError):
                cached = 0
            if cached:
                hit = cached
                # 命中数已知时，未命中 = 总输入 - 命中
                total_in = _i("prompt_tokens")
                if total_in:
                    miss = max(0, total_in - cached)
                elif not miss:
                    miss = 0
        gen_ms = float(timing.get("gen_ms") or 0.0)
        reasoning = 0
        details = usage.get("completion_tokens_details")
        if isinstance(details, dict):
            try:
                reasoning = int(details.get("reasoning_tokens") or 0)
            except (TypeError, ValueError):
                reasoning = 0

        rec: dict[str, Any] = {
            "at": time.time(),
            "model": model,
            "latency_ms": round(latency * 1000, 1),
            "ttft_ms": round(float(timing.get("ttft_ms") or 0.0), 1) if timing else None,
            "gen_ms": round(gen_ms, 1) if timing else None,
            "prompt_tokens": _i("prompt_tokens"),
            "completion_tokens": comp,
            "total_tokens": _i("total_tokens"),
            "reasoning_tokens": reasoning,
            "cache_hit_tokens": hit,
            "cache_miss_tokens": miss,
            "cache_hit_rate": (hit / (hit + miss)) if (hit + miss) else None,
            # 输出速度用【端到端】口径：completion 全部 token（含思考）÷ 总耗时。
            # 不用"首字到末字"那一段 —— 推理模型会先把思考算完再一口气落包，
            # 拿全部 token 除以几毫秒的落包时间会算出几千 tok/s 的假数
            # （2026-10-12 实测踩过：76 tokens / 14ms = 5273，纯属口径错配）。
            "tok_per_s": round(comp / latency, 1) if (comp and latency > 0) else None,
        }
        self.last_stats = rec
        self.recent_stats.append(rec)

    def telemetry(self) -> dict[str, Any]:
        """给「用量」面板的统计快照。"""
        return {
            "last": dict(self.last_stats) if self.last_stats else None,
            "recent": list(self.recent_stats)[-10:],
            "totals": dict(self.usage_total),
        }

    def _offline_result(self, messages: list[Message]) -> ChatResult:
        self.stats["offline"] += 1
        return ChatResult(
            text=_OfflineBrain.reply(messages),
            model="offline-rules",
            provider="offline",
            offline=True,
            warnings=list(self.endpoint.warnings),
        )

    def _unreachable_result(self, messages: list[Message],
                           reason: Exception | None) -> ChatResult:
        """配置齐全但**这次调不通** —— 不能说成「离线」。

        `offline` 这个标志仍设为 True：它对调用方的含义是
        「这次没有真实模型输出」，这个没说错。
        错的是**文案**，所以只有文案要改。

        >> 唯一调用点必须已经确认过 `endpoint.ready`<<
        这条路的说服力全靠「Key 确实是好的」那句话。
        万一将来有人在「压根没 Key」的时候也调它，
        用户就会看到「你的 API Key 是配好的，不用重填」——
        **比报错更糟：他在去改一个本来就对的地方。**
        所以这里自己再查一次，条件不满足就退回真·离线文案。
        """
        if not self.endpoint.ready:
            # 走到这里说明调用方搞错了顺序，如实说缺 Key
            log.error("unreachable 被用在了没配Key 的情况下，改回离线文案")
            return self._offline_result(messages)
        self.stats["failures"] += 1
        self.stats.setdefault("unreachable", 0)
        self.stats["unreachable"] += 1
        return ChatResult(
            text=_OfflineBrain.unreachable_reply(messages, reason or Exception("未知原因")),
            model=self.endpoint.model,
            provider=self.endpoint.provider_id,
            offline=True,
            warnings=[f"全部模型调用失败：{reason}"],
        )

    # -------------------------------------------------------------- 诊断

    async def capability_check(self) -> dict[str, Any]:
        """真调三次，分别验对话、JSON 和原生工具调用；不执行任何工具。"""
        from ..collab import redact

        checks: dict[str, bool] = {"chat": False, "json": False, "tools": False}
        details: dict[str, str] = {}
        usage = {"prompt": 0, "completion": 0, "total": 0}
        reasoning_chars = 0
        started = time.perf_counter()

        def absorb(result: ChatResult) -> None:
            for key in usage:
                usage[key] += int(result.usage.get(key) or result.usage.get(key + "_tokens") or 0)

        def failed(stage: str, exc: Exception) -> None:
            details[stage] = redact(f"{type(exc).__name__}: {exc}")[:500]

        try:
            async with asyncio.timeout(40):
                result = await self.chat(
                    [{"role": "user", "content": "请只回复两个字：可用"}],
                    max_tokens=4096, temperature=0.2, allow_offline=False,
                    thinking=False,
                )
            absorb(result)
            reasoning_chars = len(result.reasoning or "")
            checks["chat"] = bool(result.text.strip()) and not result.offline
            if not checks["chat"]:
                details["chat"] = "请求成功，但没有返回正文；请检查模型 ID 与输出预算。"
        except Exception as exc:  # noqa: BLE001
            failed("chat", exc)
            return {"ok": False, "model": self.endpoint.model,
                    "provider": self.endpoint.provider_id, "checks": checks,
                    "details": details, "reasoning_chars": reasoning_chars,
                    "usage": usage, "latency_ms": round((time.perf_counter() - started) * 1000)}

        try:
            async with asyncio.timeout(40):
                result = await self.chat(
                    [{"role": "user", "content": '只输出 JSON，不要代码块：{"probe":"sage","ok":true}'}],
                    max_tokens=4096, temperature=0.2, json_mode=True,
                    allow_offline=False,
                )
            absorb(result)
            parsed = extract_json(result.text)
            checks["json"] = parsed.get("probe") == "sage" and parsed.get("ok") is True
            if not checks["json"]:
                details["json"] = "JSON 可解析，但字段值不符合探针要求。"
        except Exception as exc:  # noqa: BLE001
            failed("json", exc)

        try:
            async with asyncio.timeout(40):
                result = await self.chat(
                    [{"role": "user", "content": "请调用 capture_probe，参数 value 设为 7；不要用文字代替工具调用。"}],
                    max_tokens=4096, temperature=0.2, allow_offline=False,
                    tools=[{
                        "type": "function",
                        "function": {
                            "name": "capture_probe",
                            "description": "无副作用的验收探针，只记录参数。",
                            "parameters": {
                                "type": "object",
                                "properties": {"value": {"type": "integer"}},
                                "required": ["value"],
                            },
                        },
                    }],
                )
            absorb(result)
            checks["tools"] = any(
                call.get("name") == "capture_probe"
                and str(call.get("args", {}).get("value")) == "7"
                for call in result.tool_calls
            )
            if not checks["tools"]:
                details["tools"] = "没有返回预期的原生 tool_calls；模型可能只会输出 JSON 文本。"
        except Exception as exc:  # noqa: BLE001
            failed("tools", exc)

        return {
            "ok": all(checks.values()),
            "model": self.endpoint.model,
            "provider": self.endpoint.provider_id,
            "profile": profile_for(self.endpoint.model).family,
            "checks": checks,
            "details": details,
            "reasoning_chars": reasoning_chars,
            "usage": usage,
            "latency_ms": round((time.perf_counter() - started) * 1000),
            "note": "工具探针只验收调用协议，不执行任何真实工具。",
        }

    async def health_check(self) -> tuple[bool, str]:
        """连通性自检。返回 (是否可用, 说明)。"""
        if not self.endpoint.api_key:
            return False, f"未配置 {self.endpoint.provider_label} 的 API Key"
        try:
            res = await self.chat(
                [{"role": "user", "content": "回复两个字：可用"}],
                max_tokens=16,
                temperature=0.0,
                allow_offline=False,
                thinking=False,
            )
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {exc}"
        warn = ("；".join(res.warnings)) if res.warnings else ""
        return True, f"OK · {res.provider} · {res.model} · {res.latency*1000:.0f}ms {warn}"


# ------------------------------------------------------------------ 单例

_client: AIClient | None = None


def get_ai() -> AIClient:
    global _client
    if _client is None:
        _client = AIClient()
    return _client


def reset_ai() -> None:
    """配置热更新后重建客户端。"""
    global _client
    _client = None
