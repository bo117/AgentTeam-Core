"""AI 层：供应商注册表 + 统一客户端 + 提示词。

原生支持的供应商（只需 API Key，无需手填地址）：
  - DeepSeek 官方            deepseek
  - 商汤日日新 SenseNova     sensenova
  - 商汤日日新 企业版         sensenova-enterprise
  - 任意 OpenAI 兼容端点      custom
"""

from .client import (
    AIClient,
    AIError,
    ai_error_hint,
    ChatResult,
    build_image_content,
    extract_json,
    get_ai,
    reset_ai,
    strip_code_fence,
)
from .providers import (
    PRESETS,
    ModelSpec,
    ProviderPreset,
    ResolvedEndpoint,
    describe_all,
    get_preset,
    normalize_provider_id,
    resolve_endpoint,
)

__all__ = [
    "AIClient",
    "AIError",
    "ai_error_hint",
    "ChatResult",
    "build_image_content",
    "extract_json",
    "get_ai",
    "reset_ai",
    "strip_code_fence",
    "PRESETS",
    "ModelSpec",
    "ProviderPreset",
    "ResolvedEndpoint",
    "describe_all",
    "get_preset",
    "normalize_provider_id",
    "resolve_endpoint",
]
