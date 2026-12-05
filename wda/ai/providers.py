"""AI 供应商注册表 —— 「原生支持」的核心。

为什么需要它
------------
用户不应该去翻文档抄 base_url 和模型名。这里把 DeepSeek 和商汤日日新
（SenseNova）的官方端点、可用模型、默认参数、申请入口全部内置成预设：
用户只需要提供 ``api_key``，其余自动带出。

同时注册表是**可扩展**的：新增一家供应商 = 在 ``PRESETS`` 里加一条，
不需要改客户端、不需要改 Agent、不需要改前端。

信息核验时间：2026-12-04
-----------------------
- 依据各家官方文档 / 控制台与 OpenRouter 公开模型目录逐个核对；
  商汤新平台的模型清单是直接调用本机 Key 的 ``/v1/models`` 拿到的。
- DeepSeek 现役对话模型只有两个：``deepseek-flash``（V4.1-Flash-1017）
  与 ``deepseek-v4-pro``。
- 零一万物开放平台已于 2026-09-03 停止 API 服务，不再列入供应商列表。
- 模型更新很快，内置清单只是“不用查文档也能选对”的起点；
  界面的「线上」页签会按 Key 实时拉取供应商的完整列表。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

# ------------------------------------------------------------------ 数据结构


@dataclass(frozen=True, slots=True)
class ModelSpec:
    id: str
    label: str
    #: 是否推荐作为默认模型
    recommended: bool = False
    #: 是否还能正常调用（False = 已退役/会报错）
    available: bool = True
    #: 是否支持图片输入
    vision: bool = False
    #: 是否可作对话模型（图像生成专用模型为 False）
    chat_capable: bool = True
    #: 上下文窗口（token）。用于算「当前对话占了多少」并触发自动压缩。
    #:
    #: >> 别为了「保险」往小里填 <<
    #: 算小了**有真实代价**：会白白触发压缩、白丢历史，用户还会以为
    #: 这个模型只支持这么点窗口（界面上就是这么显示的）。
    #: 本项目就踩过：deepseek-flash 官方 1M，清单里写的 128K。
    #: 所以按官方文档填真实值，填错了再改；判断不了就别瞎猜。
    context_window: int = 128_000
    #: 单次输出上限（token）。0 = 不知道，按 max_tokens 配置走。
    #: 界面会显示，也用来在用户填了离谱的 max_tokens 时提醒一句。
    max_output: int = 0
    note: str = ""


@dataclass(frozen=True, slots=True)
class ProviderPreset:
    id: str
    label: str
    #: OpenAI 兼容端点。原生供应商必须内置，用户无需填写。
    base_url: str
    key_env: str
    key_url: str
    models: tuple[ModelSpec, ...]
    docs_url: str = ""
    note: str = ""
    #: 供应商层面的默认采样参数（各家默认值不同，这里对齐官方推荐）
    default_temperature: float = 0.7
    default_top_p: float = 1.0
    #: 该端点最大输出 token（用于 clamp 用户配置）
    max_output_tokens: int = 8192
    #: 需要用户手填 base_url（仅 custom 类）
    requires_manual_base_url: bool = False
    tags: tuple[str, ...] = field(default_factory=tuple)
    #: 是否支持 OpenAI 兼容的原生 function calling（tools 参数 + tool_calls 返回）。
    #: False = 只能用提示词里写 JSON 的土办法。
    supports_tools: bool = True

    # -------------------------------------------------------------- 便捷方法

    def default_model(self) -> str:
        for m in self.models:
            if m.recommended and m.available and m.chat_capable:
                return m.id
        for m in self.models:
            if m.available and m.chat_capable:
                return m.id
        return self.models[0].id if self.models else ""

    def model_ids(self) -> list[str]:
        return [m.id for m in self.models]

    def find(self, model_id: str) -> ModelSpec | None:
        for m in self.models:
            if m.id == model_id:
                return m
        return None


@dataclass(slots=True)
class ResolvedEndpoint:
    """最终用于发请求的端点信息。"""

    provider_id: str
    provider_label: str
    base_url: str
    model: str
    api_key: str
    temperature: float
    top_p: float
    #: 推理强度（low / medium / high）；空 = 不传该参数
    reasoning_effort: str = ""
    #: 是否用了内置原生预设（True = 用户没填地址，全靠注册表）
    is_native: bool = True
    warnings: list[str] = field(default_factory=list)

    @property
    def chat_url(self) -> str:
        return self.base_url.rstrip("/") + "/chat/completions"

    @property
    def ready(self) -> bool:
        return bool(self.api_key and self.base_url and self.model)


# ------------------------------------------------------------------ 内置预设

_DEEPSEEK = ProviderPreset(
    id="deepseek",
    label="DeepSeek 官方",
    base_url="https://api.deepseek.com/v1",
    key_env="DEEPSEEK_API_KEY",
    key_url="https://platform.deepseek.com/api_keys",
    docs_url="https://api-docs.deepseek.com/zh-cn",
    note=(
        "截至 2026-12 官方现役对话模型只有 deepseek-flash（V4.1-Flash-1017）"
        "与 deepseek-v4-pro。旧别名 deepseek-chat / deepseek-reasoner 已退役，"
        "v4-flash 系列也已下线并由 V4.1-Flash 接管。"
        "错峰时段（非周一至周五 09:00-12:00 / 14:00-18:00 北京时间）价格减半。"
    ),
    default_temperature=0.7,
    max_output_tokens=8192,
    tags=("国产", "性价比", "原生多模态"),
    models=(
        ModelSpec(
            id="deepseek-flash",
            label="V4.1-Flash-1017（推荐·快·便宜·原生图片理解）",
            recommended=True,
            vision=True,
            # 官方文档（2026-12 核）：上下文 1M，输出最大 384K。
            context_window=1_000_000,
            max_output=384_000,
            note="2026-09-10 发布、10-17 更新到 1017 版；552B MoE，MIT 权重。",
        ),
        ModelSpec(
            id="deepseek-v4-pro",
            label="V4-Pro 0813（复杂推理·旗舰）",
            context_window=1_000_000,
            note="官方 V4 Pro 0813 正式版；文本模型，不支持图片输入。",
        ),
    ),
)

_SENSENOVA = ProviderPreset(
    id="sensenova",
    label="商汤日日新 SenseNova（新平台·公测免费）",
    base_url="https://token.sensenova.cn/v1",
    key_env="SENSENOVA_API_KEY",
    key_url="https://platform.sensenova.cn/console/keys",
    docs_url="https://platform.sensenova.cn/",
    note=(
        "公测期免费：每个模型 1500 次请求 / 5 小时，单账号最多 20 个 Key。"
        "OpenAI 兼容，支持流式、函数调用、JSON 模式与图片输入。"
        "清单按本机 Key 实际调用 /v1/models 核对（2026-12-04）："
        "6.8 Flash / 6.8 Flash Lite 之外，还聚合了 Kimi K3、DeepSeek V4.1 Flash、GLM-5.3。"
        "u1.6-lite 是图像生成专用接口，不能配置为对话模型。"
    ),
    default_temperature=0.6,
    default_top_p=0.95,
    max_output_tokens=32768,
    tags=("国产", "免费公测", "多模态"),
    models=(
        ModelSpec(
            id="sensenova-6.8-flash-lite",
            label="SenseNova 6.8 Flash Lite（推荐·轻量多模态 Agent）",
            recommended=True,
            vision=True,
            context_window=256_000,
            note="适配数据分析与复杂信息呈现场景。",
        ),
        ModelSpec(
            id="sensenova-6.8-flash",
            label="SenseNova 6.8 Flash（统一理解·推理与生成）",
            vision=True,
            context_window=256_000,
            note="6.8 系列完整版，面向数百步复杂任务。",
        ),
        ModelSpec(
            id="kimi-k3",
            label="Kimi K3（聚合托管·1M 上下文·原生多模态 Agent）",
            vision=True,
            context_window=1_000_000,
            note="该端点同时聚合了第三方模型，可一并选用。",
        ),
        ModelSpec(
            id="deepseek-flash",
            label="DeepSeek V4.1 Flash（聚合托管·1M 上下文）",
            vision=True,
            context_window=1_000_000,
        ),
        ModelSpec(
            id="glm-5.3",
            label="GLM-5.3（聚合托管·长程 Coding）",
            context_window=1_000_000,
        ),
        ModelSpec(
            id="sensenova-u1.6-lite",
            label="SenseNova U1.6 Lite（图像生成专用·不可作对话模型）",
            available=False,
            chat_capable=False,
            note="走 /v1/images/generations，不要配置为对话模型。",
        ),
    ),
)

_SENSENOVA_ENT = ProviderPreset(
    id="sensenova-enterprise",
    label="商汤日日新 企业版 ModelStudio",
    base_url="https://api.sensenova.cn/compatible-mode/v2",
    key_env="SENSETIME_API_KEY",
    key_url="https://platform.sensenova.cn/console/keys",
    docs_url="https://www.sensecore.cn/help/docs/model-as-a-service/nova/overview/compatible-mode",
    note=(
        "企业/ModelStudio 合约账号走的旧兼容端点，与免费新平台不通用 Key。"
        "当前主力仍是 SenseNova V6.5 Pro；具体可用型号以企业控制台为准。"
    ),
    default_temperature=0.6,
    default_top_p=0.7,
    max_output_tokens=32768,
    tags=("国产", "企业版"),
    models=(
        ModelSpec(
            id="SenseNova-V6-5-Pro",
            label="SenseNova V6.5 Pro（多模态·旗舰）",
            recommended=True,
            vision=True,
            context_window=128_000,
        ),
        ModelSpec(id="SenseNova-V6-Pro", label="SenseNova V6 Pro（多模态）", vision=True),
        ModelSpec(id="SenseChat-5", label="SenseChat-5（128K 通用）", context_window=128_000),
        ModelSpec(id="SenseChat-Turbo", label="SenseChat-Turbo（快速问答）", context_window=32_000),
        ModelSpec(id="SenseChat-5-Cantonese", label="SenseChat-5-Cantonese（粤语）"),
    ),
)

_MOONSHOT = ProviderPreset(
    id="moonshot",
    label="Moonshot 月之暗面 Kimi",
    base_url="https://api.moonshot.cn/v1",
    key_env="MOONSHOT_API_KEY",
    key_url="https://platform.moonshot.cn/console/api-keys",
    docs_url="https://platform.moonshot.cn/docs",
    note=(
        "K2.5 与 moonshot-v1 全系已于 2026-08-31 下线；K2.6 / K2.7-Code "
        "将于 2026-12 月底全面下线。现役主力是 Kimi K3.1 Pro 与 K3。"
    ),
    tags=("国内", "长上下文", "原生多模态"),
    max_output_tokens=8192,
    models=(
        ModelSpec(
            id="kimi-k3.1-pro",
            label="Kimi K3.1 Pro（推荐·旗舰·1M 上下文）",
            recommended=True,
            vision=True,
            context_window=1_048_576,
            note="3 万亿级参数；官方称迄今最强旗舰，代码/3D/金融研究显著提升。",
        ),
        ModelSpec(
            id="kimi-k3.1-pro-highspeed",
            label="Kimi K3.1 Pro 高速版（约 2–3 倍速）",
            vision=True,
            context_window=1_048_576,
        ),
        ModelSpec(
            id="kimi-k3",
            label="Kimi K3（上代旗舰·开源 2.8T）",
            vision=True,
            context_window=1_048_576,
        ),
    ),
)

_ZHIPU = ProviderPreset(
    id="zhipu",
    label="智谱 AI · GLM",
    base_url="https://open.bigmodel.cn/api/paas/v4",
    key_env="ZHIPUAI_API_KEY",
    key_url="https://open.bigmodel.cn/usercenter/apikeys",
    docs_url="https://open.bigmodel.cn/dev/api",
    note=(
        "GLM-5.4 于 2026-11-23 发布、12-02 开放 API：1M 上下文、128K 输出，"
        "原生支持图像 / 视频 / 文件输入，价格与 GLM-5.3 持平。"
        "GLM-5.3-Flash 有更快更便宜的档位。"
    ),
    tags=("国内", "长上下文", "多模态"),
    models=(
        ModelSpec(
            id="glm-5.4",
            label="GLM-5.4（推荐·旗舰·1M 上下文）",
            recommended=True,
            vision=True,
            context_window=1_048_576,
            max_output=131_072,
            note="Loop Transformer；对标 2–3T 参数级模型，泛 Coding 与视频/图像理解强。",
        ),
        ModelSpec(
            id="glm-5.3",
            label="GLM-5.3（长程 Coding·开源权重）",
            context_window=1_048_576,
        ),
        ModelSpec(
            id="glm-5.3-flash",
            label="GLM-5.3-Flash（快·原生多模态）",
            vision=True,
            context_window=1_048_576,
        ),
        ModelSpec(
            id="glm-4.7",
            label="GLM-4.7（上一代·200K）",
            context_window=202_752,
        ),
    ),
)

_QWEN = ProviderPreset(
    id="qwen",
    label="阿里通义千问（DashScope 兼容模式）",
    base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
    key_env="DASHSCOPE_API_KEY",
    key_url="https://bailian.console.aliyun.com/",
    docs_url="https://help.aliyun.com/zh/model-studio/",
    note=(
        "OpenAI 兼容模式端点。2026-12 主力：Qwen4-Max（2.4T 旗舰）、"
        "Qwen3.8-Max / 3.8-Flash（1M 上下文）、Qwen3.7-Plus（视觉 GUI 智能体）。"
        "模型名以阿里云百炼控制台为准。"
    ),
    tags=("国内", "长上下文", "多模态"),
    models=(
        ModelSpec(
            id="qwen4-max",
            label="Qwen4-Max（推荐·2.4T 旗舰）",
            recommended=True,
            vision=True,
            context_window=1_000_000,
            note="Qwen 系列能力最强的 MoE 旗舰，擅长专业工作与长程自主任务。",
        ),
        ModelSpec(
            id="qwen3.8-max",
            label="Qwen3.8-Max（旗舰·1M 上下文）",
            vision=True,
            context_window=1_000_000,
        ),
        ModelSpec(
            id="qwen3.8-flash",
            label="Qwen3.8-Flash（快·低成本·1M 上下文）",
            vision=True,
            context_window=1_000_000,
        ),
        ModelSpec(
            id="qwen3.7-plus",
            label="Qwen3.7-Plus（视觉 / GUI 智能体）",
            vision=True,
            context_window=1_000_000,
        ),
        ModelSpec(
            id="qwen3.8-omni-flash",
            label="Qwen3.8-Omni-Flash（全模态）",
            vision=True,
            context_window=1_000_000,
        ),
    ),
)

_MINIMAX = ProviderPreset(
    id="minimax",
    label="MiniMax 稀宇科技",
    base_url="https://api.minimax.chat/v1",
    key_env="MINIMAX_API_KEY",
    key_url="https://platform.minimaxi.com/user-center/basic-information/interface-key",
    docs_url="https://platform.minimaxi.com/document",
    note=(
        "MiniMax-M4 于 2026-12-03 发布：2.74T 参数、1M 上下文、原生多模态，"
        "面向多步骤工具调用与长程 Agent。M3.1-Flash 是更快更便宜的档位。"
    ),
    tags=("国内", "长上下文", "多模态"),
    models=(
        ModelSpec(
            id="MiniMax-M4",
            label="MiniMax-M4（推荐·3T 级旗舰·1M 上下文）",
            recommended=True,
            vision=True,
            context_window=1_000_000,
            note="原生多模态，支持图像与视频输入；推理常开。",
        ),
        ModelSpec(
            id="MiniMax-M3.1-Flash",
            label="MiniMax-M3.1-Flash（快·高并发）",
            vision=True,
            context_window=1_048_576,
        ),
        ModelSpec(
            id="MiniMax-M3",
            label="MiniMax-M3（上代旗舰·开源）",
            vision=True,
            context_window=1_048_576,
        ),
    ),
)

_STEPFUN = ProviderPreset(
    id="stepfun",
    label="阶跃星辰 StepFun",
    base_url="https://api.stepfun.com/v1",
    key_env="STEPFUN_API_KEY",
    key_url="https://platform.stepfun.com/interface-key",
    docs_url="https://platform.stepfun.com/docs",
    note=(
        "Step 5 于 2026-12-01 正式发布：600B 稀疏 MoE、1M 上下文、64K 输出，"
        "面向软件工程与知识工作的长程智能体。Step-3.7-Flash 是上一档快模型。"
    ),
    tags=("国内", "长上下文", "多模态"),
    models=(
        ModelSpec(
            id="step-5",
            label="Step 5（推荐·旗舰·1M 上下文）",
            recommended=True,
            vision=True,
            context_window=1_048_576,
            max_output=65_536,
            note="支持文本、图片与视频输入；兼容 OpenAI Responses 格式。",
        ),
        ModelSpec(
            id="step-3.7-flash",
            label="Step-3.7-Flash（快·多模态）",
            vision=True,
            context_window=262_144,
        ),
    ),
)

# 零一万物 Yi 开放平台已于 2026-09-03 停止 API 调用，不再作为可选供应商。
# 保留这段说明是为了让后来的人知道“为什么少了一家”，不要凭旧印象加回来。

_SILICONFLOW = ProviderPreset(
    id="siliconflow",
    label="硅基流动 SiliconFlow（聚合）",
    base_url="https://api.siliconflow.cn/v1",
    key_env="SILICONFLOW_API_KEY",
    key_url="https://cloud.siliconflow.cn/account/ak",
    docs_url="https://docs.siliconflow.cn/",
    note=(
        "聚合多家开源模型：一个 Key 用 DeepSeek / Qwen / GLM / Kimi 等。"
        "2026-10-16 已上架高速版 DeepSeek-V4.1-Flash；模型广场有 170+ 个模型，"
        "「线上」页签会按 Key 拉全量清单，这里的预设只是起点。"
    ),
    tags=("国内", "聚合"),
    models=(
        ModelSpec(
            id="deepseek-ai/DeepSeek-V4.1-Flash",
            label="DeepSeek V4.1 Flash（托管·推荐·1M 上下文）",
            recommended=True,
            vision=True,
            context_window=1_000_000,
            note="1017 版；硅基流动 2026-10-16 上架高速版，闲时价 ¥1/¥4。",
        ),
        ModelSpec(
            id="deepseek-ai/DeepSeek-V4-Pro",
            label="DeepSeek V4 Pro（托管·复杂推理）",
            context_window=1_000_000,
        ),
        ModelSpec(
            id="moonshotai/Kimi-K3",
            label="Kimi K3（托管·1M 上下文·原生多模态）",
            vision=True,
            context_window=1_048_576,
        ),
        ModelSpec(
            id="zai-org/GLM-5.3-Flash",
            label="GLM-5.3-Flash（托管·快·多模态）",
            vision=True,
            context_window=1_048_576,
        ),
        ModelSpec(
            id="moonshotai/Kimi-K2.7-Code",
            label="Kimi K2.7 Code（托管·代码）",
            vision=True,
            context_window=262_144,
            note="K2.7 系列将在 2026-12 月底下线，长期请改用 Kimi K3。",
        ),
    ),
)

_XAI = ProviderPreset(
    id="xai",
    label="xAI · Grok",
    base_url="https://api.x.ai/v1",
    key_env="XAI_API_KEY",
    key_url="https://console.x.ai/",
    docs_url="https://docs.x.ai/",
    note=(
        "OpenAI 兼容；需要可访问的相应网络环境。xAI 的 AI 业务现已并入 "
        "SpaceX Super Intelligence（SpaceXSI）。2026-09 起现役旗舰为 grok-4.7。"
    ),
    tags=("海外",),
    models=(
        ModelSpec(
            id="grok-4.7",
            label="Grok 4.7（推荐·旗舰·500K 上下文）",
            recommended=True,
            vision=True,
            context_window=500_000,
            note="2.1T 新基座；支持 low/medium/high/xhigh 四档推理强度。",
        ),
        ModelSpec(id="grok-4.6", label="Grok 4.6（上代·500K）", vision=True, context_window=500_000),
        ModelSpec(id="grok-4.5", label="Grok 4.5（500K）", vision=True, context_window=500_000),
        ModelSpec(id="grok-4.3", label="Grok 4.3（1M 上下文）", vision=True, context_window=1_000_000),
    ),
)

_OPENAI = ProviderPreset(
    id="openai",
    label="OpenAI",
    base_url="https://api.openai.com/v1",
    key_env="OPENAI_API_KEY",
    key_url="https://platform.openai.com/api-keys",
    docs_url="https://platform.openai.com/docs",
    note=(
        "需要可访问的相应网络环境。2026-11-17 发布 GPT-6.2 双模型："
        "Astra 面向最棘手的专业工作，Sol 是日常主力（OpenAI 内部多数人默认用它）。"
    ),
    tags=("海外",),
    models=(
        ModelSpec(
            id="gpt-6.2-astra",
            label="GPT-6.2 Astra（旗舰·最难的项目）",
            vision=True,
            context_window=1_050_000,
            note="前沿模型；专业文档、代码、前端/3D 与科研任务。",
        ),
        ModelSpec(
            id="gpt-6.2-sol",
            label="GPT-6.2 Sol（推荐·日常主力）",
            recommended=True,
            vision=True,
            context_window=1_050_000,
            note="FrontierCode 2.0 与 Astra 差距不到 0.5 分，成本约为其 1/5。",
        ),
        ModelSpec(id="gpt-6.1-terra", label="GPT-6.1 Terra（上一代）", vision=True, context_window=1_050_000),
        ModelSpec(id="gpt-6-luna", label="GPT-6 Luna（高性价比）", vision=True, context_window=1_050_000),
    ),
)

_ANTHROPIC = ProviderPreset(
    id="anthropic",
    label="Anthropic · Claude",
    base_url="https://api.anthropic.com/v1",
    key_env="ANTHROPIC_API_KEY",
    key_url="https://console.anthropic.com/settings/keys",
    docs_url="https://docs.anthropic.com/",
    note=(
        "使用 Anthropic 官方 Messages API。2026-11-09 发布 Claude Fable 5.2；"
        "官方建议拿不准先从 Opus 5.5 开始，日常默认 Sonnet 5.5，"
        "高难度推理与长程 Agent 再上 Fable 5.2。四款均 1M 上下文、128K 输出。"
    ),
    tags=("海外", "长上下文"),
    models=(
        ModelSpec(
            id="claude-sonnet-5-5",
            label="Claude Sonnet 5.5（推荐·日常默认）",
            recommended=True,
            vision=True,
            context_window=1_000_000,
            max_output=128_000,
            note="速度与智能的平衡点，适合边界清晰的编码与办公任务。",
        ),
        ModelSpec(
            id="claude-opus-5-5",
            label="Claude Opus 5.5（长程 Agent 与知识工作）",
            vision=True,
            context_window=1_000_000,
            max_output=128_000,
        ),
        ModelSpec(
            id="claude-fable-5-2",
            label="Claude Fable 5.2（推理天花板）",
            vision=True,
            context_window=1_000_000,
            max_output=128_000,
            note="2026-11-09 发布；跨仓库架构、硬核算法与多智能体总控。",
        ),
        ModelSpec(
            id="claude-haiku-5-5",
            label="Claude Haiku 5.5（最快·高并发）",
            vision=True,
            context_window=1_000_000,
            max_output=128_000,
        ),
    ),
)

_GOOGLE = ProviderPreset(
    id="google",
    label="Google Gemini（OpenAI 兼容端点）",
    base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
    key_env="GEMINI_API_KEY",
    key_url="https://aistudio.google.com/apikey",
    docs_url="https://ai.google.dev/gemini-api/docs/openai",
    note=(
        "官方 OpenAI 兼容端点；需要可访问的相应网络环境。"
        "2026 秋起 Gemini 4 改用元素命名：Carbon 旗舰、Neon 均衡、"
        "Hydrogen 高性价比、Argon 软件工程。四款共享 1M 上下文。"
    ),
    tags=("海外", "长上下文", "多模态"),
    models=(
        ModelSpec(
            id="gemini-4-neon",
            label="Gemini 4 Neon（推荐·均衡）",
            recommended=True,
            vision=True,
            context_window=1_048_576,
            max_output=65_536,
            note="11-18 发布；多数 OpenRouter 调用流向编码任务。",
        ),
        ModelSpec(
            id="gemini-4-carbon",
            label="Gemini 4 Carbon（旗舰·长周期任务）",
            vision=True,
            context_window=1_048_576,
            max_output=65_536,
            note="10-28 发布；深度推理、3D 空间理解与 UI 设计。",
        ),
        ModelSpec(
            id="gemini-4-hydrogen",
            label="Gemini 4 Hydrogen（快·高性价比）",
            vision=True,
            context_window=1_048_576,
            max_output=65_536,
        ),
        ModelSpec(
            id="gemini-4-argon",
            label="Gemini 4 Argon（软件工程）",
            vision=True,
            context_window=1_048_576,
            max_output=65_536,
        ),
    ),
)

_OPENROUTER = ProviderPreset(
    id="openrouter",
    label="OpenRouter（聚合）",
    base_url="https://openrouter.ai/api/v1",
    key_env="OPENROUTER_API_KEY",
    key_url="https://openrouter.ai/settings/keys",
    docs_url="https://openrouter.ai/docs",
    note=(
        "聚合数百模型；模型名用 provider/model 形式。"
        "内置预设按 2026-12-04 的公开目录与周调用榜挑选；"
        "「线上」页签会拉取完整清单（每天都有新模型上下架）。"
    ),
    tags=("海外", "聚合"),
    models=(
        ModelSpec(
            id="deepseek/deepseek-v4.1-flash-1017",
            label="DeepSeek V4.1 Flash 1017（推荐·周调用第一）",
            recommended=True,
            vision=True,
            context_window=1_048_576,
            note="2026-11-30 当周约 110T token，位列 OpenRouter 第一。",
        ),
        ModelSpec(
            id="anthropic/claude-opus-5.5",
            label="Claude Opus 5.5（托管）",
            vision=True,
            context_window=1_000_000,
        ),
        ModelSpec(
            id="google/gemini-4-neon",
            label="Gemini 4 Neon（托管）",
            vision=True,
            context_window=1_048_576,
        ),
        ModelSpec(
            id="openai/gpt-6.2-astra",
            label="GPT-6.2 Astra（托管）",
            vision=True,
            context_window=1_050_000,
        ),
        ModelSpec(
            id="moonshotai/kimi-k3.1-pro",
            label="Kimi K3.1 Pro（托管·1M）",
            vision=True,
            context_window=1_048_576,
        ),
        ModelSpec(
            id="minimax/minimax-m4",
            label="MiniMax M4（托管·1M 多模态）",
            vision=True,
            context_window=1_000_000,
        ),
    ),
)

_INTERNAI = ProviderPreset(
    id="internai",
    label="上海人工智能实验室 · 书生端砚",
    base_url="https://discovery-api.intern-ai.org.cn/v1",
    key_env="INTERNAI_API_KEY",
    key_url="https://discovery.intern-ai.org.cn/token-plan/home",
    docs_url="https://discovery.intern-ai.org.cn/token-plan/home",
    note=(
        "OpenAI 兼容。2026-11-09 起书生原 Chat / API 入口只保留 Intern-S2，"
        "其余模型 ID 自动转发；2027-01-26 原入口停用，统一并入书生·端砚。"
        "模型 ID 以端砚控制台复制值为准。"
    ),
    default_temperature=0.8,
    default_top_p=0.95,
    max_output_tokens=32768,
    tags=("国产", "科研", "智能体", "多模态"),
    models=(
        ModelSpec(
            id="intern-s2",
            label="Intern-S2（推荐·科学多模态·长程科研 Agent）",
            recommended=True,
            vision=True,
            context_window=262_144,
            max_output=32_768,
            note="上海 AI 实验室书生系列科学多模态模型；支持工具调用与 reasoning_content。",
        ),
    ),
)

_CUSTOM = ProviderPreset(
    id="custom",
    label="自定义（任意 OpenAI 兼容端点）",
    base_url="",
    key_env="AI_API_KEY",
    key_url="",
    note="手填 base_url。要求端点实现 POST {base_url}/chat/completions。",
    requires_manual_base_url=True,
    tags=("通用",),
    max_output_tokens=8192,
    models=(
        ModelSpec(id="", label="（请在配置里填写模型名）", recommended=True, note="custom 供应商必须手填 model。"),
    ),
)

#: 新增供应商只需往这里加一条
PRESETS: dict[str, ProviderPreset] = {
    p.id: p
    for p in (
        _DEEPSEEK, _SENSENOVA, _SENSENOVA_ENT,
        _MOONSHOT, _ZHIPU, _QWEN, _MINIMAX, _STEPFUN,
        _SILICONFLOW, _INTERNAI, _XAI, _OPENAI, _ANTHROPIC, _GOOGLE, _OPENROUTER,
        _CUSTOM,
    )
}

#: 语音喊得出来的别名 -> 正式 provider id
ALIASES: dict[str, str] = {
    "ds": "deepseek",
    "deepseek-ai": "deepseek",
    "深度求索": "deepseek",
    "商汤": "sensenova",
    "日日新": "sensenova",
    "sensenova-cn": "sensenova",
    "sense": "sensenova",
    "商汤企业版": "sensenova-enterprise",
    "sensenova-ent": "sensenova-enterprise",
    "sensecore": "sensenova-enterprise",
    "书生": "internai",
    "端砚": "internai",
    "上海人工智能实验室": "internai",
    "sage": "internai",
    "intern-ai": "internai",
    "openai-compatible": "custom",
    "other": "custom",
}


# ------------------------------------------------------------------ 解析


def normalize_provider_id(name: str) -> str:
    key = (name or "").strip().lower()
    if key in PRESETS:
        return key
    return ALIASES.get(key, "custom")


def get_preset(provider_id: str) -> ProviderPreset:
    return PRESETS[normalize_provider_id(provider_id)]


def resolve_endpoint(cfg_ai) -> ResolvedEndpoint:  # noqa: ANN001 - 避免循环导入
    """把用户配置解析成可直接请求的端点。

    - provider 走内置预设 -> base_url / 默认模型自动带出（原生支持）
    - provider=custom -> 要求用户显式提供 base_url 与 model
    - 选了已退役模型 -> 自动纠正到推荐模型，并记录 warning
    """
    pid = normalize_provider_id(cfg_ai.provider)
    preset = PRESETS[pid]
    warnings: list[str] = []

    # --- base_url
    if cfg_ai.base_url.strip():
        base_url = cfg_ai.base_url.strip()
        is_native = pid != "custom" and base_url.rstrip("/") == preset.base_url.rstrip("/")
    elif preset.base_url:
        base_url = preset.base_url
        is_native = True
    else:
        base_url = ""
        is_native = False
        warnings.append(f"供应商 {preset.label} 需要手动填写 base_url。")

    # --- model
    model = (cfg_ai.model or "").strip()
    if not model:
        model = preset.default_model()
        if model:
            warnings.append(f"未指定模型，使用 {preset.label} 的默认推荐：「{model}」。")
    else:
        spec = preset.find(model)
        if spec is None and pid != "custom":
            warnings.append(
                f"模型「{model}」不在 {preset.label} 的内置清单里，将按原样请求；"
                f"若报错可从 {preset.model_ids()[:6]} 中选一个。"
            )
        elif spec is not None and not spec.available:
            better = preset.default_model()
            warnings.append(f"模型「{model}」已退役或不可用（{spec.note or '无说明'}），已自动切换为「{better}」。")
            model = better
        elif spec is not None and not spec.chat_capable:
            better = preset.default_model()
            warnings.append(f"模型「{model}」不能作为对话模型使用，已自动切换为「{better}」。")
            model = better

    # --- 采样参数：以供应商默认值为准，用户显式改过才覆盖
    temperature = cfg_ai.temperature
    top_p = cfg_ai.top_p

    return ResolvedEndpoint(
        provider_id=pid,
        provider_label=preset.label,
        base_url=base_url,
        model=model,
        api_key=(cfg_ai.api_key or "").strip(),
        temperature=temperature,
        top_p=top_p,
        is_native=is_native,
        warnings=warnings,
        reasoning_effort=(getattr(cfg_ai, "reasoning_effort", "") or "").strip(),
    )


def describe_all() -> str:
    """终端可读的供应商/模型清单，供 `python -m wda.ai.providers` 与帮助命令使用。"""
    lines: list[str] = []
    for preset in PRESETS.values():
        lines.append(f"\n■ {preset.label}  [{preset.id}]")
        lines.append(f"  端点 : {preset.base_url or '（需手填）'}")
        lines.append(f"  Key  : {preset.key_url or '（见供应商文档）'}  环境变量 {preset.key_env}")
        if preset.note:
            lines.append(f"  说明 : {preset.note}")
        lines.append("  模型 :")
        for m in preset.models:
            marks = []
            if m.recommended:
                marks.append("默认")
            if not m.available:
                marks.append("不可用")
            if m.vision:
                marks.append("支持图片")
            tag = f"  ({', '.join(marks)})" if marks else ""
            lines.append(f"    - {m.id:<32} {m.label}{tag}")
            if m.note:
                lines.append(f"        · {m.note}")
    return "\n".join(lines)


if __name__ == "__main__":  # pragma: no cover - 手动查看用
    print("AI 供应商内置清单" + "=" * 48)
    print(describe_all())
