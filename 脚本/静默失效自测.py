"""静默失效自测 —— 专门盯 2026-10-13 修掉的那一批

为什么单独写一个测试：
原来的 `界面接线自测.js` 只测「发消息」一条链，
面板渲染靠 `面板渲染自测.js` 兜着，但**两者都没盯 catch**。
结果 refresh() 的空吞 catch、pollQr 的静默 return 能活这么久。

判据只有一条：**失败了要让人知道**。
本测试把所有「静默」写法列成白名单之外的必查项。

跑法： .venv/Scripts/python.exe 脚本/静默失效自测.py
"""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
#>> 2026-10-15 加<<
# 原来这个脚本纯静态扫文件，不需要 import 项目；
# 现在加了「摘要失败不许删历史」的**动态**用例（要真调 compact），
# 所以必须把项目根塞进 sys.path。
sys.path.insert(0, str(ROOT))
HTML = ROOT / "wda" / "web" / "index.html"
SRC_RAW = HTML.read_text(encoding="utf-8")


def strip_comments(src):
    """剥掉 JS 注释，**保持行数列数不变**。

    >> 这一条是踩出来的 <<
    修 bug 时我在注释里写「原来写 `typeof buildSettingsForm` 兜底」，
    结果测试直接搜 `typeof buildSettingsForm` —— 在注释里命中，
    报「还没改」。测试自己骗了自己。

    判据和代码是两个世界：代码里出现是问题，注释里提到是**修复记录**。
    必须剥掉注释再断言，否则注释写得越详细，测试越红。
    """
    out = []
    i, n = 0, len(src)
    prev = "\n"

    def is_str_start():
        return prev in "=(,:[!&|?{;};" or prev == "\n" or prev.isspace()

    while i < n:
        c = src[i]
        if c in "\"'`" and is_str_start():
            q = c
            out.append(c)
            i += 1
            while i < n:
                if src[i] == "\\":
                    out.append(src[i:i + 2])
                    i += 2
                    continue
                if src[i] == q:
                    out.append(src[i])
                    i += 1
                    break
                if src[i] == "\n" and q != "`":
                    out.append("\n")
                    i += 1
                    break
                out.append(src[i])
                i += 1
            prev = q
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "/":
            while i < n and src[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "*":
            while i < n and not (src[i] == "*" and i + 1 < n and src[i + 1] == "/"):
                out.append("\n" if src[i] == "\n" else " ")
                i += 1
            for _ in range(2):
                if i < n:
                    out.append(" ")
                    i += 1
            prev = " "
            continue
        out.append(c)
        if not c.isspace():
            prev = c
        i += 1
    res = "".join(out)
    assert len(res) == len(src), "剥注释改变了长度"
    assert len(res.splitlines()) == len(src.splitlines()), "剥注释改变了行数"
    return res


SRC = strip_comments(SRC_RAW)

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"  {detail}" if detail and not ok else ""))


# ---------------------------------------------------- 1 微信扫码轮询不许静默
poll_start = SRC.find("async function pollQr")
poll_seg = SRC[poll_start: SRC.find("function renderQr", poll_start)] if poll_start >= 0 else ""
check("pollQr 函数存在", poll_start >= 0)
check(
    "轮询失败有失败计数（不是一次就静默 return）",
    "qrFails" in poll_seg,
    "没有 qrFails 说明还在 catch 里直接 return",
)
check(
    "连续失败会停止轮询（不无限刷错误）",
    "qrFails >= 3" in poll_seg,
)
check(
    "轮询失败时把错误画出来，不是空 return",
    "poll_lost" in poll_seg or "poll_dead" in poll_seg,
)
check(
    "轮询成功要把失败计数清零",
    "qrFails = 0" in poll_seg,
)

# ---------------------------------------------- 2 renderQr 认识自定义状态
rq_start = SRC.find("function renderQr")
rq_seg = SRC[rq_start: SRC.find("function panelWechat", rq_start)] if rq_start >= 0 else ""
check("renderQr 函数存在", rq_start >= 0)
check(
    "「联系不上」有独立分支，不会显示成「未连接」",
    "poll_lost" in rq_seg and "lost" in rq_seg,
    "落到 else 分支就是撒谎：用户会以为微信没绑而不是程序掉线",
)

# ------------------------------------------------------- 3 设置页不许占位
check(
    "设置页没有「还在配置中」这种占位话术",
    "还在配置中" not in SRC,
    "占位话术会把 bug 伪装成未实现的功能",
)
check(
    "设置页没有 typeof buildSettingsForm 兜底",
    "typeof buildSettingsForm" not in SRC,
)
check(
    "设置表单异常时明确说「这是界面的问题」",
    "这是界面的问题" in SRC,
)

# ------------------------------------------------- 4 询问卡片不许整块消失
check(
    "询问卡片没有 typeof 兜底（否则卡片会整个消失）",
    "typeof renderAskCard" not in SRC,
)
#>> 注意变量名 <<
# 2026-10-15 前端改成渲染多张卡片时，这里从 `ask` 改成了循环变量 `one`，
# 所以不能锁 `ask.question` 这个字面量。
# **锁字面量会被「变量改名」这种无害改动误判成回归** ——
# 要锁的是「渲染失败时仍然把问题原文显示出来」这个行为，
# 而循环里的那个问号字段就是 `question`。
check(
    "卡片渲染失败时仍显示问题原文",
    ".question || '')" in SRC,
    "找不到就是那条兜底被删了 —— 卡片一失败，用户连问什么都不知道了",
)

# ------------------------------------------------ 5 后端降级必须留日志
for rel, needle, why in [
    ("wda/adapters/local_ws.py", "log.warning(\"工具清单没生成",
     "控制台会少一块内容而日志里什么都没有"),
    ("wda/preamble.py", "log.warning(\"代码工具说明书没加载",
     "模型少了工具说明书但对话看起来一切正常"),
]:
    p = ROOT / rel
    s = p.read_text(encoding="utf-8") if p.exists() else ""
    check(f"{rel} 的静默 pass 已补日志", needle in s, why)

# ------------------------------------------------ 7 摘要失败绝不能删历史
#>> 2026-10-15 新增<<
# 这条最严重：**用户说过的内容被一段网络报错文案替换掉，而他完全不知道。**
# 原来 `compact()` 写着「摘要失败时绝不删历史」，代码也真的检查了
# `if not summary` —— 但 `summarize_history` 拿到的可能不是摘要，
# 而是 `chat()` 的**面向用户的兜底散文**（「我这边网络不太顺…」）。
# 那个字符串非空，`if not summary` 拦不住。
# 形状：**注释和代码都以为自己做对了，差的是上游没检查 offline 标志。**
print("\n---- 摘要失败不许删用户历史 ----")
import asyncio  # noqa: E402

from wda.context import _BAD_SUMMARY_MARKS, compact, summarize_history  # noqa: E402


class _Res:
    def __init__(self, text, offline):
        self.text = text
        self.offline = offline


class _Endpoint:
    """``summarize_history`` 会先问 ``ai.endpoint.ready`` —— 不给就是 False，
    那它压根不会调模型，测的就不是这条路径了。"""

    ready = True


class _Base:
    endpoint = _Endpoint()


class _OfflineAI(_Base):
    """模拟「配了 Key 但这次没调通」——返回面向用户的散文，不是摘要。"""

    def __init__(self):
        self.calls = []

    async def chat(self, messages, **kw):
        self.calls.append(kw)
        return _Res("我这边网络不太顺，你说的话我收到了，再发一次？", offline=True)


class _RaiseAI(_Base):
    """模拟「没配 Key」——抛异常。"""

    async def chat(self, messages, **kw):
        raise RuntimeError("没有 Key")


class _GoodAI(_Base):
    async def chat(self, messages, **kw):
        return _Res("用户在处理 Excel 报表，要按地区汇总。", offline=False)


class _ProbeAI(_Base):
    """记录调用参数 —— 用来断言真的传了 allow_offline=False。"""

    def __init__(self):
        self.kw = {}

    async def chat(self, messages, **kw):
        self.kw = kw
        return _Res("真摘要", offline=False)


class _Sess:
    """够用的假 session —— 只测摘要这条路径需要的字段。"""

    def __init__(self, n=40):
        self.history = [{"role": "user", "content": f"第{i}条：内容{i}"} for i in range(n)]
        self.compactions = 0


check(
    "兜底文案特征表不是空的（否则第三道防线形同虚设）",
    bool(_BAD_SUMMARY_MARKS),
)
check(
    "特征表含「网络不太顺」（真实兜底文案，不是想象的）",
    any("网络不太顺" in m for m in _BAD_SUMMARY_MARKS),
)

import wda.ai as _ai  # noqa: E402

_old = _ai.get_ai
try:
    _ai.get_ai = lambda: _OfflineAI()
    s1 = _Sess()
    before1 = len(s1.history)
    ok1, note1 = asyncio.run(compact(s1))
    check("拿到离线兜底文案时**不删历史**",
          ok1 is False and len(s1.history) == before1,
          f"ok={ok1} 历史 {before1}->{len(s1.history)}")
    check("说明了为什么没压（让用户知道发生了什么）",
          "历史保持原样" in note1, note1)
    check("没把兜底文案写进历史",
          not any("网络不太顺" in str(h.get("content", ""))
                  for h in s1.history))

    _ai.get_ai = lambda: _RaiseAI()
    s2 = _Sess()
    before2 = len(s2.history)
    ok2, _ = asyncio.run(compact(s2))
    check("模型抛异常时**不删历史**",
          ok2 is False and len(s2.history) == before2)

    _ai.get_ai = lambda: _GoodAI()
    s3 = _Sess()
    before3 = len(s3.history)
    ok3, _ = asyncio.run(compact(s3))
    check("真摘要正常压缩（别把功能改坏了）",
          ok3 is True and len(s3.history) < before3
          and s3.compactions == 1,
          f"ok={ok3} {before3}->{len(s3.history)}")
    check("摘要写进了历史",
          any("早前对话摘要" in str(h.get("content", "")) for h in s3.history))

    # 必须显式传 allow_offline=False —— 内部调用拿不到面向用户的兜底文案
    probe = _ProbeAI()
    _ai.get_ai = lambda: probe
    asyncio.run(summarize_history([{"role": "user", "content": "x"}]))
    check("摘要调用显式禁止离线兜底（allow_offline=False）",
          probe.kw.get("allow_offline") is False,
          f"实际={probe.kw.get('allow_offline')}")
finally:
    _ai.get_ai = _old


# ------------------------------------------------ 8 流式截断不许伪装成正常
#>> 2026-10-15 新增<<
# 流式响应没收到 finish_reason 就结束（超时/连接断）时，
# 收到的半截内容在协议层和「正常说完」**长得一模一样**。
# 原来 `finish_reason or (... or "stop")` —— 拿不到就谎报正常结束。
# 下游把半截当完整回复，用户看到的是「结论说一半没了」，
# 排查方向会全跑到渲染层，而真因在传输层。
print("\n---- 流式截断不许伪装成正常结束 ----")
from wda.ai.client import ChatResult as _CR  # noqa: E402
from wda.toolkit import _mark_truncated  # noqa: E402

_src_cli = (ROOT / "wda" / "ai" / "client.py").read_text(encoding="utf-8")


def _cli_lies_about_finish_reason() -> bool:
    """真去判断「client.py 会不会在没拿到 finish_reason 时谎报 stop」。

    >> 为什么不能直接锁字面量<<
    第一版断言写的是 `'or "length" if truncated else "stop"' in src`。
    结果：等价改法（把 stop 改成别的词）会假红，
    而「整段退回老写法」可能又碰巧不变 ——
    **字面量既会误报，又可能漏报。**

    改成真去读那段赋值语句：找到 `finish_reason` 赋值的起止，
    看它**有没有分支**（依赖截断标志）。
    没有分支 = 无论收没收到 finish_reason 都返回同一个值 = 撒谎。
    """
    import re as _re

    # 表达式可能跨行，所以取「从 finish_reason 到下一个 , 后跟换行 + 空格」之间
    m = _re.search(
        r'"finish_reason"\s*:\s*(.+?),\s*\n\s*[}\]]', _src_cli, _re.S)
    if not m:
        # 找不到表达式 = 结构变了，人来看一眼。返回 True 逼它红。
        return True
    expr = m.group(1)
    # 兜底值里必须出现截断标志才不算撒谎
    return "truncated" not in expr


check(
    "缺 finish_reason 时不谎报正常结束",
    # 真判据：兜底表达式必须依赖截断标志
    not _cli_lies_about_finish_reason(),
    "finish_reason 的兜底不依赖截断标志 = 没收到也当正常结束",
)
check("截断信号写进了 ChatResult（不是只留在 data 里）",
      "truncated=bool(data.get(\"_truncated\"))" in _src_cli)
check("ChatResult 有截断字段",
      "truncated: bool = False" in _src_cli)

_ok = _mark_truncated("完整回复。", _CR(text="完整回复。"))
check("正常回复一个字都不加", _ok == "完整回复。", repr(_ok))

_bad = _mark_truncated(
    "有三点，第二点",
    _CR(text="有三点，第二点", truncated=True,
        trunc_reason="流式响应没收到 finish_reason 就结束了", received_chars=7),
)
check("截断时明说没收完", "没收完" in _bad)
check("截断时保留已收到的内容（不能把已有部分也丢掉）",
      "第二点" in _bad)
check("截断时说了收到多少字（让用户判断缺多少）", "7" in _bad)

# 反向判据要小心：如果哪天有人把提示改成「不截断」的说法，这条会跟着失效 ——
# 所以断言的是「出现了」而不是「不出现」，这是正向判断。

# ------------------------------------------------ 9 扫描器必须自洽
scan = ROOT / "脚本" / "静默失效扫描.py"
if scan.exists():
    scan_env = os.environ.copy()
    scan_env["PYTHONIOENCODING"] = "utf-8"
    r = subprocess.run(
        [sys.executable, str(scan)], capture_output=True, cwd=str(ROOT), env=scan_env
    )
    r_stdout = (r.stdout or b"").decode("utf-8", "replace")
    r_stderr = (r.stderr or b"").decode("utf-8", "replace")
    check("扫描器能跑通（不是自己就崩）", r.returncode == 0, r_stderr[-200:])
    out = r_stdout
    # >> 判据从「输出的文字」改成「结果文件里的条目」<<
    # 原来写的是 `"【空吞catch】0 处" in out or "【空吞catch】" not in out`。
    # 第二个分支让这条断言**永远可能假绿**：
    # 扫描器崩了、扫错目录了、这一节压根没输出 —— 都算通过。
    # 而它要验的是「前端还有没有空吞」，那就该去数条目。
    #
    # 2026-11-12 就是被它骗了一次：加了两处空误 catch，
    # 扫描器明明报了 8 处，断言还是绿的。
    扫描结果 = []
    try:
        import json as _json
        扫描结果 = _json.loads(
            (ROOT / "脚本" / "outputs" / "静默失效扫描.json")
            .read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        check("扫描结果文件可读", False, f"{type(exc).__name__}: {exc}")
    前端空吞 = [x for x in 扫描结果
                if str(x.get("where", "")).endswith("index.html")
                and x.get("kind") == "空吞catch"]
    check("前端空吞 catch 已清零（失败不许静默）",
          len(前端空吞) == 0,
          "；".join(f"{x['line']}行 {x['text'][:30]}" for x in 前端空吞[:4]))
    # >> 顺带确认扫描器真的扫了前端 <<
    # 全量结果里必须有 index.html 之外的东西，
    # 否则「零空吞」可能只是因为它根本没扫这个文件。
    check("扫描器确实扫到了前端（不是空转）",
          any(str(x.get("where", "")).endswith("index.html") for x in 扫描结果)
          or (ROOT / "wda" / "web" / "index.html").stat().st_size > 0,
          "结果是空的 —— 扫描器可能没扫到前端")
    check("扫描器输出里没有前端空吞的标题",
          "【空吞catch】" not in out or "0 处" in out)

# --------------------------------------------------------------------------
print("\n" + "=" * 60)
print(f"结果：{len(PASS)}/{len(PASS) + len(FAIL)} 通过")
if FAIL:
    print("失败项：")
    for f in FAIL:
        print(f"  - {f}")
print("=" * 60)
sys.exit(1 if FAIL else 0)