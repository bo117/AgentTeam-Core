"""供应商预设表：内置各家 endpoint，选一个填 Key 就能用。

为什么要有这张表
----------------
「支持 9000 个模型」是句废话 —— 去重之后真正不同的模型只有几十个，
剩下全是同一模型在不同渠道的别名。用户真正需要的是另一件事：

  **别让我手抄 base_url。** 想用阶跃 Step、美团 LongCat、硅基流动，
  应该在下拉里选得到，而不是去翻文档找地址。

所以这张表的单位是**供应商**，不是模型。字段只有接入所必需的东西：
地址、协议、鉴权方式、文档链接、以及「这个地址我核过没有」。

诚实标注
--------
``verified`` 表示「我实际连过这个地址，见过它的错误响应」。
没核过的写 False，界面上要显示出来 —— 编一个看起来很像的地址，
比不给更糟：用户会拿它去试，然后得到 401/404，还以为是自己 Key 错了。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

__all__ = [
    "PROTOCOL_ANTHROPIC",
    "PROTOCOL_GEMINI",
    "PROTOCOL_OPENAI",
    "ProviderPreset",
    "dedupe_models",
    "find_preset",
    "list_presets",
    "presets_for_protocol",
]

PROTOCOL_OPENAI = "openai"        # /chat/completions
PROTOCOL_ANTHROPIC = "anthropic"  # /v1/messages
PROTOCOL_GEMINI = "gemini"        # :generateContent

#: 鉴权方式
AUTH_BEARER = "bearer"            # Authorization: Bearer <key>
AUTH_X_API_KEY = "x-api-key"      # x-api-key: <key>
AUTH_QUERY = "query"              # ?key=<key>（Gemini 用）


@dataclass(frozen=True)
class ProviderPreset:
    id: str
    label: str
    base_url: str
    protocol: str = PROTOCOL_OPENAI
    auth: str = AUTH_BEARER
    #: 分组：官方 / 国内平台 / 自建 / 中转 / 境外
    group: str = "国内平台"
    #: 已知模型名（可空。空的就去 /models 拉，不编）
    models_hint: tuple[str, ...] = field(default_factory=tuple)
    #: 用户可能怎么叫它。中文简称、英文别名、旧名都算。
    #: >> 为什么必须有 <<
    #: 用户嘴上说的是「豆包」「通义」「美团」，不是 volcengine / dashscope。
    #: 只按 id 和 label 匹配，这些常见叫法全都搜不到 ——
    #: 于是「内置预设」在用户眼里等于不存在，又回到手抄地址。
    aliases: tuple[str, ...] = field(default_factory=tuple)
    #: 我是否实际连过这个地址
    verified: bool = False
    doc_url: str = ""
    note: str = ""
    #: 本地路由是否支持（协议不支持时明确写原因，不要静默失败）
    router_support: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "base_url": self.base_url,
            "protocol": self.protocol,
            "auth": self.auth,
            "group": self.group,
            "models_hint": list(self.models_hint),
            "verified": self.verified,
            "doc_url": self.doc_url,
            "note": self.note,
            "router_support": self.router_support,
        }


#: 预设表。**顺序即界面顺序**：国内直连的排前面，境外的排后面并标注。
PRESETS: tuple[ProviderPreset, ...] = (
    # ------------------------------------------------ 官方（国内直连）
    ProviderPreset(
        "deepseek", "DeepSeek 官方", "https://api.deepseek.com/v1",
        models_hint=("deepseek-flash", "deepseek-v4-pro"),
        verified=True, group="官方",
        aliases=("深度求索", "DS", "deepseek官方"),
        doc_url="https://api-docs.deepseek.com",
        note="当前在售两个模型名：deepseek-flash（V4.1-Flash）与 deepseek-v4-pro；"
             "deepseek-chat / deepseek-reasoner 已于 2026-07-24 弃用，旧名会被路由到新模型。",
    ),
    ProviderPreset(
        "sensenova", "商汤日日新", "https://api.sensenova.cn/compatible-mode/v1",
        group="官方", doc_url="https://platform.sensenova.cn",
        aliases=('商汤', '日日新', 'SenseNova'),
        note="OpenAI 兼容模式路径；另有人工智能计算中心版地址，按账号归属选。",
    ),
    ProviderPreset(
        "internai", "上海人工智能实验室 · 书生端砚",
        "https://discovery-api.intern-ai.org.cn/v1",
        models_hint=("Sage-A1.5", "deepseek-v4.1-flash-1017"),
        group="官方", verified=False,
        aliases=("书生", "端砚", "上海人工智能实验室", "Sage", "InternAI"),
        doc_url="https://discovery.intern-ai.org.cn/token-plan/home",
        note="OpenAI 兼容；Key 与模型 ID 以书生·端砚控制台为准。",
    ),
    ProviderPreset(
        "zhipu", "智谱 GLM", "https://open.bigmodel.cn/api/paas/v4",
        models_hint=("glm-4.6", "glm-4.5"),
        group="官方", doc_url="https://open.bigmodel.cn/dev/api",
        aliases=('智谱', 'GLM', 'chatglm'),
        note="路径是 /api/paas/v4，不是 /v1 —— 抄错路径会 404。",
    ),
    ProviderPreset(
        "moonshot", "月之暗面 Kimi", "https://api.moonshot.cn/v1",
        models_hint=("kimi-k2", "moonshot-v1-128k"),
        group="官方", doc_url="https://platform.moonshot.cn/docs",
        aliases=('Kimi', '月之暗面', 'kimi'),
    ),
    ProviderPreset(
        "minimax", "MiniMax", "https://api.minimax.chat/v1",
        models_hint=("MiniMax-M3", "MiniMax-M2.5"),
        group="官方", doc_url="https://platform.minimaxi.com",
        aliases=('MiniMax', 'abab'),
    ),
    ProviderPreset(
        "stepfun", "阶跃星辰 Step", "https://api.stepfun.com/v1",
        models_hint=("step-3", "step-2-16k"),
        group="官方", verified=False,
        aliases=('阶跃', '阶跃星辰', 'Step', 'step'),
        doc_url="https://platform.stepfun.com/docs",
        note="地址已按官方文档填，模型名随版本变化，以 /models 返回为准。",
    ),
    ProviderPreset(
        "longcat", "美团 LongCat", "https://api.longcat.chat/openai/v1",
        group="官方", verified=False,
        aliases=('美团', 'LongCat', 'longcat'),
        doc_url="https://longcat.chat",
        note="**地址未核验**：美团对外接口路径以控制台为准，"
             "填之前先看控制台给的 base_url，别照抄这里。",
    ),
    ProviderPreset(
        "baichuan", "百川智能", "https://api.baichuan-ai.com/v1",
        group="官方", verified=False, doc_url="https://platform.baichuan-ai.com/docs",
        aliases=('百川',),
    ),
    ProviderPreset(
        "lingyiwanwu", "零一万物 Yi", "https://api.lingyiwanwu.com/v1",
        group="官方", verified=False, doc_url="https://platform.lingyiwanwu.com/docs",
        aliases=('零一万物', 'Yi', '01ai'),
    ),
    ProviderPreset(
        "qianfan", "百度千帆", "https://qianfan.baidubce.com/v2",
        group="官方", verified=False, doc_url="https://cloud.baidu.com/doc/qianfan-api",
        aliases=('百度', '千帆', '文心', 'ERNIE', 'ernie'),
        note="千帆 v2 兼容 OpenAI 协议；v1 是另一套签名鉴权，不通用。",
    ),
    # ------------------------------------------------ 国内聚合平台
    ProviderPreset(
        "siliconflow", "硅基流动 SiliconFlow", "https://api.siliconflow.cn/v1",
        group="国内平台", verified=False,
        aliases=('硅基', '硅基流动', 'silicon'),
        doc_url="https://docs.siliconflow.cn",
        note="一把 Key 调多家开源模型，模型名带组织前缀，如 deepseek-ai/DeepSeek-V3。",
    ),
    ProviderPreset(
        "dashscope", "阿里百炼 DashScope", "https://dashscope.aliyuncs.com/compatible-mode/v1",
        group="国内平台", verified=False,
        aliases=('通义', '通义千问', 'Qwen', '千问', '阿里', '百炼'),
        doc_url="https://help.aliyun.com/zh/model-studio",
        note="必须带 /compatible-mode/v1；地域与 Key 要匹配，跨地域会 401。",
    ),
    ProviderPreset(
        "volcengine", "火山方舟", "https://ark.cn-beijing.volces.com/api/v3",
        group="国内平台", verified=False,
        aliases=('豆包', 'doubao', '火山', '火山引擎', 'ark'),
        doc_url="https://www.volcengine.com/docs/82379",
        note="路径是 /api/v3；模型要用「接入点 ID」或 doubao- 开头的名字。",
    ),
    ProviderPreset(
        "hunyuan", "腾讯混元", "https://api.hunyuan.cloud.tencent.com/v1",
        group="国内平台", verified=False,
        aliases=('混元', '腾讯'),
        doc_url="https://cloud.tencent.com/document/product/1729",
    ),
    # ------------------------------------------------ 本地/自建
    ProviderPreset(
        "ollama", "Ollama（本机）", "http://127.0.0.1:11434/v1",
        group="本地自建", verified=False,
        aliases=('本机', '本地ollama'),
        doc_url="https://ollama.com",
        note="本机跑模型，不花钱、不出网。模型名就是 ollama list 里的名字。",
    ),
    ProviderPreset(
        "vllm", "vLLM / SGLang（自建）", "http://127.0.0.1:8000/v1",
        group="本地自建", verified=False,
        aliases=('vllm', 'sglang', '自建'),
        note="自己起的推理服务默认就是这个地址；模型名用 --served-model-name 指定的。",
    ),
    ProviderPreset(
        "lmstudio", "LM Studio（本机）", "http://127.0.0.1:1234/v1",
        group="本地自建", verified=False, doc_url="https://lmstudio.ai",
        aliases=('LM Studio', 'lmstudio'),
    ),
    # ------------------------------------------------ 境外（明确标注）
    ProviderPreset(
        "openai", "OpenAI", "https://api.openai.com/v1",
        group="境外（需网络可达）", verified=False,
        aliases=('GPT', 'gpt', 'chatgpt'),
        doc_url="https://platform.openai.com/docs",
    ),
    ProviderPreset(
        "anthropic", "Anthropic Claude", "https://api.anthropic.com",
        protocol=PROTOCOL_ANTHROPIC, auth=AUTH_X_API_KEY,
        group="境外（需网络可达）", verified=False,
        aliases=('Claude', 'claude'),
        doc_url="https://docs.anthropic.com",
        note="原生协议是 /v1/messages，不是 OpenAI 格式；本地路由会做转换。",
    ),
    ProviderPreset(
        "gemini", "Google Gemini", "https://generativelanguage.googleapis.com/v1beta",
        protocol=PROTOCOL_GEMINI, auth=AUTH_QUERY,
        group="境外（需网络可达）", verified=False,
        aliases=('谷歌', 'google', 'Gemini'),
        doc_url="https://ai.google.dev",
        note="协议是 generateContent，与 OpenAI 差异最大。",
    ),
    ProviderPreset(
        "openrouter", "OpenRouter", "https://openrouter.ai/api/v1",
        group="境外（需网络可达）", verified=False, doc_url="https://openrouter.ai/docs",
        aliases=('openrouter',),
    ),
    ProviderPreset(
        "groq", "Groq", "https://api.groq.com/openai/v1",
        group="境外（需网络可达）", verified=False, doc_url="https://console.groq.com/docs",
        aliases=('groq',),
    ),
    ProviderPreset(
        "mistral", "Mistral", "https://api.mistral.ai/v1",
        group="境外（需网络可达）", verified=False, doc_url="https://docs.mistral.ai",
        aliases=('mistral',),
    ),
    ProviderPreset(
        "xai", "xAI Grok", "https://api.x.ai/v1",
        group="境外（需网络可达）", verified=False, doc_url="https://docs.x.ai",
        aliases=('Grok', 'grok', 'xai'),
    ),
    ProviderPreset(
        "nvidia", "NVIDIA NIM", "https://integrate.api.nvidia.com/v1",
        group="境外（需网络可达）", verified=False, doc_url="https://build.nvidia.com",
        aliases=('英伟达', 'NIM', 'nvidia'),
    ),
    ProviderPreset(
        "amd-tokenfactory", "AMD Token Factory（中国站）",
        "https://developer.amd.com.cn/radeon/api/v1",
        group="免费额度", verified=True,
        aliases=('AMD', 'amd', 'tokenfactory', 'Token Factory'),
        doc_url="https://developer.amd.com.cn/radeon/tokenfactory",
        note="免费常开、不吃额度积分；Key 以 rc- 开头。"
             "注意：全球站 Token Lab 需要境外网络，两者账号与 Key 不通用。",
    ),
    # ------------------------------------------------ 中转 / 自定义
    ProviderPreset(
        "custom", "自定义中转站", "",
        group="中转 / 自定义", verified=True,
        aliases=('自定义', '中转站', '中转', 'other'),
        note="任何 OpenAI 兼容地址都能填。中转站的地址、模型名由站方给，"
             "填之前先问清是否 OpenAI 格式。",
    ),
)


def list_presets(group: str = "") -> list[ProviderPreset]:
    """按分组列出。不传 group 返回全部（顺序即展示顺序）。"""
    if not group:
        return list(PRESETS)
    return [p for p in PRESETS if p.group == group]


def find_preset(ident: str) -> ProviderPreset | None:
    """按 id / 标签 / 别名模糊找。

    用户嘴上说的是「豆包」「通义」「美团 Step」，不是 volcengine / dashscope。
    只匹配 id 和 label，这些常见叫法全都搜不到，内置预设就等于不存在。
    """
    key = str(ident or "").strip().lower()
    if not key:
        return None
    # 1. id 精确
    for p in PRESETS:
        if p.id.lower() == key:
            return p
    # 2. 别名精确（用户直接报名字）
    for p in PRESETS:
        for alias in p.aliases:
            if str(alias).lower() == key:
                return p
    # 3. id / 标签 / 别名 包含
    for p in PRESETS:
        haystack = [p.id.lower(), p.label.lower()] + [str(a).lower() for a in p.aliases]
        if any(key in item for item in haystack):
            return p
    return None


def presets_for_protocol(protocol: str) -> list[ProviderPreset]:
    return [p for p in PRESETS if p.protocol == protocol]


def groups() -> list[str]:
    seen: list[str] = []
    for p in PRESETS:
        if p.group not in seen:
            seen.append(p.group)
    return seen


def _normalize_model(name: str) -> str:
    """把模型名归一，用于判断「是不是同一个模型」。

    各家写法差异极大：
      deepseek-ai/DeepSeek-V3、DeepSeek-V3、deepseek-v3、deepseek-v3.1
    归一只做三件事：取最后一段、转小写、去掉 -/_ 差异。
    **不做版本折叠** —— v3 和 v3.1 是两个模型，不能合并。
    """
    text = str(name or "").strip().lower()
    if "/" in text:
        text = text.rsplit("/", 1)[-1]
    text = text.replace("_", "-")
    text = text.replace(" ", "-")
    while "--" in text:
        text = text.replace("--", "-")
    return text.strip("-")


def dedupe_models(names: Iterable[str]) -> dict[str, list[str]]:
    """把同一模型的多个别名归到一组。

    返回 ``{归一后的名字: [原始别名...]}``。
    这就是「9000 个模型有一堆重复」的正解：不是去数 id，
    而是**认出哪些 id 其实是同一个东西**。
    """
    buckets: dict[str, list[str]] = {}
    for raw in names:
        if not raw:
            continue
        key = _normalize_model(raw)
        if not key:
            continue
        bucket = buckets.setdefault(key, [])
        if raw not in bucket:
            bucket.append(raw)
    return buckets


def known_model_index() -> dict[str, list[str]]:
    """把预设里声明过的模型名做成索引，顺带看出重名。"""
    collected: list[str] = []
    for p in PRESETS:
        collected.extend(p.models_hint)
    return dedupe_models(collected)
