"""配置系统：YAML 文件 + 环境变量覆盖，全部走 pydantic 校验。

设计原则
--------
1. 配置文件（配置/配置.yaml）是唯一真源；环境变量可覆盖敏感项（如 API Key）。
2. 缺少 配置.yaml 时自动从 配置/配置示例.yaml 生成，保证首次运行不崩。
   老版本留下的 config/config.yaml 也认，升级上来不会找不到。
3. 所有路径解析为绝对路径，避免 cwd 变化导致的定位错误。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

# ---------------------------------------------------------------- 路径锚点

BUNDLE_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent)).resolve()
ROOT = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else BUNDLE_ROOT


def _read_yaml_mapping(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, UnicodeError, OSError):
        raise ValueError("配置文件读取或 YAML 解析失败（内容已隐藏）") from None
    if not isinstance(value, dict):
        raise ValueError("配置 YAML 顶层必须是字典")
    return value


def _validate_config(raw: dict[str, Any], *, apply_env: bool = True) -> AppConfig:
    try:
        return AppConfig.model_validate(raw, context={"apply_env": apply_env})
    except Exception:
        raise ValueError("配置校验失败，请检查字段类型、值范围及监听安全要求（内容已隐藏）") from None


def _atomic_write(path: Path, payload: bytes) -> None:
    """提交点只有 os.replace；提交后不再执行可能报告保存失败的操作。"""
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def save_config(updates: dict[str, Any]) -> tuple[bool, str]:
    """校验后以同目录临时文件原子替换配置；失败时不改变原文件。"""
    if not isinstance(updates, dict):
        return False, "保存失败：更新内容必须是字典"
    path = config_path()
    try:
        raw = _read_yaml_mapping(path)
        merged = _deep_merge(raw, _provider_config_update(raw, updates))
        _validate_config(merged, apply_env=False)
        _validate_config(merged)
        payload = yaml.safe_dump(
            merged, allow_unicode=True, sort_keys=False, default_flow_style=False
        ).encode("utf-8")
    except Exception:  # noqa: BLE001
        return False, "保存前校验失败：请检查 YAML 字典、字段类型、值范围及监听安全要求（内容已隐藏）"

    existed = path.exists()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if existed:
            _atomic_write(path.with_suffix(path.suffix + ".bak"), path.read_bytes())
        _atomic_write(path, payload)
    except Exception:  # noqa: BLE001
        return False, "写配置失败，原配置未替换；请检查目录权限、磁盘空间或文件占用"

    global _config
    _config = None
    return True, "配置已原子保存" + ("，旧文件已备份" if existed else "")


_PROVIDER_ENV = {
    "openai": "OPENAI",
    "anthropic": "ANTHROPIC",
    "deepseek": "DEEPSEEK",
    "sensenova": "SENSENOVA",
    "sensenova-enterprise": "SENSETIME",
    "internai": "INTERNAI",
}
_PROVIDER_ALIASES = {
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


def _normalize_provider(value: str) -> str:
    key = (value or "").strip().lower()
    return key if key in (*_PROVIDER_ENV, "custom") else _PROVIDER_ALIASES.get(key, "custom")


def _provider_config_update(raw: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
    incoming = updates.get("ai")
    if not isinstance(incoming, dict) or "provider" not in incoming:
        return updates
    from .ai.providers import normalize_provider_id

    previous = raw.get("ai") or {}
    old = normalize_provider_id(previous.get("provider") or "deepseek")
    new = normalize_provider_id(incoming["provider"])
    if old == new:
        return updates
    fields = ("api_key", "base_url", "model", "protocol", "reasoning_effort")
    profiles = dict(raw.get("ai_provider_profiles") or {})
    profiles[old] = {key: previous.get(key, "") for key in fields}
    target = profiles.get(new, {})
    restored = {key: target.get(key, "") for key in fields}
    return {**updates, "ai_provider_profiles": profiles,
            "ai": {**restored, "fallback_models": [], **incoming}}


def _configured_provider() -> str:
    return _normalize_provider(os.environ.get("AI_PROVIDER", "").strip() or get_config().ai.provider)


def _env_candidates(key: str, provider: str) -> tuple[str, ...]:
    generic = {"api_key": "AI_API_KEY", "model": "AI_MODEL", "base_url": "AI_BASE_URL"}
    if key not in generic:
        return ()
    prefix = _PROVIDER_ENV.get(provider)
    # 同一 provider 专属变量 > 通用 AI_* > 文件；展示与应用共用此顺序。
    names = [f"{prefix}_{key.upper()}"] if prefix else []
    names.append(generic[key])
    return tuple(names)


def config_env_override(key: str) -> str:
    """返回实际生效的环境变量名，专属变量只看最终 provider。"""
    provider = _configured_provider()
    for name in _env_candidates(key, provider):
        if os.environ.get(name):
            return name
    if key == "provider" and os.environ.get("AI_PROVIDER"):
        return "AI_PROVIDER"
    return ""


def provider_environment_lock() -> bool:
    return any(os.environ.get(name) for name in ("AI_PROVIDER", "AI_API_KEY", "AI_BASE_URL", "AI_MODEL"))


def provider_api_key(provider_id: str) -> str:
    """取某家供应商存着的 Key（当前生效的那家优先）。**只给服务端用，绝不回前端。**"""
    from .ai.providers import normalize_provider_id

    wanted = normalize_provider_id(provider_id or "")
    try:
        raw = _read_yaml_mapping(config_path())
    except ValueError:
        return ""
    ai = raw.get("ai") or {}
    if normalize_provider_id(str(ai.get("provider") or "deepseek")) == wanted:
        current = str(ai.get("api_key") or "").strip()
        if current:
            return current
    profiles = raw.get("ai_provider_profiles")
    if isinstance(profiles, dict):
        for pid, node in profiles.items():
            if normalize_provider_id(str(pid)) == wanted and isinstance(node, dict):
                return str(node.get("api_key") or "").strip()
    return ""


def provider_base_url(provider_id: str) -> str:
    """某家供应商实际该用的地址：当前生效的那家可能手填过 base_url。"""
    from .ai.providers import get_preset, normalize_provider_id

    wanted = normalize_provider_id(provider_id or "")
    try:
        raw = _read_yaml_mapping(config_path())
    except ValueError:
        return get_preset(wanted).base_url
    ai = raw.get("ai") or {}
    if normalize_provider_id(str(ai.get("provider") or "deepseek")) == wanted:
        manual = str(ai.get("base_url") or "").strip()
        if manual:
            return manual
    profiles = raw.get("ai_provider_profiles")
    if isinstance(profiles, dict):
        for pid, node in profiles.items():
            if normalize_provider_id(str(pid)) == wanted and isinstance(node, dict):
                manual = str(node.get("base_url") or "").strip()
                if manual:
                    return manual
    return get_preset(wanted).base_url


def provider_key_configured() -> dict[str, bool]:
    """各供应商是否已经存了 Key。只回布尔，界面用来标「未配置」。

    切换供应商时旧 Key 会存进 ``ai_provider_profiles``，所以「配过哪几家」
    必须连那份一起看，否则切走的供应商会被误标成没配过。
    """
    from .ai.providers import normalize_provider_id

    try:
        raw = _read_yaml_mapping(config_path())
    except ValueError:
        return {}
    out: dict[str, bool] = {}
    profiles = raw.get("ai_provider_profiles")
    if isinstance(profiles, dict):
        for pid, node in profiles.items():
            if isinstance(node, dict) and str(node.get("api_key") or "").strip():
                out[normalize_provider_id(str(pid))] = True
    ai = raw.get("ai") or {}
    if str(ai.get("api_key") or "").strip():
        out[normalize_provider_id(str(ai.get("provider") or "deepseek"))] = True
    if config_env_override("api_key"):
        out[_configured_provider()] = True
    return out


def _sanitize_proxy_env() -> None:
    """去掉 NO_PROXY 里的方括号 IPv6 写法。

    httpx 解析 ``NO_PROXY`` 时会把 ``[::1]`` 当成 host:port，直接抛
    ``Invalid port: ':1]'`` —— 结果是**所有** GitHub 请求立刻失败，
    技能搜索/安装看起来就是「没反应」。这里只清理方括号项，不动其它代理。
    """
    for key in ("NO_PROXY", "no_proxy"):
        raw = os.environ.get(key)
        if not raw or "[" not in raw:
            continue
        kept = [p for p in raw.split(",") if not p.strip().startswith("[")]
        os.environ[key] = ",".join(kept)


_sanitize_proxy_env()


def _dir(*names: str) -> Path:
    """优先中文目录，兼容已有英文目录；都不存在时使用第一个名字。

    为什么要这样：磁盘上的目录名统一改成了中文，但老版本升上来的用户
    目录还是英文的。读的时候两边都认，就不会出现「升级之后数据不见了」。
    """
    for n in names:
        p = ROOT / n
        if p.exists():
            return p
    return ROOT / names[0]


def _anchor_path(value: str) -> Path:
    if not isinstance(value, str) or not value.strip() or chr(0) in value:
        raise ValueError("路径不能为空或包含空字符")
    path = Path(value.strip()).expanduser()
    if path.drive and not path.is_absolute():
        raise ValueError("不支持依赖当前驱动器目录的路径")
    return (ROOT / path).resolve() if not path.is_absolute() else path.resolve()


#: 数据/技能落盘要求的最低剩余空间。低于这个数就换盘 ——
#: 「装到一半磁盘满了」比「换一个盘」难处理得多。
MIN_FREE_BYTES = 5 * 1024 ** 3


def _free_bytes(path: Path) -> int:
    try:
        anchor = Path(path.anchor or "C:\\")
        # Windows 上给一个不存在的盘符调 disk_usage 不一定抛，先看盘在不在。
        if not anchor.exists():
            return -1
        return int(shutil.disk_usage(anchor).free)
    except Exception:  # noqa: BLE001
        return -1


def _best_drive(min_free: int = MIN_FREE_BYTES) -> str:
    """剩余空间最大的盘；全都不够 5G 时退回 C。"""
    best, best_free = "", -1
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        anchor = f"{letter}:\\"
        try:
            if not os.path.exists(anchor):
                continue
            free = int(shutil.disk_usage(anchor).free)
        except Exception:  # noqa: BLE001
            continue
        if free > best_free:
            best, best_free = anchor, free
    if best and best_free < min_free and os.path.exists("C:\\"):
        return "C:\\"
    return best or "C:\\"


def _guarded_root(path: Path) -> Path:
    """配置指向的盘不存在或不足 5GB 时，换到最大的盘（最后退回 C）。"""
    free = _free_bytes(path)
    if free >= MIN_FREE_BYTES:
        return path
    pick = _best_drive()
    alt = Path(pick) / "AgentTeamData"
    print(f"[config] {path.anchor or path} 不可用或剩余不足 5GB"
          f"（剩 {max(0, free) // (1024 ** 2)} MB），数据改放 {alt}")
    return alt


def _resolve_storage_root() -> Path:
    """数据根目录（空间 / 档案 / 任务 / 记忆 / 日志都放这儿）。

    可以在配置里用 ``storage.root`` 指到别处 —— D 盘、移动硬盘、
    网盘同步目录都行。优先级：环境变量 > 配置文件 > 项目内的 ``数据/``。

    为什么要在完整配置加载**之前**先偷偷读一眼：
    很多模块在 import 阶段就要用 ``DATA_DIR``（比如日志目录、路径锚点），
    等不到 load_config()。所以这里做一次最小化的 peek，只取一个键。
    """
    env = os.environ.get("WDA_STORAGE_ROOT", "").strip()
    if env:
        return _anchor_path(env)

    cfg_file = _find_config_file()
    if cfg_file is not None:
        try:
            raw = _read_yaml_mapping(cfg_file)
            root = (raw.get("storage") or {}).get("root", "")
            if isinstance(root, str) and root.strip():
                return _guarded_root(_anchor_path(root))
        except Exception:  # noqa: BLE001 - 配置坏了也要能启动
            pass

    return _guarded_root(_dir("数据", "data"))


def _find_config_file() -> Path | None:
    """配置文件。新名字 ``配置.yaml``，老名字 ``config.yaml`` 也认。"""
    for name in ("配置.yaml", "config.yaml"):
        for d in ("配置", "config"):
            p = ROOT / d / name
            if p.exists():
                return p
    return None


def _load_dotenv() -> None:
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            if key.strip():
                os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv()
CONFIG_DIR = _dir("配置", "config")


def config_path() -> Path:
    """配置文件的路径。不存在时返回「将要创建的那个」。

    单独抽一个函数是因为它被好几处用（启动脚本、自检、错误提示），
    各自拼字符串的结果就是改名之后有地方漏掉 —— 这个坑真踩过。
    """
    return _find_config_file() or (CONFIG_DIR / "配置.yaml")
DATA_DIR = _resolve_storage_root()
LOG_DIR = DATA_DIR / "日志"
WORKSPACE_DIR = DATA_DIR / "工作区"
OUTBOX_DIR = DATA_DIR / "回传区"
MEMORY_DIR = DATA_DIR / "记忆"
INBOX_DIR = DATA_DIR / "收件箱"
SPACES_DIR = DATA_DIR / "空间"
PROFILE_DIR = DATA_DIR / "档案"
TASKS_DIR = DATA_DIR / "任务"
def _resolve_skills_dir() -> Path:
    """技能默认装到哪。

    用户 2026-11-22 要求「默认安装到 D 盘」—— 所以优先读
    ``storage.skills_dir``；没配才用项目内的 ``技能/``。
    与 ``DATA_DIR`` 一样做一次最小 peek：很多模块在 import 阶段就要用。
    """
    env = os.environ.get("WDA_SKILLS_DIR", "").strip()
    if env:
        return _anchor_path(env)
    cfg_file = _find_config_file()
    if cfg_file is not None:
        try:
            raw = _read_yaml_mapping(cfg_file)
            value = (raw.get("storage") or {}).get("skills_dir", "")
            if isinstance(value, str) and value.strip():
                p = _anchor_path(value)
                # 技能目录同理：盘不可用 / 不足 5GB 就跟着数据根走。
                return p if _free_bytes(p) >= MIN_FREE_BYTES \
                    else _resolve_storage_root() / "技能"
        except Exception:  # noqa: BLE001 - 配置坏了也要能启动
            pass
    return _dir("技能", "skills")


SKILLS_DIR = _resolve_skills_dir()
WEB_DIR = BUNDLE_ROOT / "wda" / "web"

for _d in (
    CONFIG_DIR, DATA_DIR, LOG_DIR, WORKSPACE_DIR, OUTBOX_DIR,
    MEMORY_DIR, INBOX_DIR, SPACES_DIR, PROFILE_DIR, TASKS_DIR, SKILLS_DIR,
):
    _d.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------- 子模型


class ConfigModel(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True, allow_inf_nan=False)


def _as_text(value: Any) -> str:
    """把配置文件里手写的 None / 数字 / 布尔收成字符串。

    >> 为什么要在模型层兜 <<
    YAML 里 `api_key:` 后面什么都不写 = ``None``；粘一个纯数字的 Key = ``int``。
    pydantic 默认的做法是**整个配置校验失败、程序起不来**，
    报错只说一句 "Input should be a valid string" —— 用户不知道是哪一行。
    这里兜住三种常见写法；真正的结构错误（比如把列表填给字符串）仍会报。
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else ""
    return str(value)


class AIProviderConfig(ConfigModel):
    """AI 供应商配置。

    原生支持（只填 api_key 即可，base_url / 默认模型由 providers 注册表自动带出）：

      - ``deepseek``              DeepSeek 官方
      - ``sensenova``             商汤日日新 SenseNova（新平台，公测免费）
      - ``sensenova-enterprise``  商汤日日新 企业版 ModelStudio

    其他任意 OpenAI 兼容端点用 ``provider: custom`` + 手填 ``base_url``。
    """

    provider: str = "deepseek"
    #: 留空则自动使用所选 provider 的官方地址（原生支持的关键）
    base_url: str = ""
    api_key: str = Field(default="", repr=False)
    #: 留空则自动使用所选 provider 的默认推荐模型
    model: str = ""
    #: 协议：""=自动（按 base_url 判断）、openai、anthropic。
    #: 给自定义端点用 —— 有些网关的域名看不出协议，必须显式指定。
    protocol: str = ""
    #: 推理强度。界面给 6 档（跟随默认 / 低 / 中 / 高 / 超高 / 极致），
    #: 但协议只认 low / medium / high —— 后端会把超高/极致归一化成 high。
    #: 留空 = 不传该参数，由模型默认；部分模型压根不支持这个参数。
    reasoning_effort: str = ""
    #: 手动指定上下文窗口（token）。0 = 按模型清单自动查。
    #: 为什么需要它：清单会过期（厂商悄悄调窗口、新模型没收录），
    #: 而上限算错的后果不对称 —— 算大了会被静默截断，算小了白白触发压缩。
    context_window_override: int = Field(default=0, ge=0, le=10_000_000)
    #: 手动指定单次输出上限（token）。0 = 用 provider 预设。
    #:
    #: >> 为什么必须有 <<
    #: ``custom`` 预设写死 8192，于是「一次交付一整个项目」这种长输出
    #: 会被静默截断在 8192：正文到一半没了，文件段缺尾巴，
    #: 下游看到的是「项目跑不起来」，真因是我们在发请求时就把预算砍了。
    #: 显式开大比改预设安全 —— 预设是给所有自定义端点用的保守值。
    max_output_override: int = Field(default=0, ge=0, le=1_000_000)
    #: 备用模型链：主模型失败/超时后依次尝试
    fallback_models: list[str] = Field(default_factory=list)
    #: 聊天类请求的 token 上限
    max_tokens: int = Field(default=2048, ge=1, le=131072)
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    top_p: float = Field(default=1.0, gt=0.0, le=1.0)

    @field_validator("provider", "base_url", "api_key", "model",
                     "reasoning_effort", "protocol", mode="before")
    @classmethod
    def _text_fields(cls, value: Any) -> str:
        return _as_text(value)
    #: 单次请求超时（秒）。微信侧首响预算 3s，超时即降级。
    # 20 -> 90（2026-10-14）。实测 sensenova-6.8-flash-lite
    # 回答一个「我桌面上为什么这么乱」要 18-21 秒。
    # 20 秒的线正好卡在**实测耗时中间** ——
    # 不是偶尔超时，是**必然踩线**，随机成功随机失败。
    # 用户看到的症状是「回答变成一堆乱码」：
    # 流式已经吐了一半，超时被掐断，剩下的片段被拼起来当成正文。
    # 症状离真因极远（看着像模型坏了或渲染坏了）。
    # 首响预算另有 3s 的回执机制，用户不会干等，所以放宽这里安全。
    timeout: float = Field(default=90.0, gt=0.0, le=600.0)
    #: 流式两行之间的最大间隔（秒）：超过就判定这一趟卡死了。
    # 上面那个 90s 是 httpx 的**单次读超时**，对流式只管「这一口气等多久」，
    # 一个字没吐能等 90s，吐了一半停住也能再等 90s —— 累计起来就是用户
    # 说的「卡死」：界面一直转圈、没有任何报错、也不知道还要不要等。
    # 这里按「行」计数（含 reasoning 增量），所以慢思考不会被误杀：
    # 只要模型还在推东西，就不算卡。
    stream_idle_timeout: float = Field(default=45.0, gt=0.0, le=600.0)
    #: 整轮流式（含重试）的总时限（秒）：从发起请求那一刻算。
    # 有 idle 上限还不够 —— 长回答边吐边停能把总时长拉到几十分钟，
    # 而调用方（微信 3s 回执、子 Agent 一波 600s）都在等一个答复。
    #
    # >> 为什么给到 900s 而不是 240s <<
    # 深度思考模型（R1 那类）光想就能想五六分钟，编码模式整篇写文件也慢。
    # 这条线切太短会把**本来跑得完的重活**掐死，比原来「慢但能出结果」更糟；
    # 真卡住由 idle 45s 先抓到，这里只兜「一直有动静但永远说不完」。
    # 掐断时**不保留半截正文**：这是 2026-10-14 那次「回答变成乱码」的教训，
    # 半截正文拼起来看着像坏了的模型，真因（超时）反而查不到。
    stream_total_timeout: float = Field(default=900.0, gt=0.0, le=3600.0)
    #: 整轮任务的硬上限（秒）：过了首响预算回执之后，最多再等这么久。
    # 原来超预算那条 `await task` 没有上限 —— 首响预算 3s 只负责「先说一声」，
    # 说完就变成**永远等**：任务真卡住时（工具没返回、模型一直吐没收尾），
    # 界面上一条「正在处理…」永远转圈，不报错也不结束。这就是「经常会卡死」。
    #
    # >> 这是最后一道兜底，不是性能目标 <<
    # 取 3600s 是为了**只抓真卡死、不误杀真干活**：子 Agent 一波就有 600s，
    # 拆几波并行再加编码返工，正常重活跑到十几分钟是有的。
    # 中止会连已经做出来的部分一起丢，所以这条线一定要比最重的合法任务更长；
    # 真正该收紧的是前面那几条：读超时 45s、单轮流式 900s、单个工具 180s。
    hard_turn_timeout: float = Field(default=3600.0, gt=0.0, le=86400.0)
    #: 首响预算（秒）：超过则先回执「正在处理」再继续
    first_reply_budget: float = Field(default=3.0, gt=0.0, le=60.0)
    #: 失败重试次数（指数退避）
    max_retries: int = Field(default=2, ge=0, le=10)
    #: 无 API Key 时是否允许离线规则兜底（保证项目开箱可跑）
    allow_offline_fallback: bool = True


class AdapterConfig(ConfigModel):
    """通道适配器配置。enabled 决定是否随主程序启动。"""

    itchat: bool = False
    wxauto: bool = False
    wechaty: bool = False
    local_ws: bool = True


class WebConfig(ConfigModel):
    host: str = "127.0.0.1"
    port: int = Field(default=8848, ge=1, le=65535, strict=True)
    #: 局域网过渡模式：允许同网段手机浏览器接入时改为 0.0.0.0
    allow_lan: bool = False
    #: 用独立应用窗口打开控制台（没有标签页/地址栏）。
    #: 关掉就退回默认浏览器 —— 只在窗口环境不可用时才建议关。
    app_window: bool = True
    #: 服务器模式访问令牌；未设置时也会读取 WDA_WEB_TOKEN。
    token: str = Field(default="", repr=False)

    @field_validator("host")
    @classmethod
    def _host(cls, value: str) -> str:
        from ipaddress import ip_address

        value = value.strip().lower()
        if value == "localhost":
            return "127.0.0.1"
        try:
            return str(ip_address(value))
        except ValueError:
            raise ValueError("web.host 必须是 IP 地址或 localhost") from None

    @model_validator(mode="after")
    def _safe_listener(self) -> "WebConfig":
        from ipaddress import ip_address

        if self.allow_lan or not ip_address(self.host).is_loopback:
            server_mode = os.environ.get("WDA_SERVER_MODE", "").strip() == "1"
            token = os.environ.get("WDA_WEB_TOKEN", "").strip() or self.token.strip()
            if not self.allow_lan or len(token) < 32:
                raise ValueError("非本地监听要求显式 allow_lan=true 和至少 32 位 token")
            if not server_mode:
                raise ValueError("非本地监听还必须设置 WDA_SERVER_MODE=1，以启用全路由鉴权")
        return self


class WechatyConfig(ConfigModel):
    """wechaty sidecar（Node 进程）的启动参数。"""

    node_bin: str = "node"
    sidecar_script: str = "桥接/微信桥接.js"
    #: 例如 wechaty-puppet-wechat4u（免费，走网页协议）或付费 puppet
    puppet: str = "wechaty-puppet-wechat4u"
    puppet_token: str = Field(default="", repr=False)


class WxAutoConfig(ConfigModel):
    """微信 PC 客户端 UI 自动化（Windows 上实际可用的路径）。"""

    backend: Literal["auto", "wxauto4", "wxauto"] = "auto"
    reply_self: bool = False
    command_prefix: str = "/agent "
    #: 监听的会话名，例如 ["文件传输助手"] 或好友昵称
    watch: list[str] = Field(default_factory=lambda: ["文件传输助手"])
    #: 轮询间隔（秒）
    poll_interval: float = Field(default=1.5, ge=0.5, le=3600.0)
    #: 回复后是否把输入框清空
    clear_input: bool = True


class WechatSetupConfig(ConfigModel):
    """微信通道的自动检查 / 自动补齐依赖。

    用户原话（2026-10-20）：「为什么我连接微信要手动？就不能在打开的一瞬间
    自动检查环境然后安装」。
    """

    #: 总开关。关掉 = 回到「用户自己装依赖」的老行为。
    auto_setup: bool = True
    #: 自动装 Python 依赖（只装进本项目 venv，不动系统环境）
    auto_pip: bool = True
    #: 发现自己装好了微信客户端时，自动把 adapters.wxauto 打开
    auto_enable: bool = True
    #: pip 安装超时（秒）。第一次装 uiautomation 会比较久。
    pip_timeout: int = Field(default=300, ge=30, le=3600)


class SecurityConfig(ConfigModel):
    """安全边界。高危操作一律需要二次确认。"""

    #: 权限档位：strict（所有命令都问）/ smart（只读命令自动，其余按规则问）/ full（除硬底线外不问）。
    #: 留空 = 按 confirm_actions 自动推断（空 = full，非空 = smart），旧配置行为不变。
    mode: str = ""
    #: 需要二次确认的高危动作名
    confirm_actions: list[str] = Field(
        default_factory=lambda: [
            "delete_path",
            "kill_process",
            "run_command",
            "shutdown",
            "modify_registry",
            "write_cell_bulk",
            "overwrite_file",
            "export_pdf_overwrite",
        ]
    )
    #: 危险命令黑名单（正则），命中直接拒绝，不给确认机会
    command_denylist: list[str] = Field(
        default_factory=lambda: [
            r"\bformat\s+[a-z]:",
            r"\brm\s+-rf\s+/",
            r"Remove-Item\s+.*-Recurse.*-Force.*[A-Z]:\\\s*$",
            r"\bdiskpart\b",
            r"\bvssadmin\b",
            r"\bbcdedit\b",
            r"reg\s+delete\s+HKLM",
            r"\bshutdown\b",
            r"\bnet\s+user\b",
            r"cipher\s+/w",
            r"\btakeown\b",
            r"\bicacls\b.*/grant",
        ]
    )
    #: 只读命令白名单（正则）。命中则**不需要**二次确认 ——「运行 ipconfig」
    #: 这种纯查询每次都弹确认会很烦，而且它确实改不了任何东西。
    readonly_commands: list[str] = Field(
        default_factory=lambda: [
            r"^\s*(ipconfig|ifconfig|ping|tracert|nslookup|netstat|arp|route\s+print)\b",
            r"^\s*(dir|ls|type|where|which|find|findstr|tree)\b",
            r"^\s*(whoami|hostname|ver|systeminfo|tasklist|wmic\s+\w+\s+get)\b",
            r"^\s*(echo|date\s*/t|time\s*/t|set\s*$|path\s*$)\b",
            r"^\s*(git\s+(status|log|diff|branch)|node\s+-v|python\s+--version|pip\s+list)\b",
            r"^\s*(get-process|get-service|get-childitem|get-date|get-location)\b",
        ]
    )
    #: 确认有效期（秒），超时自动作废
    confirm_ttl: int = Field(default=120, ge=1, le=86400)
    #: 允许被删除路径的根目录白名单（只允许删工作区内的东西）
    delete_allow_roots: list[str] = Field(default_factory=lambda: ["数据/工作区", "数据/回传区"])
    #: 允许「写入类」操作（建文件夹、移动、重命名）的目录。
    #:
    #: >> 删除和写入必须分成两套范围 <<
    #: 删除限死在 `delete_allow_roots` 里是对的 —— 删了找不回来的东西
    #: 不能随便动。但**创建是另一回事**：
    #: 用户在桌面上建个文件夹、把文件挪到「文档」——
    #: 这些**不破坏任何东西**，却在删除白名单之外，
    #: 于是模型只能回答「做不到」。
    #: 用户原话（2026-10-15）：「我让它在桌面上创建文件夹也做不到。」
    #:
    #: 看着像权限问题，其实是**范围划错了** ——
    #: 拿「破坏性」的标准去管「非破坏性」的操作。
    #: 仍然**不含系统目录**（Windows / Program Files）。
    write_allow_roots: list[str] = Field(default_factory=lambda: [
        "数据/工作区", "数据/回传区",
        str(Path.home() / "Desktop"),
        str(Path.home() / "Documents"),
        str(Path.home() / "Downloads"),
    ])
    #: 单次回传文件大小上限（MB）
    max_return_file_mb: int = Field(default=50, ge=1, le=4096)


class CodingConfig(ConfigModel):
    """代码能力的档位。

    fast    单次计划，8 轮，不评审
    normal  单次计划，16 轮，强制验证
    max     3 候选计划选优 + 24 轮 + 强制验证 + 独立评审（默认）

    默认给 max 是用户明确要求过的：「token 你随便弄，我不在乎，
    只要能把它的算力堆到极致」。规划错了后面全错，
    所以在规划阶段花 3 倍是最划算的投入。
    """

    effort: Literal["fast", "normal", "max"] = "max"
    #: 代码任务的默认项目根。留空 = 用程序自己所在的项目目录。
    #:
    #: >> 2026-10-13 加 <<
    #: 用户反馈「访问权限到现在没加上」。真因不是权限被拦，
    #: 是**根本选不出项目**：四档线索全落空就报错，
    #: 界面显示「未选择代码工作区」。用户理解成「没权限」。
    #:
    #: 填绝对路径可以把「改这个项目」默认指向另一个项目 ——
    #: 比如你把这个 Agent 装在 D:/Agent/office-assistant，
    #: 但平时改的是 D:/projects/myapp。
    project_root: str = ""
    #: 一次任务最多读多少个文件（防止它光看不动手）
    max_file_reads: int = Field(default=60, ge=1, le=10000)
    #: 跑验证命令的超时
    verify_timeout: int = Field(default=300, ge=1, le=3600)
    #: 单轮内最多允许调用多少次工具。0 = 用 effort 对应的默认轮数。
    #: 想放开就填大数（比如 500），想收紧就填 10/20。
    max_tool_calls_per_turn: int = Field(default=0, ge=0, le=10000)


class MCPConfig(ConfigModel):
    """MCP server 列表。

    >> 默认不自动加载 <<
    用户原话：「在我明确没有要求 MCP 的情况下，他尽量不要开启 MCP」。
    MCP 是**外部进程**：启动要拉子进程、扫描要花时间、还可能联网。
    一个只想建个文件夹的请求，不该顺带把这些全拉起来。
    所以默认 ``auto_load=False``：只有显式打开这个开关，
    或者请求里明确提到 MCP / 插件工具，才会去探。

    结构照抄各家 client 的 JSON 约定（``mcpServers``），迁移成本为零::

        mcp:
          servers:
            filesystem:
              command: npx
              args: ["-y", "@modelcontextprotocol/server-filesystem", "D:/"]
            github:
              command: npx
              args: ["-y", "@modelcontextprotocol/server-github"]
              env:
                GITHUB_TOKEN: ${GITHUB_TOKEN}
              enabled: false

    ``enabled: false`` 是**默认关**的：MCP server 会在本机拉起子进程，
    不该一装上就全跑。
    """

    servers: dict[str, dict[str, Any]] = Field(default_factory=dict)
    #: 启动时是否自动探测所有 server。默认关 —— 探测会拉起子进程，
    #: 拖慢双击启动（本项目硬约束：0.5 秒内屏幕要有东西）。
    probe_on_start: bool = False
    #: 代码任务开始时是否自动加载 MCP 工具。
    #: 默认关：MCP 会拉外部子进程，用户没点名就不该被拽进来。
    #: 想用就设 true，或把某个 server 的 enabled 打开。
    auto_load: bool = False


class MailConfig(ConfigModel):
    """邮箱连接器（QQ / 163 / 企业邮箱 / 自建，走标准库 imaplib + smtplib）。

    >> 为什么要自己写而不走 MCP <<
    用户原话：「它的所有能连接的软件都连接不了，只是空壳」。
    MCP 那排预置全是 npm 包，本机没 Node 就一条都装不上 —— 而连邮箱
    根本不需要 Node：Python 自带 IMAP/SMTP 客户端。这一条是**零外部前提**的。

    ``password`` 存的是邮箱的**授权码**，不是登录密码：
      · 只在 :mod:`wda.mail` 里取用，任何 HTTP 返回都不带它；
      · ``hide_input_in_errors=True`` 已经在 ``ConfigModel`` 上开着，
        校验失败的报错里也不会出现值；
      · 出厂必须为空 —— 和 ``ai.api_key`` 同一条规矩，分发包里不许有凭据。
    """

    enabled: bool = True
    #: qq / 163 / exmail / custom，见 ``wda.mail.PROVIDERS``
    provider: str = "qq"
    user: str = ""
    #: 授权码，不是登录密码
    password: str = ""
    #: 留空则用 provider 预设的主机名
    imap_host: str = ""
    imap_port: int = Field(default=993, ge=1, le=65535)
    smtp_host: str = ""
    smtp_port: int = Field(default=465, ge=1, le=65535)
    #: 最近一次「连接自测」的结果，界面据此显示上次到底是什么情况。
    #: 只存结论，不存凭据。
    last_test: dict[str, Any] = Field(default_factory=dict)
    connection_revision: str = ""

    @field_validator("provider")
    @classmethod
    def _known_provider(cls, value: str) -> str:
        allowed = {"qq", "163", "exmail", "custom"}
        got = str(value or "qq").strip().lower()
        return got if got in allowed else "qq"


class ConnectorAccountConfig(ConfigModel):
    """一个代码托管服务的接入配置。

    只需要 ``client_id`` —— GitHub 的设备码流程**不要 client_secret**
    （官方文档原文：The client_secret is not needed for the device flow）。
    令牌不在这里：它进 ``数据/连接/账号.json``，改配置不会把它清掉。
    """

    #: OAuth App 的 Client ID（公开信息，不是密钥）
    client_id: str = ""
    #: 自建 GitLab 的根地址，如 https://gitlab.example.com；官方版留空
    base_url: str = ""

    @field_validator("client_id", "base_url", mode="before")
    @classmethod
    def _text_fields(cls, value: Any) -> str:
        return _as_text(value)


class ConnectorsConfig(ConfigModel):
    """连接账号：GitHub / GitLab 走设备码，Gitee 走私人令牌。

    为什么不做「一个万能 OAuth」：三家的接口长得像但不一样，
    自动适配最后会退化成「哪家都连不上」。差异写在
    :mod:`wda.connectors` 的供应商表里，一处看全。
    """

    enabled: bool = True
    github: ConnectorAccountConfig = Field(default_factory=ConnectorAccountConfig)
    gitlab: ConnectorAccountConfig = Field(default_factory=ConnectorAccountConfig)
    gitee: ConnectorAccountConfig = Field(default_factory=ConnectorAccountConfig)


class OfficeConfig(ConfigModel):
    #: 大文件阈值（MB），超过则走流式/字节扫描策略
    large_file_mb: int = Field(default=10, ge=1, le=10240)
    #: 后台任务超时（秒）
    task_timeout: int = Field(default=300, ge=1, le=86400)
    #: AI 代码生成执行模式：structured=只用结构化指令（最安全）；hybrid=结构化失败时回退到代码生成
    exec_mode: Literal["structured", "hybrid", "codegen"] = "hybrid"
    #: 是否允许代码生成模式（沙箱执行，有风险，默认开但受安全闸门约束）
    allow_codegen: bool = True
    #: 预览行数
    preview_rows: int = Field(default=20, ge=1, le=10000)
    #: 单次整表读入的行数上限。超过就**拒绝**，让用户先筛选或拆分。
    #: 经验值：30 万行 × 20 列读进 pandas 大约占 250MB 内存。
    #: 调大之前先确认机器内存够 —— 这一步的目的是防止把电脑拖到卡死，
    #: 而不是限制功能。
    max_rows: int = Field(default=300_000, ge=1, le=10_000_000)


class CompanionConfig(ConfigModel):
    #: 人格设定文件。
    #:
    #: 默认值是中文的「人格.md」——磁盘上的名字一律中文，这是项目的命名约定
    #: （用户明确要求的，理由见 文档/00-交接必读.md）。
    #:
    #: **别把它改回persona.md。** 历史上默认值写的是英文的 persona.md，
    #: 而用户手写的完整版人格在「人格.md」，于是用户认真写的那份从未生效 ——
    #: 加载的是自动生成的 14 行简版。后果不是「读错文件」，
    #: 而是简版那句「能一句说完就别用三句」和 prompts.py 里
    #: 「目标是说得清楚，不是说得少」在同一份 prompt 里打架，模型无从裁决。
    #:
    #: 注意：改的是**这个配置项**，不是文件内容。改文件内容没用，
    #: 加载哪个文件由这里决定。
    persona_file: str = "人格.md"
    #: 是否启用自动记忆抽取
    auto_memory: bool = True
    #: 单次注入的记忆条数上限
    memory_inject_topk: int = Field(default=8, ge=0, le=100)


class IdentityConfig(ConfigModel):
    """身份归并：谁算「同一个用户」。

    默认所有通道共用一份档案 / 任务 / 记忆 / 空间 ——
    这是**个人助手**该有的行为：你在微信里写下的规矩，控制台里也应该生效。

    想让不同通道各自独立（比如把 Agent 借给别人用），
    把 ``primary_uid`` 改成空串即可。
    """

    primary_uid: str = "me"


class StorageConfig(ConfigModel):
    """数据存放位置。

    留空 = 项目内的 ``data/``。想放到别处（D 盘、移动硬盘、网盘同步目录）
    就填绝对路径，或者设环境变量 ``WDA_STORAGE_ROOT``。

    改动后需要把原有数据搬过去 —— 程序不会自动迁移，
    因为「搬到哪、要不要覆盖」这种事必须由用户决定。
    """

    root: str = ""
    #: 技能目录。留空 = 项目内的 skills/
    skills_dir: str = ""
    #: 单个空间里的文件数上限（防止 UI 列表过长）
    max_files_shown: int = Field(default=200, ge=1, le=10000)


class ContextConfig(ConfigModel):
    """上下文用量阈值 —— 全部可在配置里改，不许写死在代码里。

    >> 为什么做成配置 <<
    这三个数原来是 `context.py` 里的模块常量（0.80 / 0.65 / 8）。
    问题不是数值错了，是**用户改不了**：长会话什么时候压缩、
    压缩时保留几条，直接决定「它会不会突然忘掉前面说过的话」，
    这属于使用者的策略，不该由我们拍板。
    """

    #: 占用达到这个比例自动摘要压缩
    compact_at: float = Field(default=0.80, gt=0.10, le=0.99)
    #: 占用达到这个比例开始提醒
    warn_at: float = Field(default=0.65, gt=0.05, le=0.98)
    #: 压缩时保留最近多少条消息原样不动
    keep_recent: int = Field(default=8, ge=0, le=200)


class RouterConfig(ConfigModel):
    """本地路由：把请求收在本机再转发给供应商。

    为什么要有它
    ------------
    各家工具只认自家方言（Anthropic 说 /v1/messages，OpenAI 说 /chat/completions）。
    想用「OpenAI 格式的供应商」喂给只认 Anthropic 的客户端，过去只能找第三方中转，
    请求会出机器。本地路由把这一步收回来：**转换在本机做，流量只到目标供应商**。

    ``mode`` 的三种语义（与 CC Switch 一致，不只是标签）：
      ▸ direct      不经过路由，直连供应商
      ▸ routing     所有请求走本机，按 routes 顺序失败转移
      ▸ aggregation 把多个供应商的模型并成一张表，按模型名分派
    """

    enabled: bool = False
    listen_host: str = "127.0.0.1"
    listen_port: int = Field(default=15721, ge=1024, le=65535)
    #: direct / routing / aggregation —— 真的改变行为，不是界面标签
    mode: str = "direct"
    #: 转发链，按顺序尝试。每项：provider_id / base_url / api_key / protocol / models
    routes: list[dict[str, Any]] = Field(default_factory=list)
    #: 连续失败多少次后熔断
    failure_threshold: int = Field(default=3, ge=1, le=20)
    #: 熔断冷却秒数
    cooldown_seconds: float = Field(default=60.0, ge=1.0, le=3600.0)
    #: 单次上游请求超时
    timeout: float = Field(default=120.0, gt=0.0, le=600.0)



class KernelConfig(ConfigModel):
    """Agent 内核用哪一套。

    native = 本项目的自研循环（默认，和办公/系统/代码模式共用权限闸门）
    dsh    = 通过 ACP 驱动 DeepSeek Harness（模型能力更强，但工具策略由
             harness 自己管，不经过本项目的 SecurityGate）

    默认 native：换内核是大改，必须是**显式选择**，不能悄悄接管。
    """

    backend: str = "native"
    #: DSH 运行时目录（含 node_modules/@deepseek-ai/dsh）；空=自动探测
    dsh_home: str = ""
    #: 走 dsh 时是否允许它自己的工具（bash/写文件）。默认关：
    #: 开了之后它的动作不经过我们的确认与路径白名单。
    dsh_allow_tools: bool = False


class PlanConfig(ConfigModel):
    """Token 套餐（商业化用）。不填 = 不显示套餐进度。

    ``monthly_tokens`` 是套餐总量。界面左下角的 Token Plan 条按
    「本机累计用量 / 套餐总量」画；没填就只显示累计用量，不编一个假的百分比。
    """

    name: str = ""
    #: 套餐内 token 总量；0 = 未配置套餐
    monthly_tokens: int = Field(default=0, ge=0, le=100_000_000_000)


class BehaviorConfig(ConfigModel):
    """忙的时候又发来一条消息，怎么办。

    queue     排队：当前这轮答完自动发下一条（默认，不浪费一次调用）
    interrupt 插队：先停掉当前这轮，立刻处理新消息
    """

    queue_mode: Literal["queue", "interrupt"] = "queue"


class VolcengineConfig(ConfigModel):
    """火山方舟图片和视频接入点。api_key_env 只存环境变量名。"""

    image_endpoint: str = ""
    video_endpoint: str = ""
    api_key_env: str = "VOLCENGINE_ARK_API_KEY"
    video_timeout_sec: int = Field(default=900, ge=1, le=7200)


class SecurityConfig(ConfigModel):
    """安全边界。高危操作一律需要二次确认。"""

    #: 权限档位：strict（所有命令都问）/ smart（只读命令自动，其余按规则问）/ full（除硬底线外不问）。
    #: 留空 = 按 confirm_actions 自动推断（空 = full，非空 = smart），旧配置行为不变。
    mode: str = ""
    #: 需要二次确认的高危动作名
    confirm_actions: list[str] = Field(
        default_factory=lambda: [
            "delete_path",
            "kill_process",
            "run_command",
            "shutdown",
            "modify_registry",
            "write_cell_bulk",
            "overwrite_file",
            "export_pdf_overwrite",
        ]
    )
    #: 危险命令黑名单（正则），命中直接拒绝，不给确认机会
    command_denylist: list[str] = Field(
        default_factory=lambda: [
            r"\bformat\s+[a-z]:",
            r"\brm\s+-rf\s+/",
            r"Remove-Item\s+.*-Recurse.*-Force.*[A-Z]:\\\s*$",
            r"\bdiskpart\b",
            r"\bvssadmin\b",
            r"\bbcdedit\b",
            r"reg\s+delete\s+HKLM",
            r"\bshutdown\b",
            r"\bnet\s+user\b",
            r"cipher\s+/w",
            r"\btakeown\b",
            r"\bicacls\b.*/grant",
        ]
    )
    #: 只读命令白名单（正则）。命中则**不需要**二次确认 ——「运行 ipconfig」
    #: 这种纯查询每次都弹确认会很烦，而且它确实改不了任何东西。
    readonly_commands: list[str] = Field(
        default_factory=lambda: [
            r"^\s*(ipconfig|ifconfig|ping|tracert|nslookup|netstat|arp|route\s+print)\b",
            r"^\s*(dir|ls|type|where|which|find|findstr|tree)\b",
            r"^\s*(whoami|hostname|ver|systeminfo|tasklist|wmic\s+\w+\s+get)\b",
            r"^\s*(echo|date\s*/t|time\s*/t|set\s*$|path\s*$)\b",
            r"^\s*(git\s+(status|log|diff|branch)|node\s+-v|python\s+--version|pip\s+list)\b",
            r"^\s*(get-process|get-service|get-childitem|get-date|get-location)\b",
        ]
    )
    #: 确认有效期（秒），超时自动作废
    confirm_ttl: int = Field(default=120, ge=1, le=86400)
    #: 允许被删除路径的根目录白名单（只允许删工作区内的东西）
    delete_allow_roots: list[str] = Field(default_factory=lambda: ["数据/工作区", "数据/回传区"])
    #: 允许「写入类」操作（建文件夹、移动、重命名）的目录。
    #:
    #: >> 删除和写入必须分成两套范围 <<
    #: 删除限死在 `delete_allow_roots` 里是对的 —— 删了找不回来的东西
    #: 不能随便动。但**创建是另一回事**：
    #: 用户在桌面上建个文件夹、把文件挪到「文档」——
    #: 这些**不破坏任何东西**，却在删除白名单之外，
    #: 于是模型只能回答「做不到」。
    #: 用户原话（2026-10-15）：「我让它在桌面上创建文件夹也做不到。」
    #:
    #: 看着像权限问题，其实是**范围划错了** ——
    #: 拿「破坏性」的标准去管「非破坏性」的操作。
    #: 仍然**不含系统目录**（Windows / Program Files）。
    write_allow_roots: list[str] = Field(default_factory=lambda: [
        "数据/工作区", "数据/回传区",
        str(Path.home() / "Desktop"),
        str(Path.home() / "Documents"),
        str(Path.home() / "Downloads"),
    ])
    #: 单次回传文件大小上限（MB）
    max_return_file_mb: int = Field(default=50, ge=1, le=4096)


class CodingConfig(ConfigModel):
    """代码能力的档位。

    fast    单次计划，8 轮，不评审
    normal  单次计划，16 轮，强制验证
    max     3 候选计划选优 + 24 轮 + 强制验证 + 独立评审（默认）

    默认给 max 是用户明确要求过的：「token 你随便弄，我不在乎，
    只要能把它的算力堆到极致」。规划错了后面全错，
    所以在规划阶段花 3 倍是最划算的投入。
    """

    effort: Literal["fast", "normal", "max"] = "max"
    #: 代码任务的默认项目根。留空 = 用程序自己所在的项目目录。
    #:
    #: >> 2026-10-13 加 <<
    #: 用户反馈「访问权限到现在没加上」。真因不是权限被拦，
    #: 是**根本选不出项目**：四档线索全落空就报错，
    #: 界面显示「未选择代码工作区」。用户理解成「没权限」。
    #:
    #: 填绝对路径可以把「改这个项目」默认指向另一个项目 ——
    #: 比如你把这个 Agent 装在 D:/Agent/office-assistant，
    #: 但平时改的是 D:/projects/myapp。
    project_root: str = ""
    #: 一次任务最多读多少个文件（防止它光看不动手）
    max_file_reads: int = Field(default=60, ge=1, le=10000)
    #: 跑验证命令的超时
    verify_timeout: int = Field(default=300, ge=1, le=3600)
    #: 单轮内最多允许调用多少次工具。0 = 用 effort 对应的默认轮数。
    #: 想放开就填大数（比如 500），想收紧就填 10/20。
    max_tool_calls_per_turn: int = Field(default=0, ge=0, le=10000)


class MCPConfig(ConfigModel):
    """MCP server 列表。

    >> 默认不自动加载 <<
    用户原话：「在我明确没有要求 MCP 的情况下，他尽量不要开启 MCP」。
    MCP 是**外部进程**：启动要拉子进程、扫描要花时间、还可能联网。
    一个只想建个文件夹的请求，不该顺带把这些全拉起来。
    所以默认 ``auto_load=False``：只有显式打开这个开关，
    或者请求里明确提到 MCP / 插件工具，才会去探。

    结构照抄各家 client 的 JSON 约定（``mcpServers``），迁移成本为零::

        mcp:
          servers:
            filesystem:
              command: npx
              args: ["-y", "@modelcontextprotocol/server-filesystem", "D:/"]
            github:
              command: npx
              args: ["-y", "@modelcontextprotocol/server-github"]
              env:
                GITHUB_TOKEN: ${GITHUB_TOKEN}
              enabled: false

    ``enabled: false`` 是**默认关**的：MCP server 会在本机拉起子进程，
    不该一装上就全跑。
    """

    servers: dict[str, dict[str, Any]] = Field(default_factory=dict)
    #: 启动时是否自动探测所有 server。默认关 —— 探测会拉起子进程，
    #: 拖慢双击启动（本项目硬约束：0.5 秒内屏幕要有东西）。
    probe_on_start: bool = False
    #: 代码任务开始时是否自动加载 MCP 工具。
    #: 默认关：MCP 会拉外部子进程，用户没点名就不该被拽进来。
    #: 想用就设 true，或把某个 server 的 enabled 打开。
    auto_load: bool = False


class MailConfig(ConfigModel):
    """邮箱连接器（QQ / 163 / 企业邮箱 / 自建，走标准库 imaplib + smtplib）。

    >> 为什么要自己写而不走 MCP <<
    用户原话：「它的所有能连接的软件都连接不了，只是空壳」。
    MCP 那排预置全是 npm 包，本机没 Node 就一条都装不上 —— 而连邮箱
    根本不需要 Node：Python 自带 IMAP/SMTP 客户端。这一条是**零外部前提**的。

    ``password`` 存的是邮箱的**授权码**，不是登录密码：
      · 只在 :mod:`wda.mail` 里取用，任何 HTTP 返回都不带它；
      · ``hide_input_in_errors=True`` 已经在 ``ConfigModel`` 上开着，
        校验失败的报错里也不会出现值；
      · 出厂必须为空 —— 和 ``ai.api_key`` 同一条规矩，分发包里不许有凭据。
    """

    enabled: bool = True
    #: qq / 163 / exmail / custom，见 ``wda.mail.PROVIDERS``
    provider: str = "qq"
    user: str = ""
    #: 授权码，不是登录密码
    password: str = ""
    #: 留空则用 provider 预设的主机名
    imap_host: str = ""
    imap_port: int = Field(default=993, ge=1, le=65535)
    smtp_host: str = ""
    smtp_port: int = Field(default=465, ge=1, le=65535)
    #: 最近一次「连接自测」的结果，界面据此显示上次到底是什么情况。
    #: 只存结论，不存凭据。
    last_test: dict[str, Any] = Field(default_factory=dict)
    connection_revision: str = ""

    @field_validator("provider")
    @classmethod
    def _known_provider(cls, value: str) -> str:
        allowed = {"qq", "163", "exmail", "custom"}
        got = str(value or "qq").strip().lower()
        return got if got in allowed else "qq"


class ConnectorAccountConfig(ConfigModel):
    """一个代码托管服务的接入配置。

    只需要 ``client_id`` —— GitHub 的设备码流程**不要 client_secret**
    （官方文档原文：The client_secret is not needed for the device flow）。
    令牌不在这里：它进 ``数据/连接/账号.json``，改配置不会把它清掉。
    """

    #: OAuth App 的 Client ID（公开信息，不是密钥）
    client_id: str = ""
    #: 自建 GitLab 的根地址，如 https://gitlab.example.com；官方版留空
    base_url: str = ""

    @field_validator("client_id", "base_url", mode="before")
    @classmethod
    def _text_fields(cls, value: Any) -> str:
        return _as_text(value)


class ConnectorsConfig(ConfigModel):
    """连接账号：GitHub / GitLab 走设备码，Gitee 走私人令牌。

    为什么不做「一个万能 OAuth」：三家的接口长得像但不一样，
    自动适配最后会退化成「哪家都连不上」。差异写在
    :mod:`wda.connectors` 的供应商表里，一处看全。
    """

    enabled: bool = True
    github: ConnectorAccountConfig = Field(default_factory=ConnectorAccountConfig)
    gitlab: ConnectorAccountConfig = Field(default_factory=ConnectorAccountConfig)
    gitee: ConnectorAccountConfig = Field(default_factory=ConnectorAccountConfig)


class OfficeConfig(ConfigModel):
    #: 大文件阈值（MB），超过则走流式/字节扫描策略
    large_file_mb: int = Field(default=10, ge=1, le=10240)
    #: 后台任务超时（秒）
    task_timeout: int = Field(default=300, ge=1, le=86400)
    #: AI 代码生成执行模式：structured=只用结构化指令（最安全）；hybrid=结构化失败时回退到代码生成
    exec_mode: Literal["structured", "hybrid", "codegen"] = "hybrid"
    #: 是否允许代码生成模式（沙箱执行，有风险，默认开但受安全闸门约束）
    allow_codegen: bool = True
    #: 预览行数
    preview_rows: int = Field(default=20, ge=1, le=10000)
    #: 单次整表读入的行数上限。超过就**拒绝**，让用户先筛选或拆分。
    #: 经验值：30 万行 × 20 列读进 pandas 大约占 250MB 内存。
    #: 调大之前先确认机器内存够 —— 这一步的目的是防止把电脑拖到卡死，
    #: 而不是限制功能。
    max_rows: int = Field(default=300_000, ge=1, le=10_000_000)


class CompanionConfig(ConfigModel):
    #: 人格设定文件。
    #:
    #: 默认值是中文的「人格.md」——磁盘上的名字一律中文，这是项目的命名约定
    #: （用户明确要求的，理由见 文档/00-交接必读.md）。
    #:
    #: **别把它改回persona.md。** 历史上默认值写的是英文的 persona.md，
    #: 而用户手写的完整版人格在「人格.md」，于是用户认真写的那份从未生效 ——
    #: 加载的是自动生成的 14 行简版。后果不是「读错文件」，
    #: 而是简版那句「能一句说完就别用三句」和 prompts.py 里
    #: 「目标是说得清楚，不是说得少」在同一份 prompt 里打架，模型无从裁决。
    #:
    #: 注意：改的是**这个配置项**，不是文件内容。改文件内容没用，
    #: 加载哪个文件由这里决定。
    persona_file: str = "人格.md"
    #: 是否启用自动记忆抽取
    auto_memory: bool = True
    #: 单次注入的记忆条数上限
    memory_inject_topk: int = Field(default=8, ge=0, le=100)


class IdentityConfig(ConfigModel):
    """身份归并：谁算「同一个用户」。

    默认所有通道共用一份档案 / 任务 / 记忆 / 空间 ——
    这是**个人助手**该有的行为：你在微信里写下的规矩，控制台里也应该生效。

    想让不同通道各自独立（比如把 Agent 借给别人用），
    把 ``primary_uid`` 改成空串即可。
    """

    primary_uid: str = "me"


class StorageConfig(ConfigModel):
    """数据存放位置。

    留空 = 项目内的 ``data/``。想放到别处（D 盘、移动硬盘、网盘同步目录）
    就填绝对路径，或者设环境变量 ``WDA_STORAGE_ROOT``。

    改动后需要把原有数据搬过去 —— 程序不会自动迁移，
    因为「搬到哪、要不要覆盖」这种事必须由用户决定。
    """

    root: str = ""
    #: 技能目录。留空 = 项目内的 skills/
    skills_dir: str = ""
    #: 单个空间里的文件数上限（防止 UI 列表过长）
    max_files_shown: int = Field(default=200, ge=1, le=10000)


class ContextConfig(ConfigModel):
    """上下文用量阈值 —— 全部可在配置里改，不许写死在代码里。

    >> 为什么做成配置 <<
    这三个数原来是 `context.py` 里的模块常量（0.80 / 0.65 / 8）。
    问题不是数值错了，是**用户改不了**：长会话什么时候压缩、
    压缩时保留几条，直接决定「它会不会突然忘掉前面说过的话」，
    这属于使用者的策略，不该由我们拍板。
    """

    #: 占用达到这个比例自动摘要压缩
    compact_at: float = Field(default=0.80, gt=0.10, le=0.99)
    #: 占用达到这个比例开始提醒
    warn_at: float = Field(default=0.65, gt=0.05, le=0.98)
    #: 压缩时保留最近多少条消息原样不动
    keep_recent: int = Field(default=8, ge=0, le=200)


class RouterConfig(ConfigModel):
    """本地路由：把请求收在本机再转发给供应商。

    为什么要有它
    ------------
    各家工具只认自家方言（Anthropic 说 /v1/messages，OpenAI 说 /chat/completions）。
    想用「OpenAI 格式的供应商」喂给只认 Anthropic 的客户端，过去只能找第三方中转，
    请求会出机器。本地路由把这一步收回来：**转换在本机做，流量只到目标供应商**。

    ``mode`` 的三种语义（与 CC Switch 一致，不只是标签）：
      ▸ direct      不经过路由，直连供应商
      ▸ routing     所有请求走本机，按 routes 顺序失败转移
      ▸ aggregation 把多个供应商的模型并成一张表，按模型名分派
    """

    enabled: bool = False
    listen_host: str = "127.0.0.1"
    listen_port: int = Field(default=15721, ge=1024, le=65535)
    #: direct / routing / aggregation —— 真的改变行为，不是界面标签
    mode: str = "direct"
    #: 转发链，按顺序尝试。每项：provider_id / base_url / api_key / protocol / models
    routes: list[dict[str, Any]] = Field(default_factory=list)
    #: 连续失败多少次后熔断
    failure_threshold: int = Field(default=3, ge=1, le=20)
    #: 熔断冷却秒数
    cooldown_seconds: float = Field(default=60.0, ge=1.0, le=3600.0)
    #: 单次上游请求超时
    timeout: float = Field(default=120.0, gt=0.0, le=600.0)



class KernelConfig(ConfigModel):
    """Agent 内核用哪一套。

    native = 本项目的自研循环（默认，和办公/系统/代码模式共用权限闸门）
    dsh    = 通过 ACP 驱动 DeepSeek Harness（模型能力更强，但工具策略由
             harness 自己管，不经过本项目的 SecurityGate）

    默认 native：换内核是大改，必须是**显式选择**，不能悄悄接管。
    """

    backend: str = "native"
    #: DSH 运行时目录（含 node_modules/@deepseek-ai/dsh）；空=自动探测
    dsh_home: str = ""
    #: 走 dsh 时是否允许它自己的工具（bash/写文件）。默认关：
    #: 开了之后它的动作不经过我们的确认与路径白名单。
    dsh_allow_tools: bool = False


class PlanConfig(ConfigModel):
    """Token 套餐（商业化用）。不填 = 不显示套餐进度。

    ``monthly_tokens`` 是套餐总量。界面左下角的 Token Plan 条按
    「本机累计用量 / 套餐总量」画；没填就只显示累计用量，不编一个假的百分比。
    """

    name: str = ""
    #: 套餐内 token 总量；0 = 未配置套餐
    monthly_tokens: int = Field(default=0, ge=0, le=100_000_000_000)


class BehaviorConfig(ConfigModel):
    """忙的时候又发来一条消息，怎么办。

    queue     排队：当前这轮答完自动发下一条（默认，不浪费一次调用）
    interrupt 插队：先停掉当前这轮，立刻处理新消息
    """

    queue_mode: Literal["queue", "interrupt"] = "queue"


class VolcengineConfig(ConfigModel):
    """火山方舟图片和视频接入点。api_key_env 只存环境变量名。"""

    image_endpoint: str = ""
    video_endpoint: str = ""
    api_key_env: str = "VOLCENGINE_ARK_API_KEY"
    video_timeout_sec: int = Field(default=900, ge=1, le=7200)


class PlatformAccountConfig(ConfigModel):
    """平台凭证只记环境变量名。"""

    client_id_env: str = ""
    client_secret_env: str = ""
    token_env: str = ""
    text_limit: int = Field(default=0, ge=0, le=100_000)


def _platform(client_id_env: str, client_secret_env: str, token_env: str, text_limit: int = 0) -> PlatformAccountConfig:
    return PlatformAccountConfig(
        client_id_env=client_id_env,
        client_secret_env=client_secret_env,
        token_env=token_env,
        text_limit=text_limit,
    )


class PlatformsConfig(ConfigModel):
    youtube: PlatformAccountConfig = Field(default_factory=lambda: _platform(
        "YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN"))
    tiktok: PlatformAccountConfig = Field(default_factory=lambda: _platform(
        "TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET", "TIKTOK_ACCESS_TOKEN"))
    instagram: PlatformAccountConfig = Field(default_factory=lambda: _platform(
        "INSTAGRAM_APP_ID", "INSTAGRAM_APP_SECRET", "INSTAGRAM_ACCESS_TOKEN"))
    x: PlatformAccountConfig = Field(default_factory=lambda: _platform(
        "X_CLIENT_ID", "X_CLIENT_SECRET", "X_ACCESS_TOKEN", 280))


class AppConfig(ConfigModel):
    identity: IdentityConfig = Field(default_factory=IdentityConfig)
    coding: CodingConfig = Field(default_factory=CodingConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    plan: PlanConfig = Field(default_factory=PlanConfig)
    behavior: BehaviorConfig = Field(default_factory=BehaviorConfig)
    ai: AIProviderConfig = Field(default_factory=AIProviderConfig)
    context: ContextConfig = Field(default_factory=ContextConfig)
    router: RouterConfig = Field(default_factory=RouterConfig)
    adapters: AdapterConfig = Field(default_factory=AdapterConfig)
    web: WebConfig = Field(default_factory=WebConfig)
    wechaty: WechatyConfig = Field(default_factory=WechatyConfig)
    wxauto: WxAutoConfig = Field(default_factory=WxAutoConfig)
    wechat_setup: WechatSetupConfig = Field(default_factory=WechatSetupConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    office: OfficeConfig = Field(default_factory=OfficeConfig)
    companion: CompanionConfig = Field(default_factory=CompanionConfig)
    #: MCP（Model Context Protocol）server 列表：
    #: 接上 GitHub / 数据库 / 浏览器 / 云盘等别人写好的现成工具。
    #: 这是"工具无限放大"的正解 —— 不用自己重写。
    mcp: MCPConfig = Field(default_factory=MCPConfig)
    #: 邮箱连接器（标准库 IMAP/SMTP，不依赖 Node）。出厂三个空字段，
    #: 用户在界面里填了才算开启。
    mail: MailConfig = Field(default_factory=MailConfig)
    #: 代码托管账号（GitHub / GitLab 设备码、Gitee 私人令牌）。
    #: 只放 client_id；令牌在 数据/连接/账号.json，永远不经 HTTP 回显。
    connectors: ConnectorsConfig = Field(default_factory=ConnectorsConfig)
    volcengine: VolcengineConfig = Field(default_factory=VolcengineConfig)
    kernel: KernelConfig = Field(default_factory=KernelConfig)
    #: 是否把每条消息的耗时写日志（用于验证 3s 首响指标）
    trace_latency: bool = True

    @model_validator(mode="after")
    def _env_override(self, info: ValidationInfo) -> "AppConfig":
        """按最终 provider 应用环境变量，避免不同供应商密钥串台。"""
        if info.context and info.context.get("apply_env") is False:
            return self
        if os.environ.get("AI_PROVIDER"):
            from .ai.providers import normalize_provider_id

            requested = os.environ["AI_PROVIDER"].strip()
            if normalize_provider_id(requested) != normalize_provider_id(self.ai.provider):
                for field in ("api_key", "base_url", "model", "protocol", "reasoning_effort"):
                    setattr(self.ai, field, "")
                self.ai.fallback_models = []
            self.ai.provider = requested
        provider = _normalize_provider(self.ai.provider)
        for key, attr in (("api_key", "api_key"), ("base_url", "base_url"), ("model", "model")):
            for env_key in _env_candidates(key, provider):
                value = os.environ.get(env_key)
                if value:
                    setattr(self.ai, attr, value)
                    break
        return self


# ---------------------------------------------------------------- 加载器


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: Path | None = None) -> AppConfig:
    """加载配置。文件不存在时用 example 兜底生成，绝不抛异常中断启动。"""
    path = Path(path) if path else (_find_config_file() or (CONFIG_DIR / "配置.yaml"))
    # 示例文件的候选名字，新老都认
    example = next(
        (p for p in (
            CONFIG_DIR / "配置示例.yaml",
            CONFIG_DIR / "config.example.yaml",
            BUNDLE_ROOT / "配置" / "配置示例.yaml",
            BUNDLE_ROOT / "config" / "config.example.yaml",
        ) if p.exists()),
        CONFIG_DIR / "配置示例.yaml",
    )

    if not path.exists():
        if example.exists():
            shutil.copyfile(example, path)
        else:
            path.write_text("{}\n", encoding="utf-8")

    raw: dict[str, Any] = {}
    try:
        raw = _read_yaml_mapping(path)
    except Exception as exc:  # noqa: BLE001 - 坏配置回退默认值，但不覆盖用户文件
        print(f"[config] 解析 {path} 失败，回退默认配置：{exc}")

    if example.exists():
        try:
            base = _read_yaml_mapping(example)
            raw = _deep_merge(base, raw)
        except Exception:  # noqa: BLE001
            pass

    cfg = AppConfig(**raw)

    return cfg


_config: AppConfig | None = None


def get_config(reload: bool = False) -> AppConfig:
    """进程内单例。"""
    global _config
    if _config is None or reload:
        _config = load_config()
    return _config
