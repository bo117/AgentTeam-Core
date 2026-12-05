"""插件仓库 —— 把三套机制汇总成「一个插件列表」。

这一层只做**读和聚合**，不做加载。
技能仍然由 ``wda.skills`` 加载、MCP 仍然由 ``wda.mcp`` 连接、模式仍然是静态分支。
``Plugin.ref`` 记住的是「这个插件在哪」，真正的行为不在这里重实现。

为什么强调这一点
----------------
项目里有过一次教训：MCP 的 ``configured()`` 和 ``active()`` 混用，
点「关闭」server 就从清单里消失、再也开不回来
（一个函数被两个目的共用，必有一个是错的）。

所以这里定一条纪律：**聚合层只做一件事 —— 把现状如实列出来。**
它不判断「这个插件能不能跑」，也不替用户启停任何东西。
需要「现在真跑着哪些」的时候，去问原来那三套（``skills.active_load`` /
``mcp.active()`` / ``st.effective_mode()``），**别在这里另算一套**。

启停状态的持久化在 ``数据/插件状态.json``：
只存 ``{插件 id: bool}``，**不存插件本体**——
插件本体永远从它自己的来源读，避免两边不一致（典型的「两张并行的表」）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .config import DATA_DIR
from .logging_setup import get_logger
#>> 注意模块名 <<
# 这里是 ``plugindef``（插件的数据结构），不是 ``plugins``（那个是包目录）。
# 两个同名文件并存过一次，Python 优先取目录，于是旧的 ``plugins.py``
# 整个被遮住 —— 症状是 `ImportError: cannot import name 'Plugin'`。
# **同名文件 + 同名目录 = 有一个永远不会被导入。**
from .plugindef import Plugin, PluginKind, builtin_plugins

log = get_logger("pluginstore")

#: 启停状态存哪。注意是**状态**，不是插件清单。
STATE_FILE = DATA_DIR / "插件状态.json"


def plugin_enabled(pid: str, default: bool = True) -> bool:
    """某个插件是否启用。**供真正执行的那三套来问。**

    技能不能再只看自己的 always / triggers：插件市场里把它关掉，
    对话里却照常注入，用户看到的就是「开关是假的」。
    这个函数直接读状态文件，文件很小；每次消息一次，开销可以忽略。

    状态文件不存在或坏了：按 default 处理。
    技能默认 True（装了就该能用），内置能力也默认 True。
    """
    try:
        if not STATE_FILE.is_file():
            return default
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return bool(data.get(pid, default))
    except (OSError, json.JSONDecodeError):
        pass
    return default


class PluginStore:
    """插件清单。三个来源合并而来。"""

    def __init__(self) -> None:
        self._items: dict[str, Plugin] = {}
        self._state: dict[str, bool] = {}
        self._loaded = False

    # ------------------------------------------------------------ 状态

    def _read_state(self) -> dict[str, bool]:
        if STATE_FILE.is_file():
            try:
                data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return {str(k): bool(v) for k, v in data.items()}
            except (OSError, json.JSONDecodeError) as exc:
                # 读不出来就用默认值，**不能因此整个插件面板打不开**
                log.warning("插件状态读取失败，用默认值：%s", exc)
        return {}

    def _write_state(self) -> tuple[bool, str]:
        """写状态。**失败必须返回 False** ——
        界面上「我关了它」但实际还在跑，比报错更糟。"""
        try:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = STATE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._state, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            tmp.replace(STATE_FILE)
        except OSError as exc:
            log.error("插件状态写盘失败：%s", exc, exc_info=True)
            return False, f"写盘失败：{type(exc).__name__}: {exc}"
        return True, ""

    # ------------------------------------------------------------ 装载

    def reload(self) -> None:
        """重新扫描三个来源。

        >> 任何一个来源坏了都不能拖垮整个列表<<
        技能目录损坏、MCP 配置写错、模式枚举改了 ——
        任何一项都不该让「插件」页面整页空白。
        所以每项单独 try，坏的那项记成一条 ``issues``。
        """
        self._items.clear()
        self._state = self._read_state()

        for p in builtin_plugins():
            self._apply_state(p)
            self._items[p.id] = p

        self._load_skills()
        self._load_mcp()

        # >> 按来源数，不按 builtin 数<<
        # 原来技能那栏写的是 `and not p.builtin`，结果永远是 0 ——
        # 因为19 个内置技能全标着 `builtin: true`。
        # 症状是「日志说技能 0 个」，而实际挂载了 19 个。
        #
        # **「builtin」说明不了来源**：它只表示「随项目发货」。
        # 想数「有多少技能」，只能看 id 前缀 / ref 是否指向技能 id。
        # 这也印证了之前那个判断：builtin 和「可否卸载」必须分成两个字段。
        log.info("插件清单：%d 个（内置能力 %d · 技能 %d · MCP %d）",
                 len(self._items),
                 sum(1 for p in self._items.values()
                     if p.id.startswith("builtin.")),
                 sum(1 for p in self._items.values()
                     if p.id.startswith("skill.")),
                 sum(1 for p in self._items.values()
                     if p.kind is PluginKind.MCP))

    def _apply_state(self, p: Plugin) -> None:
        """套用用户状态。

        **没记录过的用 ``default_on``**，不是一律 True ——
        第三方插件默认关，来源未知的东西不该自动拿执行权。
        """
        p.on = self._state.get(p.id, p.default_on)

    def _load_skills(self) -> None:
        try:
            from .skills import get_skills

            store = get_skills(reload=True)
        except Exception as exc:  # noqa: BLE001
            log.warning("技能插件扫描失败：%s", exc, exc_info=True)
            return
        # >> 硬拦和提醒必须分开取<<
        # `Skill.issues` 里装的是 `audit_code()` 的结果（硬拦）。
        # 提醒在模块级的 `warn_code()` 里，而 19 个技能里 18 个都有
        # 「导入了 os / sys」这种提醒。混在一起的结果是**全标红** ——
        # 一个永远亮着的警示等于没有警示。
        #
        # 注意别用 `store.audit_source()`：那是**安装**用的
        # （收路径或 URL，不落盘），列表里要用模块级的 `warn_code`。
        from .skills import warn_code

        for s in store.list():
            warns: list[str] = []
            if s.has_code and s.path:
                try:
                    warns = warn_code((s.path / "skill.py").read_text(encoding="utf-8"))
                except Exception as exc:  # noqa: BLE001
                    log.debug("技能 %s 的提醒没算出来：%s", s.id, exc)
                    warns = []
            p = Plugin(
                id=f"skill.{s.id}",
                name=s.title or s.id,
                kind=PluginKind.CODE if s.has_code else PluginKind.PROMPT,
                description=s.description,
                version=s.version,
                author=s.author or "built-in",
                triggers=list(s.triggers),
                # 技能不自带权限声明 —— 它的动作都要过安全闸门，
                # 这里给的是「它大概会碰什么」，供安装前判断。
                permissions=["fs.read"] + (["fs.write"] if s.has_code else []),
                builtin=bool(s.builtin),
                # >> 内置技能可以关<<
                # 「内置」只说明随项目发货，不说明「不可卸载」。
                # 项目里 19 个技能全写了 builtin: true，
                # 拿它当「不可卸载」用的话，用户一个技能都关不掉。
                # 技能是可选能力，关掉不影响主流程 —— 所以可以关。
                user_disableable=True,
                # >> 技能默认开 <<
                # 装进来就是要用的；默认关会让「装了却不能用」重演。
                # 安全边界在安装前审计，不在装好后悄悄不执行。
                default_on=True,
                path=s.path,
                ref=s.id,
                issues=list(s.issues),
                warnings=list(warns),
            )
            self._apply_state(p)
            self._items[p.id] = p

    def _load_mcp(self) -> None:
        try:
            from .mcp import get_manager

            mgr = get_manager()
            # `configured()` 是「全部，含关闭的」——
            # 面板要显示清单，所以用这个，不是 `active()`。
            servers = mgr.configured()
        except Exception as exc:  # noqa: BLE001
            log.warning("MCP 插件扫描失败：%s", exc, exc_info=True)
            return
        for cfg in servers:
            p = Plugin(
                id=f"mcp.{cfg.name}",
                name=cfg.name,
                kind=PluginKind.MCP,
                description=getattr(cfg, "description", "") or
                "外部 MCP server，工具在运行时连过来。",
                version=str(getattr(cfg, "version", "") or "1.0.0"),
                author="external",
                permissions=["net", "shell"],
                # MCP 走自己的配置和启停（它有 enabled 字段），
                # 所以 default_on 跟着那个字段，别造第二套真相。
                default_on=bool(getattr(cfg, "enabled", False)),
                # 可关：MCP 面板本来就能开关，这里只是把同一件事
                # 放进统一清单 —— **不做成第二份状态**。
                user_disableable=True,
                ref=cfg.name,
            )
            # MCP 的开关真相在配置文件里（servers.*.enabled）。
            # 插件状态文件只服务技能；再存一份 mcp.* 就是第二套真相。
            p.on = bool(getattr(cfg, "enabled", False))
            self._items[p.id] = p

    # ------------------------------------------------------------ 读

    def list(self) -> list[Plugin]:
        self._ensure()
        return list(self._items.values())

    def get(self, pid: str) -> Plugin | None:
        self._ensure()
        return self._items.get(pid)

    def enabled(self) -> list[Plugin]:
        """现在开着的。**只读不判断「能不能跑」** ——
        「现在真跑着哪些」去问原来那三套。"""
        return [p for p in self.list() if p.on]

    def count(self) -> int:
        return len(self.list())

    def stats(self) -> dict[str, int]:
        items = self.list()
        return {
            "total": len(items),
            "on": sum(1 for p in items if p.on),
            #>> 三个来源分开数 <<
            # 不能用 `p.builtin`：19 个内置技能全标着它，
            # 混在一起就看不出「能力 / 技能 / MCP」各有多少，
            # 而界面上要按这三个分组显示。
            "abilities": sum(1 for p in items if p.id.startswith("builtin.")),
            "skills": sum(1 for p in items if p.id.startswith("skill.")),
            "mcp": sum(1 for p in items if p.kind is PluginKind.MCP),
            # 保留这个字段（有别的调用点用它判断「是不是自带的」）
            "builtin": sum(1 for p in items if p.builtin),
            "issues": sum(1 for p in items if p.issues),
        }

    # ------------------------------------------------------------ 写

    def set_enabled(self, pid: str, on: bool) -> tuple[bool, str]:
        """开/关一个插件。

        **内置能力不给关。** 不是不信任用户，是它承载的是主流程 ——
        关掉「办公」之后用户发一句「处理这个表」会走到哪里？
        没有明确的降级路径之前，宁可不给这个开关。
        （项目里有过的教训：MCP 那个「关闭」按钮长得不像删除，
        点完就再也开不回来。见 ``wda/mcp.py`` 的 ``configured``/``active``。）

        **内置技能可以关。** 「内置」只说明随项目发货 ——
        项目里 19 个技能都标着 builtin:true，拿它当「不可关」的话
        用户一个都关不掉。之前真发生过这个。

        第三方插件可以关。关了之后到底谁来执行 ——
        **这里不代劳**，调用方要自己去问那三套里对应的那一套。
        """
        self._ensure()
        p = self._items.get(pid)
        if p is None:
            return False, f"没有这个插件：{pid}"
        if not p.user_disableable and not on:
            return False, (f"「{p.name}」是内置能力，关掉之后主流程就没有落点了。"
                           f"要换模型请去设置，插件这边不用关它。")
        if p.kind is PluginKind.MCP:
            # MCP 的开关要写 YAML 并异步重建管理器；这个同步接口做不到。
            # 与其写一份没人读的状态，不如明确指到真正能生效的入口。
            return False, "MCP 插件请到「MCP 工具」页开关，那里会立即重建连接。"
        old = p.on
        p.on = bool(on)
        self._state[pid] = p.on
        ok, err = self._write_state()
        if not ok:
            # 写不进去就把内存里的改回去 —— 不能出现「界面关了但没存住」
            p.on = old
            return False, f"{err}\n\n刚才的改动没存上，已经恢复原状。"
        return True, ""

    def _ensure(self) -> None:
        if not self._loaded:
            self.reload()
            self._loaded = True

    def force_reload(self) -> None:
        self._loaded = False
        self.reload()
        self._loaded = True


_STORE: PluginStore | None = None


def get_plugins(reload: bool = False) -> PluginStore:
    global _STORE
    if _STORE is None:
        _STORE = PluginStore()
    elif reload:
        _STORE.force_reload()
    return _STORE


def plugins_prompt() -> str:
    """给模型看的插件清单。

    >> 只列开着的，且每条一句说明<<
    理由和 ``tools_prompt()`` 那次教训一样：
    「有对应能力就直接调，不要说自己做不到」——
    能力不告诉模型，它会合理推断它不存在。
    """
    try:
        items = get_plugins().enabled()
    except Exception as exc:  # noqa: BLE001
        log.warning("插件清单渲染失败：%s", exc)
        return ""
    if not items:
        return ""
    lines = ["## 当前装着的插件",
             "",
             "以下能力已经可用。**有对应的就直接用，不要说自己做不到。**",""]
    for p in items:
        desc = (p.description or "").strip().splitlines()
        first = desc[0] if desc else ""
        lines.append(f"- **{p.name}**（{p.kind.label}）"
                     + (f" —— {first}" if first else ""))
    lines += ["",
              "不确定某个能力属于哪个插件时，看上面的名字和说明判断；",
              "仍然拿不准就问用户，不要猜着说做不到。"]
    return "\n".join(lines)


__all__ = ["PluginStore", "get_plugins", "plugins_prompt", "plugin_enabled"]
