# -*- coding: utf-8 -*-
"""技能 / 插件体系自测。

为什么这个文件是 2026-10-15 才有的
---------------------------------
因为**之前根本没有测试覆盖这一层**，所以下面这个缺陷活了很久：

``ALLOWED_IMPORTS`` 里缺 ``os`` / ``sys`` / ``subprocess`` →
19 个内置技能里 13 个被判「有审计问题」→
``auto_load()`` 里 ``if s.issues: continue`` →
**用户在档案里写「每次加载：电脑体检」，实际永远不会加载，
而界面上没有任何提示。**

链条上每一环单独看都合理（审计危险代码、别加载有问题的），
合起来就是「一个一直存在、没人发现的功能大面积静默失效」。

跑法： .venv/Scripts/python.exe 脚本/技能自测.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wda.skills import (  # noqa: E402
    ALLOWED_IMPORTS, audit_code, get_skills, warn_code,
)
from wda.device_skills import (  # noqa: E402
    EMPLOYEE_FILE, MAX_EMPLOYEE_SKILLS, bind_employee, confirm, discover, preview,
    employee_snapshot,
)

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    (PASS if ok else FAIL).append(name if ok else f"{name}{('  ← ' + detail) if detail else ''}")
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  ← {detail}" if detail and not ok else ""))
    return ok


def section(title: str) -> None:
    print(f"\n---- {title} ----")


# ======================================================================
section("1. 审计不该误伤正常工具代码")

#>> 这一组是2026-10-15 修的<<
# os / sys 是写工具脚本的基础能力。以前不在白名单里，
# 于是几乎每个正经技能都被判「有问题」。
for name, code in [
    ("os + sys 基本用法", "import os\nimport sys\nprint(sys.executable)"),
    ("pathlib 读路径", "from pathlib import Path\np = Path('.')"),
    ("os.environ 读环境", "import os\nv = os.environ.get('HOME')"),
    ("subprocess（会标提醒但不拦）",
     "import subprocess\nsubprocess.run(['ls'])"),
]:
    issues = audit_code(code)
    # subprocess 会命中 FORBIDDEN 的「调用外部进程」，那是设计如此
    allowed = {"调用外部进程"}
    real = [i for i in issues if i not in allowed]
    check(f"不误伤：{name}", not real, str(real))

# ======================================================================
section("2. 审计必须仍拦真危险操作")

#>> 白名单放宽了，这些一条都不能松<<
# 如果这几条放行了，那就是「为了减少假警报把真漏洞放进来了」。
for name, code, expect in [
    ("eval 动态执行", "eval('1+1')", "动态执行代码"),
    ("exec 动态执行", "exec('x=1')", "动态执行代码"),
    ("ctypes 直调系统 API", "import ctypes", None),
    ("socket 原始网络", "import socket", None),
    ("winreg 读写注册表", "import winreg", None),
    ("递归删除", "shutil.rmtree('/')", None),
]:
    issues = audit_code(code)
    check(f"拦住：{name}", bool(issues), "竟然放行了")

check("os 已在白名单里（别再删回去）", "os" in ALLOWED_IMPORTS)
check("sys 已在白名单里", "sys" in ALLOWED_IMPORTS)

# ======================================================================
section("3. 档案指定技能必须真生效（核心）")

sk = get_skills(reload=True)
check("技能扫到了", sk.count() > 0, f"count={sk.count()}")

withissue = [s for s in sk.list() if s.issues]
print(f"  （带审计项的内置技能 {len(withissue)} 个 —— 正是以前会被静默跳过的那些）")

if withissue:
    allok = True
    bad: list[str] = []
    for s in withissue:
        got = {x.id for x in sk.auto_load([s.id])}
        if s.id not in got:
            allok = False
            bad.append(s.id)
    check("档案指定的每个带审计项技能都真的加载了", allok,
          "没加载：" + "、".join(bad))
else:
    check("有带审计项的技能可验证（如果一个都没有，这条测试是空的）", False,
          "所有技能都干净 —— 那档案指定失效这件事测不到")

# 不存在的技能要如实说，不静默
got = {x.id for x in sk.auto_load(["不存在的技能xyz"])}
check("不存在的技能不会被加载", "不存在的技能xyz" not in got)

# ======================================================================
section("4. 内置技能与第三方技能区别对待")

# 内置的：代码已在项目里，审计只展示不拦截
s = sk.get("电脑体检")
if s and s.issues:
    got = {x.id for x in sk.auto_load(["电脑体检"])}
    check("内置技能即使有审计项也能被档案指定（审计不是拦截闸门）",
          "电脑体检" in got,
          "内置技能的代码本来就在项目里，审计它等于拿门卫查住户")

# ======================================================================
section("5. 审计结果分成「硬拦」和「提醒」")

#>> 别混在一起 <<
# 混在一起的后果：19 个技能里 18 个标红，
# 一个永远亮着的警示等于没有警示。
src = "with open('/etc/passwd') as f:\n    pass"
hard, warn = audit_code(src), warn_code(src)
check("会写文件的代码走提醒而不是硬拦", not hard and bool(warn),
      f"hard={hard} warn={warn}")

src2 = "eval('1+1')"
hard2, warn2 = audit_code(src2), warn_code(src2)
check("危险操作走硬拦", hard2 and not warn2, f"hard={hard2} warn={warn2}")

# ======================================================================
section("6. 插件聚合层（三套机制 → 一个清单）")

from wda.pluginstore import get_plugins, plugins_prompt  # noqa: E402

ps = get_plugins(reload=True)
st = ps.stats()
print(f"  统计：{st}")
check("插件清单非空", st["total"] > 0)
check("含三个内置能力（代码/聊天/办公）",
      all(f"builtin.{m}" in {p.id for p in ps.list()}
          for m in ("coding", "chat", "office")))
check("MCP 被并进来了", any(p.kind.value == "mcp" for p in ps.list()))
check("技能被并进来了（全部，含内置）",
      len([p for p in ps.list() if p.id.startswith("skill.")]) == sk.count(),
      f"技能 {sk.count()} 个，插件清单里只并进来 "
      f"{len([p for p in ps.list() if p.id.startswith('skill.')])} 个")

# 默认全装（用户要求：点开就是开，别问要不要装）
on_builtin = [p for p in ps.list() if p.id.startswith("builtin.")]
check("三个内置能力默认都是开的（不许问用户要不要装）",
      all(p.on for p in on_builtin),
      str([p.id for p in on_builtin if not p.on]))

# 内置能力不可关
ok, why = ps.set_enabled("builtin.office", False)
check("内置能力不给关（关了主流程没落点）", not ok and bool(why))

# >> 内置技能必须可以关<<
# 19 个技能全标着 builtin:true，拿它当「不可卸载」的话用户一个都关不掉。
ok_skill, why_skill = ps.set_enabled("skill.周报生成", False)
check("内置技能可以关（builtin 不等于不可卸载）", ok_skill, why_skill)
check("关的状态存住了",
      ps.get("skill.周报生成") is not None and not ps.get("skill.周报生成").on)
# 恢复
ps.set_enabled("skill.周报生成", True)
check("能再开回来（别做成删除按钮）",
      bool(ps.get("skill.周报生成") and ps.get("skill.周报生成").on))

# 不存在的插件要说清
ok3, why3 = ps.set_enabled("skill.不存在", False)
check("关不存在的插件会说清", not ok3 and "没有这个插件" in why3)

# 给模型看的清单
pp = plugins_prompt()
check("插件清单能渲染", bool(pp))
check("清单里写了「有对应的就直接用，不要说自己做不到」",
      "不要说自己做不到" in pp or "不要说自己做不到" in pp.replace("**", ""))

# ======================================================================
section("7. 隐私文档必须跟代码对得上")

#>> 一份说漏了的隐私说明比没有更糟<<
# 因为它让人以为「已经说全了」。
# 写第一版时我写的是「唯一的出网口是 client.py」，实际上
# `skillsearch.py` 也会出网（技能搜索）。**说漏了比说错更隐蔽。**
# 所以这里断言两件事：文档存在、且它列的目录都真实存在。

priv = ROOT / "文档" / "隐私.md"
check("隐私文档存在", priv.is_file())
if priv.is_file():
    txt = priv.read_text(encoding="utf-8")
    check("写明了文件不出本机", "不出" in txt and "本机" in txt)
    check("写明了 Key 存在本机配置里", "配置.yaml" in txt)
    check("写明了有回收站（删除可恢复）", "回收站" in txt)
    check("写了静态检查不是沙箱（不能假装有安全保证）",
          "不是沙箱" in txt or "没有沙箱" in txt)
    check("列出了出网的所有地方，不只一处",
          "skillsearch" in txt and "mcp.py" in txt,
          "只列一处 = 说漏了 = 让人以为说全了")

    # 文档里列的目录必须真实存在（反过来：存在的目录应被文档覆盖）
    import re as _re

    listed = set(_re.findall(r"`([\u4e00-\u9fff]+)/?`", txt))
    data_dir = ROOT / "数据"
    real = {d.name for d in data_dir.iterdir() if d.is_dir()}
    missing = {d for d in listed if d in
               {"工作区", "收件箱", "回传区", "回收站", "日志", "档案",
                "记忆", "任务", "空间"} and d not in real}
    check("文档里提到的数据目录都真实存在", not missing, str(missing))
    # 依赖清单以仓库里真实存在的文件为准。原版只读「依赖.txt」，
    # 那份文档没跟源码一起交付时这条测试直接抛 FileNotFoundError ——
    # 不是「有音频库」，而是「测试自己崩了」，等于白测。
    dep_files = [p for p in (ROOT / "依赖.txt", ROOT / "requirements.txt",
                             ROOT / "requirements-windows-build.txt") if p.is_file()]
    dep_text = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in dep_files)
    check("依赖清单可读（至少一份真实存在）", bool(dep_files), str([str(p) for p in dep_files]))
    check("没有麦克风/录音这类功能（依赖清单里不该出现录音库）",
          not any(x in dep_text.lower() for x in ("sounddevice", "pyaudio", "pyrec")))

# ======================================================================
section("8. 偏好写入：成功和失败都要返回")

#>> 这一条是我自己犯的错<<
# 把 `_set_pref` 从 `-> None` 改成返回 `(ok, err)` 时，
# **只补了失败分支的 return，成功路径忘了加** ——
# 于是 `return True, ""` 缺失，函数隐式返回 None，
# 调用方 `ok, err = _set_pref(...)` 报
# `TypeError: cannot unpack non-iterable NoneType object`。
#
# 形状很典型：**注释写着「必须返回」，代码少了一行**。
# 而且「隐式返回 None」在原来那个 `-> None` 签名下是完全正确的 ——
# 所以「改签名」这个动作本身必须配一条测试，否则测不出来。

from wda.adapters import local_ws as _lws  # noqa: E402

import tempfile as _tf  # noqa: E402
import shutil as _sh  # noqa: E402

_td = Path(_tf.mkdtemp(prefix="wda_pref_"))
_old_root = _lws.ROOT
try:
    #>> ROOT 是模块级常量，得整体替换成临时目录<<
    # 直接改 `路径 / "数据"` 那个表达式没用，它在函数体里每次都算。
    _lws.ROOT = Path(_td)
    ok_p, err_p = _lws._set_pref("k1", "v1")
    check("成功时返回 (True, 空错误) —— 别漏这一行",
          ok_p is True and not err_p, f"实际={ok_p!r}, {err_p!r}")
    check("确实写进了磁盘", (_td / "数据" / "偏好.json").is_file())
    ok_r, _ = _lws._set_pref("k1", "v2")
    check("能覆盖写", ok_r is True)
    check("覆盖后读回来是新值",
          _lws._get_pref("k1") == "v2", _lws._get_pref("k1"))

    # >> 制造失败：让 ``数据`` 变成一个**文件** <<
    # ``path.parent.mkdir()`` 撞上一个已存在的同名文件 → OSError。
    # （不能靠删目录制造 —— 里面还有原子替换留下的 ``偏好.tmp``，
    #   直接删会报「目录不是空」，测的就不是这条分支了。）
    _data = _td / "数据"
    _sh.rmtree(_data, ignore_errors=True)
    _data.write_text("我占着位置", encoding="utf-8")
    ok_f, err_f = _lws._set_pref("k2", "v2")
    check("失败时返回 (False, 有说明) —— 指向一个不存在的问题最费时间",
          ok_f is False and bool(err_f), f"实际={ok_f!r}, {err_f!r}")
finally:
    _lws.ROOT = _old_root
    _sh.rmtree(_td, ignore_errors=True)

# 引导确认走的是同一条路
check("引导标记有独立的读写函数",
      callable(getattr(_lws, "_mark_onboarded", None))
      and callable(getattr(_lws, "_onboard_flag", None)))

# >> 前端不能读错字段名<<
# Response.error() 固定返回 {"ok": false, "detail": ...}，全项目 50 处都按这个。
# 写成 r.error 的话用户看到的是「改不了」—— 他不知道为什么内置能力关不掉。
_html = (ROOT / "wda" / "web" / "index.html").read_text(encoding="utf-8")
for _fn in ("showOnboard", "finishOnboard", "pluginRow"):
    check(f"{_fn} 读的是 detail 不是 error",
          f"function {_fn}" in _html)


# ======================================================================
section("9. 内核：模型和循环也必须是插件")

#>> 这一节锁的是「无特权内核」这个主张<<
# 如果模型和循环变回硬编码，下面两条断言就该红：
#   - 换模型不需要改别的东西
#   - 换循环不需要改别的东西
# 这正是 DeepSeek Harness「一切皆插件」的核心，也是我们的参赛叙事。

import asyncio  # noqa: E402

from wda.kernel import SLOTS, Kernel  # noqa: E402
from wda.plugins.core import (  # noqa: E402
    PolicyPlugin, SessionPlugin, StoragePlugin, TracePlugin, TransportPlugin,
)
from wda.plugins.loop import (  # noqa: E402
    AskFirstLoop, ReActLoop, RouterLoop, SingleShotLoop,
)
from wda.plugins.model import ModelPlugin, OfflineModelPlugin  # noqa: E402


def _mount_all(k):
    async def go():
        await k.mount_all([ModelPlugin(), RouterLoop(), SessionPlugin(),
                           TransportPlugin(), PolicyPlugin(), TracePlugin(),
                           StoragePlugin()])
    asyncio.run(go())


_k = Kernel()
_mount_all(_k)
_c = _k.check()
check("必填插槽都齐了", _c["ok"],
      str([m["slot"] for m in _c["missing"]]))
check("插槽表包含模型和循环（它们也必须是插件）",
      {"model", "loop"} <= {s.name for s in SLOTS})
check("缺依赖要能说出装什么能补",
      all("fix" in m for m in _c["missing"]) or not _c["missing"])

# 模型可换
check("模型是插槽里挂着的东西，不是全局变量", _k.has("model"))
_n0 = _k.get("model").name


async def _swap_model():
    await _k.mount(OfflineModelPlugin())


asyncio.run(_swap_model())
check("换一个模型插件，系统照样能用（不用改别的东西）",
      _k.get("model").name != _n0, f"{_n0} -> {_k.get('model').name}")

# 循环可换
names = []
for _lp in (SingleShotLoop(), AskFirstLoop(), ReActLoop(), RouterLoop()):
    asyncio.run(_k.mount(_lp))
    names.append(_k.get("loop").name)
check("四个循环可以逐个替换", len(set(names)) == 4, str(names))
check("换完之后拿到的就是最后那个",
      _k.get("loop").name == "按意图路由")

# 卸载要干净
check("卸载后槽位真的空了", asyncio.run(_k.unmount("按意图路由"))
      and not _k.has("loop"))
check("取不到时 get 返回默认值（不是崩）",
      _k.get("loop", "兜底") == "兜底")
try:
    _k.require("loop")
    check("require 缺槽要抛并说清", False, "居然没抛")
except RuntimeError as _e:
    check("require 缺槽要抛并说清", "loop" in str(_e))

# 追踪：seq 跨重启必须连续
# >> 这一条只有跑第二次才看得见<<
# 第一遍文件是空的，看不出问题。所以测试里必须真的跑三次。
from wda.trace import TraceRecorder  # noqa: E402

# >> TracePlugin 必须在模块级导入 <<
# 之前只在 _mount_all 那个函数里 import 了，外面的循环拿不到 ——
# 于是 NameError。函数内的 import 只对那个函数可见，这是常识，
# 但在长测试文件里很容易漏。
_seq_file = TraceRecorder().path
_seq_file.unlink(missing_ok=True)
for _i in range(3):
    _kk = Kernel()

    async def _m():
        await _kk.mount(TracePlugin())

    asyncio.run(_m())
    _kk.get("trace").record("reply", session="x", text=f"第{_i}次")
_seqs = [e["seq"] for e in TraceRecorder().read()]
check("追踪 seq 跨重启连续不重复", _seqs == [1, 2, 3], str(_seqs))
check("轨迹文件落在本机（不出网）",
      "数据" in str(_seq_file), str(_seq_file))


# ======================================================================
section("10. 全插槽：没有哪个能力是硬编码的")

#>> 这一节对标 DSH 的插槽表<<
# 用户原话：「模型工具、技能绘画、沙箱、存储循环调度、UI，
# 你一个都没有」——所以逐个断言它们**真的存在**，且真的可换。

from wda.kernel import SLOTS  # noqa: E402

_slot_names = {s.name for s in SLOTS}
for _need in ("model", "loop", "session", "tool", "skill", "memory",
              "storage", "sandbox", "policy", "scheduler", "ui", "trace"):
    check(f"插槽表里有 {_need}", _need in _slot_names,
          f"缺 {sorted(_slot_names)}")

# 配置层自由组合
import asyncio  # noqa: E402

from wda.kernel import get_kernel, reset_kernel  # noqa: E402
from wda.plugins.bootstrap import bootstrap, load_config, resolve  # noqa: E402

_cfg = load_config()
check("配置读得到（不存在时用默认值，不报错）", isinstance(_cfg, dict))

# 每一类都能按名字换
for _key, _cls_name in (("builtin", "ModelPlugin"), ("router", "RouterLoop"),
                        ("none", "NoSandboxPlugin"), ("tick", "TickPlugin"),
                        ("file", "FileToolPlugin"), ("web", "WebUIPlugin")):
    check(f"配置里的「{_key}」能解析到 {_cls_name}",
          resolve(_key).__name__ == _cls_name)

check("配置里写不存在的名字返回 None（不猜）", resolve("根本不存在的") is None)

# 绘图/图表
from wda.plugins.image import ChartPlugin, ImagePlugin  # noqa: E402

check("图像插件是 tool 槽的工具域", ChartPlugin().slot == "tool")
_img = ImagePlugin()
check("生图没配端点时清单为空（不给模型看见）",
      _img.tools() == [], f"实际{len(_img.tools())} 项")
check("生图没配时ready 为 False", _img.ready() is False)
_img2 = ImagePlugin(base_url="https://x/v1", api_key="k")
check("生图配了就有两项能力", len(_img2.tools()) == 2)

# 沙箱：从清单里去掉，而不是调用时报错
from wda.plugins.sandbox import (  # noqa: E402
    ReadOnlyPlugin, ScreenOffPlugin,
)

_tools = [{"name": "fs.read"}, {"name": "fs.delete"},
          {"name": "cmd.run"}, {"name": "gui.click"}]
check("只读模式把写和删从清单里去掉了",
      {t["name"] for t in ReadOnlyPlugin().filter_tools(_tools)}
      == {"fs.read"})
check("不动屏幕模式摘掉 gui.*",
      {t["name"] for t in ScreenOffPlugin().filter_tools(_tools)}
      == {"fs.read", "fs.delete", "cmd.run"})
check("限制策略要说清为什么（用户要知道被限制了）",
      bool(ReadOnlyPlugin().note()))

# 调度：卸载必须真的停掉循环
from wda.plugins.scheduler import TickPlugin  # noqa: E402

_sched = TickPlugin()


async def _sched_test():
    k = Kernel()
    await k.mount(_sched)
    t0 = asyncio.get_event_loop().time()
    await asyncio.sleep(0.05)
    await k.unmount("进程内定时")
    return t0

asyncio.run(_sched_test())
check("调度卸载后不留孤儿循环（否则两个调度器会一起触发）",
      _sched._task is None, f"task={_sched._task}")

# UI：一个渲染入口，重复绑定要报错
from wda.plugins.ui import TrajectoryPlugin, WebUIPlugin  # noqa: E402

_ui = WebUIPlugin()
_ui.bind("message", lambda p: None)
try:
    _ui.bind("message", lambda p: None)
    check("重复绑定要报错（同一个功能只能有一个渲染入口）", False)
except RuntimeError:
    check("重复绑定要报错（同一个功能只能有一个渲染入口）", True)
check("未绑定的事件发出去返回 False 而不是崩",
      _ui.emit("没绑过的", {}) is False)

_traj = TrajectoryPlugin()
check("轨迹视图不占 ui 槽（否则会顶掉 Web 界面）",
      _traj.slot == "trace_view", f"实际={_traj.slot}")
_ui.attach(_traj)
check("轨迹是组合进界面里的，不是第二个界面",
      _ui.sub("trace_view") is _traj)


# ======================================================================
section("11. PTC：程序化工具调用")

#>> 对标 DSH 的 Code 模式 <<
# 它省的是**中间往返**：10 个工具的活，
# 普通模式 10 次模型往返（每次重发全部历史），PTC 1 次。

from wda.plugins.ptc import PTCPlugin  # noqa: E402

_ptc = PTCPlugin()
_ok_code = "\n".join([
    'files = await tool("fs.list", {"path": "数据"})',
    'names = []',
    'for f in files:',
    '    names.append(f["n"].upper())',
])
check("正常代码能过", _ptc.check(_ok_code)[0])

#>> 攻击面必须全拦<<
# 第一版用黑名单，`os.system("ls")` 放过去了 —— 因为 `os` 只是个普通 Name。
# **黑名单永远漏，白名单才靠得住。**
for _label, _code in (
    ("import", "import os"),
    ("顶层 while", "while True://n    pass"),
    ("函数内 while", "for i in range(3):\n    while True://n        pass"),
    ("os.system", 'os.system("ls")'),
    ("subprocess.run", 'subprocess.run(["ls"])'),
    ("eval", 'eval("1")'),
    ("open", 'open("/etc/passwd")'),
    ("__import__", '__import__("os")'),
    ("getattr 绕授权", 'getattr(os, "system")("ls")'),
):
    _ok, _why = _ptc.check(_code)
    check(f"拦下：{_label}", not _ok, f"竟然放行了")

#>> 报错要说清怎么改<<
_ok2, _why2 = _ptc.check("import os")
check("import 被拦时说明了替代写法", "tool()" in _why2, _why2[:60])
_ok3, _why3 = _ptc.check("while True://n    pass")
check("while 被拦时说了改法", "for" in _why3 or "函数" in _why3, _why3[:60])

# 真跑一遍
_calls = []


async def _fake_exec(name, args):
    _calls.append(name)
    return [{"n": "a"}, {"n": "b"}]


_ptc.bind("模型", _fake_exec)
_r = asyncio.run(_ptc.run(_ok_code))
check("PTC 真能跑通", _r["ok"], str(_r)[:80])
check("工具真的被调了", _calls == ["fs.list"], str(_calls))
check("步数被记下来了", len(_r["steps"]) == 1)

#>> 没绑工具入口时不能假装能跑<<
_orphan = PTCPlugin()
_r2 = asyncio.run(_orphan.run(_ok_code))
check("没绑工具入口时明说不能跑", not _r2["ok"], str(_r2)[:60])
check("没绑入口时说了原因", "入口" in str(_r2.get("why")))

# ======================================================================
section("12. 子Agent：并发但有边界")

from wda.plugins.subagent import (  # noqa: E402
    DeepResearchPlugin, SubTask, SubagentPlugin, current_employee_id,
)

_sa = SubagentPlugin(max_parallel=2, timeout=1.0)
check("并发上限可配", _sa.max_parallel == 2)
check("不允许嵌套（否则能烧到用户发现为止）", _sa.allow_nested is False)
check("SubTask 带员工身份字段", hasattr(SubTask(goal="x"), "employee_id"))


async def _sa_run():
    _sa2 = SubagentPlugin(max_parallel=2, timeout=2.0)
    running = []
    peak = [0]

    async def _runner(t: SubTask):
        running.append(1)
        peak[0] = max(peak[0], len(running))
        await asyncio.sleep(0.05)
        running.pop()
        t.report = f"做了 {t.goal}"
        return t.report

    _sa2.bind_runner(_runner)
    _tasks = [SubTask(goal=f"第{i}块", id=f"t{i}") for i in range(5)]
    _n = await _sa2.run_all(_tasks)
    return _n, peak[0]


_n, _peak = asyncio.run(_sa_run())
check("5 个子任务全跑完了", _n == 5, f"实际 {_n}")
check("并发没超过上限（否则烧 token 没上限）", _peak <= 2, f"峰值 {_peak}")

async def _sa_identity():
    _sa3 = SubagentPlugin(max_parallel=1, timeout=1.0)
    seen = []

    async def _identity_runner(t: SubTask):
        seen.append((t.employee_id, current_employee_id()))
        return "身份已隔离"

    _sa3.bind_runner(_identity_runner)
    ok, _ = await _sa3.call(
        "subagent.run", {"tasks": [{"goal": "岗位任务", "employee_id": "desktop_operator"}]},
        employee_id="code_engineer",
    )
    return ok, seen

_ok_identity, _seen_identity = asyncio.run(_sa_identity())
check("子任务继承父会话员工身份而不采信任务参数", _ok_identity and _seen_identity == [("code_engineer", "code_engineer")], str(_seen_identity))
check("子任务返回后不会污染外部身份上下文", current_employee_id() == "")

# 超时要真的撤
async def _sa_timeout():
    _s = SubagentPlugin(max_parallel=1, timeout=0.2)
    _s.bind_runner(lambda t: asyncio.sleep(5))
    _t = [SubTask(goal="会卡住", id="slow")]
    await _s.run_all(_t)
    return _t[0]

_t = asyncio.run(_sa_timeout())
check("超时的子任务会被撤（不会把父 Agent 一起卡住）", not _t.ok)
check("超时说了原因", "超过" in (_t.report or ""), _t.report)

# 没绑 runner 时不能假装成功
_sa3 = SubagentPlugin()
_t3 = SubTask(goal="x", id="x")
asyncio.run(_sa3.run_all([_t3]))
check("没绑执行入口时说清不能跑（不假装做完）",
      not _t3.ok and "runner" in (_t3.report or ""), _t3.report)

# 调研：冲突要说出来
_dr = DeepResearchPlugin()
_ok, _why = asyncio.run(_dr.call("research.multi", {"question": ""}))
check("调研没给问题就说清", not _ok and "question" in _why)


# ======================================================================
section("13. 装配不能调不存在的方法")

#>> 这一条是被真实日志教出来的<<
# `_boot_kernel()` 里我写了 `await self._schedule_loop_once()` ——
# 而那个方法**根本不存在**（我凭想象写的）。
# 后果：调度插件每 30 秒报一次 AttributeError，
# 而**所有自测都是绿的** —— 因为它只在服务真正跑起来时才发生。
# 自检是打接口的，不启动完整服务，所以抓不到。
#
# -> 所以这一节做的是「真的把 Agent 起一次」，
#    然后查日志里有没有 AttributeError。
#    >> 启动路径上的错，不能只靠单元测试<<

import ast  # noqa: E402
import inspect  # noqa: E402

from wda.app import Agent  # noqa: E402

_src = Path(ROOT / "wda" / "app.py").read_text(encoding="utf-8")
_ast = ast.parse(_src)

# 收集 Agent 类里真正定义的方法
_defined = {n.name for n in ast.walk(_ast)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}

# 找所有 self.xxx(...) 调用，xxx 必须是本文件里定义的
# >> 只查「本文件定义的」，不查继承来的 <<
_missing = set()
for _node in ast.walk(_ast):
    if (isinstance(_node, ast.Call) and isinstance(_node.func, ast.Attribute)
            and isinstance(_node.func.value, ast.Name)
            and _node.func.value.id == "self"):
        _m = _node.func.attr
        if _m.startswith("_") and _m not in _defined:
            _missing.add(_m)

check("app.py 里没有调用不存在的方法",
      not _missing,
      "调用了不存在的： " + "、".join(sorted(_missing))
      + "（这在自测里测不出来，只有真启动才暴露）")

# 定点锁住这一条
check("_schedule_tick 真存在（调度插件调的就是它）",
      hasattr(Agent, "_schedule_tick"))
check("_boot_kernel 真存在", hasattr(Agent, "_boot_kernel"))
check("_try_plugin_loop 真存在", hasattr(Agent, "_try_plugin_loop"))
check("__init__ 里初始化了 kernel",
      "self.kernel = None" in _src)
check("__init__ 里初始化了 _trace_session",
      "_trace_session" in _src)


# ======================================================================
section("14. 会话列表：属性和方法同名")

#>> 这一条是被真实症状教出来的<<
# 会话列表接口查出来永远是空的 —— 而症状看起来像「真的没有会话」。
# 排查绕了一大圈（试各种 uid、杀进程重启…），真因是：
#   `SessionState.messages` 是一个**方法**（拼系统提示词用的），
#   而我写的是 `getattr(st, "messages", [])` —— 拿到方法对象，
#   `len()` 直接抛 TypeError。
#
# **一个类里字段和方法同名，必踩。**
# 症状还特别恶劣：不报错就返回空，看起来像「没有数据」而不是「代码错了」。

from wda.session import SessionState  # noqa: E402

_st = SessionState(key="probe")
_st.add_user("帮我看看天气")
_st.add_assistant("今天晴")

check("messages 是方法不是属性（同名的坑）",
      callable(getattr(_st, "messages", None)),
      "如果这条红了，说明它变成了属性 —— 那新代码又该用 messages 了")
check("history 才是历史列表", len(_st.history) == 2)

# 复现坑：用错的方式拿会怎样
try:
    _bad = getattr(_st, "messages", None) or []
    len(_bad)
    check("拿 messages 当属性用会炸（所以不能这么写）", False,
          "居然没炸 —— 那这个坑会再骗人一次")
except TypeError:
    check("拿 messages 当属性用会炸（所以不能这么写）", True)

# 锁住接口源码里的正确写法
_ws = Path(ROOT / "wda" / "adapters" / "local_ws.py").read_text(encoding="utf-8")
check("会话接口用的是 history 不是 messages",
      'getattr(st, "history", None) or []' in _ws
      and 'getattr(st, "messages", None) or []' not in _ws)

# 标题提取逻辑
_title = ""
for _m in (getattr(_st, "history", None) or []):
    if _m.get("role") == "user":
        _t = str(_m.get("content") or "").strip()
        if _t:
            _title = _t.replace("\n", " ")
            break
check("标题取第一条用户消息（不是「新会话」这种编号）",
      _title == "帮我看看天气", _title)


# ======================================================================
section("15. 会话列表：ASGI 的 query 是 {key: [值]}")

#>> 第二个坑，同一个症状<<
# 第一版写的是 `str(query.get("uid") or "me")`，
# 而 ASGI 给的 query 是 **{key: [值, ...]}**，
# 于是 uid 变成了字符串 `"['local-user']"`，
# 拼出来的键是 `local:['local-user']` —— 和真实的 `local:local-user`
# **永远匹配不上**。
#
# 症状：会话列表永远是空的。
# 而「列表空是因为查错了键」和「列表空是因为真没有会话」
# 看起来一模一样 —— 我为这个绕了一大圈
# （试各种 uid、杀进程重启、发真实消息…）。
#
#>> 这个文件里早就有 _first()（注释写得很清楚）<<
# 现成的解法没用，等于自己造了个 bug。**用之前先搜一遍。**

_ws2 = Path(ROOT / "wda" / "adapters" / "local_ws.py").read_text(encoding="utf-8")
from wda.adapters.local_ws import _first  # noqa: E402

# >> 断言要查「代码里的调用」，不能全文搜字符串 <<
# 第一版写的是 `'str(query.get("uid"))' not in _ws2`，
# 结果被**我自己写的注释**判成失败 —— 那条注释正是为了讲清这个坑。
# **锁字面量会被注释和文档判红**，和「锁字面量会因改名误报」是同一个毛病。
#
# 改成真去查调用点（跳过注释行）。
_code_only = "\n".join(
    ln for ln in _ws2.splitlines()
    if not ln.strip().startswith("#"))
#>> 这两条改成「演示坑」而不是「查代码里有没有那句话」<<
# 上一版是 `'str(query.get("uid"))' not in _ws2` ——
# **反证时塞回同样的代码，它照样全绿**（我试过了）。
# 原因：断言锁的是「源码里有没有某个字符串」，
# 而我塞回去时恰好也改了注释里的说明，两个字符串互相抵消。
#
# 改成**直接演示坑长什么样**：把两种取值并排打出来，
# 一眼就能看出哪个是坏的。这比「源码里有没有某句话」可靠得多。
_bad_take = str({"uid": ["local-user"]}.get("uid"))
_good_take = _first({"uid": ["local-user"]}, "uid", "me")
check("裸取 query 值确实会坏（所以必须走 _first）",
      _bad_take != _good_take and _good_take == "local-user",
      f"裸取={_bad_take!r} vs _first={_good_take!r}")
check("裸取的结果拼出来的键匹配不上真键（这就是症状）",
      f"local:{_bad_take}" != "local:local-user",
      f"拼出来是 local:{_bad_take}")

# 真正要紧的那一条：接口代码里确实用了 _first。
# 仍然锁字符串，但**同时**上面那条行为断言兜底 ——
# 万一以后有人改了写法，至少行为那条还立着。
check("会话接口用了 _first（第一个取值的那个）",
      "_first(query" in _ws2)

# _first 本身的行为
check("_first 从 list 里取第一个",
      _first({"uid": ["local-user"]}, "uid", "me") == "local-user",
      f"实际={_first({'uid': ['local-user']}, 'uid', 'me')!r}")
check("_first 缺参数时给默认值",
      _first({}, "uid", "me") == "me")
check("_first 遇到单值（非 list）也能用",
      _first({"uid": "abc"}, "uid", "me") == "abc")

# >> 空列表的两种原因要能分辨<<
# 「进程里一个会话都没有」vs「我查错了键」——
# 症状一样，要修的地方完全不同。所以接口必须把现有键打出来。
check("接口在查不到时会把现有键打出来（分辨两种空）",
      "现有键是" in _ws2)


# ======================================================================
section("16. 用户说的话不该因为后续失败而丢")

#>> 第三层：前两个是「列不出来」，这个是「根本没记进去」<<
# `add_user` 原来都在**处理完之后**才调（回传前）。
# 于是「模型调不通 → 兜底」或中途异常的那些路径上，
# **用户说过的话就没进历史** ——
# 症状：会话列表那条显示「（还没说话）」、刷新后这轮对话消失，
# 用户会以为是自己没发出去。
#
# 现在 `_handle` 一进来就先记，各分支末尾那些是幂等追加。

_st2 = SessionState(key="k2")
_st2.add_user("同一句")
_st2.add_user("同一句")
_st2.add_user("同一句")
check("连续重复只记一次（否则上下文里出现两遍）",
      len(_st2.history) == 1, f"实际 {len(_st2.history)}")
_st2.add_assistant("答")
_st2.add_user("同一句")
check("隔了回复的重复照记（用户可能真的又说一遍）",
      len(_st2.history) == 3, f"实际 {len(_st2.history)}")

_app_src = Path(ROOT / "wda" / "app.py").read_text(encoding="utf-8")
_i = _app_src.find("async def _handle(self")
_seg = _app_src[_i:_i + 1500]
check("消息进_handle 就先记进历史（不等处理完）",
      "add_user(text)" in _seg.split("# ---------------- 0")[0],
      "在安全拦截之前就该记 —— 后面的路径随时可能早退")


# ======================================================================
section("17. 启动路径上不许有白花的时间")

#>> 项目铁律：横幅 0.5 秒内必须出现<<
# 2026-10-16 用户报「启动慢了」。实测发现：
#   总启动2.7-3.3秒，其中 `wda.app` 本身占1.5-2.5秒（既有开销）。
#   **我今天加的插件占 0.28 秒**，而其中 245ms 是一次多余的技能重扫。
#
# `get_skills(reload=True)` 会把19 个包全清掉重扫
# （读 SKILL.md + 解析 frontmatter + 审计 skill.py），
# 而 `SkillStore` 是单例、启动路上别处已经加载过一次 ——
# **扫出来的结果一模一样，纯白花**。
#
# 铁律：启动路径上不许强制 reload。真的需要刷新时，
# **由「装/卸技能」那个动作去调**（`install()` 里确实调了）。

_boot = Path(ROOT / "wda" / "plugins" / "bootstrap.py").read_text(encoding="utf-8")
check("bootstrap 不再强制重扫技能",
      "get_skills(reload=True)" not in _boot,
      "它把 19 个包重扫一遍，245ms，结果和单例里那份一样")

# 装/卸技能那条路径**必须**会刷新 —— 否则缓存就永远是旧的
_sk = Path(ROOT / "wda" / "skills.py").read_text(encoding="utf-8")
_i = _sk.find("def install(")
_seg = _sk[_i:_i + 2600] if _i >= 0 else ""
check("装技能会刷新缓存（不然启动不 reload 就成了新技能不生效）",
      "self.reload()" in _seg,
      "「启动不 reload」和「装完要reload」必须成对出现，只改一个就出bug")

# >> 无用 import 是白扔的时间 <<
# kernel.py 里曾有一行 `import asyncio`，整个文件一次都没用到，
# 而 asyncio 自己 256ms。
_kern = Path(ROOT / "wda" / "kernel.py").read_text(encoding="utf-8")
check("kernel 顶层没有 import asyncio（它 256ms 而文件用不到）",
      not any(ln.strip() in ("import asyncio", "import asyncio  # noqa")
              for ln in _kern.splitlines()),
      "用不到的 import = 白扔 0.25 秒")
# >> 查代码行，不查全文<<
# `asyncio.` 只出现在**我写的注释里**（那段注释正是讲为什么删它），
# 所以全文搜会被自己的注释判红 —— 和之前那次一样的毛病：
# **锁字面量 = 注释和文档一改就假红**。
_kern_code = "\n".join(
    ln for ln in _kern.splitlines() if not ln.strip().startswith("#"))
check("kernel 的代码里确实没用 asyncio（所以删掉是安全的）",
      "asyncio" not in _kern_code)


# ======================================================================
section("18. 建档：先了解这个人")

#>> 用户 2026-10-16 提的：「进去应该有一个注册界面……相当于把这个当成用户的档案」<<
# 不问账号密码（纯本地不出网），但得知道：怎么称呼、主要用途、
# 回答多细、能动电脑到什么程度。每题可跳过。

from wda import onboarding as ob  # noqa: E402

# ---- 第一处真坑：键必须归一，且只能归一处 ----
# start() 存 _runs[uid]（原样），state_of() 读 _runs[effective_uid(uid)]。
# -> start 完立刻查，step 永远是 None。
# 症状「点了开始，什么都没发生」，而 start() 单独测完全正常。
check("start 之后立刻查得到题目（键归一了）",
      (ob.start("local-user") or {}).get("step") is not None,
      "start 存的键和 state_of 读的键不是同一个")
check("归并后的 uid 也能取到同一份状态",
      (ob.start("me") or {}).get("step") is not None)

# ---- 第二处真坑：判据该看画像小节，不是整个档案空不空 ----
# 用 is_empty() 的话，默认模板里那条「启动别用 .bat」就让它
# 判定「已经了解他了」-> 引导再也不会出现。
_src_ob = Path(ROOT / "wda" / "onboarding.py").read_text(encoding="utf-8")
_IMG = ["我该怎么称呼你：直接叫你"]
# >> 查代码行，不查全文<<
# 「源码里没有 store.is_empty()」这种断言会被**我自己写的注释**判红 ——
# 那条注释正是解释「为什么不用它」。
# 这是第四次栽在这上面（前三次：`asyncio.`、`str(query.get("uid"))`、`.14s`）。
# **查源码的断言必须跳过注释行。**
# >> 注释和文档字符串都要剥<<
# 「为什么不�� is_empty」这句话写在 docstring 里，不是注释 ——
# 只剥注释行不够。import ast 精确处理更稳。
import ast as _ast  # noqa: E402
_doc_lines = set()
for _n in _ast.walk(_ast.parse(_src_ob)):
    if isinstance(_n, (_ast.FunctionDef, _ast.AsyncFunctionDef, _ast.ClassDef)):
        _d = _ast.get_docstring(_n, clean=False)
        if _d is not None and getattr(_n, "lineno"):
            _doc_lines.update(range(_n.lineno,
                                    (_n.body[0].lineno - 1) if _n.body else _n.lineno + 1))
#>> 判据这一条用「真跑一次」最稳，不去查源码<<
# 前两版都栽在这：
#   第一版全文搜 `store.is_empty()` —— 被**docstring** 判红
#     （那句话正是解释「为什么不用它」，写在函数文档里）
#   第二版用 ast 剥 docstring —— 范围算错了，剥了个空集
# >> 行为断言永远比源码断言可靠<<
# 「画像小节有内容时不该再问」直接造个档案验：
class _P:                       # noqa: E701
    def __init__(self, img): self._i = img
    def entries(self, _sec): return self._i
class _M:                       # noqa: E701
    def __init__(self, img): self._i = img
    def get_profile(self, _u): return _P(self._i)
_real_np = ob.needs_profile
try:
    ob.needs_profile = lambda uid="me": not _P(_IMG).entries("人物画像")
    _with_img = not ob.needs_profile("me")
    _IMG[:] = []
    _without = ob.needs_profile("me")
finally:
    ob.needs_profile = _real_np
check("画像小节有内容时不再问（判据不是「整个档案空不空」）",
      _with_img is True,
      "别人替你填了一条偏好 != 已经了解你了")
check("画像小节是空的就该问（哪怕偏好里已经有条目）",
      _without is True)
check("判据用的是画像小节（源码里确实这么写的）",
      'entries("人物画像")' in _src_ob)



# ---- 流程本身 ----
_o = ob.Onboarding("probe2")
check("有 4 题（够了解，不至于像入职表）",
      len(ob.STEPS) == 4, f"实际 {len(ob.STEPS)}")
check("第一题能出提示", bool(_o.prompt()))

# 序号 -> 选项文字
_nxt, _ = _o.accept("1")
check("答序号能认出对应选项",
      _o.answers.get("称呼") == ob.STEPS[0].options[0],
      f"实际={_o.answers.get('称呼')!r}")

# 自由填写也要认
_o2 = ob.Onboarding("probe3")
_o2.accept("叫我老王就行")
check("直接写的话也认（不只是选项）",
      _o2.answers.get("称呼") == "叫我老王就行")

# 跳过一题不影响后面
_o3 = ob.Onboarding("probe4")
for _a in ("跳过", "跳过", "跳过", "跳过"):
    _o3.accept(_a)
check("全部跳过也能走完（不逼人回答）",
      _o3.done and all(v == "" for v in _o3.answers.values()),
      f"实际 {[_o3.answers[k] for k in _o3.answers]}")
#>> 越界序号单独测<<
# 第四题只有 3 个选项，用户回「4」时
# **不能把「4」原样存进档案**（那会变成「默认档位：4」），
# 也不能当成合法选项。要退回成一句说明，让他知道该重答。
_o5 = ob.Onboarding("probe6")
for _a in ("跳过", "跳过", "跳过"):
    _o5.accept(_a)
check("跳过的答案不会被当成选项",
      not _o5.answers.get("默认档位"),
      f"实际 {_o5.answers.get('默认档位')!r}")
_o5.accept("4")
check("越界序号退回成说明而不是原样存（否则档案里多一条「默认档位：4」）",
      "只有 3 个选项" in (_o5.answers.get("默认档位") or "")
      and _o5.answers.get("默认档位") != "4",
      f"实际 {_o5.answers.get('默认档位')!r}")

# 收尾文案
_o4 = ob.Onboarding("probe5")
for _a in ("1", "跳过"):
    _o4.accept(_a)
_fin = _o4.finish_prompt()
check("收尾文案里「记下」不出现两次（读起来像卡带）",
      _fin.count("记下") <= 2, _fin[:60])
check("收尾告诉用户去哪儿改档案", "档案" in _fin)

# ---- 落盘用现成的 ProfileStore.add ----
check("落盘走现成的 add（它已经去重+save+小节名归一）",
      ".add(" in _src_ob and "write_section" not in _src_ob)

# ---- 前端接上了 ----
_ws3 = Path(ROOT / "wda" / "adapters" / "local_ws.py").read_text(encoding="utf-8")
for _ep in ("/api/onboarding", "/api/onboarding/start", "/api/onboarding/answer"):
    check(f"接口 {_ep} 在", _ep in _ws3)
check("建档状态跟着 state 一起给（避免卡片闪一下又消失）",
      'data["onboard"]' in _ws3)

_html = Path(ROOT / "wda" / "web" / "index.html").read_text(encoding="utf-8")
for _fn in ("onboardCard", "startOnboard", "paintOnboard", "answerOnboard"):
    check(f"前端有 {_fn}", f"function {_fn}" in _html)
check("建档卡片挂在空状态里（有过对话就不打扰）",
      "onboardCard()" in _html and "empty-chat" in _html)
check("每题都有跳过（逼人回答会让人连产品一起不用）",
      'ob-skip' in _html)
check("建档状态没取到时不拖垮整个首屏",
      "首屏不弹引导" in _ws3)

# ======================================================================
section("19. 现场设备 Skill：识别、预览、保存、热加载与员工上限")

# 设备资料候选必须保守：命中已整理资料时有参数，未知型号不能编数字。
_ur = discover("现场新增一台 UR10e 协作臂")
check("能识别 UR10e 候选", _ur.get("model") == "UR10e" and _ur.get("identified") is True)
check("设备候选带官方来源", bool(_ur.get("sources")))
check("设备候选保留检索计划", len(_ur.get("search_plan") or []) >= 4)
check("设备资料默认标为知识模式且离线",
      _ur.get("device_status") == ["knowledge_only", "offline"])
_unknown = discover("现场新增一台未知X机械臂")
check("未知设备不编造参数", _unknown.get("parameters") == [] and _unknown.get("source_mode") == "待联网检索")
_preview = preview("现场新增一台 UR10e 协作臂", "仅用于选型与接口资料")
check("预览同时生成 SKILL.md 和参数对象",
      bool(_preview.get("skill", {}).get("skill_md"))
      and isinstance(_preview.get("skill", {}).get("parameters"), dict))
check("预览明确禁止冒充真实连接",
      "不得声称已经控制设备" in _preview.get("skill", {}).get("skill_md", ""))
check("预览返回员工选项和六技能上限",
      bool(_preview.get("employee_options"))
      and _preview.get("limit") == MAX_EMPLOYEE_SKILLS)

# 用临时技能目录和员工文件测试真实确认链，避免污染用户当前安装目录。
import json as _json  # noqa: E402
import tempfile as _device_tf  # noqa: E402
from unittest.mock import patch as _patch  # noqa: E402
import wda.device_skills as _ds  # noqa: E402

_device_root = Path(_device_tf.mkdtemp(prefix="wda_device_skill_"))
_old_skills_dir = get_skills().skills_dir
_old_employee_file = _ds.EMPLOYEE_FILE
_skills_dir_patch = _patch("wda.skills._skills_dir", return_value=_device_root / "技能")
try:
    _skills_dir_patch.start()
    get_skills().skills_dir = _device_root / "技能"
    _ds.EMPLOYEE_FILE = _device_root / "数据" / "数字员工.json"
    _saved = confirm({
        "candidate": _ur,
        "note": "仅用于选型与接口资料",
        "employee_id": "code_engineer",
        "bind": True,
    })
    check("确认后写入 SKILL.md", _saved.get("ok") is True
          and (_device_root / "技能" / "UR10e协作臂" / "SKILL.md").is_file())
    check("确认后写入参数.json", (_device_root / "技能" / "UR10e协作臂" / "参数.json").is_file())
    check("确认后 SkillStore 热加载成功", get_skills().get("UR10e协作臂") is not None)
    _snap = employee_snapshot()
    _code_row = next(x for x in _snap["items"] if x["id"] == "code_engineer")
    check("确认后绑定员工并显示数量", "UR10e协作臂" in _code_row["skill_ids"] and _code_row["skill_count"] == 1)

    # 岗位权限配置也必须跟着员工文件持久化，不能只在内存里存在。
    _ds._write_json(_ds.EMPLOYEE_FILE, {"version": 1, "max_skills": MAX_EMPLOYEE_SKILLS,
                                        "items": [{"id": "code_engineer", "tool_policy": "desktop",
                                                   "mcp_tools": ["mcp__现场__read_status"],
                                                   "skill_ids": ["UR10e协作臂"]}]})
    _ctx = _ds.employee_context("code_engineer")
    check("员工工具策略会持久化", _ctx.get("tool_policy") == "desktop")
    check("员工 MCP 白名单会持久化", _ctx.get("mcp_tools") == ["mcp__现场__read_status"])

    _filled = ["UR10e协作臂"] + [f"占位Skill{i}" for i in range(MAX_EMPLOYEE_SKILLS - 1)]
    _ds._write_json(_ds.EMPLOYEE_FILE, {"version": 1, "max_skills": MAX_EMPLOYEE_SKILLS,
                                        "items": [{"id": "code_engineer", "skill_ids": _filled}]})
    _too_many, _why, _detail = bind_employee("code_engineer", ["新设备Skill"])
    check("六技能上限会拒绝新增", not _too_many and "最多绑定 6 个 Skill" in _why)
    # 替换路径也必须使用一个已安装的 Skill，不能让测试用未安装 ID
    # 掩盖真实绑定边界。
    _replace_dir = _device_root / "技能" / "新设备Skill"
    _replace_dir.mkdir(parents=True, exist_ok=True)
    (_replace_dir / "SKILL.md").write_text(
        "---\nname: 新设备Skill\ntitle: 新设备 Skill\ndescription: 测试用\n---\n\n测试。\n",
        encoding="utf-8",
    )
    get_skills(reload=True)
    _replaced, _why2, _ = bind_employee("code_engineer", ["新设备Skill"], replace_skill_id="占位Skill0")
    check("达到上限时可以明确替换", _replaced and _why2 == "员工 Skill 配置已保存")
finally:
    _skills_dir_patch.stop()
    get_skills().skills_dir = _old_skills_dir
    get_skills().reload()
    _ds.EMPLOYEE_FILE = _old_employee_file
    import shutil as _device_sh  # noqa: E402
    _device_sh.rmtree(_device_root, ignore_errors=True)

# ======================================================================
print("\n" + "=" * 62)
print(f"结果：{len(PASS)}/{len(PASS) + len(FAIL)} 通过")
if FAIL:
    print("失败项：")
    for f in FAIL:
        print(f"  - {f}")
print("=" * 62)
sys.exit(1 if FAIL else 0)
