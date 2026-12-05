"""扫描「存在但用户/模型用不上」的能力。

用户原话（2026-10-15）：「肯定有数百种这种 bug，只是你没发现。」

他是对的。我修了 `make_dir` 就以为完事了，
但那只是**我能想到的那一个**。真正该做的是把
「能力存在」到「用户真的能用上」这条链路**全扫一遍**。

要查的断点，按用户实际会碰到的顺序：

    动作在表里 → AI 够得到 → 提示词里看得见 → 真能执行
              → 风险登记了 → 范围检查对

**任何一环断了，用户看到的就是「做不到」**，
而代码里那能力明明存在。这是本项目最贵的一类 bug：
不报错、不崩、单测全绿，只有用户真去用才会撞上。

## >> 判断「够不够得到」只用真实调用追踪 <<
第一版我用**源码文本匹配**（找 `D.xxx(`），
结果把 `list_dir`、`screenshot`、`make_dir` 全报成「模型够不到」——
而这三个我几分钟前刚实测通过。
`inspect.getsource` 拿到的片段因为缩进/`elif` 分支边界而截断，
正则跨到了别的分支。**文本匹配测不出调用关系。**
改成给 `desktop_ops` 的函数打桩，真调一遍看有没有被触达。

这个脚本只做**探测和报告**，不改任何东西——
定位和修复要分开，否则改一处就看不出还有几处。
"""
import asyncio
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# 中文 Windows 的控制台默认 GBK，直接 print“✓”会 UnicodeEncodeError。
# 这个脚本以前只在 UTF-8 终端里跑过，症状是「扫描器自己先崩」。
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass

PROBLEMS: list[tuple[str, str, str]] = []   # (类别, 对象, 说明)


def bad(cat, obj, why):
    PROBLEMS.append((cat, obj, why))
    print(f"    ★ {obj:24} {why}")


def ok(cat, obj):
    print(f"    ✓ {obj}")


def section(t):
    print("\n" + "=" * 68)
    print(t)
    print("=" * 68)


async def trace_reachable() -> set[str]:
    """真调一遍每个工具，记录它实际触达了哪个 desktop_ops 函数。

    做法：把 `desktop_ops` 的每个动作函数换成**打桩**，
    调工具时它被谁调用就把名字记下来。
    不看源码、不猜—— 只看运行时。
    """
    from wda.modes.system import desktop_ops as D
    from wda.toolkit import _GUI_TO_ACTION, _LOCAL_SPECS, _exec_local

    hit: set[str] = set()
    originals: dict[str, object] = {}

    def stub_factory(name: str):
        def _stub(*a, **k):
            hit.add(name)
            # 返回一个成功的 OpResult，工具循环才算走完
            return D.OpResult(True, f"[探针] {name} 被调用")

        return _stub

    for act, (fn, _desc) in D.ACTIONS.items():
        originals[fn.__name__] = fn

    # 换掉
    import wda.modes.system.desktop_ops as mod

    for act, (fn, _desc) in list(D.ACTIONS.items()):
        setattr(mod, fn.__name__, stub_factory(fn.__name__))

    # gui_ops 那组也要换（工具走的是 gui_ops 的函数）
    gui_hits: set[str] = set()
    try:
        from wda.modes.system import gui_ops

        gui_orig = {}
        for gname in _GUI_TO_ACTION.values():
            f = getattr(gui_ops, gname, None)
            if f is None:
                continue
            gui_orig[gname] = f

            def mk(gname=gname):
                def _s(*a, **k):
                    gui_hits.add(gname)
                    return type("R", (), {"ok": True, "text": f"[探针] {gname}"})()
                return _s

            setattr(gui_ops, gname, mk())
    except Exception as exc:  # noqa: BLE001
        print(f"  （gui_ops 打桩跳过：{exc}）")

    try:
        for name, _, _, _ in _LOCAL_SPECS:
            args = _SAMPLE_ARGS.get(name, {})
            try:
                await _exec_local(name, dict(args))
            except Exception:  # noqa: BLE001
                pass
    finally:
        # 还原
        for act, (fn, _desc) in D.ACTIONS.items():
            setattr(mod, fn.__name__, fn)
        try:
            for gname, f in gui_orig.items():
                setattr(gui_ops, gname, f)
        except Exception:  # noqa: BLE001
            pass

    return hit | gui_hits


#: 每个工具的最小可用参数。空参数也能调，只是会失败——
#: 关键是它**有没有被调用到**，不是调用成功。
_SAMPLE_ARGS: dict[str, dict] = {}


async def main() -> int:
    from wda.modes.system import desktop_ops as D
    from wda.security import ACTION_RISK_TAGS

    # ---------------------------------------------------------------
    section("1. 动作有实现，但模型没有任何路径能调到（真调用追踪）")
    reach = await trace_reachable()
    all_fn = {fn.__name__: act for act, (fn, _d) in D.ACTIONS.items()}
    unreachable = sorted(set(all_fn) - reach)
    print(f"动作表 {len(all_fn)} 个 · 模型能调到 {len(reach & set(all_fn))} 个\n")
    for fn in unreachable:
        act = all_fn[fn]
        # cmd.run 是故意不给模型的：它该走命令闸门
        if act == "cmd.run":
            print(f"    ○ {act:22} 故意不给模型（该走命令闸门）")
            continue
        bad("模型够不到", act, f"实现是 {fn}()，但没有工具走到它")
    if not unreachable:
        ok("全部动作", "模型都够得到")

    # ---------------------------------------------------------------
    section("2. 有副作用但没登记风险 → 绕过二次确认（静默失效）")
    print("这个缺陷真实发生过：`cmd.run` 没登记，确认框不弹，无声无息。\n")
    readonly = {"fs.list", "fs.read", "fs.find", "recycle.list", "screenshot",
                "sys.info", "proc.list", "gui.windows", "gui.controls"}
    n = 0
    # >> 先快照函数映射，别在打桩之后才查<<
    # `all_fn` 是 {函数名: 动作名}。
    # 打桩阶段把 `desktop_ops.xxx` 换成了探针函数，
    # 于是 `all_fn.values()` 里出现 `'?'` 之类，
    # 反查 `all_fn[act]` 直接 KeyError。
    # 这类「改了要查的东西再回头查」的坑很常见 ——
    # **要查的数据先取出来，别边改边查**。
    for fn_name, act in sorted(all_fn.items()):
        if act in readonly:
            continue
        if act not in ACTION_RISK_TAGS:
            bad("没登记风险", act, f"{fn_name}() 有副作用但不在 ACTION_RISK_TAGS")
            n += 1
    if not n:
        ok("所有副作用动作", "都登记了风险")

    # ---------------------------------------------------------------
    section("3. 提示词里看不见 = 等于不存在")
    from wda.toolkit import build_toolbox, tools_prompt

    box = await build_toolbox()
    tp = tools_prompt(box)
    names = [(s.get("function", s) or {}).get("name") for s in box.local]
    inv = [t for t in names if t and t not in tp]
    print(f"提示词 {len(tp)} 字符 · 本地工具 {len(names)} 个")
    for t in inv:
        bad("提示词里没有", t, "模型看不见这个能力")
    if not inv:
        ok("所有工具", "都出现在提示词里")

    # ---------------------------------------------------------------
    section("4. 工具没有实现 → 调了必失败")
    body = (ROOT / "wda" / "toolkit.py").read_text(encoding="utf-8")
    from wda.toolkit import (_delegation_tools, _forum_tools, _GUI_TO_ACTION,
                             _plugin_tool_index)

    # >> 走「表」的那三条路不能用正则判<<
    # 委派 / 聊天室 / 工具域插件这三批工具**不在 toolkit 里写 if 分支**，
    # 派发时查的是各自的表。用文本匹配判它们，等于一补完派发
    # 就凭空冒出一串假缺陷（2026-11-22 补 forum.* 和插件工具时正是这样）。
    # 「在表里」只证明它**能走到执行**，走得到之后是不是真干活，
    # 由第 7 节按运行时报。
    via_table = _delegation_tools() | _forum_tools() | set(_plugin_tool_index())
    missing = []
    for t in names:
        if not t:
            continue
        if t in via_table:
            continue
        # >> `if` 也算<<
        # 只找 `elif name == "x"` 会把**第一个分支**漏掉。
        # 而第一个分支恰恰是代码里最早写的那些（screenshot 就在最前面），
        # 于是报「screenshot 没有实现」—— 而它明明是项目里最常用的工具。
        # **误报比漏报更费时间**：会去查一个根本不存在的缺陷。
        if re.search(rf'(if|elif) name == "{re.escape(t)}"', body):
            continue
        if t in _GUI_TO_ACTION:
            continue
        missing.append(t)
    for t in missing:
        bad("没有实现", t, "工具箱里注册了但 _exec_local 里没有分支")
    if not missing:
        ok("所有工具", "都有实现")
    print(f"（其中 {len(via_table)} 个走表派发：委派 / 聊天室 / 工具域插件）")

    # ---------------------------------------------------------------
    section("5. 别名/参数归一化漏了 → 模型传别的名字就失败")
    print("同一个诉求模型可能有几种说法，参数名也一样。")
    print("漏了不会报错，只会说「没这个参数」—— 像功能坏了。\n")
    from wda.modes.system.desktop_ops import _PARAM_ALIASES

    n = 0
    for act in sorted(all_fn.values()):
        if act not in _PARAM_ALIASES:
            # gui 那组走 toolkit 的 _GUI_PARAM_MAP，不是这里
            if not act.startswith("gui."):
                bad("没有参数别名", act, "模型换个说法就调不动")
                n += 1
    if not n:
        ok("所有动作", "都有参数别名")

    # ---------------------------------------------------------------
    section("6. 「帮助」清单里的动作有没有说明 → 用户打开帮助看到什么")
    #
    # >> 这一节是补上的，因为反证逼出了它的缺失 <<
    # 我把 catalog 的键名改回函数名（还原那个真缺陷），
    # 前面 5 项**全部照样通过** —— 因为整个扫描器**没有这一节**。
    #
    # 也就是说：**我修的每个缺陷，扫描器都不一定覆盖到**。
    # 一个只查「模型够不够得到」的扫描器，会漏掉
    # 「用户打开帮助看到的是英文动作名」这种完全不同方向的缺陷。
    #
    # 这就是「同类缺陷往往成群出现」的原因 ——
    # 它们分布在**不同的链路上**，共用一个扫描器必然漏。
    # 所以每一节都必须能独立证伪。
    from wda.catalog import _SYS_DESC as _CAT_DESC
    from wda.catalog import _SYS_RISKY as _CAT_RISKY
    from wda.catalog import build as _build_catalog

    # >> 键名不一致本身就是隐患，即使有兜底 <<
    # 我在 catalog 里加了「查不到就用 ACTIONS 自带说明」的兜底，
    # 用户看得到的**结果**是对的（0 个无说明）。
    # 但 `_SYS_DESC` 和 `_SYS_RISKY` 里的键如果还是旧的名字，
    # 精确的「怎么说」和「哪几个高危」就**悄悄丢了** ——
    # 比如 `fs.delete` 查不到 → `say` 变空字符串 → 用户看不到示例说法。
    #
    # 兜底让人**看不见**问题，不等于问题不存在。
    # 所以这里查的是**键名集合**，不看渲染结果。
    orphan_desc = sorted(set(_CAT_DESC) - set(D.ACTIONS))
    orphan_risky = sorted(_CAT_RISKY - set(D.ACTIONS))
    if orphan_desc:
        bad("catalog 键名对不上", "、".join(orphan_desc[:4]),
            "这些说明绑在旧的动作名上，永远查不到")
    else:
        ok("catalog 键名", "与动作表逐字一致")
    if orphan_risky:
        bad("高危名单对不上", "、".join(orphan_risky[:4]),
            "绑在旧动作名上，这些永远不会被标高危")

    # 查不到示例说法（`say`）也要算问题 —— 用户靠它知道怎么开口
    no_say = []
    for g in _build_catalog():
        if getattr(g, "key", "") != "system":
            continue
        for it in g.items:
            if it.desc != it.name and not it.say:
                no_say.append(it.name)
    if no_say:
        bad("没有示例说法", "、".join(no_say[:4]),
            "用户不知道该怎么开口要求")
    else:
        ok("每个动作", "都有示例说法")

    cat_bad = []
    cat_risky = 0
    for g in _build_catalog():
        if getattr(g, "key", "") != "system":
            continue
        for it in g.items:
            if it.desc == it.name:          # 没说明 → 显示的是英文动作名
                cat_bad.append(it.name)
            if getattr(it, "risky", False):
                cat_risky += 1
    total_sys = sum(len(g.items) for g in _build_catalog()
                    if getattr(g, "key", "") == "system")
    print(f"系统动作 {total_sys} 个 · 无中文说明 {len(cat_bad)} 个 · "
          f"标了高危 {cat_risky} 个")
    for n in cat_bad:
        bad("帮助里无说明", n, "用户在「帮助」里看到的是英文动作名")
    if not cat_bad:
        ok("帮助清单", "每个动作都有中文说明")
    if cat_risky == 0:
        bad("高危标记", "全部动作", "一个都没标高危 —— risky 判断用错了键名")

    # ---------------------------------------------------------------
    section("7. 工具域报名 vs 真能执行（「只是空壳」那一类）")
    #
    # >> 这一节是 2026-11-22 加的，因为用户那句话就是它<<
    # 「插件市场什么的都是有的，但是就是都用不了。」
    # 判据**只看运行时**：拿真实插件实例的 ``tools()`` 报的名，
    # 和派发层 ``_plugin_tool_index()`` 认的名，两个集合的差集就是空壳。
    # 不看源码、不数注释里写了几个 —— 那和第 1 节的教训是同一条。
    import wda.kernel as K
    from wda.plugins.image import ChartPlugin, ImagePlugin
    from wda.plugins.mailbox import MailPlugin
    from wda.plugins.tools import (FileToolPlugin, MemoryToolPlugin,
                                   OfficeToolPlugin, ScreenToolPlugin,
                                   ShellToolPlugin)
    from wda.toolkit import _plugin_tool_index

    domains = [FileToolPlugin(), ShellToolPlugin(), OfficeToolPlugin(),
               MemoryToolPlugin(), ScreenToolPlugin(),
               ImagePlugin(), ChartPlugin(), MailPlugin()]
    real_get = K.get_kernel

    class _Stub:
        def all(self, slot):
            return domains if slot == "tool" else []

        def get(self, slot):
            return None

    K.get_kernel = lambda: _Stub()
    try:
        idx = set(_plugin_tool_index())
        reported = 0
        for d in domains:
            try:
                ts = [str(t.get("name") or "") for t in (d.tools() or [])]
            except Exception as exc:  # noqa: BLE001
                bad("清单读不出来", d.name, f"tools() 抛了 {type(exc).__name__}")
                continue
            ts = [t for t in ts if t]
            reported += len(ts)
            if not ts:
                continue
            dead = [t for t in ts if t not in idx]
            if not dead:
                ok(d.name, f"{len(ts)} 个工具都能走到执行")
            elif len(dead) == len(ts):
                bad("整域没有执行路径", d.name,
                    f"报了 {len(ts)} 个（{('、'.join(ts))[:70]}），"
                    f"派发索引里一个都没有 —— 模型清单已自动去掉，"
                    f"但这个域的功能是死的，界面上别看得到")
            else:
                for t in dead:
                    bad("报名没实现", t, f"{d.name} 域报了它，派发索引里没有")
        print(f"工具域共报名 {reported} 个 · 派发层认 {len(idx)} 个")
    finally:
        K.get_kernel = real_get

    # ---------------------------------------------------------------
    section("汇总")
    if not PROBLEMS:
        print("没有发现问题。")
    else:
        by_cat: dict[str, list] = {}
        for c, o, w in PROBLEMS:
            by_cat.setdefault(c, []).append((o, w))
        print(f"共 {len(PROBLEMS)} 个问题，{len(by_cat)} 类：\n")
        for c, items in by_cat.items():
            print(f"  【{c}】{len(items)} 个")
            for o, w in items:
                print(f"      · {o} — {w}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))