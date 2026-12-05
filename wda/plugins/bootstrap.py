"""启动装配 —— 按配置把插件挂起来。

这是「配置层自由组合」的落点
----------------------------
DeepSeek Harness 那句话是：

> 开发者无需改动 Harness 源码本身，
> 就能在配置层选择、替换或扩展任一能力。

所以这里是**唯一**决定「挂哪些插件」的地方。
换一套组合 = 换一份配置，**不改代码**。

配置放哪
--------
``配置/插件.yaml``（不存在就用内置默认）。长这样::

    slots:
      model: builtin# 或者 offline / custom
      loop: router        # router / sngle_shot / ask_first / react
      sandbox: none       # none / screen_off / readonly
      scheduler: tick     # tick / system / event
    tools:
      - file
      - shell
      - office
      - memory
      # - screen# 要操控屏幕就把它写进来
    skills:
      - 周报生成# 不写 = 全部内置

**不写 = 用默认**，而不是「什么��没有」——
用户明确要求过「内置功能不许要求用户会写配置」。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import ROOT
from ..kernel import Kernel, get_kernel
from ..logging_setup import get_logger

log = get_logger("bootstrap")

CONFIG_PATH = ROOT / "配置" / "插件.yaml"


def load_config() -> dict[str, Any]:
    """读配置。**读不到就用默认** —— 配置写错不该让程序起不来。"""
    if not CONFIG_PATH.is_file():
        return {}
    try:
        import yaml

        d = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception as exc:  # noqa: BLE001
        # >> 配置坏了要说出来，但仍然起来<<
        # 完全起不来 = 用户没法通过界面去修（界面也在这个程序里）
        log.error("插件配置读不了（用默认值继续）：%s", exc, exc_info=True)
        return {}


# ---------------------------------------------------------------- 映射表
# 「配置里写什么」→ 「挂哪个类」。**改配置不改代码。**

#: 配置里的字符串 → 插件类。**改配置不改代码。**
#:
#: 这一张表就是「配置层自由组合」的全部含义 ——
#: 换一套组合 = 换一份 ``配置/插件.yaml``。
#:
#: 工具域的表在 :func:`bootstrap` 里（要 import 类，得在函数里做）。
_PLUGINS_BY_KEY = {
    # model
    "builtin": ("model", "ModelPlugin"),
    "offline": ("model", "OfflineModelPlugin"),
    # loop
    "router": ("loop", "RouterLoop"),
    "single_shot": ("loop", "SingleShotLoop"),
    "ask_first": ("loop", "AskFirstLoop"),
    "react": ("loop", "ReActLoop"),
    "ptc": ("loop", "PTCPlugin"),
    "code": ("loop", "CodeModePlugin"),
    # sandbox
    "none": ("sandbox", "NoSandboxPlugin"),
    "screen_off": ("sandbox", "ScreenOffPlugin"),
    "readonly": ("sandbox", "ReadOnlyPlugin"),
    # scheduler
    "tick": ("scheduler", "TickPlugin"),
    "system": ("scheduler", "SystemTaskPlugin"),
    "event": ("scheduler", "EventDrivenPlugin"),
    # ui
    "web": ("ui", "WebUIPlugin"),
    "trajectory": ("ui", "TrajectoryPlugin"),
    # policy / storage / trace_view 等不在slots 里挑 ——
    # 它们要么是必装（policy），要么是组合进去的（trace_view）。
    # tools
    "file": ("tools", "FileToolPlugin"),
    "shell": ("tools", "ShellToolPlugin"),
    "office": ("tools", "OfficeToolPlugin"),
    "memory": ("tools", "MemoryToolPlugin"),
    "screen": ("tools", "ScreenToolPlugin"),
    "chart": ("image", "ChartPlugin"),
    # subagent
    "subagent": ("subagent", "SubagentPlugin"),
    "research": ("subagent", "DeepResearchPlugin"),
    # forum（聊天室）
    "forum": ("forum", "ForumPlugin"),
}


def resolve(key: str) -> Any | None:
    """按配置里的字符串拿到插件类。**未知键返回 None**，并记日志。

    不猜、不fallback到某个「看起来差不多」的类 ——
    配错了就说配错了，静默换一个实现是最难查的一类故障。
    """
    import importlib

    hit = _PLUGINS_BY_KEY.get(str(key))
    if hit is None:
        log.warning("配置里的「%s」不认识，已跳过（可选：%s）",
                    key, "、".join(sorted(_PLUGINS_BY_KEY)))
        return None
    mod_name, cls_name = hit
    mod = importlib.import_module(f".{mod_name}", package=__package__)
    return getattr(mod, cls_name)


# ---------------------------------------------------------------- 主流程

async def bootstrap(extra: list[Any] | None = None) -> Kernel:
    """把内核装起来。**启动时调一次。**

    >> 插件类全部在模块级导入<<
    :: 早先是函数体内逐个 import，模块名还写错了一个
    （文件叫 ``scheduler.py``，我 import 成了 ``schedule``）。
    放在函数体内 import 的坏处很具体：
    名字写错**要等到这一行执行到才炸**，而启动时的报错栈很长，
    容易看成别的问题。
    """
    from .core import PolicyPlugin, SessionPlugin, TracePlugin, TransportPlugin
    from .forum import ForumPlugin
    from .github import CodeHostPlugin
    from .image import ImagePlugin
    from .mailbox import MailPlugin
    from .ptc import PTCPlugin
    from .selfprompt import SelfPromptPlugin
    from .staff import StaffPlugin
    from .subagent import DeepResearchPlugin, SubagentPlugin
    from .store import LocalDirPlugin, RecycleBinPlugin
    from .tools import ToolRegistryPlugin
    from .ui import TrajectoryPlugin, WebUIPlugin

    k = get_kernel()
    cfg = load_config()
    slots = cfg.get("slots") or {}
    plugins: list[Any] = []

    # --- 必填四件 + 可换的（全部按配置挑，不写就用默认）
    for key, dflt in (
        ("model", "builtin"), ("loop", "router"), ("sandbox", "none"),
        ("scheduler", "tick"),
    ):
        cls = resolve(slots.get(key, dflt))
        if cls is not None:
            plugins.append(cls())

    plugins.append(SessionPlugin())
    # 通道由真实适配器接管（启动.py 里挂），这里只占位并留说明
    plugins.append(TransportPlugin())
    plugins.append(LocalDirPlugin())
    plugins.append(PolicyPlugin())
    plugins.append(TracePlugin())
    plugins.append(RecycleBinPlugin())
    # >> PTC 默认不挂，但类要在<<
    # 它需要一个已授权的工具执行入口（``bind()``），而那个入口要由
    # app 在有工具箱之后给。没接上的 PTC 挂上去只会让人以为它能用。
    # 想用就在配置里写 ``loop: ptc``，app 会负责接。
    #
    # >> 子 Agent 和并行调研是同一个槽，只能选一个 <<
    # 早先这里写的是「research 为真就挂调研，否则挂子Agent」——
    # 两个类同槽时后挂的覆盖先挂的，而前者也是子类，
    # 于是「不写 research」时装了个**什么都不是**的子 Agent。
    # 这就是「一个槽两个实现」的典型：得让人在配置里明确选。
    _sub_cls = DeepResearchPlugin if cfg.get("research") else SubagentPlugin
    plugins.append(_sub_cls())

    # --- 聊天室：无条件挂
    # 它是**按句话开启**的功能（用户说「开个房间让几台模型讨论」），
    # 不是按部署决定的能力。放进配置里挑，表现就是「这台机器上没这个功能」，
    # 而用户看不出区别 —— 只会以为 Agent 不听话。
    # 真正的开关在工具清单上：岗位拿不到 forum.* 时（桌面操作员、快捷调度）
    # 模型根本看不见这个工具；配置里写 ``slots: {forum: none}`` 可以整体关掉。
    if str(slots.get("forum") or "").strip().lower() not in ("none", "off", "false", "0"):
        plugins.append(ForumPlugin())
    else:
        log.info("聊天室按配置关闭（slots.forum=%s）", slots.get("forum"))

    # --- 邮箱：也无条件挂
    # 和聊天室同一个道理：**开关在用户手里**（界面上填授权码），不在部署配置里。
    # 没连上时 ``tools()`` 返回空 —— 模型根本看不见这五个工具，
    # 而界面上另有一行写清楚缺哪一样。
    # 关掉它留给配置的理由是隐私场景：这台机器不许碰邮件。
    if str(slots.get("mail") or "").strip().lower() not in ("none", "off", "false", "0"):
        plugins.append(MailPlugin())
    else:
        log.info("邮箱按配置关闭（slots.mail=%s）", slots.get("mail"))

    # --- 代码托管：登录靠用户点授权，同样无条件挂
    # 没连任何账号时 ``tools()`` 返回空 —— 模型看不见 github.* 这些名字。
    # 这台机器不许连外部代码托管时写 ``slots: {vcs: none}``。
    if str(slots.get("vcs") or "").strip().lower() not in ("none", "off", "false", "0"):
        plugins.append(CodeHostPlugin())
    else:
        log.info("代码托管按配置关闭（slots.vcs=%s）", slots.get("vcs"))

    # --- 员工管理：只给主对话那一路
    # 工具权限组在 ``toolkit._employee_tool_policy`` 里把 ``staff.*``
    # 显式排除在所有岗位之外 —— 子 Agent 拿不到，改不了自己和同伴的权限。
    plugins.append(StaffPlugin())
    # --- 自定守则：主 Agent 给自己写提示词（同样只给主对话）
    plugins.append(SelfPromptPlugin())

    # --- 界面（+ 轨迹视图组合进去）
    ui = WebUIPlugin()
    traj = TrajectoryPlugin()
    plugins.append(traj)
    ui.attach(traj)
    plugins.append(ui)

    # --- 工具域（配置里不写 = 默认那组）
    # 默认那组里多了 `chart`：它是「给几组数画成图」，纯本地、不出网，
    # 而且早先只报了名没实现 —— 正好是用户说的那种空壳，现在补实了，
    # 就让它默认在，别再靠「配置里写一下」才出现。
    wanted = cfg.get("tools")
    if wanted is None:
        wanted = ["file", "shell", "office", "memory", "chart"]
    for w in wanted:
        cls = resolve(str(w))
        if cls is not None:
            plugins.append(cls())
    plugins.append(ToolRegistryPlugin())

    # --- 绘图：有生图端点才挂，没配就当没有
    if cfg.get("image", {}).get("enabled"):
        from ..config import get_config

        c = get_config()
        plugins.append(ImagePlugin(
            base_url=str(cfg["image"].get("base_url") or ""),
            api_key=str(cfg["image"].get("api_key") or ""),
            model=str(cfg["image"].get("model") or "sensenova-u1-fast")))

    # --- 技能：每个一个实例（multi 槽）
    try:
        from ..skills import get_skills

        from .core import SkillPlugin

        # >> 不传 reload=True <<
        # `SkillStore` 是进程内单例，而启动路上已经有别处加载过一次
        #（`preamble.skills_block()` 会在每次拼 prompt 时用它）。
        # 这里再来一次 `reload()` 就是**把19 个包全清掉重扫** ——
        # 每个都要读 SKILL.md、解析 frontmatter、审计 skill.py。
        #
        # 实测这就是启动里最贵的一块：**245 ms，占整个插件挂载的全部**。
        # 而扫出来的结果和别处那份**一模一样** —— 白花的时间。
        #
        # 「什么时候该 reload」是有意义的（装了新技能要让缓存失效），
        # 但那应该由**装插件的那个动作**去调，不是由启动去调。
        sk = get_skills()
        only = cfg.get("skills")
        for s in sk.list():
            if only and s.id not in only:
                continue
            plugins.append(SkillPlugin(s))
    except Exception as exc:  # noqa: BLE001
        log.warning("技能没挂上：%s", exc)

    # --- 调用方额外要的（测试、Creator 模式）
    plugins.extend(extra or [])

    await k.mount_all(plugins)

    chk = k.check()
    if not chk["ok"]:
        # >> 缺依赖要在这里就说<<
        # 等到用户第一次用到某个功能才发现「没装 X」，
        # 他会以为是功能坏了。启动时报出来，他还能通过界面去修。
        log.warning("还有必填插槽是空的：%s",
                    "、".join(m["slot"] for m in chk["missing"]))
        # 插件自己声明的依赖没挂上时同样要说出来：这类插件挂是挂上了，
        # 一调就炸，比「根本没挂」更难查。
        for row in chk.get("unmet", []):
            log.warning("插件 %s 声明的依赖没挂上：%s（%s）",
                        row["plugin"], "、".join(row["missing"]), row["fix"])
    log.info("内核就绪，挂载 %d 个插件：\n%s", len(k.mounted()), k.summary())
    return k


__all__ = ["bootstrap", "load_config"]
