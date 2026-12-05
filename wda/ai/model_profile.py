"""跨厂商模型能力矩阵：把「一个 Agent 对 9000 个模型」变成可执行的事。

问题在哪
--------
OpenAI 的 ``/chat/completions`` 事实上成了行业方言，但**只有外观统一**。
实测各家在这些点上不一样，而每一处不一致都会让同一个 Agent 在换模型后
悄悄退化（不报错，只是效果变差或直接空回答）：

  ▸ system 角色     有的模型不收 system（老 Qwen、部分 vLLM 自建部署），
                    会把整条消息丢掉或返回 400
  ▸ JSON 输出       有的认 ``response_format: json_object``，
                    有的必须靠提示词「只输出 JSON」，有的认了参数反而报错
  ▸ 工具调用        有的走原生 ``tools``，有的只能靠提示词约定 JSON
  ▸ 思考字段        叫 ``reasoning_content`` / ``reasoning`` / ``thinking``
                    / ``reasoning_details``，四个名字都见过
  ▸ 上下文窗口      从 4K 到 2M，差 500 倍；超了有的报错有的静默截断
  ▸ 记忆偏好        有的吃「- 事实」这种干列表，有的需要成段叙述
  ▸ 温度范围        有的 0-2，有的只认 0-1

所以不可能靠「写死 OpenAI 规矩」通吃。这里建一张能力矩阵：
按模型 id 识别家族，给出该家族的真实能力，再提供**降级路径**——
不支持的能力不是报错，而是换成等效做法（system 折进首条 user、
json_mode 换成提示词约束）。

设计原则
--------
1. **未知模型必须有合理默认值**，不能因为不认识就崩。
   默认走「OpenAI 兼容 + 保守能力」，这是行业最大公约数。
2. **能力是可降级的，不是布尔判决。** ``supports_system_role=False``
   不代表不能用 system 内容，而是「要折进 user」。
3. **判定要能被审计。** ``profile_for("xxx").why`` 说明为什么这么判，
   否则线上出问题只能靠猜。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

__all__ = [
    "ModelProfile",
    "JSONStyle",
    "ToolStyle",
    "describe_matrix",
    "extract_reasoning",
    "json_instruction",
    "normalize_messages",
    "normalize_tools",
    "profile_for",
    "split_system",
]


# ------------------------------------------------------------------ 枚举


class JSONStyle:
    """怎么让这个模型稳定吐 JSON。"""

    #: 原生 response_format={"type":"json_object"}
    NATIVE = "native"
    #: 原生 json_schema（结构化输出，OpenAI 新版 / Gemini）
    SCHEMA = "schema"
    #: 只能在提示词里要求，且要强调「不要 markdown、不要解释」
    PROMPT = "prompt"
    #: 连提示词都不太稳，必须靠解析层兜（对应 json_resilient）
    PROMPT_FRAGILE = "prompt_fragile"


class ToolStyle:
    """工具调用协议。"""

    #: 原生 tools/tool_calls（OpenAI 方言）
    NATIVE = "native"
    #: 无原生支持，靠提示词约定 + 文本解析
    PROMPT = "prompt"


@dataclass(frozen=True)
class ModelProfile:
    """一个模型家族的实测能力。

    字段全部是**能力描述**，不含任何业务逻辑 —— 这样换模型时只需要
    在这里加一条，不用改调用链。
    """

    family: str
    label: str
    #: 是否接受 role=system。False 时由 normalize_messages 折进首条 user。
    supports_system_role: bool = True
    #: JSON 输出方式，见 JSONStyle
    json_style: str = JSONStyle.NATIVE
    #: 工具调用方式，见 ToolStyle
    tool_style: str = ToolStyle.NATIVE
    #: 思考内容的字段名，按顺序尝试
    reasoning_fields: tuple[str, ...] = ("reasoning_content", "reasoning")
    #: 默认上下文窗口（token）。0 = 未知，交给别处按配置兜。
    context_window: int = 128_000
    #: 温度合法区间
    temp_range: tuple[float, float] = (0.0, 2.0)
    #: 记忆块偏好：bullet = 干列表；narrative = 成段叙述
    memory_style: str = "bullet"
    #: 是否支持 stream_options.include_usage
    supports_stream_usage: bool = True
    #: 是否支持并行工具调用
    supports_parallel_tools: bool = True
    #: 是否「推理优先」模型：思考也算进 max_tokens。
    #: 标 True 时调用方必须给足预算，否则会出现「700 个 token 里
    #: 698 个用于思考，正文只吐 2 个字」——请求成功、内容报废。
    reasoning_heavy: bool = False
    #: 思考型模型的实际最小输出预算；0 表示使用通用下限。
    min_output_tokens: int = 0
    #: 是否支持 chat_template_kwargs.enable_thinking。
    supports_thinking_toggle: bool = False
    #: 判定依据（写给人看，便于线上排查）
    why: str = ""
    #: 额外说明，会拼进系统提示
    notes: tuple[str, ...] = field(default_factory=tuple)


# ------------------------------------------------------------------ 家族识别
# 顺序有意义：越具体的排前面。用 model id 的小写形式匹配。

_FAMILIES: list[tuple[str, re.Pattern[str], dict[str, Any]]] = [
    # ---- DeepSeek：原生 json_object，支持 system，思考字段 reasoning_content
    ("deepseek", re.compile(r"deepseek|^ds-|deepseek[-_]?(chat|reasoner|coder|v\d)"), {
        "label": "DeepSeek",
        "reasoning_fields": ("reasoning_content", "reasoning"),
        "context_window": 128_000,
        "why": "DeepSeek 官方协议：reasoning_content 承载思考，支持 json_object",
    }),
    # ---- 书生 Sage-A1.5：Qwen3 系，原生工具调用与思考字段
    ("sage", re.compile(r"sage[-_]?a1\.5|internscience/sage|书生"), {
        "label": "书生 Sage-A1.5",
        "json_style": JSONStyle.NATIVE,
        "tool_style": ToolStyle.NATIVE,
        "reasoning_fields": ("reasoning_content", "reasoning"),
        "context_window": 262_144,
        "reasoning_heavy": True,
        "min_output_tokens": 12_288,
        "supports_thinking_toggle": True,
        "why": "Sage-A1.5 官方兼容部署支持 qwen3 思考解析与 qwen3_coder 工具解析；工具/JSON 可关闭思考，实测长思考可超过 5600 token",
        "notes": ("思考计入输出预算；工具调用必须等模型返回 tool_calls，不能把 JSON 文本当执行结果。",),
    }),
    # ---- 通义千问：老版本不吃 system
    ("qwen-legacy", re.compile(r"qwen(?:-|_)?(?:turbo|plus|max|vl)?.*?(?:v1|1\.5)|qwen-7b|qwen-14b|qwen-72b"), {
        "label": "Qwen（旧版 1.x）",
        "supports_system_role": False,
        "why": "Qwen 1.x 的 chat template 没有 system 槽位，system 会被丢弃",
    }),
    ("qwen", re.compile(r"qwen|通义|tongyi"), {
        "label": "通义千问",
        "context_window": 131_072,
        "why": "Qwen 2.x 起支持 system 与 json_object",
    }),
    # ---- GLM / 智谱
    ("glm", re.compile(r"^glm|chatglm|zhipu|智谱"), {
        "label": "GLM / 智谱",
        "context_window": 128_000,
        "why": "GLM-4 起支持 system 与 json_object；思考字段为 reasoning_content",
    }),
    # ---- 商汤日日新
    ("sensenova", re.compile(r"sensenova|sensechat|日日新|商汤"), {
        "label": "商汤日日新",
        "context_window": 128_000,
        "why": "SenseNova 走 OpenAI 兼容协议，平台内模型窗口不一，按 128K 保守估",
    }),
    # ---- Claude：不吃 json_object，思考字段 thinking
    ("claude", re.compile(r"claude|anthropic"), {
        "label": "Claude",
        "json_style": JSONStyle.PROMPT,
        "reasoning_fields": ("thinking", "reasoning_content", "reasoning"),
        "context_window": 200_000,
        "temp_range": (0.0, 1.0),
        "memory_style": "narrative",
        "why": "Claude 无 response_format，靠提示词约束；扩展思考在 thinking 字段；温度上限 1.0",
        "notes": ("不要用 markdown 代码块包裹 JSON。",),
    }),
    # ---- OpenAI 推理系（o1/o3）：不吃 system，不吃 temperature，不吃 json_object
    ("openai-reasoning", re.compile(r"^o[134](?:-|_|$)|o[134]-(?:mini|preview)"), {
        "label": "OpenAI 推理模型",
        "supports_system_role": False,
        "json_style": JSONStyle.PROMPT,
        "temp_range": (1.0, 1.0),
        "context_window": 200_000,
        "reasoning_heavy": True,
        "why": "o 系列用 developer 而非 system，且不接受 temperature/json_object；思考计入输出上限",
    }),
    ("openai", re.compile(r"^gpt-|^chatgpt|openai|^text-davinci"), {
        "label": "OpenAI",
        "json_style": JSONStyle.SCHEMA,
        "context_window": 128_000,
        "why": "GPT-4o 起支持 json_schema 结构化输出",
    }),
    # ---- Gemini：思考字段 thinking，温度上限 2，但 json 用 response_mime_type
    ("gemini", re.compile(r"gemini|google|palm|bison"), {
        "label": "Gemini",
        "json_style": JSONStyle.PROMPT,
        "reasoning_fields": ("thinking", "reasoning_content", "reasoning"),
        "context_window": 1_000_000,
        "memory_style": "narrative",
        "why": "Gemini 走 response_mime_type 而非 response_format，这里按提示词约束保守处理",
    }),
    # ---- Kimi / Moonshot
    ("moonshot", re.compile(r"moonshot|kimi"), {
        "label": "Kimi / Moonshot",
        "context_window": 128_000,
        "why": "Moonshot 兼容 OpenAI 协议",
    }),
    # ---- 豆包 / 火山
    ("doubao", re.compile(r"doubao|volc|火山|ark-"), {
        "label": "豆包 / 火山方舟",
        "context_window": 128_000,
        "why": "火山方舟兼容 OpenAI 协议",
    }),
    # ---- 混元
    ("hunyuan", re.compile(r"hunyuan|混元"), {
        "label": "腾讯混元",
        "context_window": 128_000,
        "why": "混元兼容 OpenAI 协议，部分版本不支持 json_object",
        "json_style": JSONStyle.PROMPT,
    }),
    # ---- 文心
    ("ernie", re.compile(r"ernie|wenxin|文心|baidu"), {
        "label": "文心一言",
        "json_style": JSONStyle.PROMPT,
        "context_window": 128_000,
        "why": "文心 v2 接口与 OpenAI 有差异，JSON 靠提示词更稳",
    }),
    # ---- MiniMax
    ("minimax", re.compile(r"minimax|abab"), {
        "label": "MiniMax",
        "json_style": JSONStyle.PROMPT,
        "context_window": 245_760,
        "why": "abab 系列对 response_format 支持不完整",
    }),
    # ---- 零一万物
    ("yi", re.compile(r"^yi-|01-ai|零一万物"), {
        "label": "零一万物 Yi",
        "context_window": 200_000,
        "why": "Yi 兼容 OpenAI 协议",
    }),
    # ---- Llama / 开源自建
    ("llama", re.compile(r"llama|mistral|mixtral|qwen2|internlm|baichuan|glm-?4-?9b"), {
        "label": "开源自建（Llama/Mistral 系）",
        "json_style": JSONStyle.PROMPT_FRAGILE,
        "tool_style": ToolStyle.PROMPT,
        "context_window": 32_768,
        "supports_parallel_tools": False,
        "why": "自建部署的 chat template 差异极大，JSON 与工具调用都按最保守处理",
        "notes": ("输出必须能被容错解析器兜住。",),
    }),
]

#: 完全不认识时的默认值：行业最大公约数（OpenAI 兼容）
_DEFAULT = ModelProfile(
    family="unknown",
    label="未登记模型（按 OpenAI 兼容保守处理）",
    json_style=JSONStyle.PROMPT,
    context_window=32_768,
    why="模型 id 未命中任何已知家族，按最小公约数处理：提示词约束 JSON、保守上下文窗口",
    notes=("这是保守默认，不代表该模型真实能力。",),
)

#: 小上下文模型要额外提醒
_SMALL_CTX = 32_768


def profile_for(model_id: str) -> ModelProfile:
    """按模型 id 认出家族，给出能力矩阵。

    认不出时返回保守默认，**不抛异常** —— 「不认识这个模型」不该让
    用户连话都说不了。
    """
    raw = str(model_id or "").strip()
    if not raw:
        return ModelProfile(
            family="unknown", label="未指定模型",
            json_style=JSONStyle.PROMPT, context_window=_SMALL_CTX,
            why="没有模型 id",
        )
    key = raw.lower()

    for family, pattern, overrides in _FAMILIES:
        if not pattern.search(key):
            continue
        base: dict[str, Any] = {
            "family": family,
            "label": str(overrides.get("label") or family),
            "why": str(overrides.get("why") or ""),
        }
        for name, value in overrides.items():
            if name in {"label", "why"}:
                continue
            base[name] = value
        profile = ModelProfile(**base)
        # 名字里带 4k/8k/32k 这类后缀时，按后缀修正窗口 —— 比家族默认更可信
        ctx_hint = _context_hint(key)
        if ctx_hint:
            profile = ModelProfile(**{**_as_dict(profile), "context_window": ctx_hint,
                                      "why": profile.why + f"；id 后缀声明 {ctx_hint} 窗口"})
        # 推理优先：名字里能认出来的，先标上；认不出的靠运行时用量兜
        if _REASONING_HINT.search(key) and not profile.reasoning_heavy:
            profile = ModelProfile(**{**_as_dict(profile), "reasoning_heavy": True,
                                      "why": profile.why + "；名字表明是推理模型"})
        return profile

    return _DEFAULT


def _as_dict(profile: ModelProfile) -> dict[str, Any]:
    return {
        "family": profile.family,
        "label": profile.label,
        "supports_system_role": profile.supports_system_role,
        "json_style": profile.json_style,
        "tool_style": profile.tool_style,
        "reasoning_fields": profile.reasoning_fields,
        "context_window": profile.context_window,
        "temp_range": profile.temp_range,
        "memory_style": profile.memory_style,
        "supports_stream_usage": profile.supports_stream_usage,
        "supports_parallel_tools": profile.supports_parallel_tools,
        "reasoning_heavy": profile.reasoning_heavy,
        "min_output_tokens": profile.min_output_tokens,
        "supports_thinking_toggle": profile.supports_thinking_toggle,
        "why": profile.why,
        "notes": profile.notes,
    }


_CTX_SUFFIX = re.compile(r"(?<!\d)(\d{1,3})\s*k(?![a-z])")

#: 推理优先模型的 id 特征。实测踩过：glm-5.2 把 700 个 token 里 698 个
#: 花在 reasoning_content 上，正文只剩 2 个字符。
_REASONING_HINT = re.compile(
    r"reasoner|reasoning|thinking|glm-?[45]|glm-?5|qwen3|qwq|o[134](?:-|_|$)|"
    r"deepseek-r1|deepseek-flash|marco-o1|skywork-o1"
)


def _context_hint(model_key: str) -> int:
    """从 ``moonshot-v1-128k`` 这种名字里读出窗口。"""
    m = _CTX_SUFFIX.search(model_key)
    if not m:
        return 0
    try:
        k = int(m.group(1))
    except ValueError:
        return 0
    # 4k~2048k 之间才认，避免把「gpt-4」读成 4K
    if 4 <= k <= 2048:
        return k * 1024
    return 0


# ------------------------------------------------------------------ 消息规范化


def split_system(messages: Iterable[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """把 system 内容从消息里拆出来。"""
    system_parts: list[str] = []
    rest: list[dict[str, Any]] = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        if str(msg.get("role") or "") == "system":
            text = _content_to_text(msg.get("content"))
            if text:
                system_parts.append(text)
            continue
        rest.append(dict(msg))
    return "\n\n".join(system_parts), rest


def _content_to_text(content: Any) -> str:
    """把 content 压成纯文本（多模态块只取 text 部分）。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if block.get("type") in (None, "text") and block.get("text"):
                    parts.append(str(block["text"]))
        return "\n".join(parts)
    return str(content)


def normalize_messages(
    messages: Iterable[dict[str, Any]],
    profile: ModelProfile,
) -> list[dict[str, Any]]:
    """按目标模型能力改写消息列表。

    ``supports_system_role=False`` 时，system 内容会折进**第一条 user**
    的前面，而不是丢掉 —— 丢掉等于把人格和规矩全扔了，模型会突然
    开始不守约束，而日志里没有任何异常。
    """
    system_text, rest = split_system(messages)
    if profile.supports_system_role:
        out: list[dict[str, Any]] = []
        if system_text:
            out.append({"role": "system", "content": system_text})
        out.extend(rest)
        return out

    # 不支持 system：折进首条 user；没有 user 就造一条
    if not system_text:
        return rest
    merged = list(rest)
    for i, msg in enumerate(merged):
        if str(msg.get("role") or "") == "user":
            original = _content_to_text(msg.get("content"))
            merged[i] = {
                **msg,
                "content": f"{system_text}\n\n{original}" if original else system_text,
            }
            return merged
    merged.insert(0, {"role": "user", "content": system_text})
    return merged


# ------------------------------------------------------------------ JSON 指令


def json_instruction(profile: ModelProfile, schema_hint: str = "") -> str:
    """给「不支持原生 json_mode」的模型补一句正确姿势的约束。

    这段话不是随便写的：实测越啰嗦越容易被忽略，关键是**否定项**
    （不要 markdown、不要解释），否则模型极爱包一层 ```json。
    """
    if profile.json_style in (JSONStyle.NATIVE, JSONStyle.SCHEMA):
        return ""
    lines = ["只输出一个 JSON 对象。"]
    lines.append("不要用 markdown 代码块包裹，不要在 JSON 前后写任何解释或客套。")
    lines.append("字符串内不要出现裸换行，需要换行请用 \\n 转义。")
    lines.append("不要留尾逗号，不要用单引号，不要写注释。")
    if schema_hint:
        lines.append(f"结构要求：{schema_hint}")
    return "\n".join(lines)


# ------------------------------------------------------------------ 工具规范化


def normalize_tools(
    tools: list[dict[str, Any]] | None,
    profile: ModelProfile,
) -> tuple[list[dict[str, Any]] | None, str]:
    """返回 ``(可传给接口的 tools, 需要补进提示词的工具说明)``。

    不支持原生工具调用的模型，工具说明改用文本约定，并明确要求
    输出一个固定结构 —— 再交给上层解析。
    """
    if not tools:
        return None, ""
    if profile.tool_style == ToolStyle.NATIVE:
        return tools, ""
    lines = ["你可以调用下面这些工具。要调用时，只输出一个 JSON：",
             '{"tool": "工具名", "args": {参数}}', "", "可用工具："]
    for tool in tools:
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = str(fn.get("name") or "")
        desc = str(fn.get("description") or "")
        params = fn.get("parameters") or {}
        props = params.get("properties") if isinstance(params, dict) else None
        arg_names = "、".join(props.keys()) if isinstance(props, dict) else ""
        lines.append(f"- {name}：{desc}" + (f"（参数：{arg_names}）" if arg_names else ""))
    return None, "\n".join(lines)


# ------------------------------------------------------------------ 思考字段


def extract_reasoning(delta: dict[str, Any], profile: ModelProfile) -> str:
    """从流式/非流式 delta 里取思考内容。

    >> 按家族顺序试，取第一个非空 <<
    写成 ``if "reasoning_content" in delta`` 就只能吃 DeepSeek 一家；
    写成四个 if 累加，则在模型同时给两个字段时会把同一段思考拼两遍。
    """
    if not isinstance(delta, dict):
        return ""
    for name in profile.reasoning_fields:
        value = delta.get(name)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, list):
            # reasoning_details 这类是块数组
            parts: list[str] = []
            for item in value:
                if isinstance(item, dict):
                    for key in ("text", "content", "summary"):
                        if isinstance(item.get(key), str) and item[key]:
                            parts.append(item[key])
                            break
                elif isinstance(item, str):
                    parts.append(item)
            if parts:
                return "".join(parts)
    return ""


# ------------------------------------------------------------------ 审计


def describe_matrix(profiles: Iterable[ModelProfile] | None = None) -> str:
    """能力矩阵的可读快照，供设置面板与自检用。"""
    rows = list(profiles) if profiles is not None else [
        profile_for(m) for m in (
            "deepseek-chat", "glm-5.2", "qwen2.5-72b", "claude-sonnet-4",
            "gpt-4o", "o3-mini", "gemini-2.5-pro", "kimi-k2",
            "doubao-pro-32k", "hunyuan-turbo", "ernie-4.0", "llama-3.1-70b",
            "完全没见过的模型",
        )
    ]
    head = f"{'家族':<28}{'system':<8}{'JSON':<14}{'工具':<10}{'窗口':>10}  思考字段"
    lines = [head, "-" * len(head)]
    for p in rows:
        lines.append(
            f"{p.label[:26]:<28}"
            f"{'支持' if p.supports_system_role else '折叠':<8}"
            f"{p.json_style:<14}"
            f"{p.tool_style:<10}"
            f"{p.context_window:>10}  "
            f"{'/'.join(p.reasoning_fields[:2])}"
        )
    return "\n".join(lines)
